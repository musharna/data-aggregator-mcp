"""Error-reporting audit: every refusal reachable from a public entry point reaches its
caller typed, naming the bad input, and is not swallowed.

The entry points are the MCP methods (``tools/call``, ``resources/read``,
``prompts/get``) as the SDK's own client sees them, and the ``search`` CLI. The wire
tests drive the real ``mcp.Client`` against the real ``server.server`` over the SDK's
in-memory transport: the SDK, not this file, decides what text a refusal arrives as,
so a fixture cannot stand in for it. No test reaches the network; every upstream is a
``MockTransport`` or a patched adapter, and the egress guard is off as in
``conftest.py``.

Each test holds its refusal next to a positive control: the legitimate call in the
same test succeeds. A test marked ``xfail(strict=True)`` reproduces a bug that is
still in the source; its ``reason`` says what the caller sees.
"""

from __future__ import annotations

import contextlib
import json
from collections.abc import AsyncIterator

import httpx
import pytest
from mcp import Client, MCPError
from mcp.types import INVALID_PARAMS

from data_aggregator_mcp import fetch as fetch_mod
from data_aggregator_mcp import fetch_gate, resources, router, server
from data_aggregator_mcp.errors import NotFoundError, ValidationError
from data_aggregator_mcp.models import DataResource, FetchResult, FileEntry
from tests.test_router_observed import _client, _serve

_EMPTY_ZENODO = {"hits": {"hits": [], "total": 0}}


def _recording_client(answer: dict) -> tuple[httpx.AsyncClient, list[httpx.Request]]:
    """A client whose every request is recorded and answered 200 with ``answer``."""
    sent: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json=answer)

    return httpx.AsyncClient(transport=httpx.MockTransport(handle)), sent


def _record(id_: str, files: list[FileEntry] | None = None) -> DataResource:
    return DataResource(
        id=id_, source=id_.split(":", 1)[0], kind="dataset", title=id_, files=files or []
    )


def _zenodo_record(rid: int) -> dict:
    return {
        "id": rid,
        "doi": f"10.5281/zenodo.{rid}",
        "metadata": {
            "title": f"record {rid}",
            "resource_type": {"type": "dataset"},
            "publication_date": "2020-01-01",
            "creators": [{"name": "A"}],
        },
        "files": [],
        "links": {"self_html": f"https://zenodo.org/records/{rid}"},
    }


def _error_text(result) -> str:
    """The single text block of an error result; fails if the call did not fail."""
    assert result.is_error is True
    assert result.structured_content is None
    assert len(result.content) == 1
    return result.content[0].text


# --- tools/call over the SDK client ---------------------------------------------


async def test_tool_refusals_reach_the_sdk_client_as_error_results_with_their_text() -> None:
    """A refusal raised inside a tool reaches the client as ``is_error`` with the exact
    text the server wrote, its class name in front; a schema refusal names the field.
    Positive control: list_sources in the same session succeeds with structured content."""
    async with Client(server.server) as c:
        ok = await c.call_tool("list_sources", {})
        unknown = await c.call_tool("no_such_tool", {})
        schema = await c.call_tool("search", {"query": "rice", "size": 0})
        extra = await c.call_tool("resolve", {"id": "zenodo:1", "bogus": 1})
        missing = await c.call_tool("resolve", {})
        one_id = await c.call_tool("relate", {"ids": ["zenodo:1"]})
        no_fetch = await c.call_tool("fetch", {"id": "bioproject:PRJNA111"})
        no_sql = await c.call_tool("operate", {"id": "zenodo:1", "op": "sql"})
        unroutable = await c.call_tool("resolve", {"id": "nope"})
    assert ok.is_error is False
    assert [s["name"] for s in ok.structured_content["sources"]][:2] == ["zenodo", "datacite"]
    assert _error_text(unknown) == "unknown tool: no_such_tool"
    assert _error_text(schema) == "Input validation error: 0 is less than the minimum of 1"
    assert _error_text(extra) == (
        "Input validation error: Additional properties are not allowed ('bogus' was unexpected)"
    )
    assert _error_text(missing) == "Input validation error: 'id' is a required property"
    assert _error_text(one_id) == "Input validation error: ['zenodo:1'] is too short"
    assert _error_text(no_fetch) == (
        "[FetchNotSupportedError] 'bioproject:PRJNA111' has no wired fetch backend. "
        "Fetchable id prefixes: zenodo:, dataone:, gbif:, datagov:, cellxgene:, osf:, "
        "datacite:, dandi:, neurovault:, geo:, sra:, openaire:, pubmed:, hf:, omicsdi:, "
        "openml:, pdb:, uniprot:, biostudies: (and bare Zenodo ids). "
        "Resolve it for the landing page / DOI instead."
    )
    assert _error_text(no_sql) == "[ValidationError] op='sql' requires a query"
    assert _error_text(unroutable).startswith("cannot route id 'nope': expected 'zenodo:<id>', ")


