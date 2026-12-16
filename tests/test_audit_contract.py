"""Contract audit: what each MCP tool, the resources, and the ``search`` CLI document
(input schema, description, defaults, output schema) against what they accept and return.

Every call goes through ``server._call_tool`` — the same wrapper the wire uses, with its
input-schema validation, output-schema validation and error-result conversion — unless
the test is about the CLI, which calls ``_dispatch`` directly. No live network: upstream
HTTP is answered by ``pytest_httpx`` or the router seam is replaced.

A test marked ``xfail(strict=True)`` reproduces a real defect: it fails today for the
reason in its ``reason=`` and passes once the defect is fixed (and strict makes that pass
an error, so the mark has to be removed with the fix).
"""

from __future__ import annotations

import contextlib
import io
import json
import re
from typing import Any

import httpx
import jsonschema
import pytest
from mcp import types
from pytest_httpx import HTTPXMock

from data_aggregator_mcp import (
    fetch,
    health,
    operate,
    resources,
    router,
    server,
    sources,
    tool_specs,
    zenodo,
)
from data_aggregator_mcp.models import DataResource, FetchResult

_ZENODO_SEARCH = re.compile(r"^https://zenodo\.org/api/records\?")


async def _call(name: str, arguments: dict[str, Any]) -> types.CallToolResult:
    """One tool call through the wire wrapper (ctx=None: no session, as in the CLI)."""
    return await server._call_tool(
        None,  # type: ignore[arg-type]  # _dispatch reads ctx with getattr / a None check
        types.CallToolRequestParams(name=name, arguments=arguments),
    )


def _text(result: types.CallToolResult) -> str:
    assert len(result.content) == 1
    block = result.content[0]
    assert isinstance(block, types.TextContent)
    return block.text


def _tool(name: str) -> types.Tool:
    return next(t for t in tool_specs.TOOLS if t.name == name)


def _zenodo_hit(i: int) -> dict[str, Any]:
    return {
        "id": i,
        "doi": f"10.5281/zenodo.{i}",
        "metadata": {
            "title": f"rice dataset {i}",
            "resource_type": {"type": "dataset"},
            "publication_date": "2024-01-01",
        },
        "files": [],
    }


def _answer_zenodo_by_size(httpx_mock: HTTPXMock, sent_sizes: list[str]) -> None:
    """Answer every Zenodo search with as many hits as its ``size`` param asks for,
    recording each ``size`` sent. The deposit half gets the hits; the other halves of the
    split title search get none, so the page is exactly those hits."""

    def answer(request: httpx.Request) -> httpx.Response:
        size = request.url.params["size"]
        sent_sizes.append(size)
        q = request.url.params["q"]
        if "AND title:" in q and "AND NOT" not in q.split("AND title:", 1)[1]:
            n = int(float(size))
            hits = [_zenodo_hit(i) for i in range(1, 4)][:n]
            return httpx.Response(200, json={"hits": {"total": 3, "hits": hits}})
        return httpx.Response(200, json={"hits": {"total": 0, "hits": []}})

    httpx_mock.add_callback(answer, url=_ZENODO_SEARCH, is_reusable=True, is_optional=True)


def _record(rid: str = "zenodo:1", **kw: Any) -> DataResource:
    return DataResource(
        id=rid, source="zenodo", kind="dataset", title="t", doi="10.5281/zenodo.1", **kw
    )


# ---------------------------------------------------------------------------
# The wrapper's own contract: closed schemas, error results, output validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "valid"),
    [
        ("search", {"query": "q"}),
        ("resolve", {"id": "zenodo:1"}),
        ("fetch", {"id": "zenodo:1"}),
        ("list_sources", {}),
        ("operate", {"op": "schema", "id": "zenodo:1"}),
        ("relate", {"ids": ["zenodo:1", "zenodo:2"]}),
    ],
)
async def test_every_tool_refuses_an_undeclared_argument_by_name(monkeypatch, name, valid) -> None:
    """tool_specs' docstring: every input schema is closed, so an argument a tool does not
    declare is refused rather than silently dropped. The same call without it is accepted."""
    reached: list[str] = []

    async def fake_dispatch(n: str, args: dict[str, Any], ctx: Any = None) -> dict[str, Any]:
        reached.append(n)
        return {"never": "validated"}

    monkeypatch.setattr(server, "_dispatch", fake_dispatch)
    refused = await _call(name, {**valid, "organsim": "x"})
    assert refused.is_error is True
    assert _text(refused) == (
        "Input validation error: Additional properties are not allowed ('organsim' was unexpected)"
    )
    assert reached == []  # refused before any handler ran

    # Positive control: the declared arguments alone pass input validation and reach
    # the handler (whose placeholder output then meets the output check, if any).
    accepted = await _call(name, valid)
    assert reached == [name]
    schema = _tool(name).output_schema
    placeholder_fits = schema is None or jsonschema.Draft202012Validator(schema).is_valid(
        {"never": "validated"}
    )
    assert placeholder_fits is (name in ("fetch", "operate"))  # FetchResult has no required key
    if placeholder_fits:
        assert accepted.is_error is False
        assert accepted.structured_content == {"never": "validated"}
    else:
        assert accepted.is_error is True
        assert _text(accepted).startswith("Output validation error: ")


