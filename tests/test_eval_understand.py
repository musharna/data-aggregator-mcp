"""scripts/eval_understand.py: the understand=true recall-lift eval.

The eval prints a mean lift that a reader takes as "what understanding did". These tests
pin the cases where a run measured nothing about understanding, or where something other
than understanding moved the number, and check the reader is told so instead of being
handed a zero (or a lift) that means something else.

No network: ``router.search_page`` is faked for the table logic, and one test drives the
real router and the real LLM client through ``httpx.MockTransport``.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from data_aggregator_mcp import _ratelimit, router, sources
from data_aggregator_mcp.models import DataResource, SearchResult

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import eval_understand  # noqa: E402

_FAST = settings(
    max_examples=150,
    derandomize=True,
    database=None,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)


def _rec(rid: str, doi: str | None = None) -> DataResource:
    return DataResource(id=rid, source=rid.split(":", 1)[0], kind="dataset", title="t", doi=doi)


def _page(
    *recs: DataResource, errors: dict[str, str] | None = None, cursor: str | None = None
) -> SearchResult:
    return SearchResult(
        query="q",
        total=len(recs),
        count=len(recs),
        results=list(recs),
        errors=errors or {},
        next_cursor=cursor,
    )


_UNAVAILABLE = {
    "understand": "query understanding unavailable (no LLM endpoint configured or rewrite failed)"
}


@pytest.fixture
def live(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATA_AGGREGATOR_MCP_LIVE", "1")
    monkeypatch.setenv("LLM_API_BASE", "http://llm.test/v1")


def _fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, queries: list[Any]) -> None:
    path = tmp_path / "fixture.json"
    path.write_text(json.dumps({"description": "test", "queries": queries}))
    monkeypatch.setattr(eval_understand, "_FIXTURE", path)


def _fake_search(
    monkeypatch: pytest.MonkeyPatch, pages: dict[tuple[str, Any], SearchResult]
) -> list[dict[str, Any]]:
    """Serve ``pages[(query, understand)]``, or ``pages[("cursor", c)]`` for a continuation;
    return the list of calls made."""
    calls: list[dict[str, Any]] = []

    async def search_page(client: httpx.AsyncClient, **kw: Any) -> SearchResult:
        calls.append(kw)
        if "cursor" in kw:
            assert set(kw) == {"cursor"}, "a continuation passes only the cursor"
            return pages[("cursor", kw["cursor"])]
        return pages[(kw["query"], kw["understand"])]

    monkeypatch.setattr(router, "search_page", search_page)
    return calls


# --- understanding unavailable -----------------------------------------------------------


@pytest.mark.usefixtures("live")
async def test_a_query_whose_understanding_failed_is_left_out_of_the_mean_not_counted_as_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """With the rewrite unavailable the router runs the raw query again and says so only in
    errors['understand']; the eval counted that as a measured lift of 0 and pulled the mean
    toward zero. q1 is measured (+1.00); q2's on run is the raw query again."""
    _fixture(
        tmp_path,
        monkeypatch,
        [
            {"query": "q1", "relevant": ["10.1/a", "10.1/b"]},
            {"query": "q2", "relevant": ["10.1/c"]},
        ],
    )
    hit_a, hit_b = _rec("zenodo:1", "10.1/A"), _rec("dryad:2", "10.1/b")
    calls = _fake_search(
        monkeypatch,
        {
            ("q1", False): _page(),
            ("q1", True): _page(hit_a, hit_b),
            ("q2", False): _page(),
            ("q2", True): _page(errors=_UNAVAILABLE),
        },
    )
    assert await eval_understand.main() == 0
    out = capsys.readouterr().out
    # Positive control: the measured query is printed and is the whole mean.
    assert "  0.00    1.00   +1.00  q1" in out
    assert "mean recall@20 lift (on - off): +1.000 over 1 of 2 queries" in out
    # The unmeasured one is named, with the router's reason, and carries no lift.
    assert "understanding unavailable" in out
    q2_row = next(line for line in out.splitlines() if line.endswith("  q2"))
    assert "n/a" in q2_row
    assert "+0.00" not in q2_row
    assert [(c["query"], c["understand"], c["size"]) for c in calls] == [
        ("q1", False, 20),
        ("q1", True, 20),
        ("q2", False, 20),
        ("q2", True, 20),
    ]


