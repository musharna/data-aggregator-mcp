"""NeuroVault as a source: the collection table searched, the API resolved.

Fixtures are verbatim live answers (2026-12-10): the table for "stutter" (41 rows), the
one-row counts of "people", "who" and "stutter", a table with no match, collections
657 (authors, paper DOI), 12207 and the private UPUDTUZJ, 12207's images, and the 403
and 404 a private and a missing collection answer.
"""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from data_aggregator_mcp import _http, neurovault, router
from data_aggregator_mcp.errors import NotFoundError, UpstreamUnavailableError
from data_aggregator_mcp.models import Creator, DataResource, FileEntry, Link

_FIX = Path(__file__).parent / "fixtures"
LIVE = os.environ.get("DATA_AGGREGATOR_MCP_LIVE") == "1"
live_only = pytest.mark.skipif(not LIVE, reason="set DATA_AGGREGATOR_MCP_LIVE=1 to run")


def _load(name: str) -> dict:
    return json.loads((_FIX / f"neurovault_{name}.json").read_text())


@pytest.fixture(autouse=True)
def instant_backoff(monkeypatch):
    async def _ns(*_a, **_k):
        return None

    monkeypatch.setattr(_http.asyncio, "sleep", _ns)
    monkeypatch.setattr(_http._ratelimit, "acquire", _ns)


def _q(request: httpx.Request) -> dict[str, str]:
    return {k: v[0] for k, v in parse_qs(urlsplit(str(request.url)).query).items()}


def _site(seen: list[httpx.Request] | None = None, **override: httpx.Response):
    """NeuroVault: the table answers by search text (one-row counts when length=1), the
    API by path; ``override`` replaces an answer by its key ("table" or a path)."""
    counts = {w: _load(f"table_{w}_count") for w in ("people", "who", "stutter")}

    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        path = request.url.path
        if path == "/collections/json":
            if "table" in override:
                return override["table"]
            q = _q(request)
            text, length = q["search[value]"], int(q["length"])
            if length == 1 and text in counts:
                return httpx.Response(200, json=counts[text])
            if text == "stutter":
                rows = _load("table_stutter")
                start = int(q["start"])
                return httpx.Response(
                    200, json={**rows, "data": rows["data"][start : start + length]}
                )
            return httpx.Response(200, json=_load("table_empty"))
        if path in override:
            return override[path]
        fixtures = {
            "/api/collections/657/": "collection_657",
            "/api/collections/12207/": "collection_12207",
            "/api/collections/UPUDTUZJ/": "collection_UPUDTUZJ",
            "/api/collections/12207/images/": "images_12207",
        }
        if path in fixtures:
            return httpx.Response(200, json=_load(fixtures[path]))
        if path.endswith("/images/"):
            return httpx.Response(
                200, json={"count": 0, "next": None, "previous": None, "results": []}
            )
        if path == "/api/collections/9572/":
            return httpx.Response(403, json=_load("private_9572"))
        return httpx.Response(404, json=_load("missing"))

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


# --- search -----------------------------------------------------------------------------


async def test_one_word_pages_the_table_directly() -> None:
    seen: list[httpx.Request] = []
    async with _site(seen) as c:
        total, hits = await neurovault.search(c, "stutter", size=5, offset=5)
    assert total == 41
    assert [h.id for h in hits] == [
        "neurovault:2328",
        "neurovault:2334",
        "neurovault:3647",
        "neurovault:2338",
        "neurovault:2339",
    ]
    (req,) = seen
    assert _q(req) == {"draw": "1", "start": "5", "length": "5", "search[value]": "stutter"}


async def test_several_words_keep_the_rarest_words_rows_holding_every_word() -> None:
    """NeuroVault matches "people who stutter" only as that phrase; each word is counted,
    the rarest one's rows read, and the rows holding all three kept."""
    seen: list[httpx.Request] = []
    async with _site(seen) as c:
        total, hits = await neurovault.search(c, "People who STUTTER")
    assert (total, [h.id for h in hits]) == (
        3,
        ["neurovault:16872", "neurovault:8669", "neurovault:21188"],
    )
    by_id = {h.id: h for h in hits}
    h = by_id["neurovault:8669"]
    assert h.title == (
        "An fMRI study of initiation and inhibition of manual and spoken responses in people "
        "who stutter"
    )
    assert h.description and h.description.startswith("Developmental stuttering is")
    assert (h.source, h.kind, h.access) == ("neurovault", "dataset", "open")
    assert h.links[0].target_id == "https://neurovault.org/collections/8669/"
    asked = sorted((_q(r)["search[value]"], _q(r)["length"], _q(r)["start"]) for r in seen)
    assert asked == [
        ("people", "1", "0"),
        ("stutter", "1", "0"),
        ("stutter", "100", "0"),
        ("who", "1", "0"),
    ]


async def test_a_word_no_collection_holds_empties_the_search_with_one_request_each() -> None:
    seen: list[httpx.Request] = []
    async with _site(seen) as c:
        assert await neurovault.search(c, "zzqqxx stutter") == (0, [])
    assert sorted(_q(r)["search[value]"] for r in seen) == ["stutter", "zzqqxx"]


