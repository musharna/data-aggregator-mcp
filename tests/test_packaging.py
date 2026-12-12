from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path

import data_aggregator_mcp

_ROOT = Path(__file__).resolve().parent.parent
_PYPROJECT = tomllib.loads((_ROOT / "pyproject.toml").read_text())


def test_version_is_synced_across_all_sources() -> None:
    pyproject_version = _PYPROJECT["project"]["version"]
    module_version = data_aggregator_mcp.__version__
    sj = json.loads((_ROOT / "server.json").read_text())
    assert module_version == pyproject_version, (
        f"__version__ {module_version!r} != pyproject version {pyproject_version!r}"
    )
    assert sj["version"] == pyproject_version, (
        f"server.json top-level version {sj['version']!r} != pyproject version {pyproject_version!r}"
    )
    assert sj["packages"][0]["version"] == pyproject_version, (
        f"server.json packages[0].version {sj['packages'][0]['version']!r} != pyproject version {pyproject_version!r}"
    )


def test_pyproject_has_urls_and_keywords() -> None:
    proj = _PYPROJECT["project"]
    urls = proj["urls"]
    assert urls["Repository"] == "https://github.com/musharna/data-aggregator-mcp"
    assert "Homepage" in urls and "Issues" in urls
    assert "mcp" in proj["keywords"]
    assert "model-context-protocol" in proj["keywords"]


def test_classifier_is_beta() -> None:
    assert "Development Status :: 4 - Beta" in _PYPROJECT["project"]["classifiers"]


def test_license_is_spdx_with_file_and_no_classifier() -> None:
    proj = _PYPROJECT["project"]
    # PEP 639 SPDX string form (not the deprecated `{ text = ... }` table).
    assert proj["license"] == "MIT"
    assert proj["license-files"] == ["LICENSE"]
    assert (_ROOT / "LICENSE").is_file()
    # PyPI hard-rejects a License-Expression alongside a license trove classifier.
    assert not any(c.startswith("License ::") for c in proj["classifiers"])


def test_server_json_matches_package_identity() -> None:
    sj = json.loads((_ROOT / "server.json").read_text())
    assert sj["name"] == "io.github.musharna/data-aggregator-mcp"
    assert sj["version"] == _PYPROJECT["project"]["version"]
    assert sj["$schema"].endswith("/server.schema.json")
    pkg = sj["packages"][0]
    assert pkg["registryType"] == "pypi"
    assert pkg["identifier"] == _PYPROJECT["project"]["name"]  # "data-aggregator-mcp"
    assert pkg["version"] == data_aggregator_mcp.__version__
    assert pkg["transport"] == {"type": "stdio"}
    assert pkg["runtimeHint"] == "uvx"


def test_server_json_description_within_registry_limit() -> None:
    # The MCP registry hard-rejects (422) descriptions longer than 100 chars —
    # caught live publishing v0.40.0.
    sj = json.loads((_ROOT / "server.json").read_text())
    assert len(sj["description"]) <= 100, (
        f"server.json description is {len(sj['description'])} chars; registry limit is 100"
    )


def test_readme_has_ownership_marker_matching_server_name() -> None:
    sj = json.loads((_ROOT / "server.json").read_text())
    readme = (_ROOT / "README.md").read_text()
    marker = re.search(r"^mcp-name:\s*(\S+)\s*$", readme, re.MULTILINE)
    assert marker is not None, "README must carry the mcp-name ownership marker"
    assert marker.group(1) == sj["name"]


async def test_readme_source_counts_are_the_catalog_list_sources_serves() -> None:
    # The README's opening line said 21 sources while list_sources served 23: adding
    # osf and neurovault updated the counts on one line each but not the opening one,
    # which wraps ("21 public\nresearch-data sources"), so a one-line grep missed it.
    from data_aggregator_mcp import server

    served = (await server._dispatch("list_sources", {}))["sources"]
    readme = (_ROOT / "README.md").read_text()
    stated = re.findall(r"\b(\d+)\s+(?:public\s+research-data\s+)?sources\b", readme)
    # The opening line, the architecture alt text and the comparison table: a regex that
    # matched nothing would pass any README, so the count of matches is pinned too.
    assert len(stated) == 3, stated
    assert {int(n) for n in stated} == {len(served)}, (stated, len(served))
    layers = re.search(r"\((\d+) archives, (\d+) omics, (\d+) literature\)", readme)
    assert layers is not None, "README must state the per-layer split in the alt text"
    by_layer = [
        sum(s["layer"] == lay for s in served) for lay in ("archives", "omics", "literature")
    ]
    assert [int(n) for n in layers.groups()] == by_layer


def test_publish_runbook_covers_the_four_gate_steps() -> None:
    text = (_ROOT / "PUBLISH.md").read_text().lower()
    assert "gh repo create" in text  # 1. public repo
    assert "trusted publisher" in text  # 2. PyPI pending publisher
    assert "gh release create" in text  # 3. cut release -> publish
    assert "mcp-publisher publish" in text  # 4. registry submission
