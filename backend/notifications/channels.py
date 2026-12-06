"""Delivery channels. A channel sends one message or raises NotificationError."""

from __future__ import annotations

import smtplib
import ssl
from dataclasses import dataclass, field
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from typing import Protocol

from backend.core.config import Settings
from backend.core.errors import TradingSystemError
from backend.core.logging import get_logger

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
