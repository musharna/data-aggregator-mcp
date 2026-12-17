"""Property-based tests of ``anatomy``'s invariants (Hypothesis).

``_pick_uberon`` is driven with generated OLS docs, well-formed and not, and held to
the module docstring: only a live ``UBERON:`` term whose label or a synonym IS the name
(case-insensitive) is ever expanded into; no match is None, never a wrong term; a label
match wins; ``alternatives`` are the other matching terms, each once. ``resolve_uberon``
is driven through ``httpx.MockTransport``: it asks for the stripped name, answers what
the matcher answers, and serves a case or whitespace variant from its cache.

Deterministic (``derandomize=True``, no example database) and offline.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from data_aggregator_mcp import _ols, _ratelimit, anatomy

_SETTINGS = settings(
    max_examples=300,
    derandomize=True,
    database=None,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)

# Few ids and a small vocabulary with case and whitespace variants, so generated docs
# collide: two copies of one id, a label match beside a synonym match, a blank synonym.
_IDS = ["UBERON:0000948", "UBERON:0002107", "UBERON:0015230", "PR:000050567"]
_WORDS = ["liver", "Liver", "LIVER", "heart", "HEART", "dorsal vessel heart", " liver ", "", " "]
_KEYS = ["liver", "heart"]

_word = st.one_of(st.sampled_from(_WORDS), st.sampled_from(_WORDS), st.text(max_size=4))
_words = st.lists(_word, min_size=1, max_size=4)
_junk = st.none() | st.integers() | st.booleans() | st.lists(st.integers(), max_size=2)


@st.composite
def _docs(draw: st.DrawFn, *, well_formed: bool) -> dict[str, Any]:
    """One OLS search doc. Well-formed means it passes ``_ols._is_doc`` (what
    ``exact_search`` lets through); otherwise any field may be any type or absent."""
    obo_id = draw(st.sampled_from(_IDS) if well_formed else st.sampled_from(_IDS) | _junk)
    label = draw(_word if well_formed else _word | _junk)
    synonym = draw(
        st.one_of(st.none(), _word, _words, _words)
        if well_formed
        else st.none() | _word | st.lists(_word | _junk, max_size=4) | _junk
    )
    doc: dict[str, Any] = {"obo_id": obo_id, "label": label}
    if synonym is not None:
        doc["synonym"] = synonym
    defining = draw(st.none() | st.booleans() if well_formed else st.none() | st.booleans() | _junk)
    if defining is not None:
        doc["is_defining_ontology"] = defining
    obsolete = draw(st.sampled_from([None, None, False, True]))
    if obsolete is not None:
        doc["is_obsolete"] = obsolete
    return doc


def _matches(doc: Any, key: str) -> bool:
    """The module docstring's definition of a match, written out independently."""
    if not isinstance(doc, dict) or doc.get("is_obsolete"):
        return False
    obo_id, label, syn = doc.get("obo_id"), doc.get("label"), doc.get("synonym")
    if not (isinstance(obo_id, str) and obo_id.startswith("UBERON:") and isinstance(label, str)):
        return False
    syns = [syn] if isinstance(syn, str) else syn if isinstance(syn, list) else []
    names = {label.lower()} | {s.lower() for s in syns if isinstance(s, str) and s.strip()}
    return key in names


# mostly docs ``exact_search`` lets through, with malformed docs and junk among them
_any_docs = st.lists(
    st.one_of(_docs(well_formed=True), _docs(well_formed=True), _docs(well_formed=False), _junk),
    max_size=6,
)


_SYNONYM_TIE = [  # no label match: the term the ontology defines wins over OLS's first
    {"obo_id": "UBERON:0015230", "label": "dorsal vessel heart", "synonym": ["heart"]},
    {"obo_id": "UBERON:0000948", "label": "cardiac organ", "synonym": "heart"},
    {"obo_id": "UBERON:0007100", "label": "x", "synonym": ["heart"], "is_defining_ontology": True},
]


@_SETTINGS
@given(docs=_any_docs, key=st.sampled_from(_KEYS))
@example(docs=_SYNONYM_TIE, key="heart")
def test_a_pick_is_a_live_uberon_term_the_name_names_and_none_only_without_one(
    docs: list[Any], key: str
) -> None:
    info = anatomy._pick_uberon(docs, key)
    matching = [d for d in docs if _matches(d, key)]
    if not matching:
        assert info is None
        return
    assert info is not None
    assert info.uberon_id.startswith("UBERON:")
    assert key == info.canonical.lower() or key in {s.lower() for s in info.synonyms}
    # the pick is one of the matching docs, with that doc's own label
    assert (info.uberon_id, info.canonical) in {(d["obo_id"], d["label"]) for d in matching}
    # a term whose label is the name wins over a synonym match
    if any(d["label"].lower() == key for d in matching):
        assert info.canonical.lower() == key

    # the stated rule in full: label match, then the defining ontology, then OLS's order
    def rank(d: dict[str, Any]) -> tuple[bool, bool]:
        return d["label"].lower() == key, d.get("is_defining_ontology") is True

    best = max(map(rank, matching))
    first_best = next(d for d in matching if rank(d) == best)
    assert (info.uberon_id, info.canonical) == (first_best["obo_id"], first_best["label"])


_HEART_TWICE = [
    {"obo_id": "UBERON:0000948", "label": "heart", "is_defining_ontology": False},
    {"obo_id": "UBERON:0015230", "label": "dorsal vessel heart", "synonym": ["heart"]},
    {"obo_id": "UBERON:0000948", "label": "heart", "is_defining_ontology": True},
    {"obo_id": "UBERON:0015230", "label": "dorsal vessel heart", "synonym": "heart"},
]


