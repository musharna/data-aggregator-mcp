"""Properties of ``_relevance``: what holds for every query and every hit (Hypothesis).

Deterministic (``derandomize=True``, no example database) and bounded, so it runs in the
ordinary suite. Each property is a sentence of a docstring in the module: a repair is
balanced and a fixed point of itself, a record titled with the query names all of it
however its accents are encoded, a score's parts stay inside their bounds, and the fill
keeps hits that rank alike in their order. The idempotence properties found the escaped
parenthesis ``balance_query`` dropped and the run of colons the stray-mark rewrites left.
"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter

from hypothesis import example, given, settings
from hypothesis import strategies as st

from data_aggregator_mcp._ontology import FacetGroup
from data_aggregator_mcp._relevance import (
    _STOP_WORDS,
    MatchTiers,
    _normalize,
    _plain,
    any_word,
    balance_query,
    drop_stray_marks,
    escape_stray_colons,
    holding_words,
    query_phrase,
    query_terms,
    title_clause,
    with_plurals,
)
from data_aggregator_mcp.models import DataResource

_FUZZ = settings(derandomize=True, database=None, deadline=None, max_examples=300)

# Words drawn from accented letters too: each has an NFD spelling that differs from NFC.
_LETTERS = "abcdeéíñöüAÉÖÜßİ"
_words = st.text(alphabet=_LETTERS, min_size=1, max_size=8)
_queries = st.lists(_words, max_size=5).map(" ".join)
# The marks a query language reads as syntax, beside letters, spaces and backslashes.
_syntax = st.text(alphabet='ab ()"\\:;', max_size=24)


def _rec(title: str = "", **kw) -> DataResource:
    return DataResource(id="x:1", source="x", kind="dataset", title=title, **kw)


def _nfd(text: str) -> str:
    return unicodedata.normalize("NFD", text)


def _is_subsequence(short: str, long: str) -> bool:
    it = iter(long)
    return all(c in it for c in short)


def _balanced(query: str) -> bool:
    """Even unescaped quotes, and parentheses outside them that close what they open."""
    depth, in_quote, backslashes = 0, False, 0
    for c in query:
        escaped, backslashes = backslashes % 2 == 1, backslashes + 1 if c == "\\" else 0
        if escaped:
            continue
        if c == '"':
            in_quote = not in_quote
        elif not in_quote and c == "(":
            depth += 1
        elif not in_quote and c == ")":
            depth -= 1
            if depth < 0:
                return False
    return depth == 0 and not in_quote


# --- words -------------------------------------------------------------------------


@_FUZZ
@given(st.text())
@example("Müller İstanbul")
def test_normalize_is_padded_single_spaced_and_a_fixed_point(text: str) -> None:
    n = _normalize(text)
    assert n.startswith(" ") and n.endswith(" ")
    assert "  " not in n or n == "  "
    assert _normalize(n) == n
    assert _normalize(_nfd(text)) == _normalize(unicodedata.normalize("NFC", text)) == n


@_FUZZ
@given(st.text())
def test_query_terms_are_normalized_unique_and_not_stop_words(query: str) -> None:
    terms = query_terms(query)
    assert len(terms) == len(set(terms))
    for t in terms:
        assert t and t == _normalize(t).strip()
        assert t not in _STOP_WORDS
    assert query_terms(_nfd(query)) == terms
    # The phrase holds every word a term holds, stop words and operators aside.
    assert set(" ".join(terms).split()) <= set(query_phrase(query).split())


@_FUZZ
@given(_queries, st.booleans())
@example("Müller", True)
def test_a_hit_titled_with_the_query_names_all_of_it(query: str, decompose: bool) -> None:
    """In either Unicode form of the title: the precomposed query names the decomposed
    title, the form a macOS file name or some exports give it."""
    tiers = MatchTiers(query, [])
    hit = _rec(_nfd(query) if decompose else query)
    assert tiers.unshown(hit) == []
    assert tiers.names_every_term(hit) == bool(tiers.terms)
    assert tiers.score(hit)[1:] == (bool(tiers.phrase), bool(tiers.phrase), len(tiers.terms))


@_FUZZ
@given(
    _queries,
    st.lists(st.lists(_words, min_size=1, max_size=3), max_size=3),
    st.text(alphabet=_LETTERS + " ", max_size=30),
    st.text(alphabet=_LETTERS + " ", max_size=30),
)
def test_a_score_stays_inside_its_bounds(
    query: str, facets: list[list[str]], title: str, description: str
) -> None:
    groups = [FacetGroup(input=f[0], terms=tuple(f)) for f in facets]
    tiers = MatchTiers(query, groups)
    hit = _rec(title, description=description)
    named, in_title, anywhere, terms = tiers.score(hit)
    assert 0 <= named <= len(groups)
    assert in_title <= anywhere <= 1  # the title is read as part of the whole text
    unshown = tiers.unshown(hit)
    assert terms == len(tiers.terms) - len(unshown)
    assert unshown == [t for t in tiers.terms if t in unshown]  # in query order
    assert tiers.names_every_term(hit) == (bool(tiers.terms) and not unshown)


# --- query rewrites ----------------------------------------------------------------


@_FUZZ
@given(_syntax)
@example('\\)""')
@example("foo \\)")
@example('a \\\\" b')
def test_balance_query_repairs_to_a_balanced_fixed_point(query: str) -> None:
    repaired, dropped = balance_query(query)
    assert _balanced(repaired)
    assert balance_query(repaired) == (repaired, [])
    assert set(dropped) <= {'"', "(", ")"}
    if not dropped:
        assert repaired == query
    else:
        assert _is_subsequence(repaired.replace(" ", ""), query.replace(" ", ""))
        assert sum(query.count(m) - repaired.count(m) for m in '"()') == len(dropped)
    if _balanced(query):
        assert repaired == query


# An unescaped colon closing a word, where only escaped colons stand between it and a space:
# "BEEHIVE:\: a" still names a field BEEHIVE.
_UNESCAPED_STRAY = re.compile(r"(?<=[^\s\\]):(?=(?:\\:)*(?:\s|$))")


@_FUZZ
@given(_syntax)
@example("BEEHIVE:: a")
@example("a\\:: b")
def test_escape_stray_colons_leaves_no_stray_colon_and_only_adds_backslashes(
    query: str,
) -> None:
    escaped = escape_stray_colons(query)
    assert not _UNESCAPED_STRAY.search(escaped)
    assert escape_stray_colons(escaped) == escaped
    assert escaped.replace("\\:", ":") == query.replace("\\:", ":")
    assert escaped.replace("\\", "").replace(":", "") == query.replace("\\", "").replace(":", "")


@_FUZZ
@given(st.text(alphabet='ab ()"\\:;]^-', max_size=24), st.sampled_from([":", ":;", "]^-"]))
@example("BEEHIVE::: a", ":")
@example("a:; b", ":;")
def test_drop_stray_marks_leaves_none_and_only_drops_marks(query: str, marks: str) -> None:
    kept = drop_stray_marks(query, marks)
    stray = re.compile(rf"(?<=[^\s\\])[{re.escape(marks)}](?=\s|$)")
    assert not stray.search(kept)
    assert drop_stray_marks(kept, marks) == kept
    assert _is_subsequence(kept, query)
    assert set(Counter(query) - Counter(kept)) <= set(marks)


_plain_queries = st.lists(st.text(alphabet="abcdefsAZ", min_size=1, max_size=6), max_size=5).map(
    " ".join
)


@_FUZZ
@given(
    st.lists(
        st.sampled_from(
            ["wolf", "bees", "OR", "of", "ab", "(", ")", "x1", "fox", "\\", "wolf\\", "\\\\"]
        )
    )
)
@example(["wolf\\", "fox"])  # a backslash before a space does not join two words
def test_with_plurals_keeps_every_term_and_the_balance_of_a_query(tokens: list[str]) -> None:
    query = " ".join(tokens)
    sent = with_plurals(query)
    assert set(query_terms(query)) <= set(query_terms(sent))
    assert _balanced(sent) == _balanced(query)
    words = re.findall(r"[^\s()]+", query)
    expanded = [w for w in words if w.isalpha() and len(w) >= 3]
    expanded = [w for w in expanded if w != "OR" and not w.endswith("s")]
    ors = re.compile(r"\bOR\b")
    assert len(ors.findall(sent)) - len(ors.findall(query)) == len(expanded)
    if not expanded:
        assert sent == query


@_FUZZ
@given(_plain_queries, st.sampled_from(["title", "titles.title"]))
@example("snow leopard", "title")
@example("AND wolf", "title")
def test_title_clause_and_any_word_are_none_unless_the_query_is_plain_words(
    query: str, field: str
) -> None:
    words = query.split()
    clause = title_clause(query, field)
    ored = any_word(query)
    if not _plain(words):
        assert clause is None and ored is None
        return
    phrase = " ".join(words)
    assert clause in (f'{field}:"{phrase}"', f'{field}:("{phrase}" OR "{phrase}s")')
    kept = [w for w in words if w.casefold() not in _STOP_WORDS]
    assert ored == (" OR ".join(kept) if len(kept) > 1 else None)


# --- the any-word fill -------------------------------------------------------------

_held = st.lists(st.frozensets(st.sampled_from("abcde"), max_size=5), max_size=25)


@_FUZZ
@given(_held, st.lists(st.sampled_from("abcde"), min_size=1, max_size=5, unique=True))
def test_holding_words_every_word_mode_filters_in_order(
    held: list[frozenset[str]], terms: list[str]
) -> None:
    items = list(enumerate(held))
    got = holding_words(items, lambda it, t: t in it[1], terms)
    assert got == [it for it in items if set(terms) <= it[1]]


# Words held by 1 and 10 hits against 2 and 5: as rare, and a float sum of logs said not.
_AS_RARE = [
    frozenset("cd"),
    frozenset("ab"),
    frozenset("a"),
    *[frozenset("b")] * 4,
    *[frozenset("d")] * 9,
]


@_FUZZ
@given(_held, st.lists(st.sampled_from("abcde"), min_size=1, max_size=5, unique=True))
@example(_AS_RARE, list("cdabe"))
def test_holding_words_some_word_mode_ranks_more_then_rarer_and_keeps_ties(
    held: list[frozenset[str]], terms: list[str]
) -> None:
    items = list(enumerate(held))
    got = holding_words(items, lambda it, t: t in it[1], terms, some_words=True)
    some = [it for it in items if 0 < len(it[1] & set(terms)) < len(terms)]
    assert sorted(got) == some  # a permutation of the hits holding only some words
    df = {t: sum(t in it[1] for it in some) for t in terms}

    def key(it: tuple[int, frozenset[str]]) -> tuple[int, int]:
        product = 1
        for t in it[1] & set(terms):
            product *= df[t]
        return len(it[1] & set(terms)), -product

    for before, after in zip(got, got[1:], strict=False):
        assert key(before) >= key(after)
        if key(before) == key(after):
            assert before[0] < after[0]  # equally ranked hits keep their input order
