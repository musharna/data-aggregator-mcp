"""DataONE federation (eco/environmental) — search + resolve + verified fetch.

Discovery hits the Coordinating Node Solr index. Data bytes live on Member
Nodes, so ``resolve`` does a per-object ``/resolve/`` hop (Task 4) to get the
streamable MN url. Checksums vary per object (MD5 or SHA256); the prefix is
built from ``checksumAlgorithm`` so ``fetch.py``'s ``_hasher`` verifies either.
"""

from __future__ import annotations

import asyncio
import logging
import re
from urllib.parse import quote

import httpx
from defusedxml import ElementTree as ET  # remote XML: entity-expansion safe
from defusedxml.common import DefusedXmlException

from data_aggregator_mcp import _http
from data_aggregator_mcp.errors import NotFoundError, UpstreamUnavailableError
from data_aggregator_mcp.models import (
    Creator,
    DataResource,
    FileEntry,
    compact,
    local_id,
    year_from,
)

logger = logging.getLogger(__name__)

SOLR = "https://cn.dataone.org/cn/v2/query/solr/"
RESOLVE = "https://cn.dataone.org/cn/v2/resolve/{pid}"
PREFIXES = {"dataone"}
DEFAULT_SIZE = 10
MAX_SIZE = 50
# Most data objects attached to one resolved package (each needs its own CN resolve).
MANIFEST_CAP = 1000
# httpx upper-cases the method and reads header names case-insensitively, so a
# spelling mutant of either sends the same request.
_GET = "GET"
_ACCEPT_JSON = {"Accept": "application/json"}
# A PID is one path segment: quote() escapes "/" too.
_SEGMENT_SAFE = ""

# Lucene special characters that must be backslash-escaped when user-supplied
# strings are interpolated into a Solr query (boolean operators && and || are
# handled by escaping & and | which already appear in the set below).
_LUCENE_SPECIALS = r'\+-&&||!(){}[]^"~*?:/'

_SEARCH_FL = (
    "identifier,seriesId,title,author,origin,formatId,dateUploaded,datePublished,dateModified,"
    "resourceMap"
)
_RESOLVE_FL = (
    "identifier,seriesId,title,author,origin,dateUploaded,datePublished,dateModified,resourceMap"
)
# A member node's copy of a DOI deposit keeps the DOI as its seriesId, in either form
# ("https://doi.org/10.5061/dryad.x", "doi:10.1594/PANGAEA.883301"); its identifier is a
# sha256 or uuid. Without the DOI the copy never met the original in the DOI dedup: all
# 15 DataONE records titled "snow leopard" are Dryad (11) or PANGAEA (4) deposits with the
# DOI as seriesId, and they took 16 of the first 61 hits as DOI-less records (probed
# 2026-10-05). Other seriesIds (urn:uuid:...) are not DOIs and are left alone.
_SERIES_DOI = re.compile(r"(?:doi:|https?://(?:dx\.)?doi\.org/)(10\.\d{4,9}/\S+)", re.IGNORECASE)
_DATA_FL = "identifier,fileName,size,checksum,checksumAlgorithm"
# Latest version only, as DataONE's own search UI does (MetacatUI ``Search.js``
# excludes ``obsoletedBy:*``): every update leaves the old version indexed, and
# 108,568 of 110,671 live "salmon" hits were superseded copies (2026-10-01).
_SEARCH_FILTER = " AND formatType:METADATA AND -obsoletedBy:*"
# Fields read as text and as lists of text; ``size`` is the one number.
_TEXT_FIELDS = (
    "seriesId",
    "title",
    "author",
    "dateUploaded",
    "datePublished",
    "dateModified",
    "fileName",
    "checksum",
    "checksumAlgorithm",
)
_TEXT_LIST_FIELDS = ("origin", "resourceMap")


def _escape_lucene(value: str) -> str:
    """Backslash-escape Lucene/Solr special characters in a user-supplied string.

    This prevents a caller-controlled value from restructuring a boolean query
    when the escaped value is interpolated into a Solr ``q`` expression.
    """
    out: list[str] = []
    for ch in value:
        if ch in _LUCENE_SPECIALS:
            out.append("\\")
        out.append(ch)
    return "".join(out)


def _query_syntax(query: str) -> str:
    """``query`` as the inside of the search's ``(...)`` group, keeping its parentheses
    and double-quoted phrases when they form one balanced group, else escaped flat.

    DataONE is a ``boolean_query`` source, so the router sends it the ontology expansion
    ``(q) AND ("a" OR "b")``; escaping it flat turned the group and the phrases into
    literal tokens. Every other Lucene special is still escaped outside a phrase, and a
    backslash is literal inside one too, so no input can escape a quote. A query that
    would close the outer group early, leave a phrase or group open, or hold an empty
    one (a Solr parse error) is escaped flat, as every query was before."""
    out: list[str] = []
    groups: list[bool] = []  # one per open group: whether it holds anything yet
    quoted = filled = False  # in a phrase; whether the phrase holds anything yet
    for ch in query:
        if ch == '"':
            if quoted and not filled:
                return _escape_lucene(query)  # an empty phrase
            quoted, filled = not quoted, False
        elif quoted:
            filled = filled or not ch.isspace()
            if ch == "\\":
                out.append("\\")
        elif ch == "(":
            groups.append(False)
        elif ch == ")":
            if not groups or not groups.pop():
                return _escape_lucene(query)  # closes the outer group, or an empty group
        elif ch in _LUCENE_SPECIALS:
            out.append("\\")
        out.append(ch)
        if groups and ch != "(" and not ch.isspace():
            groups[-1] = True
    if groups or quoted:
        return _escape_lucene(query)
    return "".join(out)


