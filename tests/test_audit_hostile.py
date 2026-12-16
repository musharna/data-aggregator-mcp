"""Hostile and malformed input at the public entry points.

Truncated, oversized, wrong-type, unicode, path-traversal and injection-shaped input,
fed to the tool layer, the id router, the pagination cursor, the egress guard, fetch's
on-disk layout, archive extraction, the licence checker, the resource URIs and the
tabular readers. No test here reaches the network: HTTP goes to an
``httpx.MockTransport`` that records every request, and the egress checks use IP
literals, which the system resolver answers without a lookup.

Each test holds the refusal next to the legitimate input that must still work. A test
marked ``xfail(strict=True)`` reproduces a bug that is still in the code; its ``raises=``
pins the failure it reproduces, so it cannot pass by failing for another reason.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import io
import json
import tarfile
import zipfile
from pathlib import Path

import httpx
import pytest
from mcp import types

from data_aggregator_mcp import (
    _cursor,
    archive,
    egress,
    fetch,
    license_compat,
    operate,
    resources,
    router,
    server,
)
from data_aggregator_mcp.errors import (
    DataAggregatorError,
    NotFoundError,
    OperateNotSupportedError,
    UpstreamUnavailableError,
    ValidationError,
)
from data_aggregator_mcp.models import DataResource, FileEntry

# --------------------------------------------------------------------------- helpers


class _Recorder:
    """An httpx transport that answers every request with one canned response and keeps
    the URL each request was sent to (``raw_path`` too: httpx normalizes the path)."""

    def __init__(self, status: int = 404, body: dict | None = None, content: bytes = b"") -> None:
        self.status = status
        self.body = body
        self.content = content
        self.urls: list[str] = []
        self.raw_paths: list[bytes] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.urls.append(str(request.url))
        self.raw_paths.append(request.url.raw_path)
        if self.body is not None:
            return httpx.Response(self.status, json=self.body)
        return httpx.Response(self.status, content=self.content)

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self))


def _record(files: list[FileEntry], rid: str = "zenodo:1") -> DataResource:
    return DataResource(id=rid, source="zenodo", kind="dataset", title="t", files=files)


def _served(bodies: dict[str, bytes]) -> httpx.AsyncClient:
    """A client serving ``bodies`` by URL; any other URL is a 404."""

    def handler(request: httpx.Request) -> httpx.Response:
        body = bodies.get(str(request.url))
        return httpx.Response(200, content=body) if body is not None else httpx.Response(404)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _md5(data: bytes) -> str:
    return "md5:" + hashlib.md5(data).hexdigest()  # noqa: S324 - the checksum format records use


def _zip(members: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _files_under(root: Path) -> list[str]:
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file())


def _token(state: object) -> str:
    return base64.urlsafe_b64encode(json.dumps(state).encode()).decode()


_VALID_CURSOR = {"q": "rice", "size": 10, "offsets": {"zenodo": 10}}


# --------------------------------------------------------------- tool layer (MCP wire)


async def _call(name: str, arguments: dict) -> types.CallToolResult:
    return await server._call_tool(
        None, types.CallToolRequestParams(name=name, arguments=arguments)
    )


@pytest.mark.parametrize(
    ("name", "arguments", "expected"),
    [
        # wrong type: a numeric string is not an integer
        (
            "search",
            {"query": "x", "size": "10"},
            "Input validation error: '10' is not of type 'integer'",
        ),
        # oversized: past the advertised page-size ceiling
        (
            "search",
            {"query": "x", "size": 51},
            "Input validation error: 51 is greater than the maximum of 50",
        ),
        (
            "search",
            {"query": "x", "size": 0},
            "Input validation error: 0 is less than the minimum of 1",
        ),
        # an argument the tool does not declare is refused, not ignored
        (
            "search",
            {"query": "x", "__proto__": {"admin": True}},
            "Input validation error: Additional properties are not allowed ('__proto__' was unexpected)",
        ),
        (
            "search",
            {"query": "x", "kind": "dataset; DROP"},
            "Input validation error: 'dataset; DROP' is not one of ['dataset', 'sequencing_run', 'study', 'publication', 'software']",
        ),
        ("resolve", {}, "Input validation error: 'id' is a required property"),
        (
            "resolve",
            {"id": ["zenodo:1"]},
            "Input validation error: ['zenodo:1'] is not of type 'string'",
        ),
        ("fetch", {"id": None}, "Input validation error: None is not of type 'string'"),
        ("relate", {"ids": ["zenodo:1"]}, "Input validation error: ['zenodo:1'] is too short"),
        (
            "relate",
            {"ids": [f"zenodo:{i}" for i in range(11)]},
            "Input validation error: ['zenodo:0', 'zenodo:1', 'zenodo:2', 'zenodo:3', 'zenodo:4', 'zenodo:5', 'zenodo:6', 'zenodo:7', 'zenodo:8', 'zenodo:9', 'zenodo:10'] is too long",
        ),
        (
            "operate",
            {"id": "zenodo:1", "op": "DROP TABLE data"},
            "Input validation error: 'DROP TABLE data' is not one of ['schema', 'preview', 'head', 'sql', 'peek']",
        ),
        (
            "operate",
            {"id": "zenodo:1", "op": "head", "n": 0},
            "Input validation error: 0 is less than the minimum of 1",
        ),
        (
            "list_sources",
            {"check_health": "yes"},
            "Input validation error: 'yes' is not of type 'boolean'",
        ),
        ("../resolve", {"id": "zenodo:1"}, "unknown tool: ../resolve"),
    ],
)
async def test_tool_layer_refuses_malformed_arguments_before_dispatch(
    name, arguments, expected, monkeypatch
):
    dispatched: list[str] = []

    async def spy(tool, args, ctx=None):
        dispatched.append(tool)
        return {"sources": []}

    monkeypatch.setattr(server, "_dispatch", spy)
    refused = await _call(name, arguments)
    assert refused.is_error is True
    assert [c.text for c in refused.content] == [expected]
    assert dispatched == []
    # Positive control: a well-formed call of the same handler reaches dispatch and
    # travels as a structured, non-error result.
    ok = await _call("list_sources", {})
    assert ok.is_error is False
    assert ok.structured_content == {"sources": []}
    assert dispatched == ["list_sources"]


async def test_tool_layer_reports_a_handler_refusal_as_its_text(monkeypatch):
    # An id no adapter routes travels back as an error result naming the id, not as a
    # JSON-RPC error with the text replaced. (An id holding "/" is a bare DOI, so this one
    # has none; the session client is a recorder all the same, so nothing goes out.)
    rec = _Recorder()
    async with rec.client() as client:
        monkeypatch.setattr(server, "_SHARED_CLIENT", client)
        refused = await _call("resolve", {"id": "\x00..\\..\\etc\\passwd"})
    assert refused.is_error is True
    assert refused.content[0].text.startswith(
        "cannot route id '\\x00..\\\\..\\\\etc\\\\passwd': expected 'zenodo:<id>'"
    )
    assert rec.urls == []
    ok = await _call("list_sources", {})
    assert ok.is_error is False
    assert {s["name"] for s in ok.structured_content["sources"]} >= {"zenodo", "datacite"}


# ------------------------------------------------------------------ id routing (resolve)


@pytest.mark.parametrize(
    ("bad", "refusal", "good", "first_url"),
    [
        (
            "zenodo:../../api/deposit",
            "[NotFoundError] malformed Zenodo id 'zenodo:../../api/deposit'",
            "zenodo:123",
            "https://zenodo.org/api/records/123",
        ),
        (
            "zenodo:1?access_token=x",
            "[NotFoundError] malformed Zenodo id 'zenodo:1?access_token=x'",
            "zenodo:123",
            "https://zenodo.org/api/records/123",
        ),
        (
            # Arabic-Indic digits: str.isdigit() is true, so this routes as a bare id
            "\u0661\u0662\u0663",
            "[NotFoundError] malformed Zenodo id '\u0661\u0662\u0663'",
            "123",
            "https://zenodo.org/api/records/123",
        ),
        (
            "dandi:../x",
            "[NotFoundError] malformed DANDI id 'dandi:../x'",
            "dandi:000001",
            "https://api.dandiarchive.org/api/dandisets/000001/",
        ),
        (
            "gwas:GCST1/../",
            "[NotFoundError] malformed GWAS id 'gwas:GCST1/../'",
            "gwas:GCST000001",
            "https://www.ebi.ac.uk/gwas/rest/api/v2/studies/GCST000001",
        ),
        (
            "kaggle:a/b/../../c",
            "[NotFoundError] malformed Kaggle dataset id 'kaggle:a/b/../../c'",
            "kaggle:a/b",
            "https://www.kaggle.com/api/v1/datasets/view/a/b",
        ),
        (
            "hf:../../api/x",
            "[NotFoundError] malformed HuggingFace id 'hf:../../api/x'",
            "hf:owner/name",
            "https://huggingface.co/api/datasets/owner/name?full=true",
        ),
        (
            "uniprot:P1/../",
            "[NotFoundError] malformed UniProt id 'uniprot:P1/../'",
            "uniprot:P12345",
            "https://rest.uniprot.org/uniprotkb/P12345?format=json",
        ),
        (
            "osf:abc/../x",
            "[NotFoundError] malformed OSF id 'osf:abc/../x'",
            "osf:abc12",
            "https://api.osf.io/v2/nodes/abc12/?embed=contributors&embed=license&embed=identifiers",
        ),
    ],
)
async def test_resolve_refuses_traversal_shaped_ids_before_any_request(
    bad, refusal, good, first_url
):
    rec = _Recorder(status=404)
    async with rec.client() as client:
        with pytest.raises(NotFoundError) as caught:
            await router.resolve(client, bad)
        assert str(caught.value) == refusal
        assert rec.urls == []
        # Positive control: a well-formed id of the same source goes to its endpoint
        # (and the 404 there is a different refusal: "has no", not "malformed").
        with pytest.raises(NotFoundError) as missing:
            await router.resolve(client, good)
    assert "malformed" not in str(missing.value)
    assert rec.urls[0] == first_url


async def test_resolve_refuses_an_unroutable_id_naming_it():
    rec = _Recorder()
    async with rec.client() as client:
        for rid in ("", "   ", ":", "\x00", "ZENODO:1"):
            with pytest.raises(ValueError, match=r"^cannot route id ") as caught:
                await router.resolve(client, rid)
            assert repr(rid) in str(caught.value)
        assert rec.urls == []
        with pytest.raises(NotFoundError, match=r"^\[NotFoundError\] Zenodo has no record id='7'$"):
            await router.resolve(client, " zenodo:7 \n")  # surrounding whitespace is trimmed
    assert rec.urls == ["https://zenodo.org/api/records/7"]


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "_http.doi_path keeps '.'/'..' path segments; httpx normalizes them, so "
        "resolve('datacite:10.1234/../../providers') GETs api.datacite.org/providers and "
        "'10.1234/./x' asks DataCite about a different DOI, 10.1234/x"
    ),
)
async def test_a_doi_with_dot_segments_is_asked_about_as_written():
    rec = _Recorder(status=404)
    async with rec.client() as client:
        # Positive control: an ordinary DOI is asked for under /dois/.
        with pytest.raises(NotFoundError, match=r"DataCite has no DOI '10\.1234/abc'"):
            await router.resolve(client, "datacite:10.1234/abc")
        assert rec.raw_paths == [b"/dois/10.1234/abc"]
        for doi in ("datacite:10.1234/../../providers", "10.1234/./x"):
            rec.raw_paths.clear()
            with contextlib.suppress(DataAggregatorError):
                await router.resolve(client, doi)
            # Either refused before any request, or asked about under /dois/ with the
            # whole DOI: never another endpoint, never another DOI.
            assert all(p.startswith(b"/dois/10.1234/") for p in rec.raw_paths), rec.raw_paths
            assert all(p not in (b"/dois/10.1234/x",) for p in rec.raw_paths), rec.raw_paths


# ------------------------------------------------------------------ pagination cursor


@pytest.mark.parametrize(
    ("token", "message"),
    [
        ("", "invalid or corrupt cursor: Expecting value: line 1 column 1 (char 0)"),
        (
            "\u00e9t\u00e9",
            "invalid or corrupt cursor: string argument should contain only ASCII characters",
        ),
        ("!!!!", "invalid or corrupt cursor: Expecting value: line 1 column 1 (char 0)"),
        (_token(["q", "size", "offsets"]), "invalid or corrupt cursor: missing required fields"),
        (_token({**_VALID_CURSOR, "q": None}), "invalid or corrupt cursor: 'q' must be a string"),
        (
            _token({**_VALID_CURSOR, "size": True}),
            "invalid or corrupt cursor: 'size' must be a positive integer",
        ),
        (
            _token({**_VALID_CURSOR, "size": "10"}),
            "invalid or corrupt cursor: 'size' must be a positive integer",
        ),
        (
            _token({**_VALID_CURSOR, "offsets": {"zenodo": -1}}),
            "invalid or corrupt cursor: offsets must be non-negative integers",
        ),
        (
            _token({**_VALID_CURSOR, "offsets": {"zenodo": 1.5}}),
            "invalid or corrupt cursor: offsets must be non-negative integers",
        ),
        (
            _token({**_VALID_CURSOR, "sources": "zenodo"}),
            "invalid or corrupt cursor: 'sources' must be a list of strings",
        ),
        (
            _token({**_VALID_CURSOR, "filters": {"published_after": 2000, "__class__": 1}}),
            "invalid or corrupt cursor: 'filters' may hold only published_after, published_before and kind",
        ),
        (
            _token({**_VALID_CURSOR, "filters": {"published_after": "2000"}}),
            "invalid or corrupt cursor: year filters must be integers",
        ),
        (
            _token({**_VALID_CURSOR, "variants": ["a"] * 5}),
            "invalid or corrupt cursor: 'variants' must be a list of 1 to 4 strings",
        ),
        (
            _token({**_VALID_CURSOR, "fg": [["organism", []]]}),
            "invalid or corrupt cursor: 'fg' must be a list of at most 5 [name, [terms]] pairs",
        ),
    ],
)
def test_cursor_refuses_crafted_and_corrupt_tokens(token, message):
    with pytest.raises(ValidationError) as caught:
        _cursor.decode(token)
    assert str(caught.value) == f"[ValidationError] {message}"
    # Positive control: a state a search mints round-trips unchanged.
    assert _cursor.decode(_cursor.encode(_VALID_CURSOR)) == _VALID_CURSOR


def test_cursor_refuses_json_nested_past_the_parser_stack():
    deep = base64.urlsafe_b64encode(b"[" * 100_000 + b"]" * 100_000).decode()
    with pytest.raises(ValidationError, match=r"^\[ValidationError\] invalid or corrupt cursor: "):
        _cursor.decode(deep)
    assert _cursor.decode(_cursor.encode(_VALID_CURSOR))["size"] == 10


@pytest.mark.xfail(
    strict=True,
    raises=pytest.fail.Exception,
    reason=(
        "_cursor.decode bounds 'size' only below: a crafted cursor with size=100000 is "
        "accepted, bypassing the search tool's maximum of 50"
    ),
)
def test_cursor_refuses_a_page_size_no_search_can_mint():
    assert _cursor.decode(_token({**_VALID_CURSOR, "size": 50}))["size"] == 50
    with pytest.raises(ValidationError, match="size"):
        _cursor.decode(_token({**_VALID_CURSOR, "size": 100_000}))


# ------------------------------------------------------------------ search parameters


_EMPTY_ZENODO = {"hits": {"hits": [], "total": 0}}


async def test_search_refuses_an_unknown_kind_and_a_missing_query_before_any_request():
    rec = _Recorder(status=200, body=_EMPTY_ZENODO)
    async with rec.client() as client:
        with pytest.raises(ValidationError) as caught:
            await router.search_page(
                client, query="x", kind="dataset' OR '1'='1", sources=["zenodo"]
            )
        assert str(caught.value) == (
            "[ValidationError] unknown kind \"dataset' OR '1'='1\"; valid: "
            "['dataset', 'publication', 'sequencing_run', 'software', 'study']"
        )
        with pytest.raises(ValidationError, match=r"search requires either 'query' or 'cursor'$"):
            await router.search_page(client, query=None, sources=["zenodo"])
        assert rec.urls == []
        page = await router.search_page(client, query="rice", size=1, sources=["zenodo"])
    assert (page.count, page.errors) == (0, {})
    assert all(u.startswith("https://zenodo.org/api/records?") for u in rec.urls)
    assert all("size=1" in u for u in rec.urls)


@pytest.mark.xfail(
    strict=True,
    raises=pytest.fail.Exception,
    reason=(
        "router.search_page never checks size (only the tool schema does, which the "
        "`search --size` CLI bypasses): size=0 is reported as a ZeroDivisionError from "
        "every zenodo stream, and a negative size is sent upstream as size=-3"
    ),
)
@pytest.mark.parametrize("size", [0, -3])
async def test_search_refuses_a_non_positive_page_size_before_any_request(size):
    rec = _Recorder(status=200, body=_EMPTY_ZENODO)
    async with rec.client() as client:
        page = await router.search_page(client, query="rice", size=1, sources=["zenodo"])
        assert page.errors == {}
        rec.urls.clear()
        with pytest.raises(ValidationError):
            await router.search_page(client, query="rice", size=size, sources=["zenodo"])
    assert rec.urls == []


# ------------------------------------------------------------------ egress guard


@pytest.mark.parametrize(
    ("url", "address"),
    [
        ("http://2130706433/", "127.0.0.1"),  # decimal
        ("http://0x7f000001/", "127.0.0.1"),  # hex
        ("http://0177.0.0.1/", "127.0.0.1"),  # octal
        ("http://127.1/", "127.0.0.1"),  # short form
        ("http://[::ffff:127.0.0.1]/", "::ffff:127.0.0.1"),  # v4-mapped
        ("http://[64:ff9b::7f00:1]/", "64:ff9b::7f00:1"),  # NAT64 carrying 127.0.0.1
        ("http://169.254.169.254/latest/meta-data/", "169.254.169.254"),  # cloud metadata
        ("http://0.0.0.0:9200/", "0.0.0.0"),
        ("http://100.64.0.1/", "100.64.0.1"),  # carrier NAT
    ],
)
async def test_egress_refuses_every_spelling_of_a_private_address(url, address, monkeypatch):
    # Real execution at the boundary: the system resolver turns each literal into the
    # address it names, with no DNS lookup.
    monkeypatch.delenv(egress.ALLOW_PRIVATE_ENV, raising=False)
    egress._clear_cache()
    with pytest.raises(ValidationError) as caught:
        await egress.assert_public_url(url, what="fetch data.csv")
    assert f"resolves to the non-public address {address}; refusing to fetch {url}" in str(
        caught.value
    )
    assert str(caught.value).startswith("[ValidationError] fetch data.csv: ")
    # Positive control: a public literal passes the same guard.
    assert await egress.assert_public_url("http://8.8.8.8/data.csv", what="fetch data.csv") is None


@pytest.mark.parametrize(
    ("url", "reason"),
    [
        ("http://[::1/x", "malformed URL (Invalid IPv6 URL)"),
        ("http://example.org:99999/x", "malformed URL (Port out of range 0-65535)"),
        ("http:///x", "URL has no host"),
    ],
)
async def test_egress_refuses_an_unparseable_url_naming_it(url, reason, monkeypatch):
    monkeypatch.delenv(egress.ALLOW_PRIVATE_ENV, raising=False)
    egress._clear_cache()
    with pytest.raises(ValidationError) as caught:
        await egress.assert_public_url(url, what="fetch f")
    assert str(caught.value) == f"[ValidationError] fetch f: {reason}; refusing to fetch {url}"
    assert (
        await egress.assert_public_url("https://[2606:4700:4700::1111]/x", what="fetch f") is None
    )


# ------------------------------------------------------------------ fetch: names on disk


async def test_fetch_keeps_traversal_shaped_file_names_inside_the_record_dir(tmp_path):
    dest = tmp_path / "dest"
    names = {
        "../../escaped.txt": b"1",
        "/etc/abs.txt": b"2",
        "a\\..\\..\\back.txt": b"3",
        "ok.txt": b"good",
    }
    files = [FileEntry(name=n, url=f"https://h.example/{i}") for i, n in enumerate(names)]
    bodies = {f"https://h.example/{i}": b for i, b in enumerate(names.values())}
    async with _served(bodies) as client:
        result = await fetch.fetch_files(client, _record(files), dest=str(dest))
    record_dir = dest / "zenodo" / "1"
    assert _files_under(tmp_path) == [
        "dest/zenodo/1/.dataresource.json",
        "dest/zenodo/1/a/back.txt",
        "dest/zenodo/1/escaped.txt",
        "dest/zenodo/1/etc/abs.txt",
        "dest/zenodo/1/ok.txt",
    ]
    assert (record_dir / "ok.txt").read_bytes() == b"good"
    assert (record_dir / "escaped.txt").read_bytes() == b"1"
    assert result.skipped == []
    assert len(result.paths) == 4


async def test_fetch_refuses_a_nul_in_dest_before_any_request(tmp_path):
    rec = _Recorder(status=200, content=b"x")
    files = [FileEntry(name="a.txt", url="https://h.example/a")]
    async with rec.client() as client:
        with pytest.raises(
            ValidationError, match=r"holds a NUL byte, which no path can; nothing was fetched$"
        ):
            await fetch.fetch_files(client, _record(files), dest=str(tmp_path) + "\x00x")
        assert rec.urls == []
        out = await fetch.fetch_files(client, _record(files), dest=str(tmp_path))
    assert out.paths == [str(tmp_path / "zenodo" / "1" / "a.txt")]


async def test_fetch_refuses_a_non_http_file_url_naming_the_scheme(tmp_path):
    files = [FileEntry(name="a.txt", url="file:///etc/passwd")]
    async with _served({"https://h.example/a": b"x"}) as client:
        with pytest.raises(UpstreamUnavailableError) as caught:
            await fetch.fetch_files(client, _record(files), dest=str(tmp_path))
        assert str(caught.value) == (
            "[UpstreamUnavailableError] fetch a.txt: URL scheme 'file' is not allowed "
            "(only http/https); refusing to fetch file:///etc/passwd"
        )
        good = [FileEntry(name="a.txt", url="https://h.example/a")]
        out = await fetch.fetch_files(client, _record(good), dest=str(tmp_path))
    assert Path(out.paths[0]).read_bytes() == b"x"


@pytest.mark.xfail(
    strict=True,
    raises=ValueError,
    reason=(
        "fetch._relative_path scrubs '..' and roots but not NUL: an uploader file name "
        "'a\\x00b.csv' escapes fetch_files as a bare ValueError ('embedded null character') "
        "after the download, and sinks the record's other files with it"
    ),
)
async def test_fetch_does_not_crash_on_a_nul_in_an_uploaded_file_name(tmp_path):
    files = [
        FileEntry(name="good.csv", url="https://h.example/g"),
        FileEntry(name="a\x00b.csv", url="https://h.example/a"),
    ]
    bodies = {"https://h.example/g": b"g", "https://h.example/a": b"a"}
    async with _served(bodies) as client:
        only_good = await fetch.fetch_files(client, _record(files[:1]), dest=str(tmp_path / "1"))
        assert Path(only_good.paths[0]).read_bytes() == b"g"
        # Fixed: the unusable name is skipped (as an all-'..' name is) or refused with this
        # package's error; either way not a bare ValueError.
        with contextlib.suppress(DataAggregatorError):
            out = await fetch.fetch_files(client, _record(files), dest=str(tmp_path / "2"))
            assert out.skipped == ["a\x00b.csv"]


@pytest.mark.xfail(
    strict=True,
    raises=OSError,
    reason=(
        "fetch writes an uploader file name as given: a 300-character name escapes "
        "fetch_files as a bare OSError(ENAMETOOLONG) and sinks the record's other files"
    ),
)
async def test_fetch_does_not_crash_on_an_overlong_uploaded_file_name(tmp_path):
    long_name = "a" * 300 + ".csv"
    files = [
        FileEntry(name="good.csv", url="https://h.example/g"),
        FileEntry(name=long_name, url="https://h.example/a"),
    ]
    bodies = {"https://h.example/g": b"g", "https://h.example/a": b"a"}
    async with _served(bodies) as client:
        only_good = await fetch.fetch_files(client, _record(files[:1]), dest=str(tmp_path / "1"))
        assert Path(only_good.paths[0]).read_bytes() == b"g"
        with contextlib.suppress(DataAggregatorError):
            await fetch.fetch_files(client, _record(files), dest=str(tmp_path / "2"))


# ------------------------------------------------------------------ archive extraction


@pytest.mark.parametrize(
    ("member", "message"),
    [
        ("../evil.txt", "archive member '../evil.txt' escapes the extraction dir — refusing"),
        (
            "a/../../evil.txt",
            "archive member 'a/../../evil.txt' escapes the extraction dir — refusing",
        ),
        ("/tmp/evil.txt", "archive member '/tmp/evil.txt' escapes the extraction dir — refusing"),
    ],
)
def test_extract_refuses_a_member_that_leaves_dest_and_keeps_nothing(tmp_path, member, message):
    bad = tmp_path / "bad.zip"
    # A good member first: a refusal must also remove what was already written.
    bad.write_bytes(_zip({"first.txt": b"1", member: b"x"}))
    dest = tmp_path / "out"
    with pytest.raises(UpstreamUnavailableError) as caught:
        archive.extract_archive(bad, dest, max_bytes=1_000)
    assert str(caught.value) == f"[UpstreamUnavailableError] {message}"
    assert _files_under(tmp_path) == ["bad.zip"]
    good = tmp_path / "good.zip"
    good.write_bytes(_zip({"first.txt": b"1", "sub/second.txt": b"22"}))
    written = archive.extract_archive(good, dest, max_bytes=1_000)
    assert [p.relative_to(dest.resolve()).as_posix() for p in written] == [
        "first.txt",
        "sub/second.txt",
    ]
    assert (dest / "sub" / "second.txt").read_bytes() == b"22"


def test_extract_refuses_a_tar_link_member(tmp_path):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        link = tarfile.TarInfo("passwd")
        link.type = tarfile.SYMTYPE
        link.linkname = "/etc/passwd"
        tf.addfile(link)
    bad = tmp_path / "bad.tar"
    bad.write_bytes(buf.getvalue())
    with pytest.raises(
        UpstreamUnavailableError, match=r"archive member 'passwd' is a link — refusing$"
    ):
        archive.extract_archive(bad, tmp_path / "out", max_bytes=1_000)
    assert not (tmp_path / "out" / "passwd").exists()
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        info = tarfile.TarInfo("data.txt")
        info.size = 3
        tf.addfile(info, io.BytesIO(b"abc"))
    good = tmp_path / "good.tar"
    good.write_bytes(buf.getvalue())
    archive.extract_archive(good, tmp_path / "out", max_bytes=1_000)
    assert (tmp_path / "out" / "data.txt").read_bytes() == b"abc"


def test_extract_refuses_a_truncated_archive_as_the_archives_error(tmp_path):
    whole = _zip({"a.txt": b"a" * 100})
    cut = tmp_path / "cut.zip"
    cut.write_bytes(whole[: len(whole) // 2])
    with pytest.raises(
        UpstreamUnavailableError,
        match=r"^\[UpstreamUnavailableError\] cut\.zip could not be read as an archive \(BadZipFile: ",
    ):
        archive.extract_archive(cut, tmp_path / "out", max_bytes=1_000)
    ok = tmp_path / "ok.zip"
    ok.write_bytes(whole)
    assert [p.name for p in archive.extract_archive(ok, tmp_path / "out", max_bytes=1_000)] == [
        "a.txt"
    ]


@pytest.mark.xfail(
    strict=True,
    raises=FileExistsError,
    reason=(
        "archive.extract_archive does not handle a member whose path runs through another "
        "member's file ('a/b' then 'a/b/c'): it escapes as a bare FileExistsError"
    ),
)
def test_extract_refuses_a_member_nested_under_a_file_member(tmp_path):
    ok = tmp_path / "ok.zip"
    ok.write_bytes(_zip({"a/b": b"x", "a/c": b"y"}))
    assert len(archive.extract_archive(ok, tmp_path / "ok", max_bytes=1_000)) == 2
    bad = tmp_path / "bad.zip"
    bad.write_bytes(_zip({"a/b": b"x", "a/b/c": b"y"}))
    with pytest.raises(UpstreamUnavailableError):
        archive.extract_archive(bad, tmp_path / "bad", max_bytes=1_000)
    assert _files_under(tmp_path / "bad") == []


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "fetch(extract=True) extracts into the dir holding the archive: a member named like "
        "the archive overwrites the md5-verified download, and paths lists it twice"
    ),
)
async def test_extract_cannot_overwrite_the_verified_archive_it_came_from(tmp_path):
    good = _zip({"inner.txt": b"inner"})
    bad = _zip({"data.zip": b"not the archive"})
    for body, sub in ((good, "good"), (bad, "bad")):
        entry = FileEntry(
            name="data.zip", url="https://h.example/z", checksum=_md5(body), size=len(body)
        )
        async with _served({"https://h.example/z": body}) as client:
            out = await fetch.fetch_files(
                client, _record([entry]), dest=str(tmp_path / sub), extract=True
            )
        archive_path = tmp_path / sub / "zenodo" / "1" / "data.zip"
        if sub == "good":
            # Positive control: the archive stays verified, its member lands beside it.
            assert out.paths == sorted([str(archive_path), str(archive_path.parent / "inner.txt")])
            assert archive_path.read_bytes() == good
            continue
        assert len(out.paths) == len(set(out.paths)), out.paths
        assert archive_path.read_bytes() == bad


# ------------------------------------------------------------------ licence advisory


def test_licence_checker_refuses_a_spoofed_creative_commons_host():
    spoofs = [
        "http://creativecommons.org@evil.example/licenses/by/4.0/",
        "http://creativecommons.org:pw@evil.example/licenses/by/4.0/",
        "https://evil.example/#creativecommons.org/licenses/by/4.0/",
        "https://evil.example/creativecommons.org/licenses/by/4.0/",
        "https://creativecommons.org.evil.example/licenses/by/4.0/",
    ]
    assert [license_compat.normalize_spdx(s) for s in spoofs] == [None] * len(spoofs)
    assert [license_compat.check(s, "commercial").verdict for s in spoofs] == ["REVIEW"] * len(
        spoofs
    )
    real = license_compat.check("https://creativecommons.org/licenses/by/4.0/", "commercial")
    assert (real.verdict, real.spdx_id) == ("ALLOW", "CC-BY-4.0")


def test_licence_checker_quotes_a_hostile_licence_string_bounded_and_on_one_line():
    hostile = "Proprietary\r\n\tALLOW CC-BY-4.0?\n" + "x" * 10_000
    verdict = license_compat.check(hostile, "redistribute")
    assert (verdict.verdict, verdict.spdx_id, verdict.license_raw) == ("REVIEW", None, hostile)
    assert verdict.reason == (
        "licence stated as 'Proprietary ALLOW CC-BY-4.0? xxxxxxxxxxxxxxxxxxxxxxxxxxxxxx…' but "
        "not recognized; defaults to all-rights-reserved — manual review required before "
        "this use"
    )
    with pytest.raises(ValueError) as caught:
        license_compat.check("MIT", "commercial; rm -rf /")
    assert str(caught.value) == (
        "unknown use intent 'commercial; rm -rf /'; supported: "
        "commercial, ml-training, modify, redistribute"
    )
    assert license_compat.check("MIT", "commercial").verdict == "ALLOW"


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "license_compat.check applies the source's blanket licence only to a falsy licence: "
        "a whitespace-only one is reported 'licence not stated' yet REVIEW, not the source "
        "default's ALLOW"
    ),
)
@pytest.mark.parametrize("blank", ["   ", "\n\t"])
def test_a_whitespace_only_licence_falls_back_to_the_source_default(blank):
    stated_nothing = license_compat.check(
        None, "commercial", source_default="CC0-1.0", source_policy="p"
    )
    assert (stated_nothing.verdict, stated_nothing.spdx_id) == ("ALLOW", "CC0-1.0")
    blank_verdict = license_compat.check(
        blank, "commercial", source_default="CC0-1.0", source_policy="p"
    )
    assert (blank_verdict.verdict, blank_verdict.spdx_id) == ("ALLOW", "CC0-1.0")


# ------------------------------------------------------------------ resource URIs


@pytest.mark.parametrize(
    "uri",
    [
        "dataresource://record/zenodo%3A1?x=1",
        "dataresource://record/zenodo%3A1#frag",
        "dataresource://user:pw@record/zenodo%3A1",
        "dataresource://record:80/zenodo%3A1",
        "dataresource://record/",
        "dataresource://catalog/../record/zenodo%3A1",
        "data://record/zenodo%3A1",
    ],
)
def test_resource_uri_refuses_anything_but_host_and_path(uri):
    assert resources.parse_record_id(uri) is None
    assert (
        resources.parse_record_id(resources.record_uri("datacite:10.1/a#b?c"))
        == "datacite:10.1/a#b?c"
    )


@pytest.mark.parametrize(
    ("uri", "as_written"),
    [
        ("dataresource://record/10.5061/dryad.x/../y", "10.5061/dryad.x/../y"),
        pytest.param(
            "dataresource://record/zenodo:1\t23",
            "zenodo:1\t23",
            marks=pytest.mark.xfail(
                strict=True,
                raises=AssertionError,
                reason=(
                    "resources.parse_record_id reads the id from a WHATWG-normalized URL: "
                    "tabs are removed, so 'record/zenodo:1<TAB>23' resolves zenodo:123, a "
                    "record the caller did not name"
                ),
            ),
        ),
    ],
)
def test_resource_uri_never_names_a_record_other_than_the_one_written(uri, as_written):
    encoded = resources.record_uri(as_written)
    assert resources.parse_record_id(encoded) == as_written
    assert resources.parse_record_id(uri) in (None, as_written)


# ------------------------------------------------------------------ operate


async def test_operate_refuses_bad_arguments_before_resolving(monkeypatch, tmp_path):
    pytest.importorskip("duckdb")
    pytest.importorskip("pyarrow")
    resolved: list[str] = []
    csv = tmp_path / "t.csv"
    csv.write_text("a,b\n1,x\n")

    async def fake_resolve(client, rid):
        resolved.append(rid)
        return _record([FileEntry(name="t.csv", url=csv.as_uri())], rid=rid)

    monkeypatch.setattr(router, "resolve", fake_resolve)
    monkeypatch.setenv("DATA_AGGREGATOR_MCP_ALLOW_FILE_URLS", "1")
    cases = [
        (
            {"op": "drop"},
            "unknown op 'drop'; expected one of ('schema', 'preview', 'head', 'sql', 'peek')",
        ),
        ({"op": "sql"}, "op='sql' requires a query"),
        ({"op": "sql", "query": ""}, "op='sql' requires a query"),
        ({"op": "head", "n": 0}, "n must be a positive integer; got 0"),
        ({"op": "head", "n": -3}, "n must be a positive integer; got -3"),
        ({"op": "head", "n": True}, "n must be a positive integer; got True"),
        ({"op": "head", "n": "5"}, "n must be a positive integer; got '5'"),
    ]
    for kwargs, message in cases:
        op = kwargs.pop("op")
        with pytest.raises(ValidationError) as caught:
            await operate.run(None, "zenodo:1", op, **kwargs)
        assert str(caught.value) == f"[ValidationError] {message}"
    assert resolved == []
    # Positive control: a well-formed op reads the file.
    out = await operate.run(None, "zenodo:1", "schema")
    assert out["columns"] == [{"name": "a", "type": "string"}, {"name": "b", "type": "string"}]
    assert resolved == ["zenodo:1"]


@pytest.mark.parametrize(
    ("url", "scheme"),
    [
        ("ftp://h.example/t.csv", "ftp"),
        ("javascript:alert(1)//t.csv", "javascript"),
        ("s3://b/t.csv", "s3"),
    ],
)
async def test_operate_refuses_a_file_url_outside_http(monkeypatch, tmp_path, url, scheme):
    pytest.importorskip("duckdb")
    pytest.importorskip("pyarrow")
    csv = tmp_path / "t.csv"
    csv.write_text("a\n1\n")
    target = {"url": url}

    async def fake_resolve(client, rid):
        return _record([FileEntry(name="t.csv", url=target["url"])], rid=rid)

    monkeypatch.setattr(router, "resolve", fake_resolve)
    with pytest.raises(OperateNotSupportedError) as caught:
        await operate.run(None, "zenodo:1", "schema")
    assert str(caught.value) == (
        f"[OperateNotSupportedError] URL scheme {scheme!r} is not allowed for operate "
        f"(only http/https): {url}"
    )
    # file:// without the operator opt-in is refused the same way ...
    target["url"] = csv.as_uri()
    with pytest.raises(OperateNotSupportedError, match=r"URL scheme 'file' is not allowed"):
        await operate.run(None, "zenodo:1", "schema")
    # ... and read with it (positive control).
    monkeypatch.setenv("DATA_AGGREGATOR_MCP_ALLOW_FILE_URLS", "1")
    assert (await operate.run(None, "zenodo:1", "schema"))["columns"] == [
        {"name": "a", "type": "string"}
    ]


@pytest.mark.parametrize(
    ("query", "message"),
    [
        ("SELECT 1; DROP TABLE data", "operate sql accepts a single statement only"),
        (
            "SELECT * FROM data; SELECT * FROM duckdb_settings()",
            "operate sql accepts a single statement only",
        ),
        ("ATTACH '/tmp/x.db' AS x", "operate sql accepts a read-only SELECT/WITH query only"),
        ("COPY data TO '/tmp/out.csv'", "operate sql accepts a read-only SELECT/WITH query only"),
        (
            "SET enable_external_access=true",
            "operate sql accepts a read-only SELECT/WITH query only",
        ),
        ("CALL pragma_version()", "operate sql accepts a read-only SELECT/WITH query only"),
        ("INSTALL httpfs", "operate sql accepts a read-only SELECT/WITH query only"),
        ("-- only a comment", "operate sql accepts a read-only SELECT/WITH query only"),
    ],
)
def test_operate_sql_accepts_one_select_only(query, message):
    duckdb = pytest.importorskip("duckdb")
    from data_aggregator_mcp import duckquery

    with pytest.raises(ValidationError) as caught:
        duckquery._validate_select(query)
    assert str(caught.value) == f"[ValidationError] {message}"
    # Positive control: a ';' inside a string literal is not a statement break.
    legit = "SELECT * FROM data WHERE go = 'GO:1;GO:2' -- trailing comment"
    assert duckquery._validate_select(legit) == legit
    assert duckdb.extract_statements(legit)[0].type == duckdb.StatementType.SELECT


# ------------------------------------------------------------------ tabular preview


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "tabular._preview_csv reads with csv.DictReader and no restkey: a row with more "
        "cells than the header gains a key None (sent as 'null' in the text content and "
        "'None' in structuredContent) holding the extra cells as a list"
    ),
)
async def test_csv_preview_rows_hold_only_the_declared_columns(tmp_path):
    pytest.importorskip("pyarrow")
    from data_aggregator_mcp import tabular

    clean = tmp_path / "clean.csv"
    clean.write_text("a,b\n1,2\n5,6\n")
    out = await tabular.preview(clean.as_uri(), "clean.csv", n=5)
    assert out["rows"] == [{"a": "1", "b": "2"}, {"a": "5", "b": "6"}]
    ragged = tmp_path / "ragged.csv"
    ragged.write_text("a,b\n1,2,3,4\n5,6\n")
    out = await tabular.preview(ragged.as_uri(), "ragged.csv", n=5)
    names = {c["name"] for c in out["columns"]}
    assert names == {"a", "b"}
    assert all(set(row) <= names for row in out["rows"]), out["rows"]


async def test_csv_schema_reads_hostile_header_cells_verbatim(tmp_path):
    pytest.importorskip("pyarrow")
    from data_aggregator_mcp import tabular

    header = '"=cmd|\' /c calc\'!A1","<script>x</script>","a""b","\u202eevil","\x00nul"\n'
    f = tmp_path / "h.csv"
    f.write_text(header + "1,2,3,4,5\n", encoding="utf-8")
    out = await tabular.schema(f.as_uri(), "h.csv")
    assert [c["name"] for c in out["columns"]] == [
        "=cmd|' /c calc'!A1",
        "<script>x</script>",
        'a"b',
        "\u202eevil",
        "\x00nul",
    ]
    assert out["format"] == "csv"
    assert "truncated" not in out
    # A header cut by the sniff window says so instead of passing as a whole header.
    wide = tmp_path / "wide.csv"
    wide.write_text("c" * 70_000)
    cut = await tabular.schema(wide.as_uri(), "wide.csv")
    assert cut["truncated"] is True


# ------------------------------------------------------------------ fetch selection


async def test_fetch_glob_is_matched_literally_and_a_miss_names_the_files(tmp_path):
    files = [
        FileEntry(name="a[1].csv", url="https://h.example/a"),
        FileEntry(name="b.csv", url="https://h.example/b"),
    ]
    async with _served({"https://h.example/a": b"A", "https://h.example/b": b"B"}) as client:
        with pytest.raises(ValidationError) as caught:
            await fetch.fetch_files(client, _record(files), dest=str(tmp_path), files="../*")
        assert str(caught.value) == (
            "[ValidationError] files='../*' matched none of the 2 file(s) in zenodo:1: a[1].csv, b.csv"
        )
        out = await fetch.fetch_files(
            client, _record(files), dest=str(tmp_path), files="a[[]1].csv"
        )
    assert out.paths == [str(tmp_path / "zenodo" / "1" / "a[1].csv")]


async def test_fetch_byte_ceiling_holds_against_an_understated_size(tmp_path):
    body = b"x" * 4096
    entry = FileEntry(name="big.bin", url="https://h.example/big", size=1)  # the record lies
    async with _served({"https://h.example/big": body}) as client:
        with pytest.raises(
            DataAggregatorError, match=r"stream exceeded max_bytes while fetching big\.bin$"
        ):
            await fetch.fetch_files(
                client, _record([entry]), dest=str(tmp_path / "a"), max_bytes=100
            )
        assert _files_under(tmp_path / "a" / "zenodo" / "1") == []
        out = await fetch.fetch_files(
            client, _record([entry]), dest=str(tmp_path / "b"), max_bytes=100, force=True
        )
    assert out.bytes == 4096
