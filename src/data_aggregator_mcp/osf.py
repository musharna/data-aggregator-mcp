"""OSF — public projects searched through SHARE, resolved and listed through the OSF API.

Search: SHARE's index of OSF (https://share.osf.io/trove/index-card-search, the index
osf.io's own search page reads), filtered to projects and components, answered as plain
JSON (``data`` cards, ``meta.total``). Many OSF data projects have no DOI, so DataCite never
holds them: in the round-5 benchmark six key deposits were OSF projects without one, and
SHARE returns four of them for words of their titles (2026-12-10). Every word must match
("stuttering zzqqxx" 0 hits); OR and quotes are read as words, so it gets the plain query.
SHARE pages by a cursor, base64 JSON ``["OC", page size, total, offset]``
(trove/trovesearch/page_cursor.py), so a page at any offset is asked for directly. It
serves the first 10,000 hits of a search and says ``trove:ten-thousands-and-more`` for
the total past that; an offset of 10,000 answers HTTP 500.

Resolve: GET https://api.osf.io/v2/nodes/<guid>/ (a registration answers only on
/registrations/<guid>/, live 2026-12-10), with its contributors, licence and DOI embedded,
and its files listed as below. A DOI'd project is also a DataCite record; the two share
the DOI, so a search keeps one.

Files: DOI 10.17605/OSF.IO/<guid> → node guid (lowercased). GET
https://api.osf.io/v2/nodes/<guid>/files/osfstorage/ → data[] (follow links.next to
paginate); registrations list on the same /nodes/ path. A folder (kind=="folder") is
listed through its relationships.files.links.related.href, recursively, and its files
keep their path relative to the storage root ("Datafiles/raw/a.csv"): fetch plans
basename collisions on that path. Skipping folders once listed 1 of osf.io/sv3qh's 12
files. download links 302→files.osf.io (engine follows redirects), no auth.

Every listing page is checked (``_check_page``): a 200 without its ``data`` list or
``links.next``, an entry missing a field the walk reads, or a next/folder link off
``API`` is a malformed answer (retried, then ``UpstreamUnavailableError``), never "no
files" or a request to another host. Search cards and node records are checked the same
way (``_check_cards``, ``_check_node``).
"""

from __future__ import annotations

import asyncio
import base64
import json
import math
import re
from collections import deque
from collections.abc import Awaitable, Callable
from typing import TypeGuard, TypeVar

import httpx

from data_aggregator_mcp import _http
from data_aggregator_mcp.errors import NotFoundError, UpstreamUnavailableError, ValidationError
from data_aggregator_mcp.license_compat import normalize_spdx
from data_aggregator_mcp.models import (
    Creator,
    DataResource,
    FileEntry,
    Link,
    compact,
    local_id,
    year_from,
)

API = "https://api.osf.io/v2"
_GET = "GET"
# Runaway guard on listing requests per node, across every folder and page: ~20k
# files at OSF's 10 per page. Tripping it raises; a partial manifest is never returned.
_MAX_REQUESTS = 2000
# An OSF guid is lower-case alphanumeric; anything else must not reach the URL path.
# Matched before it is lower-cased: ``str.lower`` maps some non-ASCII letters to ASCII
# ones (KELVIN SIGN to "k"), which would make another guid of them.
_GUID = re.compile(r"[A-Za-z0-9]+")
# A node's OSF storage holds its own files only. Its components (child nodes, each with
# storage of its own) and its add-on storage (GitHub, Dropbox… linked by its owner) are
# other listings: osf.io/ezcuj lists 1 file of its own beside 49 components, osf.io/sxpe8
# a GitHub repository (live 2026-10-17). Neither is walked; ``unlisted`` names them.
_COMPONENTS_NAMED = 10
_OWN_STORAGE = "osfstorage"


def _as_guid(text: str) -> str | None:
    """``text`` as an OSF guid (lower-cased), or None when it is not one in any case."""
    return text.lower() if _GUID.fullmatch(text) else None


def _guid(doi: str) -> str | None:
    return _as_guid(doi.rpartition("/")[2])


