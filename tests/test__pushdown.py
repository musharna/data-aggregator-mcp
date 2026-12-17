"""``_pushdown``: the clause builders an upstream index evaluates for the facet filters.

The invariant the module states: an upstream clause may never exclude a record the
router's post-filter would keep. A kind clause is checked here against the module's own
normalizer contract (``kind_map.get(type, OTHER_KIND)``), evaluated by a small model of
the clause the builders emit (a field holding one of a list of values, or none of them).
The live partition test in ``test_filter_pushdown.py`` checks the same against the real
upstreams.
"""

from __future__ import annotations

import re
from types import SimpleNamespace

from hypothesis import given, settings
from hypothesis import strategies as st

from data_aggregator_mcp import _pushdown, router
from data_aggregator_mcp.models import DataResource


def test_a_type_mapped_to_other_is_kept_by_the_other_clause() -> None:
    """A type a map names with kind ``other`` (DataCite's own ``Other``, say) normalizes
    to ``other``, so kind=other must keep it. The clause was ``NOT`` every named type,
    this one included, so pushdown dropped the records the post-filter keeps. Positive
    control: the types mapped to a real kind are still the ones excluded."""
    kinds = {"Dataset": "dataset", "Other": "other", "Software": "software"}
    assert _pushdown.kind_clause("t", kinds, "other") == "NOT t:(Dataset OR Software)"
    assert _pushdown.kind_clause("t", kinds, "other", quoted=True) == (
        'NOT t:("Dataset" OR "Software")'
    )
    # A map naming only ``other`` types leaves every record ``other``: no clause.
    assert _pushdown.kind_clause("t", {"Other": "other"}, "other") is None
    # Positive control: the other kinds are untouched.
    assert _pushdown.kind_clause("t", kinds, "dataset") == "t:(Dataset)"


def test_the_shipped_maps_other_clause_is_unchanged() -> None:
    """Neither shipped map names a type as ``other``, so their ``other`` clause is still
    the complement of every type they name: the fix sends the same query as before."""
    from data_aggregator_mcp import datacite, zenodo

    for adapter in (zenodo, datacite):
        field, kinds = adapter._KIND_FIELD, adapter._KIND_MAP
        assert _pushdown.OTHER_KIND not in kinds.values()
        assert _pushdown.kind_clause(field, kinds, "other") == (
            f"NOT {field}:({' OR '.join(sorted(kinds))})"
        )


# --- properties ------------------------------------------------------------------------

# derandomize: the same examples every run, so a red run is reproducible (as in
# test_fuzz_properties.py).
_PROPS = settings(max_examples=200, derandomize=True, database=None, deadline=None)

_FIELD = "t"
_KINDS = ("dataset", "publication", "software", "study", _pushdown.OTHER_KIND)
# Upstream type names as the shipped maps spell them: one bare term each. A name needing
# Lucene escaping is outside what ``kind_clause`` claims to build.
_TYPE = st.from_regex(r"[A-Za-z][A-Za-z0-9]{0,8}", fullmatch=True)
_KIND_CLAUSE = re.compile(rf"(NOT )?{_FIELD}:\((.+)\)")


def _selects(clause: str, rtype: str | None, *, quoted: bool) -> bool:
    """Does an upstream holding ``rtype`` (None: no type at all) match ``clause``? The
    model of ``field:(a OR b)``: the field holds one of the listed values; ``NOT``
    matches every record that does not, a record with no type among them."""
    m = _KIND_CLAUSE.fullmatch(clause)
    assert m, clause
    negated, body = m.groups()
    names = body.split(" OR ")
    if quoted:
        assert all(n.startswith('"') and n.endswith('"') for n in names), clause
        names = [n[1:-1] for n in names]
    hit = rtype is not None and rtype in names
    return not hit if negated else hit


def _record(kind: str, year: int | None) -> DataResource:
    return DataResource(id="x:1", source="x", kind=kind, title="t", year=year)


@_PROPS
@given(
    kind_map=st.dictionaries(_TYPE, st.sampled_from(_KINDS), max_size=8),
    unmapped=st.lists(_TYPE, max_size=4),
    kind=st.sampled_from(_KINDS),
    quoted=st.booleans(),
)
def test_a_kind_clause_selects_exactly_what_the_post_filter_keeps(
    kind_map: dict[str, str], unmapped: list[str], kind: str, quoted: bool
) -> None:
    """The module's invariant, against the router's own post-filter: an upstream record
    of any type (mapped, unmapped, or none) matches the clause exactly when the record
    its adapter normalizes passes ``kind``. A None clause pushes nothing, which is only
    right when the post-filter keeps every record or none (no type maps to the kind)."""
    clause = _pushdown.kind_clause(_FIELD, kind_map, kind, quoted=quoted)
    for rtype in [*kind_map, *unmapped, None]:
        normalized = kind_map.get(str(rtype), _pushdown.OTHER_KIND)
        keeps = router._passes_filters(_record(normalized, None), {"kind": kind})
        if clause is None:
            assert keeps == (kind == _pushdown.OTHER_KIND), (kind_map, kind, rtype)
        else:
            assert _selects(clause, rtype, quoted=quoted) == keeps, (clause, rtype)


