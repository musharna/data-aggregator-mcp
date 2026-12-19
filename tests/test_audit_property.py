"""Cross-module invariants: properties that only hold if two or more modules agree.

Each test names the modules whose contract it ties together. Where hypothesis drives a
property it is deterministic (``derandomize=True``, no example database), as in
``test_fuzz_properties``; the rest are tables. No network: the one adapter call goes
through ``httpx.MockTransport``.

A test marked ``xfail(strict=True)`` reproduces a defect found by this audit; its
``reason`` is the one-line description, and each still asserts the legitimate path first
(a positive control), so it fails on the defect and on nothing else.
"""

from __future__ import annotations

import asyncio
import re
from datetime import UTC, date, datetime
from typing import Any
from urllib.parse import unquote, urlsplit

import httpx
import jsonschema
import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from data_aggregator_mcp import (
    _http,
    _mirror,
    _pushdown,
    _relevance,
    croissant,
    datacite,
    fetch_gate,
    license_compat,
    models,
    relate,
    ro_crate,
    router,
    run_crate,
    sources,
    tool_specs,
    zenodo,
)
from data_aggregator_mcp.models import (
    Creator,
    DataResource,
    FileEntry,
    Link,
    Metrics,
    Mirror,
    SearchResult,
    Taxon,
)

_PROPS = settings(
    max_examples=120,
    derandomize=True,
    database=None,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)
_NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
_short = st.text(max_size=12)


# --- models.compact -> SearchResult wire form -> tool_specs output schema ----------------


def _hits() -> st.SearchStrategy[DataResource]:
    """Search hits with every list long enough to be cut, and each nested model holding a
    value (an all-null ``Metrics()`` reads back as ``None``, which says the same)."""
    some = st.integers(min_value=0, max_value=10**6)
    return st.builds(
        DataResource,
        id=_short.map(lambda s: f"zenodo:{s}"),
        source=st.sampled_from(["zenodo", "datacite", "gbif"]),
        kind=st.sampled_from(["dataset", "publication", "other"]),
        title=_short,
        description=st.none() | st.text(max_size=700),
        methods=st.none() | _short,
        doi=st.none() | _short,
        year=st.none() | st.integers(1900, 2100),
        creators=st.lists(st.builds(Creator, name=_short), max_size=5),
        funding=st.lists(st.builds(models.FundingRef, funder=_short), max_size=5),
        accessions=st.lists(_short, max_size=13),
        organism=st.lists(_short, max_size=5),
        taxa=st.lists(st.builds(Taxon, taxid=some, name=_short), max_size=5),
        subjects=st.lists(_short, max_size=8),
        links=st.lists(st.builds(Link, rel=_short, target_id=_short), max_size=8),
        mirrors=st.lists(st.builds(Mirror, source=_short, id=_short), max_size=7),
        files=st.lists(st.builds(FileEntry, name=_short), max_size=3),
        metrics=st.none() | st.builds(Metrics, citations=some),
        truncated=st.dictionaries(st.sampled_from(["links", "files"]), _short, max_size=2),
        identifiers=st.dictionaries(st.sampled_from(["pmid", "doi"]), _short, max_size=2),
    )


_SEARCH_SCHEMA = next(t.output_schema for t in tool_specs.TOOLS if t.name == "search")


