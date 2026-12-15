"""API-misuse audit: calls made in the wrong order, twice, with the wrong types or after
close, and whether the caller then gets a clear error rather than silently wrong data.

No test reaches the network: HTTP goes to ``httpx.MockTransport``, the operate engines
read local files, and DuckDB's ``INSTALL httpfs`` (which downloads an extension and
is not needed to read a local copy) is replaced by a no-op statement.

A test marked ``xfail(strict=True, raises=AssertionError)`` reproduces a bug in the
current code: it fails on an assertion that names what the caller sees, so it cannot
pass by failing for some other reason, and it turns into an unexpected pass (a red
run) once the bug is fixed. Every test, xfail or not, first drives the legitimate path
and asserts its exact result, so a fixture that never reaches the code shows up as a
failed control rather than as a pass.
"""

from __future__ import annotations

import asyncio
import hashlib
import zipfile
from pathlib import Path

import httpx
import pytest
from mcp import types

from data_aggregator_mcp import _cursor, _http, archive, fetch, operate, router, server, skills
from data_aggregator_mcp._ratelimit import TokenBucket
from data_aggregator_mcp.errors import (
    UpstreamUnavailableError,
    ValidationError,
)
from data_aggregator_mcp.models import DataResource, FileEntry

try:  # the operate engines are an optional extra; the other tests run without them
    import duckdb  # noqa: F401
    import pyarrow as pa
    import pyarrow.parquet as pq

    from data_aggregator_mcp import duckquery, tabular

    _HAVE_OPERATE = True
except ImportError:
    _HAVE_OPERATE = False

needs_operate = pytest.mark.skipif(not _HAVE_OPERATE, reason="needs the [operate] extra")


async def _outcome(coro):
    """The coroutine's result, or the exception it raised (so an xfail test fails on
    an ``assert`` naming what the caller got, never on an unrelated raise)."""
    try:
        return await coro
    except Exception as exc:  # noqa: BLE001 - returned for the caller to assert on
        return exc


@pytest.fixture
def offline_duckdb(monkeypatch):
    """Read local copies without ``INSTALL httpfs``, which downloads an extension."""
    monkeypatch.setattr(duckquery, "_LOAD_HTTPFS", "SELECT 1;")


@pytest.fixture
def csv_file(tmp_path):
    p = tmp_path / "t.csv"
    p.write_text("id,name\n1,a\n2,b\n")
    return p


def _resource(rid: str = "zenodo:1", files: list[FileEntry] | None = None) -> DataResource:
    return DataResource(id=rid, source="zenodo", kind="dataset", title="t", files=files or [])


@pytest.fixture
def fake_resolve(monkeypatch):
    """Replace ``router.resolve``; returns the list of ids it was asked for."""
    calls: list[str] = []
    resources: dict[str, DataResource] = {}

    async def resolve(client, rid):
        calls.append(rid)
        return resources.get(rid) or _resource(rid.strip())

    monkeypatch.setattr(router, "resolve", resolve)
    monkeypatch.setattr(operate, "OPERATE_AVAILABLE", True)
    monkeypatch.setenv("DATA_AGGREGATOR_MCP_ALLOW_FILE_URLS", "1")
    calls_and_resources = (calls, resources)
    return calls_and_resources


# --- the serve session's HTTP client: entered twice, used after close -----------------


async def test_shared_http_client_refuses_a_nested_session_and_keeps_the_outer_open():
    async with server.shared_http_client():
        outer = server._SHARED_CLIENT
        assert isinstance(outer, httpx.AsyncClient) and not outer.is_closed
        with pytest.raises(RuntimeError, match=r"^shared_http_client is already active$"):
            async with server.shared_http_client():
                pass
        # The refused entry must not have torn down the session it collided with.
        assert server._SHARED_CLIENT is outer and not outer.is_closed
        async with server._http_client() as c:
            assert c is outer
    assert server._SHARED_CLIENT is None and outer.is_closed
    # After the session ends, a dispatch gets a fresh client of its own, never the
    # closed one, and that client is closed when the dispatch ends.
    async with server._http_client() as fresh:
        assert fresh is not outer and not fresh.is_closed
    assert fresh.is_closed


