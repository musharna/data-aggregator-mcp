"""What a registry row declares is what the source is: ``_spec`` builds every row, so each
argument it is given must reach the ``list_sources`` row and the fields the router, fetch
gate and licence check read.

The real rows are built at import, before mutmut switches a mutant on, so no test over
``sources.SOURCES`` can see ``_spec`` drop or default an argument. These tests call it
directly, with values no real row uses, and compare with literals written here.
"""

from __future__ import annotations

from types import SimpleNamespace

from data_aggregator_mcp import sources

_MODULE = SimpleNamespace(PREFIXES=("stub", "stub2"))
_PAGE_ONE_ONLY = SimpleNamespace(PREFIXES=("stub", "stub2"), PAGINATES=False)


def test_every_declared_field_reaches_the_row_and_the_list_sources_entry() -> None:
    spec = sources._spec(
        "stub",
        _PAGE_ONE_ONLY,
        layer="omics",
        kinds=("study", "sequencing_run"),
        rate_limit="1/s",
        status="live (stub)",
        id_example="stub:1 | stub2:2",
        fetchable="per-stub",
        fetchable_prefixes=("stub2",),
        auth_required=True,
        operable=True,
        fetchable_notes="stub2 only.",
        description="A stub source.",
        default_license="CC0-1.0",
        default_license_policy="Stub policy — https://example.org/policy",
        boolean_query=False,
        aliases=["stubarchive", "otherarchive", "stubarchive"],
    )
    assert spec.catalog_entry() == {
        "name": "stub",
        "layer": "omics",
        "kinds": ["study", "sequencing_run"],
        "filters_supported": ["query", "size"],  # page 1 only, keyword-only, no pushdown
        "auth_required": True,
        "rate_limit": "1/s",
        "status": "live (stub)",
        "fetchable": "per-stub",
        "operable": True,
        "fetchable_notes": "stub2 only.",
        "id_example": "stub:1 | stub2:2",
        "description": "A stub source.",
    }
    assert spec.module is _PAGE_ONE_ONLY
    assert spec.prefixes == frozenset({"stub", "stub2"})
    assert spec.fetchable_prefixes == frozenset({"stub2"})
    assert spec.default_license == "CC0-1.0"
    assert spec.default_license_policy == "Stub policy — https://example.org/policy"
    assert spec.boolean_query is False
    # Archive names a caller may pass in ``sources=``, as a set (``ALIASES`` reads it).
    assert spec.aliases == frozenset({"stubarchive", "otherarchive"})


def test_an_undeclared_field_takes_the_default_every_real_row_relies_on() -> None:
    """No real row sets ``auth_required`` and eleven leave ``boolean_query`` unset, so these
    defaults ARE what ``list_sources`` and the router's ontology expansion say about them."""
    spec = sources._spec(
        "stub",
        _MODULE,
        layer="archives",
        kinds=("dataset",),
        rate_limit="none",
        status="live",
        id_example="stub:1",
    )
    assert spec.catalog_entry() == {
        "name": "stub",
        "layer": "archives",
        "kinds": ["dataset"],
        # an adapter that does not say otherwise pages and takes the expanded query
        "filters_supported": ["query", "size", "cursor", *sources.ONTOLOGY_FACETS],
        "auth_required": False,
        "rate_limit": "none",
        "status": "live",
        "fetchable": True,
        "id_example": "stub:1",
    }
    assert spec.fetchable_prefixes == frozenset({"stub", "stub2"})
    assert spec.boolean_query is True
    assert spec.default_license is None
    assert spec.default_license_policy is None
    assert spec.aliases == frozenset()  # names no archive but its own


def _pushdown_stub(pushes: set[str], kind_values: set[str]) -> SimpleNamespace:
    """An adapter whose pushable takes the filters in pushes, and kind only
    for the values in kind_values."""

    async def search(*_a: object, **_k: object) -> tuple[int, list[object]]:
        return 0, []

    def pushable(filters: dict[str, object], /) -> dict[str, object]:
        return {
            k: v for k, v in filters.items() if k in pushes and (k != "kind" or v in kind_values)
        }

    return SimpleNamespace(PREFIXES=("stub",), PAGINATES=False, search=search, pushable=pushable)


