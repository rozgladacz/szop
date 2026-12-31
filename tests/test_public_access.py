from __future__ import annotations

import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app import config, main, models
from app import db as app_db
from app.db import Base, _ensure_admin, get_db
from app.security import hash_password, verify_password
from app.services import contact, public_access

ORIGIN = "https://testserver"
PASSWORD = "haslo testowe 2026"


class FormInputs(HTMLParser):
    def __init__(self, html: str):
        super().__init__()
        self.values = {}
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        if tag == "input":
            attributes = dict(attrs)
            if "name" in attributes:
                self.values[attributes["name"]] = attributes.get("value", "")


@dataclass
class Clock:
    now: float


@pytest.fixture
def public_app(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'public.sqlite3'}")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine)

    def override_db():
        with sessions() as db:
            yield db

    clock = Clock(1000.0)
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(contact, "submissions", contact.submission_limit())
    monkeypatch.setattr(config, "PUBLIC_ORIGIN", ORIGIN)
    monkeypatch.setenv("REGISTRATION_OPEN", "true")
    monkeypatch.setattr(public_access, "REGISTRATION_CODE", "")
    monkeypatch.setattr(public_access, "MAX_ACCOUNTS", 100)
    monkeypatch.setattr(public_access, "REGISTER_INTERVAL", 60)
    monkeypatch.setattr(public_access, "MIN_FORM_AGE", 0)
    monkeypatch.setattr(public_access, "attempts", public_access.AttemptLimiter())
    monkeypatch.setattr(public_access, "time", SimpleNamespace(time=lambda: clock.now, monotonic=lambda: clock.now))
    monkeypatch.setitem(main.app.dependency_overrides, get_db, override_db)

    try:
        yield sessions, clock
    finally:
        engine.dispose()


def browser():
    return TestClient(main.app, base_url=ORIGIN, follow_redirects=False)


def seed_user(sessions, username, *, password=PASSWORD, is_admin=False):
    with sessions() as db:
        user = models.User(username=username, password_hash=hash_password(password), is_admin=is_admin)
        db.add(user)
        db.commit()
        return user.id


def register_data(client, username="tester", **extra):
    response = client.get("/auth/register")
    assert response.status_code == 200
    inputs = FormInputs(response.text).values
    assert inputs["form_token"]
    return {"form_token": inputs["form_token"], "username": username, "password": PASSWORD, **extra}


def post(client, path, data=None):
    return client.post(path, data=data, headers={"Origin": ORIGIN})


def login(client, username, password=PASSWORD):
    return post(client, "/auth/login", {"username": username, "password": password})


def contact_data(client, **extra):
    response = client.get("/auth/contact")
    assert response.headers["Cache-Control"] == "no-store"
    token = FormInputs(response.text).values["form_token"]
    return {"form_token": token, "body": "Proszę o dostęp", **extra}


def test_public_rulebook_downloads_omit_working_files(public_app, tmp_path, monkeypatch):
    folder = tmp_path / 'docs'
    folder.mkdir()
    for filename in ('SZOP.pdf', 'SZOP_EN.pdf', 'SZOP_archive.pdf', 'notes.docx'):
        (folder / filename).write_bytes(b'fixture')
    monkeypatch.setattr(main, 'STATIC_DIR', tmp_path)
    client = browser()
    listing = client.get('/downloads')
    assert listing.status_code == 200
    assert 'SZOP.pdf' in listing.text and 'SZOP_EN.pdf' in listing.text
    assert 'SZOP_archive.pdf' not in listing.text
    assert client.get('/static/docs/SZOP.pdf').status_code == 200
    assert client.get('/static/docs/SZOP_Rozjemca.md').status_code == 404


def test_contact_links_follow_registration_state(public_app, monkeypatch):
    client = browser()
    assert 'href="/auth/contact"' in client.get("/downloads").text
    assert "Rejestracja jest obecnie wyłączona." not in client.get("/auth/login").text
    monkeypatch.setenv("REGISTRATION_OPEN", "false")
    for path in ("/auth/login", "/auth/register"):
        response = client.get(path, headers={"Accept-Language": "en"})
        assert "Registration is currently closed." in response.text
        assert 'href="/auth/contact">Contact an administrator for access.</a>' in response.text
    assert "Skontaktuj się" in login(client, "unknown").text
    english = client.get("/auth/contact", headers={"Accept-Language": "en"})
    assert "Send message" in english.text and "Up to 320 characters." in english.text


