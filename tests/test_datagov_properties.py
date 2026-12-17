"""Property-based tests of the data.gov adapter's invariants (Hypothesis, no network).

Deterministic like ``test_fuzz_properties.py`` (``derandomize=True``, no example
database), so a red run is reproducible and CI runs the examples a developer gets.

* A hit the check accepts always reads, and reads into a record that keeps its id, its
  URLs and its terms; a hit it refuses is refused as an envelope error, never a bare one.
* ``_license`` reads any string without raising, and an opendefinition.org id is read the
  same whatever its case, trailing slash, query or fragment.
* The cursor walk ends whatever cursors upstream answers (repeats and cycles included),
  lists each record once, and its router pages partition one long walk: consecutive
  offsets share no record and skip none.
* ``resolve`` sends an id as exactly one segment under the dataset path, or sends nothing.
"""

from __future__ import annotations

import asyncio
import copy
from urllib.parse import unquote

import httpx
import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from data_aggregator_mcp import _http, _ratelimit, datagov
from data_aggregator_mcp.errors import NotFoundError
from tests.test_datagov_answers import _FULL

_FAST = settings(
    max_examples=150,
    derandomize=True,
    database=None,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)


@pytest.fixture(autouse=True)
def _keyless_and_unpaced(monkeypatch):
    """The keyless route, and no per-host pacing: a property walks the fake upstream
    thousands of times, and the token bucket would space those requests in real time."""

    async def _now(*_a: object, **_k: object) -> None:
        return None

    monkeypatch.delenv("DATA_GOV_API_KEY", raising=False)
    monkeypatch.setattr(_ratelimit, "acquire", _now)


# --- a hit: check, then read -------------------------------------------------------

# ``models.year_from`` reads a leading year with ``str.isdigit`` and ``int``, and
# ``int("²⁰²⁴")`` raises: a superscript digit passes ``isdigit`` but is no decimal digit.
# That reader is shared and lives outside this module, so its text is generated without
# such characters here (reported in the PR that added this file).
_SAFE_TEXT = st.text(
    alphabet=st.characters(exclude_categories=["Cs"]).filter(
        lambda c: not (c.isdigit() and not c.isdecimal())
    ),
    max_size=20,
)
_JSON = st.recursive(
    st.none() | st.booleans() | st.integers() | st.floats(allow_nan=False) | _SAFE_TEXT,
    lambda inner: st.lists(inner, max_size=3) | st.dictionaries(_SAFE_TEXT, inner, max_size=3),
    max_leaves=6,
)
_URLISH = st.one_of(
    _SAFE_TEXT,
    st.builds(lambda s: f"http://[{s}]/opendefinition.org/licenses/{s}", _SAFE_TEXT),
    st.sampled_from(
        [
            "http://www.opendefinition.org/licenses/odc-by",
            "https://creativecommons.org/licenses/by/4.0/",
            "https://[bad",
            "",
            "   ",
        ]
    ),
)


def _set(rec: dict, path: tuple, value: object) -> dict:
    out = copy.deepcopy(rec)
    node = out
    for p in path[:-1]:
        node = node[p]
    node[path[-1]] = value
    return out


# Every field the reader reads, at the path it reads it from.
_PATHS = [
    ("slug",),
    ("title",),
    ("description",),
    ("organization",),
    ("organization", "name"),
    ("dcat",),
    ("dcat", "title"),
    ("dcat", "description"),
    ("dcat", "publisher"),
    ("dcat", "publisher", "name"),
    ("dcat", "keyword"),
    ("dcat", "theme"),
    ("dcat", "issued"),
    ("dcat", "modified"),
    ("dcat", "license"),
    ("dcat", "accessLevel"),
    ("dcat", "distribution"),
    ("dcat", "distribution", 0, "downloadURL"),
    ("dcat", "distribution", 0, "accessURL"),
    ("dcat", "distribution", 0, "title"),
    ("dcat", "distribution", 0, "format"),
    ("dcat", "distribution", 0, "mediaType"),
]


@st.composite
def _hits(draw) -> dict:
    """``_FULL`` with up to four fields replaced, each by any JSON value or a string
    shaped like what its field holds."""
    rec = copy.deepcopy(_FULL)
    for path in draw(st.lists(st.sampled_from(_PATHS), max_size=4)):
        try:
            rec = _set(rec, path, draw(st.one_of(_JSON, _URLISH)))
        except (KeyError, IndexError, TypeError):
            continue  # an earlier replacement removed this field's parent
    return rec


