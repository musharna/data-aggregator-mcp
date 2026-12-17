"""Property-based tests (Hypothesis) of record identity's invariants.

Records are drawn from small pools of sources, DOIs (bare, as resolver URLs, blank),
links, accessions, checksums (the empty file's among them), titles (composed and
decomposed) and authors, so that keys, checksums and fingerprints collide often and
every branch of the dedup and the collapse is reached. Deterministic
(``derandomize=True``, no example database), no I/O.
"""

from __future__ import annotations

import hashlib
import unicodedata
from collections import Counter

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from data_aggregator_mcp import _mirror
from data_aggregator_mcp.models import Creator, DataResource, FileEntry, Link

_SETTINGS = settings(
    max_examples=200,
    derandomize=True,
    database=None,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)

_SOURCES = ["zenodo", "dryad", "figshare", "nasacmr"]  # nasacmr is discovery-only
_DOIS = [None, "10.1/A", "10.1/a", "https://doi.org/10.1/A", "10.2/b", " ", "doi:"]
_LINK_TARGETS = ["10.1/a", "https://doi.org/10.3/C", "10.3/c", " ", "https://doi.org/"]
_ACCESSIONS = ["SRP1", "ERP2", "ST000001", "MSV000000001", "PRJNA9", "E-MTAB-1"]
_EMPTY_MD5 = "md5:" + hashlib.md5(b"", usedforsecurity=False).hexdigest()
_SUMS = ["md5:aa", "md5:bb", "sha256:cc", _EMPTY_MD5]
_TITLES = ["Atlas", "atlas!", "Données", unicodedata.normalize("NFD", "Données"), "दिल", "दाल"]
_AUTHORS = [None, "Ada Lovelace", "Lovelace, Ada", "Mary Somerville", "  "]


@st.composite
def _records(draw: st.DrawFn, max_size: int = 8) -> list[DataResource]:
    n = draw(st.integers(0, max_size))
    out = []
    for i in range(n):
        source = draw(st.sampled_from(_SOURCES))
        author = draw(st.sampled_from(_AUTHORS))
        out.append(
            DataResource(
                id=f"{draw(st.sampled_from(['', 'datacite:']))}{source}:{i}",
                source=source,
                kind=draw(st.sampled_from(["dataset", "sequencing_run"])),
                title=draw(st.sampled_from(_TITLES)),
                creators=[Creator(name=author)] if author is not None else [],
                year=draw(st.sampled_from([None, 2020, 2021])),
                doi=draw(st.sampled_from(_DOIS)),
                links=[
                    Link(rel=rel, target_id=t)
                    for rel, t in draw(
                        st.lists(
                            st.tuples(
                                st.sampled_from(["is_version_of", "is_identical_to", "cites"]),
                                st.sampled_from(_LINK_TARGETS),
                            ),
                            max_size=2,
                        )
                    )
                ],
                accessions=draw(st.lists(st.sampled_from(_ACCESSIONS), max_size=2)),
                files=[
                    FileEntry(name=f"f{k}", checksum=c, size=draw(st.sampled_from([None, 0, 5])))
                    for k, c in enumerate(draw(st.lists(st.sampled_from(_SUMS), max_size=2)))
                ],
                is_latest=draw(st.sampled_from([None, True, False])),
            )
        )
    return out


# --- normalize_title -------------------------------------------------------------------


@_SETTINGS
@given(st.text(max_size=40))
def test_the_title_key_is_canonical_whatever_the_text(text: str) -> None:
    """Idempotent, one form for canonically equal text, single-spaced and trimmed, and
    holding no character a word does not (punctuation is gone)."""
    key = _mirror.normalize_title(text)
    assert _mirror.normalize_title(key) == key
    assert _mirror.normalize_title(unicodedata.normalize("NFD", text)) == key
    assert _mirror.normalize_title(unicodedata.normalize("NFC", text)) == key
    assert key == key.strip() and "  " not in key
    assert all(ch == " " or _mirror._in_word(ch) for ch in key)


@_SETTINGS
@given(st.lists(st.text(alphabet=st.characters(categories=["L"]), min_size=1), max_size=4))
def test_the_author_key_does_not_depend_on_the_order_of_the_name(words: list[str]) -> None:
    """ "Family, Given" and "Given Family" are one key; no words is no key."""

    def rec(name: str) -> DataResource:
        return DataResource(
            id="z:1", source="z", kind="dataset", title="t", creators=[Creator(name=name)]
        )

    forward = _mirror.first_author_name_key(rec(" ".join(words)))
    backward = _mirror.first_author_name_key(rec(", ".join(reversed(words))))
    assert forward == backward
    assert (forward is None) == (not _mirror.normalize_title(" ".join(words)))


# --- deposit_key and dedup -------------------------------------------------------------


@_SETTINGS
@given(_records())
def test_a_deposit_key_always_names_something(records: list[DataResource]) -> None:
    for r in records:
        key = _mirror.deposit_key(r)
        if key is None:
            continue
        prefix, _, rest = key.partition(":")
        assert prefix in {"doi", "study"} and rest and rest == rest.strip(), key
        if prefix == "doi":
            assert rest == rest.casefold() and not rest.startswith(("http", "doi:"))


