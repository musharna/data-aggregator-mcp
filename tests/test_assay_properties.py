"""Property-based tests of the ``assay`` lookup's invariants (Hypothesis).

``_pick_edam`` is driven with generated OLS docs, plausible and malformed, and
``resolve_edam`` with generated names through ``httpx.MockTransport``. The oracle is the
module docstring: only a non-obsolete ``EDAM:topic_`` doc whose label or a synonym is the
name (case-insensitive) is chosen, the first defining one else the first; a doc that
cannot match changes nothing; one OLS request per lowercased, stripped name, with the
name sent stripped. Deterministic and bounded like ``test_fuzz_properties``.
"""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from data_aggregator_mcp import _http, _ratelimit, assay

_FAST = settings(
    max_examples=200,
    derandomize=True,
    database=None,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)

# Names drawn from a small alphabet so generated docs often match one another; the
# letters with case rules of their own (dotted I, sharp s, final sigma) are included.
_ALPHABET = "aAbBcC-İißΣσς "
_names = st.text(alphabet=_ALPHABET, min_size=1, max_size=6)
_json_scalars = st.none() | st.booleans() | st.integers() | st.floats(allow_nan=False) | st.text()
_json = st.recursive(
    _json_scalars,
    lambda inner: st.lists(inner, max_size=3) | st.dictionaries(st.text(), inner, max_size=3),
    max_leaves=6,
)


@st.composite
def _docs(draw: st.DrawFn) -> Any:
    """An OLS search doc: mostly well-formed, sometimes any JSON value per field or whole."""
    if draw(st.integers(0, 9)) == 0:
        return draw(_json)
    doc: dict[str, Any] = {}
    fields = {
        "obo_id": st.sampled_from(
            ["EDAM:topic_1", "EDAM:topic_2", "EDAM:topic_3", "EDAM:data_1", "OBI:1", "edam:topic_4"]
        ),
        "label": _names,
        "synonym": st.lists(_names | st.just("  "), max_size=3) | _names,
        "is_defining_ontology": st.booleans(),
        "is_obsolete": st.booleans(),
    }
    for field, good in fields.items():
        choice = draw(st.integers(0, 9))
        if choice == 0:
            continue  # absent
        doc[field] = draw(_json) if choice == 1 else draw(good)
    return doc


def _matches(doc: Any, key: str) -> bool:
    """The module docstring's definition of a match, written out independently."""
    if not isinstance(doc, dict):
        return False
    obo_id, label = doc.get("obo_id"), doc.get("label")
    if not (isinstance(obo_id, str) and obo_id.startswith("EDAM:topic_")):
        return False
    if doc.get("is_obsolete") or not isinstance(label, str):
        return False
    raw = doc.get("synonym")
    names = [raw] if isinstance(raw, str) else raw if isinstance(raw, list) else []
    return key in {label.lower()} | {s.lower() for s in names if isinstance(s, str) and s.strip()}


def _synonyms(doc: dict[str, Any]) -> tuple[str, ...]:
    raw = doc.get("synonym")
    names = [raw] if isinstance(raw, str) else raw if isinstance(raw, list) else []
    return tuple(s for s in names if isinstance(s, str) and s.strip())


@_FAST
@given(st.lists(_docs(), max_size=6), _names)
@example([{"obo_id": "EDAM:topic_1", "label": "x", "synonym": "ab"}], "a")  # not char-exploded
@example([{"obo_id": "EDAM:topic_1", "label": "x", "synonym": ["AB"]}], "ab")
@example([{"obo_id": "EDAM:topic_1", "label": "ΣΣ"}], "σσ")
def test_the_pick_is_the_first_defining_match_else_the_first_match(docs, name):
    key = name.lower()
    chosen = assay._pick_edam(docs, key)
    matching = [d for d in docs if _matches(d, key)]
    if not matching:
        assert chosen is None
        return
    want = next((d for d in matching if d.get("is_defining_ontology") is True), matching[0])
    assert chosen == assay.EdamInfo(want["obo_id"], want["label"], _synonyms(want))


@_FAST
@given(st.lists(st.none() | st.booleans(), min_size=1, max_size=6), st.booleans())
@example([False, True, True], False)
@example([None, False], True)
def test_among_several_matches_the_first_defining_wins_else_the_first(flags, by_synonym):
    # Every doc matches (by label, or by synonym); only the defining flag and id differ.
    docs: list[dict[str, Any]] = []
    for i, defining in enumerate(flags):
        doc: dict[str, Any] = (
            {"obo_id": f"EDAM:topic_{i}", "label": f"other {i}", "synonym": ["ChIP-seq"]}
            if by_synonym
            else {"obo_id": f"EDAM:topic_{i}", "label": "ChIP-seq"}
        )
        if defining is not None:
            doc["is_defining_ontology"] = defining
        docs.append(doc)
    want = next((i for i, defining in enumerate(flags) if defining is True), 0)
    info = assay._pick_edam(docs, "chip-seq")
    assert info is not None and info.edam_id == f"EDAM:topic_{want}"