async def test_an_upstream_404_reaches_the_client_naming_the_source_and_id(monkeypatch) -> None:
    """resolve of a record Zenodo does not hold: the client reads which source and which
    id, with the NotFoundError class, through the real zenodo adapter and _http layer.
    Positive control: an id Zenodo does hold resolves in the same session."""
    seen: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        if request.url.path.endswith("/99"):
            return httpx.Response(404, json={"status": 404, "message": "PID does not exist."})
        return httpx.Response(200, json=_zenodo_record(7))

    shared = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    monkeypatch.setattr(server, "_SHARED_CLIENT", shared)
    async with shared, Client(server.server) as c:
        missing = await c.call_tool("resolve", {"id": "zenodo:99"})
        found = await c.call_tool("resolve", {"id": "zenodo:7"})
    assert _error_text(missing) == "[NotFoundError] Zenodo has no record id='99'"
    assert found.is_error is False
    assert found.structured_content["id"] == "zenodo:7"
    assert seen == ["/api/records/99", "/api/records/7"]


async def test_operate_refusals_name_the_file_and_the_statement(monkeypatch, tmp_path) -> None:
    """operate's refusals reach the client naming what was refused: a file the record
    does not hold, and a statement that is not a SELECT, before DuckDB reads anything.
    Positive control: preview of the record's real CSV answers its rows (pyarrow reads
    it; head/sql would need DuckDB's httpfs extension, which DuckDB downloads at run time)."""
    csv = tmp_path / "t.csv"
    csv.write_text("a,b\n1,x\n2,y\n3,z\n")
    record = _record("zenodo:5", [FileEntry(name="t.csv", url=csv.as_uri())])

    async def resolve(client, rid):
        assert rid == "zenodo:5"
        return record

    monkeypatch.setattr(router, "resolve", resolve)
    monkeypatch.setenv("DATA_AGGREGATOR_MCP_ALLOW_FILE_URLS", "1")
    args = {"id": "zenodo:5"}
    async with Client(server.server) as c:
        preview = await c.call_tool("operate", {**args, "op": "preview", "n": 2})
        no_file = await c.call_tool("operate", {**args, "op": "preview", "file": "nope.csv"})
        write = await c.call_tool("operate", {**args, "op": "sql", "query": "DROP TABLE data"})
        two = await c.call_tool("operate", {**args, "op": "sql", "query": "SELECT 1; SELECT 2"})
    assert preview.is_error is False
    assert preview.structured_content["rows"] == [{"a": "1", "b": "x"}, {"a": "2", "b": "y"}]
    assert preview.structured_content["file"] == "t.csv"
    assert _error_text(no_file) == "[OperateNotSupportedError] file 'nope.csv' not found in record"
    assert _error_text(write) == (
        "[ValidationError] operate sql accepts a read-only SELECT/WITH query only"
    )
    assert _error_text(two) == "[ValidationError] operate sql accepts a single statement only"


class _Session:
    def __init__(self, fail: bool) -> None:
        self.fail = fail
        self.sent: list[tuple[str, int, int]] = []

    async def send_progress_notification(self, token, *, progress, total):
        if self.fail:
            raise ConnectionResetError("client went away")
        self.sent.append((token, progress, total))


