"""Property-based tests of the OSF adapter's invariants (Hypothesis).

Each property states what the module promises for every input of a shape, not for the
live answers the fixture tests replay:

- a guid is ASCII letters and digits, lower-cased, or no guid at all;
- a search page is asked for at its own offset and size, or refused before any request
  when it ends past SHARE's 10,000-record window;
- a well-typed search card normalizes to a record with no blank creator, licence or
  subject, and any other answer is an outage, never a bare Python error;
- a file walk lists every file of every folder and page exactly once, under its path
  from the storage root, with each listing page asked for once;
- what ``unlisted`` names follows the component count and the add-on providers;
- a resolve that fails leaves no listing running.

Deterministic (``derandomize=True``, no example database) and bounded, so they run in
the ordinary suite. No network: every request is answered by ``httpx.MockTransport``.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import math
import string
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest import mock
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from data_aggregator_mcp import _http, _ratelimit, osf
from data_aggregator_mcp.errors import NotFoundError, UpstreamUnavailableError, ValidationError
from data_aggregator_mcp.models import DataResource, FileEntry

_FAST = settings(
    max_examples=100,
    derandomize=True,
    database=None,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)
_ALNUM = string.ascii_letters + string.digits
# The real one: ``_instant`` patches ``asyncio.sleep`` itself (``_http.asyncio`` is the
# module), and a handler that must yield to the loop needs a sleep that does.
_yield = asyncio.sleep


async def _no_wait(*_a: object, **_k: object) -> None:
    return None


@contextmanager
def _instant() -> Iterator[None]:
    """Retry backoff and rate limiting off, for the requests one example makes."""
    with (
        mock.patch.object(_http.asyncio, "sleep", _no_wait),
        mock.patch.object(_http._ratelimit, "acquire", _no_wait),
    ):
        _ratelimit.reset()
        yield


# --- guids ------------------------------------------------------------------------------


@_FAST
# The last segment of the DOI: no "/" in it.
@given(st.text(st.characters(exclude_characters="/"), max_size=12))
@example("SV3Q\u212a")  # KELVIN SIGN lower-cases to an ASCII "k"
def test_a_guid_is_the_ascii_alphanumeric_segment_lower_cased_or_none(segment) -> None:
    guid = osf._guid(f"10.17605/OSF.IO/{segment}")
    if segment and all(ch in _ALNUM for ch in segment):
        assert guid == segment.lower()
    else:
        assert guid is None
    if guid is not None:
        assert guid.isascii() and guid.isalnum() and guid == guid.lower()


@_FAST
@given(st.text(alphabet=_ALNUM, min_size=1, max_size=12))
def test_any_ascii_guid_is_read_in_any_case(guid) -> None:
    assert osf._guid(f"10.17605/osf.io/{guid}") == guid.lower()
    assert osf._guid(f"10.17605/OSF.IO/{guid.upper()}") == guid.lower()


# --- search paging ----------------------------------------------------------------------


def _cursor_of(request: httpx.Request) -> list | None:
    raw = parse_qs(urlsplit(str(request.url)).query).get("page[cursor]")
    return json.loads(base64.urlsafe_b64decode(raw[0])) if raw else None


@_FAST
@given(st.integers(min_value=1, max_value=200), st.integers(min_value=0, max_value=20_000))
@example(10, 9_990)  # ends on the window's last record: asked for
@example(10, 9_991)  # one past it: refused
@example(150, 9_900)  # capped to 100, so it ends on the last record
def test_a_page_is_asked_for_at_its_offset_or_refused_before_asking(size, offset) -> None:
    seen: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"data": [], "meta": {"total": 0}})

    async def run() -> tuple[int, list[DataResource]]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as c:
            return await osf.search(c, "stuttering", size=size, offset=offset)

    capped = min(size, osf.MAX_SIZE)
    with _instant():
        if offset + capped > osf._WINDOW:
            with pytest.raises(ValidationError, match=r"serves only the first 10000 records"):
                asyncio.run(run())
            assert seen == []
            return
        assert asyncio.run(run()) == (0, [])
    (request,) = seen
    query = parse_qs(urlsplit(str(request.url)).query)
    assert query["page[size]"] == [str(capped)]
    assert query["cardSearchText"] == ["stuttering"]
    assert _cursor_of(request) == (None if offset == 0 else ["OC", capped, math.inf, offset])


# --- search cards -----------------------------------------------------------------------

_BLANK = st.sampled_from(["", " ", "\t\n", " ", " "])
_WORD = st.text(alphabet=string.ascii_letters + " -é", min_size=1, max_size=12)
_TEXT = st.one_of(_BLANK, _WORD)
_GUID = st.text(alphabet=string.ascii_lowercase + string.digits, min_size=1, max_size=6)


def _values(strategy: st.SearchStrategy[str], max_size: int = 3) -> st.SearchStrategy:
    return st.lists(strategy.map(lambda v: {"@value": v}), max_size=max_size)


def _optional(strategy: st.SearchStrategy) -> st.SearchStrategy:
    return st.one_of(st.none(), strategy)


_CARDS = st.fixed_dictionaries(
    {
        "@id": _GUID.map(lambda g: f"https://osf.io/{g}"),
        "title": _values(_TEXT).filter(bool),
    },
    optional={
        "description": _values(_TEXT),
        "keyword": _values(_TEXT, 5),
        "dateCreated": _values(st.sampled_from(["2021-03-04", "n.d.", "", "1999"])),
        "dateModified": _values(st.sampled_from(["2024-06-09", ""])),
        "identifier": _values(
            st.one_of(_GUID.map(lambda g: f"https://doi.org/10.17605/OSF.IO/{g}"), _WORD)
        ),
        "creator": st.lists(
            st.fixed_dictionaries(
                {},
                optional={
                    "name": _values(_TEXT),
                    "identifier": _values(st.just("https://orcid.org/0000-0002-1825-0097")),
                },
            ),
            max_size=4,
        ),
        "rights": st.lists(
            st.fixed_dictionaries(
                {},
                optional={
                    "@id": _optional(
                        st.sampled_from(["https://creativecommons.org/licenses/by/4.0/", "x"])
                    ),
                    "name": _values(st.one_of(_TEXT, st.sampled_from(["Other", "No license"]))),
                },
            ),
            max_size=3,
        ),
        "subject": st.lists(st.fixed_dictionaries({"prefLabel": _values(_TEXT)}), max_size=3),
        "isPartOf": st.lists(
            st.fixed_dictionaries(
                {"@id": st.one_of(_GUID.map(lambda g: f"https://osf.io/{g}"), _WORD)}
            ),
            max_size=2,
        ),
    },
)


@_FAST
@given(_CARDS)
def test_a_well_typed_card_reads_as_a_record_with_no_blank_value(card) -> None:
    osf._check_cards({"data": [card], "meta": {"total": 1}})
    r = osf._normalize_card(card)
    guid = card["@id"].rsplit("/", 1)[1]
    assert (r.id, r.source, r.kind, r.access) == (f"osf:{guid}", "osf", "dataset", "open")
    assert r.title == card["title"][0]["@value"]
    assert r.links[0].model_dump() == {"rel": "landing_page", "target_id": card["@id"]}
    assert all(link.rel == "part_of" for link in r.links[1:])
    assert all(c.name.strip() for c in r.creators)
    assert all(s.strip() for s in r.subjects) and len(set(r.subjects)) == len(r.subjects)
    assert r.license is None or r.license.strip()
    assert r.description is None or (r.description.strip() == r.description and r.description)
    assert r.doi is None or r.doi.lower().startswith("10.17605/osf.io/")


_JSON = st.recursive(
    st.none()
    | st.booleans()
    | st.integers()
    | st.floats(allow_nan=False, allow_infinity=False)
    | st.text(max_size=8),
    lambda inner: st.lists(inner, max_size=3) | st.dictionaries(st.text(max_size=6), inner),
    max_leaves=12,
)


@_FAST
@given(st.one_of(_JSON, st.fixed_dictionaries({"data": st.lists(_JSON), "meta": _JSON})))
def test_any_search_answer_is_hits_or_an_outage_never_a_bare_error(body) -> None:
    def answer(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=body)

    async def run() -> tuple[int, list[DataResource]]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as c:
            return await osf.search(c, "stuttering")

    with _instant():
        try:
            total, hits = asyncio.run(run())
        except UpstreamUnavailableError:
            return
    assert isinstance(total, int) and total >= 0
    assert all(h.id.startswith("osf:") for h in hits)


# --- the file walk ----------------------------------------------------------------------
# A storage tree: each folder an ordered list of files and folders, served in pages.

_NAME = st.text(alphabet="ab.-_ é", min_size=1, max_size=4)
_FILE = st.fixed_dictionaries(
    {
        "name": _NAME,
        "size": st.one_of(st.none(), st.integers(min_value=0, max_value=10**12)),
        "md5": st.one_of(st.none(), st.just(""), st.text(alphabet="0123456789abcdef", max_size=4)),
    }
)
_TREE = st.recursive(
    st.lists(st.tuples(st.just("file"), _FILE), max_size=4),
    lambda folder: st.lists(
        st.one_of(st.tuples(st.just("file"), _FILE), st.tuples(_NAME, folder)), max_size=4
    ),
    max_leaves=12,
)


class _Storage:
    """The OSF API serving one tree, ``per_page`` entries a page."""

    def __init__(self, tree: list, per_page: int) -> None:
        self.pages: dict[str, dict] = {}
        self.files: list[FileEntry] = []
        self.root = f"{osf.API}/nodes/g/files/osfstorage/"
        self._serve(self.root, tree, "", per_page)

    def _serve(self, url: str, folder: list, prefix: str, per_page: int) -> None:
        entries: list[dict] = []
        for kind, entry in folder:
            if kind == "file":
                n = len(self.files)
                download = f"https://osf.io/download/{n}/"
                md5 = entry["md5"]
                entries.append(
                    {
                        "attributes": {
                            "name": entry["name"],
                            "kind": "file",
                            "size": entry["size"],
                            "extra": {"hashes": {"md5": md5}},
                        },
                        "links": {"download": download},
                    }
                )
                self.files.append(
                    FileEntry(
                        name=f"{prefix}{entry['name']}",
                        size=entry["size"],
                        url=download,
                        checksum=f"md5:{md5}" if md5 else None,
                    )
                )
            else:
                href = f"{url}{len(self.pages)}x{len(entries)}/"
                entries.append(
                    {
                        "attributes": {"name": kind, "kind": "folder"},
                        "relationships": {"files": {"links": {"related": {"href": href}}}},
                    }
                )
                self._serve(href, entry, f"{prefix}{kind}/", per_page)
        chunks = [entries[i : i + per_page] for i in range(0, len(entries), per_page)] or [[]]
        urls = [url] + [f"{url}?page={i + 1}" for i in range(1, len(chunks))]
        for i, chunk in enumerate(chunks):
            nxt = urls[i + 1] if i + 1 < len(chunks) else None
            self.pages[urls[i]] = {"data": chunk, "links": {"next": nxt}}


def _key(f: FileEntry) -> tuple:
    return (f.name, f.url, f.size or -1, f.checksum or "")


@_FAST
@given(_TREE, st.integers(min_value=1, max_value=3))
def test_the_walk_lists_every_file_once_under_its_path_asking_each_page_once(
    tree, per_page
) -> None:
    storage = _Storage(tree, per_page)
    asked: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        asked.append(str(request.url))
        return httpx.Response(200, json=storage.pages[str(request.url)])

    async def run() -> list[FileEntry]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as c:
            return await osf.files(c, "10.17605/OSF.IO/G")

    with _instant():
        listed = asyncio.run(run())
    assert sorted(listed, key=_key) == sorted(storage.files, key=_key)
    assert sorted(asked) == sorted(storage.pages)


# --- what unlisted names ----------------------------------------------------------------


@_FAST
@given(
    st.integers(min_value=0, max_value=60).flatmap(
        lambda n: st.tuples(
            st.just(n),
            st.lists(_GUID, min_size=min(n, 1), max_size=min(n, osf._COMPONENTS_NAMED)),
        )
    ),
    st.lists(st.sampled_from(["osfstorage", "github", "dropbox", "box"]), max_size=4),
)
@example((1, ["aaaaa"]), [])  # one component: singular
@example((2, ["aaaaa", "bbbbb"]), ["osfstorage"])  # two: plural, all named
def test_unlisted_names_the_components_and_each_add_on_once(components, providers) -> None:
    total, ids = components
    children = {"data": [{"id": i} for i in ids], "links": {"meta": {"total": total}}}
    storage = {"data": [{"attributes": {"provider": p}} for p in providers]}

    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json=children if request.url.path.endswith("/children/") else storage
        )

    async def run() -> str | None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as c:
            return await osf.unlisted(c, "10.17605/osf.io/abcde")

    with _instant():
        note = asyncio.run(run())
    addons = sorted(set(providers) - {"osfstorage"})
    if total == 0 and not addons:
        assert note is None
        return
    assert note is not None
    assert note.startswith("not listed: ")
    assert note.endswith(". Only the node's own OSF storage is listed")
    if total:
        plural = "s" if total > 1 else ""
        named = ", ".join(f"osf.io/{i}" for i in ids) + (", …" if total > len(ids) else "")
        assert f"the files of its {total} component{plural} ({named})" in note
    else:
        assert "component" not in note
    if addons:
        assert f"its files on {', '.join(addons)}" in note
    else:
        assert "its files on" not in note


# --- a failed resolve leaves nothing running --------------------------------------------

_LISTS = ("/files/osfstorage/", "/children/", "/files/")


@_FAST
@given(
    st.sampled_from(_LISTS),
    st.sampled_from([401, 404, 500, 200]),
    st.permutations(range(3)),
)
def test_a_resolve_that_fails_leaves_no_listing_running(failing, status, order) -> None:
    """One list answers ``status`` (a 200 that is no list at all, for 200) after the
    others have started; whatever resolve raises, nothing it started is still running."""
    record = json.loads((Path(__file__).parent / "fixtures" / "osf_node_p3ahn.json").read_text())
    started = 0
    all_started = asyncio.Event()
    leftovers: list[asyncio.Task[Any]] = []

    async def answer(request: httpx.Request) -> httpx.Response:
        nonlocal started
        path = request.url.path
        if path.endswith("/p3ahn/"):
            return httpx.Response(200, json=record)
        started += 1
        if started == 3:
            all_started.set()
        await all_started.wait()
        for _ in range(order[_LISTS.index(next(t for t in _LISTS if path.endswith(t)))]):
            await _yield(0)
        if path.endswith(failing):
            return httpx.Response(status, json={"not": "a list"})
        if path.endswith("/children/"):
            return httpx.Response(200, json={"data": [], "links": {"meta": {"total": 0}}})
        if path.endswith("/files/osfstorage/"):
            return httpx.Response(200, json={"data": [], "links": {"next": None}})
        return httpx.Response(200, json={"data": []})

    async def run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as c:
            with contextlib.suppress(NotFoundError, UpstreamUnavailableError):
                await osf.resolve(c, "osf:p3ahn")
            leftovers.extend(t for t in asyncio.all_tasks() if t is not asyncio.current_task())

    with _instant():
        asyncio.run(run())
    assert leftovers == []
