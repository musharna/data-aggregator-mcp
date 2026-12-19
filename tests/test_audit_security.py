"""Security audit (test-only): secrets in error messages and logs, untrusted-cursor
deserialization, archive extraction on a real filesystem, and the egress guard against
the real resolver.

Each ``xfail(strict=True)`` test reproduces a bug found by this audit; its reason names
the bug. The bug is asserted by raising an exception type of its own (``SecretQuoted``,
or ``pytest.fail.Exception`` from a ``pytest.raises`` that does not raise), and ``raises=``
names that type alone. Every other assertion in the test, the positive control above all,
raises a plain ``AssertionError``, which ``raises=`` does not match: a break in the
legitimate path is reported as a failure, never absorbed as the expected one.

No live network: every HTTP answer comes from ``httpx.MockTransport``, except the one
transport-failure test, which connects to a bound, non-listening port on 127.0.0.1.
"""

from __future__ import annotations

import base64
import io
import json
import logging
import socket
import stat
import tarfile
import zipfile
from pathlib import Path

import httpx
import pytest

from data_aggregator_mcp import _cursor, _eutils, _http, archive, egress, fetch, llm
from data_aggregator_mcp.errors import UpstreamUnavailableError, ValidationError
from data_aggregator_mcp.models import DataResource

# A bearer token as RFC 6750 allows it: "/" and "+" are b64token characters, which is
# what makes a JSON-escaped echo of one ("\/") differ from the key's own spelling.
KEY = "sk-live/abc+DEF_0123456789"
LABEL = "<LLM_API_KEY>"
REDACT = {KEY: LABEL}


def _client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


class SecretQuoted(Exception):
    """A secret appeared in an error message or a log line. Not an ``AssertionError``, so
    an xfail that expects it cannot also swallow a failed positive control."""


def _assert_not_quoted(secret: str, text: str) -> None:
    if secret in text:
        raise SecretQuoted(f"{secret!r} is quoted in {text!r}")


# --- secrets in error messages and logs ----------------------------------------------


async def test_a_non_utf8_answer_never_quotes_the_redacted_key() -> None:
    utf8_error = json.dumps({"error": f"invalid key {KEY}"}).encode()
    not_utf8 = b'{"echo": "\xff ' + KEY.encode() + b'"}'

    def handler(req: httpx.Request) -> httpx.Response:
        body = {"/utf8": utf8_error, "/latin": not_utf8}.get(req.url.path, b'{"ok": 1}')
        status = 401 if req.url.path == "/utf8" else 200
        # No charset: the body is read as JSON bytes, as an OpenAI-style endpoint sends it.
        return httpx.Response(status, content=body, headers={"content-type": "application/json"})

    async with _client(handler) as c:
        # Positive control: a well-formed answer parses, and a UTF-8 error answer that
        # echoes the key is quoted with the key replaced by its label.
        assert await _http.request_json(
            c, "POST", "http://llm.test/ok", service="llm", expect=dict, redact=REDACT
        ) == {"ok": 1}
        with pytest.raises(UpstreamUnavailableError) as utf8:
            await _http.request_json(
                c, "POST", "http://llm.test/utf8", service="llm", expect=dict, redact=REDACT
            )
        assert str(utf8.value) == (
            f'[UpstreamUnavailableError] llm → HTTP 401: {{"error": "invalid key {LABEL}"}}'
        )

        with pytest.raises(UpstreamUnavailableError) as latin:
            await _http.request_json(
                c,
                "POST",
                "http://llm.test/latin",
                service="llm",
                expect=dict,
                redact=REDACT,
                max_retries=1,
            )
    message = str(latin.value)
    assert message.startswith(
        "[UpstreamUnavailableError] llm returned an unparseable 200 body after 1 tries: "
    )
    _assert_not_quoted(KEY, message)  # the bug: the raw body, key included, is in it


async def test_llm_never_logs_the_key_from_a_non_json_message(monkeypatch, caplog) -> None:
    monkeypatch.setenv("LLM_API_BASE", "http://llm.test/v1")
    monkeypatch.setenv("LLM_API_KEY", KEY)
    content = {"q1": '{"keyword_core": "soil"}', "q2": f"Sorry, key {KEY} is not allowed"}
    sent_auth: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        sent_auth.append(req.headers["authorization"])
        user = json.loads(req.content)["messages"][1]["content"]
        return httpx.Response(200, json={"choices": [{"message": {"content": content[user]}}]})

    caplog.set_level(logging.WARNING, logger="data_aggregator_mcp.llm")
    async with _client(handler) as c:
        # Positive control: the key goes out as the bearer token and a JSON answer is read.
        assert await llm.complete_json(c, system="s", user="q1") == (
            {"keyword_core": "soil"},
            None,
        )
        assert sent_auth == [f"Bearer {KEY}"]
        assert caplog.records == []
        data, why = await llm.complete_json(c, system="s", user="q2")
    assert data is None
    # router puts this reason into the search result's errors, so the caller reads it.
    assert why is not None and why.startswith("the message content is not a JSON object: ")
    [record] = caplog.records
    assert record.getMessage() == f"query understanding skipped: {why}"
    _assert_not_quoted(KEY, why)  # the bug: the echoed key is returned and logged verbatim


