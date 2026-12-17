"""Documentation drift: what README.md, docs/ and the model-visible tool descriptions
say, run against the code that serves it.

Each test reads the claim out of the document it audits (so an edit to the prose
is seen) and drives the code path that claim describes, with no live network.
A claim the code does not keep is a strict xfail naming the line that states it.
"""

from __future__ import annotations

import base64
import json
import logging
import re
import subprocess
import sys
import tomllib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, unquote, urlsplit

import httpx
import pytest
from mcp import MCPError, types

from data_aggregator_mcp import (
    _cache,
    _ratelimit,
    datagov,
    dataverse,
    embeddings,
    fetch,
    fetch_gate,
    health,
    idconv,
    license_compat,
    llm,
    operate,
    resources,
    router,
    server,
    sources,
    taxonomy,
    tool_specs,
)
from data_aggregator_mcp.errors import (
    FetchNotSupportedError,
    UpstreamUnavailableError,
    ValidationError,
)
from data_aggregator_mcp.models import DataResource, FileEntry
from data_aggregator_mcp.query_understanding import ParsedRewrite

_ROOT = Path(__file__).resolve().parents[1]
_README = (_ROOT / "README.md").read_text()
_REFERENCE = (_ROOT / "docs" / "reference.md").read_text()
_SOURCES_MD = (_ROOT / "docs" / "sources.md").read_text()
_CONTRIBUTING = (_ROOT / "CONTRIBUTING.md").read_text()


def _flat(text: str) -> str:
    """Prose with its line wrapping undone, so a claim split over two lines is one string."""
    return re.sub(r"\s+", " ", text)


def _tool(name: str) -> types.Tool:
    return next(t for t in tool_specs.TOOLS if t.name == name)


async def _acall(name: str, arguments: dict) -> types.CallToolResult:
    """The wire path a client takes: schema validation, dispatch, error wrapping."""
    params = types.CallToolRequestParams(name=name, arguments=arguments)
    return await server._call_tool(None, params)


# --------------------------------------------------------------------------------------
# README: install commands and one-click links
# --------------------------------------------------------------------------------------

_SERVER_CONFIG = {"command": "uvx", "args": ["data-aggregator-mcp"]}


def test_readme_one_click_install_links_launch_the_published_server() -> None:
    """The VS Code link carries the config URL-encoded, the Cursor link base64-encoded;
    both must decode to the same `uvx data-aggregator-mcp` the README tells everyone else
    to run, under the server name the CLI line registers."""
    vscode = re.search(r"\((https://insiders\.vscode\.dev/redirect/mcp/install\?[^)]+)\)", _README)
    cursor = re.search(r"\((https://cursor\.com/install-mcp\?[^)]+)\)", _README)
    assert vscode is not None and cursor is not None
    vs_q = parse_qs(urlsplit(vscode.group(1)).query)
    cu_q = parse_qs(urlsplit(cursor.group(1)).query)
    assert vs_q["name"] == ["data-aggregator"]
    assert cu_q["name"] == ["data-aggregator"]
    assert json.loads(vs_q["config"][0]) == _SERVER_CONFIG
    assert json.loads(base64.b64decode(cu_q["config"][0])) == _SERVER_CONFIG
    # The CLI line, the Desktop JSON and the repo's own .mcp.json say the same thing.
    assert "claude mcp add data-aggregator -- uvx data-aggregator-mcp" in _README
    assert "claude mcp add data-aggregator -- uvx data-aggregator-mcp" in _CONTRIBUTING
    desktop = json.loads(re.search(r"```json\n(.*?)```", _README, re.DOTALL).group(1))
    entry = desktop["mcpServers"]["data-aggregator"]
    assert {k: entry[k] for k in ("command", "args")} == _SERVER_CONFIG
    assert entry["env"] == {"NCBI_API_KEY": "your-optional-key"}
    assert json.loads((_ROOT / ".mcp.json").read_text()) == {
        "mcpServers": {"data-aggregator": _SERVER_CONFIG}
    }
    # Negative control: a link whose config named another command would not decode equal.
    assert json.loads(base64.b64decode(base64.b64encode(b'{"command":"npx"}'))) != _SERVER_CONFIG


def test_readme_console_script_and_operate_extra_exist_in_the_package() -> None:
    """`data-aggregator-mcp` (pip), `python -m data_aggregator_mcp` and the `[operate]`
    extra are all named in the README; each must be something pyproject ships."""
    project = tomllib.loads((_ROOT / "pyproject.toml").read_text())["project"]
    assert project["name"] == "data-aggregator-mcp"
    assert project["scripts"] == {"data-aggregator-mcp": "data_aggregator_mcp.server:main"}
    assert 'pip install "data-aggregator-mcp[operate]"' in _README
    assert 'pip install "data-aggregator-mcp[operate]"' in _REFERENCE
    deps = {
        re.split(r"[<>=\[ ]", d, maxsplit=1)[0] for d in project["optional-dependencies"]["operate"]
    }
    # What operate's own refusal says the extra adds.
    assert {"duckdb", "pyarrow", "fsspec"} <= deps
    assert "duckdb + pyarrow + fsspec" in operate.MISSING_EXTRA_MSG
    assert "nonexistent-extra" not in project["optional-dependencies"]  # control