@_PROPS
@given(st.lists(_hits(), max_size=3))
def test_a_compacted_hit_survives_the_wire_and_the_search_schema(hits: list[DataResource]) -> None:
    """models.compact + models.dense (SearchResult's serializer) + tool_specs: compact is
    idempotent and caps every list at ``SEARCH_LIST_LIMITS``; the dense wire form the
    server sends validates against the search tool's declared ``outputSchema`` and reads
    back as the same page."""
    page = [models.compact(h) for h in hits]
    assert [models.compact(c) for c in page] == page
    for full, c in zip(hits, page, strict=True):
        for field, limit in models.SEARCH_LIST_LIMITS.items():
            assert getattr(c, field) == getattr(full, field)[:limit]
            cut = len(getattr(full, field)) > limit
            assert (field in c.truncated) == (cut or field in full.truncated), field
        assert c.files == [] and c.methods is None
        desc = full.description[: models.SEARCH_DESC_LIMIT] if full.description else None
        assert c.description == desc
    result = SearchResult(query="q", total=len(page), count=len(page), results=page)
    wire = result.model_dump()
    jsonschema.validate(instance=wire, schema=_SEARCH_SCHEMA)
    # Field by field: each hit also holds the manifest compact() dropped, kept off the wire
    # (a private attribute, which pydantic's == compares).
    assert SearchResult.model_validate(wire).model_dump() == wire
    # Control: the schema is not vacuous — a hit missing its title is refused.
    broken = {**wire, "results": [{"id": "zenodo:1", "source": "zenodo", "kind": "dataset"}]}
    with pytest.raises(jsonschema.ValidationError, match="'title' is a required property"):
        jsonschema.validate(instance=broken, schema=_SEARCH_SCHEMA)


# --- adapter normalizers <-> _pushdown clauses <-> router._passes_filters ---------------


def _clause_selects_kind(clause: str, field: str, upstream_type: str | None) -> bool:
    """Evaluate ``[NOT ]field:(A OR B ...)`` the way the upstream index does: a record
    with no type is in no listed set, so only a NOT clause selects it."""
    m = re.fullmatch(rf"(NOT )?{re.escape(field)}:\((.+)\)", clause)
    assert m, clause
    names = {n.strip('"') for n in m[2].split(" OR ")}
    return (upstream_type in names) != bool(m[1])


def _datacite_item(rtype: str | None = None, year: Any = None) -> dict[str, Any]:
    attrs: dict[str, Any] = {"doi": "10.1234/x", "types": {"resourceTypeGeneral": rtype}}
    if year is not None:
        attrs["publicationYear"] = year
    return {"id": "10.1234/x", "attributes": attrs}


def _zenodo_record(rtype: str | None = None, published: str | None = None) -> dict[str, Any]:
    meta: dict[str, Any] = {"resource_type": {"type": rtype}, "title": "t"}
    if published is not None:
        meta["publication_date"] = published
    return {"id": 1, "metadata": meta}


_PUSHDOWN = [
    (datacite, datacite._KIND_FIELD, lambda t: datacite._normalize(_datacite_item(rtype=t))),
    (zenodo, zenodo._KIND_FIELD, lambda t: zenodo._normalize(_zenodo_record(rtype=t))),
]
_ALL_KINDS = sorted(router._VALID_KINDS | {_pushdown.OTHER_KIND})


@pytest.mark.parametrize(("module", "field", "normalize"), _PUSHDOWN, ids=["datacite", "zenodo"])
def test_a_pushed_kind_clause_selects_exactly_what_the_post_filter_keeps(
    module: Any, field: str, normalize: Any
) -> None:
    """The _pushdown invariant, end to end: for every upstream type (mapped, unmapped,
    absent) and every kind, the clause the adapter sends selects a record exactly when
    the adapter's own normalizer gives it a kind ``router._passes_filters`` keeps. A kind
    the adapter declines to push is one no upstream type normalizes to."""
    upstream = [*module._KIND_MAP, "Image", "Other", "poster", "DATASET", None]
    pushed = []
    for kind in _ALL_KINDS:
        keeps = {t: router._passes_filters(normalize(t), {"kind": kind}) for t in upstream}
        if "kind" not in module.pushable({"kind": kind}):
            assert module._filter_clauses({"kind": kind}) == []
            assert not any(keeps.values()), kind
            continue
        pushed.append(kind)
        (clause,) = module._filter_clauses({"kind": kind})
        assert {t: _clause_selects_kind(clause, field, t) for t in upstream} == keeps, kind
    # Control: the kinds the catalog advertises as pushed are the ones checked here.
    assert pushed == ["dataset", "other", "publication", "software"]
    assert "kind" in sources._BY_NAME[module.__name__.rpartition(".")[2]].filters_supported


def _range(clause: str, field: str) -> tuple[str, str]:
    m = re.fullmatch(rf"{re.escape(field)}:\[(\S+) TO (\S+)\]", clause)
    assert m, clause
    return m[1], m[2]


