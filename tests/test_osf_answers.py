"""Each OSF file-listing answer beside how the resolver must read it.

Probed live 2026-10-02 (api.osf.io/v2, anonymous):
- A listing page is ``200 {"data": [...], "links": {"first", "last", "prev", "next",
  "meta": {"total", "per_page"}}, "meta": {"version": "2.0"}}``; an empty folder or node
  has ``"data": []`` and ``"next": null``. Every next link and folder listing link is on
  ``https://api.osf.io/v2/``, including forced paging (``?page[size]=4`` → ``?page=2&
  page%5Bsize%5D=4``).
- Registrations (``StudyRegistration`` DOIs, 297,858 of cos.osf's 554,784) answer on the
  same ``/nodes/<guid>/files/osfstorage/`` path, their folders listed under
  ``/registrations/``; their files sit in an ``Archive of OSF Storage`` folder.
- 22 pages (78 entries, 8 nodes: projects, registrations, nested folders, a withdrawn
  preprint project) all pass ``_check_page``. Each file carried a non-empty name, an int
  size, a str md5 and a download link; each folder its listing link.
- Before the check, a 200 without ``data`` or ``links`` read as "no files" or ended the
  walk early, an entry with a wrong-typed field escaped as a bare ``AttributeError`` or
  pydantic error, a nameless file became the folder path itself, a file without a download
  link got ``url=""``, and a next or folder link to any host was requested.
"""

from __future__ import annotations

import asyncio
import copy
import os

import httpx
import pytest

from data_aggregator_mcp import _http, osf
from data_aggregator_mcp.errors import NotFoundError, UpstreamUnavailableError


@pytest.fixture(autouse=True)
def instant_backoff(monkeypatch):
    async def _ns(*_a, **_k):
        return None

    monkeypatch.setattr(_http.asyncio, "sleep", _ns)
    monkeypatch.setattr(_http._ratelimit, "acquire", _ns)


_ROOT = "https://api.osf.io/v2/nodes/sv3qh/files/osfstorage/"
_DATAFILES = _ROOT + "68d5ca4f09181e9857432c0c/"

# Verbatim from the live osf.io/sv3qh root listing, trimmed to the fields the walk reads.
_FILE = {
    "id": "68d5cdadcfbda77f33b8f6eb",
    "type": "files",
    "attributes": {
        "name": "Metadata.docx",
        "kind": "file",
        "size": 23183,
        "extra": {"hashes": {"md5": "2eb01bb7a94117ac5053b0cdd03fc3c1"}, "downloads": 1},
    },
    "links": {"download": "https://osf.io/download/f23vk/"},
}
_FOLDER = {
    "id": "68d5ca4f09181e9857432c0c",
    "type": "files",
    "attributes": {
        "name": "Datafiles",
        "kind": "folder",
        "size": None,
        "extra": {"hashes": {"md5": None, "sha256": None}},
    },
    "relationships": {"files": {"links": {"related": {"href": _DATAFILES, "meta": {}}}}},
    "links": {},
}


def _page(*items: object, next_url: str | None = None) -> dict:
    return {
        "data": list(items),
        "links": {
            "first": None,
            "last": None,
            "prev": None,
            "next": next_url,
            "meta": {"total": len(items), "per_page": 10},
        },
        "meta": {"version": "2.0"},
    }


_EMPTY = _page()