async def test_the_rarest_words_rows_are_read_in_pages_up_to_the_scan_cap(monkeypatch) -> None:
    monkeypatch.setattr(neurovault, "_SCAN", 30)
    monkeypatch.setattr(neurovault, "MAX_SIZE", 10)
    seen: list[httpx.Request] = []
    async with _site(seen) as c:
        total, _ = await neurovault.search(c, "people who stutter")
    pages = sorted(int(_q(r)["start"]) for r in seen if _q(r)["length"] == "10")
    assert pages == [0, 10, 20]  # 41 rows, read to the cap of 30
    assert total == 0  # none of rows 0-29 holds all three words: a lower bound past the cap


async def test_no_match_is_an_empty_page() -> None:
    async with _site() as c:
        assert await neurovault.search(c, "zzqqxxnotawordqq") == (0, [])


def _broken_tables() -> list[dict]:
    good = _load("table_stutter")
    return [
        {},
        {**good, "result": "error"},
        {**good, "recordsFiltered": "41"},
        {**good, "recordsFiltered": None},
        {**good, "data": None},
        {**good, "data": [["Stutterers", 0, "", "", ""]]},  # no link: no collection id
        {**good, "data": [['<a href="/collections/x/">Stutterers</a>', 0, ""]]},
        {**good, "data": [['<a href="/collections/1/">Stutterers</a>', "0", ""]]},
        {**good, "data": [['<a href="/collections/1/">Stutterers</a>', 0]]},
        {**good, "data": [['<a href="/collections/1/">Stutterers</a>', 0, None]]},
    ]


@pytest.mark.parametrize("body", _broken_tables())
async def test_a_broken_table_is_an_outage_not_no_hits(body) -> None:
    async with _site() as c:
        assert (await neurovault.search(c, "stutter"))[0] == 41  # positive control
    seen: list[httpx.Request] = []
    async with _site(seen, table=httpx.Response(200, json=body)) as c:
        with pytest.raises(
            UpstreamUnavailableError,
            match=r"^\[UpstreamUnavailableError\] NeuroVault search returned an unparseable "
            r"200 body after 3 tries: UpstreamEnvelopeError\(['\"]no NeuroVault collection "
            r"table in ",
        ):
            await neurovault.search(c, "stutter")
    assert len(seen) == 3


# --- resolve ----------------------------------------------------------------------------


async def test_a_collection_resolves_with_its_authors_paper_and_images() -> None:
    async with _site() as c:
        r = await neurovault.resolve(c, "neurovault:657")
        s = await neurovault.resolve(c, "neurovault:12207")
    assert (r.id, r.year) == ("neurovault:657", 2015)
    assert r.creators == [Creator(name="Philippe Pinel"), Creator(name="Stanislas Dehaene")]
    assert [(lk.rel, lk.target_id) for lk in r.links] == [
        ("landing_page", "https://neurovault.org/collections/657/"),
        ("described_in", "10.1016/j.neuroimage.2013.04.118"),
    ]
    assert r.doi is None  # the DOI is the paper's, not the collection's
    assert [(f.name, f.size) for f in s.files] == [
        ("baseline_PWS_speech_vs_rest_tstat.nii.gz", 1383383),
        *[(f.name, f.size) for f in s.files[1:]],
    ]
    assert len(s.files) == 4
    assert all(
        f.url and f.url.startswith("https://neurovault.org/media/images/12207/") for f in s.files
    )
    assert all(f.checksum is None for f in s.files)  # NeuroVault publishes none


async def test_a_private_collection_resolves_by_its_key_and_not_by_its_number() -> None:
    seen: list[httpx.Request] = []
    async with _site(seen) as c:
        r = await neurovault.resolve(c, "neurovault:UPUDTUZJ")
        with pytest.raises(
            NotFoundError,
            match=r"^\[NotFoundError\] NeuroVault collection 9572 is private: it opens only by",
        ):
            await neurovault.resolve(c, "neurovault:9572")
    assert r.id == "neurovault:UPUDTUZJ"
    assert r.title == "Differences in multi-parameter maps in adults who stutter"
    assert r.links[0].target_id == "https://neurovault.org/collections/UPUDTUZJ/"
    # A private collection's images are listed under its key, not its number.
    assert "/api/collections/UPUDTUZJ/images/" in [q.url.path for q in seen]


async def test_resolve_says_why_an_id_has_no_collection() -> None:
    seen: list[httpx.Request] = []
    async with _site(seen) as c:
        assert (await neurovault.resolve(c, "neurovault:12207")).id == "neurovault:12207"
        with pytest.raises(
            NotFoundError, match=r"^\[NotFoundError\] NeuroVault has no collection 99$"
        ):
            await neurovault.resolve(c, "neurovault:99")
        seen.clear()
        for bad in ("neurovault:collection:12207", "neurovault:../x", "neurovault:upudtuzj"):
            with pytest.raises(NotFoundError, match=r"^\[NotFoundError\] malformed NeuroVault id"):
                await neurovault.resolve(c, bad)
    assert seen == []  # a malformed id asks for nothing


