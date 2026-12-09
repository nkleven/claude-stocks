"""Delivery channels. A channel sends one message or raises NotificationError."""

from __future__ import annotations

import json
import smtplib
import ssl
from dataclasses import dataclass, field
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from typing import Literal, Protocol

import httpx
from pydantic import TypeAdapter

from backend.core.config import Settings
from backend.core.credentials import CredentialSnapshot
from backend.core.errors import TradingSystemError
from backend.core.logging import get_logger, register_secrets
from backend.notifications.outbound import PublicWebhookTransport, webhook_url

log = get_logger(__name__)


class NotificationError(TradingSystemError):
    """A channel could not deliver a message."""


@dataclass(frozen=True)
class Message:
    kind: str
    severity: str
    mode: str
    title: str
    body: str
    details: dict = field(default_factory=dict)

    @property
    def subject(self) -> str:
        return f"[ATS {self.mode}] {self.severity.upper()}: {self.title}"[:200]


class Channel(Protocol):
    name: str

    def send(self, message: Message) -> None: ...


class LogChannel:
    """Writes every message to the application log (always on)."""

    name = "log"

    def send(self, message: Message) -> None:
        level = {"info": 20, "warning": 30, "critical": 40}[message.severity]
        log.log(
            level,
            "notification",
            extra={"kind": message.kind, "title": message.title, "severity": message.severity},
        )


FOOTER = (
    "\n\n--\nSent by the AI trading system ({mode} mode). Automated message; paper "
    "results do not predict live results and nothing here is investment advice."
)


class EmailChannel:
    """Plain-text e-mail over SMTP with STARTTLS or implicit TLS (certificates
    verified). Credentials come from the settings only."""

    name = "email"

    def __init__(
        self,
        *,
        host: str,
        port: int,
        security: str,
        sender: str,
        recipients: list[str],
        username: str | None = None,
        password: str | None = None,
        timeout: float = 10.0,
        smtp_factory=None,
    ):
        self.host = host
        self.port = port
        self.security = security
        self.sender = sender
        self.recipients = list(recipients)
        self.username = username
        self.password = password
        self.timeout = timeout
        self._factory = smtp_factory

    @classmethod
    def from_settings(cls, settings: Settings) -> EmailChannel | None:
        if not settings.email_configured():
            return None
        assert settings.smtp_host and settings.smtp_from
        return cls(
            host=settings.smtp_host,
            port=settings.smtp_port,
            security=settings.smtp_security,
            sender=settings.smtp_from,
            recipients=settings.notify_email_to,
            username=(
                settings.smtp_username.get_secret_value() if settings.smtp_username else None
            ),
            password=(
                settings.smtp_password.get_secret_value() if settings.smtp_password else None
            ),
            timeout=settings.smtp_timeout_seconds,
        )

    def build(self, message: Message) -> EmailMessage:
        msg = EmailMessage()
        msg["Subject"] = message.subject
        msg["From"] = self.sender
        msg["To"] = ", ".join(self.recipients)
        msg["Date"] = formatdate(localtime=False)
        msg["Message-ID"] = make_msgid(domain=self.sender.rsplit("@", 1)[-1])
        msg["X-ATS-Kind"] = message.kind
        msg["X-ATS-Severity"] = message.severity
        msg.set_content(message.body + FOOTER.format(mode=message.mode))
        return msg

    def _connect(self) -> smtplib.SMTP:
        if self._factory is not None:
            return self._factory(self)
        context = ssl.create_default_context()
        if self.security == "ssl":
            return smtplib.SMTP_SSL(self.host, self.port, timeout=self.timeout, context=context)
        smtp = smtplib.SMTP(self.host, self.port, timeout=self.timeout)
        if self.security == "starttls":
            smtp.starttls(context=context)
        return smtp

    def send(self, message: Message) -> None:
        try:
            smtp = self._connect()
            try:
                if self.username is not None and self.password is not None:
                    smtp.login(self.username, self.password)
                smtp.send_message(self.build(message))
            finally:
                try:
                    smtp.quit()
                except (smtplib.SMTPException, OSError):
                    pass
        except (smtplib.SMTPException, OSError, ssl.SSLError) as exc:
            raise NotificationError(f"e-mail not sent: {type(exc).__name__}: {exc}") from None


