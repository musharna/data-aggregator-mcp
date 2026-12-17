"""UniProtKB — protein sequences and functional annotation.

Full-text search returns entry records (accession, protein name, organism,
curation status); the sequence itself streams from the .fasta endpoint with no
upstream checksum -> fetch is unverified, not operable. UniProt paginates by
Link-header cursor rather than row offset, so (like huggingface) this
contributes to page 1 only — offset>0 returns no rows. kind="dataset".
"""

from __future__ import annotations

import logging
import re

import httpx

from data_aggregator_mcp import _http
from data_aggregator_mcp._relevance import with_plurals
from data_aggregator_mcp.errors import NotFoundError
from data_aggregator_mcp.models import DataResource, FileEntry, Link, compact, local_id

SEARCH = "https://rest.uniprot.org/uniprotkb/search"
ENTRY = "https://rest.uniprot.org/uniprotkb/{acc}"
_FASTA = "https://rest.uniprot.org/uniprotkb/{acc}.fasta"
_LANDING = "https://www.uniprot.org/uniprotkb/{acc}/entry"
PREFIXES = {"uniprot"}
# UniProt accessions are 6 or 10 alnum chars; entry names (INS_HUMAN) add an
# underscore. This charset also guards resolve's user-supplied id from path
# traversal / injection before it reaches the URL.
_ACC_RE = re.compile(r"^[A-Za-z0-9_]{1,15}\Z")
DEFAULT_SIZE = 10
MAX_SIZE = 25
# Matches words exactly, so search sends each word with its plural (``plurals``): "coral reef"
# 14,204 hits, "coral reefs" 4,523, "coral (reef OR reefs)" 18,699 (probed 2026-10-05).
QUERY_PLURALS = True
# search serves page 1 only (``if offset`` below), so list_sources omits ``cursor``.
PAGINATES = False
MAX_RETRIES = 2
# httpx upper-cases the method and reads header names case-insensitively, so neither
# spelling is behaviour.
_GET = "GET"
_ACCEPT_JSON = {"Accept": "application/json"}
_TOTAL_RESULTS = "x-total-results"  # the corpus hit count; the body carries only the page

logger = logging.getLogger(__name__)


def _protein_name(entry: dict) -> str:
    desc = entry.get("proteinDescription") or {}
    rec = ((desc.get("recommendedName") or {}).get("fullName") or {}).get("value")
    if rec:
        return rec
    subs = desc.get("submissionNames") or []
    if subs:
        sub = ((subs[0] or {}).get("fullName") or {}).get("value")
        if sub:
            return sub
    return entry.get("uniProtkbId") or entry.get("primaryAccession") or ""


def _text(v: object) -> bool:
    return v is None or isinstance(v, str)


def _obj(v: object) -> bool:
    return v is None or isinstance(v, dict)


def _named(v: object) -> bool:
    """A ``{"value": <text>}`` wrapper (fullName, geneName), or absent."""
    return v is None or (isinstance(v, dict) and _text(v.get("value")))


def _is_entry(e: object) -> bool:
    """A non-empty accession, and every field ``_normalize`` reads at the type it reads
    it as (absent or null is fine)."""
    if not (isinstance(e, dict) and isinstance(e.get("primaryAccession"), str)):
        return False
    org, audit, desc, genes = (
        e.get(k) for k in ("organism", "entryAudit", "proteinDescription", "genes")
    )
    if not (
        e["primaryAccession"]
        and _obj(org)
        and _obj(audit)
        and _obj(desc)
        and (genes is None or isinstance(genes, list))
    ):
        return False
    org, audit, desc = org or {}, audit or {}, desc or {}
    gene = genes[0] if genes else None
    rec, subs = desc.get("recommendedName"), desc.get("submissionNames")
    sub = subs[0] if isinstance(subs, list) and subs else None
    taxid = org.get("taxonId")
    return (
        _text(e.get("entryType"))
        and _text(e.get("uniProtkbId"))
        and _text(org.get("scientificName"))
        and (taxid is None or type(taxid) is int)
        and _text(audit.get("lastAnnotationUpdateDate"))
        and (gene is None or (isinstance(gene, dict) and _named(gene.get("geneName"))))
        and (rec is None or (isinstance(rec, dict) and _named(rec.get("fullName"))))
        and (subs is None or isinstance(subs, list))
        and (sub is None or (isinstance(sub, dict) and _named(sub.get("fullName"))))
    )


def _is_inactive_stub(body: dict) -> bool:
    """The reason ``_inactive_message`` reads, at its types (absent is fine)."""
    reason = body.get("inactiveReason")
    if reason is None:
        return True
    targets = reason.get("mergeDemergeTo") if isinstance(reason, dict) else None
    return (
        isinstance(reason, dict)
        and _text(reason.get("inactiveReasonType"))
        and _text(reason.get("deletedReason"))
        and (targets is None or (isinstance(targets, list) and all(_text(t) for t in targets)))
    )


def _check_entry(body: dict) -> None:
    # resolve reads an inactive stub's reason and nothing else (the stub may carry no
    # accession), and an active entry's fields and nothing else.
    inactive = body.get("entryType") == "Inactive"
    if not (_is_inactive_stub(body) if inactive else _is_entry(body)):
        raise _http.UpstreamEnvelopeError(f"no UniProtKB entry in {body!r:.200}")


