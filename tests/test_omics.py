from __future__ import annotations

import os

import httpx
import pytest
from pytest_httpx import HTTPXMock

from data_aggregator_mcp import omics
from data_aggregator_mcp.errors import NotFoundError


def _geo_doc() -> dict:
    return {
        "accession": "GSE332789",
        "title": "Arabidopsis PP2-A5 defense",
        "summary": "TIR-Lectin two-domain protein.",
        "taxon": "Arabidopsis thaliana",
        "gse": "332789",
        "pdat": "2026/05/26",
        "gdstype": "Expression profiling by high throughput sequencing",
        "bioproject": "PRJNA111",
    }


def test_normalize_geo_maps_core_fields() -> None:
    r = omics._normalize_geo(_geo_doc())
    assert r.id == "geo:GSE332789"
    assert r.source == "geo"
    assert r.kind == "study"
    assert r.title == "Arabidopsis PP2-A5 defense"
    assert r.description == "TIR-Lectin two-domain protein."
    assert r.organism == ["Arabidopsis thaliana"]
    assert r.year == 2026
    assert r.accessions == ["GSE332789"]
    assert r.files == []


_EXPXML = (
    "<Summary><Title>Control_2</Title></Summary>"
    '<Experiment acc="SRX33614706" name="Control_2"/>'
    '<Study acc="SRP703893" name="RNA-seq of Arabidopsis thaliana Treated with PSP3"/>'
    '<Organism taxid="3702" ScientificName="Arabidopsis thaliana"/>'
    "<Bioproject>PRJNA1468572</Bioproject>"
)
_RUNS = '<Run acc="SRR38843714" total_spots="1"/>'


def _sra_doc() -> dict:
    return {"expxml": _EXPXML, "runs": _RUNS, "createdate": "2026/05/01"}


def test_normalize_sra_parses_expxml_and_runs() -> None:
    r = omics._normalize_sra(_sra_doc())
    assert r.id == "sra:SRX33614706"
    assert r.source == "sra"
    assert r.kind == "sequencing_run"
    # Study name is the meaningful title; experiment "Control_2" is the fallback
    assert r.title == "RNA-seq of Arabidopsis thaliana Treated with PSP3"
    # the distinct experiment-level Summary/Title is preserved as description
    assert r.description == "Control_2"
    assert r.organism == ["Arabidopsis thaliana"]
    assert "SRX33614706" in r.accessions
    assert "SRR38843714" in r.accessions
    assert "SRP703893" in r.accessions
    assert "PRJNA1468572" in r.accessions
    assert r.files == []  # ENA manifest is attached at resolve, not normalize


def _bp_doc() -> dict:
    return {
        "project_acc": "PRJNA1468572",
        "project_title": "Arabidopsis transcriptome",
        "project_description": "Transcriptome of A. thaliana under stress.",
        "organism_name": "Arabidopsis thaliana",
        "registration_date": "2026/04/01",
    }


def test_normalize_bioproject_maps_core_fields() -> None:
    r = omics._normalize_bioproject(_bp_doc())
    assert r.id == "bioproject:PRJNA1468572"
    assert r.source == "bioproject"
    assert r.kind == "study"
    assert r.title == "Arabidopsis transcriptome"
    assert r.description == "Transcriptome of A. thaliana under stress."
    assert r.organism == ["Arabidopsis thaliana"]
    assert r.accessions == ["PRJNA1468572"]
    assert r.year == 2026
    assert r.files == []


async def test_search_fans_out_across_three_dbs(httpx_mock: HTTPXMock, monkeypatch) -> None:
    monkeypatch.delenv("NCBI_API_KEY", raising=False)
    # esearch for each db (one id each)
    for db, uid in [("gds", "1"), ("sra", "2"), ("bioproject", "3")]:
        httpx_mock.add_response(
            url=f"https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi?db={db}&term=arabidopsis&retmax=10&retmode=json",
            json={"esearchresult": {"count": "1", "idlist": [uid]}},
        )
    httpx_mock.add_response(
        url="https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esummary.fcgi?db=gds&id=1&version=2.0&retmode=json",
        json={
            "result": {
                "uids": ["1"],
                "1": {
                    "accession": "GSE1",
                    "title": "g",
                    "taxon": "Arabidopsis thaliana",
                    "pdat": "2024/01/01",
                },
            }
        },
    )
    httpx_mock.add_response(
        url="https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esummary.fcgi?db=sra&id=2&version=2.0&retmode=json",
        json={
            "result": {
                "uids": ["2"],
                "2": {
                    "expxml": '<Experiment acc="SRX9"/><Organism ScientificName="Arabidopsis thaliana"/>',
                    "runs": "",
                    "createdate": "2024/01/01",
                },
            }
        },
    )
    httpx_mock.add_response(
        url="https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esummary.fcgi?db=bioproject&id=3&version=2.0&retmode=json",
        json={
            "result": {
                "uids": ["3"],
                "3": {
                    "project_acc": "PRJNA9",
                    "project_title": "b",
                    "organism_name": "Arabidopsis thaliana",
                    "registration_date": "2024/01/01",
                },
            }
        },
    )
    async with httpx.AsyncClient() as client:
        total, results = await omics.search(client, "arabidopsis")
    assert total == 3
    ids = {r.id for r in results}
    assert ids == {"geo:GSE1", "sra:SRX9", "bioproject:PRJNA9"}


