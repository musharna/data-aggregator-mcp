"""BioStudies (EBI) — functional-genomics studies, including the ArrayExpress collection.

EBI's counterpart to GEO, and until now reachable only indirectly via OmicsDI.
Free-text search spans every collection (ArrayExpress, BioImages, S-EPMC
supplementary sets); ``collection=`` narrows to one.

Three properties earn this source its keep beyond raw coverage:

* **Cross-references feed `relate`.** A study's ``links`` carry sibling accessions
  (GEO ``GSE…``, ENA ``PRJ…``), which we surface in ``accessions`` — so an
  ArrayExpress record connects to the GEO record the router already indexes, with
  the literal shared value as evidence.
* **Publications carry a DOI**, wired into ``doi`` for the paper<->data bridge and
  for cross-source DOI dedup.
* **Files are enumerable**, nested arbitrarily deep in ``section.subsections`` —
  or, for large studies (BioImage Archive, big ArrayExpress deposits), in external
  "File List" JSON documents a subsection names by attribute. resolve() reads every
  such list; skipping them resolved S-BIAD144 to 0 of its 223 public files.

FETCH IS UNVERIFIED. The API exposes no md5/sha256 for study files (checked
against the live payload 2026-07-21), so ``FileEntry.checksum`` is None and the
catalog says so. `fetch` still streams and still fails loud on an HTML error body;
it just cannot make the integrity claim that Zenodo/ENA fetches make.

Total counts are ESTIMATES on the cross-collection search: the API returns
``isTotalHitsExact: false`` there (consecutive pages reported 1549 then 1550), and
true only within a single collection. We pass the number through as given rather
than implying a precision the source does not have. kind="study", except an ``S-EPMC``
record, which is Europe PMC's import of a paper (title, abstract, supplementary files):
kind="publication".
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import quote

import httpx

from data_aggregator_mcp import _http
from data_aggregator_mcp._relevance import with_plurals
from data_aggregator_mcp.errors import NotFoundError, UpstreamUnavailableError
from data_aggregator_mcp.models import DataResource, FileEntry, Link, Metrics, compact, local_id

SEARCH = "https://www.ebi.ac.uk/biostudies/api/v1/search"
COLLECTION_SEARCH = "https://www.ebi.ac.uk/biostudies/api/v1/{collection}/search"
STUDY = "https://www.ebi.ac.uk/biostudies/api/v1/studies/{acc}"
_FILES = "https://www.ebi.ac.uk/biostudies/files/{acc}/{path}"
_LANDING = "https://www.ebi.ac.uk/biostudies/studies/{acc}"
PREFIXES = {"biostudies"}
# BioStudies accessions: E-MTAB-12595, E-GEOD-30436, S-EPMC9542112, S-BSST123.
# Also guards resolve's user-supplied id from path traversal before it hits a URL.
_ACC_RE = re.compile(r"^[A-Za-z0-9-]{1,40}\Z")
DEFAULT_SIZE = 10
MAX_SIZE = 100
# Matches words exactly, so search sends each word with its plural (``plurals``): "snow leopard"
# 3,294 hits, "snow leopards" 2,875, "snow (leopard OR leopards)" 3,357 (probed
# 2026-10-05).
QUERY_PLURALS = True
MAX_RETRIES = 2
_ACCEPT_JSON = {"Accept": "application/json"}
#: Runaway guard on external file lists read per study (one request each). Real studies
#: name a handful; past this, resolve raises rather than return a partial manifest.
_MAX_FILE_LISTS = 1000

#: Cross-reference link types worth promoting into ``accessions`` so ``relate``
#: and dedup can see them. Anything else stays out — a bad accession is worse
#: than a missing one, because relate reports it as hard evidence.
_XREF_TYPES = {"geo", "ena", "arrayexpress", "pride", "biostudies", "sra", "bioproject"}

#: Attribute names carrying a publication DOI, lowercased for lookup.
_DOI_KEYS = {"doi"}

# ASCII digits only: ``str.isdigit`` also passes superscripts ("²⁰²⁰", which ``int``
# refuses) and other scripts' digits ("١٢٣٤", which ``int`` reads as 1234).
_YEAR_RE = re.compile(r"[0-9]{4}")
_PMID_RE = re.compile(r"[0-9]+")


def _count(value: object) -> int | None:
    """A size or count from the JSON: an int that is not negative, else None. A JSON
    ``true`` is a Python ``bool``, which ``isinstance(value, int)`` also accepts."""
    return value if type(value) is int and value >= 0 else None


def _year(date: str) -> int | None:
    """The year an ISO date starts with (four ASCII digits), or None."""
    m = _YEAR_RE.match(date)
    return int(m.group()) if m else None


def _attrs(node: dict[str, Any]) -> dict[str, str]:
    """Flatten an ``attributes`` list into a name->value dict (last wins)."""
    out: dict[str, str] = {}
    for a in node.get("attributes") or []:
        if isinstance(a, dict) and a.get("name"):
            out[str(a["name"])] = str(a.get("value") or "")
    return out


def _iter_subsections(node: Any) -> Any:
    """Yield every subsection dict, at any depth.

    BioStudies nests ``subsections`` arbitrarily and sometimes wraps them in
    lists-of-lists, so a flat scan of section.subsections misses most of them.

    Walked with an explicit stack, in document order (a node, then its subsections):
    one Python frame per level overflowed the interpreter's stack on a study nested
    1,500 deep, and the depth is the payload's to choose.
    """
    stack: list[Any] = [node]
    while stack:
        cur = stack.pop()
        if isinstance(cur, list):
            stack.extend(reversed(cur))
        elif isinstance(cur, dict):
            yield cur
            stack.append(cur.get("subsections") or [])


def _file_lists(section: dict[str, Any]) -> list[str]:
    """Names of the external file lists the study's subsections point at, in order.

    A subsection carries ``{"name": "File List", "value": "<list>.json"}`` instead of
    inline ``files``; the list itself is a JSON array of file rows served next to the
    study's files.
    """
    out: list[str] = []
    for node in _iter_subsections(section):
        for a in node.get("attributes") or []:
            if not isinstance(a, dict) or str(a.get("name")).strip().lower() != "file list":
                continue
            value = str(a.get("value") or "").strip()
            if value and value not in out:
                out.append(value)
    return out


def _collect_files(
    section: dict[str, Any], acc: str, listed: list[Any] | None = None
) -> list[FileEntry]:
    """Walk the section tree and flatten every file entry, then the rows of any
    external file lists (``listed``, already fetched by resolve).

    ``files`` is frequently a list OF LISTS, and lives on nested subsections
    rather than the top-level section.
    """
    out: list[FileEntry] = []
    seen: set[str] = set()
    groups: list[Any] = [node.get("files") or [] for node in _iter_subsections(section)]
    groups.append(listed or [])
    for raw in groups:
        stack: list[Any] = [raw]
        while stack:
            cur = stack.pop()
            if isinstance(cur, list):
                stack.extend(cur)
                continue
            if not isinstance(cur, dict):
                continue
            path = cur.get("path") or cur.get("name")
            if not path or path in seen:
                continue
            seen.add(str(path))
            out.append(
                FileEntry(
                    name=str(path),
                    size=_count(cur.get("size")),
                    # Escaped as the file-list fetch is: a space made the URL invalid,
                    # and '#', '?' or '%' in a name requested a different path.
                    url=_FILES.format(acc=acc, path=quote(str(path))),
                    # No checksum: the payload has none (see module docstring). Leaving
                    # it unset is what keeps fetch honest about the guarantee.
                    source="biostudies",
                )
            )
    return out


def _publication(section: dict[str, Any]) -> tuple[str | None, str | None]:
    """Return (doi, pmid) from the Publication subsection, if present."""
    doi = pmid = None
    for node in _iter_subsections(section):
        if str(node.get("type")).lower() != "publication":
            continue
        attrs = _attrs(node)
        for key, val in attrs.items():
            low = key.lower()
            if low in _DOI_KEYS and val and not doi:
                doi = val
            elif low in {"pmid", "pubmed", "pubmedid"} and val and not pmid:
                pmid = val
        # The Publication subsection's own accno is often the PMID.
        accno = node.get("accno")
        if not pmid and accno and _PMID_RE.fullmatch(str(accno)):
            pmid = str(accno)
    return doi, pmid


def _xrefs(section: dict[str, Any]) -> list[tuple[str, str]]:
    """Return (type, accession) pairs from the section's links, at any nesting."""
    out: list[tuple[str, str]] = []
    stack: list[Any] = [section.get("links") or []]
    while stack:
        cur = stack.pop()
        if isinstance(cur, list):
            stack.extend(cur)
            continue
        if not isinstance(cur, dict):
            continue
        url = cur.get("url")
        if not url:
            continue
        ltype = str(_attrs(cur).get("Type")).strip().lower()
        if ltype in _XREF_TYPES:
            out.append((ltype, str(url)))
    return out


