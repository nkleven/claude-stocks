"""Public HTTPS only, pinned to the validated DNS result for each delivery."""

from __future__ import annotations

import ipaddress
import socket

import httpx


def webhook_url(value: str) -> httpx.URL:
    if not value or len(value) > 2048 or any(ord(char) <= 32 or ord(char) == 127 for char in value):
        raise ValueError("Enter an HTTPS webhook URL without spaces or control characters.")
    try:
        url = httpx.URL(value)
        if (
            url.scheme != "https"
            or not url.host
            or url.username
            or url.password
            or url.fragment
            or url.port not in (None, 443)
        ):
            raise ValueError
    except (httpx.InvalidURL, ValueError):
        raise ValueError(
            "Use HTTPS on port 443, without embedded credentials or fragments."
        ) from None
    return url


def _public(address: str) -> bool:
    ip = ipaddress.ip_address(address)
    if not ip.is_global or ip.is_multicast or ip.is_reserved or ip.is_link_local:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        return not (
            ip.ipv4_mapped
            or ip.sixtofour
            or ip.teredo
            or ip in ipaddress.ip_network("64:ff9b::/96")
            or ip in ipaddress.ip_network("64:ff9b:1::/48")
        )
    return True


class PublicWebhookTransport(httpx.BaseTransport):
    def __init__(self, transport: httpx.BaseTransport | None = None):
        self.transport = transport if transport is not None else httpx.HTTPTransport(retries=0)

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        url = webhook_url(str(request.url))
        addresses = socket.getaddrinfo(url.host, 443, type=socket.SOCK_STREAM)
        ips = [entry[4][0] for entry in addresses]
        if not ips or not all(_public(ip) for ip in ips):
            raise ValueError("The webhook must resolve only to public internet addresses.")
        headers = request.headers.copy()
        headers["Host"] = url.netloc.decode("ascii")
        pinned = httpx.Request(
            request.method,
            url.copy_with(host=ips[0]),
            headers=headers,
            stream=request.stream,
            extensions={**request.extensions, "sni_hostname": url.host},
        )
        return self.transport.handle_request(pinned)

    def close(self) -> None:
        self.transport.close()
