"""Property-based tests of ``_ontology``'s invariants (Hypothesis).

What every rendering must hold whatever the names a registry answers: quoting that no
term can break, an operator count that matches what the renderer spends, a shortened
expansion that fits, keeps each facet's typed name, shares its spare slots in turn and
accounts for every term it drops; and two disjoint channels, a lookup failure in
``errors`` and a no-match in ``unresolved_entities``.

Deterministic (``derandomize=True``, no example database) and bounded, like
``test_fuzz_properties``. No network: the resolvers are replaced.
"""

from __future__ import annotations

import asyncio
import re
from collections import Counter
from typing import Any

import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

from data_aggregator_mcp import _ontology, anatomy, assay, chemistry, mesh, taxonomy
from data_aggregator_mcp._ontology import (
    FacetGroup,
    and_group,
    count_operators,
    or_group,
    unresolved_entities,
    within_operator_limit,
)

_FAST = settings(max_examples=300, derandomize=True, database=None, deadline=None)

# Pieces chosen to reach every branch the renderer has: operator words in both cases,
# words that contain one, quotes, runs of spaces, case variants (ASCII and not).
_PIECES = [
    "AND",
    "OR",
    "NOT",
    "and",
    "or",
    "ANDROGEN",
    "liver",
    "Liver",
    "LIVER",
    "hepar",
    "Straße",
    "STRASSE",
    "é",
    '"',
    " ",
    "\t",
    "seq",
]
# A name as a registry might answer it. No parentheses, so a rendering can be split
# back into its facets from the right (see ``_facets``).
_term = st.one_of(
    st.lists(st.sampled_from(_PIECES), min_size=1, max_size=4).map(" ".join),
    st.text(alphabet=st.characters(exclude_characters="()"), max_size=12),
)


@st.composite
def _group(draw: Any) -> FacetGroup:
    terms = draw(st.lists(_term, min_size=1, max_size=7))
    typed = draw(st.one_of(st.sampled_from(terms), _term))
    return FacetGroup(input=typed, terms=tuple(terms))


# The caller's query as the router passes it: quotes balanced (``balance_query``).
_plain = st.lists(
    st.sampled_from(["rna", "seq", "AND", "OR", "NOT", "and", '"a AND b"', "(x)", "ANDROGEN"]),
    max_size=6,
).map(" ".join)


def _rendered(term: str) -> str:
    return term.replace('"', " ").strip()


def _key(term: str) -> str:
    return " ".join(_rendered(term).split()).casefold()


_TAIL = re.compile(r'(?s)\((.*)\) AND \(((?:"[^"]*"(?: OR "[^"]*")*)?)\)')


def _facets(query: str, n: int) -> tuple[str, list[list[str]]]:
    """Split a rendering of ``n`` facets back into the plain query and each facet's
    names, from the right."""
    names: list[list[str]] = []
    for _ in range(n):
        m = _TAIL.fullmatch(query)
        assert m is not None, query
        query = m.group(1)
        names.insert(0, re.findall(r'"([^"]*)"', m.group(2)))
    return query, names


# --- or_group / and_group / count_operators ---------------------------------------


@_FAST
@given(st.lists(_term, max_size=8))
def test_or_group_quotes_every_usable_term_and_nothing_inside_counts(terms: list[str]) -> None:
    usable = [_rendered(t) for t in terms if _rendered(t)]
    rendered = or_group(terms)
    assert rendered == " OR ".join(f'"{t}"' for t in usable)
    assert rendered.count('"') == 2 * len(usable)
    # Only the joining ORs are operators, whatever the names hold.
    assert count_operators(rendered) == max(len(usable) - 1, 0)


@_FAST
@given(_plain, st.lists(_term, min_size=1, max_size=8))
def test_and_group_adds_one_and_plus_the_or_group(plain: str, terms: list[str]) -> None:
    usable = [t for t in terms if _rendered(t)]
    query = and_group(plain, terms)
    assert query == f"({plain}) AND ({or_group(terms)})"
    assert count_operators(query) == count_operators(plain) + 1 + max(len(usable) - 1, 0)