async def test_resolve_geo_by_accession(httpx_mock: HTTPXMock, monkeypatch) -> None:
    monkeypatch.delenv("NCBI_API_KEY", raising=False)
    httpx_mock.add_response(
        url="https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi?db=gds&term=GSE1[ACCN]+AND+gse[ETYP]&retmax=20&retmode=json",
        json={"esearchresult": {"count": "1", "idlist": ["1"]}},
    )
    httpx_mock.add_response(
        url="https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esummary.fcgi?db=gds&id=1&version=2.0&retmode=json",
        json={
            "result": {
                "uids": ["1"],
                "1": {"uid": "1", "accession": "GSE1", "title": "g", "pdat": "2024/01/01"},
            }
        },
    )
    async with httpx.AsyncClient() as client:
        r = await omics.resolve(client, "geo:GSE1")
    assert r.id == "geo:GSE1"
    assert r.files == []  # GEO discovery-only in Phase 3


async def test_resolve_sra_attaches_ena_manifest(httpx_mock: HTTPXMock, monkeypatch) -> None:
    monkeypatch.delenv("NCBI_API_KEY", raising=False)
    httpx_mock.add_response(
        url="https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi?db=sra&term=SRX9[ACCN]&retmax=20&retmode=json",
        json={"esearchresult": {"count": "1", "idlist": ["2"]}},
    )
    httpx_mock.add_response(
        url="https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esummary.fcgi?db=sra&id=2&version=2.0&retmode=json",
        json={
            "result": {
                "uids": ["2"],
                "2": {
                    "expxml": '<Experiment acc="SRX9"/>',
                    "runs": '<Run acc="SRR9"/>',
                    "createdate": "2024/01/01",
                },
            }
        },
    )
    httpx_mock.add_response(
        url="https://www.ebi.ac.uk/ena/portal/api/filereport?accession=SRX9&result=read_run&fields=run_accession,experiment_accession,study_accession,sample_accession,scientific_name,fastq_ftp,fastq_bytes,fastq_md5&format=json",
        json=[
            {
                "run_accession": "SRR9",
                "fastq_ftp": "ftp.sra.ebi.ac.uk/x/SRR9.fastq.gz",
                "fastq_bytes": "10",
                "fastq_md5": "0123456789abcdef0123456789abcdef",
            }
        ],
    )
    async with httpx.AsyncClient() as client:
        r = await omics.resolve(client, "sra:SRX9")
    assert r.id == "sra:SRX9"
    assert len(r.files) == 1
    assert r.files[0].url == "https://ftp.sra.ebi.ac.uk/x/SRR9.fastq.gz"


async def test_resolve_unknown_accession_raises(httpx_mock: HTTPXMock, monkeypatch) -> None:
    monkeypatch.delenv("NCBI_API_KEY", raising=False)
    httpx_mock.add_response(
        url="https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi?db=gds&term=GSE404[ACCN]+AND+gse[ETYP]&retmax=20&retmode=json",
        json={"esearchresult": {"count": "0", "idlist": []}},
    )
    async with httpx.AsyncClient() as client:
        with pytest.raises(NotFoundError, match="no omics record"):
            await omics.resolve(client, "geo:GSE404")


async def test_resolve_unroutable_prefix_raises() -> None:
    # an id whose prefix isn't an omics db must fail loud (no HTTP call made)
    async with httpx.AsyncClient() as client:
        with pytest.raises(NotFoundError, match="unroutable omics id"):
            await omics.resolve(client, "zenodo:123")


