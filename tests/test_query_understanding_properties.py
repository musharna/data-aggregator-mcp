"""Property-based tests of ``query_understanding`` (Hypothesis).

The oracle is the module's own contract: ``rewrite`` and ``expand`` NEVER raise into the
search path, whatever JSON the model answers; every field of a rewrite is what its cleaner
makes of the answer's key of the same name; a kind is one the router accepts; a year range
is in order; a confidence is in [0, 1]; and a string the router searches holds a letter or
digit. Each answer goes through the real ``llm.complete_json`` parse over an
``httpx.MockTransport`` (no network), serialized with ``json.dumps`` defaults, so ``NaN``,
``Infinity`` and integers past the float range reach the module as a model can send them.

Deterministic (``derandomize=True``, no example database) and bounded, so it is part of
the ordinary suite, like ``tests/test_fuzz_properties.py``.
"""

from __future__ import annotations

import asyncio
import json
import math
from typing import Any

import httpx
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from data_aggregator_mcp import _ratelimit, router
from data_aggregator_mcp import query_understanding as qu

_SETTINGS = settings(
    max_examples=200,
    derandomize=True,
    database=None,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)

_STR_FIELDS = ("keyword_core", "organism", "disease", "tissue", "chemical", "assay", "kind")
_FIELDS = (*_STR_FIELDS, "year_min", "year_max", "confidence")

# Every JSON scalar a model can send, weighted toward the edges the cleaners branch on:
# bool (an int subclass), integers past the float range, non-finite floats, numeric and
# padded strings, strings with no letter or digit, and the valid kinds.
_scalars = (
    st.none()
    | st.booleans()
    | st.integers()
    | st.integers(min_value=10**308, max_value=10**400).flatmap(lambda n: st.sampled_from([n, -n]))
    | st.floats(allow_nan=True, allow_infinity=True)
    | st.text(max_size=12)
    | st.sampled_from(
        [
            "",
            " ",
            '"',
            "*",
            "()",
            "​",
            " 2015 ",
            "2015.0",
            "1e400",
            "nan",
            "-inf",
            " 0.5 ",
            "dataset",
            "Dataset",
            " software ",
            "sequencing_run",
            "Homo sapiens",
            "α-synuclein",
        ]
    )
)
_json = st.recursive(
    _scalars,
    lambda inner: st.lists(inner, max_size=3) | st.dictionaries(st.text(max_size=4), inner),
    max_leaves=6,
)
_answers = st.dictionaries(st.sampled_from(_FIELDS), _json, max_size=len(_FIELDS))


def _run(monkeypatch, content: str, call) -> Any:
    """``call(client)`` against an endpoint answering ``content`` as the message. The
    host's rate-limit bucket is emptied first: one example is one request, not a burst."""
    monkeypatch.setenv("LLM_API_BASE", "https://llm.test/v1")
    _ratelimit.reset()

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    async def go() -> Any:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await call(client)

    return asyncio.run(go())


# --- the cleaners ----------------------------------------------------------------------


@_SETTINGS
@given(_json)
@example(10**400)
@example(-(10**400))
@example(float("nan"))
@example(True)
def test_clean_float_is_none_or_a_unit_float(value: object) -> None:
    out = qu._clean_float(value)
    assert out is None or (type(out) is float and 0.0 <= out <= 1.0)
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        assert out is None
    elif isinstance(value, int):  # every int clamps, however large
        assert out == float(max(0, min(1, value)))
    elif isinstance(value, float):
        assert out == (max(0.0, min(1.0, value)) if math.isfinite(value) else None)


@_SETTINGS
@given(_json)
@example(10**400)
@example(float("inf"))
@example(False)
@example(" 2015 ")
def test_clean_int_is_none_or_a_plain_int(value: object) -> None:
    out = qu._clean_int(value)
    assert out is None or type(out) is int
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        assert out is None
    elif isinstance(value, int):
        assert out == value
    elif isinstance(value, float):
        assert out == (int(value) if math.isfinite(value) else None)


@_SETTINGS
@given(st.integers(min_value=-(10**30), max_value=10**30))
def test_clean_int_reads_an_int_written_as_text(n: int) -> None:
    for text in (str(n), f" {n} ", f"\t{n}\n"):
        assert qu._clean_int(text) == n
    assert qu._clean_int(f"{n}x") is None  # positive control: not every text is a number


@_SETTINGS
@given(_json)
@example("  ")
@example(' " ')
@example("​")
@example(" p53 ")
def test_clean_search_is_a_stripped_clean_str_with_a_letter_or_digit(value: object) -> None:
    s = qu._clean_str(value)
    out = qu._clean_search(value)
    assert s is None or (s == s.strip() and s)
    assert qu._clean_str(s) == s  # idempotent
    if out is not None:
        assert out == s and any(c.isalnum() for c in out)
    else:
        assert s is None or not any(c.isalnum() for c in s)