def test_python_dash_m_runs_the_same_cli_as_the_console_script() -> None:
    """README: `data-aggregator-mcp  # or: python -m data_aggregator_mcp`. Real process."""
    ok = subprocess.run(
        [sys.executable, "-m", "data_aggregator_mcp", "--help"],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert ok.returncode == 0, ok.stderr
    assert ok.stdout.startswith("usage: data-aggregator-mcp ")
    bad = subprocess.run(
        [sys.executable, "-m", "data_aggregator_mcp", "--transport", "carrier-pigeon"],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert bad.returncode == 2
    # Python 3.12 started quoting the choices; either spelling names the same two.
    assert re.search(
        r"invalid choice: 'carrier-pigeon' \(choose from '?stdio'?, '?http'?\)", bad.stderr
    )


# --------------------------------------------------------------------------------------
# README / reference: what resolve(use=...) answers
# --------------------------------------------------------------------------------------


def test_readme_license_compat_example_is_the_verdict_check_returns() -> None:
    """README shows resolve("hf:scikit-learn/iris", use="ml-training") -> ALLOW with a quoted
    reason. HuggingFace states a licence as its lower-case tag; the reason must be the
    README's text word for word."""
    block = re.search(
        r'resolve\("hf:scikit-learn/iris", use="ml-training"\)\n(.*?)```', _README, re.DOTALL
    )
    assert block is not None
    shown = re.search(r'(ALLOW|REVIEW|DENY): "(.*?)"', _flat(block.group(1)))
    assert shown is not None
    got = license_compat.check("cc0-1.0", "ml-training")
    assert (got.verdict, got.reason) == (shown.group(1), shown.group(2))
    assert got.spdx_id == "CC0-1.0"
    # Negative control in the same harness: a NonCommercial licence is refused for it.
    denied = license_compat.check("CC-BY-NC-4.0", "ml-training")
    assert denied.verdict == "DENY"


def test_reference_use_intents_and_review_default() -> None:
    """reference.md: intents `commercial` / `redistribute` / `modify` / `ml-training`; an
    absent/unrecognized licence yields REVIEW. The tool description: unknown intent is an error."""
    m = re.search(r"intended use \((`[^)]*`)\)", _flat(_REFERENCE))
    documented = re.findall(r"`([a-z-]+)`", m.group(1))
    assert documented == ["commercial", "redistribute", "modify", "ml-training"]
    for use in documented:
        assert license_compat.check("CC0-1.0", use).verdict == "ALLOW"  # positive control
        assert license_compat.check(None, use).verdict == "REVIEW"
        assert license_compat.check("not-a-licence", use).verdict == "REVIEW"
    with pytest.raises(
        ValueError,
        match="unknown use intent 'sell'; supported: commercial, ml-training, modify, redistribute",
    ):
        license_compat.check("CC0-1.0", "sell")


# --------------------------------------------------------------------------------------
# reference.md: tool signatures, defaults, ranges
# --------------------------------------------------------------------------------------


def _documented_signatures() -> dict[str, tuple[list[str], list[str]]]:
    """`### \\`name(a, b?, ...)\\`` headings -> (required, optional) parameter names."""
    out = {}
    for name, params in re.findall(r"^### `([a-z_]+)\(([^)]*)\)`", _REFERENCE, re.MULTILINE):
        names = [p.strip() for p in params.split(",") if p.strip()]
        out[name] = (
            [p for p in names if not p.endswith("?")],
            [p[:-1] for p in names if p.endswith("?")],
        )
    return out


def test_reference_signatures_are_the_tool_input_schemas() -> None:
    sigs = _documented_signatures()
    assert sorted(sigs) == sorted(t.name for t in tool_specs.TOOLS)
    assert len(sigs) == 6  # "the same six tools"
    for t in tool_specs.TOOLS:
        required, optional = sigs[t.name]
        schema = t.input_schema
        assert sorted(required) == sorted(schema.get("required", [])), t.name
        assert sorted(required + optional) == sorted(schema["properties"]), t.name
        assert schema["additionalProperties"] is False


async def test_search_documented_ranges_and_enums_are_enforced_on_the_wire(monkeypatch) -> None:
    """reference.md: `size` 1–50; `kind` one of five (an `other` record matches no filter);
    `rank` relevance (default) or semantic; `relate` takes 2–10 ids."""
    flat = _flat(_REFERENCE)
    lo, hi = map(int, re.search(r"`size` — max results \((\d+)–(\d+)\)", flat).groups())
    kinds = re.findall(r"`([a-z_]+)`", re.search(r"`kind` — keep only (.*?)\.", flat).group(1))
    schema = _tool("search").input_schema["properties"]
    assert (schema["size"]["minimum"], schema["size"]["maximum"]) == (lo, hi) == (1, 50)
    assert schema["size"]["default"] == 10
    assert schema["kind"]["enum"] == kinds
    assert schema["rank"]["enum"] == ["relevance", "semantic"]
    assert schema["rank"]["default"] == "relevance"
    assert kinds == sorted(router._VALID_KINDS, key=kinds.index)
    assert set(kinds) == router._VALID_KINDS

    # On the wire: out-of-range and undocumented values are refused before any I/O...
    for bad in (
        {"query": "x", "size": hi + 1},
        {"query": "x", "size": lo - 1},
        {"query": "x", "kind": "other"},
    ):
        res = await _acall("search", bad)
        assert res.is_error, bad
        assert res.content[0].text.startswith("Input validation error: "), bad
    lo_rel, hi_rel = map(int, re.search(r"Given (\d+)–(\d+) resource ids", flat).groups())
    for n in (lo_rel - 1, hi_rel + 1):
        res = await _acall("relate", {"ids": [f"zenodo:{i}" for i in range(1, n + 1)]})
        assert res.is_error and res.content[0].text.startswith("Input validation error: "), n
    # ...and the bounds themselves pass the schema (positive control, no dispatch needed).
    import jsonschema

    for ok in ({"query": "x", "size": hi}, {"query": "x", "size": lo, "kind": kinds[-1]}):
        jsonschema.validate(ok, _tool("search").input_schema)
    jsonschema.validate({"ids": ["a:1"] * hi_rel}, _tool("relate").input_schema)


def test_operate_head_default_rows_is_the_documented_twenty() -> None:
    m = re.search(r"`head` — the first `n` rows \(default (\d+)\)", _REFERENCE)
    n = int(m.group(1))
    assert n == 20
    assert n == operate.DEFAULT_ROWS
    assert _tool("operate").input_schema["properties"]["n"]["default"] == n
    assert list(operate.OPERATE_MODES) == re.findall(
        r"^- `(schema|preview|head|sql|peek)` —", _REFERENCE, re.MULTILINE
    )
    assert _tool("operate").input_schema["properties"]["op"]["enum"] == list(operate.OPERATE_MODES)


def _two_csv(name: str) -> FileEntry:
    return FileEntry(name=name, url=f"https://data.example.org/{name}", source="zenodo")


@pytest.mark.xfail(
    strict=True,
    reason="docs/reference.md:182 says operate's `file` defaults to the first tabular file; "
    "operate._select_file refuses a record with several",
)
def test_operate_file_defaults_to_the_first_tabular_file_as_documented() -> None:
    flat = _flat(_REFERENCE)
    assert "(defaults to the first tabular file on the resolved record)" in flat
    readme_txt = FileEntry(
        name="README.txt", url="https://data.example.org/README.txt", source="zenodo"
    )
    first, second = _two_csv("a.csv"), _two_csv("b.parquet")
    # Positive control: one operable file among others is chosen; an explicit name wins.
    assert operate._select_file([readme_txt, first], None) is first
    assert operate._select_file([first, second], "b.parquet") is second
    # The documented default with two tabular files: the first one.
    assert operate._select_file([readme_txt, first, second], None) is first


async def test_operate_without_the_extra_names_the_install_and_spares_the_other_tools(
    monkeypatch,
) -> None:
    """reference.md: without `[operate]`, `operate` returns a clear install-the-extra
    message and the other five tools are unaffected."""
    monkeypatch.setattr(operate, "OPERATE_AVAILABLE", False)
    res = await _acall("operate", {"op": "schema", "id": "zenodo:1254563"})
    assert res.is_error
    assert res.content[0].text == (
        "[OperateNotSupportedError] operate-on-data needs the optional extra: install `data-aggregator-mcp[operate]` "
        "(adds duckdb + pyarrow + fsspec)."
    )
    other = await _acall("list_sources", {})
    assert not other.is_error
    assert len(other.structured_content["sources"]) == len(sources.SOURCES)


# --------------------------------------------------------------------------------------
# Model-visible tool descriptions against the code
# --------------------------------------------------------------------------------------


def test_search_sources_parameter_lists_every_registered_source_once() -> None:
    desc = _tool("search").input_schema["properties"]["sources"]["description"]
    listed = re.search(r"Available: ([a-z, ]+)\.", desc).group(1).split(", ")
    assert len(listed) == len(set(listed))
    assert sorted(listed) == sorted(s.name for s in sources.SOURCES)
    assert len(listed) == 23
    # Every alias the text names selects exactly the sources the router selects for it.
    for alias, names in sources.ALIASES.items():
        assert f"{alias} -> {' + '.join(names)}" in desc
        assert list(router._select([alias], {})) == list(names)


_DISPLAY = {
    "DataCite": "datacite",
    "OmicsDI": "omicsdi",
    "NCBI omics": "omics",
    "CELLxGENE": "cellxgene",
    "the Metabolomics Workbench": "mwb",
    "the Workbench": "mwb",
    "MassIVE": "massive",
    "Kaggle": "kaggle",
    "OSF": "osf",
    "NeuroVault": "neurovault",
}


def _named(listing: str) -> set[str]:
    """'A, B (x, y), C and D' -> registry names, refusing any name it cannot map."""
    listing = re.sub(r"\([^)]*\)", "", listing)
    parts = [p.strip() for p in re.split(r",| and ", listing) if p.strip()]
    return {_DISPLAY[p] for p in parts}


def _adapters_with(flag: str) -> set[str]:
    return {n for n, mod in sources.ADAPTERS.items() if getattr(mod, flag, False)}


def test_every_word_and_some_words_sources_are_the_ones_the_adapters_declare() -> None:
    """reference.md#every-word-sources and the search description both list which sources
    need every query word, which are also searched for some of the words, and which keep
    queries short; each list must be the set of adapters flagged for it."""
    section = _REFERENCE.split("#### Every-word sources\n")[1].split("\n### ")[0]
    lead, *bullets = (_flat(b) for b in re.split(r"\n- ", section))
    every_ref = re.fullmatch(r" ?(.*?) return only records holding every word.*", lead)
    fill_ref = next(
        re.match(r"(.*?) are also searched for records holding only some", b)
        for b in bullets
        if " are also searched" in b
    )
    short_ref = next(
        re.match(r"(.*?) have no some-words search", b) for b in bullets if "no some-words" in b
    )
    ref = _flat(section)
    desc = _flat(_tool("search").description)
    every_desc = re.search(r"\. ([A-Z][^.]*?) match only records holding every query word", desc)
    fill_desc = re.search(r"shows\. (.*?) are also searched for records holding only some", desc)
    short_desc = re.search(r"keep queries to (.*?) short", desc)

    every = _adapters_with("REQUIRES_EVERY_WORD")
    fill = _adapters_with("ANY_WORD_FILL")
    assert every == {
        "datacite",
        "omicsdi",
        "omics",
        "cellxgene",
        "mwb",
        "massive",
        "kaggle",
        "osf",
        "neurovault",
    }
    assert fill == {"datacite", "omicsdi", "cellxgene", "mwb", "massive"}
    assert fill <= every
    assert _named(every_ref.group(1)) == _named(every_desc.group(1)) == every
    assert _named(fill_ref.group(1)) == _named(fill_desc.group(1)) == fill
    assert _named(short_ref.group(1)) == _named(short_desc.group(1)) == every - fill
    # "MassIVE ... reads the rows of its 2 rarest words."
    from data_aggregator_mcp import massive

    assert f"reads the rows of its {massive._FILL_WORDS} rarest words" in ref
    with pytest.raises(KeyError):  # the parser refuses a name it does not know (control)
        _named("DataCite and Figshare")


async def test_a_source_past_the_documented_deadline_is_named_no_answer_within_20_s(
    monkeypatch,
) -> None:
    """reference.md: a source that has not answered within 20 s is in `errors`
    ("no answer within 20 s")."""
    stated = re.search(r'\("no answer within (\d+) s"\)', _flat(_REFERENCE))
    seconds = int(stated.group(1))

    async def answers() -> str:
        return "page"

    # Positive control: an answering stream passes through the real deadline.
    assert await router._by_deadline(answers()) == "page"

    seen = {}

    async def times_out(call, timeout):
        seen["timeout"] = timeout
        call.close()
        raise TimeoutError

    monkeypatch.setattr(router, "asyncio", SimpleNamespace(wait_for=times_out))
    with pytest.raises(UpstreamUnavailableError) as exc:
        await router._by_deadline(answers())
    assert seen["timeout"] == seconds == 20
    assert str(exc.value) == f"[UpstreamUnavailableError] no answer within {seconds} s"
    assert exc.value.down is True


@pytest.mark.xfail(
    strict=True,
    reason="tool_specs.py:228 tells the model understand=true applies LLM-extracted "
    "organism/…/kind as params; router.search_page only echoes them (as reference.md says)",
)
async def test_understand_description_matches_what_search_applies(monkeypatch) -> None:
    desc = _tool("search").input_schema["properties"]["understand"]["description"]
    assert "rewritten into a keyword core + structured params" in desc
    monkeypatch.setattr(
        router.query_understanding_mod,
        "rewrite",
        AsyncMock(
            return_value=ParsedRewrite(
                keyword_core="maize rna decay", organism="Zea mays", kind="dataset"
            )
        ),
    )
    monkeypatch.setattr(
        taxonomy,
        "resolve_taxon",
        AsyncMock(
            return_value=taxonomy.TaxonInfo(
                taxid=4577, canonical_name="Zea mays", synonyms=("maize",), is_plant=True
            )
        ),
    )
    sent: list[str] = []

    async def zenodo_search(client, query, *, size=10, offset=0):
        sent.append(query)
        return 0, []

    monkeypatch.setattr("data_aggregator_mcp.zenodo.search", zenodo_search)
    async with httpx.AsyncClient() as client:
        result = await router.search_page(
            client,
            query="where can I find maize rna decay data",
            sources=["zenodo"],
            understand=True,
        )
    qu = result.query_understanding
    # Positive control: the keyword core is applied, as both documents say.
    assert qu.applied["keyword_core"] == "maize rna decay"
    assert qu.extracted["organism"] == "Zea mays"
    # The tool description's claim: the structured params are applied too.
    assert {"organism", "kind"} <= set(qu.applied)


def test_reference_understand_text_is_what_search_applies() -> None:
    """The reference.md wording of the same contract, which the code keeps (the xfail above
    is the tool description disagreeing with it)."""
    flat = _flat(_REFERENCE)
    assert "echoed in `query_understanding.extracted` for transparency but not auto-applied" in flat
    assert "Only the cleaned `keyword_core` and explicit `year` scopes are applied" in flat
    # The router's own comment states the same contract the reference does.
    import inspect

    src = inspect.getsource(router.search_page)
    assert "understand=true NORMALIZES the query; it does NOT auto-impose structured" in src


@pytest.mark.xfail(
    strict=True,
    reason="server.py:1 module docstring says the server exposes search/resolve/fetch/"
    "list_sources; it serves six tools (operate and relate too)",
)
def test_server_docstring_names_every_tool_it_serves() -> None:
    doc = server.__doc__ or ""
    named = re.search(r"exposes ([a-z_/]+) over", doc).group(1).split("/")
    assert set(named) <= {t.name for t in server.TOOLS}  # control: each name is real
    assert sorted(named) == sorted(t.name for t in server.TOOLS)


# --------------------------------------------------------------------------------------
# reference.md: list_sources, health, prompts, skills
# --------------------------------------------------------------------------------------


async def test_list_sources_carries_the_documented_capability_fields() -> None:
    """reference.md: layer, kinds, supported filters, fetchability, `operable` flag, id
    examples, auth and rate limits."""
    out = await server._dispatch("list_sources", {})
    assert sorted(s["name"] for s in out["sources"]) == sorted(s.name for s in sources.SOURCES)
    for entry in out["sources"]:
        assert {
            "layer",
            "kinds",
            "filters_supported",
            "fetchable",
            "id_example",
            "auth_required",
            "rate_limit",
        } <= set(entry), entry["name"]
        assert "health" not in entry  # default false: the static catalog, no probe
    # `operable` is a bool where the registry sets it and absent otherwise (catalog_entry:
    # "unset optional keys stay ABSENT"); a record operate can read must say so.
    flagged = {e["name"]: e["operable"] for e in out["sources"] if "operable" in e}
    assert all(isinstance(v, bool) for v in flagged.values())
    assert {n for n, v in flagged.items() if v} == {
        "zenodo",
        "dataone",
        "osf",
        "datacite",
        "huggingface",
        "openml",
    }
    assert out["semantic_rank_available"] is False  # no EMBEDDING_API_BASE in tests


async def test_check_health_probes_the_five_documented_sources_and_nulls_the_rest(
    httpx_mock,
) -> None:
    m = re.search(r"probe (\d+) sources \(([^)]*)\)", _flat(_REFERENCE))
    count = int(m.group(1))
    display = {
        "Zenodo": "zenodo",
        "DataCite": "datacite",
        "NCBI omics": "omics",
        "literature": "literature",
        "HuggingFace": "huggingface",
    }
    documented = {display[p.strip()] for p in m.group(2).split(",")}
    assert len(documented) == count == 5
    for name, target in health._PROBE_TARGETS.items():
        if name == "huggingface":
            httpx_mock.add_response(url=target.url, json=[])  # a body the adapter accepts
        else:
            httpx_mock.add_response(url=target.url, status_code=503)
    out = await server._dispatch("list_sources", {"check_health": True})
    by_name = {s["name"]: s["health"] for s in out["sources"]}
    assert {n for n, h in by_name.items() if h is not None} == documented
    assert by_name["huggingface"]["status"] == "up"  # positive control: a probe can pass
    assert by_name["huggingface"]["detail"] is None
    for name in documented - {"huggingface"}:
        assert (by_name[name]["status"], by_name[name]["detail"]) == ("down", "HTTP 503")
    assert sum(h is None for h in by_name.values()) == len(sources.SOURCES) - 5


def test_prompts_and_skill_are_the_ones_reference_lists() -> None:
    prompts = _REFERENCE.split("### Prompts\n")[1].split("\n### ")[0]
    documented = re.findall(r"^- \*\*`([a-z_]+)`\*\* — ", prompts, re.MULTILINE)
    assert documented == [p.name for p in tool_specs.PROMPTS]
    assert len(documented) == 3  # "Three workflow prompts"
    example = re.search(r"e\.g\. `/mcp__data-aggregator__([a-z_]+)`", _REFERENCE).group(1)
    assert example in documented
    skill = re.search(r"list one skill as\s+`data-aggregator:([a-z-]+)`", _REFERENCE).group(1)
    assert [s.name for s in server._SKILLS.skills] == [skill]
    uris = [str(r.uri) for r in server._SKILLS.resources()]
    assert uris == [f"skill://{skill}/SKILL.md"]
    assert [str(r.uri) for r in resources.static_resources()] == ["dataresource://catalog"]
    for p in tool_specs.PROMPTS:  # each documented prompt renders (positive control)
        args = {a.name: "x" for a in p.arguments or [] if a.required}
        assert tool_specs.prompt_text(p.name, args)
    with pytest.raises(MCPError, match="unknown prompt: 'no_such_prompt'"):
        tool_specs.prompt_text("no_such_prompt", {})


# --------------------------------------------------------------------------------------
# docs/sources.md and reference.md#fetch: what fetch accepts and refuses
# --------------------------------------------------------------------------------------

# docs/sources.md rows naming one registry source (or an omics sub-source by prefix).
_ROW_ID = {
    "Zenodo": "zenodo:1254563",
    "NCBI SRA": "sra:SRX079566",
    "NCBI GEO": "geo:GSE10072",
    "NCBI BioProject": "bioproject:PRJNA231221",
    "PubMed / OpenAIRE": "pubmed:23066504",
    "Hugging Face datasets": "hf:davidcechak/Arabidopsis_thaliana_DNA_v0",
    "DataONE (eco/env)": "dataone:doi:10.18739/A26336",
    "DANDI (neurophysiology)": "dandi:000004",
    "CZ CELLxGENE (single-cell)": "cellxgene:af893e86-8e9f-41f1-a474-ef05359b1fb7",
    "OpenML (ML datasets)": "openml:61",
    "RCSB PDB (structures)": "pdb:1BG2",
    "UniProtKB (proteins)": "uniprot:P01308",
    "BioStudies (EBI)": "biostudies:E-MTAB-12595",
    "GBIF (biodiversity)": "gbif:6d27080f-ed47-48e2-90e8-cdebaba11a03",
    "data.gov (DCAT-US)": "datagov:civil-rights-data-collection-crdc",
    "NASA CMR (Earth science)": "nasacmr:C2586786218-POCLOUD",
    "GWAS Catalog": "gwas:GCST000028",
    "NGDC BioProject (China)": "ngdc:PRJCA022406",
    "Metabolomics Workbench": "mwb:ST004329",
    "MassIVE (mass spectrometry)": "massive:MSV000101299",
    "Kaggle (ML datasets)": "kaggle:ivanfel/honey-bee-pollen",
    "OSF (research projects)": "osf:7gpyb",
    "NeuroVault (brain maps)": "neurovault:12207",
}


def _sources_table() -> dict[str, str]:
    rows = {}
    for line in _SOURCES_MD.splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) == 4 and cells[1] == "✅":
            rows[cells[0]] = cells[2]
    return rows


async def test_sources_md_fetch_column_is_the_fetch_gate() -> None:
    """A row whose Fetch cell is ✅ has a wired backend; a row marked — or → is refused
    by fetch with FetchNotSupportedError before any request (reference.md#fetch)."""
    table = _sources_table()
    assert set(_ROW_ID) <= set(table)
    known = {p.strip() for s in sources.SOURCES for p in s.id_example.split("|")}
    assert set(_ROW_ID.values()) <= known  # each id is a registry example
    fetchable_rows = [r for r in _ROW_ID if table[r].startswith("✅")]
    refused_rows = [r for r in _ROW_ID if not table[r].startswith("✅")]
    assert refused_rows == [
        "NCBI BioProject",
        "NASA CMR (Earth science)",
        "GWAS Catalog",
        "NGDC BioProject (China)",
        "Metabolomics Workbench",
        "MassIVE (mass spectrometry)",
        "Kaggle (ML datasets)",
    ]
    for row in fetchable_rows:
        assert fetch_gate.id_has_backend(_ROW_ID[row]), row
    for row in refused_rows:
        rid = _ROW_ID[row]
        assert not fetch_gate.id_has_backend(rid), row
        with pytest.raises(
            FetchNotSupportedError, match=re.escape(f"'{rid}' has no wired fetch backend")
        ):
            await server._dispatch("fetch", {"id": rid})
        res = await _acall("fetch", {"id": rid})
        assert res.is_error and "has no wired fetch backend" in res.content[0].text


def test_datacite_hosted_repos_fetch_only_where_sources_md_says() -> None:
    """sources.md: DataCite → Figshare / Dataverse / OSF / OpenNeuro fetch; Dryad is
    manifest only (fetch errors, resolve lists files); Mendeley & others are discovery-only."""
    table = _sources_table()
    fetches = {
        row.split("→ ")[1].lower(): cell.startswith("✅")
        for row, cell in table.items()
        if row.startswith("DataCite → ")
    }
    assert fetches == {
        "figshare": True,
        "dataverse": True,
        "osf": True,
        "dryad": False,
        "mendeley & others": False,
        "openneuro": True,
    }
    files = [FileEntry(name="d.csv", url="https://x.example/d.csv", source="x")]
    for repo, ok in fetches.items():
        source = repo.split()[0]
        res = DataResource(
            id="datacite:10.1/x", source=source, kind="dataset", title="t", files=files
        )
        if ok:
            fetch_gate.ensure_fetchable("datacite:10.1/x", res)  # positive control
        else:
            with pytest.raises(FetchNotSupportedError, match="is discovery-only for fetch"):
                fetch_gate.ensure_fetchable("datacite:10.1/x", res)
    dryad = DataResource(
        id="datacite:10.1/x", source="dryad", kind="dataset", title="t", files=files
    )
    assert "Dryad downloads are token/bot-challenge gated" in fetch_gate.refusal(dryad)


# --------------------------------------------------------------------------------------
# reference.md: transports and the CLI flag table
# --------------------------------------------------------------------------------------


def _flag_table() -> dict[str, str]:
    rows = {}
    for line in _REFERENCE.splitlines():
        m = re.match(r"\| `(--[a-z-]+)[^`]*`\s*\| (.*?)\s*\|", line)
        if m:
            rows[m.group(1)] = m.group(2).strip("` ")
    return rows


def test_flag_table_is_the_cli_help(tmp_path) -> None:
    table = _flag_table()
    assert list(table) == [
        "--transport",
        "--host",
        "--port",
        "--allow-host",
        "--allow-origin",
        "--stateless",
        "--json-response",
    ]
    out = subprocess.run(
        [sys.executable, "-m", "data_aggregator_mcp", "--help"],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
        cwd=tmp_path,
    )
    assert out.returncode == 0, out.stderr
    offered = set(re.findall(r"^\s+(--[a-z][a-z-]+)", out.stdout, re.MULTILINE)) - {"--help"}
    assert offered == set(table)
    assert "default 127.0.0.1" in _flat(out.stdout)
    assert "--transport {stdio,http}" in out.stdout
    assert "--allow-host HOST:PORT" in out.stdout
    assert "--allow-origin ORIGIN" in out.stdout


def test_flag_defaults_reach_serve_http_as_the_table_states(monkeypatch) -> None:
    from data_aggregator_mcp import http_transport

    table = _flag_table()
    calls: list[dict] = []
    monkeypatch.setattr(http_transport, "serve_http", lambda **kw: calls.append(kw))
    served_stdio: list[bool] = []

    async def fake_serve() -> None:
        served_stdio.append(True)

    monkeypatch.setattr(server, "_serve", fake_serve)
    server.main([])
    assert table["--transport"] == "stdio"
    assert served_stdio == [True] and calls == []  # bare invocation serves stdio
    server.main(["--transport", "http"])
    assert calls == [
        {
            "host": table["--host"],
            "port": int(table["--port"]),
            "allow_hosts": None,
            "allow_origins": None,
            "stateless": False,
            "json_response": False,
        }
    ]
    assert (table["--stateless"], table["--json-response"]) == ("off", "off")
    # The banner the endpoint line promises: http://127.0.0.1:8000/mcp/
    endpoint = re.search(r"# → (http://\S+)", _REFERENCE).group(1)
    assert endpoint == f"http://{table['--host']}:{table['--port']}{http_transport.MCP_PATH}/"
    # "In stateful mode, sessions idle for 30 minutes are reaped."
    minutes = int(
        re.search(r"sessions idle for (\d+) minutes are reaped", _flat(_REFERENCE)).group(1)
    )
    assert minutes * 60 == http_transport.SESSION_IDLE_TIMEOUT


def test_non_loopback_bind_refuses_without_allow_host_and_starts_with_it(
    monkeypatch, capsys
) -> None:
    from data_aggregator_mcp import http_transport

    ran: list[tuple] = []
    monkeypatch.setattr(http_transport.uvicorn, "run", lambda app, **kw: ran.append((app, kw)))
    with pytest.raises(SystemExit) as exc:
        server.main(["--transport", "http", "--host", "0.0.0.0"])
    assert exc.value.code == 2
    assert "refusing to serve on non-loopback host '0.0.0.0'" in capsys.readouterr().err
    assert ran == []
    # The documented command, verbatim, starts (positive control).
    cmd = re.search(
        r"data-aggregator-mcp (--transport http --host 0\.0\.0\.0) \\\n\s+(--allow-host \S+)",
        _REFERENCE,
    )
    server.main((cmd.group(1) + " " + cmd.group(2)).split())
    assert [kw for _, kw in ran] == [{"host": "0.0.0.0", "port": 8000, "log_level": "info"}]
    settings = http_transport.build_security_settings("0.0.0.0", 8000, ["data.example.org:8000"])
    assert settings.allowed_hosts == ["data.example.org:8000"]
    assert settings.enable_dns_rebinding_protection is True


# --------------------------------------------------------------------------------------
# reference.md#configuration: environment variables
# --------------------------------------------------------------------------------------


def test_cache_ttl_seconds_parses_as_documented(monkeypatch, caplog) -> None:
    """Default 3600; 0 or less turns the cache off; inf keeps entries; anything not a
    number, nan included, falls back to the default with a warning."""
    flat = _flat(_REFERENCE)
    default = int(
        re.search(
            r"`CACHE_TTL_SECONDS` — resolve-cache lifetime in seconds \(default `(\d+)`", flat
        ).group(1)
    )
    assert router._cache_ttl() == default == 3600
    monkeypatch.setenv("CACHE_TTL_SECONDS", "120")
    assert router._cache_ttl() == 120.0  # positive control: a number is taken as given
    clock = [0.0]
    for raw, kept in (("0", False), ("-5", False), ("inf", True)):
        monkeypatch.setenv("CACHE_TTL_SECONDS", raw)
        cache = _cache.TTLCache(maxsize=4, ttl=router._cache_ttl(), now=lambda: clock[0])
        cache.set("k", "v")
        clock[0] += 10.0**12
        assert (cache.get("k") is not _cache.MISS) is kept, raw
    for raw in ("nan", "an hour", ""):
        monkeypatch.setenv("CACHE_TTL_SECONDS", raw)
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger=router.logger.name):
            assert router._cache_ttl() == float(default), raw
        assert [r.getMessage() for r in caplog.records] == [
            f"CACHE_TTL_SECONDS={raw!r} is not a number of seconds; using 3600"
        ], raw