async def test_unknown_tool_is_an_error_result_naming_it() -> None:
    bad = await _call("serach", {"query": "q"})
    assert bad.is_error is True
    assert _text(bad) == "unknown tool: serach"
    good = await _call("list_sources", {})
    assert good.is_error is False
    assert good.structured_content is not None
    assert [s["name"] for s in good.structured_content["sources"]] == [
        s["name"] for s in sources.CATALOG
    ]


async def test_a_handler_exception_reaches_the_caller_as_its_own_text(monkeypatch) -> None:
    """2.x turns a raised exception into a JSON-RPC error with generic text; the wrapper
    promises the model reads the refusal itself, as an error *result*."""
    bad = await _call("resolve", {"id": "no-such-shape"})
    assert bad.is_error is True
    assert _text(bad).startswith("cannot route id 'no-such-shape': expected 'zenodo:<id>'")

    # Positive control: through the same (real) router, a routable id resolves.
    async def zenodo_resolve(client: Any, rid: str) -> DataResource:
        return _record(rid)

    monkeypatch.setattr(zenodo, "resolve", zenodo_resolve)
    ok = await _call("resolve", {"id": " zenodo:1 "})
    assert ok.is_error is False
    assert ok.structured_content is not None
    assert ok.structured_content["id"] == "zenodo:1"


async def test_success_carries_structured_content_and_the_same_json_as_text(monkeypatch) -> None:
    async def fake_resolve(client: Any, rid: str) -> DataResource:
        return _record(rid)

    monkeypatch.setattr(router, "resolve", fake_resolve)
    ok = await _call("resolve", {"id": "zenodo:7"})
    assert ok.is_error is False
    assert ok.structured_content == _record("zenodo:7").model_dump()
    assert _text(ok) == json.dumps(ok.structured_content, indent=2)
    jsonschema.validate(ok.structured_content, _tool("resolve").output_schema)


async def test_output_that_breaks_the_declared_schema_is_an_error_not_a_result(
    monkeypatch,
) -> None:
    async def short_dispatch(name: str, args: dict[str, Any], ctx: Any = None) -> Any:
        return {"query": "q", "count": 0}  # no `total`, which SearchResult requires

    monkeypatch.setattr(server, "_dispatch", short_dispatch)
    bad = await _call("search", {"query": "q"})
    assert bad.is_error is True
    assert _text(bad) == "Output validation error: 'total' is a required property"
    assert bad.structured_content is None

    async def full_dispatch(name: str, args: dict[str, Any], ctx: Any = None) -> Any:
        return {"query": "q", "count": 0, "total": 0}

    monkeypatch.setattr(server, "_dispatch", full_dispatch)
    good = await _call("search", {"query": "q"})
    assert good.is_error is False
    assert good.structured_content == {"query": "q", "count": 0, "total": 0}


async def test_a_non_dict_return_is_an_error_naming_its_type(monkeypatch) -> None:
    async def list_dispatch(name: str, args: dict[str, Any], ctx: Any = None) -> Any:
        return ["not", "a", "dict"]

    monkeypatch.setattr(server, "_dispatch", list_dispatch)
    bad = await _call("operate", {"op": "schema", "id": "zenodo:1"})
    assert bad.is_error is True
    assert _text(bad) == "Unexpected return type from tool: list"

    async def dict_dispatch(name: str, args: dict[str, Any], ctx: Any = None) -> Any:
        return {"op": "schema"}

    monkeypatch.setattr(server, "_dispatch", dict_dispatch)
    good = await _call("operate", {"op": "schema", "id": "zenodo:1"})
    assert good.is_error is False
    assert good.structured_content == {"op": "schema"}


