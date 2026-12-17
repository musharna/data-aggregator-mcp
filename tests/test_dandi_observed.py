"""DANDI behaviour the mutation run (nightly-guardrails, #88) showed no test observed.

148 mutants survived test_dandi.py. The largest gap: its mock server answered every
``/info/`` and ``/assets/`` path whatever the version, and the fixture's published and
draft versions share a name, so nothing showed that resolve reads the PUBLISHED version
(the one with a DOI). The rest: the request each call site sends, the error text a
failure carries, and record fields checked for presence rather than value.

The fixture shapes were checked against the live API (dandiset 000027) on 2026-09-30.
"""

from __future__ import annotations

import httpx
import pytest

from data_aggregator_mcp import _http, dandi
from data_aggregator_mcp.errors import NotFoundError, UpstreamUnavailableError
from data_aggregator_mcp.models import Creator, DataResource, FileEntry, Link

_API = "/api/dandisets/"
_PUB = "0.220126.1852"
_SEARCH = {
    "count": 2,
    "results": [
        {
            "identifier": "000003",
            "created": "2019-09-15T01:02:03Z",
            "modified": "2021-01-02T00:00:00Z",
            "most_recent_published_version": {"name": "Published name", "version": _PUB},
            "draft_version": {"name": "Draft name", "version": "draft"},
        },
        {"identifier": "000999", "draft_version": {"name": "Unpublished", "version": "draft"}},
    ],
}
_DETAIL = {
    "identifier": "000004",
    "created": "2020-03-16T21:48:04Z",
    "modified": "2021-08-12T00:00:00Z",
    "most_recent_published_version": {"name": "Published name", "version": _PUB},
    "draft_version": {"name": "Draft name", "version": "draft"},
}
_INFO = {
    "metadata": {
        "name": "Info name",
        "doi": f"10.48324/dandi.000004/{_PUB}",
        "license": ["spdx:CC-BY-4.0"],
        "contributor": [
            {"name": "Chandravadia, Nand", "roleName": ["dcite:Author"]},
            {"name": "NIH", "roleName": ["dcite:Funder"]},
        ],
        "url": f"https://dandiarchive.org/dandiset/000004/{_PUB}",
    }
}
_ASSETS = {
    "count": 3,
    "results": [
        {"path": "no-asset-id.nwb", "size": 1},
        {"asset_id": "aaa-111", "path": "sub-01/sub-01_ecephys.nwb", "size": 73156888},
        {"asset_id": "bbb-222"},
    ],
}
_FILES = [
    FileEntry(
        name="sub-01/sub-01_ecephys.nwb",
        size=73156888,
        url="https://api.dandiarchive.org/api/assets/aaa-111/download/",
        source="dandi",
    ),
    FileEntry(
        name="bbb-222",
        url="https://api.dandiarchive.org/api/assets/bbb-222/download/",
        source="dandi",
    ),
]


@pytest.fixture
def no_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _no_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr(_http.asyncio, "sleep", _no_sleep)


def _server(
    seen: list[httpx.Request],
    *,
    dandiset: dict = _DETAIL,
    version: str = _PUB,
    **answers: httpx.Response,
) -> httpx.MockTransport:
    """Search, dandiset 000004's detail (``dandiset``), and its version info and assets,
    which answer ONLY at ``version``: any other version path is a 404.
    ``answers`` overrides an endpoint ("search", "detail", "info", "assets")."""
    ident, ver = "000004", version
    routes = {
        _API: ("search", _SEARCH),
        f"{_API}{ident}/": ("detail", dandiset),
        f"{_API}{ident}/versions/{ver}/info/": ("info", _INFO),
        f"{_API}{ident}/versions/{ver}/assets/": ("assets", _ASSETS),
    }

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        kind, body = routes.get(request.url.path, ("", None))
        if kind in answers:
            return answers[kind]
        return httpx.Response(200, json=body) if kind else httpx.Response(404, json={})

    return httpx.MockTransport(handler)


