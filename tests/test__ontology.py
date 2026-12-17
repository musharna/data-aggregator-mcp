"""Contract for the ontology-expansion module extracted from the router (O4).

Expansion behavior itself is covered by tests/test_router.py and the per-registry test
modules, which reach it through router's historical names.
"""

from __future__ import annotations

import ast
from pathlib import Path

import httpx
import pytest

from data_aggregator_mcp import _ontology, assay, router, tool_specs
from data_aggregator_mcp._ontology import FacetGroup, count_operators, within_operator_limit
from tests.test__ols_answers import _answer, _serving


def test_router_reexports_are_the_extracted_objects():
    assert router._or_group is _ontology.or_group
    assert router._unresolved_entities is _ontology.unresolved_entities
    assert router._ONTOLOGY_FIELDS is _ontology.ONTOLOGY_FIELDS
    assert router._expand_organism is _ontology.expand_organism
    assert router._expand_disease is _ontology.expand_disease
    assert router._expand_tissue is _ontology.expand_tissue
    assert router._expand_chemical is _ontology.expand_chemical
    assert router._expand_assay is _ontology.expand_assay


def test_every_advertised_ontology_filter_has_an_expander():
    """The search tool advertises exactly these entity filters. A param added to the
    schema without a matching expander would be accepted and then silently ignored —
    the same advertise/implement gap as the uniprot bug, one layer up."""
    declared = {field for field, _ontology_name, _err in _ontology.ONTOLOGY_FIELDS}
    search = next(t for t in tool_specs.TOOLS if t.name == "search")
    advertised = declared & set(search.input_schema["properties"])
    assert advertised == declared, sorted(declared - advertised)
    for field in declared:
        assert callable(getattr(_ontology, f"expand_{field}")), field


def test_ontology_field_order_is_the_unresolved_echo_order():
    """SearchResult.unresolved order is a public payload detail fixed by this table."""
    assert [f for f, _, _ in _ontology.ONTOLOGY_FIELDS] == [
        "organism",
        "disease",
        "tissue",
        "chemical",
        "assay",
    ]


def test_ontology_does_not_import_the_router():
    tree = ast.parse(Path(_ontology.__file__ or "").read_text())
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module or "")
    assert not {m for m in imported if m.endswith("router")}, sorted(imported)


@pytest.fixture
def _no_assay_cache():
    assay._CACHE.clear()
    yield
    assay._CACHE.clear()


async def test_a_shortened_expansion_spends_no_slot_on_a_case_variant_of_a_kept_name(
    _no_assay_cache,
) -> None:
    """EDAM lists ChIP-seq's synonyms as both ``ChIP-sequencing`` and ``Chip-sequencing``
    (captured OLS answer). Typed as ``chip-sequencing`` under OpenAIRE's limit of 4, both
    case variants of the typed name were moved to the front and the facet's one spare
    slot went to the second, so the canonical ``ChIP-seq`` was left out for a name the
    search already held."""
    sent: list[httpx.Request] = []
    async with _serving(sent, _answer("edam_chipseq")) as client:
        errors: dict[str, str] = {}
        groups: list[FacetGroup] = [FacetGroup(input="maize", terms=("Zea mays", "maize"))]
        expanded, echo = await _ontology.expand_assay(
            client, "rna", "chip-sequencing", errors, groups
        )
    assert echo is not None and errors == {} and len(sent) == 1
    assert '"Chip-sequencing"' in expanded and '"ChIP-sequencing"' in expanded

    fitted = within_operator_limit("rna", groups, 4)
    assert fitted is not None
    query, left_out = fitted
    assert query == ('((rna) AND ("maize" OR "Zea mays")) AND ("ChIP-sequencing" OR "ChIP-seq")')
    assert count_operators(query) == 4
    # The variant is reported left out (it is not in the query), after the distinct names.
    assert left_out == ["ChIP-exo", "Chip Seq", "Chip sequencing", "Chip-sequencing"]
    # Positive control: with room for every distinct name, only the variant is left out.
    roomy = within_operator_limit("rna", groups, 7)
    assert roomy is not None and roomy[1] == ["Chip-sequencing"]
    assert count_operators(roomy[0]) == 7


def test_a_term_that_renders_empty_takes_no_slot() -> None:
    """``or_group`` drops a term that is only quotes and spaces, so a spare slot given to
    one bought nothing while a real name was left out."""
    group = FacetGroup(input="liver", terms=("liver", '"', "hepar", "jecur"))
    assert within_operator_limit("q", [group], 2) == (
        '(q) AND ("liver" OR "hepar")',
        ["jecur", '"'],
    )
    # Positive control: a facet with no such term is shortened in its own order.
    plain = FacetGroup(input="liver", terms=("liver", "hepar", "jecur"))
    assert within_operator_limit("q", [plain], 2) == ('(q) AND ("liver" OR "hepar")', ["jecur"])
