"""Reproducibility audit: the same inputs give byte-identical outputs.

Across hash seeds (``PYTHONHASHSEED``, in fresh processes), across the order in which
concurrent upstream calls finish, across the time zone the clock is read in, and across
the history of the process (what an in-process cache already holds). No live network:
upstreams are fake adapters or an ``httpx.MockTransport``.

Each test pins exact values and carries a positive control. The ``xfail(strict=True)``
tests reproduce bugs found by this audit; each fails today for the reason in its marker.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import types
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path, PurePosixPath

import httpx
import pytest

from data_aggregator_mcp import (
    _cursor,
    _mirror,
    _relevance,
    dossier,
    fetch,
    llm,
    ro_crate,
    router,
    run_crate,
)
from data_aggregator_mcp.models import Creator, DataResource, FileEntry, SearchResult

_REPO = Path(__file__).resolve().parent.parent


def _rec(src: str, i: int, **kw) -> DataResource:
    kw.setdefault("title", f"snow leopard {src} {i}")
    kw.setdefault("kind", "dataset")
    return DataResource(id=f"{src}:{i}", source=src, **kw)


def _plain_adapter(recs: list[DataResource]):
    async def search(client, q, *, size=10, offset=0):
        return len(recs), recs[offset : offset + size]

    return types.SimpleNamespace(search=search, PREFIXES=frozenset())


# --- 1. Hash seeds: every output surface is the same in fresh processes ---------------

# Run in a child process per seed. It prints one JSON object: a digest per output
# surface, and ``control``, the iteration order of a frozenset of strings, which is
# what PYTHONHASHSEED changes. The control differing across seeds is what shows the
# seeds took effect, so equal digests mean something.
_SEED_SCRIPT = r"""
import asyncio, hashlib, json, string, types
from datetime import UTC, datetime
import httpx
from data_aggregator_mcp import (
    _cursor, _mirror, _relevance, _ontology, croissant, dossier, fair, license_compat,
    relate, ro_crate, router, run_crate, server, sources, tool_specs,
)
from data_aggregator_mcp.models import Creator, DataResource, FileEntry, Link, SearchResult

NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
out = {}

def put(name, obj):
    s = json.dumps(obj, default=lambda o: o.model_dump(mode="json"), sort_keys=False)
    out[name] = hashlib.sha256(s.encode()).hexdigest()

def R(i, src, **kw):
    kw.setdefault("title", f"snow leopard {src} {i}")
    kw.setdefault("kind", "dataset")
    return DataResource(id=f"{src}:{i}", source=src, **kw)

recs = [
    R(1, "zenodo", doi="10.1/a", creators=[Creator(name="Singh, Apoorv")], year=2020,
      files=[FileEntry(name="a.csv", url="https://x/a.csv", checksum="md5:aa", mime="text/csv")],
      links=[Link(rel="is_version_of", target_id="10.1/c")], license="CC-BY-4.0",
      identifiers={"pmid": "1", "doi": "10.1/a"}, accessions=["SRP1", "PRJNA1"]),
    R(2, "figshare", doi="10.2/b", creators=[Creator(name="Apoorv Singh")], year=2020,
      files=[FileEntry(name="b.csv", url="https://x/b.csv", checksum="md5:aa")], license="MIT"),
    R(3, "dryad", doi="10.3/c", files=[FileEntry(name="c.csv", url="https://x/c.csv", checksum="md5:aa")]),
    R(4, "datacite", doi="10.1/A"),
    R(5, "sra", kind="sequencing_run", accessions=["SRP1"]),
    R(6, "geo", accessions=["PRJNA1"], identifiers={"pmid": "1"}),
]
put("collapse_mirrors", _mirror.collapse_mirrors(recs))
put("dedup_by_deposit", _mirror.dedup_by_deposit(recs))
put("relate", relate.detect(recs))
put("fair", [fair.assess(r) for r in recs])
put("license", [license_compat.check(l, u) for l in ("CC-BY-SA-4.0", "GPL-3.0", "MIT", None, "x")
                for u in license_compat.INTENTS])
