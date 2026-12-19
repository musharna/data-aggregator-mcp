"""Multi-source router for the archives layer.

Fans out adapter ``search`` coroutines in parallel, normalizes into one
``DataResource`` stream, dedups by DOI (native fetch backends win over
DataCite metadata), and routes ``resolve`` by id prefix. Per-source failures
are captured into an errors map and surfaced — never silently swallowed (a
dropped adapter would make the model conclude "no data exists").

This module is the ORCHESTRATOR. Two self-contained policies it only sequences
live next door, and the dependency runs one way — neither imports back:

* ``_mirror``   — record identity: exact-DOI dedup + cross-repo mirror collapse.
* ``_ontology`` — entity → synonym-expanded query, plus the unresolved echo.

Both are re-exported below under their historical private names, so the merge
path's existing callers and tests address live code rather than a copy.
"""

from __future__ import annotations

import asyncio
import functools
import json
import logging
import math
import os
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

import httpx

from data_aggregator_mcp import (
    _cursor,
    _mirror,
    _ontology,
    _pushdown,
    datacite,
    embeddings,
    fetch_gate,
    operate,
    sources,
    taxonomy,
    zenodo,
)
from data_aggregator_mcp import query_understanding as query_understanding_mod
from data_aggregator_mcp import relate as relate_mod
from data_aggregator_mcp._cache import MISS, TTLCache
from data_aggregator_mcp._merge import interleave
from data_aggregator_mcp._relevance import (
    MatchTiers,
    any_word,
    balance_query,
    title_clause,
    with_plurals,
)
from data_aggregator_mcp.errors import UpstreamUnavailableError, ValidationError
from data_aggregator_mcp.models import (
    SEARCH_LIST_LIMITS,
    AssayExpansion,
    ChemicalExpansion,
    DataResource,
    Link,
    MeshExpansion,
    QueryExpansion,
    QueryUnderstanding,
    RelateResult,
    SearchResult,
    Taxon,
    TaxonExpansion,
    TissueExpansion,
    UnresolvedEntity,
    compact,
    dense,
    derive_access_modes,
    derive_version_status,
)

# Imported by name: `_select`'s own `sources` parameter shadows the module inside it.
from data_aggregator_mcp.sources import SourceAdapter

_VALID_KINDS = {"dataset", "sequencing_run", "study", "publication", "software"}
# Records that hold data, as against a paper, figure, tool or untyped item about it.
_DEPOSIT_KINDS = frozenset({"dataset", "sequencing_run", "study"})

# A2.P2: hard cap on the number of query variants fanned out (incl. the original as
# variant 0). The upstream fan-out is N variants × M sources × size, so this bounds the
# N× cost. The original query is ALWAYS variant 0, so its hits are always candidates; the
# merged union is re-ranked and cut to `size`, so they are not guaranteed a place on the page.
MAX_QUERY_VARIANTS = 4

logger = logging.getLogger(__name__)


def _dedup_ci(queries: list[str]) -> list[str]:
    """Case-insensitively dedup a list of query strings, preserving first-seen order, and
    drop blank ones. Used to assemble the multi-query variant list: the first query is the
    original and is always kept as variant 0, blank too (facets alone). The caller pairs
    variant 0 with the original's expansion, so dropping a blank original shifted every
    variant one place against its expansion."""
    seen: set[str] = set()
    out: list[str] = []
    for q in queries:
        key = q.strip().casefold()
        if out and (not key or key in seen):
            continue
        seen.add(key)
        out.append(q)
    return out


# Name → adapter module, in dedup-precedence order. Single source of truth is the central
# registry (sources.py); it also derives the fetch gate and the discovery-only set, so the
# resolve dispatch below can never drift out of sync with them (that gap was the uniprot bug).
_ADAPTERS: dict[str, sources.SourceAdapter] = sources.ADAPTERS
_ALIASES: dict[str, tuple[str, ...]] = sources.ALIASES


def _cache_ttl() -> float:
    raw = os.environ.get("CACHE_TTL_SECONDS")
    if raw is None:
        return 3600.0
    try:
        ttl = float(raw)
    except ValueError:
        ttl = math.nan
    # nan parses but never expires an entry (every comparison with it is False).
    if math.isnan(ttl):
        logger.warning("CACHE_TTL_SECONDS=%r is not a number of seconds; using 3600", raw)
        return 3600.0
    return ttl


_RESOLVE_CACHE = TTLCache(maxsize=512, ttl=_cache_ttl())


def available_sources() -> list[str]:
    return list(_ADAPTERS)


def _select(
    sources: list[str] | None, errors: dict[str, str] | None = None
) -> dict[str, SourceAdapter]:
    """The adapters ``sources`` names. An archive name (``geo``, ``figshare``) selects the
    sources that search it (``sources.ALIASES``), and ``errors['sources']`` says so: the
    results come from the whole source, not only from that archive. The adapters come back
    in registry order, whatever order ``sources`` lists them in: that order is the dedup
    precedence (the first copy of a shared DOI is kept)."""
    if sources is None:
        return dict(_ADAPTERS)
    if isinstance(sources, str):
        # A str is iterable, so it used to be read letter by letter ("unknown source 'z'").
        raise ValidationError(f"sources must be a list of source names, not the string {sources!r}")
    if not sources:
        # An explicit empty list used to fan out to nothing and return a successful,
        # empty page — "no data" rather than "you selected nothing".
        raise ValidationError(
            f"sources must name at least one source (or be omitted for all): {', '.join(_ADAPTERS)}"
        )
    wanted: set[str] = set()
    aliased: dict[str, tuple[str, ...]] = {}
    for name in sources:
        if name in _ADAPTERS:
            wanted.add(name)
        elif name in _ALIASES:
            aliased[name] = _ALIASES[name]
            wanted.update(_ALIASES[name])
        else:
            raise ValueError(f"unknown source {name!r}; available: {', '.join(_ADAPTERS)}")
    selected = {n: adapter for n, adapter in _ADAPTERS.items() if n in wanted}
    if aliased and errors is not None:
        errors["sources"] = (
            "archive names searched through the sources that hold them: "
            + "; ".join(f"{a} -> {' + '.join(ns)}" for a, ns in aliased.items())
            + ". Results come from the whole source, not only that archive."
        )
    return selected


# Cross-source record identity (exact-DOI dedup + mirror collapse) lives in _mirror;
# ontology query expansion lives in _ontology. Both are pure policy this module only
# sequences. Re-exported under their historical private names: they are the internal
# surface the merge path — and its tests — already address.
_DISCOVERY_ONLY_SOURCES = _mirror.DISCOVERY_ONLY_SOURCES
_fetch_priority = _mirror.fetch_priority
_dedup = _mirror.dedup_by_deposit
_deposit_key = _mirror.deposit_key
_normalize_title = _mirror.normalize_title
_first_author_name_key = _mirror.first_author_name_key
_fingerprint_key = _mirror.fingerprint_key
_checksums = _mirror.checksums
_survivor_rank = _mirror.survivor_rank
_collapse_mirrors = _mirror.collapse_mirrors

_or_group = _ontology.or_group
_ONTOLOGY_FIELDS = _ontology.ONTOLOGY_FIELDS
_unresolved_entities = _ontology.unresolved_entities
_expand_organism = _ontology.expand_organism
_expand_disease = _ontology.expand_disease
_expand_tissue = _ontology.expand_tissue
_expand_chemical = _ontology.expand_chemical
_expand_assay = _ontology.expand_assay
FacetGroup = _ontology.FacetGroup


def _encode_groups(groups: Sequence[FacetGroup]) -> list[list[Any]]:
    """Cursor form of the facet groups: ``[[input, [terms...]], ...]``."""
    return [[g.input, list(g.terms)] for g in groups]


def _decode_groups(state: dict[str, Any]) -> list[FacetGroup]:
    """The facet groups a cursor carries (``_cursor.decode`` validated their shape). A
    cursor minted before they were stored has none: its operator-limited backends are
    sent the full expansion, as before."""
    return [FacetGroup(input=i, terms=tuple(t)) for i, t in state.get("fg") or []]


async def _enrich_resource(client: httpx.AsyncClient, r: DataResource) -> DataResource:
    """Normalize ``r.organism`` → ``r.taxa`` (taxid+canonical) and append a
    ``described_in`` cross-link to plant-genomics-mcp for Viridiplantae taxa.
    Returns ``r`` unchanged when nothing resolved. May raise (caller handles).
    """
    taxa = list(r.taxa)
    links = list(r.links)
    seen_taxids = {t.taxid for t in taxa}
    seen_links = {lnk.target_id for lnk in links}
    for name in dict.fromkeys(r.organism):  # distinct, order-preserving
        info = await taxonomy.resolve_taxon(client, name)
        if info is None:
            continue
        if info.taxid not in seen_taxids:
            taxa.append(Taxon(taxid=info.taxid, name=info.canonical_name))
            seen_taxids.add(info.taxid)
        if info.is_plant:
            target = f"plant-genomics:taxid:{info.taxid}"
            if target not in seen_links:
                links.append(Link(rel="described_in", target_id=target))
                seen_links.add(target)
    if len(taxa) == len(r.taxa) and len(links) == len(r.links):
        return r
    return r.model_copy(update={"taxa": taxa, "links": links})


