"""OpenAIRE Graph API literature backend.

Discovery via the Graph API ``researchProducts`` endpoint (type=publication).
Resolve re-fetches the single entity and queries the ScholeXplorer Scholix API
(via ``scholix``) by the publication's DOI for data links, and adds the accessions
Europe PMC mines from its text (``europepmc``) when idconv finds its PMID. Paper→dataset link
yield is best-effort: most OpenAIRE link edges from a paper are citations, which
``scholix`` drops; the primary value here is broad publication discovery.
"""

from __future__ import annotations

import re
import urllib.parse
from collections.abc import Mapping

import httpx

from data_aggregator_mcp import _http, europepmc, fulltext, idconv, scholix
from data_aggregator_mcp.errors import NotFoundError, ValidationError
from data_aggregator_mcp.models import Creator, DataResource, normalize_access

DEFAULT_SIZE = 10
MAX_SIZE = 50
# v1 answers HTTP 405 "No static resource v1/researchProducts." on every path since
# 2026-11-25 (nightly-live, issue #371); v2 serves the same envelope, record fields,
# 10,000-record window and 4-operator limit (probed live 2026-12-10).
BASE_URL = "https://api.openaire.eu/graph/v2/researchProducts"
# The search answers HTTP 400 "Too many logical operators found. Max allowed is 4" past
# four upper-case AND/OR/NOT words outside quotes (probed live 2026-10-04). The router
# sends this backend a shortened ontology expansion that fits (_ontology.within_operator_limit).
MAX_OPERATORS = 4
# The search serves a page only while page * pageSize <= 10,000: page 201 of 50 answers
# HTTP 400 "Page * pageSize must be less than or equal to 10000" (live 2026-10-17), which
# was retried and read as an outage on every page past the window.
_WINDOW = 10_000
_GET = "GET"
_ESCAPE_ALL = ""  # quote(safe=...): an id is one path segment, so even "/" is escaped
# ... but quote() leaves "." alone, and a URL path drops these two segments (RFC 3986
# 5.2.4; httpx does): "openaire:." asked the search endpoint and "openaire:.." /graph/v2,
# and their answers failed the record check as an OpenAIRE outage. No record id is one.
_DOT_SEGMENTS = frozenset({".", ".."})

# A tag is read as an HTML tokenizer reads one: it opens with "<" then a letter ("<i>",
# "</jats:p>"), "<!" or "<?" (a comment, a declaration), and runs to the first ">", any
# "<" inside included (``<a<b>`` is one tag). "p < 0.05" and "x<0.5" open nothing:
# `<[^>]+>` took everything from such a "<" to the next ">" as one tag. A body that
# stopped at "<" instead left an open with no close behind ("<a" of "<a<b>b>"), and the
# space its stripped neighbour left joined it to the next ">" as a new tag ("<a b>").
# Here an open that is not stripped has no ">" after it at all, so nothing it leaves can
# close: stripping twice changes nothing.
_TAG = re.compile(r"<(?:/?[A-Za-z]|[!?])[^>]*>")
_WS = re.compile(r"\s+")

# The Graph API's four research-product types, each also a DataResource kind. Search
# asks for publications only, but the entity endpoint serves every type.
_KINDS = frozenset({"publication", "dataset", "software", "other"})

# Every field ``_normalize_openaire`` reads, at the type it reads it as. Each may be
# absent or null (OpenAIRE writes an empty list as null), except the record's ``id``.
_RECORD_FIELDS = {
    "mainTitle": str,
    "publicationDate": str,
    "type": str,
    "authors": list,
    "descriptions": list,
    "pids": list,
    "instances": list,
    "subjects": list,
    "bestAccessRight": dict,
}
_AUTHOR_FIELDS = {"fullName": str}
_PID_FIELDS = {"scheme": str, "value": str}
_INSTANCE_FIELDS = {"pids": list, "license": str}
_SUBJECT_FIELDS = {"subject": dict}
_VALUE_FIELDS = {"value": str}
_ACCESS_FIELDS = {"label": str}


