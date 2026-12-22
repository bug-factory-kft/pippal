"""Launch the REAL PipPal desktop app for one journey and hand out a driver.

``launched_real_app`` is the only place that starts, attaches to, records and
tears down the app; the fixtures in ``conftest.py`` and the phase modules only
say how their profile differs. See ``conftest.py`` for the technique.
"""

from __future__ import annotations

import contextlib
import importlib
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import urllib.request
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import _journey_voice
from _journey_helpers import bridge_call
from _journey_wait import HANG_GUARD_MS, HANG_GUARD_S, AppFailed, wait_until

CHECKOUT = Path(__file__).resolve().parents[2]
LAUNCHER = Path(__file__).resolve().parent / "app_launcher.py"

EVIDENCE_ENV = "PIPPAL_JOURNEY_EVIDENCE_DIR"
# "0" turns the trace and the screen video off. They compete with the app for
# the same cores, so a gate that throws them away must not pay for them.
RECORD_ENV = "PIPPAL_JOURNEY_RECORD"


@dataclass
class RealApp:
    """Handle to the running real PipPal desktop app + its driven page."""

    profile: Path
    cdp_port: int
    cmd_port: int
    cmd_token: str
    proc: subprocess.Popen
    log_path: Path
    playback_log: Path
    bridge_base: str = ""
    browser: Any = None
    page: Any = None
    cdp_version: dict = field(default_factory=dict)
    _pw: Any = field(default=None, repr=False)

    # ----- waiting -----------------------------------------------------

    def exited(self) -> str | None:
        code = self.proc.poll()
        return None if code is None else f"the app process exited (code {code})"

    def wait_until(
        self,
        condition: Callable[[], Any],
        *,
        what: str,
        failed: Callable[[], str | None] | None = None,
        progress: Callable[[], Any] | None = None,
    ) -> Any:
        """``_journey_wait.wait_until`` that also notices the app's exit."""

        def _failed() -> str | None:
            return self.exited() or (failed() if failed is not None else None)

        return wait_until(condition, what=what, failed=_failed, progress=progress)

    # ----- the app's own state -----------------------------------------

    def bridge(self, method: str, *args: Any) -> Any:
        return bridge_call(self.bridge_base, method, *args)

    def state(self) -> dict:
        return self.bridge("engine_state")

    def app_log(self) -> str:
        try:
            return self.log_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""

    def sounds(self) -> list[dict]:
        """Every chunk whose sound the app has started so far."""
        return _journey_voice.read_playback_journal(self.playback_log)

    def read_over(self, text: str) -> str | None:
        """Say so if the read of ``text`` has begun and is not running now.

        The engine marks itself busy before it puts the text into the
        history, so "in the history and not busy" can only mean "over"."""
        if text.strip() not in self.bridge("get_history"):
            return None
        if self.state().get("is_speaking"):
            return None
        return "the read ended; the app log says:\n" + self.app_log()[-1500:]

    def wait_for_sound(self, text: str, *, chunk: int, after: int = 0) -> dict:
        """Wait until the app starts the sound of ``chunk`` of ``text``.

        ``after`` skips the sounds that were there before the test acted.
        Fails at once when the app plays another chunk instead, or when the
        read ends without a sound (synthesis failed)."""

        def _started() -> dict | None:
            new = self.sounds()[after:]
            if not new:
                return None
            assert new[0]["chunk"] == chunk, (
                f"the app played chunk {new[0]['chunk']}, not {chunk}"
            )
            return new[0]

        return self.wait_until(
            _started,
            what=f"the sound of chunk {chunk}",
            failed=lambda: self.read_over(text),
        )

    # ----- windows -----------------------------------------------------

    def connect(self) -> None:
        """(Re-)establish the Playwright CDP connection.

        Each pywebview window is its OWN CDP ``page`` target on the
        SAME WebView2 browser endpoint. Playwright's
        ``connect_over_cdp`` snapshots the target set at connect time
        and does not surface windows the real app opened *after* that
        — but a FRESH ``connect_over_cdp`` to the same endpoint
        enumerates *all* current real windows. Reconnecting is
        therefore how we follow the user opening a second real window
        (proven directly: a re-connect lists both the onboarding and
        the freshly-opened Voices window). We are still driving the
        genuine pywebview windows of the launched app — only the
        client-side CDP attachment is refreshed.
        """
        old = self.browser
        self.browser = self._pw.chromium.connect_over_cdp(
            f"http://127.0.0.1:{self.cdp_port}", timeout=HANG_GUARD_MS
        )
        for ctx in self.browser.contexts:
            ctx.set_default_timeout(HANG_GUARD_MS)
        if old is not None:
            with contextlib.suppress(Exception):
                old.close()

    def _find_page(self, marker: str) -> Any:
        # CDP lists the most-recently-created target last, so the LAST match
        # is the fresh window after a close + reopen.
        found = None
        for ctx in self.browser.contexts:
            for page in ctx.pages:
                if marker in (page.url or ""):
                    found = page
        return found

    def reattach_page(self, view_hint: str | None = None) -> Any:
        """Attach to the live window of ``view=<view_hint>`` (any app window
        without a hint) and wait for it if the app is still opening it."""
        marker = f"view={view_hint}" if view_hint else "/index.html"

        def _attached() -> Any:
            page = self._find_page(marker)
            if page is None:
                from playwright.sync_api import Error as PlaywrightError

                try:
                    self.connect()
                except PlaywrightError:
                    return None  # e.g. a target that closed meanwhile
                page = self._find_page(marker)
            return page

        self.page = self.wait_until(_attached, what=f"an app window with {marker}")
        return self.page

    def wait_surface(self, view: str) -> Any:
        """Attach to ``view`` and wait for its first complete render."""
        page = self.reattach_page(view_hint=view)
        # api.js sets body[data-ready=<view>] only then. "attached" needs no
        # painted frame, so it also holds for a covered window.
        page.wait_for_selector(f'body[data-ready="{view}"]', state="attached")
        return page


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _repoint_paths(profile: Path) -> None:
    """Point the pytest process's pippal helpers at ``profile``.

    ``pippal.paths`` in THIS process derived its constants at import from
    whatever env existed then. The launched subprocess reads
    ``PIPPAL_DATA_DIR`` fresh, so it is already correct there."""
    values = {
        "DATA_ROOT": profile,
        "VOICES_DIR": profile / "voices",
        "CONFIG_PATH": profile / "config.json",
        "HISTORY_PATH": profile / "history.json",
        "TEMP_DIR": profile / "temp",
    }
    for name in ("paths", "config", "voices", "onboarding"):
        module = importlib.import_module(f"pippal.{name}")
        for attr, value in values.items():
            if hasattr(module, attr):
                setattr(module, attr, value)


