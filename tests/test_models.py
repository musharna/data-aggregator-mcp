from __future__ import annotations

from data_aggregator_mcp.models import (
    SEARCH_LIST_LIMITS,
    Creator,
    DataResource,
    FetchResult,
    FileEntry,
    FundingRef,
    Link,
    Mirror,
    SearchResult,
    Taxon,
    _orcid,
    compact,
    derive_access_modes,
    local_id,
    normalize_access,
    strip_html,
    year_from,
)


def test_local_id():
    assert local_id("zenodo:123", "zenodo") == "123"
    assert local_id("bare-no-prefix", "zenodo") == "bare-no-prefix"  # passthrough
    assert local_id("hf:owner/name", "hf") == "owner/name"  # splits on the FIRST colon only
    assert local_id("pdb: 1abc ", "pdb", strip=True, upper=True) == "1ABC"
    assert local_id("gwas:GCST9 ", "gwas", strip=True) == "GCST9"


def test_year_from():
    assert year_from("2019-01-01T00:00:00Z", None) == 2019
    assert year_from(None, "2020") == 2020  # falls through to the second value
    assert year_from("199", "abcd") is None  # too short / non-numeric leading 4
    assert year_from() is None


def test_strip_html():
    assert strip_html("<p>a  b</p>\n<i>c</i>") == "a b c"  # tags dropped, whitespace collapsed
    assert strip_html("plain text") == "plain text"
    assert strip_html(None) is None
    assert strip_html("   ") is None  # whitespace/empty → None, not ""


def test_creator_and_funding_types():
    c = Creator(name="Ada Lovelace", orcid="0000-0002-1825-0097")
    assert c.name == "Ada Lovelace" and c.orcid == "0000-0002-1825-0097"
    assert Creator(name="No ORCID").orcid is None
    f = FundingRef(funder="NSF", award="ABC-123")
    assert f.funder == "NSF" and f.award == "ABC-123"


def test_orcid_strips_url_and_validates():
    assert _orcid("https://orcid.org/0000-0002-1825-0097") == "0000-0002-1825-0097"
    assert _orcid("0000-0002-1825-0097") == "0000-0002-1825-0097"
    assert _orcid("0000-0002-1825-009X") == "0000-0002-1825-009X"  # checksum X allowed
    assert _orcid("garbage") is None
    assert _orcid(None) is None


def test_compact_preserves_creators_funding_links():
    r = DataResource(
        id="zenodo:1",
        source="zenodo",
        kind="dataset",
        title="t",
        creators=[Creator(name="A", orcid="0000-0002-1825-0097")],
        funding=[FundingRef(funder="NSF", award="X")],
        description="d" * 1000,
        files=[],
    )
    c = compact(r)
    assert c.creators == r.creators
    assert c.funding == r.funding


def test_dataresource_defaults_are_empty_collections() -> None:
    r = DataResource(id="zenodo:1", source="zenodo", kind="dataset", title="t")
    assert r.creators == [] and r.files == [] and r.links == []
    assert r.organism == [] and r.doi is None


def test_fileentry_roundtrips() -> None:
    f = FileEntry(name="d.csv", size=10, url="https://x/d.csv", checksum="md5:abc")
    assert f.model_dump()["checksum"] == "md5:abc"


def test_search_result_shape() -> None:
    sr = SearchResult(query="rice", total=2, count=1, results=[], errors={"sra": "timeout"})
    dumped = sr.model_dump()
    assert dumped["errors"] == {"sra": "timeout"}
    assert dumped["next_cursor"] is None


def test_fetch_result_shape() -> None:
    """Pins the wire payload. `unverified` was added deliberately, not incidentally: it
    names files whose record declared a checksum we could not compute, which previously
    completed indistinguishably from files that declared none. Additive and defaulted, so
    existing consumers are unaffected — but it IS a contract change, which is exactly what
    this test exists to make someone say out loud."""
    fr = FetchResult(paths=["/tmp/a"], bytes=10, skipped=[])
    assert fr.model_dump() == {
        "paths": ["/tmp/a"],
        "bytes": 10,
        "skipped": [],
        "resumed": [],
        "unverified": [],
    }