class _Ctx:
    def __init__(self, session: _Session) -> None:
        self.meta = {"progress_token": "tok"}
        self.session = session


async def test_a_failing_progress_send_is_logged_and_the_fetch_result_still_returned(
    monkeypatch, caplog
) -> None:
    """The one sanctioned fail-soft spot (server.py, fetch): a progress send that raises
    is logged with the exception, and the fetch result is returned rather than replaced
    by the telemetry error. Positive control: a working session receives (tok, 1, 1)."""

    async def resolve(client, rid):
        return _record("zenodo:5")

    async def fetch_files(client, resource, *, on_progress, **kw):
        await on_progress(1, 1, "a.csv")
        return FetchResult(paths=["/x/a.csv"], bytes=3)

    monkeypatch.setattr(router, "resolve", resolve)
    monkeypatch.setattr(fetch_gate, "ensure_fetchable", lambda fid, r: None)
    monkeypatch.setattr(fetch_mod, "fetch_files", fetch_files)
    working = _Session(fail=False)
    ok = await server._dispatch("fetch", {"id": "zenodo:5"}, _Ctx(working))
    with caplog.at_level("WARNING", logger="data_aggregator_mcp.server"):
        out = await server._dispatch("fetch", {"id": "zenodo:5"}, _Ctx(_Session(fail=True)))
    assert working.sent == [("tok", 1, 1)]
    assert ok["paths"] == out["paths"] == ["/x/a.csv"]
    assert out["bytes"] == 3
    assert [r.getMessage() for r in caplog.records] == [
        "progress notification failed: ConnectionResetError('client went away')"
    ]


async def test_the_fetch_itself_failing_is_not_swallowed_by_the_progress_wrapper(
    monkeypatch,
) -> None:
    """The fail-soft catch covers only the notification send: a failure of the download
    itself propagates typed, with a token present. Positive control: the same dispatch
    with a fetch that succeeds returns its paths."""
    outcome: dict[str, Exception | None] = {"raise": None}

    async def resolve(client, rid):
        return _record("zenodo:5")

    async def fetch_files(client, resource, *, on_progress, **kw):
        await on_progress(1, 1, "a.csv")
        if outcome["raise"] is not None:
            raise outcome["raise"]
        return FetchResult(paths=["/x/a.csv"], bytes=3)

    monkeypatch.setattr(router, "resolve", resolve)
    monkeypatch.setattr(fetch_gate, "ensure_fetchable", lambda fid, r: None)
    monkeypatch.setattr(fetch_mod, "fetch_files", fetch_files)
    ok = await server._dispatch("fetch", {"id": " zenodo:5 "}, _Ctx(_Session(fail=True)))
    assert ok["paths"] == ["/x/a.csv"]
    outcome["raise"] = NotFoundError("zenodo:5 lists no downloadable files")
    with pytest.raises(NotFoundError) as caught:
        await server._dispatch("fetch", {"id": " zenodo:5 "}, _Ctx(_Session(fail=True)))
    assert str(caught.value) == "[NotFoundError] zenodo:5 lists no downloadable files"


# --- resources/read and prompts/get over the SDK client -------------------------


async def test_prompt_and_skill_refusals_keep_their_text_on_the_wire() -> None:
    """prompts/get and a skill:// read refuse with MCPError(INVALID_PARAMS) and the client
    reads the server's text. Positive controls: a known prompt renders, the catalog reads."""
    async with Client(server.server) as c:
        good = await c.get_prompt("find_data", {"topic": "rice"})
        catalog = await c.read_resource(resources.CATALOG_URI)
        with pytest.raises(MCPError) as prompt:
            await c.get_prompt("nope", {})
        with pytest.raises(MCPError) as skill:
            await c.read_resource("skill://nope/SKILL.md")
    assert good.messages[0].content.text.startswith(
        "Use the data-aggregator `search` tool to find datasets about: rice."
    )
    assert json.loads(catalog.contents[0].text)["sources"][0]["name"] == "zenodo"
    assert (prompt.value.error.code, prompt.value.error.message) == (
        INVALID_PARAMS,
        "unknown prompt: 'nope'",
    )
    assert (skill.value.error.code, skill.value.error.message) == (
        INVALID_PARAMS,
        "No resource is served at 'skill://nope/SKILL.md'",
    )


