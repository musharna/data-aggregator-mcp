"""Property-based tests of ``embeddings``' invariants (Hypothesis).

- ``cosine_rank`` returns a permutation of the candidates' indices, orders them as their
  cosines computed in high precision do, breaks ties by original order, and is unchanged
  when any vector is scaled by a power of two (exact in floating point), at any scale a
  float can hold.
- Whatever body the endpoint answers, ``_checker`` refuses it with
  ``UpstreamEnvelopeError`` or its vectors rank without raising.
- ``rerank`` returns a permutation of its input with no reason, or its input unchanged
  with a reason; nothing an endpoint answers escapes it.

Deterministic (``derandomize=True``, no example database), as in
``test_fuzz_properties``, so a red run is reproducible and CI runs the same examples.
No network: the endpoint is an ``httpx.MockTransport``.
"""

from __future__ import annotations

import asyncio
import json
from decimal import Decimal, localcontext

import httpx
import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from data_aggregator_mcp import _http, _ratelimit, embeddings
from data_aggregator_mcp.models import DataResource

_SETTINGS = settings(
    max_examples=200,
    derandomize=True,
    database=None,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)
_UNAVAILABLE = "semantic re-rank unavailable: "

# Coordinates 0 or of magnitude 2**-20 to 2**20, so a power-of-two scale of up to
# 2**±1000 stays a normal float and is exact.
_moderate = st.one_of(
    st.just(0.0),
    st.floats(min_value=2**-20, max_value=2**20),
    st.floats(min_value=-(2**20), max_value=-(2**-20)),
)
_scale = st.integers(min_value=-1000, max_value=1000)


def _vectors(dim: int, elements=_moderate, min_size=0, max_size=8):
    return st.lists(
        st.lists(elements, min_size=dim, max_size=dim), min_size=min_size, max_size=max_size
    )


@st.composite
def _ranking(draw, elements=_moderate):
    dim = draw(st.integers(min_value=1, max_value=6))
    query = draw(st.lists(elements, min_size=dim, max_size=dim))
    return query, draw(_vectors(dim, elements))


# Any finite float, the limits included, and integers a float can hold.
_any_finite = st.one_of(
    st.floats(allow_nan=False, allow_infinity=False),
    st.integers(min_value=-(10**308), max_value=10**308),
    st.sampled_from([5e-324, -5e-324, 1.7976931348623157e308, -1.7976931348623157e308]),
)


@_SETTINGS
@given(_ranking(_any_finite))
@example(([1e200, 0.0], [[0.0, 1e200], [1e200, 0.0]]))
@example(([10**200, 0], [[0, 10**200], [10**200, 0]]))
def test_cosine_rank_is_a_permutation_for_any_finite_vectors(case):
    query, cands = case
    order = embeddings.cosine_rank(query, cands)
    assert sorted(order) == list(range(len(cands)))


@_SETTINGS
@given(_ranking(), _scale, st.lists(_scale, min_size=8, max_size=8))
@example(([1.0, 0.0], [[0.0, 1.0], [1.0, 0.0]]), 700, [0, 0, 0, 0, 0, 0, 0, 0])
@example(([1.0, 0.0], [[0.0, 1.0], [1.0, 0.0]]), -700, [0, 0, 0, 0, 0, 0, 0, 0])
@example(([1.0, 0.0], [[0.0, 1.0], [1.0, 0.0]]), 0, [0, -700, 0, 0, 0, 0, 0, 0])
def test_cosine_rank_is_unchanged_by_a_power_of_two_scale(case, k, js):
    """Positive control: the unscaled ranking is the reference. Squares summed from raw
    coordinates overflowed at 2**700 and underflowed at 2**-700."""
    query, cands = case
    before = embeddings.cosine_rank(query, cands)
    scaled_query = [x * 2.0**k for x in query]
    scaled_cands = [[x * 2.0**j for x in c] for c, j in zip(cands, js, strict=False)]
    assert embeddings.cosine_rank(scaled_query, scaled_cands) == before


def _exact_cosine(query, cand) -> Decimal | None:
    with localcontext() as ctx:
        ctx.prec = 80
        q = [Decimal(x) for x in query]
        c = [Decimal(x) for x in cand]
        qq = sum(x * x for x in q)
        cc = sum(y * y for y in c)
        if qq == 0 or cc == 0:
            return None
        return sum((x * y for x, y in zip(q, c, strict=True)), Decimal(0)) / (qq * cc).sqrt()


@_SETTINGS
@given(_ranking())
def test_cosine_rank_orders_as_the_exact_cosines_do(case):
    """Each pair of candidates whose exact cosines differ by more than rounding can
    reach is ordered by them; a zero vector scores -1, the lowest cosine."""
    query, cands = case
    order = embeddings.cosine_rank(query, cands)
    if _exact_cosine(query, query) is None:  # the zero query: original order
        assert order == list(range(len(cands)))
        return
    exact = [_exact_cosine(query, c) for c in cands]
    score = [Decimal(-1) if s is None else s for s in exact]
    position = {i: p for p, i in enumerate(order)}
    for i in range(len(cands)):
        for j in range(len(cands)):
            if score[i] - score[j] > Decimal("1e-9"):
                assert position[i] < position[j], (i, j, score[i], score[j])


