"""Property-based tests of ``dandi``'s invariants (Hypothesis, derandomized, no network).

Each property states what holds for every input the module's checks admit, with the
oracle written from the contract rather than from the code: the search window starts at
the offset asked for; a resolve id is ASCII digits or refused before any request; the
manifest is every asset with an id, in order, and says when it is cut; authors are the
contributors with a text author role; a licence is text DANDI served, never invented.
"""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from data_aggregator_mcp import _http, _ratelimit, dandi
from data_aggregator_mcp.errors import NotFoundError
from data_aggregator_mcp.models import Creator, FileEntry, Link

_PROPS = settings(
    max_examples=200,
    derandomize=True,
    database=None,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)

# Any JSON value, small: what an upstream body can hold where a field is read.
_json = st.recursive(
    st.none() | st.booleans() | st.integers() | st.floats(allow_nan=False) | st.text(max_size=8),
    lambda inner: st.lists(inner, max_size=3) | st.dictionaries(st.text(max_size=4), inner),
    max_leaves=6,
)
_opt_text = st.none() | st.text(max_size=12)
_ROLES = ["dcite:Author", "dcite:Creator", "dcite:Funder", "dcite:ContactPerson"]


@pytest.fixture(autouse=True)
def _no_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    """No retry backoff and no pacing: each example runs in a fresh event loop, and the
    per-host token bucket (not under test here) would pace every example in real time."""

    async def _skip(*_a: object) -> None:
        return None

    monkeypatch.setattr(_http.asyncio, "sleep", _skip)
    monkeypatch.setattr(_ratelimit, "acquire", _skip)


# --------------------------------------------------------------------------
# search: the window [offset, offset + size) maps onto DANDI's 1-indexed pages
# --------------------------------------------------------------------------


