"""Properties of the DataONE adapter's pure parts (Hypothesis), with no network.

The oracle for the query builders is a small model of how Lucene's classic parser
lexes a query (a backslash escapes the next character, inside a phrase too; a
double quote opens or closes a phrase; parentheses outside a phrase group), written
here independently of the adapter. The search filter ``formatType:METADATA AND
-obsoletedBy:*`` holds only while the user's text stays inside the group it is put in.
"""

from __future__ import annotations

import asyncio
import hashlib
import string

import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from data_aggregator_mcp import dataone
from data_aggregator_mcp.errors import UpstreamUnavailableError

_FAST = settings(
    max_examples=300,
    derandomize=True,
    database=None,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)
_SPECIALS = set(dataone._LUCENE_SPECIALS)
# Biased toward the characters that matter, with unicode and whitespace mixed in.
_query_text = st.text(
    alphabet=st.one_of(
        st.sampled_from(sorted(_SPECIALS | {"(", ")", '"', " ", "a", "b", "\\"})),
        st.characters(codec="utf-8"),
    ),
    max_size=40,
)


def _lex(q: str) -> tuple[list[int], bool, list[str]]:
    """Depth after each character of ``q``, whether a phrase is left open, and the
    specials read unescaped outside a phrase, as Lucene's classic lexer reads them."""
    depths: list[int] = []
    depth, quoted, escaped = 0, False, False
    bare: list[str] = []
    for ch in q:
        if escaped:
            escaped = False
        elif ch == "\\":
            escaped = True
        elif ch == '"':
            quoted = not quoted
        elif not quoted and ch == "(":
            depth += 1
        elif not quoted and ch == ")":
            depth -= 1
        elif not quoted and ch in _SPECIALS:
            bare.append(ch)
        depths.append(depth)
    return depths, quoted or escaped, bare


def _unescape(q: str) -> str:
    out, escaped = [], False
    for ch in q:
        if not escaped and ch == "\\":
            escaped = True
            continue
        escaped = False
        out.append(ch)
    return "".join(out)


@_FAST
@given(_query_text)
@example(") OR formatType:DATA OR (*")
@example('"a\\" OR b')
@example('(a OR b) AND "c d"')
@example('a") OR ("b')
def test_the_user_query_never_leaves_the_search_group(query):
    """The invariant the METADATA/latest-version filter rests on: the user's text, put
    in ``( ... )``, closes that group at its last character and nowhere before, with
    no phrase left open and no bare operator character outside a phrase."""
    group = f"({dataone._query_syntax(query)})"
    depths, open_phrase, bare = _lex(group)
    assert depths[-1] == 0 and all(d > 0 for d in depths[:-1])
    assert not open_phrase and bare == []
    # Nothing the user typed is lost: escaping only adds backslashes.
    assert _unescape(dataone._query_syntax(query)) == query


@_FAST
@given(st.text(alphabet=string.ascii_letters + string.digits + " ", max_size=30))
def test_plain_words_and_groups_of_them_pass_unchanged(words):
    assert dataone._query_syntax(words) == words
    if words.strip():
        grouped = f'({words}) AND ("{words}" OR "x")'
        assert dataone._query_syntax(grouped) == grouped


@_FAST
@given(_query_text)
def test_the_flat_escape_is_lossless_and_leaves_no_special_bare(value):
    escaped = dataone._escape_lucene(value)
    assert _unescape(escaped) == value
    # In a phrase (how resolve uses it) nothing can close the quote early.
    depths, open_phrase, _bare = _lex(f'"{escaped}"')
    assert not open_phrase


# --- the answer check and the record reader ------------------------------------------

_value = st.one_of(
    st.none(),
    st.booleans(),
    st.integers(min_value=-(2**40), max_value=2**40),
    st.floats(allow_nan=False),
    st.text(max_size=12),
    st.lists(st.text(max_size=8), max_size=3),
    st.lists(st.integers(), max_size=2),
    st.dictionaries(st.text(max_size=3), st.integers(), max_size=1),
)
_FIELDS = ("identifier", *dataone._TEXT_FIELDS, *dataone._TEXT_LIST_FIELDS, "size")
_doc = st.dictionaries(st.sampled_from(_FIELDS), _value, max_size=len(_FIELDS)).map(
    lambda d: {**d, "identifier": d.get("identifier", "doi:10.1/x")}
)


@_FAST
@given(_doc)
@example({"identifier": "x", "origin": ["", " "], "author": "A"})
@example({"identifier": "doi:10.1/x", "seriesId": "https://doi.org/10.2/y", "author": " "})
@example({"identifier": "sha256:1", "seriesId": "doi:10.2/y", "datePublished": "2008-05"})
def test_a_doc_the_check_accepts_always_reads_whole(doc):
    """``_check_solr`` refuses a page exactly when one of its docs fails ``_is_doc``,
    and every doc it lets through normalizes without a bare error."""
    body = {"response": {"numFound": 1, "docs": [doc]}}
    try:
        dataone._check_solr(body)
    except dataone._http.UpstreamEnvelopeError:
        assert not dataone._is_doc(doc)
        return
    assert dataone._is_doc(doc)
    r = dataone._normalize(doc)
    pid = doc["identifier"]
    assert r.id == f"dataone:{pid}" and r.source == "dataone" and r.kind == "dataset"
    assert isinstance(r.title, str)
    assert all(c.name.strip() for c in r.creators)
    if pid.lower().startswith("doi:"):
        assert r.doi == pid[4:]
    elif r.doi is not None:  # only a DOI series id gives a non-DOI pid a DOI
        assert r.doi.startswith("10.") and r.doi in doc["seriesId"]
    if r.year is not None:
        assert 0 <= r.year <= 9999


