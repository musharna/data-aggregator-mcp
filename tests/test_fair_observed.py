"""Observed behaviour of the FAIR-score enricher (fair.assess), pinned exactly.

The indicator table is checked against Table 1 of the RDA FAIR Data Maturity Model
specification v1.0 (https://doi.org/10.15497/rda00050, Zenodo record 3909563),
copied here by hand from the PDF, not from the code.
"""

from __future__ import annotations

import pytest

from data_aggregator_mcp import fair
from data_aggregator_mcp.fair import ESSENTIAL, IMPORTANT, USEFUL
from data_aggregator_mcp.license_compat import normalize_spdx
from data_aggregator_mcp.models import Creator, FileEntry, FundingRef, Link, Taxon
from tests.test_fair import _bare, _gap_ids, _live_only, _rich

# Table 1 "FAIR data maturity model indicators" (pp. 11-12), all 41 rows.
RDA_V1_TABLE_1 = {
    "RDA-F1-01M": ESSENTIAL,
    "RDA-F1-01D": ESSENTIAL,
    "RDA-F1-02M": ESSENTIAL,
    "RDA-F1-02D": ESSENTIAL,
    "RDA-F2-01M": ESSENTIAL,
    "RDA-F3-01M": ESSENTIAL,
    "RDA-F4-01M": ESSENTIAL,
    "RDA-A1-01M": IMPORTANT,
    "RDA-A1-02M": ESSENTIAL,
    "RDA-A1-02D": ESSENTIAL,
    "RDA-A1-03M": ESSENTIAL,
    "RDA-A1-03D": ESSENTIAL,
    "RDA-A1-04M": ESSENTIAL,
    "RDA-A1-04D": ESSENTIAL,
    "RDA-A1-05D": IMPORTANT,
    "RDA-A1.1-01M": ESSENTIAL,
    "RDA-A1.1-01D": IMPORTANT,
    "RDA-A1.2-01D": USEFUL,
    "RDA-A2-01M": ESSENTIAL,
    "RDA-I1-01M": IMPORTANT,
    "RDA-I1-01D": IMPORTANT,
    "RDA-I1-02M": IMPORTANT,
    "RDA-I1-02D": IMPORTANT,
    "RDA-I2-01M": IMPORTANT,
    "RDA-I2-01D": USEFUL,
    "RDA-I3-01M": IMPORTANT,
    "RDA-I3-01D": USEFUL,
    "RDA-I3-02M": USEFUL,
    "RDA-I3-02D": USEFUL,
    "RDA-I3-03M": IMPORTANT,
    "RDA-I3-04M": USEFUL,
    "RDA-R1-01M": ESSENTIAL,
    "RDA-R1.1-01M": ESSENTIAL,
    "RDA-R1.1-02M": IMPORTANT,
    "RDA-R1.1-03M": IMPORTANT,
    "RDA-R1.2-01M": IMPORTANT,
    "RDA-R1.2-02M": USEFUL,
    "RDA-R1.3-01M": ESSENTIAL,
    "RDA-R1.3-01D": ESSENTIAL,
    "RDA-R1.3-02M": ESSENTIAL,
    "RDA-R1.3-02D": IMPORTANT,
}

_DIM_LETTER = {"findable": "F", "accessible": "A", "interoperable": "I", "reusable": "R"}


def _ids(r) -> set[str]:
    return _gap_ids(fair.assess(r))


def _fails(r, family: str) -> bool:
    """True when an indicator of ``family`` (e.g. ``"R1.3"``) is a gap. Behaviour tests
    match the family, not the M/D id, which test_indicators_carry_the_v1_ids_and_priorities
    pins on its own."""
    return any(i.startswith(f"RDA-{family}-") for i in _ids(r))


# --- the indicator table is the specification's ------------------------------


def test_priority_weights():
    assert (ESSENTIAL, IMPORTANT, USEFUL) == (3, 2, 1)


