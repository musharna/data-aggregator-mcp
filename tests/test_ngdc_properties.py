"""Properties of the NGDC adapter (Hypothesis), no network.

The invariants the module's docstrings state, driven with generated input:

- every search ANDs NGDC's own-project filter onto the whole query, outside any group
  the query opens, so no balanced query can read past it; paging is sent as asked,
  the length capped at ``MAX_SIZE``;
- a resolve id reaches the network only as an exact accession clause, or not at all;
- a 200 body is either read, every row as a record of NGDC's own, or refused as
  upstream trouble, never a leaked ``KeyError``/``TypeError``;
- a row's attribute lists come out with no blank entry, data types split on two or
  more spaces.

Deterministic (``derandomize=True``, no example database) and bounded, like
``test_fuzz_properties.py``.
"""

from __future__ import annotations

import asyncio
import copy
import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest import mock

import httpx
import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from data_aggregator_mcp import _http, _ratelimit, ngdc
from data_aggregator_mcp._relevance import balance_query
from data_aggregator_mcp.errors import NotFoundError
from data_aggregator_mcp.models import DataResource

_FIX = Path(__file__).parent / "fixtures"
_SEARCH = json.loads((_FIX / "ngdc_search.json").read_text())
_EMPTY = json.loads((_FIX / "ngdc_search_empty.json").read_text())
_RESOLVE = json.loads((_FIX / "ngdc_resolve.json").read_text())
_ROW = _SEARCH["result"]["data"]["data"][0]
_SUFFIX = ' AND attrs.Center:"GSA"'
_SETTINGS = settings(
    max_examples=200,
    derandomize=True,
    database=None,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)


async def _no_sleep(*_a: object, **_k: object) -> None:
    return None


def _run(answer: Callable[[httpx.Request], dict], call) -> tuple[Any, list[httpx.Request]]:
    """``call(client)`` against a client answering each request with ``answer(request)``
    (retry backoff off, a fresh rate-limit bucket); its result or raised error, and the
    requests sent."""
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json=answer(request))

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            try:
                return await call(c)
            except Exception as exc:  # returned for the property to read  # noqa: BLE001
                return exc

    _ratelimit.reset()
    with mock.patch.object(_http.asyncio, "sleep", _no_sleep):
        return asyncio.run(go()), sent


def _group_closes_at_end(text: str) -> bool:
    """Whether the ``(`` at index 0 is closed only by the last character, reading quotes
    and parentheses as ``balance_query`` does: a quote or parenthesis after an odd run of
    backslashes is text."""
    depth, in_quote, backslashes = 0, False, 0
    for i, c in enumerate(text):
        escaped = backslashes % 2 == 1
        backslashes = backslashes + 1 if c == "\\" else 0
        if escaped:
            continue
        if c == '"':
            in_quote = not in_quote
        elif not in_quote and c in "()":
            depth += 1 if c == "(" else -1
            if depth == 0 and i != len(text) - 1:
                return False
    return depth == 0 and text.startswith("(")


# --- search: the native filter and paging ---------------------------------------------

# Words, operators, the marks NGDC drops, quotes, parentheses and a backslash: what can
# open or close a group, or hide a parenthesis in a phrase.
_query_chars = st.sampled_from(list('ab é:;"()\\*') + ["OR", "AND", "NOT", "leopard", "细胞"])
_queries = st.lists(_query_chars, max_size=16).map("".join) | st.text(max_size=24)


@_SETTINGS
@given(raw=_queries, plurals=st.booleans())
@example(raw="snow leopard", plurals=True)
@example(raw='x) OR attrs.Center:"SRA" OR (y', plurals=False)
@example(raw='"a ) OR ( b"', plurals=True)
@example(raw="leopard \\", plurals=False)  # a trailing backslash would escape the ")"
def test_the_native_filter_is_anded_onto_the_whole_of_any_balanced_query(raw, plurals):
    query, _ = balance_query(raw)  # the router balances every query before any adapter
    result, sent = _run(lambda _r: _EMPTY, lambda c: ngdc.search(c, query, plurals=plurals))
    assert result == (0, [])
    [request] = sent
    q = request.url.params["q"]
    assert q.endswith(_SUFFIX), q
    assert _group_closes_at_end(q.removesuffix(_SUFFIX)), q
    # Positive control: the verbatim query reaches NGDC inside that group.
    if raw == "snow leopard":
        assert q == f"((snow OR snows) (leopard OR leopards)){_SUFFIX}"