@_FAST
@given(_hits())
@example(_set(_FULL, ("dcat", "license"), "http://[x]/opendefinition.org/licenses/odc-by"))
@example(_set(_FULL, ("dcat", "keyword"), ["a", "a", {"prefLabel": "a"}, "", 7]))
def test_a_hit_the_check_accepts_reads_whole(hit):
    try:
        datagov._check_results({"results": [hit]})
    except _http.UpstreamEnvelopeError:
        return  # refused, as an envelope error: an outage, not a crash
    rec = datagov._normalize(hit)
    dcat = hit.get("dcat") or {}
    assert (rec.id, rec.source, rec.kind) == (f"datagov:{hit['slug']}", "datagov", "dataset")
    assert len(set(rec.subjects)) == len(rec.subjects) and all(rec.subjects)
    assert rec.access in (None, "open", "restricted", "closed")
    assert rec.license is None or isinstance(rec.license, str)
    assert rec.last_updated in (None, dcat.get("modified"))
    assert len(rec.creators) <= 1 and all(c.name == c.name.strip() != "" for c in rec.creators)
    dists = dcat.get("distribution") or []
    urls = [d.get("downloadURL") or d.get("accessURL") for d in dists]
    assert [f.url for f in rec.files] == [u for u in urls if u]
    assert all(f.name and f.source == "datagov" and f.checksum is None for f in rec.files)


# --- licence ---------------------------------------------------------------------------


@_FAST
@given(st.text(max_size=60))
@example("http://[opendefinition.org/licenses/odc-by")
@example("opendefinition.org/licenses/")
@example("http://opendefinition.org/licenses/..")
def test_license_reads_any_string(url):
    out = datagov._license({"license": url})
    assert out is None or isinstance(out, str)


@_FAST
@given(
    st.sampled_from(sorted(datagov._LICENSE_ID_SPDX)),
    st.sampled_from(["http://www.", "https://", "HTTP://WWW.", ""]),
    st.sampled_from(["", "/", "?x=1", "#top", "/?a=b#c"]),
    st.booleans(),
)
def test_an_opendefinition_id_is_read_whatever_its_spelling(lid, scheme, tail, upper):
    url = f"{scheme}opendefinition.org/licenses/{lid}{tail}"
    url = url.upper() if upper else url
    assert datagov._license({"license": f"  {url} "}) == datagov._LICENSE_ID_SPDX[lid]
    # Positive control: an id the table does not hold is never given one of the table's.
    assert datagov._license({"license": url.replace(lid.upper() if upper else lid, "zz")}) is None


# --- terms and access ------------------------------------------------------------------

_TERM = st.one_of(
    st.sampled_from(["a", "b", "", "A"]),
    st.builds(lambda s: {"prefLabel": s}, st.sampled_from(["a", "b", "", 7, None])),
    st.integers(),
    st.none(),
)


@_FAST
@given(st.lists(_TERM, max_size=8), st.lists(_TERM, max_size=8))
def test_subjects_are_keywords_then_themes_once_each_in_order(keyword, theme):
    out = datagov._subjects({"keyword": keyword, "theme": theme})
    labels = [datagov._label(t) for t in [*keyword, *theme]]
    texts = [t for t in labels if isinstance(t, str) and t]
    assert len(out) == len(set(out)) and set(out) == set(texts)
    assert out == sorted(out, key=texts.index)  # in order of first appearance


@_FAST
@given(
    st.sampled_from(sorted(datagov._ACCESS_LEVEL)),
    st.sampled_from(["", " ", "\t", "\n "]),
    st.sampled_from([str.upper, str.lower, str.title]),
)
def test_access_level_is_read_whatever_its_case_and_padding(level, pad, case):
    assert (
        datagov._access({"accessLevel": f"{pad}{case(level)}{pad}"})
        == (datagov._ACCESS_LEVEL[level])
    )
    # Positive control: a level the table does not name is never guessed.
    assert datagov._access({"accessLevel": f"{level}x"}) is None


# --- the cursor walk -------------------------------------------------------------------

_CURSORS = st.sampled_from([None, "a", "b", "c", "d"])


@st.composite
def _upstreams(draw) -> tuple[list[list[str]], list[str | None], dict[str, int]]:
    """Pages of slugs (repeats across pages allowed), the cursor each page answers, and
    the page each cursor leads to: any cursor graph, cycles and self-loops included."""
    n = draw(st.integers(1, 5))
    pages = draw(
        st.lists(
            st.lists(st.sampled_from([f"s{i}" for i in range(12)]), max_size=6),
            min_size=n,
            max_size=n,
        )
    )
    afters = draw(st.lists(_CURSORS, min_size=n, max_size=n))
    leads = {c: draw(st.integers(0, n - 1)) for c in "abcd"}
    return pages, afters, leads