def test_contact_inbox_is_admin_only_and_messages_are_plain_text(public_app, monkeypatch):
    sessions, _ = public_app
    seed_user(sessions, "player")
    seed_user(sessions, "admin", is_admin=True)
    monkeypatch.setenv("REGISTRATION_OPEN", "false")
    monkeypatch.setattr(public_access, "REGISTRATION_CODE", "invitation")
    client = browser()
    data = contact_data(client, body="<script>alert(1)</script>", reply_to="<b>nick</b>")
    assert post(client, "/auth/contact", data).status_code == 303
    assert "Wiadomość trafiła" in client.get("/auth/contact").text
    assert post(client, "/auth/contact", data).status_code == 400
    assert "alert(1)" not in client.get("/auth/contact").text
    delete_url = "/users/messages/1/delete"
    for status in (401, 403):
        assert client.get("/users/messages").status_code == status
        assert post(client, delete_url, {"inbox_token": "bad"}).status_code == status
        assert login(client, "player" if status == 401 else "admin").status_code == 303
        expected = "/" if status == 401 else "/users/messages"
        assert client.get("/auth/login?inbox=1").headers["Location"] == expected
    assert 'href="/users/messages"' in client.get("/users").text
    inbox = client.get("/users/messages")
    assert inbox.headers["Cache-Control"] == "no-store"
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in inbox.text and "&lt;b&gt;nick&lt;/b&gt;" in inbox.text
    assert post(client, delete_url, {"inbox_token": "bad"}).status_code == 403
    token = FormInputs(inbox.text).values["inbox_token"]
    assert post(client, delete_url, {"inbox_token": token}).status_code == 303
    assert "Skrzynka jest pusta." in client.get("/users/messages").text


def test_contact_notification_link_takes_admin_to_inbox_after_login(public_app):
    sessions, _ = public_app
    seed_user(sessions, "admin", is_admin=True)
    client = browser()
    url = "/auth/login?inbox=1"
    assert client.get(url).status_code == 200
    signed_in = post(client, url, {"username": "admin", "password": PASSWORD})
    assert signed_in.headers["Location"] == "/users/messages"


@pytest.mark.parametrize("invalid", [
    {"body": "   "}, {"body": "x" * (contact.MESSAGE_LIMIT + 1)},
    {"reply_to": "x" * (contact.REPLY_LIMIT + 1)}, {"website": "bot"}, {"form_token": "bad"},
])
def test_invalid_contact_rejected(public_app, invalid):
    client = browser()
    assert post(client, "/auth/contact", contact_data(client, **invalid)).status_code == 400
    assert not contact.messages()


def test_contact_checks_session_form_age_type_size_and_origin(public_app, monkeypatch):
    _, clock = public_app
    monkeypatch.setattr(public_access, "MIN_FORM_AGE", 2)
    client = browser()
    data = contact_data(client)
    signup = register_data(client)
    path = "/auth/contact"
    assert post(client, path, data).status_code == 400
    clock.now += 3
    assert client.post(path, data=data).status_code == 403
    assert client.post(path, json=data, headers={"Origin": ORIGIN}).status_code == 415
    assert post(client, path, {"body": "x" * 4096}).status_code == 413
    assert post(browser(), path, data).status_code == 400
    assert post(client, path, {**data, "form_token": signup["form_token"]}).status_code == 400
    assert post(client, "/auth/register", {**signup, "form_token": data["form_token"]}).status_code == 400
    clock.now += public_access.FORM_LIFETIME
    assert post(client, path, data).status_code == 400
    assert not contact.messages()


