"""OSF as a source: SHARE search and OSF API resolve, beside the answers they give.

Fixtures are verbatim live answers (2026-12-10): the first two pages of "stuttering"
among projects and components (62 hits), a search with no hit, a search past SHARE's
count ("data"), two project records and a registration with their embeds (the licence's
legal text cut to 80 characters).
"""

from __future__ import annotations

import asyncio
import base64
import copy
import json
import os
import re
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from data_aggregator_mcp import _http, osf, router
from data_aggregator_mcp.errors import NotFoundError, UpstreamUnavailableError, ValidationError
from data_aggregator_mcp.models import Creator, DataResource, FileEntry, Link

_FIX = Path(__file__).parent / "fixtures"
LIVE = os.environ.get("DATA_AGGREGATOR_MCP_LIVE") == "1"
live_only = pytest.mark.skipif(not LIVE, reason="set DATA_AGGREGATOR_MCP_LIVE=1 to run")


def _load(name: str) -> dict:
    return json.loads((_FIX / f"{name}.json").read_text())


@pytest.fixture(autouse=True)
def instant_backoff(monkeypatch):
    async def _ns(*_a, **_k):
        return None

    monkeypatch.setattr(_http.asyncio, "sleep", _ns)
    monkeypatch.setattr(_http._ratelimit, "acquire", _ns)


def _serving(*answers: dict | httpx.Response, seen: list[httpx.Request] | None = None):
    queue = [a if isinstance(a, httpx.Response) else httpx.Response(200, json=a) for a in answers]

    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        return queue.pop(0) if len(queue) > 1 else queue[0]

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _cursor_of(request: httpx.Request) -> list | None:
    raw = parse_qs(urlsplit(str(request.url)).query).get("page[cursor]")
    return json.loads(base64.urlsafe_b64decode(raw[0])) if raw else None


# --- search -----------------------------------------------------------------------------


async def test_a_page_reads_whole_and_asks_for_projects_only() -> None:
    seen: list[httpx.Request] = []
    async with _serving(_load("osf_search_stuttering_p1"), seen=seen) as c:
        total, hits = await osf.search(c, "stuttering")
    assert total == 62
    assert [h.id for h in hits] == [
        "osf:vrsjz",
        "osf:cwkpx",
        "osf:rcbd4",
        "osf:mne2u",
        "osf:p3ahn",
        "osf:ph73m",
        "osf:uewph",
        "osf:vctkj",
        "osf:g6wya",
        "osf:jxwha",
    ]
    by_id = {h.id: h for h in hits}
    cwkpx = by_id["osf:cwkpx"]
    assert (cwkpx.source, cwkpx.kind, cwkpx.doi, cwkpx.year, cwkpx.access) == (
        "osf",
        "dataset",
        "10.17605/OSF.IO/CWKPX",
        2024,
        "open",
    )
    assert cwkpx.creators == [Creator(name="Sveta Fichman", orcid="0000-0002-4946-4506")]
    assert cwkpx.links[0].target_id == "https://osf.io/cwkpx"
    # A licence by its URL; "Other" and "No license" name none.
    assert (by_id["osf:p3ahn"].license, by_id["osf:mne2u"].license) == ("CC-BY-4.0", None)
    assert by_id["osf:jxwha"].license is None and by_id["osf:jxwha"].doi is None
    assert by_id["osf:mne2u"].subjects[:3] == ["ADHD", "co-occurrence", "diversity"]
    (req,) = seen
    q = parse_qs(urlsplit(str(req.url)).query)
    assert q == {
        "cardSearchText": ["stuttering"],
        "cardSearchFilter[resourceType]": ["Project,ProjectComponent"],
        "page[size]": ["10"],
    }
    assert req.headers["accept"] == "application/json"


@pytest.mark.parametrize(("offset", "size"), [(10, 10), (7, 10), (25, 3), (9990, 10)])
async def test_an_offset_is_asked_for_as_its_own_cursor(offset, size) -> None:
    """SHARE pages by cursor; one written for the offset serves exactly that slice
    (live 2026-12-10: offsets 7, 10 and 25 each matched a 30-row page's slice)."""
    seen: list[httpx.Request] = []
    async with _serving(_load("osf_search_stuttering_p2"), seen=seen) as c:
        total, hits = await osf.search(c, "stuttering", size=size, offset=offset)
    assert (total, hits[0].id) == (62, "osf:48ny5")
    assert _cursor_of(seen[0]) == ["OC", size, float("inf"), offset]
    # Positive control: page 1 sends no cursor.
    seen.clear()
    async with _serving(_load("osf_search_stuttering_p1"), seen=seen) as c:
        await osf.search(c, "stuttering", size=size)
    assert _cursor_of(seen[0]) is None


async def test_a_count_past_ten_thousand_is_the_window() -> None:
    async with _serving(_load("osf_search_data_many")) as c:
        total, hits = await osf.search(c, "data", size=2)
    assert (total, len(hits)) == (10_000, 2)


async def test_a_page_ending_past_the_window_is_refused_before_asking() -> None:
    seen: list[httpx.Request] = []
    async with _serving(_load("osf_search_stuttering_p2"), seen=seen) as c:
        await osf.search(c, "data", size=10, offset=9990)  # control: ends at 10,000
        with pytest.raises(
            ValidationError,
            match=r"^\[ValidationError\] OSF search serves only the first 10000 records",
        ):
            await osf.search(c, "data", size=10, offset=9991)
    assert len(seen) == 1


async def test_no_hit_is_an_empty_page() -> None:
    async with _serving(_load("osf_search_empty")) as c:
        assert await osf.search(c, "zzqqxxnotawordqq") == (0, [])


