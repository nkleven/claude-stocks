import json
import socket

import httpx
import pytest

from backend.notifications.channels import Message, NotificationError, WebhookChannel

URL = "https://hooks.example.invalid/private-test-token"
MSG = Message("daily_summary", "info", "paper", "Daily paper digest", "Opened AAA.")


@pytest.fixture
def public_dns(monkeypatch):
    def resolve(*args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443))]

    monkeypatch.setattr(socket, "getaddrinfo", resolve)


@pytest.mark.parametrize("format", ["generic", "slack", "discord", "ntfy", "pushover"])
def test_native_payloads_pin_dns_keep_tls_hostname_and_never_follow_redirects(public_dns, format):
    received = []

    def request(req):
        received.append(req)
        return httpx.Response(200, stream=httpx.ByteStream(b'{"status":1}'))

    channel = WebhookChannel(
        URL,
        format=format,
        authorization="Bearer synthetic-header",
        token="synthetic-push-token",
        user="synthetic-push-user",
        transport=httpx.MockTransport(request),
    )
    channel.send(MSG)
    req = received[0]
    assert req.url.host == "8.8.8.8"
    assert req.headers.get_list("host") == ["hooks.example.invalid"]
    assert req.extensions["sni_hostname"] == "hooks.example.invalid"
    assert req.headers["authorization"] == "Bearer synthetic-header"
    if format == "ntfy":
        assert b"Opened AAA." in req.content
    else:
        payload = json.loads(req.content)
        if format == "generic":
            assert payload["kind"] == "daily_summary" and payload["mode"] == "paper"
        elif format == "discord":
            assert payload["allowed_mentions"] == {"parse": []}
            assert "Opened AAA." in payload["content"]
        elif format == "slack":
            assert "Opened AAA." in payload["text"] and not payload["mrkdwn"]
        else:
            assert payload["token"] == "synthetic-push-token"


@pytest.mark.parametrize(
    "address", ["127.0.0.1", "10.0.0.1", "169.254.169.254", "::1", "224.0.0.1", "64:ff9b::a00:1"]
)
def test_private_rebinding_metadata_and_translation_addresses_never_reach_transport(
    monkeypatch, address
):
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *a, **kw: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443)),
            (socket.AF_INET6, socket.SOCK_STREAM, 6, "", (address, 443)),
        ],
    )

    def forbidden(req):
        pytest.fail("Unsafe address reached the network transport")

    channel = WebhookChannel(URL, transport=httpx.MockTransport(forbidden))
    with pytest.raises(NotificationError, match="public HTTPS") as caught:
        channel.send(MSG)
    assert "private-test-token" not in str(caught.value)


@pytest.mark.parametrize("status", [302, 401, 429, 500])
def test_refusals_do_not_follow_redirects_or_expose_response_secrets(public_dns, status):
    seen = []

    def request(req):
        seen.append(req)
        return httpx.Response(status, headers={"Location": "http://127.0.0.1"}, text="secret-body")

    with pytest.raises(NotificationError, match=f"HTTP {status}") as caught:
        WebhookChannel(URL, transport=httpx.MockTransport(request)).send(MSG)
    assert len(seen) == 1 and "secret-body" not in str(caught.value)


def test_pushover_semantic_refusal_and_live_mode_never_look_successful(public_dns):
    channel = WebhookChannel(
        URL,
        format="pushover",
        token="synthetic-push-token",
        user="synthetic-push-user",
        transport=httpx.MockTransport(
            lambda req: httpx.Response(200, stream=httpx.ByteStream(b'{"status":0}'))
        ),
    )
    with pytest.raises(NotificationError, match="did not accept"):
        channel.send(MSG)
    with pytest.raises(NotificationError, match="paper-only"):
        channel.send(Message("test", "info", "live", "No delivery", "Never send."))


def test_each_delivery_rechecks_dns_and_timeout_errors_hide_secret_urls(monkeypatch, public_dns):
    seen = []

    def request(req):
        seen.append(req)
        return httpx.Response(204)

    channel = WebhookChannel(URL, transport=httpx.MockTransport(request))
    channel.send(MSG)
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *a, **kw: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443)),
        ],
    )
    with pytest.raises(NotificationError):
        channel.send(MSG)
    assert len(seen) == 1
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *a, **kw: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443)),
        ],
    )

    def timeout(req):
        raise httpx.ReadTimeout("Do not echo " + URL)

    with pytest.raises(NotificationError, match="ReadTimeout") as caught:
        WebhookChannel(URL, transport=httpx.MockTransport(timeout)).send(MSG)
    assert "private-test-token" not in str(caught.value)


@pytest.mark.parametrize(
    "url",
    [
        "http://example.com",
        "https://user:pass@example.com",
        "https://example.com:8443",
        "https://example.com/#fragment",
        "https://example.com/\nheader",
    ],
)
def test_invalid_destination_is_rejected_without_echoing_credentials(url):
    with pytest.raises(ValueError) as caught:
        WebhookChannel(url)
    assert "user:pass" not in str(caught.value)
