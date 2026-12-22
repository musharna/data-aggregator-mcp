"""NCBI E-utilities plumbing (esearch + esummary + elink JSON; efetch XML/text).

Optional ``NCBI_API_KEY`` env var raises the NCBI rate limit (3→10 req/s; ``_ratelimit``
paces at two thirds of it, machine-wide) and is appended automatically when present.
NCBI names the key back in its refusals (a bad key's HTTP 400, its rate-limit envelope),
so every error quoting an answer replaces it with ``<NCBI_API_KEY>`` before the quote is
cut to length. Normalization lives in the adapters, not here.
"""

from __future__ import annotations

import functools
import logging
import os
from collections.abc import Mapping
from typing import Any, TypeGuard

import httpx

from data_aggregator_mcp import _http

logger = logging.getLogger(__name__)

BASE_URL = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
# httpx upper-cases the method, so a spelling mutant of it sends the same request
# (test__eutils_observed.py pins the GET).
_GET = "GET"


_KEY_LABEL = "<NCBI_API_KEY>"


def _api_key() -> str | None:
    """The key to send, read once per call so the key sent is the key redacted."""
    return os.environ.get("NCBI_API_KEY") or None


def _api_key_params(key: str | None) -> dict[str, str]:
    return {"api_key": key} if key else {}


def _common_params(key: str | None) -> dict[str, str]:
    return {"retmode": "json", **_api_key_params(key)}


def _redact(key: str | None) -> dict[str, str] | None:
    """What an error must not quote: NCBI echoes the key it was sent into its refusal
    (``"api-key": "<key>"``)."""
    return {key: _KEY_LABEL} if key else None


def _strs(value: object) -> TypeGuard[list[str]]:
    return isinstance(value, list) and all(isinstance(v, str) for v in value)


def _count(value: object) -> int | None:
    """``value`` as esearch's ``count``: a decimal string ``int()`` reads, else None.
    ``isdecimal`` alone passed a string longer than ``int()``'s digit limit (4300 by
    default), which the reader then refused with a bare ``ValueError``."""
    if not (isinstance(value, str) and value.isdecimal()):
        return None
    try:
        return int(value)
    except ValueError:
        return None


def _check_esearch(body: dict, redact: Mapping[str, str] | None = None) -> None:
    """NCBI reports a failed search INSIDE a 200: ``esearchresult.ERROR``. Read as
    count 0, an outage looked like "no records" and taxonomy negative-cached it for an
    hour. A genuine no-match carries ``count: "0"`` plus warninglist/errorlist entries
    (phrasesnotfound) and no ``ERROR`` key, so it still passes. Anything else without
    a decimal-string ``count`` that ``int()`` reads and a list of string ids is not a
    search answer. Every quote of the answer has ``redact`` applied before its cut."""
    result = body.get("esearchresult")
    result = result if isinstance(result, dict) else {}
    if result.get("ERROR"):
        raise _http.UpstreamEnvelopeError(
            f"NCBI esearch ERROR: {_http.excerpt(str(result['ERROR']), redact)}"
        )
    if isinstance(body.get("error"), str):
        raise _http.UpstreamEnvelopeError(
            f"NCBI esearch error: {_http.excerpt(body['error'], redact)}"
        )
    if _count(result.get("count")) is None or not _strs(result.get("idlist")):
        raise _http.UpstreamEnvelopeError(
            f"no NCBI esearch result in {_http.excerpt(repr(body), redact)}"
        )


def _check_esummary(body: dict, redact: Mapping[str, str] | None = None) -> None:
    """A top-level ``error`` is a failed call. (A PER-UID ``error`` is not: it means
    that uid has no record, and ``esummary`` drops it.) A failure NCBI reports as
    ``esummaryresult`` (bad db, empty id list) has no ``result`` at all; read as an
    empty result, it made every requested uid "not found". Every listed uid must
    have its summary object. Every quote of the answer has ``redact`` applied before
    its cut."""
    if isinstance(body.get("error"), str):
        raise _http.UpstreamEnvelopeError(
            f"NCBI esummary error: {_http.excerpt(body['error'], redact)}"
        )
    result = body.get("result")
    result = result if isinstance(result, dict) else {}
    uids = result.get("uids")
    if not (_strs(uids) and all(isinstance(result.get(u), dict) for u in uids)):
        raise _http.UpstreamEnvelopeError(
            f"no NCBI esummary result in {_http.excerpt(repr(body), redact)}"
        )


def _is_linkset(linkset: object) -> bool:
    dbs = linkset.get("linksetdbs", []) if isinstance(linkset, dict) else None
    return isinstance(dbs, list) and all(
        isinstance(d, dict) and _strs(d.get("links", [])) for d in dbs
    )


