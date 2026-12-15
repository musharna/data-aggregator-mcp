"""Edge inputs to the omics adapter: what one odd summary, date or candidate does to the
rest of the answer.

Each test stubs ``_eutils`` (no network). The live summary shapes come from
``test_omics_answers.py`` (live 2026-10-02).
"""

from __future__ import annotations

from data_aggregator_mcp import omics
from tests.test_omics_answers import _GDS


class _NCBI:
    """esearch finds ``found[db]`` (uids); esummary answers each uid from ``docs``; elink
    answers ``links``. Every call is recorded."""

    def __init__(
        self,
        monkeypatch,
        found: dict[str, list[str]],
        docs: dict[str, dict],
        *,
        links: list[str] | None = None,
        count: int | None = None,
    ):
        self.found = found
        self.docs = docs
        self.links = links or []
        self.count = count
        self.calls: list[tuple] = []
        monkeypatch.setattr(omics._eutils, "esearch", self._esearch)
        monkeypatch.setattr(omics._eutils, "esummary", self._esummary)
        monkeypatch.setattr(omics._eutils, "elink", self._elink)

    async def _esearch(self, client, db, term, *, retmax, retstart=0):
        self.calls.append(("esearch", db, term))
        uids = self.found.get(db, [])[:retmax]
        return (len(uids) if self.count is None else self.count), uids

    async def _esummary(self, client, db, ids):
        self.calls.append(("esummary", db, tuple(ids)))
        return [self.docs[u] for u in ids if u in self.docs]

    async def _elink(self, client, *, dbfrom, db, ids):
        self.calls.append(("elink", dbfrom, db, tuple(ids)))
        return list(self.links)


# --- _year_from -------------------------------------------------------------------------


def test_a_date_led_by_digits_int_cannot_read_has_no_year() -> None:
    """``str.isdigit`` is true of superscript digits, which ``int`` refuses, so a date such
    as ``"²⁰²⁶/01/01"`` escaped every normalizer (and PubMed/OpenAIRE, which share
    ``_year_from``) as a bare ``ValueError``. Positive control: ASCII dates, and decimal
    digits of other scripts (which ``int`` reads), still give their year."""
    for text in ("²⁰²⁶/01/01", "¹⁹⁹⁹", "2²⁰⁶", "①②③④"):
        assert omics._year_from(text) is None, text
    assert omics._year_from("2026/01/01") == 2026
    assert omics._year_from("２０２６") == 2026  # fullwidth digits are decimal
    assert omics._year_from("٢٠٢٦") == 2026  # Arabic-Indic digits are decimal


async def test_a_summary_dated_in_superscript_digits_reads_without_a_year(monkeypatch) -> None:
    """Through the whole search path, not only the helper: the record is listed, its year
    unknown. Positive control: the same summary with an ASCII date carries its year."""
    _NCBI(monkeypatch, {"gds": ["6063"]}, {"6063": {**_GDS, "pdat": "²⁰¹⁶/02/01"}})
    _total, recs = await omics.search_subsource(None, "geo", "q")
    assert [(r.id, r.year) for r in recs] == [("geo:GDS6063", None)]
    _NCBI(monkeypatch, {"gds": ["6063"]}, {"6063": _GDS})
    _total, recs = await omics.search_subsource(None, "geo", "q")
    assert [(r.id, r.year) for r in recs] == [("geo:GDS6063", 2016)]
