"""Properties of ``server``'s wire layer and search CLI (Hypothesis), and the paths of
``server`` no other test reached.

Invariants:

- whatever dict a tool returns, the caller gets one JSON value, the same in the text
  block and in ``structuredContent``, and a dict that was JSON already is sent as it was;
- whatever a tool raises reaches the caller verbatim as an error result;
- ``search`` reaches its handler exactly when ``size`` is within the schema's bounds;
- the search CLI exits 1 on an empty page exactly when a source failed, never on a note,
  and refuses exactly the sizes below the schema's minimum.

Deterministic (``derandomize=True``, no example database), bounded, no network.
"""

from __future__ import annotations

import copy
import datetime as dt
import decimal
import json
import runpy
import sys
import uuid
from typing import Any

import httpx
import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from mcp import types
from mcp.client import Client

from data_aggregator_mcp import router, run_crate, server
from data_aggregator_mcp.errors import FetchNotSupportedError, ValidationError
from data_aggregator_mcp.models import SearchResult

_FAST = settings(
    max_examples=150,
    derandomize=True,
    database=None,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)

# Text a JSON document can carry as a key: no lone surrogates (not UTF-8 encodable).
_key = st.text(st.characters(blacklist_categories=("Cs",)), max_size=8)

_json_scalar = (
    st.none()
    | st.booleans()
    | st.integers(min_value=-(2**70), max_value=2**70)
    | st.floats(allow_nan=False, allow_infinity=False)
    | st.text(max_size=12)
)


def _json_values(scalar: st.SearchStrategy[Any]) -> st.SearchStrategy[Any]:
    return st.recursive(
        scalar,
        lambda inner: st.lists(inner, max_size=4) | st.dictionaries(_key, inner, max_size=4),
        max_leaves=12,
    )


# Values a tool hands back that JSON has no type for: DuckDB's cells, and tuples.
_extended_scalar = (
    _json_scalar
    | st.dates()
    | st.datetimes()
    | st.datetimes(timezones=st.just(dt.UTC))
    | st.times()
    | st.decimals(allow_nan=False, allow_infinity=False)
    | st.uuids()
    | st.binary(max_size=8)
    | st.tuples(st.integers(), st.text(max_size=4))
)

_json_result = st.dictionaries(_key, _json_values(_json_scalar), max_size=5)
_extended_result = st.dictionaries(_key, _json_values(_extended_scalar), max_size=5)


def _call(name: str, arguments: dict) -> types.CallToolRequestParams:
    return types.CallToolRequestParams(name=name, arguments=arguments)


async def _operate_returning(result: dict) -> types.CallToolResult:
    """``_call_tool`` for ``operate`` (no output schema) whose handler returns ``result``."""
    real = server._dispatch

    async def fake_dispatch(name, args, ctx=None):
        return result

    server._dispatch = fake_dispatch
    try:
        return await server._call_tool(None, _call("operate", {"id": "zenodo:1", "op": "head"}))  # type: ignore[arg-type]
    finally:
        server._dispatch = real


# --- the wire encoding ------------------------------------------------------------------


@_FAST
@given(result=_extended_result)
async def test_any_tool_result_reaches_the_wire_as_one_json_value(result: dict) -> None:
    before = copy.deepcopy(result)
    out = await _operate_returning(result)
    assert out.is_error is False, out.content[0].text
    structured = out.structured_content
    assert structured is not None
    # Strict JSON (no NaN: the strategy draws none), and the text block says the same.
    assert json.loads(json.dumps(structured, allow_nan=False)) == structured
    assert json.loads(out.content[0].text) == structured
    assert result == before  # the handler's own dict is not rewritten in place


@_FAST
@given(result=_json_result)
async def test_a_result_that_is_json_already_is_sent_unchanged(result: dict) -> None:
    out = await _operate_returning(result)
    assert out.is_error is False
    assert out.structured_content == result
    assert out.content[0].text == json.dumps(result, indent=2)


