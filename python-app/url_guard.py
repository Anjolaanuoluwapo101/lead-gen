"""Refuse to fetch a URL that points inside the server's own network.

WHY THIS EXISTS

`/email` takes a URL from the request and fetches it. Without a check, the URL
can name the machine itself (127.0.0.1), a private address (10.x, 192.168.x),
or the cloud metadata service (169.254.169.254), and the response goes back to
the caller. The same fetcher also follows redirects, so a public page can send
the server on to a private address.

WHAT IT CHECKS

  * the scheme is http or https
  * the host resolves, and EVERY address it resolves to is globally routable
    (`ipaddress.ip_address(...).is_global`). Loopback, private, link-local,
    multicast and reserved addresses are all refused.

WHAT IT DOES NOT DO

  * It cannot stop DNS rebinding: a name that resolves to a public address when
    checked and to a private one when the request connects gets through. Closing
    that needs the connection pinned to the checked address, which the HTTP
    libraries used here do not expose.
"""

import ipaddress
import socket
from urllib.parse import urlsplit

ALLOWED_SCHEMES = ("http", "https")


class UnsafeURL(ValueError):
    """The URL must not be fetched. The message is safe to show the caller."""


def _addresses(host):
    try:
        # A literal address needs no lookup, and is checked exactly as written.
        return [str(ipaddress.ip_address(host))]
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror as exc:
        raise UnsafeURL(f"could not resolve {host}: {exc}")
    addrs = []
    for info in infos:
        # sockaddr[0] is the address for both IPv4 and IPv6.
        addrs.append(info[4][0].split("%", 1)[0])
    if not addrs:
        raise UnsafeURL(f"{host} did not resolve to any address")
    return addrs


def assert_public_url(url):
    """Return the URL unchanged if it may be fetched, otherwise raise UnsafeURL."""
    if not isinstance(url, str) or not url.strip():
        raise UnsafeURL("url is required")
    parts = urlsplit(url.strip())
    if parts.scheme.lower() not in ALLOWED_SCHEMES:
        raise UnsafeURL("only http and https URLs can be fetched")
    host = parts.hostname
    if not host:
        raise UnsafeURL("the URL has no host")
    for addr in _addresses(host):
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError:
            raise UnsafeURL(f"{host} resolved to something unexpected")
        if not ip.is_global:
            raise UnsafeURL(f"{host} is not a public address")
    return url.strip()