async def _enrich(
    client: httpx.AsyncClient, resources: list[DataResource], errors: dict[str, str]
) -> list[DataResource]:
    """Enrich each organism-bearing resource with taxon info, concurrently. A taxonomy
    failure is recorded once in ``errors['taxonomy']`` and that resource is returned
    un-enriched; the others still enrich.

    Concurrent (was sequential): the RTT-serialized awaits left an ``NCBI_API_KEY``'s
    10/s budget unused. The shared token-bucket limiter and ``resolve_taxon``'s cache
    bound the fan-out (page size <= 50), so a gather is safe and ~2-3x faster on a cold
    page. A down NCBI now costs one bounded burst per page instead of a single probe —
    an acceptable trade for the common-case latency win.
    """
    results = await asyncio.gather(
        *(_enrich_resource(client, r) if r.organism else _identity(r) for r in resources),
        return_exceptions=True,
    )
    out: list[DataResource] = []
    # gather() returns one outcome per awaitable, so strict= cannot change behaviour.
    for original, res in zip(resources, results, strict=True):  # pragma: no mutate
        if isinstance(res, BaseException):
            errors.setdefault("taxonomy", f"{type(res).__name__}: {res}")
            out.append(original)
        else:
            out.append(res)
    return out


async def _identity(r: DataResource) -> DataResource:
    """Await-able passthrough so gather() can mix enriched and organism-less resources."""
    return r


def _passes_filters(r: DataResource, f: dict[str, Any]) -> bool:
    """Apply the E2 facet filters to a normalized resource. A record with
    ``year is None`` is dropped whenever either year bound is set (cannot prove
    it satisfies the bound — fail toward exclusion).

    Runs on EVERY stream, including those that pushed the filters upstream
    (``_pushdown``): it is the correctness net for a record the upstream mis-dates.
    """
    pa, pb, kind = f.get("published_after"), f.get("published_before"), f.get("kind")
    if kind is not None and r.kind != kind:
        return False
    if (pa is not None or pb is not None) and r.year is None:
        return False
    if pa is not None and r.year < pa:
        return False
    if pb is not None and r.year > pb:  # noqa: SIM103 — parallel guard-clause style
        return False
    return True


def _with_version_status(r: DataResource) -> DataResource:
    """Mark ``r`` superseded when its links name a newer version. Links cannot prove a
    record is the latest, so otherwise ``r`` keeps whatever currency its adapter set."""
    is_latest, superseded_by = derive_version_status(r.links)
    if superseded_by is None:
        return r
    return r.model_copy(update={"is_latest": is_latest, "superseded_by": superseded_by})


def _comp_key(vi: int, name: str) -> str:
    """Serialize a composite ``(variant_index, stream)`` offset key for the multi-query
    cursor. JSON object keys must be strings, so we join with a separator that cannot
    appear in a variant index (digits) — the stream key follows the first colon."""
    return f"{vi}:{name}"


# --- paging core ---------------------------------------------------------------------
#
# A page is fanned out over STREAMS: one per selected source, or one per sub-database of
# a composite source (omics -> omics/geo, omics/sra, omics/bioproject), and in multi-query
# mode one per (variant, stream). Each stream keeps its own offset in the cursor, counted
# in that stream's OWN coordinates (the upstream's result order), plus the positions past
# that offset already returned ("ahead"). Three bugs came from counting anything else:
#
# * composite sources shared one offset across their sub-databases (60/90 records lost);
# * a record dropped by DOI dedup occupied a slot upstream but was not counted, so the
#   loser's source lagged one record and every later page repeated one;
# * window re-ranking (rank=semantic, multi-query) consumed the whole fetched window but
#   emitted `size`, so everything else in the window was never returned.
#
# Re-ranking may emit a stream's record 5 before its record 2. The offset then advances
# only over the contiguous prefix already handled; record 5 goes in "ahead" and is skipped
# when the window is fetched again, so nothing is lost and nothing repeats.


@dataclass(frozen=True)
class _Stream:
    key: str  # cursor offset key
    label: str  # errors[] key when the stream fails
    call: Callable[..., Awaitable[tuple[int, list[DataResource]]]]  # (size=, offset=)
    source: str  # source / sub-source name, without the multi-query variant
    # Some active filter was NOT pushed upstream: this stream's total is unfiltered and
    # its window can be thinned by the post-filter (reported in errors["filters"]).
    post_filtered: bool
    # The upstream matches only records holding every query word (the adapter's
    # ``REQUIRES_EVERY_WORD``), so an extra word can empty it (errors["all_words"]).
    every_word: bool = False
    # The records of an every-word upstream holding only some of the query words
    # (``ANY_WORD_FILL``): its total, any record holding one word, is not the search's.
    fill: bool = False


