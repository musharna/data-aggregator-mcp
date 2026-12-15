"""Edge inputs to the omics adapter: what one odd summary, date or candidate does to the
rest of the answer.

Each test stubs ``_eutils`` (no network). The live summary shapes come from
``test_omics_answers.py`` (live 2026-10-02).
"""

from __future__ import annotations

import pytest

from data_aggregator_mcp import omics, pubmed
from data_aggregator_mcp.errors import UpstreamUnavailableError
from tests.test_omics_answers import _BIOPROJECT, _GDS, _SRA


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


# --- _NORMALIZERS, the table PubMed reads -----------------------------------------------


def test_every_normalizer_in_the_shared_table_refuses_as_upstream_trouble() -> None:
    """PubMed normalizes elinked summaries through ``omics._NORMALIZERS``, which held the
    bare normalizers: an unreadable summary escaped as the private ``_Unreadable``, not
    the ``UpstreamUnavailableError`` the same summary raises through search and resolve.
    Positive control: each live summary reads through the table."""
    bad = {
        "gds": {**_GDS, "accession": ["GDS6063"]},
        "sra": {**_SRA, "expxml": "<Summary/>"},
        "bioproject": {**_BIOPROJECT, "project_acc": ""},
    }
    live = {"gds": _GDS, "sra": _SRA, "bioproject": _BIOPROJECT}
    for db, doc in bad.items():
        with pytest.raises(UpstreamUnavailableError, match=rf"NCBI esummary \({db}\) answered"):
            omics._NORMALIZERS[db](doc)
        assert omics._NORMALIZERS[db](live[db]) == omics._normalize(db, live[db])


async def test_pubmed_elink_refuses_an_unreadable_linked_summary_by_name(monkeypatch) -> None:
    """The caller's view: a paper whose elinked SRA summary cannot be read raised the
    private ``_Unreadable`` out of ``pubmed._links_via_elink``. Positive control: a
    readable link becomes the id the omics adapter resolves."""
    ncbi = _NCBI(monkeypatch, {}, {_SRA["uid"]: _SRA})

    async def sra_only(client, *, dbfrom, db, ids):
        return [_SRA["uid"]] if db == "sra" else []

    monkeypatch.setattr(pubmed._eutils, "elink", sra_only)
    monkeypatch.setattr(pubmed._eutils, "esummary", ncbi._esummary)
    links, cut = await pubmed._links_via_elink(None, "1")
    assert [link.target_id for link in links] == ["sra:SRX35511800"]
    assert cut is None
    ncbi.docs[_SRA["uid"]] = {**_SRA, "expxml": "<Summary/>"}
    with pytest.raises(UpstreamUnavailableError, match=r"uid '47143239': expxml names no"):
        await pubmed._links_via_elink(None, "1")
