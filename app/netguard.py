"""No outbound connection to an address that is not public.

This service fetches URLs that strangers name: a submission, an audit, an entry in a
crawled registry. A check on the submitted text is not enough on its own, because an
address can be written many ways, a public name can resolve to a private address, and a
public server can redirect to one. So the rule lives where the connection is opened:
resolve once, refuse if any address is not public, connect to the address that was
checked. That also closes DNS rebinding, since the name is never resolved a second time.

Calls to our own services say so: `with netguard.trusted(): await client.post(...)`.
"""
from __future__ import annotations

import asyncio
import contextlib
import contextvars
import ipaddress
import socket
import time

import httpcore
from httpcore._backends import auto

_trusted: contextvars.ContextVar[bool] = contextvars.ContextVar("netguard_trusted", default=False)
_orig = auto.AutoBackend.connect_tcp
MAX_TRIES = 3


@contextlib.contextmanager
def trusted():
    """Connections opened inside this block may reach an internal address."""
    tok = _trusted.set(True)
    try:
        yield
    finally:
        _trusted.reset(tok)


def is_public(ip: str) -> bool:
    """True only for an address on the public internet, in any notation or wrapper."""
    try:
        a = ipaddress.ip_address(str(ip).split("%")[0])
    except ValueError:
        return False
    if isinstance(a, ipaddress.IPv6Address):
        inner = a.ipv4_mapped or a.sixtofour
        if inner is None and a in ipaddress.ip_network("64:ff9b::/96"):
            inner = ipaddress.IPv4Address(int(a) & 0xFFFFFFFF)
        if inner is not None:
            a = inner
    return bool(a.is_global and not (a.is_multicast or a.is_loopback or a.is_link_local
                                     or a.is_private or a.is_reserved or a.is_unspecified))


async def _guarded(self, host, port, timeout=None, local_address=None, socket_options=None):
    if _trusted.get():
        return await _orig(self, host, port, timeout=timeout, local_address=local_address,
                           socket_options=socket_options)
    t0 = time.monotonic()
    left = lambda: None if timeout is None else max(0.05, timeout - (time.monotonic() - t0))
    try:
        infos = await asyncio.wait_for(
            asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM), left())
    except asyncio.TimeoutError as e:
        raise httpcore.ConnectTimeout("name lookup timed out") from e
    except OSError as e:
        raise httpcore.ConnectError(str(e)) from e
    ips = list(dict.fromkeys(i[4][0] for i in infos))
    if not ips or not all(is_public(i) for i in ips):
        raise httpcore.ConnectError("refused: not a public address")
    ips.sort(key=lambda i: ":" in i)          # IPv4 first
    err: Exception | None = None
    for ip in ips[:MAX_TRIES]:
        try:
            return await _orig(self, ip, port, timeout=left(), local_address=local_address,
                               socket_options=socket_options)
        except (httpcore.ConnectError, httpcore.ConnectTimeout) as e:
            err = e
            if timeout is not None and time.monotonic() - t0 >= timeout:
                break
    raise err or httpcore.ConnectError("no address answered")


def install() -> None:
    auto.AutoBackend.connect_tcp = _guarded