@_PROPS
@given(
    kind_map=st.dictionaries(_TYPE, st.sampled_from(_KINDS), min_size=1, max_size=8),
    quoted=st.booleans(),
)
def test_the_kind_clauses_partition_the_upstream(kind_map: dict[str, str], quoted: bool) -> None:
    """Every upstream type, untyped included, is selected by exactly one kind's clause
    (counting a None ``other`` clause as selecting all that no other kind takes): the
    offline twin of ``test_live_kind_clauses_partition_the_upstream``."""
    clauses = {k: _pushdown.kind_clause(_FIELD, kind_map, k, quoted=quoted) for k in _KINDS}
    for rtype in [*kind_map, "Unnamed", None]:
        hits = [
            k for k, c in clauses.items() if c is not None and _selects(c, rtype, quoted=quoted)
        ]
        if clauses[_pushdown.OTHER_KIND] is None and not hits:
            hits = [_pushdown.OTHER_KIND]
        assert len(hits) == 1, (kind_map, rtype, hits)


_RANGE_CLAUSE = re.compile(r"y:\[(\S+) TO (\S+)\]")
_YEAR = st.none() | st.integers(min_value=-10_000, max_value=100_000)


@_PROPS
@given(low=_YEAR, high=_YEAR, year=_YEAR)
def test_a_year_range_selects_exactly_what_the_post_filter_keeps(
    low: int | None, high: int | None, year: int | None
) -> None:
    """``range_clause`` as DataCite calls it (``str`` of each bound): no clause when both
    ends are open, and otherwise an inclusive range that keeps a record of ``year`` (None:
    the upstream has no year) exactly when the router's post-filter keeps it."""
    clause = _pushdown.range_clause(
        "y", str(low) if low is not None else None, str(high) if high is not None else None
    )
    keeps = router._passes_filters(
        _record("dataset", year), {"published_after": low, "published_before": high}
    )
    if clause is None:
        assert low is None and high is None and keeps
        return
    m = _RANGE_CLAUSE.fullmatch(clause)
    assert m, clause
    lo, hi = m.groups()
    selects = year is not None and (lo == "*" or year >= int(lo)) and (hi == "*" or year <= int(hi))
    assert selects == keeps, (clause, year)


_CLAUSES = st.lists(st.from_regex(r"[a-z]{1,4}:\[[0-9] TO \*\]", fullmatch=True), max_size=4)


@st.composite
def _balanced(draw: st.DrawFn, depth: int = 0) -> str:
    """A query whose parentheses balance: words, operators and nested groups."""
    parts = draw(
        st.lists(
            st.sampled_from(["soil", "OR", "AND", "NOT", "é", "*", "a:b"])
            | (st.deferred(lambda: _balanced(depth + 1)).map(lambda s: f"({s})"))
            if depth < 2
            else st.sampled_from(["soil", "OR", "é"]),
            min_size=1,
            max_size=5,
        )
    )
    return " ".join(parts)


def _closing(text: str) -> int:
    """Index of the parenthesis closing the one that opens ``text``."""
    depth = 0
    for i, ch in enumerate(text):
        depth += {"(": 1, ")": -1}.get(ch, 0)
        if depth == 0:
            return i
    raise AssertionError(f"unbalanced: {text!r}")


@_PROPS
@given(query=_balanced(), clauses=_CLAUSES)
def test_no_clause_lands_inside_the_query(query: str, clauses: list[str]) -> None:
    """``with_clauses`` keeps the query in one group so its top-level OR cannot capture a
    clause: the group opening the result closes right after the query, and every clause
    follows at the top level, in order, ANDed. With no clauses the query is sent as is."""
    got = _pushdown.with_clauses(query, clauses)
    if not clauses:
        assert got == query
        return
    end = _closing(got)
    assert got[: end + 1] == f"({query})"
    assert got[end + 1 :] == "".join(f" AND {c}" for c in clauses)


@_PROPS
@given(
    blank=st.text(alphabet=" \t\n\r\u3000", max_size=4),
    clauses=_CLAUSES.filter(bool),
)
def test_a_blank_query_contributes_no_group(blank: str, clauses: list[str]) -> None:
    """A blank query (whitespace Lucene skips too) sends the clauses alone: ``()`` is a
    parse error upstream. Positive control: a word in it brings the group back."""
    assert _pushdown.with_clauses(blank, clauses) == " AND ".join(clauses)
    assert _pushdown.with_clauses(blank + "x", clauses).startswith(f"({blank}x) AND ")


@_PROPS
@given(
    filters=st.dictionaries(
        st.sampled_from(["published_after", "published_before", "kind", "other"]),
        st.none() | st.integers() | st.booleans() | st.text(max_size=3),
    )
)
def test_active_drops_exactly_the_none_filters(filters: dict[str, object]) -> None:
    """``active`` keeps every bound that constrains anything, a year 0 or an empty kind
    included (only None is "no filter"), leaves its input as it was, and is idempotent."""
    before = dict(filters)
    got = _pushdown.active(filters)
    assert filters == before
    assert got == {k: v for k, v in filters.items() if v is not None}
    assert _pushdown.active(got) == got


def test_only_an_adapter_with_both_methods_is_a_pushdown() -> None:
    """``FilterPushdown`` is what the router and ``sources`` test adapters against: the two
    shipped pushdown modules are, a module with ``search`` alone is not."""
    from data_aggregator_mcp import datacite, zenodo

    assert isinstance(zenodo, _pushdown.FilterPushdown)
    assert isinstance(datacite, _pushdown.FilterPushdown)
    assert not isinstance(SimpleNamespace(search=zenodo.search), _pushdown.FilterPushdown)