def _check_elink(body: dict, redact: Mapping[str, str] | None = None) -> None:
    """elink reports a failed call as a top-level ``ERROR`` next to an empty
    ``linksets`` (live 2026-10-02: an invalid db); read as "no links", a failure
    looked like a record with no data. ``linksetdbs``/``links`` may be absent (no
    edge), never another type. Every quote of the answer has ``redact`` applied before
    its cut."""
    if isinstance(body.get("ERROR"), str):
        raise _http.UpstreamEnvelopeError(
            f"NCBI elink ERROR: {_http.excerpt(body['ERROR'], redact)}"
        )
    linksets = body.get("linksets")
    if not (isinstance(linksets, list) and all(_is_linkset(s) for s in linksets)):
        raise _http.UpstreamEnvelopeError(
            f"no NCBI elink linksets in {_http.excerpt(repr(body), redact)}"
        )


async def esearch(
    client: httpx.AsyncClient,
    db: str,
    term: str,
    *,
    retmax: int,
    retstart: int = 0,
) -> tuple[int, list[str]]:
    """Return (total_count, idlist) for ``term`` in NCBI database ``db``."""
    key = _api_key()
    redact = _redact(key)
    params = {
        "db": db,
        "term": term,
        "retmax": str(retmax),
        **_common_params(key),
    }
    if retstart:
        # only sent when paging past the first window, so the offset=0 request
        # stays byte-identical to the pre-pagination one (see P1 spec)
        params["retstart"] = str(retstart)
    data = await _http.request_json(
        client,
        _GET,
        f"{BASE_URL}/esearch.fcgi",
        service=f"NCBI esearch ({db})",
        params=params,
        check=functools.partial(_check_esearch, redact=redact),
        expect=dict,
        redact=redact,
    )
    result = data["esearchresult"]
    return int(result["count"]), result["idlist"]


async def esummary(
    client: httpx.AsyncClient,
    db: str,
    ids: list[str],
) -> list[dict[str, Any]]:
    """Return summary docs for ``ids`` (in idlist order). Empty ids → []."""
    if not ids:
        return []
    key = _api_key()
    redact = _redact(key)
    params = {"db": db, "id": ",".join(ids), "version": "2.0", **_common_params(key)}
    data = await _http.request_json(
        client,
        _GET,
        f"{BASE_URL}/esummary.fcgi",
        service=f"NCBI esummary ({db})",
        params=params,
        check=functools.partial(_check_esummary, redact=redact),
        expect=dict,
        redact=redact,
    )
    result = data["result"]
    docs: list[dict[str, Any]] = []
    for u in result["uids"]:
        doc = result[u]
        if doc.get("error"):
            # Per-uid "cannot get document summary": this uid has no record. Kept, it
            # normalised into an empty success-shaped record (a bad PMID "resolved").
            logger.info("NCBI esummary (%s): uid %s has no record: %s", db, u, doc["error"])
            continue
        docs.append(doc)
    return docs


async def elink(
    client: httpx.AsyncClient,
    *,
    dbfrom: str,
    db: str,
    ids: list[str],
) -> list[str]:
    """Return target uids linking ``ids`` in ``dbfrom`` to records in ``db``.

    The union of every ``linksetdbs[].links`` across all linksets, in first-seen order:
    NCBI can answer one request with overlapping linksets (bioproject->sra returns
    ``bioproject_sra`` and ``bioproject_sra_all`` with the same runs), so a flat concat
    listed each uid twice. Empty ids or no edges → ``[]`` (a PMID with no link in ``db``
    is normal, not an error).
    """
    if not ids:
        return []
    key = _api_key()
    redact = _redact(key)
    params = {"dbfrom": dbfrom, "db": db, "id": ",".join(ids), **_common_params(key)}
    data = await _http.request_json(
        client,
        _GET,
        f"{BASE_URL}/elink.fcgi",
        service=f"NCBI elink ({dbfrom}->{db})",
        params=params,
        check=functools.partial(_check_elink, redact=redact),
        expect=dict,
        redact=redact,
    )
    out: dict[str, None] = {}
    for linkset in data["linksets"]:
        for linksetdb in linkset.get("linksetdbs", []):
            out.update(dict.fromkeys(linksetdb.get("links", [])))
    return list(out)


async def efetch(
    client: httpx.AsyncClient,
    db: str,
    ids: list[str],
    *,
    retmode: str = "xml",
) -> str:
    """Return the raw efetch body for ``ids`` in ``db``. Empty ids → ``""``.

    Unlike esearch/esummary this is NOT JSON mode — efetch serves XML/text;
    the caller parses. ``NCBI_API_KEY`` is honored when present.
    """
    if not ids:
        return ""
    key = _api_key()
    params = {"db": db, "id": ",".join(ids), "retmode": retmode, **_api_key_params(key)}
    requester = _http.request_xml if retmode == "xml" else _http.request_with_retry
    resp = await requester(
        client,
        _GET,
        f"{BASE_URL}/efetch.fcgi",
        service=f"NCBI efetch ({db})",
        params=params,
        redact=_redact(key),
    )
    return resp.text
