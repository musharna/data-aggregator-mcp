"""Edge inputs to record identity that once gave a wrong answer. Each test holds the
bad input beside the legitimate one."""

from __future__ import annotations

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