WebhookFormat = Literal["generic", "slack", "discord", "ntfy", "pushover"]


def _bounded(text: str, limit: int) -> str:
    suffix = "\n[Message shortened. Read the full report in Reports.]"
    return text if len(text) <= limit else text[: limit - len(suffix)] + suffix


class WebhookChannel:
    name = "webhook"

    def __init__(
        self,
        url: str,
        *,
        format: WebhookFormat = "generic",
        authorization: str = "",
        token: str = "",
        user: str = "",
        transport: httpx.BaseTransport | None = None,
    ):
        self.url = webhook_url(url)
        if format not in ("generic", "slack", "discord", "ntfy", "pushover"):
            raise ValueError("Choose a supported webhook format.")
        if format == "pushover" and (not token or not user):
            raise ValueError("Pushover requires an application token and user key.")
        if any(ord(char) < 32 or ord(char) > 126 for char in authorization):
            raise ValueError("The authorization header must contain only printable ASCII.")
        self.format, self.authorization = format, authorization
        self.token, self.user, self.transport = token, user, transport
        register_secrets(value for value in (str(self.url), authorization, token, user) if value)

    @classmethod
    def from_snapshot(cls, snapshot: CredentialSnapshot) -> WebhookChannel | None:
        saved = next(
            (entry for entry in snapshot.saved if entry.name == "notifications.webhook"), None
        )
        if saved is None:
            return None
        values = saved.values
        return cls(
            values["url"],
            format=TypeAdapter(WebhookFormat).validate_python(values.get("format", "generic")),
            authorization=values.get("authorization", ""),
            token=values.get("token", ""),
            user=values.get("user", ""),
        )

    def send(self, message: Message) -> None:
        if message.mode != "paper":
            raise NotificationError("Webhook automation is paper-only; live mode is refused.")
        text = f"{message.subject}\n\n{message.body}"
        headers = {"Content-Type": "application/json"}
        if self.authorization:
            headers["Authorization"] = self.authorization
        if self.format == "slack":
            payload = {
                "text": _bounded(text, 3900),
                "mrkdwn": False,
                "unfurl_links": False,
                "unfurl_media": False,
            }
        elif self.format == "discord":
            payload = {"content": _bounded(text, 1900), "allowed_mentions": {"parse": []}}
        elif self.format == "pushover":
            payload = {
                "token": self.token,
                "user": self.user,
                "title": message.subject,
                "message": _bounded(message.body, 1000),
            }
        elif self.format == "ntfy":
            payload = None
            headers["Content-Type"] = "text/plain; charset=utf-8"
        else:
            payload = {
                "kind": message.kind,
                "severity": message.severity,
                "mode": message.mode,
                "title": message.title,
                "body": message.body,
                "details": message.details,
            }
        content = (
            _bounded(text, 10000).encode("utf-8")
            if self.format == "ntfy"
            else json.dumps(payload, allow_nan=False).encode("utf-8")
        )
        try:
            with httpx.Client(
                timeout=5,
                follow_redirects=False,
                trust_env=False,
                transport=PublicWebhookTransport(self.transport),
            ) as client:
                with client.stream("POST", self.url, headers=headers, content=content) as response:
                    if not 200 <= response.status_code < 300:
                        raise NotificationError(
                            f"Webhook refused delivery (HTTP {response.status_code}). "
                            "Check its connection and send a test."
                        )
                    if self.format == "pushover":
                        body = bytearray()
                        for chunk in response.iter_raw(chunk_size=8193):
                            body.extend(chunk)
                            if len(body) > 8192:
                                raise NotificationError("Pushover returned an oversized response.")
                        try:
                            accepted = json.loads(body).get("status") == 1
                        except (ValueError, AttributeError):
                            accepted = False
                        if not accepted:
                            raise NotificationError("Pushover did not accept the notification.")
        except (httpx.HTTPError, OSError, ValueError) as exc:
            raise NotificationError(
                f"Webhook not delivered ({type(exc).__name__}). Check its public HTTPS "
                "destination, credentials and network access, then send a test."
            ) from None