def _serving(root: object) -> httpx.AsyncClient:
    """The root listing answers ``root``; any folder listing on the API is empty. A
    request anywhere else fails the test outright (it is not an upstream error)."""

    def answer(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        assert url.startswith("https://api.osf.io/v2/"), f"requested off the API: {url}"
        return httpx.Response(200, json=root if url == _ROOT else _EMPTY)

    return httpx.AsyncClient(transport=httpx.MockTransport(answer))


_BROKEN = r"^\[UpstreamUnavailableError\] OSF files returned an unparseable 200 body after 3 tries: UpstreamEnvelopeError\([\'\"]no OSF file listing in "


def _with_attrs(item: dict, **attrs: object) -> dict:
    return {**item, "attributes": {**item["attributes"], **attrs}}


@pytest.mark.parametrize(
    "body",
    [
        {},  # was read as no files
        {"data": None, "links": {"next": None}},  # was read as no files
        {"errors": [{"detail": "Internal error"}]},  # was read as no files
        {"data": [_FILE]},  # no links: the walk stopped, whatever pages followed
        {"data": [_FILE], "links": {}},  # no next: the same
        {"data": [_FILE], "links": None},
        {"data": "x", "links": {"next": None}},
        _page("x"),  # was a bare AttributeError
        _page(None),
        _page({"links": {"download": "https://osf.io/download/f23vk/"}}),  # no attributes
        _page(_with_attrs(_FILE, name=None)),  # was the file "" (the folder path itself)
        _page(_with_attrs(_FILE, name="")),
        _page(_with_attrs(_FILE, name=7)),  # was a bare TypeError
        _page(_with_attrs(_FILE, kind=None)),  # was skipped as "not a file"
        _page(_with_attrs(_FILE, kind="symlink")),
        _page(_with_attrs(_FILE, size="23183")),  # was a pydantic error
        _page(_with_attrs(_FILE, size=True)),
        _page(_with_attrs(_FILE, size=1.5)),
        _page(_with_attrs(_FILE, extra={"hashes": {"md5": 7}})),  # was checksum "md5:7"
        _page({**_FILE, "links": {}}),  # was url=""
        _page({**_FILE, "links": {"download": ""}}),
        _page({**_FILE, "links": {"download": 7}}),
        _page({**_FILE, "links": None}),
        _page({**_FOLDER, "relationships": {}}),
        _page({**_FOLDER, "relationships": {"files": {"links": {"related": {"href": ""}}}}}),
        _page({**_FOLDER, "relationships": {"files": {"links": {"related": {"href": 7}}}}}),
        # Off the API: was requested.
        _page(
            {
                **_FOLDER,
                "relationships": {
                    "files": {"links": {"related": {"href": "https://evil.example/v2/"}}}
                },
            }
        ),
        _page(
            {
                **_FOLDER,
                "relationships": {
                    "files": {"links": {"related": {"href": "https://api.osf.io/v2"}}}
                },
            }
        ),
        _page(
            {
                **_FOLDER,
                "relationships": {
                    "files": {"links": {"related": {"href": "https://api.osf.io/v2.evil.example/"}}}
                },
            }
        ),
        _page(_FILE, next_url="https://evil.example/v2/nodes/sv3qh/files/osfstorage/?page=2"),
        _page(_FILE, next_url="http://api.osf.io/v2/nodes/sv3qh/files/osfstorage/?page=2"),
        {**_page(_FILE), "links": {"next": 2}},
    ],
)
async def test_a_broken_listing_is_an_error_not_no_files(body):
    async with _serving(body) as c:
        with pytest.raises(UpstreamUnavailableError, match=_BROKEN):
            await osf.files(c, "10.17605/OSF.IO/SV3QH")
    # Positive controls: an empty listing is no files; a real page is read whole.
    async with _serving(_EMPTY) as c:
        assert await osf.files(c, "10.17605/OSF.IO/SV3QH") == []
    async with _serving(_page(_FILE, _FOLDER)) as c:
        (got,) = await osf.files(c, "10.17605/OSF.IO/SV3QH")
    assert got.model_dump(exclude_none=True) == {
        "name": "Metadata.docx",
        "size": 23183,
        "url": "https://osf.io/download/f23vk/",
        "checksum": "md5:2eb01bb7a94117ac5053b0cdd03fc3c1",
    }


async def test_a_file_without_a_size_or_md5_is_still_listed():
    """Null size and md5 are legitimate (a folder carries both null); the file is listed
    with neither, not refused and not given ``md5:None``."""
    bare = _with_attrs(_FILE, size=None, extra={"hashes": {"md5": None}})
    no_extra = {**_FILE, "attributes": {"name": "b.csv", "kind": "file"}}
    async with _serving(_page(bare, no_extra)) as c:
        got = await osf.files(c, "10.17605/OSF.IO/SV3QH")
    assert [(f.name, f.size, f.checksum) for f in got] == [
        ("Metadata.docx", None, None),
        ("b.csv", None, None),
    ]


# Every type a JSON value can take, one of each.
_WRONG = ["x", 7, True, 1.5, [1], {"k": 1}, None]


def _paths(node, path=()):
    yield path
    if isinstance(node, dict):
        for k, v in node.items():
            yield from _paths(v, (*path, k))
    elif isinstance(node, list) and node:
        yield from _paths(node[0], (*path, 0))


def _with(doc: dict, path: tuple, value: object) -> dict:
    rec = copy.deepcopy(doc)
    *parents, last = path
    node = rec
    for p in parents:
        node = node[p]
    node[last] = value
    return rec


async def test_no_wrong_typed_field_escapes_as_a_bare_error():
    """Walks every field of a real page (a file and a folder) with every JSON type: each
    must be refused by the check or read cleanly, so a field the walk starts reading
    without the check fails here."""
    page = _page(_FILE, _FOLDER, next_url=None)
    osf._check_page(page)  # positive control: the real page passes and reads whole
    async with _serving(page) as c:
        assert [f.name for f in await osf.files(c, "10.17605/OSF.IO/SV3QH")] == ["Metadata.docx"]
    escaped = []
    for path in _paths(page):
        if not path:
            continue
        for value in _WRONG:
            body = _with(page, path, value)
            try:
                osf._check_page(body)
            except _http.UpstreamEnvelopeError:
                continue
            try:
                async with _serving(body) as c:
                    await osf.files(c, "10.17605/OSF.IO/SV3QH")
            except UpstreamUnavailableError:
                continue  # a loop or cap: named, not bare
            except Exception as exc:  # noqa: BLE001 - the point is that nothing escapes
                escaped.append((path, value, type(exc).__name__))
    assert escaped == []


def test_the_check_refuses_with_a_message_naming_osf():
    with pytest.raises(_http.UpstreamEnvelopeError, match=r"^no OSF file listing in \{\}$"):
        osf._check_page({})
    osf._check_page(_EMPTY)  # positive control


@pytest.mark.parametrize(
    "doi",
    [
        "10.17605/osf.io/sv3qh?page=2",  # was sent as /nodes/sv3qh?page=2/files/...
        "10.17605/osf.io/sv3qh#x",
        "10.17605/osf.io/..",  # was sent as /v2/files/osfstorage/
        "10.17605/osf.io/sv3%2f",
        "10.17605/osf.io/sv 3qh",
        # The Kelvin sign lower-cases to an ASCII "k": was sent as /nodes/sv3qk/files/...
        "10.17605/OSF.IO/SV3Q\u212a",
        "10.17605/osf.io/",
        "",
    ],
)
async def test_a_doi_not_ending_in_a_guid_sends_nothing(doi):
    sent: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json=_page(_FILE))

    async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as c:
        assert await osf.files(c, doi) == []
        assert sent == []
        # Positive control: the same client lists a real guid's files.
        assert [f.name for f in await osf.files(c, "10.17605/OSF.IO/SV3QH")] == ["Metadata.docx"]
    assert [str(r.url) for r in sent] == [_ROOT]