def test_indicators_carry_the_v1_ids_and_priorities():
    assert len(RDA_V1_TABLE_1) == 41
    table = [(i.dim, i.rda_id, i.weight) for i in fair.INDICATORS]
    assert table == [
        ("findable", "RDA-F1-01D", ESSENTIAL),
        ("findable", "RDA-F2-01M", ESSENTIAL),
        ("findable", "RDA-F3-01M", ESSENTIAL),
        ("findable", "RDA-F4-01M", ESSENTIAL),
        ("accessible", "RDA-A1-01M", IMPORTANT),
        ("accessible", "RDA-A1.1-01D", IMPORTANT),
        ("accessible", "RDA-A2-01M", ESSENTIAL),
        ("interoperable", "RDA-I1-01D", IMPORTANT),
        ("interoperable", "RDA-I2-01M", IMPORTANT),
        ("interoperable", "RDA-I3-01M", IMPORTANT),
        ("reusable", "RDA-R1.1-01M", ESSENTIAL),
        ("reusable", "RDA-R1.1-03M", IMPORTANT),
        ("reusable", "RDA-R1.2-01M", IMPORTANT),
        ("reusable", "RDA-R1.3-01D", ESSENTIAL),
    ]
    for ind in fair.INDICATORS:
        assert RDA_V1_TABLE_1[ind.rda_id] == ind.weight, ind.rda_id
        assert ind.rda_id.startswith("RDA-" + _DIM_LETTER[ind.dim]), ind.rda_id
        assert ind.gap.endswith(f"({ind.rda_id})"), ind.gap


def test_every_dimension_has_indicators():
    assert {i.dim for i in fair.INDICATORS} == set(_DIM_LETTER)


# --- exact assessments of representative records -----------------------------


def test_bare_record_exact_assessment():
    fa = fair.assess(_bare())
    # F: F4 (3) of 12 = 25; A: A2 (3) of 7 = 43; I: 0 of 6; R: 0 of 10; mean 17.
    assert fa.model_dump() == {
        "score": 17,
        "findable": 25,
        "accessible": 43,
        "interoperable": 0,
        "reusable": 0,
        "assessed": 14,
        "gaps": [
            "no DOI/persistent identifier (RDA-F1-01D)",
            "sparse metadata: needs description + creators/subjects (RDA-F2-01M)",
            "metadata exposes no resolvable data identifier (RDA-F3-01M)",
            "no resolvable identifier or download URL (RDA-A1-01M)",
            "no DOI or download URL over a free protocol (http/https/ftp) (RDA-A1.1-01D)",
            "no machine-readable file formats declared (RDA-I1-01D)",
            "no controlled-vocabulary terms (taxa/subjects) (RDA-I2-01M)",
            "no qualified links to related records (RDA-I3-01M)",
            "no reuse licence (RDA-R1.1-01M)",
            "no machine-readable licence id (RDA-R1.1-03M)",
            "thin provenance: needs creators + (funding/dateModified/relations) (RDA-R1.2-01M)",
            "no recognised community-standard format (RDA-R1.3-01D)",
        ],
    }


def test_rich_record_exact_assessment():
    assert fair.assess(_rich()).model_dump() == {
        "score": 100,
        "findable": 100,
        "accessible": 100,
        "interoperable": 100,
        "reusable": 100,
        "assessed": 14,
        "gaps": [],
    }


def test_zenodo_fastq_deposit_exact_assessment():
    """Shaped like live zenodo:7307258: a DOI, one creator, a CC-BY licence and one
    FASTQ file with no MIME type, no subjects, links, funding or modified date."""
    r = _bare().model_copy(
        update={
            "id": "zenodo:7307258",
            "source": "zenodo",
            "description": "HG006 reads",
            "creators": [Creator(name="A")],
            "doi": "10.5281/zenodo.7307258",
            "license": "cc-by-4.0",
            "files": [FileEntry(name="HG006_Father.R1.fastq.gz", url="https://zenodo.org/f")],
        }
    )
    fa = fair.assess(r)
    # R: R1.1-01M 3 + R1.1-03M 2 + R1.3-01D 3 = 8 of 10; mean(100, 100, 0, 80) = 70.
    assert (fa.score, fa.findable, fa.accessible, fa.interoperable, fa.reusable) == (
        70,
        100,
        100,
        0,
        80,
    )
    assert fa.gaps == [
        "no machine-readable file formats declared (RDA-I1-01D)",
        "no controlled-vocabulary terms (taxa/subjects) (RDA-I2-01M)",
        "no qualified links to related records (RDA-I3-01M)",
        "thin provenance: needs creators + (funding/dateModified/relations) (RDA-R1.2-01M)",
    ]