def test_ncbi_pacing_is_two_thirds_of_the_documented_limit(monkeypatch) -> None:
    m = re.search(r"\(2/s, or ([\d.]+)/s with a key\)", _flat(_REFERENCE))
    assert m is not None
    assert _ratelimit._ncbi_rate() == 2.0
    monkeypatch.setenv("NCBI_API_KEY", "k")
    assert round(_ratelimit._ncbi_rate(), 1) == float(m.group(1)) == 6.7


def test_state_dir_defaults_to_the_fetch_download_directory(monkeypatch, tmp_path) -> None:
    flat = _flat(_REFERENCE)
    stated = re.search(r"\(default `~/([^`]+)`, the `fetch` download directory\)", flat).group(1)
    monkeypatch.delenv(_ratelimit.STATE_DIR_ENV, raising=False)
    assert _ratelimit.state_dir() == Path.home() / stated == fetch.DEFAULT_CACHE_DIR
    monkeypatch.setenv("DATA_AGGREGATOR_MCP_STATE_DIR", str(tmp_path))
    assert _ratelimit.state_dir() == tmp_path  # the variable reference.md names wins


def test_data_gov_key_switches_catalog_api_to_gateway(monkeypatch) -> None:
    assert "keyless catalog API (`catalog.data.gov`)" in _flat(_REFERENCE)
    base, path, headers = datagov._api()
    assert (urlsplit(base).netloc, path) == ("catalog.data.gov", "/api/dataset/")
    assert "X-Api-Key" not in headers
    monkeypatch.setenv("DATA_GOV_API_KEY", "k123")
    base, path, headers = datagov._api()
    assert base == "https://api.gsa.gov/technology/datagov/v4"
    assert headers["X-Api-Key"] == "k123"