def test_guid_is_the_lower_cased_last_segment():
    assert osf._guid("10.17605/OSF.IO/SV3QH") == "sv3qh"
    assert osf._guid("10.17605/c97pd") == "c97pd"  # 3 live cos.osf DOIs have no "osf.io/"
    assert osf._guid("10.17605/osf.io/sv3qh?x") is None
    # Only ASCII letters are lower-cased into a guid; a letter that lower-cases to one
    # (KELVIN SIGN to "k") names no OSF guid.
    assert osf._guid("10.17605/OSF.IO/SV3QK") == "sv3qk"
    assert osf._guid("10.17605/OSF.IO/SV3Q\u212a") is None


LIVE = os.environ.get("DATA_AGGREGATOR_MCP_LIVE") == "1"
live_only = pytest.mark.skipif(not LIVE, reason="set DATA_AGGREGATOR_MCP_LIVE=1 to run")


@live_only
async def test_live_a_registration_lists_its_archived_files():
    """A registration DOI answers on /nodes/ and its folders under /registrations/; every
    page passes the check and every file keeps the archive folder in its path."""
    async with httpx.AsyncClient(follow_redirects=True, timeout=60) as c:
        got = await osf.files(c, "10.17605/osf.io/ufpc4")
    assert len(got) >= 9
    assert all(f.name.startswith("Archive of OSF Storage/") for f in got)
    assert all(f.checksum and f.checksum.startswith("md5:") for f in got)


@live_only
async def test_live_forced_paging_passes_the_check():
    """OSF's own next links (here forced at 4 per page) pass the on-API check, and the
    pages hold the folder's whole listing."""
    url: str | None = _DATAFILES + "?page%5Bsize%5D=4"
    seen = 0
    pages = 0
    async with httpx.AsyncClient(follow_redirects=True, timeout=60) as c:
        while url:
            body = await _http.request_json(
                c, "GET", url, service="OSF files", expect=dict, check=osf._check_page
            )
            seen += len(body["data"])
            pages += 1
            url = body["links"]["next"]
    assert (pages, seen) == (3, 10)


_CHILDREN = {"data": [{"id": "ezum7", "type": "nodes"}], "links": {"meta": {"total": 49}}}
_STORAGE = {"data": [{"attributes": {"kind": "folder", "provider": "github"}}]}


