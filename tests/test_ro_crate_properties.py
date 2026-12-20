"""Properties of the RO-Crate export over generated records (Hypothesis).

The oracle is RO-Crate 1.1 as this module states it and the validator reads it: a
flattened graph (one node per ``@id``, nested objects only ``{"@id"}``), every reference
resolving to an entity, a root with a name, a description, a licence and an ISO 8601
``datePublished`` (checked with the validator's own pattern, read from its installed
profile), and each record field mapped as ``render``'s docstrings say. Deterministic
(``derandomize=True``, no example database) and bounded, so it runs in the ordinary
suite. No network.
"""

from __future__ import annotations

import copy
import json
import re
from datetime import UTC, datetime, timedelta, timezone
from importlib import resources
from typing import Any
from urllib.parse import unquote

import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from data_aggregator_mcp import ro_crate
from data_aggregator_mcp.croissant import _file_id
from data_aggregator_mcp.license_compat import normalize_spdx
from data_aggregator_mcp.models import Creator, DataResource, FileEntry

_SETTINGS = settings(
    max_examples=200,
    derandomize=True,
    database=None,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)
_NOW = datetime(2026, 10, 3, 21, 30, tzinfo=UTC)

# rocrate-validator's RO-Crate 1.1 REQUIRED pattern for the root's datePublished (check
# 8.4), read from the installed profile so the property tracks the validator, not a copy.
_PROFILE = resources.files("rocrate_validator") / "profiles/ro-crate/1.1/must"
_TTL = (_PROFILE / "2_root_data_entity_metadata.ttl").read_text()
[_TTL_PATTERN] = re.findall(r'sh:path schema_org:datePublished ;\s*sh:pattern "([^"]+)" ;', _TTL)
_ISO_8601 = re.compile(_TTL_PATTERN.replace("\\\\", "\\"))
_TIMESTAMP = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z\Z")


def test_the_validator_pattern_is_the_one_read() -> None:
    """Control for ``_ISO_8601``: it takes the dates RO-Crate does and refuses the rest."""
    for good in ("2024", "0999", "2026-10-03", "2026-10-03T21:30:00Z"):
        assert _ISO_8601.match(good), good
    for bad in ("999", "1", "-3", "12345", "3 Oct 2026", ""):
        assert not _ISO_8601.match(bad), bad


# --- strategies ---------------------------------------------------------------------

_text = st.text(max_size=16)
_blankish = st.sampled_from(["", " ", "\t\n", " ", "　 "])
# The ids render reserves for its own entities. A URL-less file's id is its name
# percent-encoded, so only one named "ro-crate-metadata.json" still collides with that
# entity (see the PR's "Needs owner decision"); the uniqueness property draws file names
# apart from all of them, and both outcomes are pinned below.
_RESERVED = ("./", "ro-crate-metadata.json", "#license")
_ORCIDS = ["0000-0002-1825-0097", "0000-0001-8499-824X", "0000-0003-1415-9269"]
_creators = st.lists(
    st.builds(Creator, name=_text, orcid=st.none() | st.sampled_from(_ORCIDS)), max_size=6
)
_file_name = st.sampled_from(["a.csv", "b.bin", "dir/c.txt", "d e.tsv", "é.json"]) | st.text(
    min_size=1, max_size=12
).filter(lambda s: s not in _RESERVED and not s.startswith("#author-"))
_file_url = st.none() | st.just("") | st.sampled_from(["https://x/a", "https://x/b", "ftp://y/c"])
_files = st.lists(
    st.builds(
        FileEntry,
        name=_file_name,
        url=_file_url,
        mime=st.none() | st.just("") | st.sampled_from(["text/csv", "application/zip"]),
        size=st.none() | st.integers(min_value=0, max_value=2**63),
    ),
    max_size=6,
)
_licences = (
    st.none()
    | _blankish
    | _text
    | st.sampled_from(["cc-by-4.0", "CC BY 4.0", "MIT", " CC0-1.0 ", "Custom terms v2", "spdx:"])
)
_records = st.builds(
    DataResource,
    id=st.sampled_from(["zenodo:1", "datacite:10.1/x", "pdb:4HHB"]),
    source=st.sampled_from(["zenodo", "datacite", "pdb", ""]),
    kind=st.just("dataset"),
    title=_text,
    description=st.none() | _blankish | _text,
    doi=st.none() | st.sampled_from(["10.5281/zenodo.1", "10.1/x"]),
    year=st.none() | st.integers(min_value=-20000, max_value=20000),
    license=_licences,
    creators=_creators,
    files=_files,
)
_aware = st.datetimes(
    min_value=datetime(2, 1, 1), max_value=datetime(9998, 12, 31), timezones=st.timezones()
)


# --- helpers ------------------------------------------------------------------------


def _nested(value: Any) -> list[dict[str, Any]]:
    if isinstance(value, dict):
        return [value, *(o for v in value.values() for o in _nested(v))]
    if isinstance(value, list):
        return [o for v in value for o in _nested(v)]
    return []


