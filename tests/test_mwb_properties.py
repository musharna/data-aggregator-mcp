"""Property-based tests of the Metabolomics Workbench adapter's invariants (Hypothesis).

The fake upstream answers a title search as the module docstring says the Workbench
does: every study whose title holds the value as a case-insensitive substring, in the
API's three answer shapes. The oracle for which studies a search keeps is the module's
own matcher (``_relevance``); what is under test is that the title searches sent fetch
every study that matcher would keep, that nothing else is kept, and the page arithmetic,
license and species readers around them.

Deterministic (``derandomize=True``, no example database) and bounded, so it is part of
the ordinary suite. No network.
"""

from __future__ import annotations

import asyncio
import re
from urllib.parse import unquote

import httpx
import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from data_aggregator_mcp import mwb
from data_aggregator_mcp._relevance import _names, query_terms
from data_aggregator_mcp._relevance import _normalize as normalize_words
from data_aggregator_mcp.errors import NotFoundError

_FAST = settings(
    max_examples=150,
    derandomize=True,
    database=None,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)
_PREFIX = "/rest/study/"
# Words of titles and queries: long and short (under ``_MIN_SENT``), digits, a plural,
# and a word inside another ("coral" in "stercoralis").
_VOCAB = ["coral", "corals", "stercoralis", "heat", "stress", "covid", "19", "lc", "ms",
          "single", "cell", "reef", "liver"]  # fmt: skip
# What a title writes between two words.
_JOIN = st.sampled_from([" ", "-", "/", ", ", " (", ") ", "_", ": ", "  "])
_word = st.sampled_from(_VOCAB).map(lambda w: w.upper() if w == "lc" else w)


@st.composite
def _title(draw) -> str:
    words = draw(st.lists(_word, min_size=1, max_size=6))
    out = words[0]
    for w in words[1:]:
        out += draw(_JOIN) + w
    return out.capitalize() if draw(st.booleans()) else out


@st.composite
def _corpus(draw) -> list[dict]:
    titles = draw(st.lists(_title(), max_size=12))
    ids = draw(
        st.lists(st.integers(1, 999_999), min_size=len(titles), max_size=len(titles), unique=True)
    )
    return [_study(f"ST{i:06d}", t) for i, t in zip(ids, titles, strict=True)]


@st.composite
def _query(draw) -> str:
    """One to three terms: a word, words joined by "-" (one term), or a quoted phrase."""
    parts = []
    for _ in range(draw(st.integers(1, 3))):
        words = draw(st.lists(_word, min_size=1, max_size=2))
        style = draw(st.sampled_from(["plain", "hyphen", "quoted"]))
        if style == "plain" or len(words) == 1:
            parts.append(words[0])
        elif style == "hyphen":
            parts.append("-".join(words))
        else:
            parts.append(f'"{" ".join(words)}"')
    return " ".join(parts)


@pytest.fixture(autouse=True)
def _unpaced(monkeypatch):
    """The fake upstream is local: no per-host pacing between its requests."""

    async def at_once(_service: str, _url: str) -> None:
        return None

    monkeypatch.setattr(mwb._http._ratelimit, "acquire", at_once)


def _study(sid: str, title: str) -> dict:
    return {
        "study_id": sid,
        "study_title": title,
        "species": None,
        "institute": None,
        "analysis_type": None,
        "release_date": "2024-01-02",
        "license": None,
        "license_url": None,
    }


def _shape(hits: list[dict]) -> object:
    """The API's three shapes: ``[]`` for none, the study for one, ``{"1": ...}`` else."""
    if not hits:
        return []
    if len(hits) == 1:
        return hits[0]
    return {str(i): s for i, s in enumerate(hits, 1)}


def _substring_client(studies: list[dict], sent: list[str]) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        path = unquote(request.url.path)
        assert path.startswith(_PREFIX + "study_title/") and path.endswith("/summary"), path
        value = path[len(_PREFIX + "study_title/") : -len("/summary")]
        sent.append(value)
        hits = [s for s in studies if value.casefold() in s["study_title"].casefold()]
        return httpx.Response(200, json=_shape(hits))

    return httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False)


def _search(studies: list[dict], query: str, **kw) -> tuple[tuple[int, list], list[str]]:
    async def go():
        sent: list[str] = []
        async with _substring_client(studies, sent) as c:
            return await mwb.search(c, query, **kw), sent

    return asyncio.run(go())


def _naming(studies: list[dict], terms: list[str]) -> list[str]:
    """Ids of the studies whose title names every term, newest first."""
    keep = [s for s in studies if all(_names(normalize_words(s["study_title"]), t) for t in terms)]
    return sorted((f"mwb:{s['study_id']}" for s in keep), reverse=True)


@_FAST
@given(studies=_corpus(), query=_query())
@example(studies=[_study("ST000101", "Plasma metabolomics of COVID-19 patients")], query="COVID-19")
@example(studies=[_study("ST000102", "Single-cell lipidomics")], query='"single cell" lipidomics')
def test_every_study_whose_title_names_every_term_is_found_and_nothing_else(studies, query):
    terms = query_terms(query)
    (total, recs), sent = _search(studies, query, size=mwb.MAX_SIZE)
    want = _naming(studies, terms)
    assert [r.id for r in recs] == want[: mwb.MAX_SIZE]
    assert total == len(want)
    # Each title search is one word: no space, no punctuation, nothing for the path.
    assert sent and all(re.fullmatch(r"[^\W_]+", v) for v in sent), sent
    assert len(sent) == len(set(sent)) <= len(terms)