def _is_doc(doc: object) -> bool:
    """A non-empty identifier, and every other field the readers use has the type they
    read it as (absent is fine)."""
    if not (isinstance(doc, dict) and isinstance(doc.get("identifier"), str) and doc["identifier"]):
        return False
    lists = [doc.get(k) for k in _TEXT_LIST_FIELDS]
    size = doc.get("size")
    return (
        all(isinstance(doc.get(k), str | None) for k in _TEXT_FIELDS)
        and all(
            v is None or (isinstance(v, list) and all(isinstance(x, str) for x in v)) for v in lists
        )
        and (size is None or type(size) is int)
    )


def _check_solr(body: dict) -> None:
    resp = body.get("response")
    docs = resp.get("docs") if isinstance(resp, dict) else None
    found = resp.get("numFound") if isinstance(resp, dict) else None
    if not (isinstance(docs, list) and all(_is_doc(d) for d in docs) and type(found) is int):
        raise _http.UpstreamEnvelopeError(f"no DataONE result list in {body!r:.200}")


def _creators(doc: dict) -> list[Creator]:
    # A blank name names no one: an origin of only blank names falls back to the author.
    named = [o for o in doc.get("origin") or [] if o.strip()]
    if named:
        return [Creator(name=o) for o in named]
    author = doc.get("author")
    return [Creator(name=author)] if author and author.strip() else []


def _normalize(doc: dict) -> DataResource:
    pid = doc["identifier"]
    series = _SERIES_DOI.fullmatch(str(doc.get("seriesId")))  # None reads "None"
    doi = pid[4:] if pid[:4].lower() == "doi:" else series[1] if series else None
    return DataResource(
        id=f"dataone:{pid}",
        source="dataone",
        kind="dataset",
        title=doc.get("title") or "",
        creators=_creators(doc),
        year=year_from(doc.get("datePublished"), doc.get("dateUploaded")),
        last_updated=doc.get("dateModified"),
        doi=doi,
    )


async def _solr(
    client: httpx.AsyncClient, query: str, *, rows: int, fl: str, start: int = 0
) -> tuple[int, list[dict]]:
    body = await _http.request_json(
        client,
        _GET,
        SOLR,
        service="DataONE search",
        params={"q": query, "fl": fl, "rows": str(rows), "start": str(start), "wt": "json"},
        headers=_ACCEPT_JSON,
        expect=dict,
        check=_check_solr,
    )
    return body["response"]["numFound"], body["response"]["docs"]


async def search(
    client: httpx.AsyncClient, query: str, *, size: int = DEFAULT_SIZE, offset: int = 0
) -> tuple[int, list[DataResource]]:
    capped = min(size, MAX_SIZE)
    q = f"({_query_syntax(query)}){_SEARCH_FILTER}"
    total, docs = await _solr(client, q, rows=capped, start=offset, fl=_SEARCH_FL)
    return total, [compact(_normalize(d)) for d in docs]


def _first_url(xml_text: str, pid: str) -> str:
    """First non-blank <url> in a DataONE ObjectLocationList (namespace-agnostic). The
    list holds one <url> per replica, so a blank one is passed over for the next. The
    schema requires a location in every list, and a CN with none for an object answers
    404, so a body with no URL to read is upstream trouble naming ``pid``. Read as None,
    it was "not locatable" and the file left the manifest with nothing said."""
    try:
        root = ET.fromstring(xml_text)
    except (ET.ParseError, DefusedXmlException) as exc:
        # a DOCTYPE/entity payload is 'unparseable' too; defusedxml raises a
        # ValueError subclass for it, which ParseError alone would let escape
        raise _unreadable_locator(pid, f"not XML ({exc})") from exc
    for el in root.iter():
        if (el.tag == "url" or el.tag.endswith("}url")) and el.text and el.text.strip():
            return el.text.strip()
    raise _unreadable_locator(pid, "no <url>")


def _unreadable_locator(pid: str, why: str) -> UpstreamUnavailableError:
    return UpstreamUnavailableError(
        f"DataONE resolve answered an object location list for {pid!r} with {why}"
    )


