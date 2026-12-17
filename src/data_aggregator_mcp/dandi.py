"""DANDI Archive — neurophysiology dandisets (NWB), native adapter.

Search/resolve over the DANDI REST API; resolve attaches the published-version
metadata (DOI is minted on PUBLISHED versions only — a draft's doi is null) plus
a file manifest of the first ASSET_PAGE assets, each a download URL that
302-redirects to S3 (the generic fetch engine follows redirects). A dandiset can
be many GB / thousands of assets, so the manifest is capped, and a capped one says
so in the record's ``truncated["files"]`` — this is a manifest, not a guarantee of a
bulk pull. kind="dataset".
"""

from __future__ import annotations

import re
from typing import Any

import httpx

from data_aggregator_mcp import _http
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

API = "https://api.dandiarchive.org/api"
_LANDING = "https://dandiarchive.org/dandiset/{id}"
_DOWNLOAD = "https://api.dandiarchive.org/api/assets/{asset_id}/download/"
PREFIXES = {"dandi"}
# A dandiset id is digits (000004); it goes into the URL path.
_IDENT_RE = re.compile(r"[0-9]+")
DEFAULT_SIZE = 10
MAX_SIZE = 50
ASSET_PAGE = 100  # manifest cap; a larger dandiset's cut is named in truncated["files"]
MAX_RETRIES = 2
_ACCEPT_JSON = {"Accept": "application/json"}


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


def _text(v: object) -> bool:
    return v is None or isinstance(v, str)


def _is_version(v: object) -> bool:
    return v is None or (isinstance(v, dict) and _text(v.get("name")) and _text(v.get("version")))


def _is_dandiset(d: object, *, named: bool) -> bool:
    """Every field ``_normalize_listing`` and ``resolve`` read off a dandiset, at the
    type they read it as (absent or null is fine). A search row must name its dandiset
    (``named``); a detail without one is "no such dandiset", which resolve says itself."""
    if not isinstance(d, dict):
        return False
    ident = d.get("identifier")
    return (
        (isinstance(ident, str) and bool(ident) if named else _text(ident))
        and _text(d.get("created"))
        and _text(d.get("modified"))
        and _is_version(d.get("most_recent_published_version"))
        and _is_version(d.get("draft_version"))
    )


def _check_page(body: dict) -> None:
    # type() rather than isinstance(): bool is an int subclass, and `true` is no count.
    results = body.get("results")
    if not (
        type(body.get("count")) is int
        and isinstance(results, list)
        and all(_is_dandiset(d, named=True) for d in results)
    ):
        raise _http.UpstreamEnvelopeError(f"no DANDI dandiset list in {body!r:.200}")


def _check_detail(body: dict) -> None:
    if not _is_dandiset(body, named=False):
        raise _http.UpstreamEnvelopeError(f"no DANDI dandiset in {body!r:.200}")


def _is_contributor(c: object) -> bool:
    return (
        isinstance(c, dict)
        and _text(c.get("name"))
        and (c.get("roleName") is None or isinstance(c.get("roleName"), list))
    )


def _check_info(body: dict) -> None:
    meta = body.get("metadata")
    people = meta.get("contributor") if isinstance(meta, dict) else None
    if not (
        meta is None
        or (
            isinstance(meta, dict)
            and all(_text(meta.get(k)) for k in ("name", "doi", "url"))
            and (people is None or (isinstance(people, list) and all(map(_is_contributor, people))))
        )
    ):
        raise _http.UpstreamEnvelopeError(f"no DANDI version metadata in {body!r:.200}")


def _is_asset(a: object) -> bool:
    if not isinstance(a, dict):
        return False
    meta = a.get("metadata")
    digest = meta.get("digest") if isinstance(meta, dict) else None
    size = a.get("size")
    return (
        _text(a.get("asset_id"))
        and _text(a.get("path"))
        and (size is None or type(size) is int)
        and (meta is None or isinstance(meta, dict))
        and (digest is None or (isinstance(digest, dict) and _text(digest.get("dandi:sha2-256"))))
    )


def _check_assets(body: dict) -> None:
    results = body.get("results")
    if not (isinstance(results, list) and all(_is_asset(a) for a in results)):
        raise _http.UpstreamEnvelopeError(f"no DANDI asset list in {body!r:.200}")


def _active_version(d: dict) -> dict:
    """The version to describe: prefer the published one, else the draft."""
    return d.get("most_recent_published_version") or d.get("draft_version") or {}


def _normalize_listing(d: dict) -> DataResource:
    ident = d.get("identifier") or ""
    ver = _active_version(d)
    return DataResource(
        id=f"dandi:{ident}",
        source="dandi",
        kind="dataset",
        title=ver.get("name") or ident,
        year=year_from(d.get("created")),
        last_updated=d.get("modified") or None,
        links=[Link(rel="landing_page", target_id=_LANDING.format(id=ident))],
    )