_YEARS = [None, 1999, 2000, 2019, 2020, 2021]


@pytest.mark.parametrize("after", _YEARS)
@pytest.mark.parametrize("before", _YEARS)
def test_a_pushed_year_range_keeps_exactly_what_the_post_filter_keeps(
    after: int | None, before: int | None
) -> None:
    """datacite/zenodo ``_filter_clauses`` vs ``router._passes_filters`` on the year their
    normalizers read: an inclusive upstream range, evaluated as the index does, keeps a
    record exactly when the post-filter does (so pushdown neither loses records nor
    leaves ``total`` counting ones the page drops)."""
    filters = {"published_after": after, "published_before": before}
    dc_clauses = datacite._filter_clauses(filters)
    zn_clauses = zenodo._filter_clauses(filters)
    if after is None and before is None:
        assert dc_clauses == zn_clauses == []
        return
    (dc,) = dc_clauses
    lo, hi = _range(dc, "publicationYear")
    for year in [None, 1999, 2000, 2019, 2020, 2021, "2020"]:
        rec = datacite._normalize(_datacite_item(rtype="Dataset", year=year))
        y = rec.year
        selected = y is not None and (lo == "*" or y >= int(lo)) and (hi == "*" or y <= int(hi))
        assert selected == router._passes_filters(rec, filters), (dc, year)
    (zn,) = zn_clauses
    zlo, zhi = _range(zn, "publication_date")
    for published in ["2019-12-31", "2020-01-01", "2020-06-15", "2020-12-31", "2021-01-01",
                      "2020", "2020-07", "2000-01-01", "1999-12-31"]:  # fmt: skip
        rec = zenodo._normalize(_zenodo_record(rtype="dataset", published=published))
        # The index reads a partial date as its first day.
        day = date.fromisoformat((published + "-01-01")[:10])
        selected = (zlo == "*" or day >= date.fromisoformat(zlo)) and (
            zhi == "*" or day <= date.fromisoformat(zhi)
        )
        assert selected == router._passes_filters(rec, filters), (zn, published)


# --- sources registry <-> router routing <-> fetch_gate --------------------------------


@pytest.mark.parametrize("spec", sources.SOURCES, ids=lambda s: s.name)
def test_every_source_id_routes_back_to_its_source_and_gate(spec: sources.SourceSpec) -> None:
    """sources.example_id / resolver_for, router's id routing and fetch_gate agree: the
    source's own example id routes to the source's module, is fetchable exactly when the
    source has a fetch backend, and no prefix is claimed by two sources."""
    ex = sources.example_id(spec.name)
    prefix = ex.partition(":")[0]
    assert prefix in spec.prefixes
    assert sources.resolver_for(prefix) is spec.module
    assert fetch_gate.id_has_backend(ex) == (prefix in spec.fetchable_prefixes)
    assert spec.fetchable_prefixes <= spec.prefixes
    assert (spec.name in _mirror.DISCOVERY_ONLY_SOURCES) == (not spec.fetchable_prefixes)
    for other in sources.SOURCES:
        if other is not spec:
            assert not (other.prefixes & spec.prefixes), (spec.name, other.name)
    for p in spec.prefixes:  # models.local_id inverts the prefixing every adapter applies
        assert models.local_id(f"{p}:{ex}", p) == ex
    assert sources.resolver_for(prefix + "x") is None  # control: a near-miss prefix routes nowhere


# --- sources default licences <-> license_compat <-> ro_crate -------------------------

_LICENCE_SPELLINGS = [
    ("CC-BY-4.0", "CC-BY-4.0"),
    ("cc-by-4.0", "CC-BY-4.0"),
    ("CC BY 4.0", "CC-BY-4.0"),
    ("https://creativecommons.org/licenses/by/4.0/", "CC-BY-4.0"),
    ("Creative Commons Attribution 4.0 International", "CC-BY-4.0"),
    ("cc0-1.0", "CC0-1.0"),
    ("https://creativecommons.org/publicdomain/zero/1.0/", "CC0-1.0"),
    ("CC-BY-NC-ND-4.0", "CC-BY-NC-ND-4.0"),
    ("MIT", "MIT"),
    ("ODC-BY-1.0", "ODC-By-1.0"),
    ("All rights reserved by the authors", None),
]