async def test_request_json_on_a_closed_client_says_so_and_is_not_retried(monkeypatch):
    sent: list[str] = []
    slept: list[float] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(str(request.url))
        return httpx.Response(200, json={"ok": 1})

    async def no_sleep(seconds: float) -> None:
        slept.append(seconds)

    monkeypatch.setattr(_http.asyncio, "sleep", no_sleep)
    client = httpx.AsyncClient(transport=httpx.MockTransport(answer))
    url = "https://api.example/x"
    body = await _http.request_json(client, "GET", url, service="svc", expect=dict)
    assert body == {"ok": 1} and sent == [url]

    await client.aclose()
    with pytest.raises(RuntimeError) as ei:
        await _http.request_json(client, "GET", url, service="svc", expect=dict)
    # httpx's own error, which names the cause; not an UpstreamUnavailableError (a
    # RuntimeError subclass) that would read as "the upstream is down".
    assert type(ei.value) is RuntimeError
    assert str(ei.value) == "Cannot send a request, as the client has been closed."
    assert sent == [url] and slept == []


async def test_max_retries_below_one_is_refused_before_any_request():
    sent: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(str(request.url))
        return httpx.Response(200, json=[1, 2])

    async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
        url = "https://api.example/list"
        got = await _http.request_json(
            client, "GET", url, service="svc", expect=list, max_retries=1
        )
        assert got == [1, 2] and sent == [url]
        with pytest.raises(ValueError, match=r"^max_retries must be at least 1, got 0$"):
            await _http.request_json(client, "GET", url, service="svc", expect=list, max_retries=0)
    assert sent == [url]


# --- the rate limiter outlives an event loop ------------------------------------------


def test_token_bucket_keeps_its_state_but_not_its_lock_across_event_loops():
    """The buckets are module-level and the search CLI (and every test) runs a fresh
    loop. A contended asyncio.Lock binds to its loop, so one shared lock made the next
    loop's contended acquire raise; the token state must still carry over."""
    clock = [0.0]
    slept: list[float] = []

    async def sleep(seconds: float) -> None:
        slept.append(seconds)
        clock[0] += seconds
        await asyncio.sleep(0)  # yield while holding the lock, so the next caller waits on it

    bucket = TokenBucket(2.0, 1.0, now=lambda: clock[0], sleep=sleep)

    async def three() -> None:
        await asyncio.gather(bucket.acquire(), bucket.acquire(), bucket.acquire())

    asyncio.run(three())
    # One token in hand, then two waits of half a second at 2 tokens/s.
    assert slept == [0.5, 0.5] and clock[0] == 1.0
    asyncio.run(three())
    # The second loop starts with the bucket empty (state shared), so all three wait.
    assert slept == [0.5, 0.5, 0.5, 0.5, 0.5] and clock[0] == 2.5


# --- cursors: a decoded state, None or a number passed where the token goes -----------


@pytest.mark.parametrize(
    ("bad", "named"),
    [
        ({"q": "coral", "size": 10, "offsets": {"zenodo": 0}}, "not 'dict'"),
        (None, "not 'NoneType'"),
        (12, "not 'int'"),
    ],
)
def test_cursor_decode_refuses_a_value_that_is_not_a_token(bad, named):
    state = {"q": "coral", "size": 10, "offsets": {"zenodo": 0}}
    assert _cursor.decode(_cursor.encode(state)) == state
    with pytest.raises(ValidationError) as ei:
        _cursor.decode(bad)
    msg = str(ei.value)
    assert msg.startswith("[ValidationError] invalid or corrupt cursor: ")
    assert named in msg


# --- relate: a string for the list, the same id twice --------------------------------


async def test_relate_refuses_a_comma_joined_string_without_resolving(fake_resolve):
    calls, _ = fake_resolve
    async with httpx.AsyncClient() as client:
        ok = await router.relate(client, ["zenodo:1", "zenodo:2"])
        assert ok.resolved == ["zenodo:1", "zenodo:2"] and calls == ["zenodo:1", "zenodo:2"]
        with pytest.raises(
            ValidationError, match=r"^\[ValidationError\] relate needs at least 2 ids$"
        ):
            await router.relate(client, "zenodo:1,zenodo:2")
    assert calls == ["zenodo:1", "zenodo:2"]  # the refused call resolved nothing


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="router.relate counts a repeated id as a second resource: ['zenodo:1', 'zenodo:1'] "
    "(valid on the wire, the schema has no uniqueItems) resolves it twice and answers "
    "'no structural relationships detected among 2 resources' instead of refusing",
)
async def test_relate_refuses_the_same_id_given_twice(fake_resolve):
    calls, _ = fake_resolve
    async with httpx.AsyncClient() as client:
        ok = await router.relate(client, ["zenodo:1", "zenodo:2"])
        assert ok.note == "no structural relationships detected among 2 resources"
        calls.clear()
        got = await _outcome(router.relate(client, ["zenodo:1", "zenodo:1"]))
    assert isinstance(got, ValidationError), f"caller got {got!r}"
    assert calls == []