# --------------------------------------------------------------------------
# What each call site sends
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_every_call_is_a_json_get_at_the_published_version() -> None:
    seen: list[httpx.Request] = []
    async with httpx.AsyncClient(transport=_server(seen)) as c:
        await dandi.search(c, "mouse")
        await dandi.resolve(c, "dandi:000004")
    assert [(r.url.path, dict(r.url.params)) for r in seen] == [
        (_API, {"search": "mouse", "page_size": "10", "page": "1"}),
        (f"{_API}000004/", {}),
        (f"{_API}000004/versions/{_PUB}/info/", {}),
        (f"{_API}000004/versions/{_PUB}/assets/", {"page_size": "100", "metadata": "true"}),
    ]
    for r in seen:
        assert r.method == "GET"
        assert r.headers["Accept"] == "application/json"
        assert r.extensions["timeout"] == dict.fromkeys(("connect", "read", "write", "pool"), 30.0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "dandiset",
    [{**_DETAIL, "most_recent_published_version": None}, {"identifier": "000004"}],
)
async def test_an_unpublished_dandiset_is_read_at_its_draft(dandiset: dict) -> None:
    version = "draft"
    seen: list[httpx.Request] = []
    async with httpx.AsyncClient(transport=_server(seen, dandiset=dandiset, version=version)) as c:
        r = await dandi.resolve(c, "dandi:000004")
    assert [q.url.path for q in seen[1:]] == [
        f"{_API}000004/versions/{version}/info/",
        f"{_API}000004/versions/{version}/assets/",
    ]
    assert r.files == _FILES


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fail", "service"),
    [
        ("search", "DANDI search"),
        ("detail", "DANDI resolve"),
        ("info", "DANDI version info"),
        ("assets", "DANDI assets"),
    ],
)
async def test_an_outage_is_tried_twice_and_named(fail: str, service: str, no_sleep: None) -> None:
    """Each call site gets MAX_RETRIES (2) attempts, not ``_http``'s default 3, and the
    error names which DANDI call failed. Positive control: nothing failing, both work."""
    async with httpx.AsyncClient(transport=_server([])) as c:
        assert (await dandi.search(c, "mouse"))[1]
        assert (await dandi.resolve(c, "dandi:000004")).files == _FILES

    seen: list[httpx.Request] = []
    async with httpx.AsyncClient(transport=_server(seen, **{fail: httpx.Response(503)})) as c:
        with pytest.raises(UpstreamUnavailableError) as err:
            if fail == "search":
                await dandi.search(c, "mouse")
            else:
                await dandi.resolve(c, "dandi:000004")
    assert str(err.value) == (
        f"[UpstreamUnavailableError] {service} exhausted 2 retries (last HTTP 503)"
    )
    assert len(seen) - len({r.url.path for r in seen}) == 1  # the failing call, twice


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fail", "service", "body"),
    [
        ("search", "DANDI search", b"[]"),
        ("assets", "DANDI assets", b"[]"),
        # Version info used to fall back to `info or {}`, so these two resolved to a
        # record with no metadata title, DOI, licence or authors, and no error.
        ("info", "DANDI version info", b"[]"),
        ("info", "DANDI version info", b"null"),
        # The dandiset detail read any JSON: `null` and `[]` were reported as "DANDI has
        # no dandiset" (an outage read as not-found), a non-empty list as AttributeError.
        ("detail", "DANDI resolve", b"null"),
        ("detail", "DANDI resolve", b"[]"),
        ("detail", "DANDI resolve", b'["000004"]'),
    ],
)
async def test_a_body_that_is_not_an_object_is_an_outage(
    fail: str, service: str, body: bytes, no_sleep: None
) -> None:
    """Search, the dandiset detail, the asset listing and version info each promise a
    JSON object; a 200 carrying anything else is a malformed body (retried, then
    raised), not an empty or missing result. (A 404 on the detail is still "no such
    dandiset", and a 404 on version info still the documented fallback.)"""
    async with httpx.AsyncClient(
        transport=_server([], **{fail: httpx.Response(200, content=body)})
    ) as c:
        with pytest.raises(UpstreamUnavailableError) as err:
            if fail == "search":
                await dandi.search(c, "mouse")
            else:
                await dandi.resolve(c, "dandi:000004")
    assert str(err.value).startswith(
        f"[UpstreamUnavailableError] {service} returned an unparseable 200 body after 2 tries"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fail", "service", "body"),
    [
        ("search", "DANDI search", {"count": 1, "results": [1]}),
        ("search", "DANDI search", {"count": 1, "results": [None]}),
        ("search", "DANDI search", {"count": 1, "results": [{"identifier": 4}]}),
        ("search", "DANDI search", {"count": None, "results": []}),
        (
            "search",
            "DANDI search",
            {
                "count": 1,
                "results": [
                    {**_DETAIL, "most_recent_published_version": None, "draft_version": "v"}
                ],
            },
        ),
        ("detail", "DANDI resolve", {**_DETAIL, "most_recent_published_version": ["v"]}),
        ("info", "DANDI version info", {"metadata": [None]}),
        ("info", "DANDI version info", {"metadata": {"contributor": [None]}}),
        ("assets", "DANDI assets", {"count": 1, "results": [None]}),
        ("assets", "DANDI assets", {"count": 1, "results": [{"asset_id": 7}]}),
    ],
    ids=[
        "search-row-an-int-AttributeError",
        "search-row-null-AttributeError",
        "search-identifier-an-int-pydantic",
        "search-count-null-returned-as-the-total",
        "search-version-a-string-AttributeError",
        "detail-version-a-list-AttributeError",
        "info-metadata-a-list-AttributeError",
        "info-contributor-null-AttributeError",
        "assets-row-null-AttributeError",
        "assets-id-an-int-pydantic",
    ],
)
async def test_a_body_holding_no_dandiset_is_an_outage(
    fail: str, service: str, body: dict, no_sleep: None
) -> None:
    """Each call site's 200 is checked for the fields its reader reads, at the types it
    reads them as; anything else is a malformed body (retried, then named), as a body
    that is not an object already was. Found by the property fuzz: each escaped as the
    bare error its id names, or (a null count) came back as the search total. Positive
    control: the same client with every endpoint well-formed searches and resolves."""
    async with httpx.AsyncClient(transport=_server([])) as c:
        assert (await dandi.search(c, "mouse"))[0] == _SEARCH["count"]
        assert (await dandi.resolve(c, "dandi:000004")).files == _FILES
    async with httpx.AsyncClient(
        transport=_server([], **{fail: httpx.Response(200, json=body)})
    ) as c:
        with pytest.raises(UpstreamUnavailableError) as err:
            if fail == "search":
                await dandi.search(c, "mouse")
            else:
                await dandi.resolve(c, "dandi:000004")
    assert str(err.value).startswith(
        f"[UpstreamUnavailableError] {service} returned an unparseable 200 body after 2 tries: "
        "UpstreamEnvelopeError("
    )