def _resolve_pdb(monkeypatch) -> None:
    async def resolve(client, rid):
        if rid == "pdb:9999":
            raise NotFoundError("RCSB PDB has no entry 9999")
        return _record(rid)

    monkeypatch.setattr(router, "resolve", resolve)


@pytest.mark.xfail(
    strict=True,
    reason="server.py:_read_resource raises a plain ValueError for an unreadable URI; mcp 2.x "
    "sends it as -32603 'Internal server error', so the client never sees the URI refused",
)
async def test_an_unreadable_resource_uri_is_named_to_the_client(monkeypatch) -> None:
    """mcp 2.x maps any exception that is not an MCPError to a generic INTERNAL_ERROR
    (mcp/server/runner.py::modern_error_data); prompts/get and skill:// reads (above)
    refuse with MCPError and keep their text, dataresource:// reads do not. Positive
    control: a readable record URI answers its record in the same session."""
    _resolve_pdb(monkeypatch)
    bad_uri = "dataresource://nope/x"
    async with Client(server.server) as c:
        good = await c.read_resource(resources.record_uri("pdb:1abc"))
        with pytest.raises(MCPError) as caught:
            await c.read_resource(bad_uri)
    assert json.loads(good.contents[0].text)["id"] == "pdb:1abc"
    assert caught.value.error.message == f"not a readable data-aggregator resource: {bad_uri}"


@pytest.mark.xfail(
    strict=True,
    reason="server.py:_read_resource lets router.resolve's NotFoundError out; the client "
    "gets -32603 'Internal server error' instead of which record does not exist",
)
async def test_a_resource_read_of_a_missing_record_says_which_record(monkeypatch) -> None:
    """The same mapping as above, for a well-formed URI whose record the upstream does not
    hold: the tools/call path (resolve) tells the model "[NotFoundError] ...", the
    resources/read path for the same id says only "Internal server error". Positive
    control: the record that exists reads in the same session."""
    _resolve_pdb(monkeypatch)
    async with Client(server.server) as c:
        good = await c.read_resource(resources.record_uri("pdb:1abc"))
        with pytest.raises(MCPError) as caught:
            await c.read_resource(resources.record_uri("pdb:9999"))
    assert json.loads(good.contents[0].text)["id"] == "pdb:1abc"
    assert "RCSB PDB has no entry 9999" in caught.value.error.message


# --- search: input refused before any upstream call -----------------------------


async def test_search_input_refusals_name_the_input_before_any_request(monkeypatch) -> None:
    """The refusals search_page already makes: an empty sources list, an unknown source
    and an unknown kind are refused before any upstream call, naming the value.
    Positive control: the same search with valid inputs reaches the upstream."""
    up = _serve(monkeypatch, "zenodo", total=2)
    async with _client() as client:
        ok = await router.search_page(client, query="rna", size=2, sources=["zenodo"])
        assert len(ok.results) == 2 and up.calls
        up.calls.clear()
        with pytest.raises(ValidationError) as empty:
            await router.search_page(client, query="rna", sources=[])
        with pytest.raises(ValueError) as unknown:
            await router.search_page(client, query="rna", sources=["zenodo", "nope"])
        with pytest.raises(ValidationError) as kind:
            await router.search_page(client, query="rna", sources=["zenodo"], kind="paper")
        with pytest.raises(ValidationError) as neither:
            await router.search_page(client, sources=["zenodo"])
    assert str(empty.value).startswith(
        "[ValidationError] sources must name at least one source (or be omitted for all): zenodo, "
    )
    assert str(unknown.value).startswith("unknown source 'nope'; available: zenodo, ")
    assert str(kind.value) == (
        "[ValidationError] unknown kind 'paper'; valid: "
        "['dataset', 'publication', 'sequencing_run', 'software', 'study']"
    )
    assert str(neither.value) == "[ValidationError] search requires either 'query' or 'cursor'"
    assert up.calls == []


