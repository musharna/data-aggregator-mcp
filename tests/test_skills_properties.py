"""Property-based tests of the skills loader (Hypothesis).

The oracle for frontmatter is the one a client uses: a YAML parser re-reading the
SKILL.md bytes `resources/read` serves. The loader may refuse any line it likes; what
it accepts, it must read exactly as YAML does. The oracle for the manifest is the bytes
`SkillSet.read` returns: size and digest are recomputed from them, never taken from
the `Skill` the manifest came from.

Deterministic (``derandomize=True``, no example database) and bounded, like
``test_fuzz_properties.py``, so it runs in the ordinary suite. A temporary directory is
made per example (not ``tmp_path``, which is one directory for every example).
"""

from __future__ import annotations

import hashlib
import re
import tempfile
from pathlib import Path
from typing import Any

import pytest
import yaml
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st
from mcp import MCPError
from mcp_types.jsonrpc import INVALID_PARAMS

from data_aggregator_mcp import skills

_FAST = settings(
    max_examples=300,
    derandomize=True,
    database=None,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)

_NBSP, _IDEOGRAPHIC_SPACE, _LINE_SEPARATOR, _NEL = chr(0xA0), chr(0x3000), chr(0x2028), chr(0x85)

# Characters YAML gives a meaning to, mixed with any character UTF-8 can encode, so that
# generated lines reach the indicators, the whitespace YAML and Python disagree on, and
# the characters YAML's reader refuses.
_SIGNIFICANT = list(" \t\r:#-'\"[]{}|>!&*%@`,?.~=<\x07\x1c\x7f") + [
    _NBSP,
    _IDEOGRAPHIC_SPACE,
    _LINE_SEPARATOR,
    _NEL,
    chr(0xFEFF),
]
_ANY_CHAR = st.one_of(st.sampled_from(_SIGNIFICANT), st.characters(codec="utf-8"))
_KEY = st.one_of(
    st.from_regex(r"[a-z][a-z0-9_-]{0,8}", fullmatch=True),
    st.sampled_from(sorted(skills._YAML_WORDS)),
)


def _yaml_frontmatter(text: str) -> Any:
    """What a client reads: YAML's parse of the block between the '---' lines."""
    return yaml.safe_load(text[4 : text.index("\n---\n", 3)]) or {}


def _doc(*lines: str) -> str:
    return "---\n" + "".join(f"{line}\n" for line in lines) + "---\n# Body\n"


def _accepted(text: str) -> dict[str, Any] | None:
    try:
        return skills._parse_frontmatter(Path("SKILL.md"), text.encode("utf-8"))
    except skills.SkillError:
        return None


@_FAST
@given(key=_KEY, value=st.text(_ANY_CHAR, max_size=16))
# The lines the loader used to accept and serve differently from YAML (2026-12-15).
@example(key="description", value="Does\ta thing.")
@example(key="note", value="Text" + _NBSP)
@example(key="note", value="Text" + _IDEOGRAPHIC_SPACE)
@example(key="note", value="Text\x1c")
@example(key="note", value="a" + _LINE_SEPARATOR + "b")
@example(key="on", value="Text")
@example(key="null", value="Text")
def test_an_accepted_frontmatter_line_reads_as_yaml_reads_it(key, value):
    # Positive control: a plain line in the same position is accepted, and YAML agrees.
    control = _doc("name: ok-skill", "description: Does a thing.", "note: Plain, 100 % a:b")
    assert _accepted(control) == _yaml_frontmatter(control)
    assert _accepted(control) == {
        "name": "ok-skill",
        "description": "Does a thing.",
        "note": "Plain, 100 % a:b",
    }

    text = _doc("name: ok-skill", "description: Does a thing.", f"{key}: {value}")
    served = _accepted(text)
    if served is not None:
        assert served == _yaml_frontmatter(text)


# Ordinary prose: what a skill's description is made of. The allow-list must not refuse
# it, or the loader is right only by refusing everything.
_PROSE = st.text(
    st.one_of(
        st.sampled_from(list("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789")),
        st.sampled_from(list(" .,;()'/-+%&!?\"*[]{}")),
        st.sampled_from(["é", "ü", "ß", "—", "–", "µ", "→", "数", "😀"]),
    ),
    max_size=40,
)


@_FAST
@given(head=st.from_regex(r"[A-Za-z]", fullmatch=True), rest=_PROSE)
def test_prose_that_starts_with_a_letter_is_accepted_and_read_as_yaml_reads_it(head, rest):
    value = (head + rest).rstrip(" ")
    if value.lower() in skills._YAML_WORDS or value.endswith(":"):
        value += " x"  # a YAML bool or null word alone is not prose
    text = _doc("name: ok-skill", f"description: {value}")
    assert _accepted(text) == _yaml_frontmatter(text) == {"name": "ok-skill", "description": value}

    # Negative control: the same prose after a tab, which YAML refuses, is refused.
    assert _accepted(_doc("name: ok-skill", f"description: {head}\t{rest}")) is None


