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


def _write_skill(root: Path, dirname: str, text: str | None, extra: dict[str, bytes] | None = None):
    """Write one skill directory; ``text=None`` leaves out its SKILL.md."""
    d = root / dirname
    d.mkdir(parents=True)
    if text is not None:
        (d / "SKILL.md").write_text(text)
    for rel, data in (extra or {}).items():
        (d / rel).parent.mkdir(parents=True, exist_ok=True)
        (d / rel).write_bytes(data)


_GOOD = "---\nname: ok-skill\ndescription: Does a thing.\n---\n\n# Body\n"


def _not_simple(line: str) -> str:
    """The loader's refusal of one frontmatter line, written out, not imported."""
    return (
        f"frontmatter line {line!r} is not a simple, unique 'key: text' line "
        "(no quotes, lists, ': ' or ' #' in the text)"
    )


# Each refusal names the file or directory at fault (`where`, relative to the
# skill directory; "" is the directory itself) and says what is wrong (`what`).
# The whole message is compared: a fragment let mutants that dropped the path,
# or rewrote the rest of the text, pass (#88).
@pytest.mark.parametrize(
    ("dirname", "text", "extra", "where", "what"),
    [
        (
            "other-name",
            _GOOD,
            None,
            "SKILL.md",
            "frontmatter name 'ok-skill' != directory name 'other-name'",
        ),
        ("ok-skill", None, {"notes.md": b"x\n"}, "", "no SKILL.md"),
        (
            "ok-skill",
            "# no frontmatter\n",
            None,
            "SKILL.md",
            "SKILL.md must start with a '---' frontmatter line",
        ),
        (
            "ok-skill",
            "---\nname: ok-skill\ndescription: Does a thing.\n\n# Body\n",
            None,
            "SKILL.md",
            "frontmatter has no closing '---' line",
        ),
        # An empty frontmatter: closed, but with no name. It was reported as
        # having no closing line (#88: mutants 11 and 13 differed only here).
        (
            "ok-skill",
            "---\n---\n# Body\n",
            None,
            "SKILL.md",
            "frontmatter needs a non-empty string 'name'",
        ),
        (
            "ok-skill",
            "---\nname: ok-skill\n---\n",
            None,
            "SKILL.md",
            "frontmatter needs a non-empty string 'description'",
        ),
        (
            "ok-skill",
            _GOOD.replace("Does a thing.", '"Quoted."'),
            None,
            "SKILL.md",
            _not_simple('description: "Quoted."'),
        ),
        (
            "ok-skill",
            _GOOD.replace("Does a thing.", "Use: when asked."),
            None,
            "SKILL.md",
            _not_simple("description: Use: when asked."),
        ),
        (
            "ok-skill",
            _GOOD.replace("Does a thing.", "true"),
            None,
            "SKILL.md",
            _not_simple("description: true"),
        ),
        (
            "ok-skill",
            _GOOD.replace("---\n\n#", "name: again\n---\n\n#"),
            None,
            "SKILL.md",
            _not_simple("name: again"),
        ),
        # Not "key: text" at all (the key must start lowercase): no match object.
        (
            "ok-skill",
            _GOOD.replace("description:", "Description:"),
            None,
            "SKILL.md",
            _not_simple("Description: Does a thing."),
        ),
        # A closing line right after one blank line: the blank line is refused.
        ("ok-skill", "---\n\n---\n# Body\n", None, "SKILL.md", _not_simple("")),
        (
            "Bad_Name",
            _GOOD.replace("ok-skill", "Bad_Name"),
            None,
            "",
            "skill name 'Bad_Name' breaks the naming rule ^[a-z0-9]+(-[a-z0-9]+)*\\Z",
        ),
        # A directory name ending in a newline: "$" let it past the naming rule, and only
        # the frontmatter-name check (a frontmatter value cannot hold one) refused it.
        (
            "ok-skill\n",
            _GOOD,
            None,
            "",
            "skill name 'ok-skill\\n' breaks the naming rule ^[a-z0-9]+(-[a-z0-9]+)*\\Z",
        ),
        (
            "ok-skill",
            _GOOD,
            {"img.png": b"\x89PNG"},
            "img.png",
            "unsupported file type '.png'; text files only",
        ),
    ],
)
def test_loader_rejects_bad_skills_and_accepts_a_good_one(
    tmp_path, dirname, text, extra, where, what
):
    good_root = tmp_path / "good"
    _write_skill(good_root, "ok-skill", _GOOD, {"references/a.md": b"ref\n"})
    (loaded,) = skills.load_skills(good_root)
    assert [f.uri for f in loaded.files] == [
        "skill://ok-skill/SKILL.md",
        "skill://ok-skill/references/a.md",
    ]
    assert loaded.frontmatter == {"name": "ok-skill", "description": "Does a thing."}

    bad_root = tmp_path / "bad"
    _write_skill(bad_root, dirname, text, extra)
    with pytest.raises(skills.SkillError) as refused:
        skills.load_skills(bad_root)
    assert str(refused.value) == f"{bad_root / dirname / where}: {what}"