def test_fetch_result_resumed_roundtrip() -> None:
    assert FetchResult(resumed=["a"]).resumed == ["a"]
    assert FetchResult().resumed == []
    assert FetchResult(resumed=["a"]).model_dump()["resumed"] == ["a"]


def test_compact_strips_files_and_truncates_description() -> None:
    r = DataResource(
        id="zenodo:1",
        source="zenodo",
        kind="dataset",
        title="t",
        description="x" * 1000,
        files=[FileEntry(name="a.gz", size=1, url="http://e/a.gz")],
    )
    c = compact(r)
    assert c.files == []
    assert c.description is not None and len(c.description) == 500
    # original is untouched (model_copy, not mutation)
    assert len(r.files) == 1


def test_compact_handles_none_description() -> None:
    r = DataResource(id="zenodo:1", source="zenodo", kind="dataset", title="t")
    assert compact(r).description is None


def test_taxon_and_taxa_field() -> None:
    from data_aggregator_mcp.models import DataResource, Taxon

    t = Taxon(taxid=99112, name="Phelipanche aegyptiaca")
    assert t.taxid == 99112 and t.name == "Phelipanche aegyptiaca"
    r = DataResource(id="geo:GSE1", source="geo", kind="study", title="t")
    assert r.taxa == []  # additive, defaults empty
    r2 = r.model_copy(update={"taxa": [t]})
    assert r2.model_dump()["taxa"] == [{"taxid": 99112, "name": "Phelipanche aegyptiaca"}]


def test_taxon_expansion_on_search_result() -> None:
    from data_aggregator_mcp.models import SearchResult, TaxonExpansion

    sr = SearchResult(query="q", total=0, count=0)
    assert sr.taxon_expansion is None  # additive, defaults None
    sr2 = SearchResult(
        query="q",
        total=0,
        count=0,
        taxon_expansion=TaxonExpansion(
            input="Orobanche aegyptiaca",
            taxid=99112,
            canonical_name="Phelipanche aegyptiaca",
            synonyms=["Orobanche aegyptiaca"],
        ),
    )
    assert sr2.model_dump()["taxon_expansion"]["taxid"] == 99112


def test_mesh_expansion_on_search_result() -> None:
    from data_aggregator_mcp.models import MeshExpansion, SearchResult

    sr = SearchResult(query="q", total=0, count=0)
    assert sr.mesh_expansion is None  # additive, defaults None
    sr2 = SearchResult(
        query="q",
        total=0,
        count=0,
        mesh_expansion=MeshExpansion(
            input="breast cancer",
            mesh_ui="D001943",
            canonical_name="Breast Neoplasms",
            synonyms=["Breast Cancer"],
        ),
    )
    dumped = sr2.model_dump()["mesh_expansion"]
    assert dumped["mesh_ui"] == "D001943"
    assert dumped["canonical_name"] == "Breast Neoplasms"
    assert dumped["synonyms"] == ["Breast Cancer"]


def test_chemical_expansion_on_search_result() -> None:
    from data_aggregator_mcp.models import ChemicalExpansion, SearchResult

    sr = SearchResult(query="q", total=0, count=0)
    assert sr.chemical_expansion is None  # additive, defaults None
    sr2 = SearchResult(
        query="q",
        total=0,
        count=0,
        chemical_expansion=ChemicalExpansion(
            input="caffeine",
            chebi_id="CHEBI:27732",
            canonical_name="caffeine",
            synonyms=["theine"],
        ),
    )
    dumped = sr2.model_dump()["chemical_expansion"]
    assert dumped["chebi_id"] == "CHEBI:27732"
    assert dumped["canonical_name"] == "caffeine"
    assert dumped["synonyms"] == ["theine"]