@pytest.mark.parametrize(
    ("check", "good", "bad"),
    [
        (osf._check_children, _CHILDREN, _CHILDREN | {"links": {"meta": {"total": "49"}}}),
        (osf._check_children, _CHILDREN, _CHILDREN | {"links": {}}),
        (osf._check_children, _CHILDREN, _CHILDREN | {"data": [{"type": "nodes"}]}),
        (osf._check_children, _CHILDREN, _CHILDREN | {"data": None}),
        (osf._check_storage, _STORAGE, {"data": [{"attributes": {"kind": "folder"}}]}),
        (osf._check_storage, _STORAGE, {"data": None}),
    ],
)
def test_a_component_or_storage_list_missing_what_unlisted_reads_is_refused(check, good, bad):
    check(good)  # positive control: the live shape passes
    with pytest.raises(_http.UpstreamEnvelopeError):
        check(bad)


def _node(children: tuple[int, object], storage: tuple[int, object]) -> httpx.MockTransport:
    """OSF answering a node's component list and its storage list with (status, body)."""

    def handler(request: httpx.Request) -> httpx.Response:
        status, body = children if request.url.path.endswith("/children/") else storage
        return httpx.Response(status, json=body) if body is not None else httpx.Response(status)

    return httpx.MockTransport(handler)


@pytest.mark.parametrize(
    ("children", "storage", "note"),
    [
        (
            (200, _CHILDREN),
            (200, _STORAGE),
            "not listed: the files of its 49 components (osf.io/ezum7, …); its files on github. "
            "Only the node's own OSF storage is listed",
        ),
        # A withheld list (401: a withdrawn or private node) leaves that part out ...
        (
            (401, None),
            (200, _STORAGE),
            "not listed: its files on github. Only the node's own OSF storage is listed",
        ),
        (
            (200, _CHILDREN),
            (401, None),
            "not listed: the files of its 49 components (osf.io/ezum7, …). "
            "Only the node's own OSF storage is listed",
        ),
        # ... and with both withheld there is nothing to say.
        ((401, None), (401, None), None),
        # One component is singular, two plural; every one named is no "…".
        (
            (200, {"data": [{"id": "aaaaa", "type": "nodes"}], "links": {"meta": {"total": 1}}}),
            (200, {"data": []}),
            "not listed: the files of its 1 component (osf.io/aaaaa). "
            "Only the node's own OSF storage is listed",
        ),
        (
            (
                200,
                {
                    "data": [{"id": "aaaaa", "type": "nodes"}, {"id": "bbbbb", "type": "nodes"}],
                    "links": {"meta": {"total": 2}},
                },
            ),
            (200, {"data": []}),
            "not listed: the files of its 2 components (osf.io/aaaaa, osf.io/bbbbb). "
            "Only the node's own OSF storage is listed",
        ),
    ],
)
async def test_unlisted_names_what_each_answered_list_holds(children, storage, note) -> None:
    async with httpx.AsyncClient(transport=_node(children, storage)) as c:
        assert await osf.unlisted(c, "10.17605/osf.io/ezcuj") == note


