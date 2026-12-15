"""The request ``embed`` sends, what it logs, and how ``rerank``/``cosine_rank`` order.

Each test pins a value a surviving mutant changed (#88): the endpoint URL built from a
base with a trailing slash, the default model, the exact headers, the service name in
the logged failure, the text embedded per record, the reason string, and the cosine
arithmetic on vectors of different norms.
"""

import json
import logging

import httpx
import pytest

from data_aggregator_mcp import _http, embeddings
from data_aggregator_mcp.models import DataResource

_REASON = "semantic re-rank unavailable (no embedding endpoint configured or embed failed)"


@pytest.fixture(autouse=True)
def _instant_backoff(monkeypatch):
    async def _no_sleep(*_a, **_k):
        return None

    monkeypatch.setattr(_http.asyncio, "sleep", _no_sleep)


def _recording(answer):
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return answer(request)

    return sent, httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _vectors_for(request: httpx.Request) -> httpx.Response:
    n = len(json.loads(request.content)["input"])
    return httpx.Response(200, json={"data": [{"embedding": [1.0, 0.0]}] * n})


@pytest.mark.asyncio
async def test_embed_sends_one_post_to_the_base_without_its_trailing_slash(monkeypatch):
    monkeypatch.setenv("EMBEDDING_API_BASE", "https://emb.test/v1/")
    monkeypatch.setenv("EMBEDDING_API_KEY", "sk-x")
    sent, client = _recording(_vectors_for)
    async with client:
        assert await embeddings.embed(client, ["a", "b"]) == [[1.0, 0.0], [1.0, 0.0]]
    [req] = sent
    assert req.method == "POST"
    assert str(req.url) == "https://emb.test/v1/embeddings"
    assert req.headers["Content-Type"] == "application/json"
    assert req.headers["Authorization"] == "Bearer sk-x"
    # No EMBEDDING_MODEL: the documented default model is asked for.
    assert json.loads(req.content) == {"model": "text-embedding-3-small", "input": ["a", "b"]}


@pytest.mark.asyncio
async def test_embed_without_a_key_sends_no_authorization(monkeypatch):
    # Only the slash is stripped: a base ending in other characters keeps them.
    monkeypatch.setenv("EMBEDDING_API_BASE", "http://127.0.0.1:11434/SANDBOX//")
    monkeypatch.setenv("EMBEDDING_MODEL", "all-minilm")
    sent, client = _recording(_vectors_for)
    async with client:
        assert await embeddings.embed(client, ["a"]) == [[1.0, 0.0]]
    [req] = sent
    assert str(req.url) == "http://127.0.0.1:11434/SANDBOX/embeddings"
    assert "Authorization" not in req.headers
    assert req.headers["Content-Type"] == "application/json"
    assert json.loads(req.content) == {"model": "all-minilm", "input": ["a"]}


@pytest.mark.asyncio
async def test_an_error_status_is_logged_naming_the_service(monkeypatch, caplog):
    monkeypatch.setenv("EMBEDDING_API_BASE", "https://emb.test/v1")
    sent, client = _recording(lambda _r: httpx.Response(400, text="invalid input"))
    async with client:
        with caplog.at_level(logging.WARNING, logger="data_aggregator_mcp.embeddings"):
            assert await embeddings.embed(client, ["a"]) is None
    assert len(sent) == 1  # a 400 is not retried
    assert caplog.messages == [
        "semantic re-rank skipped: [UpstreamUnavailableError] embeddings → HTTP 400: invalid input"
    ]


@pytest.mark.asyncio
async def test_an_error_body_echoing_the_key_is_logged_without_it(monkeypatch, caplog):
    """An error status quotes the answer's body, and an endpoint may echo the key into it;
    ``llm`` redacts it from the log line, and ``embed`` logged it in full."""
    key = "sk-proj-SECRET123"
    monkeypatch.setenv("EMBEDDING_API_BASE", "https://emb.test/v1")
    monkeypatch.setenv("EMBEDDING_API_KEY", key)
    # Positive control: the key is valid, sent, and the answer read.
    sent, client = _recording(_vectors_for)
    async with client:
        assert await embeddings.embed(client, ["a"]) == [[1.0, 0.0]]
    assert sent[0].headers["Authorization"] == f"Bearer {key}"
    echo = f"Incorrect API key provided: {key}"
    sent, client = _recording(lambda _r: httpx.Response(401, text=echo))
    async with client:
        with caplog.at_level(logging.WARNING, logger="data_aggregator_mcp.embeddings"):
            assert await embeddings.embed(client, ["a"]) is None
    assert caplog.messages == [
        "semantic re-rank skipped: [UpstreamUnavailableError] embeddings → HTTP 401: "
        "Incorrect API key provided: <EMBEDDING_API_KEY>"
    ]


