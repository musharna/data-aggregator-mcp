"""Golden outputs: the exact text, JSON-LD and messages the renderers produce.

Each expected value below was worked out by hand from the code path it pins (the
comments show the arithmetic where there is some), then checked against a run. A
test pins one representative input end to end and carries a positive control: the
legitimate path renders exactly, and the refusal or omission beside it is exact too.

The ``xfail(strict=True)`` tests reproduce bugs found while writing these goldens; each
reason names the defect. No test here touches the network: the one DOI request goes to
an ``httpx.MockTransport``.
"""

from __future__ import annotations

from datetime import UTC, datetime
from urllib.parse import unquote, urlsplit

import httpx
import pytest

from data_aggregator_mcp import (
    __version__,
    _ratelimit,
    citation,
    croissant,
    dossier,
    errors,
    fair,
    license_compat,
    relate,
    ro_crate,
    router,
    run_crate,
    server,
    sources,
    tool_specs,
)
from data_aggregator_mcp.models import (
    Creator,
    DataResource,
    FairAssessment,
    FileEntry,
    Link,
    SearchResult,
    TaxonExpansion,
    TrustSignals,
    compact,
)

NOW = datetime(2026, 10, 3, 21, 30, tzinfo=UTC)
RAN = "2026-10-03T21:30:00Z"

# A SICI DOI: legal, registered form, ends in '#'. Raw in a URL, the '#' starts a
# fragment and the URL names the DOI "...;2-" instead (tests/test_doi_in_urls.py).
SICI = "10.1002/(SICI)1097-4636(199706)35:4<477::AID-JBM8>3.0.CO;2-#"


@pytest.fixture(autouse=True)
def _no_ratelimit(monkeypatch) -> None:
    async def _noop(*a, **k):
        return None

    monkeypatch.setattr(_ratelimit, "acquire", _noop)


# --------------------------------------------------------------------------- citation


async def test_csl_json_of_a_record_without_a_doi_is_exact() -> None:
    r = DataResource(
        id="pdb:1BG2",
        source="pdb",
        kind="software",
        title="Kinesin motor",
        creators=[Creator(name="Kull, F.J."), Creator(name="Vale, R.D.")],
        year=1996,
    )
    # No DOI: render never touches the client, so None stands in for it. render returns
    # (citation, None) or (None, why there is none).
    out = await citation.render(None, r, "  CSL-JSON ")  # type: ignore[arg-type]
    assert out == (
        '{"id": "pdb:1BG2", "type": "software", "title": "Kinesin motor", '
        '"author": [{"literal": "Kull, F.J."}, {"literal": "Vale, R.D."}], '
        '"issued": {"date-parts": [[1996]]}}',
        None,
    )
    # A kind with no CSL mapping is a dataset; no creators, no year: no keys for them.
    bare = r.model_copy(update={"kind": "other", "creators": [], "year": None})
    assert await citation.render(None, bare, "csl-json") == (  # type: ignore[arg-type]
        '{"id": "pdb:1BG2", "type": "dataset", "title": "Kinesin motor"}',
        None,
    )
    # Refusals, with their reasons: every other format needs a DOI, and a blank format
    # is no format.
    assert await citation.render(None, r, "bibtex") == (  # type: ignore[arg-type]
        None,
        "format 'bibtex' needs a DOI; pdb:1BG2 has none",
    )
    assert await citation.render(None, r, "   ") == (  # type: ignore[arg-type]
        None,
        "cite names no format",
    )