@pytest.mark.parametrize(
    ("cell", "wire"),
    [
        (dt.date(2024, 1, 2), "2024-01-02"),
        (dt.datetime(2024, 1, 2, 3, 4, 5), "2024-01-02T03:04:05"),
        (dt.datetime(2024, 1, 2, tzinfo=dt.UTC), "2024-01-02T00:00:00Z"),
        (dt.time(10, 0), "10:00:00"),
        (decimal.Decimal("1.50"), "1.50"),
        (decimal.Decimal("123456789012345678901234567890.1"), "123456789012345678901234567890.1"),
        (uuid.UUID(int=1), "00000000-0000-0000-0000-000000000001"),
        (b"\x00\xff", "AP8="),
        (dt.timedelta(days=1), "P1D"),
        ((1, "a"), [1, "a"]),
    ],
)
async def test_each_non_json_cell_has_one_stated_encoding(cell: Any, wire: Any) -> None:
    """The encodings the CHANGELOG states: ISO 8601, a decimal's exact digits (no float
    rounding), base64 for binary."""
    out = await _operate_returning({"rows": [{"c": cell, "n": 1}]})
    assert out.structured_content == {"rows": [{"c": wire, "n": 1}]}


async def test_a_value_with_no_json_encoding_is_sent_as_its_text() -> None:
    """One cell of a type nothing encodes does not fail the page: it is sent as its
    ``str``, and the cells beside it as they were."""

    class Opaque:
        def __str__(self) -> str:
            return "opaque-cell"

    out = await _operate_returning({"rows": [{"c": Opaque()}, {"c": 2}]})
    assert out.is_error is False
    assert out.structured_content == {"rows": [{"c": "opaque-cell"}, {"c": 2}]}


async def test_the_output_schema_is_checked_against_the_encoded_payload(monkeypatch) -> None:
    """A tool with an output schema is judged by what goes on the wire: a ``date`` where
    the schema wants a string passes once encoded, and a wrong type is still refused."""
    schema = {"type": "object", "properties": {"day": {"type": "string"}}, "required": ["day"]}
    tool = server._TOOLS_BY_NAME["list_sources"].model_copy(update={"output_schema": schema})
    monkeypatch.setitem(server._TOOLS_BY_NAME, "list_sources", tool)

    def returning(value):
        async def fake_dispatch(name, args, ctx=None):
            return {"day": value}

        return fake_dispatch

    monkeypatch.setattr(server, "_dispatch", returning(dt.date(2024, 1, 2)))
    ok = await server._call_tool(None, _call("list_sources", {}))  # type: ignore[arg-type]
    assert ok.is_error is False
    assert ok.structured_content == {"day": "2024-01-02"}
    monkeypatch.setattr(server, "_dispatch", returning(7))
    bad = await server._call_tool(None, _call("list_sources", {}))  # type: ignore[arg-type]
    assert bad.is_error is True
    assert bad.content[0].text == "Output validation error: 7 is not of type 'string'"


# --- refusals ---------------------------------------------------------------------------


@_FAST
@given(
    kind=st.sampled_from([FetchNotSupportedError, ValidationError, ValueError, RuntimeError]),
    message=st.text(min_size=1, max_size=40),
)
async def test_any_raised_refusal_reaches_the_caller_verbatim(kind: type, message: str) -> None:
    real = server._dispatch

    async def raising(name, args, ctx=None):
        raise kind(message)

    server._dispatch = raising
    try:
        out = await server._call_tool(None, _call("operate", {"id": "z:1", "op": "head"}))  # type: ignore[arg-type]
    finally:
        server._dispatch = real
    assert out.is_error is True
    assert [c.text for c in out.content] == [str(kind(message))]


@_FAST
@given(size=st.integers(min_value=-(2**40), max_value=2**40))
async def test_search_reaches_its_handler_exactly_within_the_size_bounds(size: int) -> None:
    reached: list[int] = []
    real = server._dispatch

    async def fake_dispatch(name, args, ctx=None):
        reached.append(args["size"])
        return {}

    server._dispatch = fake_dispatch
    try:
        out = await server._call_tool(None, _call("search", {"query": "q", "size": size}))  # type: ignore[arg-type]
    finally:
        server._dispatch = real
    within = 1 <= size <= 50
    assert reached == ([size] if within else [])
    if not within:
        assert out.content[0].text.startswith("Input validation error: ")


# --- the search CLI ---------------------------------------------------------------------

_SOURCE_NAMES = sorted(s["name"] for s in server._SOURCES)
_source_label = st.builds(
    lambda src, stream, variant: src + stream + variant,
    st.sampled_from(_SOURCE_NAMES),
    st.sampled_from(["", "/title", "/deposits", "/any", "/sra", "/openaire"]),
    st.sampled_from(["", "#v1", "#v2"]),
)
_note_key = st.sampled_from(
    ["unbalanced", "sources", "total", "next_page", "all_words", "filters", "page_size"]
    + ["semantic", "understand", "multi_query", "query_syntax", "operator_limit"]
    + ["taxonomy", "mesh", "uberon", "chebi", "edam"]
)


