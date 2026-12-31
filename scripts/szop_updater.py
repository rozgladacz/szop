"""Host-only SZOP release installer. Run with the supplied systemd unit."""
from __future__ import annotations

from contextlib import closing
import json
import logging
import os
import re
import shutil
import socketserver
import sqlite3
import stat
import subprocess
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

ROOT = Path("/srv/szop")
STATE = Path("/var/lib/szop-updater")
SOCKET = STATE / "control.sock"
STATUS = STATE / "status.json"
MAINTENANCE = STATE / "maintenance"
IMAGE = "ghcr.io/rozgladacz/szop"
SERVICES = ("szop-app", "szop-backup")
VERSION = re.compile(r"(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})")
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
LOCK = threading.Lock()
log = logging.getLogger("szop-updater")


def version(value):
    match = VERSION.fullmatch(value)
    if not match:
        raise ValueError("Invalid version")
    return tuple(map(int, match.groups()))


def fetch(url, **headers):
    request = urllib.request.Request(url, headers={"User-Agent": "szop-updater", **headers})
    with urllib.request.urlopen(request, timeout=8) as response:
        return json.loads(response.read(1024 * 1024))


def latest():
    release = fetch("https://api.github.com/repos/rozgladacz/szop/releases/latest")
    tag = release["tag_name"]
    if release["draft"] or release["prerelease"] or not tag.startswith("v"):
        raise ValueError("Not a stable release")
    target = tag[1:]
    version(target)
    token = fetch("https://ghcr.io/token?service=ghcr.io&scope=repository:rozgladacz/szop:pull")["token"]
    request = urllib.request.Request(
        f"https://ghcr.io/v2/rozgladacz/szop/manifests/{target}", method="HEAD",
        headers={"Authorization": "Bearer " + token,
                 "Accept": "application/vnd.oci.image.index.v1+json, application/vnd.docker.distribution.manifest.list.v2+json"},
    )
    with urllib.request.urlopen(request, timeout=8) as response:
        digest = response.headers["Docker-Content-Digest"]
    if not DIGEST.fullmatch(digest):
        raise ValueError("Invalid image digest")
    return {"version": target, "digest": digest}


def docker(*args, timeout=300):
    return subprocess.run(
        ["docker", *args], cwd=ROOT, timeout=timeout, check=True,
        text=True, capture_output=True,
    ).stdout.strip()


def compose(*args):
    return docker("compose", "-f", "docker-compose.yml", "-f", "docker-compose.updater.yml", *args)


def live(service):
    cid = compose("ps", "-q", service)
    if not re.fullmatch("[0-9a-f]{12,64}", cid):
        raise RuntimeError("Missing or ambiguous service")
    # Read only Docker metadata. Do not execute anything inside the container.
    details = json.loads(docker("inspect", cid))[0]
    if details["State"]["Health"]["Status"] != "healthy":
        raise RuntimeError("Service is not healthy")
    env = dict(item.split("=", 1) for item in details["Config"]["Env"] if "=" in item)
    mounts = {v["Destination"]: v for v in details["Mounts"]}
    validate_database(env, mounts["/app/data"]["Source"])
    if service == "szop-app":
        socket_mount = mounts["/run/szop-updater"]
        if socket_mount["RW"] or socket_mount["Source"] != str(STATE) or env.get("SZOP_RELEASE_PANEL") != "true":
            raise ValueError("Invalid release panel mount")
    current = env["APP_VERSION"]
    version(current)
    return current, details["Config"]["Image"], details["Image"]


def write_file(path, content, mode=0o600):
    temporary = path.with_suffix(".tmp")
    with temporary.open("wb") as handle:
        handle.write(content)
        handle.flush()
        os.fsync(handle.fileno())
    temporary.chmod(mode)
    os.replace(temporary, path)


def report(stage, busy=False):
    write_file(STATUS, json.dumps({"stage": stage, "busy": busy, "at": int(time.time())}).encode())


def read_status():
    if not STATUS.exists():
        return {"stage": "idle", "busy": False}
    return json.loads(STATUS.read_text())


def validate_database(env, source):
    if (source != str(ROOT / "data")
            or env.get("DB_URL", "sqlite:///./data/szop.db") not in {
                "sqlite:///./data/szop.db", "sqlite:////app/data/szop.db", "sqlite:///data/szop.db"
            } or env.get("DATA_DIR", "/app/data") not in {"data", "./data", "/app/data"}):
        raise ValueError("Custom database location")


def database():
    # The helper supports only the standard, explicitly verified SQLite layout.
    config = json.loads(compose("config", "--format", "json"))["services"]
    db = ROOT / "data" / "szop.db"
    if db.parent.is_symlink() or db.is_symlink() or not db.is_file():
        raise ValueError("Invalid database path")
    for service in SERVICES:
        cfg = config[service]
        mounts = {v["target"]: v for v in cfg["volumes"]}
        validate_database(cfg.get("environment", {}), mounts["/app/data"]["source"])
    return db


def check_db(conn):
    if conn.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
        raise RuntimeError("SQLite integrity check failed")
    units = set(conn.execute(
        "SELECT id, roster_id, unit_id, count, parent_roster_unit_id FROM roster_units"
    ))
    if conn.execute("SELECT 1 FROM cost_migrations WHERE version='quote-v4'").fetchone() is None:
        raise RuntimeError("Missing pricing migration")
    return units, set(conn.execute("PRAGMA foreign_key_check"))