async def test_resolve_bioproject_attaches_sra_links(httpx_mock: HTTPXMock, monkeypatch) -> None:
    monkeypatch.delenv("NCBI_API_KEY", raising=False)
    eut = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
    # 1) esearch bioproject by accession
    httpx_mock.add_response(
        url=f"{eut}/esearch.fcgi?db=bioproject&term=PRJNA1[PRJA]&retmax=20&retmode=json",
        json={"esearchresult": {"count": "1", "idlist": ["111"]}},
    )
    # 2) esummary bioproject
    httpx_mock.add_response(
        url=f"{eut}/esummary.fcgi?db=bioproject&id=111&version=2.0&retmode=json",
        json={
            "result": {
                "uids": ["111"],
                "111": {"uid": "111", "project_acc": "PRJNA1", "project_title": "P"},
            }
        },
    )
    # 3) elink bioproject -> sra
    httpx_mock.add_response(
        url=f"{eut}/elink.fcgi?dbfrom=bioproject&db=sra&id=111&retmode=json",
        json={
            "linksets": [
                {"linksetdbs": [{"dbto": "sra", "linkname": "bioproject_sra", "links": ["222"]}]}
            ]
        },
    )
    # 4) esummary sra for the linked run
    httpx_mock.add_response(
        url=f"{eut}/esummary.fcgi?db=sra&id=222&version=2.0&retmode=json",
        json={
            "result": {
                "uids": ["222"],
                "222": {
                    "expxml": '<Experiment acc="SRX9"/><Summary><Title>r</Title></Summary>',
                    "runs": "",
                },
            }
        },
    )
    async with httpx.AsyncClient() as client:
        r = await omics.resolve(client, "bioproject:PRJNA1")
    assert r.files == []
    assert any(lnk.target_id == "sra:SRX9" and lnk.rel == "has_data" for lnk in r.links)


@pytest.mark.asyncio
async def test_search_offset_threads_retstart(monkeypatch) -> None:
    seen = []

    async def fake_esearch(client, db, term, *, retmax, retstart=0):
        seen.append((db, retstart))
        return 0, []

    monkeypatch.setattr(omics._eutils, "esearch", fake_esearch)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json={}))
    ) as client:
        await omics.search(client, "q", size=10, offset=30)
    assert all(rs == 30 for _, rs in seen)
    assert len(seen) == len(omics._DB)


LIVE = os.environ.get("DATA_AGGREGATOR_MCP_LIVE") == "1"
live_only = pytest.mark.skipif(not LIVE, reason="set DATA_AGGREGATOR_MCP_LIVE=1 to run")


@live_only
async def test_live_omics_search_spans_dbs() -> None:
    async with httpx.AsyncClient() as client:
        total, results = await omics.search(client, "arabidopsis RNA-seq", size=6)
    assert total >= 1
    assert {r.source for r in results} & {"geo", "sra", "bioproject"}
    assert all(r.id.split(":", 1)[0] in ("geo", "sra", "bioproject") for r in results)


@live_only
async def test_live_resolve_sra_has_ena_files() -> None:
    # SRX079566 is a stably ENA-mirrored experiment (runs SRR292241, SRR390728)
    async with httpx.AsyncClient() as client:
        r = await omics.resolve(client, "sra:SRX079566")
    assert r.id == "sra:SRX079566"
    assert r.files and all(f.url.startswith("https://") for f in r.files)


def test_accession_field_is_per_db_not_uniform():
    """NCBI's BioProject index has no ACCN field — `PRJNA231221[ACCN]` matched zero
    records, so every bioproject resolve raised NotFoundError while the identical syntax
    was correct for gds/sra. Pin the per-db mapping and its coverage."""
    from data_aggregator_mcp import omics

    assert omics._ACCESSION_FIELD == {"gds": "ACCN", "sra": "ACCN", "bioproject": "PRJA"}
    assert set(omics._ACCESSION_FIELD) == set(omics._DB.values()), "a db without a field"


async def test_resolve_uses_the_right_accession_field_per_prefix(monkeypatch):
    from data_aggregator_mcp import _eutils, omics

    seen: list[tuple[str, str]] = []

    async def fake_esearch(client, db, term, **kw):
        seen.append((db, term))
        return 0, []

    monkeypatch.setattr(_eutils, "esearch", fake_esearch)
    for rid in ("bioproject:PRJNA231221", "geo:GSE10072", "sra:SRX079566"):
        with pytest.raises(NotFoundError):  # stub returns no ids; we only want the term
            await omics.resolve(None, rid)
    assert seen == [
        ("bioproject", "PRJNA231221[PRJA]"),
        ("gds", "GSE10072[ACCN] AND gse[ETYP]"),
        ("sra", "SRX079566[ACCN]"),
    ]


