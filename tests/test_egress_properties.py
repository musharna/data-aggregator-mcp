"""Property-based tests of the egress guard's invariants (Hypothesis).

`test_egress.py` and `test_egress_observed.py` pin chosen examples; this file states what
must hold for every input:

- the verdict on a name is the conjunction of the verdicts on its addresses, whatever
  their order or repetition, and an IPv4-mapped address is judged as the IPv4 it carries;
- every address in a documented non-public block is refused and every address in a
  block routed on the public internet is allowed (the oracle is the RFC table below,
  not the guard's own ``_is_public``);
- the approval cache behaves like a model of it: one lookup per host per window, a
  refusal never remembered, a lapsed approval gone after the next one is recorded;
- any string at all is either passed or refused with the guard's own ``ValidationError``
  naming the file and the URL, never a bare stdlib error;
- the request hook resolves exactly the host httpx will connect to;
- an operator's mark passes its own origin and nothing else.

No network. Resolver answers are either stubbed or come from the real ``getaddrinfo`` with
``AI_NUMERICHOST``, which runs the stdlib's real IDNA encoding of the name and answers
literals, but never sends a DNS query. Deterministic (``derandomize=True``, no example
database), like `test_fuzz_properties.py`.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from collections.abc import Callable, Coroutine, Iterable
from typing import Any

import httpx
import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from data_aggregator_mcp import egress
from data_aggregator_mcp.errors import ValidationError

_PROPS = settings(
    max_examples=200,
    derandomize=True,
    database=None,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)

#: Blocks no request of ours may reach, from the IANA special-purpose registries. Each
#: is wholly non-global; 192.0.0.0/24 is left out because IANA marks two of its /32s
#: (192.0.0.9, 192.0.0.10) globally reachable.
_NON_PUBLIC_V4 = [
    "0.0.0.0/8",  # "this network"
    "10.0.0.0/8",  # RFC 1918
    "100.64.0.0/10",  # RFC 6598 shared space: carrier NAT, Tailscale
    "127.0.0.0/8",  # loopback
    "169.254.0.0/16",  # link-local, the cloud metadata service
    "172.16.0.0/12",  # RFC 1918
    "192.0.2.0/24",  # TEST-NET-1
    "192.168.0.0/16",  # RFC 1918
    "198.18.0.0/15",  # benchmarking
    "198.51.100.0/24",  # TEST-NET-2
    "203.0.113.0/24",  # TEST-NET-3
    "224.0.0.0/4",  # multicast
    "240.0.0.0/4",  # reserved, and the limited broadcast address
]
_NON_PUBLIC_V6 = [
    "::/96",  # IPv4-compatible (deprecated): ::127.0.0.1
    "::1/128",  # loopback
    "64:ff9b::/96",  # NAT64: 64:ff9b::7f00:1 carries 127.0.0.1
    "100::/64",  # discard-only
    "2001:db8::/32",  # documentation
    "fc00::/7",  # unique-local, fd00:ec2::254 among them
    "fe80::/10",  # link-local
    "ff00::/8",  # multicast
]
#: Blocks allocated to operators and routed on the public internet.
_PUBLIC_V4 = ["1.0.0.0/8", "8.0.0.0/8", "93.184.0.0/16"]
_PUBLIC_V6 = ["2001:4860::/32", "2a00:1450::/32", "2606:4700::/32"]


def _address_in(blocks: Iterable[str]) -> st.SearchStrategy[str]:
    nets = [ipaddress.ip_network(b) for b in blocks]

    def pick(net: ipaddress.IPv4Network | ipaddress.IPv6Network) -> st.SearchStrategy[str]:
        return st.integers(0, net.num_addresses - 1).map(lambda i: str(net[i]))

    return st.sampled_from(nets).flatmap(pick)


def _mapped(v4: str) -> str:
    return f"::ffff:{v4}"


_non_public = st.one_of(
    _address_in(_NON_PUBLIC_V4),
    _address_in(_NON_PUBLIC_V6),
    _address_in(_NON_PUBLIC_V4).map(_mapped),
)
_public = st.one_of(
    _address_in(_PUBLIC_V4),
    _address_in(_PUBLIC_V6),
    _address_in(_PUBLIC_V4).map(_mapped),
)


@pytest.fixture
def guard_on(monkeypatch):
    """Turn the guard on (conftest turns it off). Each example clears the cache itself."""
    monkeypatch.delenv(egress.ALLOW_PRIVATE_ENV, raising=False)
    egress._clear_cache()
    yield
    egress._clear_cache()


Resolver = Callable[..., Coroutine[Any, Any, list[tuple]]]


def _run(coro_fn: Callable[[], Coroutine[Any, Any, Any]], resolver: Resolver | None = None) -> Any:
    """Run one check on a fresh loop, its ``getaddrinfo`` replaced by *resolver*."""
    with asyncio.Runner() as runner:
        loop = runner.get_loop()
        if resolver is not None:
            loop.getaddrinfo = resolver  # type: ignore[method-assign]
        return runner.run(coro_fn())


def _answering(addresses: list[str], seen: list[str] | None = None) -> Resolver:
    async def resolve(host, port, **kwargs):
        if seen is not None:
            seen.append(host)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, 0)) for a in addresses]

    return resolve


def _numeric_only(seen: list[str] | None = None) -> Resolver:
    """The real resolver, refusing to query: literals answer, names raise ``gaierror``
    without a packet sent. The host still goes through the stdlib's IDNA encoding."""

    async def resolve(host, port, **kwargs):
        if seen is not None:
            seen.append(host)
        flags = kwargs.pop("flags", 0) | socket.AI_NUMERICHOST
        return await asyncio.to_thread(socket.getaddrinfo, host, port, flags=flags, **kwargs)

    return resolve


