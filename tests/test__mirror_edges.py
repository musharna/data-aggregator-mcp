"""Edge inputs to record identity that once gave a wrong answer: an identity link that
names no DOI, a file whose checksum is that of no bytes, and a title whose letters
carry combining marks. Each test holds the bad input beside the legitimate one."""

from __future__ import annotations

import hashlib
import unicodedata

import pytest

from data_aggregator_mcp import _mirror
from data_aggregator_mcp.models import Creator, DataResource, FileEntry, Link


def _rec(
    id_: str,
    source: str,
    *,
    doi: str | None = None,
    links: tuple[str, ...] = (),
    files: tuple[FileEntry, ...] = (),
    title: str = "",
    author: str | None = None,
    year: int | None = None,
) -> DataResource:
    return DataResource(
        id=id_,
        source=source,
        kind="dataset",
        title=title or f"title of {id_}",
        doi=doi,
        links=[Link(rel="is_version_of", target_id=t) for t in links],
        files=list(files),
        creators=[Creator(name=author)] if author else [],
        year=year,
    )


# --- an identity that names nothing -------------------------------------------------

BLANK_TARGETS = [" ", "", "https://doi.org/", "http://dx.doi.org/", "doi:", " DOI: "]


@pytest.mark.parametrize("target", BLANK_TARGETS)
def test_an_identity_link_naming_no_doi_does_not_key_the_record(target: str) -> None:
    """DataCite keeps any non-empty ``relatedIdentifier``, so ``" "`` or a bare resolver
    URL reached ``deposit_key`` and keyed the record as ``"doi:"``: every such record on
    a page became one deposit and all but one were dropped."""
    blank = _rec("zenodo:1", "zenodo", links=(target,))
    assert _mirror.deposit_key(blank) is None
    # Only the link is skipped: the record's own DOI, or a later real link, still keys it.
    assert _mirror.deposit_key(_rec("zenodo:1", "zenodo", doi="10.1/A", links=(target,))) == (
        "doi:10.1/a"
    )
    assert _mirror.deposit_key(_rec("zenodo:1", "zenodo", links=(target, "10.1/C"))) == (
        "doi:10.1/c"
    )


def test_unrelated_records_with_blank_identity_links_all_stay_hits() -> None:
    recs = [
        _rec("zenodo:1", "zenodo", links=(" ",)),
        _rec("figshare:2", "figshare", links=("https://doi.org/",)),
        _rec("dryad:3", "dryad", links=("doi:",)),
    ]
    assert _mirror.dedup_by_deposit(recs) == recs
    # Positive control: two copies naming one concept DOI, written two ways, are one hit.
    copies = [
        _rec("zenodo:4", "zenodo", doi="10.5281/zenodo.4", links=("10.5281/zenodo.3",)),
        _rec("datacite:x", "figshare", links=("https://doi.org/10.5281/ZENODO.3",)),
    ]
    assert _mirror.dedup_by_deposit(copies) == copies[:1]


def test_an_own_doi_naming_nothing_does_not_key_the_record() -> None:
    blank = [_rec("zenodo:1", "zenodo", doi=" "), _rec("dryad:2", "dryad", doi="doi:")]
    assert [_mirror.deposit_key(r) for r in blank] == [None, None]
    assert _mirror.dedup_by_deposit(blank) == blank
    assert _mirror.dedup_by_doi(blank) == blank
    # Positive control: one DOI, written bare and as a resolver URL, is one deposit, and
    # the copy whose own DOI it is wins over the copy that only points at it.
    own = _rec("figshare:own", "figshare", doi="https://doi.org/10.6084/M9.X")
    pointer = _rec("figshare:v1", "figshare", doi="10.6084/m9.x.v1", links=("10.6084/m9.x",))
    assert _mirror.deposit_key(own) == _mirror.deposit_key(pointer) == "doi:10.6084/m9.x"
    assert _mirror.dedup_by_deposit([pointer, own]) == [own]
    assert _mirror.dedup_by_doi([own, _rec("zenodo:9", "zenodo", doi="10.6084/m9.x")]) == [own]


# --- a checksum of no bytes ------------------------------------------------------------

EMPTY_DIGESTS = [
    f"{algo}:{hashlib.new(algo, b'').hexdigest()}" for algo in ("md5", "sha1", "sha256", "sha512")
]


