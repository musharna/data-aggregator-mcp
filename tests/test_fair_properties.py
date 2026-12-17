"""Properties of the FAIR-score enricher (fair.assess), driven with Hypothesis.

The oracle is the module's own contract, recomputed here from the indicator table:
each dimension score is ``round(100 * passed-weight / total-weight)`` over the
indicators that raised no gap, the overall score is ``round`` of their mean, every
score is 0-100, ``gaps`` are the failed indicators' messages in table order, and
``assess`` is pure. Adding metadata never removes a pass, since every predicate asks
whether something is there. Deterministic (``derandomize=True``, no example database),
so it runs in the ordinary suite.
"""

from __future__ import annotations

import string

from hypothesis import given, settings
from hypothesis import strategies as st

from data_aggregator_mcp import fair
from data_aggregator_mcp.license_compat import normalize_spdx
from data_aggregator_mcp.models import (
    Creator,
    DataResource,
    FileEntry,
    FundingRef,
    Link,
    Taxon,
)

_SETTINGS = settings(max_examples=200, derandomize=True, database=None, deadline=None)

# Text that reaches every predicate's edge: empty, blank (ASCII and Unicode), the
# licence vocabulary, URLs on real and hostile hosts, file names with and without a
# known or compressed extension, and arbitrary Unicode.
_SEEDS = (
    "",
    " ",
    "\t\n",
    " ",
    "MIT",
    "mit.",
    "cc-by-4.0",
    "CC BY 4.0",
    "Creative Commons Attribution 4.0 International",
    "Public Domain",
    "see LICENSE.txt",
    "submitted by the authors",
    "https://creativecommons.org/licenses/by/4.0/",
    "http://evil.example.com/creativecommons.org/licenses/by/4.0/",
    "https://spdx.org/licenses/MIT.html",
    "ftp://ftp.example.org/d",
    "s3://bucket/d",
    "reads.fastq.gz",
    "table.CSV",
    "blob.bin",
    "bundle.tar.gz",
    "10.5281/zenodo.1",
)
_text = st.one_of(st.sampled_from(_SEEDS), st.text(max_size=30))
_opt_text = st.none() | _text
_files = st.lists(
    st.builds(FileEntry, name=_text, mime=_opt_text, url=_opt_text),
    max_size=3,
)


@st.composite
def _resources(draw: st.DrawFn) -> DataResource:
    return DataResource(
        id="x:1",
        source="x",
        kind="dataset",
        title=draw(_text),
        description=draw(_opt_text),
        creators=draw(st.lists(st.builds(Creator, name=_text), max_size=2)),
        funding=draw(st.lists(st.builds(FundingRef, funder=_text), max_size=2)),
        doi=draw(_opt_text),
        identifiers=draw(st.dictionaries(st.sampled_from(["doi", "pmid"]), _text, max_size=2)),
        accessions=draw(st.lists(_text, max_size=2)),
        taxa=draw(st.lists(st.builds(Taxon, taxid=st.integers(1, 10**6), name=_text), max_size=2)),
        subjects=draw(st.lists(_text, max_size=2)),
        license=draw(_opt_text),
        files=draw(_files),
        links=draw(st.lists(st.builds(Link, rel=_text, target_id=_text), max_size=2)),
        last_updated=draw(_opt_text),
    )


_DIMS = ("findable", "accessible", "interoperable", "reusable")
_GAPS = {ind.gap for ind in fair.INDICATORS}


@_SETTINGS
@given(_resources())
def test_scores_are_the_documented_formula_over_the_gaps(r):
    fa = fair.assess(r)
    failed = set(fa.gaps)
    assert failed <= _GAPS
    # Gaps are the failed indicators' messages, once each, in table order.
    assert fa.gaps == [ind.gap for ind in fair.INDICATORS if ind.gap in failed]
    assert fa.assessed == len(fair.INDICATORS)
    dims = {}
    for dim in _DIMS:
        inds = [ind for ind in fair.INDICATORS if ind.dim == dim]
        passed = sum(ind.weight for ind in inds if ind.gap not in failed)
        dims[dim] = round(100 * passed / sum(ind.weight for ind in inds))
        assert getattr(fa, dim) == dims[dim]
        assert 0 <= dims[dim] <= 100
    assert fa.score == round(sum(dims.values()) / len(_DIMS))
    assert 0 <= fa.score <= 100
    # The two justified constants never raise a gap.
    assert not any("RDA-F4-01M" in g or "RDA-A2-01M" in g for g in fa.gaps)


