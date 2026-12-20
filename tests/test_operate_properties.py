# tests/test_operate_properties.py
"""Property and table tests for ``operate``'s own logic: file selection, the JSON form
of a row, the byte cap, argument checks, and which engine each op reaches with what.

The engines (``tabular``, ``duckquery``), the resolver and the egress check are stubbed
here; ``test_operate.py`` drives them for real. Derandomized and with no example
database, like ``test_fuzz_properties.py``, so a red run is a reproducible one.
"""

from __future__ import annotations

import asyncio
import datetime
import decimal
import importlib.util
import json
import sys
import uuid
from typing import Any
from unittest import mock

import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

from data_aggregator_mcp import egress, fetch_gate, operate, router, server
from data_aggregator_mcp.errors import OperateNotSupportedError, ValidationError
from data_aggregator_mcp.models import DataResource, FileEntry

_PROPS = settings(max_examples=200, derandomize=True, database=None, deadline=None)

# ---------------------------------------------------------------------------- strategies

# Names drawn from a small pool so that repeats, and a repeat with and without a URL,
# are common; the pool holds every operable extension in two cases and two that are not.
_NAMES = st.sampled_from(
    ["a.csv", "a.CSV", "b.parquet", "c.pq", "d.tsv", "e.png", "f.csv.gz", "data"]
)
_files = st.lists(
    st.builds(
        FileEntry,
        name=_NAMES,
        url=st.one_of(st.none(), st.just(""), st.just("https://example.org/f")),
    ),
    max_size=6,
)

# What JSON holds as it is. Floats exclude NaN so a value can be compared to itself.
_native_scalars = st.one_of(
    st.none(), st.booleans(), st.integers(), st.floats(allow_nan=False), st.text(max_size=8)
)
# What the engines hand back for typed columns, which JSON has no form for.
_odd_scalars = st.one_of(
    st.dates(),
    st.datetimes(),
    st.times(),
    st.timedeltas(),
    st.decimals(allow_nan=False, allow_infinity=False),
    st.binary(max_size=8),
    st.uuids(),
)
# A MAP column arrives as a dict keyed by its key type: any hashable scalar.
_keys = st.one_of(st.text(max_size=6), st.integers(), st.dates(), st.binary(max_size=4), st.uuids())
_values = st.recursive(
    st.one_of(_native_scalars, _odd_scalars),
    lambda inner: st.one_of(
        st.lists(inner, max_size=3),
        st.lists(inner, max_size=3).map(tuple),
        st.dictionaries(_keys, inner, max_size=3),
    ),
    max_leaves=12,
)
_native = st.recursive(
    _native_scalars,
    lambda inner: st.one_of(
        st.lists(inner, max_size=3), st.dictionaries(st.text(max_size=6), inner, max_size=3)
    ),
    max_leaves=12,
)
_rows = st.lists(st.dictionaries(st.text(max_size=6), _values, max_size=4), max_size=8)


def _is_operable(f: FileEntry) -> bool:
    return bool(f.url) and f.name.lower().endswith((".parquet", ".pq", ".csv", ".tsv"))


# --------------------------------------------------------------------------- _select_file


@_PROPS
@given(files=_files, requested=st.one_of(st.none(), _NAMES))
# The case the derandomized search does not reach: a name listed with no URL first.
@example(
    files=[FileEntry(name="a.csv"), FileEntry(name="a.csv", url="https://example.org/f")],
    requested="a.csv",
)
def test_select_file_returns_an_operable_entry_or_refuses_only_when_none_fits(files, requested):
    fits = [f for f in files if _is_operable(f) and requested in (None, f.name)]
    try:
        got = operate._select_file(files, requested)
    except OperateNotSupportedError as exc:
        msg = str(exc)
        if requested is None:
            # Refused with no name only when there is not exactly one operable entry.
            assert len(fits) != 1
            if fits:
                assert msg == (
                    "[OperateNotSupportedError] record has multiple operable files; pass "
                    "file=<name> — options: " + ", ".join(f.name for f in fits)
                )
            else:
                assert msg == (
                    "[OperateNotSupportedError] no operable tabular file in this record; "
                    "resolve it and fetch instead"
                )
        else:
            # Refused with a name only when no entry by that name is operable, and the
            # reason says whether the name is listed at all.
            assert fits == []
            listed = any(f.name == requested for f in files)
            reason = (
                "is not an operable tabular file (need ('.parquet', '.pq', '.csv', '.tsv'))"
                if listed
                else "not found in record"
            )
            assert msg == f"[OperateNotSupportedError] file {requested!r} {reason}"
        return
    # The entry chosen is one of the record's own, operable, and the first that fits.
    assert fits and got is fits[0]
    if requested is None:
        assert len(fits) == 1


