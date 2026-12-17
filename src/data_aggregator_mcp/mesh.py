"""NCBI MeSH lookups: disease/phenotype name -> canonical descriptor + synonyms.

Internal helper (NOT a router adapter). Backs P4.1 disease synonym expansion
(search input). One source: esearch db=mesh field-restricted to ``[MeSH Terms]``
resolves a lay name to its one canonical MeSH descriptor UID (the field
restriction is load-bearing — a plain relevance search returns a narrower
subtype as the top hit). esummary (JSON, version 2.0) then yields the canonical
descriptor name (``ds_meshterms[0]``), entry-term synonyms (``ds_meshterms[1:]``)
and the MeSH UI (``ds_meshui``). Results are cached in-process keyed by
lowercased name. Mirrors ``taxonomy.py`` but uses the JSON esummary helpers
(simpler than the XML efetch path).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import httpx

from data_aggregator_mcp import _eutils
from data_aggregator_mcp._cache import MISS, TTLCache
from data_aggregator_mcp.errors import UpstreamUnavailableError


@dataclass(frozen=True)
class MeshInfo:
    ui: str  # MeSH descriptor UI, e.g. "D001943"
    canonical: str  # ds_meshterms[0]
    synonyms: tuple[str, ...]  # ds_meshterms[1:] (entry-term synonyms)


def _parse_mesh(docs: list[dict[str, Any]]) -> MeshInfo | None:
    """Parse a MeSH esummary result; accept only real ``descriptor`` records.

    Qualifiers and supplementary concept records (SCRs) are not valid
    query-expansion anchors → None. A descriptor without a MeSH UI or any entry term
    is not a MeSH answer (each of 178 live descriptors sampled 2026-10-02 has both):
    it raises as an upstream failure, uncached, instead of being cached as "no match".
    """
    if not docs:
        return None
    doc = docs[0]
    if doc.get("ds_recordtype") != "descriptor":
        return None
    raw_terms = doc.get("ds_meshterms")
    terms = (
        [t for t in raw_terms if isinstance(t, str) and t.strip()]
        if isinstance(raw_terms, list)
        else []
    )
    ui = doc.get("ds_meshui")
    if not terms or not isinstance(ui, str) or not ui:
        raise UpstreamUnavailableError(
            "NCBI MeSH answered a descriptor without a MeSH UI or entry terms "
            f"(ds_meshui={ui!r}, ds_meshterms={raw_terms!r:.120})"
        )
    return MeshInfo(ui=ui, canonical=terms[0], synonyms=tuple(terms[1:]))


_NEG = object()  # cached "no match" (distinct from a missing key)
_CACHE = TTLCache(maxsize=4096, ttl=3600.0)


async def resolve_mesh(client: httpx.AsyncClient, name: str) -> MeshInfo | None:
    """Resolve a disease/phenotype ``name`` to a ``MeshInfo`` (or None if no match).

    Cached in-process by lowercased name (negative results cached too) so
    repeated diseases in one request cost a single NCBI round-trip pair. HTTP
    failures propagate (the caller surfaces them); they are NOT cached.
    """
    key = name.strip().lower()
    if not key:
        return None
    cached = _CACHE.get(key)
    if cached is not MISS:
        return None if cached is _NEG else cached
    _count, ids = await _eutils.esearch(client, "mesh", f"{name}[MeSH Terms]", retmax=1)
    if not ids:
        _CACHE.set(key, _NEG)
        return None
    docs = await _eutils.esummary(client, "mesh", [ids[0]])
    if not docs:
        # esummary dropped the uid esearch just matched ("cannot get document
        # summary"). The name did match; NCBI could not read the record back. Not a
        # "no match" to cache for an hour: an upstream failure, raised and uncached.
        raise UpstreamUnavailableError(
            f"NCBI MeSH esearch matched uid {ids[0]!r} but esummary has no record of it"
        )
    info = _parse_mesh(docs)
    _CACHE.set(key, info if info is not None else _NEG)
    return info