put("cursor", _cursor.encode({"q": "x", "size": 3, "offsets": {"b": 1, "a": 2}}))
put("ro_crate", ro_crate.render(recs[0], created=NOW))
put("dossier", dossier.render(recs[0], now=NOW))
put("croissant", croissant.render(recs[0]))
sr = SearchResult(query="snow leopard", total=9, count=len(recs), results=recs,
                  errors={"zenodo": "x", "omics/sra": "y", "filters": "z", "dataone#v1": "w"})
put("run_crate", run_crate.render(sr, now=NOW))
put("tools", [t.model_dump(mode="json") for t in tool_specs.TOOLS])
put("prompts", [p.model_dump(mode="json") for p in tool_specs.PROMPTS])
put("catalog", sources.CATALOG)
put("skills", [r.model_dump(mode="json") for r in server._SKILLS.resources()])
tiers = _relevance.MatchTiers('snow "leopard" x', [_ontology.FacetGroup("a", ("b", "c"))])
put("tiers", [tiers.score(r) for r in recs])

def adapter(rs):
    async def search(client, q, *, size=10, offset=0):
        return len(rs), rs[offset: offset + size]
    return types.SimpleNamespace(search=search, PREFIXES=frozenset())

router._ADAPTERS = {
    "zenodo": adapter([R(i, "zenodo", doi=f"10.5281/z{i}") for i in range(6)]),
    "dataone": adapter([R(i, "dataone", doi=f"10.5281/z{i}" if i % 2 else None) for i in range(6)]),
    "openml": adapter([R(i, "openml", title="snow") for i in range(4)]),
}

async def walk():
    pages = []
    async with httpx.AsyncClient() as client:
        page = await router.search_page(client, query="snow leopard", size=4)
        pages.append(page.model_dump_json())
        while page.next_cursor:
            assert len(pages) < 30, "the cursor walk never ended"
            page = await router.search_page(client, cursor=page.next_cursor)
            pages.append(page.model_dump_json())
    return pages