def _leaves(raw: Any) -> Any:
    """Every item of ``raw`` that is not a list, through lists of lists, as the file and
    link walks above reach them (order aside)."""
    stack: list[Any] = [raw]
    while stack:
        cur = stack.pop()
        if isinstance(cur, list):
            stack.extend(cur)
        else:
            yield cur


def _readable_node(node: dict[str, Any]) -> bool:
    """``_attrs`` iterates ``attributes``; absent or null is no attributes."""
    return node.get("attributes") is None or isinstance(node.get("attributes"), list)


def _readable_files(raw: Any) -> bool:
    """``_collect_files`` skips what is not an object, and keys a file by its path or
    name: each must be text (a list or an object is not even hashable)."""
    return all(
        not isinstance(f, dict)
        or all(f.get(k) is None or isinstance(f.get(k), str) for k in ("path", "name"))
        for f in _leaves(raw)
    )


def _names_a_record(value: object) -> bool:
    """An accession that names a record: without one it was read as ``biostudies:``."""
    return isinstance(value, str) and bool(value.strip())


def _check_study(body: dict[str, Any]) -> None:
    """A study named by its accession, that the walks can read: a section that is an
    object (or absent), and on it, every subsection and every link, ``attributes`` that is
    a list and files keyed by text. Items of a list that are not objects are skipped by
    the walks, by design."""
    section = body.get("section")
    ok = (
        _names_a_record(body.get("accno"))
        and _readable_node(body)
        and (section is None or isinstance(section, dict))
    )
    if ok and section:
        ok = all(
            _readable_node(node) and _readable_files(node.get("files"))
            for node in _iter_subsections(section)
        ) and all(
            not isinstance(link, dict) or _readable_node(link)
            for link in _leaves(section.get("links"))
        )
    if not ok:
        raise _http.UpstreamEnvelopeError(f"no BioStudies study in {body!r:.200}")