# --- rewrite ---------------------------------------------------------------------------


@_SETTINGS
@given(_answers)
@example({"keyword_core": '"', "organism": "Homo sapiens"})
@example({"keyword_core": "x", "confidence": 10**400})
@example({"year_min": 2018, "year_max": 2016})
@example({"kind": "dataset"})
@example({"confidence": 0.9})
def test_rewrite_is_each_field_cleaned_from_its_own_key(monkeypatch, answer: dict) -> None:
    content = json.dumps(answer)
    ru, why = _run(monkeypatch, content, lambda c: qu.rewrite(c, "q"))
    parsed = json.loads(content)  # what the module was handed (NaN/Infinity included)
    kind = qu._clean_str(parsed.get("kind"))
    want = {
        "keyword_core": qu._clean_search(parsed.get("keyword_core")),
        **{f: qu._clean_str(parsed.get(f)) for f in _STR_FIELDS[1:-1]},
        "kind": kind if kind in qu._VALID_KINDS else None,
        "year_min": qu._clean_int(parsed.get("year_min")),
        "year_max": qu._clean_int(parsed.get("year_max")),
    }
    if want["year_min"] is not None and want["year_max"] is not None:
        want["year_min"], want["year_max"] = sorted((want["year_min"], want["year_max"]))
    if all(v is None for v in want.values()):
        # Nothing usable (a confidence alone is not).
        assert (ru, why) == (None, "the rewrite held nothing usable")
        return
    assert ru is not None and why is None
    assert {f: getattr(ru, f) for f in want} == want
    assert ru.confidence == qu._clean_float(parsed.get("confidence"))
    # The invariants the router relies on.
    assert ru.kind is None or ru.kind in router._VALID_KINDS
    assert ru.year_min is None or ru.year_max is None or ru.year_min <= ru.year_max
    assert ru.confidence is None or 0.0 <= ru.confidence <= 1.0
    assert ru.keyword_core is None or any(c.isalnum() for c in ru.keyword_core)


@_SETTINGS
@given(_json.filter(lambda v: not isinstance(v, dict)))
def test_rewrite_is_none_for_an_answer_that_is_not_an_object(monkeypatch, value: Any) -> None:
    content = json.dumps(value)
    assert _run(monkeypatch, content, lambda c: qu.rewrite(c, "q")) == (
        None,
        f"the message content is not a JSON object: {content!r:.200}",
    )


# --- expand ----------------------------------------------------------------------------


@_SETTINGS
@given(_json, st.integers(min_value=-3, max_value=8))
@example(["*", " maize ", "maize"], 4)
@example([], 1)
def test_expand_keeps_the_worded_variants_in_order(monkeypatch, raw: Any, n: int) -> None:
    content = json.dumps({"variants": raw})
    out, why = _run(monkeypatch, content, lambda c: qu.expand(c, "q", n=n))
    raw = json.loads(content)["variants"]
    if not isinstance(raw, list):
        assert (out, why) == (None, f"the expansion held no variants list: {raw!r:.200}")
        return
    want = [s for s in (qu._clean_search(v) for v in raw) if s is not None]
    # Not deduped or capped here: the router prepends the query, dedups and caps.
    if want:
        assert (out, why) == (want, None)
    else:
        assert (out, why) == (None, f"the expansion held no usable variant: {raw!r:.200}")
    # Independent of the cleaner: each variant is a search, stripped, with a word in it.
    assert out is None or all(v == v.strip() and any(c.isalnum() for c in v) for v in out)


@_SETTINGS
@given(st.integers(min_value=-(10**6), max_value=10**6))
def test_expand_asks_for_at_least_one_alternative(monkeypatch, n: int) -> None:
    sent: list[dict] = []
    monkeypatch.setenv("LLM_API_BASE", "https://llm.test/v1")

    def handler(req: httpx.Request) -> httpx.Response:
        sent.append(json.loads(req.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": "{}"}}]})

    async def go() -> tuple[list[str] | None, str | None]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await qu.expand(client, "maize", n=n)

    _ratelimit.reset()
    assert asyncio.run(go()) == (None, "the expansion held no variants list: None")
    (body,) = sent
    system = body["messages"][0]["content"]
    assert system == qu._EXPAND_SYSTEM_PROMPT.format(n=max(n - 1, 1))
    assert f"up to {max(n - 1, 1)} ALTERNATIVE" in system
    assert body["messages"][1] == {"role": "user", "content": "maize"}
