"""Property-based tests (Hypothesis) of ``llm``'s invariants.

- The endpoint URL keeps the base's scheme, host, path and query; the path gains exactly
  ``/chat/completions`` and the fragment goes.
- Neither the URL nor the key check ever raises, whatever text the environment holds.
- A JSON object in the message content is returned as itself; any other content is None.
- ``_check_answer`` passes exactly the answers whose first choice carries a message
  object, refuses the rest with ``UpstreamEnvelopeError``, and never quotes the key.
- ``complete_json`` never raises for any answer body, and returns None or a dict.

Deterministic (``derandomize=True``, no example database), as in ``test_fuzz_properties``.
"""

from __future__ import annotations

import asyncio
import json
import string
from typing import Any
from unittest import mock

import httpx
import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from data_aggregator_mcp import _http, llm

_FAST = settings(
    max_examples=200,
    derandomize=True,
    database=None,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)

_json_leaf = (
    st.none()
    | st.booleans()
    | st.integers()
    | st.floats(allow_nan=False, allow_infinity=False)
    | st.text(max_size=8)
)
_json = st.recursive(
    _json_leaf,
    lambda inner: (
        st.lists(inner, max_size=3) | st.dictionaries(st.text(max_size=6), inner, max_size=3)
    ),
    max_leaves=12,
)
_objects = st.dictionaries(st.text(max_size=8), _json, max_size=4)

# Pieces of a well-formed base URL, from the characters RFC 3986 allows unescaped there.
_segment = st.text(string.ascii_letters + string.digits + "-._~%", min_size=1, max_size=8)
_query = st.text(string.ascii_letters + string.digits + "-._~=&/:", max_size=16)
_fragment = st.text(string.ascii_letters + string.digits + "-._~/?", max_size=8)


@st.composite
def _bases(draw) -> tuple[str, str, str]:
    """A base URL, and the path and query the endpoint must carry."""
    scheme = draw(st.sampled_from(["http", "https"]))
    host = draw(st.sampled_from(["llm.test", "127.0.0.1", "[::1]", "llm.test:11434"]))
    segments = draw(st.lists(_segment.filter(lambda s: s not in {".", ".."}), max_size=3))
    path = "".join(f"/{s}" for s in segments) + draw(st.sampled_from(["", "/", "//"]))
    query = draw(st.none() | _query)
    fragment = draw(st.none() | _fragment)
    base = f"{scheme}://{host}{path}"
    if query is not None:
        base += f"?{query}"
    if fragment is not None:
        base += f"#{fragment}"
    return base, path.rstrip("/") + "/chat/completions", query or ""


@_FAST
@given(_bases())
@example(("https://llm.test/v1", "/v1/chat/completions", ""))
@example(("https://llm.test/v1/?api-version=1#x", "/v1/chat/completions", "api-version=1"))
@example(("https://llm.test#a?b=c", "/chat/completions", ""))  # a "?" in the fragment
def test_the_endpoint_keeps_the_base_and_adds_only_the_path(case):
    base, path, query = case
    url = llm._endpoint(base)
    assert llm._is_http_url(url)
    parsed, given_base = httpx.URL(url), httpx.URL(base)
    assert (parsed.scheme, parsed.host, parsed.port) == (
        given_base.scheme,
        given_base.host,
        given_base.port,
    )
    assert parsed.raw_path.decode().partition("?")[0] == path
    assert parsed.query.decode() == query
    assert parsed.fragment == ""


@_FAST
@given(st.text())
@example("http://[::1")
@example("http://xn--/v1")
@example("http://a\tb/v1")
@example("https://llm.test/v1")  # positive control
def test_no_base_text_raises(base):
    url = llm._endpoint(base)
    assert url.partition("?")[0].partition("#")[0].endswith("/chat/completions")
    assert isinstance(llm._is_http_url(url), bool)


@_FAST
@given(
    st.text(string.ascii_letters + string.digits + "-._~+/", min_size=1), st.text("=", max_size=3)
)
def test_every_rfc6750_token_is_a_bearer_token(token, padding):
    assert llm._BEARER_TOKEN.fullmatch(token + padding)


@_FAST
@given(st.text(min_size=1))
def test_a_key_with_any_other_character_is_not_a_bearer_token(key):
    allowed = set(string.ascii_letters + string.digits + "-._~+/=")
    stripped = key.rstrip("=")
    is_token = bool(stripped) and set(stripped) <= allowed - {"="}
    assert bool(llm._BEARER_TOKEN.fullmatch(key)) is is_token


