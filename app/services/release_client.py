"""Client for the local, host-managed release service."""
import json
import re
import socket
from pathlib import Path

from .. import config

DIRECTORY = Path("/run/szop-updater")
VERSION = re.compile(r"(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})")


def request(action, **payload):
    if not config.RELEASE_PANEL:
        return {"stage": "disabled"}
    try:
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(28 if action == "check" else 4)
            sock.connect(str(DIRECTORY / "control.sock"))
            sock.sendall(json.dumps({"action": action, **payload}).encode() + b"\n")
            with sock.makefile("rb") as stream:
                return json.loads(stream.readline(2048))
    except (OSError, ValueError, AttributeError):
        return {"stage": "unavailable"}


def newer(offer):
    current = VERSION.fullmatch(config.APP_VERSION)
    target = VERSION.fullmatch(offer.get("version", ""))
    return bool(current and target and re.fullmatch("sha256:[a-f0-9]{64}", offer.get("digest", ""))
                and tuple(map(int, target.groups())) > tuple(map(int, current.groups())))