@pytest.mark.parametrize(
    "doi", ["10.17605/osf.io/sv3qh?page=2", "10.17605/osf.io/..", "10.17605/osf.io/", ""]
)
async def test_unlisted_of_a_doi_not_ending_in_a_guid_is_none_and_sends_nothing(doi) -> None:
    sent: list[str] = []
    node = _node((200, _CHILDREN), (200, _STORAGE))

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request.url.path)
        return node.handle_request(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        assert await osf.unlisted(c, doi) is None
        assert sent == []
        # Positive control: the same client names what a real guid leaves out.
        assert await osf.unlisted(c, "10.17605/OSF.IO/EZCUJ") == (
            "not listed: the files of its 49 components (osf.io/ezum7, …); its files on github. "
            "Only the node's own OSF storage is listed"
        )
    assert sorted(sent) == ["/v2/nodes/ezcuj/children/", "/v2/nodes/ezcuj/files/"]


@pytest.mark.parametrize(
    ("children", "storage", "said"),
    [
        (
            (200, {"data": None}),
            (200, _STORAGE),
            "OSF components returned an unparseable 200 body after 3 tries: "
            "UpstreamEnvelopeError(\"no OSF component list in {'data': None}\")",
        ),
        (
            (200, _CHILDREN),
            (200, {"data": None}),
            "OSF storage returned an unparseable 200 body after 3 tries: "
            "UpstreamEnvelopeError(\"no OSF storage list in {'data': None}\")",
        ),
    ],
)
async def test_unlisted_fails_on_a_list_missing_what_it_reads(children, storage, said) -> None:
    async with httpx.AsyncClient(transport=_node(children, storage)) as c:
        with pytest.raises(UpstreamUnavailableError) as exc:
            await osf.unlisted(c, "10.17605/osf.io/ezcuj")
    assert str(exc.value) == f"[UpstreamUnavailableError] {said}"


def _registration(children: tuple[int, object], storage: tuple[int, object]):
    """OSF as it answers a registration: 404 on /nodes/<guid>/{children,files}/, its
    lists only under /registrations/ (osf.io/jyrua, live 2026-12-10)."""
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        if request.url.path.startswith("/v2/nodes/"):
            return httpx.Response(404, json={"errors": [{"detail": "Not found."}]})
        status, body = children if request.url.path.endswith("/children/") else storage
        return httpx.Response(status, json=body)

    return httpx.MockTransport(handler), seen


async def test_unlisted_reads_a_registrations_lists_where_osf_serves_them() -> None:
    """A registration's DOI resolved through DataCite failed whole: its component list
    answered 404 on /nodes/, and unlisted let that 404 out as "not found"."""
    # Positive control: a node's lists are still read on /nodes/.
    async with httpx.AsyncClient(transport=_node((200, _CHILDREN), (200, _STORAGE))) as c:
        node_note = await osf.unlisted(c, "10.17605/osf.io/ezcuj")
    assert node_note and node_note.startswith("not listed: the files of its 49 components")
    transport, seen = _registration((200, _CHILDREN), (200, _STORAGE))
    async with httpx.AsyncClient(transport=transport) as c:
        note = await osf.unlisted(c, "10.17605/osf.io/jyrua")
    assert note == (
        "not listed: the files of its 49 components (osf.io/ezum7, …); its files on github. "
        "Only the node's own OSF storage is listed"
    )
    assert sorted(seen) == [
        "/v2/nodes/jyrua/children/",
        "/v2/nodes/jyrua/files/",
        "/v2/registrations/jyrua/children/",
        "/v2/registrations/jyrua/files/",
    ]


async def test_unlisted_says_not_found_only_when_neither_path_has_the_guid() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"errors": [{"detail": "Not found."}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        with pytest.raises(
            NotFoundError,
            match=r"^\[NotFoundError\] OSF (components|storage): OSF has no node or "
            r"registration zzzzz \(HTTP 404 on both\)$",
        ):
            await osf.unlisted(c, "10.17605/osf.io/zzzzz")


@live_only
async def test_live_a_registration_doi_resolves_with_its_files() -> None:
    """osf.io/jyrua is a registration: DataCite holds its DOI, OSF lists its files."""
    from data_aggregator_mcp import router

    async with httpx.AsyncClient(follow_redirects=True, timeout=60) as c:
        r = await router.resolve(c, "10.17605/OSF.IO/JYRUA")
        # Positive control: a project's DOI resolves too.
        p = await router.resolve(c, "10.17605/OSF.IO/P3AHN")
    assert r.source == "osf" and r.doi and r.doi.lower() == "10.17605/osf.io/jyrua"
    assert p.source == "osf" and "2 components" in p.truncated["files"]


async def test_unlisted_stops_its_other_list_when_one_fails() -> None:
    """The component and storage lists are asked for at once; when one fails, the other
    is cancelled before the error reaches the caller, not left running after it."""
    gate, ends = asyncio.Event(), []
    not_found = httpx.Response(404, json={"errors": [{"detail": "Not found."}]})

    async def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/children/"):
            return not_found  # on /nodes/ and /registrations/ alike
        try:
            await gate.wait()
        except asyncio.CancelledError:
            ends.append(("cancelled", path))
            raise
        ends.append(("answered", path))
        return httpx.Response(200, json={"data": []})

    # Positive control: with the components listed, both lists are read.
    ok = httpx.Response(200, json={"data": [], "links": {"meta": {"total": 0}}})
    gate.set()

    async def listed(request: httpx.Request) -> httpx.Response:
        return ok if request.url.path.endswith("/children/") else await handler(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(listed)) as c:
        assert await osf.unlisted(c, "10.17605/osf.io/ezcuj") is None
    assert ends == [("answered", "/v2/nodes/ezcuj/files/")]

    gate, ends = asyncio.Event(), []
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        try:
            with pytest.raises(NotFoundError, match=r"OSF has no node or registration ezcuj"):
                await osf.unlisted(c, "10.17605/osf.io/ezcuj")
            assert ends == [("cancelled", "/v2/nodes/ezcuj/files/")]
        finally:
            gate.set()
            others = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
            await asyncio.gather(*others, return_exceptions=True)
