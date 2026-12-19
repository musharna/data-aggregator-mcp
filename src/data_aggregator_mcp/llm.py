"""Optional NL→structured query understanding via a remote OpenAI-compatible chat endpoint.

Disabled unless ``LLM_API_BASE`` is set. An unreachable endpoint, an error status or a
malformed answer never raises into the search path: it is logged and degrades to the raw
keyword query, and the reason travels with it to ``errors`` (with the key, if an endpoint
echoes it, redacted). No local model, no required key (a keyless local server is
supported by omitting the auth header).

An answer is read only if its first choice carries a message (``_check_answer``); anything
else is malformed: retried, then skipped. The message content must be a string holding a
JSON object; a model that answers otherwise is skipped without a retry, since the same
prompt at temperature 0 gets the same answer.

NOTE: ``_http`` has no ``json=`` param, so we serialize the JSON ourselves, pass it as
``content=`` (httpx's non-deprecated raw-body param), and set Content-Type explicitly.
The ``response_format={"type": "json_object"}`` hint stabilizes JSON output; endpoints
that ignore it still work as long as the model answers with bare JSON.
"""

from __future__ import annotations

import functools
import json
import logging
import os
import re
from collections.abc import Mapping
from typing import Any

import httpx

from data_aggregator_mcp import _http, egress
from data_aggregator_mcp.errors import DataAggregatorError

logger = logging.getLogger(__name__)

_DEFAULT_MODEL = "gpt-4o-mini"
# Module constants are not mutated: httpx upper-cases the method, and header names are
# case-insensitive, so a case mutant of either is equivalent. test_llm_observed pins the
# request each one builds.
_METHOD = "POST"
_JSON_CONTENT = {"Content-Type": "application/json"}
_AUTHORIZATION = "Authorization"
# RFC 6750 §2.1 b64token. Anything else cannot go in the header: httpx raises a bare
# UnicodeEncodeError for a non-ASCII key, and a line break (a CRLF .env file) is an h11
# protocol error, retried as if the network had failed, whose text quotes the header,
# key included.
_BEARER_TOKEN = re.compile(r"[A-Za-z0-9\-._~+/]+=*")
_SKIPPED = "query understanding skipped: %s"
UNCONFIGURED = "no LLM endpoint configured (LLM_API_BASE is unset)"
_SCHEMES = ("http", "https")


def _config() -> tuple[str, str | None, str] | None:
    base = os.environ.get("LLM_API_BASE")
    if not base:
        return None
    return (
        base.rstrip("/"),
        os.environ.get("LLM_API_KEY"),
        # Set but empty (an `LLM_MODEL=` line) is unset, as for the base: the default.
        os.environ.get("LLM_MODEL") or _DEFAULT_MODEL,
    )


def _endpoint(base: str) -> str:
    """The ``/chat/completions`` URL under ``base``: the path goes on the base's path, before
    a query (Azure OpenAI's ``api-version``), and a fragment, never sent, is dropped.
    Appending to the whole string put the path inside the query or the fragment, and the
    request went to the base path. Split as a string, not with ``urlsplit``, which deletes
    tabs and line breaks and so would pass a base ``_is_http_url`` refuses."""
    head, _, _fragment = base.partition("#")
    path, sep, query = head.partition("?")
    return f"{path.rstrip('/')}/chat/completions{sep}{query}"


def _is_http_url(url: str) -> bool:
    """Whether httpx can send to ``url``: an http(s) URL with a host. A URL it cannot
    parse raises ``InvalidURL``, and a malformed IDNA host (``xn--``) raises ``idna``'s
    ``ValueError`` when the host is read; neither is a ``TransportError``. A missing
    scheme or host is one, retried as if the network had failed."""
    try:
        parsed = httpx.URL(url)
        return parsed.scheme in _SCHEMES and bool(parsed.host)
    except (httpx.InvalidURL, ValueError):
        return False


