"""Skills over MCP: the `io.modelcontextprotocol/skills` extension, end to end.

Driven through `mcp.client.Client` at protocol 2026-07-28 against the real
module-level server. Each check does what a client must with the manifest:
re-hash the bytes `resources/read` returned, compare their length, and re-parse
the frontmatter. This server also serves `dataresource://` resources through the
same two handlers, so every test that reads a skill also reads the catalog.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
from typing import Any, Literal

import pytest
import yaml
from mcp import MCPError, types
from mcp.client import Client
from mcp.server import Server
from mcp_types.jsonrpc import INVALID_PARAMS
from pydantic import TypeAdapter

from data_aggregator_mcp import resources, skills
from data_aggregator_mcp.server import server

_RAW = TypeAdapter(dict[str, Any])


class _SkillsList(types.Request[types.PaginatedRequestParams | None, Literal["skills/list"]]):
    method: Literal["skills/list"] = "skills/list"
    params: types.PaginatedRequestParams | None = None


class _SkillsGet(types.Request[skills.SkillsGetParams, Literal["skills/get"]]):
    method: Literal["skills/get"] = "skills/get"
    params: skills.SkillsGetParams


def _run(coro):
    return asyncio.run(coro)


def _frontmatter(text: str) -> dict[str, Any]:
    assert text.startswith("---\n")
    return yaml.safe_load(text[4 : text.index("\n---\n", 4)])


def test_discover_list_get_read_round_trip_verifies_like_a_client():
    async def go():
        async with Client(server, mode="2026-07-28") as c:
            discover = await c.session.send_request(
                types.DiscoverRequest(params=types.RequestParams()), _RAW
            )
            listing = await c.session.send_request(_SkillsList(), _RAW)
            gets, reads = {}, {}
            for entry in listing["skills"]:
                gets[entry["uri"]] = await c.session.send_request(
                    _SkillsGet(params=skills.SkillsGetParams(uri=entry["uri"])), _RAW
                )
                for res in entry["resources"]:
                    reads[res["uri"]] = await c.read_resource(res["uri"])
            return discover, listing, gets, reads

    discover, listing, gets, reads = _run(go())

    caps = discover["capabilities"]
    assert skills.EXTENSION_ID in caps["extensions"]
    assert "resources" in caps  # the spec: declaring the extension requires resources

    assert listing["resultType"] == "complete"
    assert listing["ttlMs"] > 0 and listing["cacheScope"] == "public"
    assert "find-datasets" in {e["frontmatter"]["name"] for e in listing["skills"]}

    for entry in listing["skills"]:
        name = entry["frontmatter"]["name"]
        assert entry["uri"] == f"skill://{name}/SKILL.md"
        assert entry["uri"] in {r["uri"] for r in entry["resources"]}
        for res in entry["resources"]:
            (content,) = reads[res["uri"]].contents
            data = content.text.encode("utf-8")
            assert len(data) == res["size"], res["uri"]
            assert res["digest"] == "sha256:" + hashlib.sha256(data).hexdigest(), res["uri"]
        skill_md = reads[entry["uri"]].contents[0]
        assert skill_md.mime_type == "text/markdown"
        assert _frontmatter(skill_md.text) == entry["frontmatter"]
        assert gets[entry["uri"]]["skill"] == entry


_TESTED = Path(__file__).parents[1] / "benchmarks/h2h/skill_variants/desc-v2/find-datasets/SKILL.md"


def test_served_find_datasets_description_is_the_one_benchmarked():
    """The description decides whether an agent loads the skill: Haiku loaded the tested one
    in 30 of 30 runs, the first in 15 of 30 (RESULTS_2026-12-07_skill_description.md)."""

    async def go():
        async with Client(server, mode="2026-07-28") as c:
            return await c.session.send_request(_SkillsList(), _RAW)

    served = {e["frontmatter"]["name"]: e["frontmatter"] for e in _run(go())["skills"]}
    tested = _frontmatter(_TESTED.read_text())
    assert tested["name"] == "find-datasets" and tested["description"].startswith("Use before")
    assert served["find-datasets"]["description"] == tested["description"]


def test_skill_files_and_dataresource_resources_share_the_handlers():
    async def go():
        async with Client(server, mode="2026-07-28") as c:
            listed = await c.list_resources()
            catalog = await c.read_resource(resources.CATALOG_URI)
            skill_md = await c.read_resource("skill://find-datasets/SKILL.md")
            with pytest.raises(MCPError) as unknown_skill:
                await c.read_resource("skill://find-datasets/missing.md")
            with pytest.raises(MCPError) as unknown_get:
                await c.session.send_request(
                    _SkillsGet(params=skills.SkillsGetParams(uri="skill://nope/SKILL.md")), _RAW
                )
            return listed, catalog, skill_md, unknown_skill.value, unknown_get.value

    listed, catalog, skill_md, unknown_skill, unknown_get = _run(go())
    uris = {str(r.uri) for r in listed.resources}
    assert resources.CATALOG_URI in uris and "skill://find-datasets/SKILL.md" in uris
    assert json.loads(catalog.contents[0].text)["sources"], "catalog read broke"
    assert skill_md.contents[0].text.startswith("---\nname: find-datasets\n")
    assert unknown_skill.code == INVALID_PARAMS and "missing.md" in unknown_skill.message
    assert unknown_get.code == INVALID_PARAMS and "skill://nope/SKILL.md" in unknown_get.message


# The module-level server calls `register` once, at import. mutmut forks every worker from
# a process that has already imported it, so a test that drives only that server never runs
# a mutant of `register` (#88). The tests below call it on a server of their own and compare
# what a client is answered, whole.
_ALPHA_MD = b"---\nname: alpha-skill\ndescription: First skill.\n---\n\n# Alpha\n"
_ALPHA_REF = b"See also.\n"
_BETA_MD = b"---\nname: beta-skill\ndescription: Second skill.\n---\n"


def _sha256(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


# Written out from the bytes above, not taken from Skill.manifest().
_MANIFESTS = {
    "skill://alpha-skill/SKILL.md": {
        "uri": "skill://alpha-skill/SKILL.md",
        "frontmatter": {"name": "alpha-skill", "description": "First skill."},
        "resources": [
            {
                "uri": "skill://alpha-skill/SKILL.md",
                "digest": _sha256(_ALPHA_MD),
                "size": len(_ALPHA_MD),
            },
            {
                "uri": "skill://alpha-skill/references/more.md",
                "digest": _sha256(_ALPHA_REF),
                "size": len(_ALPHA_REF),
            },
        ],
    },
    "skill://beta-skill/SKILL.md": {
        "uri": "skill://beta-skill/SKILL.md",
        "frontmatter": {"name": "beta-skill", "description": "Second skill."},
        "resources": [
            {
                "uri": "skill://beta-skill/SKILL.md",
                "digest": _sha256(_BETA_MD),
                "size": len(_BETA_MD),
            }
        ],
    },
}


def _two_skills(root: Path) -> skills.SkillSet:
    for rel, data in (
        ("alpha-skill/SKILL.md", _ALPHA_MD),
        ("alpha-skill/references/more.md", _ALPHA_REF),
        ("beta-skill/SKILL.md", _BETA_MD),
    ):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_bytes(data)
    return skills.SkillSet(skills.load_skills(root))


def _complete(**body: Any) -> dict[str, Any]:
    """A complete result that clients may cache, publicly, for 5 minutes."""
    return {"resultType": "complete", **body, "ttlMs": 300_000, "cacheScope": "public"}


async def _answer(c: Client, request: types.Request[Any, Any]) -> dict[str, Any]:
    """The result a client is sent, less the `_meta` the SDK puts on every result (its
    serverInfo); or, for an error, its code and message."""
    try:
        result = await c.session.send_request(request, _RAW)
    except MCPError as exc:
        return {"error": exc.code, "message": exc.message}
    return {k: v for k, v in result.items() if k != "_meta"}


def test_register_serves_skills_list_and_get_and_declares_the_extension(tmp_path):
    skill_set = _two_skills(tmp_path)
    srv = Server("skills-register-test")
    # Control: the two methods and the extension are register's to add.
    assert srv.get_request_handler("skills/list") is None
    assert srv.get_request_handler("skills/get") is None
    assert srv.extensions == {}

    skill_set.register(srv)
    assert srv.extensions == {skills.EXTENSION_ID: {}}

    async def go():
        async with Client(srv, mode="2026-07-28") as c:
            discover = await c.session.send_request(
                types.DiscoverRequest(params=types.RequestParams()), _RAW
            )
            listing = await _answer(c, _SkillsList())
            gets = {
                uri: await _answer(c, _SkillsGet(params=skills.SkillsGetParams(uri=uri)))
                for uri in _MANIFESTS
            }
            return discover, listing, gets

    discover, listing, gets = _run(go())
    assert discover["capabilities"]["extensions"] == {skills.EXTENSION_ID: {}}
    assert listing == _complete(skills=list(_MANIFESTS.values()))
    assert gets == {uri: _complete(skill=manifest) for uri, manifest in _MANIFESTS.items()}


def test_register_refuses_skills_get_for_an_unknown_uri_and_answers_a_known_one(tmp_path):
    srv = Server("skills-register-test")
    _two_skills(tmp_path).register(srv)
    unknown, known = "skill://nope/SKILL.md", "skill://beta-skill/SKILL.md"

    async def go():
        async with Client(srv, mode="2026-07-28") as c:
            return {
                uri: await _answer(c, _SkillsGet(params=skills.SkillsGetParams(uri=uri)))
                for uri in (unknown, known)
            }

    assert _run(go()) == {
        unknown: {
            "error": INVALID_PARAMS,
            "message": "No skill is served at 'skill://nope/SKILL.md'",
        },
        known: _complete(skill=_MANIFESTS[known]),
    }


def _write_skill(root: Path, dirname: str, text: str, extra: dict[str, bytes] | None = None):
    d = root / dirname
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text(text)
    for rel, data in (extra or {}).items():
        (d / rel).parent.mkdir(parents=True, exist_ok=True)
        (d / rel).write_bytes(data)


_GOOD = "---\nname: ok-skill\ndescription: Does a thing.\n---\n\n# Body\n"


@pytest.mark.parametrize(
    ("dirname", "text", "extra", "needle"),
    [
        ("other-name", _GOOD, None, "!= directory name"),
        ("ok-skill", "# no frontmatter\n", None, "must start with"),
        ("ok-skill", "---\nname: ok-skill\n---\n", None, "'description'"),
        ("ok-skill", _GOOD.replace("Does a thing.", '"Quoted."'), None, "simple, unique"),
        ("ok-skill", _GOOD.replace("Does a thing.", "Use: when asked."), None, "simple, unique"),
        ("ok-skill", _GOOD.replace("Does a thing.", "true"), None, "simple, unique"),
        ("ok-skill", _GOOD.replace("---\n\n#", "name: again\n---\n\n#"), None, "simple, unique"),
        ("Bad_Name", _GOOD.replace("ok-skill", "Bad_Name"), None, "naming rule"),
        ("ok-skill", _GOOD, {"img.png": b"\x89PNG"}, "unsupported file type"),
        ("ok-skill", _GOOD, {"big.md": b"x" * (skills.MAX_FILE_BYTES + 1)}, "per-file limit"),
    ],
)
def test_loader_rejects_bad_skills_and_accepts_a_good_one(tmp_path, dirname, text, extra, needle):
    good_root = tmp_path / "good"
    _write_skill(good_root, "ok-skill", _GOOD, {"references/a.md": b"ref\n"})
    (loaded,) = skills.load_skills(good_root)
    assert [f.uri for f in loaded.files] == [
        "skill://ok-skill/SKILL.md",
        "skill://ok-skill/references/a.md",
    ]

    bad_root = tmp_path / "bad"
    _write_skill(bad_root, dirname, text, extra)
    with pytest.raises(skills.SkillError, match=needle):
        skills.load_skills(bad_root)


def test_skill_total_over_claude_code_limit_is_rejected(tmp_path):
    chunk = b"y" * (skills.MAX_FILE_BYTES - 10)
    n = skills.MAX_SKILL_BYTES // len(chunk) + 1
    _write_skill(tmp_path, "ok-skill", _GOOD, {f"r{i}.md": chunk for i in range(n)})
    with pytest.raises(skills.SkillError, match="per-skill limit"):
        skills.load_skills(tmp_path)
    # Positive control: two fewer fillers (SKILL.md's own bytes count too) loads.
    (tmp_path / "ok-skill" / "r0.md").unlink()
    (tmp_path / "ok-skill" / "r1.md").unlink()
    assert skills.load_skills(tmp_path)[0].name == "ok-skill"


@pytest.mark.parametrize(
    "value",
    [
        "Use when looking for datasets — on a topic, organism or paper.",
        "Covers paging, the paper-to-deposit route, and 2 GB limits.",
        "x" * 300,
    ],
)
def test_accepted_frontmatter_reads_the_same_under_yaml(tmp_path, value):
    """The loader reads frontmatter without PyYAML; each value it accepts must be
    the string a YAML client reads, or the client's frontmatter check fails."""
    _write_skill(tmp_path, "ok-skill", f"---\nname: ok-skill\ndescription: {value}\n---\n")
    (loaded,) = skills.load_skills(tmp_path)
    assert loaded.frontmatter == yaml.safe_load(f"name: ok-skill\ndescription: {value}\n")