def _source_streams(
    client: httpx.AsyncClient,
    adapters: dict[str, SourceAdapter],
    *,
    expanded: str,
    plain: str,
    filters: dict[str, Any],
    pushdown: bool,
    plurals: bool,
    title_tier: bool,
    deposit_tier: bool,
    plural_streams: bool,
    any_words: bool,
    vi: int | None = None,
    groups: Sequence[FacetGroup] = (),
    notes: list[str] | None = None,
) -> list[_Stream]:
    """One stream per adapter, or per sub-source for composite adapters (``SUBSOURCES``
    + ``search_subsource``). Keyword-only sources are sent ``plain`` (the query before
    ontology expansion), the rest ``expanded``. ``vi`` namespaces the keys for a
    multi-query variant.

    A sub-source listed in its adapter's ``OPERATOR_LIMITS`` rejects queries with more
    AND/OR/NOT words than its limit, so it is sent the same expansion rebuilt from
    ``groups`` to fit (``_ontology.within_operator_limit``); what that left out, or that
    it fell back to ``plain``, is appended to ``notes``.

    An adapter implementing ``_pushdown.FilterPushdown`` is sent the active filters it
    can evaluate upstream (unless ``pushdown`` is off: a cursor minted before pushdown
    holds offsets into the UNFILTERED upstream order). Only the pushed subset is sent,
    and with no active filter the call is exactly the unfiltered one.

    A composite adapter's ``SUBSOURCE_KINDS`` names the one kind every record of a listed
    sub-source carries. With a kind filter, a sub-source of another kind is not searched:
    the post-filter removed all its records and its unfiltered total was counted (SRA's
    runs under kind=study).

    An adapter declaring ``QUERY_PLURALS`` sends each plain word with its plural
    upstream; with ``plurals`` off (a cursor minted before it did, whose offsets index
    the query as written) it is told not to.

    A composite adapter declaring ``PLURAL_STREAM`` sends each sub-source the query as
    written, and what each plain word's plural adds as a stream of its own
    (``<name>/<sub>/plurals``: the plural form NOT the query): its upstream returns records
    in an order that has nothing to do with the query, so in one stream the added records
    push the ones naming every word past the window fetched. With ``plural_streams`` off
    (a cursor minted before) or a query with no word to pluralise, there is no such stream.

    An adapter declaring ``TITLE_FIELD`` is sent a plain-words query as two streams that
    split it: the records holding it in that field (``<name>/title``), then the rest. The
    ranking puts a title match first only among the hits fetched, and DataCite ranked
    its snow leopard title matches 95th to 337th of 480 by its own relevance (R4,
    2026-10-06). With ``title_tier`` off (a cursor minted before, whose offsets index the
    query as one stream, or a multi-query variant) it is sent whole.

    An adapter that also declares ``DEPOSIT_CLAUSE`` has its title matches split again,
    data deposits (``<name>/deposits``) before the rest (``<name>/title``): DataCite held
    221 snow leopard title matches of every type, and ranked the figshare datasets S29 and
    S32 120th and 114th among them, behind papers; among its 62 datasets they are 42nd
    and 39th (2026-10-07). With ``deposit_tier`` off (a cursor minted before), or a kind
    filter already sent upstream, the title matches stay one stream.

    An adapter declaring ``ANY_WORD_FILL`` (its upstream needs every word) is also sent
    the records holding only some of a plain-words query's words, as a stream of its own
    (``<name>/any``: the words ORed, NOT the query), so a record lacking one word of a
    long query is still found; the ranking puts it below the hits naming more. In round 3
    T4, DataCite's top 50 for the agents' own queries held 8 of the 24 key studies it
    holds, and 16 with the words ORed, the 8 among them (2026-10-15). With ``any_words``
    off (a cursor minted before, or a multi-query variant) or a query of one word or with
    syntax, there is no such stream. An adapter that also declares ``FILLS_IN_CODE``
    matches the words in our code, which reads no OR, so the fill asks it for the query
    with ``some_words=True`` instead: CELLxGENE and the Metabolomics Workbench, where the
    agents' round-3 queries that found no key study found one at rank 1 or 2 so asked
    (5 of 23 and 10 of 27, probed 2026-10-16)."""
    wanted = _pushdown.active(filters)
    out: list[_Stream] = []
    for name, adapter in adapters.items():
        q = plain if name in sources.KEYWORD_ONLY else expanded
        subs = getattr(adapter, "SUBSOURCES", None)
        parts: list[tuple[str, str, Callable[..., Awaitable[tuple[int, list[DataResource]]]]]]
        pushed: dict[str, Any] = {}
        if subs:
            limits: dict[str, int] = getattr(adapter, "OPERATOR_LIMITS", {})
            split = plurals and plural_streams and getattr(adapter, "PLURAL_STREAM", None)
            kinds: dict[str, str] = getattr(adapter, "SUBSOURCE_KINDS", {})
            parts = []
            for sub in subs:
                if "kind" in wanted and kinds.get(sub, wanted["kind"]) != wanted["kind"]:
                    continue  # no record of it can pass the kind filter
                sq = _within_limit(f"{name}/{sub}", q, plain, groups, limits.get(sub), notes)
                pq = with_plurals(sq) if split else sq
                for key, query in [(f"{name}/{sub}", sq)] + (
                    [(f"{name}/{sub}/plurals", f"({pq}) NOT ({sq})")] if pq != sq else []
                ):
                    call = functools.partial(
                        adapter.search_subsource,  # type: ignore[attr-defined]
                        client,
                        sub,
                        query,
                    )
                    parts.append((key, f"{name}/{sub}", call))
        else:
            if pushdown and wanted and isinstance(adapter, _pushdown.FilterPushdown):
                pushed = adapter.pushable(wanted)
            field = getattr(adapter, "TITLE_FIELD", None) if title_tier else None
            clause = title_clause(plain, field) if field else None
            if clause:
                split = deposit_tier and "kind" not in pushed
                deposits = getattr(adapter, "DEPOSIT_CLAUSE", None) if split else None
                titled = (
                    [
                        (f"{name}/deposits", f"({q}) AND {clause} AND {deposits}"),
                        (f"{name}/title", f"({q}) AND {clause} AND NOT {deposits}"),
                    ]
                    if deposits
                    else [(f"{name}/title", f"({q}) AND {clause}")]
                )
                parts = [
                    *(
                        (key, name, _adapter_call(client, adapter, query, plurals, pushed))
                        for key, query in titled
                    ),
                    (
                        name,
                        name,
                        _adapter_call(client, adapter, f"({q}) AND NOT {clause}", plurals, pushed),
                    ),
                ]
            else:
                parts = [(name, name, _adapter_call(client, adapter, q, plurals, pushed))]
            some = (
                any_word(plain) if any_words and getattr(adapter, "ANY_WORD_FILL", None) else None
            )
            if some:
                fill = (
                    functools.partial(
                        _adapter_call(client, adapter, q, plurals, pushed), some_words=True
                    )
                    if getattr(adapter, "FILLS_IN_CODE", None)
                    else _adapter_call(client, adapter, f"({some}) AND NOT ({q})", plurals, pushed)
                )
                parts.append((f"{name}/any", name, fill))
        residual = any(k not in pushed for k in wanted)
        every_word = bool(getattr(adapter, "REQUIRES_EVERY_WORD", None))
        for skey, src, fn in parts:
            filling = skey == f"{name}/any"
            key, label = (skey, skey) if vi is None else (_comp_key(vi, skey), f"{skey}#v{vi}")
            out.append(
                _Stream(
                    key=key,
                    label=label,
                    call=fn,
                    source=src,
                    post_filtered=residual,
                    every_word=every_word and not filling,
                    fill=filling,
                )
            )
    return out


def _adapter_call(
    client: httpx.AsyncClient,
    adapter: SourceAdapter,
    query: str,
    plurals: bool,
    pushed: dict[str, Any],
) -> Callable[..., Awaitable[tuple[int, list[DataResource]]]]:
    """``adapter.search`` bound to ``query``, told not to send plurals when ``plurals`` is
    off, and sent ``pushed`` filters only when there are some (with none the call is
    exactly the unfiltered one)."""
    call = functools.partial(adapter.search, client, query)
    if not plurals and getattr(adapter, "QUERY_PLURALS", None):
        call = functools.partial(call, plurals=False)
    if pushed:
        call = functools.partial(call, filters=pushed)
    return call


def _all_words_note(empty: list[str], query: str | None, filled: Sequence[str]) -> str | None:
    """Advisory for streams whose upstream requires every query word and matched
    nothing: without it, a source's 0 next to errors{} reads as "no such data", when the
    words only failed to meet in one record (GEO: "tardigrade" 221, "tun" 464,
    "tardigrade dehydration tun" 0; probed 2026-10-05). Only for a query of two or more
    words; one word cannot be dropped. A source in ``filled`` was searched for records
    holding only some of the words, so it says that its hits are those, which ``total``
    does not count: its 0 beside them read as a fault."""
    words = query.split() if query else []
    if not empty or len(words) < 2:
        return None
    none = [s for s in empty if s not in filled]
    some = [s for s in empty if s in filled]
    parts = []
    if none:
        they = "they return" if len(none) > 1 else "it returns"
        parts.append(
            f"{', '.join(none)} matched nothing: {they} only records holding every word of "
            "the query, so a search with fewer words may find some"
        )
    if some:
        parts.append(
            f"{', '.join(some)} held no record with every word of the query, so "
            f"{'their' if len(some) > 1 else 'its'} hits here hold only some of the words, "
            "and `total` does not count them"
        )
    return "; ".join(parts)


def _total_note(counted: dict[str, int], every_word: set[str], query: str | None) -> str | None:
    """``errors['total']``: what ``total`` adds up. It is the sum of each source's own
    count, and a source that does not need every word counts records holding any one of
    them: "Phelipanche aegyptiaca RNA-seq" gave 66,402 with nothing saying so, Zenodo
    22,121 and BioStudies 36,163 of it, DataCite 4 (MCP-server audit, 2026-11-10). No
    count is invented: the note only splits ``total`` into the counts it was summed from,
    largest first. Only for a query of two or more words with such a source in the sum:
    elsewhere every count is of records holding the whole query, and a note on every
    search would leave ``errors`` never empty."""
    counts = sorted(((n, src) for src, n in counted.items() if n), key=lambda c: -c[0])
    some = [src for _, src in counts if src not in every_word]
    if len(query.split() if query else []) < 2 or not some:
        return None
    note = (
        "`total` adds up the count each source reports, so it is not a count of distinct "
        "hits: " + ", ".join(f"{src} {n}" for n, src in counts)
    )
    note += f". {', '.join(some)} may count records holding any one of the query words, not all"
    every = [src for _, src in counts if src in every_word]
    if every:
        verb = "counts" if len(every) == 1 else "count"
        note += f"; {', '.join(every)} {verb} only records holding every word"
    return note


def _within_limit(
    label: str,
    q: str,
    plain: str,
    groups: Sequence[FacetGroup],
    limit: int | None,
    notes: list[str] | None,
) -> str:
    """``q`` for a stream whose upstream allows at most ``limit`` operators: unchanged
    when there is no limit, no expansion to shorten, or it already fits; otherwise the
    expansion rebuilt from ``groups`` to fit, or ``plain`` when not even one name per
    facet fits. Each change is described in ``notes``."""
    if limit is None or not groups or _ontology.count_operators(q) <= limit:
        return q
    fitted = _ontology.within_operator_limit(plain, groups, limit)
    if fitted is None:
        if notes is not None:
            notes.append(
                f"{label} accepts at most {limit} AND/OR/NOT operators, too few for one "
                "name per facet, so it was searched with the plain query"
            )
        return plain
    shortened, left_out = fitted
    if notes is not None:
        notes.append(
            f"{label} accepts at most {limit} AND/OR/NOT operators, so it was searched "
            f"with a shorter expansion that left out {', '.join(map(repr, left_out))}"
        )
    return shortened