def _dig(value: object, *keys: str) -> object:
    """``value[k1][k2]…``, or None where a level is missing or not a dict."""
    for key in keys:
        value = value.get(key) if isinstance(value, dict) else None
    return value


def _api_link(value: object) -> bool:
    return isinstance(value, str) and value.startswith(f"{API}/")


def _is_entry(item: object) -> bool:
    """A named file or folder carrying every field the walk reads, at the type it reads
    it as: a folder its listing link on ``API``; a file its download link, an int or
    null size and a str or null md5."""
    name, kind = _dig(item, "attributes", "name"), _dig(item, "attributes", "kind")
    if not (isinstance(name, str) and name):
        return False
    if kind == "folder":
        return _api_link(_dig(item, "relationships", "files", "links", "related", "href"))
    size, md5 = _dig(item, "attributes", "size"), _dig(item, "attributes", "extra", "hashes", "md5")
    download = _dig(item, "links", "download")
    return (
        kind == "file"
        and (size is None or type(size) is int)
        and isinstance(md5, str | None)
        and isinstance(download, str)
        and bool(download)
    )


def _refused(resp: httpx.Response) -> bool:
    # A withdrawn registration (pq28s, ybdw4; live 2026-10-04) or a private node answers
    # its file listing with 401 to an anonymous caller: OSF is up, the files are withheld.
    return resp.status_code == 401


def _check_page(body: dict) -> None:
    links, data = body.get("links"), body.get("data")
    nxt = _dig(links, "next")
    if not (
        isinstance(data, list)
        and all(_is_entry(item) for item in data)
        and isinstance(links, dict)
        and "next" in links
        and (nxt is None or _api_link(nxt))
    ):
        raise _http.UpstreamEnvelopeError(f"no OSF file listing in {body!r:.200}")


def _check_children(body: dict) -> None:
    data, total = body.get("data"), _dig(body, "links", "meta", "total")
    if not (
        isinstance(data, list)
        and all(isinstance(_dig(c, "id"), str) for c in data)
        and type(total) is int
    ):
        raise _http.UpstreamEnvelopeError(f"no OSF component list in {body!r:.200}")


def _check_storage(body: dict) -> None:
    data = body.get("data")
    if not (
        isinstance(data, list)
        and all(isinstance(_dig(p, "attributes", "provider"), str) for p in data)
    ):
        raise _http.UpstreamEnvelopeError(f"no OSF storage list in {body!r:.200}")


# A registration answers its component and storage lists only under /registrations/;
# /nodes/ answers 404 for them (osf.io/jyrua, live 2026-12-10), so a node's list is
# asked for there when /nodes/ has none.
_KINDS = ("nodes", "registrations")
_MISSING = object()


_A = TypeVar("_A")
_B = TypeVar("_B")


async def _both(first: Awaitable[_A], second: Awaitable[_B]) -> tuple[_A, _B]:
    """Both results, run at once. When one raises, the other is cancelled and awaited
    before the error propagates: a bare ``asyncio.gather`` raises at once and leaves the
    other running, its requests and retries going on after the caller has its answer."""
    one, two = asyncio.ensure_future(first), asyncio.ensure_future(second)
    try:
        return await asyncio.gather(one, two)
    except BaseException:
        one.cancel()
        two.cancel()
        await asyncio.gather(one, two, return_exceptions=True)
        raise


async def _listing(
    client: httpx.AsyncClient,
    guid: str,
    tail: str,
    *,
    service: str,
    check: Callable[[dict], None],
    params: dict[str, int] | None = None,
) -> dict | None:
    """One of a node's or registration's lists, or None when OSF withholds it (401)."""
    for kind in _KINDS:
        body = await _http.request_json(
            client,
            _GET,
            f"{API}/{kind}/{guid}/{tail}",
            service=service,
            params=params,
            expect=dict,
            check=check,
            not_found_returns=_MISSING,
            empty_answer=_refused,
            no_content_returns=None,
        )
        if body is not _MISSING:
            return body
    raise NotFoundError(f"{service}: OSF has no node or registration {guid} (HTTP 404 on both)")


