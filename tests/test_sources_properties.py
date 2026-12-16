"""Property-based tests (Hypothesis) of the source registry's invariants.

``sources`` is a table built at import and five lookups over it. The properties below are
what the router, the fetch gate, ``list_sources`` and the licence check rely on:

- ``resolver_for`` routes a prefix to exactly the one row that declares it, else None;
- the fetch gate (``FETCHABLE_PREFIXES``, read by ``startswith``) passes an id exactly when
  its prefix is a declared fetchable prefix, and every such id routes;
- ``default_license_for`` is total, and answers a cited licence or ``(None, None)``;
- ``_spec`` builds a row exactly when the row keeps the registry's promises, and refuses
  any other with a ``ValueError`` naming the source;
- ``filters_supported`` is ordered, duplicate-free and derived from the adapter's flags.

Deterministic (``derandomize=True``, no example database) and offline, like
``test_fuzz_properties``.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

from data_aggregator_mcp import sources

_SETTINGS = settings(max_examples=200, derandomize=True, database=None, deadline=None)

_ROUTED = sorted({p for s in sources.SOURCES for p in s.prefixes})
_FETCHABLE = {p for s in sources.SOURCES for p in s.fetchable_prefixes}
_NAMES = [s.name for s in sources.SOURCES]

# A prefix-like string: a real prefix, a near miss of one (case, padding, a suffix), or
# anything at all.
_prefix_like = st.one_of(
    st.sampled_from(_ROUTED),
    st.sampled_from(_ROUTED).map(str.upper),
    st.sampled_from(_ROUTED).map(lambda p: f" {p}"),
    st.sampled_from(_ROUTED).map(lambda p: p + "x"),
    st.text(max_size=16),
)


@_SETTINGS
@given(_prefix_like)
def test_resolver_for_routes_a_prefix_to_the_one_row_that_declares_it(prefix: str) -> None:
    declaring = [s.module for s in sources.SOURCES if prefix in s.prefixes]
    assert len(declaring) <= 1, prefix  # no prefix is claimed twice
    assert sources.resolver_for(prefix) is (declaring[0] if declaring else None)


@_SETTINGS
@given(st.one_of(st.tuples(_prefix_like, st.text(max_size=16)).map(":".join), st.text()))
@example("geo:GSE1")  # fetchable prefix of a source that also routes an unfetchable one
@example("bioproject:PRJNA1")  # routed, not fetchable
@example("gwas:GCST1")  # discovery-only source
@example("geo")  # a prefix with no colon is no id
def test_the_fetch_gate_passes_exactly_the_ids_whose_prefix_is_fetchable(rid: str) -> None:
    stem, colon, _ = rid.partition(":")
    gated = rid.startswith(sources.FETCHABLE_PREFIXES)
    assert gated == bool(colon and stem in _FETCHABLE), rid
    if gated:  # an id the gate passes always has a resolver
        assert sources.resolver_for(stem) is not None, rid


def test_the_fetch_gate_examples_split_both_ways() -> None:
    """Control for the property above: its explicit examples land on both sides."""
    assert "geo:GSE1".startswith(sources.FETCHABLE_PREFIXES)
    assert not "bioproject:PRJNA1".startswith(sources.FETCHABLE_PREFIXES)
    assert not "gwas:GCST1".startswith(sources.FETCHABLE_PREFIXES)


def test_every_fetchable_prefix_is_listed_once_with_its_colon() -> None:
    assert len(sources.FETCHABLE_PREFIXES) == len(set(sources.FETCHABLE_PREFIXES))
    assert {p.removesuffix(":") for p in sources.FETCHABLE_PREFIXES} == _FETCHABLE
    assert all(p.endswith(":") and p.count(":") == 1 for p in sources.FETCHABLE_PREFIXES)


@_SETTINGS
@given(st.one_of(st.none(), st.sampled_from(_NAMES), st.text(max_size=16)))
@example("pdb")
@example("gwas")
@example("")
def test_default_license_for_answers_a_cited_licence_or_nothing(source: str | None) -> None:
    lic, policy = sources.default_license_for(source)
    spec = next((s for s in sources.SOURCES if s.name == source), None)
    if spec is not None and spec.default_license:
        assert (lic, policy) == (spec.default_license, spec.default_license_policy)
        assert lic and policy  # never a licence without its citation
    else:
        assert (lic, policy) == (None, None)


def test_default_license_for_has_both_answers() -> None:
    """Control: some source has a blanket licence and some does not."""
    assert sources.default_license_for("pdb")[0] is not None
    assert sources.default_license_for("gwas") == (None, None)


@pytest.mark.parametrize("name", _NAMES)
def test_example_id_is_a_trimmed_routable_id_of_its_own_source(name: str) -> None:
    spec = next(s for s in sources.SOURCES if s.name == name)
    eid = sources.example_id(name)
    assert eid and eid == eid.strip() and "|" not in eid
    assert spec.id_example.lstrip().startswith(eid)  # the first of its examples
    stem, colon, local = eid.partition(":")
    assert colon and local
    assert sources.resolver_for(stem) is spec.module


def test_example_id_of_an_unknown_source_is_a_key_error() -> None:
    assert sources.example_id("zenodo")  # control: a known name answers
    with pytest.raises(KeyError):
        sources.example_id("nope")


# ------------------------------------------------------------------ _spec, model-based

_NAME_POOL = ("a", "b", "c")
_names = st.frozensets(st.sampled_from(_NAME_POOL), max_size=3)
# Each collection argument may also arrive as a bare string, the mistake _spec refuses.
_names_or_str = st.one_of(_names.map(lambda s: tuple(sorted(s))), st.sampled_from(_NAME_POOL))
_licence = st.sampled_from([None, "", "CC0-1.0"])
_policy = st.sampled_from([None, "", "Stub policy — https://example.org/p"])


def _keeps_the_promises(
    prefixes: Any,
    fetchable: bool | str,
    fetchable_prefixes: Any,
    aliases: Any,
    default_license: str | None,
    default_license_policy: str | None,
) -> bool:
    """Whether a row declared with these arguments keeps every promise the registry makes,
    stated as the promises themselves rather than as _spec's steps."""
    if any(isinstance(x, str) for x in (prefixes, fetchable_prefixes, aliases)):
        return False  # names, not characters
    routed = frozenset(prefixes)
    if not routed:
        return False  # some id routes to every source
    if fetchable is False and fetchable_prefixes:
        return False  # discovery-only names no fetchable prefix
    gated = (
        frozenset()
        if fetchable is False
        else (routed if fetchable_prefixes is None else frozenset(fetchable_prefixes))
    )
    return (
        gated <= routed  # the gate passes only routed ids
        and bool(gated) == bool(fetchable)  # the label and the gate agree
        and (fetchable is not True or gated == routed)  # True means every prefix
        and bool(default_license) == bool(default_license_policy)  # a licence is cited
    )