def _operator_limit_note(notes: list[str]) -> str | None:
    """One ``errors['operator_limit']`` entry; a multi-query search repeats the same
    note per variant."""
    return "; ".join(dict.fromkeys(notes)) or None


def _stored_offset(offsets: dict[str, int], key: str) -> int:
    """The stream's offset; a cursor minted before composite sources were split into
    sub-streams stored one ``omics`` offset — fall back to it for ``omics/geo``."""
    if key in offsets:
        return offsets[key]
    # A key holds at most one "/" (source/sub-source), so rpartition would read the same.
    return offsets.get(key.partition("/")[0], 0)  # pragma: no mutate


# Characters of hits one search page may carry. Claude Code passes a tool result of up to
# about 50,000 characters to the model and saves a longer one to a file the model may
# have no tool to read; in the 2026-10-05 head-to-head, 9 of 95 results were lost so.
# The rest of the 50k is for the page's envelope (expansions, errors, cursor).
SEARCH_PAGE_CHARS = 38_000
# Taxon enrichment runs after the page is cut: per organism, at most one taxon and one
# plant cross-link, ~130 characters together.
_ENRICH_CHARS_PER_ORGANISM = 130


def _hit_chars(r: DataResource) -> int:
    """Characters ``r`` will take in the page, as compacted, enriched and sent."""
    organisms = min(len(r.organism), SEARCH_LIST_LIMITS["organism"])
    # Equivalent mutants: every field a search hit carries dumps alike in "json" and
    # "python" mode (the Any-typed export dicts are set on resolve only), and
    # ensure_ascii=None reads as False. test_the_budget_counts_a_hit_as_it_is_sent pins the
    # form: Claude Code hands the model compact JSON with accents unescaped (R2 logs).
    # pragma: no mutate start
    sent = json.dumps(
        dense(compact(r).model_dump(mode="json")), separators=(",", ":"), ensure_ascii=False
    )
    # pragma: no mutate end
    return len(sent) + _ENRICH_CHARS_PER_ORGANISM * organisms


# The longest a page waits for one stream. Timing the round-3 queries (83 searches, every
# source, 2026-10-17) once MassIVE kept its word counts: the slowest stream of a search
# answered within 20 s in 79; the other 4 were single stalls of 27-56 s (MassIVE twice,
# OmicsDI, OpenAIRE), each holding the whole page. A stream past it fails as an outage
# does, named in ``errors``.
STREAM_DEADLINE_S = 20.0


async def _by_deadline(call: Awaitable[Any]) -> Any:
    try:
        return await asyncio.wait_for(call, STREAM_DEADLINE_S)
    except TimeoutError:
        raise UpstreamUnavailableError(
            f"no answer within {STREAM_DEADLINE_S:g} s", down=True
        ) from None


@dataclass
class _Page:
    emitted: list[DataResource]
    total: int
    offsets: dict[str, int]
    ahead: dict[str, list[int]]
    more: bool
    # Labels of every-word streams that answered with a total of 0 (not failed).
    empty_every_word: list[str] = field(default_factory=list)
    # Those of them whose fill found records holding only some of the words.
    filled: list[str] = field(default_factory=list)
    # What ``total`` adds up, per source (``_total_note``), and the sources in it that
    # count only records holding every word.
    counted: dict[str, int] = field(default_factory=dict)
    every_word: set[str] = field(default_factory=set)


async def _fetch_page(
    client: httpx.AsyncClient,
    streams: list[_Stream],
    *,
    size: int,
    offsets: dict[str, int],
    ahead: dict[str, list[int]],
    filters: dict[str, Any],
    rank_query: str | None,
    errors: dict[str, str],
    tiers: MatchTiers,
) -> _Page:
    """Fan out every stream at its offset, dedup, (re-)rank, emit up to ``size`` records
    that pass ``filters``, and account for what was handled per stream. The candidates are
    ordered by ``tiers`` (hits naming more of the search first, round-robin within equal
    hits; a source's every-word hits before its fill, in the places its hits hold); a
    ``rank_query`` then re-ranks them by embedding similarity to it."""
    base = {s.key: _stored_offset(offsets, s.key) for s in streams}
    outcomes = await asyncio.gather(
        *(_by_deadline(s.call(size=size, offset=base[s.key])) for s in streams),
        return_exceptions=True,
    )
    fetched: dict[str, list[DataResource]] = {}
    totals: dict[str, int] = {}
    total = 0
    counted: dict[str, int] = {}
    # gather() returns one outcome per awaitable, so strict= cannot change behaviour.
    for s, outcome in zip(streams, outcomes, strict=True):  # pragma: no mutate
        if isinstance(outcome, BaseException):
            # Surface the failure (incl. CancelledError) by stream — never "0 results".
            errors[s.label] = f"{type(outcome).__name__}: {outcome}"
            fetched[s.key], totals[s.key] = [], 0
            continue
        stream_total, recs = outcome
        if not s.fill:
            total += stream_total
            counted[s.source] = counted.get(s.source, 0) + stream_total
        fetched[s.key], totals[s.key] = list(recs), stream_total
    # A source is empty when every one of its streams (one per query variant, and GEO's
    # plurals) answered and matched nothing; a stream that found something, or failed,
    # says otherwise: GEO's query failed, its plurals answered 0, and it was called empty
    # (2026-10-17). Its fill matched only some of the words, so is not one of them:
    # counted, its hits hid that DataCite held no record with every word (2026-10-16).
    answered = [s for s in streams if s.label not in errors]
    empty_every_word = [
        src
        for src in dict.fromkeys(s.source for s in answered if s.every_word)
        if all(
            s in answered and totals[s.key] == 0 for s in streams if s.source == src and not s.fill
        )
    ]
    filled = [
        src
        for src in empty_every_word
        if any(totals[s.key] for s in answered if s.source == src and s.fill)
    ]

    prior = {s.key: set(ahead.get(s.key, [])) for s in streams}
    # Candidates in upstream relevance order (fair round-robin across streams), minus the
    # positions an earlier page already returned.
    ordered = interleave(
        [
            [(s.key, i, r) for i, r in enumerate(fetched[s.key]) if i not in prior[s.key]]
            for s in streams
        ]
    )
    # Dedup: the same id twice (two query variants) keeps the first; copies of one deposit
    # (a shared DOI, a version of the same concept, runs of one study) keep the _dedup
    # winner. Losers are not emitted but DO occupy their upstream position.
    seen_ids: set[str] = set()
    unique: list[tuple[str, int, DataResource]] = []
    dropped: list[tuple[str, int, DataResource]] = []
    for c in ordered:
        (dropped if c[2].id in seen_ids else unique).append(c)
        seen_ids.add(c[2].id)
    # A copy the filters remove cannot stand for a deposit that a copy they keep also
    # holds: picked first, an undated DataONE copy or a deposit's earlier version won,
    # failed the year bound, and took the deposit with it. So the copies that pass are
    # deduped first; one that fails is kept only for a deposit no passing copy holds.
    # Each candidate's filters are evaluated once, here, and read by id below.
    passed = {id(c[2]): _passes_filters(c[2], filters) for c in unique}
    won = _dedup([c[2] for c in unique if passed[id(c[2])]])
    if failing := [c[2] for c in unique if not passed[id(c[2])]]:
        held = {k for r in won if (k := _deposit_key(r))}
        won += _dedup([r for r in failing if _deposit_key(r) not in held])
    winners = {id(r) for r in won}
    kept: list[tuple[str, int, DataResource]] = []
    for c in unique:
        (kept if id(c[2]) in winners else dropped).append(c)

    # A deposit ranks by the best that any of its copies names. The copy kept is the most
    # fetchable, not the most described: a DataONE copy of a Dryad deposit has no
    # description, so ranked alone it sank below hits naming nothing, and the dropped
    # DataCite twin, never handled, held DataCite's offset in place (2026-10-05).
    # Among hits naming the search equally, a data deposit comes before a paper, figure or
    # tool: "snow leopard" tied the R4 datasets with every paper titled with it, and a
    # round-robin over ~20 sources put figshare's first at 213th (2026-10-07).
    def score(r: DataResource) -> tuple[int, ...]:
        return (*tiers.score(r), int(r.kind in _DEPOSIT_KINDS))

    best: dict[str, tuple[int, ...]] = {}
    best_copy: dict[str, str] = {}  # the copy that set each deposit's rank, first if tied
    for c in unique:
        if dk := _deposit_key(c[2]):
            hit = score(c[2])
            if dk not in best or hit > best[dk]:
                best[dk], best_copy[dk] = hit, c[2].id

    def rank(c: tuple[str, int, DataResource]) -> tuple[int, ...]:
        dk = _deposit_key(c[2])
        return best[dk] if dk else score(c[2])

    # Stable: hits that name as much of the search keep the round-robin order.
    kept.sort(key=rank, reverse=True)
    # A source's fill holds records lacking a word, and its every-word streams records
    # holding every word, named in their text or not: within the places the text gives
    # that source, its every-word hits come first, then its fill, each in text order.
    # Ranked on text alone, an OmicsDI hit holding "nitrogen" only in its protocol tied
    # with the fill's records naming one word of "Chlamydomonas nitrogen", and 14 of its
    # 39 such hits fell off a page of 50 behind 25 fill records (2026-10-18). The places
    # stay the text's: whether another source's hit holds every word is unknown, and
    # capping the fill below its own hits sank DataCite's "Siberian lake ebullition" from
    # 26th to 44th behind other sources' hits naming less (2026-10-18).
    source_of = {s.key: s.source for s in streams}
    fill = {s.key for s in streams if s.fill}
    for src in {source_of[k] for k in fill}:
        slots = [i for i, c in enumerate(kept) if source_of[c[0]] == src]
        rows = [kept[i] for i in slots if kept[i][0] not in fill]
        rows += [kept[i] for i in slots if kept[i][0] in fill]
        for i, c in zip(slots, rows, strict=True):  # pragma: no mutate
            kept[i] = c

    if rank_query is not None:
        reordered, reason = await embeddings.rerank(client, rank_query, [c[2] for c in kept])
        if reason:
            errors["semantic"] = reason
        # rerank returns a permutation of its input, so every kept record has a position.
        pos = {id(r): i for i, r in enumerate(reordered)}
        kept.sort(key=lambda c: pos[id(c[2])])

    handled: dict[str, set[int]] = {s.key: set() for s in streams}
    handled_ids: set[str] = set()
    handled_deposits: set[str] = set()
    emitted: list[DataResource] = []
    removed: dict[str, int] = {}  # handled records the post-filter dropped, per stream key
    used = 0
    every_word = {s.key for s in streams if s.every_word}
    for key, i, r in kept:
        if len(emitted) == size:
            break
        passes = passed[id(r)]  # before `r` is replaced by an annotated copy
        # Such a source matched every word, so a word the hit does not show was matched
        # in text it leaves out; without the note the hit reads as off-topic.
        if key in every_word and (unshown := tiers.unshown(r)):
            r = r.model_copy(update={"unshown_terms": unshown})
        # Ranked on another copy's text, the hit shows less than set its rank: name that copy.
        if (dk := _deposit_key(r)) and best[dk] > score(r):
            r = r.model_copy(update={"ranked_by_copy": best_copy[dk]})
        cost = _hit_chars(r) if passes else 0
        # A hit that does not fit stays unhandled, so the cursor returns it next page.
        if emitted and used + cost > SEARCH_PAGE_CHARS:
            errors["page_size"] = (
                f"{len(emitted)} of the {size} hits asked for fit in one tool result "
                f"(~{SEARCH_PAGE_CHARS:,} characters); next_cursor continues with the rest"
            )
            break
        handled[key].add(i)
        handled_ids.add(r.id)
        if dk := _deposit_key(r):
            handled_deposits.add(dk)
        if passes:
            emitted.append(r)
            used += cost
        else:
            removed[key] = removed.get(key, 0) + 1
    for key, i, r in dropped:
        if r.id in handled_ids or _deposit_key(r) in handled_deposits:
            handled[key].add(i)
    # Hits ranked but not sent stay unhandled, so the cursor fetches them again. Saying
    # how many name the query is the one signal a page has that the next is on topic:
    # agents shown none stopped at page 1 (R4 re-runs, 2026-10-06).
    waiting = sum(
        i not in handled[key] and passed[id(r)] and tiers.names_every_term(r) for key, i, r in kept
    )
    if waiting:
        errors["next_page"] = (
            f"{waiting} more hits already fetched name every word of the query; "
            "next_cursor continues with them"
        )

    new_offsets: dict[str, int] = {}
    new_ahead: dict[str, list[int]] = {}
    remaining: list[bool] = []
    for s in streams:
        n = len(fetched[s.key])
        done = handled[s.key] | prior[s.key]
        p = 0
        while p in done:
            p += 1
        new_offsets[s.key] = base[s.key] + p
        # p is not in done, so `> p` and `>= p` select the same positions.
        rest = sorted(i - p for i in done if i > p)  # pragma: no mutate
        if rest:
            new_ahead[s.key] = rest
        # p is the first position not handled, so a fetched record is left iff p < n.
        remaining.append(p < n or new_offsets[s.key] < totals[s.key])
    # No record fetched from any stream => nothing can advance; a cursor would replay the
    # identical window forever (e.g. an adapter reporting total>0 but returning []).
    more = any(remaining) and any(fetched.values())
    if note := _filters_note(streams, removed, filters, more=more):
        errors["filters"] = note
    every_word = {s.source for s in streams if s.every_word}
    return _Page(
        emitted, total, new_offsets, new_ahead, more, empty_every_word, filled, counted, every_word
    )


