"""Edge inputs to schema/preview, found by a correctness review of ``tabular`` alone.

- Record ends: the CSV sniff split lines on ``\\n`` only and decided whether the window
  ended inside the header by looking for a ``\\n``. A file with classic-Mac ``\\r`` line
  endings, which DuckDB reads, crashed both readers with the ``csv`` module's own error,
  and a header whose quoted name holds a line break was taken as whole when the window
  cut it.
"""

import pytest

pytest.importorskip("fsspec")
pytest.importorskip("pyarrow")


from data_aggregator_mcp import tabular

# --- record ends ---------------------------------------------------------------------


@pytest.mark.parametrize("eol", ["\n", "\r\n", "\r"], ids=["lf", "crlf", "cr"])
async def test_every_line_ending_reads_the_same_header_and_rows(tmp_path, eol):
    """``\\r`` alone crashed schema and preview ("new-line character seen in unquoted
    field"). Positive control: ``\\n`` and ``\\r\\n`` read the same columns and rows."""
    f = tmp_path / "t.csv"
    f.write_bytes(eol.join(["id,name", "1,a", "2,b", ""]).encode())
    sch = await tabular.schema(f.as_uri(), "t.csv")
    assert sch == {
        "format": "csv",
        "columns": [{"name": "id", "type": "string"}, {"name": "name", "type": "string"}],
        "row_estimate": None,
    }
    pre = await tabular.preview(f.as_uri(), "t.csv", n=5)
    assert pre["rows"] == [{"id": "1", "name": "a"}, {"id": "2", "name": "b"}]
    assert "truncated" not in pre


@pytest.mark.parametrize("eol", ["\n", "\r"], ids=["lf", "cr"])
async def test_a_window_cut_mid_row_returns_whole_rows_whatever_the_line_ending(tmp_path, eol):
    """With ``\\r`` line endings the half row at the window's end must be dropped and
    the page flagged, as it is with ``\\n``."""
    f = tmp_path / "wide.csv"
    cell = "x" * 100
    f.write_bytes(
        (
            "id,text,value" + eol + "".join(f"{i},{cell},{i * 1000}{eol}" for i in range(2000))
        ).encode()
    )
    out = await tabular.preview(f.as_uri(), "wide.csv", n=1000)
    assert out["truncated"] is True
    assert 0 < len(out["rows"]) < 1000
    for i, row in enumerate(out["rows"]):
        assert row == {"id": str(i), "text": cell, "value": str(i * 1000)}
    sch = await tabular.schema(f.as_uri(), "wide.csv")
    assert "truncated" not in sch
    assert [c["name"] for c in sch["columns"]] == ["id", "text", "value"]


def _long_header(first: str) -> str:
    """A header wider than the sniff window whose first name is ``first``."""
    return first + "," + ",".join(f"c{i}" for i in range(20_000)) + "\n1,2\n"


async def test_a_header_cut_after_a_quoted_line_break_is_reported_cut(tmp_path):
    """The window holds a ``\\n`` (inside the quoted first name), so the cut header was
    reported whole: schema listed a partial last name with no ``truncated``, and
    preview named that column with the cut mark appended. Positive control: the same
    quoted line break in a header that fits is a name like any other."""
    f = tmp_path / "wide_header.csv"
    f.write_text(_long_header('"a\nb"'), newline="")
    assert len(f.read_bytes()) > tabular._CSV_SNIFF_BYTES
    sch = await tabular.schema(f.as_uri(), "wide_header.csv")
    assert sch["truncated"] is True
    pre = await tabular.preview(f.as_uri(), "wide_header.csv", n=5)
    assert pre["truncated"] is True
    assert pre["rows"] == []
    assert [c["name"] for c in pre["columns"]] == [c["name"] for c in sch["columns"]]
    assert not pre["columns"][-1]["name"].endswith(tabular._CUT_MARK)

    fits = tmp_path / "fits.csv"
    fits.write_text('"a\nb",c\r\n1,2\r\n', newline="")
    sch = await tabular.schema(fits.as_uri(), "fits.csv")
    assert [c["name"] for c in sch["columns"]] == ["a\nb", "c"]
    assert "truncated" not in sch
    pre = await tabular.preview(fits.as_uri(), "fits.csv", n=5)
    assert pre["rows"] == [{"a\nb": "1", "c": "2"}]
    assert "truncated" not in pre


async def test_a_window_ending_on_the_headers_carriage_return_holds_the_whole_header(
    tmp_path, monkeypatch
):
    """A window ending between the ``\\r`` and ``\\n`` of the header's line break holds
    the whole header, but it was flagged ``truncated`` for want of a ``\\n``. Positive
    control: a window ending one character earlier, inside the last name, is cut."""
    f = tmp_path / "t.csv"
    f.write_bytes(b"alpha,beta\r\n1,2\r\n")
    monkeypatch.setattr(tabular, "_CSV_SNIFF_BYTES", len("alpha,beta\r"))
    whole = await tabular.schema(f.as_uri(), "t.csv")
    assert [c["name"] for c in whole["columns"]] == ["alpha", "beta"]
    assert "truncated" not in whole

    monkeypatch.setattr(tabular, "_CSV_SNIFF_BYTES", len("alpha,bet"))
    cut = await tabular.schema(f.as_uri(), "t.csv")
    assert cut["truncated"] is True
    assert [c["name"] for c in cut["columns"]] == ["alpha", "bet"]
