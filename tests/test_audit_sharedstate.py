"""Audit: hidden shared state between calls and between tests.

Covers module-level objects handed out by reference, on-disk state shared by two
records, event-loop-bound objects kept at module scope, and environment leakage
between tests. Each test pairs the negative assertion with a positive control.
Tests marked ``xfail(strict=True)`` reproduce a bug present in the source today;
when the bug is fixed they XPASS and fail the run, so the mark must go with the fix.
No test here touches the network: every HTTP exchange runs on ``httpx.MockTransport``.
"""

from __future__ import annotations

import ast
import asyncio
import copy
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

import data_aggregator_mcp
from data_aggregator_mcp import croissant, dossier, fetch, massive, ro_crate, run_crate
from data_aggregator_mcp.models import Creator, DataResource, FileEntry, Link, SearchResult
from tests import conftest

NOW = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)


def _record(rid: str = "zenodo:1", **over: Any) -> DataResource:
    fields: dict[str, Any] = {
        "id": rid,
        "source": rid.partition(":")[0],
        "kind": "dataset",
        "title": f"Record {rid}",
        "description": "A record.",
        "doi": "10.5281/zenodo.1",
        "year": 2024,
        "license": "CC-BY-4.0",
        "subjects": ["rice", "genome"],
        "creators": [Creator(name="Ada Lovelace")],
        "links": [Link(rel="is_derived_from", target_id="10.5061/dryad.x")],
        "files": [
            FileEntry(
                name="d.csv",
                url="https://files.example.org/d.csv",
                size=5,
                checksum="md5:0123456789abcdef0123456789abcdef",
            )
        ],
    }
    fields.update(over)
    return DataResource(**fields)


def _containers(obj: Any, path: str = "$") -> dict[int, str]:
    """``id`` of every dict and list inside ``obj`` (``obj`` included), to its path."""
    out: dict[int, str] = {}
    if isinstance(obj, dict):
        out[id(obj)] = path
        for k, v in obj.items():
            out.update(_containers(v, f"{path}.{k}"))
    elif isinstance(obj, list):
        out[id(obj)] = path
        for i, v in enumerate(obj):
            out.update(_containers(v, f"{path}[{i}]"))
    return out


def _shared(a: Any, b: Any) -> list[str]:
    """Paths in ``b`` of the dicts and lists that are the very same object in ``a``."""
    in_a = _containers(a)
    return sorted(p for i, p in _containers(b).items() if i in in_a)


# --- module-level objects handed out by reference ---------------------------------------


@pytest.mark.xfail(
    strict=True,
    reason="croissant.render returns the module-level _CONTEXT dict itself as @context, so "
    "editing one rendered document's @context edits every later rendering",
)
def test_croissant_render_does_not_hand_out_the_module_context() -> None:
    snapshot = copy.deepcopy(croissant._CONTEXT)
    try:
        r = _record()
        first = croissant.render(r)
        # Positive control: a rendering carries the Croissant context and the record.
        assert first["@context"]["cr"] == "http://mlcommons.org/croissant/"
        assert first["@context"]["data"] == {"@id": "cr:data", "@type": "@json"}
        assert first["name"] == "Record zenodo:1"
        assert croissant.render(r) == first

        # A caller extends its own document's context, as JSON-LD consumers do.
        first["@context"]["ex"] = "https://example.org/terms#"
        first["@context"]["data"]["@type"] = "@id"
        second = croissant.render(r)

        assert "ex" not in second["@context"]
        assert second["@context"]["data"] == {"@id": "cr:data", "@type": "@json"}
        assert _shared(first, second) == []
    finally:
        # The bug writes through to module state: put it back for every later test.
        croissant._CONTEXT.clear()
        croissant._CONTEXT.update(snapshot)


def _search_result() -> SearchResult:
    return SearchResult(
        query="rice genome",
        total=2,
        count=2,
        results=[_record("zenodo:1"), _record("datacite:10.5061/dryad.x", license=None)],
        errors={},
    )