@pytest.mark.parametrize(("stated", "spdx"), _LICENCE_SPELLINGS)
def test_licence_normalization_is_idempotent_and_shared_by_the_crate(
    stated: str, spdx: str | None
) -> None:
    """license_compat.normalize_spdx is idempotent, check() reports the same SPDX id, and
    the RO-Crate export links the same licence page (one normalization, three readers)."""
    assert license_compat.normalize_spdx(stated) == spdx
    verdict = license_compat.check(stated, "commercial")
    assert verdict.spdx_id == spdx
    entity = ro_crate._license_entity(
        DataResource(id="x:1", source="x", kind="dataset", title="t", license=stated)
    )
    if spdx is None:
        assert verdict.verdict == "REVIEW"
        assert entity["@id"] == "#license" and entity["name"] == stated
        return
    assert license_compat.normalize_spdx(spdx) == spdx
    assert license_compat.check(spdx, "commercial") == verdict.model_copy(
        update={"license_raw": spdx}
    )
    assert entity["@id"] == ro_crate.SPDX_BASE + spdx


@pytest.mark.parametrize("name", sorted(sources.DEFAULT_LICENSES))
def test_every_source_default_licence_is_one_the_checker_recognises(name: str) -> None:
    """sources.default_license_for feeds license_compat.check on resolve(use=...): a
    blanket licence the registry asserts must be one the checker can read, or the
    citation it carries backs a REVIEW nobody can act on."""
    lic, policy = sources.default_license_for(name)
    assert lic and policy
    spdx = license_compat.normalize_spdx(lic)
    assert spdx == lic
    verdict = license_compat.check(None, "commercial", source_default=lic, source_policy=policy)
    assert verdict.spdx_id == spdx and verdict.verdict == "ALLOW"
    assert sources.default_license_for("no-such-source") == (None, None)  # control


# --- _mirror.dedup_by_deposit: idempotence and conservation -----------------------------

_DOIS = ["10.1/a", "10.1/A", "10.1/b"]


def _deposits() -> st.SearchStrategy[list[DataResource]]:
    row = st.tuples(
        st.sampled_from(["zenodo", "datacite", "nasacmr", "figshare", "omics"]),
        st.sampled_from([None, *_DOIS]),
        st.sampled_from([None, *(f"https://doi.org/{d}" for d in _DOIS)]),
        st.sampled_from([[], ["SRP000001"], ["MSV000000001"], ["ST000001"]]),
        st.sampled_from(["dataset", "sequencing_run"]),
    )

    def build(rows: list[tuple]) -> list[DataResource]:
        out = []
        for i, (src, doi, concept, accs, kind) in enumerate(rows):
            rid = f"datacite:{i}" if src == "datacite" else f"{src}:{i}"
            links = [Link(rel="is_version_of", target_id=concept)] if concept else []
            out.append(
                DataResource(
                    id=rid,
                    source=src,
                    kind=kind,
                    title=f"t{i}",
                    doi=doi,
                    links=links,
                    accessions=accs,
                )  # fmt: skip
            )
        return out

    return st.lists(row, max_size=8).map(build)


@_PROPS
@given(_deposits())
def test_dedup_by_deposit_is_idempotent_and_keeps_one_best_copy_per_deposit(
    rows: list[DataResource],
) -> None:
    """_mirror.dedup_by_deposit over sources.DISCOVERY_ONLY precedence: applying it twice
    is applying it once; each deposit key appears once, in first-seen order, held by a
    copy of the highest rank among its copies; every keyless record is kept, in order."""
    out = _mirror.dedup_by_deposit(rows)
    assert _mirror.dedup_by_deposit(out) == out
    keys = [_mirror.deposit_key(r) for r in rows]
    expected_keys = list(dict.fromkeys(k for k in keys if k is not None))
    kept = [r for r in out if _mirror.deposit_key(r) is not None]
    assert [_mirror.deposit_key(r) for r in kept] == expected_keys
    for r in kept:
        k = _mirror.deposit_key(r)
        copies = [c for c, ck in zip(rows, keys, strict=True) if ck == k]
        best = max(_mirror._rank(c, k) for c in copies)
        assert _mirror._rank(r, k) == best
        assert r is next(c for c in copies if _mirror._rank(c, k) == best)
    assert [r for r in out if _mirror.deposit_key(r) is None] == [
        r for r, k in zip(rows, keys, strict=True) if k is None
    ]
    assert len(out) == len(expected_keys) + keys.count(None)