# --- resolve's cache hands out the object it keeps ------------------------------------


def _zenodo_record() -> dict:
    return {
        "id": 7654321,
        "doi": "10.5281/zenodo.7654321",
        "metadata": {
            "title": "Phelipanche small RNA dataset",
            "creators": [{"name": "Zangishei, Z."}],
            "publication_date": "2022-06-01",
            "resource_type": {"type": "dataset"},
            "license": {"id": "cc-by-4.0"},
        },
        "files": [
            {
                "key": "reads.fastq.gz",
                "size": 12345,
                "checksum": "md5:0123abc",
                "links": {
                    "self": "https://zenodo.org/api/records/7654321/files/reads.fastq.gz/content"
                },
            }
        ],
    }


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="router.resolve returns the very DataResource its TTL cache holds (a mutable "
    "pydantic model), so a caller that edits its result (r.files = [...]) changes what "
    "every later resolve of that id returns for the next hour",
)
async def test_editing_a_resolved_record_does_not_change_the_next_resolve():
    sent: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(str(request.url))
        return httpx.Response(200, json=_zenodo_record())

    async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
        first = await router.resolve(client, "zenodo:7654321")
        assert first.title == "Phelipanche small RNA dataset"
        assert [f.name for f in first.files] == ["reads.fastq.gz"]
        # A library caller narrows the record to the files it wants before fetch_files.
        first.files = []
        first.title = "edited by the caller"
        second = await router.resolve(client, "zenodo:7654321")
    assert sent == ["https://zenodo.org/api/records/7654321"]  # the cache did answer
    assert second.title == "Phelipanche small RNA dataset", f"resolve returned {second.title!r}"
    assert [f.name for f in second.files] == ["reads.fastq.gz"]


# --- search: a string where the list of sources goes ----------------------------------


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason='router._select iterates sources="zenodo" (a str, not a list) by character '
    "and raises a bare ValueError \"unknown source 'z'\", naming a letter the caller "
    "never sent instead of saying sources must be a list",
)
async def test_search_sources_given_as_a_string_is_refused_by_name():
    assert list(router._select(["zenodo"])) == ["zenodo"]
    async with httpx.AsyncClient() as client:
        got = await _outcome(router.search_page(client, query="coral", sources="zenodo"))
    assert isinstance(got, ValidationError), f"caller got {type(got).__name__}: {got}"
    assert "'zenodo'" in str(got)


# --- the MCP wire: unknown tool, wrong argument types ----------------------------------


@pytest.mark.parametrize(
    ("name", "arguments", "text"),
    [
        ("nope", {}, "unknown tool: nope"),
        (
            "search",
            {"query": "x", "size": "10"},
            "Input validation error: '10' is not of type 'integer'",
        ),
        (
            "relate",
            {"ids": "zenodo:1,zenodo:2"},
            "Input validation error: 'zenodo:1,zenodo:2' is not of type 'array'",
        ),
        (
            "operate",
            {"id": "zenodo:1", "op": "head", "columns": "id"},
            "Input validation error: 'id' is not of type 'array'",
        ),
    ],
)
async def test_wire_refuses_unknown_tools_and_wrong_types_as_error_results(
    monkeypatch, name, arguments, text
):
    sent: list[str] = []

    def refuse(request: httpx.Request) -> httpx.Response:
        sent.append(str(request.url))
        return httpx.Response(599)

    # Were the argument check ever skipped, the call would reach this client, never a host.
    client = httpx.AsyncClient(transport=httpx.MockTransport(refuse))
    monkeypatch.setattr(server, "_SHARED_CLIENT", client)
    ok = await server._call_tool(
        None, types.CallToolRequestParams(name="list_sources", arguments={})
    )
    assert ok.is_error is not True
    assert ok.structured_content is not None
    assert [s["name"] for s in ok.structured_content["sources"]] == [
        s["name"] for s in server._SOURCES
    ]
    bad = await server._call_tool(None, types.CallToolRequestParams(name=name, arguments=arguments))
    await client.aclose()
    assert bad.is_error is True
    assert [c.text for c in bad.content] == [text]
    assert sent == []


# --- operate: wrong types, missing arguments, order of checks --------------------------


@needs_operate
@pytest.mark.parametrize("n", [True, "5", 0, -1, 2.0])
async def test_operate_refuses_a_row_count_that_is_not_a_positive_int_before_resolving(
    fake_resolve, csv_file, n
):
    calls, resources = fake_resolve
    resources["zenodo:1"] = _resource(files=[FileEntry(name="t.csv", url=csv_file.as_uri())])
    async with httpx.AsyncClient() as client:
        out = await operate.run(client, "zenodo:1", "preview", n=1)
        assert out["rows"] == [{"id": "1", "name": "a"}] and calls == ["zenodo:1"]
        with pytest.raises(ValidationError) as ei:
            await operate.run(client, "zenodo:1", "preview", n=n)
    assert str(ei.value) == f"[ValidationError] n must be a positive integer; got {n!r}"
    assert calls == ["zenodo:1"]