def _verdict(addresses: list[str]) -> bool:
    """True when the guard allows a name answering with *addresses*."""
    egress._clear_cache()
    try:
        _run(
            lambda: egress.assert_public_url("http://name.example/a.csv", what="probe"),
            _answering(addresses),
        )
    except ValidationError as exc:
        assert "non-public address" in str(exc)
        return False
    return True


# --- the verdict ------------------------------------------------------------------------


@_PROPS
@given(addr=_non_public)
@example(addr="169.254.169.254")
@example(addr="::ffff:127.0.0.1")
@example(addr="64:ff9b::7f00:1")
def test_every_documented_non_public_address_is_refused(guard_on, addr: str) -> None:
    assert not _verdict([addr]), addr
    # positive control on the same path
    assert _verdict(["8.8.8.8"])


@_PROPS
@given(addr=_public)
@example(addr="::ffff:8.8.8.8")
def test_every_address_in_a_public_block_is_allowed(guard_on, addr: str) -> None:
    assert _verdict([addr]), addr
    # negative control on the same path
    assert not _verdict(["127.0.0.1"])


@_PROPS
@given(
    addrs=st.lists(st.one_of(_public, _non_public), min_size=1, max_size=6),
    data=st.data(),
)
def test_a_name_is_allowed_only_if_every_address_is(guard_on, addrs: list[str], data) -> None:
    """ANY non-public answer refuses the name, wherever it sits in the answer and however
    often the public ones repeat."""
    singles = [_verdict([a]) for a in addrs]
    assert _verdict(addrs) == all(singles)
    shuffled = data.draw(st.permutations(addrs + addrs))
    assert _verdict(list(shuffled)) == all(singles)


@_PROPS
@given(v4=st.ip_addresses(v=4).map(str))
@example(v4="100.64.0.1")
@example(v4="127.0.0.1")
@example(v4="8.8.8.8")
def test_an_ipv4_mapped_address_is_judged_as_the_ipv4_it_carries(guard_on, v4: str) -> None:
    assert _verdict([_mapped(v4)]) == _verdict([v4]), v4


# --- the approval cache, against a model -------------------------------------------------

_step = st.tuples(
    st.sampled_from(["a.example", "b.example", "c.example"]),
    st.booleans(),  # does the resolver answer public right now
    st.sampled_from([0.0, 1.0, 29.999, 30.0, 45.0]),  # seconds since the previous step
)


@_PROPS
@given(steps=st.lists(_step, max_size=25))
def test_the_approval_cache_matches_its_model(guard_on, steps) -> None:
    """One lookup per host per window; a refusal is never remembered; once a host's
    approval lapses it is gone from the cache by the next approval of any host, so the
    cache holds only live approvals and cannot grow with the hosts it has seen."""
    egress._clear_cache()
    ttl = egress._APPROVAL_TTL_S
    clock = 1000.0
    model: dict[str, float] = {}
    answer: list[str] = []
    lookups: list[str] = []

    async def resolve(host, port, **kwargs):
        lookups.append(host)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, 0)) for a in answer]

    with asyncio.Runner() as runner:
        loop = runner.get_loop()
        loop.getaddrinfo = resolve  # type: ignore[method-assign]
        loop.time = lambda: clock  # type: ignore[method-assign]
        for host, public, advance in steps:
            clock += advance
            answer[:] = ["8.8.8.8"] if public else ["8.8.8.8", "10.0.0.1"]
            before = len(lookups)
            cached = host in model and clock - model[host] < ttl
            refused = False
            try:
                runner.run(egress.assert_public_url(f"https://{host}/f", what="probe"))
            except ValidationError:
                refused = True
            assert len(lookups) - before == (0 if cached else 1), (host, clock, model)
            assert refused == (not cached and not public)
            if not cached and public:
                model[host] = clock
                model = {h: at for h, at in model.items() if clock - at < ttl}
            assert egress._approved == model


# --- any string --------------------------------------------------------------------------

_url_chars = st.sampled_from(
    list("ab1.:@/\\?#[]% -_~") + ["%25", "::1", "127.0.0.1", "ß", "。", "０", "​", "\x00"]
)
_url_text = st.one_of(
    st.text(max_size=40),
    st.lists(_url_chars, max_size=12).map(lambda xs: "http://" + "".join(xs)),
    st.lists(_url_chars, max_size=12).map(lambda xs: "https://" + "".join(xs) + "/f.csv"),
)


