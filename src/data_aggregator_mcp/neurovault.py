"""NeuroVault — collections of statistical brain maps (fMRI, PET, MRI), searched natively.

NeuroVault collections have no DOI of their own, so no index this server searches holds
them: in the round-5 benchmark four key deposits were NeuroVault collections and no run
found one. Its REST API (``/api/collections/``) reads no search parameter (``search``,
``name`` and ``name__icontains`` all answer every one of 21,157 collections, 2026-12-10),
but the server-side table behind https://neurovault.org/collections/ does:
``/collections/json`` (DataTables) matches ``search[value]`` as one case-insensitive
substring of a collection's name or description ("stutter" 41, "who stutter" 4,
"fluency adults" 0) and serves at most 100 rows a request. Each row is
``[name link, image count, description link, "", ""]``; private collections never appear.

A query of one word is paged there directly. For several words, every word is counted
(one row each), the rarest word's rows are read (up to ``_SCAN``) and the collections
holding every word are kept: the "every word" match the other keyword sources give,
where NeuroVault would match only the exact phrase. Past ``_SCAN`` rows of the rarest
word the total is a lower bound.

Resolve: ``/api/collections/<id>/`` (a numeric id, or a private collection's 8-letter
key from its private link, which the API also answers), and the collection's images
(``/api/collections/<id>/images/``, paged by ``next``) as its files. NeuroVault
publishes no checksum, so fetch does not verify them. ``DOI`` names the paper, not the
collection, so it is a ``described_in`` link.
"""

from __future__ import annotations

import asyncio
import html
import re

import httpx

from data_aggregator_mcp import _http
from data_aggregator_mcp.errors import NotFoundError, UpstreamUnavailableError
from data_aggregator_mcp.models import (
    Creator,
    DataResource,
    FileEntry,
    Link,
    compact,
    local_id,
    strip_html,
    year_from,
)

HOST = "https://neurovault.org"
_SEARCH = f"{HOST}/collections/json"
_LANDING = HOST + "/collections/{key}/"
_GET = "GET"
_ACCEPT_JSON = {"Accept": "application/json"}
PREFIXES = {"neurovault"}
DEFAULT_SIZE = 10
MAX_SIZE = 100  # the table serves at most 100 rows a request
# Rows of the rarest word read for a several-word query: 10 requests at most.
_SCAN = 1000
# A collection must hold every word of the query, so the router names this source when a
# multi-word search empties it.
REQUIRES_EVERY_WORD = True
# A collection id is digits; a private collection's key is 8 capital letters (UPUDTUZJ).
# The id is a database integer: past 20 digits (int64 is 19) it names no collection, and
# one long enough no longer fits in a URL (httpx refuses it as InvalidURL).
_KEY = re.compile(r"\d{1,20}|[A-Z]{8}")
_ROW_LINK = re.compile(r'<a href="/collections/(\d+)/">(.*)</a>', re.DOTALL)
# Every image listing page, and every file, is on NeuroVault (the API writes http://).
_ON_HOST = re.compile(r"https?://neurovault\.org/")
_MAX_IMAGE_PAGES = 200  # runaway guard: 20,000 images at 100 a page
_IMAGE_PAGE = 100
# "A, B, C and D": the author list NeuroVault copies from the paper's metadata; also
# "A, B, and D" (a serial comma), whose "and" is a separator, not part of D's name.
_AUTHOR_SPLIT = re.compile(r",\s*(?:and\s+)?|\s+and\s+")


def _dig(value: object, *keys: str) -> object:
    for key in keys:
        value = value.get(key) if isinstance(value, dict) else None
    return value


def _is_row(row: object) -> bool:
    if not (isinstance(row, list) and len(row) >= 3):
        return False
    name, count, desc = row[0], row[1], row[2]
    return (
        isinstance(name, str)
        and _ROW_LINK.fullmatch(name) is not None
        and type(count) is int
        and isinstance(desc, str)
        and (desc == "" or _ROW_LINK.fullmatch(desc) is not None)
    )