@_SETTINGS
@given(_ranking(), st.data())
def test_cosine_rank_keeps_equal_candidates_in_their_original_order(case, data):
    """Copies of one candidate, each scaled by its own power of two, tie exactly and
    keep the order they came in."""
    query, cands = case
    if not cands:
        return
    base = data.draw(st.sampled_from(cands))
    copies = [[x * 2.0**j for x in base] for j in data.draw(st.lists(_scale, max_size=4))]
    mixed = cands + copies
    order = embeddings.cosine_rank(query, mixed)
    twins = [i for i in order if i == cands.index(base) or i >= len(cands)]
    assert twins == sorted(twins)


# Every JSON type, and numbers at and past the float limits.
_json_number = st.one_of(
    st.floats(),  # NaN and the infinities included; json.dumps writes them as Python reads
    st.integers(),
    st.integers(min_value=10**300, max_value=10**400),
    st.integers(min_value=-(10**400), max_value=-(10**300)),
    st.booleans(),
)
_json_scalar = st.one_of(st.none(), st.text(max_size=4), _json_number)
_json_any = st.recursive(
    _json_scalar,
    lambda inner: st.one_of(
        st.lists(inner, max_size=4), st.dictionaries(st.text(max_size=4), inner, max_size=3)
    ),
    max_leaves=12,
)
_coordinate = st.one_of(_json_number, st.none(), st.text(max_size=2))
_row = st.one_of(
    st.fixed_dictionaries(
        {"embedding": st.lists(_coordinate, max_size=4)},
        optional={"index": st.one_of(st.integers(min_value=-1, max_value=4), _json_scalar)},
    ),
    _json_any,
)
_body = st.one_of(
    st.fixed_dictionaries({"data": st.lists(_row, max_size=4)}),
    st.dictionaries(st.text(max_size=4), _json_any, max_size=3),
)


@_SETTINGS
@given(st.integers(min_value=1, max_value=4), _body)
@example(3, {"data": [{"embedding": [1, 0]}, {"embedding": [10**400, 0]}, {"embedding": [0, 1]}]})
@example(3, {"data": [{"embedding": [1, 0]}, {"embedding": [10**200, 0]}, {"embedding": [0, 1]}]})
def test_every_body_the_check_admits_ranks_without_raising(count, body):
    """An integer past the float range raised OverflowError from inside the check, and
    one whose square passed it from cosine_rank: neither is the refusal _http expects."""
    # Positive control: a well-formed body of this many rows passes and ranks.
    good = {"data": [{"embedding": [1.0, float(i)], "index": i} for i in range(count)]}
    embeddings._checker(count)(good)
    try:
        embeddings._checker(count)(body)
    except _http.UpstreamEnvelopeError:
        return
    vecs = [row["embedding"] for row in body["data"]]
    assert sorted(embeddings.cosine_rank(vecs[0], vecs[1:])) == list(range(count - 1))


@pytest.fixture
def endpoint(monkeypatch):
    async def _no_sleep(*_a, **_k):
        return None

    monkeypatch.setattr(_http.asyncio, "sleep", _no_sleep)
    monkeypatch.setenv("EMBEDDING_API_BASE", "https://emb.test/v1")


def _resources(n: int) -> list[DataResource]:
    return [
        DataResource(id=str(i), source="zenodo", kind="dataset", title=f"t{i}") for i in range(n)
    ]


def _rerank(resources, answer) -> tuple[list[DataResource], str | None]:
    # Each example is a fresh request burst: without a reset the per-host bucket spaces
    # them 100 ms apart, as it would a real endpoint.
    _ratelimit.reset()

    async def go():
        handler = httpx.MockTransport(answer)
        async with httpx.AsyncClient(transport=handler) as client:
            return await embeddings.rerank(client, "q", resources)

    return asyncio.run(go())


@_SETTINGS
@given(st.integers(min_value=1, max_value=6), st.data())
def test_rerank_answered_well_returns_a_permutation_of_its_input(endpoint, n, data):
    resources = _resources(n)
    dim = data.draw(st.integers(min_value=1, max_value=5))
    vecs = data.draw(_vectors(dim, _any_finite, min_size=n + 1, max_size=n + 1))

    def answer(request: httpx.Request) -> httpx.Response:
        assert len(json.loads(request.content)["input"]) == n + 1
        return httpx.Response(200, json={"data": [{"embedding": v} for v in vecs]})

    out, reason = _rerank(resources, answer)
    assert reason is None
    assert sorted(map(id, out)) == sorted(map(id, resources))
    assert out == [resources[i] for i in embeddings.cosine_rank(vecs[0], vecs[1:])]


@_SETTINGS
@given(st.integers(min_value=1, max_value=3), _body)
@example(2, {"data": [{"embedding": [1, 0]}, {"embedding": [10**400, 0]}, {"embedding": [0, 1]}]})
def test_nothing_an_endpoint_answers_escapes_rerank(endpoint, n, body):
    """Either the answer ranks (a permutation, no reason) or the input comes back as it
    was, with the reason (the refusal ``_http`` raised); never an exception into the
    search."""
    resources = _resources(n)
    text = json.dumps(body)

    def answer(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=text, headers={"content-type": "application/json"})

    out, reason = _rerank(resources, answer)
    if reason is None:
        assert sorted(map(id, out)) == sorted(map(id, resources))
    else:
        assert out == resources
        assert reason.startswith(f"{_UNAVAILABLE}[UpstreamUnavailableError] embeddings ")
