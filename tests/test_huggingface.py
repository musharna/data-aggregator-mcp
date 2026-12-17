import os

import httpx
import pytest

from data_aggregator_mcp import huggingface
from data_aggregator_mcp.errors import NotFoundError
from data_aggregator_mcp.models import Creator

_DS = {
    "id": "owner/name",
    "author": "owner",
    "createdAt": "2022-06-09T17:34:13.000Z",
    "tags": ["license:mit", "format:parquet", "biology"],
    "gated": False,
}


@pytest.mark.asyncio
async def test_search_normalizes():
    async def handler(request):
        assert request.url.params["search"] == "dna"
        return httpx.Response(200, json=[_DS])

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        total, recs = await huggingface.search(c, "dna", size=10)
    assert total == 1
    r = recs[0]
    assert r.id == "hf:owner/name" and r.source == "huggingface" and r.kind == "dataset"
    assert r.creators == [Creator(name="owner")]
    assert r.year == 2022 and r.license == "mit" and r.access == "open"


@pytest.mark.asyncio
async def test_search_offset_returns_empty():
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json=[_DS]))
    ) as c:
        total, recs = await huggingface.search(c, "dna", size=10, offset=5)
    assert (total, recs) == (0, [])


@pytest.mark.asyncio
async def test_resolve_attaches_files_skips_gitattributes():
    body = {
        **_DS,
        "siblings": [
            {"rfilename": ".gitattributes"},
            {"rfilename": "data/train.parquet"},
        ],
    }

    async def handler(request):
        if request.url.host == "datasets-server.huggingface.co":
            return httpx.Response(404)
        assert request.url.path.endswith("/api/datasets/owner/name")
        return httpx.Response(200, json=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        r = await huggingface.resolve(c, "hf:owner/name")
    names = [f.name for f in r.files]
    assert names == ["data/train.parquet"]
    assert (
        r.files[0].url
        == "https://huggingface.co/datasets/owner/name/resolve/main/data/train.parquet"
    )


@pytest.mark.asyncio
async def test_resolve_404():
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(404))) as c:
        with pytest.raises(NotFoundError):
            await huggingface.resolve(c, "hf:owner/missing")


def test_normalize_no_license_tag():
    assert huggingface._normalize({"id": "a/b", "author": "a", "tags": []}).license is None


def test_normalize_populates_metrics_from_hf_fields():
    d = {"id": "owner/name", "downloads": 1234, "likes": 9, "createdAt": "2024-01-01"}
    r = huggingface._normalize(d)
    assert r.metrics is not None
    assert r.metrics.downloads == 1234
    assert r.metrics.likes == 9
    assert r.metrics.citations is None


def test_normalize_metrics_none_when_hf_counts_absent():
    assert huggingface._normalize({"id": "owner/name"}).metrics is None


def test_normalize_populates_last_updated():
    d = {"id": "owner/name", "lastModified": "2025-06-01T12:00:00.000Z"}
    assert huggingface._normalize(d).last_updated == "2025-06-01T12:00:00.000Z"


@pytest.mark.asyncio
async def test_search_gated_is_restricted():
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json=[{**_DS, "gated": True}]))
    ) as c:
        _t, recs = await huggingface.search(c, "x", size=5)
    assert recs[0].access == "restricted"


_LIVE = os.environ.get("DATA_AGGREGATOR_MCP_LIVE") == "1"
_live_only = pytest.mark.skipif(not _LIVE, reason="set DATA_AGGREGATOR_MCP_LIVE=1 to run")


@pytest.mark.asyncio
async def test_resolve_enriches_with_datasets_server_parquet(monkeypatch):
    from data_aggregator_mcp import hf_datasets_server
    from data_aggregator_mcp.models import FileEntry

    body = {**_DS, "siblings": [{"rfilename": "README.md"}]}

    async def fake_parquet(client, ds_id):
        return [
            FileEntry(
                name="default/train/0000.parquet",
                url="https://h/0.parquet",
                source="hf-datasets-server",
            )
        ]

    monkeypatch.setattr(hf_datasets_server, "parquet_files", fake_parquet)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json=body))
    ) as c:
        r = await huggingface.resolve(c, "hf:owner/name")
    names = [f.name for f in r.files]
    assert names == ["README.md", "default/train/0000.parquet"]
    assert r.files[-1].source == "hf-datasets-server"


@pytest.mark.asyncio
async def test_resolve_survives_datasets_server_404(monkeypatch):
    from data_aggregator_mcp import hf_datasets_server
    from data_aggregator_mcp.errors import NotFoundError as NFE

    body = {**_DS, "siblings": [{"rfilename": "data/train.parquet"}]}

    async def fake_parquet(client, ds_id):
        raise NFE("no converted view")

    monkeypatch.setattr(hf_datasets_server, "parquet_files", fake_parquet)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json=body))
    ) as c:
        r = await huggingface.resolve(c, "hf:owner/name")
    assert [f.name for f in r.files] == ["data/train.parquet"]  # raw siblings only
    assert r.errors == {}  # no converted view is an answer, not a failure


@pytest.mark.asyncio
async def test_resolve_logs_on_datasets_server_error(monkeypatch, caplog):
    import logging as _logging

    from data_aggregator_mcp import hf_datasets_server

    body = {**_DS, "siblings": [{"rfilename": "data/train.parquet"}]}

    async def fake_parquet(client, ds_id):
        raise RuntimeError("datasets-server 503")

    monkeypatch.setattr(hf_datasets_server, "parquet_files", fake_parquet)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json=body))
    ) as c:
        with caplog.at_level(_logging.WARNING):
            r = await huggingface.resolve(c, "hf:owner/name")
    assert [f.name for f in r.files] == ["data/train.parquet"]  # never breaks resolve
    assert any("datasets-server" in m.lower() for m in caplog.messages)
    assert "RuntimeError" in r.errors["files"]  # and the record says so


@pytest.mark.asyncio
async def test_router_does_not_cache_a_failed_datasets_server_lookup(monkeypatch):
    """A datasets-server failure dropped the parquet files with only a log line, so the
    record read like "no converted view" and router.resolve cached it for the TTL."""
    from data_aggregator_mcp import hf_datasets_server, router

    calls: list[str] = []

    async def fake_parquet(client, ds_id):
        calls.append(ds_id)
        if ds_id == "owner/bad":
            raise RuntimeError("datasets-server 503")
        return []

    def handler(request: httpx.Request) -> httpx.Response:
        ds_id = "/".join(request.url.path.split("/")[-2:])
        return httpx.Response(200, json={**_DS, "id": ds_id, "siblings": []})

    monkeypatch.setattr(hf_datasets_server, "parquet_files", fake_parquet)
    router._RESOLVE_CACHE.clear()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        for _ in range(2):
            bad = await router.resolve(c, "hf:owner/bad")
            ok = await router.resolve(c, "hf:owner/ok")
    assert "RuntimeError" in bad.errors["files"]
    assert calls.count("owner/bad") == 2  # not cached: the second resolve re-fetched
    # Positive control: a lookup that answers (no converted view) IS cached.
    assert ok.errors == {} and calls.count("owner/ok") == 1


@_live_only
@pytest.mark.asyncio
async def test_live_search_and_resolve() -> None:
    async with httpx.AsyncClient(timeout=60, follow_redirects=True) as client:
        total, recs = await huggingface.search(client, "dna", size=5)
        assert total >= 1
        r0 = recs[0]
        assert r0.id.startswith("hf:") and r0.source == "huggingface" and r0.kind == "dataset"
        # resolve a known small dataset → files attached with working URLs
        full = await huggingface.resolve(client, "hf:davidcechak/Arabidopsis_thaliana_DNA_v0")
        assert full.files, "resolve should attach siblings as files"
        head = await client.head(full.files[0].url)
        assert head.status_code < 400  # resolve URL serves (2xx/3xx)


@pytest.mark.asyncio
async def test_search_wrong_shape_body_is_an_outage_not_zero_hits(monkeypatch):
    """H3 class: a non-list body (an error envelope) was read as zero datasets."""
    from data_aggregator_mcp import _http
    from data_aggregator_mcp.errors import UpstreamUnavailableError

    async def no_sleep(*a, **k):
        return None

    monkeypatch.setattr(_http.asyncio, "sleep", no_sleep)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"error": "x"}))
    ) as c:
        with pytest.raises(UpstreamUnavailableError):
            await huggingface.search(c, "dna")
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json=[]))
    ) as c:
        assert await huggingface.search(c, "dna") == (0, [])


@pytest.mark.parametrize(
    "name",
    [
        "Approved IP Law.pdf",  # live, omar87/pdf-laws (2026-10-01): an invalid URL raw
        "blur&shadow.jpg",  # live, ashutoshroy02/tie-v1-scanned-images
        "shards/part #3.parquet",  # unescaped, '#' cut the name: "part " was requested
        "a?b.csv",  # unescaped, the rest of the name became a query string
        "50%20done.csv",  # unescaped, the Hub decoded a literal %20 to a space
    ],
)
def test_a_file_url_requests_exactly_the_listed_file(name):
    """Read each URL back rather than rebuild it: no raw space, no query or fragment,
    and a path that decodes to exactly the listed file. Positive control: a plain
    name's URL is unchanged."""
    plain = "data/train.parquet"
    rec = huggingface._normalize(
        {"id": "owner/name", "siblings": [{"rfilename": plain}, {"rfilename": name}]}
    )
    urls = {f.name: f.url for f in rec.files}
    assert urls[plain] == "https://huggingface.co/datasets/owner/name/resolve/main/" + plain
    assert urls[name] and " " not in urls[name]
    url = httpx.URL(urls[name])
    assert (url.host, url.query, url.fragment) == ("huggingface.co", b"", "")
    assert url.path == "/datasets/owner/name/resolve/main/" + name


@pytest.mark.parametrize(
    ("created", "year"),
    [
        ("²⁰²²-06-09T17:34:13.000Z", None),  # str.isdigit() but int() raises ValueError
        ("٢٠٢٢-06-09T17:34:13.000Z", None),  # Arabic-Indic digits are not an ISO date
        ("2022-06-09T17:34:13.000Z", 2022),  # positive control: the Hub's own shape
        ("2022", 2022),
        ("20x2-01-01", None),
        ("", None),
    ],
)
def test_a_creation_date_reads_a_year_only_from_ascii_digits(created, year):
    """A createdAt whose first four characters were Unicode digits passed ``isdigit``
    and then made ``int`` raise, so one record broke the whole search page with a bare
    ValueError. Only an ISO year is read; the record itself is kept."""
    rec = huggingface._normalize({"id": "owner/name", "createdAt": created})
    assert rec.year == year
    assert rec.id == "hf:owner/name"


@pytest.mark.asyncio
async def test_one_unreadable_creation_date_keeps_the_rest_of_the_search_page():
    bad = {**_DS, "id": "owner/odd", "createdAt": "²⁰²²-01-01"}

    async def handler(request):
        return httpx.Response(200, json=[_DS, bad])

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        total, recs = await huggingface.search(c, "dna")
    assert total == 2
    assert [(r.id, r.year) for r in recs] == [("hf:owner/name", 2022), ("hf:owner/odd", None)]


@pytest.mark.parametrize(
    ("tags", "card", "expected"),
    [
        (["license:", "license:mit"], None, "mit"),  # an empty tag hid the next one
        (["license:"], {"license": "apache-2.0"}, "apache-2.0"),  # ...and the card
        ([], {"license": ["", "cc-by-4.0"]}, "cc-by-4.0"),  # an empty first list item
        ([], {"license": [None, "cc-by-4.0"]}, "cc-by-4.0"),
        (["license:mit"], {"license": "apache-2.0"}, "mit"),  # control: tag wins
        ([], {"license": ["cc0-1.0", "mit"]}, "cc0-1.0"),  # control: first listed
        (["license:"], {"license": []}, None),  # control: nothing to read
        (["license:"], None, None),
    ],
)
def test_an_empty_licence_value_does_not_hide_a_real_one(tags, card, expected):
    assert huggingface._license(tags, card) == expected


@pytest.mark.parametrize(
    ("raw", "downloads", "likes"),
    [
        ({"downloads": True, "likes": 3}, None, 3),  # a bool count is not 1 download
        ({"downloads": 5, "likes": False}, 5, None),  # nor 0 likes
        ({"downloads": True, "likes": False}, None, None),
        ({"downloads": 0, "likes": 0}, 0, 0),  # control: a real zero is kept
        ({"downloads": 1234, "likes": 9}, 1234, 9),
    ],
)
def test_a_boolean_count_is_not_read_as_a_number(raw, downloads, likes):
    """``bool`` subclasses ``int``, so ``downloads: true`` passed the type check and
    pydantic stored 1. Only the bad count is dropped; the other is kept."""
    m = huggingface._normalize({"id": "owner/name", **raw}).metrics
    got = (m.downloads, m.likes) if m is not None else (None, None)
    assert got == (downloads, likes)
    if downloads is None and likes is None:
        assert m is None  # absent, not a zero-filled object


# JSON may escape a lone surrogate ("\ud800"); json.loads returns it as a str that no
# UTF-8 URL can carry, so quote() raised UnicodeEncodeError for the whole record.
_SURROGATE_BODY = b'{"id": "owner/name", "siblings": [{"rfilename": "data/train.csv"}, {"rfilename": "bad\\ud800.csv"}]}'


def test_a_file_name_no_url_can_carry_is_left_out_and_said_so():
    body = httpx.Response(200, content=_SURROGATE_BODY).json()
    rec = huggingface._normalize(body)
    assert [f.name for f in rec.files] == ["data/train.csv"]  # control: the good file
    assert "1 file" in rec.truncated["files"] and "\\ud800" in rec.truncated["files"]
    assert rec.errors == {}  # permanent, not a failed step: the record may be cached
    # Positive control: a record with only nameable files notes nothing.
    assert huggingface._normalize({"id": "owner/name", "siblings": []}).truncated == {}


@pytest.mark.asyncio
async def test_one_unnameable_file_breaks_neither_resolve_nor_the_search_page(monkeypatch):
    from data_aggregator_mcp import hf_datasets_server

    async def no_parquet(client, ds_id):
        return []

    monkeypatch.setattr(hf_datasets_server, "parquet_files", no_parquet)
    good = b'{"id": "owner/good", "siblings": [{"rfilename": "a.csv"}]}'
    page = b"[" + good + b", " + _SURROGATE_BODY + b"]"

    async def handler(request):
        return httpx.Response(
            200, content=_SURROGATE_BODY if "owner/name" in request.url.path else page
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        total, recs = await huggingface.search(c, "dna")
        r = await huggingface.resolve(c, "hf:owner/name")
    assert total == 2 and [x.id for x in recs] == ["hf:owner/good", "hf:owner/name"]
    assert [f.name for f in r.files] == ["data/train.csv"]
    assert "files" in r.truncated
    r.model_dump_json()  # the record serializes: the bad name is quoted in ASCII