def _filters_note(
    streams: list[_Stream], removed: dict[str, int], filters: dict[str, Any], *, more: bool
) -> str | None:
    """Advisory for streams the filters were applied to only AFTER fetch, when they
    thinned this page. Without it an empty page next to a large ``total`` reads as
    "nothing matches" when the matches are just further down the unfiltered order.
    A stream that pushed every filter upstream is not named: its total is filtered."""
    per_source: dict[str, int] = {}
    for s in streams:
        if s.post_filtered and removed.get(s.key):
            per_source[s.source] = per_source.get(s.source, 0) + removed[s.key]
    if not per_source:
        return None
    names = ", ".join(per_source)
    applied = ", ".join(f"{k}={v}" for k, v in _pushdown.active(filters).items())
    counts = ", ".join(f"{n}: {c}" for n, c in per_source.items())
    tail = (
        "a short or empty page does not mean no matches: next_cursor continues past the "
        "removed records"
        if more
        else "this is the last page"
    )
    return (
        f"filters ({applied}) could not be sent upstream to {names}, so they were applied "
        f"after fetch and removed {sum(per_source.values())} fetched record(s) from this "
        f"page ({counts}). `total` counts {names} UNFILTERED; {tail}"
    )


def _query_syntax_note(names: list[str], plain: list[str], expanded: list[str]) -> str | None:
    """Advisory for keyword-only sources that were sent the un-expanded query."""
    keyword = [n for n in names if n in sources.KEYWORD_ONLY]
    if not keyword or plain == expanded:
        return None
    return (
        f"{', '.join(keyword)} cannot parse boolean queries, so the ontology expansion "
        "(organism/disease/tissue/chemical/assay) was NOT applied there: they were "
        "searched with the plain query"
    )


async def _build_search_result(
    client: httpx.AsyncClient,
    *,
    query: str,
    total: int,
    emitted: list[DataResource],
    errors: dict[str, str],
    next_cursor: str | None,
    collapse_mirrors: bool,
    taxon_expansion: TaxonExpansion | None = None,
    mesh_expansion: MeshExpansion | None = None,
    tissue_expansion: TissueExpansion | None = None,
    chemical_expansion: ChemicalExpansion | None = None,
    assay_expansion: AssayExpansion | None = None,
    unresolved: Sequence[UnresolvedEntity] = (),
    query_understanding: QueryUnderstanding | None = None,
    query_expansion: QueryExpansion | None = None,
) -> SearchResult:
    """Shared TAIL for both the single-query and multi-query paths: enrich → version
    status → optional mirror-collapse → assemble the ``SearchResult``. Offset/cursor
    accounting is done by the caller (so collapse can never corrupt pagination)."""
    enriched = await _enrich(client, emitted, errors)
    enriched = [_with_version_status(r) for r in enriched]
    # Presentation-layer fold ONLY: collapse runs after offset/cursor accounting so it
    # can never corrupt pagination — a folded mirror just makes this page return fewer
    # than `size`.
    if collapse_mirrors:
        enriched = _collapse_mirrors(enriched)
    # Enrichment and collapse add to lists after the adapters compacted each hit.
    enriched = [compact(r) for r in enriched]
    return SearchResult(
        query=query,
        total=total,
        count=len(enriched),
        results=enriched,
        errors=errors,
        next_cursor=next_cursor,
        taxon_expansion=taxon_expansion,
        mesh_expansion=mesh_expansion,
        tissue_expansion=tissue_expansion,
        chemical_expansion=chemical_expansion,
        assay_expansion=assay_expansion,
        unresolved=list(unresolved),
        query_understanding=query_understanding,
        query_expansion=query_expansion,
    )


