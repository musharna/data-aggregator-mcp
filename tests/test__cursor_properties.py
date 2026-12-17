"""Invariants of the cursor codec, and the boundary it guards (Hypothesis).

``decode`` is the only check between a client-sent token and the router: the router
reads the decoded state without looking again. So the properties here are, for every
state a search can mint, that it round-trips unchanged; and for every state ``decode``
admits, that the router continuing it answers or refuses with the package's own error,
never a bare ``TypeError`` from inside the fan-out.

Deterministic (``derandomize=True``, no example database) and bounded. No network: the
two sources a generated cursor may select are fakes, and anything else is refused.
"""

from __future__ import annotations

import asyncio
import base64
import json
import re
import string
from typing import Any
from unittest import mock

import httpx
import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from data_aggregator_mcp import _cursor, router
from data_aggregator_mcp._ontology import ONTOLOGY_FIELDS
from data_aggregator_mcp.errors import ValidationError
from data_aggregator_mcp.models import SearchResult
from tests.test_router_observed import _Upstream

_SETTINGS = settings(
    max_examples=150,
    derandomize=True,
    database=None,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)
_PREFIX = "[ValidationError] invalid or corrupt cursor: "
_SOURCES = ["zenodo", "datacite"]
_text = st.text(max_size=12)
_count = st.integers(0, 10_000)
_year = st.none() | st.integers(1800, 2100)


def _raw(state: object) -> str:
    """A token built without the code under test: base64 of the compact, sorted JSON."""
    text = json.dumps(state, separators=(",", ":"), sort_keys=True)
    return base64.urlsafe_b64encode(text.encode()).decode()


# --- the states a search mints -------------------------------------------------------


@st.composite
def _minted(draw: st.DrawFn) -> dict[str, Any]:
    """A state of the shape ``router.search_page`` encodes: single-query (every setting)
    or multi-query (``variants`` and ``raw_variants`` of one length), with or without
    facet groups, and the legacy shapes the router still continues (keys absent)."""
    keys = st.sampled_from(["zenodo", "datacite", "omics/geo", "0:zenodo", "1:datacite"])
    state: dict[str, Any] = {
        "q": draw(_text),
        "size": draw(st.integers(1, 50)),
        "offsets": draw(st.dictionaries(keys, _count, max_size=4)),
    }
    optional: dict[str, st.SearchStrategy[Any]] = {
        "ahead": st.dictionaries(keys, st.lists(_count, max_size=4), max_size=3),
        "sources": st.none() | st.lists(st.sampled_from(_SOURCES), min_size=1, max_size=2),
        "filters": st.none()
        | st.fixed_dictionaries(
            {},
            optional={
                "published_after": _year,
                "published_before": _year,
                "kind": st.none() | st.sampled_from(sorted(router._VALID_KINDS)),
            },
        ),
        "fg": st.lists(
            st.tuples(_text, st.lists(_text, min_size=1, max_size=3)).map(lambda g: [g[0], g[1]]),
            max_size=len(ONTOLOGY_FIELDS),
        ),
        "collapse_mirrors": st.booleans(),
        "pd": st.booleans(),
        "pl": st.booleans(),
        "ps": st.booleans(),
    }
    if draw(st.booleans()):  # multi-query
        variants = draw(st.lists(_text, min_size=1, max_size=router.MAX_QUERY_VARIANTS))
        state["variants"] = variants
        if draw(st.booleans()):
            state["raw_variants"] = draw(
                st.lists(_text, min_size=len(variants), max_size=len(variants))
            )
    else:
        optional |= {
            "eq": _text,
            "rank": st.sampled_from(["relevance", "semantic"]),
            "organism": st.none() | _text,
            "tt": st.booleans(),
            "dt": st.booleans(),
            "aw": st.booleans(),
        }
    for key, strategy in optional.items():
        if draw(st.booleans()):
            state[key] = draw(strategy)
    return state


@_SETTINGS
@given(_minted())
def test_every_minted_state_round_trips_through_a_url_safe_token(state: dict[str, Any]) -> None:
    token = _cursor.encode(state)
    assert re.fullmatch(r"[A-Za-z0-9_-]*=*", token)  # URL-safe, so a client can echo it
    assert token == _raw(state)  # compact, key-sorted JSON: one token per state
    assert _cursor.decode(token) == state


@_SETTINGS
@given(_minted(), st.randoms(use_true_random=False))
def test_the_token_does_not_depend_on_key_order(state: dict[str, Any], rnd: Any) -> None:
    items = list(state.items())
    rnd.shuffle(items)
    assert _cursor.encode(dict(items)) == _cursor.encode(state)


# --- every token is decoded or refused with the package's own error --------------------