@pytest.mark.asyncio
async def test_resolve_errors_name_the_id() -> None:
    """Malformed, missing, and a detail with no identifier each say which id. Positive
    control: the same client resolves a present dandiset."""
    async with httpx.AsyncClient(transport=_server([])) as c:
        assert (await dandi.resolve(c, "dandi:000004")).id == "dandi:000004"
        with pytest.raises(NotFoundError) as malformed:
            await dandi.resolve(c, "dandi: ")
        with pytest.raises(NotFoundError) as missing:
            await dandi.resolve(c, "dandi:999999")
    blank = _server([], dandiset={**_DETAIL, "identifier": ""})
    async with httpx.AsyncClient(transport=blank) as c:
        with pytest.raises(NotFoundError) as unnamed:
            await dandi.resolve(c, "dandi:000004")
    assert str(malformed.value) == "[NotFoundError] malformed DANDI id 'dandi: '"
    assert str(missing.value) == "[NotFoundError] DANDI has no dandiset 999999"
    assert str(unnamed.value) == "[NotFoundError] DANDI has no dandiset 000004"


@pytest.mark.asyncio
async def test_resolve_trims_whitespace_around_the_id() -> None:
    seen: list[httpx.Request] = []
    async with httpx.AsyncClient(transport=_server(seen)) as c:
        r = await dandi.resolve(c, "dandi: 000004 ")
    assert seen[0].url.path == f"{_API}000004/"
    assert r.id == "dandi:000004"