def _broken_pages() -> list[dict]:
    page = _load("osf_search_stuttering_p1")

    def with_card(**changes: object) -> dict:
        body = copy.deepcopy(page)
        body["data"][0].update(changes)
        return body

    def first_card(card: object) -> dict:
        body = copy.deepcopy(page)
        body["data"][0] = card
        return body

    return [
        # A card that is not an object is no card, before any field is read.
        first_card("https://osf.io/vrsjz"),
        first_card(None),
        first_card([page["data"][0]]),
        {},
        {"data": None, "meta": {"total": 0}},
        {"data": [], "meta": {}},  # no count: was a total of 0
        {"data": [], "meta": {"total": "62"}},
        {"data": [], "meta": {"total": True}},
        {"data": [], "meta": {"total": -1}},
        {**page, "meta": {"total": "trove:something-else"}},
        with_card(title=[]),
        with_card(title="Stuttering"),
        with_card(**{"@id": "https://example.org/vrsjz"}),
        with_card(**{"@id": "https://osf.io/vrsjz/files"}),
        with_card(creator=[{"name": "Angelica Bernabe"}]),
        with_card(rights=[{"@id": 7}]),
        with_card(isPartOf=[{"name": "parent"}]),
        {"errors": [{"status": 500, "title": "Internal Server Error"}]},
    ]


@pytest.mark.parametrize("body", _broken_pages())
async def test_a_broken_page_is_an_outage_not_no_hits(body) -> None:
    # Positive control: the live page reads.
    async with _serving(_load("osf_search_stuttering_p1")) as c:
        assert (await osf.search(c, "stuttering"))[0] == 62
    seen: list[httpx.Request] = []
    async with _serving(body, seen=seen) as c:
        with pytest.raises(
            UpstreamUnavailableError,
            match=r"^\[UpstreamUnavailableError\] OSF search returned an unparseable 200 body "
            r"after 3 tries: UpstreamEnvelopeError\(['\"]no OSF search result list in ",
        ):
            await osf.search(c, "stuttering")
    assert len(seen) == 3


_WRONG = ["x", 7, True, 1.5, [1], {"k": 1}, None]


def _paths(node, path=()):
    yield path
    if isinstance(node, dict):
        for k, v in node.items():
            yield from _paths(v, (*path, k))
    elif isinstance(node, list) and node:
        yield from _paths(node[0], (*path, 0))


def _with(base, path, value):
    doc = copy.deepcopy(base)
    *parents, last = path
    node = doc
    for p in parents:
        node = node[p]
    node[last] = value
    return doc


def test_no_wrong_typed_card_field_escapes_as_a_bare_error() -> None:
    """Every field of every live card set to every JSON type: the check refuses it, or
    the card reads cleanly."""
    cards = _load("osf_search_stuttering_p1")["data"]
    assert all(osf._is_card(c) for c in cards)  # positive control
    escaped, refused = [], 0
    for card in cards:
        for path in _paths(card):
            if not path:
                continue
            for value in _WRONG:
                doc = _with(card, path, value)
                if not osf._is_card(doc):
                    refused += 1
                    continue
                try:
                    osf._normalize_card(doc)
                except Exception as exc:  # noqa: BLE001 - the point is that nothing escapes
                    escaped.append((card["@id"], path, value, type(exc).__name__))
    assert escaped == []
    assert refused > 0


def _card(guid: str) -> dict:
    """A live card from the "stuttering" pages, by its GUID."""
    for page in ("osf_search_stuttering_p1", "osf_search_stuttering_p2"):
        for c in _load(page)["data"]:
            if c["@id"] == f"https://osf.io/{guid}":
                return c
    raise KeyError(guid)


def _landing(guid: str) -> Link:
    return Link(rel="landing_page", target_id=f"https://osf.io/{guid}")


# Whole records, not fields: a search hit is compacted, which cuts the description and
# caps the lists, so the tests above read only what survives compaction.
_WHOLE_CARDS = {
    # A description as served, with its trailing newline; a DOI beside the OSF URL.
    "cwkpx": DataResource(
        id="osf:cwkpx",
        source="osf",
        kind="dataset",
        title="Stuttering project cross-linguistic analysis",
        creators=[Creator(name="Sveta Fichman", orcid="0000-0002-4946-4506")],
        year=2024,
        description="Bilingualism and Stuttering project, paper on cross-linguistic differences",
        doi="10.17605/OSF.IO/CWKPX",
        access="open",
        last_updated="2024-06-09",
        links=[_landing("cwkpx")],
    ),
    # Keywords then subject labels; "No license" names none; modified two years on.
    "vctkj": DataResource(
        id="osf:vctkj",
        source="osf",
        kind="dataset",
        title="Evidence for the treatment of co-occuring stuttering and speech sound "
        "disorders in children: A scoping review of the literature.",
        creators=[
            Creator(name="Elisabeth Harrison"),
            Creator(name="Rachael Unicomb", orcid="0000-0001-5614-4597"),
            Creator(name="Joanne Walters"),
            Creator(name="Jacqueline Collins"),
        ],
        year=2024,
        description="A scoping review of the evidence for the treatment of co-occurring "
        "stuttering and speech sound disorders in children.",
        doi="10.17605/OSF.IO/VCTKJ",
        subjects=[
            "Co-occuring stuttering and speech sound disorders",
            "Medicine and Health Sciences",
        ],
        access="open",
        last_updated="2026-06-05",
        links=[_landing("vctkj")],
    ),
    # A component: isPartOf names its project.
    "xse5g": DataResource(
        id="osf:xse5g",
        source="osf",
        kind="dataset",
        title="Handedness in stuttering: Meta-analyses",
        creators=[
            Creator(name="Sebastian Ocklenburg", orcid="0000-0001-5882-3200"),
            Creator(name="Christos Samsouris"),
            Creator(name="Marietta Papadatou-Pastou", orcid="0000-0002-2834-4003"),
            Creator(name="Anastasia-Konstantina Papadopoulou", orcid="0000-0002-8850-8778"),
            Creator(name="Annakarina Mundorf", orcid="0000-0002-3667-5339"),
        ],
        year=2022,
        access="open",
        last_updated="2024-07-11",
        links=[_landing("xse5g"), Link(rel="part_of", target_id="osf:e5g4k")],
    ),
    # No description; "Other" names no licence.
    "mne2u": DataResource(
        id="osf:mne2u",
        source="osf",
        kind="dataset",
        title="Network Models for Assessing the Co-occurrence between Stuttering and ADHD",
        creators=[
            Creator(name="Peter Howell", orcid="0000-0001-5361-5031"),
            Creator(name="Fjorda Kazazi", orcid="0000-0001-6307-3408"),
        ],
        year=2026,
        subjects=[
            "ADHD",
            "co-occurrence",
            "diversity",
            "network models",
            "phonological working memory",
            "stuttering",
        ],
        access="open",
        last_updated="2026-08-04",
        links=[_landing("mne2u")],
    ),
}


