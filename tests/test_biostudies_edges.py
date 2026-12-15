"""BioStudies edge inputs a correctness review (2026-12-15) found mishandled.

Each test was run against the unfixed module and seen to fail for the reason its
docstring names; each carries a positive control that the ordinary value still reads
as before. No network: every call goes through ``httpx.MockTransport``.
"""

from __future__ import annotations

import json
import pathlib

import httpx
import pytest

from data_aggregator_mcp import biostudies
from data_aggregator_mcp.models import Metrics

FX = pathlib.Path(__file__).parent / "fixtures"
STUDY = json.loads((FX / "biostudies_study.json").read_text())


def _answer(body: object, seen: list[httpx.Request] | None = None) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        return httpx.Response(200, json=body)

    return httpx.MockTransport(handler)


# --------------------------------------------------------------------------
# A year or PMID is ASCII digits; str.isdigit is not that test
# --------------------------------------------------------------------------

# "²⁰²⁰" passes str.isdigit and int() refuses it; "١٢٣٤" (Arabic-Indic) passes both
# and int() reads it as 1234; "12" is a two-digit "year".
_NOT_A_YEAR = ["²⁰²⁰-01-01", "١٢٣٤-01-01", "12", "202"]


@pytest.mark.asyncio
@pytest.mark.parametrize("date", _NOT_A_YEAR)
async def test_a_hit_whose_date_has_no_ascii_year_keeps_the_page(date: str) -> None:
    """A superscript date raised ``ValueError`` from ``int()`` inside the page's list
    comprehension, so one hit failed the whole BioStudies page; other scripts' digits
    and a short prefix were read as a year. The bad hit now reads with no year, and the
    hit beside it reads as before."""
    body = {
        "hits": [
            {"accession": "E-X-1", "release_date": date},
            {"accession": "E-X-2", "release_date": "2021-03-04"},
        ],
        "totalHits": 2,
    }
    async with httpx.AsyncClient(transport=_answer(body)) as c:
        total, recs = await biostudies.search(c, "x", size=10)
    assert total == 2
    assert [(r.id, r.year) for r in recs] == [
        ("biostudies:E-X-1", None),
        ("biostudies:E-X-2", 2021),
    ]
    # The date itself is passed through untouched, as for any other hit.
    assert recs[0].last_updated == date


@pytest.mark.asyncio
@pytest.mark.parametrize("date", _NOT_A_YEAR)
async def test_a_study_whose_release_date_has_no_ascii_year_resolves(date: str) -> None:
    """The same ``int()`` on a study's ``ReleaseDate`` made resolve raise ``ValueError``.
    Positive control: the real payload's ISO date still reads as its year."""
    study = {"accno": "E-X-1", "attributes": [{"name": "ReleaseDate", "value": date}]}
    async with httpx.AsyncClient(transport=_answer(study)) as c:
        r = await biostudies.resolve(c, "biostudies:E-X-1")
    assert (r.id, r.year, r.last_updated) == ("biostudies:E-X-1", None, date)
    async with httpx.AsyncClient(transport=_answer(STUDY)) as c:
        assert (await biostudies.resolve(c, "biostudies:E-GEOD-30436")).year == 2012


@pytest.mark.parametrize(
    ("accno", "pmid"),
    [("²", None), ("١٢٣", None), ("12³", None), ("22476619", "22476619")],
)
def test_a_publication_accno_is_a_pmid_only_in_ascii_digits(accno: str, pmid: str | None) -> None:
    """A Publication's ``accno`` stands in for its PMID when it is a number; a
    superscript or another script's digits are not a PubMed id."""
    section = {"subsections": [{"type": "Publication", "accno": accno}]}
    assert biostudies._publication(section) == (None, pmid)