def test_assay_expansion_on_search_result() -> None:
    from data_aggregator_mcp.models import AssayExpansion, SearchResult

    sr = SearchResult(query="q", total=0, count=0)
    assert sr.assay_expansion is None  # additive, defaults None
    sr2 = SearchResult(
        query="q",
        total=0,
        count=0,
        assay_expansion=AssayExpansion(
            input="ChIP-seq",
            edam_id="EDAM:topic_3169",
            canonical_name="ChIP-seq",
            synonyms=["ChIP-exo"],
        ),
    )
    dumped = sr2.model_dump()["assay_expansion"]
    assert dumped["edam_id"] == "EDAM:topic_3169"
    assert dumped["canonical_name"] == "ChIP-seq"
    assert dumped["synonyms"] == ["ChIP-exo"]


def test_access_and_citation_default_none() -> None:
    r = DataResource(id="zenodo:1", source="zenodo", kind="dataset", title="t")
    assert r.access is None
    assert r.citation is None
    dumped = r.model_dump()
    assert "access" in dumped and "citation" in dumped


def test_normalize_access_maps_known_tokens() -> None:
    assert normalize_access("open") == "open"
    assert normalize_access("OPEN") == "open"
    assert normalize_access("embargo") == "embargoed"
    assert normalize_access("embargoed") == "embargoed"
    assert normalize_access("restricted") == "restricted"
    assert normalize_access("closed") == "closed"
    assert normalize_access("weird-value") == "unknown"
    assert normalize_access(None) is None
    assert normalize_access("") is None


def test_compact_preserves_access_drops_files() -> None:
    r = DataResource(
        id="zenodo:1",
        source="zenodo",
        kind="dataset",
        title="t",
        access="open",
        description="d",
    )
    c = compact(r)
    assert c.access == "open"  # small scalar — useful in search results
    assert c.files == []


def test_dataresource_identifiers_defaults_empty() -> None:
    r = DataResource(id="pubmed:1", source="pubmed", kind="publication", title="t")
    assert r.identifiers == {}


def test_fileentry_source_optional() -> None:
    assert FileEntry(name="y.xml").source is None
    assert FileEntry(name="x.xml", source="europepmc").source == "europepmc"


def test_compact_preserves_identifiers_and_drops_files() -> None:
    r = DataResource(
        id="pubmed:1",
        source="pubmed",
        kind="publication",
        title="t",
        identifiers={"pmid": "1", "pmcid": "PMC9"},
        files=[FileEntry(name="f.xml", url="http://x/f")],
    )
    c = compact(r)
    assert c.identifiers == {"pmid": "1", "pmcid": "PMC9"}
    assert c.files == []


def test_orcid_accepts_lowercase_x_checksum():
    from data_aggregator_mcp.models import _orcid

    # ORCID checksum may arrive lowercase; canonicalize to uppercase X.
    assert _orcid("0000-0002-1825-009x") == "0000-0002-1825-009X"
    assert _orcid("https://orcid.org/0000-0002-1825-009x") == "0000-0002-1825-009X"


def test_metrics_default_none_and_populated_roundtrip() -> None:
    from data_aggregator_mcp.models import DataResource, Metrics

    bare = DataResource(id="zenodo:1", source="zenodo", kind="dataset", title="t")
    assert bare.metrics is None

    m = DataResource(
        id="datacite:10.x/y",
        source="dryad",
        kind="dataset",
        title="t",
        metrics=Metrics(citations=3, views=100, downloads=42, likes=None),
    )
    dumped = m.model_dump()
    assert dumped["metrics"]["citations"] == 3
    assert dumped["metrics"]["likes"] is None


