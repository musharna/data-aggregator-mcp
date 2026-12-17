"""Property-based tests (Hypothesis) of the Zenodo adapter's invariants.

Deterministic (``derandomize=True``, no example database) and bounded, as in
``test_fuzz_properties.py``, so they run in the ordinary suite. No network: Zenodo is
a ``httpx.MockTransport`` that serves a numbered record set by the rules the live API
was probed to keep (``test_zenodo_answers.py``): a page holds ``size`` records, a size
over 25 or a page ending past record 10,000 is refused with a 400.

The oracles are the module's documented contract, not its code: ``search`` returns the
records at ``[offset, end of the page holding offset)`` with the upstream total, or
refuses a window it cannot ask for before any request; ``resolve`` sends exactly the
digits it was given or refuses before any request; a record read from the search page
resolves to what a fresh ``GET`` resolves to; and each pushed-down filter clause keeps
exactly the records the router's post-filter keeps.
"""

from __future__ import annotations

import asyncio
import copy
import datetime
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any
from unittest import mock

import httpx
import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from data_aggregator_mcp import _http, _pushdown, _ratelimit, zenodo
from data_aggregator_mcp._cache import TTLCache
from data_aggregator_mcp.errors import NotFoundError, UpstreamUnavailableError, ValidationError
from data_aggregator_mcp.models import compact
from tests.test_zenodo_answers import _FULL

_PROPS = settings(
    max_examples=150,
    derandomize=True,
    database=None,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)


async def _no_sleep(*_a: object, **_k: object) -> None:
    return None


@contextmanager
def _zenodo(handler: Callable[[httpx.Request], httpx.Response]) -> Iterator[httpx.AsyncClient]:
    """A client answered by ``handler``, with a fresh search cache, a fresh rate limiter
    and no retry backoff, so each example starts from the same state."""
    with (
        mock.patch.object(_http.asyncio, "sleep", _no_sleep),
        mock.patch.object(zenodo, "_SEARCH_CACHE", TTLCache(maxsize=256, ttl=600)),
    ):
        _ratelimit.reset()
        yield httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _record(rid: int) -> dict:
    return {**_FULL, "id": rid, "doi": f"10.5281/zenodo.{rid}"}


def _numbered(n: int, sent: list[httpx.Request]) -> Callable[[httpx.Request], httpx.Response]:
    """Zenodo search over records 0..n-1, refusing what the live API refuses."""

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        size, page = int(request.url.params["size"]), int(request.url.params.get("page", "1"))
        if not (1 <= size <= zenodo.MAX_SIZE and page >= 1 and page * size <= 10_000):
            return httpx.Response(400, json={"status": 400, "message": "Invalid querystring"})
        ids = range((page - 1) * size, min(page * size, n))
        return httpx.Response(
            200, json={"hits": {"hits": [_record(i) for i in ids], "total": n}, "aggregations": {}}
        )

    return handler