@needs_operate
@pytest.mark.parametrize("query", [None, ""])
async def test_operate_sql_without_a_query_is_refused_before_resolving(
    fake_resolve, csv_file, offline_duckdb, query
):
    calls, resources = fake_resolve
    resources["zenodo:1"] = _resource(files=[FileEntry(name="t.csv", url=csv_file.as_uri())])
    async with httpx.AsyncClient() as client:
        out = await operate.run(client, "zenodo:1", "sql", query="SELECT name FROM data")
        assert out["rows"] == [{"name": "a"}, {"name": "b"}] and calls == ["zenodo:1"]
        with pytest.raises(
            ValidationError, match=r"^\[ValidationError\] op='sql' requires a query$"
        ):
            await operate.run(client, "zenodo:1", "sql", query=query)
    assert calls == ["zenodo:1"]


@needs_operate
async def test_sql_with_two_statements_is_refused_before_the_source_is_read(
    csv_file, tmp_path, offline_duckdb
):
    out = await duckquery.run_sql(csv_file.as_uri(), "t.csv", "SELECT id FROM data")
    assert out["rows"] == [{"id": 1}, {"id": 2}]
    missing = (tmp_path / "missing.csv").as_uri()  # reading it would raise an I/O error
    with pytest.raises(
        ValidationError, match=r"^\[ValidationError\] operate sql accepts a single statement only$"
    ):
        await duckquery.run_sql(missing, "missing.csv", "SELECT 1; SELECT 2")


@needs_operate
@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason='operate.run type-checks n but not columns: columns="id" (a str) is '
    "projected one character at a time, so a file with columns i and d silently "
    "answers with those instead of refusing",
)
async def test_operate_head_columns_given_as_a_string_is_refused(
    fake_resolve, tmp_path, offline_duckdb
):
    _, resources = fake_resolve
    p = tmp_path / "w.csv"
    p.write_text("id,i,d\n1,x,y\n")
    resources["zenodo:1"] = _resource(files=[FileEntry(name="w.csv", url=p.as_uri())])
    async with httpx.AsyncClient() as client:
        out = await operate.run(client, "zenodo:1", "head", columns=["id"])
        assert out["rows"] == [{"id": 1}]
        got = await _outcome(operate.run(client, "zenodo:1", "head", columns="id"))
    assert isinstance(got, ValidationError), f"caller got {got!r}"


@needs_operate
@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="duckquery._run maps each row with dict(zip(names, row)), so a query whose "
    "result names a column twice (SELECT a.id, b.id ... or name AS id) keeps one value "
    "per name: 'columns' lists two columns while every row silently holds one",
)
async def test_sql_result_with_a_repeated_column_name_keeps_every_value(csv_file, offline_duckdb):
    ok = await duckquery.run_sql(csv_file.as_uri(), "t.csv", "SELECT id, name FROM data")
    assert ok["rows"] == [{"id": 1, "name": "a"}, {"id": 2, "name": "b"}]
    got = await _outcome(
        duckquery.run_sql(csv_file.as_uri(), "t.csv", "SELECT id, name AS id FROM data")
    )
    if isinstance(got, ValidationError):
        return  # refusing the ambiguous names is a clear answer too
    assert not isinstance(got, Exception), f"caller got {got!r}"
    assert [c["type"] for c in got["columns"]] == ["BIGINT", "VARCHAR"]
    assert [sorted(map(str, r.values())) for r in got["rows"]] == [["1", "a"], ["2", "b"]], (
        f"rows hold {got['rows']}"
    )


