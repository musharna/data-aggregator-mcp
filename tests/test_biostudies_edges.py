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