@pytest.mark.xfail(
    strict=True,
    reason="router.search_page accepts size<=0: size=0 reports ZeroDivisionError as each "
    "Zenodo stream's failure, size=-3 is sent to Zenodo as size=-3; nothing names 'size'",
)
@pytest.mark.parametrize("size", [0, -3])
async def test_a_non_positive_size_is_refused_naming_size_before_any_request(size) -> None:
    """The tool schema refuses size<1, but the search CLI and library callers reach
    router.search_page without it. A cursor with size<=0 is refused by _cursor.decode
    ("'size' must be a positive integer"); a fresh search is not. Positive control: the
    same call with size=1 sends Zenodo size=1 and answers a page with no failure."""
    client, sent = _recording_client(_EMPTY_ZENODO)
    async with client:
        ok = await router.search_page(client, query="rice", size=1, sources=["zenodo"])
        assert not [k for k in ok.errors if k.startswith("zenodo")]
        assert {r.url.params["size"] for r in sent} == {"1"}
        sent.clear()
        with pytest.raises(ValidationError) as caught:
            await router.search_page(client, query="rice", size=size, sources=["zenodo"])
    assert str(caught.value).startswith("[ValidationError] ")
    assert "size" in str(caught.value)
    assert repr(size) in str(caught.value)
    assert sent == []


def _serve_zenodo_to_the_cli(monkeypatch) -> None:
    """Route the CLI's per-call client to an empty Zenodo answer (no network)."""

    @contextlib.asynccontextmanager
    async def empty_zenodo() -> AsyncIterator[httpx.AsyncClient]:
        answer = httpx.MockTransport(lambda r: httpx.Response(200, json=_EMPTY_ZENODO))
        async with httpx.AsyncClient(transport=answer) as c:
            yield c

    monkeypatch.setattr(server, "_http_client", empty_zenodo)


@pytest.mark.xfail(
    strict=True,
    reason="`data-aggregator-mcp search --size 0` exits 1 printing per-source "
    "'ZeroDivisionError: integer division or modulo by zero' and 'every source failed'",
)
def test_the_search_cli_refuses_a_non_positive_size_naming_it(monkeypatch, capsys) -> None:
    """The CLI passes --size straight to _dispatch with no schema in between, so the
    search_page gap above is what a shell user sees. Positive control: --size 1 prints
    the (empty) page and exits normally."""
    _serve_zenodo_to_the_cli(monkeypatch)
    server.main(["search", "rice", "--size", "1", "--sources", "zenodo"])
    assert json.loads(capsys.readouterr().out) == []
    with pytest.raises(SystemExit) as caught:
        server.main(["search", "rice", "--size", "0", "--sources", "zenodo"])
    err = capsys.readouterr().err
    assert caught.value.code != 0
    assert "ZeroDivisionError" not in err
    assert "size" in err


@pytest.mark.xfail(
    strict=True,
    reason="search with published_after > published_before fans out to every source and "
    "answers an empty page with no error, instead of refusing the inverted range",
)
async def test_an_inverted_year_range_is_refused_before_any_request(monkeypatch) -> None:
    """published_after=2021, published_before=2019 admits no year: every hit is fetched
    and dropped by the post-filter, and the caller reads "no data" (no entry in errors).
    The sibling refusals (empty sources, unknown kind, above) are ValidationErrors raised
    before the fan-out; query understanding already reorders an inverted range the LLM
    returns. Positive control: the ordered range around the records' year answers them."""
    up = _serve(monkeypatch, "zenodo", total=3)
    async with _client() as client:
        ok = await router.search_page(
            client,
            query="rna",
            size=3,
            sources=["zenodo"],
            published_after=2019,
            published_before=2021,
        )
        assert len(ok.results) == 3
        assert {r.year for r in ok.results} == {2020}
        up.calls.clear()
        with pytest.raises(ValidationError) as caught:
            await router.search_page(
                client,
                query="rna",
                size=3,
                sources=["zenodo"],
                published_after=2021,
                published_before=2019,
            )
    assert "2021" in str(caught.value) and "2019" in str(caught.value)
    assert up.calls == []
