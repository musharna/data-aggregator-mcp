"""Agent Skills served over MCP (the `io.modelcontextprotocol/skills` extension).

Each directory under `skill_files/` is one skill: a `SKILL.md` with YAML
frontmatter plus any supporting files. They ship inside the wheel, so the
guidance a client loads always matches the server version that serves it.

Wire surface (spec: modelcontextprotocol/ext-skills, specification/beta):
`skills/list` and `skills/get` return manifests (URI, frontmatter, and the
sha256 digest + byte size of every file); the bytes themselves come through
`resources/read` on `skill://<name>/<path>` URIs. The client verifies size,
digest and frontmatter against the manifest, so all three are computed from
the exact bytes `resources/read` returns.

A malformed skill fails at server build, not at a client's first read: a
manifest that disagrees with the bytes is a verification failure the client
reports far from its cause.

This server already serves `dataresource://` resources, so `SkillSet` does not
own `resources/list|read`: the server's handlers ask it first and fall through
to their own resources for any URI that is not a skill file.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from mcp import MCPError, types
from mcp.server import Server, ServerRequestContext
from mcp_types.jsonrpc import INVALID_PARAMS

EXTENSION_ID = "io.modelcontextprotocol/skills"
SKILLS_ROOT = Path(__file__).parent / "skill_files"

# The skills only change with a release, so clients may cache for 5 minutes.
# "public": the content is the same for every caller.
_TTL_MS = 300_000
_CACHE_SCOPE: Literal["public"] = "public"

# Agent Skills naming rule: lowercase alphanumerics and single hyphens, <= 64.
_NAME_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*\Z")
_NAME_MAX = 64
# Claude Code refuses a text file over 100 KB or a skill over 400 KB. They are
# stricter than the spec's 16 MiB, and Claude Code is the client this serves.
MAX_FILE_BYTES = 100 * 1024
MAX_SKILL_BYTES = 400 * 1024

_MIME = {".md": "text/markdown", ".txt": "text/plain", ".json": "application/json"}


class SkillError(ValueError):
    """A shipped skill directory violates the format or the size limits."""


@dataclass(frozen=True)
class SkillFile:
    uri: str
    data: bytes
    mime_type: str

    @property
    def digest(self) -> str:
        return "sha256:" + hashlib.sha256(self.data).hexdigest()


@dataclass(frozen=True)
class Skill:
    name: str
    frontmatter: dict[str, Any]
    files: tuple[SkillFile, ...]

    @property
    def uri(self) -> str:
        return f"skill://{self.name}/SKILL.md"

    def manifest(self) -> dict[str, Any]:
        return {
            "uri": self.uri,
            "frontmatter": self.frontmatter,
            "resources": [
                {"uri": f.uri, "digest": f.digest, "size": len(f.data)} for f in self.files
            ],
        }


# Frontmatter is read without a YAML library (PyYAML is not a runtime
# dependency): only "key: text" lines whose text YAML would also read as that
# same plain string. Anything else fails loudly at import; the round-trip test
# re-parses each shipped SKILL.md with a real YAML parser and compares.
_FRONTMATTER_LINE = re.compile(r"([a-z][a-z0-9_-]*):[ ]+(\S.*)")
# An allow-list, not a list of YAML's special forms (review on #372: a deny-list
# of numbers and booleans missed dates, hex, octal and sexagesimal values). Every
# PyYAML implicit resolver other than bool and null needs a value that starts
# with a digit, a sign, '.', '~', '=' or '<'; so a value that starts with a
# letter and is not a bool or null word is read as the same string.
_STARTS_WITH_LETTER = re.compile(r"[A-Za-z]")
_YAML_WORDS = frozenset({"true", "false", "yes", "no", "on", "off", "y", "n", "null"})
# The characters YAML keeps, as they are, inside a one-line plain scalar: its printable
# set (PyYAML's reader refuses any other, e.g. "\x07") less the tab (YAML refuses one in
# a plain scalar) and its line breaks "\x85", "\u2028" and "\u2029", which end the value.
# Python's `str.strip()` and `\S` know other spaces ("\xa0", "\u3000") that YAML keeps.
_YAML_TEXT = re.compile(r"[\x20-\x7e\xa0-\u2027\u202a-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]*")


def _plain_scalar(value: str) -> bool:
    """True if YAML reads ``value`` as exactly this string."""
    return (
        bool(_YAML_TEXT.fullmatch(value))
        and bool(_STARTS_WITH_LETTER.match(value))
        and value.lower() not in _YAML_WORDS
        and ": " not in value
        and " #" not in value
        and not value.endswith(":")
    )


def _utf8(path: Path, data: bytes) -> str:
    """The file's text: it is served as text, so a non-UTF-8 file is refused, by name."""
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SkillError(f"{path}: not UTF-8 text ({exc})") from exc


def _parse_frontmatter(path: Path, data: bytes) -> dict[str, Any]:
    # YAML reads "\r\n" as one line break, and a Windows checkout (core.autocrlf=true)
    # writes every line that way; the bytes served and hashed stay the file's own.
    # A lone "\r" is left as it is: no line pattern below accepts it.
    text = _utf8(path, data).replace("\r\n", "\n")
    if not text.startswith("---\n"):
        raise SkillError(f"{path}: SKILL.md must start with a '---' frontmatter line")
    # The first "\n---\n" is the closing line, and its "\n" can be the opening
    # line's own: "---\n---\n" is an empty frontmatter, not an unclosed one. So the
    # frontmatter is text[3:end], and each "\n" in it starts one line.
    end = text.find("\n---\n")
    if end < 0:
        raise SkillError(f"{path}: frontmatter has no closing '---' line")
    meta: dict[str, Any] = {}
    for line in text[3:end].split("\n")[1:]:
        m = _FRONTMATTER_LINE.fullmatch(line)
        # YAML drops only the spaces after a value; a trailing tab is refused below.
        value = m.group(2).rstrip(" ") if m else ""
        # The key too: YAML reads a key "on" or "null" as True or None, not as "on".
        if not m or not _plain_scalar(m.group(1)) or not _plain_scalar(value) or m.group(1) in meta:
            raise SkillError(
                f"{path}: frontmatter line {line!r} is not a simple, unique 'key: text' "
                "line (no quotes, lists, ': ' or ' #' in the text)"
            )
        meta[m.group(1)] = value
    for key in ("name", "description"):
        if not isinstance(meta.get(key), str) or not meta[key].strip():
            raise SkillError(f"{path}: frontmatter needs a non-empty string {key!r}")
    return meta


def _load_one(skill_dir: Path) -> Skill:
    name = skill_dir.name
    if len(name) > _NAME_MAX or not _NAME_RE.match(name):
        raise SkillError(
            f"{skill_dir}: skill name {name!r} breaks the naming rule {_NAME_RE.pattern}"
        )
    skill_md = skill_dir / "SKILL.md"
    if not skill_md.is_file():
        raise SkillError(f"{skill_dir}: no SKILL.md")
    # Read once: the frontmatter is parsed from the bytes that are served and hashed,
    # so a file rewritten while the server starts cannot make the two disagree.
    skill_md_data = skill_md.read_bytes()
    frontmatter = _parse_frontmatter(skill_md, skill_md_data)
    if frontmatter["name"] != name:
        # The spec requires the URI's last path segment to equal frontmatter.name.
        raise SkillError(
            f"{skill_md}: frontmatter name {frontmatter['name']!r} != directory name {name!r}"
        )
    files = []
    for path in sorted(p for p in skill_dir.rglob("*") if p.is_file()):
        rel = path.relative_to(skill_dir).as_posix()
        if "__pycache__" in rel.split("/"):
            continue
        mime = _MIME.get(path.suffix)
        if mime is None:
            raise SkillError(f"{path}: unsupported file type {path.suffix!r}; text files only")
        data = skill_md_data if path == skill_md else path.read_bytes()
        _utf8(path, data)
        if len(data) > MAX_FILE_BYTES:
            raise SkillError(f"{path}: {len(data)} bytes > {MAX_FILE_BYTES} per-file limit")
        files.append(SkillFile(uri=f"skill://{name}/{rel}", data=data, mime_type=mime))
    total = sum(len(f.data) for f in files)
    if total > MAX_SKILL_BYTES:
        raise SkillError(f"{skill_dir}: {total} bytes > {MAX_SKILL_BYTES} per-skill limit")
    return Skill(name=name, frontmatter=frontmatter, files=tuple(files))


def load_skills(root: Path = SKILLS_ROOT) -> tuple[Skill, ...]:
    if not root.is_dir():
        raise SkillError(f"skills root {root} is missing (was it left out of the wheel?)")
    skills = tuple(
        _load_one(d) for d in sorted(root.iterdir()) if d.is_dir() and d.name != "__pycache__"
    )
    if not skills:
        raise SkillError(f"skills root {root} holds no skills")
    return skills


class SkillsGetParams(types.RequestParams):
    uri: str


def _unknown(what: str, uri: str) -> MCPError:
    return MCPError(code=INVALID_PARAMS, message=f"No {what} is served at {uri!r}")


class SkillSet:
    """The loaded skills, indexed for the two skills methods and resource reads."""

    def __init__(self, skills: tuple[Skill, ...]) -> None:
        self.skills = skills
        self._by_skill_uri = {s.uri: s for s in skills}
        self._by_file_uri = {f.uri: f for s in skills for f in s.files}
        if len(self._by_skill_uri) != len(skills):
            raise SkillError("two skills share a name")

    def _envelope(self, **body: Any) -> dict[str, Any]:
        return {"resultType": "complete", **body, "ttlMs": _TTL_MS, "cacheScope": _CACHE_SCOPE}

    def resources(self) -> list[types.Resource]:
        """One resource per SKILL.md, as the spec asks (name/description = frontmatter)."""
        return [
            types.Resource(
                uri=s.uri,
                name=s.name,
                description=s.frontmatter["description"],
                mime_type="text/markdown",
            )
            for s in self.skills
        ]

    def owns(self, uri: str) -> bool:
        """True for any `skill://` URI: an unknown one is this module's error to raise."""
        return uri.startswith("skill://")

    def read(self, uri: str) -> types.ReadResourceResult:
        f = self._by_file_uri.get(uri)
        if f is None:
            raise _unknown("resource", uri)
        return types.ReadResourceResult(
            contents=[
                types.TextResourceContents(
                    uri=f.uri, mime_type=f.mime_type, text=f.data.decode("utf-8")
                )
            ],
            ttl_ms=_TTL_MS,
            cache_scope=_CACHE_SCOPE,
        )

    def register(self, server: Server) -> None:
        """Add the extension and its two methods. Resources stay with the server."""

        async def _skills_list(
            ctx: ServerRequestContext, params: types.PaginatedRequestParams
        ) -> dict[str, Any]:
            # A handful of skills: one page, so a cursor is never issued.
            return self._envelope(skills=[s.manifest() for s in self.skills])

        async def _skills_get(ctx: ServerRequestContext, params: SkillsGetParams) -> dict[str, Any]:
            skill = self._by_skill_uri.get(params.uri)
            if skill is None:
                raise _unknown("skill", params.uri)
            return self._envelope(skill=skill.manifest())

        server.add_request_handler("skills/list", types.PaginatedRequestParams, _skills_list)
        server.add_request_handler("skills/get", SkillsGetParams, _skills_get)
        server.extensions[EXTENSION_ID] = {}