@pytest.mark.asyncio
async def test_a_key_echoed_across_the_excerpt_cut_is_logged_without_any_of_it(monkeypatch, caplog):
    """An error quotes the first 200 characters of the answer, and the key was looked for
    after that cut: a key straddling it left its prefix in the log. Each excerpt is cut
    in a different place (an error status, a 200 of the wrong JSON type, a 200 without
    the vectors); the long key fitting inside the excerpt is the positive control."""
    key = "sk-" + "A1b2C3d4" * 20  # 163 characters, as long provider keys run
    monkeypatch.setenv("EMBEDDING_API_BASE", "https://emb.test/v1")
    monkeypatch.setenv("EMBEDDING_API_KEY", key)
    sent, client = _recording(_vectors_for)  # positive control: the key is valid and sent
    async with client:
        assert await embeddings.embed(client, ["a"]) == [[1.0, 0.0]]
    assert sent[0].headers["Authorization"] == f"Bearer {key}"
    filler, label = "x" * 100, "<EMBEDDING_API_KEY>"
    skipped = "semantic re-rank skipped: [UpstreamUnavailableError] embeddings"
    retried = f"{skipped} returned an unparseable 200 body after 3 tries: "
    shape = _http.UnexpectedShapeError(f'expected dict JSON, got list: ["{filler}{label}"]')
    envelope = _http.UpstreamEnvelopeError(
        f"no embedding for each of 1 inputs in {{'error': '{filler}{label}'}}"
    )
    cases = [
        (  # fits inside the excerpt
            httpx.Response(401, text=f"Incorrect API key provided: {key}"),
            f"{skipped} → HTTP 401: Incorrect API key provided: {label}",
        ),
        (httpx.Response(401, text=filler + key), f"{skipped} → HTTP 401: {filler}{label}"),
        (httpx.Response(200, json=[filler + key]), f"{retried}{shape!r}"),
        (httpx.Response(200, json={"error": filler + key}), f"{retried}{envelope!r}"),
    ]
    for answer, expected in cases:
        caplog.clear()
        _, client = _recording(lambda _r, a=answer: a)
        async with client:
            with caplog.at_level(logging.WARNING, logger="data_aggregator_mcp.embeddings"):
                assert await embeddings.embed(client, ["a"]) is None
        assert caplog.messages == [expected]
        assert "A1b2C3d4" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "base",
    [
        "http://xn--/v1",  # a malformed IDNA host: idna raised IDNAError out of the search
        "http://[::1/v1",  # httpx cannot parse it: InvalidURL
        "emb.test/v1",  # no scheme
        "ftp://emb.test/v1",
        "http:///v1",  # no host
    ],
)
async def test_a_base_that_is_not_an_http_url_skips_the_rerank_before_any_request(
    base, monkeypatch, caplog
):
    rs = [
        DataResource(id="a", source="zenodo", kind="dataset", title="apple"),
        DataResource(id="b", source="zenodo", kind="dataset", title="banana"),
    ]
    sent, client = _recording(_vectors_for)
    async with client:
        # Positive controls: an http URL with an IPv6 host and an https URL are sent.
        monkeypatch.setenv("EMBEDDING_API_BASE", "http://[::1]:8080/v1")
        assert await embeddings.embed(client, ["a"]) == [[1.0, 0.0]]
        monkeypatch.setenv("EMBEDDING_API_BASE", "https://emb.test/v1")
        assert await embeddings.embed(client, ["a"]) == [[1.0, 0.0]]
        monkeypatch.setenv("EMBEDDING_API_BASE", base)
        with caplog.at_level(logging.WARNING, logger="data_aggregator_mcp.embeddings"):
            assert await embeddings.rerank(client, "fruit", rs) == (rs, _REASON)
    assert [str(r.url) for r in sent] == [
        "http://[::1]:8080/v1/embeddings",
        "https://emb.test/v1/embeddings",
    ]
    assert caplog.messages == ["semantic re-rank skipped: EMBEDDING_API_BASE is not an http(s) URL"]


