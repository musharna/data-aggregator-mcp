"""Property-based tests of the ``models`` helpers every adapter normalizes through.

Each property is a documented invariant of one helper, checked on generated input:
no input raises, the output is in the stated vocabulary or form, and the transformation
keeps what it promises to keep. Deterministic (``derandomize=True``, no example
database) so a red run is reproducible and part of the ordinary suite.
"""

from __future__ import annotations

import re
import string
from datetime import date

from hypothesis import example, given, settings
from hypothesis import strategies as st

from data_aggregator_mcp.models import (
    SEARCH_DESC_LIMIT,
    SEARCH_LIST_LIMITS,
    Creator,
    DataResource,
    FileEntry,
    FundingRef,
    Link,
    Metrics,
    Mirror,
    SearchResult,
    Taxon,
    _orcid,
    _rel,
    compact,
    dense,
    derive_access_modes,
    derive_version_status,
    local_id,
    normalize_access,
    strip_html,
    year_from,
)

_SETTINGS = settings(max_examples=300, derandomize=True, database=None, deadline=None)

_ASCII_ORCID = re.compile(r"[0-9]{4}-[0-9]{4}-[0-9]{4}-[0-9]{3}[0-9X]")


def _collapsed(text: str) -> str | None:
    return " ".join(text.split()) or None


# --- strip_html ---------------------------------------------------------------


@_SETTINGS
@given(st.text())
@example("<" * 50)
@example("<a" * 50)
@example("a b\x1cc\xa0d")
def test_strip_html_output_is_collapsed_and_never_blank(text: str) -> None:
    out = strip_html(text)
    if out is not None:
        assert out == _collapsed(out)  # trimmed, one space between words, not ""


@_SETTINGS
@given(st.text().filter(lambda t: "<" not in t))
def test_strip_html_only_collapses_whitespace_in_text_without_a_tag(text: str) -> None:
    assert strip_html(text) == _collapsed(text)


@_SETTINGS
@given(
    st.text(alphabet=st.characters(blacklist_characters="<>"), max_size=40),
    st.sampled_from(string.digits + " =-.+"),
)
def test_strip_html_keeps_a_less_than_that_opens_no_tag(text: str, after: str) -> None:
    """A ``<`` before a digit, space or operator is text, and so is all that follows it."""
    raw = f"a <{after}{text} > b"
    assert strip_html(raw) == _collapsed(raw)


_word = st.text(
    alphabet=st.characters(blacklist_characters="<>", blacklist_categories=("Z", "Cc")),
    min_size=1,
    max_size=8,
).filter(lambda w: not any(c.isspace() for c in w))
_tag = st.builds(
    lambda slash, name, attrs: f"<{slash}{name}{attrs}>",
    st.sampled_from(["", "/", "!", "?"]),
    st.text(alphabet=string.ascii_letters, min_size=1, max_size=6),
    st.text(alphabet=st.characters(blacklist_characters="<>"), max_size=12),
)


@_SETTINGS
@given(st.lists(st.tuples(_word, _tag), max_size=8), _word)
def test_strip_html_drops_every_tag_and_keeps_every_word(pairs, last) -> None:
    raw = "".join(w + t for w, t in pairs) + last
    words = [w for w, _ in pairs] + [last]
    assert strip_html(raw) == " ".join(words)


# --- year_from ----------------------------------------------------------------

_maybe_text = st.one_of(st.none(), st.text(max_size=12), st.integers())


@_SETTINGS
@given(st.lists(_maybe_text, max_size=4))
@example(["²⁰²⁰", "1999"])
@example(["٢٠٢٠"])
def test_year_from_never_raises_and_reads_the_first_dated_value(vals) -> None:
    dated = [v for v in vals if isinstance(v, str) and len(v) >= 4 and v[:4].isdecimal()]
    assert year_from(*vals) == (int(dated[0][:4]) if dated else None)


@_SETTINGS
@given(st.dates(), st.sampled_from(["", "T00:00:00Z", "-ish"]))
def test_year_from_reads_the_year_of_an_iso_date(d: date, tail: str) -> None:
    assert year_from(None, "", d.isoformat() + tail) == d.year


# --- _orcid -------------------------------------------------------------------

