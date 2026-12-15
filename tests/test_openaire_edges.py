"""Edge inputs the OpenAIRE adapter read wrongly: each test failed on the code before
its fix, and holds a control that the ordinary path still reads the same.

Record shapes are the live captures in ``test_openaire_answers.py``.
"""

from __future__ import annotations

import copy

import httpx
import pytest

from data_aggregator_mcp import _http, fulltext, openaire
from data_aggregator_mcp.errors import NotFoundError
from tests.test_openaire_answers import _FULL, _HEADER


@pytest.fixture(autouse=True)
def _no_backoff(monkeypatch):
    async def _ns(*_a, **_k):
        return None

    monkeypatch.setattr(_http.asyncio, "sleep", _ns)


@pytest.fixture
def no_enrichment(monkeypatch):
    async def _no_links(client, doi):
        return [], None

    async def _no_ids(client, doi):
        return {}, None

    async def _no_fulltext(client, pmcid=None, doi=None):
        return fulltext.FullText()

    monkeypatch.setattr("data_aggregator_mcp.scholix.links_for", _no_links)
    monkeypatch.setattr("data_aggregator_mcp.idconv.identifiers_for", _no_ids)
    monkeypatch.setattr("data_aggregator_mcp.fulltext.find", _no_fulltext)


def _recording(sent: list[httpx.Request], body: dict) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json=body)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _described(*descriptions: object) -> str | None:
    return openaire._normalize_openaire({**_FULL, "descriptions": list(descriptions)}).description


# --- descriptions ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "read"),
    [
        # `<[^>]+>` took everything from a "<" to the next ">" as one tag: "p 0.1".
        (
            "Mortality fell (p < 0.05) when dose > 2 mg.",
            "Mortality fell (p < 0.05) when dose > 2 mg.",
        ),
        ("x<0.5 or y>3", "x<0.5 or y>3"),
        # ... and a stray "<" swallowed the real tag after it with the words between: "a c".
        ("a < b <i>c</i>", "a < b c"),
        ("n <= 5 <sub>2</sub>", "n <= 5 2"),
    ],
)
def test_text_beside_a_comparison_sign_is_kept(raw, read):
    # Positive control: the live markup (JATS and HTML) is still stripped whole.
    assert (
        _described("<jats:title>Abstract</jats:title> <jats:p>NGS application.</jats:p>")
        == "Abstract NGS application."
    )
    assert _described(_FULL["descriptions"][0]) == (
        "The parasitic plant species Cuscuta reflexa and Phelipanche"
    )
    assert _described('<p class="x">one<br/>two</p><!-- note -->') == "one two"
    assert _described(raw) == read


def test_a_description_of_markup_alone_is_no_description():
    # Was "": an empty string where every other reader of the record means "none" by None.
    assert _described("<jats:p> </jats:p>") is None
    assert _described("   ") is None
    # Control: text inside the markup is the description.
    assert _described("<jats:p>Text.</jats:p>") == "Text."


def test_the_first_description_with_text_is_read():
    # Was None: only descriptions[0] was looked at, so an empty or null first entry hid
    # the abstract written after it.
    assert _described(None, "<p>The abstract.</p>") == "The abstract."
    assert _described("", "<jats:p></jats:p>", "Third.") == "Third."
    # Control: a written first description still wins over a later one.
    assert _described("First.", "Second.") == "First."
    assert _described() is None


# --- year -----------------------------------------------------------------------------


def test_a_date_in_non_ascii_digits_is_no_year():
    # "²⁰¹²".isdigit() is True and int("²⁰¹²") raises: a bare ValueError from the reader.
    assert openaire._normalize_openaire({**_FULL, "publicationDate": "²⁰¹²-03-30"}).year is None
    # Control: the live date reads; digits int() accepts read as the same year.
    assert openaire._normalize_openaire(_FULL).year == 2012
    assert openaire._normalize_openaire({**_FULL, "publicationDate": "٢٠١٢-03-30"}).year == 2012
    for no_year in ("", "201", "20x2-01-01", None):
        assert openaire._normalize_openaire({**_FULL, "publicationDate": no_year}).year is None


@pytest.mark.asyncio
async def test_one_hit_with_an_unreadable_date_does_not_sink_the_page():
    odd = {**copy.deepcopy(_FULL), "id": "oa::odd", "publicationDate": "²⁰¹²"}
    page = {"header": _HEADER, "results": [{**_FULL, "id": "oa::0"}, odd]}
    sent: list[httpx.Request] = []
    async with _recording(sent, page) as c:
        total, recs = await openaire.search(c, "Phelipanche aegyptiaca")
    assert total == 221
    assert [(r.id, r.year) for r in recs] == [("openaire:oa::0", 2012), ("openaire:oa::odd", None)]


# --- resolve: the id is one path segment ----------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("oid", [".", ".."])
async def test_a_dot_segment_id_is_unroutable_and_nothing_is_sent(oid, no_enrichment):
    """``quote`` leaves "." alone and httpx removes dot segments, so ``openaire:.`` asked
    for the search endpoint and ``openaire:..`` for ``/graph/v2``: the answer failed the
    record check three times and the bad id read as an OpenAIRE outage."""
    sent: list[httpx.Request] = []
    async with _recording(sent, {"header": _HEADER, "results": []}) as c:
        with pytest.raises(NotFoundError, match=r"unroutable openaire id"):
            await openaire.resolve(c, f"openaire:{oid}")
    assert sent == []
    # Control: an id holding dots that is no dot segment is sent as one segment.
    for dotted in ("...", "a.b", ".a", "a/.."):
        async with _recording(sent, {**_FULL, "id": dotted}) as c:
            r = await openaire.resolve(c, f"openaire:{dotted}")
        assert r.id == f"openaire:{dotted}"
        assert sent[-1].url.raw_path.startswith(b"/graph/v2/researchProducts/")
        assert sent[-1].url.raw_path.count(b"/") == 4
