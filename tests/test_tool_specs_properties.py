"""Properties of ``tool_specs``: the prompt renderer, the prefix note and the schema walk,
driven with generated input (Hypothesis), plus table-driven invariants of the served specs.

Each oracle is written apart from the code it checks (a word split, not the module's regex;
the JSON decoder, not the module's walk), so a gap in one is not shared by the other.
Deterministic (``derandomize=True``) and offline: nothing here does I/O.
"""

from __future__ import annotations

import json
import re

import jsonschema
import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st
from mcp import MCPError, types
from mcp.types import INVALID_PARAMS

from data_aggregator_mcp import tool_specs

_FAST = settings(derandomize=True, database=None, max_examples=300, deadline=None)

_NAMES = [t.name for t in tool_specs.TOOLS]
_TOOLS = {t.name: t for t in tool_specs.TOOLS}
_PROMPTS = {p.name: p for p in tool_specs.PROMPTS}
_MARK = "mcp__data-aggregator__"


# --- the prompt renderer ---------------------------------------------------------------

_value = st.one_of(
    st.text(max_size=12),
    st.sampled_from(["", " ", "\t\n", "　", " maize ", "Zea mays", "a'b", "{x}", "%s"]),
)
_arg_name = st.one_of(
    st.sampled_from(sorted({a.name for p in tool_specs.PROMPTS for a in p.arguments or []})),
    st.text(min_size=1, max_size=6),
)
_prompt_name = st.one_of(st.sampled_from(sorted(_PROMPTS)), st.text(max_size=8))


def _expected_refusal(name: str, args: dict[str, str]) -> bool:
    prompt = _PROMPTS.get(name)
    if prompt is None:
        return True
    declared = {a.name for a in prompt.arguments or []}
    if set(args) - declared:
        return True
    return any(a.required and not args.get(a.name, "").strip() for a in prompt.arguments or [])


@_FAST
@given(_prompt_name, st.dictionaries(_arg_name, _value, max_size=3))
@example("find_data", {"topic": "maize", "organism": "   "})
@example("find_data", {"topic": " \n"})
@example("find_data", {"topic": "maize", "organsim": "Zea mays"})
@example("no_such_prompt", {})
def test_a_prompt_renders_every_value_trimmed_or_is_refused_as_invalid_params(name, args):
    """The whole contract of ``prompt_text``: an unknown prompt, an undeclared argument and
    a blank required one are refused as -32602 and nothing else is raised; otherwise every
    non-blank value appears trimmed, and the text names no blank optional argument."""
    if _expected_refusal(name, args):
        with pytest.raises(MCPError) as refused:
            tool_specs.prompt_text(name, args)
        assert refused.value.code == INVALID_PARAMS
        return
    text = tool_specs.prompt_text(name, args)
    assert text and text == text.strip()
    for value in args.values():
        if value.strip():
            assert value.strip() in text
    if "organism" in args and not args["organism"].strip():
        assert "organism='" not in text


@_FAST
@given(st.sampled_from(sorted(_PROMPTS)), st.data())
def test_a_blank_optional_argument_renders_as_if_absent(name, data):
    prompt = _PROMPTS[name]
    required = {
        a.name: data.draw(st.text(min_size=1).filter(str.strip))
        for a in prompt.arguments or []
        if a.required
    }
    optional = [a.name for a in prompt.arguments or [] if not a.required]
    blank = {o: data.draw(st.sampled_from(["", " ", "\t\n ", " "])) for o in optional}
    assert tool_specs.prompt_text(name, {**required, **blank}) == tool_specs.prompt_text(
        name, required
    )
    # Positive control: a padded required value renders as its trimmed self.
    padded = {k: f"  {v}\n" for k, v in required.items()}
    assert tool_specs.prompt_text(name, padded) == tool_specs.prompt_text(name, required)


def test_every_prompt_argument_a_required_check_reads_is_declared():
    for prompt in tool_specs.PROMPTS:
        names = [a.name for a in prompt.arguments or []]
        assert len(names) == len(set(names)), prompt.name
        assert any(a.required for a in prompt.arguments or []), prompt.name
    assert len(_PROMPTS) == len(tool_specs.PROMPTS)  # prompt names are unique