put("search_walk", asyncio.run(walk()))
out["control"] = "".join(frozenset(string.ascii_letters))
print(json.dumps(out))
"""

_SEEDS = ("0", "1", "4242")


def _run_seeded(script: Path, seed: str) -> dict[str, str]:
    env = {**os.environ, "PYTHONHASHSEED": seed}
    # The interpreter running this suite, on a script this test wrote: no shell, no input.
    done = subprocess.run(  # nosec B603 - argv is sys.executable and a tmp_path script
        [sys.executable, str(script)],
        capture_output=True,
        text=True,
        env=env,
        cwd=_REPO,
        timeout=120,
        check=False,
    )
    assert done.returncode == 0, done.stderr[-2000:]
    return json.loads(done.stdout)


def test_every_output_surface_is_identical_under_three_hash_seeds(tmp_path: Path) -> None:
    """Search pages and cursors, the tool and prompt specs, the source catalog, the
    crates, FAIR/licence/relate verdicts and the mirror fold come out byte-identical in
    fresh processes under PYTHONHASHSEED 0, 1 and 4242."""
    script = tmp_path / "seeded.py"
    script.write_text(_SEED_SCRIPT)
    runs = {seed: _run_seeded(script, seed) for seed in _SEEDS}
    controls = {seed: run.pop("control") for seed, run in runs.items()}
    # Positive control: the seed reached the child. A frozenset's order is what it moves.
    assert len(set(controls.values())) > 1, controls
    assert sorted(runs["0"]) == sorted(
        [
            "catalog",
            "collapse_mirrors",
            "croissant",
            "cursor",
            "dedup_by_deposit",
            "dossier",
            "fair",
            "license",
            "prompts",
            "relate",
            "ro_crate",
            "run_crate",
            "search_walk",
            "skills",
            "tiers",
            "tools",
        ]
    )
    differing = {name for name in runs["0"] if len({run[name] for run in runs.values()}) != 1}
    assert differing == set()


# --- 2. Completion order: a search page does not depend on which upstream answers first


class _Turns:
    """Make the fake adapters finish in a chosen order, every page, without a clock."""

    def __init__(self, order: list[str]) -> None:
        self.order = order
        self.n = 0
        self.log: list[str] = []
        self.cond: asyncio.Condition | None = None

    async def take(self, name: str) -> None:
        if self.cond is None:
            self.cond = asyncio.Condition()
        async with self.cond:
            await self.cond.wait_for(lambda: self.order[self.n % len(self.order)] == name)
            self.log.append(name)
            self.n += 1
            self.cond.notify_all()


def _turned_adapter(name: str, recs: list[DataResource], turns: _Turns):
    async def search(client, q, *, size=10, offset=0):
        await turns.take(name)
        return len(recs) * 2, recs[offset : offset + size]

    return types.SimpleNamespace(search=search, PREFIXES=frozenset())


_HELD = {
    "zenodo": [
        _rec(
            "zenodo",
            i,
            doi=f"10.5281/z{i}",
            year=2020,
            creators=[Creator(name="A Bee")],
            files=[FileEntry(name="f", url=f"https://z/{i}", checksum=f"md5:{i:032x}")],
        )
        for i in range(6)
    ],
    "dataone": [
        _rec("dataone", i, doi=f"10.5281/z{i}" if i % 2 else None, title="leopard only")
        for i in range(6)
    ],
    "openml": [
        _rec(
            "openml",
            i,
            title=f"snow leopard openml {i}",
            year=2020,
            creators=[Creator(name="Bee A")],
            files=[FileEntry(name="f", url=f"https://o/{i}", checksum=f"md5:{i:032x}")],
        )
        for i in range(4)
    ],
}


# Each walk below holds 16 records at 5 a page: far fewer pages than this.
_MAX_PAGES = 30


async def _walk_in_order(monkeypatch, order: list[str]) -> tuple[list[str], list[str]]:
    turns = _Turns(order)
    monkeypatch.setattr(
        router, "_ADAPTERS", {n: _turned_adapter(n, r, turns) for n, r in _HELD.items()}
    )
    pages: list[str] = []
    async with httpx.AsyncClient() as client:
        for collapse in (False, True):
            page = await router.search_page(
                client, query="snow leopard", size=5, collapse_mirrors=collapse
            )
            pages.append(page.model_dump_json())
            while page.next_cursor:
                assert len(pages) < _MAX_PAGES, "the cursor walk never ended"
                page = await router.search_page(client, cursor=page.next_cursor)
                pages.append(page.model_dump_json())
    return pages, turns.log


async def test_search_pages_do_not_depend_on_upstream_completion_order(monkeypatch) -> None:
    forward, log_f = await _walk_in_order(monkeypatch, ["zenodo", "dataone", "openml"])
    backward, log_b = await _walk_in_order(monkeypatch, ["openml", "dataone", "zenodo"])
    # Positive control: the upstreams really did finish in the two opposite orders.
    assert log_f[:3] == ["zenodo", "dataone", "openml"]
    assert log_b[:3] == ["openml", "dataone", "zenodo"]
    assert backward == forward
    first = json.loads(forward[0])
    assert [r["id"] for r in first["results"]] == [
        "zenodo:0",
        "openml:0",
        "zenodo:1",
        "openml:1",
        "zenodo:2",
    ]
    # Same pages again in the same process: no state carried between searches.
    again, _ = await _walk_in_order(monkeypatch, ["dataone", "openml", "zenodo"])
    assert again == forward


# --- 3. Cursors: one state, one token -------------------------------------------------


def test_a_cursor_token_does_not_depend_on_dict_insertion_order() -> None:
    a = {"q": "x", "size": 3, "offsets": {"b": 1, "a": 2}, "filters": {"kind": "dataset"}}
    b = {"filters": {"kind": "dataset"}, "offsets": {"a": 2, "b": 1}, "size": 3, "q": "x"}
    token = _cursor.encode(a)
    assert token == _cursor.encode(b)
    assert token == (
        "eyJmaWx0ZXJzIjp7ImtpbmQiOiJkYXRhc2V0In0sIm9mZnNldHMiOnsiYSI6MiwiYiI6MX0s"
        "InEiOiJ4Iiwic2l6ZSI6M30="
    )
    # Positive control: the token carries the state, and a different state differs.
    assert _cursor.decode(token) == a
    assert _cursor.encode({**a, "offsets": {"a": 2, "b": 2}}) != token


# --- 4. Clock: a crate depends on the instant, never on the zone it is read in ---------

_NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
_NOW_IN_KOLKATA = _NOW.astimezone(timezone(timedelta(hours=5, minutes=30)))


def _crates(now: datetime) -> list[str]:
    hit = _rec("zenodo", 1, doi="10.5281/z1", license="CC-BY-4.0")  # no year
    sr = SearchResult(query="q", total=1, count=1, results=[hit], errors={"b": "2", "a": "1"})
    crates = [
        run_crate.render(sr, now=now),
        dossier.render(hit, now=now),
        ro_crate.render(hit, created=now),
    ]
    return [json.dumps(c) for c in crates]


def test_crates_render_the_same_instant_identically_in_any_zone() -> None:
    utc = _crates(_NOW)
    assert _crates(_NOW_IN_KOLKATA) == utc
    assert _crates(_NOW) == utc  # and twice in a row
    run, _, ro = (json.loads(c) for c in utc)
    action = next(e for e in run["@graph"] if e["@id"] == "#search-action")
    assert action["endTime"] == "2026-01-02T03:04:05Z"
    # errors are emitted in key order, not insertion order
    assert [e["name"] for e in run["@graph"] if e["@type"] == "PropertyValue"][:2] == ["a", "b"]
    root = next(e for e in ro["@graph"] if e["@id"] == "./")
    assert root["datePublished"] == "2026-01-02"
    # Positive control: another instant does change the crate.
    assert _crates(_NOW + timedelta(seconds=1)) != utc


def test_a_yearless_crate_is_dated_by_the_utc_day_not_the_local_one() -> None:
    """01:00 in Kolkata on Jan 2 is 19:30 UTC on Jan 1: the crate says Jan 1."""
    late = datetime(2026, 1, 2, 1, 0, tzinfo=timezone(timedelta(hours=5, minutes=30)))
    hit = _rec("zenodo", 1)
    root = next(e for e in ro_crate.render(hit, created=late)["@graph"] if e["@id"] == "./")
    assert root["datePublished"] == "2026-01-01"
    # Positive control: a record with a year is dated by it, whatever the clock.
    dated = _rec("zenodo", 2, year=2019)
    root = next(e for e in ro_crate.render(dated, created=late)["@graph"] if e["@id"] == "./")
    assert root["datePublished"] == "2019"


# --- 5. Mirror fold: the groups do not depend on input order --------------------------


def test_mirror_groups_are_the_same_for_every_input_order() -> None:
    import itertools

    recs = [
        _rec(
            "zenodo",
            1,
            doi="10.5281/z1",
            files=[FileEntry(name="a", url="https://z/a", checksum="md5:aa")],
        ),
        _rec("figshare", 2, files=[FileEntry(name="a", url="https://f/a", checksum="md5:aa")]),
        _rec("dryad", 3, title="Same Title", year=2021, creators=[Creator(name="Lee, Ann")]),
        _rec("osf", 4, title="same title!", year=2021, creators=[Creator(name="Ann Lee")]),
        _rec("openml", 5),
    ]

    def groups(rs: list[DataResource]) -> frozenset[frozenset[str]]:
        folded = _mirror.collapse_mirrors(rs)
        return frozenset(frozenset([r.id, *(m.id for m in r.mirrors)]) for r in folded)

    expected = frozenset(
        {
            frozenset({"zenodo:1", "figshare:2"}),
            frozenset({"dryad:3", "osf:4"}),
            frozenset({"openml:5"}),
        }
    )
    perms = [list(p) for p in itertools.permutations(recs)]
    assert {groups(p) for p in perms} == {expected}
    # A DOI-bearing member is the survivor whatever the order (survivor_rank); between
    # two DOI-less members the earliest wins, as documented, so that one may move.
    survivors = {
        next(
            r.id
            for r in _mirror.collapse_mirrors(p)
            if r.mirrors and "zenodo:1" in {r.id, *(m.id for m in r.mirrors)}
        )
        for p in perms
    }
    assert survivors == {"zenodo:1"}
    # Positive control: survivors keep their first-seen order, so output order does move.
    order = [r.id for r in _mirror.collapse_mirrors(list(reversed(recs)))]
    assert order == ["openml:5", "osf:4", "zenodo:1"]


# --- 6. Fetch: a collision is renamed by a content hash, not by hash() ----------------


def test_a_colliding_file_name_gets_the_same_rename_in_every_process() -> None:
    files = [
        FileEntry(name="Lung.h5ad", url="https://cx/1"),
        FileEntry(name="lung.h5ad", url="https://cx/2"),
        FileEntry(name="Lung.h5ad", url="https://cx/3"),
    ]
    planned = fetch._plan_paths(files)
    # sha1("https://cx/2|1")[:8] and sha1("https://cx/3|1")[:8]: process-independent.
    assert planned == [
        PurePosixPath("Lung.h5ad"),
        PurePosixPath("lung~43d7b52a.h5ad"),
        PurePosixPath("Lung~5fb2f823.h5ad"),
    ]
    # Positive control: without a collision nothing is renamed.
    assert fetch._plan_paths(files[:1]) == [PurePosixPath("Lung.h5ad")]


# --- 7. LLM: the request is pinned (temperature 0), byte-identical per prompt ----------


async def test_the_llm_request_is_byte_identical_and_pinned_to_temperature_zero(
    monkeypatch,
) -> None:
    monkeypatch.setenv("LLM_API_BASE", "https://llm.example/v1")
    sent: list[bytes] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(request.content)
        content = json.dumps({"keyword_core": "snow leopard"})
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
        first = await llm.complete_json(client, system="S", user="U")
        second = await llm.complete_json(client, system="S", user="U")
        other = await llm.complete_json(client, system="S", user="V")
    assert first == second == other == {"keyword_core": "snow leopard"}
    assert sent[0] == sent[1]
    assert json.loads(sent[0]) == {
        "model": llm._DEFAULT_MODEL,
        "messages": [{"role": "system", "content": "S"}, {"role": "user", "content": "U"}],
        "temperature": 0,
        "response_format": {"type": "json_object"},
    }
    # Positive control: the body carries the prompt, so another prompt is another body.
    assert sent[2] != sent[0]


# --- 8. Bugs found by this audit (strict xfail) ---------------------------------------


@pytest.mark.xfail(
    strict=True,
    reason="router._select keeps the caller's list order, not the registry's dedup "
    "precedence: the same set of sources listed in another order returns another page "
    "and keeps another copy of a shared-DOI deposit",
)
async def test_the_order_sources_are_listed_in_does_not_change_the_page(monkeypatch) -> None:
    """router.py:154-161. A Zenodo deposit and DataONE's copy of it share the DOI and
    tie on ``_mirror._rank`` (both native, both own DOI), so the first seen wins, and
    first seen is the caller's list order. The registry order (sources.py:261, "load-
    bearing") keeps Zenodo's; ``sources=["dataone", "zenodo"]`` keeps DataONE's copy."""
    held = {
        "zenodo": [
            _rec("zenodo", 1, doi="10.5281/zenodo.1"),
            _rec("zenodo", 2, doi="10.5281/zenodo.2", title="other"),
        ],
        "dataone": [
            _rec("dataone", 1, doi="10.5281/zenodo.1"),
            _rec("dataone", 3, doi="10.5061/dryad.3", title="other"),
        ],
    }
    monkeypatch.setattr(router, "_ADAPTERS", {n: _plain_adapter(r) for n, r in held.items()})

    async def ids(sources: list[str] | None) -> list[str]:
        async with httpx.AsyncClient() as client:
            page = await router.search_page(client, query="snow leopard", sources=sources)
        return [r.id for r in page.results]

    # Positive control: all sources, and the registry's own order, keep Zenodo's copy.
    assert await ids(None) == ["zenodo:1", "zenodo:2", "dataone:3"]
    assert await ids(["zenodo", "dataone"]) == ["zenodo:1", "zenodo:2", "dataone:3"]
    assert await ids(["dataone", "zenodo"]) == ["zenodo:1", "zenodo:2", "dataone:3"]