async def test_ncbi_email_falls_back_to_unpaywall_email(monkeypatch, httpx_mock) -> None:
    """reference.md: `NCBI_EMAIL` is sent to NCBI's ID converter; falls back to
    `UNPAYWALL_EMAIL` when unset."""
    for _ in range(3):
        httpx_mock.add_response(json={"records": [{"status": "error"}]})
    async with httpx.AsyncClient() as client:
        await idconv.identifiers_for(client, "10.1/a")
        monkeypatch.setenv("UNPAYWALL_EMAIL", "fallback@example.org")
        await idconv.identifiers_for(client, "10.1/b")
        monkeypatch.setenv("NCBI_EMAIL", "ncbi@example.org")
        await idconv.identifiers_for(client, "10.1/c")
    sent = [parse_qs(urlsplit(str(r.url)).query).get("email") for r in httpx_mock.get_requests()]
    assert sent == [None, ["fallback@example.org"], ["ncbi@example.org"]]


@pytest.mark.xfail(
    strict=True,
    reason="docs/reference.md:309 says DATAVERSE_BASE_URL resolves Dataverse DOIs against "
    "another installation; dataverse._base_url prefers the record's landing URL over it",
)
def test_dataverse_base_url_selects_the_installation(monkeypatch) -> None:
    flat = _flat(_REFERENCE)
    assert (
        "resolve Dataverse DOIs against a different installation (default `https://dataverse.harvard.edu`)"
        in flat
    )
    landing = "https://dataverse.harvard.edu/dataset.xhtml?persistentId=doi:10.7910/DVN/X"
    # Positive control: with nothing configured a Harvard DOI goes to the documented default.
    assert dataverse._base_url("10.7910/DVN/X", None) == "https://dataverse.harvard.edu"
    monkeypatch.setenv("DATAVERSE_BASE_URL", "https://dataverse.example.org/")
    assert dataverse._base_url("10.7910/DVN/X", None) == "https://dataverse.example.org"
    # The documented effect for a record DataCite gives a landing URL for (nearly all).
    assert dataverse._base_url("10.7910/DVN/X", landing) == "https://dataverse.example.org"