@_FAST
@given(st.text(max_size=40), st.text(max_size=40))
@example('"a AND b"', "AND")
@example("ANDROGEN", "OR")
def test_count_operators_ignores_quoted_and_lower_case_text(a: str, b: str) -> None:
    # Lower case never counts (no lower-cased character is an upper-case A-Z).
    assert count_operators(a.lower()) == 0
    # Anything inside a pair of quotes never counts.
    assert count_operators('"' + a.replace('"', "") + '"') == 0
    # Two quote-balanced texts joined by a space count apart.
    if a.count('"') % 2 == 0:
        assert count_operators(f"{a} {b}") == count_operators(a) + count_operators(b)


# --- within_operator_limit ----------------------------------------------------------


@_FAST
@given(_plain, st.lists(_group(), max_size=4), st.integers(min_value=-2, max_value=24))
@example("rna", [FacetGroup("liver", ("liver", "Liver", "hepar"))], 2)
@example("rna", [FacetGroup("x", ('"', " ", "y"))], 1)
@example("rna", [FacetGroup("x", ('"',))], 1)
def test_a_rendering_fits_keeps_each_facet_and_accounts_for_every_term(
    plain: str, groups: list[FacetGroup], limit: int
) -> None:
    full = plain
    for g in groups:
        full = and_group(full, g.terms)
    fitted = within_operator_limit(plain, groups, limit)

    if count_operators(full) <= limit:
        assert fitted == (full, [])  # byte-identical when it fits
        return
    if count_operators(plain) + len(groups) > limit:
        assert fitted is None  # not even one name per facet
        return
    assert fitted is not None
    query, left_out = fitted
    assert count_operators(query) <= limit
    assert left_out  # something had to go, and it is named

    rest, names = _facets(query, len(groups))
    assert rest == plain
    every = [t for g in groups for t in g.terms]
    assert not Counter(left_out) - Counter(every)  # only terms of the groups
    assert sum(map(len, names)) + len(left_out) == len(every)  # each term once

    distinct = [len({_key(t) for t in g.terms if _key(t)}) for g in groups]
    for g, kept, d in zip(groups, names, distinct, strict=True):
        keys = [_key(n) for n in kept]
        assert all(keys) and len(set(keys)) == len(keys)  # no slot on a variant or blank
        assert all(any(_rendered(t) == n for t in g.terms) for n in kept)
        assert len(kept) <= d
        if d:
            assert kept  # every facet keeps a name
            typed = _key(g.input)
            if typed and any(_key(t) == typed for t in g.terms):
                assert keys[0] == typed  # and the caller's own comes first
    # Spare slots go in turn: no facet is two names ahead of one that has more to give.
    for i, k_i in enumerate(map(len, names)):
        if k_i < distinct[i]:
            assert all(len(k) <= k_i + 1 for k in names)
    # A slot is left unused only when every facet holds all its names.
    if count_operators(query) < limit:
        assert [len(k) for k in names] == distinct


def test_the_typed_name_matches_across_case_quotes_and_spacing() -> None:
    group = FacetGroup(input=' "Zea  MAYS" ', terms=("maize", "corn", "zea mays"))
    assert within_operator_limit("q", [group], 2) == (
        '(q) AND ("zea mays" OR "maize")',
        ["corn"],
    )


# --- the expanders and unresolved_entities ------------------------------------------

_EXPANDERS = [
    ("organism", "expand_organism", taxonomy, "resolve_taxon", "taxonomy"),
    ("disease", "expand_disease", mesh, "resolve_mesh", "mesh"),
    ("tissue", "expand_tissue", anatomy, "resolve_uberon", "uberon"),
    ("chemical", "expand_chemical", chemistry, "resolve_chebi", "chebi"),
    ("assay", "expand_assay", assay, "resolve_edam", "edam"),
]


