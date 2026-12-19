"""CZ CELLxGENE Discover — single-cell datasets, native adapter.

Search/resolve over the public Discover *curation* REST API. The COLLECTION is the
resource unit (a collection carries one publication DOI and bundles N datasets, each
with H5AD/RDS download assets); modeling the collection avoids DOI-collapse under the
cross-source dedup, since every dataset in a collection shares `collection_doi`.

The curation API has NO server-side search, so `search` fetches the full collections
list (a bare JSON array; ~3 MB, no pagination) and filters client-side over each
collection's name/description/consortia/DOI plus its nested datasets' tissue/disease/
organism/assay ontology labels, keeping a collection whose text holds every term of the
query as the server reads one (`_relevance.query_terms`: hyphens and punctuation as
spaces, quoted phrases whole, no operators or stop words), each as a substring of the
text normalized the same way. `resolve` re-fetches the single collection and flattens
every dataset's assets into files[] (download URLs carry filesize but NO checksum →
unverified fetch, like DANDI/PDB). kind="dataset".
"""

from __future__ import annotations

import posixpath
import uuid
from collections.abc import Iterator
from itertools import islice
from typing import Any
from urllib.parse import urlsplit

import httpx

from data_aggregator_mcp import _http
from data_aggregator_mcp._relevance import _normalize as _normalize_words
from data_aggregator_mcp._relevance import holding_words, query_terms
from data_aggregator_mcp.errors import NotFoundError
from data_aggregator_mcp.models import (
    Creator,
    DataResource,
    FileEntry,
    Link,
    compact,
    local_id,
    year_from,
)

API = "https://api.cellxgene.cziscience.com/curation/v1"
_LANDING = "https://cellxgene.cziscience.com/collections/{id}"
PREFIXES = {"cellxgene"}
DEFAULT_SIZE = 10
MAX_SIZE = 50
MANIFEST_CAP = (
    200  # max files surfaced on resolve; huge atlas collections are truncated (documented)
)
_DESC_CAP = 500  # description length, the "…" of a cut one included
DEFAULT_TIMEOUT = 60.0  # the collections list is ~3 MB
MAX_RETRIES = 2
# A collection must hold every word of the query, so the router names this source when a
# multi-word search empties it: "tendon scRNA-seq" 0, "tendon single cell" 4 (2026-10-11).
REQUIRES_EVERY_WORD = True
# Its collections holding only some of the words are searched too, below those holding
# every one (``router._source_streams``); matched here, so asked for with some_words.
ANY_WORD_FILL = True
FILLS_IN_CODE = True

_ACCEPT_JSON = {"Accept": "application/json"}

# nested-dataset label fields rolled into the searchable blob + subjects[].
_LABEL_FIELDS = ("tissue", "disease", "assay")
# a collection's own text fields in the searchable blob.
_TEXT_FIELDS = ("name", "description", "doi")


def _labels(collection: dict, field: str) -> list[str]:
    """Unique ontology labels for `field` across a collection's nested datasets."""
    seen: list[str] = []
    for d in collection.get("datasets") or []:
        for term in d.get(field) or []:
            label = term.get("label") if isinstance(term, dict) else None
            if label and label not in seen:
                seen.append(label)
    return seen


def _subjects(collection: dict) -> list[str]:
    out: list[str] = []
    for field in _LABEL_FIELDS:
        for label in _labels(collection, field):
            if label not in out:
                out.append(label)
    return out


def _searchable(collection: dict) -> str:
    parts = [v for f in _TEXT_FIELDS if isinstance(v := collection.get(f), str)]
    parts += collection.get("consortia") or []
    parts += _labels(collection, "organism")
    parts += _subjects(collection)
    return _normalize_words(" ".join(parts))


def _creators(pm: dict) -> list[Creator]:
    out: list[Creator] = []
    for a in pm.get("authors") or []:
        if not isinstance(a, dict):
            continue
        name = a.get("name") or ", ".join(p for p in (a.get("family"), a.get("given")) if p)
        if name:
            out.append(Creator(name=name))
    return out


def _year(collection: dict, pm: dict) -> int | None:
    y = pm.get("published_year")
    # type() rather than isinstance(): bool is an int subclass, and `true` is no year.
    if type(y) is int:
        return y
    return year_from(collection.get("published_at"))