@pytest.mark.parametrize(
    "render",
    [
        pytest.param(lambda: ro_crate.render(_record(), created=NOW), id="ro_crate"),
        pytest.param(lambda: dossier.render(_record(), now=NOW), id="dossier"),
        pytest.param(lambda: run_crate.render(_search_result(), now=NOW), id="run_crate"),
    ],
)
def test_crate_renderings_share_no_container_with_each_other(render) -> None:
    first = render()
    second = render()
    # Positive control: deterministic for one input, and a real graph to compare.
    assert first == second
    context = first["@context"]
    assert (context if isinstance(context, str) else context[0]) == ro_crate.CONTEXT
    assert len(first["@graph"]) >= 5
    # Negative: two renderings are independent objects all the way down, so editing one
    # cannot reach the other or the module that built it (ro_crate.TERMS for the ad hoc
    # context, dossier.AGENT_ID's entity for the graph).
    assert _shared(first, second) == []
    if isinstance(context, list):
        context[1]["ex"] = "https://example.org/terms#"
    for entity in first["@graph"]:
        entity["name"] = "mutated"
    assert render() == second


# --- on-disk state shared by two records ------------------------------------------------


class _Files:
    """A MockTransport file server: ``path -> bytes``, counting requests per path."""

    def __init__(self, bodies: dict[str, bytes]) -> None:
        self.bodies = bodies
        self.hits: dict[str, int] = {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.hits[path] = self.hits.get(path, 0) + 1
        return httpx.Response(200, content=self.bodies[path])


def _deposit(rid: str, path: str) -> DataResource:
    # Size only, no checksum: what an unverified source lists, and what makes
    # fetch's resume check trust a file of the right length.
    return DataResource(
        id=rid,
        source="datacite",
        kind="dataset",
        title=rid,
        files=[FileEntry(name="data.csv", url=f"https://files.example.org{path}", size=5)],
    )


async def _fetch(client: httpx.AsyncClient, record: DataResource, dest: Path):
    return await fetch.fetch_files(client, record, dest=str(dest))


@pytest.mark.parametrize(
    ("first_id", "second_id"),
    [
        pytest.param("datacite:10.5061/dryad.x..y", "datacite:10.5061/dryad.x_y", id="dotdot"),
        pytest.param("datacite:10.1002/ab:cd", "datacite:10.1002/ab/cd", id="colon"),
    ],
)
@pytest.mark.xfail(
    strict=True,
    reason="fetch._target_dir maps distinct record ids to one directory ('..'->'_', "
    "':'->'/'), so a later record's fetch 'resumes' with the earlier record's bytes",
)
async def test_two_records_never_share_a_fetch_directory(
    tmp_path: Path, first_id: str, second_id: str
) -> None:
    files = _Files({"/a": b"AAAAA", "/b": b"BBBBB", "/c": b"CCCCC"})
    async with httpx.AsyncClient(transport=httpx.MockTransport(files)) as client:
        # Positive controls: a record fetches its own bytes; fetching it again resumes
        # from disk without a request; a record with an unrelated id gets its own bytes.
        first = await _fetch(client, _deposit(first_id, "/a"), tmp_path)
        assert [Path(p).read_bytes() for p in first.paths] == [b"AAAAA"]
        again = await _fetch(client, _deposit(first_id, "/a"), tmp_path)
        assert (again.resumed, files.hits) == (["data.csv"], {"/a": 1})
        other = await _fetch(client, _deposit("datacite:10.5061/unrelated", "/c"), tmp_path)
        assert [Path(p).read_bytes() for p in other.paths] == [b"CCCCC"]

        # Negative: a different record, whose id differs only in the characters the
        # directory mapping rewrites, must download its own file.
        second = await _fetch(client, _deposit(second_id, "/b"), tmp_path)
    assert second.resumed == []
    assert files.hits.get("/b") == 1
    assert [Path(p).read_bytes() for p in second.paths] == [b"BBBBB"]
    assert Path(first.paths[0]).read_bytes() == b"AAAAA"


async def test_fetch_resumes_only_its_own_record(tmp_path: Path) -> None:
    """The control the xfail above leans on, on its own: two ids the directory mapping
    keeps apart each get their own bytes, and only a repeat of the same id resumes."""
    files = _Files({"/a": b"AAAAA", "/b": b"BBBBB"})
    async with httpx.AsyncClient(transport=httpx.MockTransport(files)) as client:
        a = await _fetch(client, _deposit("datacite:10.5061/dryad.x_y", "/a"), tmp_path)
        b = await _fetch(client, _deposit("datacite:10.5061/dryad.x_z", "/b"), tmp_path)
        a2 = await _fetch(client, _deposit("datacite:10.5061/dryad.x_y", "/a"), tmp_path)
    assert Path(a.paths[0]).read_bytes() == b"AAAAA"
    assert Path(b.paths[0]).read_bytes() == b"BBBBB"
    assert (a.resumed, b.resumed, a2.resumed) == ([], [], ["data.csv"])
    assert files.hits == {"/a": 1, "/b": 1}
    assert Path(a.paths[0]).parent != Path(b.paths[0]).parent


# --- event-loop-bound objects at module scope -------------------------------------------


def test_massive_once_never_awaits_a_task_from_another_event_loop() -> None:
    """``massive._PENDING`` outlives any one event loop (the search CLI and the tests each
    run their own). A task left there by a dead loop must be replaced, not awaited:
    awaiting it from another loop raises or hangs."""
    key = ("audit-sharedstate", "word")
    calls: list[str] = []

    async def make() -> int:
        calls.append("made")
        await asyncio.sleep(0)
        return 7

    async def two_callers() -> list[int]:
        return list(await asyncio.gather(massive._once(key, make), massive._once(key, make)))

    # Positive control: within one loop, concurrent callers share one request, and the
    # entry is forgotten once it is answered.
    assert asyncio.run(two_callers()) == [7, 7]
    assert calls == ["made"]
    assert key not in massive._PENDING

    dead = asyncio.new_event_loop()
    stale = dead.create_task(asyncio.sleep(3600))
    massive._PENDING[key] = stale
    try:
        assert asyncio.run(massive._once(key, make)) == 7
        assert calls == ["made", "made"]
        assert massive._PENDING.get(key) is None
    finally:
        massive._PENDING.pop(key, None)
        stale.cancel()
        dead.run_until_complete(asyncio.gather(stale, return_exceptions=True))
        dead.close()


# --- environment leakage between tests --------------------------------------------------


def _env_reads(tree: ast.Module) -> set[str]:
    """Names of the environment variables a module reads: ``os.environ.get(X)``,
    ``os.environ[X]`` and ``os.getenv(X)``, with ``X`` a string literal or a module-level
    name bound to one (``STATE_DIR_ENV``, ``ALLOW_PRIVATE_ENV``)."""
    consts = {
        t.id: node.value.value
        for node in tree.body
        if isinstance(node, ast.Assign | ast.AnnAssign)
        and isinstance(node.value, ast.Constant)
        and isinstance(node.value.value, str)
        for t in (node.targets if isinstance(node, ast.Assign) else [node.target])
        if isinstance(t, ast.Name)
    }

    def name_of(arg: ast.expr) -> str | None:
        if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
            return arg.value
        if isinstance(arg, ast.Name):
            return consts.get(arg.id)
        return None

    def is_environ(node: ast.expr) -> bool:
        return isinstance(node, ast.Attribute) and node.attr == "environ"

    found: set[str] = set()
    for node in ast.walk(tree):
        arg: ast.expr | None = None
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.args:
            if (
                node.func.attr == "get"
                and is_environ(node.func.value)
                or node.func.attr == "getenv"
            ):
                arg = node.args[0]
        elif isinstance(node, ast.Subscript) and is_environ(node.value):
            arg = node.slice
        if arg is not None:
            name = name_of(arg)
            assert name is not None, f"unresolvable environment read at line {node.lineno}"
            found.add(name)
    return found


def test_every_environment_variable_the_server_reads_is_cleared_between_tests() -> None:
    """conftest empties ``_APP_ENV_VARS`` before every test so a variable exported in the
    developer's shell cannot change a mocked test's path (UNPAYWALL_EMAIL once sent
    fulltext down an unmocked leg). A variable the package reads that is missing from
    that list leaks the shell into every test."""
    package = Path(data_aggregator_mcp.__file__).parent
    read: set[str] = set()
    for src in sorted(package.glob("*.py")):
        read |= _env_reads(ast.parse(src.read_text(encoding="utf-8")))

    # Positive control: the scan sees literal reads and reads through a named constant.
    assert {
        "NCBI_API_KEY",
        "CACHE_TTL_SECONDS",
        "DATA_AGGREGATOR_MCP_STATE_DIR",
        "DATA_AGGREGATOR_MCP_ALLOW_PRIVATE_EGRESS",
    } <= read
    probe = ast.parse("import os\nX_ENV = 'AUDIT_X'\nos.environ.get(X_ENV)\nos.getenv('AUDIT_Y')")
    assert _env_reads(probe) == {"AUDIT_X", "AUDIT_Y"}

    # Negative: nothing the package reads escapes the per-test reset.
    assert sorted(read - set(conftest._APP_ENV_VARS)) == []