def test_contact_limits_survive_cookie_reset_and_are_independent_of_login(public_app):
    sessions, clock = public_app
    for status in (303, 303, 429):
        client = browser()
        response = post(client, "/auth/contact", contact_data(client))
        assert response.status_code == status
    assert len(contact.messages()) == 2
    assert int(response.headers["Retry-After"]) > 0
    seed_user(sessions, "player")
    assert login(client, "player").status_code == 303
    clock.now += 3600
    assert post(client, "/auth/contact", contact_data(client)).status_code == 303


def test_contact_capacity_and_expiry(public_app, monkeypatch):
    _, clock = public_app
    monkeypatch.setattr(contact, "CAPACITY", 1)
    monkeypatch.setattr(contact, "time", public_access.time)
    assert contact.save("first", "")
    assert not contact.save("next", "")
    clock.now += 30 * 86400
    assert contact.save("new", "")
    assert [row["body"] for row in contact.messages()] == ["new"]


def test_public_register_creates_regular_account_without_contact_fields(public_app):
    sessions, _ = public_app
    client = browser()
    response = client.get("/auth/register", headers={"Accept-Language": "en"})
    assert response.status_code == 200
    assert 'minlength="8"' in response.text
    assert "Your password must be 8 to 128 characters long." in response.text
    inputs = FormInputs(response.text).values
    assert {"username", "password", "form_token", "website"} <= inputs.keys()
    assert not {"email", "phone", "access_code"} & inputs.keys()

    player_password = "prostota"
    response = post(client, "/auth/register", register_data(client, password=player_password))
    assert response.status_code == 303
    with sessions() as db:
        user = db.scalars(select(models.User)).one()
        assert user.username == "tester"
        assert not user.is_admin
        assert user.password_hash != player_password
        assert verify_password(player_password, user.password_hash)


def test_public_user_panel_applies_password_minimum_by_role(public_app):
    sessions, _ = public_app
    admin_id = seed_user(sessions, "admin", is_admin=True)
    player_id = seed_user(sessions, "player")
    client = browser()
    assert login(client, "admin").status_code == 303
    panel = client.get("/users")
    assert "Stan rejestracji ustawia zmienna REGISTRATION_OPEN." in panel.text
    assert 'action="/users/registration-toggle"' not in panel.text
    assert post(client, "/users/create", {"username": "new-player", "password": "prostota"}).status_code == 303
    assert post(client, f"/users/{player_id}/password", {"new_password": "prostota"}).status_code == 303
    refused = post(client, f"/users/{admin_id}/password", {"new_password": "prostota"})
    assert refused.status_code == 400
    assert "Hasło musi mieć od 15 do 128 znaków." in refused.text

    with sessions() as db:
        assert verify_password("prostota", db.get(models.User, player_id).password_hash)
        assert verify_password(PASSWORD, db.get(models.User, admin_id).password_hash)


def test_registration_cooldown_counts_successes_and_accepts_at_boundary(public_app):
    _, clock = public_app
    first, second = browser(), browser()
    assert post(first, "/auth/register", register_data(first)).status_code == 303

    clock.now += 59
    data = register_data(second, "other")
    response = post(second, "/auth/register", data)
    assert response.status_code == 429
    assert response.headers["Retry-After"] == "1"

    clock.now += 1
    response = post(second, "/auth/register", register_data(second, "other"))
    assert response.status_code == 303


@pytest.mark.parametrize("limit", ["capacity", "cooldown"])
def test_parallel_registrations_share_database_limits(public_app, monkeypatch, limit):
    sessions, clock = public_app
    if limit == "capacity":
        seed_user(sessions, "legacy")
        monkeypatch.setattr(public_access, "MAX_ACCOUNTS", 2)
        monkeypatch.setattr(public_access, "REGISTER_INTERVAL", 0)
    ready = Barrier(2, timeout=10)

    def register(username):
        client = browser()
        data = register_data(client, username)
        ready.wait()
        return post(client, "/auth/register", data).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        statuses = list(pool.map(register, ["first", "second"]))
    assert sorted(statuses) == [303, 429]

    clock.now += 60
    client = browser()
    response = post(client, "/auth/register", register_data(client, "third"))
    assert response.status_code == (429 if limit == "capacity" else 303)
    with sessions() as db:
        assert db.scalar(select(func.count()).select_from(models.User)) == 2