# --- the prefix note -------------------------------------------------------------------

_TOKENS = [
    *_NAMES,
    "Resolve",
    "FETCH",
    "resolved",
    "prefetch",
    "fetch_files",
    "re-search",
    "probe",
    "a",
    "id",
    "e.g.",
    ". ",
    ".",
    " ",
    "  ",
    "\n",
    ", ",
]
_text = st.lists(st.sampled_from(_TOKENS), max_size=12).map("".join)


def _names_another_word(own: str, text: str) -> int | None:
    """Where the first other tool's name starts, by splitting on word characters."""
    return next(
        (m.start() for m in re.finditer(r"\w+", text) if m.group().lower() in set(_NAMES) - {own}),
        None,
    )


def _tool(name: str, description: str | None, param: str) -> types.Tool:
    schema = {"type": "object", "properties": {"x": {"type": "string", "description": param}}}
    return types.Tool(name=name, description=description, input_schema=schema)


@_FAST
@given(st.sampled_from([*_NAMES, "probe"]), st.one_of(st.none(), _text), _text)
@example("resolve", "", "as resolve returns it")
@example("resolve", None, "as fetch returns it")
@example("probe", "Reads. Resolve ids first.", "an id")
def test_the_prefix_note_is_added_once_before_the_first_other_name_and_nothing_else_moves(
    name, description, param
):
    text = description or ""
    out = tool_specs._with_prefix_note(_tool(name, description, param))
    first = _names_another_word(name, text)
    in_param = _names_another_word(name, param) is not None
    if first is None and not in_param:
        assert out == text  # no other tool named: the description is untouched
        return
    assert out.count(tool_specs.PREFIX_NOTE.rstrip()) == 1
    if first is None:
        # Closes the description: after its last character and one space, or alone.
        assert (
            out == (text.rstrip() + " " if text.strip() else "") + tool_specs.PREFIX_NOTE.rstrip()
        )
    else:
        at = out.index(tool_specs.PREFIX_NOTE)
        assert out[:at] + out[at + len(tool_specs.PREFIX_NOTE) :] == text  # only inserted
        assert at == 0 or out[:at].endswith(". ")  # it opens a sentence
        assert at <= first  # before the first other name
        assert _names_another_word(name, out[:at]) is None  # and in no sentence before it
    # It never adds whitespace at either end the description did not have.
    assert not out[:1].isspace() or text[:1].isspace()
    assert not out[-1:].isspace() or text[-1:].isspace()


def test_every_served_description_carries_the_note_at_most_once_and_names_a_real_tool():
    for tool in tool_specs.TOOLS:
        desc = tool.description or ""
        assert desc.count(tool_specs.PREFIX_NOTE.strip()) <= 1, tool.name
        assert desc == desc.strip(), tool.name
        for shown in re.findall(_MARK + r"(\w+)", desc):
            assert shown in _TOOLS, shown


# --- the schema walk -------------------------------------------------------------------

_json = st.recursive(
    st.one_of(st.none(), st.booleans(), st.integers(), st.text(max_size=5)),
    lambda inner: st.one_of(
        st.lists(inner, max_size=4),
        st.dictionaries(
            st.sampled_from(["description", "properties", "items", "anyOf", "x", "type"]),
            inner,
            max_size=4,
        ),
    ),
    max_leaves=20,
)


def _decoded_descriptions(schema: object) -> list[str]:
    found: list[str] = []

    def collect(pairs: list[tuple[str, object]]) -> dict:
        found.extend(v for k, v in pairs if k == "description" and isinstance(v, str))
        return dict(pairs)

    json.loads(json.dumps(schema), object_pairs_hook=collect)
    return found


@_FAST
@given(_json)
@example({"description": {"description": "inner"}})
@example([{"description": 1}, {"description": "s"}])
def test_the_schema_walk_finds_what_the_json_decoder_finds(schema):
    assert sorted(tool_specs._schema_descriptions(schema)) == sorted(_decoded_descriptions(schema))


