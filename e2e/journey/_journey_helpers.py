"""Shared helpers for the Tier-2 journey tests.

These talk to the **real running app** — its live ``POST /bridge``
server (the same JSON endpoint the desktop UI uses) and its on-disk
profile — so a journey can assert a *real effect* (engine state,
config.json, installed voice files, history.json) on the actually
launched process, not a mock.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from _journey_wait import HANG_GUARD_S


class BridgeError(RuntimeError):
    """The running app answered a bridge call with an error."""


def bridge_call(base: str, method: str, *args: Any) -> Any:
    """Invoke a method on the REAL running app's bridge server.

    This is the exact JSON transport the live desktop UI uses
    (``POST /bridge``) — calling it here reads/acts on the genuine
    in-process engine/config/voices of the launched app, not a copy.
    """
    body = json.dumps({"method": method, "args": list(args)}).encode("utf-8")
    req = urllib.request.Request(
        f"{base}/bridge",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=HANG_GUARD_S) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        # An HTTPError is an OSError, which a wait takes for "not reachable
        # yet". But this is the app's answer, and it is final.
        answer = exc.read().decode("utf-8", errors="replace")
        raise BridgeError(f"bridge {method} -> {exc.code}: {answer}") from exc
    except OSError as exc:
        # "Refused" can mean "not up yet" and is left to the wait. An accepted
        # call without an answer is a hang of the app itself: name the call,
        # or the wait would blame whatever it happened to be waiting for.
        if isinstance(getattr(exc, "reason", exc), TimeoutError):
            raise BridgeError(
                f"the app hangs: bridge {method} did not answer in "
                f"{HANG_GUARD_S:.0f} s"
            ) from exc
        raise


def config_on_disk(profile: Path) -> dict:
    """Parse the real ``config.json`` the running app persisted."""
    cfg = profile / "config.json"
    if not cfg.exists():
        return {}
    try:
        return json.loads(cfg.read_text("utf-8"))
    except Exception:
        return {}


def history_on_disk(profile: Path) -> list:
    h = profile / "history.json"
    if not h.exists():
        return []
    try:
        data = json.loads(h.read_text("utf-8"))
    except Exception:
        return []
    if isinstance(data, dict):
        return data.get("history", []) or []
    return data if isinstance(data, list) else []


def installed_voice_files(profile: Path) -> list[str]:
    """Filenames of voices that have BOTH .onnx and .onnx.json on disk
    in the running app's real profile."""
    vdir = profile / "voices"
    if not vdir.exists():
        return []
    out = []
    for p in sorted(vdir.glob("*.onnx")):
        if (vdir / f"{p.name}.json").exists():
            out.append(p.name)
    return out