# ----------------------------------------------------------------------------- _json_safe


@_PROPS
@given(value=_values)
def test_json_safe_output_encodes_with_plain_json_and_is_a_fixed_point(value):
    safe = operate._json_safe(value)
    text = json.dumps(safe)  # no default=: what the tool layer does
    assert json.dumps(operate._json_safe(safe)) == text


@_PROPS
@given(value=_native)
def test_json_safe_leaves_what_json_already_holds_as_it_is(value):
    assert operate._json_safe(value) == value


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (datetime.date(2024, 1, 2), "2024-01-02"),
        (datetime.datetime(2024, 1, 2, 3, 4, 5), "2024-01-02T03:04:05"),
        (datetime.time(1, 2, 3), "01:02:03"),
        (datetime.timedelta(days=1), "P1D"),
        (decimal.Decimal("1.250"), "1.250"),
        (b"\x00\xff", "AP8="),
        (uuid.UUID(int=1), "00000000-0000-0000-0000-000000000001"),
        ((1, "a"), [1, "a"]),
        ({datetime.date(2024, 1, 2): 1, 7: 2, "k": 3}, {"2024-01-02": 1, 7: 2, "k": 3}),
        ([{"d": datetime.date(2024, 1, 2)}], [{"d": "2024-01-02"}]),
        (True, True),
        (None, None),
        (1.5, 1.5),
        # A container only pydantic can encode, holding a NaN: the wire form is null.
        (frozenset({float("nan")}), [None]),
    ],
    ids=[
        "date",
        "datetime",
        "time",
        "timedelta",
        "decimal",
        "bytes",
        "uuid",
        "tuple",
        "dict-keys",
        "nested",
        "bool",
        "none",
        "float",
        "nan-in-a-set",
    ],
)
def test_json_safe_gives_each_odd_value_its_wire_form(value, expected):
    got = operate._json_safe(value)
    assert got == expected and type(got) is type(expected)
    # The form the tool layer gives the raw value: the byte cap measures what is sent, and
    # a cell made text here first is not re-encoded there (a BLOB went out as its repr).
    wire = server._jsonable({"c": value})["c"]
    assert json.loads(json.dumps(got)) == json.loads(json.dumps(wire))


# ---------------------------------------------------------------------- _cap_result_bytes


def _size(row: Any) -> int:
    return len(json.dumps(row).encode())


@_PROPS
@given(rows=_rows, cap=st.integers(0, 300), flagged=st.sampled_from([None, False, True]))
def test_byte_cap_keeps_the_longest_prefix_that_fits_and_flags_any_drop(rows, cap, flagged):
    result: dict[str, Any] = {"columns": [{"name": "x"}], "rows": list(rows)}
    if flagged is not None:
        result["truncated"] = flagged
    safe = [operate._json_safe(r) for r in rows]
    with mock.patch.object(operate, "RESULT_BYTE_CAP", cap):
        out = operate._cap_result_bytes(result)
    kept = out["rows"]
    json.dumps(out)  # the whole result encodes as the tool layer encodes it
    assert kept == safe[: len(kept)]  # a prefix, in order, each row made JSON-safe
    assert sum(_size(r) for r in kept) <= cap
    if len(kept) < len(rows):
        # Dropping stops at the first row that would cross the cap, and says so.
        assert sum(_size(r) for r in safe[: len(kept) + 1]) > cap
        assert out["truncated"] is True
    elif flagged is None:
        assert "truncated" not in out
    else:
        assert out["truncated"] is flagged  # a flag set upstream is kept, not reset
    assert out["columns"] == [{"name": "x"}]