@pytest.mark.parametrize("guid", list(_WHOLE_CARDS))
def test_a_card_reads_whole(guid) -> None:
    assert osf._normalize_card(_card(guid)) == _WHOLE_CARDS[guid]


def test_a_blank_description_or_date_is_none_not_text() -> None:
    card = _card("cwkpx")
    blank = {**card, "description": [{"@value": " \n"}]}
    undated = {k: v for k, v in card.items() if k != "dateModified"}
    assert osf._normalize_card(card).description == _WHOLE_CARDS["cwkpx"].description
    assert osf._normalize_card(blank).description is None
    assert osf._normalize_card(card).last_updated == "2024-06-09"
    assert osf._normalize_card(undated).last_updated is None


# OSF's CC0 licence as its API names it (osf_registration_jyrua.json): the name has no
# SPDX id, the URL has one.
_CC0_URL = "https://creativecommons.org/publicdomain/zero/1.0/legalcode"
_CC0_NAME = [{"@value": "CC0 1.0 Universal"}]


@pytest.mark.parametrize(
    ("rights", "licence"),
    [
        ([{"@id": _CC0_URL, "name": _CC0_NAME}], "CC0-1.0"),  # by its URL
        ([{"name": _CC0_NAME}], "CC0 1.0 Universal"),  # no URL: the name, as written
        ([{"name": [{"@value": "MIT License"}]}], "MIT"),  # no URL: by its name
        ([{"name": [{"@value": "Other"}]}, {"name": _CC0_NAME}], "CC0 1.0 Universal"),
    ],
)
def test_a_licence_is_read_by_its_url_then_its_name(rights, licence) -> None:
    card = _card("p3ahn")
    assert osf._normalize_card(card).license == "CC-BY-4.0"  # positive control: as served
    assert osf._normalize_card({**card, "rights": rights}).license == licence


# --- resolve ----------------------------------------------------------------------------


def _osf_api(records: dict[str, httpx.Response], seen: list[str] | None = None):
    """The OSF API: a record per path; a node's lists empty; anything else 404."""
    empty_files = {"data": [], "links": {"next": None}}
    lists = {
        "children/": {"data": [], "links": {"meta": {"total": 0}}},
        "files/": {"data": []},
        "files/osfstorage/": empty_files,
    }

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if seen is not None:
            seen.append(path)
        if path in records:
            return records[path]
        for tail, body in lists.items():
            if path.startswith("/v2/nodes/") and path.endswith(f"/{tail}"):
                return httpx.Response(200, json=body)
        return httpx.Response(404, json={"errors": [{"detail": "Not found."}]})

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def test_a_project_resolves_with_its_contributors_licence_and_doi() -> None:
    seen: list[str] = []
    ok = {"/v2/nodes/p3ahn/": httpx.Response(200, json=_load("osf_node_p3ahn"))}
    async with _osf_api(ok, seen) as c:
        r = await osf.resolve(c, "osf:p3ahn")
    assert (r.id, r.source, r.kind, r.doi, r.license, r.year) == (
        "osf:p3ahn",
        "osf",
        "dataset",
        "10.17605/OSF.IO/P3AHN",
        "CC-BY-4.0",
        2022,
    )
    assert r.title == "Virtual reality exposure therapy for reducing social anxiety in stuttering"
    assert [a.name for a in r.creators] == ["Ian Chard", "Nejra van Zalk", "Lorenzo Picinali"]
    assert r.truncated == {}
    assert "/v2/nodes/p3ahn/files/osfstorage/" in seen


async def test_a_registration_resolves_where_osf_serves_it() -> None:
    """A registration answers 404 on /nodes/<guid>/ and its record on /registrations/."""
    reg = {"/v2/registrations/jyrua/": httpx.Response(200, json=_load("osf_registration_jyrua"))}
    async with _osf_api(reg) as c:
        r = await osf.resolve(c, "osf:jyrua")
    assert (r.id, r.doi, r.license, r.title) == (
        "osf:jyrua",
        "10.17605/OSF.IO/JYRUA",
        "CC0-1.0",
        "Stuttering project cross-linguistic analysis",
    )


async def test_resolve_says_why_a_guid_has_no_record() -> None:
    ok = {"/v2/nodes/7gpyb/": httpx.Response(200, json=_load("osf_node_7gpyb"))}
    async with _osf_api(ok) as c:
        assert (await osf.resolve(c, "osf:7GPYB")).id == "osf:7gpyb"  # positive control
        with pytest.raises(
            NotFoundError,
            match=r"^\[NotFoundError\] OSF has no project, component or registration zzzzz$",
        ):
            await osf.resolve(c, "osf:zzzzz")
    seen: list[str] = []
    private = {"/v2/nodes/abcde/": httpx.Response(401, json={"errors": [{"detail": "x"}]})}
    async with _osf_api(private, seen) as c:
        with pytest.raises(
            NotFoundError,
            match=r"^\[NotFoundError\] OSF withholds abcde from anonymous callers",
        ):
            await osf.resolve(c, "osf:abcde")
        with pytest.raises(NotFoundError, match=r"^\[NotFoundError\] malformed OSF id"):
            await osf.resolve(c, "osf:../x")
    assert seen == ["/v2/nodes/abcde/"]  # the malformed id asked for nothing