@pytest.mark.parametrize("digest", [*EMPTY_DIGESTS, EMPTY_DIGESTS[0].upper()])
def test_a_shared_empty_file_does_not_make_two_datasets_mirrors(digest: str) -> None:
    """Two unrelated deposits that each hold an empty file (a ``.gitkeep``, an empty
    README) shared its checksum, so ``collapse_mirrors`` folded one into the other and
    the second dataset vanished from the page."""
    a = _rec("zenodo:1", "zenodo", files=(FileEntry(name=".gitkeep", checksum=digest),))
    b = _rec("dryad:2", "dryad", files=(FileEntry(name="empty.txt", checksum=digest),))
    assert _mirror.checksums(a) == set()
    assert [r.id for r in _mirror.collapse_mirrors([a, b])] == ["zenodo:1", "dryad:2"]


def test_a_file_declared_empty_identifies_nothing_but_a_shared_data_file_does() -> None:
    """A size of 0 says no bytes whatever the checksum reads; a non-empty file shared by
    two sources is still a mirror (positive control)."""
    empty = FileEntry(name="x", size=0, checksum="md5:0123456789abcdef0123456789abcdef")
    data = FileEntry(name="d.csv", size=10, checksum="md5:fedcba9876543210fedcba9876543210")
    a = _rec("zenodo:1", "zenodo", files=(empty,))
    b = _rec("dryad:2", "dryad", files=(empty,))
    assert [r.id for r in _mirror.collapse_mirrors([a, b])] == ["zenodo:1", "dryad:2"]
    a2 = _rec("zenodo:1", "zenodo", files=(empty, data))
    b2 = _rec("dryad:2", "dryad", files=(data,))
    assert _mirror.checksums(a2) == {data.checksum}
    out = _mirror.collapse_mirrors([a2, b2])
    assert [r.id for r in out] == ["zenodo:1"]
    assert [m.id for m in out[0].mirrors] == ["dryad:2"]


# --- combining marks are letters, not punctuation ---------------------------------------


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("दिल", "दाल"),  # Hindi "heart" and "lentil": the vowel signs differ
        ("कील", "किल"),
        ("ปู", "ปี"),  # Thai "crab" and "year"
    ],
)
def test_words_differing_only_in_a_combining_mark_are_different_titles(a: str, b: str) -> None:
    """``[^\\w\\s]`` treats a combining mark (a Devanagari or Thai vowel sign) as
    punctuation, so these distinct words normalized to the same key and two datasets
    with the same author and year folded as mirrors."""
    assert _mirror.normalize_title(a) != _mirror.normalize_title(b)
    x = _rec("zenodo:1", "zenodo", title=a, author="Ada Lovelace", year=2020)
    y = _rec("dryad:2", "dryad", title=b, author="Ada Lovelace", year=2020)
    assert [r.id for r in _mirror.collapse_mirrors([x, y])] == ["zenodo:1", "dryad:2"]
    # Positive control: the same title in both sources folds.
    y_same = y.model_copy(update={"title": a})
    assert [r.id for r in _mirror.collapse_mirrors([x, y_same])] == ["zenodo:1"]


def test_one_title_in_composed_and_decomposed_form_is_one_title() -> None:
    """NFD splits "é" into "e" and a combining accent; the accent was dropped as
    punctuation, so "Données" read as two words and the same deposit, served composed by
    one repository and decomposed by another, did not fold."""
    title, author = "Données café — Île-de-France", "Éloïse Müller"
    nfd = unicodedata.normalize("NFD", title)
    assert nfd != title
    assert (
        _mirror.normalize_title(nfd)
        == _mirror.normalize_title(title)
        == ("données café île de france")
    )
    x = _rec("zenodo:1", "zenodo", title=title, author=author, year=2021)
    y = _rec("dryad:2", "dryad", title=nfd, author=unicodedata.normalize("NFD", author), year=2021)
    out = _mirror.collapse_mirrors([x, y])
    assert [r.id for r in out] == ["zenodo:1"]
    # Punctuation is still dropped and case still folded.
    assert _mirror.normalize_title("  The  RNA-seq (v2): data!  ") == "the rna seq v2 data"