def test_filters_supported_lists_what_the_adapter_pushes_upstream() -> None:
    """Year bounds are listed one by one as pushable takes them; kind only when it
    is pushed for every kind the source carries (other is never asked for)."""

    def listed(module: SimpleNamespace, kinds: tuple[str, ...]) -> tuple[str, ...]:
        return sources._spec(
            "stub",
            module,
            layer="archives",
            kinds=kinds,
            rate_limit="none",
            status="live",
            id_example="stub:1",
            boolean_query=False,
        ).filters_supported

    some = _pushdown_stub({"published_before", "kind"}, {"study"})
    assert listed(some, ("study", "other")) == ("query", "size", "published_before", "kind")
    assert listed(some, ("study", "dataset")) == ("query", "size", "published_before")
    every = _pushdown_stub({"published_after", "published_before", "kind"}, {"study", "dataset"})
    assert listed(every, ("study", "dataset")) == (
        "query",
        "size",
        "published_after",
        "published_before",
        "kind",
    )
    # control: no pushdown at all lists neither years nor kind
    assert listed(_PAGE_ONE_ONLY, ("study",)) == ("query", "size")


def test_every_prefix_routes_to_the_one_source_that_declares_it() -> None:
    """``resolver_for`` takes the first row that lists a prefix, so a prefix two sources
    claimed would route every id to the first and leave the second unreachable, and a
    fetchable prefix no row routes would pass the fetch gate and fail at resolve."""
    for spec in sources.SOURCES:
        for prefix in spec.prefixes:
            assert sources.resolver_for(prefix) is spec.module, (spec.name, prefix)
        assert spec.fetchable_prefixes <= spec.prefixes, spec.name
    for gated in sources.FETCHABLE_PREFIXES:
        assert sources.resolver_for(gated.removesuffix(":")) is not None, gated
    assert sources.resolver_for("stub") is None  # control: an undeclared prefix is unrouted


# --- _spec refuses a row that breaks what the registry promises ---------------------
#
# ``_spec`` is the only way a row is built, and the module docstring promises the gate and
# the advertised label "cannot disagree". Each case below is a row that built silently and
# broke that promise (or another one the row's own docstring states); each sits beside the
# nearest row that is valid and builds.


def _row(module: object = _MODULE, **kw: object) -> sources.SourceSpec:
    args: dict[str, object] = {
        "layer": "archives",
        "kinds": ("dataset",),
        "rate_limit": "none",
        "status": "live",
        "id_example": "stub:1",
    }
    args.update(kw)
    return sources._spec("stub", module, **args)  # type: ignore[arg-type]


def _refusal(module: object = _MODULE, **kw: object) -> str:
    try:
        _row(module, **kw)
    except ValueError as e:
        return str(e)
    raise AssertionError(f"_spec built a row it should refuse: {kw!r}")


def test_a_fetchable_prefix_the_source_does_not_route_is_refused() -> None:
    """A fetchable prefix outside ``PREFIXES`` (a typo, ``stbu2`` for ``stub2``) went into
    ``FETCHABLE_PREFIXES``: the fetch gate passed ``stbu2:`` ids, then resolve could not
    route them, and the real ``stub2`` stayed unfetchable."""
    assert _refusal(fetchable="per-stub", fetchable_prefixes=("stbu2",)) == (
        "source 'stub' names fetchable_prefixes ['stbu2'] that are not among its "
        "prefixes ['stub', 'stub2'] — the fetch gate would pass ids no row routes"
    )
    # positive control: a fetchable subset of its own prefixes builds
    row = _row(fetchable="per-stub", fetchable_prefixes=("stub2",))
    assert row.fetchable_prefixes == frozenset({"stub2"})