def test_embedding_and_llm_model_defaults(monkeypatch) -> None:
    flat = _flat(_REFERENCE)
    emb_default = re.search(r"model defaults to `([^`]+)`\. - `LLM_API_BASE`", flat).group(1)
    llm_default = re.search(r"model defaults to `([^`]+)` \(a passthrough string", flat).group(1)
    assert embeddings._config() is None and llm._config() is None  # unconfigured: off
    assert embeddings.is_configured() is False
    monkeypatch.setenv("EMBEDDING_API_BASE", "https://emb.example/v1/")
    monkeypatch.setenv("LLM_API_BASE", "https://llm.example/v1/")
    assert embeddings._config() == ("https://emb.example/v1", None, emb_default)
    assert llm._config() == ("https://llm.example/v1", None, llm_default)
    assert (emb_default, llm_default) == ("text-embedding-3-small", "gpt-4o-mini")
    monkeypatch.setenv("LLM_MODEL", "local-model")  # the passthrough wins
    assert llm._config()[2] == "local-model"


def test_max_query_variants_is_the_documented_four() -> None:
    flat = _flat(_REFERENCE)
    stated = set(re.findall(r"`MAX_QUERY_VARIANTS` \((\d+), incl\. the original\)", flat))
    assert stated == {"4"}
    assert router.MAX_QUERY_VARIANTS == 4