# Values a YAML 1.1 parser (PyYAML's SafeLoader) reads as something other than
# the literal text, plus ordinary sentences. Review on #372: a deny-list of
# number and boolean forms missed dates, hex, octal and sexagesimal values.
_AWKWARD = [
    "2026-12-04",
    "2026-12-04 10:00:00",
    "0x1A",
    "0755",
    "0b101",
    "1:20",
    "1_000",
    "-1",
    "+.5",
    "1e3",
    ".inf",
    ".NaN",
    "~",
    "null",
    "Null",
    "true",
    "Yes",
    "off",
    "=",
    "<<",
    "y",
    "n",
    "Use when asked.",
    "Use when asked: then go.",
    "Covers a # b.",
    "Ends with colon:",
    "it's fine",
    "A, B and C",
    "x" * 300,
]


@pytest.mark.parametrize("value", _AWKWARD)
def test_loader_rejects_or_reads_the_same_as_yaml(tmp_path, value):
    """The invariant behind reading frontmatter without PyYAML: every value is
    either refused at load, or read as exactly what a YAML client reads."""
    _write_skill(tmp_path, "ok-skill", f"---\nname: ok-skill\ndescription: {value}\n---\n")
    try:
        (loaded,) = skills.load_skills(tmp_path)
    except skills.SkillError as exc:
        assert "simple, unique" in str(exc)
        return
    assert loaded.frontmatter == yaml.safe_load(f"name: ok-skill\ndescription: {value}\n")