def snapshot(db, dest):
    for suffix in ("", "-wal", "-shm", "-journal"):
        path = Path(str(db) + suffix)
        if path.is_symlink() or path.exists() and not stat.S_ISREG(path.stat().st_mode):
            raise ValueError("Unsafe SQLite path")
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as src:
        with closing(sqlite3.connect(dest)) as out:
            src.backup(out)
            return check_db(out)


def restart():
    compose("up", "-d", "--wait", "--wait-timeout", "150", *SERVICES)


def stop():
    compose("stop", *SERVICES)


def recover(db, backup):
    stop()
    for suffix in ("", "-wal", "-shm", "-journal"):
        path = Path(str(db) + suffix)
        if path.exists() or path.is_symlink():
            os.replace(path, backup / ("failed.db" + suffix))
    # Install a complete, verified file atomically, without following a new link in data/.
    restored = backup / "restore.db"
    shutil.copyfile(backup / "before.db", restored)
    os.chown(restored, 1000, 1000)
    os.replace(restored, db)
    write_file(ROOT / ".env", (backup / "before.env").read_bytes())
    restart()


def install(offer):
    """No client-supplied path, command, image or repository is ever executed."""
    report("checking", True)
    current, previous, old_id = live(SERVICES[0])
    if latest() != offer or version(offer["version"]) <= version(current):
        report("changed")
        return
    if live(SERVICES[1]) != (current, previous, old_id):
        raise RuntimeError("Service images differ")
    db = database()
    image = IMAGE + "@" + offer["digest"]
    env = (ROOT / ".env").read_bytes()
    pins = re.findall(rb"(?m)^SZOP_IMAGE=([^\r\n]+)", env)
    base, _, digest = previous.partition("@")
    if (pins != [previous.encode()] or base not in {IMAGE, IMAGE + ":" + current}
            or not DIGEST.fullmatch(digest) or db.parent.stat().st_dev != ROOT.stat().st_dev):
        raise ValueError("Expected a single, pinned image")
    report("pulling", True)
    docker("pull", image)
    new_id = docker("image", "inspect", "--format", "{{.Id}}", image)
    image_env = json.loads(docker("image", "inspect", "--format", "{{json .Config.Env}}", image))
    if new_id == old_id or "APP_VERSION=" + offer["version"] not in image_env:
        raise ValueError("Unexpected image")
    backup = Path(tempfile.mkdtemp(prefix=".deploy-", dir=ROOT))
    write_file(backup / "before.env", env)
    report("backup", True)
    MAINTENANCE.touch()
    changed = False
    try:
        stop()
        units, violations = snapshot(db, backup / "before.db")
        if (ROOT / ".env").read_bytes() != env:
            raise RuntimeError("Configuration changed")
        changed = True
        updated = re.sub(rb"(?m)^SZOP_IMAGE=[^\r\n]+", b"SZOP_IMAGE=" + image.encode(), env)
        write_file(ROOT / ".env", updated)
        report("installing", True)
        restart()
        if any(live(service) != (offer["version"], image, new_id) for service in SERVICES):
            raise RuntimeError("Running image differs from the release")
        updated_units, updated_violations = snapshot(db, backup / "after.db")
        if updated_units != units or updated_violations - violations:
            raise RuntimeError("Roster or foreign key check failed")
    except Exception:
        log.exception("Installation failed")
        if changed:
            recover(db, backup)
        else:
            restart()
        if any(live(service) != (current, previous, old_id) for service in SERVICES):
            raise RuntimeError("Recovery failed")
        MAINTENANCE.unlink()
        report("restored" if changed else "failed")
    else:
        MAINTENANCE.unlink()
        report("complete")


def worker(offer):
    try:
        install(offer)
    except Exception:
        log.exception("Release job failed")
        report("interrupted" if MAINTENANCE.exists() else "failed")
    finally:
        LOCK.release()


def dispatch(request):
    if not isinstance(request, dict):
        raise ValueError("Invalid request")
    if request == {"action": "status"}:
        return read_status()
    if LOCK.locked():
        return {"stage": "busy"} if request.get("action") == "start" else read_status()
    if MAINTENANCE.exists() or read_status().get("stage") == "interrupted":
        return {"stage": "interrupted"}
    if request == {"action": "check"}:
        return {**read_status(), "offer": latest()}
    if set(request) != {"action", "version", "digest"}:
        raise ValueError("Invalid request")
    if request["action"] != "start" or not DIGEST.fullmatch(request["digest"]):
        raise ValueError("Invalid request")
    version(request["version"])
    if not LOCK.acquire(blocking=False):
        return {"stage": "busy"}
    try:
        report("checking", True)
        threading.Thread(target=worker, args=({"version": request["version"], "digest": request["digest"]},)).start()
    except Exception:
        LOCK.release()
        raise
    return {"stage": "checking", "busy": True}


class RequestHandler(socketserver.StreamRequestHandler):
    timeout = 4

    def handle(self):
        try:
            result = dispatch(json.loads(self.rfile.readline(512)))
        except Exception:
            log.exception("Cannot process release request")
            result = {"stage": "unavailable"}
        self.wfile.write(json.dumps(result).encode() + b"\n")


def reconcile_status():
    if read_status().get("busy") or MAINTENANCE.exists():
        report("interrupted")


def main():
    os.umask(0o077)
    reconcile_status()
    SOCKET.unlink(missing_ok=True)
    with socketserver.UnixStreamServer(str(SOCKET), RequestHandler) as server:
        os.chown(SOCKET, 0, 1000)
        SOCKET.chmod(0o660)
        server.serve_forever()


if __name__ == "__main__":
    main()