async def _multi_query_page(
    client: httpx.AsyncClient,
    *,
    original_query: str,
    variants: list[str],
    raw_variants: list[str] | None,
    size: int,
    sources: list[str] | None,
    filters: dict[str, Any],
    comp_offsets: dict[str, int],
    comp_ahead: dict[str, list[int]],
    collapse_mirrors: bool,
    errors: dict[str, str],
    query_expansion: QueryExpansion | None,
    pushdown: bool,
    plurals: bool,
    plural_streams: bool,
    taxon_expansion: TaxonExpansion | None = None,
    mesh_expansion: MeshExpansion | None = None,
    tissue_expansion: TissueExpansion | None = None,
    chemical_expansion: ChemicalExpansion | None = None,
    assay_expansion: AssayExpansion | None = None,
    unresolved: Sequence[UnresolvedEntity] = (),
    query_understanding: QueryUnderstanding | None = None,
    groups: Sequence[FacetGroup] = (),
) -> SearchResult:
    """A2.P2 parallel multi-query fan-out keyed by a composite ``(variant_index, source)``
    label. ``variants`` are the ALREADY-EXPANDED effective query strings (variant 0 is the
    post-understand/post-expansion original). Fans every variant × source at its composite
    offset, merges + dedups the union (cross-variant duplicates collapse to one), and
    re-ranks the WHOLE window against ``original_query`` before emitting the top ``size``.
    Pagination advances per composite key and the cursor stores the expanded variants, so a
    continuation re-fans the frozen variants with NO LLM / NO re-expand."""
    adapters = _select(sources, errors)
    names = list(adapters)
    # Keyword-only sources get the variant BEFORE ontology expansion (see _query_syntax_note).
    plain = raw_variants if raw_variants is not None else variants
    streams: list[_Stream] = []
    notes: list[str] = []
    # No title tier and no some-words fill: each variant already fans out to every source,
    # and either would double that again. They are for the single query (R4 measured the
    # title tier there). Equivalent mutants: None reads as False, and the deposit tier only
    # divides the title tier; test_multi_query_sends_each_variant_once_without_title_tier_or_fill
    # pins the title tier and the fill off.
    # pragma: no mutate start
    variant_streams = functools.partial(
        _source_streams, title_tier=False, deposit_tier=False, any_words=False
    )
    # pragma: no mutate end
    for vi in range(len(variants)):
        streams += variant_streams(
            client,
            adapters,
            expanded=variants[vi],
            plain=plain[vi],
            filters=filters,
            pushdown=pushdown,
            plurals=plurals,
            plural_streams=plural_streams,
            vi=vi,
            groups=groups,
            notes=notes,
        )
    if note := _query_syntax_note(names, list(plain), variants):
        errors["query_syntax"] = note
    if note := _operator_limit_note(notes):
        errors["operator_limit"] = note
    # Window-rank ALWAYS for multi-query: the union has no single coherent upstream order,
    # so re-rank against the ORIGINAL pre-expansion query. No embedding endpoint →
    # match-tier order + errors["semantic"] (still a recall win, just not re-ranked).
    page = await _fetch_page(
        client,
        streams,
        size=size,
        offsets=comp_offsets,
        ahead=comp_ahead,
        filters=filters,
        rank_query=original_query,
        errors=errors,
        tiers=MatchTiers(original_query, groups),
    )
    if note := _all_words_note(page.empty_every_word, original_query, page.filled):
        errors["all_words"] = note
    if note := _total_note(page.counted, page.every_word, original_query):
        errors["total"] = note
    emitted, total = page.emitted, page.total
    next_cursor = (
        _cursor.encode(
            {
                "q": original_query,
                "sources": sources,
                "variants": variants,
                "raw_variants": list(plain),
                "filters": filters,
                "size": size,
                "offsets": page.offsets,
                "ahead": page.ahead,
                "collapse_mirrors": collapse_mirrors,
                "pd": pushdown,
                "pl": plurals,
                "ps": plural_streams,
            }
            | ({"fg": _encode_groups(groups)} if groups else {})
        )
        if page.more
        else None
    )

    return await _build_search_result(
        client,
        query=original_query,
        total=total,
        emitted=emitted,
        errors=errors,
        next_cursor=next_cursor,
        collapse_mirrors=collapse_mirrors,
        taxon_expansion=taxon_expansion,
        mesh_expansion=mesh_expansion,
        tissue_expansion=tissue_expansion,
        chemical_expansion=chemical_expansion,
        assay_expansion=assay_expansion,
        unresolved=unresolved,
        query_understanding=query_understanding,
        query_expansion=query_expansion,
    )