_EMBEDDED = "?embed=contributors&embed=license&embed=identifiers"


async def test_a_record_is_asked_for_with_its_embeds_as_json_on_each_path() -> None:
    """The contributors, licence and identifiers ``_normalize_node`` reads come embedded
    only when asked for; a registration is asked for the same way on its own path."""
    sent: list[tuple[str, str, str | None]] = []
    node, reg = _load("osf_node_p3ahn"), _load("osf_registration_jyrua")
    answers = {
        "/v2/nodes/p3ahn/": httpx.Response(200, json=node),
        "/v2/registrations/jyrua/": httpx.Response(200, json=reg),
        "/v2/nodes/abcde/": httpx.Response(401),
        "/v2/nodes/fghij/": httpx.Response(204),
    }

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append((request.method, str(request.url), request.headers.get("accept")))
        return answers.get(request.url.path, httpx.Response(404, json={"errors": []}))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        assert await osf._record(c, "p3ahn") == node
        assert sent == [("GET", f"{osf.API}/nodes/p3ahn/{_EMBEDDED}", "application/json")]
        sent.clear()
        assert await osf._record(c, "jyrua") == reg
        assert sent == [
            ("GET", f"{osf.API}/nodes/jyrua/{_EMBEDDED}", "application/json"),
            ("GET", f"{osf.API}/registrations/jyrua/{_EMBEDDED}", "application/json"),
        ]
        # A withheld record (401) and one answered with no content are withheld, not
        # absent: neither is looked for as a registration.
        sent.clear()
        assert await osf._record(c, "abcde") is osf._WITHHELD
        assert await osf._record(c, "fghij") is osf._WITHHELD
        assert [u for _, u, _ in sent] == [
            f"{osf.API}/nodes/abcde/{_EMBEDDED}",
            f"{osf.API}/nodes/fghij/{_EMBEDDED}",
        ]
        assert await osf._record(c, "zzzzz") is osf._MISSING


@pytest.mark.parametrize("status", [401, 403, 410])
async def test_a_private_or_deleted_node_is_withheld_not_an_outage(status) -> None:
    """401/403: private, to an anonymous caller; 410: deleted. Each is the record
    withheld, asked for once, never retried as an outage or looked for as a registration."""
    seen: list[str] = []
    records = {
        "/v2/nodes/abcde/": httpx.Response(status, json={"errors": [{"detail": "x"}]}),
        "/v2/nodes/7gpyb/": httpx.Response(200, json=_load("osf_node_7gpyb")),
    }
    async with _osf_api(records, seen) as c:
        with pytest.raises(NotFoundError) as err:
            await osf.resolve(c, "osf:abcde")
        assert seen == ["/v2/nodes/abcde/"]
        # Positive control: a served node on the same client resolves.
        assert (await osf.resolve(c, "osf:7gpyb")).id == "osf:7gpyb"
    assert str(err.value) == (
        "[NotFoundError] OSF withholds abcde from anonymous callers: private or deleted"
    )
    gone = httpx.Response(status)
    assert osf._withheld(gone) is True
    assert [osf._withheld(httpx.Response(s)) for s in (200, 400, 404, 409, 411, 500)] == [False] * 6


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("data", "attributes", "title"), None),
        (("data", "attributes", "tags"), "stuttering"),
        (("data", "embeds", "contributors"), None),
        (("data", "embeds", "contributors", "links", "meta", "total_bibliographic"), "3"),
        (("data", "embeds", "identifiers", "data"), None),
        (("data", "embeds", "license", "data", "attributes", "name"), 7),
        (("data", "id"), 7),
    ],
)
async def test_a_broken_record_is_an_outage_not_a_record(path, value) -> None:
    good = _load("osf_node_p3ahn")
    async with _osf_api({"/v2/nodes/p3ahn/": httpx.Response(200, json=good)}) as c:
        assert (await osf.resolve(c, "osf:p3ahn")).license == "CC-BY-4.0"  # positive control
    bad = {"/v2/nodes/p3ahn/": httpx.Response(200, json=_with(good, path, value))}
    async with _osf_api(bad) as c:
        with pytest.raises(
            UpstreamUnavailableError,
            match=r"^\[UpstreamUnavailableError\] OSF resolve returned an unparseable 200 body",
        ):
            await osf.resolve(c, "osf:p3ahn")


def test_no_wrong_typed_record_field_escapes_as_a_bare_error() -> None:
    records = [_load("osf_node_7gpyb"), _load("osf_node_p3ahn"), _load("osf_registration_jyrua")]
    for body in records:
        osf._check_node(body)  # positive control: every live record passes
    escaped, refused = [], 0
    for body in records:
        for path in _paths(body):
            if not path:
                continue
            for value in _WRONG:
                doc = _with(body, path, value)
                try:
                    osf._check_node(doc)
                except _http.UpstreamEnvelopeError:
                    refused += 1
                    continue
                try:
                    osf._normalize_node("abcde", doc)
                except Exception as exc:  # noqa: BLE001 - the point is that nothing escapes
                    escaped.append((path, value, type(exc).__name__))
    assert escaped == []
    assert refused > 0


async def test_the_router_routes_an_osf_id_to_the_osf_source() -> None:
    router._RESOLVE_CACHE.clear()
    ok = {"/v2/nodes/7gpyb/": httpx.Response(200, json=_load("osf_node_7gpyb"))}
    async with _osf_api(ok) as c:
        r = await router.resolve(c, "osf:7gpyb")
    assert (r.id, r.source) == ("osf:7gpyb", "osf")


# --- live -------------------------------------------------------------------------------