def test_derive_version_status() -> None:
    from data_aggregator_mcp.models import Link, derive_version_status

    # superseded: a newer version exists
    older = [Link(rel="is_previous_version_of", target_id="datacite:10.x/v2")]
    assert derive_version_status(older) == (False, "datacite:10.x/v2")

    # obsoleted alias
    obs = [Link(rel="is_obsoleted_by", target_id="datacite:10.x/v3")]
    assert derive_version_status(obs) == (False, "datacite:10.x/v3")

    # A-H1: a relation to an OLDER version or to the concept (is_new_version_of,
    # has_version, is_version_of) says nothing about whether a NEWER version exists.
    # Zenodo v1-of-3 carries is_new_version_of (13993787) and every Mendeley version
    # carries is_version_of — none of these may be read as "I am the latest".
    for rel in ("is_new_version_of", "has_version", "is_version_of", "obsoletes"):
        assert derive_version_status([Link(rel=rel, target_id="datacite:10.x/v1")]) == (
            None,
            None,
        ), rel
    # ...while a superseded-by relation alongside them still wins (positive control)
    mixed = [
        Link(rel="is_version_of", target_id="datacite:10.x"),
        Link(rel="is_previous_version_of", target_id="datacite:10.x/v2"),
    ]
    assert derive_version_status(mixed) == (False, "datacite:10.x/v2")

    # no version info at all
    assert derive_version_status([Link(rel="is_supplement_to", target_id="x")]) == (None, None)


def test_access_modes_defaults_empty():
    r = DataResource(id="x:1", source="x", kind="dataset", title="t")
    assert r.access_modes == []


def test_derive_access_modes_tabular_with_extra():
    files = [FileEntry(name="data.parquet", url="https://h/data.parquet")]
    assert derive_access_modes(files, operate=True, fetchable=True) == [
        "fetch",
        "schema",
        "preview",
        "head",
        "sql",
    ]


def test_derive_access_modes_tabular_without_extra_is_fetch_only():
    files = [FileEntry(name="data.parquet", url="https://h/data.parquet")]
    assert derive_access_modes(files, operate=False, fetchable=True) == ["fetch"]


def test_derive_access_modes_non_tabular_is_fetch_only():
    files = [FileEntry(name="img.png", url="https://h/img.png")]
    assert derive_access_modes(files, operate=True, fetchable=True) == ["fetch"]


def test_derive_access_modes_no_url_is_empty():
    files = [FileEntry(name="data.parquet", url=None)]
    assert derive_access_modes(files, operate=True, fetchable=True) == []


def test_derive_access_modes_is_empty_when_fetch_refuses_the_record():
    """A-M4: a tabular file with a URL on a record the fetch gate refuses advertises
    nothing — every mode would fail. Positive control: the same files, fetchable."""
    files = [FileEntry(name="d.csv", url="https://h/d.csv")]
    assert derive_access_modes(files, operate=True, fetchable=False) == []
    assert derive_access_modes(files, operate=True, fetchable=True) == [
        "fetch",
        "schema",
        "preview",
        "head",
        "sql",
    ]


def test_compact_caps_every_list_and_names_each_cut() -> None:
    long = {field: limit + 2 for field, limit in SEARCH_LIST_LIMITS.items()}
    r = DataResource(
        id="zenodo:1",
        source="zenodo",
        kind="dataset",
        title="t",
        creators=[Creator(name=f"c{i}") for i in range(long["creators"])],
        funding=[FundingRef(funder=f"f{i}") for i in range(long["funding"])],
        accessions=[f"A{i}" for i in range(long["accessions"])],
        organism=[f"o{i}" for i in range(long["organism"])],
        taxa=[Taxon(taxid=i, name=f"t{i}") for i in range(long["taxa"])],
        subjects=[f"s{i}" for i in range(long["subjects"])],
        links=[Link(rel="x", target_id=f"l{i}") for i in range(long["links"])],
        mirrors=[Mirror(source="zenodo", id=f"m{i}") for i in range(long["mirrors"])],
    )
    c = compact(r)
    for field, limit in SEARCH_LIST_LIMITS.items():
        assert getattr(c, field) == getattr(r, field)[:limit], field
        assert c.truncated[field] == (
            f"first {limit} of {limit + 2} in this search hit; resolve for all"
        )
    assert compact(c) == c  # idempotent: the router compacts again after enrichment
    assert r.truncated == {} and len(r.links) == long["links"]  # input not mutated


