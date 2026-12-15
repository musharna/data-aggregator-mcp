"""``_pushdown``: the clause builders an upstream index evaluates for the facet filters.

The invariant the module states: an upstream clause may never exclude a record the
router's post-filter would keep. A kind clause is checked here against the module's own
normalizer contract (``kind_map.get(type, OTHER_KIND)``), evaluated by a small model of
the clause the builders emit (a field holding one of a list of values, or none of them).
The live partition test in ``test_filter_pushdown.py`` checks the same against the real
upstreams.
"""

from __future__ import annotations

from data_aggregator_mcp import _pushdown


def test_a_type_mapped_to_other_is_kept_by_the_other_clause() -> None:
    """A type a map names with kind ``other`` (DataCite's own ``Other``, say) normalizes
    to ``other``, so kind=other must keep it. The clause was ``NOT`` every named type,
    this one included, so pushdown dropped the records the post-filter keeps. Positive
    control: the types mapped to a real kind are still the ones excluded."""
    kinds = {"Dataset": "dataset", "Other": "other", "Software": "software"}
    assert _pushdown.kind_clause("t", kinds, "other") == "NOT t:(Dataset OR Software)"
    assert _pushdown.kind_clause("t", kinds, "other", quoted=True) == (
        'NOT t:("Dataset" OR "Software")'
    )
    # A map naming only ``other`` types leaves every record ``other``: no clause.
    assert _pushdown.kind_clause("t", {"Other": "other"}, "other") is None
    # Positive control: the other kinds are untouched.
    assert _pushdown.kind_clause("t", kinds, "dataset") == "t:(Dataset)"


def test_the_shipped_maps_other_clause_is_unchanged() -> None:
    """Neither shipped map names a type as ``other``, so their ``other`` clause is still
    the complement of every type they name: the fix sends the same query as before."""
    from data_aggregator_mcp import datacite, zenodo

    for adapter in (zenodo, datacite):
        field, kinds = adapter._KIND_FIELD, adapter._KIND_MAP
        assert _pushdown.OTHER_KIND not in kinds.values()
        assert _pushdown.kind_clause(field, kinds, "other") == (
            f"NOT {field}:({' OR '.join(sorted(kinds))})"
        )