def test_fetchable_true_with_a_prefix_left_unfetchable_is_refused() -> None:
    """``True`` means every prefix is fetchable (module docstring); a row could still say
    ``True`` and gate only some, so ``list_sources`` advertised ``fetchable: true`` for ids
    the gate refused. A per-record label is how a partial row says so (omics)."""
    assert _refusal(fetchable=True, fetchable_prefixes=("stub2",)) == (
        "source 'stub' advertises fetchable=True (every prefix) but leaves ['stub'] "
        "unfetchable — label a partial source with a string, as omics does"
    )
    # positive controls: the same prefixes under a per-record label, and True over all
    assert _row(fetchable="per-stub", fetchable_prefixes=("stub2",)).fetchable == "per-stub"
    assert _row(fetchable=True, fetchable_prefixes=("stub2", "stub")).fetchable is True


def test_a_bare_string_where_names_are_due_is_refused() -> None:
    """A ``str`` is a ``Collection[str]``, so mypy admits ``aliases="geo"`` and ``frozenset``
    made it the archive names ``g``, ``e`` and ``o``; the same for ``fetchable_prefixes``
    and an adapter's ``PREFIXES``."""
    assert _refusal(aliases="stubarchive") == (
        "source 'stub' gives aliases as the string 'stubarchive'; "
        "pass a collection of names, e.g. ('stubarchive',)"
    )
    assert _refusal(fetchable="per-stub", fetchable_prefixes="stub") == (
        "source 'stub' gives fetchable_prefixes as the string 'stub'; "
        "pass a collection of names, e.g. ('stub',)"
    )
    assert _refusal(SimpleNamespace(PREFIXES="stub")) == (
        "source 'stub' gives PREFIXES as the string 'stub'; "
        "pass a collection of names, e.g. ('stub',)"
    )
    # positive controls: each as a one-name tuple builds, as the names it says
    row = _row(
        SimpleNamespace(PREFIXES=("stub",)),
        aliases=("stubarchive",),
        fetchable="per-stub",
        fetchable_prefixes=("stub",),
    )
    assert row.aliases == frozenset({"stubarchive"})
    assert row.prefixes == row.fetchable_prefixes == frozenset({"stub"})


def test_a_source_with_no_prefix_is_refused() -> None:
    """A row no id prefix routes to: resolve can never reach it, and a discovery-only one
    passed every other check."""
    assert _refusal(SimpleNamespace(PREFIXES=()), fetchable=False) == (
        "source 'stub' declares no id prefix — no id would route to it"
    )
    assert _row(SimpleNamespace(PREFIXES=("stub",)), fetchable=False).prefixes == {"stub"}


def test_discovery_only_with_an_empty_fetchable_prefixes_builds() -> None:
    """``fetchable=False`` with ``fetchable_prefixes=()`` says the same thing twice; it was
    refused as "contradictory input". Naming a prefix is still a contradiction."""
    assert _row(fetchable=False, fetchable_prefixes=()).fetchable_prefixes == frozenset()
    assert _refusal(fetchable=False, fetchable_prefixes=("stub",)) == (
        "source 'stub' is declared fetchable=False but also names fetchable_prefixes=['stub']"
    )


def test_a_default_licence_comes_with_its_citation() -> None:
    """``default_license`` is set "always with the citation" (``SourceSpec``): it is a claim
    about someone else's data. Without one, ``license_compat`` assessed the record under a
    policy it called "unspecified"; a citation without a licence was dropped silently."""
    assert _refusal(default_license="CC0-1.0") == (
        "source 'stub' sets default_license='CC0-1.0' without default_license_policy, "
        "or a policy without a licence — a blanket licence is always cited"
    )
    assert _refusal(default_license_policy="Stub policy — https://example.org/p") == (
        "source 'stub' sets default_license=None without default_license_policy, "
        "or a policy without a licence — a blanket licence is always cited"
    )
    # positive controls: both, and neither
    row = _row(default_license="CC0-1.0", default_license_policy="Stub — https://example.org")
    assert (row.default_license, row.default_license_policy) == (
        "CC0-1.0",
        "Stub — https://example.org",
    )
    assert _row().default_license is None