def _cdp_version(port: int) -> dict:
    with urllib.request.urlopen(
        f"http://127.0.0.1:{port}/json/version", timeout=HANG_GUARD_S
    ) as r:
        return json.loads(r.read())


def _start_recorder(app: RealApp, evidence: Path, name: str) -> Any:
    from _recording import JourneyRecorder

    recorder = JourneyRecorder(evidence / "journey-recordings", name)
    recorder.start(app.page.context, app.page)
    return recorder


def _save_evidence(app: RealApp, evidence: Path, name: str, notes: list[str]) -> None:
    """Drop a screenshot of the live window and the app's own log into the
    evidence dir. Best-effort: it decides nothing about the journey."""
    out = evidence / "journey-windows"
    out.mkdir(parents=True, exist_ok=True)
    (out / f"{name}.app.log").write_text(
        app.app_log(), encoding="utf-8", errors="replace"
    )
    (out / f"{name}.cdp.json").write_text(
        json.dumps(app.cdp_version, indent=2), encoding="utf-8"
    )
    (out / f"{name}.recording.txt").write_text(
        "\n".join(notes) + "\n", encoding="utf-8"
    )
    if app.playback_log.exists():
        shutil.copy2(app.playback_log, out / f"{name}.playback.jsonl")
    if app.page is not None:
        # Its own short limit: a page that cannot be painted any more must
        # not hold up the teardown for the whole hang guard.
        app.page.screenshot(path=str(out / f"{name}.png"), timeout=8000)