async def unlisted(client: httpx.AsyncClient, doi: str) -> str | None:
    """What ``files`` leaves out of a node: its components' files and its add-on
    storage, or None when it has neither."""
    guid = _guid(doi)
    return await _unlisted(client, guid) if guid else None


async def _unlisted(client: httpx.AsyncClient, guid: str) -> str | None:
    children, storage = await _both(
        _listing(
            client,
            guid,
            "children/",
            service="OSF components",
            params={"page[size]": _COMPONENTS_NAMED},
            check=_check_children,
        ),
        _listing(client, guid, "files/", service="OSF storage", check=_check_storage),
    )
    parts = []
    if children is not None and (n := children["links"]["meta"]["total"]):
        named = ", ".join(f"osf.io/{c['id']}" for c in children["data"])
        more = ", …" if n > len(children["data"]) else ""
        parts.append(f"the files of its {n} component{'s' if n > 1 else ''} ({named}{more})")
    if storage is not None:
        addons = sorted({p["attributes"]["provider"] for p in storage["data"]} - {_OWN_STORAGE})
        if addons:
            parts.append(f"its files on {', '.join(addons)}")
    if not parts:
        return None
    return f"not listed: {'; '.join(parts)}. Only the node's own OSF storage is listed"


async def files(client: httpx.AsyncClient, doi: str) -> list[FileEntry]:
    guid = _guid(doi)
    return await _files(client, guid) if guid else []


async def _files(client: httpx.AsyncClient, guid: str) -> list[FileEntry]:
    out: list[FileEntry] = []
    # (first-page url, path prefix) per folder still to list; the root has prefix "".
    folders: deque[tuple[str, str]] = deque([(f"{API}/nodes/{guid}/files/osfstorage/", "")])
    requested: set[str] = set()
    while folders:
        url: str | None
        url, prefix = folders.popleft()
        while url:
            if url in requested:
                raise UpstreamUnavailableError(
                    f"OSF files for {guid}: listing revisited {url} (pagination or folder loop)"
                )
            if len(requested) >= _MAX_REQUESTS:
                raise UpstreamUnavailableError(
                    f"OSF files for {guid}: still unfinished after {_MAX_REQUESTS} listing "
                    "requests; refusing to return a partial manifest"
                )
            requested.add(url)
            body = await _http.request_json(
                client,
                _GET,
                url,
                service="OSF files",
                expect=dict,
                check=_check_page,
                empty_answer=_refused,
                no_content_returns=None,
            )
            if body is None:
                raise NotFoundError(
                    f"OSF withholds the files of {guid} from anonymous callers (HTTP 401): "
                    "the record is withdrawn or private"
                )
            for item in body["data"]:
                attrs = item["attributes"]
                name = f"{prefix}{attrs['name']}"
                if attrs["kind"] == "folder":
                    folders.append(
                        (item["relationships"]["files"]["links"]["related"]["href"], f"{name}/")
                    )
                    continue
                md5 = _dig(attrs, "extra", "hashes", "md5")
                out.append(
                    FileEntry(
                        name=name,
                        size=attrs.get("size"),
                        url=item["links"]["download"],
                        checksum=f"md5:{md5}" if md5 else None,
                    )
                )
            url = body["links"]["next"]
    return out


# --- search (SHARE) and resolve (OSF API) ---------------------------------------------

SHARE = "https://share.osf.io/trove/index-card-search"
_LANDING = "https://osf.io/{guid}"
PREFIXES = {"osf"}
DEFAULT_SIZE = 10
MAX_SIZE = 100  # SHARE serves at most 101 a page
_WINDOW = 10_000
# A project must hold every word of the query, so the router names this source when a
# multi-word search empties it.
REQUIRES_EVERY_WORD = True
_TYPES = "Project,ProjectComponent"
_MANY = "trove:ten-thousands-and-more"
_ACCEPT_JSON = {"Accept": "application/json"}
_NODE_URL = re.compile(r"https://osf\.io/([a-z0-9]+)")
_OSF_DOI = re.compile(r"https?://doi\.org/(10\.17605/osf\.io/[a-z0-9]+)", re.IGNORECASE)
_ORCID_URL = re.compile(r"https://orcid\.org/(\d{4}-\d{4}-\d{4}-\d{3}[\dX])")
# Licence names OSF offers that name no licence.
_NOT_A_LICENSE = frozenset({"no license", "other"})
_EMBEDS = ("contributors", "license", "identifiers")


