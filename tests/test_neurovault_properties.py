"""Properties of the NeuroVault source, over generated inputs (hypothesis).

Every upstream here is a ``MockTransport``: no test touches the network. The table model
matches the module docstring's account of ``/collections/json`` (one case-insensitive
substring of a collection's name or description, ``start``/``length`` paging,
``recordsFiltered`` the match count); the image model is the API's ``next``-linked pages
over http://. Each property names the invariant it holds and has a fixed-example control.
"""

from __future__ import annotations

import asyncio
import html
from collections.abc import Callable
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from data_aggregator_mcp import _http, neurovault
from data_aggregator_mcp.errors import NotFoundError
from data_aggregator_mcp.models import Creator

# Derandomized: a red run is reproducible and CI runs the examples a developer runs. The
# function-scoped fixture only replaces sleeps, the same for every example.
_PROPS = settings(
    max_examples=120,
    derandomize=True,
    database=None,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)


@pytest.fixture(autouse=True)
def instant_backoff(monkeypatch):
    async def _ns(*_a, **_k):
        return None

    monkeypatch.setattr(_http.asyncio, "sleep", _ns)
    monkeypatch.setattr(_http._ratelimit, "acquire", _ns)


# --- authors ------------------------------------------------------------------------------

# A name: capitalised words, so the lower-case separator "and" never occurs inside one.
_NAME = st.from_regex(r"[A-Z][a-z]{1,8}( [A-Z][a-z]{1,8}){0,2}", fullmatch=True)
_PAD = st.sampled_from(["", " ", "  ", "\t", "\n"])
# How the last name joins the list: "A and B", "A, B and C", "A, B, and C", "A, B, C".
_LAST = st.sampled_from([" and ", ", and ", ",\nand ", ", ", ","])


@_PROPS
@given(st.lists(_NAME, min_size=1, max_size=6), st.data())
def test_every_spelling_of_an_author_list_reads_as_its_names(names, data) -> None:
    """However the list is joined and padded, the creators are the names, in order."""
    padded = [data.draw(_PAD) + n + data.draw(_PAD) for n in names]
    last = data.draw(_LAST)
    text = padded[0] if len(padded) == 1 else ", ".join(padded[:-1]) + last + padded[-1]
    assert neurovault._creators(text) == [Creator(name=n) for n in names]


@_PROPS
@given(st.one_of(st.none(), st.text(max_size=80)))
def test_no_author_name_is_empty_padded_or_led_by_and(authors) -> None:
    """Whatever the text, each creator is a non-empty, trimmed name not led by "and "."""
    assert neurovault._creators("A, B, and C") == [Creator(name=n) for n in "ABC"]  # control
    for creator in neurovault._creators(authors):
        assert creator.name and creator.name == creator.name.strip()
        assert not creator.name.startswith("and ")


# --- table rows ---------------------------------------------------------------------------


@_PROPS
@given(st.integers(0, 10**12), st.text(max_size=60))
def test_a_table_cell_gives_back_its_collection_and_text(cid, text) -> None:
    """A cell as the table writes it (the text HTML-escaped inside the collection link)
    reads back as the collection number and the text, trimmed, and is a row's cell."""
    cell = f'<a href="/collections/{cid}/">{html.escape(text)}</a>'
    assert neurovault._row_text(cell) == (str(cid), text.strip())
    assert neurovault._is_row([cell, 0, ""])
    assert neurovault._row_text(html.escape(text)) == ("", "")  # no link, no collection
    hit = neurovault._normalize_row([cell, 0, ""])
    assert hit.id == f"neurovault:{cid}"
    assert hit.title == (text.strip() or str(cid))


# --- search -------------------------------------------------------------------------------

_VOCAB = ["ab", "bc", "abc", "cd", "x", "brain", "map"]
_ROWS = st.lists(
    st.tuples(
        st.lists(st.sampled_from(_VOCAB), max_size=4).map(" ".join),
        st.lists(st.sampled_from(_VOCAB), max_size=5).map(" ".join),
    ),
    max_size=25,
)
_CASE: list[Callable[[str], str]] = [str.lower, str.upper, str.title]


def _table(rows: list[tuple[str, str]], asked: list[dict[str, str]]) -> httpx.AsyncClient:
    """The collection table over ``rows`` (collection ``i + 1`` is row ``i``), matching the
    search text as one case-insensitive substring of the name or the description."""

    def cell(cid: int, text: str) -> str:
        return f'<a href="/collections/{cid}/">{html.escape(text)}</a>'

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/collections/json"
        q = {k: v[0] for k, v in parse_qs(urlsplit(str(request.url)).query).items()}
        q.setdefault("search[value]", "")
        asked.append(q)
        text, start, length = q["search[value]"].lower(), int(q["start"]), int(q["length"])
        hits = [
            [cell(i + 1, name), 0, cell(i + 1, desc) if desc else "", "", ""]
            for i, (name, desc) in enumerate(rows)
            if text in name.lower() or text in desc.lower()
        ]
        body = {"draw": 1, "recordsTotal": len(rows), "recordsFiltered": len(hits)}
        return httpx.Response(200, json={**body, "result": "ok", "data": hits[start:][:length]})

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _every_word(rows: list[tuple[str, str]], words: list[str]) -> list[str]:
    """The ids a brute-force "every word, each as a substring" match keeps, in row order."""
    return [
        f"neurovault:{i + 1}"
        for i, (name, desc) in enumerate(rows)
        if all(w.lower() in f"{name} {desc}".lower() for w in words)
    ]