@_SETTINGS
@given(st.binary(max_size=200))
def test_any_bytes_behind_the_base64_are_decoded_or_refused(payload: bytes) -> None:
    token = base64.urlsafe_b64encode(payload).decode()
    try:
        state = _cursor.decode(token)
    except ValidationError as err:
        assert str(err).startswith(_PREFIX)
    else:
        assert isinstance(state, dict) and {"q", "size", "offsets"} <= set(state)
    assert _cursor.decode(_raw({"q": "x", "size": 1, "offsets": {}}))["q"] == "x"  # control


@_SETTINGS
@given(st.text(alphabet=string.ascii_letters + string.digits + "-_=", max_size=80))
def test_any_token_in_the_cursor_alphabet_is_decoded_or_refused(token: str) -> None:
    try:
        _cursor.decode(token)
    except ValidationError as err:
        assert str(err).startswith(_PREFIX)


# --- what decode admits, the router continues without a bare error --------------------

# Every JSON type, plus the values each check sits on the edge of.
_WRONG = st.sampled_from([None, True, 0, -1, 1.5, "x", "", [], ["x"], [1], {}, {"k": 1}])


@st.composite
def _forged(draw: st.DrawFn) -> dict[str, Any]:
    """A minted state with one top-level field set to a value of the wrong type, or a
    field a search writes only in the other cursor shape added."""
    state = draw(_minted())
    key = draw(
        st.sampled_from(
            [
                "q",
                "size",
                "offsets",
                "ahead",
                "eq",
                "sources",
                "filters",
                "variants",
                "raw_variants",
                "fg",
                "rank",
                "collapse_mirrors",
            ]
        )
    )
    state[key] = draw(_WRONG)
    return state


def _continue(state: dict[str, Any]) -> tuple[SearchResult | None, list[_Upstream]]:
    """Continue ``state`` through the router against two fake sources. Any request to
    a real host answers 599, so nothing leaves the process."""
    ups = {name: _Upstream(name, total=5) for name in _SOURCES}

    async def run() -> SearchResult:
        transport = httpx.MockTransport(lambda _r: httpx.Response(599))
        async with httpx.AsyncClient(transport=transport) as client:
            return await router.search_page(client, cursor=_cursor.encode(state))

    with (
        mock.patch.object(router._ADAPTERS["zenodo"], "search", ups["zenodo"].search),
        mock.patch.object(router._ADAPTERS["datacite"], "search", ups["datacite"].search),
    ):
        return asyncio.run(run()), list(ups.values())


@settings(_SETTINGS, max_examples=500)  # at 150 the null-variants forgery is not drawn
@given(_forged())
@example({"q": "rna", "size": 3, "offsets": {}, "sources": _SOURCES, "variants": None})
def test_what_decode_admits_the_router_continues_or_refuses(state: dict[str, Any]) -> None:
    """``decode`` admits a state only if the router can read it: a field it lets through
    must not escape the router as a ``TypeError`` or ``AttributeError``. An unknown
    source name is refused with the same ``ValueError`` a fresh search gives it. A null
    ``sources`` (every source) is narrowed to the two fakes, so nothing is fanned out
    to a source this test does not serve."""
    if state.get("sources") is None:
        state = {**state, "sources": _SOURCES}
    try:
        _cursor.decode(_cursor.encode(state))
    except ValidationError:
        return  # refused at the boundary, before any request
    try:
        page, _ = _continue(state)
    except ValidationError:
        pass  # refused by the router, as a fresh search with the same setting would be
    except ValueError as exc:
        assert str(exc).startswith("unknown source "), exc
    else:
        assert isinstance(page, SearchResult)


@pytest.mark.parametrize("variants", [None, [], {}, "rna", [1]])
def test_a_cursor_whose_variants_are_not_a_list_is_refused_before_any_request(variants):
    """The router takes the multi-query path whenever a cursor HAS a ``variants`` key.
    ``decode`` checked the field only when it was not null, so ``"variants": null`` in a
    cursor without ``raw_variants`` (the legacy multi-query shape) passed, and the router
    died on ``len(None)`` with a bare TypeError."""
    legacy = {"q": "rna", "size": 3, "offsets": {}, "sources": _SOURCES, "variants": ["rna"]}
    assert _cursor.decode(_raw(legacy)) == legacy  # the legacy multi-query shape decodes
    page, ups = _continue(legacy)
    assert page is not None and len(page.results) == 3  # and continues
    assert [len(up.calls) for up in ups] == [1, 1]

    forged = {**legacy, "variants": variants}
    with pytest.raises(
        ValidationError,
        match="^" + re.escape(_PREFIX + "'variants' must be a list of 1 to 4 strings") + "$",
    ):
        _continue(forged)
