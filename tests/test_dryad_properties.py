"""Properties of the Dryad manifest, over generated file lists, page splits and answers.

The oracle is the module's own contract (``dryad.py`` and ``tests/test_dryad_answers.py``):

- every file of a version, in Dryad's order, each read as the ``FileEntry`` its fields
  name, however the list is split into pages and whatever files a page repeats;
- a walk that ends short of Dryad's total raises, and never returns what it read;
- every request goes to datadryad.org, the dataset by its whole DOI encoded as one path
  segment;
- a body of any shape is a manifest or one of the package's own errors, never a bare
  ``KeyError``/``TypeError`` from whatever field it reached.

Deterministic (``derandomize=True``, no example database) and bounded, so it runs with
the ordinary suite. No network: every answer comes from ``httpx.MockTransport``.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable
from typing import Any
from unittest import mock
from urllib.parse import unquote

import httpx
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from data_aggregator_mcp import _http, _ratelimit, dryad
from data_aggregator_mcp.errors import DataAggregatorError, UpstreamUnavailableError
from data_aggregator_mcp.models import FileEntry

_SETTINGS = settings(
    max_examples=150,
    derandomize=True,
    database=None,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)
_HOST = "https://datadryad.org"
_DOI = "10.5061/dryad.x"
_DS_URL = f"{_HOST}/api/v2/datasets/doi%3A10.5061%2Fdryad.x"
_VERSION = "/api/v2/versions/9"
_FIRST = f"{_VERSION}/files?per_page=100"


async def _no_sleep(*_a: object, **_k: object) -> None:
    return None


def _run(handler: Callable[[httpx.Request], httpx.Response]) -> list[FileEntry]:
    """``dryad.files(_DOI)`` against ``handler``, with retry backoff and pacing off."""

    async def go() -> list[FileEntry]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await dryad.files(client, _DOI)

    _ratelimit.reset()
    with mock.patch.object(_http.asyncio, "sleep", _no_sleep):
        return asyncio.run(go())


def _routes(answers: dict[str, Any], seen: list[str]) -> Callable[[httpx.Request], httpx.Response]:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        body = answers.get(str(request.url))
        if body is None:
            return httpx.Response(418, text=f"unplanned {request.url}")
        return httpx.Response(200, json=body)

    return handler


# --- generated files ------------------------------------------------------------------

_opt_text = st.none() | st.text(max_size=12)
_files = st.lists(
    st.fixed_dictionaries(
        {
            "path": _opt_text,
            "size": st.none() | st.integers(0, 2**63),
            "digest": _opt_text,
            "digestType": st.none() | st.sampled_from(["sha-256", "md5", "sha-1", "", "SHA-256"]),
        },
        optional={"mimeType": st.text(max_size=6), "status": st.text(max_size=6)},
    ),
    max_size=12,
).map(
    # Dryad's file ids are distinct; the self link is the file's identity.
    lambda fs: [
        {**f, "_links": {"self": {"href": f"/api/v2/files/{i + 1}"}}} for i, f in enumerate(fs)
    ]
)


def _expected(f: dict) -> FileEntry:
    """What the manifest says a file is, written from the API's field meanings."""
    algo, digest = f["digestType"], f["digest"]
    file_id = f["_links"]["self"]["href"].rsplit("/", 1)[1]
    return FileEntry(
        name=f["path"] or "",
        size=f["size"],
        url=f"{_HOST}/downloads/file_stream/{file_id}",
        checksum=f"{algo.replace('-', '')}:{digest}" if algo and digest else None,
    )


@st.composite
def _walks(draw: st.DrawFn) -> tuple[list[dict], list[list[dict]]]:
    """Files, and pages listing them in order, any page empty or repeating files an
    earlier page or the same page already listed (a page served again)."""
    fs = draw(_files)
    cuts = sorted(draw(st.lists(st.integers(0, len(fs)), max_size=4)))
    bounds = [0, *cuts, len(fs)]
    pages = [list(fs[a:b]) for a, b in zip(bounds, bounds[1:], strict=False)]
    for start, page in zip(bounds, pages, strict=False):
        at = draw(st.integers(0, len(page)))
        listed = fs[: start + at]  # files listed before that point
        if listed and draw(st.booleans()):
            page.insert(at, draw(st.sampled_from(listed)))
    return fs, pages


def _serve(pages: list[list[dict]], total: int) -> dict[str, Any]:
    answers: dict[str, Any] = {_DS_URL: {"_links": {"stash:version": {"href": _VERSION}}}}
    hrefs = [_FIRST] + [f"{_VERSION}/files?page={n}&per_page=100" for n in range(2, len(pages) + 1)]
    for n, page in enumerate(pages):
        links = {"self": {"href": hrefs[n]}}
        if n + 1 < len(pages):
            links["next"] = {"href": hrefs[n + 1]}
        answers[_HOST + hrefs[n]] = {
            "_links": links,
            "count": len(page),
            "total": total,
            "_embedded": {"stash:files": page},
        }
    return answers