@_SETTINGS
@given(
    prefixes=_names_or_str,
    fetchable=st.sampled_from([True, False, "", "per-record"]),
    fetchable_prefixes=st.one_of(st.none(), _names_or_str),
    aliases=_names_or_str,
    default_license=_licence,
    default_license_policy=_policy,
)
@example(  # accepted: the omics shape
    prefixes=("a", "b"),
    fetchable="per-record",
    fetchable_prefixes=("a",),
    aliases=("c",),
    default_license=None,
    default_license_policy=None,
)
@example(  # refused: True over a partial gate
    prefixes=("a", "b"),
    fetchable=True,
    fetchable_prefixes=("a",),
    aliases=(),
    default_license=None,
    default_license_policy=None,
)
def test_spec_builds_exactly_the_rows_that_keep_the_registry_promises(
    prefixes: Any,
    fetchable: bool | str,
    fetchable_prefixes: Any,
    aliases: Any,
    default_license: str | None,
    default_license_policy: str | None,
) -> None:
    kwargs: dict[str, Any] = {
        "fetchable": fetchable,
        "fetchable_prefixes": fetchable_prefixes,
        "aliases": aliases,
        "default_license": default_license,
        "default_license_policy": default_license_policy,
    }
    keeps = _keeps_the_promises(prefixes, **kwargs)
    module = SimpleNamespace(PREFIXES=prefixes)
    try:
        spec = sources._spec(
            "stub",
            module,
            layer="archives",
            kinds=("dataset",),
            rate_limit="none",
            status="live",
            id_example="stub:1",
            **kwargs,
        )
    except ValueError as e:
        assert not keeps, f"refused a valid row: {e}"
        assert str(e).startswith("source 'stub' "), str(e)
        return
    assert keeps, f"built a row that breaks a promise: {kwargs!r} over {prefixes!r}"
    assert spec.prefixes == frozenset(prefixes)
    assert spec.fetchable_prefixes <= spec.prefixes
    assert bool(spec.fetchable_prefixes) == bool(spec.fetchable)
    if spec.fetchable is True:
        assert spec.fetchable_prefixes == spec.prefixes
    assert spec.aliases == frozenset(aliases)
    entry = spec.catalog_entry()
    assert None not in entry.values()  # an unset optional key is absent, not null
    assert json.loads(json.dumps(entry)) == entry  # the payload is plain JSON


# ------------------------------------------------------------- filters_supported

_ORDER: tuple[str, ...] = (
    "query",
    "size",
    "cursor",
    "published_after",
    "published_before",
    "kind",
    *sources.ONTOLOGY_FACETS,
)