def _cursor(size: int, offset: int) -> str:
    """SHARE's offset cursor; the total is "many more" (Infinity), as SHARE writes it
    for a search it has not counted."""
    raw = json.dumps(["OC", size, math.inf, offset])
    return base64.urlsafe_b64encode(raw.encode()).decode()


def _is_values(v: object) -> bool:
    """Absent, or a list of ``{"@value": str}``."""
    return v is None or (isinstance(v, list) and all(isinstance(_dig(x, "@value"), str) for x in v))


def _values(v: list | None) -> list[str]:
    return [x["@value"] for x in v or []]


def _is_list_of(v: object, ok: Callable[[dict], bool]) -> bool:
    return v is None or (isinstance(v, list) and all(isinstance(x, dict) and ok(x) for x in v))


def _is_list_of_str(v: object) -> bool:
    return v is None or (isinstance(v, list) and all(isinstance(x, str) for x in v))


def _is_card(c: object) -> bool:
    """A project card with every field ``_normalize_card`` reads at the type it reads it
    as (absent is fine, a title is not)."""
    if not isinstance(c, dict):
        return False
    node, title = c.get("@id"), c.get("title")
    return (
        isinstance(node, str)
        and _NODE_URL.fullmatch(node) is not None
        and isinstance(title, list)
        and bool(title)
        and _is_values(title)
        and all(
            _is_values(c.get(k))
            for k in ("description", "keyword", "dateCreated", "dateModified", "identifier")
        )
        and _is_list_of(
            c.get("creator"),
            lambda a: _is_values(a.get("name")) and _is_values(a.get("identifier")),
        )
        and _is_list_of(
            c.get("rights"),
            lambda r: isinstance(r.get("@id"), str | None) and _is_values(r.get("name")),
        )
        and _is_list_of(c.get("subject"), lambda t: _is_values(t.get("prefLabel")))
        and _is_list_of(c.get("isPartOf"), lambda p: isinstance(p.get("@id"), str))
    )


def _check_cards(body: dict) -> None:
    data, total = body.get("data"), _dig(body, "meta", "total")
    if not (
        isinstance(data, list)
        and all(_is_card(c) for c in data)
        and ((type(total) is int and total >= 0) or total == _MANY)
    ):
        raise _http.UpstreamEnvelopeError(f"no OSF search result list in {body!r:.200}")


def _license(rights: list[tuple[str | None, str | None]]) -> str | None:
    """The SPDX id of the first licence that has one (by its URL, then its name), else the
    first name that names a licence, as written."""
    for url, name in rights:
        if spdx := (url and normalize_spdx(url)) or (name and normalize_spdx(name)):
            return spdx
    for _url, name in rights:
        if _has_text(name) and name.strip().lower() not in _NOT_A_LICENSE:
            return name
    return None


def _has_text(value: object) -> TypeGuard[str]:
    """A str with more than whitespace in it: a blank name, licence or subject is none."""
    return isinstance(value, str) and bool(value.strip())


def _unique(items: list[str]) -> list[str]:
    return list(dict.fromkeys(i for i in items if _has_text(i)))


def _card_creator(agent: dict) -> Creator | None:
    names = [n for n in _values(agent.get("name")) if _has_text(n)]
    orcid = next(
        (m.group(1) for v in _values(agent.get("identifier")) if (m := _ORCID_URL.fullmatch(v))),
        None,
    )
    return Creator(name=names[0], orcid=orcid) if names else None