# --- _relevance.title_clause (upstream) <-> MatchTiers (local ranking) ---------------------

_WORDS = st.sampled_from(
    ["snow", "leopard", "of", "the", "single-cell", "RNA", "o'neil", "mice", "x", "zebrafish"]
)


@_PROPS
@given(st.lists(_WORDS, min_size=1, max_size=4))
def test_a_title_the_title_clause_asks_for_ranks_as_a_title_match(words: list[str]) -> None:
    """router asks an upstream for ``_relevance.title_clause`` matches first, then ranks
    locally with ``MatchTiers``: each phrase the clause asks for, as a title, must score
    as naming the query in its title and anywhere, and as naming every query term."""
    query = " ".join(words)
    clause = _relevance.title_clause(query, "title")
    assert clause is not None
    phrases = re.findall(r'"([^"]*)"', clause)
    assert phrases[0] == query
    tiers = _relevance.MatchTiers(query, [])
    for phrase in phrases:
        hit = DataResource(id="x:1", source="x", kind="dataset", title=phrase)
        _, in_title, anywhere, _ = tiers.score(hit)
        assert (in_title, anywhere) == (1, 1), phrase
        assert tiers.unshown(hit) == []
        assert tiers.names_every_term(hit) == bool(tiers.terms)
    miss = DataResource(id="x:2", source="x", kind="dataset", title="unrelated words")
    assert tiers.score(miss)[1:3] == (0, 0)  # control


# --- relate._norm <-> _mirror.deposit_key <-> router's DOI spellings ---------------------

_DOI = "10.5281/zenodo.123"


def _linked(target: str) -> DataResource:
    return DataResource(
        id="datacite:10.5281/zenodo.124",
        source="zenodo",
        kind="dataset",
        title="v2",
        links=[Link(rel="is_version_of", target_id=target)],
    )


_CONCEPT = DataResource(id="zenodo:123", source="zenodo", kind="dataset", title="c", doi=_DOI)


@pytest.mark.parametrize("spelling", ["", "doi:", "DOI:", "https://doi.org/", "http://dx.doi.org/"])
def test_dedup_and_relate_agree_on_the_common_doi_spellings(spelling: str) -> None:
    """For the spellings both _mirror and relate fold, a version linked to the concept DOI
    is one deposit to dedup_by_deposit and an explicit link to relate."""
    linked = _linked(spelling + _DOI)
    assert _mirror.deposit_key(linked) == _mirror.deposit_key(_CONCEPT) == f"doi:{_DOI}"
    assert _mirror.dedup_by_deposit([_CONCEPT, linked]) == [_CONCEPT]
    assert relate._norm(spelling + _DOI) == relate._norm(_DOI) == _DOI
    other = _linked("10.5281/zenodo.999")  # control: a different DOI stays apart
    assert _mirror.dedup_by_deposit([_CONCEPT, other]) == [_CONCEPT, other]


@pytest.mark.xfail(
    strict=True,
    reason="_mirror.deposit_key leaves 'doi.org/' (folded by relate._norm) and 'info:doi/' "
    "(folded by router.resolve) on a link target, so one deposit is two search hits",
)
@pytest.mark.parametrize("spelling", ["doi.org/", "info:doi/"])
def test_dedup_folds_every_doi_spelling_the_other_modules_fold(spelling: str) -> None:
    assert router._strip_doi_scheme("info:doi/" + _DOI) == _DOI  # router: same DOI
    assert relate._norm("doi.org/" + _DOI) == _DOI  # relate: same DOI
    assert _mirror.dedup_by_deposit([_CONCEPT, _linked("https://doi.org/" + _DOI)]) == [
        _CONCEPT
    ]  # control: a spelling _mirror does fold
    assert _mirror.dedup_by_deposit([_CONCEPT, _linked(spelling + _DOI)]) == [_CONCEPT]


