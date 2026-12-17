from data_aggregator_mcp import croissant
from data_aggregator_mcp.models import Creator, DataResource, FileEntry, Link


def _resource() -> DataResource:
    return DataResource(
        id="datacite:10.5061/dryad.x",
        source="dryad",
        kind="dataset",
        title="Rice genomes",
        description="d",
        doi="10.5061/dryad.x",
        creators=[Creator(name="A. Author")],
        year=2024,
        license="cc-by-4.0",
        files=[
            FileEntry(
                name="a.csv",
                url="https://x/a.csv",
                mime="text/csv",
                size=10,
                checksum="sha256:deadbeef",
            ),
            FileEntry(name="b.bin", url="https://x/b.bin", checksum="md5:abc123"),
        ],
    )


def test_render_produces_file_level_croissant() -> None:
    m = croissant.render(_resource())
    assert m["@type"] == "Dataset"
    assert m["name"] == "Rice genomes"
    assert m["license"] == "cc-by-4.0"
    dist = {f["name"]: f for f in m["distribution"]}
    assert dist["a.csv"]["@type"] == "cr:FileObject"
    assert dist["a.csv"]["contentUrl"] == "https://x/a.csv"
    assert dist["a.csv"]["encodingFormat"] == "text/csv"
    assert dist["a.csv"]["sha256"] == "deadbeef"
    assert dist["b.bin"]["md5"] == "abc123"


# --- Croissant 1.1 upgrade -------------------------------------------------


def test_conforms_to_is_croissant_1_1() -> None:
    m = croissant.render(_resource())
    assert m["conformsTo"] == "http://mlcommons.org/croissant/1.1"


def test_context_carries_dct_prov_odrl_prefixes() -> None:
    ctx = croissant.render(_resource())["@context"]
    assert ctx["dct"] == "http://purl.org/dc/terms/"
    assert ctx["prov"] == "http://www.w3.org/ns/prov#"
    assert ctx["odrl"] == "http://www.w3.org/ns/odrl/2/"
    # schema.org vocab + croissant prefixes unchanged
    assert ctx["@vocab"] == "https://schema.org/"
    assert ctx["cr"] == "http://mlcommons.org/croissant/"
    assert ctx["sc"] == "https://schema.org/"


def test_prov_was_attributed_to_from_creators() -> None:
    r = _resource()
    r.creators = [
        Creator(name="A. Author", orcid="0000-0002-1825-0097"),
        Creator(name="B. Builder"),
    ]
    agents = croissant.render(r)["prov:wasAttributedTo"]
    assert agents[0] == {
        "@type": "Person",
        "@id": "https://orcid.org/0000-0002-1825-0097",
        "name": "A. Author",
    }
    # No ORCID -> Person without @id.
    assert agents[1] == {"@type": "Person", "name": "B. Builder"}


def test_prov_was_attributed_to_omitted_without_creators() -> None:
    r = _resource()
    r.creators = []
    assert "prov:wasAttributedTo" not in croissant.render(r)


def test_prov_was_derived_from_maps_only_derivation_rels() -> None:
    r = _resource()
    r.links = [
        Link(rel="is_derived_from", target_id="10.5061/dryad.parent"),
        Link(rel="is_version_of", target_id="https://example.org/concept"),
    ]
    derived = croissant.render(r)["prov:wasDerivedFrom"]
    assert {"@id": "https://doi.org/10.5061/dryad.parent"} in derived
    assert {"@id": "https://example.org/concept"} in derived


def test_prov_was_derived_from_omitted_for_non_derivation_rels() -> None:
    r = _resource()
    r.links = [
        Link(rel="is_supplement_to", target_id="10.1/paper"),
        Link(rel="cites", target_id="10.2/other"),
        Link(rel="part_of", target_id="10.3/collection"),
    ]
    assert "prov:wasDerivedFrom" not in croissant.render(r)


def test_prov_was_derived_from_non_doi_target_not_fabricated_as_doi() -> None:
    # A derivation target that is a bare accession (not a DOI) must NOT be emitted
    # as a fabricated https://doi.org/<accession> @id — that asserts a false DOI.
    r = _resource()
    r.links = [Link(rel="is_derived_from", target_id="GSE12345")]
    derived = croissant.render(r)["prov:wasDerivedFrom"]
    assert derived == [{"@id": "GSE12345"}]
    # a real DOI target still gets the doi.org prefix
    r.links = [Link(rel="is_derived_from", target_id="10.5061/dryad.parent")]
    assert croissant.render(r)["prov:wasDerivedFrom"] == [
        {"@id": "https://doi.org/10.5061/dryad.parent"}
    ]


