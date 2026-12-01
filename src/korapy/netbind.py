"""Socket-family helpers shared by the loopback servers.

One copy of the bind-to-family rule, used by the dashboard API and the
hub alike, plus the loopback Host rule both servers enforce on
loopback binds: a DNS rebinding page reaches the loopback socket
with the attacker's Host, so only an exact loopback Host may pass.
Standard library only.
"""

import ipaddress
import socket


def server_family(bind: str) -> socket.AddressFamily:
    """The socket family for a bind: IPv6 for IPv6 literals, else IPv4.

    Names stay on IPv4: they resolve at bind time, and the default family
    keeps today's behavior for them.
    """
    try:
        address = ipaddress.ip_address(str(bind or ""))
    except ValueError:
        return socket.AF_INET
    return socket.AF_INET6 if address.version == 6 else socket.AF_INET


def is_loopback(bind: str) -> bool:
    """Whether `bind` stays on this host: a loopback literal or `localhost`.

    Any other name reads as remote: without resolving it (no DNS from this
    check) privacy cannot be proved, so it takes the token rules.
    `localhost` matches in any case: DNS names are case-insensitive,
    and a stricter read would demand `--allow-remote` for a loopback bind.
    """
    if str(bind or "").lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(str(bind or "")).is_loopback
    except ValueError:
        return False


def split_host(value: str) -> str | None:
    """The hostname part of a Host header value, or None when malformed.

    Handles `host`, `host:port`, `[v6]` and `[v6]:port`. Anything else
    (an unterminated bracket, a bare port, a bare multi-colon literal)
    fails closed, except a bare IPv6 literal without brackets, which
    some clients send and which parses unambiguously.
    """
    text = value.strip()
    if not text:
        return None
    if text.startswith("["):
        end = text.find("]")
        if end == -1:
            return None
        rest = text[end + 1 :]
        if rest and (not rest.startswith(":") or not rest[1:].isdigit()):
            return None
        return text[1:end] or None
    if text.count(":") > 1:
        try:
            ipaddress.ip_address(text)
        except ValueError:
            return None
        return text
    name, sep, port = text.rpartition(":")
    if sep:
        if not port.isdigit():
            return None
        return name or None
    return text


def is_loopback_host(value: str | None) -> bool:
    """Whether an HTTP Host header value names the loopback interface.

    Exactly `127.0.0.1`, `localhost` (any case), or `::1`, with any
    port or none: that is what a browser on the host sends. A missing
    or malformed Host fails closed, and so does any other name,
    including one that merely contains a loopback literal (such as a
    rebinding domain ending in one).
    """
    if value is None:
        return False
    name = split_host(str(value))
    if name is None:
        return False
    name = name.strip().lower()
    return name in ("127.0.0.1", "localhost", "::1")