async def search_page(
    client: httpx.AsyncClient,
    *,
    query: str | None = None,
    size: int = 10,
    sources: list[str] | None = None,
    organism: str | None = None,
    disease: str | None = None,
    tissue: str | None = None,
    chemical: str | None = None,
    assay: str | None = None,
    published_after: int | None = None,
    published_before: int | None = None,
    kind: str | None = None,
    cursor: str | None = None,
    rank: str = "relevance",
    collapse_mirrors: bool = False,
    understand: bool = False,
    multi_query: bool = False,
) -> SearchResult:
    """Fan out a search, merge + dedup, filter, and walk to a cut point that
    advances per-adapter offsets — returning a ``SearchResult`` whose
    ``next_cursor`` replays the next page.

    Two call modes: a fresh search (pass ``query`` + optional
    ``sources``/``organism``/filters/``size``) or a continuation (pass only
    ``cursor``; every other parameter is read from the cursor and the organism
    is NOT re-expanded, keeping pages consistent). See the pagination spec for
    the cut-point offset-advance that prevents a fully-filtered page stalling.
    """
    if kind is not None and kind not in _VALID_KINDS:
        raise ValidationError(f"unknown kind {kind!r}; valid: {sorted(_VALID_KINDS)}")

    if cursor is not None:
        st = _cursor.decode(cursor)
        # Multi-query cursor (A2.P2): identified by a `variants` key. The stored variants
        # are already-EXPANDED effective query strings, so the continuation re-fans them
        # with NO LLM and NO re-expand. Single-query cursors (no `variants`) fall through
        # to the byte-identical path below.
        if "variants" in st:
            return await _multi_query_page(
                client,
                original_query=st["q"],
                variants=st["variants"],
                raw_variants=st.get("raw_variants"),
                size=st["size"],
                sources=st.get("sources"),
                filters=st.get("filters") or {},
                comp_offsets=st["offsets"],
                comp_ahead=st.get("ahead") or {},
                collapse_mirrors=st.get("collapse_mirrors", False),
                errors={},
                query_expansion=None,  # echo is page-1 only; frozen None on continuation
                pushdown=bool(st.get("pd")),
                plurals=bool(st.get("pl")),
                plural_streams=bool(st.get("ps")),
                groups=_decode_groups(st),
            )
        query = st["q"]
        sources = st.get("sources")
        organism = st.get("organism")
        filters = st.get("filters") or {}
        size = st["size"]
        offsets = st["offsets"]
        ahead: dict[str, list[int]] = st.get("ahead") or {}
        rank = st.get("rank", "relevance")
        disease = st.get("disease")
        tissue = st.get("tissue")
        chemical = st.get("chemical")
        assay = st.get("assay")
        collapse_mirrors = st.get("collapse_mirrors", False)
        expansion = None  # frozen on continuation; do not re-expand
        disease_expansion = None  # frozen on continuation; do not re-expand
        tissue_expansion = None  # frozen on continuation; do not re-expand
        chemical_expansion = None  # frozen on continuation; do not re-expand
        assay_expansion = None  # frozen on continuation; do not re-expand
        # Frozen to [] like every other echo — and it MUST NOT be derived here: the
        # ontology params above are restored from the cursor while the expansions are
        # deliberately frozen None, so `_unresolved_entities` would read that as "every
        # supplied param matched nothing" and cry wolf on every page after the first.
        unresolved: list[UnresolvedEntity] = []
        query_understanding = None  # frozen on continuation; never re-understand
        # The EXPANDED query page 1 searched. Continuing with the raw `q` silently dropped
        # the ontology restriction from page 2 on — the offsets then indexed a different,
        # wider result set. (A pre-fix cursor has no `eq`; it keeps the old behaviour.)
        effective_query = st.get("eq", query)
        groups = _decode_groups(st)
        # Offsets count positions in the order the stream was searched in. A cursor
        # minted before filter pushdown (no `pd`) indexes the UNFILTERED upstream order,
        # so it keeps being continued without pushdown.
        pushdown = bool(st.get("pd"))
        # Likewise a cursor minted before plurals were sent indexes the query as written.
        plurals = bool(st.get("pl"))
        # And one minted before the title tier indexes each source as one stream.
        title_tier = bool(st.get("tt"))
        # And one minted before the deposit tier holds its title matches as one stream.
        deposit_tier = bool(st.get("dt"))
        # And one minted before NCBI's plural streams holds no offsets for them.
        plural_streams = bool(st.get("ps"))
        # And one minted before the any-word fill holds no offsets for it.
        any_words = bool(st.get("aw"))
        errors: dict[str, str] = {}
    else:
        if query is None:
            raise ValidationError("search requires either 'query' or 'cursor'")
        # The page stops at `size` hits; below 1 it never stops (every fetched hit is
        # emitted) or emits none. A cursor's size is checked by `_cursor.decode`.
        if not isinstance(size, int) or isinstance(size, bool) or size < 1:
            raise ValidationError(f"size must be a positive integer; got {size!r}")
        # An inverted range admits no year: every hit would be fetched and then dropped,
        # and the caller would read an empty page as "no data".
        if (
            published_after is not None
            and published_before is not None
            and published_after > published_before
        ):
            raise ValidationError(
                f"published_after ({published_after}) is later than published_before "
                f"({published_before}): no year is in that range"
            )
        errors = {}
        query_understanding = None
        # Capture the ORIGINAL user query BEFORE understand/expansion mutate `query`. This
        # is the multi-query re-rank anchor and the `query_expansion.input` echo.
        original_query = query
        if understand:
            raw_query = query  # echo the original query, captured before any rewrite
            ru, why = await query_understanding_mod.rewrite(client, query)
            if ru is None:
                errors["understand"] = f"query understanding unavailable: {why}"
            else:
                # understand=true NORMALIZES the query; it does NOT auto-impose structured
                # filters. keyword_core (entity-rich, fluff-stripped) replaces the query, and
                # explicit year scopes are applied. The entity facets (organism/disease/tissue/
                # chemical/assay) and kind are ECHOED in `extracted` for transparency but NEVER
                # auto-applied: ANDing LLM-INFERRED facets across free-text keyword upstreams
                # over-constrains and tanks recall (measured mean recall@20 lift -0.40 when they
                # were auto-applied; root cause = the _expand_* AND-clauses + the kind post-filter
                # dropping records the metadata never satisfies — see scripts/eval_understand.py).
                # Only CALLER-passed facets drive the _expand_* resolvers / kind filter below.
                extracted: dict[str, Any] = {}
                applied: dict[str, Any] = {}
                overridden: list[str] = []
                keyword_core = ru.keyword_core
                if keyword_core:
                    extracted["keyword_core"] = keyword_core
                    applied["keyword_core"] = keyword_core
                    query = keyword_core
                # Entity facets + kind: ADVISORY echo only (never auto-applied — see above).
                for _name, _val in (
                    ("organism", ru.organism),
                    ("disease", ru.disease),
                    ("tissue", ru.tissue),
                    ("chemical", ru.chemical),
                    ("assay", ru.assay),
                    ("kind", ru.kind),
                ):
                    if _val is not None:
                        extracted[_name] = _val
                # Year scopes: safe scalar bounds reflecting EXPLICIT temporal intent — applied
                # (caller value wins).
                if ru.year_min is not None:
                    extracted["year_min"] = ru.year_min
                    if published_after is not None:
                        overridden.append("year_min")
                    else:
                        published_after = ru.year_min
                        applied["year_min"] = ru.year_min
                if ru.year_max is not None:
                    extracted["year_max"] = ru.year_max
                    if published_before is not None:
                        overridden.append("year_max")
                    else:
                        published_before = ru.year_max
                        applied["year_max"] = ru.year_max
                query_understanding = QueryUnderstanding(
                    input=raw_query,
                    keyword_core=keyword_core,
                    extracted=extracted,
                    applied=applied,
                    overridden=overridden,
                    confidence=ru.confidence,
                )
        # An unmatched quote or parenthesis breaks most sources' query parsers, each reported
        # as an outage: dropped here, once, after any rewrite and before any expansion.
        query, dropped = balance_query(query)
        if dropped:
            errors["unbalanced"] = (
                f"dropped an unmatched {' '.join(dropped)} that most sources cannot parse; "
                f"searched for: {query}"
            )
        filters = {
            "published_after": published_after,
            "published_before": published_before,
            "kind": kind,
        }
        # The facets as the expanders ANDed them, for upstreams that cap their operators.
        groups = []
        effective_query, expansion = await _expand_organism(client, query, organism, errors, groups)
        effective_query, disease_expansion = await _expand_disease(
            client, effective_query, disease, errors, groups
        )
        effective_query, tissue_expansion = await _expand_tissue(
            client, effective_query, tissue, errors, groups
        )
        effective_query, chemical_expansion = await _expand_chemical(
            client, effective_query, chemical, errors, groups
        )
        effective_query, assay_expansion = await _expand_assay(
            client, effective_query, assay, errors, groups
        )
        # Computed once, here, where all five echoes are in scope — NOT inside the
        # variant loop below, which re-runs the same (cached) expansions and drops
        # their echoes on purpose.
        unresolved = _unresolved_entities(
            {
                "organism": organism,
                "disease": disease,
                "tissue": tissue,
                "chemical": chemical,
                "assay": assay,
            },
            {
                "organism": expansion,
                "disease": disease_expansion,
                "tissue": tissue_expansion,
                "chemical": chemical_expansion,
                "assay": assay_expansion,
            },
            errors,
        )

        if multi_query:
            # A2.P2 parallel path. Variant 0 = the post-understand/post-expansion
            # `effective_query` (so the single-query hits are always among the candidates).
            # Ask the LLM for diverse reformulations; on failure, fall through to the
            # byte-identical single-query path below with a transparency note.
            variants_raw, why = await query_understanding_mod.expand(
                client, query, n=MAX_QUERY_VARIANTS
            )
            if variants_raw is None:
                errors["multi_query"] = f"multi-query expansion unavailable: {why}"
            else:
                # Raw variant list for the echo: original (post-understand) query first,
                # ci-deduped, capped. Variant 0 is always the original.
                repaired = (balance_query(v)[0] for v in variants_raw)
                raw_variants = _dedup_ci([query, *repaired])[:MAX_QUERY_VARIANTS]
                # Effective (ontology-expanded) string per variant. Variant 0 reuses the
                # already-computed `effective_query`; the rest get the SAME facet groups
                # ANDed on, in the order the expanders above ANDed them. A facet resolves
                # the same whatever the variant, so it is looked up once: re-running the
                # lookups per variant repeated every failed one (failures are not cached).
                eff_variants = [effective_query]
                for raw in raw_variants[1:]:
                    eff = raw
                    for group in groups:
                        eff = _ontology.and_group(eff, group.terms)
                    eff_variants.append(eff)
                return await _multi_query_page(
                    client,
                    original_query=original_query,
                    variants=eff_variants,
                    raw_variants=raw_variants,
                    size=size,
                    sources=sources,
                    filters={
                        "published_after": published_after,
                        "published_before": published_before,
                        "kind": kind,
                    },
                    comp_offsets={},
                    comp_ahead={},
                    collapse_mirrors=collapse_mirrors,
                    errors=errors,
                    query_expansion=QueryExpansion(input=original_query, variants=raw_variants),
                    pushdown=True,
                    plurals=True,
                    plural_streams=True,
                    taxon_expansion=expansion,
                    mesh_expansion=disease_expansion,
                    tissue_expansion=tissue_expansion,
                    chemical_expansion=chemical_expansion,
                    assay_expansion=assay_expansion,
                    unresolved=unresolved,
                    query_understanding=query_understanding,
                    groups=groups,
                )
        offsets = {}
        ahead = {}
        pushdown = True
        plurals = True
        title_tier = True
        deposit_tier = True
        plural_streams = True
        any_words = True

    adapters = _select(sources, errors)
    names = list(adapters)
    notes: list[str] = []
    streams = _source_streams(
        client,
        adapters,
        expanded=effective_query,
        plain=query,
        filters=filters,
        pushdown=pushdown,
        plurals=plurals,
        title_tier=title_tier,
        deposit_tier=deposit_tier,
        plural_streams=plural_streams,
        any_words=any_words,
        groups=groups,
        notes=notes,
    )
    if cursor is not None:
        # Every stream a search ran has an offset in its cursor. A fill stream without one
        # came after the cursor was minted (OmicsDI's, for a 0.73 cursor), and the parent
        # source's offset would stand in for it, skipping its first records.
        streams = [s for s in streams if not s.fill or s.key in offsets]
    if note := _query_syntax_note(names, [query], [effective_query]):
        errors["query_syntax"] = note
    if note := _operator_limit_note(notes):
        errors["operator_limit"] = note
    # rank=semantic re-ranks the fetched window against the raw `query`, not the
    # organism-expanded `effective_query`: the boolean-expanded string is a poor embedding
    # anchor. The window is NOT always on-facet: keyword-only sources never see the facets
    # and some upstreams match loosely, so the match tiers check each hit for them.
    page = await _fetch_page(
        client,
        streams,
        size=size,
        offsets=offsets,
        ahead=ahead,
        filters=filters,
        rank_query=query if rank == "semantic" else None,
        errors=errors,
        tiers=MatchTiers(query, groups),
    )
    if note := _all_words_note(page.empty_every_word, query, page.filled):
        errors["all_words"] = note
    if note := _total_note(page.counted, page.every_word, query):
        errors["total"] = note
    emitted, total = page.emitted, page.total
    next_cursor = (
        _cursor.encode(
            {
                "q": query,
                "eq": effective_query,
                "sources": sources,
                "organism": organism,
                "disease": disease,
                "tissue": tissue,
                "chemical": chemical,
                "assay": assay,
                "filters": filters,
                "size": size,
                "offsets": page.offsets,
                "ahead": page.ahead,
                "rank": rank,
                "collapse_mirrors": collapse_mirrors,
                "pd": pushdown,
                "pl": plurals,
                "tt": title_tier,
                "dt": deposit_tier,
                "ps": plural_streams,
                "aw": any_words,
            }
            | ({"fg": _encode_groups(groups)} if groups else {})
        )
        if page.more
        else None
    )

    return await _build_search_result(
        client,
        query=query,
        total=total,
        emitted=emitted,
        errors=errors,
        next_cursor=next_cursor,
        collapse_mirrors=collapse_mirrors,
        taxon_expansion=expansion,
        mesh_expansion=disease_expansion,
        tissue_expansion=tissue_expansion,
        chemical_expansion=chemical_expansion,
        assay_expansion=assay_expansion,
        unresolved=unresolved,
        query_understanding=query_understanding,
    )


