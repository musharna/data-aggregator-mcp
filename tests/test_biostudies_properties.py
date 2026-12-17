"""Property-based tests of the BioStudies adapter's invariants (Hypothesis).

Generated payloads in BioStudies' own shape — subsections nested to any depth, ``files``
and ``links`` as lists of lists with junk between the objects, counts and dates of any
JSON type — checked against an independent walk written here, not against the module's.
Deterministic (``derandomize=True``, no example database) and bounded, so it runs in the
ordinary suite. No network: every request goes through ``httpx.MockTransport``.
"""

from __future__ import annotations

import asyncio
from typing import Any
from unittest import mock
from urllib.parse import unquote

import httpx
import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

from data_aggregator_mcp import _http, _ratelimit, biostudies
from data_aggregator_mcp.errors import NotFoundError

_SETTINGS = settings(max_examples=200, derandomize=True, database=None, deadline=None)

# Text that reaches the edges the module has to read: ASCII digits and other scripts'
# digits, whitespace and newlines, URL-significant characters, path separators.
_text = st.text(alphabet=st.sampled_from("aZ09-_ ./#?%\n\t²١é"), max_size=12)
_scalar = st.one_of(
    st.none(), st.booleans(), st.integers(-(2**40), 2**40), st.floats(allow_nan=False), _text
)
_json = st.recursive(
    _scalar,
    lambda inner: st.one_of(st.lists(inner, max_size=3), st.dictionaries(_text, inner, max_size=3)),
    max_leaves=8,
)

# A file row the module reads (``_readable_files``): path and name are text or absent.
_row = st.fixed_dictionaries(
    {},
    optional={
        "path": st.one_of(st.none(), _text),
        "name": st.one_of(st.none(), _text),
        "size": _scalar,
    },
)
# ``files`` as BioStudies sends it: rows in lists of lists, with junk the walk skips.
_files = st.recursive(
    st.one_of(_row, st.integers(), st.none(), _text), lambda inner: st.lists(inner, max_size=4)
)
_attr = st.one_of(
    st.fixed_dictionaries(
        {"name": st.one_of(_text, st.sampled_from(["File List", " file list ", "Type"]))},
        optional={"value": _scalar},
    ),
    _scalar,
)
_section = st.recursive(
    st.fixed_dictionaries(
        {}, optional={"files": _files, "attributes": st.lists(_attr, max_size=3)}
    ),
    lambda inner: st.one_of(
        st.lists(inner, max_size=3),
        st.fixed_dictionaries(
            # Scalars among subsections are skipped by the walk, as junk among files is.
            {"subsections": st.lists(st.one_of(inner, _scalar), max_size=3)},
            optional={"files": _files, "attributes": st.lists(_attr, max_size=3)},
        ),
    ),
    max_leaves=10,
).filter(lambda s: isinstance(s, dict))
_acc = st.from_regex(r"[A-Za-z0-9-]{1,40}", fullmatch=True)


async def _no_wait(*_a: object, **_k: object) -> None:
    """The courtesy rate limit spaces real requests; against a fake one it only waits."""


def _run(coro: Any) -> Any:
    with mock.patch.object(_ratelimit, "acquire", _no_wait):
        return asyncio.run(coro)


def _dicts(node: Any) -> list[dict[str, Any]]:
    """Every subsection object, depth first: the walk the module's must agree with."""
    if isinstance(node, list):
        return [d for item in node for d in _dicts(item)]
    if isinstance(node, dict):
        return [node, *_dicts(node.get("subsections") or [])]
    return []


def _want_year(date: str) -> int | None:
    head = date[:4]
    return int(head) if len(head) == 4 and all(c in "0123456789" for c in head) else None


def _want_count(value: Any) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _flat(raw: Any) -> list[Any]:
    return [x for item in raw for x in _flat(item)] if isinstance(raw, list) else [raw]


# --------------------------------------------------------------------------
# The tree walks
# --------------------------------------------------------------------------


@_SETTINGS
@given(section=_section)
def test_every_subsection_is_reached_once(section: dict[str, Any]) -> None:
    got = list(biostudies._iter_subsections(section))
    want = _dicts(section)
    assert [id(d) for d in got] == [id(d) for d in want]