@live_only
@pytest.mark.parametrize(
    ("query", "guid"),
    [
        # Round-5 key deposits on OSF with no DOI, never found in 180 benchmark runs.
        ("adults who stutter cortical tracking", "7gpyb"),  # V3 S4
        ("speech-motor control speech comprehension stuttering", "5jkur"),  # V3 S5
        ("bird-window collisions", "zpgt7"),  # V4 S22
        ("bird-window collisions", "v5nu4"),  # V4 S23
    ],
)
async def test_live_search_finds_osf_deposits_no_doi_index_holds(query, guid) -> None:
    async with httpx.AsyncClient(timeout=60, follow_redirects=True) as c:
        total, hits = await osf.search(c, query, size=20)
    assert f"osf:{guid}" in [h.id for h in hits], (total, [h.id for h in hits])


@live_only
async def test_live_an_offset_cursor_serves_the_slice_of_a_larger_page() -> None:
    async with httpx.AsyncClient(timeout=60, follow_redirects=True) as c:
        total, whole = await osf.search(c, "stuttering", size=30)
        _, part = await osf.search(c, "stuttering", size=10, offset=7)
    assert total > 30
    assert [h.id for h in part] == [h.id for h in whole[7:17]]


@live_only
async def test_live_a_project_resolves_with_files_fetch_accepts() -> None:
    from data_aggregator_mcp import fetch_gate

    async with httpx.AsyncClient(timeout=90, follow_redirects=True) as c:
        r = await router.resolve(c, "osf:7gpyb")
        reg = await router.resolve(c, "osf:jyrua")
    assert r.title.startswith("Cortical tracking of speech")
    assert len(r.files) > 100 and all(f.checksum and f.checksum.startswith("md5:") for f in r.files)
    assert fetch_gate.refusal(r) is None
    assert reg.doi == "10.17605/OSF.IO/JYRUA" and reg.files


async def test_only_bibliographic_contributors_are_creators_and_only_a_doi_is_the_doi() -> None:
    """OSF lists non-bibliographic contributors (project admins left off the citation)
    and identifiers of other kinds (ARKs) beside the DOI."""
    body = _load("osf_node_p3ahn")
    data = body["data"]["embeds"]
    data["contributors"]["data"][0]["attributes"]["bibliographic"] = False
    data["contributors"]["links"]["meta"]["total_bibliographic"] = 2
    data["identifiers"]["data"].insert(
        0, {"attributes": {"category": "ark", "value": "c7605/osf.io/p3ahn"}}
    )
    # Positive control: the record as served reads all three and its DOI.
    async with _osf_api(
        {"/v2/nodes/p3ahn/": httpx.Response(200, json=_load("osf_node_p3ahn"))}
    ) as c:
        whole = await osf.resolve(c, "osf:p3ahn")
    assert [a.name for a in whole.creators] == ["Ian Chard", "Nejra van Zalk", "Lorenzo Picinali"]
    async with _osf_api({"/v2/nodes/p3ahn/": httpx.Response(200, json=body)}) as c:
        r = await osf.resolve(c, "osf:p3ahn")
    assert [a.name for a in r.creators] == ["Nejra van Zalk", "Lorenzo Picinali"]
    assert (r.doi, r.truncated) == ("10.17605/OSF.IO/P3AHN", {})


# --- the record, field by field ---------------------------------------------------------
# Whole-resource comparisons: a mutation of any field `_normalize_node` writes changes the
# resource, so each test compares all of it, written out (#88: 51 survivors here).


def _resource(guid: str, **fields) -> DataResource:
    return DataResource(
        id=f"osf:{guid}",
        source="osf",
        kind="dataset",
        access="open",
        links=[Link(rel="landing_page", target_id=f"https://osf.io/{guid}")],
        **fields,
    )


_P3AHN = _resource(
    "p3ahn",
    title="Virtual reality exposure therapy for reducing social anxiety in stuttering",
    creators=[
        Creator(name="Ian Chard", orcid="0000-0003-0539-6289"),
        Creator(name="Nejra van Zalk", orcid="0000-0002-3504-9037"),
        Creator(name="Lorenzo Picinali", orcid=None),
    ],
    year=2022,
    description=(
        "Randomised controlled trial of virtual reality exposure therapy designed to "
        "reduce social anxiety associated with stuttering"
    ),
    doi="10.17605/OSF.IO/P3AHN",
    subjects=[],
    license="CC-BY-4.0",
    last_updated="2023-01-25T09:59:30.818027",
)


@pytest.mark.parametrize(
    ("fixture", "guid", "expected"),
    [
        ("osf_node_p3ahn", "p3ahn", _P3AHN),
        (
            # No licence and no identifier: both read as None; five tags.
            "osf_node_7gpyb",
            "7gpyb",
            _resource(
                "7gpyb",
                title=(
                    "Cortical tracking of speech is reduced in adults who stutter when "
                    "listening for speaking"
                ),
                creators=[
                    Creator(name="Mikel Lizarazu", orcid="0000-0001-5660-3087"),
                    Creator(name="Simone Gastaldon", orcid="0000-0002-0818-2131"),
                ],
                year=2023,
                description=_load("osf_node_7gpyb")["data"]["attributes"]["description"],
                doi=None,
                subjects=[
                    "adults who stutter",
                    "cortical tracking of speech",
                    "electroencephalography",
                    "speech-brain entrainment",
                    "speech-motor network",
                ],
                license=None,
                last_updated="2024-02-23T18:05:16.449389",
            ),
        ),
        (
            # CC0's name maps to no SPDX id; its URL does. The description's newline goes.
            "osf_registration_jyrua",
            "jyrua",
            _resource(
                "jyrua",
                title="Stuttering project cross-linguistic analysis",
                creators=[Creator(name="Sveta Fichman", orcid="0000-0002-4946-4506")],
                year=2024,
                description=(
                    "Bilingualism and Stuttering project, paper on cross-linguistic differences"
                ),
                doi="10.17605/OSF.IO/JYRUA",
                subjects=[],
                license="CC0-1.0",
                last_updated="2024-06-09T15:58:13.393686",
            ),
        ),
    ],
)
def test_each_live_record_reads_as_this_whole_resource(fixture, guid, expected) -> None:
    body = _load(fixture)
    osf._check_node(body)
    assert osf._normalize_node(guid, body) == expected