async def test_llm_never_logs_the_key_from_a_message_that_is_not_text(monkeypatch, caplog) -> None:
    monkeypatch.setenv("LLM_API_BASE", "http://llm.test/v1")
    monkeypatch.setenv("LLM_API_KEY", KEY)
    content = {"q1": '{"keyword_core": "soil"}', "q2": ["Sorry, key", KEY]}

    def handler(req: httpx.Request) -> httpx.Response:
        user = json.loads(req.content)["messages"][1]["content"]
        return httpx.Response(200, json={"choices": [{"message": {"content": content[user]}}]})

    caplog.set_level(logging.WARNING, logger="data_aggregator_mcp.llm")
    async with _client(handler) as c:
        # Positive control: a JSON answer is read and nothing is logged.
        assert await llm.complete_json(c, system="s", user="q1") == (
            {"keyword_core": "soil"},
            None,
        )
        assert caplog.records == []
        data, why = await llm.complete_json(c, system="s", user="q2")
    assert data is None
    assert why == f"the message content is not text: ['Sorry, key', '{LABEL}']"
    [record] = caplog.records
    assert record.getMessage() == f"query understanding skipped: {why}"
    _assert_not_quoted(KEY, why)


@pytest.mark.xfail(
    strict=True,
    raises=SecretQuoted,
    reason="_http.excerpt redacts the key's literal spelling only, so an error body that "
    'JSON-escapes "/" (as PHP and MassIVE do) quotes the key as sk-live\\/abc...',
)
async def test_an_error_echoing_the_key_json_escaped_is_redacted() -> None:
    plain = json.dumps({"error": f"bad key {KEY}"})
    escaped = plain.replace("/", "\\/")
    assert escaped != plain  # the key holds a "/", so the two spellings differ

    def handler(req: httpx.Request) -> httpx.Response:
        body = escaped if req.url.path == "/escaped" else plain
        return httpx.Response(401, text=body)

    async with _client(handler) as c:
        # Positive control: the key's own spelling is replaced by the label.
        with pytest.raises(UpstreamUnavailableError) as ok:
            await _http.request_json(
                c, "POST", "http://llm.test/plain", service="llm", expect=dict, redact=REDACT
            )
        assert str(ok.value) == (
            f'[UpstreamUnavailableError] llm → HTTP 401: {{"error": "bad key {LABEL}"}}'
        )
        with pytest.raises(UpstreamUnavailableError) as esc:
            await _http.request_json(
                c, "POST", "http://llm.test/escaped", service="llm", expect=dict, redact=REDACT
            )
    assert str(esc.value).startswith("[UpstreamUnavailableError] llm → HTTP 401: ")
    _assert_not_quoted(KEY.replace("/", "\\/"), str(esc.value))  # the bug: escaped key


async def test_ncbi_error_answer_echoing_the_api_key_does_not_quote_it(monkeypatch) -> None:
    monkeypatch.setenv("NCBI_API_KEY", KEY)
    sent_keys: list[str | None] = []

    def handler(req: httpx.Request) -> httpx.Response:
        sent_keys.append(req.url.params.get("api_key"))
        if req.url.params["term"] == "ok":
            body = {"esearchresult": {"count": "1", "idlist": ["123"]}}
            return httpx.Response(200, json=body)
        body = {"error": "API key invalid", "api-key": KEY, "type": "invalid"}
        return httpx.Response(400, json=body)

    async with _client(handler) as c:
        # Positive control: the key is sent as api_key and a good answer is read.
        assert await _eutils.esearch(c, "pubmed", "ok", retmax=1) == (1, ["123"])
        with pytest.raises(UpstreamUnavailableError) as exc:
            await _eutils.esearch(c, "pubmed", "bad", retmax=1)
    assert sent_keys == [KEY, KEY]
    assert str(exc.value).startswith(
        "[UpstreamUnavailableError] NCBI esearch (pubmed) → HTTP 400: "
    )
    _assert_not_quoted(KEY, str(exc.value))  # the bug: the echoed key is in the error


