"""Properties of ``_ols``, the EBI OLS4 exact-name search the ontology lookups share
(Hypothesis).

- ``choose`` picks the label match, then the defining ontology, then OLS's order, and
  is the first of the best class, for any list of matches.
- ``_check_search`` accepts a body only when every doc carries the types the lookups
  read, refuses everything else with ``UpstreamEnvelopeError`` and nothing else, and
  accepts every well-formed answer.
- ``exact_search`` sends the stripped name and the fixed exact-match parameters for any
  name, and returns OLS's docs as sent, in order.

Deterministic (``derandomize=True``, no example database) and bounded, like
``test_fuzz_properties``. No network: requests go to ``httpx.MockTransport``.
"""

from __future__ import annotations

import asyncio
from typing import Any
from unittest import mock

import httpx
import pytest
from hypothesis import HealthCheck, assume, example, given, settings
from hypothesis import strategies as st

from data_aggregator_mcp import _http, _ols, _ratelimit
from data_aggregator_mcp.errors import UpstreamUnavailableError

_FAST = settings(
    max_examples=200,
    derandomize=True,
    database=None,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)

_FIELDS = _ols._QUERY["fieldList"].split(",")

_scalars = st.none() | st.booleans() | st.integers() | st.floats(allow_nan=False) | st.text()
_json = st.recursive(
    _scalars,
    lambda inner: st.lists(inner, max_size=3) | st.dictionaries(st.text(), inner, max_size=3),
    max_leaves=8,
)

# A doc as OLS sends it: the two required strings, the optional fields present or not.
_well_formed_doc = st.fixed_dictionaries(
    {"obo_id": st.text(), "label": st.text()},
    optional={
        "synonym": st.none() | st.text() | st.lists(st.text(), max_size=4),
        "is_defining_ontology": st.none() | st.booleans(),
        "is_obsolete": st.none() | st.booleans(),
        "iri": st.text(),  # a field the search did not ask for is not read
    },
)

# A doc whose asked-for fields hold any JSON value, each present or absent.
_any_doc = st.fixed_dictionaries(
    {},
    optional={field: _json for field in _FIELDS},
)


def _reads_cleanly(doc: Any) -> bool:
    """What the lookups (``anatomy``, ``chemistry``, ``assay``) can read without a
    wrong-typed value changing their answer, stated independently of ``_is_doc``."""
    if not isinstance(doc, dict):
        return False
    synonym = doc.get("synonym")
    return (
        type(doc.get("obo_id")) is str
        and type(doc.get("label")) is str
        and (
            synonym is None
            or type(synonym) is str
            or (type(synonym) is list and all(type(s) is str for s in synonym))
        )
        and type(doc.get("is_defining_ontology")) in (type(None), bool)
        and type(doc.get("is_obsolete")) in (type(None), bool)
    )


# --- choose -----------------------------------------------------------------------

_matches = st.lists(st.tuples(st.booleans(), st.booleans()), min_size=1, max_size=12)


@_FAST
@given(_matches)
def test_choose_picks_the_label_match_then_the_defining_one_then_the_first(matches):
    i = _ols.choose(matches)
    assert 0 <= i < len(matches)
    is_label, is_defining = matches[i]
    if any(label for label, _ in matches):
        assert is_label
    same_class = [m for m in matches if m[0] == is_label]
    if any(defining for _, defining in same_class):
        assert is_defining
    # The first of its class: OLS's order breaks every tie.
    assert matches.index(matches[i]) == i


@_FAST
@given(_matches, st.integers(min_value=0, max_value=12))
def test_choose_ignores_a_worse_match_added_anywhere(matches, at):
    # A match that is neither a label match nor defining never displaces the choice;
    # inserted before it, it moves the choice by one.
    chosen = matches[_ols.choose(matches)]
    at = min(at, len(matches))
    widened = [*matches[:at], (False, False), *matches[at:]]
    if chosen != (False, False):
        assert widened[_ols.choose(widened)] == chosen
        assert _ols.choose(widened) == _ols.choose(matches) + (at <= _ols.choose(matches))


def test_choose_is_given_at_least_one_match():
    # The lookups call it only with candidates; an empty list is a caller bug, not a pick.
    assert _ols.choose([(False, False)]) == 0  # positive control
    with pytest.raises(ValueError, match="empty"):
        _ols.choose([])


# --- _check_search ------------------------------------------------------------------