def _contributor(full_name: str | None, unregistered: str | None, bibliographic=True) -> dict:
    """A contributor as OSF embeds it; a None full_name stands for a user embed without one."""
    user = {} if full_name is None else {"full_name": full_name, "external_identity": {}}
    return {
        "attributes": {"bibliographic": bibliographic, "unregistered_contributor": unregistered},
        "embeds": {"users": {"data": {"attributes": user}}},
    }


def _with_contributors(contributors: list[dict], total: int) -> dict:
    body = _load("osf_node_p3ahn")
    listed = body["data"]["embeds"]["contributors"]
    listed["data"] = contributors
    listed["links"]["meta"]["total_bibliographic"] = total
    osf._check_node(body)  # every case is a record OSF could serve
    return body


def test_a_creator_is_named_by_the_user_then_by_the_unregistered_name_else_left_out() -> None:
    body = _with_contributors(
        [
            _contributor("Admin Only", None, bibliographic=False),  # left off the citation
            _contributor("Ada Lovelace", "Ada L."),  # the user's name wins
            _contributor(None, "Grace Hopper"),  # no user name: the name given on the node
            _contributor("", "Alan Turing"),
            _contributor("", ""),  # no name at all: no creator
            _contributor(None, None),
        ],
        total=5,
    )
    assert osf._normalize_node("p3ahn", body) == _P3AHN.model_copy(
        update={
            "creators": [
                Creator(name="Ada Lovelace"),
                Creator(name="Grace Hopper"),
                Creator(name="Alan Turing"),
            ],
            "truncated": {"creators": "the first 3 of 5 contributors"},
        }
    )


@pytest.mark.parametrize(
    ("total", "truncated"),
    [(1, {}), (2, {"creators": "the first 1 of 2 contributors"})],
)
def test_creators_are_marked_truncated_only_when_osf_counts_more(total, truncated) -> None:
    body = _with_contributors([_contributor("Ada Lovelace", None)], total=total)
    assert osf._normalize_node("p3ahn", body) == _P3AHN.model_copy(
        update={"creators": [Creator(name="Ada Lovelace")], "truncated": truncated}
    )


@pytest.mark.parametrize(
    ("description", "tags", "read_as"),
    [
        (None, None, (None, [])),
        ("  \n", [], (None, [])),
        ("  An abstract.\n", ["b", "", "a", "b"], ("An abstract.", ["b", "a"])),
    ],
)
def test_a_missing_or_blank_description_is_none_and_tags_are_unique(
    description, tags, read_as
) -> None:
    body = _with(_load("osf_node_p3ahn"), ("data", "attributes", "description"), description)
    body = _with(body, ("data", "attributes", "tags"), tags)
    osf._check_node(body)
    r = osf._normalize_node("p3ahn", body)
    assert (r.description, r.subjects) == read_as
    assert r == _P3AHN.model_copy(update={"description": read_as[0], "subjects": read_as[1]})


def test_the_first_doi_is_the_doi_whatever_identifiers_come_before_it() -> None:
    body = _load("osf_node_p3ahn")
    body["data"]["embeds"]["identifiers"]["data"] = [
        {"attributes": {"category": "ark", "value": "c7605/osf.io/p3ahn"}},
        {"attributes": {"category": "doi", "value": "10.17605/OSF.IO/P3AHN"}},
        {"attributes": {"category": "doi", "value": "10.9999/second"}},
    ]
    osf._check_node(body)
    assert osf._normalize_node("p3ahn", body) == _P3AHN
    body["data"]["embeds"]["identifiers"]["data"] = [
        {"attributes": {"category": "ark", "value": "c7605/osf.io/p3ahn"}}
    ]
    assert osf._normalize_node("p3ahn", body) == _P3AHN.model_copy(update={"doi": None})


# --- a contributor's user, read where OSF embeds it --------------------------------------
# `_is_contributor` reads the user at embeds.users.data.attributes. Every live record has
# a str name and ORCID id there, so a wrong path read None, which passes as "no user", and
# nothing failed (#88: 19 survivors). A wrong-typed name or id at the right path is
# refused only if the check reads that path.

_USER = ("embeds", "users", "data", "attributes")


@pytest.mark.parametrize(
    "field",
    [("full_name",), ("external_identity", "ORCID", "id")],
)
@pytest.mark.parametrize("value", [7, ["Ian Chard"], {"name": "Ian Chard"}, True])
async def test_a_contributor_whose_user_name_or_orcid_is_not_text_is_refused(field, value) -> None:
    good = _load("osf_node_p3ahn")
    contributor = good["data"]["embeds"]["contributors"]["data"][0]
    assert osf._is_contributor(contributor) is True  # positive control: as served
    bad = _with(good, ("data", "embeds", "contributors", "data", 0, *_USER, *field), value)
    assert osf._is_contributor(bad["data"]["embeds"]["contributors"]["data"][0]) is False

    async with _osf_api({"/v2/nodes/p3ahn/": httpx.Response(200, json=good)}) as c:
        assert await osf.resolve(c, "osf:p3ahn") == _P3AHN  # positive control
    async with _osf_api({"/v2/nodes/p3ahn/": httpx.Response(200, json=bad)}) as c:
        with pytest.raises(UpstreamUnavailableError) as caught:
            await osf.resolve(c, "osf:p3ahn")
    envelope = _http.UpstreamEnvelopeError(f"no OSF record in {bad!r:.200}")
    assert str(caught.value) == (
        "[UpstreamUnavailableError] OSF resolve returned an unparseable 200 body after "
        f"3 tries: {envelope!r}"
    )