async def search(
    client: httpx.AsyncClient,
    query: str,
    *,
    size: int = 10,
    sources: list[str] | None = None,
    organism: str | None = None,
) -> tuple[int, list[DataResource], dict[str, str], TaxonExpansion | None]:
    """Legacy 4-tuple entrypoint, preserved for existing callers/tests. Delegates
    to :func:`search_page` (page 1, no filters) and unpacks its model.
    Returns ``(total, deduped_results, errors, taxon_expansion)``.
    """
    r = await search_page(client, query=query, size=size, sources=sources, organism=organism)
    return r.total, r.results, r.errors, r.taxon_expansion


# `doi:10.x/y`, `https://doi.org/10.x/y`, `http://dx.doi.org/10.x/y`, `info:doi/10.x/y`:
# the spellings a DOI is usually pasted in. They used to reach datacite verbatim and come
# back NotFound for a DOI that exists.
_DOI_SCHEME_RE = re.compile(r"^(?:doi:|info:doi/|https?://(?:dx\.)?doi\.org/)(?=10\.)", re.I)


def _strip_doi_scheme(rid: str) -> str:
    return _DOI_SCHEME_RE.sub("", rid)  # anchored at ^: at most one match


async def resolve(client: httpx.AsyncClient, resource_id: str) -> DataResource:
    """Route ``resolve`` by id shape, then enrich with normalized taxa + links.
    - ``geo:``/``sra:``/``bioproject:``  → omics (NCBI)
    - ``pubmed:``/``openaire:``          → literature
    - ``dataone:<pid>``                  → DataONE (verified fetch)
    - ``gbif:<dataset-key>``             → GBIF (unverified DwC-A fetch)
    - ``datagov:<name-slug>``            → data.gov (DCAT-US catalog; unverified distribution fetch)
    - ``nasacmr:<concept-id>``           → NASA CMR (Earthdata; discovery-only)
    - ``omicsdi:<source>:<acc>``         → OmicsDI (routes fetch to PRIDE/MetaboLights)
    - ``datacite:<doi>``                 → DataCite
    - ``zenodo:<id>`` / bare digits      → Zenodo (native; carries files[])
    - ``hf:<owner>/<name>``              → HuggingFace (native; carries files[])
    - a bare DOI (contains ``/``)        → DataCite; ``doi:``, ``https://doi.org/``,
      ``http://dx.doi.org/`` and ``info:doi/`` spellings are reduced to the bare DOI
    """
    rid = _strip_doi_scheme(resource_id.strip())
    cached = _RESOLVE_CACHE.get(rid)
    if cached is not MISS:
        # A copy: the record is a mutable model, and a caller that edits what it got
        # (narrowing `files` before a fetch) must not change what later calls get.
        return cached.model_copy(deep=True)
    prefix = rid.partition(":")[0]
    module = sources.resolver_for(prefix)
    if module is not None:
        resource = await module.resolve(client, rid)
    elif rid.isdigit():  # a bare Zenodo record id
        resource = await zenodo.resolve(client, rid)
    elif "/" in rid:  # a bare DOI
        resource = await datacite.resolve(client, rid)
    else:
        raise ValueError(
            f"cannot route id {resource_id!r}: expected 'zenodo:<id>', 'datacite:<doi>', "
            "'geo:/sra:/bioproject:<acc>', 'pubmed:/openaire:<id>', 'dataone:<pid>', "
            "'gbif:<dataset-key>', 'datagov:<name-slug>', 'nasacmr:<concept-id>', "
            "'omicsdi:<source>:<acc>', 'dandi:<id>', "
            "'cellxgene:<id>', 'openml:<id>', "
            "'pdb:<id>', 'uniprot:<acc>', 'gwas:<acc>', 'biostudies:<acc>', 'ngdc:<PRJCA acc>', "
            "'mwb:<ST acc>', 'massive:<MSV acc>', 'kaggle:<owner>/<slug>', 'osf:<guid>', "
            "'neurovault:<collection id or private key>', a bare Zenodo id, or a DOI"
        )
    if resource.organism:
        try:
            resource = await _enrich_resource(client, resource)
        except Exception as exc:  # additive enrichment must not sink a valid resolve
            logger.warning("resolve enrichment failed for %s: %r", rid, exc)
            resource = resource.model_copy(
                update={"errors": {**resource.errors, "taxonomy": f"{type(exc).__name__}: {exc}"}}
            )
    resource = _with_version_status(resource)
    resource = resource.model_copy(
        update={
            "access_modes": derive_access_modes(
                resource.files,
                operate=operate.OPERATE_AVAILABLE,
                fetchable=fetch_gate.refusal(resource) is None,
            )
        }
    )
    # A record an enrichment step failed on is not cached: the failure is usually
    # transient (a rate limit), and a cached copy would serve it degraded for the TTL.
    if not resource.errors:
        _RESOLVE_CACHE.set(rid, resource.model_copy(deep=True))
    return resource


RELATE_MAX_IDS = 10


async def relate(client: httpx.AsyncClient, ids: list[str]) -> RelateResult:
    """Resolve `ids` (TTL-cached, concurrent, fail-soft) and return metadata-level
    join/harmonization hints. 2..RELATE_MAX_IDS ids; <2 or >max -> ValidationError."""
    if not isinstance(ids, list) or len(ids) < 2:
        raise ValidationError("relate needs at least 2 ids")
    if len(ids) > RELATE_MAX_IDS:
        raise ValidationError(f"relate accepts at most {RELATE_MAX_IDS} ids; got {len(ids)}")
    # The same record twice is one resource, not two to compare. Keyed as resolve keys its
    # cache, so `doi:10.x/y` and `10.x/y` are the same id.
    seen: set[str] = set()
    for given in ids:
        key = _strip_doi_scheme(given.strip())
        if key in seen:
            raise ValidationError(f"relate needs distinct ids; {given!r} is given twice")
        seen.add(key)

    settled = await asyncio.gather(*(resolve(client, i) for i in ids), return_exceptions=True)
    resolved: list[DataResource] = []
    resolved_ids: list[str] = []
    errors: dict[str, str] = {}
    # gather() returns one outcome per awaitable, so strict= cannot change behaviour.
    for given, res in zip(ids, settled, strict=True):  # pragma: no mutate
        if isinstance(res, BaseException):
            errors[given] = f"{type(res).__name__}: {res}"
        else:
            resolved.append(res)
            resolved_ids.append(res.id)

    hints = relate_mod.detect(resolved) if len(resolved) >= 2 else []
    note: str | None = None
    if len(resolved) < 2:
        note = f"fewer than 2 ids resolved ({len(resolved)}); need 2+ to compare"
    elif not hints:
        note = f"no structural relationships detected among {len(resolved)} resources"
    return RelateResult(input_ids=ids, resolved=resolved_ids, hints=hints, errors=errors, note=note)