def test_compact_leaves_lists_at_the_cap_and_keeps_an_earlier_cut_note() -> None:
    at_cap = DataResource(
        id="sra:1",
        source="sra",
        kind="study",
        title="t",
        links=[Link(rel="x", target_id=f"l{i}") for i in range(SEARCH_LIST_LIMITS["links"])],
        truncated={"accessions": "first 100 of 891 SRA runs"},
    )
    assert compact(at_cap) == at_cap.model_copy(update={"files": []})
    over = at_cap.model_copy(update={"accessions": [f"SRR{i}" for i in range(100)]})
    assert compact(over).truncated["accessions"] == (
        "first 10 of 100 in this search hit; resolve for all (first 100 of 891 SRA runs)"
    )


# --- regressions: a "<" that opens no tag, a digit int() refuses, a non-ASCII ORCID ---


def test_strip_html_keeps_a_comparison_that_opens_no_tag() -> None:
    """A ``<`` followed by a digit or a space opens no tag, so the text up to the next
    ``>`` is the description's own: "<10 µM and >5 µM" lost "10 µM and ". Positive
    control: the tags in the same string still go."""
    assert strip_html("<p>Kept at <10 µM and >5 µM</p>") == "Kept at <10 µM and >5 µM"
    assert strip_html("p < 0.05 in A; effect > 2") == "p < 0.05 in A; effect > 2"
    assert strip_html("a <= b, c <- d >= e") == "a <= b, c <- d >= e"
    assert strip_html("<<b>bold</b>>") == "< bold >"
    assert strip_html('<a href="x">l</a><!-- c --><?xml v?><br/>') == "l"
    assert strip_html("x <y and z> w") == "x w"  # a letter after "<" opens a tag, as in HTML


def test_strip_html_is_linear_on_angle_brackets_that_never_close() -> None:
    """Every ``<`` scanned to the end of the text for a ``>``, so 400k characters of
    unclosed tags took ~30 s. Positive control: a tag after them is still stripped."""
    from tests._bounded import within

    unclosed = "<a" * 200_000
    with within(2, "strip_html on 400k unclosed tags"):
        assert strip_html(unclosed) == unclosed
    assert strip_html("<a<a<a<b>end") == "<a<a<a end"


def test_year_from_skips_a_digit_int_cannot_read() -> None:
    """``str.isdigit`` holds for superscripts, which ``int`` refuses: "²⁰²⁰" raised
    ValueError. Positive control: a decimal digit of any script is still a year, as
    before."""
    assert year_from("²⁰²⁰-01-01", "2021-02-03") == 2021
    assert year_from("²⁰²⁰") is None
    assert year_from("١٩٩٩-05") == 1999  # Arabic-Indic: int() reads it, so it always did


async def test_one_record_with_an_unreadable_year_leaves_the_rest_of_the_page() -> None:
    """The search page is normalized in one comprehension; a raise there lost every hit
    on the page, not just the bad one. Driven through GBIF search."""
    import httpx

    from data_aggregator_mcp import gbif

    def hit(key: str, date: str) -> dict:
        return {"key": key, "title": key, "pubDate": date}

    page = {"count": 2, "results": [hit("bad", "²⁰¹⁹-01-01"), hit("good", "2019-01-01")]}

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json=page))
    ) as client:
        total, hits = await gbif.search(client, "q")
    assert total == 2
    assert [(h.id, h.year) for h in hits] == [("gbif:bad", None), ("gbif:good", 2019)]


def test_orcid_refuses_digits_outside_ascii() -> None:
    """``\\d`` matches every script's decimal digits, so an iD in Arabic-Indic or
    full-width digits was returned as canonical and became a broken orcid.org URL.
    Positive control: the ASCII iD with a lowercase checksum still normalizes."""
    assert _orcid("٠٠٠٠-٠٠٠٢-١٨٢٥-٠٠٩٧") is None
    assert _orcid("００００-０００２-１８２５-００９７") is None
    assert _orcid("https://orcid.org/0000-0002-1825-009x") == "0000-0002-1825-009X"