def _strip_tags(text: str) -> str:
    # Nothing after the last ">" can be a tag, so the pattern runs only up to it: there,
    # every open finds its ">" at the first it meets and each scan ends at one, where over
    # the whole text each unclosed "<a" of "<a<a<a..." scanned to the end (quadratic).
    closed = text.rfind(">") + 1
    return _WS.sub(" ", _TAG.sub(" ", text[:closed]) + text[closed:]).strip()


def _typed(item: object, kinds: Mapping[str, type]) -> bool:
    return isinstance(item, dict) and all(
        item.get(k) is None or isinstance(item[k], t) for k, t in kinds.items()
    )


def _pids_typed(pids: list | None) -> bool:
    return all(_typed(p, _PID_FIELDS) for p in pids or [])


def _is_record(record: object) -> bool:
    """A non-empty ``id``, and every field ``_normalize_openaire`` reads at its type."""
    if not (isinstance(record, dict) and _typed(record, _RECORD_FIELDS)):
        return False
    rid = record.get("id")
    return (
        isinstance(rid, str)
        and rid != ""
        and all(_typed(a, _AUTHOR_FIELDS) for a in record.get("authors") or [])
        and all(d is None or isinstance(d, str) for d in record.get("descriptions") or [])
        and _pids_typed(record.get("pids"))
        and all(
            _typed(i, _INSTANCE_FIELDS) and _pids_typed(i.get("pids"))
            for i in record.get("instances") or []
        )
        and all(
            _typed(s, _SUBJECT_FIELDS) and _typed(s.get("subject") or {}, _VALUE_FIELDS)
            for s in record.get("subjects") or []
        )
        and _typed(record.get("bestAccessRight") or {}, _ACCESS_FIELDS)
    )


def _check_record(body: dict) -> None:
    if not _is_record(body):
        raise _http.UpstreamEnvelopeError(f"no OpenAIRE record in {body!r:.200}")


def _check_page(body: dict) -> None:
    """The hit count and result list every search answer carries: no match is
    ``numFound`` 0 and ``results: []``, and a page past the last is ``results: []``. A
    negative count is no count: it reached the caller as the search's total."""
    header, results = body.get("header"), body.get("results")
    if not (
        isinstance(header, dict)
        and type(header.get("numFound")) is int
        and header["numFound"] >= 0
        and isinstance(results, list)
        and all(_is_record(r) for r in results)
    ):
        raise _http.UpstreamEnvelopeError(f"no OpenAIRE result list in {body!r:.200}")


def _doi_of(record: dict) -> str | None:
    def _scan(pids: list[dict] | None) -> str | None:
        for p in pids or []:
            scheme = p.get("scheme")
            if isinstance(scheme, str) and scheme.lower() == "doi" and p.get("value"):
                return p["value"]
        return None

    return _scan(record.get("pids")) or next(
        (d for inst in (record.get("instances") or []) if (d := _scan(inst.get("pids")))),
        None,
    )


def _access_of(record: dict) -> str | None:
    label = ((record.get("bestAccessRight") or {}).get("label")) or None
    return normalize_access(label)


def _license_of(record: dict) -> str | None:
    for inst in record.get("instances") or []:
        lic = (inst.get("license") or "").strip()
        if lic:
            return lic
    return None


def _kind_of(record: dict) -> str:
    kind = record.get("type")
    return kind if kind in _KINDS else "other"


def _year_of(record: dict) -> int | None:
    """The year ``publicationDate`` ("2012-03-30") starts with. ``isdecimal`` is what
    ``int`` reads; ``isdigit`` also passes superscripts ("²⁰¹²") that ``int`` refuses, and
    that ``ValueError`` failed the whole search page the record was on."""
    head = (record.get("publicationDate") or "")[:4]
    return int(head) if len(head) == 4 and head.isdecimal() else None


def _description_of(record: dict) -> str | None:
    """The first description with text once its markup is stripped. A null, empty or
    markup-only first entry is no description, not "" and not a reason to stop looking."""
    for text in record.get("descriptions") or []:
        if text and (stripped := _strip_tags(text)):
            return stripped
    return None