@pytest.mark.usefixtures("live")
async def test_when_no_query_was_measured_the_mean_is_not_printed_as_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _fixture(tmp_path, monkeypatch, [{"query": "q1", "relevant": ["10.1/a"]}])
    _fake_search(monkeypatch, {("q1", False): _page(), ("q1", True): _page(errors=_UNAVAILABLE)})
    assert await eval_understand.main() == 0
    out = capsys.readouterr().out
    assert "mean recall@20 lift (on - off): n/a (no query measured)" in out
    assert "+0.000" not in out


async def test_with_the_llm_endpoint_down_the_real_search_reports_understanding_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The real router and the real LLM client, every host refusing (400, not retried):
    the router swallows the failed rewrite (as it must, for the search path) and the eval
    must not. Positive control: the same run with the endpoint answering a rewrite is
    measured, and the upstream refusals are noted under its row."""
    monkeypatch.setenv("DATA_AGGREGATOR_MCP_LIVE", "1")
    monkeypatch.setenv("LLM_API_BASE", "http://llm.test/v1")
    _fixture(tmp_path, monkeypatch, [{"query": "single-cell liver", "relevant": ["10.1/a"]}])
    llm_hits: list[str] = []
    llm_up = False
    rewrite = {"keyword_core": "single-cell liver"}
    answer = {"choices": [{"message": {"content": json.dumps(rewrite)}}]}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "llm.test":
            llm_hits.append(request.url.path)
            if llm_up:
                return httpx.Response(200, json=answer)
        return httpx.Response(400, text="refused")

    real_client = httpx.AsyncClient

    def client(**kw: Any) -> httpx.AsyncClient:
        return real_client(transport=httpx.MockTransport(handler), **kw)

    async def unpaced(service: str, url: str) -> None:
        return None

    monkeypatch.setattr(eval_understand.httpx, "AsyncClient", client)
    # Pacing is not under test: four fan-outs exceed Zenodo's burst and wait ~20 s.
    monkeypatch.setattr(_ratelimit, "acquire", unpaced)
    assert await eval_understand.main() == 0
    out = capsys.readouterr().out
    assert llm_hits, "the rewrite was never attempted against the configured endpoint"
    assert set(llm_hits) == {"/v1/chat/completions"}
    assert "understanding unavailable" in out
    assert "n/a (no query measured)" in out
    assert "+0.000" not in out

    llm_up = True
    assert await eval_understand.main() == 0
    out = capsys.readouterr().out
    assert "  0.00    0.00   +0.00  single-cell liver" in out
    assert "sources failed: off " in out
    assert "zenodo" in out
    assert "+0.000 over 1 of 1 query" in out
    assert "understanding unavailable" not in out


# --- a page cut short by the router's character budget ---------------------------------


_PAGE_SIZE = {"page_size": "12 of the 20 hits asked for fit in one tool result"}


@pytest.mark.usefixtures("live")
async def test_a_page_cut_short_is_followed_to_the_twentieth_row_and_no_further(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The router stops a page at ~38,000 characters of hits and says next_cursor holds the
    rest, so 20 long hits come back as 12. The eval scored recall over those 12 and called
    it recall@20. Here the off run's anchor is its 20th row, on the second page; the other
    anchor is its 21st and must not count."""
    _fixture(tmp_path, monkeypatch, [{"query": "q1", "relevant": ["10.1/a", "10.1/b"]}])
    filler = [_rec(f"zenodo:{i}") for i in range(12)]
    page2 = [_rec(f"dryad:{i}") for i in range(7)] + [
        _rec("osf:a", "10.1/a"),
        _rec("osf:b", "10.1/b"),
    ]
    calls = _fake_search(
        monkeypatch,
        {
            ("q1", False): _page(*filler, errors=_PAGE_SIZE, cursor="c-off"),
            ("cursor", "c-off"): _page(*page2, cursor="c-off-2"),
            ("q1", True): _page(_rec("osf:a", "10.1/a"), _rec("osf:b", "10.1/b")),
        },
    )
    assert await eval_understand.main() == 0
    out = capsys.readouterr().out
    assert "  0.50    1.00   +0.50  q1" in out
    assert [c.get("cursor") for c in calls] == [None, "c-off", None]
    # The budget note is not a failed source.
    assert "sources failed" not in out