async def search(
    client: httpx.AsyncClient, query: str, *, size: int = DEFAULT_SIZE, offset: int = 0
) -> tuple[int, list[DataResource]]:
    # DANDI pages 1-indexed at a fixed page_size; request page ``offset // capped + 1``
    # at page-size ``capped`` and drop the first ``offset % capped`` records so an
    # arbitrary offset still maps onto the window [offset, offset+size). page and
    # page_size must agree on ``capped`` (not raw size) or paging past MAX_SIZE skews.
    capped = min(size, MAX_SIZE)
    page = offset // capped + 1 if capped else 1
    body = await _get_json(
        client,
        f"{API}/dandisets/",
        service="DANDI search",
        params={"search": query, "page_size": capped, "page": page},
        # No not_found_returns: a 404 on the LIST endpoint means it moved (an outage);
        # a search that matches nothing is a 200 with count 0.
        expect=dict,
        check=_check_page,
    )
    results, total = body["results"], body["count"]
    sliced = results[offset % capped :] if capped else results
    return total, [compact(_normalize_listing(d)) for d in sliced]


# dcite contributor roles we treat as authorship (others: Funder, Sponsor, ...).
_AUTHOR_ROLES = {"dcite:Author", "dcite:Creator"}


def _creators(contributors: list[dict]) -> list[Creator]:
    out: list[Creator] = []
    for c in contributors:
        roles = c.get("roleName") or []
        name = c.get("name")
        # A role that is not text names no authorship; testing it with `in` a set would
        # raise on an object or a list and lose the whole record for one contributor.
        if name and any(isinstance(r, str) and r in _AUTHOR_ROLES for r in roles):
            out.append(Creator(name=name))
    return out


def _license(raw: object) -> str | None:
    """The first non-blank text licence of a list, or a bare one. Anything else names no
    licence: ``str()`` of it would invent one (a null entry read as the licence "None")."""
    for v in raw if isinstance(raw, list) else [raw]:
        if isinstance(v, str) and v:
            return v
    return None


async def _asset_manifest(
    client: httpx.AsyncClient, ident: str, version: str
) -> tuple[list[FileEntry], str | None]:
    """The first ASSET_PAGE assets as file entries, and the note for
    ``truncated["files"]`` when the listing's count says there are more (else None)."""
    body = await _get_json(
        client,
        f"{API}/dandisets/{ident}/versions/{version}/assets/",
        service="DANDI assets",
        # metadata=true returns each asset's metadata, whose digest carries the sha256
        # DANDI computed — the bare list has none, and fetch could not verify.
        params={"page_size": ASSET_PAGE, "metadata": "true"},
        # No not_found_returns: this version was just read off the dandiset itself,
        # so a 404 here is a failure, not "the dandiset has no assets".
        expect=dict,
        check=_check_assets,
    )
    out: list[FileEntry] = []
    for a in body["results"]:
        aid = a.get("asset_id")
        if not aid:
            continue
        digest = ((a.get("metadata") or {}).get("digest") or {}).get("dandi:sha2-256")
        out.append(
            FileEntry(
                name=a.get("path") or aid,
                size=a.get("size"),
                url=_DOWNLOAD.format(asset_id=aid),
                # Not yet computed for a fresh upload: that asset stays unverified.
                checksum=f"sha256:{digest}" if digest else None,
                source="dandi",
            )
        )
    listed, count = len(body["results"]), body.get("count")
    # type() rather than isinstance(): bool is an int subclass, and `true` is no count.
    if type(count) is int and count > listed:
        return out, f"first {listed} of {count} assets; the manifest is capped at {ASSET_PAGE}"
    return out, None


async def resolve(client: httpx.AsyncClient, resource_id: str) -> DataResource:
    ident = local_id(resource_id, "dandi", strip=True)
    if not _IDENT_RE.fullmatch(ident):
        raise NotFoundError(f"malformed DANDI id {resource_id!r}")
    detail = await _get_json(
        client,
        f"{API}/dandisets/{ident}/",
        service="DANDI resolve",
        # A 404 is "no such dandiset". A 200 that is not an object is a broken answer:
        # `null` or `[]` must not read as that 404.
        not_found_returns=None,
        expect=dict,
        check=_check_detail,
    )
    if not detail or not detail.get("identifier"):
        raise NotFoundError(f"DANDI has no dandiset {ident}")
    ver = _active_version(detail)
    version = ver.get("version") or "draft"
    info = await _get_json(
        client,
        f"{API}/dandisets/{ident}/versions/{version}/info/",
        service="DANDI version info",
        # A 404 means this version has no info page: fall back to the detail's fields.
        # Anything but an object on a 200 is a broken answer, not missing metadata.
        not_found_returns={},
        expect=dict,
        check=_check_info,
    )
    meta = info.get("metadata") or {}
    files, cut = await _asset_manifest(client, ident, version)
    return DataResource(
        id=f"dandi:{ident}",
        source="dandi",
        kind="dataset",
        title=meta.get("name") or ver.get("name") or ident,
        creators=_creators(meta.get("contributor") or []),
        year=year_from(detail.get("created")),
        doi=meta.get("doi"),
        license=_license(meta.get("license")),
        access="open",
        last_updated=detail.get("modified") or None,
        files=files,
        links=[Link(rel="landing_page", target_id=meta.get("url") or _LANDING.format(id=ident))],
        truncated={"files": cut} if cut else {},
    )
