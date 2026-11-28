"""Network-target validation shared by Web Push registration and delivery."""

from __future__ import annotations

import ipaddress
import socket
from urllib.parse import urlsplit


def public_https_endpoint(endpoint: str) -> bool:
    """Return True only for an https URL whose every address is public.

    Literal IP checks are not enough: an attacker can register
    ``https://127.0.0.1.nip.io/...`` and have the push worker resolve it to
    loopback later. This resolves the host at validation and again before a
    send, and refuses private, loopback, link-local, multicast, reserved and
    unspecified addresses.
    """
    try:
        parsed = urlsplit(str(endpoint or ""))
        host = (parsed.hostname or "").lower()
    except ValueError:
        return False
    if (
        parsed.scheme != "https"
        or not host
        or parsed.username
        or parsed.password
        or parsed.fragment
        or host in {"localhost", "localhost.localdomain"}
        or host.endswith(".local")
    ):
        return False
    try:
        infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except (socket.gaierror, UnicodeError, OSError):
        return False
    addresses = []
    for info in infos:
        raw = info[4][0]
        try:
            address = ipaddress.ip_address(raw)
        except ValueError:
            return False
        addresses.append(address)
    if not addresses:
        return False
    return not any(
        address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_multicast
        or address.is_reserved
        or address.is_unspecified
        for address in addresses
    )