async def _object_url(client: httpx.AsyncClient, pid: str) -> str | None:
    """Resolve a data PID to a Member-Node byte url. CN ``/cn/v2/resolve/`` answers
    303 with the MN url in the ``Location`` header (its body also carries the
    ObjectLocationList). We must NOT follow the redirect — the client follows by
    default and would download the object *bytes* instead of the locator, then fail
    to parse them as XML. A 404 means the object is not locatable → skip it;
    transport/5xx errors surface via the taxonomy (with retries), never a
    silently-truncated manifest."""
    url = RESOLVE.format(pid=quote(pid, safe=_SEGMENT_SAFE))
    # follow_redirects=None reads as "don't follow" in _http and httpx alike, and a
    # pragma inside a call is not honoured, so the call is exempt whole. Its arguments
    # are pinned by tests: False by test_object_url_303_returns_location_without_following,
    # the 404 answer by test_object_url_404_returns_none, the service name by
    # test_errors_name_the_dataone_service_and_object.
    # pragma: no mutate start
    resp = await _http.request_with_retry(
        client,
        _GET,
        url,
        service="DataONE resolve",
        not_found_returns=None,
        follow_redirects=False,
    )
    # pragma: no mutate end
    if resp is None:  # 404 → object not locatable
        return None
    # Header names are case-insensitive, so a spelling mutant reads the same header.
    location = resp.headers.get("location")  # pragma: no mutate
    if location:  # 303 redirect (live CN behavior)
        return location
    return _first_url(resp.text, pid)  # 200 ObjectLocationList body (legacy / non-redirect)


async def _file_entry(client: httpx.AsyncClient, doc: dict) -> FileEntry | None:
    pid = doc["identifier"]
    url = await _object_url(client, pid)
    if not url:
        return None
    algo, cs = doc.get("checksumAlgorithm"), doc.get("checksum")
    # DataONE reports both "SHA256" and hyphenated "SHA-256"; strip the hyphen so
    # the algo is a valid hashlib name (matches dryad.py) — else fetch.py silently
    # skips verification (unknown algo → no hasher).
    checksum = f"{algo.lower().replace('-', '')}:{cs}" if algo and cs else None
    return FileEntry(
        name=doc.get("fileName") or pid,
        url=url,
        size=doc.get("size"),
        checksum=checksum,
        source="dataone",
    )


async def _package_data_docs(client: httpx.AsyncClient, q: str) -> tuple[list[dict], str | None]:
    """Every data object in a package, paged ``MAX_SIZE`` rows at a time until
    ``numFound``, and the note for ``truncated["files"]`` when they are not all of them
    (None when they are). One unpaged ``rows=50`` query silently dropped the rest of a
    larger package. Bounded by ``MANIFEST_CAP`` (each object costs a CN resolve
    round-trip); the cut is logged AND returned, as ``omics`` does for a BioProject's
    runs. Logged alone, a cut manifest read as the whole package."""
    docs: list[dict] = []
    start = 0
    while True:
        total, page = await _solr(client, q, rows=MAX_SIZE, start=start, fl=_DATA_FL)
        docs.extend(page)
        start += len(page)
        if not page or start >= total:
            return docs, None
        if len(docs) >= MANIFEST_CAP:
            logger.warning(
                "DataONE package %s holds %d data objects; attaching the first %d",
                q,
                total,
                MANIFEST_CAP,
            )
            return docs[:MANIFEST_CAP], (
                f"first {MANIFEST_CAP} of {total} data objects in the package"
            )


async def resolve(client: httpx.AsyncClient, resource_id: str) -> DataResource:
    pid = local_id(resource_id, "dataone")
    _escaped_pid = _escape_lucene(pid)
    _total, docs = await _solr(client, f'identifier:"{_escaped_pid}"', rows=1, fl=_RESOLVE_FL)
    if not docs:
        raise NotFoundError(f"DataONE has no object {pid!r}")
    resource = _normalize(docs[0])
    rmaps = docs[0].get("resourceMap")
    rmap = rmaps[0] if rmaps else None
    if not rmap:
        return resource  # metadata-only package
    _escaped_rmap = _escape_lucene(rmap)
    data_docs, cut = await _package_data_docs(
        client, f'resourceMap:"{_escaped_rmap}" AND formatType:DATA'
    )
    entries = await _locate_all(client, data_docs)
    files = [e for e in entries if e is not None]
    if cut is None:
        return resource.model_copy(update={"files": files})
    truncated = {**resource.truncated, "files": cut}
    return resource.model_copy(update={"files": files, "truncated": truncated})


async def _locate_all(client: httpx.AsyncClient, data_docs: list[dict]) -> list[FileEntry | None]:
    """One ``_file_entry`` per data doc, in order. The first failure cancels the rest
    and is raised once they have stopped: ``gather`` alone raises it and leaves every
    other locator of the package running (up to ``MANIFEST_CAP`` CN round-trips spending
    the CN rate budget) on a client its caller may already have closed."""
    tasks = [asyncio.ensure_future(_file_entry(client, d)) for d in data_docs]
    try:
        return list(await asyncio.gather(*tasks))
    except BaseException:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise
