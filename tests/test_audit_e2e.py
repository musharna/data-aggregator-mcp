"""End-to-end flows through the MCP wire: a real ``ClientSession`` talks to ``server.server``
over in-memory streams, so every call crosses the tool-layer contract (input schema, the
dispatch, the output schema, the error-result wrapping) and the modules behind it (router,
adapter, fetch, fetch_gate, operate, relate, resources, run_crate, fair, license_compat).

No request leaves the process. Upstream HTTP is answered by pytest-httpx, either with fixed
bodies or with a small fake Zenodo that serves ``/api/records`` by ``size`` and ``page``, so
paging is driven by the offsets the router actually sends. DuckDB is the one other
boundary: the ``operate`` test that reaches it pins DuckDB's extension repository to a
refused local port, which is what an offline host looks like.

Each test holds a positive control beside its refusal. Tests marked ``xfail(strict=True)``
reproduce a defect in the current code; each one passes once that defect is fixed.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import re
from collections.abc import Sequence
from pathlib import Path

import anyio
import httpx
import pytest
from mcp import ClientSession, MCPError
from mcp.shared.memory import create_client_server_memory_streams

from data_aggregator_mcp import operate, server

_RECORDS = re.compile(r"https://zenodo\.org/api/records\?.*")
_REST = ' AND NOT title:("rice" OR "rices")'


@contextlib.asynccontextmanager
async def _session():
    """A real MCP client session wired to the server under test."""
    srv = server.server
    async with (
        create_client_server_memory_streams() as (client_streams, server_streams),
        anyio.create_task_group() as tg,
    ):
        tg.start_soon(lambda: srv.run(*server_streams, srv.create_initialization_options()))
        async with ClientSession(*client_streams) as session:
            await session.initialize()
            yield session
        tg.cancel_scope.cancel()


def _record(i: int, files: Sequence[tuple[str, bytes]] = (), **meta) -> dict:
    """A Zenodo record as ``/api/records/{id}`` returns it, with md5 checksums."""
    return {
        "id": i,
        "doi": f"10.5281/zenodo.{i}",
        "metadata": {
            "title": f"rice record {i}",
            "publication_date": "2020-01-01",
            "resource_type": {"type": "dataset"},
            **meta,
        },
        "files": [
            {
                "key": name,
                "size": len(body),
                "checksum": "md5:" + hashlib.md5(body).hexdigest(),
                "links": {"self": _file_url(i, name)},
            }
            for name, body in files
        ],
    }


def _file_url(i: int, name: str) -> str:
    return f"https://zenodo.org/api/records/{i}/files/{name}/content"


def _fake_zenodo_search(records: list[dict], sent: list[tuple[str, int, int]]):
    """Zenodo's search, paged by ``size``/``page``. A plain-words query is split into
    title-match streams and the rest; every record here sits in the rest stream."""

    def answer(request: httpx.Request) -> httpx.Response:
        q = request.url.params["q"]
        size = int(request.url.params["size"])
        page = int(request.url.params.get("page", "1"))
        sent.append((q, size, page))
        held = records if q.endswith(_REST) else []
        window = held[(page - 1) * size : page * size]
        return httpx.Response(200, json={"hits": {"total": len(held), "hits": window}})

    return answer


@pytest.fixture
def no_retry_wait(monkeypatch):
    """Skip the backoff between retries of a failing upstream (the retries still happen;
    the rate limiter's own pacing is left alone)."""

    async def _no_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr("data_aggregator_mcp._http.asyncio.sleep", _no_sleep)


CSV = b"a,b\n1,x\n2,y\n3,z\n"
CC_BY = {"license": {"id": "cc-by-4.0"}, "creators": [{"name": "Lee, A."}]}


# --- search -------------------------------------------------------------------------


async def test_search_cursor_walks_every_record_exactly_once(httpx_mock) -> None:
    sent: list[tuple[str, int, int]] = []
    records = [_record(i) for i in range(1, 26)]
    httpx_mock.add_callback(_fake_zenodo_search(records, sent), url=_RECORDS, is_reusable=True)

    pages: list[tuple[int, int, bool]] = []
    ids: list[str] = []
    async with _session() as s:
        r = await s.call_tool("search", {"query": "rice", "sources": ["zenodo"], "size": 10})
        while True:
            assert r.is_error is False, r.content[0].text
            page = r.structured_content
            pages.append((page["count"], page["total"], page["next_cursor"] is not None))
            ids += [h["id"] for h in page["results"]]
            if page["next_cursor"] is None:
                break
            r = await s.call_tool("search", {"cursor": page["next_cursor"]})
        tampered = await s.call_tool("search", {"cursor": "bm90IGEgY3Vyc29y"})  # "not a cursor"

    assert pages == [(10, 25, True), (10, 25, True), (5, 25, False)]
    assert ids == [f"zenodo:{i}" for i in range(1, 26)]
    # The rest stream was asked for pages 1, 2 and 3 at size 10, nothing twice.
    assert [(size, page) for q, size, page in sent if q.endswith(_REST)] == [
        (10, 1),
        (10, 2),
        (10, 3),
    ]
    assert tampered.is_error is True
    assert tampered.content[0].text.startswith(
        "[ValidationError] invalid or corrupt cursor: Expecting value"
    )


async def test_search_reports_a_failed_source_beside_the_answering_one(
    httpx_mock, no_retry_wait
) -> None:
    sent: list[tuple[str, int, int]] = []
    records = [_record(i) for i in range(1, 4)]
    httpx_mock.add_callback(_fake_zenodo_search(records, sent), url=_RECORDS, is_reusable=True)
    httpx_mock.add_response(
        url=re.compile(r"https://api\.datacite\.org/dois\?.*"), status_code=503, is_reusable=True
    )
    async with _session() as s:
        r = await s.call_tool("search", {"query": "rice", "sources": ["zenodo", "datacite"]})
        unknown = await s.call_tool("search", {"query": "rice", "sources": ["ZENODO"]})

    page = r.structured_content
    assert r.is_error is False
    assert [h["id"] for h in page["results"]] == ["zenodo:1", "zenodo:2", "zenodo:3"]
    down = (
        "UpstreamUnavailableError: [UpstreamUnavailableError] "
        "DataCite search exhausted 3 retries (last HTTP 503)"
    )
    # One entry per DataCite stream the plain-words query was split into.
    assert page["errors"] == {"datacite/deposits": down, "datacite/title": down, "datacite": down}
    assert unknown.is_error is True
    assert unknown.content[0].text.startswith("unknown source 'ZENODO'; available: zenodo, ")


def test_search_cli_runs_the_real_router_and_fails_loud_on_an_outage(
    httpx_mock, capsys, no_retry_wait
) -> None:
    sent: list[tuple[str, int, int]] = []
    records = [_record(i) for i in range(1, 4)]
    serve = _fake_zenodo_search(records, sent)
    down: list[bool] = []

    def zenodo(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503) if down else serve(request)

    httpx_mock.add_callback(zenodo, url=_RECORDS, is_reusable=True)

    server.main(["search", "--json", "--size", "2", "--sources", "zenodo", "rice"])
    out = capsys.readouterr()
    hits = json.loads(out.out)
    assert [(h["id"], h["title"], h["doi"]) for h in hits] == [
        ("zenodo:1", "rice record 1", "10.5281/zenodo.1"),
        ("zenodo:2", "rice record 2", "10.5281/zenodo.2"),
    ]
    assert out.err == ""

    down.append(True)
    # A query holding an operator is sent as one stream, not split in three, so the
    # outage costs 3 tries against Zenodo's rate limit rather than 9.
    with pytest.raises(SystemExit) as exc:
        server.main(["search", "--json", "--sources", "zenodo", "rice OR paddy"])
    assert exc.value.code == 1
    out = capsys.readouterr()
    assert out.out == ""
    assert out.err.endswith("data-aggregator-mcp search: every source failed\n")
    assert "zenodo: UpstreamUnavailableError: " in out.err


# --- resolve / resources ------------------------------------------------------------


async def test_resolve_attaches_fair_licence_and_croissant_for_one_record(httpx_mock) -> None:
    httpx_mock.add_response(
        url="https://zenodo.org/api/records/7",
        json=_record(7, [("data.csv", CSV)], **CC_BY),
        is_reusable=True,
    )
    async with _session() as s:
        r = await s.call_tool(
            "resolve", {"id": "zenodo:7", "format": "croissant", "fair": True, "use": "commercial"}
        )
        by_doi = await s.call_tool("resolve", {"id": "https://doi.org/10.5281/zenodo.7"})
        bad_use = await s.call_tool("resolve", {"id": "zenodo:7", "use": "resell"})

    rec = r.structured_content
    assert r.is_error is False
    assert rec["access_modes"] == ["fetch", "schema", "preview", "head", "sql"]
    assert (rec["fair"]["score"], rec["fair"]["reusable"]) == (64, 80)
    lic = rec["license_compat"]
    assert (lic["verdict"], lic["spdx_id"], lic["license_raw"]) == (
        "ALLOW",
        "CC-BY-4.0",
        "cc-by-4.0",
    )
    dist = rec["croissant"]["distribution"]
    assert [(d["name"], d["md5"]) for d in dist] == [
        ("data.csv", hashlib.md5(CSV).hexdigest()),
    ]
    # A pasted resolver-URL DOI is reduced to the bare DOI, which reaches the same record.
    assert by_doi.is_error is False
    assert by_doi.structured_content["id"] == "zenodo:7"
    assert bad_use.is_error is True
    assert bad_use.content[0].text.startswith("unknown use intent 'resell'; supported: ")


async def test_record_resource_reads_what_resolve_returns(httpx_mock) -> None:
    httpx_mock.add_response(
        url="https://zenodo.org/api/records/7",
        json=_record(7, [("data.csv", CSV)], **CC_BY),
        is_reusable=True,
    )
    async with _session() as s:
        read = await s.read_resource("dataresource://record/zenodo%3A7")
        tool = await s.call_tool("resolve", {"id": "zenodo:7"})
        with pytest.raises(MCPError) as refused:
            await s.read_resource("dataresource://record/zenodo%3A7?v=2")

    assert read.contents[0].mime_type == "application/json"
    assert json.loads(read.contents[0].text) == tool.structured_content
    assert tool.structured_content["files"][0]["name"] == "data.csv"
    assert refused.value.message == (
        "not a readable data-aggregator resource: dataresource://record/zenodo%3A7?v=2"
    )


# --- fetch --------------------------------------------------------------------------


async def test_search_resolve_fetch_then_resume_from_the_search_cache(httpx_mock, tmp_path) -> None:
    sent: list[tuple[str, int, int]] = []
    rec = _record(7, [("data.csv", CSV)], **CC_BY)
    httpx_mock.add_callback(_fake_zenodo_search([rec], sent), url=_RECORDS, is_reusable=True)
    # Only ONE download is served: the second fetch must resume, not download again.
    httpx_mock.add_response(url=_file_url(7, "data.csv"), content=CSV)
    async with _session() as s:
        hit = await s.call_tool("search", {"query": "rice", "sources": ["zenodo"]})
        # No /api/records/7 response is registered: resolve is served from the search.
        resolved = await s.call_tool("resolve", {"id": "zenodo:7"})
        first = await s.call_tool("fetch", {"id": "zenodo:7", "dest": str(tmp_path)})
        again = await s.call_tool("fetch", {"id": " zenodo:7 ", "dest": str(tmp_path)})
        none = await s.call_tool(
            "fetch", {"id": "zenodo:7", "dest": str(tmp_path), "files": "*.tsv"}
        )

    assert [h["id"] for h in hit.structured_content["results"]] == ["zenodo:7"]
    assert "files" not in hit.structured_content["results"][0]  # compact hit
    assert [f["name"] for f in resolved.structured_content["files"]] == ["data.csv"]
    out = tmp_path / "zenodo" / "7" / "data.csv"
    assert first.structured_content == {
        "paths": [str(out)],
        "bytes": len(CSV),
        "skipped": [],
        "resumed": [],
        "unverified": [],
    }
    assert out.read_bytes() == CSV
    sidecar = json.loads((tmp_path / "zenodo" / "7" / ".dataresource.json").read_text())
    assert (sidecar["id"], sidecar["files"][0]["name"]) == ("zenodo:7", "data.csv")
    assert again.structured_content["resumed"] == ["data.csv"]
    assert again.structured_content["bytes"] == 0
    assert none.is_error is True
    assert none.content[0].text == (
        "[ValidationError] files='*.tsv' matched none of the 1 file(s) in zenodo:7: data.csv"
    )


async def test_fetch_refuses_a_checksum_mismatch_and_an_overdraft_and_leaves_no_file(
    httpx_mock, tmp_path
) -> None:
    good = _record(7, [("data.csv", CSV)])
    bad = _record(8, [("bad.csv", CSV)])
    bad["files"][0]["checksum"] = "md5:" + "0" * 32
    httpx_mock.add_response(url="https://zenodo.org/api/records/7", json=good, is_reusable=True)
    httpx_mock.add_response(url="https://zenodo.org/api/records/8", json=bad, is_reusable=True)
    httpx_mock.add_response(url=_file_url(8, "bad.csv"), content=CSV)
    httpx_mock.add_response(url=_file_url(7, "data.csv"), content=CSV)
    async with _session() as s:
        mismatch = await s.call_tool("fetch", {"id": "zenodo:8", "dest": str(tmp_path)})
        over = await s.call_tool("fetch", {"id": "zenodo:7", "dest": str(tmp_path), "max_bytes": 5})
        forced = await s.call_tool(
            "fetch", {"id": "zenodo:7", "dest": str(tmp_path), "max_bytes": 5, "force": True}
        )
        no_backend = await s.call_tool("fetch", {"id": "10.5281/zenodo.7"})

    assert mismatch.is_error is True
    assert mismatch.content[0].text == "[UpstreamUnavailableError] checksum mismatch for bad.csv"
    assert list((tmp_path / "zenodo" / "8").iterdir()) == []  # no partial, no sidecar
    assert over.is_error is True
    assert over.content[0].text == (
        "[FetchTooLargeError] selected files total 16 bytes exceed max_bytes=5; "
        "pass force=true to override"
    )
    assert forced.is_error is False
    assert forced.structured_content["paths"] == [str(tmp_path / "zenodo" / "7" / "data.csv")]
    assert (tmp_path / "zenodo" / "7" / "data.csv").read_bytes() == CSV
    assert no_backend.is_error is True
    assert no_backend.content[0].text.startswith(
        "[FetchNotSupportedError] '10.5281/zenodo.7' has no wired fetch backend."
    )


@pytest.mark.xfail(
    strict=True,
    reason="fetch writes its .dataresource.json sidecar over a deposited file of that name "
    "and still lists it in paths",
)
async def test_a_deposited_file_named_like_the_sidecar_keeps_its_bytes(
    httpx_mock, tmp_path
) -> None:
    deposited = b'{"mine": 1}'
    rec = _record(9, [("a.csv", b"x\n"), (".dataresource.json", deposited)])
    httpx_mock.add_response(url="https://zenodo.org/api/records/9", json=rec, is_reusable=True)
    httpx_mock.add_response(url=_file_url(9, "a.csv"), content=b"x\n", is_reusable=True)
    httpx_mock.add_response(
        url=_file_url(9, ".dataresource.json"), content=deposited, is_reusable=True
    )
    async with _session() as s:
        got = await s.call_tool("fetch", {"id": "zenodo:9", "dest": str(tmp_path)})

    assert got.is_error is False
    by_name = {Path(p).name: Path(p) for p in got.structured_content["paths"]}
    # Positive control: the ordinary file is intact.
    assert by_name["a.csv"].read_bytes() == b"x\n"
    # The caller was handed this path as the deposited file; it must hold those bytes.
    deposited_path = next(p for p in by_name.values() if p.name.startswith(".dataresource"))
    assert deposited_path.read_bytes() == deposited


# --- search provenance --------------------------------------------------------------


@pytest.mark.xfail(
    strict=True,
    reason="search(provenance=true) scores FAIR on the compacted hit, whose files[] were "
    "dropped, so the crate disagrees with resolve(fair=true) for the same record",
)
async def test_search_crate_fair_score_matches_resolve_for_the_same_record(httpx_mock) -> None:
    sent: list[tuple[str, int, int]] = []
    rec = _record(7, [("data.csv", CSV)], **CC_BY)
    httpx_mock.add_callback(_fake_zenodo_search([rec], sent), url=_RECORDS, is_reusable=True)
    async with _session() as s:
        searched = await s.call_tool(
            "search", {"query": "rice", "sources": ["zenodo"], "provenance": True}
        )
        resolved = await s.call_tool("resolve", {"id": "zenodo:7", "fair": True})

    graph = {e["@id"]: e for e in searched.structured_content["provenance_crate"]["@graph"]}
    # Positive control: the crate's other per-hit assessments are right.
    assert graph["#hit-0-identifier-chain"]["canonical_id"] == "zenodo:7"
    assert graph["#hit-0-licence"]["normalized_spdx"] == "CC-BY-4.0"
    assert graph["#search-action"]["sources_queried"] == ["zenodo"]
    fair = resolved.structured_content["fair"]
    assert (fair["score"], fair["reusable"]) == (64, 80)
    crate_fair = graph["#hit-0-fair"]
    assert (crate_fair["score"], crate_fair["reusable"]) == (fair["score"], fair["reusable"])
    assert crate_fair["gaps"] == fair["gaps"]


# --- relate -------------------------------------------------------------------------


async def test_relate_names_the_declared_link_and_reports_an_unresolvable_id(httpx_mock) -> None:
    derived = _record(
        8,
        [("other.csv", b"q\n")],
        related_identifiers=[{"relation": "isDerivedFrom", "identifier": "10.5281/zenodo.7"}],
    )
    httpx_mock.add_response(
        url="https://zenodo.org/api/records/7", json=_record(7), is_reusable=True
    )
    httpx_mock.add_response(url="https://zenodo.org/api/records/8", json=derived, is_reusable=True)
    httpx_mock.add_response(url="https://zenodo.org/api/records/99", status_code=404)
    async with _session() as s:
        linked = await s.call_tool("relate", {"ids": ["zenodo:7", "zenodo:8"]})
        partial = await s.call_tool("relate", {"ids": ["zenodo:7", "zenodo:99"]})
        too_few = await s.call_tool("relate", {"ids": ["zenodo:7"]})

    assert linked.is_error is False
    assert linked.structured_content["hints"] == [
        {
            "kind": "explicit_link",
            "resources": ["zenodo:8", "zenodo:7"],
            "key": "is_derived_from",
            "evidence": "zenodo:8 links to zenodo:7 via 'is_derived_from' "
            "(target_id='10.5281/zenodo.7')",
            "suggestion": "zenodo:8 is_derived_from zenodo:7 (declared in source metadata)",
        }
    ]
    assert partial.structured_content["resolved"] == ["zenodo:7"]
    assert partial.structured_content["errors"] == {
        "zenodo:99": "NotFoundError: [NotFoundError] Zenodo has no record id='99'"
    }
    assert partial.structured_content["note"] == (
        "fewer than 2 ids resolved (1); need 2+ to compare"
    )
    assert too_few.is_error is True
    assert too_few.content[0].text.startswith("Input validation error: ['zenodo:7'] is too short")


# --- operate ------------------------------------------------------------------------


def _offline_duckdb(monkeypatch, tmp_path) -> None:
    """DuckDB as it runs on a host that cannot reach its extension repository: no
    extension cached, and the repository a refused local port. Nothing leaves the host."""
    import duckdb

    real = duckdb.connect

    def connect(*args, **kwargs):
        config = dict(kwargs.pop("config", None) or {})
        config.update(
            extension_directory=str(tmp_path / "duckdb-ext"),
            custom_extension_repository="http://127.0.0.1:9",
            autoinstall_known_extensions=False,
        )
        return real(*args, config=config, **kwargs)

    monkeypatch.setattr(duckdb, "connect", connect)


@pytest.mark.skipif(not operate.OPERATE_AVAILABLE, reason="needs the [operate] extra")
async def test_operate_schema_and_preview_read_the_record_file(httpx_mock) -> None:
    httpx_mock.add_response(
        url="https://zenodo.org/api/records/7",
        json=_record(7, [("data.csv", CSV), ("readme.txt", b"hi")]),
        is_reusable=True,
    )
    httpx_mock.add_response(url=_file_url(7, "data.csv"), content=CSV, is_reusable=True)
    async with _session() as s:
        schema = await s.call_tool("operate", {"id": "zenodo:7", "op": "schema"})
        preview = await s.call_tool("operate", {"id": "zenodo:7", "op": "preview", "n": 2})
        not_tabular = await s.call_tool(
            "operate", {"id": "zenodo:7", "op": "schema", "file": "readme.txt"}
        )

    cols = [{"name": "a", "type": "string"}, {"name": "b", "type": "string"}]
    assert schema.structured_content == {
        "format": "csv",
        "columns": cols,
        "row_estimate": None,
        "file": "data.csv",
        "op": "schema",
    }
    assert preview.structured_content["rows"] == [{"a": "1", "b": "x"}, {"a": "2", "b": "y"}]
    assert not_tabular.is_error is True
    assert not_tabular.content[0].text == (
        "[OperateNotSupportedError] file 'readme.txt' is not an operable tabular file "
        "(need ('.parquet', '.pq', '.csv', '.tsv'))"
    )


@pytest.mark.skipif(not operate.OPERATE_AVAILABLE, reason="needs the [operate] extra")
@pytest.mark.xfail(
    strict=True,
    reason="operate head/sql/peek run INSTALL httpfs before reading a local copy, so they "
    "fail on a host that cannot download DuckDB extensions",
)
async def test_operate_head_and_sql_work_without_the_duckdb_extension_repository(
    httpx_mock, monkeypatch, tmp_path
) -> None:
    _offline_duckdb(monkeypatch, tmp_path)
    httpx_mock.add_response(
        url="https://zenodo.org/api/records/7",
        json=_record(7, [("data.csv", CSV)]),
        is_reusable=True,
    )
    httpx_mock.add_response(url=_file_url(7, "data.csv"), content=CSV, is_reusable=True)
    async with _session() as s:
        # Positive control: the range-read ops do not touch DuckDB and work offline.
        preview = await s.call_tool("operate", {"id": "zenodo:7", "op": "preview", "n": 1})
        head = await s.call_tool("operate", {"id": "zenodo:7", "op": "head", "n": 2})
        sql = await s.call_tool(
            "operate",
            {"id": "zenodo:7", "op": "sql", "query": "SELECT count(*) AS n FROM data"},
        )

    assert preview.structured_content["rows"] == [{"a": "1", "b": "x"}]
    assert head.is_error is False, head.content[0].text
    assert head.structured_content["rows"] == [{"a": 1, "b": "x"}, {"a": 2, "b": "y"}]
    assert sql.is_error is False, sql.content[0].text
    assert sql.structured_content["rows"] == [{"n": 3}]