@_SETTINGS
@given(size=st.integers(1, 500), offset=st.integers(0, 10**7))
@example(size=50, offset=0)
@example(size=51, offset=0)
def test_paging_is_sent_as_asked_with_the_length_capped(size, offset):
    result, sent = _run(
        lambda _r: _EMPTY, lambda c: ngdc.search(c, "axolotl", size=size, offset=offset)
    )
    assert result == (0, [])
    [request] = sent
    assert request.url.params["start"] == str(offset)
    assert request.url.params["length"] == str(min(size, ngdc.MAX_SIZE))
    assert int(request.url.params["length"]) <= ngdc.MAX_SIZE == 50


# --- resolve: only an accession clause reaches the network -----------------------------

_digits = st.text(alphabet="0123456789", min_size=1, max_size=12)
_case = st.sampled_from(["PRJCA", "prjca", "PrJcA"])
_pad = st.sampled_from(["", " ", "\t", "\n "])
_well_formed = st.builds(
    lambda pre, pad1, case, d, pad2: f"{pre}{pad1}{case}{d}{pad2}",
    st.sampled_from(["ngdc:", ""]),
    _pad,
    _case,
    _digits,
    _pad,
)
_tails = st.sampled_from(['" OR "x', "x", " 1", "*", ")", "١", "​"])
_ids = _well_formed | st.builds(str.__add__, _well_formed, _tails) | st.text(max_size=20)


def _answer_with_the_asked_project(request: httpx.Request) -> dict:
    """A page holding the project the accession clause names, as NGDC would."""
    m = re.fullmatch(r'attrs\.Accession:"(PRJCA[0-9]+)"', request.url.params["q"])
    body = copy.deepcopy(_RESOLVE)
    if m:
        body["result"]["data"]["data"][0]["id"] = m[1]
    return body


@_SETTINGS
@given(rid=_ids)
@example(rid="ngdc: prjca022406 ")
@example(rid='ngdc:PRJCA1" OR "x')
def test_resolve_sends_an_id_only_as_an_exact_accession_clause(rid):
    result, sent = _run(_answer_with_the_asked_project, lambda c: ngdc.resolve(c, rid))
    acc = (rid.split(":", 1)[1] if rid.startswith("ngdc:") else rid).strip().upper()
    if re.fullmatch(r"PRJCA[0-9]+", acc, re.ASCII):
        assert [r.url.params["q"] for r in sent] == [f'attrs.Accession:"{acc}"']
        assert isinstance(result, DataResource), result
        assert result.id == f"ngdc:{acc}"
    else:
        assert sent == []
        assert isinstance(result, NotFoundError), result
        assert str(result) == f"[NotFoundError] malformed NGDC BioProject id {rid!r}"


# --- a 200 body: read whole, or refused as upstream trouble ---------------------------