def _by_id(crate: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {e["@id"]: e for e in crate["@graph"]}


def _first_by(items: list[Any], key: Any) -> dict[str, Any]:
    """The first item for each key, in first-appearance order."""
    out: dict[str, Any] = {}
    for item in items:
        out.setdefault(key(item), item)
    return out


def _person_id(c: Creator, i: int) -> str:
    return f"https://orcid.org/{c.orcid}" if c.orcid else f"#author-{i}"


# --- properties ---------------------------------------------------------------------


@_SETTINGS
@given(_records)
@example(
    DataResource(
        id="zenodo:1",
        source="zenodo",
        kind="dataset",
        title="t",
        year=999,
        license=" ",
        description="\t",
        files=[FileEntry(name="a", url="https://x/a"), FileEntry(name="b", url="https://x/a")],
    )
)
def test_a_crate_is_a_flat_graph_of_unique_resolving_ids(r: DataResource) -> None:
    crate = ro_crate.render(r, created=_NOW)
    json.dumps(crate)
    assert crate["@context"] == ro_crate.CONTEXT
    graph = crate["@graph"]
    ids = [e["@id"] for e in graph]
    assert len(ids) == len(set(ids)), ids
    # flattened: a nested object is only a reference, and every reference resolves
    refs = set()
    for ent in graph:
        for key, value in ent.items():
            for obj in _nested(value):
                assert set(obj) == {"@id"}, (ent["@id"], key, obj)
                if key != "conformsTo":
                    refs.add(obj["@id"])
    assert refs <= set(ids)


@_SETTINGS
@given(_records)
def test_the_root_has_what_ro_crate_requires(r: DataResource) -> None:
    graph = ro_crate.render(r, created=_NOW)["@graph"]
    assert graph[0] == {
        "@id": "ro-crate-metadata.json",
        "@type": "CreativeWork",
        "conformsTo": {"@id": ro_crate.CONFORMS_TO},
        "about": {"@id": "./"},
    }
    root = graph[1]
    assert root["@id"] == "./"
    assert root["@type"] == "Dataset"
    assert root["name"] == r.title
    assert root["description"].strip()
    if r.description and r.description.strip():
        assert root["description"] == r.description
    assert _ISO_8601.match(root["datePublished"]), root["datePublished"]
    if r.year is not None and 1 <= r.year <= 9999:
        assert int(root["datePublished"]) == r.year
    else:
        assert root["datePublished"] == "2026-10-03"
    assert root.get("identifier") == (f"https://doi.org/{r.doi}" if r.doi else None)
    assert root["license"] == {"@id": graph[2]["@id"]}


@_SETTINGS
@given(_records)
def test_the_licence_entity_names_only_what_the_source_stated(r: DataResource) -> None:
    licence = ro_crate.render(r, created=_NOW)["@graph"][2]
    assert licence["@type"] == "CreativeWork"
    stated = r.license if r.license and r.license.strip() else None
    spdx = normalize_spdx(stated)
    if stated is None:
        assert licence["@id"] == "#license"
        assert licence["name"] == "No licence stated"
    elif spdx is not None:
        assert licence == {"@id": ro_crate.SPDX_BASE + spdx, "@type": "CreativeWork", "name": spdx}
    else:
        assert licence["@id"] == "#license"
        assert licence["name"] == stated


@_SETTINGS
@given(_records)
def test_authors_and_files_are_one_entity_each_in_listed_order(r: DataResource) -> None:
    crate = ro_crate.render(r, created=_NOW)
    root, by_id = crate["@graph"][1], _by_id(crate)

    persons = _first_by([(_person_id(c, i), c) for i, c in enumerate(r.creators)], lambda p: p[0])
    assert [ref["@id"] for ref in root.get("author", [])] == list(persons)
    assert ("author" in root) == bool(r.creators)
    for pid, (_, c) in persons.items():
        assert by_id[pid] == {"@id": pid, "@type": "Person", "name": c.name}

    # A URL-less file's @id is its name as a percent-encoded relative path (RO-Crate 1.1).
    files = _first_by(r.files, lambda f: f.url or _file_id(f.name))
    assert root["hasPart"] == [{"@id": fid} for fid in files]
    for fid, f in files.items():
        if not f.url:
            assert "#" not in fid and unquote(fid) == f.name, fid
        expected: dict[str, Any] = {"@id": fid, "@type": "File", "name": f.name}
        if f.mime:
            expected["encodingFormat"] = f.mime
        if f.size is not None:
            expected["contentSize"] = f.size
        assert by_id[fid] == expected
    # nothing else: descriptor, root, licence, the persons, the files
    assert len(crate["@graph"]) == 3 + len(persons) + len(files)


@_SETTINGS
@given(_records)
def test_render_is_pure(r: DataResource) -> None:
    """Same record, same clock, same crate; the record is not changed, and a caller that
    edits one crate (the dossier adds to the root) does not edit the next."""
    before = r.model_dump()
    first = ro_crate.render(r, created=_NOW)
    snapshot = copy.deepcopy(first)
    first["@graph"][1]["mentions"] = {"@id": "#x"}
    first["@graph"][2]["name"] = "changed"
    assert ro_crate.render(r, created=_NOW) == snapshot
    assert r.model_dump() == before


@_SETTINGS
@given(_aware)
@example(datetime(999, 5, 1, tzinfo=UTC))
@example(datetime(1000, 1, 1, 2, tzinfo=timezone(timedelta(hours=3))))
def test_timestamp_is_the_same_instant_to_the_second_in_utc(now: datetime) -> None:
    written = ro_crate.timestamp(now)
    assert _TIMESTAMP.match(written), written
    assert _ISO_8601.match(written), written
    back = datetime.fromisoformat(written.replace("Z", "+00:00"))
    # compared in UTC: PEP 495 makes == across zones False for a time in a DST fold
    assert back == now.astimezone(UTC).replace(microsecond=0)


@_SETTINGS
@given(_aware)
def test_a_crate_without_a_year_is_dated_by_its_utc_clock(now: datetime) -> None:
    r = DataResource(id="pdb:4HHB", source="pdb", kind="dataset", title="t")
    root = ro_crate.render(r, created=now)["@graph"][1]
    assert root["datePublished"] == now.astimezone(UTC).date().isoformat()
    assert _ISO_8601.match(root["datePublished"])


@_SETTINGS
@given(st.lists(st.dictionaries(st.sampled_from([*ro_crate.TERMS, "name", "@id"]), _text)))
def test_term_definitions_define_exactly_the_terms_used_in_terms_order(
    graph: list[dict[str, Any]],
) -> None:
    used = {key for ent in graph for key in ent}
    defs = ro_crate.term_definitions(graph)
    assert [d["rdfs:label"] for d in defs] == [k for k in ro_crate.TERMS if k in used]
    for d in defs:
        assert d == {
            "@id": ro_crate.VOCAB_BASE + d["rdfs:label"],
            "@type": "rdf:Property",
            "rdfs:label": d["rdfs:label"],
            "rdfs:comment": ro_crate.TERMS[d["rdfs:label"]],
        }


def test_the_context_maps_every_term_to_its_vocab_iri() -> None:
    ctx = ro_crate.context()
    assert ctx == [ro_crate.CONTEXT, {k: ro_crate.VOCAB_BASE + k for k in ro_crate.TERMS}]
    # a fresh list each call: a caller that edits one crate's context edits no other
    ctx[1]["score"] = "x"
    assert ro_crate.context()[1]["score"] == ro_crate.VOCAB_BASE + "score"


# --- the known collision, pinned until the owner decides (see the PR) ----------------


@pytest.mark.parametrize("name", ["./", "#license", "#author-0"])
def test_a_url_less_file_named_like_a_crate_entity_gets_its_own_id(name: str) -> None:
    """A file with no URL is identified by its percent-encoded name, so a name spelled
    like an id the crate gives its own entities ("./", "#...") is another id."""
    r = DataResource(
        id="zenodo:1",
        source="zenodo",
        kind="dataset",
        title="t",
        creators=[Creator(name="A")],
        files=[FileEntry(name=name)],
    )
    graph = ro_crate.render(r, created=_NOW)["@graph"]
    ids = [e["@id"] for e in graph]
    assert ids.count(name) == 1
    (file_id,) = (e["@id"] for e in graph if e["@type"] == "File")
    assert file_id != name and unquote(file_id) == name, file_id
    # control: any other name is its own id
    r = r.model_copy(update={"files": [FileEntry(name="data.csv")]})
    ids = [e["@id"] for e in ro_crate.render(r, created=_NOW)["@graph"]]
    assert ids.count("data.csv") == 1


@pytest.mark.parametrize("name", ["ro-crate-metadata.json"])
def test_a_url_less_file_named_like_a_crate_entity_shares_its_id(name: str) -> None:
    """Pins today's behaviour, not a wanted one: a file with no URL is identified by its
    percent-encoded name, and the descriptor's id needs no encoding, so a file named
    like it shares that id. The property above draws names apart from it; this test
    fails, and should be revisited, when the id scheme for URL-less files changes."""
    r = DataResource(
        id="zenodo:1",
        source="zenodo",
        kind="dataset",
        title="t",
        creators=[Creator(name="A")],
        files=[FileEntry(name=name)],
    )
    ids = [e["@id"] for e in ro_crate.render(r, created=_NOW)["@graph"]]
    assert ids.count(name) == 2
    # control: any other name is its own id
    r = r.model_copy(update={"files": [FileEntry(name="data.csv")]})
    ids = [e["@id"] for e in ro_crate.render(r, created=_NOW)["@graph"]]
    assert ids.count("data.csv") == 1