# --- defects: what each indicator is credited on ------------------------------


def test_r12_source_is_not_provenance():
    # Every record names the adapter that served it; that is not provenance.
    thin = _bare().model_copy(update={"creators": [Creator(name="A")], "source": "zenodo"})
    assert "RDA-R1.2-01M" in _ids(thin)
    for extra in (
        {"funding": [FundingRef(funder="NIH")]},
        {"last_updated": "2024-01-01"},
        {"links": [Link(rel="is_supplement_to", target_id="doi:10.1/x")]},
    ):
        assert "RDA-R1.2-01M" not in _ids(thin.model_copy(update=extra)), extra
    # Creators are required whatever else is present.
    no_creators = _rich().model_copy(update={"creators": []})
    assert "RDA-R1.2-01M" in _ids(no_creators)


@pytest.mark.parametrize(
    ("name", "standard"),
    [
        ("HG006_Father.R1.fastq.gz", True),
        ("counts.tsv.gz", True),
        ("calls.vcf.bz2", True),
        ("tracks.bed.xz", True),
        ("table.CSV.ZST", True),
        ("reads.fastq", True),
        ("blob.bin.gz", False),
        ("bundle.tar.gz", False),
        ("table.csv.zip", False),
        ("blob.gz", False),
        ("table.csv.gz.bak", False),
    ],
)
def test_r13_reads_the_format_under_a_compression_suffix(name, standard):
    r = _bare().model_copy(update={"files": [FileEntry(name=name, url="https://e/d")]})
    assert (not _fails(r, "R1.3")) is standard


@pytest.mark.parametrize(
    ("url", "free"),
    [
        ("https://e.org/d", True),
        ("http://www.oig.doc.gov/Pages/U.S.-Census-Bureau.aspx", True),
        ("ftp://ftp.ncbi.nlm.nih.gov/geo/x.gz", True),
        ("HTTPS://E.ORG/D", True),
        ("s3://bucket/d", False),
        ("globus://endpoint/d", False),
        ("file:///tmp/d", False),
    ],
)
def test_a11_http_and_ftp_are_free_protocols(url, free):
    r = _bare().model_copy(update={"files": [FileEntry(name="d", url=url)]})
    assert not _fails(r, "A1")  # a URL is there whatever its scheme
    assert (not _fails(r, "A1.1")) is free


def test_a11_doi_alone_is_a_free_protocol():
    assert not _fails(_bare().model_copy(update={"doi": "10.1/x"}), "A1.1")
    url_less = _bare().model_copy(update={"files": [FileEntry(name="d")]})
    assert _fails(url_less, "A1.1")


def test_r11_03_gap_does_not_call_a_missing_licence_free_text():
    gap = "no machine-readable licence id (RDA-R1.1-03M)"
    assert gap in fair.assess(_bare()).gaps
    assert gap in fair.assess(_bare().model_copy(update={"license": "see LICENSE.txt"})).gaps
    assert gap not in fair.assess(_bare().model_copy(update={"license": "MIT"})).gaps


# --- each predicate's alternatives, one at a time -----------------------------


def test_f1_doi_from_either_field():
    assert not _fails(_bare().model_copy(update={"doi": "10.1/x"}), "F1")
    assert not _fails(_bare().model_copy(update={"identifiers": {"doi": "10.1/x"}}), "F1")
    assert _fails(_bare().model_copy(update={"identifiers": {"pmid": "123"}}), "F1")
    assert _fails(_bare(), "F1")


def test_f2_needs_title_description_and_creators_or_subjects():
    described = _bare().model_copy(update={"description": "d"})
    assert not _fails(described.model_copy(update={"creators": [Creator(name="A")]}), "F2")
    assert not _fails(described.model_copy(update={"subjects": ["soil"]}), "F2")
    assert _fails(described, "F2")
    full = described.model_copy(update={"subjects": ["soil"]})
    assert _fails(full.model_copy(update={"title": ""}), "F2")
    assert _fails(full.model_copy(update={"description": ""}), "F2")


