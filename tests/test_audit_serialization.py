"""Serialization audit: what the server writes is what a reader gets back.

Each test drives a real write-then-read: a cursor token encoded and decoded, a record or
search page sent through ``server._call_tool`` (the exact JSON text and structured
content a client receives) and parsed back, a CSV/TSV/Parquet file written to disk and
read through ``operate`` (DuckDB and pyarrow run for real on a local ``file://`` URL).
No test touches the network: the only stub besides ``router.resolve`` is DuckDB's
``INSTALL httpfs`` (a download from extensions.duckdb.org), which these local reads
never use, since ``sourceio`` hands DuckDB a local path.

Tests marked ``xfail(strict=True)`` reproduce a defect in the current code; each one
passes, and so turns the suite red, once the defect is fixed.
"""

from __future__ import annotations

import base64
import codecs
import datetime
import json
import math
from typing import Any

import pytest

pytest.importorskip("duckdb")
pytest.importorskip("pyarrow")

import pyarrow as pa  # noqa: E402
import pyarrow.parquet as pq  # noqa: E402
from mcp import types  # noqa: E402

from data_aggregator_mcp import (  # noqa: E402
    _cursor,
    citation,
    croissant,
    dossier,
    duckquery,
    fair,
    operate,
    ro_crate,
    router,
    run_crate,
    server,
)
from data_aggregator_mcp.errors import ValidationError  # noqa: E402
from data_aggregator_mcp.models import (  # noqa: E402
    Creator,
    DataResource,
    FileEntry,
    Link,
    Metrics,
    SearchResult,
)

NOW = datetime.datetime(2026, 1, 2, 3, 4, 5, tzinfo=datetime.UTC)


# ---------------------------------------------------------------- helpers


def _strict_loads(text: str) -> Any:
    """``json.loads`` as RFC 8259 reads it: ``NaN``/``Infinity`` are not JSON."""

    def _refuse(token: str) -> Any:
        raise ValueError(f"not JSON: {token}")

    return json.loads(text, parse_constant=_refuse)


async def _call(name: str, arguments: dict[str, Any]) -> types.CallToolResult:
    return await server._call_tool(
        None, types.CallToolRequestParams(name=name, arguments=arguments)
    )


def _wire_structured(result: types.CallToolResult) -> Any:
    """The structured content exactly as the SDK puts it on the wire."""
    return json.loads(result.model_dump_json(by_alias=True, exclude_none=True))["structuredContent"]


@pytest.fixture
def operate_on(monkeypatch, tmp_path):
    """Serve files written under ``tmp_path`` as the single-file record ``zenodo:1``.

    Returns ``write(name, data) -> None``; ``data`` is ``bytes``, ``str`` (written as
    UTF-8) or a ``pyarrow.Table`` (written as Parquet)."""
    monkeypatch.setenv("DATA_AGGREGATOR_MCP_ALLOW_FILE_URLS", "1")
    monkeypatch.setattr(operate, "OPERATE_AVAILABLE", True)
    # Not a stub of the read itself: DuckDB reads the local path sourceio hands it.
    # Loading httpfs downloads it from extensions.duckdb.org, and a local read never uses it.
    monkeypatch.setattr(duckquery, "_LOAD_HTTPFS", "SELECT 1;")
    current: dict[str, str] = {}

    async def fake_resolve(client, rid):
        name = current["name"]
        return DataResource(
            id="zenodo:1",
            source="zenodo",
            kind="dataset",
            title="t",
            files=[FileEntry(name=name, url=(tmp_path / name).as_uri())],
        )

    monkeypatch.setattr(router, "resolve", fake_resolve)

    def write(name: str, data: bytes | str | pa.Table) -> None:
        path = tmp_path / name
        if isinstance(data, pa.Table):
            pq.write_table(data, path)
        elif isinstance(data, str):
            path.write_bytes(data.encode("utf-8"))
        else:
            path.write_bytes(data)
        current["name"] = name

    return write


async def _operate(op: str, **extra: Any) -> types.CallToolResult:
    return await _call("operate", {"id": "zenodo:1", "op": op, **extra})