def _adapter(*, paginates: bool | None, pushes: frozenset[str] | None, kinds_pushed: set[str]):
    attrs: dict[str, Any] = {"PREFIXES": ("stub",)}
    if paginates is not None:
        attrs["PAGINATES"] = paginates
    if pushes is not None:

        async def search(*_a: object, **_k: object) -> tuple[int, list[object]]:
            return 0, []

        def pushable(filters: dict[str, Any], /) -> dict[str, Any]:
            return {
                k: v
                for k, v in filters.items()
                if k in pushes and (k != "kind" or v in kinds_pushed)
            }

        attrs.update(search=search, pushable=pushable)
    return SimpleNamespace(**attrs)


_KIND_POOL = ("dataset", "study", "publication", "other")


@_SETTINGS
@given(
    paginates=st.sampled_from([None, True, False]),
    pushes=st.one_of(
        st.none(),
        st.frozensets(st.sampled_from(("published_after", "published_before", "kind"))),
    ),
    kinds=st.lists(st.sampled_from(_KIND_POOL), min_size=1, max_size=4).map(tuple),
    kinds_pushed=st.sets(st.sampled_from(_KIND_POOL)),
    boolean_query=st.booleans(),
)
def test_filters_supported_is_ordered_and_follows_the_adapter(
    paginates: bool | None,
    pushes: frozenset[str] | None,
    kinds: tuple[str, ...],
    kinds_pushed: set[str],
    boolean_query: bool,
) -> None:
    module = _adapter(paginates=paginates, pushes=pushes, kinds_pushed=kinds_pushed)
    got = sources._filters_supported(module, kinds, boolean_query=boolean_query)
    assert got[:2] == ("query", "size")
    assert len(got) == len(set(got))
    assert list(got) == [f for f in _ORDER if f in got]  # canonical order
    assert ("cursor" in got) == (paginates is not False)  # pages unless it says not
    for year in ("published_after", "published_before"):
        assert (year in got) == (pushes is not None and year in pushes)
    own = [k for k in kinds if k != "other"]
    pushes_kind = pushes is not None and "kind" in pushes
    assert ("kind" in got) == bool(pushes_kind and own and set(own) <= kinds_pushed)
    facets = {f for f in got if f in sources.ONTOLOGY_FACETS}
    assert facets == (set(sources.ONTOLOGY_FACETS) if boolean_query else set())


# ------------------------------------------------------------ catalog and tables


def test_catalog_entry_is_a_fresh_payload_on_every_call() -> None:
    """A caller that edits its ``list_sources`` row must not edit the registry's."""
    spec = sources.SOURCES[0]
    first = spec.catalog_entry()
    first["kinds"].append("edited")
    first["filters_supported"].clear()
    first["name"] = "edited"
    again = spec.catalog_entry()
    assert again["name"] == spec.name
    assert again["kinds"] == list(spec.kinds)
    assert again["filters_supported"] == list(spec.filters_supported)


def test_derived_tables_agree_with_the_rows() -> None:
    assert len(_NAMES) == len(set(_NAMES))  # no source registered twice
    assert list(sources.ADAPTERS) == _NAMES
    assert {s.name for s in sources.SOURCES if s.fetchable is False} == sources.DISCOVERY_ONLY
    assert {s.name for s in sources.SOURCES if not s.boolean_query} == sources.KEYWORD_ONLY
    assert set(sources.DEFAULT_LICENSES) == {s.name for s in sources.SOURCES if s.default_license}
    for alias, names in sources.ALIASES.items():
        assert names == tuple(n for n in _NAMES if alias in sources._BY_NAME[n].aliases)
    assert [e["name"] for e in sources.CATALOG] == list(sources.CATALOG_ORDER)
    assert len(sources.CATALOG_ORDER) == len(set(sources.CATALOG_ORDER))


def test_an_alias_that_is_a_source_name_is_refused_at_import() -> None:
    with pytest.raises(ValueError) as e:
        sources._check_aliases({"geo": ("omics",), "zenodo": ("datacite",)}, _NAMES)
    assert str(e.value) == "source aliases ['zenodo'] are also source names"
    sources._check_aliases(sources.ALIASES, _NAMES)  # control: the real table passes


def test_a_catalog_order_that_misses_or_invents_a_source_is_refused_at_import() -> None:
    with pytest.raises(RuntimeError) as e:
        sources._check_catalog_order(("zenodo", "nope"), ("zenodo", "datacite"))
    assert str(e.value) == (
        "CATALOG_ORDER does not cover every registered source: "
        "missing=['datacite'] unknown=['nope']"
    )
    sources._check_catalog_order(sources.CATALOG_ORDER, _NAMES)  # control: the real order
