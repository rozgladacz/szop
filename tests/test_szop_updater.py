from contextlib import closing
import json
import sqlite3

import pytest

from scripts import szop_updater as host


OLD = host.IMAGE + "@sha256:" + "1" * 64
OFFER = {"version": "1.5.0", "digest": "sha256:" + "2" * 64}
NEW = host.IMAGE + "@" + OFFER["digest"]


@pytest.fixture
def local_host(tmp_path, monkeypatch):
    for key, name in (("ROOT", "."), ("STATE", "."), ("STATUS", "status.json"),
                      ("MAINTENANCE", "maintenance")):
        monkeypatch.setattr(host, key, tmp_path / name)
    monkeypatch.setattr(host, "latest", lambda: OFFER)
    monkeypatch.setattr(host.os, "chown", lambda *args: None, raising=False)
    (tmp_path / ".env").write_text(f"SZOP_IMAGE={OLD}\nKEY=keep\n")
    db = tmp_path / "data" / "szop.db"
    db.parent.mkdir()
    with closing(sqlite3.connect(db)) as conn:
        conn.executescript("""
            CREATE TABLE marker(name TEXT);
            CREATE TABLE roster_units(id, roster_id, unit_id, count, parent_roster_unit_id);
            INSERT INTO roster_units VALUES(1,1,1,3,NULL);
            CREATE TABLE cost_migrations(version TEXT);
            INSERT INTO cost_migrations VALUES('quote-v4');
        """)
    calls = []
    def compose(*args):
        calls.append(args)
        if args[0] == "config":
            return json.dumps({"services": {s: {"volumes": [
                {"target": "/app/data", "source": str(db.parent)}
            ]} for s in host.SERVICES}})
    def live(service):
        if NEW in (tmp_path / ".env").read_text():
            return "1.5.0", NEW, "image2"
        return "1.4.0", OLD, "image1"
    monkeypatch.setattr(host, "compose", compose)
    monkeypatch.setattr(host, "live", live)
    monkeypatch.setattr(host, "docker", lambda *a: '["APP_VERSION=1.5.0"]' if "{{json .Config.Env}}" in a else "image2")
    return db, calls


def test_update_verifies_backup_and_pins_both_services(local_host):
    db, calls = local_host
    host.install(OFFER)
    assert host.read_status()["stage"] == "complete"
    assert (host.ROOT / ".env").read_text() == f"SZOP_IMAGE={NEW}\nKEY=keep\n"
    assert calls[-1][-2:] == host.SERVICES
    assert next(host.ROOT.glob(".deploy-*/before.db")).is_file()
    assert not host.MAINTENANCE.exists()
    host.install(OFFER)
    assert host.read_status()["stage"] == "changed"


@pytest.mark.parametrize("failure", ["backup", "migration", "changed_units"])
def test_failed_update_recovers_previous_state(local_host, monkeypatch, failure):
    db, calls = local_host
    if failure == "backup":
        def broken(*args):
            raise OSError("no space")
        monkeypatch.setattr(host, "snapshot", broken)
    else:
        restart = host.restart
        def bad_restart():
            if NEW in (host.ROOT / ".env").read_text():
                with closing(sqlite3.connect(db)) as conn:
                    conn.execute("drop table marker")
                    conn.execute("delete from roster_units")
                    conn.commit()
                if failure == "migration":
                    raise RuntimeError("migration")
            restart()
        monkeypatch.setattr(host, "restart", bad_restart)
    host.install(OFFER)
    assert host.read_status()["stage"] == ("failed" if failure == "backup" else "restored")
    assert OLD in (host.ROOT / ".env").read_text()
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("select * from marker").fetchall() == []
        assert conn.execute("select count from roster_units").fetchall() == [(3,)]
    assert not host.MAINTENANCE.exists()


def test_stale_offer_rejected_before_stopping_and_jobs_serialized(local_host):
    _, calls = local_host
    host.install({**OFFER, "digest": "sha256:" + "3" * 64})
    assert not calls and host.read_status()["stage"] == "changed"
    with host.LOCK:
        assert host.dispatch({"action": "start", **OFFER}) == {"stage": "busy"}
    with pytest.raises(ValueError):
        host.dispatch({"action": "start", **OFFER, "image": "untrusted"})
    host.MAINTENANCE.touch()
    assert host.dispatch({"action": "start", **OFFER})["stage"] == "interrupted"


@pytest.mark.parametrize("tag", ["v1.5.0-beta", "main", "v2.0.0/extra", "v01.5.0"])
def test_invalid_release_is_not_an_image_tag(monkeypatch, tag):
    monkeypatch.setattr(host, "fetch", lambda url: {"tag_name": tag, "prerelease": False, "draft": False})
    with pytest.raises(ValueError):
        host.latest()


def test_interrupted_job_blocks_new_updates_after_restart(local_host):
    host.report("installing", True)
    host.reconcile_status()
    assert host.dispatch({"action": "status"})["stage"] == "interrupted"
    assert host.dispatch({"action": "start", **OFFER})["stage"] == "interrupted"


@pytest.mark.parametrize("reason", ["network", "image"])
def test_failed_preflight_leaves_both_services_running(local_host, monkeypatch, reason):
    _, calls = local_host
    if reason == "network":
        def offline():
            raise OSError("no connection")
        monkeypatch.setattr(host, "latest", offline)
    else:
        monkeypatch.setattr(host, "docker", lambda *args: '["APP_VERSION=1.4.0"]')
    assert host.LOCK.acquire(blocking=False)
    host.worker(OFFER)
    assert host.read_status()["stage"] == "failed"
    assert ("stop", *host.SERVICES) not in calls
    assert not host.MAINTENANCE.exists()
    assert OLD in (host.ROOT / ".env").read_text()


def test_live_requires_verified_mounts(tmp_path, monkeypatch):
    monkeypatch.setattr(host, "compose", lambda *args: "c" * 64)
    details = {
        "Config": {"Image": OLD, "Env": ["APP_VERSION=1.4.0", "SZOP_RELEASE_PANEL=true"]},
        "State": {"Health": {"Status": "healthy"}}, "Image": "sha256:abc",
        "Mounts": [
            {"Destination": "/app/data", "Source": str(host.ROOT / "data")},
            {"Destination": "/run/szop-updater", "Source": str(host.STATE), "RW": False},
        ],
    }
    monkeypatch.setattr(host, "docker", lambda *args: json.dumps([details]))
    assert host.live("szop-app") == ("1.4.0", OLD, "sha256:abc")
    details["Mounts"][1]["RW"] = True
    with pytest.raises(ValueError):
        host.live("szop-app")
    details["Mounts"][0]["Source"] = str(tmp_path)
    with pytest.raises(ValueError):
        host.live("szop-backup")