@_SETTINGS
@given(_records(), st.randoms(use_true_random=False))
def test_deposit_dedup_keeps_one_best_copy_per_deposit_and_every_unkeyed_record(
    records: list[DataResource], rnd: object
) -> None:
    out = _mirror.dedup_by_deposit(records)
    # A sub-list of the input, in input order for the keyed records.
    assert all(any(o is r for r in records) for o in out)
    keys = [_mirror.deposit_key(r) for r in out]
    keyed = [k for k in keys if k is not None]
    assert len(keyed) == len(set(keyed))
    assert set(keyed) == {k for r in records if (k := _mirror.deposit_key(r)) is not None}
    assert [r for r in out if _mirror.deposit_key(r) is None] == [
        r for r in records if _mirror.deposit_key(r) is None
    ]
    for r, k in zip(out, keys, strict=True):
        if k is not None:
            group = [x for x in records if _mirror.deposit_key(x) == k]
            assert _mirror._rank(r, k) == max(_mirror._rank(x, k) for x in group)
            # Ties go to the first seen.
            assert r is next(x for x in group if _mirror._rank(x, k) == _mirror._rank(r, k))
    assert _mirror.dedup_by_deposit(out) == out
    # The deposits kept do not depend on the order the records arrive in.
    shuffled = list(records)
    rnd.shuffle(shuffled)  # type: ignore[attr-defined]
    assert {_mirror.deposit_key(r) for r in _mirror.dedup_by_deposit(shuffled)} == set(keys)


@_SETTINGS
@given(_records())
def test_doi_dedup_keeps_one_most_fetchable_record_per_doi(records: list[DataResource]) -> None:
    out = _mirror.dedup_by_doi(records)
    dois = [_mirror._doi_key(r.doi) for r in out]
    assert len([d for d in dois if d]) == len({d for d in dois if d})
    assert sum(d is None for d in dois) == sum(_mirror._doi_key(r.doi) is None for r in records)
    for r, d in zip(out, dois, strict=True):
        if d is not None:
            same = [x for x in records if _mirror._doi_key(x.doi) == d]
            assert _mirror.fetch_priority(r) == max(map(_mirror.fetch_priority, same))


# --- collapse_mirrors ------------------------------------------------------------------


def _groups(out: list[DataResource]) -> set[frozenset[str]]:
    return {frozenset([r.id, *(m.id for m in r.mirrors)]) for r in out}


@_SETTINGS
@given(_records(), st.randoms(use_true_random=False))
def test_collapse_partitions_the_input_into_cross_source_groups(
    records: list[DataResource], rnd: object
) -> None:
    out = _mirror.collapse_mirrors(records)
    by_id = {r.id: r for r in records}
    # Every record is either a survivor or one survivor's mirror, exactly once.
    seen = Counter(i for g in _groups(out) for i in g)
    assert sorted(seen) == sorted(by_id) and set(seen.values()) <= {1}
    assert len(out) + sum(len(r.mirrors) for r in out) == len(records)
    for r in out:
        # A group holds at most one record per source, and the survivor ranks best.
        sources = [r.source, *(m.source for m in r.mirrors)]
        assert len(sources) == len(set(sources))
        members = [r, *(by_id[m.id] for m in r.mirrors)]
        assert _mirror.survivor_rank(r) == min(map(_mirror.survivor_rank, members))
        # The survivor is the record it was, with its mirrors set; mirrors copy the member.
        assert r.model_copy(update={"mirrors": []}) == by_id[r.id].model_copy(
            update={"mirrors": []}
        )
        assert all((m.source, m.doi) == (by_id[m.id].source, by_id[m.id].doi) for m in r.mirrors)
        # A member shares a data checksum or a full fingerprint with another member.
        if r.mirrors:
            for x in members:
                assert any(
                    y is not x
                    and (
                        _mirror.checksums(x) & _mirror.checksums(y)
                        or (
                            _mirror.fingerprint_key(x) is not None
                            and _mirror.fingerprint_key(x) == _mirror.fingerprint_key(y)
                        )
                    )
                    for y in records
                    if y.source != x.source
                )
    # Survivors keep the order of each group's earliest record.
    first = {r.id: i for i, r in enumerate(records)}
    earliest = [min(first[i] for i in [r.id, *(m.id for m in r.mirrors)]) for r in out]
    assert earliest == sorted(earliest)
    # The groups do not depend on the order the records arrive in.
    shuffled = list(records)
    rnd.shuffle(shuffled)  # type: ignore[attr-defined]
    assert _groups(_mirror.collapse_mirrors(shuffled)) == _groups(out)


@_SETTINGS
@given(_records())
def test_records_of_one_source_never_fold(records: list[DataResource]) -> None:
    one = [r.model_copy(update={"source": "zenodo"}) for r in records]
    assert _mirror.collapse_mirrors(one) == [r.model_copy(update={"mirrors": []}) for r in one]


@_SETTINGS
@given(_records())
def test_an_empty_file_or_a_blank_doi_is_never_an_identity(records: list[DataResource]) -> None:
    """The three fixes of 2026-12-15 as properties: no checksum of an empty file is a
    match signal, and no blank or prefix-only DOI is a key."""
    for r in records:
        assert all(
            c.lower() != _EMPTY_MD5 and any(f.checksum == c and f.size != 0 for f in r.files)
            for c in _mirror.checksums(r)
        )
        if r.doi is not None and not r.doi.strip(" doi:"):
            assert _mirror._doi_key(r.doi) is None
