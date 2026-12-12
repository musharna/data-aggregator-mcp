"""Loaded by every Python process the competitor benchmark starts (PYTHONPATH points here).

Refuses any socket connection, and any name lookup, that is not to the loopback
interface, so a tool that ignores HTTPS_PROXY and dials an upstream directly fails with
BenchNetworkBlocked instead of reaching the network. The fake upstream is on 127.0.0.1.

A name in BENCH_FAKE_DNS (comma-separated: the hosts the fake upstream serves) resolves
to FAKE_PUBLIC_IP without a lookup. data-aggregator-mcp resolves a record URL's host
before fetching it, to refuse private addresses (egress.py); a fixed public answer
keeps that check running as it does in production. The address is never dialled: the
connection goes to the proxy, and a direct one to it is refused like any other.

C and Rust code that opens sockets itself (DuckDB, datahugger-ng's core) is not covered
by this file; for those the request log of the fake upstream is the evidence that they
went through it.
"""

from __future__ import annotations

import ipaddress
import os
import socket

BENCH_GUARD = True
FAKE_PUBLIC_IP = "151.101.0.1"  # a public unicast address; never connected to
_LOCAL_NAMES = {"localhost", "localhost.localdomain", ""}
_FAKE = {h.strip().lower() for h in os.environ.get("BENCH_FAKE_DNS", "").split(",") if h.strip()}


class BenchNetworkBlocked(OSError):
    pass


def _is_local(host: object) -> bool:
    if isinstance(host, bytes):
        host = host.decode()
    if not isinstance(host, str):
        return False
    if host in _LOCAL_NAMES:
        return True
    try:
        return ipaddress.ip_address(host.split("%")[0]).is_loopback
    except ValueError:
        return False


def _check(address: object) -> None:
    if isinstance(address, tuple) and address and not _is_local(address[0]):
        raise BenchNetworkBlocked(f"benchmark net guard: refused connection to {address!r}")


_connect = socket.socket.connect
_connect_ex = socket.socket.connect_ex
_getaddrinfo = socket.getaddrinfo


def _guarded_connect(self: socket.socket, address: object) -> None:
    if self.family in (socket.AF_INET, socket.AF_INET6):
        _check(address)
    return _connect(self, address)


def _guarded_connect_ex(self: socket.socket, address: object) -> int:
    if self.family in (socket.AF_INET, socket.AF_INET6):
        _check(address)
    return _connect_ex(self, address)


def _guarded_getaddrinfo(host, *args, **kwargs):  # type: ignore[no-untyped-def]
    name = host.decode() if isinstance(host, bytes) else host
    if isinstance(name, str) and name.lower() in _FAKE:
        return _getaddrinfo(FAKE_PUBLIC_IP, *args, **kwargs)  # a literal: no lookup made
    if host is not None and not _is_local(host):
        raise BenchNetworkBlocked(f"benchmark net guard: refused name lookup of {host!r}")
    return _getaddrinfo(host, *args, **kwargs)


socket.socket.connect = _guarded_connect  # type: ignore[method-assign]
socket.socket.connect_ex = _guarded_connect_ex  # type: ignore[method-assign]
socket.getaddrinfo = _guarded_getaddrinfo