@pytest.mark.asyncio
async def test_rerank_embeds_the_query_then_each_title_and_description(monkeypatch):
    monkeypatch.setenv("EMBEDDING_API_BASE", "https://emb.test/v1")
    rs = [
        DataResource(id="t", source="zenodo", kind="dataset", title="apple"),
        DataResource(id="d", source="zenodo", kind="dataset", title="", description="a fruit"),
        DataResource(id="n", source="zenodo", kind="dataset", title=""),
        DataResource(id="l", source="zenodo", kind="dataset", title="t", description="d" * 3000),
    ]
    sent, client = _recording(_vectors_for)
    async with client:
        out, reason = await embeddings.rerank(client, "fruit", rs)
    assert reason is None
    assert out == rs  # every vector ties, so the original order stands
    sent_input = json.loads(sent[0].content)["input"]
    assert sent_input[:4] == ["fruit", "apple\n", "\na fruit", "\n"]
    assert sent_input[4] == "t\n" + "d" * 1998  # cut at 2,000 characters
    assert len(sent_input) == 5


@pytest.mark.asyncio
async def test_rerank_without_an_endpoint_names_the_reason():
    rs = [DataResource(id="a", source="zenodo", kind="dataset", title="apple")]
    async with httpx.AsyncClient() as client:
        assert await embeddings.rerank(client, "q", rs) == (rs, _REASON)
        assert await embeddings.rerank(client, "q", []) == ([], None)


def test_cosine_rank_divides_by_both_norms():
    # Unnormalised: the long vector has the larger dot product but the smaller cosine
    # (0.71 against 1.0); multiplying by a norm, or dividing by their ratio, flips it.
    assert embeddings.cosine_rank([2.0, 0.0], [[10.0, 10.0], [1.0, 0.0]]) == [1, 0]
    assert embeddings.cosine_rank([2.0, 0.0], [[1.0, 0.0], [10.0, 10.0]]) == [0, 1]


def test_a_zero_vector_scores_the_lowest_cosine_and_ranks_every_candidate():
    # A zero vector before a real one: every candidate after it still gets its score.
    assert embeddings.cosine_rank([1.0, 0.0], [[0.0, 0.0], [1.0, 0.0]]) == [1, 0]
    # It scores -1, the lowest cosine, so it ties with an opposite vector and the tie
    # keeps the original order, either way round.
    assert embeddings.cosine_rank([1.0, 0.0], [[0.0, 0.0], [-1.0, 0.0]]) == [0, 1]
    assert embeddings.cosine_rank([1.0, 0.0], [[-1.0, 0.0], [0.0, 0.0]]) == [0, 1]


_TINY = 5e-324  # the smallest positive float (subnormal)
_HUGE = 1.7976931348623157e308  # the largest float


@pytest.mark.parametrize(
    ("query", "cands", "order"),
    [
        # Positive control: unit scale, the identical vector first, the zero vector last.
        ([1.0, 0.0], [[0.0, 1.0], [1.0, 0.0], [0.0, 0.0]], [1, 0, 2]),
        # A huge query: its norm overflowed, so every score read 0 or NaN.
        ([1e200, 0.0], [[0.0, 1e200], [1e200, 0.0]], [1, 0]),
        ([_HUGE, _HUGE], [[_HUGE, -_HUGE], [_HUGE, _HUGE]], [1, 0]),
        # A tiny query: its norm underflowed to 0, the no-direction case.
        ([1e-200, 0.0], [[0.0, 1.0], [1e-200, 0.0]], [1, 0]),
        ([_TINY, 0.0], [[0.0, 1.0], [_TINY, 0.0]], [1, 0]),
        # A tiny candidate: its norm underflowed to 0 and it scored the lowest cosine.
        ([1.0, 0.0], [[0.0, 1.0], [1e-200, 0.0]], [1, 0]),
        # A huge candidate: its score read inf/inf, NaN, which sorts nowhere in particular.
        ([1.0, 1.0], [[1.0, 0.0], [1e200, 1e200], [1.0, 0.5]], [1, 2, 0]),
        # An integer whose square passes the float range: math.sqrt raised OverflowError.
        ([10**200, 0], [[0, 10**200], [10**200, 0]], [1, 0]),
    ],
)
def test_cosine_rank_reads_coordinates_at_the_float_limits_by_direction(query, cands, order):
    assert embeddings.cosine_rank(query, cands) == order


def test_is_configured_reads_the_base_only():
    with pytest.MonkeyPatch.context() as mp:
        mp.delenv("EMBEDDING_API_BASE", raising=False)
        mp.setenv("EMBEDDING_API_KEY", "sk-x")
        assert embeddings.is_configured() is False
        mp.setenv("EMBEDDING_API_BASE", "")
        assert embeddings.is_configured() is False
        mp.setenv("EMBEDDING_API_BASE", "http://127.0.0.1:11434/v1")
        mp.delenv("EMBEDDING_API_KEY")
        assert embeddings.is_configured() is True