@_SETTINGS
@given(_walks())
def test_every_file_once_in_order_however_paged(walk) -> None:
    """Every file, once, in Dryad's order, each read field for field; one request for
    the dataset and one per page, each page once."""
    fs, pages = walk
    seen: list[str] = []
    out = _run(_routes(_serve(pages, len(fs)), seen))
    assert out == [_expected(f) for f in fs]
    assert seen[0] == _DS_URL
    assert len(seen) == 1 + len(pages) == len(set(seen))


@_SETTINGS
@given(_walks(), st.integers(1, 3))
def test_a_walk_short_of_the_total_raises(walk, missing) -> None:
    """A total above the files listed is a truncated manifest: raised, naming both
    counts, never returned. Positive control: the same pages with the true total."""
    fs, pages = walk
    assert _run(_routes(_serve(pages, len(fs)), [])) == [_expected(f) for f in fs]
    try:
        _run(_routes(_serve(pages, len(fs) + missing), []))
    except UpstreamUnavailableError as exc:
        assert f"{len(fs)} of {len(fs) + missing} files" in str(exc)
    else:
        raise AssertionError("a short walk returned a manifest")


# --- links and ids --------------------------------------------------------------------


@_SETTINGS
@given(st.text(max_size=30))
@example("/x")
@example(".evil.example/x")
@example("@evil.example/x")
@example("//evil.example/x")
@example("/\\evil.example/x")
@example("https://evil.example/x")
def test_a_link_taken_as_a_path_stays_on_dryads_host(href: str) -> None:
    """Every link the walk follows is requested as ``_HOST + href``: whatever ``_is_path``
    accepts names a resource on datadryad.org. Positive control: ``/x`` is accepted."""
    if dryad._is_path(href):
        assert httpx.URL(_HOST + href).host == "datadryad.org"
    else:
        assert not href.startswith("/")
    assert dryad._is_path("/x")


_ASCII_ID = re.compile(r"[0-9]+")


@_SETTINGS
@given(st.text(max_size=8) | st.from_regex(r"[0-9]{1,8}", fullmatch=True))
@example("٣٥")
@example("12/download")
def test_a_self_link_names_a_file_only_by_its_ascii_number(tail: str) -> None:
    """``/api/v2/files/<tail>`` is a file's link exactly when ``tail`` is ASCII digits,
    and the file's download stream is that number. Anything else refuses the page."""
    f = {"path": "a", "_links": {"self": {"href": f"/api/v2/files/{tail}"}}}
    page = {"_links": {}, "total": 1, "_embedded": {"stash:files": [f]}}
    if _ASCII_ID.fullmatch(tail):
        dryad._check_files(page)
        assert dryad._entry(f).url == f"{_HOST}/downloads/file_stream/{tail}"
    else:
        try:
            dryad._check_files(page)
        except _http.UpstreamEnvelopeError:
            pass
        else:
            raise AssertionError(f"accepted /api/v2/files/{tail!r}")


@_SETTINGS
@given(st.text(min_size=1, max_size=40))
@example("10.5061/dryad.50kt0/1")
@example("10.5061/DRYAD.X")
@example("10.5061/dryad.x?y#z")
@example("10.5061/../../x")
def test_the_dataset_is_asked_for_by_its_whole_doi_as_one_segment(doi: str) -> None:
    """The DOI, "/", "?", "#" and ".." included, is one percent-encoded path segment
    under ``/api/v2/datasets/``: no DOI reaches another endpoint. Dryad's 404 for it is
    no files."""
    seen: list[httpx.URL] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url)
        return httpx.Response(404, json={"error": "not-found"})

    async def go() -> list[FileEntry]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await dryad.files(client, doi)

    _ratelimit.reset()
    assert asyncio.run(go()) == []
    [url] = seen
    assert url.host == "datadryad.org" and not url.query and not url.fragment
    prefix = b"/api/v2/datasets/"
    assert url.raw_path.startswith(prefix)
    segment = url.raw_path[len(prefix) :].decode("ascii")
    assert "/" not in segment
    assert unquote(segment) == f"doi:{doi}"


# --- bodies of any shape ---------------------------------------------------------------

_KEYS = [
    "_links",
    "_embedded",
    "stash:files",
    "stash:version",
    "self",
    "next",
    "href",
    "total",
    "path",
    "size",
    "digest",
    "digestType",
    "message",
    "identifier",
    "id",
]
_TEXTS = [_VERSION, "/api/v2/files/1", "x", "sha-256", "/", ""]
_json = st.recursive(
    st.none() | st.booleans() | st.integers(-2, 3) | st.sampled_from(_TEXTS) | st.text(max_size=6),
    lambda inner: (
        st.lists(inner, max_size=3) | st.dictionaries(st.sampled_from(_KEYS), inner, max_size=6)
    ),
    max_leaves=20,
)


@_SETTINGS
@given(_json, _json)
def test_any_answer_is_a_manifest_or_the_packages_own_error(dataset, page) -> None:
    """Whatever Dryad answers, the dataset and every page of its files, ``files`` gives a
    list of ``FileEntry`` or raises one of the package's errors."""

    def handler(request: httpx.Request) -> httpx.Response:
        body = dataset if str(request.url) == _DS_URL else page
        return httpx.Response(200, json=body)

    try:
        out = _run(handler)
    except DataAggregatorError:
        return
    assert all(isinstance(f, FileEntry) for f in out)
