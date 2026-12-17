"""Property-based tests of `relate.detect` and its key functions (Hypothesis).

The records are generated so that each id and each DOI belongs to one record (an id
`zenodo:k` carries the DOI `10.5281/zenodo.k`), the only addresses records share are
accessions, and no link or successor names an accession. Under that premise nothing
depends on which record wrote an address first, and the invariants below are exact:

- every hint connects two or more distinct input records, never a record to itself;
- a hint is never reported twice, and kinds come in the documented order;
- the hints do not depend on the order of the records, nor on a record given twice;
- each accession held by two or more records is one hint naming exactly those holders;
- a version edge is reported as a cycle exactly when its older record lies on a
  cycle of `superseded_by`, which is checked by a walk written here, not `_reaches`.

Deterministic (``derandomize=True``, no example database), so a red run reproduces.
"""

from __future__ import annotations

import re
from collections import Counter

from hypothesis import given, settings
from hypothesis import strategies as st

from data_aggregator_mcp import relate as relate_mod
from data_aggregator_mcp.models import DataResource, JoinHint, Link

_SETTINGS = settings(max_examples=300, derandomize=True, database=None, deadline=None)

_KIND_ORDER = ("shared_accession", "shared_identifier", "explicit_link", "version_lineage")
_ACCESSIONS = ("PRJNA1", "prjna1", " PRJNA1 ", "GSE5", "SRP9", "", "  ")
_RELS = ("references", "has_data", "is_supplement_to")
_PMIDS = ("5", " 5", "7", "")


def _case(draw: st.DrawFn, s: str) -> str:
    """`s` with each ASCII letter in a drawn case."""
    flips = draw(st.lists(st.booleans(), min_size=len(s), max_size=len(s)))
    return "".join(c.upper() if f else c for c, f in zip(s, flips, strict=True))


@st.composite
def _address(draw: st.DrawFn, k: int) -> str:
    """One way a record's metadata may name record `zenodo:k`: its id, its DOI in any
    resolver form and case, or its Zenodo landing page with the host in any case."""
    doi = f"10.5281/zenodo.{k}"
    return draw(
        st.sampled_from(
            [
                f"zenodo:{k}",
                doi,
                _case(draw, f"doi:{doi}"),
                f"doi: {doi}",
                _case(draw, f"https://doi.org/{doi}"),
                _case(draw, "https://zenodo.org") + f"/records/{k}",
                f"  zenodo.org/record/{k}  ",
            ]
        )
    )


@st.composite
def _resources(draw: st.DrawFn) -> list[DataResource]:
    ks = draw(st.lists(st.integers(1, 8), min_size=0, max_size=6, unique=True))

    def ref() -> str:
        # a record of the set (possibly the record itself), or one outside it
        return draw(_address(draw(st.sampled_from([*ks, 99]) if ks else st.just(99))))

    out = []
    for k in ks:
        out.append(
            DataResource(
                id=f"zenodo:{k}",
                source="zenodo",
                kind="dataset",
                title=f"record {k}",
                doi=draw(st.sampled_from([None, f"10.5281/zenodo.{k}"])),
                accessions=draw(st.lists(st.sampled_from(_ACCESSIONS), max_size=3)),
                identifiers=draw(
                    st.dictionaries(st.sampled_from(["pmid", "taxid"]), st.sampled_from(_PMIDS))
                ),
                superseded_by=ref() if draw(st.booleans()) else None,
                links=[
                    Link(rel=draw(st.sampled_from(_RELS)), target_id=ref())
                    for _ in range(draw(st.integers(0, 3)))
                ],
            )
        )
    return out


def _canon(h: JoinHint) -> tuple:
    """What a hint asserts, without what may legitimately vary with input order: which
    holder's spelling of a shared value is shown, the order of its holders, and which
    edge of a version cycle was met first."""
    if h.kind == "shared_accession":
        return (h.kind, frozenset(h.resources), relate_mod._norm(h.key))
    if h.kind == "shared_identifier":
        return (h.kind, frozenset(h.resources), relate_mod._norm(h.key), h.evidence.split()[0])
    if h.kind == "version_lineage" and "cycle" in h.evidence:
        return (h.kind, frozenset(h.resources), "cycle")
    return (h.kind, tuple(h.resources), h.key, h.evidence, h.suggestion)