@_SETTINGS
@given(_resources())
def test_assess_is_pure(r):
    before = r.model_dump()
    first = fair.assess(r)
    assert r.model_dump() == before  # the input is not mutated
    assert fair.assess(r) == first  # and the answer does not change


@_SETTINGS
@given(_resources(), _resources())
def test_adding_metadata_never_removes_a_pass(r, extra):
    """Every predicate asks whether something is present, so a record with more of
    each list (and a value where it had none) has a subset of the gaps."""
    more = r.model_copy(
        update={
            "creators": r.creators + extra.creators,
            "funding": r.funding + extra.funding,
            "identifiers": {**extra.identifiers, **r.identifiers},
            "accessions": r.accessions + extra.accessions,
            "taxa": r.taxa + extra.taxa,
            "subjects": r.subjects + extra.subjects,
            "files": r.files + extra.files,
            "links": r.links + extra.links,
            "doi": r.doi or extra.doi,
            "description": r.description or extra.description,
            "license": r.license or extra.license,
            "last_updated": r.last_updated or extra.last_updated,
        }
    )
    assert set(fair.assess(more).gaps) <= set(fair.assess(r).gaps)
    for dim in _DIMS:
        assert getattr(fair.assess(more), dim) >= getattr(fair.assess(r), dim)


_blank = st.text(alphabet=" \t\n\r  　", max_size=6)


@_SETTINGS
@given(_resources(), _blank)
def test_blank_text_counts_as_absent(r, blank):
    """Whitespace in a text field scores as the field missing, and a blank entry in a
    list of text, a blank identifier or a file with a blank URL and MIME type adds
    nothing."""
    for field in ("doi", "description", "license", "last_updated"):
        absent = fair.assess(r.model_copy(update={field: None}))
        assert fair.assess(r.model_copy(update={field: blank})) == absent
    no_title = fair.assess(r.model_copy(update={"title": ""}))
    assert fair.assess(r.model_copy(update={"title": blank})) == no_title
    padded = r.model_copy(
        update={
            "subjects": [*r.subjects, blank],
            "accessions": [blank, *r.accessions],
            "identifiers": {"blank-id": blank, **r.identifiers},
            # A name that no known extension ends with, so only url and mime are read.
            "files": [*r.files, FileEntry(name="blob.bin", url=blank, mime=blank)],
        }
    )
    assert fair.assess(padded) == fair.assess(r)


@_SETTINGS
@given(_text)
def test_a_licence_license_compat_reads_is_machine_readable(lic):
    """R1.1-03M agrees with the licence reader resolve(use=...) reports from: a string
    it maps to an SPDX id never gets "no machine-readable licence id"."""
    if normalize_spdx(lic) is not None:
        assert fair._machine_readable_license(lic) is True


@_SETTINGS
@given(_text, _blank, _blank)
def test_machine_readable_licence_ignores_padding(lic, left, right):
    assert fair._machine_readable_license(left + lic + right) is fair._machine_readable_license(lic)


@_SETTINGS
@given(st.text(alphabet=string.ascii_letters + string.digits + " -.+/:", max_size=40))
def test_machine_readable_licence_ignores_ascii_case(lic):
    machine = fair._machine_readable_license(lic)
    assert fair._machine_readable_license(lic.upper()) is machine
    assert fair._machine_readable_license(lic.lower()) is machine


@_SETTINGS
@given(_text)
def test_machine_readable_implies_a_licence_is_present(lic):
    """R1.1-03M never passes where R1.1-01M fails: a machine id is a licence."""
    ids = {
        g
        for g in fair.assess(
            DataResource(id="x:1", source="x", kind="d", title="t", license=lic)
        ).gaps
    }
    machine = "no machine-readable licence id (RDA-R1.1-03M)" not in ids
    present = "no reuse licence (RDA-R1.1-01M)" not in ids
    assert not machine or present


@_SETTINGS
@given(st.sampled_from(fair._KNOWN_EXTS), st.sampled_from(("", *fair._COMPRESSION_EXTS)), _text)
def test_known_format_is_read_under_one_compression_suffix(ext, comp, stem):
    """R1.3: a known extension, optionally under one compression suffix, in any case,
    passes; the same name with an archive suffix after it does not."""
    stem = stem.replace(".", "_")
    on = DataResource(
        id="x:1",
        source="x",
        kind="d",
        title="t",
        files=[FileEntry(name=f"{stem}{ext}{comp}".upper())],
    )
    assert "RDA-R1.3-01D" not in " ".join(fair.assess(on).gaps)
    off = on.model_copy(update={"files": [FileEntry(name=f"{stem}{ext}{comp}.zip")]})
    assert "RDA-R1.3-01D" in " ".join(fair.assess(off).gaps)