@_PROPS
@given(
    n=st.integers(0, 12_000),
    size=st.integers(-3, 60),
    offset=st.integers(-3, 10_100) | st.integers(9_970, 10_030),
)
@example(n=50, size=0, offset=0)  # divided by zero before the bound was checked
@example(n=50, size=10, offset=0)  # the first page, sent with no page
@example(n=50, size=10, offset=-1)  # was sent as page=0
@example(n=12_000, size=25, offset=9_999)  # the last record of the window
@example(n=12_000, size=25, offset=10_000)  # the first past it
@example(n=12_000, size=50, offset=9_975)  # a size over 25 pages in 25s
def test_search_returns_the_window_at_offset_or_refuses_it_before_asking(
    n: int, size: int, offset: int
) -> None:
    sent: list[httpx.Request] = []

    async def go() -> tuple[int, list[Any]]:
        async with client:
            return await zenodo.search(client, "climate", size=size, offset=offset)

    capped = min(size, zenodo.MAX_SIZE)
    with _zenodo(_numbered(n, sent)) as client:
        if size < 1 or offset < 0 or (offset // capped + 1) * capped > 10_000:
            with pytest.raises(ValidationError):
                asyncio.run(go())
            assert sent == []
            return
        total, recs = asyncio.run(go())
    page_end = (offset // capped + 1) * capped
    assert total == n
    assert [r.id for r in recs] == [f"zenodo:{i}" for i in range(offset, min(page_end, n))]
    assert len(recs) <= capped and len(sent) == 1
    # page is sent only past the first page, so an offset-0 request is the plain one.
    assert ("page" in sent[0].url.params) == (offset > 0)


_IDS = (
    st.text(max_size=12)
    | st.from_regex(r"[0-9]{1,12}", fullmatch=True)
    | st.from_regex(r"zenodo:[0-9]{1,12}", fullmatch=True)
    | st.sampled_from(["zenodo:", "zenodo:../1", "zenodo:1?x=2", "zenodo:١٢", "1/2", " 7"])
)


@_PROPS
@given(rid=_IDS)
def test_resolve_asks_for_exactly_the_digits_it_was_given_or_refuses_before_asking(
    rid: str,
) -> None:
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json=_FULL)

    digits = rid.removeprefix("zenodo:")

    async def go() -> Any:
        async with client:
            return await zenodo.resolve(client, rid)

    with _zenodo(handler) as client:
        if re.fullmatch(r"[0-9]+", digits, flags=re.ASCII) is None:
            with pytest.raises(NotFoundError, match=r"^\[NotFoundError\] malformed Zenodo id "):
                asyncio.run(go())
            assert sent == []
            return
        r = asyncio.run(go())
    assert [(s.method, s.url.path) for s in sent] == [("GET", f"/api/records/{digits}")]
    assert r.id == "zenodo:1491532"  # the record's own id, as served


# --- records at every type ``_is_record`` admits -----------------------------------------

_s = st.text(max_size=10)
_os = st.none() | _s
_TYPES = st.none() | st.sampled_from(["dataset", "publication", "software", "image", ""]) | _s


def _opt_dict(**fields: st.SearchStrategy[Any]) -> st.SearchStrategy[dict]:
    return st.fixed_dictionaries({}, optional=fields)


_FILES = st.lists(
    _opt_dict(
        key=_os,
        size=st.none() | st.integers(0, 2**53),
        checksum=_os,
        links=st.none() | _opt_dict(self=_os),
    ),
    max_size=4,
)
_META = _opt_dict(
    title=_os,
    publication_date=_os | st.dates().map(str),
    description=_os,
    resource_type=st.none() | _opt_dict(type=_TYPES),
    license=st.none() | _opt_dict(id=_os),
    access_right=_os | st.sampled_from(["open", "embargoed", "restricted", "closed"]),
    creators=st.none() | st.lists(_opt_dict(name=_os, orcid=_os), max_size=4),
    grants=st.none()
    | st.lists(_opt_dict(code=_os, title=_os, funder=st.none() | _opt_dict(name=_os)), max_size=4),
    keywords=st.none() | st.lists(_s, max_size=7),
    related_identifiers=st.none() | st.lists(_opt_dict(relation=_os, identifier=_os), max_size=4),
    relations=st.none()
    | _opt_dict(
        version=st.none() | st.lists(_opt_dict(is_last=st.none() | st.booleans()), max_size=2)
    ),
)
_RECORDS = st.fixed_dictionaries(
    {"id": st.integers(1, 10**12), "metadata": _META},
    optional={
        "doi": _os,
        "conceptdoi": st.none() | _s | st.integers(),
        "files": st.none() | _FILES,
        "stats": st.none()
        | _opt_dict(
            version_views=st.none() | st.integers(0, 10**9),
            version_downloads=st.none() | st.integers(0, 10**9),
        ),
    },
)


def _with(**fields: Any) -> dict:
    """``_FULL`` with metadata fields replaced (``doi``/``conceptdoi`` at the top)."""
    top = {k: fields.pop(k) for k in ("doi", "conceptdoi") if k in fields}
    return {**_FULL, **top, "metadata": {**_FULL["metadata"], **fields}}


# The concept DOI equal to the record's own, as a separate string (JSON gives each its
# own object), and a superseded version: the inputs a random record rarely is.
_OWN_CONCEPT = _with(doi="10.5281/zenodo.7", conceptdoi="".join(["10.5281/zenodo.", "7"]))
_SUPERSEDED = _with(relations={"version": [{"index": 0, "is_last": False}]})
_IMAGE = _with(resource_type={"type": "image"})


@_PROPS
@given(rec=_RECORDS)
@example(rec=_FULL)
@example(rec=_OWN_CONCEPT)
@example(rec=_SUPERSEDED)
@example(rec=_IMAGE)
def test_every_admitted_record_reads_with_its_files_links_and_version_flag(rec: dict) -> None:
    zenodo._check_record(rec)  # the generator is the type contract, so it is admitted
    r = zenodo._normalize(rec)
    meta = rec["metadata"]
    files = rec.get("files") or []
    assert (r.id, r.source) == (f"zenodo:{rec['id']}", "zenodo")
    assert [(f.name, f.size, f.checksum) for f in r.files] == [
        (f.get("key") or "", f.get("size"), f.get("checksum")) for f in files
    ]
    rtype = (meta.get("resource_type") or {}).get("type")
    assert r.kind == (rtype if rtype in ("dataset", "publication", "software") else "other")
    assert r.subjects == list(meta.get("keywords") or [])
    assert len(r.creators) == len(meta.get("creators") or [])
    versions = (meta.get("relations") or {}).get("version") or []
    assert r.is_latest == (versions[0].get("is_last") if versions else None)
    # Every related identifier naming both ends is a link, in order; the concept DOI is
    # one more, only when it is a DOI of its own.
    related = [
        x["identifier"]
        for x in meta.get("related_identifiers") or []
        if x.get("relation") and x.get("identifier")
    ]
    concept = rec.get("conceptdoi")
    own = isinstance(concept, str) and concept != "" and concept != rec.get("doi")
    assert [lnk.target_id for lnk in r.links] == related + ([concept] if own else [])


@_PROPS
@given(rec=_RECORDS)
@example(rec=_FULL)
@example(rec=_SUPERSEDED)  # the stash must still learn the newer version
def test_a_record_read_from_search_resolves_as_a_fresh_get_does(rec: dict) -> None:
    """The search stash saves resolve a GET; it must not change what resolve answers."""
    sent: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(f"{request.method} {request.url.path}")
        if request.url.path.endswith("/versions/latest"):
            return httpx.Response(301, headers={"Location": "/api/records/0"})
        if request.url.path == "/api/records":
            return httpx.Response(200, json={"hits": {"hits": [rec], "total": 1}})
        return httpx.Response(200, json=rec)

    rid = f"zenodo:{rec['id']}"  # never 0, the id the newer version is given

    async def via_search() -> tuple[Any, Any]:
        async with client:
            _total, [hit] = await zenodo.search(client, "x")
            return hit, await zenodo.resolve(client, rid)

    async def via_get() -> Any:
        async with client:
            return await zenodo.resolve(client, rid)

    with _zenodo(handler) as client:
        hit, stashed = asyncio.run(via_search())
    assert not any(s.startswith(f"GET /api/records/{rec['id']}") for s in sent)  # no re-fetch
    with _zenodo(handler) as client:
        fresh = asyncio.run(via_get())
    assert stashed == fresh
    # The hit is the record compacted; only resolve looks up a newer version.
    assert hit == compact(zenodo._normalize(rec))
    assert fresh.superseded_by == ("zenodo:0" if fresh.is_latest is False else None)


# --- pushdown keeps what the post-filter keeps --------------------------------------------

_KINDS = ["dataset", "publication", "software", "other", "sequencing_run", "study"]


def _types_in(clause: str) -> set[str]:
    [inner] = re.findall(r"\(([^)]*)\)", clause)
    return set(inner.split(" OR "))


@_PROPS
@given(kind=st.sampled_from(_KINDS), rtype=_TYPES)
def test_a_pushed_kind_clause_keeps_exactly_the_records_of_that_kind(
    kind: str, rtype: str | None
) -> None:
    rec = copy.deepcopy(_FULL)
    rec["metadata"]["resource_type"] = {"type": rtype}
    normalized = zenodo._normalize(rec).kind
    clauses = zenodo._filter_clauses({"kind": kind})
    pushed = zenodo.pushable({"kind": kind})
    if not clauses:  # nothing upstream maps to it, so the router post-filters alone
        assert pushed == {} and normalized != kind
        return
    [clause] = clauses
    assert pushed == {"kind": kind}
    # Lucene: ``field:(a OR b)`` matches a record whose type is one of them; ``NOT`` the
    # complement, a record with no type included.
    matches = (rtype in _types_in(clause)) != clause.startswith("NOT ")
    assert matches == (normalized == kind), (clause, rtype, normalized)


_YEARS = st.none() | st.integers(0, 9999)


@_PROPS
@given(pa=_YEARS, pb=_YEARS, date=st.dates())
@example(pa=2020, pb=2020, date=datetime.date(2020, 12, 31))  # each end of the year
@example(pa=2020, pb=2020, date=datetime.date(2020, 1, 1))
@example(pa=2021, pb=None, date=datetime.date(2020, 12, 31))  # a day either side
@example(pa=None, pb=2019, date=datetime.date(2020, 1, 1))
def test_a_year_range_clause_keeps_exactly_the_dates_whose_year_passes(
    pa: int | None, pb: int | None, date: datetime.date
) -> None:
    """The clause spans Jan 1 of ``published_after`` to Dec 31 of ``published_before``,
    the bound the post-filter applies to ``publication_date[:4]``."""
    filters = {"published_after": pa, "published_before": pb}
    assert zenodo.pushable(filters) == _pushdown.active(filters)
    clauses = zenodo._filter_clauses(filters)
    if pa is None and pb is None:
        assert clauses == []
        return
    [clause] = clauses
    low, high = re.fullmatch(r"publication_date:\[(\S+) TO (\S+)\]", clause).groups()
    iso = date.isoformat()
    in_range = (low == "*" or low <= iso) and (high == "*" or iso <= high)
    year = zenodo._normalize({**_FULL, "metadata": {**_FULL["metadata"], "publication_date": iso}})
    passes = (pa is None or pa <= year.year) and (pb is None or year.year <= pb)
    assert in_range == passes


# --- the newer-version lookup -------------------------------------------------------------

_LOCATIONS_WITH_AN_ID = st.tuples(
    st.from_regex(r"[0-9]{1,12}", fullmatch=True),
    st.sampled_from(["https://zenodo.org/api/records/{}", "/api/records/{}", "{}"]),
)
_LOCATIONS_WITHOUT = st.sampled_from(
    [
        "https://zenodo.org/api/records/12/",
        "https://zenodo.org/api/records/12?x=1",
        "http://zenodo.org/api/records/12",
        "https://evil.example/api/records/12",
        "https://zenodo.org/records/12",
        "https://zenodo.org/api/records/x",
        "https://zenodo.org/api/records/",
        "",
    ]
)


@_PROPS
@given(rid=st.from_regex(r"[0-9]{1,12}", fullmatch=True), loc=_LOCATIONS_WITH_AN_ID)
@example(rid="12", loc=("12", "/api/records/{}"))  # a redirect to the record itself
def test_a_latest_redirect_names_the_newer_record_or_none_when_it_is_this_one(
    rid: str, loc: tuple[str, str]
) -> None:
    newer, form = loc

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(301, headers={"Location": form.format(newer)})

    async def go() -> str | None:
        async with client:
            return await zenodo._latest_version_id(client, rid)

    with _zenodo(handler) as client:
        # A bare "{}" is relative to .../{rid}/versions/latest: it names no record.
        if form == "{}":
            with pytest.raises(UpstreamUnavailableError, match="— no record id$"):
                asyncio.run(go())
            return
        assert asyncio.run(go()) == (None if newer == rid else f"zenodo:{newer}")


@_PROPS
@given(location=_LOCATIONS_WITHOUT, status=st.sampled_from([200, 301, 302, 307]))
def test_a_latest_answer_naming_no_record_is_a_failure_never_no_newer_version(
    location: str, status: int
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, headers={"Location": location} if location else {})

    async def go() -> str | None:
        async with client:
            return await zenodo._latest_version_id(client, "12")

    with _zenodo(handler) as client, pytest.raises(UpstreamUnavailableError) as err:
        asyncio.run(go())
    assert str(err.value).startswith(
        f"[UpstreamUnavailableError] Zenodo latest-version lookup for 12: HTTP {status}, "
    )