# --------------------------------------------------------------------------
# A name matched by _ACC_RE is the whole string
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_collection_with_a_trailing_newline_is_not_put_in_the_url() -> None:
    """``$`` also matches before a final newline, so "ArrayExpress\\n" passed the name
    check, was put in the path, and httpx raised ``InvalidURL`` before any request: an
    error that is none of the package's own. A name that fails the check falls back to
    the cross-collection search, as one with a slash already did. Positive control: the
    bare name still narrows the endpoint."""
    seen: list[httpx.Request] = []
    body = {"hits": [], "totalHits": 0}
    async with httpx.AsyncClient(transport=_answer(body, seen)) as c:
        await biostudies.search(c, "x", collection="ArrayExpress\n")
        await biostudies.search(c, "x", collection="ArrayExpress")
    assert [str(r.url).split("?")[0] for r in seen] == [
        biostudies.SEARCH,
        biostudies.COLLECTION_SEARCH.format(collection="ArrayExpress"),
    ]


@pytest.mark.asyncio
async def test_an_accession_with_a_newline_inside_is_refused_before_the_network() -> None:
    """resolve strips the id's ends; what is left must match in full. Positive control:
    a well-formed id with whitespace around it resolves."""
    from data_aggregator_mcp.errors import NotFoundError

    seen: list[httpx.Request] = []
    async with httpx.AsyncClient(transport=_answer({"accno": "E-X-1"}, seen)) as c:
        with pytest.raises(NotFoundError, match="malformed BioStudies id"):
            await biostudies.resolve(c, "biostudies:E-X-1\nE")
        assert not seen
        assert (await biostudies.resolve(c, "biostudies: E-X-1\n")).id == "biostudies:E-X-1"
    assert len(seen) == 1


# --------------------------------------------------------------------------
# A count read from JSON is a non-negative int, and `true` is not one
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("size", "want"),
    [(True, None), (False, None), (-4, None), (0, 0), (123, 123)],
)
def test_a_file_size_is_a_non_negative_int(size: object, want: int | None) -> None:
    """``isinstance(True, int)`` holds, so a JSON ``true`` size read as 1 byte (and
    ``false`` as 0); a negative size was kept as given. Neither is a size."""
    files = biostudies._collect_files({"files": [{"path": "a.txt", "size": size}]}, "E-X-1")
    assert [(f.name, f.size) for f in files] == [("a.txt", want)]


@pytest.mark.parametrize(
    ("views", "want"),
    [(True, None), (-1, None), (0, Metrics(views=0)), (5, Metrics(views=5))],
)
def test_a_hits_views_are_a_non_negative_int(views: object, want: Metrics | None) -> None:
    assert biostudies._normalize_hit({"accession": "E-X-1", "views": views}).metrics == want


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("total", "want"),
    [(True, None), (-1, None), (0, 0), (1549, 1549)],
    ids=["true", "negative", "zero", "int"],
)
async def test_a_total_is_a_non_negative_int(total: object, want: int | None) -> None:
    """A ``true`` or negative ``totalHits`` is no total, so the page's length stands in
    (``None`` below), as it already did for a string or a float total. The page holds no
    hits, so a ``true`` read as 1 is not hidden by a page of one."""
    async with httpx.AsyncClient(transport=_answer({"hits": [], "totalHits": total})) as c:
        n, recs = await biostudies.search(c, "x", size=10)
    assert (n, recs) == (0 if want is None else want, [])


# --------------------------------------------------------------------------
# Cross-references: each accession once
# --------------------------------------------------------------------------


def test_a_cross_reference_repeated_or_naming_the_study_is_listed_once() -> None:
    """``accessions`` holds each value once, the study's own first: a GEO link given
    twice, or an ArrayExpress link naming the study itself, adds nothing. Positive
    control: a distinct ENA link is added. (Which of two different values of one type
    becomes the identifier is left to the owner: see the review's PR.)"""

    def link(url: str, kind: str) -> dict:
        return {"url": url, "attributes": [{"name": "Type", "value": kind}]}

    body = {
        "accno": "E-X-1",
        "section": {
            "links": [
                link("GSE1", "GEO"),
                [link("GSE1", "GEO"), link("E-X-1", "ArrayExpress")],
                link("PRJ1", "ENA"),
            ]
        },
    }
    r = biostudies._normalize_study(body)
    assert sorted(r.accessions) == ["E-X-1", "GSE1", "PRJ1"]
    assert r.accessions[0] == "E-X-1"
    assert r.identifiers == {"geo": "GSE1", "arrayexpress": "E-X-1", "ena": "PRJ1"}