def test_a_contributor_with_no_user_or_a_null_name_and_orcid_is_admitted() -> None:
    """A user embed without attributes, or a user without a name or an ORCID id, is a
    contributor the normalizer reads past; a wrong-typed name under them is not."""
    base = _load("osf_node_p3ahn")["data"]["embeds"]["contributors"]["data"][0]
    for path in [_USER, (*_USER, "full_name"), (*_USER, "external_identity", "ORCID", "id")]:
        assert osf._is_contributor(_with(base, path, None)) is True
    assert osf._is_contributor(_with(base, _USER, {"full_name": 7})) is False


# --- resolve, whole --------------------------------------------------------------------
# A resolved record is the node's normalized record with its files and, merged with the
# creators' note, what the file list leaves out. No test resolved a node with files, a
# component or an add-on, or by a padded id (#88: 12 survivors in `resolve`).

_ROOT_FILES = "/v2/nodes/p3ahn/files/osfstorage/"
# A file entry as the live osf.io/sv3qh root listing serves it, trimmed to what is read.
_A_FILE = {
    "id": "68d5cdadcfbda77f33b8f6eb",
    "type": "files",
    "attributes": {
        "name": "Metadata.docx",
        "kind": "file",
        "size": 23183,
        "extra": {"hashes": {"md5": "2eb01bb7a94117ac5053b0cdd03fc3c1"}},
    },
    "links": {"download": "https://osf.io/download/f23vk/"},
}
_METADATA = FileEntry(
    name="Metadata.docx",
    size=23183,
    url="https://osf.io/download/f23vk/",
    checksum="md5:2eb01bb7a94117ac5053b0cdd03fc3c1",
)


def _p3ahn_with(total_bibliographic: int, children: dict, storage: dict) -> httpx.AsyncClient:
    record = _load("osf_node_p3ahn")
    record["data"]["embeds"]["contributors"]["links"]["meta"]["total_bibliographic"] = (
        total_bibliographic
    )
    return _osf_api(
        {
            "/v2/nodes/p3ahn/": httpx.Response(200, json=record),
            _ROOT_FILES: httpx.Response(200, json={"data": [_A_FILE], "links": {"next": None}}),
            "/v2/nodes/p3ahn/children/": httpx.Response(200, json=children),
            "/v2/nodes/p3ahn/files/": httpx.Response(200, json=storage),
        }
    )


_NO_CHILD = {"data": [], "links": {"meta": {"total": 0}}}
_OWN_STORAGE_ONLY = {"data": [{"attributes": {"kind": "folder", "provider": "osfstorage"}}]}


@pytest.mark.parametrize(
    ("total_bibliographic", "children", "storage", "truncated"),
    [
        # Neither note: no "files" key at all, not an empty one.
        (3, _NO_CHILD, _OWN_STORAGE_ONLY, {}),
        # Only the files' note.
        (
            3,
            {"data": [{"id": "ezum7"}], "links": {"meta": {"total": 1}}},
            _OWN_STORAGE_ONLY,
            {
                "files": "not listed: the files of its 1 component (osf.io/ezum7). "
                "Only the node's own OSF storage is listed"
            },
        ),
        # Both notes, side by side: the creators' from the record, the files' from the lists.
        (
            4,
            {"data": [{"id": "ezum7"}, {"id": "k2x9q"}], "links": {"meta": {"total": 3}}},
            {
                "data": [
                    {"attributes": {"kind": "folder", "provider": "osfstorage"}},
                    {"attributes": {"kind": "folder", "provider": "github"}},
                ]
            },
            {
                "creators": "the first 3 of 4 contributors",
                "files": "not listed: the files of its 3 components (osf.io/ezum7, "
                "osf.io/k2x9q, …); its files on github. Only the node's own OSF storage "
                "is listed",
            },
        ),
    ],
)
async def test_a_resolved_node_is_its_record_with_its_files_and_what_they_leave_out(
    total_bibliographic, children, storage, truncated
) -> None:
    async with _p3ahn_with(total_bibliographic, children, storage) as c:
        r = await osf.resolve(c, "osf:p3ahn")
    assert r == _P3AHN.model_copy(update={"files": [_METADATA], "truncated": truncated})


@pytest.mark.parametrize("resource_id", ["osf:p3ahn", "osf:P3AHN", "osf: p3ahn\n", "osf:\tP3ahn "])
async def test_an_id_resolves_trimmed_and_lower_cased_and_one_with_an_inner_space_does_not(
    resource_id,
) -> None:
    seen: list[str] = []
    async with _osf_api(
        {"/v2/nodes/p3ahn/": httpx.Response(200, json=_load("osf_node_p3ahn"))}, seen
    ) as c:
        assert await osf.resolve(c, resource_id) == _P3AHN
        assert sorted(seen) == [
            "/v2/nodes/p3ahn/",
            "/v2/nodes/p3ahn/children/",
            "/v2/nodes/p3ahn/files/",
            "/v2/nodes/p3ahn/files/osfstorage/",
        ]
        seen.clear()
        with pytest.raises(
            NotFoundError,
            match=r"^" + re.escape("[NotFoundError] malformed OSF id 'osf:p3 ahn'") + r"$",
        ):
            await osf.resolve(c, "osf:p3 ahn")
    assert seen == []  # the malformed id asked for nothing


# --- resolve, when one of its two listings fails ----------------------------------------
# `resolve` lists the node's files and what they leave out at once. When one side failed,
# a bare `asyncio.gather` raised at once and left the other running: its requests (and
# their retries) went on after the caller had its answer.


def _gated(
    answers: dict[str, httpx.Response], gate: asyncio.Event, ends: list[tuple[str, str]]
) -> httpx.AsyncClient:
    """``answers`` at once; any other path (an empty list) only once ``gate`` opens,
    recording in ``ends`` whether it was answered or cancelled while it waited."""
    lists = {"children/": {"data": [], "links": {"meta": {"total": 0}}}, "files/": {"data": []}}

    async def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path in answers:
            return answers[path]
        try:
            await gate.wait()
        except asyncio.CancelledError:
            ends.append(("cancelled", path))
            raise
        ends.append(("answered", path))
        return httpx.Response(200, json=next(b for t, b in lists.items() if path.endswith(t)))

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def _settle(gate: asyncio.Event) -> None:
    """Let whatever is still waiting finish, so a failing run leaves no task behind."""
    gate.set()
    others = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
    await asyncio.gather(*others, return_exceptions=True)