def test_cache_ttl_zero_in_the_environment_turns_the_resolve_cache_off() -> None:
    """The configuration path the next test stands in for with monkeypatch: the TTL is
    read once, at import, so it is checked in a fresh process."""
    probe = "from data_aggregator_mcp import router; print(router._RESOLVE_CACHE.ttl)"

    def ttl(value: str | None) -> str:
        env = {k: v for k, v in os.environ.items() if k != "CACHE_TTL_SECONDS"}
        if value is not None:
            env["CACHE_TTL_SECONDS"] = value
        done = subprocess.run(  # nosec B603 - argv is sys.executable and a fixed probe
            [sys.executable, "-c", probe],
            capture_output=True,
            text=True,
            env=env,
            cwd=_REPO,
            timeout=120,
            check=False,
        )
        assert done.returncode == 0, done.stderr[-2000:]
        return done.stdout.strip()

    assert ttl("0") == "0.0"
    assert ttl(None) == "3600.0"  # positive control: unset is the default


def _zenodo_hit(title: str) -> dict:
    return {
        "id": 7654321,
        "doi": "10.5281/zenodo.7654321",
        "metadata": {
            "title": title,
            "publication_date": "2022-06-01",
            "resource_type": {"type": "dataset"},
        },
        "files": [],
    }