def test_eval_harnesses_and_fixtures_named_in_reference_exist_and_gate(tmp_path) -> None:
    """reference.md runs `python scripts/eval_*.py` gated on DATA_AGGREGATOR_MCP_LIVE and
    LLM_API_BASE, over the named fixtures; `understand=` was measured on a 5-query set."""
    scripts = re.findall(r"python (scripts/eval_[a-z_]+\.py)", _REFERENCE)
    fixtures = re.findall(r"`(scripts/eval_[a-z_]+_fixture\.json)`", _REFERENCE)
    assert scripts == ["scripts/eval_understand.py", "scripts/eval_multi_query.py"]
    assert len(fixtures) == 2
    n = int(re.search(r"on a (\d+)-query verified gold set", _flat(_REFERENCE)).group(1))
    assert len(json.loads((_ROOT / fixtures[0]).read_text())["queries"]) == n
    assert json.loads((_ROOT / fixtures[1]).read_text())["queries"]
    base_env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)}
    for script in scripts:
        for env, expect in (
            ({}, "SKIP: set DATA_AGGREGATOR_MCP_LIVE=1 to run the live eval."),
            ({"DATA_AGGREGATOR_MCP_LIVE": "1"}, "SKIP: set LLM_API_BASE"),
        ):
            run = subprocess.run(
                [sys.executable, str(_ROOT / script)],
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
                env={**base_env, **env},
                cwd=tmp_path,
            )
            assert run.returncode == 0, run.stderr
            assert run.stdout.startswith(expect), (script, run.stdout)