def _normalize_card(c: dict) -> DataResource:
    """A search hit. ``isPartOf`` names the project a component belongs to."""
    guid = c["@id"].rsplit("/", 1)[1]  # _is_card: the whole id is https://osf.io/<guid>
    doi = next(
        (m.group(1) for v in _values(c.get("identifier")) if (m := _OSF_DOI.fullmatch(v))),
        None,
    )
    links = [Link(rel="landing_page", target_id=_LANDING.format(guid=guid))]
    for parent in c.get("isPartOf") or []:
        if m := _NODE_URL.fullmatch(parent["@id"]):
            links.append(Link(rel="part_of", target_id=f"osf:{m.group(1)}"))
    rights = [
        (r.get("@id"), next(iter(_values(r.get("name"))), None)) for r in c.get("rights") or []
    ]
    descriptions = _values(c.get("description"))
    modified = _values(c.get("dateModified"))
    return DataResource(
        id=f"osf:{guid}",
        source="osf",
        kind="dataset",
        title=_values(c["title"])[0],
        creators=[a for a in map(_card_creator, c.get("creator") or []) if a],
        year=year_from(*_values(c.get("dateCreated"))),
        description=(descriptions[0].strip() or None) if descriptions else None,
        doi=doi,
        subjects=_unique(
            _values(c.get("keyword"))
            + [v for t in c.get("subject") or [] for v in _values(t.get("prefLabel"))]
        ),
        license=_license(rights),
        access="open",
        last_updated=modified[0] if modified else None,
        links=links,
    )


async def search(
    client: httpx.AsyncClient,
    query: str,
    *,
    size: int = DEFAULT_SIZE,
    offset: int = 0,
) -> tuple[int, list[DataResource]]:
    """OSF projects and components holding every word of ``query``: (total, compact
    resources). Past 10,000 hits SHARE gives no count, so the total is 10,000, the hits
    a search can page through."""
    capped = min(size, MAX_SIZE)
    if offset + capped > _WINDOW:
        raise ValidationError(
            f"OSF search serves only the first {_WINDOW} records of a search; the page at "
            f"offset {offset} ends past them, so narrow the query"
        )
    params: dict[str, str | int] = {
        "cardSearchText": query,
        "cardSearchFilter[resourceType]": _TYPES,
        "page[size]": capped,
    }
    if offset:  # only past page 1, so a first-page request stays byte-identical
        params["page[cursor]"] = _cursor(capped, offset)
    body = await _http.request_json(
        client,
        _GET,
        SHARE,
        service="OSF search",
        params=params,
        headers=_ACCEPT_JSON,
        expect=dict,
        check=_check_cards,
    )
    total = body["meta"]["total"]
    hits = [compact(_normalize_card(c)) for c in body["data"]]
    return (_WINDOW if total == _MANY else total), hits


def _is_contributor(c: object) -> bool:
    user = _dig(c, "embeds", "users", "data", "attributes")
    return (
        isinstance(_dig(c, "attributes", "bibliographic"), bool)
        and isinstance(_dig(c, "attributes", "unregistered_contributor"), str | None)
        and isinstance(_dig(user, "full_name"), str | None)
        and isinstance(_dig(user, "external_identity", "ORCID", "id"), str | None)
    )


def _check_node(body: dict) -> None:
    a = _dig(body, "data", "attributes")
    contributors = _dig(body, "data", "embeds", "contributors")
    identifiers = _dig(body, "data", "embeds", "identifiers")
    licence = _dig(body, "data", "embeds", "license")
    if not (
        isinstance(_dig(body, "data", "id"), str)
        and isinstance(a, dict)
        and isinstance(a.get("title"), str)
        and isinstance(a.get("description"), str | None)
        and isinstance(a.get("date_created"), str | None)
        and isinstance(a.get("date_modified"), str | None)
        and _is_list_of_str(a.get("tags"))
        and isinstance(contributors, dict)
        and isinstance(contributors.get("data"), list)
        and all(_is_contributor(c) for c in contributors["data"])
        and type(_dig(contributors, "links", "meta", "total_bibliographic")) is int
        and isinstance(identifiers, dict)
        and isinstance(identifiers.get("data"), list)
        and all(
            isinstance(_dig(i, "attributes", "category"), str)
            and isinstance(_dig(i, "attributes", "value"), str)
            for i in identifiers["data"]
        )
        and (
            licence is None
            or (
                isinstance(_dig(licence, "data", "attributes", "name"), str)
                and isinstance(_dig(licence, "data", "attributes", "url"), str | None)
            )
        )
    ):
        raise _http.UpstreamEnvelopeError(f"no OSF record in {body!r:.200}")