def _check_results(body: dict) -> None:
    """No hits is ``results: []`` (live, 2026-10-01), so a page without the list is
    malformed, never zero hits. A row that is not an entry is dropped by ``search``, so
    one bad row does not sink the page; a page none of whose rows is an entry is
    malformed (retried, then an outage)."""
    results = body.get("results")
    if not (isinstance(results, list) and (not results or any(map(_is_entry, results)))):
        raise _http.UpstreamEnvelopeError(f"no UniProtKB result list in {body!r:.200}")


def _curation(entry_type: str | None) -> str | None:
    if not entry_type:
        return None
    if "Swiss-Prot" in entry_type:
        return "Swiss-Prot"
    if "TrEMBL" in entry_type:
        return "TrEMBL"
    return None


def _normalize(entry: dict) -> DataResource:
    acc = entry["primaryAccession"]
    organism = (entry.get("organism") or {}).get("scientificName")
    taxid = (entry.get("organism") or {}).get("taxonId")
    genes = entry.get("genes") or []
    gene = ((genes[0] or {}).get("geneName") or {}).get("value") if genes else None
    curation = _curation(entry.get("entryType"))
    identifiers: dict[str, str] = {}
    if taxid:
        identifiers["taxid"] = str(taxid)
    if gene:
        identifiers["gene"] = gene
    subjects = [s for s in (organism, curation) if s]
    return DataResource(
        id=f"uniprot:{acc}",
        source="uniprot",
        kind="dataset",
        title=_protein_name(entry),
        identifiers=identifiers,
        subjects=subjects,
        last_updated=(entry.get("entryAudit") or {}).get("lastAnnotationUpdateDate"),
        links=[Link(rel="landing_page", target_id=_LANDING.format(acc=acc))],
    )


def _inactive_message(acc: str, reason: dict) -> str:
    kind = reason.get("inactiveReasonType") or "unknown reason"
    msg = f"UniProtKB entry {acc} is inactive ({kind})"
    if reason.get("deletedReason"):
        msg += f": {reason['deletedReason']}"
    # A null or empty target names no entry; one named twice is listed once.
    targets = list(dict.fromkeys(t for t in reason.get("mergeDemergeTo") or [] if t))
    if targets:
        msg += "; now " + ", ".join(f"uniprot:{t}" for t in targets)
    return msg


async def search(
    client: httpx.AsyncClient,
    query: str,
    *,
    size: int = DEFAULT_SIZE,
    offset: int = 0,
    plurals: bool = True,
) -> tuple[int, list[DataResource]]:
    if offset:
        return 0, []
    body, resp_headers = await _http.request_json_with_headers(
        client,
        _GET,
        SEARCH,
        service="UniProt search",
        params={
            "query": with_plurals(query) if plurals else query,
            "format": "json",
            "size": min(size, MAX_SIZE),
        },
        headers=_ACCEPT_JSON,
        max_retries=MAX_RETRIES,
        # No not_found_returns: no hits is a 200 with `results: []` (live, 2026-10-01),
        # so a 404 is not an empty search.
        expect=dict,
        check=_check_results,
    )
    rows = body["results"]
    entries = [r for r in rows if _is_entry(r)]
    if dropped := [r for r in rows if not _is_entry(r)]:
        logger.warning(
            "UniProt search dropped %d of %d rows that are not entries: %.200r",
            len(dropped),
            len(rows),
            dropped,
        )
    recs = [compact(_normalize(r)) for r in entries]
    # Fall back to the page length if the hit count is absent or not a count. ASCII
    # only: str.isdigit is true of superscripts ("²"), which int() refuses.
    total_hdr = resp_headers.get(_TOTAL_RESULTS, "")
    total = int(total_hdr) if total_hdr.isascii() and total_hdr.isdigit() else len(recs)
    return total, recs


async def resolve(client: httpx.AsyncClient, resource_id: str) -> DataResource:
    acc = local_id(resource_id, "uniprot", strip=True, upper=True)
    if not _ACC_RE.match(acc):
        raise NotFoundError(f"malformed UniProt id {resource_id!r}")
    try:
        body = await _http.request_json(
            client,
            _GET,
            ENTRY.format(acc=acc),
            service="UniProt resolve",
            params={"format": "json"},
            headers=_ACCEPT_JSON,
            max_retries=MAX_RETRIES,
            expect=dict,
            check=_check_entry,
        )
    except NotFoundError:
        raise NotFoundError(f"UniProtKB has no entry {acc}") from None
    if body.get("entryType") == "Inactive":
        # A deleted/merged accession is answered with HTTP 200 and a stub carrying no
        # sequence (its .fasta is empty). It is not a live entry: say why, don't normalise.
        raise NotFoundError(_inactive_message(acc, body.get("inactiveReason") or {}))
    resource = _normalize(body)
    fasta = FileEntry(
        name=f"{acc}.fasta",
        url=_FASTA.format(acc=acc),
        mime="text/x-fasta",
        source="uniprot",
    )
    return resource.model_copy(update={"files": [fasta]})