_orcid_id = st.builds(
    lambda a, b, c, d, check: f"{a}-{b}-{c}-{d}{check}",
    *(st.text(alphabet=string.digits, min_size=4, max_size=4) for _ in range(3)),
    st.text(alphabet=string.digits, min_size=3, max_size=3),
    st.sampled_from(list(string.digits) + ["X", "x"]),
)


@_SETTINGS
@given(st.one_of(st.none(), st.text(max_size=40)))
@example("٠٠٠٠-٠٠٠٢-١٨٢٥-٠٠٩٧")
@example("https://orcid.org/００００-０００２-１８２５-００９X")
def test_orcid_is_ascii_canonical_or_none_and_idempotent(raw) -> None:
    out = _orcid(raw)
    assert out is None or _ASCII_ORCID.fullmatch(out)
    assert _orcid(out) == out


@_SETTINGS
@given(_orcid_id, st.sampled_from(["", "https://orcid.org/", "http://orcid.org/", " "]))
def test_orcid_reads_an_id_from_a_url_or_bare_any_case(ident: str, prefix: str) -> None:
    assert _orcid(f"{prefix}{ident} ") == ident.upper()


# --- normalize_access ----------------------------------------------------------

_VOCAB = {None, "open", "embargoed", "restricted", "closed", "unknown"}


@_SETTINGS
@given(st.one_of(st.none(), st.text(max_size=16), st.booleans(), st.integers()))
def test_normalize_access_stays_in_its_vocabulary(raw) -> None:
    assert normalize_access(raw) in _VOCAB


@_SETTINGS
@given(
    st.sampled_from(["open", "embargo", "embargoed", "restricted", "closed", "other"]),
    st.sampled_from([str.upper, str.lower, str.title]),
    st.text(alphabet=" \t\n", max_size=3),
)
def test_normalize_access_ignores_case_and_surrounding_space(token, case, pad) -> None:
    assert normalize_access(f"{pad}{case(token)}{pad}") == normalize_access(token)


# --- local_id and _rel ------------------------------------------------------------

_prefix = st.text(alphabet=string.ascii_lowercase, min_size=1, max_size=8)


@_SETTINGS
@given(_prefix, st.text(max_size=20))
def test_local_id_returns_everything_after_its_own_prefix(prefix: str, acc: str) -> None:
    assert local_id(f"{prefix}:{acc}", prefix) == acc
    assert local_id(f"{prefix}:{acc}", prefix, strip=True, upper=True) == acc.strip().upper()


@_SETTINGS
@given(_prefix, st.text(max_size=20))
def test_local_id_passes_through_an_id_without_its_prefix(prefix: str, rid: str) -> None:
    if not rid.startswith(f"{prefix}:"):
        assert local_id(rid, prefix) == rid


@_SETTINGS
@given(st.lists(st.text(alphabet=string.ascii_lowercase, min_size=1, max_size=8), min_size=1))
def test_rel_snake_cases_pascal_and_camel_case(words) -> None:
    pascal = "".join(w.capitalize() for w in words)
    camel = words[0] + "".join(w.capitalize() for w in words[1:])
    assert _rel(pascal) == _rel(camel) == "_".join(words)


# --- derive_version_status and derive_access_modes ----------------------------------

_rels = st.sampled_from(
    ["is_previous_version_of", "is_obsoleted_by", "is_version_of", "has_version", "cites"]
)


@_SETTINGS
@given(st.lists(st.builds(Link, rel=_rels, target_id=st.text(max_size=6)), max_size=6))
def test_version_status_names_the_first_newer_version_or_nothing(links) -> None:
    newer = [x.target_id for x in links if x.rel in ("is_previous_version_of", "is_obsoleted_by")]
    assert derive_version_status(links) == ((False, newer[0]) if newer else (None, None))


_files = st.lists(
    st.builds(
        FileEntry,
        name=st.sampled_from(["a.csv", "b.TSV", "c.parquet", "d.pq", "e.txt", "f.csv.gz"]),
        url=st.sampled_from([None, "", "https://h/x"]),
    ),
    max_size=4,
)


@_SETTINGS
@given(_files, st.booleans(), st.booleans())
def test_access_modes_claim_operate_only_on_a_downloadable_table(files, operate, ok) -> None:
    modes = derive_access_modes(files, operate=operate, fetchable=ok)
    downloadable = [f for f in files if f.url]
    assert (modes != []) == (ok and bool(downloadable))
    tabular = any(
        f.name.lower().endswith((".csv", ".tsv", ".parquet", ".pq")) for f in downloadable
    )
    assert ("sql" in modes) == (modes != [] and operate and tabular)