@pytest.mark.xfail(
    strict=True,
    reason="CACHE_TTL_SECONDS=0 does not turn off zenodo._SEARCH_CACHE (fixed 600 s), "
    "so with caching off a Zenodo resolve after a search serves the search's copy "
    "without asking Zenodo",
)
async def test_with_caching_off_a_zenodo_resolve_does_not_depend_on_an_earlier_search(
    monkeypatch,
) -> None:
    """zenodo.py:67 and :378. docs/reference.md: ``CACHE_TTL_SECONDS`` "0 or less turns
    the cache off". Zenodo edited the record after the search: resolve should say so."""
    monkeypatch.setattr(router._RESOLVE_CACHE, "ttl", 0.0)  # CACHE_TTL_SECONDS=0
    record_gets: list[str] = []

    def zenodo_api(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/records":
            return httpx.Response(200, json={"hits": {"total": 1, "hits": [_zenodo_hit("Old")]}})
        if request.url.path == "/api/records/7654321":
            record_gets.append(request.url.path)
            return httpx.Response(200, json=_zenodo_hit("New"))
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(zenodo_api)) as client:
        # Positive control: with the cache off, two resolves ask Zenodo twice.
        assert (await router.resolve(client, "zenodo:7654321")).title == "New"
        assert (await router.resolve(client, "zenodo:7654321")).title == "New"
        assert len(record_gets) == 2
        page = await router.search_page(client, query="phelipanche", sources=["zenodo"])
        assert [r.title for r in page.results] == ["Old"]
        after = await router.resolve(client, "zenodo:7654321")
    assert (after.title, len(record_gets)) == ("New", 3)


