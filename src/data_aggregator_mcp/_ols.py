"""EBI OLS4 exact-name search, shared by the ontology lookups (``anatomy``, ``assay``,
``chemistry``).

One request, one answer check, so a fix to either reaches every lookup that uses it.

``queryFields=label,synonym`` is what makes ``exact=true`` exact. Without it OLS
matches the query against its default fields (description, annotations, ...) and
ranks by relevance, so the term whose label or synonym IS the name can sit below
the window: live on 2026-10-02 ChEBI ranked ``acetylsalicylic acid`` (synonym
``aspirin``) 18th of 26, UBERON ranked the first ``skin`` match 22nd of 346 and
the first ``bone`` match 68th of 1,705, and EDAM ranked ``Genetics`` (synonym
``Genes``) 59th of 168, so all four resolved as "no match". With
it, every doc OLS returns has the name as its label or a synonym (case-insensitive),
the label match first. The name is sent stripped: an exact match on ``" liver "``
finds nothing.

OLS answers a search with ``{"response": {"docs": [...], "numFound": N, ...}}``. A
200 without that list, or with a doc whose fields are not the types the lookups
read, is upstream trouble (retried, then ``UpstreamUnavailableError``), never "no
match", which the lookups cache.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import httpx

from data_aggregator_mcp import _http

SEARCH = "https://www.ebi.ac.uk/ols4/api/search"
_HEADERS = {"User-Agent": "data-aggregator-mcp (https://github.com/musharna/data-aggregator-mcp)"}
_GET = "GET"
_QUERY = {
    "exact": "true",
    "queryFields": "label,synonym",
    "fieldList": "obo_id,label,synonym,is_defining_ontology,is_obsolete",
    "rows": "10",
}


@dataclass(frozen=True)
class Alternative:
    """Another term the name matched, not chosen."""

    id: str  # e.g. "UBERON:0002097"
    label: str


def choose(matches: list[tuple[bool, bool]]) -> int:
    """Index of the match to expand into, given ``(label_is_the_name, is_defining)`` per
    match in OLS's order: a term whose label is the name, then one the ontology defines,
    then OLS's order. A name can be several terms' synonym ("skin" is a synonym of
    "zone of skin", "skin of body", "skin epidermis" and "integument"); OLS ranks the
    label match, then the exact synonym, first (live 2026-10-04, 40 common names, 15 of
    them ambiguous), so the label rule is stated here rather than left to its ranking.
    Synonym scope is not in this search's answer; OLS's order stands for it."""
    return min(range(len(matches)), key=lambda i: (not matches[i][0], not matches[i][1], i))


def _is_doc(doc: Any) -> bool:
    """A search doc carries a string ``obo_id`` and ``label``; ``synonym`` (a list of
    strings, or one string), ``is_defining_ontology`` and ``is_obsolete`` (bools) may be
    absent. The lookups skip a doc whose ``is_obsolete`` is truthy, so a non-bool there
    (``"false"``, ``[false]``) would drop the term and cache "no match"."""
    if not isinstance(doc, dict):
        return False
    synonym = doc.get("synonym")
    return (
        isinstance(doc.get("obo_id"), str)
        and isinstance(doc.get("label"), str)
        and (
            isinstance(synonym, str | None)
            or (isinstance(synonym, list) and all(isinstance(s, str) for s in synonym))
        )
        and isinstance(doc.get("is_defining_ontology"), bool | None)
        and isinstance(doc.get("is_obsolete"), bool | None)
    )


def _check_search(body: dict) -> None:
    response = body.get("response")
    docs = response.get("docs") if isinstance(response, dict) else None
    if not (isinstance(docs, list) and all(_is_doc(d) for d in docs)):
        raise _http.UpstreamEnvelopeError(f"no OLS search docs in {body!r:.200}")


async def exact_search(
    client: httpx.AsyncClient, name: str, *, ontology: str, service: str
) -> list[dict[str, Any]]:
    """The docs whose label or a synonym is ``name`` (case-insensitive) in ``ontology``."""
    body = await _http.request_json(
        client,
        _GET,
        SEARCH,
        service=service,
        headers=_HEADERS,
        params={"q": name.strip(), "ontology": ontology, **_QUERY},
        max_retries=2,
        expect=dict,
        check=_check_search,
    )
    docs: list[dict[str, Any]] = body["response"]["docs"]
    return docs