def _info(field: str, canonical: str, synonyms: tuple[str, ...]) -> Any:
    if field == "organism":
        return taxonomy.TaxonInfo(
            taxid=1, canonical_name=canonical, synonyms=synonyms, is_plant=False
        )
    if field == "disease":
        return mesh.MeshInfo(ui="D1", canonical=canonical, synonyms=synonyms)
    if field == "tissue":
        return anatomy.UberonInfo(uberon_id="UBERON:1", canonical=canonical, synonyms=synonyms)
    if field == "chemical":
        return chemistry.ChebiInfo(chebi_id="CHEBI:1", canonical=canonical, synonyms=synonyms)
    return assay.EdamInfo(edam_id="EDAM:topic_1", canonical=canonical, synonyms=synonyms)


# What a resolver does: answers a term, answers no match, or fails.
_outcome = st.one_of(
    st.tuples(st.just("match"), _term.filter(lambda t: bool(_rendered(t))), st.lists(_term)),
    st.just(("none",)),
    st.just(("fail",)),
)


@pytest.mark.parametrize(("field", "expander", "mod", "resolver", "key"), _EXPANDERS)
@_FAST
@given(name=st.one_of(st.none(), _term), outcome=_outcome, query=_plain)
def test_an_expansion_lands_in_exactly_one_channel(
    field: str,
    expander: str,
    mod: Any,
    resolver: str,
    key: str,
    name: str | None,
    outcome: tuple[Any, ...],
    query: str,
) -> None:
    calls: list[str] = []

    async def fake(_client: object, given_name: str) -> Any:
        calls.append(given_name)
        if outcome[0] == "fail":
            raise RuntimeError("registry down")
        if outcome[0] == "none":
            return None
        return _info(field, outcome[1], tuple(outcome[2]))

    errors: dict[str, str] = {}
    groups: list[FacetGroup] = []
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(mod, resolver, fake)
        effective, echo = asyncio.run(
            getattr(_ontology, expander)(None, query, name, errors, groups)
        )
    unresolved = unresolved_entities({field: name}, {field: echo}, errors)

    if not name or not name.strip():
        # A blank entity is neither looked up nor reported anywhere.
        assert (calls, effective, echo, errors, groups, unresolved) == ([], query, None, {}, [], [])
        return
    assert calls == [name]
    if outcome[0] == "fail":
        assert errors == {key: "RuntimeError: registry down"}
        assert (effective, echo, groups, unresolved) == (query, None, [], [])
    elif outcome[0] == "none":
        assert (effective, echo, errors, groups) == (query, None, {}, [])
        assert [u.field for u in unresolved] == [field] and unresolved[0].input == name
    else:
        terms = tuple(dict.fromkeys([outcome[1], *outcome[2]]))
        assert effective == and_group(query, terms)
        assert groups == [FacetGroup(input=name, terms=terms)]
        assert echo is not None and echo.input == name and errors == {} and unresolved == []


_maybe_name = st.one_of(st.none(), st.sampled_from(["", "  ", "x", "Liver", " é "]))


@_FAST
@given(
    supplied=st.fixed_dictionaries({f: _maybe_name for f, *_ in _ontology.ONTOLOGY_FIELDS}),
    matched=st.sets(st.sampled_from([f for f, *_ in _ontology.ONTOLOGY_FIELDS])),
    failed=st.sets(st.sampled_from([k for *_, k in _ontology.ONTOLOGY_FIELDS])),
)
def test_unresolved_is_every_supplied_unmatched_unfailed_entity_in_table_order(
    supplied: dict[str, str | None], matched: set[str], failed: set[str]
) -> None:
    expansions = {f: (object() if f in matched else None) for f in supplied}
    errors = {k: "boom" for k in failed}
    out = unresolved_entities(supplied, expansions, errors)
    expected = [
        (field, ontology)
        for field, ontology, key in _ontology.ONTOLOGY_FIELDS
        if (supplied[field] or "").strip() and field not in matched and key not in failed
    ]
    assert [(u.field, u.ontology) for u in out] == expected
    for u in out:
        assert u.input == supplied[u.field]
        assert u.note.startswith(f"{u.ontology} returned no match for {u.field}=")