@pytest.mark.asyncio
async def test_a_zero_page_size_still_asks_for_page_one() -> None:
    seen: list[httpx.Request] = []
    async with httpx.AsyncClient(transport=_server(seen)) as c:
        _, recs = await dandi.search(c, "mouse", size=0)
    assert seen[0].url.params["page"] == "1"
    assert len(recs) == 2


# --------------------------------------------------------------------------
# Records, field by field
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_resolved_dandiset_in_full() -> None:
    """Title from the version info, then year, DOI, first licence, authors only, the
    info's own URL as landing page, and every asset with an id (one without is skipped)."""
    async with httpx.AsyncClient(transport=_server([])) as c:
        r = await dandi.resolve(c, "dandi:000004")
    assert r == DataResource(
        id="dandi:000004",
        source="dandi",
        kind="dataset",
        title="Info name",
        creators=[Creator(name="Chandravadia, Nand")],
        year=2020,
        doi=f"10.48324/dandi.000004/{_PUB}",
        license="spdx:CC-BY-4.0",
        access="open",
        last_updated="2021-08-12T00:00:00Z",
        files=_FILES,
        links=[
            Link(rel="landing_page", target_id=f"https://dandiarchive.org/dandiset/000004/{_PUB}")
        ],
    )


@pytest.mark.asyncio
async def test_missing_version_info_falls_back_without_inventing_values() -> None:
    """A 404 on version info degrades to the detail's own fields: the version's name,
    the plain landing page, no DOI, licence or authors; with no names, the id."""
    gone = {"info": httpx.Response(404, json={})}
    async with httpx.AsyncClient(transport=_server([], **gone)) as c:
        r = await dandi.resolve(c, "dandi:000004")
    assert (r.title, r.doi, r.license, r.creators) == ("Published name", None, None, [])
    assert r.links == [
        Link(rel="landing_page", target_id="https://dandiarchive.org/dandiset/000004")
    ]

    bare = _server([], dandiset={"identifier": "000004"}, version="draft", **gone)
    async with httpx.AsyncClient(transport=bare) as c:
        r = await dandi.resolve(c, "dandi:000004")
    assert (r.title, r.year, r.last_updated) == ("000004", None, None)


def test_search_listings_in_full() -> None:
    published, draft = _SEARCH["results"]
    assert dandi._normalize_listing(published) == DataResource(
        id="dandi:000003",
        source="dandi",
        kind="dataset",
        title="Published name",
        year=2019,
        last_updated="2021-01-02T00:00:00Z",
        links=[Link(rel="landing_page", target_id="https://dandiarchive.org/dandiset/000003")],
    )
    assert dandi._normalize_listing(draft) == DataResource(
        id="dandi:000999",
        source="dandi",
        kind="dataset",
        title="Unpublished",
        links=[Link(rel="landing_page", target_id="https://dandiarchive.org/dandiset/000999")],
    )
    # No identifier: nothing is invented in its place.
    assert dandi._normalize_listing({}).id == "dandi:"


@pytest.mark.parametrize(
    ("raw", "want"),
    [
        (["spdx:CC-BY-4.0", "spdx:CC0-1.0"], "spdx:CC-BY-4.0"),
        ("spdx:CC0-1.0", "spdx:CC0-1.0"),
        ([], None),
        (None, None),
    ],
)
def test_license_takes_the_first_of_a_list_or_a_bare_string(raw: object, want: str | None) -> None:
    assert dandi._license(raw) == want  # type: ignore[arg-type]