def _withheld(resp: httpx.Response) -> bool:
    # 401/403: a private node, to an anonymous caller; 410: a deleted one.
    return resp.status_code in (401, 403, 410)


_WITHHELD = object()


def _normalize_node(guid: str, body: dict) -> DataResource:
    a, embeds = body["data"]["attributes"], body["data"]["embeds"]
    contributors = embeds["contributors"]
    creators = []
    for c in contributors["data"]:
        if not c["attributes"]["bibliographic"]:
            continue
        user = _dig(c, "embeds", "users", "data", "attributes")
        name = next(
            (
                n
                for n in (_dig(user, "full_name"), c["attributes"].get("unregistered_contributor"))
                if _has_text(n)
            ),
            None,
        )
        if name is not None:
            orcid = _dig(user, "external_identity", "ORCID", "id")
            creators.append(Creator(name=name, orcid=orcid if isinstance(orcid, str) else None))
    shown, total = len(creators), contributors["links"]["meta"]["total_bibliographic"]
    licence = _dig(embeds, "license", "data", "attributes")
    doi = next(
        (
            i["attributes"]["value"]
            for i in embeds["identifiers"]["data"]
            if i["attributes"]["category"] == "doi"
        ),
        None,
    )
    return DataResource(
        id=f"osf:{guid}",
        source="osf",
        kind="dataset",
        title=a["title"],
        creators=creators,
        year=year_from(a.get("date_created")),
        description=(a.get("description") or "").strip() or None,
        doi=doi,
        subjects=_unique(a.get("tags") or []),
        license=(
            _license([(licence.get("url"), licence["name"])]) if isinstance(licence, dict) else None
        ),
        access="open",
        last_updated=a.get("date_modified"),
        links=[Link(rel="landing_page", target_id=_LANDING.format(guid=guid))],
        truncated=(
            {"creators": f"the first {shown} of {total} contributors"} if total > shown else {}
        ),
    )


async def _record(client: httpx.AsyncClient, guid: str) -> object:
    """The node's record, a registration's when it is not a node, else a sentinel."""
    for kind in _KINDS:
        body = await _http.request_json(
            client,
            _GET,
            f"{API}/{kind}/{guid}/",
            service="OSF resolve",
            params={"embed": list(_EMBEDS)},
            headers=_ACCEPT_JSON,
            expect=dict,
            check=_check_node,
            not_found_returns=_MISSING,
            empty_answer=_withheld,
            no_content_returns=_WITHHELD,
        )
        if body is not _MISSING:
            return body
    return _MISSING


async def resolve(client: httpx.AsyncClient, resource_id: str) -> DataResource:
    """``osf:<guid>``: the project, component or registration, with its files."""
    guid = _as_guid(local_id(resource_id, "osf", strip=True))
    if guid is None:
        raise NotFoundError(f"malformed OSF id {resource_id!r}")
    body = await _record(client, guid)
    if body is _MISSING:
        raise NotFoundError(f"OSF has no project, component or registration {guid}")
    if not isinstance(body, dict):  # _WITHHELD
        raise NotFoundError(f"OSF withholds {guid} from anonymous callers: private or deleted")
    resource = _normalize_node(guid, body)
    file_list, left_out = await _both(_files(client, guid), _unlisted(client, guid))
    truncated = {**resource.truncated, **({"files": left_out} if left_out else {})}
    return resource.model_copy(update={"files": file_list, "truncated": truncated})