@_PROPS
@given(
    _ROWS,
    st.lists(st.sampled_from(_VOCAB), min_size=1, max_size=4),
    st.sampled_from(_CASE),
    st.integers(1, 10),
)
@example([("brain map", "ab"), ("map", "brain x"), ("x", "")], ["brain", "map"], str.upper, 1)
@example(
    [("brain map", f"x{i}") if i % 3 else ("brain", "") for i in range(30)],
    ["map", "brain"],
    str.lower,
    4,
)
def test_a_search_keeps_exactly_the_collections_holding_every_word(
    monkeypatch, rows, words, case, size
) -> None:
    """Under the scan cap, a query of any words and case finds exactly the collections
    whose name or description holds every word, in table order; paged by ``size``, the
    pages join into that list with no collection twice and none lost. The table serves 8
    rows a request here, so the rarest word's rows are read over several pages."""
    monkeypatch.setattr(neurovault, "MAX_SIZE", 8)
    query = " ".join(case(w) for w in words)
    expected = _every_word(rows, words)

    async def go() -> tuple[int, list[str]]:
        asked: list[dict[str, str]] = []
        async with _table(rows, asked) as c:
            total, hits = await neurovault.search(c, query, size=100)
            paged: list[str] = []
            for offset in range(0, max(total, 1), size):
                t, page = await neurovault.search(c, query, size=size, offset=offset)
                assert t == total
                assert len(page) <= size
                paged += [h.id for h in page]
        assert [h.id for h in hits] == paged[:8]  # one request's worth, capped at 8
        return total, paged

    total, ids = asyncio.run(go())
    assert (total, ids) == (len(expected), expected)


@_PROPS
@given(_ROWS, st.sampled_from(_VOCAB), st.integers(0, 30), st.integers(0, 120))
def test_a_one_word_search_is_one_request_at_the_offset_and_size_asked(
    rows, word, offset, size
) -> None:
    """One word is one request: the word itself (lower case), ``start`` the offset and
    ``length`` the size capped at 100; the total is the table's own count."""

    async def go() -> tuple[int, int, list[dict[str, str]]]:
        asked: list[dict[str, str]] = []
        async with _table(rows, asked) as c:
            total, hits = await neurovault.search(c, word.upper(), size=size, offset=offset)
        return total, len(hits), asked

    total, n, asked = asyncio.run(go())
    matching = len(_every_word(rows, [word]))
    assert asked == [
        {"draw": "1", "start": str(offset), "length": str(min(size, 100)), "search[value]": word}
    ]
    assert total == matching
    assert n == max(0, min(min(size, 100), matching - offset))


# --- resolve ------------------------------------------------------------------------------

_ANY_ID = st.one_of(
    st.text(max_size=40),
    st.integers(0, 10**30).map(str),
    st.from_regex(r"[A-Za-z]{6,10}", fullmatch=True),
)


@_PROPS
@given(_ANY_ID)
@example("9" * 70_000)
@example("UPUDTUZJ")
@example(" 657 ")
@example("../657")
def test_resolve_answers_any_id_with_a_record_or_a_not_found(local) -> None:
    """Whatever follows ``neurovault:``, resolve either asks for one collection by a
    number or private key and reads it, or says not found: never another error (a 70,000
    digit number let httpx's ``InvalidURL`` out)."""
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.path.endswith("/images/"):
            return httpx.Response(200, json={"count": 0, "next": None, "results": []})
        if request.url.path == "/api/collections/657/":  # the control collection
            return httpx.Response(200, json={"id": 657, "name": "Pinel", "private": False})
        return httpx.Response(404, json={"detail": "Not found."})

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            return await neurovault.resolve(c, f"neurovault:{local}")

    try:
        record = asyncio.run(go())
    except NotFoundError as exc:
        assert str(exc).startswith(
            ("[NotFoundError] malformed NeuroVault id", "[NotFoundError] NeuroVault has no")
        )
        assert len(paths) <= 1
        return
    assert record.id == "neurovault:657"  # only the control collection exists
    assert paths == ["/api/collections/657/", "/api/collections/657/images/"]


# --- images -------------------------------------------------------------------------------

_FILE = st.from_regex(r"[A-Za-z0-9_-]{1,20}\.nii\.gz", fullmatch=True)


@_PROPS
@given(st.lists(st.lists(_FILE, max_size=3), min_size=1, max_size=6))
def test_an_image_listing_is_every_page_in_order_on_https(pages) -> None:
    """Across ``next``-linked pages written over http://, the files are every image of
    every page in order, each named by its URL's last segment and moved to https."""
    images = "/api/collections/657/images/"
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/collections/657/":
            return httpx.Response(200, json={"id": 657, "name": "Pinel", "private": False})
        assert request.url.path == images
        asked.append(str(request.url))
        assert len(asked) <= len(pages), "the image listing did not stop"
        page = int(request.url.params.get("offset", "0"))
        nxt = page + 1
        return httpx.Response(
            200,
            json={
                "next": (
                    f"http://neurovault.org{images}?limit=100&offset={nxt}"
                    if nxt < len(pages)
                    else None
                ),
                "results": [
                    {"file": f"http://neurovault.org/media/images/657/{name}", "file_size": i}
                    for i, name in enumerate(pages[page])
                ],
            },
        )

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            return await neurovault.resolve(c, "neurovault:657")

    files = asyncio.run(go()).files
    expected = [(name, i) for page in pages for i, name in enumerate(page)]
    assert [(f.name, f.size) for f in files] == expected
    assert [f.url for f in files] == [
        f"https://neurovault.org/media/images/657/{name}" for name, _ in expected
    ]
    assert len(asked) == len(pages)
    assert all(u.startswith("https://neurovault.org/") for u in asked)