def _ok(result: types.CallToolResult) -> dict[str, Any]:
    assert result.is_error is not True, result.content[0].text
    return _strict_loads(result.content[0].text)


# ---------------------------------------------------------------- cursor token


def test_cursor_round_trips_every_field_with_unicode_and_refuses_json_nan():
    state = {
        "q": 'Zoë ☃ 細胞 \U0001f9ec "quoted" back\\slash',
        "size": 10,
        "offsets": {"zenodo": 0, "datacite": 30},
        "ahead": {"zenodo": [1, 2], "gbif": []},
        "eq": "expanded ☃",
        "sources": ["zenodo", "datacite"],
        "filters": {"published_after": 2001, "published_before": None, "kind": "dataset"},
        "variants": ["Zoë ☃", "zoe snowman"],
        "raw_variants": ["Zoë ☃", "zoe snowman"],
        "fg": [["organism", ["Homo sapiens", "人"]]],
    }
    token = _cursor.encode(state)
    # The token travels in a URL-ish string field: ASCII, URL-safe alphabet only.
    assert token.isascii()
    assert set(token) <= set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_=")
    assert _cursor.decode(token) == state

    # Python's json emits and reads NaN; a crafted token carrying it must not pass as a
    # count or a page size.
    for crafted in (
        '{"q":"x","size":NaN,"offsets":{}}',
        '{"q":"x","size":5,"offsets":{"zenodo":NaN}}',
        '{"q":"x","size":5,"offsets":{"zenodo":Infinity}}',
        '{"q":"x","size":5,"offsets":{"zenodo":1.5}}',
        '{"q":"x","size":Infinity,"offsets":{}}',
    ):
        bad = base64.urlsafe_b64encode(crafted.encode()).decode()
        with pytest.raises(ValidationError, match="invalid or corrupt cursor: '?(size|offsets)"):
            _cursor.decode(bad)


# ---------------------------------------------------------------- tool results on the wire


@pytest.mark.asyncio
async def test_resolve_wire_text_parses_back_to_the_identical_record(monkeypatch):
    record = DataResource(
        id="zenodo:42",
        source="zenodo",
        kind="dataset",
        title='Ünïcode ☃ \U0001f600 <b>&amp;</b> "q" \\ \t tab',
        creators=[Creator(name="Zoë Ångström", orcid="0000-0002-1825-0097"), Creator(name="")],
        year=0,
        description=None,
        doi="10.5281/zenodo.42",
        identifiers={"pmid": "123"},
        files=[
            FileEntry(name="ü/a b.csv", size=0, url="https://x.example/a%20b", checksum="md5:00"),
            FileEntry(name="none.bin"),
        ],
        links=[Link(rel="is_derived_from", target_id="doi:10.1/x")],
        metrics=Metrics(citations=0, views=None),
        croissant={"nested": {"list": [1, None, "☃", {"deep": []}]}, "empty": {}},
        is_latest=False,
    )

    async def fake_resolve(client, rid):
        assert rid == "zenodo:42"
        return record

    monkeypatch.setattr(router, "resolve", fake_resolve)
    result = await _call("resolve", {"id": "zenodo:42"})
    text_doc = _ok(result)
    assert text_doc == _wire_structured(result)
    assert DataResource.model_validate(text_doc) == record
    assert text_doc["title"] == record.title
    assert text_doc["croissant"] == {"nested": {"list": [1, None, "☃", {"deep": []}]}, "empty": {}}