@pytest.mark.xfail(
    strict=True,
    reason="_relevance.holding_words ranks by a float sum of log(df), so two hits as "
    "rare as each other (equal df products) are ordered by rounding error, not kept "
    "in input order as its docstring promises",
)
def test_hits_holding_equally_rare_words_keep_their_order() -> None:
    """_relevance.py:216-221 (callers: massive.py:263, mwb.py:213). Y holds c (1 hit)
    and d (10 hits), X holds a (2) and b (5): 1*10 == 2*5, but log(2)+log(5) is
    4.4e-16 below log(10), so X jumps ahead of Y. Which way the error falls is libm's
    rounding, so it may also differ between platforms (not verified here)."""
    terms = ["a", "b", "c", "d", "e"]
    items = ["Y:c d", "X:a b", "P:a"]
    items += [f"Q{i}:b" for i in range(4)] + [f"R{i}:d" for i in range(9)]

    def holds(item: str, term: str) -> bool:
        return term in item.split(":")[1].split()

    ranked = _relevance.holding_words(items, holds, terms, some_words=True)
    # Positive controls: two-word hits before one-word hits, and an exact tie (the
    # Q hits, all holding only b) keeps input order.
    assert {ranked[0], ranked[1]} == {"Y:c d", "X:a b"}
    assert [x for x in ranked if x.startswith("Q")] == ["Q0:b", "Q1:b", "Q2:b", "Q3:b"]
    assert ranked[:2] == ["Y:c d", "X:a b"]