@_SETTINGS
@given(section=_section, listed=st.lists(_row, max_size=4), acc=_acc)
def test_the_manifest_is_every_named_row_once_with_a_url_to_it(
    section: dict[str, Any], listed: list[Any], acc: str
) -> None:
    """Names are unique and are exactly the rows' paths (else names), inline or listed;
    each URL is under the study's files and decodes to that name, with no query or
    fragment; a size is a non-negative int or absent."""
    files = biostudies._collect_files(section, acc, listed)
    rows = [r for n in _dicts(section) for r in _flat(n.get("files") or [])] + listed
    want = {r.get("path") or r.get("name") for r in rows if isinstance(r, dict)} - {None, ""}
    names = [f.name for f in files]
    assert len(names) == len(set(names))
    assert set(names) == want
    prefix = f"https://www.ebi.ac.uk/biostudies/files/{acc}/"
    for f in files:
        assert f.url is not None and f.url.startswith(prefix)
        assert unquote(f.url[len(prefix) :]) == f.name
        url = httpx.URL(f.url)
        assert (url.host, url.query, url.fragment) == ("www.ebi.ac.uk", b"", "")
        assert f.size is None or (type(f.size) is int and f.size >= 0)
        assert f.checksum is None and f.source == "biostudies"


@_SETTINGS
@given(section=_section)
def test_file_list_names_are_unique_trimmed_and_every_one_named(section: dict[str, Any]) -> None:
    names = biostudies._file_lists(section)
    want = {
        str(a.get("value") or "").strip()
        for n in _dicts(section)
        for a in n.get("attributes") or []
        if isinstance(a, dict) and str(a.get("name")).strip().lower() == "file list"
    } - {""}
    assert len(names) == len(set(names))
    assert set(names) == want


@_SETTINGS
@given(
    links=st.recursive(
        st.one_of(
            st.fixed_dictionaries(
                {},
                optional={
                    "url": _scalar,
                    "attributes": st.lists(
                        st.fixed_dictionaries(
                            {"name": st.just("Type")},
                            optional={"value": st.sampled_from(["GEO", " ena ", "Website", ""])},
                        ),
                        max_size=2,
                    ),
                },
            ),
            _scalar,
        ),
        lambda inner: st.lists(inner, max_size=3),
    )
)
def test_only_allowlisted_link_types_become_cross_references(links: Any) -> None:
    pairs = biostudies._xrefs({"links": links})
    assert all(t in biostudies._XREF_TYPES for t, _ in pairs)
    linked = [
        link
        for link in _flat(links)
        if isinstance(link, dict)
        and link.get("url")
        and biostudies._attrs(link).get("Type", "").strip().lower() in biostudies._XREF_TYPES
    ]
    assert sorted(v for _, v in pairs) == sorted(str(link["url"]) for link in linked)


# --------------------------------------------------------------------------
# Scalars read from the JSON
# --------------------------------------------------------------------------


@_SETTINGS
@given(date=st.one_of(_text, st.text(max_size=8)))
def test_a_year_is_four_leading_ascii_digits_or_none(date: str) -> None:
    assert biostudies._year(date) == _want_year(date)


@_SETTINGS
@given(value=_json)
def test_a_count_is_a_non_negative_int_and_nothing_else(value: Any) -> None:
    assert biostudies._count(value) == _want_count(value)


@_SETTINGS
@given(
    acc=_text.filter(lambda s: bool(s.strip())),
    rest=st.dictionaries(st.sampled_from(["title", "release_date", "views"]), _json),
)
def test_any_hit_naming_its_accession_normalises(acc: str, rest: dict[str, Any]) -> None:
    """``_check_hits`` admits a hit whose accession is non-blank text; whatever else it
    holds, it reads as that record."""
    r = biostudies._normalize_hit({"accession": acc, **rest})
    assert (r.id, r.accessions) == (f"biostudies:{acc}", [acc])
    assert r.kind == ("publication" if acc.startswith("S-EPMC") else "study")
    assert r.year == _want_year(str(rest.get("release_date") or ""))
    views = _want_count(rest.get("views"))
    assert (None if r.metrics is None else r.metrics.views) == views