def test_a_name_of_64_characters_loads_and_one_of_65_is_refused(tmp_path):
    """The Agent Skills naming rule allows up to 64 characters (skills.py: `<= 64`)."""
    for n in (64, 65):
        _write_skill(tmp_path / str(n), "a" * n, _GOOD.replace("ok-skill", "a" * n))
    (loaded,) = skills.load_skills(tmp_path / "64")
    assert loaded.name == loaded.frontmatter["name"] == "a" * 64
    assert [f.uri for f in loaded.files] == [f"skill://{'a' * 64}/SKILL.md"]

    with pytest.raises(skills.SkillError) as refused:
        skills.load_skills(tmp_path / "65")
    long_name = "a" * 65
    assert str(refused.value) == (
        f"{tmp_path / '65' / long_name}: skill name '{long_name}' breaks the naming rule "
        "^[a-z0-9]+(-[a-z0-9]+)*\\Z"
    )


def test_a_file_of_exactly_the_per_file_limit_loads_and_one_byte_more_is_refused(tmp_path):
    """The limit is a maximum (skills.py: Claude Code refuses a file *over* 100 KB): a
    file of exactly MAX_FILE_BYTES is served."""
    limit = skills.MAX_FILE_BYTES
    _write_skill(tmp_path / "at", "ok-skill", _GOOD, {"big.md": b"x" * limit})
    _write_skill(tmp_path / "over", "ok-skill", _GOOD, {"big.md": b"x" * (limit + 1)})
    (loaded,) = skills.load_skills(tmp_path / "at")
    assert [(f.uri, len(f.data)) for f in loaded.files] == [
        ("skill://ok-skill/SKILL.md", len(_GOOD)),
        ("skill://ok-skill/big.md", 102_400),
    ]

    with pytest.raises(skills.SkillError) as refused:
        skills.load_skills(tmp_path / "over")
    big = tmp_path / "over" / "ok-skill" / "big.md"
    assert str(refused.value) == f"{big}: 102401 bytes > 102400 per-file limit"