# --- table-driven invariants of the served specs ----------------------------------------


@pytest.mark.parametrize("tool", tool_specs.TOOLS, ids=lambda t: t.name)
def test_every_tool_schema_is_valid_closed_and_its_defaults_satisfy_it(tool):
    """A default the property's own schema refuses (a size above maximum, a rank outside
    its enum) is a value the server applies that a client could never send."""
    schema = tool.input_schema
    jsonschema.validators.validator_for(schema).check_schema(schema)
    if tool.output_schema is not None:
        jsonschema.validators.validator_for(tool.output_schema).check_schema(tool.output_schema)
    assert schema["type"] == "object" and schema["additionalProperties"] is False
    props = schema["properties"]
    assert set(schema.get("required", [])) <= set(props)
    for name, prop in props.items():
        assert isinstance(prop.get("description"), str) or "enum" in prop, name
        if "default" in prop:
            jsonschema.validate(prop["default"], prop)
    # The defaults together are an accepted call once the required arguments are given.
    call = {k: p["default"] for k, p in props.items() if "default" in p}
    call.update(
        {k: "x" if props[k]["type"] == "string" else ["a", "b"] for k in schema.get("required", [])}
    )
    if tool.name == "operate":
        call["op"] = "schema"
    jsonschema.validate(call, schema)


def test_a_default_outside_its_schema_is_what_the_default_check_refuses():
    """Positive control for the check above: it refuses a planted bad default."""
    size = dict(_TOOLS["search"].input_schema["properties"]["size"])
    jsonschema.validate(size["default"], size)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(size["maximum"] + 1, size)


def test_tool_names_are_unique_and_the_name_pattern_matches_exactly_them():
    assert len(_NAMES) == len(set(_NAMES))
    for name in _NAMES:
        assert re.fullmatch(r"[a-z_]+", name)
        assert tool_specs._TOOL_NAME.fullmatch(name.upper())
    assert tool_specs._TOOL_NAME.search("prefetch fetch_files resolved") is None  # control


def test_hand_written_numbers_and_lists_agree_with_the_modules_that_enforce_them():
    """Values written into description text (or an enum) rather than read from the module
    that applies them: each is pinned here so changing one side fails until the other is."""
    from data_aggregator_mcp import health, license_compat, operate, router, sources

    search = _TOOLS["search"].input_schema["properties"]
    size = search["size"]
    assert (
        f"({size['minimum']}-{size['maximum']}, default {size['default']})" in (size["description"])
    )
    listed = re.search(r"Available: ([^.]*)\.", search["sources"]["description"])
    assert (
        listed
        and listed[1].split(", ")
        and set(listed[1].split(", "))
        == set(router._select(None))
        == {s.name for s in sources.SOURCES}
    )
    assert set(search["kind"]["enum"]) == router._VALID_KINDS

    op = _TOOLS["operate"].input_schema["properties"]
    assert tuple(op["op"]["enum"]) == operate.OPERATE_MODES
    assert op["n"]["default"] == operate.DEFAULT_ROWS

    ids = _TOOLS["relate"].input_schema["properties"]["ids"]
    assert ids["maxItems"] == router.RELATE_MAX_IDS
    lo_hi = f"{ids['minItems']}-{ids['maxItems']}"
    assert lo_hi in ids["description"] and lo_hi in _TOOLS["relate"].description

    use = _TOOLS["resolve"].input_schema["properties"]["use"]["description"]
    assert set(re.findall(r"'([a-z-]+)'", use)) == set(license_compat.INTENTS)

    health_desc = _TOOLS["list_sources"].input_schema["properties"]["check_health"]["description"]
    probed = re.search(r"probe (\d+) sources \(([^)]*)\)", health_desc)
    assert probed and int(probed[1]) == len(health._PROBE_TARGETS)
    assert probed[2].split(", ") == list(health._PROBE_TARGETS)