async def test_bioproject_links_are_capped_and_logged(monkeypatch, caplog):
    """elink is unbounded: PRJNA231221 links 7,314 runs, which overflowed the esummary
    URL outright. Cap the list and say so — never silently."""
    from data_aggregator_mcp import _eutils, omics

    many = [str(i) for i in range(omics.MAX_LINKED_RUNS * 3)]
    asked: list[list[str]] = []

    async def fake_elink(client, *, dbfrom, db, ids):
        return many

    async def fake_esummary(client, db, ids):
        asked.append(ids)
        return []

    monkeypatch.setattr(_eutils, "elink", fake_elink)
    monkeypatch.setattr(_eutils, "esummary", fake_esummary)
    with caplog.at_level("WARNING"):
        _, note, error = await omics._bioproject_sra_links(None, "231221")
    assert error is None
    assert len(asked[0]) == omics.MAX_LINKED_RUNS
    assert "7314" in caplog.text or str(len(many)) in caplog.text
    assert note is not None and f"first {omics.MAX_LINKED_RUNS} of {len(many)}" in note


async def test_elink_returns_the_union_of_overlapping_linksets(httpx_mock: HTTPXMock, monkeypatch):
    """B-M3: NCBI answers bioproject->sra with two linksets, bioproject_sra and
    bioproject_sra_all, which carry the same runs (live PRJNA257197: 891 + 891). elink
    concatenated them, so every run was listed twice and the count doubled. It is the
    union now, in first-seen order. Positive control: a uid only one linkset has is kept."""
    from data_aggregator_mcp import _eutils

    monkeypatch.delenv("NCBI_API_KEY", raising=False)
    httpx_mock.add_response(
        url="https://eutils.ncbi.nlm.nih.gov/entrez/eutils/elink.fcgi"
        "?dbfrom=bioproject&db=sra&id=111&retmode=json",
        json={
            "linksets": [
                {
                    "linksetdbs": [
                        {"linkname": "bioproject_sra", "links": ["1", "2"]},
                        {"linkname": "bioproject_sra_all", "links": ["1", "2", "3"]},
                    ]
                }
            ]
        },
    )
    async with httpx.AsyncClient() as client:
        uids = await _eutils.elink(client, dbfrom="bioproject", db="sra", ids=["111"])
    assert uids == ["1", "2", "3"]


async def test_resolve_says_when_bioproject_links_are_capped(monkeypatch) -> None:
    """B-M3: past MAX_LINKED_RUNS the attached links are the first N runs, which the
    record said only on stderr — a caller read N links as the whole project. The record
    now says so in truncated["links"], with the true run count. Positive control: a
    project under the cap resolves with every run and no truncated entry."""
    from data_aggregator_mcp import _eutils

    runs = {"big": [str(i) for i in range(5)], "small": ["0", "1"]}
    monkeypatch.setattr(omics, "MAX_LINKED_RUNS", 3)

    async def fake_esearch(client, db, term, *, retmax, retstart=0):
        return 1, ["big" if "PRJNA2" in term else "small"]

    async def fake_esummary(client, db, ids):
        if db == "bioproject":
            acc = "PRJNA2" if ids == ["big"] else "PRJNA1"
            return [{"uid": ids[0], "project_acc": acc, "project_title": "P"}]
        return [{"expxml": f'<Experiment acc="SRX{u}"/>', "runs": ""} for u in ids]

    async def fake_elink(client, *, dbfrom, db, ids):
        return runs[ids[0]]

    monkeypatch.setattr(_eutils, "esearch", fake_esearch)
    monkeypatch.setattr(_eutils, "esummary", fake_esummary)
    monkeypatch.setattr(_eutils, "elink", fake_elink)
    big = await omics.resolve(None, "bioproject:PRJNA2")
    small = await omics.resolve(None, "bioproject:PRJNA1")
    assert [lnk.target_id for lnk in big.links] == ["sra:SRX0", "sra:SRX1", "sra:SRX2"]
    assert "first 3 of 5" in big.truncated["links"]
    assert [lnk.target_id for lnk in small.links] == ["sra:SRX0", "sra:SRX1"]
    assert small.truncated == {}


