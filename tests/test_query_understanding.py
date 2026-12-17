from __future__ import annotations

import json
from unittest.mock import AsyncMock

import httpx

from data_aggregator_mcp import llm, query_understanding, router


def _enable(monkeypatch) -> None:
    monkeypatch.setenv("LLM_API_BASE", "https://llm.test/v1")


async def test_rewrite_none_when_unconfigured(monkeypatch) -> None:
    monkeypatch.delenv("LLM_API_BASE", raising=False)
    called = AsyncMock()
    monkeypatch.setattr(llm, "complete_json", called)
    async with httpx.AsyncClient() as client:
        assert await query_understanding.rewrite(client, "q") == (
            None,
            "no LLM endpoint configured (LLM_API_BASE is unset)",
        )
    called.assert_not_awaited()  # never even calls the LLM when disabled


async def test_rewrite_maps_fields_and_coerces_years(monkeypatch) -> None:
    _enable(monkeypatch)
    monkeypatch.setattr(
        llm,
        "complete_json",
        AsyncMock(
            return_value=(
                {
                    "keyword_core": "rna degradation",
                    "organism": "Zea mays",
                    "disease": None,
                    "tissue": "leaf",
                    "chemical": "",
                    "assay": "RNA-seq",
                    "kind": "dataset",
                    "year_min": "2015",
                    "year_max": 2020.0,
                },
                None,
            )
        ),
    )
    async with httpx.AsyncClient() as client:
        ru, why = await query_understanding.rewrite(client, "maize rna decay in leaves since 2015")
    assert ru is not None and why is None
    assert ru.keyword_core == "rna degradation"
    assert ru.organism == "Zea mays"
    assert ru.disease is None
    assert ru.tissue == "leaf"
    assert ru.chemical is None  # empty string → None
    assert ru.assay == "RNA-seq"
    assert ru.kind == "dataset"
    assert ru.year_min == 2015  # str coerced
    assert ru.year_max == 2020  # float coerced


async def test_rewrite_drops_invalid_kind(monkeypatch) -> None:
    _enable(monkeypatch)
    monkeypatch.setattr(
        llm,
        "complete_json",
        AsyncMock(return_value=({"keyword_core": "x", "kind": "spreadsheet"}, None)),
    )
    async with httpx.AsyncClient() as client:
        ru, why = await query_understanding.rewrite(client, "x")
    assert ru is not None and why is None
    assert ru.kind is None  # invalid kind dropped, not passed downstream


async def test_rewrite_none_when_llm_returns_none(monkeypatch) -> None:
    _enable(monkeypatch)
    monkeypatch.setattr(llm, "complete_json", AsyncMock(return_value=(None, "HTTP 503")))
    async with httpx.AsyncClient() as client:
        # The LLM's own reason is passed through, not replaced by a generic one.
        assert await query_understanding.rewrite(client, "x") == (None, "HTTP 503")


async def test_rewrite_none_when_nothing_usable(monkeypatch) -> None:
    _enable(monkeypatch)
    monkeypatch.setattr(
        llm,
        "complete_json",
        AsyncMock(
            return_value=(
                {
                    "keyword_core": None,
                    "organism": "",
                    "kind": "not-a-kind",
                    "year_min": "abc",
                },
                None,
            )
        ),
    )
    async with httpx.AsyncClient() as client:
        assert await query_understanding.rewrite(client, "x") == (
            None,
            "the rewrite held nothing usable",
        )


async def test_rewrite_never_raises_on_garbage_types(monkeypatch) -> None:
    _enable(monkeypatch)
    monkeypatch.setattr(
        llm,
        "complete_json",
        AsyncMock(
            return_value=(
                {
                    "keyword_core": ["a", "list"],  # wrong type
                    "year_min": {"nested": 1},  # wrong type
                    "organism": "Homo sapiens",
                },
                None,
            )
        ),
    )
    async with httpx.AsyncClient() as client:
        ru, why = await query_understanding.rewrite(client, "x")
    assert ru is not None and why is None
    assert ru.keyword_core is None  # non-str dropped
    assert ru.year_min is None  # non-coercible dropped
    assert ru.organism == "Homo sapiens"


async def test_rewrite_captures_confidence(monkeypatch) -> None:
    # E2: advisory, uncalibrated self-confidence rides along with a real rewrite.
    _enable(monkeypatch)
    monkeypatch.setattr(
        llm,
        "complete_json",
        AsyncMock(return_value=({"keyword_core": "liver scRNA", "confidence": 0.8}, None)),
    )
    async with httpx.AsyncClient() as client:
        ru, why = await query_understanding.rewrite(client, "single cell liver")
    assert ru is not None and why is None
    assert ru.confidence == 0.8