def test_i2_taxa_or_subjects():
    assert not _fails(_bare().model_copy(update={"taxa": [Taxon(taxid=9606, name="H")]}), "I2")
    assert not _fails(_bare().model_copy(update={"subjects": ["soil"]}), "I2")
    assert _fails(_bare(), "I2")


@pytest.mark.parametrize(
    ("lic", "machine"),
    [
        # A licence URL or phrase, recognised by the phrase alone (too long, spaced, or
        # carrying no family token or version for the compact-id rule).
        ("https://creativecommons.org/licenses/by/4.0/", True),
        ("Public Domain", True),
        ("https://spdx.org/licenses/Zed.html", True),
        # A family token, whole.
        ("gpl", True),
        ("cc-zero", True),
        ("  MIT  ", True),
        # A compact SPDX-shaped id: no space, at most 40 characters, and a hyphen or a digit.
        ("Info-ZIP", True),
        ("X11", True),
        ("a" * 38 + "-1", True),
        ("a" * 39 + "-1", False),
        ("Public", False),
        ("unknown", False),
        ("", False),
        (None, False),
    ],
)
def test_machine_readable_licence(lic, machine):
    assert fair._machine_readable_license(lic) is machine
    assert ("RDA-R1.1-03M" in _ids(_bare().model_copy(update={"license": lic}))) is not machine


# --- defects: R1.1-03M against the product's own licence reader ----------------


@pytest.mark.parametrize(
    ("lic", "spdx"),
    [
        # DataCite's rights *name*, which the datacite adapter keeps when a rights entry
        # has no rightsIdentifier; Kaggle keeps a licence name it has no id for.
        ("Creative Commons Attribution 4.0 International", "CC-BY-4.0"),
        ("Creative Commons Attribution-NonCommercial 4.0 International", "CC-BY-NC-4.0"),
        ("Open Government Licence v3.0", "OGL-UK-3.0"),
    ],
)
def test_r11_03_credits_a_licence_license_compat_reads_an_id_from(lic, spdx):
    # resolve(use=...) reports this record's licence as an SPDX id; the FAIR gap
    # must not say on the same record that it has no machine-readable licence id.
    assert normalize_spdx(lic) == spdx
    assert fair._machine_readable_license(lic) is True
    assert "RDA-R1.1-03M" not in _ids(_bare().model_copy(update={"license": lic}))
    # Positive control: free prose of the same length is still a gap.
    assert "RDA-R1.1-03M" in _ids(_bare().model_copy(update={"license": "Contact the authors"}))


@pytest.mark.parametrize(
    ("lic", "machine"),
    [
        ("Released under MIT.", True),
        ("Licensed under the GPL.", True),
        ("GPL+", True),
        ("Released under MIT", True),
        ("Released under the licence.", False),
    ],
)
def test_r11_03_reads_a_family_token_before_sentence_punctuation(lic, machine):
    # "." and "+" stay inside a token for "4.0" and "GPL-2.0+", so a family name ending
    # a sentence was the token "mit." and was not read as MIT.
    assert fair._machine_readable_license(lic) is machine


@pytest.mark.parametrize(
    ("lic", "machine"),
    [
        # The licence host sitting in someone else's path, query or subdomain: the
        # CHANGELOG says a hostile rightsUri of this shape no longer feeds the FAIR score.
        ("http://evil.example.com/creativecommons.org/licenses/by-x/four/", False),
        ("https://evil.example.com/?u=creativecommons.org/licenses/by/four/", False),
        ("https://creativecommons.org.evil.example.com/licenses/by/four/", False),
        ("http://evil.example.com/spdx.org/licenses/Zed.html", False),
        ("I have not put this on creativecommons at all", False),
        # Positive controls: the real hosts, with and without a scheme or a subdomain.
        ("https://creativecommons.org/publicdomain/mark/1.0/", True),
        ("https://www.creativecommons.org/licenses/by/4.0/", True),
        ("spdx.org/licenses/Zed.html", True),
        ("https://spdx.org/licenses/Zed.html", True),
    ],
)
def test_r11_03_reads_a_licence_url_by_its_host(lic, machine):
    assert fair._machine_readable_license(lic) is machine