def _check_table(body: dict) -> None:
    data, total = body.get("data"), body.get("recordsFiltered")
    if not (
        body.get("result") == "ok"
        and type(total) is int
        and total >= 0
        and isinstance(data, list)
        and all(_is_row(r) for r in data)
    ):
        raise _http.UpstreamEnvelopeError(f"no NeuroVault collection table in {body!r:.200}")


def _row_text(cell: str) -> tuple[str, str]:
    """(collection id, plain text) of a ``<a href="/collections/<id>/">text</a>`` cell."""
    m = _ROW_LINK.fullmatch(cell)
    if m is None:
        return "", ""
    return m.group(1), html.unescape(m.group(2)).strip()


def _normalize_row(row: list) -> DataResource:
    cid, name = _row_text(row[0])
    _, description = _row_text(row[2]) if row[2] else ("", "")
    return DataResource(
        id=f"neurovault:{cid}",
        source="neurovault",
        kind="dataset",
        title=name or cid,
        description=strip_html(description),
        access="open",
        links=[Link(rel="landing_page", target_id=_LANDING.format(key=cid))],
    )


async def _table(
    client: httpx.AsyncClient, text: str, *, start: int, length: int
) -> tuple[int, list[list]]:
    body = await _http.request_json(
        client,
        _GET,
        _SEARCH,
        service="NeuroVault search",
        params={"draw": 1, "start": start, "length": length, "search[value]": text},
        headers=_ACCEPT_JSON,
        expect=dict,
        check=_check_table,
    )
    return body["recordsFiltered"], body["data"]


def _holds_every(row: list, words: list[str]) -> bool:
    text = " ".join(_row_text(cell)[1] for cell in (row[0], row[2]) if cell).casefold()
    return all(w in text for w in words)


async def search(
    client: httpx.AsyncClient,
    query: str,
    *,
    size: int = DEFAULT_SIZE,
    offset: int = 0,
) -> tuple[int, list[DataResource]]:
    """NeuroVault collections whose name or description holds every word of ``query``
    (each as a substring): (total, compact resources)."""
    capped = min(size, MAX_SIZE)
    words = list(dict.fromkeys(w.casefold() for w in query.split()))
    if len(words) <= 1:
        # The one distinct word, not the query: "stutter stutter" is one word, and sent
        # as typed it was a phrase no collection holds.
        text = words[0] if words else ""
        total, rows = await _table(client, text, start=offset, length=capped)
        return total, [compact(_normalize_row(r)) for r in rows]
    counts = await asyncio.gather(*(_table(client, w, start=0, length=1) for w in words))
    rarest, (n, _) = min(zip(words, counts, strict=True), key=lambda wc: wc[1][0])
    pages = await asyncio.gather(
        *(
            _table(client, rarest, start=start, length=MAX_SIZE)
            for start in range(0, min(n, _SCAN), MAX_SIZE)
        )
    )
    matched = [r for _, rows in pages for r in rows if _holds_every(r, words)]
    window = matched[offset : offset + capped]
    return len(matched), [compact(_normalize_row(r)) for r in window]


# --- resolve ----------------------------------------------------------------------------


def _check_collection(body: dict) -> None:
    if not (
        type(body.get("id")) is int
        and isinstance(body.get("name"), str)
        and type(body.get("private")) is bool
        and all(
            isinstance(body.get(k), str | None)
            for k in ("description", "authors", "DOI", "add_date", "modify_date", "owner_name")
        )
    ):
        raise _http.UpstreamEnvelopeError(f"no NeuroVault collection in {body!r:.200}")


def _check_images(body: dict) -> None:
    data, nxt = body.get("results"), body.get("next")
    if not (
        isinstance(data, list)
        and all(
            isinstance(_dig(i, "file"), str)
            and _ON_HOST.match(i["file"]) is not None
            and (i.get("file_size") is None or type(i.get("file_size")) is int)
            for i in data
        )
        and "next" in body
        and (nxt is None or (isinstance(nxt, str) and _ON_HOST.match(nxt) is not None))
    ):
        raise _http.UpstreamEnvelopeError(f"no NeuroVault image list in {body!r:.200}")