def test_empty_name_creators_omitted() -> None:
    # A creator with a blank name must not leak name:"" into creator or wasAttributedTo.
    r = _resource()
    r.creators = [Creator(name="A. Author"), Creator(name="  "), Creator(name="")]
    out = croissant.render(r)
    assert [c["name"] for c in out["creator"]] == ["A. Author"]
    assert [a["name"] for a in out["prov:wasAttributedTo"]] == ["A. Author"]
    # all-blank → keys omitted entirely
    r.creators = [Creator(name=""), Creator(name="   ")]
    out2 = croissant.render(r)
    assert "creator" not in out2 and "prov:wasAttributedTo" not in out2


def test_keywords_from_subjects() -> None:
    r = _resource()
    r.subjects = ["genomics", "rice"]
    assert croissant.render(r)["keywords"] == ["genomics", "rice"]


def test_keywords_omitted_when_empty() -> None:
    r = _resource()
    r.subjects = []
    assert "keywords" not in croissant.render(r)


def test_date_modified_from_last_updated() -> None:
    r = _resource()
    r.last_updated = "2025-01-02T00:00:00Z"
    assert croissant.render(r)["dateModified"] == "2025-01-02T00:00:00Z"


def test_date_modified_omitted_when_none() -> None:
    r = _resource()
    r.last_updated = None
    assert "dateModified" not in croissant.render(r)


def test_publisher_uses_display_name_map() -> None:
    r = _resource()
    r.source = "zenodo"
    assert croissant.render(r)["publisher"] == {
        "@type": "Organization",
        "name": "Zenodo",
    }


def test_publisher_falls_back_to_raw_source() -> None:
    r = _resource()
    r.source = "some-new-repo"
    assert croissant.render(r)["publisher"] == {
        "@type": "Organization",
        "name": "some-new-repo",
    }


def test_cite_as_emitted_for_bibtex() -> None:
    r = _resource()
    r.citation = "@dataset{author2024, title={Rice genomes}}"
    assert croissant.render(r)["citeAs"] == r.citation


def test_cite_as_omitted_for_non_bibtex_citation() -> None:
    r = _resource()
    r.citation = "A. Author (2024). Rice genomes. Dryad."
    assert "citeAs" not in croissant.render(r)


def test_cite_as_omitted_when_no_citation() -> None:
    r = _resource()
    r.citation = None
    assert "citeAs" not in croissant.render(r)


def test_usage_info_is_license_pointer_when_license_set() -> None:
    r = _resource()
    r.license = "https://creativecommons.org/licenses/by/4.0/"
    m = croissant.render(r)
    assert m["usageInfo"] == "https://creativecommons.org/licenses/by/4.0/"


def test_usage_info_omitted_without_license() -> None:
    r = _resource()
    r.license = None
    assert "usageInfo" not in croissant.render(r)


def test_no_odrl_permission_keys_in_b2_output() -> None:
    """B2 emits only a license pointer — no fabricated ODRL policy."""
    r = _resource()
    r.license = "cc-by-4.0"
    m = croissant.render(r)
    flat = repr(m)
    assert "odrl:Offer" not in flat
    assert "odrl:permission" not in flat
    assert "odrl:action" not in flat


def test_structural_validity_against_croissant_1_1_required_keys() -> None:
    """The rendered object carries the keys an official Croissant 1.1 example
    carries (mlcommons/croissant datasets/1.1/zenodo-head-mri/metadata.json).
    Key presence only: test_croissant_observed.py checks what each term means
    against that example's context, and the #88 burn-down ran mlcroissant on
    manifests rendered from live records."""
    m = croissant.render(_resource())
    for key in ("@context", "@type", "conformsTo", "name", "distribution"):
        assert key in m, f"missing required Croissant 1.1 key: {key}"
    assert m["@type"] == "Dataset"
    assert m["conformsTo"] == "http://mlcommons.org/croissant/1.1"
    # @context must declare every namespace prefix the emitted keys use.
    assert set(m["@context"]) >= {"@vocab", "cr", "sc", "dct", "prov", "odrl"}


# --- file @ids: one per file, each a usable IRI reference --------------------
#
# A FileObject's @id is resolved against the manifest's base, and JSON-LD merges
# nodes that share an @id. mlcroissant 1.1.1 (run by hand on 2026-12-15) loaded two
# files named "a.csv" as ONE FileObject, silently dropping a file, and failed the
# whole manifest on an empty name (@id "" is the document itself), on "./a.csv" next
# to "a.csv" (dot segments resolve away) and on "a//b.csv" next to "a/b.csv".