def _check_file_list(rows: list[Any]) -> None:
    if not _readable_files(rows):
        raise _http.UpstreamEnvelopeError(f"no BioStudies file rows in {rows!r:.200}")


def _check_hits(body: dict[str, Any]) -> None:
    """Hits that are not objects are skipped, but ``hits`` itself is the list, and a hit
    names its record by its accession. An empty page is ``"hits": []``: a body with no
    hit list (absent or null) is not a page, and read as one it was a ``totalHits``
    beside no rows."""
    hits = body.get("hits")
    if not (
        isinstance(hits, list)
        and all(not isinstance(h, dict) or _names_a_record(h.get("accession")) for h in hits)
    ):
        raise _http.UpstreamEnvelopeError(f"no BioStudies hit list in {body!r:.200}")


def _kind(acc: str) -> str:
    """An ``S-EPMC`` accession is Europe PMC's import of a paper: its record holds the
    paper's title and abstract (``DataSource: Europe PMC``) and its supplementary files.
    Read as studies, they filled 16 of the 50 hits on page 1 of "snow leopard" as data,
    ahead of the deposits a search for data wants (2026-10-07); every other collection
    (ArrayExpress, BioImages, S-BSST submissions) holds studies."""
    return "publication" if acc.startswith("S-EPMC") else "study"


def _normalize_hit(hit: dict[str, Any]) -> DataResource:
    """Build a compact record from a search hit (no detail call)."""
    acc = str(hit.get("accession") or "")
    release = str(hit.get("release_date") or "")
    year = _year(release)
    views = _count(hit.get("views"))
    return DataResource(
        id=f"biostudies:{acc}",
        source="biostudies",
        kind=_kind(acc),
        title=str(hit.get("title") or acc),
        year=year,
        accessions=[acc] if acc else [],
        last_updated=release or None,
        links=[Link(rel="landing_page", target_id=_LANDING.format(acc=acc))],
        metrics=None if views is None else Metrics(views=views),
    )


