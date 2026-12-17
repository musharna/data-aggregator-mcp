"""Edge inputs to the omics adapter: what one odd summary, date or candidate does to the
rest of the answer.

Each test stubs ``_eutils`` (no network). The live summary shapes come from
``test_omics_answers.py`` (live 2026-10-02).
"""

from __future__ import annotations

import re

import pytest

from data_aggregator_mcp import omics, pubmed
from data_aggregator_mcp.errors import NotFoundError, UpstreamUnavailableError
from data_aggregator_mcp.models import FileEntry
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


async def _no_files(client, link):
    return []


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
    private ``_Unreadable`` out of ``pubmed._links_via_elink``. It is now left out of the
    links and named, by db and uid, in the note the function returns beside them (one bad
    link is that link's failure, not the paper's). Positive control: a readable link
    becomes the id the omics adapter resolves, with no note."""
    ncbi = _NCBI(monkeypatch, {}, {_SRA["uid"]: _SRA})

    async def sra_only(client, *, dbfrom, db, ids):
        return [_SRA["uid"]] if db == "sra" else []

    monkeypatch.setattr(pubmed._eutils, "elink", sra_only)
    monkeypatch.setattr(pubmed._eutils, "esummary", ncbi._esummary)
    links, cut, unreadable = await pubmed._links_via_elink(None, "1")
    assert [link.target_id for link in links] == ["sra:SRX35511800"]
    assert cut is None and unreadable is None
    ncbi.docs[_SRA["uid"]] = {**_SRA, "expxml": "<Summary/>"}
    links, cut, unreadable = await pubmed._links_via_elink(None, "1")
    assert links == [] and cut is None
    assert unreadable is not None
    assert re.search(r"\bsra\b.*uid '47143239': expxml names no", unreadable), unreadable


# --- resolve: one unreadable candidate --------------------------------------------------


def _gsm(uid: str, acc: str, **extra) -> dict:
    return {"uid": uid, "accession": acc, "title": acc, "ftplink": "", **extra}


async def test_resolve_is_not_sunk_by_an_unreadable_candidate_it_did_not_ask_for(
    monkeypatch,
) -> None:
    """An accession search returns related records too (a GSM's parent series comes
    first). All were normalized before the match was picked, so one unreadable sibling
    made the record that WAS readable and asked for fail to resolve. Positive control:
    with every candidate readable the same record resolves the same way."""
    monkeypatch.setattr(omics.geo, "supplementary_files", _no_files)
    parent = _gsm("200", "GSE9", taxon=["Homo sapiens"])  # wrong-typed: unreadable
    wanted = _gsm("300", "GSM1", taxon="Homo sapiens")
    _NCBI(monkeypatch, {"gds": ["200", "300"]}, {"200": parent, "300": wanted})
    got = await omics.resolve(None, "geo:GSM1")
    assert (got.id, got.organism) == ("geo:GSM1", ["Homo sapiens"])
    _NCBI(
        monkeypatch,
        {"gds": ["200", "300"]},
        {"200": {**parent, "taxon": "Homo sapiens"}, "300": wanted},
    )
    assert (await omics.resolve(None, "geo:GSM1")) == got


async def test_resolve_with_no_match_but_an_unreadable_candidate_is_upstream_trouble(
    monkeypatch,
) -> None:
    """The record asked for may be the one NCBI answered unreadably, so "not found" would
    be a guess: the unreadable summary is reported. Positive control: with every
    candidate readable and none the one asked for, the answer is ``NotFoundError``."""
    other = _gsm("200", "GSE9")
    _NCBI(monkeypatch, {"gds": ["200", "300"]}, {"200": other, "300": _gsm("300", ["GSM1"])})
    with pytest.raises(UpstreamUnavailableError, match=r"uid '300': accession is list"):
        await omics.resolve(None, "geo:GSM1")
    _NCBI(monkeypatch, {"gds": ["200"]}, {"200": other})
    with pytest.raises(NotFoundError, match=r"no omics record for 'GSM1' in geo$"):
        await omics.resolve(None, "geo:GSM1")


# --- resolve bioproject: one unreadable linked run --------------------------------------


def _srx(uid: str, acc: str) -> dict:
    return {**_SRA, "uid": uid, "expxml": f'<Experiment acc="{acc}"/>', "runs": ""}


async def test_one_unreadable_linked_run_does_not_sink_the_bioproject(monkeypatch) -> None:
    """Every SRA summary linked to a BioProject was normalized in one comprehension, so
    one unreadable run out of 100 failed the project's resolve. It is now left out and
    named in ``errors["links"]`` (which also keeps the record out of the resolve cache).
    Positive control: with every run readable there is no error and every link is kept."""
    docs = {
        _BIOPROJECT["uid"]: _BIOPROJECT,
        "11": _srx("11", "SRX11"),
        "12": {**_srx("12", "SRX12"), "expxml": "<Summary/>"},
        "13": _srx("13", "SRX13"),
    }
    _NCBI(monkeypatch, {"bioproject": [_BIOPROJECT["uid"]]}, docs, links=["11", "12", "13"])
    got = await omics.resolve(None, "bioproject:PRJNA1537786")
    assert [link.target_id for link in got.links] == ["sra:SRX11", "sra:SRX13"]
    assert got.errors == {
        "links": (
            "left out 1 of 3 linked SRA summaries NCBI answered unreadably: "
            "NCBI esummary (sra) answered an unreadable summary for uid '12': "
            "expxml names no Experiment accession"
        )
    }
    assert got.truncated == {}
    docs["12"] = _srx("12", "SRX12")
    got = await omics.resolve(None, "bioproject:PRJNA1537786")
    assert [link.target_id for link in got.links] == ["sra:SRX11", "sra:SRX12", "sra:SRX13"]
    assert got.errors == {}


async def test_every_linked_run_unreadable_names_the_count_and_the_first(monkeypatch) -> None:
    """When none of the linked summaries reads, the project still resolves with no links
    and the error says how many there were; only the first reason is quoted, so a capped
    list of 100 cannot fill the record."""
    docs = {_BIOPROJECT["uid"]: _BIOPROJECT}
    for n in range(5):
        docs[str(n)] = {**_srx(str(n), "x"), "expxml": "<Summary/>"}
    _NCBI(monkeypatch, {"bioproject": [_BIOPROJECT["uid"]]}, docs, links=[str(n) for n in range(5)])
    got = await omics.resolve(None, "bioproject:PRJNA1537786")
    assert got.links == []
    assert got.errors["links"] == (
        "left out 5 of 5 linked SRA summaries NCBI answered unreadably: "
        "NCBI esummary (sra) answered an unreadable summary for uid '0': "
        "expxml names no Experiment accession (and 4 more)"
    )


# --- resolve geo: the suppl/ listing ----------------------------------------------------


async def test_resolve_geo_attaches_the_listing_of_its_own_ftplink(monkeypatch) -> None:
    """The record's ``ftplink`` is what is listed, and the listing becomes ``files``.
    Positive control: an empty listing leaves ``files`` empty."""
    listed: list[str] = []
    suppl = [FileEntry(name="GDS6063_full.soft.gz", url=f"{_GDS['ftplink']}soft/x", size=9)]

    async def listing(client, link):
        listed.append(link)
        return suppl if link else []

    monkeypatch.setattr(omics.geo, "supplementary_files", listing)
    _NCBI(monkeypatch, {"gds": ["6063"]}, {"6063": _GDS})
    got = await omics.resolve(None, "geo:GDS6063")
    assert (got.id, got.files, listed) == ("geo:GDS6063", suppl, [_GDS["ftplink"]])
    _NCBI(monkeypatch, {"gds": ["6063"]}, {"6063": {**_GDS, "ftplink": ""}})
    assert (await omics.resolve(None, "geo:GDS6063")).files == []