def test_a_skill_of_exactly_the_per_skill_limit_loads_and_one_byte_more_is_refused(tmp_path):
    """The limit is a maximum (skills.py: Claude Code refuses a skill *over* 400 KB): a
    skill of exactly MAX_SKILL_BYTES, SKILL.md's own bytes included, is served. The
    fillers stay under the per-file limit, so only the per-skill check is reached."""
    fill = skills.MAX_SKILL_BYTES - len(_GOOD.encode())
    chunks = {f"r{i}.md": b"y" * (fill // 5) for i in range(4)}
    chunks["r4.md"] = b"y" * (fill - 4 * (fill // 5))
    assert max(len(c) for c in chunks.values()) < skills.MAX_FILE_BYTES
    _write_skill(tmp_path, "ok-skill", _GOOD, chunks)
    (loaded,) = skills.load_skills(tmp_path)
    assert sum(len(f.data) for f in loaded.files) == 409_600
    assert len(loaded.files) == 6

    (tmp_path / "ok-skill" / "r4.md").write_bytes(chunks["r4.md"] + b"y")
    with pytest.raises(skills.SkillError) as refused:
        skills.load_skills(tmp_path)
    assert str(refused.value) == f"{tmp_path / 'ok-skill'}: 409601 bytes > 409600 per-skill limit"


def test_the_loader_serves_each_text_file_with_its_type_and_no_pycache_file(tmp_path):
    """The whole Skill, compared by value: each served file's URI, bytes and MIME type,
    in path order. A ``__pycache__`` file, at any depth, is skipped and not refused;
    files that sort after the top-level one are still served."""
    extra = {
        "__pycache__/helper.cpython-313.pyc": b"\xa7\r\r\n\x00\x00",
        "notes.txt": b"plain\n",
        "references/a.md": b"ref\n",
        "references/schema.json": b"{}\n",
        "scripts/__pycache__/run.cpython-313.pyc": b"\x00",
    }
    _write_skill(tmp_path, "ok-skill", _GOOD, extra)
    (loaded,) = skills.load_skills(tmp_path)
    assert loaded == skills.Skill(
        name="ok-skill",
        frontmatter={"name": "ok-skill", "description": "Does a thing."},
        files=(
            skills.SkillFile("skill://ok-skill/SKILL.md", _GOOD.encode(), "text/markdown"),
            skills.SkillFile("skill://ok-skill/notes.txt", b"plain\n", "text/plain"),
            skills.SkillFile("skill://ok-skill/references/a.md", b"ref\n", "text/markdown"),
            skills.SkillFile(
                "skill://ok-skill/references/schema.json", b"{}\n", "application/json"
            ),
        ),
    )


def test_a_rule_line_in_the_body_does_not_end_the_frontmatter(tmp_path):
    """The frontmatter ends at the FIRST '---' line after the opening one: a Markdown
    rule further down is body text, as it is to the client-side reader (`_frontmatter`)."""
    text = _GOOD + "\nAbove the rule.\n\n---\n\nBelow it.\n"
    _write_skill(tmp_path, "ok-skill", text)
    (loaded,) = skills.load_skills(tmp_path)
    assert loaded.frontmatter == {"name": "ok-skill", "description": "Does a thing."}
    assert loaded.frontmatter == _frontmatter(text)
    assert loaded.files[0].data == text.encode()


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


# `load_skills` itself (#88): its two refusals were matched by no test, and no test put
# anything but skill directories at the root, so what it skips went unchecked.
def test_load_skills_refuses_a_missing_root_and_loads_a_present_one(tmp_path):
    _write_skill(tmp_path / "present", "ok-skill", _GOOD)
    (loaded,) = skills.load_skills(tmp_path / "present")
    assert loaded.name == "ok-skill"

    missing = tmp_path / "missing"
    with pytest.raises(skills.SkillError) as refused:
        skills.load_skills(missing)
    assert str(refused.value) == (
        f"skills root {missing} is missing (was it left out of the wheel?)"
    )


def test_load_skills_refuses_a_root_with_no_skills_and_loads_one_with_a_skill(tmp_path):
    """A root that holds only what the loader skips (a ``__pycache__`` directory and a
    stray file) holds no skills; add one skill directory and that skill alone loads."""
    root = tmp_path / "root"
    (root / "__pycache__").mkdir(parents=True)
    (root / "__pycache__" / "x.cpython-313.pyc").write_bytes(b"\x00")
    (root / "README.md").write_text("Not a skill.\n")
    with pytest.raises(skills.SkillError) as refused:
        skills.load_skills(root)
    assert str(refused.value) == f"skills root {root} holds no skills"

    _write_skill(root, "ok-skill", _GOOD)
    assert skills.load_skills(root) == (
        skills.Skill(
            name="ok-skill",
            frontmatter={"name": "ok-skill", "description": "Does a thing."},
            files=(skills.SkillFile("skill://ok-skill/SKILL.md", _GOOD.encode(), "text/markdown"),),
        ),
    )


def test_load_skills_skips_a_pycache_directory_and_a_stray_file_but_not_a_bad_skill(tmp_path):
    """Only a directory not named ``__pycache__`` is read as a skill: each of the other
    two, alone beside a good skill, is skipped (neither name passes the naming rule, so
    reading one as a skill would refuse the whole root). A third, real, bad skill
    directory is refused, so the skipping is by kind and name, not by failure."""
    for case in ("pycache", "stray", "bad"):
        _write_skill(tmp_path / case, "ok-skill", _GOOD)
    (tmp_path / "pycache" / "__pycache__").mkdir()
    (tmp_path / "stray" / "Notes_File.md").write_text("Not a skill.\n")
    _write_skill(tmp_path / "bad", "Bad_Dir", _GOOD.replace("ok-skill", "Bad_Dir"))

    for case in ("pycache", "stray"):
        assert [s.name for s in skills.load_skills(tmp_path / case)] == ["ok-skill"], case
    with pytest.raises(skills.SkillError) as refused:
        skills.load_skills(tmp_path / "bad")
    assert str(refused.value) == (
        f"{tmp_path / 'bad' / 'Bad_Dir'}: skill name 'Bad_Dir' breaks the naming rule "
        "^[a-z0-9]+(-[a-z0-9]+)*\\Z"
    )


# `SkillSet` built in the test (#88): the one `server.py` builds at import is made before
# mutmut forks a worker, so a test that reads through it never runs a mutant of
# `__init__`, `resources` or `read`.
def test_a_skill_set_refuses_two_skills_of_one_name_and_indexes_distinct_ones(tmp_path):
    alpha, beta = _two_skills(tmp_path).skills
    skill_set = skills.SkillSet((alpha, beta))
    assert skill_set.skills == (alpha, beta)
    # Every file of every skill reads back, by its own URI, as its own bytes.
    for skill in (alpha, beta):
        for f in skill.files:
            (content,) = skill_set.read(f.uri).contents
            assert content.text.encode() == f.data, f.uri

    with pytest.raises(skills.SkillError) as refused:
        skills.SkillSet((alpha, beta, alpha))
    assert str(refused.value) == "two skills share a name"


def test_a_skill_set_lists_one_whole_resource_per_skill_md(tmp_path):
    """One resource per SKILL.md, compared whole: name and description are the
    frontmatter's, the type is Markdown; a supporting file is not listed."""
    assert _two_skills(tmp_path).resources() == [
        types.Resource(
            uri="skill://alpha-skill/SKILL.md",
            name="alpha-skill",
            description="First skill.",
            mime_type="text/markdown",
        ),
        types.Resource(
            uri="skill://beta-skill/SKILL.md",
            name="beta-skill",
            description="Second skill.",
            mime_type="text/markdown",
        ),
    ]


def test_a_skill_set_reads_a_served_file_whole_and_refuses_an_unknown_uri(tmp_path):
    """A read is the file's text and type, cacheable publicly for 5 minutes; a URI it
    does not serve is INVALID_PARAMS, naming the URI."""
    skill_set = _two_skills(tmp_path)
    assert skill_set.read("skill://alpha-skill/references/more.md") == types.ReadResourceResult(
        contents=[
            types.TextResourceContents(
                uri="skill://alpha-skill/references/more.md",
                mime_type="text/markdown",
                text="See also.\n",
            )
        ],
        ttl_ms=300_000,
        cache_scope="public",
    )

    with pytest.raises(MCPError) as refused:
        skill_set.read("skill://alpha-skill/missing.md")
    assert (refused.value.code, refused.value.message) == (
        INVALID_PARAMS,
        "No resource is served at 'skill://alpha-skill/missing.md'",
    )


# The manifest's frontmatter is what a client compares with its own YAML parse of the
# SKILL.md bytes. Each line below was accepted, and served as a frontmatter YAML reads
# differently or not at all: a tab or a character YAML refuses passed (one that Python's
# `str.strip()` cut from the end, too), and a YAML bool or null word as a KEY became
# True, False or None there while the manifest said "on".
@pytest.mark.parametrize(
    "line",
    [
        "description: Does a thing.\x1c",  # Python strips it, YAML refuses it
        "description: Does\ta thing.",  # YAML: a tab cannot start a token
        "description: Does a thing.\t# note",  # a tab-led comment
        "description: Use:\twhen asked.",  # ':' then a tab is a mapping indicator
        "description: Does\x07a thing.",  # not printable: YAML's reader refuses it
        "description: Does a\u2028thing.",  # a Unicode line break inside the value
        "on: Does a thing.",  # YAML reads the key as True
        "no: Does a thing.",  # ... as False
        "null: Does a thing.",  # ... as None
    ],
)
def test_frontmatter_yaml_reads_differently_is_refused_and_a_plain_one_loads(tmp_path, line):
    def doc(extra: str) -> str:
        return f"---\nname: ok-skill\ndescription: Does a thing.\n{extra}\n---\n# Body\n"

    # Positive control: the same position holds a plain line that loads, and YAML agrees.
    plain = doc("note: Plain — Ünïcode, 100 % and a:b")
    _write_skill(tmp_path / "good", "ok-skill", plain)
    (loaded,) = skills.load_skills(tmp_path / "good")
    assert loaded.frontmatter == _frontmatter(plain)
    assert loaded.frontmatter["note"] == "Plain — Ünïcode, 100 % and a:b"

    text = doc(line).replace("description: Does a thing.\ndescription", "description")
    _write_skill(tmp_path / "bad", "ok-skill", text)
    with pytest.raises(skills.SkillError) as refused:
        skills.load_skills(tmp_path / "bad")
    assert str(refused.value) == f"{tmp_path / 'bad/ok-skill/SKILL.md'}: {_not_simple(line)}"


@pytest.mark.parametrize("space", ["\xa0", "\u3000"])  # no-break, ideographic
def test_a_trailing_space_python_strips_but_yaml_keeps_is_served_as_yaml_reads_it(tmp_path, space):
    """`str.strip()` cut these from the value; YAML strips only ' ', so the manifest said
    "Does a thing." where a client's parse said "Does a thing.\xa0"."""
    text = f"---\nname: ok-skill\ndescription: Does a thing.{space}  \n---\n# Body\n"
    _write_skill(tmp_path, "ok-skill", text)
    (loaded,) = skills.load_skills(tmp_path)
    assert loaded.frontmatter == _frontmatter(text)
    assert loaded.frontmatter["description"] == "Does a thing." + space


@pytest.mark.parametrize("rel", ["SKILL.md", "references/latin1.md"])
def test_a_file_that_is_not_utf8_is_a_skill_error_naming_it(tmp_path, rel):
    """It raised a bare UnicodeDecodeError that named no file, unlike every other refusal."""
    _write_skill(tmp_path / "good", "ok-skill", _GOOD, {"references/utf8.md": "Ünï\n".encode()})
    (loaded,) = skills.load_skills(tmp_path / "good")
    assert loaded.files[1].data.decode("utf-8") == "Ünï\n"

    files = {"SKILL.md": _GOOD.encode(), rel: "Caf\xe9\n".encode("latin-1")}
    root = tmp_path / "bad"
    _write_skill(root, "ok-skill", None, files)
    with pytest.raises(skills.SkillError) as refused:
        skills.load_skills(root)
    assert str(refused.value) == (
        f"{root / 'ok-skill' / rel}: not UTF-8 text "
        "('utf-8' codec can't decode byte 0xe9 in position 3: invalid continuation byte)"
    )


def test_frontmatter_is_parsed_from_the_bytes_that_are_served(tmp_path, monkeypatch):
    """SKILL.md was read twice: once for the frontmatter, again for the served bytes and
    their digest. A file rewritten between the two reads gave a manifest whose
    frontmatter disagreed with its own digest. One read now feeds both."""
    _write_skill(tmp_path, "ok-skill", _GOOD)
    skill_md = tmp_path / "ok-skill" / "SKILL.md"
    later = _GOOD.replace("Does a thing.", "Does another thing.").encode()
    real_read = Path.read_bytes
    reads: list[Path] = []

    def read_then_rewrite(self: Path) -> bytes:
        data = real_read(self)
        reads.append(self)
        if self == skill_md:
            self.write_bytes(later)  # an editor saves between the loader's reads
        return data

    monkeypatch.setattr(Path, "read_bytes", read_then_rewrite)
    (loaded,) = skills.load_skills(tmp_path)
    (served,) = loaded.files
    assert loaded.frontmatter == _frontmatter(served.data.decode())
    assert loaded.frontmatter == {"name": "ok-skill", "description": "Does a thing."}
    assert served.data == _GOOD.encode()
    assert reads == [skill_md]
    # Control: the rewrite happened, and a fresh load sees the new text whole.
    monkeypatch.undo()
    (reloaded,) = skills.load_skills(tmp_path)
    assert reloaded.files[0].data == later
    assert reloaded.frontmatter["description"] == "Does another thing."