async def test_the_real_router_s_cut_page_is_continued_by_its_own_cursor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The real router and its real cursor, one source of hits the size real Zenodo hits
    reach (``test_search_page_budget._big``) and a character budget 12 of them fill (the
    real one fits ~20, and is cut by longer ones): the anchor at rank 20 is on the second
    page and the one at rank 21 is not in the top 20. Before the cursor was followed the
    off and on runs both scored 0.00."""
    from tests.test_search_page_budget import _adapter, _big

    monkeypatch.setenv("DATA_AGGREGATOR_MCP_LIVE", "1")
    monkeypatch.setenv("LLM_API_BASE", "http://llm.test/v1")
    hits = [_big(i) for i in range(1, 26)]
    hits[19] = hits[19].model_copy(update={"doi": "10.1/rank20"})
    hits[20] = hits[20].model_copy(update={"doi": "10.1/rank21"})
    monkeypatch.setattr(router, "_ADAPTERS", {"zenodo": _adapter(hits)})
    budget = sum(router._hit_chars(h) for h in hits[:12])
    monkeypatch.setattr(router, "SEARCH_PAGE_CHARS", budget)
    _fixture(tmp_path, monkeypatch, [{"query": "q", "relevant": ["10.1/rank20", "10.1/rank21"]}])
    answer = {"choices": [{"message": {"content": json.dumps({"keyword_core": "q"})}}]}
    real_client = httpx.AsyncClient

    def client(**kw: Any) -> httpx.AsyncClient:
        llm = httpx.MockTransport(lambda request: httpx.Response(200, json=answer))
        return real_client(transport=llm, **kw)

    monkeypatch.setattr(eval_understand.httpx, "AsyncClient", client)
    first = await router.search_page(real_client(), query="q", size=20)
    assert "page_size" in first.errors and first.next_cursor, "the page was not cut"
    assert len(first.results) == 12
    assert await eval_understand.main() == 0
    out = capsys.readouterr().out
    assert "  0.50    0.50   +0.00  q" in out
    assert "+0.000 over 1 of 1 query" in out


@pytest.mark.usefixtures("live")
async def test_a_cursor_that_never_fills_the_page_is_followed_a_bounded_number_of_times(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _fixture(tmp_path, monkeypatch, [{"query": "q1", "relevant": ["10.1/a"]}])
    calls = _fake_search(
        monkeypatch,
        {
            ("q1", False): _page(cursor="again"),
            ("cursor", "again"): _page(cursor="again"),
            ("q1", True): _page(_rec("osf:a", "10.1/a")),
        },
    )
    assert await eval_understand.main() == 0
    assert "  0.00    1.00   +1.00  q1" in capsys.readouterr().out
    assert sum(1 for c in calls if c.get("cursor") == "again") == eval_understand._MAX_PAGES - 1


# --- malformed fixture entries -------------------------------------------------------------


@pytest.mark.usefixtures("live")
async def test_a_malformed_fixture_entry_is_reported_and_the_rest_still_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A missing key raised KeyError and lost every row after it; a null query raised the
    router's ValidationError. Each is now named by its position and the valid entry runs."""
    _fixture(
        tmp_path,
        monkeypatch,
        [
            {"query": "no relevant"},
            {"query": None, "relevant": ["10.1/a"]},
            {"query": "good", "relevant": ["10.1/a"]},
            "not an object",
        ],
    )
    calls = _fake_search(
        monkeypatch,
        {("good", False): _page(), ("good", True): _page(_rec("zenodo:1", "10.1/a"))},
    )
    assert await eval_understand.main() == 1
    out = capsys.readouterr().out
    assert "fixture entry 1: 'relevant'" in out
    assert "fixture entry 2: 'query'" in out
    assert "fixture entry 4: not an object" in out
    # Positive control: the valid entry ran and is the whole mean.
    assert "  0.00    1.00   +1.00  good" in out
    assert "+1.000 over 1 of 4 queries" in out
    assert [c["query"] for c in calls] == ["good", "good"]