@needs_operate
@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="tabular.preview builds each row as a dict keyed by column name (csv.DictReader, "
    "pyarrow to_pylist), so a file with a repeated header loses all but the last such "
    "column's values while 'columns' still lists both; operate head keeps both (value_1)",
)
@pytest.mark.parametrize("fmt", ["csv", "parquet"])
async def test_preview_of_a_repeated_header_keeps_every_value(tmp_path, fmt):
    good = tmp_path / f"good.{fmt}"
    dup = tmp_path / f"dup.{fmt}"
    if fmt == "csv":
        good.write_text("id,a,b\n1,x,y\n")
        dup.write_text("id,v,v\n1,x,y\n")
    else:
        cols = [pa.array([1]), pa.array(["x"]), pa.array(["y"])]
        pq.write_table(pa.Table.from_arrays(cols, names=["id", "a", "b"]), good)
        pq.write_table(pa.Table.from_arrays(cols, names=["id", "v", "v"]), dup)
    ok = await tabular.preview(good.as_uri(), good.name, n=5)
    assert [c["name"] for c in ok["columns"]] == ["id", "a", "b"]
    assert [sorted(map(str, r.values())) for r in ok["rows"]] == [["1", "x", "y"]]
    got = await tabular.preview(dup.as_uri(), dup.name, n=5)
    assert [c["name"] for c in got["columns"]] == ["id", "v", "v"]
    assert [sorted(map(str, r.values())) for r in got["rows"]] == [["1", "x", "y"]], (
        f"rows hold {got['rows']}"
    )


# --- fetch: the same call twice, a glob that matches nothing ---------------------------


async def test_fetch_twice_resumes_the_verified_file_without_a_second_download(tmp_path):
    body = b"hello"
    url = "https://files.example/a.csv"
    sent: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(str(request.url))
        return httpx.Response(200, content=body)

    md5 = hashlib.md5(body, usedforsecurity=False).hexdigest()
    entry = FileEntry(name="a.csv", url=url, size=len(body), checksum=f"md5:{md5}")
    res = _resource("zenodo:9", [entry])
    out_path = str(tmp_path / "zenodo" / "9" / "a.csv")
    async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
        first = await fetch.fetch_files(client, res, dest=str(tmp_path))
        second = await fetch.fetch_files(client, res, dest=str(tmp_path))
    assert (first.paths, first.bytes, first.resumed) == ([out_path], 5, [])
    assert (second.paths, second.bytes, second.resumed) == ([out_path], 0, ["a.csv"])
    assert sent == [url]
    assert Path(out_path).read_bytes() == body


async def test_fetch_glob_that_matches_nothing_is_refused_before_anything_is_written(tmp_path):
    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"x")

    res = _resource("zenodo:9", [FileEntry(name="a.csv", url="https://files.example/a.csv")])
    async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
        ok = await fetch.fetch_files(client, res, dest=str(tmp_path / "ok"), files="*.csv")
        assert ok.paths == [str(tmp_path / "ok" / "zenodo" / "9" / "a.csv")]
        with pytest.raises(ValidationError) as ei:
            await fetch.fetch_files(client, res, dest=str(tmp_path / "bad"), files="*.tsv")
    assert str(ei.value) == (
        "[ValidationError] files='*.tsv' matched none of the 1 file(s) in zenodo:9: a.csv"
    )
    assert not (tmp_path / "bad").exists()


# --- archive: extracted twice, or asked to extract what is not an archive --------------


def test_extracting_the_same_archive_twice_rewrites_the_same_members(tmp_path):
    zpath = tmp_path / "d.zip"
    with zipfile.ZipFile(zpath, "w") as zf:
        zf.writestr("a.txt", "one")
        zf.writestr("sub/b.txt", "two")
    dest = tmp_path / "out"
    expected = [dest / "a.txt", dest / "sub" / "b.txt"]
    assert archive.extract_archive(zpath, dest, max_bytes=100) == expected
    (dest / "a.txt").write_text("changed on disk")
    assert archive.extract_archive(zpath, dest, max_bytes=100) == expected
    assert [p.read_text() for p in expected] == ["one", "two"]


def test_extracting_a_file_not_named_as_an_archive_is_refused_before_dest_is_made(tmp_path):
    zpath = tmp_path / "d.zip"
    with zipfile.ZipFile(zpath, "w") as zf:
        zf.writestr("a.txt", "one")
    assert archive.extract_archive(zpath, tmp_path / "ok", max_bytes=100) == [
        tmp_path / "ok" / "a.txt"
    ]
    renamed = zpath.rename(tmp_path / "d.bin")
    with pytest.raises(UpstreamUnavailableError) as ei:
        archive.extract_archive(renamed, tmp_path / "bad", max_bytes=100)
    assert str(ei.value) == "[UpstreamUnavailableError] d.bin is not named as a zip/tar archive"
    assert not (tmp_path / "bad").exists()


# --- skills: the same skill registered twice -------------------------------------------


def test_skill_set_refuses_two_skills_of_one_name():
    loaded = skills.load_skills()
    assert len(skills.SkillSet(loaded).resources()) == len(loaded) >= 1
    with pytest.raises(skills.SkillError, match=r"^two skills share a name$"):
        skills.SkillSet((*loaded, loaded[0]))