def _ids(*names: str) -> list[str]:
    r = _resource()
    r.files = [FileEntry(name=n) for n in names]
    return [f["@id"] for f in croissant.render(r)["distribution"]]


def test_files_sharing_a_name_get_distinct_ids() -> None:
    # Figshare and DataONE packages can list two files under one name.
    assert _ids("a.csv", "b.csv", "a.csv", "a.csv") == ["a.csv", "b.csv", "a.csv#3", "a.csv#4"]
    # Positive control: distinct names keep their percent-encoded name as the @id.
    assert _ids("a.csv", "my file.csv") == ["a.csv", "my%20file.csv"]


def test_a_nameless_file_gets_an_id_that_is_not_the_document() -> None:
    # Dryad lists a file with no path as name "".
    assert _ids("a.csv", "", "") == ["a.csv", "#2", "#3"]


def test_dot_segments_in_a_name_do_not_resolve_away() -> None:
    # "./a.csv" and "x/../a.csv" would resolve to the same IRI as "a.csv", and ".."
    # to the manifest's parent directory; encoded, the "/" and "." stay literal.
    assert _ids("./a.csv", "a.csv", "x/../a.csv", ".", "..") == [
        ".%2Fa.csv",
        "a.csv",
        "x%2F..%2Fa.csv",
        "%2E",
        "%2E%2E",
    ]
    # Positive control: dots inside a segment and plain paths are unchanged.
    assert _ids("data/train-0.parquet", "a..b/.hidden", "/abs.csv", "dir/") == [
        "data/train-0.parquet",
        "a..b/.hidden",
        "/abs.csv",
        "dir/",
    ]


def test_an_empty_path_segment_is_encoded() -> None:
    # "a//b.csv" collapses to "a/b.csv" in mlcroissant; "//host/a" is a network-path
    # reference naming another host.
    assert _ids("a//b.csv", "a/b.csv", "//host/a") == ["a%2F%2Fb.csv", "a/b.csv", "%2F%2Fhost%2Fa"]


def test_a_name_with_a_lone_surrogate_still_renders() -> None:
    # json.loads turns a "\ud800" escape into a lone surrogate, and pydantic keeps it;
    # quote() raised UnicodeEncodeError on it, failing the whole manifest.
    r = _resource()
    r.files = [FileEntry(name="a\ud800.csv"), FileEntry(name="b.csv")]
    dist = croissant.render(r)["distribution"]
    assert [f["@id"] for f in dist] == ["a%ED%A0%80.csv", "b.csv"]
    assert dist[0]["name"] == "a\ud800.csv"  # the name itself is kept as given


def test_every_file_id_is_distinct_whatever_the_names() -> None:
    names = ["a.csv", "a.csv", "", "./a.csv", "a.csv#2", "%2E", ".", "a//b", "a%2F%2Fb"]
    ids = _ids(*names)
    assert len(set(ids)) == len(ids) == len(names)


def test_each_manifest_owns_its_context() -> None:
    # The @context was the module's own dict, shared by every manifest: a caller
    # that extended one manifest's context (or its nested "data" term) changed the
    # context of every manifest rendered after it, in the same server process.
    first = croissant.render(_resource())
    pristine = croissant.render(_resource())["@context"]
    assert pristine == first["@context"]  # positive control: same content
    first["@context"]["ex"] = "https://example.org/"
    first["@context"]["data"]["@type"] = "@id"
    later = croissant.render(_resource())["@context"]
    assert "ex" not in later
    assert later["data"] == {"@id": "cr:data", "@type": "@json"}
    assert later == pristine


def test_an_empty_digest_is_not_a_checksum() -> None:
    # "md5:" names an algorithm and no digest; emitting md5: "" claims the file's
    # MD5 is the empty string, which no download can match.
    r = _resource()
    r.files = [
        FileEntry(name="a.csv", checksum="md5:"),
        FileEntry(name="b.csv", checksum="sha256:"),
        FileEntry(name="c.csv", checksum="md5:ab12"),  # positive control
    ]
    dist = croissant.render(r)["distribution"]
    assert [{k: f[k] for k in ("md5", "sha256") if k in f} for f in dist] == [
        {},
        {},
        {"md5": "ab12"},
    ]
    assert [f["name"] for f in dist] == ["a.csv", "b.csv", "c.csv"]  # each still listed
