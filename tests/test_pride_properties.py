"""Property-based tests of the PRIDE file-manifest reader (Hypothesis).

The invariants ``pride.files`` promises (module docstring): every page up to
``/files/count`` is read, the manifest is the listed files in order with each FTP path
served over HTTPS from the same host, and a walk that is not the whole project (short of
the count, or with a row served twice) raises instead of returning a partial manifest.

Deterministic (``derandomize=True``, no example database) and bounded, like
``test_fuzz_properties.py``. No network: PRIDE is an ``httpx.MockTransport``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from unittest import mock

import httpx
import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from data_aggregator_mcp import _http, pride
from data_aggregator_mcp.errors import UpstreamUnavailableError
from data_aggregator_mcp.models import FileEntry

_SETTINGS = settings(
    max_examples=60,
    derandomize=True,
    database=None,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)

_FTP = "ftp://ftp.pride.ebi.ac.uk/"
_HTTPS = "https://ftp.pride.ebi.ac.uk/"
_ASPERA = "prd_ascp@fasp.ebi.ac.uk:"

# A path tail: any text, unicode included; the rewrite is a prefix swap, never a parse.
_tail = st.text(max_size=30)
_kind = st.sampled_from(["ftp", "https", "aspera", "null", "none"])


async def _instant(*_a: object, **_k: object) -> None:
    return None


def _location(kind: str, tail: str) -> list[dict] | None:
    return {
        "ftp": [{"name": "FTP Protocol", "value": _FTP + tail}],
        "https": [{"name": "HTTPS", "value": "https://mirror.example/" + tail}],
        "aspera": [{"name": "Aspera Protocol", "value": _ASPERA + tail}],
        "null": [{"name": "FTP Protocol", "value": None}],
        "none": None,
    }[kind]


def _rows(specs: list[tuple[str, int | None, str, str]]) -> list[dict]:
    return [
        {"fileName": name, "fileSizeBytes": size, "publicFileLocations": _location(kind, tail)}
        for name, size, kind, tail in specs
    ]


def _expected(rows: list[dict]) -> list[FileEntry]:
    """The manifest the rows list, worked out apart from the reader."""
    out = []
    for row in rows:
        value = (row["publicFileLocations"] or [{"value": None}])[0]["value"]
        if value is None or value.startswith(_ASPERA):
            continue
        url = _HTTPS + value[len(_FTP) :] if value.startswith(_FTP) else value
        out.append(
            FileEntry(name=row["fileName"], url=url, size=row["fileSizeBytes"], source="pride")
        )
    return out


# Distinct files (names are unique within a project), up to four pages' worth.
_specs = st.lists(
    st.tuples(
        st.text(min_size=1, max_size=12),
        st.none() | st.integers(min_value=0, max_value=2**53),
        _kind,
        _tail,
    ),
    max_size=320,
    unique_by=lambda s: s[0],
)


def _walk(
    count: int, page_of: Callable[[int], list[dict]], pages: list[int] | None = None
) -> list[FileEntry]:
    """``pride.files`` against a PRIDE whose count is ``count`` and whose page N is
    ``page_of(N)``; the 0-indexed pages asked for are appended to ``pages``."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/files/count"):
            return httpx.Response(200, json=count)
        assert request.url.params["pageSize"] == str(pride._PAGE_SIZE)
        page = int(request.url.params["page"])
        if pages is not None:
            pages.append(page)
        return httpx.Response(200, json=page_of(page))

    async def run() -> list[FileEntry]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            return await pride.files(c, "PXD000001")

    with (
        mock.patch.object(_http.asyncio, "sleep", _instant),
        mock.patch.object(_http._ratelimit, "acquire", _instant),
    ):
        return asyncio.run(run())


def _paged(rows: list[dict]) -> Callable[[int], list[dict]]:
    size = pride._PAGE_SIZE
    return lambda page: rows[page * size : (page + 1) * size]