@_PROPS
@given(
    total=st.integers(min_value=1, max_value=3000),
    size=st.integers(min_value=1, max_value=200),
    data=st.data(),
)
def test_search_returns_the_window_starting_at_the_offset(
    total: int, size: int, data: st.DataObject
) -> None:
    """Against a catalog of ``total`` dandisets numbered 0..total-1, paged as DANDI pages
    (1-indexed, ``page_size`` rows a page), the hits are the dandisets from ``offset``
    on, contiguous, at most ``min(size, MAX_SIZE)`` of them, ending no later than the
    page DANDI served; and the total is DANDI's count."""
    offset = data.draw(st.integers(min_value=0, max_value=total - 1), label="offset")
    asked: list[tuple[int, int]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        page, page_size = int(request.url.params["page"]), int(request.url.params["page_size"])
        asked.append((page, page_size))
        start = (page - 1) * page_size
        rows = [
            {"identifier": f"{i:06d}", "draft_version": {"name": f"set {i}", "version": "draft"}}
            for i in range(start, min(total, start + page_size))
        ]
        return httpx.Response(200, json={"count": total, "results": rows})

    async def go() -> tuple[int, list[Any]]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False) as c:
            return await dandi.search(c, "q", size=size, offset=offset)

    got_total, recs = asyncio.run(go())
    capped = min(size, dandi.MAX_SIZE)
    assert asked == [(offset // capped + 1, capped)]
    page_end = (offset // capped + 1) * capped
    assert [r.id for r in recs] == [f"dandi:{i:06d}" for i in range(offset, min(total, page_end))]
    assert 1 <= len(recs) <= capped
    assert got_total == total


# --------------------------------------------------------------------------
# resolve: an id is ASCII digits, or refused before any request
# --------------------------------------------------------------------------


@_PROPS
@given(
    raw=st.text(max_size=10)
    | st.from_regex(r"\s*[0-9]{1,8}\s*", fullmatch=True)
    # Decimal digits of every script: `\d` and str.isdigit admit them, DANDI does not.
    | st.text(st.characters(categories=["Nd"]), min_size=1, max_size=6)
)
@example(raw="\u0660\u0660\u0664")  # Arabic-Indic 004
def test_resolve_asks_only_for_an_ascii_digit_id(raw: str) -> None:
    """Whitespace around the id is trimmed; what is left must be ASCII digits (Unicode
    digits such as Arabic-Indic ``٠٠٤`` are not DANDI ids). A malformed id is refused
    with no request; a well-formed one asks for exactly that dandiset, and a 404 is
    "no such dandiset", naming it."""
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        return httpx.Response(404, json={})

    async def go() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False) as c:
            await dandi.resolve(c, f"dandi:{raw}")

    ident = raw.strip()
    well_formed = ident != "" and all(ch in "0123456789" for ch in ident)
    with pytest.raises(NotFoundError) as err:
        asyncio.run(go())
    if well_formed:
        assert seen == [f"/api/dandisets/{ident}/"]
        assert str(err.value) == f"[NotFoundError] DANDI has no dandiset {ident}"
    else:
        assert seen == []
        assert str(err.value) == f"[NotFoundError] malformed DANDI id {f'dandi:{raw}'!r}"


# --------------------------------------------------------------------------
# resolve: the manifest is every asset with an id, and says when it is cut
# --------------------------------------------------------------------------

_asset = st.fixed_dictionaries(
    {},
    optional={
        "asset_id": _opt_text,
        "path": _opt_text,
        "size": st.none() | st.integers(min_value=0, max_value=2**63),
        "metadata": st.none()
        | st.fixed_dictionaries(
            {},
            optional={
                "digest": st.none()
                | st.fixed_dictionaries({}, optional={"dandi:sha2-256": _opt_text})
            },
        ),
    },
)


@_PROPS
@given(
    rows=st.lists(_asset, max_size=8),
    count=st.none() | st.booleans() | st.integers(min_value=-5, max_value=20),
)
def test_the_manifest_is_every_asset_with_an_id_and_names_its_cut(
    rows: list[dict], count: object
) -> None:
    detail = {"identifier": "000004", "draft_version": {"name": "n", "version": "draft"}}
    assets: dict[str, Any] = {"results": rows}
    if count is not None:
        assets["count"] = count

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/dandisets/000004/":
            return httpx.Response(200, json=detail)
        if path == "/api/dandisets/000004/versions/draft/assets/":
            return httpx.Response(200, json=assets)
        return httpx.Response(404, json={})  # version info: the documented fallback

    async def go() -> Any:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False) as c:
            return await dandi.resolve(c, "dandi:000004")

    r = asyncio.run(go())
    want = []
    for a in rows:
        aid = a.get("asset_id")
        if not aid:
            continue
        digest = ((a.get("metadata") or {}).get("digest") or {}).get("dandi:sha2-256")
        want.append(
            FileEntry(
                name=a.get("path") or aid,
                size=a.get("size"),
                url=f"https://api.dandiarchive.org/api/assets/{aid}/download/",
                checksum=f"sha256:{digest}" if digest else None,
                source="dandi",
            )
        )
    assert r.files == want
    if isinstance(count, int) and not isinstance(count, bool) and count > len(rows):
        assert r.truncated == {
            "files": f"first {len(rows)} of {count} assets; the manifest is capped at 100"
        }
    else:
        assert r.truncated == {}
    assert r.links == [
        Link(rel="landing_page", target_id="https://dandiarchive.org/dandiset/000004")
    ]


# --------------------------------------------------------------------------
# Authors and licence: read from what DANDI served, never invented, never a crash
# --------------------------------------------------------------------------

_contributor = st.fixed_dictionaries(
    {},
    optional={
        "name": _opt_text,
        "roleName": st.none() | st.lists(st.sampled_from(_ROLES) | _json, max_size=4),
    },
)


@_PROPS
@given(people=st.lists(_contributor, max_size=6))
def test_authors_are_the_named_contributors_with_a_text_author_role(people: list[dict]) -> None:
    assert all(dandi._is_contributor(p) for p in people)  # what _check_info admits
    want = [
        Creator(name=p["name"])
        for p in people
        if p.get("name")
        and any(r in ("dcite:Author", "dcite:Creator") for r in (p.get("roleName") or []))
    ]
    assert dandi._creators(people) == want


@_PROPS
@given(raw=_json)
def test_a_licence_is_text_dandi_served_or_none(raw: object) -> None:
    got = dandi._license(raw)  # type: ignore[arg-type]
    served = raw if isinstance(raw, list) else [raw]
    texts = [v for v in served if isinstance(v, str) and v]
    assert got == (texts[0] if texts else None)


# --------------------------------------------------------------------------
# Listings: id and landing page are the identifier's, the title is one DANDI served
# --------------------------------------------------------------------------

# ASCII dates only: models.year_from raises ValueError on a non-ASCII digit such as
# "²" (str.isdigit admits it, int() does not). That is models.py's, reported apart.
_date = st.none() | st.text(alphabet="0123456789-:TZ", max_size=12)
_version = st.none() | st.fixed_dictionaries({}, optional={"name": _opt_text, "version": _opt_text})
_row = st.fixed_dictionaries(
    {"identifier": st.text(alphabet="0123456789", min_size=1, max_size=8)},
    optional={
        "created": _date,
        "modified": _date,
        "most_recent_published_version": _version,
        "draft_version": _version,
    },
)


@_PROPS
@given(row=_row)
def test_a_listing_is_its_identifiers_and_titled_from_dandi(row: dict) -> None:
    assert dandi._is_dandiset(row, named=True)  # what _check_page admits
    ident = row["identifier"]
    r = dandi._normalize_listing(row)
    assert r.id == f"dandi:{ident}"
    assert r.links == [
        Link(rel="landing_page", target_id=f"https://dandiarchive.org/dandiset/{ident}")
    ]
    pub, draft = row.get("most_recent_published_version"), row.get("draft_version")
    ver = pub or draft or {}
    assert r.title == (ver.get("name") or ident)
    assert r.last_updated == (row.get("modified") or None)
    created = row.get("created")
    four = created[:4] if created and len(created) >= 4 else ""
    assert r.year == (int(four) if four.isdigit() else None)