# ---------------------------------------------------------------------------
# search
# ---------------------------------------------------------------------------


def test_search_size_description_matches_its_schema_and_the_router_default() -> None:
    size = _tool("search").input_schema["properties"]["size"]
    assert size["description"] == "Max results (1-50, default 10)"
    assert (size["minimum"], size["maximum"], size["default"]) == (1, 50, 10)
    assert zenodo.DEFAULT_SIZE == 10
    assert tool_specs.SEARCH_MAX_SIZE == 50


@pytest.mark.parametrize(
    ("size", "message"),
    [
        (0, "Input validation error: 0 is less than the minimum of 1"),
        (51, "Input validation error: 51 is greater than the maximum of 50"),
        ("10", "Input validation error: '10' is not of type 'integer'"),
        (True, "Input validation error: True is not of type 'integer'"),
    ],
)
async def test_search_size_outside_the_schema_is_refused_and_inside_reaches_the_router(
    monkeypatch, size, message
) -> None:
    seen: list[Any] = []

    async def fake_page(client: Any, **kw: Any) -> Any:
        seen.append(kw["size"])
        return await _empty_page(kw)

    monkeypatch.setattr(router, "search_page", fake_page)
    bad = await _call("search", {"query": "q", "size": size})
    assert bad.is_error is True
    assert _text(bad) == message
    assert seen == []
    for edge in (1, 50):
        ok = await _call("search", {"query": "q", "size": edge})
        assert ok.is_error is False
    assert seen == [1, 50]


async def _empty_page(kw: dict[str, Any]) -> Any:
    from data_aggregator_mcp.models import SearchResult

    return SearchResult(query=kw["query"] or "", total=0, count=0)


@pytest.mark.xfail(
    strict=True,
    reason="search size=2.0 passes the schema's integer check but reaches the adapters "
    "as a float: Zenodo is sent size=2.0 and its slice raises TypeError, so the page is empty",
)
async def test_search_size_given_as_an_integral_float_behaves_as_the_integer(
    httpx_mock: HTTPXMock,
) -> None:
    """JSON Schema's ``integer`` admits ``2.0`` (jsonschema accepts any integral number),
    and a Python MCP client serializes a float as ``2.0``. The tool must then behave as it
    does for ``2``; today the router hands ``2.0`` straight to every adapter."""
    sent: list[str] = []
    _answer_zenodo_by_size(httpx_mock, sent)

    as_int = await _call("search", {"query": "rice", "size": 2, "sources": ["zenodo"]})
    assert as_int.is_error is False
    assert as_int.structured_content is not None
    assert as_int.structured_content["count"] == 2
    assert as_int.structured_content["errors"] == {}
    assert set(sent) == {"2"}

    sent.clear()
    as_float = await _call("search", {"query": "rice", "size": 2.0, "sources": ["zenodo"]})
    assert as_float.is_error is False
    assert as_float.structured_content is not None
    # Today: errors == {"zenodo": "TypeError: slice indices must be integers ..."}, count 0.
    assert as_float.structured_content["errors"] == {}
    assert as_float.structured_content["count"] == 2
    assert set(sent) == {"2"}  # today Zenodo is sent size=2.0


def test_search_kind_enum_is_exactly_the_kinds_the_router_accepts() -> None:
    enum = _tool("search").input_schema["properties"]["kind"]["enum"]
    assert enum == ["dataset", "sequencing_run", "study", "publication", "software"]
    assert sorted(enum) == sorted(router._VALID_KINDS)


async def test_search_kind_outside_the_enum_is_refused_and_inside_is_passed_on(
    monkeypatch,
) -> None:
    seen: list[Any] = []

    async def fake_page(client: Any, **kw: Any) -> Any:
        seen.append(kw["kind"])
        return await _empty_page(kw)

    monkeypatch.setattr(router, "search_page", fake_page)
    bad = await _call("search", {"query": "q", "kind": "Dataset"})
    assert bad.is_error is True
    assert _text(bad) == (
        "Input validation error: 'Dataset' is not one of "
        "['dataset', 'sequencing_run', 'study', 'publication', 'software']"
    )
    ok = await _call("search", {"query": "q", "kind": "dataset"})
    assert ok.is_error is False
    assert seen == ["dataset"]