def _check_answer(body: dict, redact: Mapping[str, str] | None = None) -> None:
    """A ``request_json`` check: a non-empty ``choices`` list whose first entry is an
    object with a ``message`` object. The content inside it is the model's, read after.
    The refusal quotes the body with ``redact`` applied before the cut (``_http.excerpt``)."""
    choices = body.get("choices")
    if not (
        isinstance(choices, list)
        and choices
        and isinstance(choices[0], dict)
        and isinstance(choices[0].get("message"), dict)
    ):
        raise _http.UpstreamEnvelopeError(f"no chat message in {_http.excerpt(repr(body), redact)}")


def _skipped(why: str) -> tuple[None, str]:
    logger.warning(_SKIPPED, why)
    return None, why


def _parse_object(
    content: object, redact: Mapping[str, str] | None = None
) -> tuple[dict[str, Any] | None, str | None]:
    """The message content parsed as a JSON object and None, or None and why (logged)
    it is not one. The reason quotes the content with ``redact`` applied before the cut
    (``_http.excerpt``): a model can echo the key into its answer, as an endpoint can."""
    if not isinstance(content, str):
        return _skipped(f"the message content is not text: {_http.excerpt(repr(content), redact)}")
    try:
        parsed = json.loads(content)
    # RecursionError: deeply nested JSON exhausts the parser's stack.
    except (ValueError, RecursionError):
        return _not_an_object(content, redact)
    if not isinstance(parsed, dict):
        return _not_an_object(content, redact)
    return parsed, None


def _not_an_object(content: str, redact: Mapping[str, str] | None) -> tuple[None, str]:
    return _skipped(
        f"the message content is not a JSON object: {_http.excerpt(repr(content), redact)}"
    )


async def complete_json(
    client: httpx.AsyncClient, *, system: str, user: str
) -> tuple[dict[str, Any] | None, str | None]:
    """POST a system+user prompt to an OpenAI-compatible ``/chat/completions`` endpoint
    and return the assistant message content parsed as a JSON object, and None; or None
    and why there is none.

    The reasons: no endpoint is configured (``UNCONFIGURED``), ``LLM_API_BASE`` is not
    an http(s) URL or ``LLM_API_KEY`` is not a bearer token, the endpoint fails or
    answers without a message, or the message is not a JSON object. Each of these but
    the first is logged as a warning, never with the key in it. The reason is the
    caller's to show: logged alone, a refused key read the same as no endpoint at all.
    NEVER raises into the search path (same fail-soft discipline as ``embeddings.embed``)."""
    cfg = _config()
    if cfg is None:
        return None, UNCONFIGURED
    base, key, model = cfg
    url = _endpoint(base)
    if not _is_http_url(url):
        return _skipped("LLM_API_BASE is not an http(s) URL")
    if key and not _BEARER_TOKEN.fullmatch(key):
        return _skipped("LLM_API_KEY is not a bearer token")
    headers = dict(_JSON_CONTENT)
    if key:
        headers[_AUTHORIZATION] = f"Bearer {key}"
    # An error quotes the answer, which an endpoint may echo the key into: _http, the
    # check and _parse_object redact it before cutting the quote to length.
    redact = {key: "<LLM_API_KEY>"} if key else None
    payload = json.dumps(
        {
            "model": model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": 0,
            "response_format": {"type": "json_object"},
        }
    )
    try:
        body = await _http.request_json(
            client,
            _METHOD,
            url,
            service="llm",
            content=payload,
            headers=headers,
            # Operator configuration, often a local server: exempt from the egress guard
            # that record URLs on this client are held to (egress.operator_configured).
            extensions=egress.operator_configured(url),
            expect=dict,
            check=functools.partial(_check_answer, redact=redact),
            redact=redact,
        )
    except DataAggregatorError as exc:
        # _http and the check redacted the key from every excerpt before cutting it.
        return _skipped(str(exc))
    return _parse_object(body["choices"][0]["message"].get("content"), redact)