async def test_a_resolved_collection_is_the_whole_record_asked_for_as_json() -> None:
    """Every field ``resolve`` writes, compared whole: the description with its CR LF runs
    and trailing space collapsed, the modify date, kind and access (mutmut survivors, #88);
    and the collection asked for with ``Accept: application/json``."""
    seen: list[httpx.Request] = []
    async with _site(seen) as c:
        r = await neurovault.resolve(c, "neurovault:UPUDTUZJ")
    assert r == DataResource(
        id="neurovault:UPUDTUZJ",
        source="neurovault",
        kind="dataset",
        title="Differences in multi-parameter maps in adults who stutter",
        creators=[],
        year=2021,
        description=(
            "Group differences in multi-parameter maps (R1, MTsat, and R2*) in adults who "
            "stutter. Multi-parameter maps were processed with the hMRI toolbox (Tabelow, "
            "Balteau, Ashburner, Callaghan, … Mohammadi, 2019), which involved segmentation, "
            "registration/normalization to MNI space, and smoothing that preserves "
            "quantitative parameter values. Group differences were statistically analyzed "
            "with permutation testing in FSL. Resultant maps are 1-p, corrected with TFCE."
        ),
        access="open",
        last_updated="2021-03-27T07:01:27.784399+01:00",
        links=[Link(rel="landing_page", target_id="https://neurovault.org/collections/UPUDTUZJ/")],
        files=[],
    )
    collection = next(q for q in seen if q.url.path == "/api/collections/UPUDTUZJ/")
    assert collection.headers["Accept"] == "application/json"


async def test_a_padded_id_resolves_and_a_malformed_one_names_both_forms() -> None:
    """``neurovault: 657 `` is collection 657 (the key is stripped before it is checked);
    a malformed id is refused with the whole message naming both accepted forms."""
    seen: list[httpx.Request] = []
    async with _site(seen) as c:
        padded = await neurovault.resolve(c, "neurovault: 657 \n")
        plain = await neurovault.resolve(c, "neurovault:657")
        assert padded == plain
        assert padded.id == "neurovault:657"
        assert [q.url.path for q in seen] == [
            "/api/collections/657/",
            "/api/collections/657/images/",
        ] * 2
        seen.clear()
        with pytest.raises(NotFoundError) as exc:
            await neurovault.resolve(c, "neurovault:upudtuzj")
    assert str(exc.value) == (
        "[NotFoundError] malformed NeuroVault id 'neurovault:upudtuzj': expected "
        "neurovault:<collection number> or neurovault:<8-letter private key>"
    )
    assert seen == []


async def test_a_private_collection_asked_for_by_number_says_how_it_opens() -> None:
    async with _site() as c:
        assert (await neurovault.resolve(c, "neurovault:UPUDTUZJ")).id == (
            "neurovault:UPUDTUZJ"  # positive control: its key opens it
        )
        with pytest.raises(NotFoundError) as exc:
            await neurovault.resolve(c, "neurovault:9572")
    assert str(exc.value) == (
        "[NotFoundError] NeuroVault collection 9572 is private: it opens only by the "
        "8-letter key of its private link (neurovault.org/collections/<key>/)"
    )


async def test_a_public_collection_reached_by_its_key_is_named_by_its_number() -> None:
    """A collection answered as public under a private key (one made public after its
    private link was shared) is named, linked and listed by its number, not the key."""
    public = {**_load("collection_UPUDTUZJ"), "private": False}
    seen: list[httpx.Request] = []
    async with _site(seen, **{"/api/collections/UPUDTUZJ/": httpx.Response(200, json=public)}) as c:
        r = await neurovault.resolve(c, "neurovault:UPUDTUZJ")
    assert r.id == "neurovault:9572"
    assert [(lk.rel, lk.target_id) for lk in r.links] == [
        ("landing_page", "https://neurovault.org/collections/9572/")
    ]
    assert [q.url.path for q in seen] == [
        "/api/collections/UPUDTUZJ/",
        "/api/collections/9572/images/",
    ]
    seen.clear()
    async with _site(seen) as c:  # control: answered as private, the key names it
        assert (await neurovault.resolve(c, "neurovault:UPUDTUZJ")).id == "neurovault:UPUDTUZJ"
    assert seen[-1].url.path == "/api/collections/UPUDTUZJ/images/"


@pytest.mark.parametrize(
    ("key", "value"),
    [("id", "657"), ("name", None), ("private", "false"), ("authors", ["Pinel"]), ("DOI", 7)],
)
async def test_a_broken_collection_is_an_outage_not_a_record(key, value) -> None:
    body = {**_load("collection_657"), key: value}
    async with _site() as c:
        assert (await neurovault.resolve(c, "neurovault:657")).year == 2015  # control
    async with _site(**{"/api/collections/657/": httpx.Response(200, json=body)}) as c:
        with pytest.raises(
            UpstreamUnavailableError,
            match=r"^\[UpstreamUnavailableError\] NeuroVault resolve returned an unparseable",
        ):
            await neurovault.resolve(c, "neurovault:657")


@pytest.mark.parametrize(
    "change",
    [
        {"next": "https://example.org/api/collections/12207/images/?offset=100"},
        {"results": None},
        {"results": [{"file": "https://example.org/a.nii.gz", "file_size": 1}]},
        {"results": [{"file": "http://neurovault.org/media/a.nii.gz", "file_size": "1"}]},
    ],
)
async def test_an_image_list_off_neurovault_or_malformed_is_refused(change) -> None:
    body = {**_load("images_12207"), **change}
    path = "/api/collections/12207/images/"
    async with _site(**{path: httpx.Response(200, json=body)}) as c:
        with pytest.raises(
            UpstreamUnavailableError,
            match=r"^\[UpstreamUnavailableError\] NeuroVault images returned an unparseable",
        ):
            await neurovault.resolve(c, "neurovault:12207")