def test_search_sources_description_lists_every_wired_source_and_alias() -> None:
    desc = _tool("search").input_schema["properties"]["sources"]["description"]
    listed = re.search(r"Available: ([a-z, ]+)\. ", desc)
    assert listed is not None
    names = listed.group(1).split(", ")
    assert len(names) == len(set(names)) == 23
    assert set(names) == set(router.available_sources())
    for alias, targets in sources.ALIASES.items():
        assert f"{alias} -> {' + '.join(targets)}" in desc


async def test_search_sources_alias_selects_its_source_and_an_unknown_name_is_refused(
    httpx_mock: HTTPXMock,
) -> None:
    sent: list[str] = []
    _answer_zenodo_by_size(httpx_mock, sent)
    bad = await _call("search", {"query": "rice", "sources": ["zenodoo"]})
    assert bad.is_error is True
    assert _text(bad) == (
        f"unknown source 'zenodoo'; available: {', '.join(router.available_sources())}"
    )
    empty = await _call("search", {"query": "rice", "sources": []})
    assert empty.is_error is True
    assert _text(empty).startswith(
        "[ValidationError] sources must name at least one source (or be omitted for all)"
    )
    assert sent == []

    ok = await _call("search", {"query": "rice", "sources": ["zenodo"]})
    assert ok.is_error is False
    assert ok.structured_content is not None
    assert [r["id"] for r in ok.structured_content["results"]] == [
        "zenodo:1",
        "zenodo:2",
        "zenodo:3",
    ]


async def test_search_without_query_or_cursor_is_refused_by_name(monkeypatch) -> None:
    bad = await _call("search", {"size": 5})
    assert bad.is_error is True
    assert _text(bad) == "[ValidationError] search requires either 'query' or 'cursor'"

    seen: list[Any] = []

    async def fake_page(client: Any, **kw: Any) -> Any:
        seen.append((kw["query"], kw["size"]))
        return await _empty_page(kw)

    monkeypatch.setattr(router, "search_page", fake_page)
    ok = await _call("search", {"query": "q", "size": 5})
    assert ok.is_error is False
    assert seen == [("q", 5)]


async def test_search_omitted_options_reach_the_router_as_the_schema_defaults(
    monkeypatch,
) -> None:
    """Each default the search schema advertises is the value the handler applies."""
    seen: dict[str, Any] = {}

    async def fake_page(client: Any, **kw: Any) -> Any:
        seen.update(kw)
        return await _empty_page(kw)

    monkeypatch.setattr(router, "search_page", fake_page)
    ok = await _call("search", {"query": "q"})
    assert ok.is_error is False
    props = _tool("search").input_schema["properties"]
    for key in ("size", "rank", "collapse_mirrors", "understand", "multi_query"):
        assert seen[key] == props[key]["default"], key
    assert (seen["size"], seen["rank"]) == (10, "relevance")
    assert seen["sources"] is None and seen["kind"] is None and seen["cursor"] is None
    # provenance defaults false: no crate is attached.
    assert props["provenance"]["default"] is False
    assert ok.structured_content is not None
    assert "provenance_crate" not in ok.structured_content or (
        ok.structured_content["provenance_crate"] is None
    )

    # Positive control: an explicit value replaces the default.
    seen.clear()
    await _call("search", {"query": "q", "size": 3, "rank": "semantic", "understand": True})
    assert (seen["size"], seen["rank"], seen["understand"]) == (3, "semantic", True)


# ---------------------------------------------------------------------------
# search CLI — calls _dispatch directly, so the tool schema does not guard it
# ---------------------------------------------------------------------------