@pytest.mark.parametrize("invalid", [
    {"form_token": "invalid"},
    {"website": "present"},
    {"access_code": "incorrect"},
    {"password": "shorter"},
    {"password": "x" * 129},
])
def test_public_registration_form_guards_reject_without_consuming_slot(public_app, monkeypatch, invalid):
    monkeypatch.setattr(public_access, "REGISTRATION_CODE", "test-only invitation")
    client = browser()
    data = register_data(client, access_code="test-only invitation")
    assert post(client, "/auth/register", {**data, **invalid}).status_code == 400
    assert post(client, "/auth/register", data).status_code == 303


def test_registration_challenge_checks_age_and_browser_cookie(public_app, monkeypatch):
    _, clock = public_app
    monkeypatch.setattr(public_access, "MIN_FORM_AGE", 2)
    client = browser()
    data = register_data(client)
    assert post(client, "/auth/register", data).status_code == 400
    clock.now += 2
    assert post(browser(), "/auth/register", data).status_code == 400
    clock.now += 15 * 60
    assert post(client, "/auth/register", data).status_code == 400
    fresh_data = register_data(client)
    clock.now += 2
    assert post(client, "/auth/register", fresh_data).status_code == 303


@pytest.mark.parametrize("headers", [{}, {"Origin": "https://another-origin.test"}])
def test_public_rejects_mutations_without_expected_origin(public_app, headers):
    sessions, _ = public_app
    seed_user(sessions, "legacy")
    client = browser()
    response = client.post("/auth/login", headers=headers, data={"username": "legacy", "password": PASSWORD})
    assert response.status_code == 403
    assert client.get("/auth/login").status_code == 200


def test_public_allows_local_referrer_when_origin_absent(public_app):
    sessions, _ = public_app
    seed_user(sessions, "legacy")
    client = browser()
    response = client.post(
        "/auth/login",
        headers={"Referer": f"{ORIGIN}/auth/login"},
        data={"username": "legacy", "password": PASSWORD},
    )
    assert response.status_code == 303


def test_public_auth_rejects_unsupported_and_oversized_bodies(public_app):
    client = browser()
    assert client.post("/auth/login", headers={"Origin": ORIGIN}, json={}).status_code == 415
    assert login(client, "legacy", "x" * 4096).status_code == 413


def test_public_path_guards_apply_below_the_application_root(public_app):
    client = TestClient(main.app, base_url=ORIGIN, root_path="/preview")
    assert client.get("/preview/auth/register").status_code == 200
    assert client.get("/preview/admin").status_code == 404
    assert client.get("/preview/users/backup").status_code == 404
    assert client.post("/preview/auth/login", headers={"Origin": ORIGIN}, json={}).status_code == 415


def test_public_login_blocks_repeated_failures(public_app):
    sessions, _ = public_app
    seed_user(sessions, "legacy")
    client = browser()
    for _ in range(20):
        response = login(client, "legacy", "incorrect password")
        if response.status_code == 429:
            break
        assert response.status_code == 400
    assert response.status_code == 429
    assert int(response.headers["Retry-After"]) > 0
    assert login(client, "legacy").status_code == 429


@pytest.mark.parametrize("invalidate_with", ["logout", "password_change", "id_reuse", "expiry"])
def test_public_session_is_revoked(public_app, invalidate_with):
    sessions, clock = public_app
    user_id = seed_user(sessions, "legacy")
    client = browser()
    assert login(client, "legacy").status_code == 303
    assert client.get("/auth/login").status_code == 303
    old_cookies = dict(client.cookies.items())

    if invalidate_with == "logout":
        assert client.get("/auth/logout").status_code == 405
        assert client.get("/auth/login").status_code == 303
        assert post(client, "/auth/logout").status_code == 303
    elif invalidate_with == "expiry":
        clock.now += public_access.SESSION_LIFETIME
    else:
        with sessions() as db:
            user = db.get(models.User, user_id)
            if invalidate_with == "password_change":
                user.password_hash = hash_password("inne haslo testowe")
            else:
                db.delete(user)
                db.flush()
                db.add(models.User(id=user_id, username="new-user", password_hash=hash_password(PASSWORD)))
            db.commit()

    replay = browser()
    replay.cookies.update(old_cookies)
    assert replay.get("/auth/login").status_code == 200