@_SETTINGS
@given(_resources(), st.randoms(use_true_random=False))
def test_detect_invariants(rs: list[DataResource], rnd) -> None:
    hints = relate_mod.detect(rs)
    ids = {r.id for r in rs}
    for h in hints:
        assert len(h.resources) >= 2, h
        assert len(set(h.resources)) == len(h.resources), h  # never a record with itself
        assert set(h.resources) <= ids, h
    assert len({_canon(h) for h in hints}) == len(hints), hints
    ranks = [_KIND_ORDER.index(h.kind) for h in hints]
    assert ranks == sorted(ranks)

    # a record given twice changes nothing, not even the order of the hints
    assert relate_mod.detect(rs + rs) == hints
    shuffled = list(rs)
    rnd.shuffle(shuffled)
    assert Counter(map(_canon, relate_mod.detect(shuffled))) == Counter(map(_canon, hints))
    assert Counter(map(_canon, relate_mod.detect(rs[::-1]))) == Counter(map(_canon, hints))


@_SETTINGS
@given(_resources())
def test_each_shared_accession_is_one_hint_naming_exactly_its_holders(
    rs: list[DataResource],
) -> None:
    holders: dict[str, set[str]] = {}
    for r in rs:
        for a in r.accessions:
            if a.strip():
                holders.setdefault(a.strip().lower(), set()).add(r.id)
    expected = {(acc, frozenset(h)) for acc, h in holders.items() if len(h) >= 2}
    got = [h for h in relate_mod.detect(rs) if h.kind == "shared_accession"]
    assert {(h.key.strip().lower(), frozenset(h.resources)) for h in got} == expected
    assert len(got) == len(expected)


def _on_cycle(succ: dict[str, str], node: str) -> bool:
    """Whether following `succ` from `node` comes back to `node`: in a graph where each
    node has at most one successor, that is the same as `node` lying on a cycle."""
    seen = set()
    cur = succ.get(node)
    while cur is not None and cur not in seen:
        if cur == node:
            return True
        seen.add(cur)
        cur = succ.get(cur)
    return False


@_SETTINGS
@given(st.lists(st.integers(1, 7), min_size=0, max_size=7), st.data())
def test_a_version_edge_is_a_cycle_exactly_when_its_older_record_is_on_one(
    ks: list[int], data: st.DataObject
) -> None:
    ks = sorted(set(ks))
    succ: dict[str, str] = {}
    rs = []
    for k in ks:
        nxt = data.draw(st.sampled_from([None, *ks]))
        rid = f"zenodo:{k}"
        if nxt is not None and nxt != k:
            succ[rid] = f"zenodo:{nxt}"
        rs.append(
            DataResource(
                id=rid,
                source="zenodo",
                kind="dataset",
                title=rid,
                superseded_by=f"zenodo:{nxt}" if nxt is not None else None,
            )
        )
    hints = [h for h in relate_mod.detect(rs) if h.kind == "version_lineage"]
    # one hint per pair of records joined by an edge, whichever direction
    assert len(hints) == len({frozenset(e) for e in succ.items()})
    for h in hints:
        cycle = "cycle" in h.evidence
        if cycle:
            a, b = h.resources
            assert a < b and _on_cycle(succ, a) and _on_cycle(succ, b), h
            assert "newer version" not in h.suggestion
        else:
            newer, older = h.resources
            assert succ[older] == newer and not _on_cycle(succ, older), h


# --- _norm -------------------------------------------------------------------------

_DOI = st.from_regex(r"10\.[0-9]{4,6}/[a-z0-9._-]{1,12}", fullmatch=True)
_PAD = st.sampled_from(["", " ", "\t", "  \n"])