@pytest.mark.parametrize("rows", [None, []], ids=["none", "empty"])
def test_byte_cap_leaves_a_result_with_no_rows_as_it_is(rows):
    with mock.patch.object(operate, "RESULT_BYTE_CAP", 0):
        assert operate._cap_result_bytes({"rows": rows}) == {"rows": rows}
        assert operate._cap_result_bytes({"columns": []}) == {"columns": []}
    # Positive control: at the same cap a non-empty page is trimmed and flagged.
    with mock.patch.object(operate, "RESULT_BYTE_CAP", 0):
        assert operate._cap_result_bytes({"rows": [{}]}) == {"rows": [], "truncated": True}


def test_byte_cap_boundary_a_row_of_exactly_the_cap_is_kept():
    row = {"k": "v"}  # {"k": "v"} is 10 bytes
    assert _size(row) == 10
    with mock.patch.object(operate, "RESULT_BYTE_CAP", 10):
        assert operate._cap_result_bytes({"rows": [row, row]}) == {
            "rows": [row],
            "truncated": True,
        }
    with mock.patch.object(operate, "RESULT_BYTE_CAP", 9):
        assert operate._cap_result_bytes({"rows": [row]}) == {"rows": [], "truncated": True}
    with mock.patch.object(operate, "RESULT_BYTE_CAP", 20):
        assert operate._cap_result_bytes({"rows": [row, row]}) == {"rows": [row, row]}


# ----------------------------------------------------------------------------------- run

_URL = "https://example.org/t.parquet"


class _Engines:
    """Stubs for everything ``run`` reaches past its own checks, recording each call."""

    def __init__(self, files: list[FileEntry] | None = None, size: int | None = 5):
        self.calls: list[tuple] = []
        self.resolved = 0
        self.files = files if files is not None else [FileEntry(name="t.parquet", url=_URL)]
        self.size = size

    def install(self, mp: pytest.MonkeyPatch) -> None:
        from data_aggregator_mcp import duckquery, tabular

        async def resolve(_client: object, rid: str) -> DataResource:
            self.resolved += 1
            return DataResource(
                id=rid, source="zenodo", kind="dataset", title="t", files=self.files
            )

        async def public(url: str, *, what: str) -> None:
            self.calls.append(("egress", url, what))

        def size(url: str) -> int | None:
            self.calls.append(("size", url))
            return self.size

        def engine(name: str):
            async def call(*args: Any, **kwargs: Any) -> dict:
                self.calls.append((name, args, kwargs))
                return {"rows": [{"v": datetime.date(2024, 1, 2)}], "truncated": False}

            return call

        mp.setattr(operate, "OPERATE_AVAILABLE", True)
        mp.setattr(router, "resolve", resolve)
        mp.setattr(egress, "assert_public_url", public)
        mp.setattr(operate, "_source_size", size)
        mp.setattr(tabular, "schema", engine("schema"))
        mp.setattr(tabular, "preview", engine("preview"))
        mp.setattr(duckquery, "run_head", engine("head"))
        mp.setattr(duckquery, "run_sql", engine("sql"))
        mp.setattr(duckquery, "run_peek", engine("peek"))


def _run(op: str, **kwargs: Any) -> dict:
    return asyncio.run(operate.run(None, "zenodo:1", op, **kwargs))  # type: ignore[arg-type]


_CEIL = operate.SOURCE_BYTE_CEILING