@_SETTINGS
@given(
    section=_section,
    top=st.lists(_attr, max_size=3),
    acc=st.one_of(_acc, _json),
    listed=st.lists(_row, max_size=3),
)
def test_a_study_the_check_admits_normalises(
    section: dict[str, Any], top: list[Any], acc: Any, listed: list[Any]
) -> None:
    """Every study either fails ``_check_study`` with the outage error or reads as a
    record named by its accession, whose manifest is ``_collect_files``'s."""
    body = {"accno": acc, "attributes": top, "section": section}
    try:
        biostudies._check_study(body)
    except _http.UpstreamEnvelopeError:
        assert not (isinstance(acc, str) and acc.strip())
        return
    r = biostudies._normalize_study(body, listed)
    assert r.id == f"biostudies:{acc}" and r.accessions[0] == acc
    assert r.files == biostudies._collect_files(section, acc, listed)


# --------------------------------------------------------------------------
# The two network entry points, against a fake BioStudies
# --------------------------------------------------------------------------


@_SETTINGS
@given(
    n=st.integers(0, 250),
    size=st.integers(1, biostudies.MAX_SIZE + 20),
    offset=st.integers(0, 260),
)
def test_a_page_starts_at_the_offset_and_ends_at_the_page_boundary(
    n: int, size: int, offset: int
) -> None:
    """Paging asks for the page holding ``offset`` and drops the rows before it, so no
    row is replayed; the total is the server's."""
    accs = [f"E-X-{i}" for i in range(n)]

    def handler(request: httpx.Request) -> httpx.Response:
        per, page = int(request.url.params["pageSize"]), int(request.url.params["page"])
        assert per >= 1 and page >= 1
        chunk = accs[(page - 1) * per : page * per]
        return httpx.Response(200, json={"hits": [{"accession": a} for a in chunk], "totalHits": n})

    async def run() -> tuple[int, list[Any]]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            return await biostudies.search(c, "x", size=size, offset=offset)

    total, recs = _run(run())
    capped = min(size, biostudies.MAX_SIZE)
    end = (offset // capped + 1) * capped
    assert total == n
    assert [r.id for r in recs] == [f"biostudies:{a}" for a in accs[offset:end]]


@_SETTINGS
@given(raw=st.one_of(_text, st.text(max_size=12), _acc))
def test_resolve_requests_exactly_a_well_formed_id_and_nothing_else(raw: str) -> None:
    """After trimming, an id that is wholly ``[A-Za-z0-9-]{1,40}`` is requested at its
    own path; any other is refused before the network."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"accno": raw.strip()})

    async def run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            await biostudies.resolve(c, f"biostudies:{raw}")

    acc = raw.strip()
    ok = 1 <= len(acc) <= 40 and all(c.isascii() and (c.isalnum() or c == "-") for c in acc)
    if ok:
        _run(run())
        assert [r.url.path for r in seen] == [f"/biostudies/api/v1/studies/{acc}"]
    else:
        with pytest.raises(NotFoundError, match="malformed BioStudies id"):
            _run(run())
        assert seen == []


@_SETTINGS
@given(collection=st.one_of(st.none(), _text, _acc))
@example(collection="ArrayExpress\n")  # `$` matched before the newline
def test_a_collection_narrows_only_when_its_whole_name_is_safe(collection: str | None) -> None:
    """A name that is wholly ``[A-Za-z0-9-]{1,40}`` is the path segment; any other is
    never put in the URL, and the search runs across collections instead."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"hits": [], "totalHits": 0})

    async def run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            await biostudies.search(c, "x", collection=collection)

    _run(run())
    safe = bool(collection) and len(collection) <= 40
    safe = safe and all(c.isascii() and (c.isalnum() or c == "-") for c in collection or "")
    want = biostudies.COLLECTION_SEARCH.format(collection=collection) if safe else biostudies.SEARCH
    assert [str(r.url).split("?")[0] for r in seen] == [want]