def _links(collection: dict, cid: str) -> list[Link]:
    out = [
        Link(
            rel="landing_page",
            target_id=collection.get("collection_url") or _LANDING.format(id=cid),
        )
    ]
    for link in collection.get("links") or []:
        url = link.get("link_url")
        if url:
            rel = str(link.get("link_type") or "").lower() or "related"
            out.append(Link(rel=rel, target_id=url))
    return out


def _truncate(text: str | None) -> str | None:
    """``text`` cut to ``_DESC_CAP`` characters, "…" included: a search hit is cut again
    at ``models.SEARCH_DESC_LIMIT`` (500), which dropped a 501st "…"."""
    if not text:
        return None
    return text if len(text) <= _DESC_CAP else text[: _DESC_CAP - 1].rstrip() + "…"


def _normalize(collection: dict) -> DataResource:
    cid = collection["collection_id"]
    pm = collection.get("publisher_metadata") or {}
    return DataResource(
        id=f"cellxgene:{cid}",
        source="cellxgene",
        kind="dataset",
        title=collection.get("name") or cid,
        creators=_creators(pm),
        year=_year(collection, pm),
        description=_truncate(collection.get("description")),
        doi=collection.get("doi") or None,
        organism=_labels(collection, "organism"),
        subjects=_subjects(collection),
        access="open",
        last_updated=collection.get("revised_at") or collection.get("published_at") or None,
        links=_links(collection, cid),
    )


async def _get_json(
    client: httpx.AsyncClient,
    url: str,
    *,
    service: str,
    expect: type | tuple[type, ...],
    **kwargs: Any,
) -> Any:
    """GET ``url`` as JSON with this source's timeout and retry budget."""
    # httpx upper-cases the method, so "get" would send the same request.
    method = "GET"  # pragma: no mutate
    return await _http.request_json(
        client,
        method,
        url,
        service=service,
        expect=expect,
        headers=_ACCEPT_JSON,
        timeout=DEFAULT_TIMEOUT,
        max_retries=MAX_RETRIES,
        **kwargs,
    )


async def _collections(client: httpx.AsyncClient) -> list[dict]:
    # The API promises a bare JSON array. A 404 (endpoint moved) or a 200 error
    # envelope is an outage and must raise — coercing it to [] read as "no data".
    body = await _get_json(
        client,
        f"{API}/collections",
        service="CELLxGENE search",
        expect=list,
        check=_check_collections,
    )
    # A collection with no id could be neither cited nor resolved; none exist live
    # (0/396, 2026-09-30), so one is dropped rather than shown as "cellxgene:".
    return [c for c in body if isinstance(c, dict) and c.get("collection_id")]


async def search(
    client: httpx.AsyncClient,
    query: str,
    *,
    size: int = DEFAULT_SIZE,
    offset: int = 0,
    some_words: bool = False,
) -> tuple[int, list[DataResource]]:
    """Collections holding every term of ``query``; with ``some_words``, those holding
    only some of them, the ones holding more first: (total, compact resources)."""
    collections = await _collections(client)
    # Raw whitespace tokens missed "Single nucleus ... hamstring tendon" for "tendon
    # single-nucleus human" and needed a literal "or" for "A OR B" (round 3, 2026-10-11).
    terms = query_terms(query)
    matched = holding_words(
        collections, lambda c, t: t in _searchable(c), terms, some_words=some_words
    )
    capped = min(size, MAX_SIZE)
    return len(matched), [compact(_normalize(c)) for c in matched[offset : offset + capped]]


def _assets(collection: dict) -> Iterator[tuple[dict, dict]]:
    """Every (dataset, asset) pair whose asset has a download URL, in listing order."""
    for d in collection.get("datasets") or []:
        for a in d.get("assets") or []:
            if a.get("url"):
                yield d, a


def _file_entry(d: dict, a: dict) -> FileEntry:
    url = a["url"]
    title = d.get("title") or d.get("dataset_id") or ""
    ext = (a.get("filetype") or "").lower()
    name = f"{title}.{ext}" if title and ext else posixpath.basename(urlsplit(url).path)
    return FileEntry(name=name, size=a.get("filesize"), url=url, source="cellxgene")


def _file_manifest(collection: dict) -> list[FileEntry]:
    return [_file_entry(d, a) for d, a in islice(_assets(collection), MANIFEST_CAP)]


def _text(v: object) -> bool:
    return v is None or isinstance(v, str)


def _texts(v: object) -> bool:
    return v is None or (isinstance(v, list) and all(isinstance(x, str) for x in v))