def _serve(pages, afters, leads, seen):
    def handler(request):
        seen.append(request)
        after = request.url.params.get("after")
        i = 0 if after is None else leads[after]
        body: dict = {"results": [{**_FULL, "slug": s} for s in pages[i]]}
        if afters[i] is not None and len(seen) <= 30:  # a walk that never ends fails here
            body["after"] = afters[i]
        return httpx.Response(200, json=body)

    return handler


async def _walk(upstream, seen: list[httpx.Request] | None = None, **kw):
    """One ``search`` against ``upstream``, with its own request list: ``_serve``'s bound
    counts the requests of one walk, never those of an earlier walk."""
    handler = _serve(*upstream, [] if seen is None else seen)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        return await datagov.search(c, "q", **kw)


@_FAST
@given(_upstreams(), st.integers(1, datagov.MAX_SIZE), st.integers(0, 40))
@example(([["s0"], ["s1"]], ["a", "a"], {"a": 1, "b": 0, "c": 0, "d": 0}), 10, 0)  # self-loop
@example(([["s0"], ["s1"]], ["a", "b"], {"a": 1, "b": 0, "c": 0, "d": 0}), 10, 0)  # cycle
def test_the_walk_ends_and_lists_each_record_once(upstream, size, offset):
    pages, _afters, _leads = upstream
    seen: list[httpx.Request] = []
    total, recs = asyncio.run(_walk(upstream, seen, size=size, offset=offset))
    # Ends: the first request, then each distinct cursor at most once.
    sent = [r.url.params.get("after") for r in seen]
    assert sent[0] is None and len(sent[1:]) == len(set(sent[1:])) <= 4
    ids = [r.id for r in recs]
    assert len(ids) == len(set(ids)) <= size
    upstream_ids = {f"datagov:{s}" for page in pages for s in page}
    assert set(ids) <= upstream_ids
    # The total is a lower bound on what exists, and exact once a page comes back short.
    assert total >= offset + len(recs) or (not recs and total <= offset)
    if len(recs) < size:
        assert len(recs) == max(0, total - offset)


# Five pages of two records in a chain: at size 1 the walks of one example send 40
# requests in all, though none sends more than 5.
_CHAIN = (
    [["s0", "s1"], ["s2", "s3"], ["s4", "s5"], ["s6", "s7"], ["s8", "s9"]],
    ["a", "b", "c", "d", None],
    {"a": 1, "b": 2, "c": 3, "d": 4},
)


@_FAST
@given(_upstreams(), st.integers(1, 12))
@example(_CHAIN, 1)
def test_router_pages_partition_one_long_walk(upstream, size):
    """Pages at offsets 0, size, 2*size, ... share no record and skip none: together they
    are the first records of one long walk, in its order."""
    _total, long_walk = asyncio.run(_walk(upstream, size=datagov.MAX_SIZE))
    paged: list[str] = []
    for offset in range(0, datagov.MAX_SIZE, size):
        _t, recs = asyncio.run(_walk(upstream, size=size, offset=offset))
        paged += [r.id for r in recs]
        if len(recs) < size:
            break
    # The fake holds at most 12 records, so the pages cover the whole long walk.
    assert paged == [r.id for r in long_walk]


# --- resolve ---------------------------------------------------------------------------


@_FAST
# No lone surrogate: quote() cannot encode one, in every adapter (reported on #426).
@given(st.text(alphabet=st.characters(exclude_categories=["Cs"]), max_size=20), st.booleans())
@example("..", False)
@example(".", True)
@example("", False)
@example("a/../b", True)
@example("%2e%2e", False)
def test_resolve_sends_one_segment_under_the_dataset_path_or_nothing(ident, keyed):
    prefix = "/technology/datagov/v4/dataset/" if keyed else "/api/dataset/"
    seen: list[httpx.Request] = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={"results": [_FULL]})

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            return await datagov.resolve(c, f"datagov:{ident}")

    with pytest.MonkeyPatch.context() as mp:
        if keyed:
            mp.setenv("DATA_GOV_API_KEY", "k")
        try:
            rec = asyncio.run(go())
        except NotFoundError:
            assert ident in ("", ".", "..") and seen == []
            return
    (req,) = seen
    raw = req.url.raw_path.decode("ascii")
    assert raw.startswith(prefix)
    segment = raw.removeprefix(prefix)
    assert "/" not in segment and unquote(segment) == ident
    assert rec.id == f"datagov:{_FULL['slug']}"
