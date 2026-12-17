"""Property tests of ``croissant.render``'s invariants over generated records.

Deterministic (``derandomize=True``, no example database) and bounded, like
``tests/test_fuzz_properties.py``, so a red run is reproducible and CI runs it. The
alphabets lean on the characters that broke the export before (space, ``.``, ``/``,
``#``, ``?``, ``%``, ``<``, a lone surrogate): uniform text almost never builds
``./a`` or two equal names.
"""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import quote, unquote, urljoin

from hypothesis import example, given, settings
from hypothesis import strategies as st

from data_aggregator_mcp import croissant
from data_aggregator_mcp.models import Creator, DataResource, FileEntry, Link

_PROPS = settings(max_examples=300, derandomize=True, database=None, deadline=None)

# "~" is left out of names so no name can spell the base's own directory: a name
# with a leading "/" is an absolute path, which could otherwise resolve onto a
# sibling's IRI under that one base.
_BASE = "https://example.org/~base~/manifest.json"
_TRICKY = [".", "/", " ", "#", "?", "%", ":", "a", "b", "é", "\ud800", "\t", "<", "_"]
_name = st.text(st.sampled_from(_TRICKY), max_size=8) | st.text(
    st.characters(exclude_categories=(), exclude_characters="~"), max_size=8
)
_target = st.text(st.sampled_from([*_TRICKY, "1", "0", '"', "{", " ", ">"]), max_size=10)
_doi = st.builds(lambda s: "10." + s, _target)
_ALL_RELS = sorted(croissant._DERIVATION_RELS) + ["is_supplement_to", "cites", "part_of"]
_NOT_IRI = re.compile(r'[\s\x00-\x1f\x7f"<>\\^`{|}]')


def _record(**kw: Any) -> DataResource:
    return DataResource(id="zenodo:1", source="zenodo", kind="dataset", title="T", **kw)


def _no_none(value: Any) -> bool:
    if isinstance(value, dict):
        return all(v is not None and _no_none(v) for v in value.values())
    if isinstance(value, list):
        return all(v is not None and _no_none(v) for v in value)
    return True


# --- FileObjects ----------------------------------------------------------------


@_PROPS
@given(st.lists(_name, max_size=8))
@example(["a.csv", "a.csv"])
@example(["", ""])
@example(["./a.csv", "a.csv", "x/../a.csv", ".", ".."])
@example(["a//b", "a/b", "//h/a"])
@example(["a.csv", "a.csv", "a.csv#2"])
def test_every_file_is_listed_once_under_its_own_id(names: list[str]) -> None:
    dist = croissant.render(_record(files=[FileEntry(name=n) for n in names]))["distribution"]
    # Every file is listed, in order, under the name it was given.
    assert [f["name"] for f in dist] == names
    ids = [f["@id"] for f in dist]
    # No two files share an @id, and none is the manifest itself...
    assert len(set(ids)) == len(ids)
    resolved = [urljoin(_BASE, i) for i in ids]
    # ...even after resolution against a base (dot segments, network paths).
    assert len(set(resolved)) == len(ids)
    assert _BASE not in resolved
    for file_id in ids:
        path = file_id.partition("#")[0]
        assert ":" not in file_id  # never a scheme, so never absolute or a blank node
        assert not re.search(r"\s", file_id)  # mlcroissant refuses whitespace
        assert "//" not in path  # mlcroissant collapses an empty segment
        assert not {".", ".."} & set(path.split("/"))  # nothing resolves away
        file_id.encode("ascii")  # every other character is percent-encoded


@_PROPS
@given(st.lists(_name, max_size=8, unique=True))
def test_a_distinct_well_formed_name_keeps_its_percent_encoded_id(names: list[str]) -> None:
    dist = croissant.render(_record(files=[FileEntry(name=n) for n in names]))["distribution"]
    for name, f in zip(names, dist, strict=True):
        encoded = quote(name, errors="surrogatepass")
        segments = encoded.split("/")
        if encoded and "//" not in encoded and not {".", ".."} & set(segments):
            assert f["@id"] == encoded
        # Whatever form the @id took, it decodes back to the name.
        assert unquote(f["@id"].partition("#")[0], errors="surrogatepass") == name


