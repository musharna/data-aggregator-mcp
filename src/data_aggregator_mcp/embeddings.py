"""Optional semantic re-rank via a remote OpenAI-compatible embeddings endpoint.

Disabled unless ``EMBEDDING_API_BASE`` is set. An unreachable endpoint, an error
status or a malformed answer never raises into the search path: it is logged and
degrades to keyword order, and the reason travels with it to ``errors.semantic``
(with the key, if an endpoint echoes it, redacted). No local model, no required key (a
keyless local server is supported by omitting the auth header).

An answer is used only if it holds one non-empty vector of numbers a float can hold
(finite, and no integer past the largest float) per input, all of one dimension, in
input order (``_checker``). Anything else is malformed: retried, then the re-rank is
skipped. A wrong-typed value used to raise a bare ``TypeError`` out of the search, and
a NaN or a shorter vector was ranked as if it were a real similarity.

NOTE: ``_http`` has no ``json=`` param, so we serialize the JSON ourselves, pass
it as ``content=`` (httpx's non-deprecated raw-body param), and set Content-Type
explicitly.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import sys
from collections.abc import Callable, Mapping
from typing import Any

import httpx

from data_aggregator_mcp import _http, egress
from data_aggregator_mcp.errors import DataAggregatorError
from data_aggregator_mcp.models import DataResource

logger = logging.getLogger(__name__)

_MAX_CHARS = 2000
# Module constants are not mutated: httpx upper-cases the method, and header names are
# case-insensitive, so a case mutant of either is equivalent. test_embeddings_observed
# pins the request each one builds.
_METHOD = "POST"
_JSON_CONTENT = {"Content-Type": "application/json"}
_AUTHORIZATION = "Authorization"
# bool is an int subclass; a JSON true is not a coordinate.
_NUMBER_TYPES = (int, float)
# JSON integers are read exactly, however long; past the largest float, one is no
# coordinate (math.isfinite raises OverflowError for it, which is not a parse error).
_FLOAT_MAX = sys.float_info.max
# RFC 6750 §2.1 b64token. Anything else cannot go in the header: httpx raises a bare
# UnicodeEncodeError for a non-ASCII key, and h11's error for a control character
# quotes the header value, key included.
_BEARER_TOKEN = re.compile(r"[A-Za-z0-9\-._~+/]+=*")
_SCHEMES = ("http", "https")


def _config() -> tuple[str, str | None, str] | None:
    base = os.environ.get("EMBEDDING_API_BASE")
    if not base:
        return None
    return (
        base.rstrip("/"),
        os.environ.get("EMBEDDING_API_KEY"),
        # Set but empty (an `EMBEDDING_MODEL=` line) is unset, as for the base: the default.
        os.environ.get("EMBEDDING_MODEL") or "text-embedding-3-small",
    )


def is_configured() -> bool:
    """True if an embedding endpoint is configured (``EMBEDDING_API_BASE`` set), so
    ``rank=semantic`` / semantic re-rank can actually run. Pure env read — no network."""
    return _config() is not None


def _is_http_url(url: str) -> bool:
    """Whether httpx can send to ``url``: an http(s) URL with a host. httpx raises
    ``InvalidURL`` for a URL it cannot parse, and ``idna``'s ``IDNAError`` (a
    ``ValueError``) for a malformed IDNA host (``xn--``) when it reads the host while
    building the request; neither is a ``TransportError``, so ``_http`` does not wrap
    them. A missing scheme or host is one, retried as if the network had failed."""
    try:
        parsed = httpx.URL(url)
        return parsed.scheme in _SCHEMES and bool(parsed.host)
    except (httpx.InvalidURL, ValueError):
        return False


def _is_coordinate(x: object) -> bool:
    """A JSON number a float can hold: finite, and an integer no larger than the
    largest float (compared exactly, as Python compares an int with a float)."""
    return type(x) in _NUMBER_TYPES and -_FLOAT_MAX <= x <= _FLOAT_MAX  # type: ignore[operator]


def _is_vector(v: object) -> bool:
    return isinstance(v, list) and len(v) > 0 and all(_is_coordinate(x) for x in v)


def _checker(count: int, redact: Mapping[str, str] | None = None) -> Callable[[Any], None]:
    """A ``request_json`` check for an answer to ``count`` inputs: a ``data`` list of
    ``count`` objects, each with a vector (``_is_vector``) and, if it states one, its
    own position as ``index``, all vectors of one dimension. The refusal quotes the body
    with ``redact`` applied before the cut (``_http.excerpt``)."""

    def check(body: dict) -> None:
        rows = body.get("data")
        if not (
            isinstance(rows, list)
            and len(rows) == count
            and all(
                isinstance(row, dict)
                and row.get("index", i) == i
                and _is_vector(row.get("embedding"))
                for i, row in enumerate(rows)
            )
            and len({len(row["embedding"]) for row in rows}) == 1
        ):
            raise _http.UpstreamEnvelopeError(
                f"no embedding for each of {count} inputs in {_http.excerpt(repr(body), redact)}"
            )

    return check


def _skipped(why: str) -> tuple[None, str]:
    logger.warning("semantic re-rank skipped: %s", why)
    return None, why


async def embed(
    client: httpx.AsyncClient, texts: list[str]
) -> tuple[list[list[float]] | None, str | None]:
    """One vector per text and None, or None and why there are none. The reason is
    the caller's to show: it used to be logged and dropped, so a refused key read the
    same as an endpoint never configured."""
    cfg = _config()
    if cfg is None:
        return None, "no embedding endpoint configured (EMBEDDING_API_BASE is unset)"
    base, key, model = cfg
    url = f"{base}/embeddings"
    if not _is_http_url(url):
        return _skipped("EMBEDDING_API_BASE is not an http(s) URL")
    if key and not _BEARER_TOKEN.fullmatch(key):
        return _skipped("EMBEDDING_API_KEY is not a bearer token")
    headers = dict(_JSON_CONTENT)
    if key:
        headers[_AUTHORIZATION] = f"Bearer {key}"
    # An error quotes the answer, which an endpoint may echo the key into: _http and the
    # check redact it before cutting the quote to length.
    redact = {key: "<EMBEDDING_API_KEY>"} if key else None
    payload = json.dumps({"model": model, "input": texts})
    try:
        body = await _http.request_json(
            client,
            _METHOD,
            url,
            service="embeddings",
            content=payload,
            headers=headers,
            # Operator configuration, often a local server: exempt from the egress guard
            # that record URLs on this client are held to (egress.operator_configured).
            extensions=egress.operator_configured(url),
            expect=dict,
            check=_checker(len(texts), redact),
            redact=redact,
        )
    except DataAggregatorError as exc:
        # _http and the check redacted the key from every excerpt before cutting it.
        return _skipped(str(exc))
    return [row["embedding"] for row in body["data"]], None


def _direction(vec: list[float]) -> list[float] | None:
    """``vec`` at length 1, or None for the zero vector.

    Scaled by its largest coordinate before squaring: a finite coordinate of 1e200
    squares to infinity and one of 1e-200 to zero, so a norm summed from the raw
    squares read a huge vector's every cosine as 0 or NaN, and a tiny one as having
    no direction at all. Scaled, every square is at most 1 and the largest is 1."""
    big = max((abs(x) for x in vec), default=0)
    if big == 0:
        return None
    scaled = [x / big for x in vec]
    norm = math.sqrt(sum(x * x for x in scaled))
    return [x / norm for x in scaled]


def cosine_rank(query_vec: list[float], cand_vecs: list[list[float]]) -> list[int]:
    """Indices of candidates sorted by descending cosine similarity to the query
    (ties broken by original order).

    The query's direction is a constant across the whole ranking, so it is computed
    once here rather than per candidate — this runs on the search path for every
    ``rank=semantic`` page and every multi-query merge.
    """
    q = _direction(query_vec)
    if q is None:
        # Every score would tie at the zero-norm sentinel, so the tiebreak (original
        # order) decides the whole ranking.
        return list(range(len(cand_vecs)))
    scores = []
    for vec in cand_vecs:
        c = _direction(vec)
        if c is None:
            scores.append(-1.0)  # the lowest cosine; ties with an opposite vector keep order
            continue
        scores.append(sum(x * y for x, y in zip(q, c, strict=True)))
    return sorted(range(len(cand_vecs)), key=lambda i: (-scores[i], i))


async def rerank(
    client: httpx.AsyncClient, query: str, resources: list[DataResource]
) -> tuple[list[DataResource], str | None]:
    """Re-order ``resources`` by semantic similarity to ``query``. On success
    returns ``(reordered, None)``; if embeddings are unavailable or fail, returns
    ``(resources_unchanged, reason)``."""
    if not resources:
        return resources, None
    texts = [f"{r.title or ''}\n{r.description or ''}"[:_MAX_CHARS] for r in resources]
    # embed's check guarantees one vector per input, all of one dimension.
    vecs, why = await embed(client, [query, *texts])
    if vecs is None:
        return resources, f"semantic re-rank unavailable: {why}"
    order = cosine_rank(vecs[0], vecs[1:])
    return [resources[i] for i in order], None
