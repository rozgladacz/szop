"""Notify one administrator of new messages without forwarding user input."""
from __future__ import annotations

import logging
import os
import smtplib
import ssl
import time
from email.headerregistry import Address
from email.message import EmailMessage

from .. import config
from . import contact

logger = logging.getLogger(__name__)


def _send(recipient: str, count: int) -> None:
    host = os.environ["CONTACT_SMTP_HOST"]
    port = int(os.getenv("CONTACT_SMTP_PORT", "465"))
    username = os.environ["CONTACT_SMTP_USER"]
    password = os.environ["CONTACT_SMTP_PASSWORD"]
    if not host or not username or not password or port not in (465, 587):
        raise ValueError("Invalid contact mail settings")

    mail = EmailMessage()
    mail["To"] = Address(addr_spec=recipient)
    mail["From"] = Address(addr_spec=os.getenv("CONTACT_SMTP_FROM") or username)
    mail["Subject"] = "SZOP — nowe wiadomości"
    mail.set_content(
        f"Liczba nowych wiadomości w skrzynce SZOP wynosi {count}.\n"
        f"Otwórz skrzynkę jako administrator.\n{config.PUBLIC_ORIGIN}/auth/login?inbox=1\n"
    )
    context = ssl.create_default_context()
    if port == 465:
        client = smtplib.SMTP_SSL(host, port, context=context, timeout=10)
    else:
        client = smtplib.SMTP(host, port, timeout=10)
    with client:
        if port == 587:
            client.starttls(context=context)
        client.login(username, password)
        client.send_message(mail)


def _notify_if_due() -> None:
    if not contact.inbox_path().is_file():
        return
    recipient = os.getenv("CONTACT_NOTIFY_TO", "").strip()
    with contact.inbox() as db:
        # Opening the inbox also expires old messages when mail is disabled.
        if not recipient or not config.PUBLIC_ORIGIN or config.LOCAL_PUBLIC_PREVIEW:
            return
        config.validate_public_config()
        db.execute("""CREATE TABLE IF NOT EXISTS notification (
            id INTEGER PRIMARY KEY, last_id INTEGER NOT NULL, next_attempt REAL NOT NULL
        )""")
        db.execute("INSERT OR IGNORE INTO notification VALUES (1, 0, 0)")
        last_id, next_attempt = db.execute("SELECT last_id, next_attempt FROM notification WHERE id = 1").fetchone()
        now = time.time()
        if now < next_attempt:
            return
        count, newest = db.execute("SELECT COUNT(*), MAX(id) FROM messages WHERE id > ?", (last_id,)).fetchone()
        if not count:
            return
        # Commit before SMTP. Even an ambiguous timeout or restart must not cause a second send today.
        db.execute("UPDATE notification SET next_attempt = ? WHERE id = 1", (now + contact.DAY,))

    _send(recipient, count)
    with contact.inbox() as db:
        # Messages received while SMTP was in progress belong to the next notification.
        db.execute("UPDATE notification SET last_id = ?, next_attempt = ? WHERE id = 1",
                   (newest, time.time() + contact.DAY))


def check_inbox() -> None:
    try:
        _notify_if_due()
    except Exception as exc:  # noqa: BLE001 - a mail failure must never stop scheduled backups
        # Never log SMTP replies, which may contain addresses or credentials.
        logger.error("Błąd obsługi powiadomień SZOP (%s). Sprawdź skrzynkę i konfigurację SMTP.", type(exc).__name__)