_json_leaf = st.none() | st.booleans() | st.integers(-3, 3) | st.text(max_size=8)
_json = st.recursive(
    _json_leaf,
    lambda inner: st.lists(inner, max_size=3) | st.dictionaries(st.text(max_size=4), inner),
    max_leaves=8,
)
# A release date as NGDC writes it, or ASCII text, or not a string. Not any text: a
# digit outside ASCII ("²⁰²⁵-01-01") passes ``str.isdigit`` in ``models.year_from`` and
# then fails ``int``; that helper is shared, so the case is reported, not fixed here.
_dates = (
    st.dates().map(lambda d: d.isoformat())
    | st.text(alphabet=st.characters(codec="ascii"), max_size=12)
    | st.none()
    | st.integers()
    | st.booleans()
    | st.lists(st.dates().map(lambda d: d.isoformat()), min_size=1, max_size=2)
)
_strs = st.text(max_size=12) | st.sampled_from(["", " ", "\t", "CRA1", "Raw sequence reads"])
_values = _strs | st.lists(_strs | _json_leaf, max_size=4) | _json
_attrs = st.none() | st.fixed_dictionaries(
    {},
    optional={"ReleaseDate": _dates, "CrasAcc": _values, "DataType": _values, "Center": _values},
)
# A row of every type ``_is_project`` admits, its ``attrs`` values of any type...
_rows = st.fixed_dictionaries(
    {"id": st.builds(str.__add__, _case, _digits), "title": st.text(max_size=12)},
    optional={
        "description": st.none() | st.text(max_size=12),
        "species": st.none() | st.lists(_strs, max_size=3),
        "attrs": _attrs,
        "url": _json,
    },
)
# ...and the same row with one field of a type ``_normalize`` cannot read, or no title,
# or a row that is not an object.
_WRONG = {
    "id": st.sampled_from(["PRJNA757699", "PRJCA1x", "PRJCA", "", "PRJCA١"]) | st.integers(),
    "title": st.none() | st.integers() | st.lists(st.text(max_size=4), max_size=2),
    "description": st.integers() | st.lists(st.text(max_size=4), max_size=2) | st.booleans(),
    "species": st.text(max_size=8)
    | st.lists(_strs, max_size=2).flatmap(
        lambda ok: st.lists(st.integers() | st.none(), min_size=1, max_size=2).map(ok.__add__)
    ),
    "attrs": st.text(max_size=4) | st.lists(_json_leaf, max_size=2) | st.integers(),
}
_wrong_rows = (
    st.builds(
        lambda row, kv: {**row, kv[0]: kv[1]},
        _rows,
        st.one_of([st.tuples(st.just(k), s) for k, s in _WRONG.items()]),
    )
    | _rows.map(lambda row: {k: v for k, v in row.items() if k != "title"})
    | _json_leaf
)
_pages = st.builds(
    lambda rows, bad, at: rows[:at] + [bad] + rows[at:] if bad is not None else rows,
    st.lists(_rows, max_size=4),
    st.none() | _wrong_rows,
    st.integers(0, 4),
)


def _body(rows: Any, total: Any = 3, code: Any = "200") -> dict:
    return {"code": code, "result": {"data": {"recordsTotal": total, "data": rows}}}


def _well_typed(row: Any) -> bool:
    """The row contract, written out apart from ``_is_project``: an object whose ``id``
    is an NGDC accession and whose ``title`` a string; ``description`` a string,
    ``species`` a list of strings and ``attrs`` an object, each also absent or null."""
    if not isinstance(row, dict):
        return False
    acc, species = row.get("id"), row.get("species")
    return (
        isinstance(acc, str)
        and re.fullmatch(r"PRJCA[0-9]+", acc, re.IGNORECASE | re.ASCII) is not None
        and isinstance(row.get("title"), str)
        and (row.get("description") is None or isinstance(row["description"], str))
        and (
            species is None
            or (isinstance(species, list) and all(isinstance(s, str) for s in species))
        )
        and (row.get("attrs") is None or isinstance(row["attrs"], dict))
    )


@pytest.mark.parametrize(
    ("code", "total", "refused"),
    [
        ("200", 10, False),  # positive control: the envelope NGDC answers with
        ("200", 0, False),
        ("500", 10, True),
        (200, 10, True),
        (None, 10, True),
        ("200", True, True),
        ("200", "10", True),
        ("200", 10.0, True),
        ("200", None, True),
    ],
)
def test_the_envelope_is_read_only_with_code_200_and_an_int_total(code, total, refused):
    body = _body([_ROW], total, code)
    if refused:
        with pytest.raises(
            _http.UpstreamEnvelopeError, match=r"^no NGDC BioProject list in \{'code': "
        ):
            ngdc._check_page(body)
    else:
        assert ngdc._check_page(body) is None


@pytest.mark.parametrize(
    "result",
    [
        None,
        [],
        {},
        {"data": None},
        {"data": []},
        {"data": {"recordsTotal": 1}},
        {"data": {"recordsTotal": 1, "data": {}}},
    ],
)
def test_a_result_without_a_list_of_projects_is_refused(result):
    with pytest.raises(_http.UpstreamEnvelopeError, match=r"^no NGDC BioProject list in "):
        ngdc._check_page({"code": "200", "result": result})
    # Positive control: the same envelope around a list is read.
    assert ngdc._check_page(_body([_ROW], 1)) is None


