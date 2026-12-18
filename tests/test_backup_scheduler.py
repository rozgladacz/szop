"""Regression tests for the backup sidecar's independent startup."""

from __future__ import annotations

import os
import sqlite3
import ssl
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import yaml

from app import config
from app.scripts import backup_loop
from app.services import contact, contact_mail

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _scheduler_env(data_dir: Path, db_path: Path) -> dict[str, str]:
    return {
        **os.environ,
        "DATA_DIR": str(data_dir),
        "DB_URL": f"sqlite:///{db_path.as_posix()}",
    }


def test_scheduler_starts_in_fresh_interpreter(tmp_path: Path) -> None:
    script = (
        "import runpy, time; "
        "time.sleep = lambda _: (_ for _ in ()).throw(SystemExit(0)); "
        "runpy.run_module('app.scripts.backup_loop', run_name='__main__')"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=PROJECT_ROOT,
        env=_scheduler_env(tmp_path, tmp_path / "szop.db"),
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "Backup scheduler started" in result.stderr
    assert "Następny backup" in result.stderr


def test_scheduler_creates_consistent_sqlite_backup(tmp_path: Path) -> None:
    db_path = tmp_path / "szop.db"
    with sqlite3.connect(db_path) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE sample (value TEXT NOT NULL)")
        conn.execute("INSERT INTO sample VALUES ('from WAL')")
        conn.commit()

        result = subprocess.run(
            [sys.executable, "-c", "from app.scripts.backup_loop import _run_once; _run_once()"],
            cwd=PROJECT_ROOT,
            env=_scheduler_env(tmp_path, db_path),
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        assert result.returncode == 0, result.stderr

        backups = list((tmp_path / "backups").glob("szop-backup-*.db"))
        assert len(backups) == 1
        with sqlite3.connect(backups[0]) as snapshot:
            assert snapshot.execute("PRAGMA quick_check").fetchone() == ("ok",)
            assert snapshot.execute("SELECT value FROM sample").fetchone() == ("from WAL",)


def test_compose_uses_scheduler_healthcheck() -> None:
    compose = yaml.safe_load((PROJECT_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    check = compose["services"]["szop-backup"]["healthcheck"]["test"]

    assert check[0] == "CMD-SHELL"
    assert "app.scripts.backup_loop" in check[1]
    assert "/proc/1/cmdline" in check[1]
    assert "auth/login" not in check[1]


def test_inbox_polling_preserves_the_backup_deadline(monkeypatch):
    checks = []
    clock = SimpleNamespace(now=0)
    clock.monotonic = lambda: clock.now
    clock.sleep = lambda seconds: setattr(clock, "now", clock.now + seconds)
    monkeypatch.setattr(backup_loop, "time", clock)
    monkeypatch.setattr(backup_loop, "_seconds_until_next_run", lambda now, hour: 1900)
    monkeypatch.setattr(backup_loop, "_run_once", MagicMock(side_effect=SystemExit))
    monkeypatch.setattr(contact_mail, "check_inbox", lambda: checks.append(clock.now))
    with pytest.raises(SystemExit):
        backup_loop.main()
    assert checks == [0, 900, 1800]
    assert clock.now == 1900


@pytest.fixture
def mailbox(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "PUBLIC_ORIGIN", "https://game.example.org")
    monkeypatch.setattr(config, "SESSION_HTTPS_ONLY", True)
    monkeypatch.setattr(config, "DEBUG", False)
    monkeypatch.setattr(config, "LOCAL_PUBLIC_PREVIEW", False)
    monkeypatch.setattr(config, "TRUSTED_HOSTS", ["game.example.org"])
    monkeypatch.setattr(config, "DB_URL", "sqlite:///test.db")
    monkeypatch.setenv("CONTACT_NOTIFY_TO", "admin@example.org")
    monkeypatch.setenv("CONTACT_SMTP_FROM", "szop@example.org")
    monkeypatch.setenv("CONTACT_SMTP_HOST", "smtp.example.org")
    monkeypatch.setenv("CONTACT_SMTP_PORT", "465")
    monkeypatch.setenv("CONTACT_SMTP_USER", "test-user")
    monkeypatch.setenv("CONTACT_SMTP_PASSWORD", "test-password")
    clock = SimpleNamespace(now=100000)
    clock.time = lambda: clock.now
    monkeypatch.setattr(contact, "time", clock)
    monkeypatch.setattr(contact_mail, "time", clock)
    # No system trust store or socket is needed for the simulated SMTP server.
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    monkeypatch.setattr(contact_mail, "ssl", SimpleNamespace(create_default_context=lambda: context))
    smtp = MagicMock()
    monkeypatch.setattr(contact_mail.smtplib, "SMTP_SSL", smtp)
    monkeypatch.setattr(contact_mail.smtplib, "SMTP", smtp)
    return smtp, clock


@pytest.mark.parametrize("port", [465, 587])
def test_inbox_mail_is_private_and_sent_only_for_new_messages(mailbox, monkeypatch, caplog, port):
    smtp, clock = mailbox
    monkeypatch.setenv("CONTACT_SMTP_PORT", str(port))
    contact_mail.check_inbox()
    smtp.assert_not_called()
    contact.save("sensitive content", "player@example.org")
    contact.save("second message", "")
    contact_mail.check_inbox()
    client = smtp.return_value
    client.login.assert_called_once_with("test-user", "test-password")
    if port == 587:
        assert client.method_calls[0][0] == "starttls"
        assert client.starttls.call_args.kwargs["context"].check_hostname
    else:
        assert smtp.call_args.kwargs["context"].check_hostname
    mail = client.send_message.call_args.args[0]
    assert mail["To"] == "admin@example.org" and mail["From"] == "szop@example.org"
    assert "https://game.example.org/auth/login?inbox=1" in mail.get_content()
    assert "wynosi 2" in mail.get_content()
    for private in ("sensitive content", "second message", "player@example.org", "test-password"):
        assert private not in str(mail) + caplog.text
    contact.save("third", "")
    clock.now += contact.DAY - 1
    contact_mail.check_inbox()
    client.send_message.assert_called_once()
    clock.now += 1
    contact_mail.check_inbox()
    assert "wynosi 1" in client.send_message.call_args.args[0].get_content()
    clock.now += contact.DAY
    contact_mail.check_inbox()
    assert client.send_message.call_count == 2


def test_concurrent_mail_checks_claim_once_and_do_not_lose_inflight_messages(mailbox):
    smtp, clock = mailbox
    contact.save("first", "")
    smtp.return_value.send_message.side_effect = lambda mail: contact.save("arrived during SMTP", "")
    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(contact_mail.check_inbox) for _ in range(2)]
        for job in jobs:
            job.result()
    smtp.return_value.send_message.assert_called_once()
    clock.now += contact.DAY
    smtp.return_value.send_message.side_effect = None
    contact_mail.check_inbox()
    assert smtp.return_value.send_message.call_count == 2
    assert "wynosi 1" in smtp.return_value.send_message.call_args.args[0].get_content()


def test_failed_mail_keeps_pending_messages_and_redacts_errors(mailbox, caplog):
    smtp, clock = mailbox
    contact.save("private", "sensitive")
    client = smtp.return_value
    client.send_message.side_effect = TimeoutError("test-password admin@example.org")
    contact_mail.check_inbox()
    assert "TimeoutError" in caplog.text
    assert "test-password" not in caplog.text and "admin@example.org" not in caplog.text
    client.send_message.side_effect = None
    contact_mail.check_inbox()
    client.send_message.assert_called_once()
    clock.now += contact.DAY
    contact_mail.check_inbox()
    assert client.send_message.call_count == 2
    assert len(contact.messages()) == 1


def test_no_mail_for_disabled_local_or_removed_messages(mailbox, monkeypatch):
    smtp, _ = mailbox
    contact.save("removed", "")
    with monkeypatch.context() as disabled:
        disabled.delenv("CONTACT_NOTIFY_TO")
        contact_mail.check_inbox()
    with monkeypatch.context() as private:
        private.setattr(config, "PUBLIC_ORIGIN", "")
        contact_mail.check_inbox()
    contact.remove(1)
    contact_mail.check_inbox()
    smtp.assert_not_called()