async def test_a_failed_file_listing_stops_the_other_listing_before_resolve_raises() -> None:
    record = {"/v2/nodes/p3ahn/": httpx.Response(200, json=_load("osf_node_p3ahn"))}
    gate, ends = asyncio.Event(), []
    # Positive control: with the root listed and the other lists answering, the node
    # resolves whole, and both lists were answered.
    gate.set()
    listed = {_ROOT_FILES: httpx.Response(200, json={"data": [_A_FILE], "links": {"next": None}})}
    async with _gated({**record, **listed}, gate, ends) as c:
        assert await osf.resolve(c, "osf:p3ahn") == _P3AHN.model_copy(update={"files": [_METADATA]})
    assert sorted(ends) == [
        ("answered", "/v2/nodes/p3ahn/children/"),
        ("answered", "/v2/nodes/p3ahn/files/"),
    ]
    # The files withheld (401) while the other lists are still waiting: by the time
    # resolve raises, those requests are cancelled, not left running.
    gate, ends = asyncio.Event(), []
    async with _gated({**record, _ROOT_FILES: httpx.Response(401)}, gate, ends) as c:
        try:
            with pytest.raises(NotFoundError, match=r"OSF withholds the files of p3ahn"):
                await osf.resolve(c, "osf:p3ahn")
            assert sorted(ends) == [
                ("cancelled", "/v2/nodes/p3ahn/children/"),
                ("cancelled", "/v2/nodes/p3ahn/files/"),
            ]
        finally:
            await _settle(gate)


# --- blank text is no value -------------------------------------------------------------
# An empty name was already no creator on a node and no licence; a name of whitespace
# only was read as one: a creator " ", a licence "   ", a subject "\t". On a card even an
# empty name was a creator.

_BLANKS = ["", " ", "\t\n", " ", "  "]


@pytest.mark.parametrize("blank", _BLANKS)
def test_a_blank_licence_name_names_no_licence(blank) -> None:
    card = _card("p3ahn")
    assert osf._normalize_card(card).license == "CC-BY-4.0"  # positive control: as served
    # A name with text is kept as written, padding and all.
    kept = {**card, "rights": [{"name": [{"@value": " My Licence "}]}]}
    assert osf._normalize_card(kept).license == " My Licence "
    alone = {**card, "rights": [{"name": [{"@value": blank}]}]}
    assert osf._normalize_card(alone).license is None
    first = {**card, "rights": [{"name": [{"@value": blank}]}, {"name": _CC0_NAME}]}
    assert osf._normalize_card(first).license == "CC0 1.0 Universal"


@pytest.mark.parametrize("blank", _BLANKS)
def test_a_card_creator_with_a_blank_name_is_left_out(blank) -> None:
    card = _card("mne2u")
    assert osf._normalize_card(card) == _WHOLE_CARDS["mne2u"]  # positive control
    agents = [
        {"name": [{"@value": blank}]},
        {"name": [{"@value": "Ada Lovelace"}]},
        {"name": [{"@value": blank}, {"@value": "Grace Hopper"}]},  # the first named one
    ]
    assert osf._normalize_card({**card, "creator": agents}) == _WHOLE_CARDS["mne2u"].model_copy(
        update={"creators": [Creator(name="Ada Lovelace"), Creator(name="Grace Hopper")]}
    )


@pytest.mark.parametrize("blank", _BLANKS)
def test_a_contributor_with_a_blank_name_is_named_by_the_next_name_else_left_out(blank) -> None:
    body = _with_contributors(
        [
            _contributor("Ada Lovelace", None),  # positive control: a named user
            _contributor(blank, "Grace Hopper"),  # a blank user name: the name on the node
            _contributor(None, blank),
            _contributor(blank, blank),
        ],
        total=4,
    )
    assert osf._normalize_node("p3ahn", body) == _P3AHN.model_copy(
        update={
            "creators": [Creator(name="Ada Lovelace"), Creator(name="Grace Hopper")],
            "truncated": {"creators": "the first 2 of 4 contributors"},
        }
    )


@pytest.mark.parametrize("blank", _BLANKS)
def test_a_blank_keyword_subject_or_tag_is_no_subject(blank) -> None:
    card = _card("mne2u")
    subjects = _WHOLE_CARDS["mne2u"].subjects
    blanked = {**card, "keyword": [{"@value": blank}, *card["keyword"]]}
    blanked["subject"] = [{"prefLabel": [{"@value": blank}]}]
    assert osf._normalize_card(card).subjects == subjects  # positive control
    assert osf._normalize_card(blanked).subjects == subjects
    body = _with(_load("osf_node_p3ahn"), ("data", "attributes", "tags"), [blank, "b", blank, "a"])
    osf._check_node(body)
    assert osf._normalize_node("p3ahn", body).subjects == ["b", "a"]


async def test_an_id_with_a_letter_that_lower_cases_to_ascii_is_malformed() -> None:
    """``str.lower`` maps KELVIN SIGN (U+212A) to ASCII "k", so ``osf:Kbcde`` was
    resolved as the different guid ``kbcde``."""
    seen: list[str] = []
    async with _osf_api({}, seen) as c:
        # Positive control: an ASCII capital is lower-cased and asked for.
        with pytest.raises(NotFoundError, match=r"^\[NotFoundError\] OSF has no .* kbcde$"):
            await osf.resolve(c, "osf:Kbcde")
        assert seen == ["/v2/nodes/kbcde/", "/v2/registrations/kbcde/"]
        seen.clear()
        with pytest.raises(
            NotFoundError,
            match=r"^" + re.escape("[NotFoundError] malformed OSF id 'osf:Kbcde'") + r"$",
        ):
            await osf.resolve(c, "osf:Kbcde")
    assert seen == []