@pytest.mark.parametrize("existing_default", [False, True])
def test_public_admin_bootstrap_requires_safe_credentials(public_app, monkeypatch, existing_default):
    sessions, _ = public_app
    monkeypatch.delenv("INITIAL_ADMIN_PASSWORD", raising=False)
    if existing_default:
        seed_user(sessions, "admin", password="admin", is_admin=True)

    with sessions() as db, pytest.raises(RuntimeError, match="INITIAL_ADMIN_PASSWORD"):
        _ensure_admin(db)

    monkeypatch.setenv("INITIAL_ADMIN_PASSWORD", "prostota")
    with sessions() as db, pytest.raises(RuntimeError, match="INITIAL_ADMIN_PASSWORD"):
        _ensure_admin(db)

    monkeypatch.setenv("INITIAL_ADMIN_PASSWORD", PASSWORD)
    with sessions() as db:
        _ensure_admin(db)
        db.commit()
        admin = db.scalars(select(models.User)).one()
        assert admin.username == "admin" and admin.is_admin
        assert verify_password(PASSWORD, admin.password_hash)
        password_hash = admin.password_hash

    monkeypatch.delenv("INITIAL_ADMIN_PASSWORD")
    with sessions() as db:
        _ensure_admin(db)
        db.commit()
        assert db.scalars(select(models.User)).one().password_hash == password_hash


def test_public_start_requires_a_prepared_database(tmp_path, monkeypatch):
    database = tmp_path / "missing.db"
    db_url = f"sqlite:///{database.as_posix()}"
    monkeypatch.setattr(app_db, "DB_URL", db_url)
    monkeypatch.setattr(config, "DB_URL", db_url)
    monkeypatch.setattr(config, "LOCAL_PUBLIC_PREVIEW", False)
    monkeypatch.setattr(config, "PUBLIC_ORIGIN", ORIGIN)
    monkeypatch.setattr(config, "TRUSTED_HOSTS", ["testserver"])
    monkeypatch.setattr(config, "SESSION_HTTPS_ONLY", True)
    monkeypatch.setattr(config, "DEBUG", False)

    with pytest.raises(RuntimeError, match="Prepare a separate SQLite database"):
        app_db.init_db()
    assert not database.exists()


@pytest.mark.parametrize(("origin", "local_preview", "accepted"), [
    ("", False, False),
    ("http://example.test", False, False),
    ("http://127.0.0.1:8002", True, False),
    ("https://example.test", False, True),
])
def test_production_app_requires_real_public_origin(monkeypatch, origin, local_preview, accepted):
    monkeypatch.setattr(config, "PUBLIC_ORIGIN", origin)
    monkeypatch.setattr(config, "LOCAL_PUBLIC_PREVIEW", local_preview)
    monkeypatch.setattr(config, "TRUSTED_HOSTS", ["example.test", "localhost"])
    monkeypatch.setattr(config, "SESSION_HTTPS_ONLY", True)
    monkeypatch.setattr(config, "DEBUG", False)
    if accepted:
        assert main.public_app() is main.app
    else:
        with pytest.raises(RuntimeError, match="PUBLIC_ORIGIN"):
            main.public_app()


@pytest.mark.parametrize(
    ("preview", "origin", "trusted_hosts", "secure", "valid"),
    [
        (True, "http://127.0.0.1:8002", ["127.0.0.1"], False, True),
        (True, "http://example.test:8002", ["example.test"], False, False),
        (True, "http://127.0.0.1:8002", ["127.0.0.1", "example.test"], False, False),
        (False, "http://127.0.0.1:8002", ["127.0.0.1"], False, False),
        (False, "https://example.test", ["example.test"], True, True),
    ],
)
def test_local_preview_config_only_accepts_explicit_loopback(monkeypatch, preview, origin, trusted_hosts, secure, valid):
    monkeypatch.setattr(config, "LOCAL_PUBLIC_PREVIEW", preview)
    monkeypatch.setattr(config, "PUBLIC_ORIGIN", origin)
    monkeypatch.setattr(config, "TRUSTED_HOSTS", trusted_hosts)
    monkeypatch.setattr(config, "SESSION_HTTPS_ONLY", secure)
    monkeypatch.setattr(config, "DEBUG", False)
    if valid:
        config.validate_public_config()
    else:
        with pytest.raises(RuntimeError):
            config.validate_public_config()