@pytest.mark.xfail(
    strict=True,
    reason="relate._norm leaves the 'info:doi/' spelling router.resolve accepts, so relate "
    "misses a link between a record and that DOI",
)
def test_relate_folds_the_info_doi_spelling_resolve_accepts() -> None:
    assert router._strip_doi_scheme("info:doi/" + _DOI) == _DOI
    assert relate._norm("https://doi.org/" + _DOI) == _DOI  # control
    assert relate._norm("info:doi/" + _DOI) == _DOI


# --- exports' doi.org IRIs <-> _http.doi_path -----------------------------------------

_PLAIN_DOI = "10.5061/dryad.abc"
# A SICI DOI as tests/test_doi_in_urls.py uses it: "#" is legal in a DOI.
_SICI = "10.1002/(SICI)1097-4636(199706)35:4<477::AID-JBM8>3.0.CO;2-#"
_QUERYISH = "10.1000/report?part=2"


def _doi_back(iri: str) -> str:
    """The DOI a doi.org IRI names, read as a URL: path only, percent-decoded."""
    parts = urlsplit(iri)
    assert parts.netloc == "doi.org", iri
    named = unquote(parts.path.removeprefix("/"))
    return named if not (parts.query or parts.fragment) else f"{named} (+{iri!r})"


def _croissant_identifier(doi: str) -> str:
    r = DataResource(id="x:1", source="zenodo", kind="dataset", title="t", doi=doi)
    return croissant.render(r)["identifier"]


def _croissant_derived(doi: str) -> str:
    r = DataResource(
        id="x:1", source="zenodo", kind="dataset", title="t",
        links=[Link(rel="is_derived_from", target_id=doi)],
    )  # fmt: skip
    return croissant.render(r)["prov:wasDerivedFrom"][0]["@id"]


def _ro_crate_identifier(doi: str) -> str:
    r = DataResource(id="x:1", source="zenodo", kind="dataset", title="t", doi=doi)
    graph = ro_crate.render(r, created=_NOW)["@graph"]
    return next(e for e in graph if e["@id"] == "./")["identifier"]


def _run_crate_identifier(doi: str) -> str:
    hit = DataResource(id="zenodo:1", source="zenodo", kind="dataset", title="t", doi=doi)
    page = SearchResult(query="q", total=1, count=1, results=[hit])
    graph = run_crate.render(page, now=_NOW)["@graph"]
    return next(e for e in graph if e["@id"] == "#hit-0")["identifier"]


_RAW_DOI_IRI = pytest.mark.xfail(
    strict=True,
    reason="exports build https://doi.org/{doi} raw (not via _http.doi_path), so a DOI "
    "holding '#' or '?' names a different DOI in the published IRI",
)
_EXPORTS = [
    pytest.param(_croissant_identifier, id="croissant.identifier"),
    pytest.param(_croissant_derived, id="croissant.wasDerivedFrom"),
    pytest.param(_ro_crate_identifier, id="ro_crate.identifier", marks=_RAW_DOI_IRI),
    pytest.param(_run_crate_identifier, id="run_crate.identifier", marks=_RAW_DOI_IRI),
]


@pytest.mark.parametrize("export", _EXPORTS)
def test_an_exported_doi_iri_names_the_records_doi(export: Any) -> None:
    """croissant/ro_crate/run_crate vs _http.doi_path: read back as a URL, the doi.org IRI
    an export publishes names the record's DOI, for every legal DOI."""
    assert _doi_back(export(_PLAIN_DOI)) == _PLAIN_DOI  # control
    assert _doi_back(f"https://doi.org/{_http.doi_path(_SICI)}") == _SICI  # the fix exists
    assert _doi_back(export(_SICI)) == _SICI
    assert _doi_back(export(_QUERYISH)) == _QUERYISH


# --- _relevance.balance_query (router) <-> with_plurals (adapters) ----------------------