async def test_image_pages_follow_next_and_a_loop_fails_loud() -> None:
    first = {
        **_load("images_12207"),
        "next": "http://neurovault.org/api/collections/12207/images/?limit=100&offset=100",
    }
    second = {"count": 5, "next": None, "previous": None, "results": first["results"][:1]}
    listed: list[str] = []

    def pages(loop: bool):
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/collections/12207/":
                return httpx.Response(200, json=_load("collection_12207"))
            listed.append(str(request.url))
            # A guard that never trips would loop here forever: fail instead (mutmut
            # timeouts, #88).
            assert len(listed) <= 3, "the looping image listing was not refused"
            if "offset=100" in str(request.url):
                return httpx.Response(200, json=first if loop else second)
            return httpx.Response(200, json=first)

        return httpx.AsyncClient(transport=httpx.MockTransport(handler))

    async with pages(loop=False) as c:
        assert len((await neurovault.resolve(c, "neurovault:12207")).files) == 5
    listed.clear()
    async with pages(loop=True) as c:
        with pytest.raises(UpstreamUnavailableError) as exc:
            await neurovault.resolve(c, "neurovault:12207")
    # The first page and the page it names; the second page names itself, and is refused
    # before it is asked for again.
    assert listed == [
        "https://neurovault.org/api/collections/12207/images/?limit=100",
        "https://neurovault.org/api/collections/12207/images/?limit=100&offset=100",
    ]
    assert str(exc.value) == (
        "[UpstreamUnavailableError] NeuroVault images of collection 12207: listing revisited "
        "https://neurovault.org/api/collections/12207/images/?limit=100&offset=100 or ran past "
        "200 pages; refusing to return a partial manifest"
    )


_IMAGES = "/api/collections/12207/images/"


