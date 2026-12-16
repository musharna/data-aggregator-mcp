"""scripts/eval_multi_query.py: the recall-lift harness for ``search(multi_query=true)``.

The harness only prints, so these tests read what it prints. ``router.search_page`` is
replaced by a fake except in the tests marked as driving the real router, where only the
Zenodo adapter is faked. No test reaches the network.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import httpx
import pytest
from hypothesis import given
from hypothesis import strategies as st

from data_aggregator_mcp import router
from data_aggregator_mcp.models import DataResource, QueryExpansion, SearchResult

_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "eval_multi_query.py"
_spec = importlib.util.spec_from_file_location("eval_multi_query", _SCRIPT)
assert _spec is not None and _spec.loader is not None
emq = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(emq)

_MEAN = re.compile(r"mean recall@20 lift \(on - off\): ([+-]\d+\.\d{3}|n/a)")


def _row(doi: str, *, id_: str | None = None) -> DataResource:
    return DataResource(
        id=id_ or f"zenodo:{doi}", source="zenodo", kind="dataset", title="t", doi=doi
    )


def _page(
    dois: list[str], *, errors: dict[str, str] | None = None, expanded: bool = False
) -> SearchResult:
    return SearchResult(
        query="q",
        total=len(dois),
        count=len(dois),
        results=[_row(d) for d in dois],
        errors=errors or {},
        query_expansion=QueryExpansion(input="q", variants=["q", "alt"]) if expanded else None,
    )


def _arm(monkeypatch, tmp_path: Path, queries: list, answers: dict) -> None:
    """Point the harness at ``queries`` and answer ``search_page`` from ``answers``,
    keyed by (query, multi_query); a value that is an exception is raised."""
    fixture = tmp_path / "fixture.json"
    fixture.write_text(json.dumps({"queries": queries}))
    monkeypatch.setattr(emq, "_FIXTURE", fixture)
    monkeypatch.setenv("DATA_AGGREGATOR_MCP_LIVE", "1")
    monkeypatch.setenv("LLM_API_BASE", "https://llm.test/v1")

    async def fake_search_page(client, *, query, size, multi_query):
        assert size == 20
        answer = answers[(query, multi_query)]
        if isinstance(answer, BaseException):
            raise answer
        return answer

    monkeypatch.setattr(router, "search_page", fake_search_page)


def _mean(out: str) -> str:
    found = _MEAN.findall(out)
    assert len(found) == 1, out
    return found[0]


async def test_a_failed_expansion_is_reported_not_counted_as_a_zero_lift(
    monkeypatch, tmp_path, capsys
) -> None:
    """When the LLM expansion fails, search falls back to the single query and says so in
    ``errors['multi_query']``: the "on" run IS the "off" run. Counting that row as a
    measured lift of 0 pulled the mean toward zero and hid that multi-query never ran."""
    _arm(
        monkeypatch,
        tmp_path,
        [
            {"query": "works", "relevant": ["10.1/a", "10.1/b"]},
            {"query": "degraded", "relevant": ["10.1/c", "10.1/d"]},
        ],
        {
            ("works", False): _page(["10.1/a"]),
            ("works", True): _page(["10.1/a", "10.1/b"], expanded=True),
            ("degraded", False): _page(["10.1/c"]),
            ("degraded", True): _page(
                ["10.1/c"], errors={"multi_query": "multi-query expansion unavailable"}
            ),
        },
    )
    assert await emq.main() == 0
    out = capsys.readouterr().out
    # Positive control: the query multi-query did run on is measured and counted.
    assert re.search(r"0\.50\s+1\.00\s+\+0\.50\s+works", out), out
    # The degraded one is named, with the reason, and left out of the mean.
    degraded = next(line for line in out.splitlines() if "degraded" in line)
    assert "not measured" in degraded and "multi-query expansion unavailable" in degraded
    assert _mean(out) == "+0.500"
    assert "1 of 2 queries measured" in out


async def test_a_source_error_in_either_run_is_shown_on_its_row(
    monkeypatch, tmp_path, capsys
) -> None:
    """Multi-query sends up to four times the requests, so a source that rate-limits only
    the "on" run lowers its recall for a reason that is not multi-query. The harness
    dropped ``result.errors`` on the floor; the row now names the source that failed."""
    _arm(
        monkeypatch,
        tmp_path,
        [
            {"query": "clean", "relevant": ["10.1/a"]},
            {"query": "throttled", "relevant": ["10.1/b"]},
        ],
        {
            ("clean", False): _page(["10.1/a"]),
            ("clean", True): _page(["10.1/a"], expanded=True),
            ("throttled", False): _page(["10.1/b"]),
            ("throttled", True): _page([], errors={"dryad": "HTTP 429"}, expanded=True),
        },
    )
    assert await emq.main() == 0
    out = capsys.readouterr().out
    lines = out.splitlines()
    at = next(i for i, line in enumerate(lines) if line.endswith("throttled"))
    assert "dryad" in lines[at + 1] and "on" in lines[at + 1], out
    # The row is still measured (the error is a caveat, not a reason to drop it) ...
    assert _mean(out) == "-0.500"
    # ... and a row with no errors gets no note (positive control).
    clean = next(i for i, line in enumerate(lines) if line.endswith("clean"))
    assert "error" not in lines[clean + 1]


async def test_a_not_measured_row_still_shows_its_runs_source_errors(
    monkeypatch, tmp_path, capsys
) -> None:
    """A fallen-back run can carry source errors beside ``multi_query``; leaving the row
    out of the mean must not also drop them, or a rate-limited source reads as healthy.
    Control: a not-measured row whose runs reported nothing else gets no note."""
    _arm(
        monkeypatch,
        tmp_path,
        [
            {"query": "noisy", "relevant": ["10.1/a"]},
            {"query": "quiet", "relevant": ["10.1/b"]},
        ],
        {
            ("noisy", False): _page(["10.1/a"], errors={"zenodo": "HTTP 503"}),
            ("noisy", True): _page(
                ["10.1/a"], errors={"multi_query": "unavailable", "dryad": "HTTP 429"}
            ),
            ("quiet", False): _page(["10.1/b"]),
            ("quiet", True): _page(["10.1/b"], errors={"multi_query": "unavailable"}),
        },
    )
    assert await emq.main() == 0
    lines = capsys.readouterr().out.splitlines()
    noisy = next(i for i, line in enumerate(lines) if "noisy" in line)
    assert "not measured" in lines[noisy]
    assert "off=[zenodo]" in lines[noisy + 1] and "dryad" in lines[noisy + 1], lines
    quiet = next(i for i, line in enumerate(lines) if "quiet" in line)
    assert "not measured" in lines[quiet] and "errors" not in lines[quiet + 1], lines


async def test_one_query_that_raises_does_not_abort_the_rest(monkeypatch, tmp_path, capsys) -> None:
    """Every query is a separate live measurement; one that raises lost every row after
    it and the mean, because the exception left ``main``."""
    _arm(
        monkeypatch,
        tmp_path,
        [
            {"query": "boom", "relevant": ["10.1/a"]},
            {"query": "fine", "relevant": ["10.1/b"]},
        ],
        {
            ("boom", False): httpx.ConnectError("upstream unreachable"),
            ("fine", False): _page([]),
            ("fine", True): _page(["10.1/b"], expanded=True),
        },
    )
    assert await emq.main() == 0
    out = capsys.readouterr().out
    boom = next(line for line in out.splitlines() if line.endswith("boom") or "boom" in line)
    assert "ConnectError" in boom and "upstream unreachable" in boom
    assert re.search(r"0\.00\s+1\.00\s+\+1\.00\s+fine", out), out
    assert _mean(out) == "+1.000"
    assert "1 of 2 queries measured" in out


async def test_a_cancelled_run_still_stops_the_eval(monkeypatch, tmp_path) -> None:
    """Scoping a failure to its query must not swallow a cancel or a Ctrl-C."""
    _arm(
        monkeypatch,
        tmp_path,
        [{"query": "q", "relevant": ["10.1/a"]}],
        {("q", False): KeyboardInterrupt()},
    )
    with pytest.raises(KeyboardInterrupt):
        await emq.main()


@pytest.mark.parametrize(
    ("entry", "why"),
    [
        ({"query": "x", "relevant": []}, "relevant"),
        ({"query": "x", "relevant": "10.1/abc"}, "relevant"),
        ({"query": "x", "relevant": ["10.1/a", 7]}, "relevant"),
        ({"query": "x"}, "relevant"),
        ({"relevant": ["10.1/a"]}, "query"),
        ({"query": None, "relevant": ["10.1/a"]}, "query"),
        ({"query": "  ", "relevant": ["10.1/a"]}, "query"),
        (["x", ["10.1/a"]], "object"),
    ],
)
async def test_a_malformed_fixture_entry_is_reported_and_left_out(
    monkeypatch, tmp_path, capsys, entry, why
) -> None:
    """An entry with no labels has no recall to lift: it was scored 0 on both sides and
    counted as a measured 0 lift. A string ``relevant`` was iterated character by
    character; a missing key raised KeyError and aborted the run. Each is now a
    reported, unmeasured row, and the good entry beside it is still measured."""
    calls: list[str] = []
    _arm(
        monkeypatch,
        tmp_path,
        [entry, {"query": "good", "relevant": ["10.1/g"]}],
        {
            ("good", False): _page([]),
            ("good", True): _page(["10.1/g"], expanded=True),
        },
    )
    real = router.search_page

    async def recording(client, *, query, size, multi_query):
        calls.append(query)
        return await real(client, query=query, size=size, multi_query=multi_query)

    monkeypatch.setattr(router, "search_page", recording)
    assert await emq.main() == 0
    out = capsys.readouterr().out
    assert calls == ["good", "good"]  # the bad entry costs no live search
    bad = [line for line in out.splitlines() if "not measured" in line]
    assert len(bad) == 1 and why in bad[0], out
    assert _mean(out) == "+1.000"
    assert "1 of 2 queries measured" in out


async def test_no_measured_query_prints_no_mean(monkeypatch, tmp_path, capsys) -> None:
    """With nothing measured, ``+0.000`` read as "measured, no lift"."""
    _arm(monkeypatch, tmp_path, [], {})
    assert await emq.main() == 0
    out = capsys.readouterr().out
    assert _mean(out) == "n/a"
    assert "0 of 0 queries measured" in out


@pytest.mark.parametrize(
    ("env", "says"),
    [
        ({}, "DATA_AGGREGATOR_MCP_LIVE=1"),
        ({"DATA_AGGREGATOR_MCP_LIVE": "true"}, "DATA_AGGREGATOR_MCP_LIVE=1"),
        ({"DATA_AGGREGATOR_MCP_LIVE": "1"}, "LLM_API_BASE"),
        ({"DATA_AGGREGATOR_MCP_LIVE": "1", "LLM_API_BASE": ""}, "LLM_API_BASE"),
    ],
)
async def test_the_gate_skips_without_searching(monkeypatch, capsys, env, says) -> None:
    async def never(*a, **k):
        raise AssertionError("the gate let a search through")

    monkeypatch.setattr(router, "search_page", never)
    monkeypatch.delenv("DATA_AGGREGATOR_MCP_LIVE", raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    assert await emq.main() == 0
    out = capsys.readouterr().out
    assert out.startswith("SKIP:") and says in out


def test_the_script_runs_as_a_process_and_skips_without_the_live_flag() -> None:
    """Real execution: the script as the docs run it, as its own process. Without the
    live flag it must stop before any request (so this test cannot touch the network)."""
    env = {k: v for k, v in os.environ.items() if k not in ("DATA_AGGREGATOR_MCP_LIVE",)}
    run = subprocess.run(
        [sys.executable, str(_SCRIPT)], capture_output=True, text=True, env=env, check=False
    )
    assert run.returncode == 0, run.stderr
    assert run.stdout.startswith("SKIP: set DATA_AGGREGATOR_MCP_LIVE=1"), run.stdout


async def test_against_the_real_router_a_failed_expansion_is_caught(
    monkeypatch, tmp_path, capsys, httpx_mock
) -> None:
    """The fakes above encode a belief: a failed expansion shows as ``errors['multi_query']``
    with no ``query_expansion``. Here the real ``router.search_page``,
    ``query_understanding.expand`` and ``llm.complete_json`` run (Zenodo only, adapter
    faked), and only the LLM endpoint's HTTP answer is mocked, so the belief is checked
    against the code as it is, whatever its internal signatures become. Control: the same
    run with an LLM that answers is measured."""
    fixture = tmp_path / "fixture.json"
    fixture.write_text(json.dumps({"queries": [{"query": "maize", "relevant": ["10.5281/z.2"]}]}))
    monkeypatch.setattr(emq, "_FIXTURE", fixture)
    monkeypatch.setenv("DATA_AGGREGATOR_MCP_LIVE", "1")
    monkeypatch.setenv("LLM_API_BASE", "https://llm.test/v1")

    async def fake_zenodo_search(client, query, *, size=10, offset=0):
        hits = {"maize": "10.5281/z.1", "zea mays genome": "10.5281/z.2"}
        doi = hits.get(query)
        return (1, [_row(doi, id_=f"zenodo:{doi[-1]}")]) if doi and offset == 0 else (0, [])

    monkeypatch.setattr("data_aggregator_mcp.zenodo.search", fake_zenodo_search)
    real = router.search_page

    async def zenodo_only(client, **kw):
        return await real(client, sources=["zenodo"], **kw)

    monkeypatch.setattr(router, "search_page", zenodo_only)

    async def answers(content: dict) -> str:
        httpx_mock.add_response(
            method="POST",
            url="https://llm.test/v1/chat/completions",
            json={"choices": [{"message": {"content": json.dumps(content)}}]},
        )
        assert await emq.main() == 0
        return capsys.readouterr().out

    # An answer with no variants list: expand() fails soft, search falls back.
    out = await answers({"unexpected": 1})
    row = next(line for line in out.splitlines() if "maize" in line)
    assert "not measured" in row and "multi-query expansion unavailable" in row, out
    assert "no variants list" in row, out  # the LLM layer's reason reaches the row
    assert _mean(out) == "n/a"

    out = await answers({"variants": ["zea mays genome"]})
    assert re.search(r"0\.00\s+1\.00\s+\+1\.00\s+maize", out), out
    assert _mean(out) == "+1.000"


# ---------------------------------------------------------------------------
# Invariants of the two pure helpers
# ---------------------------------------------------------------------------

_ID = st.text(min_size=1, max_size=12)


@given(found=st.sets(_ID), relevant=st.lists(_ID, max_size=8))
def test_recall_is_a_fraction_of_the_distinct_labels(found, relevant) -> None:
    r = emq._recall_at_k({x.lower() for x in found}, relevant)
    assert 0.0 <= r <= 1.0
    labels = {x.lower() for x in relevant}
    if not labels:
        assert r == 0.0
    else:
        assert r * len(labels) == pytest.approx(round(r * len(labels)))


@given(found=st.sets(_ID), extra=st.sets(_ID), relevant=st.lists(_ID, max_size=8))
def test_recall_never_falls_when_more_is_found(found, extra, relevant) -> None:
    """The property the docstring leans on: more candidates can only add hits."""
    assert emq._recall_at_k(found | extra, relevant) >= emq._recall_at_k(found, relevant)


@given(relevant=st.lists(_ID, min_size=1, max_size=8), data=st.data())
def test_recall_ignores_label_case_order_and_repeats(relevant, data) -> None:
    found = {x.lower() for x in data.draw(st.sets(st.sampled_from(relevant)))}
    shuffled = data.draw(st.permutations(relevant))
    shouted = [x.upper() for x in shuffled] + shuffled[:2]
    base = emq._recall_at_k(found, relevant)
    # A label whose case does not round-trip (e.g. "ß".upper() == "SS") is a different
    # label once shouted; the claim is about case only, so compare on round-tripping ones.
    if all(x.upper().lower() == x.lower() for x in relevant):
        assert emq._recall_at_k(found, shouted) == base
    assert emq._recall_at_k(found, shuffled) == base
    assert emq._recall_at_k({x.lower() for x in relevant}, relevant) == 1.0


@given(
    rows=st.lists(
        # Empty strings too: an empty id or doi matches nothing and must not become "".
        st.tuples(st.text(max_size=12), st.one_of(st.none(), st.text(max_size=12))),
        max_size=10,
    )
)
def test_result_ids_are_every_id_and_doi_lowercased(rows) -> None:
    page = SearchResult(
        query="q",
        total=len(rows),
        count=len(rows),
        results=[DataResource(id=i, source="s", kind="dataset", title="t", doi=d) for i, d in rows],
    )
    want = {i.lower() for i, _ in rows if i} | {d.lower() for _, d in rows if d}
    assert "" not in emq._result_ids(page)
    assert emq._result_ids(page) == want


def test_result_ids_match_a_doi_regardless_of_case() -> None:
    page = _page(["10.5061/DRYAD.RQ560"])
    assert emq._recall_at_k(emq._result_ids(page), ["10.5061/dryad.rq560"]) == 1.0
    assert emq._recall_at_k(emq._result_ids(page), ["10.5061/dryad.other"]) == 0.0


def test_the_shipped_fixture_is_well_formed() -> None:
    """Every shipped entry passes the same check the harness applies, so none of the
    labelled set is silently dropped from the measurement."""
    queries = json.loads(emq._FIXTURE.read_text())["queries"]
    assert queries
    for entry in queries:
        query, relevant = emq._labels(entry)
        assert query == entry["query"] and relevant == entry["relevant"]


def test_labels_rejects_a_bad_entry_with_the_reason_and_keeps_a_good_one() -> None:
    assert emq._labels({"query": "q", "relevant": ["10.1/a"]}) == ("q", ["10.1/a"])
    with pytest.raises(ValueError, match="relevant"):
        emq._labels({"query": "q", "relevant": "10.1/a"})