def _normalize_study(body: dict[str, Any], listed: list[Any] | None = None) -> DataResource:
    """Build the full record from a study detail payload; ``listed`` holds the rows of
    its external file lists (see ``_file_lists``)."""
    acc = str(body.get("accno") or "")
    top = _attrs(body)
    section = body.get("section") or {}
    sec = _attrs(section)

    title = sec.get("Title") or top.get("Title") or acc
    release = top.get("ReleaseDate") or ""
    year = _year(release)
    organism = [o for o in [sec.get("Organism")] if o]
    collection = top.get("AttachTo")
    study_type = sec.get("Study type")

    doi, pmid = _publication(section)
    identifiers: dict[str, str] = {}
    if pmid:
        identifiers["pmid"] = pmid

    accessions = [acc] if acc else []
    links = [Link(rel="landing_page", target_id=_LANDING.format(acc=acc))]
    for ltype, value in _xrefs(section):
        if value not in accessions:
            accessions.append(value)
        identifiers.setdefault(ltype, value)
    if doi:
        links.append(Link(rel="described_in", target_id=doi))

    subjects = [s for s in (collection, study_type) if s]

    return DataResource(
        id=f"biostudies:{acc}",
        source="biostudies",
        kind=_kind(acc),
        title=title,
        year=year,
        description=sec.get("Description") or None,
        doi=doi,
        identifiers=identifiers,
        accessions=accessions,
        organism=organism,
        subjects=subjects,
        access="open",  # the search API only surfaces isPublic records
        last_updated=release or None,
        files=_collect_files(section, acc, listed),
        links=links,
    )


async def _get_json(
    client: httpx.AsyncClient,
    url: str,
    *,
    service: str,
    expect: type | tuple[type, ...],
    **kwargs: Any,
) -> Any:
    """GET ``url`` as JSON with this source's retry budget and ``_http``'s timeout."""
    # httpx upper-cases the method, so "get" would send the same request.
    method = "GET"  # pragma: no mutate
    return await _http.request_json(
        client,
        method,
        url,
        service=service,
        expect=expect,
        headers=_ACCEPT_JSON,
        max_retries=MAX_RETRIES,
        **kwargs,
    )


async def search(
    client: httpx.AsyncClient,
    query: str,
    *,
    size: int = DEFAULT_SIZE,
    offset: int = 0,
    collection: str | None = None,
    plurals: bool = True,
) -> tuple[int, list[DataResource]]:
    capped = min(size, MAX_SIZE)
    # The API pages by 1-indexed page number, not row offset.
    page = (offset // capped) + 1 if capped else 1
    url = (
        COLLECTION_SEARCH.format(collection=collection)
        if collection and _ACC_RE.fullmatch(collection)
        else SEARCH
    )
    body = await _get_json(
        client,
        url,
        service="BioStudies search",
        params={
            "query": with_plurals(query) if plurals else query,
            "pageSize": capped,
            "page": page,
        },
        expect=dict,
        check=_check_hits,
    )
    hits = (body or {}).get("hits") or []
    # Page-boundary slice (see pagination spec): drop the first `offset % capped` rows
    # of the page holding `offset`, else a mid-page offset replays consumed rows.
    hits = hits[offset % capped :] if capped else hits
    recs = [compact(_normalize_hit(h)) for h in hits if isinstance(h, dict)]
    total = _count((body or {}).get("totalHits"))
    return (len(recs) if total is None else total), recs


async def resolve(client: httpx.AsyncClient, resource_id: str) -> DataResource:
    acc = local_id(resource_id, "biostudies", strip=True)
    if not _ACC_RE.fullmatch(acc):
        raise NotFoundError(f"malformed BioStudies id {resource_id!r}")
    try:
        body = await _get_json(
            client,
            STUDY.format(acc=acc),
            service="BioStudies resolve",
            expect=dict,
            check=_check_study,
        )
    except NotFoundError:
        raise NotFoundError(f"BioStudies has no study {acc}") from None
    return _normalize_study(body, await _read_file_lists(client, acc, body))


async def _read_file_lists(client: httpx.AsyncClient, acc: str, body: Any) -> list[Any]:
    """Fetch every external file list the study names; their rows, concatenated."""
    names = _file_lists((body or {}).get("section") or {}) if isinstance(body, dict) else []
    if len(names) > _MAX_FILE_LISTS:
        raise UpstreamUnavailableError(
            f"BioStudies {acc}: {len(names)} file lists, over the {_MAX_FILE_LISTS}-list "
            "guard; refusing to return a partial manifest"
        )
    rows: list[Any] = []
    for name in names:
        try:
            rows.extend(
                await _get_json(
                    client,
                    _FILES.format(acc=acc, path=quote(name)),
                    service="BioStudies file list",
                    expect=list,
                    check=_check_file_list,
                )
            )
        except NotFoundError:
            # The study names this list, so its absence is an upstream inconsistency;
            # dropping it would pass a partial manifest off as the whole study.
            raise UpstreamUnavailableError(
                f"BioStudies {acc}: file list {name!r} is referenced but returns 404"
            ) from None
    return rows