def _paged_images(pages: int, requests: list[str]) -> httpx.AsyncClient:
    """Collection 12207 whose image listing is ``pages`` pages of one image each, every
    page naming the next by its offset (as NeuroVault does, over http://). A listing
    asked for more than ``pages + 1`` pages fails the test instead of looping forever."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/collections/12207/":
            return httpx.Response(200, json=_load("collection_12207"))
        assert request.url.path == _IMAGES
        requests.append(str(request.url))
        assert len(requests) <= pages + 1, "the image listing did not stop"
        page = int(_q(request).get("offset", "0"))
        nxt = page + 1
        return httpx.Response(
            200,
            json={
                "count": pages,
                "next": (
                    f"http://neurovault.org{_IMAGES}?limit=100&offset={nxt}"
                    if nxt < pages
                    else None
                ),
                "previous": None,
                "results": [{"file": f"http://neurovault.org/media/images/12207/p{page}.nii.gz"}],
            },
        )

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def test_a_listing_of_200_pages_is_read_and_one_more_page_is_refused() -> None:
    """The page guard sits at ``_MAX_IMAGE_PAGES`` (200): a listing of exactly 200 pages
    is read whole, one of 201 is refused before the 201st page is asked for (mutmut
    survivor ``>=`` → ``>``, #88)."""
    requests: list[str] = []
    async with _paged_images(200, requests) as c:
        r = await neurovault.resolve(c, "neurovault:12207")
    assert len(requests) == 200
    assert [f.name for f in r.files] == [f"p{i}.nii.gz" for i in range(200)]
    requests.clear()
    async with _paged_images(201, requests) as c:
        with pytest.raises(UpstreamUnavailableError) as exc:
            await neurovault.resolve(c, "neurovault:12207")
    assert len(requests) == 200
    assert str(exc.value) == (
        "[UpstreamUnavailableError] NeuroVault images of collection 12207: listing revisited "
        "https://neurovault.org/api/collections/12207/images/?limit=100&offset=200 or ran past "
        "200 pages; refusing to return a partial manifest"
    )


async def test_a_collections_images_are_whole_file_entries_asked_for_as_json() -> None:
    """Each image is a whole ``FileEntry``: its name (the URL's last segment), size, URL
    moved to https and the ``neurovault`` provenance label; the listing is asked for with
    ``Accept: application/json`` (mutmut survivors, #88)."""
    seen: list[httpx.Request] = []
    async with _site(seen) as c:
        r = await neurovault.resolve(c, "neurovault:12207")
    media = "https://neurovault.org/media/images/12207/"
    assert r.files == [
        FileEntry(
            name=name,
            size=size,
            url=media + name,
            source="neurovault",
        )
        for name, size in [
            ("baseline_PWS_speech_vs_rest_tstat.nii.gz", 1383383),
            ("baseline_PWS_vs_PWNS_tstat.nii.gz", 861491),
            ("baseline_PWNS_speech_vs_rest_tstat.nii.gz", 1354146),
            ("change_in_PWS-A_vs_change_in_PWS-S_tstat.nii.gz", 840637),
        ]
    ]
    listing = [q for q in seen if q.url.path == _IMAGES]
    assert [str(q.url) for q in listing] == [
        "https://neurovault.org/api/collections/12207/images/?limit=100"
    ]
    assert listing[0].headers["Accept"] == "application/json"


_TEXT_OR_NULL = ("description", "authors", "DOI", "add_date", "modify_date", "owner_name")


@pytest.mark.parametrize("key", _TEXT_OR_NULL)
async def test_each_text_field_of_a_collection_is_text_or_null_or_an_outage(key) -> None:
    """``_check_collection`` holds each optional text field to ``str | None``: text and
    null resolve, a number is refused as an outage with the whole body named (mutmut
    survivors: a renamed key checked nothing, #88)."""
    base = {"id": 657, "name": "Pinel", "private": False}
    path = "/api/collections/657/"
    for ok in ("2015-06-22", None):  # positive controls
        body = {**base, key: ok}
        neurovault._check_collection(body)
        async with _site(**{path: httpx.Response(200, json=body)}) as c:
            assert (await neurovault.resolve(c, "neurovault:657")).id == "neurovault:657"
    body = {**base, key: 7}
    with pytest.raises(_http.UpstreamEnvelopeError) as raw:
        neurovault._check_collection(body)
    assert str(raw.value) == (
        f"no NeuroVault collection in {{'id': 657, 'name': 'Pinel', 'private': False, '{key}': 7}}"
    )
    async with _site(**{path: httpx.Response(200, json=body)}) as c:
        with pytest.raises(UpstreamUnavailableError) as exc:
            await neurovault.resolve(c, "neurovault:657")
    assert str(exc.value) == (
        "[UpstreamUnavailableError] NeuroVault resolve returned an unparseable 200 body after "
        "3 tries: UpstreamEnvelopeError(\"no NeuroVault collection in {'id': 657, "
        f"'name': 'Pinel', 'private': False, '{key}': 7}}\")"
    )


def test_a_refused_collection_names_at_most_200_characters_of_its_body() -> None:
    neurovault._check_collection(_load("collection_657"))  # positive control
    with pytest.raises(_http.UpstreamEnvelopeError) as exc:
        neurovault._check_collection({"name": "x" * 300})
    assert str(exc.value) == "no NeuroVault collection in {'name': '" + "x" * 190


_WRONG = ["x", 7, True, 1.5, [1], {"k": 1}, None]


def test_no_wrong_typed_collection_field_escapes_as_a_bare_error() -> None:
    for name in ("collection_657", "collection_12207", "collection_UPUDTUZJ"):
        neurovault._check_collection(_load(name))  # positive control
    escaped, refused = [], 0
    for name in ("collection_657", "collection_12207", "collection_UPUDTUZJ"):
        base = _load(name)
        for key in base:
            for value in _WRONG:
                doc = copy.deepcopy(base)
                doc[key] = value
                try:
                    neurovault._check_collection(doc)
                except _http.UpstreamEnvelopeError:
                    refused += 1
                    continue
                try:
                    neurovault._creators(doc.get("authors"))
                    neurovault.year_from(doc.get("add_date"))
                    neurovault.strip_html(doc.get("description"))
                except Exception as exc:  # noqa: BLE001 - the point is that nothing escapes
                    escaped.append((name, key, value, type(exc).__name__))
    assert escaped == []
    assert refused > 0


async def test_the_router_routes_a_neurovault_id_to_the_source() -> None:
    router._RESOLVE_CACHE.clear()
    async with _site() as c:
        r = await router.resolve(c, "neurovault:12207")
    assert (r.id, r.source) == ("neurovault:12207", "neurovault")


# --- live -------------------------------------------------------------------------------


@live_only
@pytest.mark.parametrize(
    ("query", "cid"),
    [
        # Round-5 key deposits on NeuroVault, never found in 180 benchmark runs.
        ("people who stutter", "8669"),  # V3 S9
        ("stutter fluency", "12207"),  # V3 S10
        ("people who stutter", "21188"),  # V3 S11
    ],
)
async def test_live_search_finds_collections_no_other_index_holds(query, cid) -> None:
    async with httpx.AsyncClient(timeout=60, follow_redirects=True) as c:
        total, hits = await neurovault.search(c, query, size=20)
    assert f"neurovault:{cid}" in [h.id for h in hits], (total, [h.id for h in hits])


@live_only
async def test_live_collections_resolve_with_images_fetch_accepts() -> None:
    """V3 S14 is private: its paper's link carries the key, which resolves."""
    from data_aggregator_mcp import fetch_gate

    async with httpx.AsyncClient(timeout=90, follow_redirects=True) as c:
        r = await router.resolve(c, "neurovault:12207")
        private = await router.resolve(c, "neurovault:UPUDTUZJ")
        with pytest.raises(NotFoundError, match="is private"):
            await router.resolve(c, "neurovault:9572")
    assert len(r.files) == 4 and fetch_gate.refusal(r) is None
    assert private.title.startswith("Differences in multi-parameter maps") and private.files


async def test_several_words_page_through_the_kept_rows() -> None:
    async with _site() as c:
        assert await neurovault.search(c, "people who stutter", size=1, offset=1) == (
            3,
            [await _one(c, "neurovault:8669")],
        )
        total, last = await neurovault.search(c, "people who stutter", size=5, offset=2)
    assert (total, [h.id for h in last]) == (3, ["neurovault:21188"])


async def _one(c: httpx.AsyncClient, rid: str):
    """The compact hit ``rid`` from the whole multi-word page (control for the window)."""
    _, hits = await neurovault.search(c, "people who stutter", size=10)
    return next(h for h in hits if h.id == rid)


async def test_a_repeated_word_is_searched_once_not_as_a_phrase() -> None:
    """ "stutter stutter" is one word: it was sent as the phrase "stutter stutter",
    which no collection holds, so the source read as empty."""
    seen: list[httpx.Request] = []
    async with _site(seen) as c:
        assert (await neurovault.search(c, "stutter"))[0] == 41  # positive control
        seen.clear()
        total, hits = await neurovault.search(c, "Stutter  STUTTER ", size=3)
    assert (total, len(hits)) == (41, 3)
    assert [_q(r)["search[value]"] for r in seen] == ["stutter"]


async def test_only_neurovaults_permission_answer_reads_as_a_private_collection() -> None:
    """A 403 is "private" only with NeuroVault's own permission detail; any other 403
    (a block or a rate limit in front of the site) is an outage, not a private record."""
    async with _site() as c:  # positive control: the live 403 for 9572 says private
        with pytest.raises(NotFoundError, match=r"is private"):
            await neurovault.resolve(c, "neurovault:9572")
    for blocked in (
        httpx.Response(403, text="<html>Forbidden</html>"),
        httpx.Response(403),
        httpx.Response(403, json={"detail": "Request was throttled."}),
    ):
        async with _site(**{"/api/collections/9572/": blocked}) as c:
            with pytest.raises(
                UpstreamUnavailableError,
                match=r"^\[UpstreamUnavailableError\] NeuroVault resolve refused this client "
                r"\(HTTP 403\)",
            ):
                await neurovault.resolve(c, "neurovault:9572")


# --- whole-module mutation sweep (#88) ---------------------------------------------------


def test_dig_reads_a_path_through_objects_and_none_past_anything_else() -> None:
    """``_dig`` follows keys through dicts only: a list, a string or a missing key on the
    way reads None, never an error (mutmut survivor ``isinstance(...) or True``, #88)."""
    assert neurovault._dig({"a": {"b": "x"}}, "a", "b") == "x"  # positive control
    assert neurovault._dig({"file": "f"}, "file") == "f"
    assert neurovault._dig({"a": "s"}, "a", "b") is None
    assert neurovault._dig(["file"], "file") is None
    assert neurovault._dig("file", "file") is None
    assert neurovault._dig({}, "file") is None


async def test_an_image_entry_that_is_not_an_object_is_an_outage() -> None:
    """An image listing whose entry is a string is refused as an outage naming the body,
    not let out as a bare ``AttributeError`` from reading ``.get`` on it."""
    async with _site() as c:  # positive control: the served listing resolves
        assert len((await neurovault.resolve(c, "neurovault:12207")).files) == 4
    body = {"count": 1, "next": None, "previous": None, "results": ["x"]}
    async with _site(**{_IMAGES: httpx.Response(200, json=body)}) as c:
        with pytest.raises(UpstreamUnavailableError) as exc:
            await neurovault.resolve(c, "neurovault:12207")
    assert str(exc.value) == (
        "[UpstreamUnavailableError] NeuroVault images returned an unparseable 200 body after "
        "3 tries: UpstreamEnvelopeError(\"no NeuroVault image list in {'count': 1, "
        "'next': None, 'previous': None, 'results': ['x']}\")"
    )


def test_a_refused_image_list_is_named_whole_in_the_error() -> None:
    """``_check_images`` names the refused body in its error, as the collection check does;
    the parametrized refusal test matches only the error's leading words (mutmut survivor:
    the message replaced by None, #88)."""
    neurovault._check_images(_load("images_12207"))  # positive control
    off = {"next": None, "results": [{"file": "https://example.org/a.nii.gz"}]}
    with pytest.raises(_http.UpstreamEnvelopeError) as exc:
        neurovault._check_images(off)
    assert str(exc.value) == (
        "no NeuroVault image list in {'next': None, 'results': [{'file': "
        "'https://example.org/a.nii.gz'}]}"
    )


_BOX_ROW = [
    '<a href="/collections/1/">Stutter box</a>',
    1,
    '<a href="/collections/1/">x-ray of adults</a>',
    "",
    "",
]


async def test_a_word_is_held_within_a_cell_never_across_the_name_and_description() -> None:
    """The name and description are joined by one space before the words are looked for,
    so a word made of the name's end and the description's start is not held ("boxx" from
    "box" + "x-ray"); mutmut survivor: joined by ``"XX XX"``, #88."""
    assert neurovault._holds_every(_BOX_ROW, ["stutter", "box", "x-ray"])  # control
    assert neurovault._holds_every(_BOX_ROW, ["box x-ray"])  # the one space between
    assert not neurovault._holds_every(_BOX_ROW, ["boxx"])
    assert not neurovault._holds_every(_BOX_ROW, ["boxx-ray"])
    assert not neurovault._holds_every(_BOX_ROW, ["stutter", "lung"])
    table = {"draw": 1, "recordsTotal": 1, "recordsFiltered": 1, "result": "ok"}
    table["data"] = [_BOX_ROW]
    async with _site(table=httpx.Response(200, json=table)) as c:
        total, hits = await neurovault.search(c, "stutter x-ray")
        assert (total, [h.id for h in hits]) == (1, ["neurovault:1"])  # positive control
        assert await neurovault.search(c, "stutter boxx") == (0, [])


def test_https_moves_only_the_leading_host_to_https() -> None:
    """``_https`` rewrites the URL's own scheme and host, once: the same host written again
    inside the URL (a query value) is left as written (mutmut survivors: ``count`` dropped
    or 2, #88)."""
    host = "http://neurovault.org/"
    assert neurovault._https(f"{host}media/images/1/a.nii.gz") == (  # positive control
        "https://neurovault.org/media/images/1/a.nii.gz"
    )
    assert neurovault._https("https://neurovault.org/a") == "https://neurovault.org/a"
    assert neurovault._https(f"{host}a?from={host}b&to={host}c") == (
        f"https://neurovault.org/a?from={host}b&to={host}c"
    )


async def test_an_image_page_link_naming_the_host_again_is_followed_as_written() -> None:
    """The ``next`` link is moved to https at its start only: a query value naming the host
    keeps its own scheme in the URL asked for."""
    inner = "http://neurovault.org/x"
    first = {
        "count": 2,
        "next": f"http://neurovault.org{_IMAGES}?limit=100&offset=1&from={inner}",
        "previous": None,
        "results": [{"file": "http://neurovault.org/media/images/12207/a.nii.gz"}],
    }
    last = {"count": 2, "next": None, "previous": None, "results": []}
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/collections/12207/":
            return httpx.Response(200, json=_load("collection_12207"))
        asked.append(str(request.url))
        assert len(asked) <= 2, "the image listing did not stop"
        return httpx.Response(200, json=last if "offset=1" in str(request.url) else first)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        r = await neurovault.resolve(c, "neurovault:12207")
    assert asked == [
        f"https://neurovault.org{_IMAGES}?limit=100",
        f"https://neurovault.org{_IMAGES}?limit=100&offset=1&from={inner}",
    ]
    assert r.files == [
        FileEntry(
            name="a.nii.gz",
            url="https://neurovault.org/media/images/12207/a.nii.gz",
            source="neurovault",
        )
    ]


async def test_a_row_of_the_three_cells_read_is_a_row_and_two_are_not() -> None:
    """A row needs the three cells the search reads (name, count, description); the table's
    two trailing empty cells are not required. Three cells are a row and two are not
    (mutmut survivors: ``> 3`` and ``>= 4``, #88)."""
    name, desc = '<a href="/collections/7/">Stutter</a>', '<a href="/collections/7/">Words</a>'
    assert neurovault._is_row([name, 2, desc])
    assert neurovault._is_row([name, 2, desc, "", ""])
    assert neurovault._is_row([name, 0, ""])
    assert not neurovault._is_row([name, 2])
    assert not neurovault._is_row((name, 2, desc))  # a list, not any sequence
    table = {"draw": 1, "recordsTotal": 1, "recordsFiltered": 1, "result": "ok"}
    async with _site(table=httpx.Response(200, json={**table, "data": [[name, 2, desc]]})) as c:
        total, hits = await neurovault.search(c, "stutter")
    assert (total, [(h.id, h.title, h.description) for h in hits]) == (
        1,
        [("neurovault:7", "Stutter", "Words")],
    )


def test_row_text_reads_a_collection_link_and_nothing_from_any_other_cell() -> None:
    """A link cell gives its collection id and unescaped, trimmed text; a cell that is not
    a collection link gives an empty id and text, not a made-up one (mutmut survivors:
    ``("XXXX", "")`` and ``("", "XXXX")``, #88)."""
    assert neurovault._row_text('<a href="/collections/12207/"> Fluency &amp; Stutter </a>') == (
        "12207",
        "Fluency & Stutter",
    )
    assert neurovault._row_text("Stutterers") == ("", "")
    assert neurovault._row_text("") == ("", "")
    assert neurovault._row_text('<a href="/collections/x/">Stutter</a>') == ("", "")


def _hit(cid: str, title: str, description: str | None = None) -> DataResource:
    return DataResource(
        id=f"neurovault:{cid}",
        source="neurovault",
        kind="dataset",
        title=title,
        description=description,
        access="open",
        links=[Link(rel="landing_page", target_id=f"https://neurovault.org/collections/{cid}/")],
    )


async def test_a_table_row_is_the_whole_record_and_an_empty_description_is_none() -> None:
    """``_normalize_row`` compared whole: the name unescaped, the description's markup and
    runs of whitespace collapsed, a ``landing_page`` link, and no description where the
    cell is empty, as in 37 of the 41 rows for "stutter" (mutmut survivors: an empty
    description read as "XXXX", the link's rel renamed, #88)."""
    name = '<a href="/collections/7/">Stutter &amp; fluency</a>'
    desc = '<a href="/collections/7/">Adults who\r\n\r\nstutter &lt;b&gt;read&lt;/b&gt; aloud. </a>'
    assert neurovault._normalize_row([name, 2, desc, "", ""]) == _hit(
        "7", "Stutter & fluency", "Adults who stutter read aloud."
    )
    assert neurovault._normalize_row([name, 2, "", "", ""]) == _hit("7", "Stutter & fluency")
    assert neurovault._normalize_row(['<a href="/collections/7/"> </a>', 0, ""]) == _hit("7", "7")
    async with _site() as c:
        total, hits = await neurovault.search(c, "stutter", size=2, offset=17)
    assert (total, hits) == (
        41,
        [_hit("2369", "control to stutter"), _hit("4642", "Brown's stutterers")],
    )


async def test_every_table_request_asks_for_json() -> None:
    """The collection table is asked for with ``Accept: application/json``, on the one-word
    page and on every count and scan of a several-word search, as the API's requests are
    (mutmut survivors: the header dropped, #88)."""
    seen: list[httpx.Request] = []
    async with _site(seen) as c:
        assert (await neurovault.search(c, "stutter", size=2))[0] == 41
        assert (await neurovault.search(c, "people who stutter"))[0] == 3
    assert len(seen) == 5
    assert [q.headers.get("Accept") for q in seen] == ["application/json"] * 5


@pytest.mark.parametrize("query", ["", "  \t "])
async def test_an_empty_query_pages_the_whole_table_with_one_request(query) -> None:
    """A query of no words is the one-word branch with no word: one request whose search
    text is empty (every collection), at the offset and size asked for (mutmut survivors:
    ``words[0]`` read with no word, and "XXXX" sent for none, #88)."""
    table = {"draw": 1, "recordsTotal": 21157, "recordsFiltered": 21157, "result": "ok"}
    seen: list[httpx.Request] = []
    async with _site(seen) as c:  # positive control: a one-word query sends its word
        assert (await neurovault.search(c, "Stutter", size=2, offset=3))[0] == 41
    async with _site(seen, table=httpx.Response(200, json={**table, "data": [_BOX_ROW]})) as c:
        assert await neurovault.search(c, query, size=2, offset=3) == (
            21157,
            [_hit("1", "Stutter box", "x-ray of adults")],
        )
    assert [dict(q.url.params) for q in seen] == [
        {"draw": "1", "start": "3", "length": "2", "search[value]": text}
        for text in ("stutter", "")
    ]


# --- correctness review 2026-12-15 --------------------------------------------------------


@pytest.mark.parametrize(
    ("authors", "names"),
    [
        # positive controls: the forms the module already read right
        ("Philippe Pinel and Stanislas Dehaene", ["Philippe Pinel", "Stanislas Dehaene"]),
        ("Ann Lee, Bob Ray and Cy Day", ["Ann Lee", "Bob Ray", "Cy Day"]),
        ("Ann Lee", ["Ann Lee"]),
        ("", []),
        (None, []),
        # the serial ("Oxford") comma: "and Cy Day" was kept as a name
        ("Ann Lee, Bob Ray, and Cy Day", ["Ann Lee", "Bob Ray", "Cy Day"]),
        ("Ann Lee,\nand Bob Ray", ["Ann Lee", "Bob Ray"]),
        # padding around a name was kept in it
        (" Ann Lee ,Bob Ray ", ["Ann Lee", "Bob Ray"]),
        ("Ann Lee ,  Bob Ray,\tCy Day\n", ["Ann Lee", "Bob Ray", "Cy Day"]),
    ],
)
def test_an_author_list_splits_into_trimmed_names_with_no_and(authors, names) -> None:
    assert neurovault._creators(authors) == [Creator(name=n) for n in names]


async def test_an_author_list_with_a_serial_comma_resolves_to_its_names() -> None:
    """The same split through ``resolve``: the collection's creators, not "and ..."."""
    body = {**_load("collection_657"), "authors": "Philippe Pinel, Ann Lee, and Stanislas Dehaene"}
    async with _site() as c:  # positive control: the served "A and B" list
        assert [a.name for a in (await neurovault.resolve(c, "neurovault:657")).creators] == [
            "Philippe Pinel",
            "Stanislas Dehaene",
        ]
    async with _site(**{"/api/collections/657/": httpx.Response(200, json=body)}) as c:
        r = await neurovault.resolve(c, "neurovault:657")
    assert [a.name for a in r.creators] == ["Philippe Pinel", "Ann Lee", "Stanislas Dehaene"]


async def test_a_number_too_long_to_be_a_collection_is_malformed_not_an_http_error() -> None:
    """A collection number is a database integer: one of 70,000 digits named no collection
    and was put into the URL whole, so httpx refused to build the request and its bare
    ``InvalidURL`` escaped ``resolve`` (and the router) instead of a ``NotFoundError``."""
    seen: list[httpx.Request] = []
    async with _site(seen) as c:
        assert (await neurovault.resolve(c, "neurovault:657")).id == "neurovault:657"  # control
        with pytest.raises(NotFoundError, match=r"^\[NotFoundError\] NeuroVault has no collection"):
            await neurovault.resolve(c, "neurovault:" + "9" * 20)  # the longest still asked
        seen.clear()
        for digits in (70_000, 21):
            with pytest.raises(NotFoundError, match=r"^\[NotFoundError\] malformed NeuroVault id"):
                await neurovault.resolve(c, "neurovault:" + "9" * digits)
        router._RESOLVE_CACHE.clear()
        with pytest.raises(NotFoundError, match=r"malformed NeuroVault id"):
            await router.resolve(c, "neurovault:" + "9" * 70_000)
    assert seen == []  # a malformed id asks for nothing