def _cli(monkeypatch, argv: list[str], page: dict) -> tuple[int, list[dict]]:
    calls: list[dict] = []

    async def fake_dispatch(name, args):
        calls.append(args)
        return page

    monkeypatch.setattr(server, "_dispatch", fake_dispatch)
    try:
        server.main(argv)
    except SystemExit as exc:
        return int(exc.code or 0), calls
    return 0, calls


@_FAST
@given(
    notes=st.lists(_note_key, max_size=4, unique=True),
    failures=st.lists(_source_label, max_size=3, unique=True),
    hits=st.booleans(),
)
def test_the_cli_fails_an_empty_page_exactly_when_a_source_failed(
    monkeypatch, capsys, notes: list[str], failures: list[str], hits: bool
) -> None:
    errors = {k: "note" for k in notes} | {k: "UpstreamUnavailableError: 503" for k in failures}
    results = [{"id": "zenodo:1"}] if hits else []
    page = {"results": results, "errors": errors}
    code, _ = _cli(monkeypatch, ["search", "rice"], page)
    err = capsys.readouterr().err.splitlines()
    assert code == (1 if failures and not hits else 0)
    # Every entry is still named on stderr, failure or note, in the page's order.
    assert err[: len(errors)] == [
        f"data-aggregator-mcp search: {k}: {v}" for k, v in errors.items()
    ]


@_FAST
@given(size=st.integers(min_value=-(2**40), max_value=2**40))
def test_the_cli_refuses_exactly_the_sizes_below_the_minimum(
    monkeypatch, capsys, size: int
) -> None:
    page = {"results": [], "errors": {}}
    code, calls = _cli(monkeypatch, ["search", "--size", str(size), "rice"], page)
    capsys.readouterr()
    if size < 1:
        assert (code, calls) == (2, [])
    else:
        assert (code, calls) == (0, [{"query": "rice", "size": size, "sources": None}])


# --- paths no other test reached ----------------------------------------------------------


async def test_a_client_lists_every_tool_over_the_wire() -> None:
    async with Client(server.server) as c:
        listed = await c.list_tools()
    assert [t.name for t in listed.tools] == [t.name for t in server.TOOLS]


async def test_a_skill_resource_is_read_from_the_skill_set() -> None:
    skill = server._SKILLS.resources()[0]
    out = await server._read_resource(None, types.ReadResourceRequestParams(uri=str(skill.uri)))  # type: ignore[arg-type]
    assert out == server._SKILLS.read(str(skill.uri))
    assert out.contents[0].text  # type: ignore[union-attr]


async def test_search_with_provenance_attaches_the_run_crate_of_that_page(monkeypatch) -> None:
    page = SearchResult(query="rice", total=0, count=0, results=[], errors={})
    now = dt.datetime(2026, 1, 2, 3, 4, 5, tzinfo=dt.UTC)

    async def fake_search_page(client, **kwargs):
        return page

    monkeypatch.setattr(router, "search_page", fake_search_page)
    monkeypatch.setattr(server, "_utc_now", lambda: now)
    out = await server._dispatch("search", {"query": "rice", "provenance": True})
    assert out["provenance_crate"] == run_crate.render(page, now=now)
    # Positive control: without the flag there is no crate.
    plain = await server._dispatch("search", {"query": "rice"})
    assert plain["provenance_crate"] is None


@pytest.mark.filterwarnings("ignore:.*found in sys.modules:RuntimeWarning")
def test_running_the_module_as_a_script_runs_main(monkeypatch, capsys) -> None:
    """``python -m data_aggregator_mcp.server`` reaches ``main``: a refused size exits 2
    before anything goes out on the network."""
    sent: list[str] = []
    real = httpx.AsyncClient.__init__

    def offline(self, *args, **kwargs):
        # The re-run module has its own globals, so its _dispatch cannot be patched; its
        # clients are. Were the size let through, the search would end here, not online.
        kwargs.pop("event_hooks", None)
        kwargs["transport"] = httpx.MockTransport(
            lambda request: sent.append(str(request.url)) or httpx.Response(503)
        )
        real(self, *args, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "__init__", offline)
    monkeypatch.setattr(sys, "argv", ["server.py", "search", "--size", "0", "rice"])
    with pytest.raises(SystemExit) as exc:
        runpy.run_module("data_aggregator_mcp.server", run_name="__main__")
    assert exc.value.code == 2
    assert "argument --size: must be at least 1, got 0" in capsys.readouterr().err
    assert sent == []