def _normalize_openaire(record: dict) -> DataResource:
    return DataResource(
        id=f"openaire:{record['id']}",
        source="openaire",
        kind=_kind_of(record),
        title=record.get("mainTitle") or "",
        creators=[
            Creator(name=a["fullName"]) for a in (record.get("authors") or []) if a.get("fullName")
        ],
        year=_year_of(record),
        description=_description_of(record),
        doi=_doi_of(record),
        subjects=[
            s["subject"]["value"]
            for s in (record.get("subjects") or [])
            if (s.get("subject") or {}).get("value")
        ],
        license=_license_of(record),
        access=_access_of(record),
    )


async def search(
    client: httpx.AsyncClient,
    query: str,
    *,
    size: int = DEFAULT_SIZE,
    offset: int = 0,
) -> tuple[int, list[DataResource]]:
    # A page of no records has no page number (size 0 divided by zero below), and
    # OpenAIRE numbers pages from 1 (a negative offset asked for page 0 or less).
    if size < 1 or offset < 0:
        raise ValidationError(
            f"OpenAIRE search needs a page size of at least 1 and an offset of at least 0, "
            f"got size {size} and offset {offset}"
        )
    capped = min(size, MAX_SIZE)
    page = offset // capped + 1
    if page * capped > _WINDOW:
        raise ValidationError(
            f"OpenAIRE serves only the first {_WINDOW} records of a search; the page holding "
            f"offset {offset} ends past them, so narrow the query"
        )
    params: dict[str, str | int] = {"search": query, "type": "publication", "pageSize": capped}
    if offset:  # only when paging past page 1, so offset=0 request stays byte-identical
        params["page"] = page
    data = await _http.request_json(
        client,
        _GET,
        BASE_URL,
        service="OpenAIRE",
        params=params,
        expect=dict,
        check=_check_page,
    )
    results = data["results"][offset % capped :]
    return data["header"]["numFound"], [_normalize_openaire(r) for r in results]


async def resolve(client: httpx.AsyncClient, resource_id: str) -> DataResource:
    """Resolve ``openaire:<internal id>`` to a full record + Scholix data links."""
    prefix, _, oid = resource_id.partition(":")
    if prefix != "openaire" or not oid or oid in _DOT_SEGMENTS:
        raise NotFoundError(f"unroutable openaire id {resource_id!r}")
    record = await _http.request_json(
        client,
        _GET,
        f"{BASE_URL}/{urllib.parse.quote(oid, safe=_ESCAPE_ALL)}",
        service="OpenAIRE",
        expect=dict,
        check=_check_record,
    )
    resource = _normalize_openaire(record)
    links, links_error = await scholix.links_for(client, resource.doi)
    ids, ids_error = await idconv.identifiers_for(client, resource.doi)
    mined, mined_cut, mined_error = await europepmc.mined_links(
        client, pmid=ids.get("pmid"), pmcid=ids.get("pmcid")
    )
    links = europepmc.merge(links, mined)
    ft = await fulltext.find(client, pmcid=ids.get("pmcid"), doi=resource.doi)
    update: dict = {}
    # Each failed lookup is recorded, so the router does not cache a degraded record.
    errors = {**resource.errors}
    if ids:
        update["identifiers"] = ids
    if links:
        update["links"] = links
    if mined_cut:
        update["truncated"] = {"links": mined_cut}
    links_errors = "; ".join(e for e in (links_error, mined_error) if e)
    if links_errors:
        errors["links"] = links_errors
    if ids_error:
        errors["identifiers"] = ids_error
    if ft.error:
        errors["files"] = ft.error
    if errors != resource.errors:
        update["errors"] = errors
    if ft.file is not None:
        update["files"] = [ft.file]
    if resource.access is None and ft.access:
        update["access"] = ft.access
    if resource.license is None and ft.license:
        update["license"] = ft.license
    if update:
        resource = resource.model_copy(update=update)
    return resource