# --------------------------------------------------------------------------------------
# relate: hint kinds and fail-soft per-id errors
# --------------------------------------------------------------------------------------


async def test_relate_reports_documented_hint_and_per_id_failures(monkeypatch) -> None:
    kinds = re.findall(
        r"^- \*\*`([a-z_]+)`\*\* — ",
        _REFERENCE.split("### `relate(ids)`")[1].split("###")[0],
        re.MULTILINE,
    )
    assert kinds == ["shared_accession", "shared_identifier", "explicit_link", "version_lineage"]
    records = {
        "zenodo:1": DataResource(
            id="zenodo:1", source="zenodo", kind="dataset", title="a", doi="10.5281/zenodo.1"
        ),
        "datacite:10.5281/zenodo.1": DataResource(
            id="datacite:10.5281/zenodo.1",
            source="datacite",
            kind="dataset",
            title="b",
            doi="10.5281/zenodo.1",
        ),
    }

    async def fake_resolve(client, rid):
        if rid in records:
            return records[rid]
        raise ValidationError(f"cannot resolve {rid}")

    monkeypatch.setattr(router, "resolve", fake_resolve)
    async with httpx.AsyncClient() as client:
        ok = await router.relate(client, ["zenodo:1", "datacite:10.5281/zenodo.1", "zenodo:404"])
        bad = await router.relate(client, ["zenodo:404", "zenodo:405"])
    assert [h.kind for h in ok.hints] == ["shared_identifier"]
    assert ok.hints[0].kind in kinds
    assert ok.errors == {
        "zenodo:404": "ValidationError: [ValidationError] cannot resolve zenodo:404"
    }
    assert ok.note is None
    assert bad.hints == []
    assert bad.note == "fewer than 2 ids resolved (0); need 2+ to compare"
    assert set(bad.errors) == {"zenodo:404", "zenodo:405"}