async def test_rewrite_confidence_clamped_to_unit(monkeypatch) -> None:
    _enable(monkeypatch)
    monkeypatch.setattr(
        llm,
        "complete_json",
        AsyncMock(return_value=({"keyword_core": "x", "confidence": 1.5}, None)),
    )
    async with httpx.AsyncClient() as client:
        ru, why = await query_understanding.rewrite(client, "x")
    assert ru is not None and why is None
    assert ru.confidence == 1.0


async def test_rewrite_confidence_invalid_is_none(monkeypatch) -> None:
    _enable(monkeypatch)
    monkeypatch.setattr(
        llm,
        "complete_json",
        AsyncMock(return_value=({"keyword_core": "x", "confidence": "high"}, None)),
    )
    async with httpx.AsyncClient() as client:
        ru, why = await query_understanding.rewrite(client, "x")
    assert ru is not None and why is None
    assert ru.confidence is None


async def test_rewrite_confidence_alone_is_not_usable(monkeypatch) -> None:
    # A confidence with no actual rewrite content must stay a no-op rewrite (None).
    _enable(monkeypatch)
    monkeypatch.setattr(
        llm,
        "complete_json",
        AsyncMock(return_value=({"confidence": 0.9}, None)),
    )
    async with httpx.AsyncClient() as client:
        assert await query_understanding.rewrite(client, "x") == (
            None,
            "the rewrite held nothing usable",
        )


async def test_rewrite_never_raises_on_non_finite_numbers(monkeypatch) -> None:
    """L21 (audit 2026-09-22): json.loads accepts the non-standard ``Infinity``/``NaN``
    literals, so an LLM answering ``"year_min": Infinity`` made ``int(inf)`` raise
    OverflowError straight through the NEVER-raises contract (and NaN confidence clamped
    to 1.0). Driven through the real llm.complete_json parse, not a pre-parsed dict.
    Positive control: the finite fields of the same answer still land."""
    _enable(monkeypatch)
    body = '{"keyword_core": "rna", "year_min": Infinity, "year_max": NaN, "confidence": NaN}'

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"message": {"content": body}}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        ru, why = await query_understanding.rewrite(client, "rna from forever")
    assert ru is not None and why is None
    assert ru.keyword_core == "rna"
    assert ru.year_min is None and ru.year_max is None
    assert ru.confidence is None
    # direct coercer controls: finite values still coerce, non-finite never raise
    assert query_understanding._clean_int(2020.0) == 2020
    assert query_understanding._clean_int(float("-inf")) is None
    assert query_understanding._clean_float(0.5) == 0.5
    assert query_understanding._clean_float("inf") is None


def _answering(body: str) -> httpx.AsyncClient:
    """A client whose transport plays an LLM endpoint answering ``body`` verbatim as the
    message content, so the answer goes through the real ``llm.complete_json`` parse."""

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"message": {"content": body}}]})

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def test_rewrite_never_raises_on_a_confidence_too_large_for_a_float(monkeypatch) -> None:
    """json.loads reads a long integer literal as an exact int, and float() of an int past
    ~1.8e308 raises OverflowError, which escaped ``rewrite`` (NEVER raises) and failed the
    whole search. A finite number past either end clamps like any other. Positive control:
    an in-range confidence is kept, and the rest of each answer lands."""
    _enable(monkeypatch)
    huge = "9" * 400
    for literal, want in ((huge, 1.0), ("-" + huge, 0.0), ("0.25", 0.25), ("1", 1.0)):
        body = '{"keyword_core": "rna", "year_min": 2015, "confidence": ' + literal + "}"
        async with _answering(body) as client:
            ru, why = await query_understanding.rewrite(client, "rna since 2015")
        assert ru is not None and why is None, literal[:5]
        assert (ru.keyword_core, ru.year_min, ru.confidence) == ("rna", 2015, want), literal[:5]