@_PROPS
@given(url=_url_text, what=st.text(min_size=1, max_size=12))
@example(url="http://[::1/a.csv", what="fetch data.csv")
@example(url="http://h:99999/", what="fetch data.csv")
@example(url="http://a..b/", what="fetch data.csv")
@example(url="http://\ud800/", what="fetch data.csv")
@example(url="http://a\x00b/", what="fetch data.csv")
@example(url="http:///a.csv", what="fetch data.csv")
def test_any_string_is_passed_or_refused_with_the_guards_own_error(guard_on, url, what) -> None:
    """Record URLs are uploader-controlled, so the guard's input is any string. A refusal
    is always this module's ``ValidationError``, naming the file and the URL; a bare
    ``ValueError`` or ``UnicodeError`` names neither (issue #85 and its sequels)."""
    egress._clear_cache()
    try:
        _run(lambda: egress.assert_public_url(url, what=what), _numeric_only())
    except ValidationError as exc:
        msg = str(exc)
        assert msg.startswith(f"[ValidationError] {what}: "), msg
        assert f"refusing to fetch {url}" in msg, msg
    try:
        egress.split_url(url, what=what)
    except ValidationError as exc:
        assert str(exc).startswith(f"[ValidationError] {what}: malformed URL (")
        assert str(exc).endswith(f"); refusing to fetch {url}")
    # positive control on the same path
    _run(lambda: egress.assert_public_url("http://8.8.8.8/a.csv", what=what), _numeric_only())


# --- the request hook --------------------------------------------------------------------

_host_chars = st.sampled_from(
    list("ab1.-@:%[]\\") + ["127.0.0.1", "8.8.8.8", "::1", "%40", "ß", "bücher", "。", "０"]
)


@_PROPS
@given(
    netloc=st.lists(_host_chars, min_size=1, max_size=10).map("".join),
    rest=st.sampled_from(["", "/", "/a.csv", "/a?b=@127.0.0.1", "#@127.0.0.1"]),
)
@example(netloc="8.8.8.8\\@127.0.0.1", rest="/")
@example(netloc="8.8.8.8:80@127.0.0.1", rest="/")
@example(netloc="bücher.example", rest="/")
@example(netloc="127。0。0。1", rest="/")
def test_the_hook_resolves_the_host_httpx_connects_to(guard_on, netloc, rest) -> None:
    """The hook judges ``str(request.url)`` re-parsed by ``urlsplit``; httpx connects to
    ``request.url.raw_host``. If those two parsers ever disagreed about the host, the
    hook would vouch for one name while the connection went to another."""
    try:
        request = httpx.Request("GET", f"http://{netloc}{rest}")
    except (httpx.InvalidURL, httpx.UnsupportedProtocol):
        return  # httpx would never send it
    raw = request.url.raw_host.decode("ascii")
    if not raw:
        return  # no host: httpx refuses to send it
    egress._clear_cache()
    seen: list[str] = []
    try:
        _run(lambda: egress.enforce_on_request(request), _numeric_only(seen))
    except ValidationError as exc:
        if "malformed URL" in str(exc):
            return  # refused before resolving: stricter than httpx, never looser
    assert [h.lower() for h in seen] == [raw.strip("[]").lower()], (netloc, str(request.url))


_private_literal = st.sampled_from(["127.0.0.1", "[::1]", "10.1.2.3", "169.254.169.254"])
_port = st.one_of(st.none(), st.integers(1, 65535))


def _with_port(scheme: str, host: str, port: int | None) -> str:
    return f"{scheme}://{host}" + ("" if port is None else f":{port}")


@_PROPS
@given(
    scheme=st.sampled_from(["http", "https"]),
    host=_private_literal,
    port=_port,
    path=st.sampled_from(["/v1/chat/completions", "/v1/embeddings", "/", "/x?y=1"]),
)
def test_an_operator_mark_passes_its_own_origin_and_nothing_else(
    guard_on, scheme, host, port, path
) -> None:
    base = _with_port(scheme, host, port)
    mark = egress.operator_configured(base + "/v1")
    default = egress._DEFAULT_PORTS[scheme]
    effective = port or default

    def hook(url: str, extensions: dict | None) -> str | None:
        egress._clear_cache()
        request = httpx.Request("POST", url, extensions=extensions or {})
        try:
            _run(lambda: egress.enforce_on_request(request), _numeric_only())
        except ValidationError as exc:
            return str(exc)
        return None

    # Its own origin passes, the default port written or left out alike.
    assert hook(base + path, mark) is None
    assert hook(_with_port(scheme, host, effective) + path, mark) is None
    # The same URL without the mark is a record URL, and refused.
    assert "non-public address" in (hook(base + path, None) or "")
    # Another port, or the other scheme, on the same host is another origin: checked.
    other_port = effective % 65535 + 1
    assert "non-public address" in (hook(_with_port(scheme, host, other_port) + path, mark) or "")
    other_scheme = "https" if scheme == "http" else "http"
    assert "non-public address" in (
        hook(_with_port(other_scheme, host, effective) + path, mark) or ""
    )