# --------------------------------------------------------------------------------------
# Repository files the docs link to
# --------------------------------------------------------------------------------------


def _anchor(heading: str) -> str:
    return re.sub(r"[^a-z0-9 -]", "", heading.lower()).replace(" ", "-")


def test_every_repo_link_in_readme_and_reference_points_at_a_file_and_heading() -> None:
    blob = "https://github.com/musharna/data-aggregator-mcp/blob/main/"
    raw = "https://raw.githubusercontent.com/musharna/data-aggregator-mcp/main/"
    links = re.findall(
        r"(?:" + re.escape(blob) + "|" + re.escape(raw) + r")([^)\s\"#]+)(#[^)\s\"]+)?",
        _README + _REFERENCE + _SOURCES_MD,
    )
    assert len(links) >= 10
    for path, frag in links:
        target = _ROOT / unquote(path)
        assert target.is_file(), path
        if frag:
            headings = {
                _anchor(h) for h in re.findall(r"^#+ (.+)$", target.read_text(), re.MULTILINE)
            }
            assert frag[1:] in headings, (path, frag)
    for rel in ("vocab.md",):  # reference.md's relative link
        assert f"]({rel})" in _REFERENCE
        assert (_ROOT / "docs" / rel).is_file()
    # CONTRIBUTING's named test and helper exist (a renamed test would leave a dead pointer).
    test_ref = re.search(r"`(tests/test_duckquery\.py)::(test_[a-z_]+)`", _CONTRIBUTING)
    assert f"def {test_ref.group(2)}(" in (_ROOT / test_ref.group(1)).read_text()
    assert (_ROOT / "tests" / "reqrec.py").is_file()
    assert (_ROOT / "examples" / "_demo_search.py").is_file()
    assert _anchor("Haiku and Sonnet re-run (2026-10-20)") == "haiku-and-sonnet-re-run-2026-10-20"
    assert not (_ROOT / "docs" / "no-such-page.md").exists()  # control