async def test_a_keyword_core_with_no_letter_or_digit_does_not_replace_the_query(
    monkeypatch,
) -> None:
    """A ``keyword_core`` of only punctuation, symbols or invisible characters is no
    keyword search: the router put it in place of the user's query, and a lone quote was
    then dropped as unbalanced, so every source was searched for the empty string. It is
    dropped, as a missing ``keyword_core`` is, and the user's own query is searched.
    Positive control: a short core with a letter or digit is kept, whatever its script."""
    _enable(monkeypatch)
    for core in ('"', "*", "()", "-", "?!", "​", " 　", "🧬"):
        body = json.dumps({"keyword_core": core, "organism": "Homo sapiens"})
        async with _answering(body) as client:
            ru, why = await query_understanding.rewrite(client, "human liver")
        assert ru is not None and why is None, repr(core)
        assert (ru.keyword_core, ru.organism) == (None, "Homo sapiens"), repr(core)
    for core in ("RNA-seq", "α-synuclein", "肝臓", "p53", "X", "7"):
        async with _answering(json.dumps({"keyword_core": f" {core} "})) as client:
            ru, why = await query_understanding.rewrite(client, "q")
        assert ru is not None and why is None and ru.keyword_core == core, core
    # Nothing else usable in the answer: a no-op rewrite, as for a missing core.
    async with _answering(json.dumps({"keyword_core": "*"})) as client:
        assert await query_understanding.rewrite(client, "q") == (
            None,
            "the rewrite held nothing usable",
        )


async def test_a_wordless_keyword_core_leaves_the_users_query_searched(monkeypatch) -> None:
    """End to end through the router: the source receives the user's query, not the empty
    string a lone-quote core balanced down to. Positive control: a real core replaces it."""
    _enable(monkeypatch)
    sent: list[str] = []

    async def fake_zenodo_search(client, query, *, size=10, offset=0):
        sent.append(query)
        return 0, []

    monkeypatch.setattr("data_aggregator_mcp.zenodo.search", fake_zenodo_search)
    for core, want in (('"', "human liver rna-seq"), ("liver RNA-seq", "(liver RNA-seq)")):
        sent.clear()
        async with _answering(json.dumps({"keyword_core": core, "tissue": "liver"})) as client:
            result = await router.search_page(
                client, query="human liver rna-seq", sources=["zenodo"], understand=True
            )
        # Zenodo's tiered passes wrap the query; each pass searches it, never "".
        assert sent and all(want in q for q in sent), (core, sent)
        assert "unbalanced" not in result.errors, core
        assert result.query_understanding is not None
        assert result.query_understanding.extracted["tissue"] == "liver"


async def test_expand_drops_variants_with_no_letter_or_digit(monkeypatch) -> None:
    """A variant is a search fanned out to every source: one of only symbols ("*", a
    wildcard on several upstreams) searches for nothing the user asked. Positive control:
    the worded variants are kept, in order, stripped."""
    _enable(monkeypatch)
    answer = {"variants": ["*", " maize drought ", "()", "​", "Zea mays water stress"]}
    async with _answering(json.dumps(answer)) as client:
        out = await query_understanding.expand(client, "maize drought RNA-seq", n=4)
    assert out == (["maize drought", "Zea mays water stress"], None)
    async with _answering(json.dumps({"variants": ["*", '"']})) as client:
        assert await query_understanding.expand(client, "q", n=4) == (
            None,
            "the expansion held no usable variant: ['*', '\"']",
        )


async def test_expand_none_when_unconfigured_or_the_endpoint_fails(monkeypatch) -> None:
    """Fail-soft like ``rewrite``: no endpoint makes no call, and an endpoint that fails
    or answers no ``variants`` list gives None and why, never an error. Positive control:
    the same endpoint answering a list gives its variants."""
    monkeypatch.delenv("LLM_API_BASE", raising=False)
    called = AsyncMock()
    monkeypatch.setattr(llm, "complete_json", called)
    async with httpx.AsyncClient() as client:
        assert await query_understanding.expand(client, "q", n=4) == (None, llm.UNCONFIGURED)
    called.assert_not_awaited()
    monkeypatch.undo()

    _enable(monkeypatch)

    def failing(req: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": "bad request"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(failing)) as client:
        out, why = await query_understanding.expand(client, "q", n=4)
    assert out is None and why and "400" in why, why
    for answer, raw in (
        ({"variants": "maize"}, "'maize'"),
        ({"variants": None}, "None"),
        ({"other": ["maize"]}, "None"),
    ):
        async with _answering(json.dumps(answer)) as client:
            assert await query_understanding.expand(client, "q", n=4) == (
                None,
                f"the expansion held no variants list: {raw}",
            ), answer
    async with _answering(json.dumps({"variants": ["maize"]})) as client:
        assert await query_understanding.expand(client, "q", n=4) == (["maize"], None)