@_SETTINGS
@given(docs=_any_docs, key=st.sampled_from(_KEYS))
@example(docs=_HEART_TWICE, key="heart")
def test_alternatives_are_the_other_matching_ids_each_once_in_ols_order(
    docs: list[Any], key: str
) -> None:
    info = anatomy._pick_uberon(docs, key)
    if info is None:
        return
    ids = [a.id for a in info.alternatives]
    assert len(ids) == len(set(ids))
    assert info.uberon_id not in ids
    other_ids = list(dict.fromkeys(d["obo_id"] for d in docs if _matches(d, key)))
    other_ids.remove(info.uberon_id)
    assert ids == other_ids
    # each alternative carries the label of that id's first matching doc
    first_label: dict[str, str] = {}
    for d in docs:
        if _matches(d, key):
            first_label.setdefault(d["obo_id"], d["label"])
    assert all(a.label == first_label[a.id] for a in info.alternatives)


@_SETTINGS
@given(docs=_any_docs, key=st.sampled_from(_KEYS))
@example(
    docs=[{"obo_id": "UBERON:0002107", "label": "liver", "synonym": [" ", "iecur", ""]}],
    key="liver",
)
@example(docs=[{"obo_id": "UBERON:0002107", "label": "liver", "synonym": "iecur"}], key="iecur")
def test_synonyms_are_the_docs_own_nonblank_strings_in_order_never_its_characters(
    docs: list[Any], key: str
) -> None:
    info = anatomy._pick_uberon(docs, key)
    if info is None:
        return
    source = next(
        d
        for d in docs
        if _matches(d, key) and (d["obo_id"], d["label"]) == (info.uberon_id, info.canonical)
    )
    raw = source.get("synonym")
    raw = [raw] if isinstance(raw, str) else raw if isinstance(raw, list) else []
    assert list(info.synonyms) == [s for s in raw if isinstance(s, str) and s.strip()]


@_SETTINGS
@given(docs=st.lists(_docs(well_formed=True), max_size=6), key=st.sampled_from(_KEYS))
def test_reordering_ols_answer_changes_neither_which_terms_match_nor_a_unique_label_pick(
    docs: list[dict[str, Any]], key: str
) -> None:
    forward = anatomy._pick_uberon(docs, key)
    backward = anatomy._pick_uberon(list(reversed(docs)), key)
    assert (forward is None) == (backward is None)
    if forward is None or backward is None:
        return
    terms = {forward.uberon_id, *(a.id for a in forward.alternatives)}
    assert terms == {backward.uberon_id, *(a.id for a in backward.alternatives)}
    label_ids = {d["obo_id"] for d in docs if _matches(d, key) and d["label"].lower() == key}
    if len(label_ids) == 1:
        assert forward.uberon_id == backward.uberon_id == next(iter(label_ids))


# --- resolve_uberon through a mock transport ------------------------------------------

_name = st.sampled_from(_KEYS).flatmap(
    lambda k: st.tuples(
        st.sampled_from(["", " ", "\t", "  "]),
        st.sampled_from([k, k.upper(), k.title()]),
        st.sampled_from(["", " ", "\n"]),
    ).map("".join)
)


def _resolve_all(names: list[str], docs: list[dict[str, Any]]) -> tuple[list[Any], list[str]]:
    """Resolve each of ``names`` in turn on one client whose OLS answers ``docs``;
    return the results and the ``q`` of each request sent."""
    sent: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        assert request.url.copy_with(query=None) == httpx.URL(_ols.SEARCH)
        assert request.url.params["ontology"] == "uberon"
        sent.append(request.url.params["q"])
        return httpx.Response(200, content=json.dumps({"response": {"docs": docs}}))

    async def run() -> list[Any]:
        anatomy._CACHE.clear()
        _ratelimit.reset()  # a fresh bucket's burst covers both requests: no pacing sleep
        try:
            # trust_env=False: the mock answers everything; no proxy from the environment
            mock = httpx.MockTransport(answer)
            async with httpx.AsyncClient(transport=mock, trust_env=False) as client:
                return [await anatomy.resolve_uberon(client, n) for n in names]
        finally:
            anatomy._CACHE.clear()

    return asyncio.run(run()), sent


@_SETTINGS
@given(
    first=_name,
    second=_name,
    docs=st.lists(_docs(well_formed=True), max_size=5),
)
def test_resolve_asks_once_for_the_stripped_name_and_answers_what_the_matcher_does(
    first: str, second: str, docs: list[dict[str, Any]]
) -> None:
    (one, two), sent = _resolve_all([first, second], docs)
    key = first.strip().lower()
    assert one == anatomy._pick_uberon(docs, key)
    assert sent[0] == first.strip()
    if second.strip().lower() == key:
        # a case or whitespace variant is the same cache entry: no second request
        assert sent == [first.strip()]
        assert two is one
    else:
        # positive control: a different name is asked for, not served from the cache
        assert sent == [first.strip(), second.strip()]
        assert two == anatomy._pick_uberon(docs, second.strip().lower())


@_SETTINGS
@given(blank=st.text(alphabet=" \t\n\r\x0b\x0c\N{NO-BREAK SPACE}\N{EM SPACE}\u3000", max_size=6))
def test_a_blank_name_is_none_without_a_request(blank: str) -> None:
    liver = {"obo_id": "UBERON:0002107", "label": "liver"}
    (none, found), sent = _resolve_all([blank, "liver"], [liver])
    assert none is None
    # positive control: the same client resolves a real name with one request
    assert found is not None and found.uberon_id == "UBERON:0002107"
    assert sent == ["liver"]