@_FAST
@given(studies=_corpus(), query=_query())
@example(
    studies=[_study("ST000201", "LC-MS profiling of plasma"), _study("ST000202", "Liver lipids")],
    query="LC-MS liver",
)
def test_some_words_keeps_every_study_naming_some_but_not_every_term(studies, query):
    terms = query_terms(query)
    (_, every), _ = _search(studies, query, size=mwb.MAX_SIZE)
    (total, some), _ = _search(studies, query, size=mwb.MAX_SIZE, some_words=True)
    by_id = {f"mwb:{s['study_id']}": s for s in studies}
    for r in some:
        named = [t for t in terms if _names(normalize_words(by_id[r.id]["study_title"]), t)]
        assert 0 < len(named) < len(terms), (r.id, named, terms)
    # And every such study is found: a term whose words are all short ("LC-MS") is
    # searched too, since a study of the fill may name that term alone (#452 review).
    partial = {
        f"mwb:{s['study_id']}"
        for s in studies
        if 0 < sum(_names(normalize_words(s["study_title"]), t) for t in terms) < len(terms)
    }
    assert {r.id for r in some} == partial and total == len(partial)
    assert not {r.id for r in every} & {r.id for r in some}
    assert len(some) == min(total, mwb.MAX_SIZE)
    # Ordered by how many terms each names, the most first.
    counts = [
        sum(_names(normalize_words(by_id[r.id]["study_title"]), t) for t in terms) for r in some
    ]
    assert counts == sorted(counts, reverse=True)


@_FAST
@given(
    n=st.integers(0, 70),
    size=st.integers(0, 80),
    offset=st.integers(0, 80),
)
def test_a_page_is_the_slice_of_the_whole_listing_capped_at_max_size(n, size, offset):
    studies = [_study(f"ST{i:06d}", f"coral study {i}") for i in range(1, n + 1)]
    (total, page), _ = _search(studies, "coral", size=size, offset=offset)
    (_, whole), _ = _search(studies, "coral", size=n + 1)
    whole_ids = [f"mwb:ST{i:06d}" for i in range(n, 0, -1)]
    assert total == n
    assert [r.id for r in whole] == whole_ids[: mwb.MAX_SIZE]
    assert [r.id for r in page] == whole_ids[offset : offset + min(size, mwb.MAX_SIZE)]


_LICENSE_WORDS = st.one_of(
    st.none(),
    st.sampled_from(
        ["", " ", "-", " - ", "CC BY", "CC BY 4.0", " CC BY-NC-ND ", "CC0", "ODbL",
         "Public domain (CC0)", "CC BY-SA"]
    ),
    st.text(max_size=20),
)  # fmt: skip
_LICENSE_URLS = st.one_of(
    st.none(),
    st.sampled_from(
        ["", " ", "-", "https://creativecommons.org/licenses/by/4.0/",
         "https://creativecommons.org/licenses/by-nc-nd/4.0/deed.en",
         " https://creativecommons.org/publicdomain/zero/1.0/ ",
         "https://creativecommons.org/licenses/by-sa/3.0/igo/",
         "https://opendatacommons.org/licenses/odbl/1.0/", "https://example.org/terms"]
    ),
    st.text(max_size=20),
)  # fmt: skip


def _blank(value: str | None) -> bool:
    return not any(c.isalnum() for c in value or "")


@_FAST
@given(words=_LICENSE_WORDS, url=_LICENSE_URLS)
@example(words="-", url="https://creativecommons.org/licenses/by/4.0/")
def test_a_license_is_either_read_or_reported_never_both_never_blank(words, url):
    license_, error = mwb._license({"license": words, "license_url": url})
    assert license_ is None or error is None
    if license_ is not None:
        assert license_ == license_.strip() and not _blank(license_)
    if error is not None:
        # A disagreement needs two sides that say something.
        assert not _blank(words) and not _blank(url)
    # Words naming nothing read as no words at all; so does such a URL.
    if _blank(words):
        assert (license_, error) == mwb._license({"license": None, "license_url": url})
    if _blank(url):
        assert (license_, error) == mwb._license({"license": words, "license_url": None})


@_FAST
@given(value=st.one_of(st.none(), st.text(alphabet=st.sampled_from("ab ;,；-\t"), max_size=20)))
@example(value="Homo sapiens; -; Mus musculus")
def test_species_are_trimmed_names_never_empty_or_a_placeholder(value):
    out = mwb._species({"species": value})
    for name in out:
        assert name and name != "-" and name == name.strip()
        assert not set(name) & set(",;；")


@_FAST
@given(ids=st.lists(st.integers(1, 999_999), max_size=6, unique=True))
def test_every_answer_shape_reads_as_its_studies(ids):
    studies = [_study(f"ST{i:06d}", f"title {i}") for i in ids]
    body = _shape(studies)
    mwb._check(body)  # type: ignore[arg-type]
    assert mwb._studies(body) == studies  # type: ignore[arg-type]


@_FAST
@given(raw=st.text(max_size=16))
@example(raw="mwb: st004329 ")
@example(raw="mwb:ST004329/../x")
def test_resolve_sends_only_a_well_formed_id_and_refuses_the_rest_unsent(raw):
    sent: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(unquote(request.url.path))
        return httpx.Response(200, json=[])

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False) as c:
            with pytest.raises(NotFoundError) as info:
                await mwb.resolve(c, raw)
            return str(info.value)

    message = asyncio.run(go())
    sid = (raw.split(":", 1)[1] if raw.startswith("mwb:") else raw).strip().upper()
    if re.fullmatch(r"ST[0-9]{6}", sid):
        assert sent == [f"{_PREFIX}study_id/{sid}/summary"]
        assert f"has no study {sid}" in message
    else:
        assert sent == []
        assert "malformed Metabolomics Workbench study id" in message