@contextlib.contextmanager
def launched_real_app(
    name: str,
    *,
    prepare: Callable[[Path], None],
    stand_in_voice: bool = False,
) -> Iterator[RealApp]:
    """Launch ONE fresh real PipPal desktop app on a fresh profile.

    ``prepare(profile)`` fills the profile before the process starts and may
    skip the test. With ``stand_in_voice`` the app speaks with the stand-in
    voice (``_journey_voice.py``); otherwise with the real piper."""
    profile = Path(tempfile.mkdtemp(prefix="pippal-journey-"))
    evidence_dir = os.environ.get(EVIDENCE_ENV)
    app: RealApp | None = None
    recorder: Any = None
    notes = ["recording: not started"]
    pw: Any = None
    log_fh: Any = None
    try:
        os.environ["PIPPAL_DATA_DIR"] = str(profile)
        _repoint_paths(profile)
        for d in (profile / "voices", profile / "temp"):
            d.mkdir(parents=True, exist_ok=True)
        prepare(profile)

        cdp_port = _free_port()
        cmd_port = _free_port()
        token = "journey-" + os.urandom(8).hex()
        playback_log = profile / "journey-playback.jsonl"

        env = dict(os.environ)
        env["PIPPAL_JOURNEY_CDP_PORT"] = str(cdp_port)
        env[_journey_voice.PLAYBACK_LOG_ENV] = str(playback_log)
        env.pop(_journey_voice.VOICE_ENV, None)
        if stand_in_voice:
            env[_journey_voice.VOICE_ENV] = _journey_voice.STAND_IN
        # Hermetic IPC (already-landed opt-in core hooks; production never
        # sets these so command_server.py / open_file.py are unchanged).
        env["PIPPAL_CMD_SERVER_PORT"] = str(cmd_port)
        env["PIPPAL_CMD_SERVER_TOKEN"] = token
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"

        log_path = profile / "app.log"
        log_fh = open(log_path, "wb")
        proc = subprocess.Popen(
            [sys.executable, str(LAUNCHER)],
            cwd=str(CHECKOUT),
            env=env,
            stdout=log_fh,
            stderr=subprocess.STDOUT,
        )
        app = RealApp(
            profile=profile,
            cdp_port=cdp_port,
            cmd_port=cmd_port,
            cmd_token=token,
            proc=proc,
            log_path=log_path,
            playback_log=playback_log,
        )
        try:
            app.cdp_version = app.wait_until(
                lambda: _cdp_version(cdp_port), what="the WebView2 CDP endpoint"
            )
            from playwright.sync_api import sync_playwright

            pw = sync_playwright().start()
            app._pw = pw
            app.connect()
            app.reattach_page()
        except AssertionError as exc:
            raise AppFailed(f"{exc}\napp log:\n{app.app_log()[-3000:]}") from exc
        # The real app picked its own OS-assigned bridge port.
        app.bridge_base = app.page.url.split("/index.html")[0]

        if evidence_dir:
            if os.environ.get(RECORD_ENV, "1") == "0":
                notes = [f"recording: off ({RECORD_ENV}=0)"]
            else:
                with contextlib.suppress(Exception):
                    recorder = _start_recorder(app, Path(evidence_dir), name)

        yield app
    finally:
        # Recorder and evidence are best-effort and can never fail a journey.
        if recorder is not None:
            with contextlib.suppress(Exception):
                # The journey may have re-attached to a newer real window.
                recorder.stop(app.page.context, app.page)
            notes = recorder.notes
        if app is not None and evidence_dir:
            with contextlib.suppress(Exception):
                _save_evidence(app, Path(evidence_dir), name, notes)
        if app is not None and app.browser is not None:
            with contextlib.suppress(Exception):
                app.browser.close()
        if pw is not None:
            with contextlib.suppress(Exception):
                pw.stop()
        if app is not None:
            # The whole process tree: WebView2 runs in child processes.
            with contextlib.suppress(Exception):
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(app.proc.pid)],
                    capture_output=True,
                    timeout=HANG_GUARD_S,
                )
            with contextlib.suppress(Exception):
                app.proc.kill()
            with contextlib.suppress(Exception):
                app.proc.wait(timeout=HANG_GUARD_S)
        if log_fh is not None:
            log_fh.close()
        shutil.rmtree(profile, ignore_errors=True)