def _body(docs: Any) -> dict[str, Any]:
    return {"response": {"docs": docs, "numFound": len(docs) if isinstance(docs, list) else 0}}


@_FAST
@given(st.lists(_well_formed_doc | _any_doc | _json, max_size=4))
@example([{"obo_id": "UBERON:1", "label": "liver", "is_obsolete": "false"}])
@example([{"obo_id": "UBERON:1", "label": "liver", "is_obsolete": False}])
@example([{"obo_id": "UBERON:1", "label": "liver", "is_defining_ontology": 1}])
@example([{"obo_id": "UBERON:1", "label": "liver", "synonym": ["x", None]}])
def test_the_check_accepts_exactly_the_docs_the_lookups_can_read(docs):
    try:
        _ols._check_search(_body(docs))
    except _http.UpstreamEnvelopeError as e:
        assert str(e).startswith("no OLS search docs in ")
        assert not all(_reads_cleanly(d) for d in docs)
    else:
        assert all(_reads_cleanly(d) for d in docs)


@_FAST
@given(st.dictionaries(st.text(), _json, max_size=3) | st.just({"response": None}))
def test_a_body_without_a_docs_list_is_refused(body):
    response = body.get("response")
    # A docs list, possibly empty, is the previous property's.
    assume(not (isinstance(response, dict) and isinstance(response.get("docs"), list)))
    with pytest.raises(_http.UpstreamEnvelopeError, match=r"^no OLS search docs in "):
        _ols._check_search(body)
    _ols._check_search(_body([]))  # positive control: an empty docs list is "no match"


@_FAST
@given(
    st.lists(_well_formed_doc, max_size=6),
    st.integers(min_value=0, max_value=6),
    st.sampled_from(_FIELDS),
)
def test_one_wrong_typed_doc_refuses_the_whole_answer(docs, at, field):
    # Every doc of an exact search is a candidate answer, and ``choose`` ranks them
    # against each other, so a doc that cannot be read is not dropped: the answer is.
    _ols._check_search(_body(docs))  # positive control: well-formed answers pass
    bad = {"obo_id": "X:1", "label": "x", field: {}}
    at = min(at, len(docs))
    with pytest.raises(_http.UpstreamEnvelopeError):
        _ols._check_search(_body([*docs[:at], bad, *docs[at:]]))


# --- exact_search --------------------------------------------------------------------


async def _no_sleep(*_a: object, **_k: object) -> None:
    return None


def _search(name: str, ontology: str, body: Any) -> tuple[Any, list[httpx.Request]]:
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json=body)

    async def go() -> Any:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            return await _ols.exact_search(c, name, ontology=ontology, service="EBI OLS (test)")

    _ratelimit.reset()  # each asyncio.run is a fresh loop; the limiter's buckets are per loop
    try:
        with mock.patch.object(_http.asyncio, "sleep", _no_sleep):
            return asyncio.run(go()), sent
    finally:
        _ratelimit.reset()


@_FAST
@given(
    st.text(min_size=1, max_size=40).filter(lambda s: s.strip()),
    st.sampled_from(["uberon", "chebi", "edam"]),
    st.lists(_well_formed_doc, max_size=4),
)
@example(" liver ", "uberon", [])
@example(" Zwischenhirn　", "uberon", [])
@example('a&b=c#d?"e"', "chebi", [])
def test_exact_search_sends_the_stripped_name_and_returns_the_docs_as_sent(name, ontology, docs):
    got, sent = _search(name, ontology, _body(docs))
    assert got == docs
    assert len(sent) == 1
    params = dict(sent[0].url.params.multi_items())
    assert params == {"q": name.strip(), "ontology": ontology, **_ols._QUERY}
    assert sent[0].url.copy_with(query=None) == httpx.URL(_ols.SEARCH)


@pytest.mark.parametrize("body", [{}, _body(None), _body([{"obo_id": 1, "label": "x"}])])
def test_exact_search_raises_a_refused_answer_after_two_tries(body):
    with pytest.raises(
        UpstreamUnavailableError,
        match=r"^\[UpstreamUnavailableError\] EBI OLS \(test\) returned an unparseable 200 "
        r"body after 2 tries: UpstreamEnvelopeError\(.no OLS search docs in ",
    ):
        _search("liver", "uberon", body)
    # Positive control: the same search with a readable answer returns its docs.
    assert _search("liver", "uberon", _body([]))[0] == []