@pytest.mark.usefixtures("live")
async def test_a_relevant_string_is_refused_not_read_as_its_characters(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``"relevant": "10.1/x"`` was iterated character by character: the recall was the
    share of the characters {1, 0, ., /, x} found as whole ids, and exited 0."""
    _fixture(tmp_path, monkeypatch, [{"query": "q1", "relevant": "10.1/x"}])
    # Every character of the string is a result id, so the old code printed recall 1.00.
    chars = [_rec(c) for c in "10./x"]
    calls = _fake_search(monkeypatch, {("q1", False): _page(), ("q1", True): _page(*chars)})
    assert await eval_understand.main() == 1
    out = capsys.readouterr().out
    assert "fixture entry 1: 'relevant' must be a non-empty list of id strings" in out
    assert "1.00" not in out
    assert calls == []


def test_the_shipped_fixture_has_no_malformed_entry() -> None:
    """Positive control on the real file: every entry the eval ships passes the check."""
    queries = json.loads(eval_understand._FIXTURE.read_text())["queries"]
    assert queries
    assert [eval_understand._entry_problem(q) for q in queries] == [None] * len(queries)


@pytest.mark.parametrize(
    ("entry", "problem"),
    [
        ({"query": "q", "relevant": ["10.1/a"]}, None),
        ({"query": "q", "relevant": ["10.1/a", "ZENODO:1"]}, None),
        ([], "not an object"),
        (None, "not an object"),
        ({"relevant": ["10.1/a"]}, "'query' must be a non-empty string"),
        ({"query": "", "relevant": ["10.1/a"]}, "'query' must be a non-empty string"),
        ({"query": "   ", "relevant": ["10.1/a"]}, "'query' must be a non-empty string"),
        ({"query": 3, "relevant": ["10.1/a"]}, "'query' must be a non-empty string"),
        ({"query": "q"}, "'relevant' must be a non-empty list of id strings"),
        ({"query": "q", "relevant": []}, "'relevant' must be a non-empty list of id strings"),
        ({"query": "q", "relevant": "10.1/a"}, "'relevant' must be a non-empty list of id strings"),
        ({"query": "q", "relevant": [None]}, "'relevant' must be a non-empty list of id strings"),
        ({"query": "q", "relevant": [""]}, "'relevant' must be a non-empty list of id strings"),
        (
            {"query": "q", "relevant": [" 10.1/a"]},
            "'relevant' id ' 10.1/a' has surrounding whitespace and can never match",
        ),
    ],
)
def test_entry_problem_table(entry: object, problem: str | None) -> None:
    assert eval_understand._entry_problem(entry) == problem


# --- sources that failed in a run ----------------------------------------------------------


@pytest.mark.usefixtures("live")
async def test_a_source_that_failed_in_one_run_is_noted_beside_the_lift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Zenodo timed out in the off run only, so the on run's +1.00 may be the outage, not
    understanding; nothing said so. The lift stays in the mean (a rewrite that trips a
    source's parser is understanding's own effect) but the row is marked."""
    _fixture(
        tmp_path,
        monkeypatch,
        [
            {"query": "q1", "relevant": ["10.1/a"]},
            {"query": "q2", "relevant": ["10.1/b"]},
        ],
    )
    _fake_search(
        monkeypatch,
        {
            ("q1", False): _page(errors={"zenodo/title": "timeout", "total": "advisory"}),
            ("q1", True): _page(_rec("zenodo:1", "10.1/a"), errors={"total": "advisory"}),
            ("q2", False): _page(_rec("dryad:1", "10.1/b")),
            ("q2", True): _page(_rec("dryad:1", "10.1/b")),
        },
    )
    assert await eval_understand.main() == 0
    out = capsys.readouterr().out
    lines = out.splitlines()
    q1 = lines.index("  0.00    1.00   +1.00  q1")
    assert lines[q1 + 1].strip() == "sources failed: off zenodo/title; on none"
    # Positive control: a query with no failed source carries no note.
    q2 = lines.index("  1.00    1.00   +0.00  q2")
    assert "sources failed" not in lines[q2 + 1]
    assert "+0.500 over 2 of 2 queries" in out
    assert "1 query ran with a failed source (marked above)" in out


def test_failed_sources_reads_only_source_keys() -> None:
    page = _page(
        errors={
            "zenodo": "x",
            "omics/geo/plurals": "x",
            "literature/pubmed": "x",
            "understand": "x",
            "unbalanced": "x",
            "total": "x",
            "all_words": "x",
            "semantic": "x",
            "sources": "x",
        }
    )
    assert eval_understand._failed_sources(page) == (
        "literature/pubmed",
        "omics/geo/plurals",
        "zenodo",
    )
    assert eval_understand._failed_sources(_page()) == ()


# --- gating ---------------------------------------------------------------------------------


@pytest.mark.parametrize("live_value", [None, "0", "true", ""])
async def test_without_live_the_eval_skips_and_searches_nothing(
    live_value: str | None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    if live_value is None:
        monkeypatch.delenv("DATA_AGGREGATOR_MCP_LIVE", raising=False)
    else:
        monkeypatch.setenv("DATA_AGGREGATOR_MCP_LIVE", live_value)
    monkeypatch.setenv("LLM_API_BASE", "http://llm.test/v1")
    calls = _fake_search(monkeypatch, {})
    assert await eval_understand.main() == 0
    assert capsys.readouterr().out.startswith("SKIP: set DATA_AGGREGATOR_MCP_LIVE=1")
    assert calls == []


async def test_without_an_llm_endpoint_the_eval_skips_and_searches_nothing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("DATA_AGGREGATOR_MCP_LIVE", "1")
    calls = _fake_search(monkeypatch, {})
    assert await eval_understand.main() == 0
    assert capsys.readouterr().out.startswith("SKIP: set LLM_API_BASE")
    assert calls == []


# --- properties ---------------------------------------------------------------------------

_id = st.text(alphabet="abcdefXYZ0123456789./:-", min_size=1, max_size=8)


@_FAST
@given(found=st.sets(_id, max_size=8), relevant=st.lists(_id, min_size=1, max_size=8))
def test_recall_is_the_share_of_distinct_relevant_ids_found(
    found: set[str], relevant: list[str]
) -> None:
    found_l = {x.lower() for x in found}
    r = eval_understand._recall_at_k(found_l, relevant)
    distinct = {x.lower() for x in relevant}
    assert 0.0 <= r <= 1.0
    assert r == len(distinct & found_l) / len(distinct)
    assert (r == 1.0) == distinct.issubset(found_l)
    # Case and repetition in the labels do not move it.
    assert eval_understand._recall_at_k(found_l, [x.upper() for x in relevant] * 2) == r
    # More found never lowers it.
    assert eval_understand._recall_at_k(found_l | {relevant[0].lower()}, relevant) >= r


def test_recall_of_no_labels_is_zero() -> None:
    assert eval_understand._recall_at_k({"a"}, []) == 0.0


def test_a_row_with_an_empty_id_contributes_only_its_doi() -> None:
    row = DataResource(id="", source="s", kind="dataset", title="t", doi="10.1/X")
    assert eval_understand._result_ids(_page(row)) == {"10.1/x"}
    assert "" not in eval_understand._result_ids(_page(row))


def test_the_script_run_as_a_program_skips_without_live() -> None:
    """The real entry point, in its own process: ``python scripts/eval_understand.py``."""
    env = {k: v for k, v in os.environ.items() if k != "DATA_AGGREGATOR_MCP_LIVE"}
    done = subprocess.run(
        [sys.executable, str(SCRIPTS / "eval_understand.py")],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.startswith("SKIP: set DATA_AGGREGATOR_MCP_LIVE=1")


@_FAST
@given(
    rows=st.lists(st.tuples(_id, st.one_of(st.none(), _id)), max_size=6),
)
def test_result_ids_are_every_id_and_doi_lowercased(rows: list[tuple[str, str | None]]) -> None:
    page = _page(*(_rec(f"zenodo:{rid}", doi) for rid, doi in rows))
    got = eval_understand._result_ids(page)
    want = {f"zenodo:{rid}".lower() for rid, _ in rows} | {d.lower() for _, d in rows if d}
    assert got == want


@_FAST
@given(
    keys=st.lists(
        st.one_of(
            st.sampled_from(sorted(sources.ADAPTERS)),
            st.builds(lambda a, b: f"{a}/{b}", st.sampled_from(sorted(sources.ADAPTERS)), _id),
            st.sampled_from(["understand", "unbalanced", "total", "all_words", "filters"]),
        ),
        max_size=10,
    )
)
def test_failed_sources_are_the_sorted_source_keys(keys: list[str]) -> None:
    got = eval_understand._failed_sources(_page(errors={k: "x" for k in keys}))
    assert list(got) == sorted(got)
    assert set(got) == {k for k in keys if k.split("/", 1)[0] in sources.ADAPTERS}
