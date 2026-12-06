"""E-mail channel and notification settings (no network: a fake SMTP client)."""

from __future__ import annotations

import smtplib

import pytest

from backend.core.config import load_settings
from backend.core.errors import ConfigurationError
from backend.notifications.channels import EmailChannel, Message, NotificationError


class FakeSMTP:
    def __init__(self, fail_with=None):
        self.fail_with = fail_with
        self.logins, self.sent, self.quit_called = [], [], False

    def login(self, user, password):
        self.logins.append((user, password))

    def send_message(self, msg):
        if self.fail_with:
            raise self.fail_with
        self.sent.append(msg)

    def quit(self):
        self.quit_called = True


def channel(fake, **kw):
    return EmailChannel(
        host="smtp.example.com",
        port=587,
        security="starttls",
        sender="ats@example.com",
        recipients=["ops@example.com", "pm@example.com"],
        smtp_factory=lambda _: fake,
        **kw,
    )


MSG = Message(
    kind="stop_loss_hit",
    severity="warning",
    mode="paper",
    title="Stop-loss hit: AAA",
    body="Sold 10 AAA.",
)


def test_email_is_built_and_sent():
    fake = FakeSMTP()
    channel(fake, username="user", password="pw").send(MSG)
    (msg,) = fake.sent
    assert msg["Subject"] == "[ATS paper] WARNING: Stop-loss hit: AAA"
    assert msg["To"] == "ops@example.com, pm@example.com" and msg["From"] == "ats@example.com"
    assert msg["X-ATS-Kind"] == "stop_loss_hit"
    body = msg.get_content()
    assert body.startswith("Sold 10 AAA.") and "nothing here is investment advice" in body
    assert fake.logins == [("user", "pw")] and fake.quit_called


def test_no_login_without_credentials_and_failures_raise():
    fake = FakeSMTP()
    channel(fake).send(MSG)
    assert fake.logins == []
    with pytest.raises(NotificationError, match="SMTPRecipientsRefused"):
        channel(FakeSMTP(fail_with=smtplib.SMTPRecipientsRefused({}))).send(MSG)
    with pytest.raises(NotificationError, match="timed out"):
        channel(FakeSMTP(fail_with=TimeoutError("timed out"))).send(MSG)


def test_email_settings():
    s = load_settings(_env_file=None)
    assert not s.email_configured() and EmailChannel.from_settings(s) is None
    s = load_settings(
        _env_file=None,
        smtp_host="smtp.example.com",
        smtp_from="ats@example.com",
        notify_email_to="ops@example.com, pm@example.com",
        smtp_username="user",
        smtp_password="smtp-password-1",
    )
    ch = EmailChannel.from_settings(s)
    assert ch is not None and ch.recipients == ["ops@example.com", "pm@example.com"]
    assert ch.password == "smtp-password-1" and "smtp-password-1" in s.secret_values()
    for bad in (
        {"smtp_host": "smtp.example.com"},  # no sender / recipients
        {"smtp_host": "smtp.example.com", "smtp_from": "a@example.com", "notify_email_to": "x"},
        {
            "smtp_host": "smtp.example.com",
            "smtp_from": "a@example.com",
            "notify_email_to": "b@example.com",
            "smtp_security": "none",  # plaintext to a remote server
        },
        {
            "smtp_host": "smtp.example.com",
            "smtp_from": "a@example.com",
            "notify_email_to": "b@example.com",
            "smtp_username": "only-user",
        },
    ):
        with pytest.raises(ConfigurationError):
            load_settings(_env_file=None, **bad)
    local = load_settings(
        _env_file=None,
        smtp_host="localhost",
        smtp_port=25,
        smtp_security="none",
        smtp_from="a@example.com",
        notify_email_to="b@example.com",
    )
    assert local.email_configured()