@_PROPS
@given(st.text(alphabet='ab ()"\\', max_size=10))
def test_balance_query_is_idempotent_on_queries_without_backslashes(query: str) -> None:
    """router.search_page balances "once": the result is balanced and needs no second
    pass. Holds for every query with no backslash (the escape rule is the defect below)."""
    query = query.replace("\\", "")
    once, dropped = _relevance.balance_query(query)
    assert _relevance.balance_query(once) == (once, [])
    assert once.count('"') % 2 == 0
    depth = 0
    for i, part in enumerate(once.split('"')):
        if i % 2 == 0:  # outside quotes
            for c in part:
                depth += {"(": 1, ")": -1}.get(c, 0)
                assert depth >= 0, once
    assert depth == 0, once
    # Conservation: only the reported marks were removed (whitespace aside).
    kept = sorted(query.replace(" ", ""))
    for mark in dropped:
        kept.remove(mark)
    assert sorted(once.replace(" ", "")) == kept


@pytest.mark.xfail(
    strict=True,
    reason="balance_query can drop a mark between a backslash and a quote, leaving an "
    "unescaped quote unmatched in the query router sends upstream",
)
@pytest.mark.parametrize("query", ['\\(""', '\\)"x"', 'C:\\("a" b'])
def test_balance_query_output_needs_no_second_pass(query: str) -> None:
    assert _relevance.balance_query('a (b "c"') == ('a b "c"', ["("])  # control
    once, dropped = _relevance.balance_query(query)
    assert dropped  # it did repair something
    assert _relevance.balance_query(once) == (once, [])


@pytest.mark.xfail(
    strict=True,
    reason="with_plurals ignores the backslash-escaped quote balance_query honours, so it "
    "rewrites words inside a quoted phrase into '(w OR ws)'",
)
def test_with_plurals_leaves_a_balanced_phrase_with_an_escaped_quote_as_written() -> None:
    plain = '"snow leopard" cat'
    assert _relevance.with_plurals(plain) == '"snow leopard" (cat OR cats)'  # control
    phrase = '"snow \\" leopard"'
    assert _relevance.balance_query(phrase) == (phrase, [])  # balanced: one phrase
    assert _relevance.with_plurals(phrase) == phrase


# --- models.year_from (every dated adapter) <-> router.resolve ---------------------------


def test_a_dated_record_resolves_to_an_int_year_or_none() -> None:
    record = _zenodo_record(rtype="dataset", published="2020-05-01")
    record["doi"] = "10.5281/zenodo.1"

    async def resolve_with(published: str) -> int | None:
        record["metadata"]["publication_date"] = published
        router._RESOLVE_CACHE.clear()
        transport = httpx.MockTransport(lambda _r: httpx.Response(200, json=record))
        async with httpx.AsyncClient(transport=transport) as client:
            return (await router.resolve(client, "zenodo:1")).year

    assert asyncio.run(resolve_with("2020-05-01")) == 2020  # control
    assert models.year_from("2020", "1999") == 2020
    assert asyncio.run(resolve_with("\u00b2\u2070\u00b2\u2070-01-01")) is None


# --- exports conserve the record's files -------------------------------------------------


@_PROPS
@given(st.lists(st.text(min_size=1, max_size=10), max_size=6, unique=True))
def test_exports_carry_one_entity_per_file(names: list[str]) -> None:
    """croissant.render and ro_crate.render over the same record: one FileObject / File
    per file, distinct names giving distinct ``@id``s, none colliding with the crate's
    own entities, and the crate's ``hasPart`` naming each file once."""
    files = [FileEntry(name=n, url=f"https://h.example/f/{i}") for i, n in enumerate(names)]
    r = DataResource(id="x:1", source="zenodo", kind="dataset", title="t", files=files)
    dist = croissant.render(r)["distribution"]
    assert [o["name"] for o in dist] == names
    assert len({o["@id"] for o in dist}) == len(names)
    graph = ro_crate.render(r, created=_NOW)["@graph"]
    ids = [e["@id"] for e in graph]
    assert len(ids) == len(set(ids))
    root = next(e for e in graph if e["@id"] == "./")
    assert [p["@id"] for p in root["hasPart"]] == [f.url for f in files]
    assert [e["name"] for e in graph if e.get("@type") == "File"] == names