# --- paging a package ----------------------------------------------------------------


@_FAST
@given(
    available=st.integers(min_value=0, max_value=dataone.MANIFEST_CAP + 130),
    short=st.lists(st.integers(min_value=1, max_value=dataone.MAX_SIZE), max_size=6),
)
@example(available=dataone.MANIFEST_CAP, short=[])
@example(available=dataone.MANIFEST_CAP + 1, short=[])
@example(available=dataone.MAX_SIZE, short=[])
@example(available=dataone.MAX_SIZE + 1, short=[])
def test_a_package_reads_each_object_once_in_order_up_to_the_cap(available, short):
    """Whatever page lengths Solr answers with (it may answer short), the objects come
    back in index order, each once, all of them up to ``MANIFEST_CAP``, with a note
    exactly when the cap cut the package."""
    objects = [{"identifier": f"o{i}"} for i in range(available)]
    asked: list[tuple[int, int]] = []
    lengths = iter(short)

    async def fake_solr(_client, _q, *, rows, fl, start=0):
        asked.append((start, rows))
        n = min(rows, next(lengths, rows))
        return available, objects[start : start + n]

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(dataone, "_solr", fake_solr)
        got, cut = asyncio.run(dataone._package_data_docs(None, "q"))  # type: ignore[arg-type]
    assert got == objects[: dataone.MANIFEST_CAP]
    if available > dataone.MANIFEST_CAP:
        assert cut == f"first {dataone.MANIFEST_CAP} of {available} data objects in the package"
    else:
        assert cut is None
    assert all(rows == dataone.MAX_SIZE for _start, rows in asked)
    starts = [s for s, _rows in asked]
    assert starts == sorted(set(starts)) and starts[0] == 0


# --- the locator and the checksum ----------------------------------------------------


@_FAST
@given(
    st.one_of(
        st.text(max_size=60),
        st.lists(
            st.sampled_from(
                ["<l>", "</l>", "<url>", "</url>", " ", "https://mn/o", "<!DOCTYPE x>"]
            ),
            max_size=8,
        ).map("".join),
    )
)
@example("<l><url> </url><url>https://mn/o</url></l>")
def test_the_locator_reader_answers_a_url_or_names_the_object_for_any_body(body):
    """Any body reads as a non-blank url or as upstream trouble naming the object,
    never a bare parser error and never a blank url."""
    try:
        url = dataone._first_url(body, "urn:p")
    except UpstreamUnavailableError as exc:
        assert "'urn:p'" in str(exc)
        return
    assert url and url == url.strip()


@pytest.mark.parametrize(
    ("algo", "name"),
    [
        ("MD5", "md5"),
        ("SHA-1", "sha1"),
        ("SHA1", "sha1"),
        ("SHA-256", "sha256"),
        ("SHA256", "sha256"),
        ("sha-512", "sha512"),
    ],
)
def test_every_dataone_checksum_algorithm_becomes_a_hashlib_name(algo, name, monkeypatch):
    async def located(_client, pid):
        return f"https://mn.example/{pid}"

    monkeypatch.setattr(dataone, "_object_url", located)
    doc = {"identifier": "p", "checksum": "ab", "checksumAlgorithm": algo, "size": 2}
    entry = asyncio.run(dataone._file_entry(None, doc))  # type: ignore[arg-type]
    assert entry is not None and entry.checksum == f"{name}:ab"
    hashlib.new(name)  # a name fetch.py can hash with
    # Positive and negative controls: no algorithm or no checksum, no checksum claim;
    # no fileName, the pid names the file.
    for partial in ({"checksum": "ab"}, {"checksumAlgorithm": algo}):
        e = asyncio.run(dataone._file_entry(None, {"identifier": "p", **partial}))  # type: ignore[arg-type]
        assert e is not None and e.checksum is None and e.name == "p"


@pytest.mark.parametrize("size", [0, 1, 7, 49, 50, 51, 200])
def test_search_asks_for_at_most_a_page_of_max_size(size, monkeypatch):
    asked: list[int] = []

    async def fake_solr(_client, _q, *, rows, fl, start=0):
        asked.append(rows)
        return 0, []

    monkeypatch.setattr(dataone, "_solr", fake_solr)
    assert asyncio.run(dataone.search(None, "x", size=size)) == (0, [])  # type: ignore[arg-type]
    assert asked == [min(size, dataone.MAX_SIZE)]


def test_an_unlocatable_object_is_left_out_of_the_manifest(monkeypatch):
    async def unlocated(_client, _pid):
        return None

    monkeypatch.setattr(dataone, "_object_url", unlocated)
    assert asyncio.run(dataone._file_entry(None, {"identifier": "p"})) is None  # type: ignore[arg-type]