@_SETTINGS
@given(_DOI, st.sampled_from(relate_mod._DOI_PREFIXES), _PAD, _PAD, _PAD)
def test_norm_folds_every_doi_form_to_the_bare_lower_case_doi(
    doi: str, prefix: str, before: str, between: str, after: str
) -> None:
    written = f"{before}{prefix.upper()}{between}{doi.upper()}{after}"
    assert relate_mod._norm(written) == doi.lower(), written
    assert relate_mod._norm(doi) == doi.lower()  # positive control: the bare DOI


@_SETTINGS
@given(st.one_of(st.none(), st.text(max_size=40)))
def test_norm_is_none_exactly_when_nothing_but_a_doi_prefix_is_given(value: str | None) -> None:
    n = relate_mod._norm(value)
    s = (value or "").strip().lower()
    blank = not s or any(
        s.startswith(p) and not s[len(p) :].strip() for p in relate_mod._DOI_PREFIXES
    )
    assert (n is None) == blank, (value, n)
    if n is not None:
        assert n == n.strip() and n == n.lower(), (value, n)


# --- _url_to_id --------------------------------------------------------------------


@_SETTINGS
@given(st.integers(0, 10**12), st.data())
def test_url_to_id_maps_a_zenodo_page_in_any_host_case_and_nothing_else(
    k: int, data: st.DataObject
) -> None:
    host = _case(data.draw, data.draw(st.sampled_from(["zenodo.org", "www.zenodo.org"])))
    scheme = data.draw(st.sampled_from(["", "http://", "https://", "HTTPS://"]))
    path = data.draw(st.sampled_from(["record", "records"]))
    assert relate_mod._url_to_id(f" {scheme}{host}/{path}/{k} ") == f"zenodo:{k}"
    # an id, an accession or a DOI is not a URL and is returned exactly as given
    for value in (f"zenodo:{k}", f"GSE{k}", f"10.5281/zenodo.{k}", f" PRJNA{k} "):
        assert relate_mod._url_to_id(value) == value


_PAGES = (
    "",
    "https://zenodo.org/records/",
    "https://pubmed.ncbi.nlm.nih.gov/",
    "https://www.ncbi.nlm.nih.gov/geo/query/acc.cgi?acc=",
    "https://www.openml.org/search?",
    "https://www.rcsb.org/structure/",
    "https://huggingface.co/datasets/",
    "https://datadryad.org/dataset/doi:10.5061/",
)


@_SETTINGS
@given(st.sampled_from(_PAGES), st.text(max_size=40))
def test_url_to_id_is_the_value_itself_or_a_whitelisted_id(page: str, tail: str) -> None:
    value = page + tail
    out = relate_mod._url_to_id(value)
    if out != value:
        assert re.fullmatch(
            r"(?:zenodo|pubmed|geo|bioproject|sra|gwas|openml|pdb|dandi):[A-Za-z0-9]+"
            r"|hf:[^/\s?#]+/[^/\s?#]+|10\.\d{4,9}/[^\s?#]+",
            out,
        ), (value, out)


@_SETTINGS
@given(_resources(), st.randoms(use_true_random=False))
def test_a_record_and_its_twin_are_never_a_link_or_a_version_edge(
    rs: list[DataResource], rnd
) -> None:
    # Each record with a DOI gets a twin (its DataCite record: another id, the same DOI)
    # anywhere in the set. A record naming its own DOI names itself, not its twin.
    twins = {f"datacite:{r.doi}": r.id for r in rs if r.doi}
    mixed = [
        *rs,
        *(
            DataResource(id=t, source="datacite", kind="dataset", title=t, doi=t.split(":", 1)[1])
            for t in twins
        ),
    ]
    rnd.shuffle(mixed)
    pairs = {frozenset((t, o)) for t, o in twins.items()}
    hints = relate_mod.detect(mixed)
    for h in hints:
        if h.kind in ("explicit_link", "version_lineage"):
            assert frozenset(h.resources) not in pairs, h
    # positive control: the twins are one work, which the identifier detector says
    same_doi = [frozenset(h.resources) for h in hints if h.evidence.startswith("doi ")]
    assert sorted(same_doi, key=sorted) == sorted(pairs, key=sorted)
