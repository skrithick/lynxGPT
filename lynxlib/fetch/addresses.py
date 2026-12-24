"""Which network addresses may be reached: the public ones, and hosts an operator names."""

from __future__ import annotations

import asyncio
import socket
from collections.abc import Iterable
from ipaddress import IPv4Address, IPv6Address, ip_address, ip_network

from lynxlib.fetch.urls import is_allowed_host

_CARRIER_NAT = ip_network("100.64.0.0/10")
_NAT64 = ip_network("64:ff9b::/96")  # an IPv4 address in the last 32 bits
_LOCAL_NAT64 = ip_network("64:ff9b:1::/48")
# Public by its range, but a cloud's own: Azure answers at it from inside a machine.
_HOST_SERVICES = frozenset({IPv4Address("168.63.129.16")})


def is_public(address: str) -> bool:
    """True for an address of the public internet, also in its IPv6 spellings of IPv4."""
    try:
        ip: IPv4Address | IPv6Address = ip_address(address)
    except ValueError:
        return False
    if isinstance(ip, IPv6Address):
        if ip in _LOCAL_NAT64 or ip.is_site_local or ip.scope_id:
            return False
        if ip in _NAT64:
            ip = IPv4Address(int(ip) & 0xFFFFFFFF)
        else:
            ip = ip.ipv4_mapped or ip.sixtofour or ip
    if ip.is_multicast or ip.is_reserved or ip in _CARRIER_NAT or ip in _HOST_SERVICES:
        return False
    return ip.is_global


def _name(host: str) -> str:
    return host.lower().rstrip(".")


def permitted(host: str, address: str, private_hosts: Iterable[str]) -> bool:
    """Whether `host` may be reached at `address`. `private_hosts` are exact host names."""
    return is_public(address) or _name(host) in {_name(h) for h in private_hosts}


def in_domains(host: str, domains: Iterable[str]) -> bool:
    """`is_allowed_host` for a bare host name or address."""
    return is_allowed_host(f"//[{host}]" if ":" in host else host, domains)


async def resolve(host: str, port: int) -> list[str]:
    """The host's addresses, public or not, IPv4 first; none when it does not resolve."""
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        return []
    found = dict.fromkeys(str(info[4][0]) for info in infos)
    return sorted(found, key=lambda a: ":" in a)