async def test_a_transport_failure_never_names_the_url_holding_the_ncbi_key(monkeypatch) -> None:
    """Real socket: NCBI_API_KEY travels in the query string, so an error that quoted the
    request URL would carry it. A refused connection must report the failure without
    the URL."""
    monkeypatch.setenv("NCBI_API_KEY", KEY)
    # Bound for the whole test and never listening: Linux refuses a connection to it, and
    # no other process can take the port meanwhile, as one could after a close.
    refuser = socket.socket()
    refuser.bind(("127.0.0.1", 0))
    port = refuser.getsockname()[1]
    sent: list[str] = []

    async def record(req: httpx.Request) -> None:
        sent.append(str(req.url))

    # trust_env=False: the request must reach the refusing port, not a proxy from the env.
    with refuser:
        async with httpx.AsyncClient(trust_env=False, event_hooks={"request": [record]}) as c:
            with pytest.raises(UpstreamUnavailableError) as exc:
                await _http.request_json(
                    c,
                    "GET",
                    f"http://127.0.0.1:{port}/esearch.fcgi",
                    service="NCBI esearch (pubmed)",
                    params={"term": "x", **_eutils._common_params(_eutils._api_key())},
                    expect=dict,
                    max_retries=1,
                )
    # Positive control: the key really was in the URL that was attempted.
    assert len(sent) == 1 and f"api_key={KEY.replace('/', '%2F').replace('+', '%2B')}" in sent[0]
    assert exc.value.down is True
    assert str(exc.value).startswith(
        "[UpstreamUnavailableError] NCBI esearch (pubmed) unreachable after 1 tries: ConnectError("
    )
    assert KEY not in str(exc.value) and "api_key" not in str(exc.value)


# --- untrusted cursor deserialization ------------------------------------------------


def _token(state: object) -> str:
    return base64.urlsafe_b64encode(json.dumps(state).encode()).decode()


@pytest.mark.xfail(
    strict=True,
    raises=pytest.fail.Exception,
    reason="_cursor.decode accepts any positive size, so a crafted cursor bypasses the "
    "search tool's 1..50 size schema (tool_specs.SEARCH_MAX_SIZE) that no search can exceed",
)
def test_a_cursor_cannot_carry_a_page_size_no_search_can_mint() -> None:
    from data_aggregator_mcp.tool_specs import SEARCH_MAX_SIZE

    assert SEARCH_MAX_SIZE == 50
    # Positive control: the largest size a search can mint round-trips.
    ok = _cursor.decode(_cursor.encode({"q": "rna", "size": 50, "offsets": {"zenodo": 50}}))
    assert ok == {"q": "rna", "size": 50, "offsets": {"zenodo": 50}}
    with pytest.raises(ValidationError, match="'size'"):
        _cursor.decode(_token({"q": "rna", "size": 1_000_000, "offsets": {"zenodo": 50}}))


def test_a_deeply_nested_cursor_is_refused_as_corrupt_not_a_recursion_crash() -> None:
    """Whether the json module can parse 100,000 levels depends on the host: on 3.11-3.13
    it raises RecursionError, and on 3.14, whose recursion check measures the C stack, it
    raises with an 8 MiB stack and parses with a 64 MiB one (CI's runner). Either way the
    cursor must be refused as corrupt, never escape as a bare RecursionError."""
    ok = _cursor.decode(_token({"q": "rna", "size": 3, "offsets": {}}))
    assert ok == {"q": "rna", "size": 3, "offsets": {}}
    depth = 100_000
    deep = base64.urlsafe_b64encode(b"[" * depth + b"]" * depth).decode()
    with pytest.raises(ValidationError) as exc:
        _cursor.decode(deep)
    assert str(exc.value).startswith("[ValidationError] invalid or corrupt cursor: ")


def test_a_cursor_that_is_json_but_not_an_object_is_refused() -> None:
    for state in (["q", "size", "offsets"], "q", 3, None):
        with pytest.raises(ValidationError) as exc:
            _cursor.decode(_token(state))
        assert str(exc.value) == (
            "[ValidationError] invalid or corrupt cursor: missing required fields"
        )
    assert _cursor.decode(_token({"q": "", "size": 1, "offsets": {}}))["size"] == 1


# --- archive extraction on a real filesystem -----------------------------------------


def _zip(path: Path, members: list[tuple[zipfile.ZipInfo | str, bytes]]) -> Path:
    with zipfile.ZipFile(path, "w") as zf:
        for info, data in members:
            zf.writestr(info, data)
    return path