@_FAST
@given(st.lists(_docs(), max_size=4), st.lists(_docs(), max_size=4), _names, st.integers(0, 4))
def test_a_doc_that_cannot_match_changes_nothing(docs, others, name, at):
    key = name.lower()
    noise = [d for d in others if not _matches(d, key)]
    mixed = docs[:at] + noise + docs[at:]
    assert assay._pick_edam(mixed, key) == assay._pick_edam(docs, key)


@_FAST
@given(_names, st.lists(_names, max_size=3))
def test_a_lone_topic_is_found_by_its_label_and_by_each_synonym(label, synonyms):
    doc = {"obo_id": "EDAM:topic_9", "label": label, "synonym": synonyms}
    want = assay.EdamInfo("EDAM:topic_9", label, tuple(s for s in synonyms if s.strip()))
    for name in [label, *want.synonyms]:
        assert assay._pick_edam([doc], name.lower()) == want
    # Negative control: the same doc as another id-class, or obsolete, is never chosen.
    assert assay._pick_edam([{**doc, "obo_id": "EDAM:data_9"}], label.lower()) is None
    assert assay._pick_edam([{**doc, "is_obsolete": True}], label.lower()) is None


@_FAST
@given(_names, _names)
def test_a_single_synonym_string_reads_as_a_one_item_list(label, synonym):
    scalar = {"obo_id": "EDAM:topic_9", "label": label, "synonym": synonym}
    listed = {**scalar, "synonym": [synonym]}
    for key in {label.lower(), synonym.lower(), synonym[:1].lower()}:
        assert assay._pick_edam([scalar], key) == assay._pick_edam([listed], key)


# --- resolve_edam ---------------------------------------------------------------------


def _resolve_all(names: list[str], body: dict[str, Any]) -> tuple[list[Any], list[httpx.Request]]:
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json=body)

    async def run() -> list[Any]:
        # trust_env=False: no proxy transports (and their TLS contexts) per example.
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport, trust_env=False) as c:
            return [await assay.resolve_edam(c, n) for n in names]

    assay._CACHE.clear()
    _ratelimit.reset()  # a fresh loop per example: no bucket left from the last one
    try:
        return asyncio.run(run()), sent
    finally:
        assay._CACHE.clear()


_padded_names = st.text(alphabet=_ALPHABET + "\t\n", max_size=8)
_well_formed_docs = st.lists(
    st.fixed_dictionaries(
        {
            "obo_id": st.sampled_from(["EDAM:topic_1", "EDAM:topic_2", "EDAM:data_1"]),
            "label": _names,
        },
        optional={"synonym": st.lists(_names, max_size=2), "is_defining_ontology": st.booleans()},
    ),
    max_size=4,
)


@_FAST
@given(st.lists(_padded_names, min_size=1, max_size=5), _well_formed_docs)
@example(["  ", "\t"], [{"obo_id": "EDAM:topic_1", "label": "a"}])  # blank: nothing is sent
@example(["a", " A ", "a\t"], [{"obo_id": "EDAM:topic_1", "label": "a"}])  # one entry
def test_one_request_per_stripped_lowercased_name_with_the_name_sent_stripped(names, docs):
    found, sent = _resolve_all(names, {"response": {"numFound": len(docs), "docs": docs}})
    keys = [n.strip().lower() for n in names]
    # Each distinct non-blank key costs one request, sent with the name stripped,
    # whatever the answer (a miss is cached like a hit).
    seen: set[str] = set()
    want_sent = []
    for name, key in zip(names, keys, strict=True):
        if key and key not in seen:
            seen.add(key)
            want_sent.append(name.strip())
    assert [r.url.params["q"] for r in sent] == want_sent
    for name, key, info in zip(names, keys, found, strict=True):
        assert info == (assay._pick_edam(docs, key) if key else None), name


def test_the_failed_lookup_is_not_cached(monkeypatch):
    # Positive control and the failure path through the same helper: an outage raises
    # each time (no cache entry), then the answer is read and cached.
    async def _no_wait(*_a: object, **_k: object) -> None:
        return None

    monkeypatch.setattr(_http.asyncio, "sleep", _no_wait)
    sent: list[httpx.Request] = []
    good = {"response": {"docs": [{"obo_id": "EDAM:topic_1", "label": "a"}]}}

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(503) if len(sent) <= 2 else httpx.Response(200, json=good)

    async def run() -> list[Any]:
        out: list[Any] = []
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            try:
                await assay.resolve_edam(c, "a")
            except Exception as exc:  # noqa: BLE001 - its type is asserted below
                out.append(type(exc).__name__)
            out.append(await assay.resolve_edam(c, "A"))
            out.append(await assay.resolve_edam(c, " a "))
        return out

    assay._CACHE.clear()
    try:
        result = asyncio.run(run())
    finally:
        assay._CACHE.clear()
    assert result == [
        "UpstreamUnavailableError",
        assay.EdamInfo("EDAM:topic_1", "a", ()),
        assay.EdamInfo("EDAM:topic_1", "a", ()),
    ]
    assert len(sent) == 3