def _https(url: str) -> str:
    return _ON_HOST.sub(f"{HOST}/", url, count=1)


async def _images(client: httpx.AsyncClient, key: str) -> list[FileEntry]:
    """A collection's images; a private one's are listed only under its key."""
    url: str | None = f"{HOST}/api/collections/{key}/images/?limit={_IMAGE_PAGE}"
    out: list[FileEntry] = []
    seen: set[str] = set()
    while url:
        if url in seen or len(seen) >= _MAX_IMAGE_PAGES:
            raise UpstreamUnavailableError(
                f"NeuroVault images of collection {key}: listing revisited {url} or ran past "
                f"{_MAX_IMAGE_PAGES} pages; refusing to return a partial manifest"
            )
        seen.add(url)
        body = await _http.request_json(
            client,
            _GET,
            url,
            service="NeuroVault images",
            headers=_ACCEPT_JSON,
            expect=dict,
            check=_check_images,
        )
        for image in body["results"]:
            file_url = _https(image["file"])
            out.append(
                FileEntry(
                    name=file_url.rsplit("/", 1)[-1],
                    size=image.get("file_size"),
                    url=file_url,
                    source="neurovault",
                )
            )
        url = _https(body["next"]) if body["next"] else None
    return out


def _creators(authors: str | None) -> list[Creator]:
    names = (a.strip() for a in _AUTHOR_SPLIT.split(authors or ""))
    return [Creator(name=a) for a in names if a]


# NeuroVault's answer to a private collection asked for by its number (live 2026-12-10).
_PRIVATE_DETAIL = "You do not have permission to perform this action."


def _withheld(resp: httpx.Response) -> bool:
    # Read as text: only the HTTP layer parses a JSON body (test_expect_required).
    return resp.status_code == 403 and _PRIVATE_DETAIL in resp.text


def _refuses_caller(resp: httpx.Response) -> bool:
    """Any other 403 is the site refusing this client (a block, a throttle): an outage,
    not a private collection."""
    return resp.status_code == 403 and not _withheld(resp)


_PRIVATE = object()


async def resolve(client: httpx.AsyncClient, resource_id: str) -> DataResource:
    """``neurovault:<id>``, or ``neurovault:<private key>``: the collection with its
    images as files."""
    key = local_id(resource_id, "neurovault", strip=True)
    if not _KEY.fullmatch(key):
        raise NotFoundError(
            f"malformed NeuroVault id {resource_id!r}: expected neurovault:<collection "
            "number> or neurovault:<8-letter private key>"
        )
    body = await _http.request_json(
        client,
        _GET,
        f"{HOST}/api/collections/{key}/",
        service="NeuroVault resolve",
        headers=_ACCEPT_JSON,
        expect=dict,
        check=_check_collection,
        not_found_returns=None,
        empty_answer=_withheld,
        no_content_returns=_PRIVATE,
        refused=_refuses_caller,
    )
    if body is None:
        raise NotFoundError(f"NeuroVault has no collection {key}")
    if body is _PRIVATE:
        raise NotFoundError(
            f"NeuroVault collection {key} is private: it opens only by the 8-letter key "
            "of its private link (neurovault.org/collections/<key>/)"
        )
    cid = body["id"]
    shown = key if body["private"] else str(cid)
    links = [Link(rel="landing_page", target_id=_LANDING.format(key=shown))]
    if body.get("DOI"):
        links.append(Link(rel="described_in", target_id=body["DOI"]))
    return DataResource(
        id=f"neurovault:{shown}",
        source="neurovault",
        kind="dataset",
        title=body["name"].strip() or shown,
        creators=_creators(body.get("authors")),
        year=year_from(body.get("add_date")),
        description=strip_html(body.get("description")),
        access="open",
        last_updated=body.get("modify_date"),
        links=links,
        files=await _images(client, shown),
    )