def _run_cli(argv: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code: int | str | None = 0
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            server.main(["search", *argv])
        except SystemExit as exc:
            code = exc.code
    assert isinstance(code, int)
    return code, out.getvalue(), err.getvalue()


@pytest.mark.xfail(
    strict=True,
    reason="search CLI --size 0 / --size -1 is not checked against the tool's 1-50 bound: "
    "0 surfaces as a ZeroDivisionError per source, -1 is sent upstream as size=-1",
)
@pytest.mark.parametrize("bad_size", ["0", "-1"])
def test_search_cli_refuses_a_size_the_tool_schema_refuses(
    httpx_mock: HTTPXMock, bad_size: str
) -> None:
    sent: list[str] = []
    _answer_zenodo_by_size(httpx_mock, sent)

    # Positive control: an in-range size prints that many results and exits 0.
    code, out, err = _run_cli(["rice", "--size", "2", "--sources", "zenodo"])
    assert (code, err) == (0, "")
    assert [r["id"] for r in json.loads(out)] == ["zenodo:1", "zenodo:2"]
    assert set(sent) == {"2"}

    sent.clear()
    code, out, err = _run_cli(["rice", "--size", bad_size, "--sources", "zenodo"])
    # Today, -1: Zenodo is sent size=-1 (once per half of the split search), exit 0.
    assert sent == []  # refused before any upstream request
    assert code != 0
    assert out == ""
    # Today, 0: exit 1 with "zenodo: ZeroDivisionError: integer division or modulo by zero".
    assert "size" in err and "Division" not in err


# ---------------------------------------------------------------------------
# resolve
# ---------------------------------------------------------------------------


async def test_resolve_use_intent_unknown_is_an_error_and_known_attaches_a_verdict(
    monkeypatch,
) -> None:
    async def fake_resolve(client: Any, rid: str) -> DataResource:
        return _record(rid)

    monkeypatch.setattr(router, "resolve", fake_resolve)
    bad = await _call("resolve", {"id": "zenodo:1", "use": "resale"})
    assert bad.is_error is True
    assert _text(bad) == (
        "unknown use intent 'resale'; supported: commercial, ml-training, modify, redistribute"
    )
    ok = await _call("resolve", {"id": "zenodo:1", "use": "commercial"})
    assert ok.is_error is False
    assert ok.structured_content is not None
    verdict = ok.structured_content["license_compat"]
    assert (verdict["use"], verdict["verdict"], verdict["spdx_id"]) == (
        "commercial",
        "REVIEW",
        None,
    )
    assert verdict["license_raw"] is None
    jsonschema.validate(ok.structured_content, _tool("resolve").output_schema)


async def test_resolve_format_outside_its_enum_is_refused_and_each_value_fills_its_field(
    monkeypatch,
) -> None:
    async def fake_resolve(client: Any, rid: str) -> DataResource:
        # No DOI anywhere, so the real trust.annotate has nothing to look up and answers
        # "unknown" without a Crossref call. Faking annotate instead pinned its old return
        # shape, and broke when it began returning (signals, why).
        return _record(rid, year=2024).model_copy(update={"doi": None})

    monkeypatch.setattr(router, "resolve", fake_resolve)
    bad = await _call("resolve", {"id": "zenodo:1", "format": "rocrate"})
    assert bad.is_error is True
    assert _text(bad) == (
        "Input validation error: 'rocrate' is not one of ['croissant', 'ro-crate', 'provenance']"
    )
    fields = {"croissant": "croissant", "ro-crate": "ro_crate", "provenance": "provenance"}
    assert _tool("resolve").input_schema["properties"]["format"]["enum"] == list(fields)
    for fmt, field in fields.items():
        ok = await _call("resolve", {"id": "zenodo:1", "format": fmt})
        assert ok.is_error is False, _text(ok)
        out = ok.structured_content
        assert out is not None
        assert isinstance(out[field], dict) and out[field], fmt
        assert [f for f in fields.values() if out[f] is not None] == [field]
        # provenance "auto-attaches fair + trust"; the other formats attach neither.
        assert (out["fair"] is not None, out["trust"] is not None) == (
            (True, True) if fmt == "provenance" else (False, False)
        )
        if fmt == "provenance":
            # Nothing to check is "unknown", never a clean claim, and not a lookup failure.
            assert out["trust"] == {"retracted": None, "retraction_doi": None, "concern": None}
            assert out["errors"] == {}


# ---------------------------------------------------------------------------
# fetch
# ---------------------------------------------------------------------------


async def test_fetch_refuses_an_id_with_no_backend_before_resolving_it(monkeypatch) -> None:
    resolved: list[str] = []

    async def fake_resolve(client: Any, rid: str) -> DataResource:
        resolved.append(rid)
        return _record(rid)

    async def fake_fetch(client: Any, resource: DataResource, **kw: Any) -> FetchResult:
        assert kw["max_bytes"] == fetch.DEFAULT_MAX_BYTES  # the schema's advertised default
        assert (kw["force"], kw["extract"], kw["files"], kw["dest"]) == (False, False, None, None)
        return FetchResult(paths=["/x/a.csv"], bytes=3)

    monkeypatch.setattr(router, "resolve", fake_resolve)
    monkeypatch.setattr(fetch, "fetch_files", fake_fetch)
    bad = await _call("fetch", {"id": "ngdc:PRJCA022406"})
    assert bad.is_error is True
    assert _text(bad) == "[FetchNotSupportedError] " + server.fetch_gate.no_backend_message(
        "ngdc:PRJCA022406"
    )
    assert resolved == []

    ok = await _call("fetch", {"id": " zenodo:1 "})
    assert ok.is_error is False
    assert resolved == ["zenodo:1"]  # the id is trimmed before the gate and resolve
    assert ok.structured_content == {
        "paths": ["/x/a.csv"],
        "bytes": 3,
        "skipped": [],
        "resumed": [],
        "unverified": [],
    }
    fetch_props = _tool("fetch").input_schema["properties"]
    assert fetch_props["max_bytes"]["default"] == fetch.DEFAULT_MAX_BYTES
    assert fetch_props["force"]["default"] is False
    assert fetch_props["extract"]["default"] is False


async def test_fetch_of_a_record_with_no_files_is_an_error_not_an_empty_result(
    monkeypatch, tmp_path
) -> None:
    """FetchResult's contract: a fetch that writes nothing is a failure."""

    async def fake_resolve(client: Any, rid: str) -> DataResource:
        return _record(rid)

    monkeypatch.setattr(router, "resolve", fake_resolve)
    bad = await _call("fetch", {"id": "zenodo:1", "dest": str(tmp_path)})
    assert bad.is_error is True
    assert _text(bad) == (
        "[NotFoundError] zenodo:1 lists no downloadable files (restricted, embargoed, or "
        "metadata-only record); nothing was fetched"
    )
    assert list(tmp_path.iterdir()) == []


# ---------------------------------------------------------------------------
# operate
# ---------------------------------------------------------------------------


def test_operate_schema_enum_and_default_match_the_handler() -> None:
    props = _tool("operate").input_schema["properties"]
    assert tuple(props["op"]["enum"]) == operate.OPERATE_MODES
    assert props["n"]["default"] == operate.DEFAULT_ROWS == 20
    assert props["n"]["minimum"] == 1
    assert _tool("operate").input_schema["required"] == ["op", "id"]


async def test_operate_omitted_n_reaches_the_handler_as_the_schema_default(monkeypatch) -> None:
    seen: list[dict[str, Any]] = []

    async def fake_run(client: Any, rid: str, op: str, **kw: Any) -> dict[str, Any]:
        seen.append({"id": rid, "op": op, **kw})
        return {"op": op}

    monkeypatch.setattr(server.operate, "run", fake_run)
    ok = await _call("operate", {"op": "head", "id": "zenodo:1"})
    assert ok.is_error is False
    assert seen == [
        {"id": "zenodo:1", "op": "head", "file": None, "query": None, "n": 20, "columns": None}
    ]
    bad = await _call("operate", {"op": "head", "id": "zenodo:1", "n": 0})
    assert bad.is_error is True
    assert _text(bad) == "Input validation error: 0 is less than the minimum of 1"
    assert len(seen) == 1


@pytest.mark.xfail(
    strict=True,
    reason="operate n=5.0 passes the schema's integer check, then operate.run refuses it: "
    "'n must be a positive integer; got 5.0'",
)
async def test_operate_n_given_as_an_integral_float_is_treated_as_the_integer(
    monkeypatch,
) -> None:
    """The schema accepts ``5.0`` as an integer, so the handler must too; today it refuses
    an argument the advertised schema declared valid."""

    async def fake_resolve(client: Any, rid: str) -> DataResource:
        return _record(rid)  # no files: the call stops at "no operable tabular file"

    monkeypatch.setattr(router, "resolve", fake_resolve)
    monkeypatch.setattr(operate, "OPERATE_AVAILABLE", True)
    no_file = (
        "[OperateNotSupportedError] no operable tabular file in this record; "
        "resolve it and fetch instead"
    )
    as_int = await _call("operate", {"op": "schema", "id": "zenodo:1", "n": 5})
    assert as_int.is_error is True
    assert _text(as_int) == no_file  # got past the n check to the record itself
    jsonschema.validate({"op": "schema", "id": "zenodo:1", "n": 5.0}, _tool("operate").input_schema)
    as_float = await _call("operate", {"op": "schema", "id": "zenodo:1", "n": 5.0})
    assert _text(as_float) == no_file


# ---------------------------------------------------------------------------
# relate
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("ids", "message"),
    [
        (["zenodo:1"], "Input validation error: ['zenodo:1'] is too short"),
        (
            [f"zenodo:{i}" for i in range(11)],
            "Input validation error: ['zenodo:0', 'zenodo:1', 'zenodo:2', 'zenodo:3', "
            "'zenodo:4', 'zenodo:5', 'zenodo:6', 'zenodo:7', 'zenodo:8', 'zenodo:9', "
            "'zenodo:10'] is too long",
        ),
    ],
)
async def test_relate_id_count_outside_2_to_10_is_refused_and_inside_resolves_each(
    monkeypatch, ids, message
) -> None:
    resolved: list[str] = []

    async def fake_resolve(client: Any, rid: str) -> DataResource:
        resolved.append(rid)
        return _record(rid, accessions=["PRJNA1"])

    monkeypatch.setattr(router, "resolve", fake_resolve)
    bad = await _call("relate", {"ids": ids})
    assert bad.is_error is True
    assert _text(bad) == message
    assert resolved == []
    assert _tool("relate").input_schema["properties"]["ids"]["maxItems"] == router.RELATE_MAX_IDS

    for n in (2, 10):
        want = [f"zenodo:{i}" for i in range(n)]
        resolved.clear()
        ok = await _call("relate", {"ids": want})
        assert ok.is_error is False
        out = ok.structured_content
        assert out is not None
        assert (out["input_ids"], out["resolved"], out["errors"]) == (want, want, {})
        assert sorted(resolved) == sorted(want)
        assert out["hints"][0]["kind"] == "shared_accession"
        assert out["hints"][0]["resources"] == want