def _is_terms(v: object) -> bool:
    """An ontology-term list; a term that is not an object is skipped by ``_labels``."""
    return v is None or (
        isinstance(v, list) and all(not isinstance(t, dict) or _text(t.get("label")) for t in v)
    )


def _is_asset(a: object) -> bool:
    size = a.get("filesize") if isinstance(a, dict) else None
    return (
        isinstance(a, dict)
        and _text(a.get("url"))
        and _text(a.get("filetype"))
        and (size is None or type(size) is int)
    )


def _is_dataset(d: object) -> bool:
    if not isinstance(d, dict):
        return False
    assets = d.get("assets")
    return (
        _text(d.get("title"))
        and _text(d.get("dataset_id"))
        and all(_is_terms(d.get(f)) for f in ("organism", *_LABEL_FIELDS))
        and (assets is None or (isinstance(assets, list) and all(map(_is_asset, assets))))
    )


def _is_author(a: object) -> bool:
    """An author that is not an object is skipped by ``_creators``."""
    return not isinstance(a, dict) or all(_text(a.get(k)) for k in ("name", "family", "given"))


def _is_collection(c: object) -> bool:
    """A text collection id, and every field ``_normalize``, ``_searchable`` and
    ``_file_manifest`` read at the type they read it as (absent or null is fine)."""
    if not (isinstance(c, dict) and isinstance(c.get("collection_id"), str)):
        return False
    pm, datasets, links = c.get("publisher_metadata"), c.get("datasets"), c.get("links")
    authors = pm.get("authors") if isinstance(pm, dict) else None
    texts = ("name", "description", "doi", "collection_url", "revised_at", "published_at")
    return (
        all(_text(c.get(f)) for f in texts)
        and _texts(c.get("consortia"))
        and (datasets is None or (isinstance(datasets, list) and all(map(_is_dataset, datasets))))
        and (pm is None or isinstance(pm, dict))
        and (authors is None or (isinstance(authors, list) and all(map(_is_author, authors))))
        and (
            links is None
            or (
                isinstance(links, list)
                and all(isinstance(lk, dict) and _text(lk.get("link_url")) for lk in links)
            )
        )
    )


def _check_collections(body: list) -> None:
    """Search drops a row that is not an object or names no collection (none live,
    2026-09-30); every other row is read whole, so it must be readable."""
    for c in body:
        if isinstance(c, dict) and c.get("collection_id") and not _is_collection(c):
            raise _http.UpstreamEnvelopeError(f"no CELLxGENE collection in {c!r:.200}")


def _check_collection(body: dict) -> None:
    """A missing collection is a 404. A 200 that names no collection (an error envelope
    such as ``{"detail": ...}``) is malformed: retried, then an outage, not "no such"."""
    if not body.get("collection_id"):
        raise _http.UpstreamEnvelopeError(
            f"CELLxGENE collection 200 without collection_id: keys {sorted(body)}"
        )
    if not _is_collection(body):
        raise _http.UpstreamEnvelopeError(f"no CELLxGENE collection in {body!r:.200}")


async def resolve(client: httpx.AsyncClient, resource_id: str) -> DataResource:
    cid = local_id(resource_id, "cellxgene", strip=True)
    # Every collection id is a UUID. The id goes into the URL path, so anything else
    # (`../collections`, `x?visibility=...`, `a/b`) would reach another endpoint.
    try:
        parsed = uuid.UUID(cid)
    except ValueError:
        parsed = None
    # uuid.UUID reads its digits with int(..., 16), which also takes a sign, "_", inner
    # whitespace and non-ASCII digits: "+f893e86-..." was read as 0f893e86-..., another
    # collection. The id's own digits must be the UUID's.
    if parsed is None or parsed.hex not in cid.lower().replace("-", ""):
        raise NotFoundError(f"malformed CELLxGENE id {resource_id!r}")
    cid = str(parsed)
    collection = await _get_json(
        client,
        f"{API}/collections/{cid}",
        service="CELLxGENE resolve",
        not_found_returns=None,
        check=_check_collection,
        expect=dict,
    )
    if collection is None:
        raise NotFoundError(f"CELLxGENE has no collection {cid}")
    record = _normalize(collection)
    record.files = _file_manifest(collection)
    listed = sum(1 for _ in _assets(collection))
    if listed > len(record.files):
        # The model reads an empty ``truncated`` as "every list is complete".
        record.truncated["files"] = (
            f"first {len(record.files)} of {listed} files; the collection's CELLxGENE page lists all"
        )
    return record