@_FAST
@given(
    data=st.one_of(
        st.binary(max_size=64),
        st.binary(max_size=48).map(lambda b: b"---\n" + b),
        st.lists(st.tuples(_KEY, st.text(_ANY_CHAR, max_size=10)), max_size=4).map(
            lambda kv: _doc(*(f"{k}: {v}" for k, v in kv)).encode("utf-8")
        ),
    )
)
@example(data=b"---\nname: ok\ndescription: Caf\xe9\n---\n")  # not UTF-8
def test_any_skill_md_bytes_load_as_yaml_reads_them_or_raise_skill_error(data):
    # Positive control: well-formed bytes load.
    assert _accepted(_doc("name: ok-skill", "description: Does a thing.")) is not None
    try:
        meta = skills._parse_frontmatter(Path("SKILL.md"), data)
    except skills.SkillError as exc:
        assert str(exc).startswith("SKILL.md: ")  # names the file
        return
    text = data.decode("utf-8")
    assert meta == _yaml_frontmatter(text)
    assert isinstance(meta["name"], str) and meta["name"].strip()
    assert isinstance(meta["description"], str) and meta["description"].strip()


# A supporting file path: up to two directory levels and a served suffix. Directory names
# carry no '.', so a directory and a file can never share a path.
_SEGMENT = st.from_regex(r"[a-z0-9_-]{1,6}", fullmatch=True)
_REL = st.builds(
    lambda dirs, stem, suffix: "/".join([*dirs, stem + suffix]),
    st.lists(_SEGMENT, max_size=2),
    _SEGMENT,
    st.sampled_from(sorted(skills._MIME)),
)
_SKILL_NAME = st.from_regex(r"[a-z][a-z0-9]{0,5}(-[a-z0-9]{1,4}){0,2}", fullmatch=True).filter(
    lambda n: n not in skills._YAML_WORDS
)
_SKILL = st.tuples(
    _SKILL_NAME,
    st.dictionaries(_REL, st.text(st.characters(codec="utf-8"), max_size=60), max_size=4),
)


def _sha256(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


@_FAST
@given(tree=st.lists(_SKILL, min_size=1, max_size=3, unique_by=lambda s: s[0]))
def test_every_manifest_entry_matches_the_bytes_read_serves(tree):
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        written: dict[str, dict[str, bytes]] = {}
        for name, extra in tree:
            files = {"SKILL.md": _doc(f"name: {name}", "description: Generated.").encode()}
            files.update({rel: text.encode("utf-8") for rel, text in extra.items()})
            for rel, data in files.items():
                (root / name / rel).parent.mkdir(parents=True, exist_ok=True)
                (root / name / rel).write_bytes(data)
            written[name] = files
        skill_set = skills.SkillSet(skills.load_skills(root))

    assert [s.name for s in skill_set.skills] == sorted(written)
    for skill in skill_set.skills:
        manifest = skill.manifest()
        assert manifest["uri"] == f"skill://{skill.name}/SKILL.md"
        uris = [r["uri"] for r in manifest["resources"]]
        prefix = f"skill://{skill.name}/"
        assert uris == [prefix + rel for rel in sorted(written[skill.name], key=Path)]
        for res in manifest["resources"]:
            (content,) = skill_set.read(res["uri"]).contents
            assert skill_set.owns(res["uri"])
            served = content.text.encode("utf-8")
            assert served == written[skill.name][res["uri"].removeprefix(prefix)]
            assert (res["size"], res["digest"]) == (len(served), _sha256(served))
        skill_md = skill_set.read(manifest["uri"]).contents[0].text
        assert manifest["frontmatter"] == _yaml_frontmatter(skill_md)

        # Negative control, same skill: a URI it does not serve is refused, by name.
        missing = f"{prefix}missing/none.md"
        with pytest.raises(MCPError) as refused:
            skill_set.read(missing)
        assert refused.value.code == INVALID_PARAMS
        assert refused.value.message == f"No resource is served at {missing!r}"


_NAME_RULE = re.compile(r"[a-z0-9]+(-[a-z0-9]+)*")


@_FAST
@given(
    name=st.one_of(
        st.text(st.sampled_from(list("ab9-_A")), min_size=1, max_size=8),
        st.integers(60, 70).map(lambda n: "a" * n),
        _SKILL_NAME,
    )
)
def test_a_skill_loads_only_if_its_name_keeps_the_naming_rule(name):
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / name).mkdir()
        (root / name / "SKILL.md").write_text(_doc(f"name: {name}", "description: Generated."))
        try:
            (loaded,) = skills.load_skills(root)
        except skills.SkillError as exc:
            loaded = None
            assert str(exc).startswith(str(root / name))
    rule = bool(_NAME_RULE.fullmatch(name)) and len(name) <= 64
    if loaded is None:
        # Refused: the rule is broken, or YAML would not read the name as this string.
        assert not rule or yaml.safe_load(f"name: {name}")["name"] != name or not name[0].isalpha()
    else:
        assert rule and loaded.name == loaded.frontmatter["name"] == name
    # Positive control: a generated rule-keeping name always loads.
    if re.fullmatch(r"[a-z][a-z0-9-]*", name) and rule and name not in skills._YAML_WORDS:
        assert loaded is not None