def test_a_member_through_a_symlinked_dir_in_dest_is_refused(tmp_path: Path) -> None:
    """A link already inside the extraction dir must not carry a member outside it:
    the containment check has to follow it, not only compare the member's text."""
    outside = tmp_path / "outside"
    outside.mkdir()
    dest = tmp_path / "dest"
    dest.mkdir()
    (dest / "link").symlink_to(outside, target_is_directory=True)

    good = _zip(tmp_path / "good.zip", [("ok.txt", b"fine")])
    assert archive.extract_archive(good, dest, max_bytes=1000) == [dest.resolve() / "ok.txt"]
    assert (dest / "ok.txt").read_bytes() == b"fine"

    bad = _zip(tmp_path / "bad.zip", [("new.txt", b"a"), ("link/evil.txt", b"pwned")])
    with pytest.raises(UpstreamUnavailableError) as exc:
        archive.extract_archive(bad, dest, max_bytes=1000)
    assert str(exc.value) == (
        "[UpstreamUnavailableError] archive member 'link/evil.txt' escapes the extraction "
        "dir — refusing"
    )
    assert list(outside.iterdir()) == []
    assert sorted(p.name for p in dest.iterdir()) == ["link", "ok.txt"]  # new.txt cleaned up


def test_a_zip_symlink_entry_is_written_as_a_plain_file_never_a_link(tmp_path: Path) -> None:
    link = zipfile.ZipInfo("passwd")
    link.create_system = 3  # unix, so the mode bits below are honoured by unix tools
    link.external_attr = (stat.S_IFLNK | 0o777) << 16
    src = _zip(tmp_path / "a.zip", [(link, b"/etc/passwd"), ("data.csv", b"a,b\n1,2\n")])
    dest = tmp_path / "out"
    written = archive.extract_archive(src, dest, max_bytes=1000)
    root = dest.resolve()
    assert written == [root / "passwd", root / "data.csv"]
    assert (root / "data.csv").read_bytes() == b"a,b\n1,2\n"
    assert not (root / "passwd").is_symlink()
    assert (root / "passwd").read_bytes() == b"/etc/passwd"  # the link text, as data


def test_tar_device_and_fifo_members_are_skipped_and_regular_files_kept(tmp_path: Path) -> None:
    src = tmp_path / "a.tar"
    with tarfile.open(src, "w") as tf:
        for name, kind in (("fifo", tarfile.FIFOTYPE), ("tty", tarfile.CHRTYPE)):
            info = tarfile.TarInfo(name)
            info.type = kind
            tf.addfile(info)
        data = tarfile.TarInfo("data.txt")
        data.size = 5
        tf.addfile(data, io.BytesIO(b"hello"))
    dest = tmp_path / "out"
    written = archive.extract_archive(src, dest, max_bytes=1000)
    assert written == [dest.resolve() / "data.txt"]
    assert (dest / "data.txt").read_bytes() == b"hello"
    assert sorted(p.name for p in dest.iterdir()) == ["data.txt"]


# --- fetch target directory ----------------------------------------------------------


def _resource(rid: str) -> DataResource:
    return DataResource(id=rid, source="zenodo", kind="dataset", title="t")


def test_a_record_id_cannot_place_the_fetch_dir_outside_dest(tmp_path: Path) -> None:
    base = tmp_path / "cache"
    assert fetch._target_dir(_resource("zenodo:123"), str(base)) == base / "zenodo" / "123"
    for rid in ("zenodo:../../../etc", "zenodo:..", "osf:a/../../b", "zenodo:....//x"):
        target = fetch._target_dir(_resource(rid), str(base))
        assert target.resolve().is_relative_to(base.resolve()), rid
        assert ".." not in target.parts, rid
    assert fetch._target_dir(_resource("zenodo:../../../etc"), str(base)) == (
        base / "zenodo" / "_" / "_" / "_" / "etc"
    )


# --- egress guard against the real resolver ------------------------------------------


@pytest.mark.parametrize("host", ["2130706433", "0x7f000001", "127.1", "017700000001"])
async def test_shorthand_loopback_literals_are_refused_by_the_real_resolver(
    monkeypatch, host: str
) -> None:
    """inet_aton shorthands (decimal, hex, octal, two-part) reach 127.0.0.1 through
    getaddrinfo. Numeric, so no DNS query leaves the machine."""
    monkeypatch.delenv(egress.ALLOW_PRIVATE_ENV, raising=False)
    egress._clear_cache()
    url = f"http://{host}/latest/meta-data"
    # Positive control: a public literal passes the same guard.
    assert await egress.assert_public_url("http://8.8.8.8/x", what="fetch a.csv") is None
    with pytest.raises(ValidationError) as exc:
        await egress.assert_public_url(url, what="fetch a.csv")
    assert str(exc.value).startswith(
        f"[ValidationError] fetch a.csv: {host!r} resolves to the non-public address "
        f"127.0.0.1; refusing to fetch {url}."
    )
    # The per-hop hook judges the URL httpx actually built, which keeps the shorthand.
    with pytest.raises(ValidationError, match="non-public address 127.0.0.1"):
        await egress.enforce_on_request(httpx.Request("GET", url))
    assert await egress.enforce_on_request(httpx.Request("GET", "http://8.8.8.8/x")) is None