# --- defects: blank text is not metadata ---------------------------------------


@pytest.mark.parametrize("blank", [" ", "\t\n", " ", "　 "])
def test_r11_01_blank_licence_is_no_licence(blank):
    ids = _ids(_bare().model_copy(update={"license": blank}))
    assert "RDA-R1.1-01M" in ids
    assert "RDA-R1.1-03M" in ids
    # Positive control: any non-blank licence text is a licence, padded or not.
    ids = _ids(_bare().model_copy(update={"license": " see LICENSE.txt "}))
    assert "RDA-R1.1-01M" not in ids


@pytest.mark.parametrize("field", ["title", "description"])
@pytest.mark.parametrize("blank", [" ", "\n\t", " "])
def test_f2_blank_title_or_description_is_sparse(field, blank):
    full = _bare().model_copy(update={"description": "d", "subjects": ["soil"]})
    assert not _fails(full, "F2")  # positive control
    assert _fails(full.model_copy(update={field: blank}), "F2")


_CREATED = _bare().model_copy(update={"creators": [Creator(name="A")]})


@pytest.mark.parametrize(
    ("indicator", "with_value"),
    [
        ("RDA-F1-01D", lambda v: _bare().model_copy(update={"doi": v})),
        ("RDA-F1-01D", lambda v: _bare().model_copy(update={"identifiers": {"doi": v}})),
        ("RDA-F2-01M", lambda v: _bare().model_copy(update={"description": "d", "subjects": [v]})),
        ("RDA-F3-01M", lambda v: _bare().model_copy(update={"doi": v})),
        ("RDA-F3-01M", lambda v: _bare().model_copy(update={"accessions": [v]})),
        ("RDA-F3-01M", lambda v: _bare().model_copy(update={"identifiers": {"pmid": v}})),
        (
            "RDA-A1-01M",
            lambda v: _bare().model_copy(update={"files": [FileEntry(name="d", url=v)]}),
        ),
        ("RDA-A1.1-01D", lambda v: _bare().model_copy(update={"doi": v})),
        (
            "RDA-I1-01D",
            lambda v: _bare().model_copy(update={"files": [FileEntry(name="d", mime=v)]}),
        ),
        ("RDA-I2-01M", lambda v: _bare().model_copy(update={"subjects": [v]})),
        ("RDA-R1.2-01M", lambda v: _CREATED.model_copy(update={"last_updated": v})),
        ("RDA-R1.3-01D", lambda v: _bare().model_copy(update={"accessions": [v]})),
    ],
)
@pytest.mark.parametrize("blank", [" ", "\t\n", " "])
def test_blank_text_does_not_pass_an_indicator(indicator, with_value, blank):
    # Positive control: a real value in the same field passes the indicator.
    assert indicator not in _ids(with_value("https://e.org/10.1/x"))
    assert indicator in _ids(with_value(blank))


# --- live: records whose shape the defects were found on ----------------------


@_live_only
@pytest.mark.asyncio
async def test_live_records_are_credited_for_what_they_hold():
    """A Zenodo deposit of one ``.fastq.gz`` (no accessions) and a data.gov record
    whose only download URL is ``http://`` (no DOI), as the adapters return them."""
    import httpx

    from data_aggregator_mcp import router

    async with httpx.AsyncClient(timeout=60) as c:
        fastq = await router.resolve(c, "zenodo:7307258")
        http_only = await router.resolve(c, "datagov:oversight-areas-u-s-census-bureau")

    assert not fastq.accessions
    assert any(f.name.endswith(".fastq.gz") for f in fastq.files)
    assert not _fails(fastq, "R1.3")
    # The adapter's own ``source`` does not stand in for provenance.
    assert fastq.source == "zenodo"
    stripped = fastq.model_copy(update={"funding": [], "last_updated": None, "links": []})
    assert fastq.creators
    assert "RDA-R1.2-01M" in _ids(stripped)

    assert http_only.doi is None
    assert [f.url for f in http_only.files if f.url]
    assert not _fails(http_only, "A1.1")