def _stub_eutils(monkeypatch, db_docs: dict[str, list[dict]]) -> list[tuple[str, str]]:
    """NCBI stub: esearch returns every doc's uid for ``db`` (ACCN matches related records,
    not just the named one); esummary returns those docs in idlist order."""
    from data_aggregator_mcp import _eutils

    terms: list[tuple[str, str]] = []

    async def fake_esearch(client, db, term, *, retmax, retstart=0):
        terms.append((db, term))
        uids = [d["uid"] for d in db_docs[db]][:retmax]
        return len(db_docs[db]), uids

    async def fake_esummary(client, db, ids):
        by_uid = {d["uid"]: d for d in db_docs[db]}
        return [by_uid[u] for u in ids]

    async def no_files(client, arg):
        return []

    monkeypatch.setattr(_eutils, "esearch", fake_esearch)
    monkeypatch.setattr(_eutils, "esummary", fake_esummary)
    monkeypatch.setattr(omics.geo, "supplementary_files", no_files)
    monkeypatch.setattr(omics.ena, "filereport", no_files)
    return terms


async def test_resolve_returns_the_named_accession_never_a_related_one(monkeypatch) -> None:
    """B-H1 (audit 2026-09-27): ``GSM613466[ACCN]`` matches the GSM *and* its parent
    GSE24974 (listed first), and ``GPL570[ACCN]`` matches ~184k series that use the
    platform. Resolve took docs[0], so geo:GSM613466 came back as geo:GSE24974 and
    search→resolve→fetch downloaded another record's files."""
    gse = {"uid": "200024974", "accession": "GSE24974", "title": "series", "ftplink": ""}
    gsm = {"uid": "300613466", "accession": "GSM613466", "title": "sample", "ftplink": ""}
    other = {"uid": "200330848", "accession": "GSE330848", "title": "unrelated", "ftplink": ""}
    terms = _stub_eutils(monkeypatch, {"gds": [gse, gsm]})
    r = await omics.resolve(None, "geo:GSM613466")
    assert r.id == "geo:GSM613466"
    assert r.title == "sample"
    # the query names the entry type the accession prefix denotes
    assert terms[-1] == ("gds", "GSM613466[ACCN] AND gsm[ETYP]")
    # positive control: the series resolves to itself, case-insensitively
    r = await omics.resolve(None, "geo:gse24974")
    assert r.id == "geo:GSE24974"
    assert terms[-1] == ("gds", "gse24974[ACCN] AND gse[ETYP]")

    # NCBI matched only other records (GPL570 → series on the platform): fail loud
    _stub_eutils(monkeypatch, {"gds": [other]})
    with pytest.raises(NotFoundError, match="GPL570"):
        await omics.resolve(None, "geo:GPL570")


async def test_resolve_sra_study_or_run_is_not_swapped_for_its_first_experiment(
    monkeypatch,
) -> None:
    """B-M1, same lines as B-H1: an SRP/SRR matches its experiments; resolve returned the
    first SRX's metadata while attaching ENA files for the whole study. A study or run
    is not an SRA record — name the experiment(s) that carry it instead."""

    def exp(uid: str, srx: str, srr: str) -> dict:
        return {
            "uid": uid,
            "expxml": f'<Experiment acc="{srx}"/><Study acc="SRP1" name="s"/>',
            "runs": f'<Run acc="{srr}"/>',
        }

    _stub_eutils(monkeypatch, {"sra": [exp("1", "SRX1", "SRR1"), exp("2", "SRX2", "SRR2")]})
    with pytest.raises(NotFoundError, match=r"sra:SRX1.*sra:SRX2"):
        await omics.resolve(None, "sra:SRP1")
    with pytest.raises(NotFoundError, match=r"sra:SRX2"):
        await omics.resolve(None, "sra:SRR2")
    # positive control: an experiment id resolves to that experiment, not the first hit
    r = await omics.resolve(None, "sra:SRX2")
    assert r.id == "sra:SRX2"


@live_only
async def test_live_geo_sample_and_platform_resolve_to_themselves() -> None:
    """B-H1 live: NCBI ranks the parent series first for ``GSM613466[ACCN]`` and a
    derived platform/series for ``GPL570[ACCN]`` — the resolved id must be the input."""
    async with httpx.AsyncClient() as client:
        for rid in ("geo:GSM613466", "geo:GPL570", "geo:GDS4879", "geo:GSE24974"):
            r = await omics.resolve(client, rid)
            assert r.id == rid
        with pytest.raises(NotFoundError, match="sra:SRX"):
            await omics.resolve(client, "sra:SRR292241")  # a run of SRX079566