def test_local_preview_rejects_requests_from_or_to_a_nonloopback_address(public_app, monkeypatch):
    monkeypatch.setattr(config, "LOCAL_PUBLIC_PREVIEW", True)
    origin = "http://127.0.0.1:8002"
    monkeypatch.setattr(config, "PUBLIC_ORIGIN", origin)
    loopback = TestClient(main.app, base_url=origin, client=("127.0.0.1", 50000))
    remote = TestClient(main.app, base_url=origin, client=("192.0.2.1", 50000))
    assert loopback.get("/auth/register").status_code == 200
    assert loopback.get("http://example.test:8002/auth/register").status_code == 403
    assert remote.get("/auth/register").status_code == 403


def test_public_release_requires_admin_origin_confirmation_and_newer_version(public_app, monkeypatch):
    from contextlib import closing
    from app.services import release_client
    sessions, _ = public_app
    seed_user(sessions, "admin", is_admin=True)
    seed_user(sessions, "player")
    monkeypatch.setattr(config, "APP_VERSION", "1.4.0")
    offer = {"version": "1.10.0", "digest": "sha256:" + "b" * 64}
    started = []
    def host(action, **payload):
        if action == "start":
            started.append(payload)
            return {"busy": True}
        return {"stage": "idle", "offer": offer}
    monkeypatch.setattr(release_client, "request", host)
    url = "/admin/release"
    with closing(browser()) as client:
        assert client.get(url).status_code == 401
        assert login(client, "player").status_code == 303
        assert client.get(url).status_code == 403
        assert client.get(url + "/status").status_code == 403
        assert post(client, url + "/start", {**offer, "token": "invalid"}).status_code == 403
    with closing(browser()) as client:
        assert login(client, "admin").status_code == 303
        response = client.get(url)
        assert response.status_code == 200 and '1.10.0' in response.text
        fields = FormInputs(response.text).values
        assert post(client, url + "/start", {**fields, "token": "a" * 5000}).status_code == 413
        assert fields["digest"] == offer["digest"]
        assert client.post(url + "/start", data=fields).status_code == 403
        assert post(client, url + "/start", {**fields, "token": "fake"}).status_code == 403
        assert post(client, url + "/start", {**fields, "version": "1.4.0"}).status_code == 409
        for path in ("/admin", "/admin/update", "/admin/update/webhook", "/users/backup", "/users/restore"):
            assert post(client, path).status_code == 404
        assert not started
        assert post(client, url + "/start", fields).status_code == 202
        assert started == [offer]
        assert post(client, url + "/start", fields).status_code == 403
        offer["version"] = "1.4.0"
        assert 'id="release-form"' not in client.get(url).text


def test_release_service_unavailable_and_maintenance(public_app, monkeypatch, tmp_path):
    from contextlib import closing
    from app import middleware_public
    from app.services import release_client
    sessions, _ = public_app
    seed_user(sessions, "admin", is_admin=True)
    monkeypatch.setattr(config, "RELEASE_PANEL", True)
    monkeypatch.setattr(release_client, "DIRECTORY", tmp_path)
    monkeypatch.setattr(middleware_public, "DIRECTORY", tmp_path)
    with closing(browser()) as client:
        assert login(client, "admin").status_code == 303
        assert client.get("/admin/release/status").json()["stage"] == "unavailable"
        assert 'id="release-form"' not in client.get("/admin/release").text
        (tmp_path / "maintenance").touch()
        assert client.get("/auth/login").status_code in (200, 303)
        assert client.get("/admin/release/status").status_code == 200
        assert client.get("/rosters").status_code == 503
        assert post(client, "/admin/release/start", {}).status_code == 503