# ---------------------------------------------------------------------------
# list_sources and the catalog resource
# ---------------------------------------------------------------------------


async def test_list_sources_health_reaches_exactly_the_sources_its_description_names(
    monkeypatch,
) -> None:
    desc = _tool("list_sources").input_schema["properties"]["check_health"]["description"]
    named = re.search(r"probe 5 sources \(([a-z, ]+)\)", desc)
    assert named is not None
    assert named.group(1).split(", ") == list(health._PROBE_TARGETS)

    async def fake_probe(client: Any) -> list[dict[str, Any]]:
        return [
            {"name": n, "status": "up", "latency_ms": 1, "detail": None}
            for n in health._PROBE_TARGETS
        ]

    monkeypatch.setattr(server.health_mod, "probe_sources", fake_probe)
    checked = await _call("list_sources", {"check_health": True})
    assert checked.is_error is False
    assert checked.structured_content is not None
    by_name = {s["name"]: s.get("health", "ABSENT") for s in checked.structured_content["sources"]}
    assert {n for n, h in by_name.items() if h is not None} == set(health._PROBE_TARGETS)
    assert all(h is None for n, h in by_name.items() if n not in health._PROBE_TARGETS)
    assert by_name["zenodo"] == {"name": "zenodo", "status": "up", "latency_ms": 1, "detail": None}

    # Default false: the static catalog, no health key, no probe.
    async def boom(client: Any) -> Any:
        raise AssertionError("probed without check_health")

    monkeypatch.setattr(server.health_mod, "probe_sources", boom)
    static = await _call("list_sources", {})
    assert static.is_error is False
    assert static.structured_content is not None
    assert static.structured_content["sources"] == sources.CATALOG
    assert all("health" not in s for s in static.structured_content["sources"])


@pytest.mark.xfail(
    strict=True,
    reason="dataresource://catalog is described as 'same payload as the list_sources tool' "
    "but omits list_sources' semantic_rank_available key",
)
async def test_catalog_resource_is_the_same_payload_as_the_list_sources_tool() -> None:
    catalog = resources.static_resources()[0]
    assert catalog.description is not None
    assert "same payload as the list_sources tool" in catalog.description

    read = await server._read_resource(
        None,  # type: ignore[arg-type]
        types.ReadResourceRequestParams(uri=resources.CATALOG_URI),
    )
    contents = read.contents[0]
    assert isinstance(contents, types.TextResourceContents)
    payload = json.loads(contents.text)
    tool = await _call("list_sources", {})
    assert tool.structured_content is not None
    # Positive control: the source rows themselves agree.
    assert payload["sources"] == tool.structured_content["sources"]
    # Today: {'sources'} vs {'sources', 'semantic_rank_available'}.
    assert payload == tool.structured_content