# --- compact and dense --------------------------------------------------------

_short = st.text(max_size=6)
_resources = st.builds(
    DataResource,
    id=_short,
    source=_short,
    kind=_short,
    title=_short,
    description=st.one_of(st.none(), st.text(max_size=SEARCH_DESC_LIMIT + 20)),
    methods=st.one_of(st.none(), _short),
    year=st.one_of(st.none(), st.integers(-5, 3000)),
    creators=st.lists(st.builds(Creator, name=_short), max_size=6),
    funding=st.lists(st.builds(FundingRef, funder=_short), max_size=6),
    accessions=st.lists(_short, max_size=14),
    organism=st.lists(_short, max_size=6),
    taxa=st.lists(st.builds(Taxon, taxid=st.integers(0, 9), name=_short), max_size=6),
    subjects=st.lists(_short, max_size=8),
    links=st.lists(st.builds(Link, rel=_short, target_id=_short), max_size=8),
    mirrors=st.lists(st.builds(Mirror, source=_short, id=_short), max_size=8),
    files=st.lists(st.builds(FileEntry, name=_short), max_size=3),
    identifiers=st.dictionaries(_short, _short, max_size=2),
    is_latest=st.one_of(st.none(), st.booleans()),
    metrics=st.one_of(st.none(), st.builds(Metrics, citations=st.integers(0, 3))),
    truncated=st.dictionaries(st.sampled_from(sorted(SEARCH_LIST_LIMITS)), _short, max_size=2),
)


@_SETTINGS
@given(_resources)
def test_compact_caps_each_list_names_each_cut_and_leaves_its_input(r: DataResource) -> None:
    before = r.model_dump()
    c = compact(r)
    assert r.model_dump() == before
    assert c.files == [] and c.methods is None
    assert c.description == (r.description[:SEARCH_DESC_LIMIT] if r.description else None)
    for field, limit in SEARCH_LIST_LIMITS.items():
        items = getattr(r, field)
        assert getattr(c, field) == items[:limit]
        if len(items) > limit:
            assert c.truncated[field].startswith(f"first {limit} of {len(items)} ")
        else:
            assert c.truncated.get(field) == r.truncated.get(field)
    assert set(c.truncated) - set(SEARCH_LIST_LIMITS) == set(r.truncated) - set(SEARCH_LIST_LIMITS)
    assert compact(c) == c
    rest = set(DataResource.model_fields) - {"files", "methods", "description", "truncated"}
    rest -= set(SEARCH_LIST_LIMITS)
    assert {f: getattr(c, f) for f in rest} == {f: getattr(r, f) for f in rest}


_json = st.recursive(
    st.one_of(st.none(), st.booleans(), st.integers(), st.text(max_size=3)),
    lambda inner: st.one_of(
        st.lists(inner, max_size=3), st.dictionaries(st.text(max_size=3), inner, max_size=3)
    ),
    max_leaves=12,
)


def _has_empty_entry(value) -> bool:
    if isinstance(value, dict):
        return any(v is None or v == [] or v == {} or _has_empty_entry(v) for v in value.values())
    if isinstance(value, list):
        return any(_has_empty_entry(v) for v in value)
    return False


@_SETTINGS
@given(_json)
def test_dense_leaves_no_empty_dict_entry_and_is_idempotent(value) -> None:
    out = dense(value)
    assert not _has_empty_entry(out)
    assert dense(out) == out
    if isinstance(value, list):
        assert len(out) == len(value)  # a list keeps its length: only dict entries go


@_SETTINGS
@given(_resources)
def test_a_dense_search_hit_reads_back_as_the_hit(r: DataResource) -> None:
    hit = compact(r)
    sent = SearchResult(query="q", total=1, count=1, results=[hit]).model_dump(mode="json")
    assert sent["results"] == [dense(hit.model_dump(mode="json"))]
    # Field by field: the hit also holds the manifest compact() dropped, kept off the wire
    # (a private attribute, which pydantic's == compares).
    assert DataResource.model_validate(sent["results"][0]).model_dump() == hit.model_dump()