@pytest.mark.asyncio
async def test_search_wire_drops_empty_fields_and_reads_back_as_the_same_page(monkeypatch):
    page = SearchResult(
        query="細胞 ☃",
        total=2,
        count=2,
        results=[
            DataResource(id="zenodo:1", source="zenodo", kind="dataset", title="Zoë"),
            DataResource(
                id="gbif:2",
                source="gbif",
                kind="dataset",
                title="t",
                year=0,
                is_latest=False,
                description="",
                metrics=Metrics(citations=0),
                errors={"taxonomy": "rate limited ☃"},
            ),
        ],
        errors={"datacite": "boom ☃"},
        next_cursor=_cursor.encode({"q": "細胞 ☃", "size": 2, "offsets": {"zenodo": 1}}),
    )

    async def fake_search_page(client, **kwargs):
        assert kwargs["query"] == "細胞 ☃"
        return page

    monkeypatch.setattr(router, "search_page", fake_search_page)
    result = await _call("search", {"query": "細胞 ☃"})
    doc = _ok(result)
    assert doc == _wire_structured(result)
    # Dense form: an empty hit carries only its required fields; falsy values survive.
    assert doc["results"][0] == {
        "id": "zenodo:1",
        "source": "zenodo",
        "kind": "dataset",
        "title": "Zoë",
    }
    assert doc["results"][1]["year"] == 0
    assert doc["results"][1]["is_latest"] is False
    assert doc["results"][1]["description"] == ""
    assert doc["results"][1]["metrics"] == {"citations": 0}
    assert SearchResult.model_validate(doc) == page
    assert _cursor.decode(doc["next_cursor"]) == {
        "q": "細胞 ☃",
        "size": 2,
        "offsets": {"zenodo": 1},
    }


# ---------------------------------------------------------------- JSON / JSON-LD exports


@pytest.mark.asyncio
async def test_csl_json_fallback_round_trips_unicode_and_omits_absent_fields():
    full = DataResource(
        id="osf:abc",
        source="osf",
        kind="publication",
        title='Zoë\'s ☃ "study"',
        creators=[Creator(name="Ångström, A."), Creator(name="李")],
        year=2024,
    )
    bare = DataResource(id="osf:def", source="osf", kind="other", title="t")
    # render returns (citation, None) or (None, why there is none).
    out_full, why_full = await citation.render(None, full, "CSL-JSON")  # type: ignore[arg-type]
    out_bare, why_bare = await citation.render(None, bare, "csl-json")  # type: ignore[arg-type]
    assert (why_full, why_bare) == (None, None)
    assert out_full is not None and out_bare is not None
    # Control on the refusal path: a DOI-less record has no BibTeX, and says why.
    assert await citation.render(None, bare, "bibtex") == (  # type: ignore[arg-type]
        None,
        "format 'bibtex' needs a DOI; osf:def has none",
    )
    assert _strict_loads(out_full) == {
        "id": "osf:abc",
        "type": "article-journal",
        "title": 'Zoë\'s ☃ "study"',
        "author": [{"literal": "Ångström, A."}, {"literal": "李"}],
        "issued": {"date-parts": [[2024]]},
    }
    assert _strict_loads(out_bare) == {"id": "osf:def", "type": "dataset", "title": "t"}


def _rich_record() -> DataResource:
    return DataResource(
        id="zenodo:7",
        source="zenodo",
        kind="dataset",
        title="Ünïcode ☃ \U0001f600",
        creators=[Creator(name="Zoë", orcid="0000-0002-1825-0097")],
        year=2020,
        doi="10.5281/zenodo.7",
        license="CC-BY-4.0",
        access="open",
        files=[FileEntry(name="ü.csv", size=0, url="https://x.example/u.csv", checksum="md5:ab")],
        links=[Link(rel="is_derived_from", target_id="doi:10.1/y")],
    )


@pytest.mark.parametrize(
    "render",
    [
        pytest.param(lambda r: ro_crate.render(r, created=NOW), id="ro-crate"),
        pytest.param(croissant.render, id="croissant"),
        pytest.param(
            lambda r: dossier.render(r.model_copy(update={"fair": fair.assess(r)}), now=NOW),
            id="provenance",
        ),
    ],
)
def test_jsonld_exports_are_strict_json_and_keep_unicode(render):
    out = render(_rich_record())
    text = json.dumps(out, allow_nan=False, ensure_ascii=False)
    assert json.loads(text) == out
    assert "Ünïcode ☃ \U0001f600" in text
    assert "Zoë" in text

    def nulls(node: Any) -> int:
        if node is None:
            return 1
        if isinstance(node, dict):
            return sum(nulls(v) for v in node.values())
        if isinstance(node, list):
            return sum(nulls(v) for v in node)
        return 0

    # JSON-LD reads a null value as "no statement"; an export carries none.
    assert nulls(out) == 0