@_SETTINGS
@given(_specs)
@example([])
@example([("a.raw", 1, "ftp", "p/a.raw")])
def test_a_whole_walk_is_the_listed_files_in_order(specs):
    """Served page by page with a matching count, the manifest is exactly the rows that
    have a public location, in listed order, each FTP path rewritten to HTTPS on the same
    host and every size carried as listed; the pages read are 0..ceil(n/100)-1, once."""
    rows = _rows(specs)
    pages: list[int] = []
    assert _walk(len(rows), _paged(rows), pages) == _expected(rows)
    assert pages == list(range(-(-len(rows) // pride._PAGE_SIZE)))


@_SETTINGS
@given(_specs.filter(bool), st.data())
def test_a_walk_short_of_the_count_raises(specs, data):
    """Pages that run out before the count is reached raise naming both numbers; never a
    partial manifest. Positive control: the same rows with their own count read whole."""
    rows = _rows(specs)
    assert _walk(len(rows), _paged(rows)) == _expected(rows)
    served = data.draw(st.integers(min_value=0, max_value=len(rows) - 1), label="served")
    with pytest.raises(
        UpstreamUnavailableError, match=rf"PXD000001: paging returned {served} of {len(rows)} "
    ):
        _walk(len(rows), _paged(rows[:served]))


@_SETTINGS
@given(_specs.filter(lambda s: len(s) >= 2), st.data())
def test_a_walk_that_serves_a_row_twice_raises(specs, data):
    """A row served a second time in place of another (a shifted listing, an ignored
    ``page``) meets the count with a file missing: raise naming the repeated file.
    Positive control: the undisturbed listing reads whole."""
    rows = _rows(specs)
    assert _walk(len(rows), _paged(rows)) == _expected(rows)
    src = data.draw(st.integers(min_value=0, max_value=len(rows) - 1), label="repeated")
    dropped = data.draw(
        st.integers(min_value=0, max_value=len(rows) - 1).filter(lambda i: i != src),
        label="dropped",
    )
    walked = [r for i, r in enumerate(rows) if i != dropped]
    walked.insert(data.draw(st.integers(0, len(walked)), label="at"), rows[src])
    assert len(walked) == len(rows)
    with pytest.raises(UpstreamUnavailableError, match=r"PXD000001: paging served .* twice"):
        _walk(len(rows), _paged(walked))


@_SETTINGS
@given(st.integers(min_value=0, max_value=10**12))
def test_the_page_guard_refuses_before_reading_any_page(count):
    """A count needing more than _MAX_PAGES pages is refused before any page is read; a
    count within it is paged (here: served empty, so it is short unless zero)."""
    pages: list[int] = []
    limit = pride._MAX_PAGES * pride._PAGE_SIZE
    if count > limit:
        with pytest.raises(UpstreamUnavailableError, match=r"over the 2000-page guard"):
            _walk(count, lambda _p: [], pages)
        assert pages == []
    elif count == 0:
        assert _walk(0, lambda _p: [], pages) == []
        assert pages == []
    else:
        with pytest.raises(UpstreamUnavailableError, match=rf"paging returned 0 of {count} "):
            _walk(count, lambda _p: [], pages)
        assert pages == [0]  # the first empty page ends the walk


def test_the_page_guard_boundary():
    """Exactly _MAX_PAGES pages is allowed; one file more is refused."""
    limit = pride._MAX_PAGES * pride._PAGE_SIZE
    with pytest.raises(UpstreamUnavailableError, match=rf"paging returned 0 of {limit} "):
        _walk(limit, lambda _p: [])
    with pytest.raises(UpstreamUnavailableError, match=r"2001 pages, over the 2000-page"):
        _walk(limit + 1, lambda _p: [])


@_SETTINGS
@given(st.lists(st.tuples(_kind, _tail), max_size=5))
def test_the_url_is_the_first_public_location(locs):
    """``_https_url`` answers the first FTP or HTTPS location, FTP moved to HTTPS on the
    same host with the tail untouched, and passes over Aspera and null values."""
    locations = [loc for kind, tail in locs for loc in (_location(kind, tail) or [])]
    want = None
    for loc in locations:
        value = loc["value"]
        if value is None or value.startswith(_ASPERA):
            continue
        want = _HTTPS + value[len(_FTP) :] if value.startswith(_FTP) else value
        break
    assert pride._https_url(locations) == want
    assert want is None or want.startswith("https://")


@_SETTINGS
@given(st.text(max_size=40))
def test_only_ftp_on_the_pride_host_or_https_is_served(value):
    """Any other scheme, case or host (``FTP://``, ``http://``, a look-alike host) is
    not a location the fetcher can stream: it is passed over, never rewritten."""
    got = pride._https_url([{"value": value}])
    if value.startswith(_FTP):
        assert got == _HTTPS + value[len(_FTP) :]
    elif value.startswith("https://"):
        assert got == value
    else:
        assert got is None
    assert pride._https_url([{"value": "ftp://ftp.pride.ebi.ac.uk.evil/" + value}]) is None