def _data_or_why(result: object) -> None:
    """The ``(data, why)`` contract of ``_parse_object`` and ``complete_json``: a dict and
    no reason, or no dict and a reason."""
    assert isinstance(result, tuple) and len(result) == 2
    data, why = result
    assert (isinstance(data, dict) and why is None) or (
        data is None and isinstance(why, str) and why
    ), result


@_FAST
@given(_objects)
def test_a_json_object_in_the_content_is_returned_as_itself(obj):
    assert llm._parse_object(json.dumps(obj)) == (obj, None)
    assert llm._parse_object(json.dumps(obj, indent=2, ensure_ascii=False)) == (obj, None)


@_FAST
@given(_json.filter(lambda v: not isinstance(v, dict)))
def test_any_other_json_content_is_none(value):
    text = json.dumps(value)
    assert llm._parse_object(text) == (
        None,
        f"the message content is not a JSON object: {text!r:.200}",
    )
    if not isinstance(value, str):  # not text at all; a str is text, read above
        why = f"the message content is not text: {value!r:.200}"
        assert llm._parse_object(value) == (None, why)
    assert llm._parse_object(json.dumps({"k": value})) == ({"k": value}, None)  # positive control


@_FAST
@given(st.text())
def test_no_content_text_raises(text):
    _data_or_why(llm._parse_object(text))


def _has_message(body: dict) -> bool:
    choices = body.get("choices")
    return (
        isinstance(choices, list)
        and bool(choices)
        and isinstance(choices[0], dict)
        and isinstance(choices[0].get("message"), dict)
    )


_answers = st.dictionaries(
    st.sampled_from(["choices", "error", "id"]),
    _json
    | st.lists(
        _json
        | st.dictionaries(st.sampled_from(["message", "index"]), _json | _objects, max_size=2),
        max_size=2,
    ),
    max_size=3,
)


@_FAST
@given(_answers, st.text(string.ascii_letters + string.digits, min_size=12, max_size=40))
@example({"choices": [{"message": {}}]}, "sk-placeholder-key")  # positive control
@example({"error": "sk-placeholder-key"}, "sk-placeholder-key")
def test_the_check_passes_exactly_answers_with_a_message_and_never_quotes_the_key(body, key):
    body = {**body, "echo": key}
    if _has_message(body):
        llm._check_answer(body, {key: "<LLM_API_KEY>"})
        return
    with pytest.raises(_http.UpstreamEnvelopeError) as info:
        llm._check_answer(body, {key: "<LLM_API_KEY>"})
    assert key not in str(info.value)


async def _no_sleep(*_a: object, **_k: object) -> None:
    return None


async def _no_wait(*_a: object) -> None:
    return None


def _complete(body: bytes) -> tuple[Any, int]:
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, content=body, headers={"content-type": "application/json"})

    async def run() -> Any:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await llm.complete_json(client, system="s", user="u")

    with (
        mock.patch.object(_http.asyncio, "sleep", _no_sleep),
        mock.patch.object(_http._ratelimit, "acquire", _no_wait),
    ):
        return asyncio.run(run()), len(sent)


@_FAST
@given(_answers | _json)
@example({"choices": [{"message": {"content": '{"keyword_core": "rna"}'}}]})
def test_complete_json_never_raises_for_any_answer(monkeypatch, body):
    monkeypatch.setenv("LLM_API_BASE", "https://llm.test/v1")
    out, tries = _complete(json.dumps(body).encode())
    _data_or_why(out)
    # A message is read once; anything else is malformed and retried.
    assert tries == (1 if isinstance(body, dict) and _has_message(body) else 3)


@_FAST
@given(_objects)
def test_complete_json_returns_the_content_object(monkeypatch, obj):
    monkeypatch.setenv("LLM_API_BASE", "https://llm.test/v1")
    answer = {
        "choices": [{"index": 0, "message": {"role": "assistant", "content": json.dumps(obj)}}]
    }
    assert _complete(json.dumps(answer).encode()) == ((obj, None), 1)


@_FAST
@given(st.text(min_size=1).filter(lambda s: "\x00" not in s))
def test_a_set_model_is_used_as_given(monkeypatch, model):
    monkeypatch.setenv("LLM_API_BASE", "https://llm.test/v1")
    monkeypatch.setenv("LLM_MODEL", model)
    assert llm._config()[2] == model
    monkeypatch.setenv("LLM_MODEL", "")
    assert llm._config()[2] == "gpt-4o-mini"