# --------------------------------------------------------------------------
# Correctness review, 2026-12-15: inputs the checks admit, read wrongly
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_role_that_is_not_text_is_not_an_author_role() -> None:
    """``_check_info`` admits any list as a contributor's ``roleName``, and
    ``_creators`` tested each role with ``in`` a set, so one role that is an object or
    a list raised ``TypeError: unhashable type`` out of resolve, losing the whole record
    for one contributor. Such a role names no authorship; the contributor's text roles
    still count. Positive control: the authors around it are kept, in order."""
    info = {
        "metadata": {
            **_INFO["metadata"],
            "contributor": [
                {"name": "Kept, First", "roleName": ["dcite:Author"]},
                {"name": "Object role", "roleName": [{"id": "dcite:Author"}]},
                {"name": "List role", "roleName": [["dcite:Author"]]},
                {"name": "Mixed, Kept", "roleName": [{"x": 1}, 7, None, "dcite:Creator"]},
                {"name": "NIH", "roleName": ["dcite:Funder"]},
            ],
        }
    }
    async with httpx.AsyncClient(transport=_server([], info=httpx.Response(200, json=info))) as c:
        r = await dandi.resolve(c, "dandi:000004")
    assert r.creators == [Creator(name="Kept, First"), Creator(name="Mixed, Kept")]
    assert r.files == _FILES


@pytest.mark.parametrize(
    ("raw", "want"),
    [
        # Before: str() of whatever came first, so a null licence read "None".
        ([None], None),
        ([5], None),
        ([{"id": "spdx:CC0-1.0"}], None),
        ([["spdx:CC0-1.0"]], None),
        ([None, "spdx:CC0-1.0"], "spdx:CC0-1.0"),
        # A blank string names no licence, bare or listed.
        ("", None),
        ([""], None),
        (["", "spdx:CC0-1.0"], "spdx:CC0-1.0"),
        # Positive controls: the first licence of a list, or a bare one, as served.
        (["spdx:CC-BY-4.0", "spdx:CC0-1.0"], "spdx:CC-BY-4.0"),
        ("spdx:CC0-1.0", "spdx:CC0-1.0"),
        ({"id": "spdx:CC0-1.0"}, None),
        (7, None),
    ],
)
def test_a_licence_is_the_first_text_one_never_a_stringified_value(
    raw: object, want: str | None
) -> None:
    assert dandi._license(raw) == want  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_a_null_licence_resolves_to_none_not_the_word_none() -> None:
    """End to end: version info listing ``[null]`` as its licence resolved with
    ``license="None"``, a licence the record does not have. Positive control: the
    served licence list resolves to its first entry."""
    async with httpx.AsyncClient(transport=_server([])) as c:
        assert (await dandi.resolve(c, "dandi:000004")).license == "spdx:CC-BY-4.0"
    info = {"metadata": {**_INFO["metadata"], "license": [None]}}
    async with httpx.AsyncClient(transport=_server([], info=httpx.Response(200, json=info))) as c:
        r = await dandi.resolve(c, "dandi:000004")
    assert r.license is None


def _assets(listed: int, count: object) -> dict:
    body: dict = {
        "results": [
            {"asset_id": f"id-{i}", "path": f"sub-{i}.nwb", "size": i} for i in range(listed)
        ]
    }
    if count is not None:
        body["count"] = count
    return body


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("listed", "count", "note"),
    [
        (100, 891, "first 100 of 891 assets; the manifest is capped at 100"),
        (100, 101, "first 100 of 101 assets; the manifest is capped at 100"),
        # Positive controls: the whole listing, or no count to compare with.
        (100, 100, None),
        (3, 3, None),
        (0, 0, None),
        (2, None, None),
        # `true` is JSON's, not a count (bool is an int subclass).
        (0, True, None),
    ],
)
async def test_a_capped_manifest_is_named_in_truncated(
    listed: int, count: object, note: str | None
) -> None:
    """``DataResource.truncated`` is documented as empty when every list is complete
    (models.py, docs/reference.md). DANDI's manifest is cut at ASSET_PAGE assets, and
    a dandiset of 891 assets resolved with 100 files and ``truncated == {}``, so nothing
    on the record said the rest exist. The listing's ``count`` says how many there are."""
    body = _assets(listed, count)
    async with httpx.AsyncClient(transport=_server([], assets=httpx.Response(200, json=body))) as c:
        r = await dandi.resolve(c, "dandi:000004")
    assert len(r.files) == listed
    assert r.truncated == ({"files": note} if note else {})