@pytest.mark.parametrize(
    ("op", "kwargs", "engine_call", "sized"),
    [
        ("schema", {"n": 5}, ("schema", (_URL, "t.parquet"), {}), False),
        ("preview", {"n": 5}, ("preview", (_URL, "t.parquet"), {"n": 5}), False),
        ("preview", {"n": 10**18}, ("preview", (_URL, "t.parquet"), {"n": 1000}), False),
        (
            "head",
            {"n": 1001, "columns": ["a"]},
            ("head", (_URL, "t.parquet"), {"n": 1000, "columns": ["a"], "max_bytes": _CEIL}),
            True,
        ),
        (
            "head",
            {},
            ("head", (_URL, "t.parquet"), {"n": 20, "columns": None, "max_bytes": _CEIL}),
            True,
        ),
        (
            "sql",
            {"query": "SELECT 1", "n": 3},
            (
                "sql",
                (_URL, "t.parquet", "SELECT 1"),
                {"row_cap": 1000, "max_bytes": _CEIL},
            ),
            True,
        ),
        ("peek", {"query": "ignored"}, ("peek", (_URL, "t.parquet"), {"max_bytes": _CEIL}), True),
    ],
    ids=["schema", "preview", "preview-clamped", "head-clamped", "head-default", "sql", "peek"],
)
def test_each_op_reaches_its_engine_with_its_arguments(monkeypatch, op, kwargs, engine_call, sized):
    eng = _Engines()
    eng.install(monkeypatch)
    out = _run(op, **kwargs)
    expected = [("egress", _URL, "operate 't.parquet'")]
    if sized:  # only the ops that load the whole file ask for its size first
        expected.append(("size", _URL))
    assert eng.calls == [*expected, engine_call]
    assert out == {"rows": [{"v": "2024-01-02"}], "truncated": False, "file": "t.parquet", "op": op}


@pytest.mark.parametrize("op", ["head", "sql", "peek"])
def test_a_declared_size_past_the_ceiling_is_refused_before_the_engine(monkeypatch, op):
    eng = _Engines(size=_CEIL + 1)
    eng.install(monkeypatch)
    with pytest.raises(OperateNotSupportedError) as err:
        _run(op, query="SELECT 1")
    assert str(err.value) == (
        f"[OperateNotSupportedError] 't.parquet' is {_CEIL + 1} bytes, over the operate "
        f"ceiling of {_CEIL}; head/sql load the whole file into memory — use fetch instead"
    )
    assert [c[0] for c in eng.calls] == ["egress", "size"]
    # Positive control: at the ceiling, and with no declared size, the engine runs.
    for size in (_CEIL, None):
        eng = _Engines(size=size)
        eng.install(monkeypatch)
        assert _run(op, query="SELECT 1")["op"] == op
        assert eng.calls[-1][0] == op


@_PROPS
@given(
    n=st.one_of(
        st.integers(max_value=0),
        st.booleans(),
        st.floats(allow_nan=False),
        st.text(max_size=3),
        st.none(),
    )
)
def test_a_row_count_that_is_not_a_positive_int_is_refused_before_any_io(n):
    with pytest.MonkeyPatch.context() as mp:
        eng = _Engines()
        eng.install(mp)
        with pytest.raises(ValidationError) as err:
            _run("head", n=n)
        assert str(err.value) == f"[ValidationError] n must be a positive integer; got {n!r}"
        assert eng.resolved == 0 and eng.calls == []


@_PROPS
@given(n=st.integers(min_value=1, max_value=10**30))
def test_a_positive_row_count_is_clamped_to_the_row_cap(n):
    with pytest.MonkeyPatch.context() as mp:
        eng = _Engines()
        eng.install(mp)
        _run("preview", n=n)
        assert eng.calls[-1] == ("preview", (_URL, "t.parquet"), {"n": min(n, operate.ROW_CAP)})


@pytest.mark.parametrize(
    ("op", "kwargs", "message"),
    [
        (
            "describe",
            {},
            "[ValidationError] unknown op 'describe'; expected one of "
            "('schema', 'preview', 'head', 'sql', 'peek')",
        ),
        ("sql", {}, "[ValidationError] op='sql' requires a query"),
        ("sql", {"query": ""}, "[ValidationError] op='sql' requires a query"),
    ],
    ids=["unknown-op", "sql-no-query", "sql-empty-query"],
)
def test_a_bad_op_or_missing_query_is_refused_before_any_io(monkeypatch, op, kwargs, message):
    eng = _Engines()
    eng.install(monkeypatch)
    with pytest.raises(ValidationError) as err:
        _run(op, **kwargs)
    assert str(err.value) == message
    assert eng.resolved == 0 and eng.calls == []
    # Positive control: the same stubs answer a valid sql call.
    assert _run("sql", query="SELECT 1")["op"] == "sql"