@_PROPS
@given(
    algo=st.sampled_from(["md5", "sha256", "sha1", "MD5", "md", ""]),
    digest=st.text(st.sampled_from("0af:"), max_size=6),
    size=st.none() | st.integers(min_value=-(2**70), max_value=2**70),
)
def test_a_file_carries_exactly_the_checksum_and_size_it_was_given(
    algo: str, digest: str, size: int | None
) -> None:
    f = croissant.render(
        _record(files=[FileEntry(name="a", checksum=f"{algo}:{digest}", size=size)])
    )["distribution"][0]
    expected = {algo: digest} if algo in ("md5", "sha256") and digest else {}
    assert {k: f[k] for k in ("md5", "sha256", "sha1", "MD5") if k in f} == expected
    if size is None:
        assert "contentSize" not in f
    else:
        assert f["contentSize"] == f"{size} B"


# --- links and DOIs -------------------------------------------------------------


@_PROPS
@given(st.lists(st.tuples(st.sampled_from(_ALL_RELS), _target | _doi), max_size=6))
def test_derivation_links_become_iris_in_order(links: list[tuple[str, str]]) -> None:
    m = croissant.render(_record(links=[Link(rel=rel, target_id=t) for rel, t in links]))
    derived = [t for rel, t in links if rel in croissant._DERIVATION_RELS]
    if not derived:
        assert "prov:wasDerivedFrom" not in m
        return
    ids = [entry["@id"] for entry in m["prov:wasDerivedFrom"]]
    assert len(ids) == len(derived)  # one per derivation link, none for any other rel
    for target, at_id in zip(derived, ids, strict=True):
        assert not _NOT_IRI.search(at_id)
        if target.startswith("10."):
            assert at_id.startswith("https://doi.org/")
            suffix = at_id.removeprefix("https://doi.org/")
            assert "#" not in suffix and "?" not in suffix
        else:
            suffix = at_id
        if "%" not in target:  # a literal "%" is kept, so only then is decoding exact
            assert unquote(suffix, errors="surrogatepass") == target


@_PROPS
@given(_doi | _target)
@example("10.1016/S0140-6736(20)30183-5")
def test_the_identifier_is_a_doi_org_url_naming_the_doi(doi: str) -> None:
    identifier = croissant.render(_record(doi=doi or None)).get("identifier")
    if not doi:
        assert identifier is None
        return
    assert identifier.startswith("https://doi.org/")
    suffix = identifier.removeprefix("https://doi.org/")
    assert not re.search(r'[\s"<>\\^`{|}#?]', suffix)
    if "%" not in doi:
        assert unquote(suffix, errors="surrogatepass") == doi
    if not re.search(r'[\s"<>\\^`{|}#?%]', doi):
        assert suffix == doi  # a DOI that is already an IRI path is written as is


# --- the whole manifest ---------------------------------------------------------


_RECORDS = st.builds(
    _record,
    description=st.none() | _name,
    doi=st.none() | _doi,
    subjects=st.lists(_name, max_size=3),
    license=st.none() | _name,
    year=st.none() | st.integers(min_value=-5, max_value=3000),
    last_updated=st.none() | _name,
    creators=st.lists(
        st.builds(Creator, name=_name, orcid=st.none() | st.just("0000-0002-1825-0097")),
        max_size=3,
    ),
    citation=st.none() | _name | st.just("@dataset{a}"),
    links=st.lists(
        st.builds(Link, rel=st.sampled_from(_ALL_RELS), target_id=_target | _doi), max_size=3
    ),
    files=st.lists(
        st.builds(
            FileEntry,
            name=_name,
            url=st.none() | _name,
            mime=st.none() | _name,
            size=st.none() | st.integers(),
            checksum=st.none() | _name,
        ),
        max_size=4,
    ),
)


@_PROPS
@given(_RECORDS)
def test_any_record_renders_to_one_json_manifest(record: DataResource) -> None:
    m = croissant.render(record)
    json.dumps(m)  # total: every record renders to JSON
    assert croissant.render(record) == m  # and to the same manifest every time
    assert _no_none(m)  # an absent field is no key, never a null
    assert m["@context"] == croissant._CONTEXT
    assert m["@context"] is not croissant._CONTEXT
    assert m["@type"] == "Dataset" and m["conformsTo"] == "http://mlcommons.org/croissant/1.1"
    assert m["name"] == record.title
    named = [c for c in record.creators if c.name.strip()]
    assert [c["name"] for c in m.get("creator", [])] == [c.name for c in named]
    agents = m.get("prov:wasAttributedTo", [])
    assert [("@id" in a) for a in agents] == [c.orcid is not None for c in named]
    assert len(m["distribution"]) == len(record.files)
    assert ("citeAs" in m) == bool(record.citation and record.citation.startswith("@"))