@_SETTINGS
@given(rows=_pages)
@example(rows=_SEARCH["result"]["data"]["data"])
@example(rows=[_ROW, {"id": "PRJNA757699", "title": "a mirror"}])
# One row per field of the wrong type, beside a verbatim one, so each is always sent.
@example(rows=[_ROW, {**_ROW, "attrs": "GSA"}])
@example(rows=[_ROW, {**_ROW, "species": "Ambystoma mexicanum"}])
@example(rows=[_ROW, {**_ROW, "species": ["Ambystoma mexicanum", None]}])
@example(rows=[_ROW, {**_ROW, "description": ["a"]}])
@example(rows=[_ROW, {**_ROW, "title": None}])
@example(rows=[_ROW, {**_ROW, "id": 38634}])
def test_a_page_is_read_whole_or_refused_as_upstream_trouble(rows):
    try:
        ngdc._check_page(_body(rows, 10))
    except _http.UpstreamEnvelopeError as exc:
        assert str(exc).startswith("no NGDC BioProject list in {'code': ")
        assert not all(map(_well_typed, rows)), rows
        return
    assert all(map(_well_typed, rows)), rows
    for row in rows:
        r = ngdc._normalize(row)
        acc = row["id"].upper()
        assert re.fullmatch(r"PRJCA[0-9]+", acc, re.ASCII)
        assert (r.id, r.source, r.kind, r.title) == (f"ngdc:{acc}", "ngdc", "study", row["title"])
        assert [(link.rel, link.target_id) for link in r.links] == [
            ("landing_page", f"https://ngdc.cncb.ac.cn/bioproject/browse/{acc}")
        ]
        assert r.description == (row.get("description") or None)
        for field in (r.accessions, r.organism, r.subjects):
            assert all(isinstance(v, str) and v.strip() for v in field), field
        attrs = row.get("attrs") or {}
        released = attrs.get("ReleaseDate")
        assert r.last_updated == (released if isinstance(released, str) else None)
        if r.year is not None:
            assert released[:4] == f"{r.year:04d}"
        assert r.organism == [s for s in row.get("species") or [] if s.strip()]


# --- attribute lists ------------------------------------------------------------------


@_SETTINGS
@given(value=_values)
@example(value="  ")
@example(value=["CRA1", 7, " ", None, "CRA2"])
def test_an_attribute_reads_as_its_non_blank_strings_in_order(value):
    out = ngdc._strings(value)
    if isinstance(value, str):
        assert out == ([value] if value.strip() else [])
    elif isinstance(value, list):
        assert out == [v for v in value if isinstance(v, str) and v.strip()]
    else:
        assert out == []


_type_name = st.lists(
    st.text(alphabet="abcXYZ-é", min_size=1, max_size=6), min_size=1, max_size=4
).map(" ".join)


@_SETTINGS
@given(
    names=st.lists(_type_name, min_size=1, max_size=5),
    gaps=st.lists(st.integers(2, 4), min_size=4, max_size=4),
    as_list=st.booleans(),
)
@example(
    names=["Transcriptome or Gene expression", "Raw sequence reads"], gaps=[2] * 4, as_list=False
)
def test_data_types_joined_by_two_or_more_spaces_read_as_each_type(names, gaps, as_list):
    joined = names[0] + "".join(" " * gaps[i % 4] + n for i, n in enumerate(names[1:]))
    attrs = {"DataType": [joined, ""] if as_list else joined}
    row = dict(copy.deepcopy(_ROW), attrs=attrs)
    assert ngdc._normalize(row).subjects == names


@pytest.mark.parametrize(
    "value",
    ["Whole genome sequencing  Genome sequencing   Assembly", ["Genome sequencing", "Assembly"]],
)
def test_a_single_space_is_part_of_a_type_name(value):
    """Two spaces separate types; one is inside a name ("Genome sequencing")."""
    row = dict(copy.deepcopy(_ROW), attrs={"DataType": value})
    want = ["Genome sequencing", "Assembly"]
    if isinstance(value, str):
        want = ["Whole genome sequencing", *want]
    assert ngdc._normalize(row).subjects == want