async def test_doi_citation_sends_the_style_and_returns_the_stripped_text() -> None:
    seen: list[httpx.Request] = []
    answers = {
        "text/x-bibliography; style=apa": (
            "text/x-bibliography; charset=utf-8",
            "  Doe, J. (2020). T.\n",
        ),
        "application/x-research-info-systems": (
            "application/x-Research-Info-Systems",
            "TY  - DATA\nER  - \n",
        ),
        "application/x-bibtex": ("text/html; charset=utf-8", "<html>landing page</html>"),
    }

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        ctype, body = answers[req.headers["Accept"]]
        return httpx.Response(200, headers={"Content-Type": ctype}, text=body)

    r = DataResource(
        id="zenodo:7", source="zenodo", kind="dataset", title="T", doi="10.5281/zenodo.7"
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        apa = await citation.render(client, r, "APA")
        ris = await citation.render(client, r, "ris")
        bib = await citation.render(client, r, "bibtex")
    assert apa == ("Doe, J. (2020). T.", None)
    # The media type is read case-insensitively (KISTI's spelling) and the body stripped.
    assert ris == ("TY  - DATA\nER  -", None)
    # Refusal: an HTML landing page is no BibTeX, whatever its status, and says so.
    assert bib == (
        None,
        "doi.org has no 'bibtex' citation of 10.5281/zenodo.7 (zenodo:7); it answered 'text/html'",
    )
    assert [str(q.url) for q in seen] == ["https://doi.org/10.5281/zenodo.7"] * 3
    assert [q.headers["Accept"] for q in seen] == [
        "text/x-bibliography; style=apa",
        "application/x-research-info-systems",
        "application/x-bibtex",
    ]


# --------------------------------------------------------------------------- croissant


def test_croissant_of_a_full_record_is_exact() -> None:
    r = DataResource(
        id="zenodo:7",
        source="zenodo",
        kind="dataset",
        title="Leaf images",
        description="Photos of leaves.",
        doi="10.5281/zenodo.7",
        subjects=["botany", "images"],
        license="CC-BY-4.0",
        year=2023,
        last_updated="2023-05-01T10:00:00Z",
        creators=[
            Creator(name="Doe, Jane", orcid="0000-0002-1825-0097"),
            Creator(name="   "),  # a blank name is no creator
        ],
        links=[
            Link(rel="is_derived_from", target_id="10.5281/zenodo.6"),
            Link(rel="cites", target_id="10.1/cited"),  # not a derivation: left out
            Link(rel="is_version_of", target_id="GSE1"),  # not a DOI: kept verbatim
        ],
        citation="@misc{doe2023, title={Leaf images}}",
        files=[
            FileEntry(
                name="leaf 1.jpg",
                url="https://zenodo.org/f/leaf%201.jpg",
                mime="image/jpeg",
                size=2048,
                checksum="md5:abc",
            ),
            FileEntry(name="notes.txt", checksum="sha1:ff"),  # sha1 is no FileObject key
        ],
    )
    out = croissant.render(r)
    # The vocabulary itself, as a copy the caller may extend (#470).
    assert out["@context"] == croissant._CONTEXT
    assert out["@context"] is not croissant._CONTEXT
    assert {k: v for k, v in out.items() if k != "@context"} == {
        "@type": "Dataset",
        "conformsTo": "http://mlcommons.org/croissant/1.1",
        "name": "Leaf images",
        "description": "Photos of leaves.",
        "identifier": "https://doi.org/10.5281/zenodo.7",
        "keywords": ["botany", "images"],
        "license": "CC-BY-4.0",
        "usageInfo": "CC-BY-4.0",
        "datePublished": "2023",
        "dateModified": "2023-05-01T10:00:00Z",
        "creator": [{"@type": "Person", "name": "Doe, Jane"}],
        "prov:wasAttributedTo": [
            {"@type": "Person", "@id": "https://orcid.org/0000-0002-1825-0097", "name": "Doe, Jane"}
        ],
        "prov:wasDerivedFrom": [{"@id": "https://doi.org/10.5281/zenodo.6"}, {"@id": "GSE1"}],
        "publisher": {"@type": "Organization", "name": "Zenodo"},
        "citeAs": "@misc{doe2023, title={Leaf images}}",
        "distribution": [
            {
                "@type": "cr:FileObject",
                "@id": "leaf%201.jpg",
                "name": "leaf 1.jpg",
                "contentUrl": "https://zenodo.org/f/leaf%201.jpg",
                "encodingFormat": "image/jpeg",
                "contentSize": "2048 B",
                "md5": "abc",
            },
            {"@type": "cr:FileObject", "@id": "notes.txt", "name": "notes.txt"},
        ],
    }
    # Omission control: a bare record from a source with no display name says only
    # what it has, and a CSL text citation is not a citeAs.
    bare = DataResource(
        id="ngdc:1", source="ngdc", kind="dataset", title="t", citation="Doe (2023). t."
    )
    assert {k: v for k, v in croissant.render(bare).items() if k != "@context"} == {
        "@type": "Dataset",
        "conformsTo": "http://mlcommons.org/croissant/1.1",
        "name": "t",
        "publisher": {"@type": "Organization", "name": "ngdc"},
        "distribution": [],
    }


# --------------------------------------------------------------------------- DOI URLs


def _ro_crate_identifier(doi: str) -> str:
    r = DataResource(id="x:1", source="x", kind="dataset", title="t", doi=doi)
    return ro_crate.render(r, created=NOW)["@graph"][1]["identifier"]


def _croissant_identifier(doi: str) -> str:
    r = DataResource(id="x:1", source="x", kind="dataset", title="t", doi=doi)
    return croissant.render(r)["identifier"]


def _croissant_derived_from(doi: str) -> str:
    r = DataResource(
        id="x:1",
        source="x",
        kind="dataset",
        title="t",
        links=[Link(rel="is_derived_from", target_id=doi)],
    )
    return croissant.render(r)["prov:wasDerivedFrom"][0]["@id"]


def _run_crate_hit_identifier(doi: str) -> str:
    hit = DataResource(id="x:1", source="x", kind="dataset", title="t", doi=doi)
    result = SearchResult(query="q", total=1, count=1, results=[hit])
    graph = {e["@id"]: e for e in run_crate.render(result, now=NOW)["@graph"]}
    return graph["#hit-0"]["identifier"]


@pytest.mark.xfail(
    strict=True,
    reason="crate/Croissant doi.org URLs embed the DOI raw: a '#' in it names another DOI",
)
@pytest.mark.parametrize(
    "render",
    [
        _ro_crate_identifier,
        _croissant_identifier,
        _croissant_derived_from,
        _run_crate_hit_identifier,
    ],
    ids=lambda f: f.__name__.lstrip("_"),
)
def test_a_rendered_doi_url_names_the_whole_doi(render) -> None:
    # Positive control: an ordinary DOI is its doi.org URL, unchanged.
    assert render("10.5061/dryad.abc") == "https://doi.org/10.5061/dryad.abc"
    url = render(SICI)
    parts = urlsplit(url)
    # The DOI must be the URL's whole path; raw, the path stops at ";2-" and the '#'
    # becomes an (empty) fragment, so the link resolves a different DOI.
    assert unquote(parts.path) == "/" + SICI, url


# --------------------------------------------------------------------------- RO-Crate


@pytest.mark.xfail(
    strict=True,
    reason="ro_crate uses a URL-less file's raw name as its @id; '#'/space make it another IRI",
)
def test_a_url_less_file_is_an_encoded_relative_path() -> None:
    r = DataResource(
        id="dryad:1",
        source="dryad",
        kind="dataset",
        title="t",
        # Dryad lists a file with no self link with url "" (dryad._entry).
        files=[
            FileEntry(name="plain.csv", url=""),
            FileEntry(name="b.csv", url="https://x/b.csv"),
            FileEntry(name="my data#1.csv", url=""),
        ],
    )
    graph = ro_crate.render(r, created=NOW)["@graph"]
    ids = [part["@id"] for part in graph[1]["hasPart"]]
    # Positive control: a plain name and a URL are their own @id.
    assert ids[:2] == ["plain.csv", "https://x/b.csv"]
    assert [e["name"] for e in graph if e.get("@type") == "File"] == [
        "plain.csv",
        "b.csv",
        "my data#1.csv",
    ]
    # RO-Crate 1.1: a data entity's @id is a URI path; read as one, "my data#1.csv" is
    # the file "my data" with fragment "1.csv" (and a space is no IRI character).
    special = ids[2]
    assert urlsplit(special).fragment == "" and " " not in special, special
    assert unquote(special) == "my data#1.csv"


def test_ro_crate_of_a_record_with_no_year_no_description_and_odd_licence_is_exact() -> None:
    r = DataResource(
        id="datacite:10.1/abc",
        source="datacite",
        kind="dataset",
        title="T",
        doi="10.1/abc",
        license="Custom terms",
        creators=[Creator(name="A"), Creator(name="B", orcid="0000-0002-1825-0097")],
    )
    assert ro_crate.render(r, created=NOW) == {
        "@context": "https://w3id.org/ro/crate/1.1/context",
        "@graph": [
            {
                "@id": "ro-crate-metadata.json",
                "@type": "CreativeWork",
                "conformsTo": {"@id": "https://w3id.org/ro/crate/1.1"},
                "about": {"@id": "./"},
            },
            {
                "@id": "./",
                "@type": "Dataset",
                "name": "T",
                "description": (
                    "datacite record datacite:10.1/abc; the source gives no description."
                ),
                "datePublished": "2026-10-03",  # no year: the crate's own date
                "license": {"@id": "#license"},
                "identifier": "https://doi.org/10.1/abc",
                "author": [{"@id": "#author-0"}, {"@id": "https://orcid.org/0000-0002-1825-0097"}],
                "hasPart": [],
            },
            {
                "@id": "#license",
                "@type": "CreativeWork",
                "name": "Custom terms",
                "description": "Licence as datacite states it; not a recognised SPDX licence.",
            },
            {"@id": "#author-0", "@type": "Person", "name": "A"},
            {"@id": "https://orcid.org/0000-0002-1825-0097", "@type": "Person", "name": "B"},
        ],
    }
    # Control: a licence SPDX knows is its SPDX page, and no licence says so.
    spdx = ro_crate.render(r.model_copy(update={"license": "cc by 4.0"}), created=NOW)
    assert spdx["@graph"][2] == {
        "@id": "https://spdx.org/licenses/CC-BY-4.0",
        "@type": "CreativeWork",
        "name": "CC-BY-4.0",
    }
    none = ro_crate.render(r.model_copy(update={"license": None}), created=NOW)
    assert none["@graph"][2] == {
        "@id": "#license",
        "@type": "CreativeWork",
        "name": "No licence stated",
        "description": "datacite states no licence for this record; ask the source before reuse.",
    }


# --------------------------------------------------------------------------- dossier

AGENT = {
    "@id": "https://github.com/musharna/data-aggregator-mcp",
    "@type": "SoftwareApplication",
    "name": "data-aggregator-mcp",
    "version": __version__,
}


def _superseded_record() -> DataResource:
    return DataResource(
        id="datacite:10.1/abc",
        source="datacite",
        kind="dataset",
        title="T",
        doi="10.1/abc",
        license="Custom terms",
        is_latest=False,
        superseded_by="10.1/abd",
        identifiers={"pmid": "123"},
        accessions=["PRJNA1"],
        links=[Link(rel="is_previous_version_of", target_id="10.1/abd")],
        trust=TrustSignals(retracted=True, retraction_doi="10.1/retr", concern=None),
        fair=FairAssessment(
            score=50,
            findable=75,
            accessible=100,
            interoperable=0,
            reusable=25,
            assessed=14,
            gaps=["g"],
        ),
        last_updated="2025-02-03",
    )


def test_dossier_assessments_of_a_superseded_retracted_record_are_exact() -> None:
    results, pieces = dossier.assessment_entities(_superseded_record(), "")
    assert results == [
        {
            "@id": "#version-currency",
            "@type": "PropertyValue",
            "name": "version-currency",
            "value": "this record is superseded by a newer version: 10.1/abd",
            "is_latest": False,
            "superseded_by": "10.1/abd",
        },
        {
            "@id": "#licence",
            "@type": "PropertyValue",
            "name": "licence",
            "value": "stated licence 'Custom terms'; normalized SPDX: unrecognized",
            "license_raw": "Custom terms",
            "normalized_spdx": None,
        },
        {
            "@id": "#fair",
            "@type": "PropertyValue",
            "name": "FAIRness",
            "value": "FAIR score 50/100 (F=75 A=100 I=0 R=25); 14 indicators evaluated",
            "score": 50,
            "findable": 75,
            "accessible": 100,
            "interoperable": 0,
            "reusable": 25,
            "assessed": 14,
            "gaps": ["g"],
        },
        {
            "@id": "#retraction",
            "@type": "PropertyValue",
            "name": "retraction-status",
            "value": "RETRACTED: a retraction is on record (Crossref); retraction notice "
            "10.1/retr; expression-of-concern status unknown / not checked",
            "retracted": True,
            "concern": None,
            "retraction_doi": "10.1/retr",
        },
        {
            "@id": "#identifier-chain",
            "@type": "PropertyValue",
            "name": "source-identifier-chain",
            "value": "source repository datacite; canonical id datacite:10.1/abc; DOI 10.1/abc",
            "source": "datacite",
            "canonical_id": "datacite:10.1/abc",
            "doi": "10.1/abc",
            "identifiers": [{"@id": "#identifier-0"}],
            "accessions": ["PRJNA1"],
            "links": [{"@id": "#link-0"}],
        },
    ]
    assert pieces == [
        {"@id": "#identifier-0", "@type": "PropertyValue", "propertyID": "pmid", "value": "123"},
        {
            "@id": "#link-0",
            "@type": "PropertyValue",
            "name": "is_previous_version_of",
            "value": "10.1/abd",
        },
    ]
    # Honesty control: an unchecked or clean record is never reported as retracted,
    # and an absent signal is no entity at all.
    clean = _superseded_record().model_copy(
        update={"trust": TrustSignals(retracted=False, concern=True)}
    )
    assert dossier.assessment_entities(clean, "")[0][3]["value"] == (
        "no retraction on record (Crossref); an expression of concern is on record (Crossref)"
    )
    unknown = _superseded_record().model_copy(update={"trust": TrustSignals()})
    assert dossier.assessment_entities(unknown, "")[0][3]["value"] == (
        "retraction status unknown / not checked; "
        "expression-of-concern status unknown / not checked"
    )
    absent = _superseded_record().model_copy(
        update={"trust": None, "fair": None, "is_latest": None, "license": None}
    )
    assert [e["@id"] for e in dossier.assessment_entities(absent, "")[0]] == ["#identifier-chain"]


def test_dossier_links_the_assessment_from_the_root_exactly() -> None:
    crate = dossier.render(_superseded_record(), now=NOW)
    graph = crate["@graph"]
    assert crate["@context"] == ro_crate.context()
    root = graph[1]
    assert root["mentions"] == {"@id": "#provenance-assessment"}
    assert root["dateModified"] == "2025-02-03"
    assert AGENT in graph
    action = next(e for e in graph if e["@id"] == "#provenance-assessment")
    assert action == {
        "@id": "#provenance-assessment",
        "@type": "CreateAction",
        "name": "data-aggregator-mcp provenance assessment",
        "instrument": {"@id": "https://github.com/musharna/data-aggregator-mcp"},
        "object": {"@id": "./"},
        "result": [
            {"@id": "#version-currency"},
            {"@id": "#licence"},
            {"@id": "#fair"},
            {"@id": "#retraction"},
            {"@id": "#identifier-chain"},
        ],
        "endTime": RAN,
    }
    # The term definitions are exactly the ad hoc keys this graph uses, in TERMS order.
    defined = [e["rdfs:label"] for e in graph if e.get("@type") == "rdf:Property"]
    assert defined == [
        "is_latest", "superseded_by", "license_raw", "normalized_spdx", "score", "findable",
        "accessible", "interoperable", "reusable", "assessed", "gaps", "retracted", "concern",
        "retraction_doi", "source", "canonical_id", "doi", "identifiers", "accessions", "links",
    ]  # fmt: skip
    # Control: without a last_updated the root carries no dateModified.
    plain = dossier.render(_superseded_record().model_copy(update={"last_updated": None}), now=NOW)
    assert "dateModified" not in plain["@graph"][1]


# --------------------------------------------------------------------------- run crate


def test_run_crate_of_a_one_hit_search_is_exact() -> None:
    hit = DataResource(
        id="zenodo:9",
        source="zenodo",
        kind="dataset",
        title="Snow leopard scats",
        doi="10.5281/zenodo.9",
        license="CC-BY-4.0",
        is_latest=True,
    )
    result = SearchResult(
        query="snow leopard",
        total=12,
        count=1,
        results=[hit],
        errors={"zenodo/title": "ReadTimeout: ", "filters": "a note"},
        taxon_expansion=TaxonExpansion(
            input="snow leopard",
            taxid=29064,
            canonical_name="Panthera uncia",
            synonyms=["Uncia uncia"],
        ),
    )
    crate = run_crate.render(result, now=NOW)
    assert crate["@context"] == ro_crate.context()
    graph = crate["@graph"]
    # FAIR by hand: F = doi, data id, F4 pass, rich metadata fails -> 9/12 = 75;
    # A = 2+2+3 of 7 -> 100; I = nothing of 6 -> 0; R = licence 3 + machine id 2 of 10
    # -> 50; overall round((75+100+0+50)/4 = 56.25) = 56.
    gaps = [
        "sparse metadata: needs description + creators/subjects (RDA-F2-01M)",
        "no machine-readable file formats declared (RDA-I1-01D)",
        "no controlled-vocabulary terms (taxa/subjects) (RDA-I2-01M)",
        "no qualified links to related records (RDA-I3-01M)",
        "thin provenance: needs creators + (funding/dateModified/relations) (RDA-R1.2-01M)",
        "no recognised community-standard format (RDA-R1.3-01D)",
    ]
    expected_head = [
        {
            "@id": "ro-crate-metadata.json",
            "@type": "CreativeWork",
            "conformsTo": {"@id": "https://w3id.org/ro/crate/1.1"},
            "about": {"@id": "./"},
        },
        {
            "@id": "./",
            "@type": "Dataset",
            "name": "Search run: snow leopard",
            "description": "Provenance of a data-aggregator-mcp search for 'snow leopard': "
            "1 hits on this page, 12 reported in all.",
            "datePublished": RAN,
            "license": {"@id": "#license"},
            "mentions": {"@id": "#search-action"},
            "hasPart": [{"@id": "#hit-0"}],
        },
        {
            "@id": "#license",
            "@type": "CreativeWork",
            "name": "Each hit keeps its own licence",
            "description": "This crate describes records it does not license; each hit's "
            "licence assessment names the licence its source states.",
        },
        AGENT,
        {
            "@id": "#search-action",
            "@type": "CreateAction",
            "name": "data-aggregator-mcp search",
            "instrument": {"@id": "https://github.com/musharna/data-aggregator-mcp"},
            "object": {"@id": "./"},
            "query": "snow leopard",
            "result_count": 1,
            "total": 12,
            # zenodo from its hit and its failed title stream; "filters" is a run note.
            "sources_queried": ["zenodo"],
            "result": [{"@id": "#hit-0"}],
            "endTime": RAN,
            "ontology_expansions": [{"@id": "#expansion-taxon"}],
            "error": [{"@id": "#error-0"}, {"@id": "#error-1"}],
        },
        {
            "@id": "#expansion-taxon",
            "@type": "DefinedTerm",
            "name": "Panthera uncia",
            "termCode": 29064,
            "alternateName": ["Uncia uncia"],
            "axis": "taxon",
            "matched_input": "snow leopard",
        },
        {"@id": "#error-0", "@type": "PropertyValue", "name": "filters", "value": "a note"},
        {
            "@id": "#error-1",
            "@type": "PropertyValue",
            "name": "zenodo/title",
            "value": "ReadTimeout: ",
        },
        {
            "@id": "#hit-0",
            "@type": "Dataset",
            "name": "Snow leopard scats",
            "identifier": "https://doi.org/10.5281/zenodo.9",
            "mentions": [
                {"@id": "#hit-0-version-currency"},
                {"@id": "#hit-0-licence"},
                {"@id": "#hit-0-fair"},
                {"@id": "#hit-0-identifier-chain"},
            ],
            "license": "CC-BY-4.0",
        },
        {
            "@id": "#hit-0-version-currency",
            "@type": "PropertyValue",
            "name": "version-currency",
            "value": "this record is the latest known version",
            "is_latest": True,
        },
        {
            "@id": "#hit-0-licence",
            "@type": "PropertyValue",
            "name": "licence",
            "value": "stated licence 'CC-BY-4.0'; normalized SPDX: CC-BY-4.0",
            "license_raw": "CC-BY-4.0",
            "normalized_spdx": "CC-BY-4.0",
        },
        {
            "@id": "#hit-0-fair",
            "@type": "PropertyValue",
            "name": "FAIRness",
            "value": "FAIR score 56/100 (F=75 A=100 I=0 R=50); 14 indicators evaluated",
            "score": 56,
            "findable": 75,
            "accessible": 100,
            "interoperable": 0,
            "reusable": 50,
            "assessed": 14,
            "gaps": gaps,
        },
        {
            "@id": "#hit-0-identifier-chain",
            "@type": "PropertyValue",
            "name": "source-identifier-chain",
            "value": "source repository zenodo; canonical id zenodo:9; DOI 10.5281/zenodo.9",
            "source": "zenodo",
            "canonical_id": "zenodo:9",
            "doi": "10.5281/zenodo.9",
        },
    ]
    assert graph[: len(expected_head)] == expected_head
    assert [e["rdfs:label"] for e in graph[len(expected_head) :]] == [
        "is_latest", "license_raw", "normalized_spdx", "score", "findable", "accessible",
        "interoperable", "reusable", "assessed", "gaps", "source", "canonical_id", "doi",
        "result_count", "total", "sources_queried", "ontology_expansions", "axis",
        "matched_input",
    ]  # fmt: skip
    # Omission control: no expansion and no error is no block, never an empty one.
    quiet = run_crate.render(
        result.model_copy(update={"errors": {}, "taxon_expansion": None}), now=NOW
    )
    action = next(e for e in quiet["@graph"] if e["@id"] == "#search-action")
    assert "ontology_expansions" not in action and "error" not in action


@pytest.mark.xfail(
    strict=True,
    reason="a failed '<adapter>/<sub>/plurals' stream's source is left out of sources_queried",
)
def test_a_failed_plural_stream_counts_its_source_as_queried() -> None:
    result = SearchResult(
        query="snow leopard",
        total=0,
        count=0,
        errors={
            "omics/geo": "ReadTimeout: ",
            "omics/sra/plurals": "HTTPStatusError: 503",
        },
    )
    crate = run_crate.render(result, now=NOW)
    graph = {e["@id"]: e for e in crate["@graph"]}
    # The error itself is disclosed either way.
    assert graph["#error-1"]["name"] == "omics/sra/plurals"
    # Positive control: the failed main stream of a sub-source is that sub-source.
    assert "geo" in graph["#search-action"]["sources_queried"]
    # The plural stream of SRA was sent to SRA and failed there.
    assert graph["#search-action"]["sources_queried"] == ["geo", "sra"]


@pytest.mark.xfail(
    strict=True,
    reason="run_crate._failed_source is None for each omics '<sub>/plurals' router stream",
)
def test_every_stream_of_a_real_plural_search_names_a_source() -> None:
    streams = router._source_streams(
        None,  # type: ignore[arg-type]  # the calls are only built, never awaited
        sources.ADAPTERS,
        expanded="snow leopard",
        plain="snow leopard",
        filters={},
        pushdown=False,
        plurals=True,
        title_tier=True,
        deposit_tier=True,
        plural_streams=True,  # what a fresh search sends (router.search)
        any_words=True,
    )
    named = {s.label: run_crate._failed_source(s.label) for s in streams}
    # Positive control: the streams the existing drift guard covers.
    assert named["omics/sra"] == "sra"
    assert named["datacite/deposits"] == "datacite"
    assert {k: v for k, v in named.items() if v is None} == {}


# --------------------------------------------------------------------------- licence


@pytest.mark.parametrize(
    ("licence", "use", "verdict", "spdx", "reason"),
    [
        (
            "MIT",
            "commercial",
            "ALLOW",
            "MIT",
            "MIT grants the permission(s) required for commercial: commercial-use",
        ),
        (
            "https://creativecommons.org/licenses/by-nc/4.0/",
            "ml-training",
            "DENY",
            "CC-BY-NC-4.0",
            "CC-BY-NC-4.0 does not grant the permission(s) required for ml-training: "
            "commercial-use not granted (NonCommercial)",
        ),
        (
            "CC-BY-NC-4.0",
            "modify",
            "ALLOW",
            "CC-BY-NC-4.0",
            "CC-BY-NC-4.0 grants the permission(s) required for modify: modifications"
            " — note: NonCommercial licence, the use must itself remain non-commercial",
        ),
        (
            "CC BY-NC-SA 4.0",
            "redistribute",
            "REVIEW",
            "CC-BY-NC-SA-4.0",
            "CC-BY-NC-SA-4.0 grants redistribute but carries copyleft obligation(s) "
            "(same-license) you must honour — review before relying on it"
            " — note: NonCommercial licence, the use must itself remain non-commercial",
        ),
        (
            "cc by-nc",
            "commercial",
            "REVIEW",
            None,
            "licence stated as CC-BY-NC but with no version; the version determines the "
            "terms, so no compatibility profile can be selected — manual review required "
            "before this use",
        ),
        (
            "Public",
            "commercial",
            "REVIEW",
            None,
            "licence stated as 'Public' but not recognized; defaults to all-rights-reserved"
            " — manual review required before this use",
        ),
        (
            # 66 characters with a line break: collapsed, cut to 59 and marked.
            "Terms of use:\nsee the attached agreement, which governs all reuse",
            "commercial",
            "REVIEW",
            None,
            "licence stated as 'Terms of use: see the attached agreement, which governs all"
            "…' but not recognized; defaults to all-rights-reserved — manual review "
            "required before this use",
        ),
        (
            None,
            "commercial",
            "REVIEW",
            None,
            "licence not stated; defaults to all-rights-reserved — manual review required "
            "before this use",
        ),
    ],
)
def test_licence_verdict_reasons_are_exact(licence, use, verdict, spdx, reason) -> None:
    v = license_compat.check(licence, use)
    assert (v.use, v.verdict, v.spdx_id, v.license_raw, v.reason) == (
        use,
        verdict,
        spdx,
        licence,
        reason,
    )
    assert v.disclaimer == license_compat.DISCLAIMER


def test_licence_blanket_policy_and_unknown_intent_messages_are_exact() -> None:
    v = license_compat.check(
        None, "commercial", source_default="CC0-1.0", source_policy="wwPDB usage policy"
    )
    assert (v.verdict, v.spdx_id, v.license_raw, v.reason) == (
        "ALLOW",
        "CC0-1.0",
        None,  # the RECORD stated nothing
        "CC0-1.0 grants the permission(s) required for commercial: commercial-use — this "
        "record states no licence; assessed from the source's published blanket policy "
        "(wwPDB usage policy)",
    )
    # Control: a licence the record states always wins over the blanket policy.
    stated = license_compat.check("CC-BY-NC-4.0", "commercial", source_default="CC0-1.0")
    assert (stated.verdict, stated.license_raw) == ("DENY", "CC-BY-NC-4.0")
    with pytest.raises(ValueError) as exc:
        license_compat.check("MIT", "sell")
    assert str(exc.value) == (
        "unknown use intent 'sell'; supported: commercial, ml-training, modify, redistribute"
    )


# --------------------------------------------------------------------------- FAIR


def test_fair_assessment_of_a_complete_record_is_exact() -> None:
    r = DataResource(
        id="zenodo:1",
        source="zenodo",
        kind="dataset",
        title="t",
        description="d",
        doi="10.5281/zenodo.1",
        creators=[Creator(name="A")],
        last_updated="2024-01-01",
        license="CC0-1.0",
        subjects=["s"],
        links=[Link(rel="cites", target_id="10.1/x")],
        files=[
            FileEntry(name="reads.FASTQ.gz", url="ftp://x/reads.fastq.gz", mime="application/gzip")
        ],
    )
    assert fair.assess(r) == FairAssessment(
        score=100,
        findable=100,
        accessible=100,
        interoperable=100,
        reusable=100,
        assessed=14,
        gaps=[],
    )
    # Control: drop the licence and the formats. R keeps only provenance, 2 of 10 -> 20
    # (licence 3, machine id 2 and the FASTQ format 3 are gone); I loses 2 of 6 ->
    # round(66.67) = 67; overall round((100+100+67+20)/4 = 71.75) = 72.
    worse = r.model_copy(
        update={"license": None, "files": [FileEntry(name="x.bin", url="https://x")]}
    )
    assert fair.assess(worse) == FairAssessment(
        score=72,
        findable=100,
        accessible=100,
        interoperable=67,
        reusable=20,
        assessed=14,
        gaps=[
            "no machine-readable file formats declared (RDA-I1-01D)",
            "no reuse licence (RDA-R1.1-01M)",
            "no machine-readable licence id (RDA-R1.1-03M)",
            "no recognised community-standard format (RDA-R1.3-01D)",
        ],
    )


# --------------------------------------------------------------------------- search hit form


def test_compact_names_each_cut_list_exactly() -> None:
    r = DataResource(
        id="osf:abc",
        source="osf",
        kind="dataset",
        title="t",
        description="x" * 600,
        methods="m",
        creators=[Creator(name=f"c{i}") for i in range(5)],
        subjects=[f"s{i}" for i in range(6)],
        accessions=[f"A{i}" for i in range(10)],  # exactly at the cap: not cut
        files=[FileEntry(name="a.csv")],
        truncated={"creators": "the first 5 of 9 contributors"},
    )
    hit = compact(r)
    assert hit.truncated == {
        "creators": "first 3 of 5 in this search hit; resolve for all "
        "(the first 5 of 9 contributors)",
        "subjects": "first 5 of 6 in this search hit; resolve for all",
    }
    assert [c.name for c in hit.creators] == ["c0", "c1", "c2"]
    assert hit.subjects == ["s0", "s1", "s2", "s3", "s4"]
    assert len(hit.accessions) == 10
    assert hit.description == "x" * 500
    assert (hit.files, hit.methods) == ([], None)
    # Idempotent: compacting the hit again changes nothing.
    assert compact(hit) == hit
    # The wire form drops empty fields and keeps a False.
    page = SearchResult(
        query="q",
        total=1,
        count=1,
        results=[DataResource(id="x:1", source="x", kind="dataset", title="t", is_latest=False)],
    )
    assert page.model_dump()["results"] == [
        {"id": "x:1", "source": "x", "kind": "dataset", "title": "t", "is_latest": False}
    ]


# --------------------------------------------------------------------------- relate


def test_relate_hints_are_exact() -> None:
    a = DataResource(
        id="zenodo:2",
        source="zenodo",
        kind="dataset",
        title="a",
        doi="10.5281/zenodo.2",
        accessions=["GSE1"],
        superseded_by="https://zenodo.org/records/3",
    )
    b = DataResource(
        id="zenodo:3",
        source="zenodo",
        kind="dataset",
        title="b",
        doi="10.5281/ZENODO.3",
        accessions=["gse1"],
    )
    c = DataResource(
        id="pubmed:5",
        source="pubmed",
        kind="publication",
        title="c",
        identifiers={"doi": "https://doi.org/10.5281/zenodo.2"},
        links=[Link(rel="is_supplemented_by", target_id="doi:10.5281/zenodo.3")],
    )
    hints = [h.model_dump() for h in relate.detect([a, b, c])]
    assert hints == [
        {
            "kind": "shared_accession",
            "resources": ["zenodo:2", "zenodo:3"],
            "key": "GSE1",
            "evidence": "accession 'GSE1' present on 2 resources",
            "suggestion": "joinable on accession GSE1",
        },
        {
            "kind": "shared_identifier",
            "resources": ["zenodo:2", "pubmed:5"],
            "key": "10.5281/zenodo.2",
            "evidence": "doi '10.5281/zenodo.2' shared by 2 resources",
            "suggestion": "same work or paper-data link via doi 10.5281/zenodo.2",
        },
        {
            "kind": "explicit_link",
            "resources": ["pubmed:5", "zenodo:3"],
            "key": "is_supplemented_by",
            "evidence": "pubmed:5 links to zenodo:3 via 'is_supplemented_by' "
            "(target_id='doi:10.5281/zenodo.3')",
            "suggestion": "pubmed:5 is_supplemented_by zenodo:3 (declared in source metadata)",
        },
        {
            "kind": "version_lineage",
            "resources": ["zenodo:3", "zenodo:2"],
            "key": "https://zenodo.org/records/3",
            "evidence": "zenodo:2.superseded_by -> zenodo:3",
            "suggestion": "zenodo:3 is a newer version of zenodo:2 - dedupe, don't join, these",
        },
    ]
    # Control: one resource alone relates to nothing, even to itself.
    assert relate.detect([a]) == []


# --------------------------------------------------------------------------- messages


def test_error_text_carries_the_class_name_exactly() -> None:
    assert str(errors.NotFoundError("Zenodo has no record id='99'")) == (
        "[NotFoundError] Zenodo has no record id='99'"
    )
    down = errors.UpstreamUnavailableError("GBIF timed out", down=True)
    assert (str(down), down.down) == ("[UpstreamUnavailableError] GBIF timed out", True)
    # Control: the base class itself is not prefixed.
    assert str(errors.DataAggregatorError("plain")) == "plain"


def test_prompt_texts_are_exact() -> None:
    assert tool_specs.prompt_text("find_data", {"topic": "rice", "organism": "Oryza sativa"}) == (
        "Use the data-aggregator `search` tool to find datasets about: rice. Pass "
        "organism='Oryza sativa' to expand the query with NCBI-Taxonomy synonyms. Review "
        "the compact results, then `resolve` the most relevant id for its full files[] "
        "manifest, and `fetch` to download."
    )
    assert tool_specs.prompt_text("find_data", {"topic": "rice"}) == (
        "Use the data-aggregator `search` tool to find datasets about: rice. Review the "
        "compact results, then `resolve` the most relevant id for its full files[] "
        "manifest, and `fetch` to download."
    )
    assert tool_specs.prompt_text("data_behind_paper", {"paper": "10.1/x"}) == (
        "Find the data behind '10.1/x'. If it is a DOI/PMID, `resolve` it — publication "
        "resolve attaches links[] to datasets/accessions and normalized identifiers. Then "
        "`resolve`/`fetch` each linked dataset. Otherwise `search` for the paper first."
    )
    assert tool_specs.prompt_text("search_resolve_fetch", {"need": "rice RNA-seq"}) == (
        "Goal: rice RNA-seq. 1) `search` (add organism= to expand taxonomy synonyms). "
        "2) `resolve` a chosen id for the full record + files[]. 3) `fetch` to download. "
        "Use `list_sources` to see which sources are fetchable."
    )
    # Refusals, exact: a blank required argument and a misspelt one.
    with pytest.raises(tool_specs.MCPError) as blank:
        tool_specs.prompt_text("find_data", {"topic": "  "})
    assert blank.value.error.message == "prompt 'find_data' requires ['topic']"
    with pytest.raises(tool_specs.MCPError) as typo:
        tool_specs.prompt_text("find_data", {"topic": "rice", "organsim": "x"})
    assert typo.value.error.message == (
        "prompt 'find_data' takes ['topic', 'organism'], not ['organsim']"
    )


def test_search_cli_prints_hits_and_each_failed_source_exactly(monkeypatch, capsys) -> None:
    pages = iter(
        [
            {"results": [{"id": "zenodo:1"}], "errors": {"gbif": "ReadTimeout: "}},
            {"results": [], "errors": {"gbif": "ReadTimeout: ", "zenodo": "HTTPStatusError: 503"}},
        ]
    )

    async def fake_dispatch(name, args, ctx=None):
        assert (name, args) == (
            "search",
            {"query": "rice", "size": 3, "sources": ["zenodo", "gbif"]},
        )
        return next(pages)

    monkeypatch.setattr(server, "_dispatch", fake_dispatch)
    server.main(["search", "rice", "--size", "3", "--sources", "zenodo, gbif,"])
    out = capsys.readouterr()
    assert out.out == '[{"id": "zenodo:1"}]\n'
    assert out.err == "data-aggregator-mcp search: gbif: ReadTimeout: \n"
    # Refusal: every source failed is exit 1, not an empty list.
    with pytest.raises(SystemExit) as stop:
        server.main(["search", "rice", "--size", "3", "--sources", "zenodo,gbif"])
    assert stop.value.code == 1
    out = capsys.readouterr()
    assert out.out == ""
    assert out.err == (
        "data-aggregator-mcp search: gbif: ReadTimeout: \n"
        "data-aggregator-mcp search: zenodo: HTTPStatusError: 503\n"
        "data-aggregator-mcp search: every source failed\n"
    )