@pytest.mark.parametrize(
    "url",
    ["ftp://example.org/t.parquet", "file:///tmp/t.parquet", "s3://bucket/t.parquet"],
    ids=["ftp", "file-without-opt-in", "s3"],
)
def test_a_scheme_other_than_http_is_refused_before_the_egress_check(monkeypatch, url):
    monkeypatch.delenv("DATA_AGGREGATOR_MCP_ALLOW_FILE_URLS", raising=False)
    eng = _Engines(files=[FileEntry(name="t.parquet", url=url)])
    eng.install(monkeypatch)
    scheme = url.split(":", 1)[0]
    with pytest.raises(OperateNotSupportedError) as err:
        _run("schema")
    assert str(err.value) == (
        f"[OperateNotSupportedError] URL scheme {scheme!r} is not allowed for operate "
        f"(only http/https): {url}"
    )
    assert eng.calls == []
    # Positive control: http is let through to the egress check and the engine.
    eng = _Engines(files=[FileEntry(name="t.parquet", url="http://example.org/t.parquet")])
    eng.install(monkeypatch)
    assert _run("schema")["op"] == "schema"
    assert [c[0] for c in eng.calls] == ["egress", "schema"]


def test_a_record_the_fetch_gate_refuses_is_refused_before_file_selection(monkeypatch):
    from data_aggregator_mcp.errors import FetchNotSupportedError

    eng = _Engines(files=[])  # no operable file: selection would refuse otherwise
    eng.install(monkeypatch)
    monkeypatch.setattr(fetch_gate, "refusal", lambda _r: "gated upstream")
    with pytest.raises(FetchNotSupportedError) as err:
        _run("schema")
    assert str(err.value) == "[FetchNotSupportedError] gated upstream"
    monkeypatch.setattr(fetch_gate, "refusal", lambda _r: None)
    with pytest.raises(OperateNotSupportedError, match="no operable tabular file"):
        _run("schema")


def test_an_engine_past_the_wall_clock_is_refused_by_name(monkeypatch):
    from data_aggregator_mcp import tabular

    eng = _Engines()
    eng.install(monkeypatch)

    async def slow(*_a: Any, **_k: Any) -> dict:
        await asyncio.sleep(5)
        return {}

    monkeypatch.setattr(tabular, "schema", slow)
    monkeypatch.setattr(operate, "WALL_TIMEOUT_S", 0.01)
    with pytest.raises(OperateNotSupportedError) as err:
        _run("schema")
    assert str(err.value) == (
        "[OperateNotSupportedError] operate op='schema' exceeded 0.01s wall-clock limit"
    )
    assert isinstance(err.value.__cause__, TimeoutError)
    # Positive control: under the limit the same op answers.
    monkeypatch.setattr(operate, "WALL_TIMEOUT_S", 5.0)
    eng.install(monkeypatch)
    assert _run("schema")["op"] == "schema"


# ------------------------------------------------------------------- the missing extra


def test_without_the_extra_the_module_imports_and_every_op_names_the_extra(monkeypatch):
    """The import guard's other arm: the base install has no duckdb/pyarrow. A copy of
    the module is loaded with both imports failing, as they do there."""
    spec = importlib.util.find_spec("data_aggregator_mcp.operate")
    assert spec is not None and spec.origin is not None
    monkeypatch.setitem(sys.modules, "duckdb", None)  # None in sys.modules: ImportError
    monkeypatch.setitem(sys.modules, "pyarrow", None)
    copy_spec = importlib.util.spec_from_file_location("_operate_no_extra", spec.origin)
    assert copy_spec is not None and copy_spec.loader is not None
    bare = importlib.util.module_from_spec(copy_spec)
    copy_spec.loader.exec_module(bare)
    assert bare.OPERATE_AVAILABLE is False
    for op in operate.OPERATE_MODES:
        with pytest.raises(OperateNotSupportedError) as err:
            asyncio.run(bare.run(None, "zenodo:1", op))  # type: ignore[arg-type]
        assert str(err.value) == f"[OperateNotSupportedError] {operate.MISSING_EXTRA_MSG}"
    # Positive control: the module as installed here has the extra.
    assert operate.OPERATE_AVAILABLE is True