def test_run_crate_is_strict_json_and_keeps_query_and_error_text():
    page = SearchResult(
        query="細胞 ☃",
        total=1,
        count=1,
        results=[DataResource(id="zenodo:1", source="zenodo", kind="dataset", title="Zoë")],
        errors={"gbif": "boom ☃"},
    )
    out = run_crate.render(page, now=NOW)
    text = json.dumps(out, allow_nan=False, ensure_ascii=False)
    assert json.loads(text) == out
    assert "細胞 ☃" in text
    assert "boom ☃" in text


# ---------------------------------------------------------------- operate: CSV / TSV


@pytest.mark.asyncio
async def test_csv_preview_round_trips_bom_unicode_quotes_and_short_rows(operate_on):
    operate_on(
        "u.csv",
        codecs.BOM_UTF8
        + ('name,note,n\r\nZoë,"a, b",1\r\n"☃","line1\nline2",\r\nshort\r\n').encode(),
    )
    result = await _operate("preview")
    doc = _ok(result)
    assert doc == _wire_structured(result)
    # The BOM is not part of the first column's name.
    assert [c["name"] for c in doc["columns"]] == ["name", "note", "n"]
    assert doc["rows"] == [
        {"name": "Zoë", "note": "a, b", "n": "1"},
        {"name": "☃", "note": "line1\nline2", "n": ""},  # empty field: empty string
        {"name": "short", "note": None, "n": None},  # absent field: null
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("codec", ["utf-16-le", "utf-16-be"])
async def test_tsv_preview_and_head_read_utf16_alike(operate_on, codec):
    bom = codecs.BOM_UTF16_LE if codec.endswith("le") else codecs.BOM_UTF16_BE
    operate_on("u.tsv", bom + "é\tb\n1\t☃\n".encode(codec))
    preview = _ok(await _operate("preview"))
    head = _ok(await _operate("head"))
    assert preview["rows"] == [{"é": "1", "b": "☃"}]
    assert head["rows"] == [{"é": 1, "b": "☃"}]
    assert [c["name"] for c in preview["columns"]] == [c["name"] for c in head["columns"]]


@pytest.mark.xfail(
    strict=True,
    reason="CSV preview keeps only the last value of duplicate header names; the row "
    "has fewer keys than the columns list",
)
@pytest.mark.asyncio
async def test_csv_preview_keeps_every_value_under_duplicate_header_names(operate_on):
    operate_on("dup.csv", "a,a,b\n1,2,3\n")
    # Positive control: DuckDB (head) disambiguates the names and keeps all three.
    head = _ok(await _operate("head"))
    assert head["rows"] == [{"a": 1, "a_1": 2, "b": 3}]

    preview = _ok(await _operate("preview"))
    assert [c["name"] for c in preview["columns"]] == ["a", "a", "b"]
    row = preview["rows"][0]
    assert len(row) == len(preview["columns"])
    assert sorted(row.values()) == ["1", "2", "3"]


@pytest.mark.xfail(
    strict=True,
    reason="CSV preview row wider than the header carries a None key; the text wire "
    "emits it as a second \"null\" key that overwrites a real 'null' column, and "
    'structured content names it "None"',
)
@pytest.mark.asyncio
async def test_csv_preview_row_wider_than_header_keeps_text_and_structured_alike(operate_on):
    # Positive control: a well-formed file round-trips, and text matches structured.
    operate_on("ok.csv", "a,null\n1,2\n")
    ok = await _operate("preview")
    assert _ok(ok)["rows"] == [{"a": "1", "null": "2"}]
    assert _ok(ok) == _wire_structured(ok)

    operate_on("wide.csv", "a,null\n1,2,3\n")
    wide = await _operate("preview")
    text_doc = _ok(wide)
    # The real column named "null" holds "2"; the extra field must not replace it.
    assert text_doc["rows"][0]["null"] == "2"
    assert text_doc == _wire_structured(wide)


# ---------------------------------------------------------------- operate: Parquet / DuckDB values


@pytest.mark.asyncio
async def test_parquet_preview_and_sql_round_trip_nested_unicode_null_and_bigint(operate_on):
    table = pa.table(
        {
            "s": pa.array(["Zoë ☃ \U0001f600", None]),
            "l": pa.array([[1, 2], []], type=pa.list_(pa.int64())),
            "st": pa.array([{"k": "v", "n": None}, None]),
            "big": pa.array([2**62, -(2**62)], type=pa.int64()),
            "f": pa.array([1.5, -0.0]),
            "b": pa.array([True, None]),
        }
    )
    operate_on("x.parquet", table)
    expected = [
        {
            "s": "Zoë ☃ \U0001f600",
            "l": [1, 2],
            "st": {"k": "v", "n": None},
            "big": 2**62,
            "f": 1.5,
            "b": True,
        },
        {"s": None, "l": [], "st": None, "big": -(2**62), "f": -0.0, "b": None},
    ]
    preview = await _operate("preview")
    assert _ok(preview)["rows"] == expected
    assert _ok(preview) == _wire_structured(preview)
    sql = await _operate("sql", query="SELECT * FROM data")
    assert _ok(sql)["rows"] == expected
    assert _ok(sql) == _wire_structured(sql)


@pytest.mark.asyncio
async def test_peek_profiles_temporal_and_decimal_columns_as_strings(operate_on):
    table = pa.table(
        {
            "d": pa.array([datetime.date(2024, 1, 2), None]),
            "dec": pa.array([1, 3], type=pa.decimal128(4, 2)),
        }
    )
    operate_on("t.parquet", table)
    result = await _operate("peek")
    doc = _ok(result)
    assert doc == _wire_structured(result)
    by_name = {c["column_name"]: c for c in doc["columns"]}
    assert doc["row_count"] == 2
    assert (by_name["d"]["min"], by_name["d"]["max"], by_name["d"]["null_percentage"]) == (
        "2024-01-02",
        "2024-01-02",
        50.0,
    )
    assert (by_name["dec"]["min"], by_name["dec"]["max"]) == ("1.00", "3.00")


@pytest.mark.xfail(
    strict=True,
    reason="operate preview of a Parquet file with a timestamp column returns an error "
    "result: server json.dumps cannot encode the datetime pyarrow hands back",
)
@pytest.mark.asyncio
async def test_parquet_preview_with_a_timestamp_column_is_returned(operate_on):
    # Positive control: the same file's schema is served.
    operate_on(
        "ts.parquet",
        pa.table({"id": [1], "ts": pa.array([datetime.datetime(2024, 1, 2, 3, 4, 5)])}),
    )
    schema = _ok(await _operate("schema"))
    assert schema["columns"] == [
        {"name": "id", "type": "int64"},
        {"name": "ts", "type": "timestamp[us]"},
    ]

    doc = _ok(await _operate("preview"))
    assert doc["rows"][0]["id"] == 1
    assert doc["rows"][0]["ts"] in ("2024-01-02T03:04:05", "2024-01-02 03:04:05")


# DuckDB literal, the renderings a JSON-safe fix may give it.
_NON_JSON_SQL_VALUES = [
    ("DATE '2024-01-02'", {"2024-01-02"}),
    ("TIMESTAMP '2024-01-02 03:04:05'", {"2024-01-02T03:04:05", "2024-01-02 03:04:05"}),
    ("TIME '01:02:03'", {"01:02:03"}),
    ("1.50::DECIMAL(4,2)", {"1.50", 1.5}),
    ("'abc'::BLOB", {"abc", "YWJj"}),
    ("'6f1c1e4a-0b5e-4c6b-9b4a-1d2e3f405060'::UUID", {"6f1c1e4a-0b5e-4c6b-9b4a-1d2e3f405060"}),
    ("INTERVAL 1 DAY", {"1 day", "1 day, 0:00:00", "P1D"}),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("literal", "accepted"),
    [
        pytest.param(
            lit,
            ok,
            id=lit.split("'")[0].strip() or lit.split("::")[-1],
            marks=pytest.mark.xfail(
                strict=True,
                reason="operate sql/head rows holding a DATE/TIMESTAMP/TIME/DECIMAL/BLOB/"
                "UUID/INTERVAL value come back as an error: server json.dumps has no "
                "encoder for the Python type DuckDB fetches",
            ),
        )
        for lit, ok in _NON_JSON_SQL_VALUES
    ],
)
async def test_sql_value_types_reach_the_caller(operate_on, literal, accepted):
    operate_on("one.csv", "a\n1\n")
    # Positive control: JSON-native values come back exact.
    control = await _operate("sql", query="SELECT 42 AS v, 'é' AS w, NULL AS z")
    assert _ok(control)["rows"] == [{"v": 42, "w": "é", "z": None}]

    result = await _operate("sql", query=f"SELECT {literal} AS v")
    doc = _ok(result)
    assert doc == _wire_structured(result)
    assert doc["rows"][0]["v"] in accepted


@pytest.mark.xfail(
    strict=True,
    reason="a NaN/Infinity value is sent as bare NaN/Infinity in the text content (not "
    "JSON) while structured content sends null; the two disagree",
)
@pytest.mark.asyncio
async def test_sql_non_finite_floats_are_valid_json_and_agree_across_channels(operate_on):
    operate_on("one.csv", "a\n1\n")
    # Positive control: a finite double is strict JSON and agrees on both channels.
    finite = await _operate("sql", query="SELECT 1.5::DOUBLE AS v")
    assert _ok(finite)["rows"] == [{"v": 1.5}]
    assert _ok(finite) == _wire_structured(finite)

    result = await _operate("sql", query="SELECT 'nan'::DOUBLE AS v, 'inf'::DOUBLE AS w")
    assert result.is_error is not True
    text = result.content[0].text
    doc = _strict_loads(text)  # raises: the text carries NaN / Infinity
    assert doc == _wire_structured(result)


@pytest.mark.xfail(
    strict=True,
    reason="operate sql keeps only the last value of duplicate output column names "
    "(duckquery._records builds a dict); the row has fewer keys than columns",
)
@pytest.mark.asyncio
async def test_sql_duplicate_output_names_keep_every_value(operate_on):
    operate_on("one.csv", "a\n1\n")
    # Positive control: distinct names map one value each.
    distinct = _ok(await _operate("sql", query="SELECT 1 AS x, 2 AS y"))
    assert distinct["rows"] == [{"x": 1, "y": 2}]

    dup = _ok(await _operate("sql", query="SELECT 1 AS x, 2 AS x"))
    assert [c["name"] for c in dup["columns"]] == ["x", "x"]
    row = dup["rows"][0]
    assert len(row) == len(dup["columns"])
    assert sorted(row.values()) == [1, 2]


@pytest.mark.xfail(
    strict=True,
    reason="operate head/sql on a time-zone-aware timestamp column returns an error: "
    "DuckDB's fetch needs pytz, which no dependency or extra declares (and with pytz "
    "present the datetime then fails server json.dumps)",
)
@pytest.mark.asyncio
async def test_head_returns_a_timezone_aware_timestamp_column(operate_on):
    operate_on(
        "tz.parquet",
        pa.table(
            {
                "id": [1],
                "ts": pa.array(
                    [datetime.datetime(2024, 1, 2, 3, 4, 5, tzinfo=datetime.UTC)],
                    type=pa.timestamp("us", tz="UTC"),
                ),
            }
        ),
    )
    # Positive control: the same file, projected to its non-tz column, is served.
    plain = _ok(await _operate("head", columns=["id"]))
    assert plain["rows"] == [{"id": 1}]

    doc = _ok(await _operate("head"))
    assert doc["rows"][0]["id"] == 1
    assert doc["rows"][0]["ts"] in (
        "2024-01-02T03:04:05+00:00",
        "2024-01-02 03:04:05+00:00",
        "2024-01-02T03:04:05Z",
        "2024-01-02 03:04:05+00",
    )


def test_strict_loads_helper_refuses_nan_and_reads_json():
    # The helper several tests lean on: it must refuse what RFC 8259 refuses and read
    # what it allows, or the NaN test above could not fail for its stated reason.
    assert _strict_loads('{"a": [1.5, null, "☃"]}') == {"a": [1.5, None, "☃"]}
    for bad in ('{"a": NaN}', '{"a": Infinity}', '{"a": -Infinity}'):
        with pytest.raises(ValueError, match="not JSON"):
            _strict_loads(bad)
    assert math.isnan(json.loads('{"a": NaN}')["a"])  # plain json.loads would accept it
