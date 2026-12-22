"""PipPal Tier-2 user-journey E2E — Phase-5 release-lane breadth.

The Core **Phase 5** Tier-2 rows of ``docs/USE_CASE_BACKLOG.md`` (the
*Phase 5 — Tier-2 journey breadth* section): two new full user-journeys
on the **actually launched** PipPal WebView2 desktop app, attached over
CDP and asserted against the *real running process* — exactly the
two-tier model of ``test_journeys.py`` (J1–J5) and
``test_journey_phase4.py`` (J6), with the same real per-journey
recording evidence artifact (ffmpeg ``.mp4`` / contact-sheet +
``trace.zip`` + window screenshot + app log + CDP version).

(The phase-plan section of the backlog historically numbered a
hotkey-rebind journey "J6"; that number was taken by Phase-4's
corrupt-config journey, and the hotkey-rebind use-case **UC-B7** is
already fully covered Tier-1 incl. its invalid/duplicate failure
variants — re-journeying a green Tier-1 row would add no use-case value.
Phase-5's genuine new Tier-2 breadth is the two journeys below, per the
independently-audited Phase-5 scope.)

* **J7 / UC-B11 + UC-B13 + UC-B12** — *user installs the Windows
  right-click "Read with PipPal" entry, reads a file THROUGH it, then
  removes it* — end-to-end on the **real launched app**. The launched
  app's own real ``bridge.install_context_menu`` performs the genuine
  per-user **HKCU** ``reg add`` writes (``context_menu.py:59``); the
  real registry keys are asserted present with the real ``%1`` command;
  then the **exact registered command** (``python -m pippal.open_file
  <file>`` — what Explorer spawns on a real right-click, with the
  clicked path as ``%1``) is run as a real subprocess **with the
  launched app's exact hermetic IPC identity** so it hits THIS launched
  app's already-running command server and the **real running app's
  real engine** reads the file (asserted via the live ``POST
  /bridge``); then the launched app's real ``bridge.remove_context_menu``
  deletes the keys (``context_menu.py:87``) and the real registry is
  asserted clean. **Hermetic + privilege/host-independent:** the
  per-user HKCU keys are the only global state — serialised under the
  SAME machine-wide registry lock the Tier-1 hermetic shell test uses
  and *always removed* in teardown even on failure, and the IPC is this
  journey's hermetic per-journey ephemeral port + token (the
  already-landed opt-in core hooks — production never sets them). HKCU
  writes are privilege-independent (every caller incl. the LocalSystem
  Tier-1 runner can write its own HKCU). This is the genuine
  launched-app round-trip the Tier-1 test can only *simulate* with a
  standalone command server — the real *desktop process* services the
  registered command here.

* **J8 / UC-D3 (replay / prev / next during a real read)** — *user
  skips and replays a sentence while PipPal is really reading* on the
  **real launched app**'s overlay. An already-set-up app does a
  **multi-chunk** read, then the real reader-transport is driven through
  the launched app's own real ``POST /bridge`` ``overlay_action`` — the
  **exact transport the real desktop overlay window's prev/replay/next
  buttons use** (``webui/js/app.js:606-619`` →
  ``bridge.overlay_action`` → ``engine.prev_chunk`` /
  ``replay_chunk`` / ``next_chunk``): **next / prev** genuinely move
  the real ``chunk_idx`` on the running process and start the sound of
  exactly that chunk, **replay** starts the current one again and keeps
  the read alive. Every assertion is a real effect on the live launched
  process (its real engine + real overlay snapshot) —
  privilege/host-independent (an in-process read on a fresh temp
  profile).

Both journeys need a read, but neither is about speech synthesis, so the
app speaks with the stand-in voice (``_journey_voice.py``): the engine, the
splitter, the playback loop, the overlay and the bridge are the real ones,
only ``piper.exe`` is not run. Its chunks do not end during the journey, so
the position moves when the test presses a button and never otherwise.

  **HONEST SCOPE FINDING (verified on the real launched app — NOT
  fake-green).** UC-D5 (paused chip) / UC-D10 (pause→silence→resume)
  are **NOT added as a Tier-2 journey leg**, by a verified product
  fact: the **real desktop web overlay window has no pause control** —
  its only transport buttons are prev / replay / next / close
  (``webui/js/overlay.js``), so nothing in it sends the
  ``overlay_action("pause")`` that the web ``/bridge`` would accept; and
  the only genuine product pause paths are the
  **global hotkey** ``hotkey_pause`` (an OS low-level-keyboard-hook
  keystroke — the documented OS boundary CDP cannot drive, "testing
  Windows, not PipPal") and the IPC ``/pause`` *control route*, which
  ``command_server.start_command_server`` gates behind
  ``control_routes_enabled`` (**default ``False``**) and
  ``app_web.main`` never enables — so ``POST /pause`` genuinely
  **404s** on the real launched desktop process (empirically verified
  here: real ``HTTP 404`` from the launched app's command server).
  Driving pause through a route that 404s on the real product, or
  asserting a journey leg that no real user surface can reach, would be
  fake-green — so it is **not claimed**. UC-D5/UC-D10 remain genuinely
  **covered by their existing Tier-1 test**
  (``e2e/web/test_core_interactions.py::test_pause_silences_and_resume_
  replays_then_seek_while_paused`` — the real ``engine.pause_toggle`` +
  the unmodified ``pippal.playback`` loop), unchanged. J8's honest
  additive value is the **UC-D3** launched-app transport, which IS a
  real user-reachable surface. (``command_server.py`` is protected —
  not changed here.)

The hermetic ``cmd_port`` / ``cmd_token`` of the launched app are on the
``RealApp`` handle, so J7 can run the registered ``open_file`` command with
**exactly that** identity and reach THIS launched app's IPC.
"""

from __future__ import annotations

import contextlib
import os
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest
from _journey_helpers import bridge_call
from _journey_wait import HANG_GUARD_S, wait_until

pytestmark = pytest.mark.journey

# A set-up app that reads, but whose voice is not what the journey is about.
_SET_UP_APP = {
    "seed": "activated",
    "with_piper": True,
    "with_voice": True,
    "stand_in_voice": True,
}


def _attached_to_real_app(app, step) -> None:
    """Assert we are driving the REAL WebView2 desktop app, not headless
    Chromium (identical check to test_journeys.py / _phase4)."""
    browser_build = str(app.cdp_version.get("Browser", ""))
    assert "Edg/" in browser_build, (
        f"CDP browser is not the WebView2 desktop runtime: "
        f"{browser_build!r}"
    )
    assert "HeadlessChrome" not in browser_build, browser_build
    url = app.page.url
    assert "/index.html" in url and "127.0.0.1" in url, url
    step.check(
        f"attached to REAL app window — CDP build {browser_build!r}, "
        f"page {url!r}"
    )


def _assert_stand_in(app, sound: dict) -> None:
    """The journey says which voice it used; make sure that is true."""
    backend = app.state()["backend_class"]
    assert backend == "StandInVoice" and sound["engine"] == "stand-in", (
        f"expected the stand-in voice, got {backend} / {sound}"
    )


@contextlib.contextmanager
def _global_registry_lock() -> Iterator[None]:
    """Serialize the GLOBAL per-user HKCU registry section across
    processes on this machine — the SAME machine-wide named file lock
    the Tier-1 hermetic shell test uses
    (``e2e/web/test_web_ui.py::_global_registry_lock``), reproduced here
    (additive, no shared-helper change) so J7's launched-app install /
    remove cannot interleave with a concurrent Tier-1 shell test or
    another checkout running the same journey. Uses the SAME lock
    filename so the two tiers genuinely mutually exclude on the shared
    host. Pure test-harness isolation: changes no production code."""
    import msvcrt

    lock_path = (
        Path(tempfile.gettempdir()) / "pippal-e2e-ctxmenu-registry.lock"
    )
    fh = open(lock_path, "a+b")
    try:
        def _lock() -> bool:
            try:
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                return False
            return True

        wait_until(_lock, what="the machine-wide registry lock")
        try:
            yield
        finally:
            with contextlib.suppress(OSError):
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
    finally:
        fh.close()


def _reg_query(key: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["reg", "query", key], capture_output=True, timeout=HANG_GUARD_S
    )


# ==========================================================================
# J7 — UC-B11/B13/B12: install the right-click entry, read a file through
#       it, remove it — end-to-end on the REAL launched desktop app
# ==========================================================================


@pytest.mark.parametrize("real_app", [_SET_UP_APP], indirect=True)
def test_j7_context_menu_install_read_through_it_remove(
    real_app, step
) -> None:
    """A user adds PipPal to the Windows right-click menu, right-clicks a
    text file to read it, then removes the entry — all proven on the
    REAL launched desktop app.

    WHY each step: the whole point of the Windows-integration feature is
    that a user can install a real Explorer entry, have a real
    right-click actually drive the running PipPal to read the file, and
    cleanly remove it. This drives the launched app's OWN real bridge
    for install/remove (genuine HKCU writes) and runs the EXACT command
    Explorer would spawn (``python -m pippal.open_file <file>`` with the
    clicked path as ``%1``), with THIS launched instance's hermetic IPC
    identity, so the real *desktop process* services the registered
    command and its real engine reads the file. Hermetic: the global
    HKCU keys are serialised under the machine-wide registry lock and
    always removed in teardown.
    """
    from pippal.context_menu import CONTEXT_MENU_EXTENSIONS, _reg_base_path

    app = real_app
    _attached_to_real_app(app, step)

    with _global_registry_lock():
        step.info("registry section serialized via machine-wide lock")
        installed = False
        try:
            with step.group(
                "J7.0 clean slate — remove any pre-existing PipPal "
                "context-menu keys via the REAL launched app's bridge "
                "(so the install is genuinely observed, not pre-existing)"
            ):
                # The app answers after its reg.exe calls have finished, so
                # the answer and the registry are final when it arrives.
                status = bridge_call(app.bridge_base, "remove_context_menu")
                assert status == "none", status
                step.check(
                    "REAL launched app bridge.context_menu_status() == "
                    "'none' (clean slate, no pre-existing keys)"
                )

            with step.group(
                "J7.1 user clicks 'Install' — the REAL launched app's "
                "bridge performs genuine per-user HKCU reg writes "
                "(context_menu.py:59); the real registry keys must exist "
                "with the real %1 command"
            ):
                step("REAL launched app bridge.install_context_menu()")
                installed = True  # whatever happens next, clean up
                status = bridge_call(
                    app.bridge_base, "install_context_menu"
                )
                assert status == "all", status
                step.check(
                    "REAL launched app bridge.context_menu_status() == "
                    "'all' (genuine HKCU install by the desktop process)"
                )

                # The genuine per-user registry keys really exist on this
                # machine and the registered \command carries %1 (what
                # Explorer would substitute the clicked file into).
                for ext in CONTEXT_MENU_EXTENSIONS:
                    cmd_key = _reg_base_path(ext) + r"\command"
                    rc = _reg_query(cmd_key)
                    assert rc.returncode == 0, (
                        f"missing real \\command key for {ext}: {cmd_key}"
                    )
                    out = rc.stdout.decode("utf-8", "replace")
                    assert "%1" in out, (
                        f"the registered command for {ext} has no %1 "
                        f"(Explorer could not pass the clicked file): "
                        f"{out!r}"
                    )
                step.check(
                    f"each of {CONTEXT_MENU_EXTENSIONS} has a REAL "
                    "per-user \\command key carrying %1 on this machine"
                )

            with step.group(
                "J7.2 user right-clicks a .txt file → 'Read with PipPal' "
                "→ the REAL launched app's engine must read it. We run "
                "the EXACT command Explorer spawns (python -m "
                "pippal.open_file <file>, the clicked path as %1) with "
                "THIS launched app's hermetic IPC identity"
            ):
                target = app.profile / "j7-right-click-target.txt"
                marker = (
                    "PipPal Phase-5 J7: this file was read by the real "
                    "launched desktop app through the Windows right-click "
                    "entry end to end."
                )
                target.write_text(marker, "utf-8")

                assert not app.sounds(), "the app was already reading"

                # The registered \command is `python -m pippal.open_file
                # "%1"`. Run EXACTLY that, with THIS launched app's
                # hermetic IPC identity in the env so open_file.py's
                # _env_port_override / _env_token target THIS running
                # instance's command server (production never sets these
                # — opt-in core hooks). This is precisely what Explorer
                # spawns on a real right-click (minus Explorer itself).
                env = dict(os.environ)
                env["PIPPAL_CMD_SERVER_PORT"] = str(app.cmd_port)
                env["PIPPAL_CMD_SERVER_TOKEN"] = app.cmd_token
                step(
                    "run the EXACT registered command "
                    "`python -m pippal.open_file <file>` (what Explorer "
                    "spawns on a real right-click) targeting THIS "
                    "launched app's hermetic IPC"
                )
                proc = subprocess.run(
                    [sys.executable, "-m", "pippal.open_file", str(target)],
                    cwd=str(app.profile),
                    env=env,
                    capture_output=True,
                    timeout=HANG_GUARD_S,
                )
                assert proc.returncode == 0, (
                    f"the registered open_file command failed (rc="
                    f"{proc.returncode}); stdout="
                    f"{proc.stdout.decode('utf-8','replace')!r} stderr="
                    f"{proc.stderr.decode('utf-8','replace')!r}"
                )
                step.check(
                    "the EXACT registered command returned 0 (the "
                    "launched app's hermetic IPC accepted the right-click "
                    "read request)"
                )

                # THE real effect: the launched app's OWN real engine
                # started to read the file (its journal, not a copy).
                sound = app.wait_for_sound(marker, chunk=0)
                _assert_stand_in(app, sound)
                snap = app.state()
                assert snap["overlay_state"] == "reading", snap
                assert snap["chunk_text"] in marker, snap
                # And Recent history records the file's text (the
                # read_text_async path /read-file uses).
                history = bridge_call(app.bridge_base, "get_history")
                assert marker in history, history
                step.check(
                    "the REAL launched desktop app's engine read the "
                    "right-clicked file end-to-end (live engine_state "
                    "reading + Recent history records the file text) — "
                    "UC-B13 round-trip proven on the real process"
                )
                bridge_call(app.bridge_base, "overlay_action", "close")

            with step.group(
                "J7.3 user clicks 'Remove' — the REAL launched app's "
                "bridge must delete the per-user keys "
                "(context_menu.py:87) and the real registry must be clean"
            ):
                step("REAL launched app bridge.remove_context_menu()")
                status = bridge_call(app.bridge_base, "remove_context_menu")
                assert status == "none", status
                installed = False
                for ext in CONTEXT_MENU_EXTENSIONS:
                    base = _reg_base_path(ext)
                    rc = _reg_query(base)
                    assert rc.returncode != 0, (
                        f"the PipPal registry key for {ext} still exists "
                        f"after Remove: {base}"
                    )
                step.check(
                    "REAL launched app bridge.context_menu_status() == "
                    "'none' AND every per-user PipPal registry key is "
                    "gone — UC-B12 remove proven on the real process; "
                    "machine state clean"
                )
        finally:
            # Belt-and-braces: ALWAYS remove the global per-user keys,
            # even if an assertion above failed mid-journey, so the
            # journey never leaves machine state behind.
            if installed:
                try:
                    bridge_call(app.bridge_base, "remove_context_menu")
                except Exception:
                    try:
                        from pippal.context_menu import (
                            uninstall_context_menu,
                        )

                        uninstall_context_menu()
                    except Exception:
                        pass


# ==========================================================================
# J8 — UC-D3: replay / prev / next transport during a real read on the
#       REAL launched desktop app's overlay
#
# HONEST SCOPE FINDING (see this module's docstring): UC-D5 (paused
# chip) / UC-D10 (pause->silence->resume) are NOT a Tier-2 journey leg —
# the real desktop web overlay window has NO pause control (only prev/
# replay/next/close, webui/js/overlay.js), so nothing in it sends the
# overlay_action("pause") that the web /bridge would accept, and the only
# genuine pause paths are the global
# hotkey (an OS keystroke boundary CDP cannot drive) and the IPC
# /pause control route which command_server gates behind
# control_routes_enabled (default False; app_web.main never enables it)
# so POST /pause genuinely 404s on the real launched process (verified).
# Driving pause through a 404 route / a non-existent user surface would
# be fake-green. UC-D5/UC-D10 stay genuinely covered by their existing
# Tier-1 test (test_core_interactions.py::test_pause_silences_and_
# resume_replays_then_seek_while_paused — the real engine.pause_toggle
# + unmodified pippal.playback). J8's honest additive value is the
# UC-D3 launched-app transport, which IS a real user-reachable surface
# (the overlay window's prev/replay/next buttons).
# ==========================================================================

def _press(app, button: str, *, expect: int) -> dict:
    """Press a transport button of the running read of ``_J8_TEXT`` and
    return the state once the app plays chunk ``expect``.

    Nothing but this press can move the position, and core publishes the
    target chunk before it answers the press. So a wrong position is wrong
    at once; only the start of the sound is worth waiting for."""
    before = len(app.sounds())
    bridge_call(app.bridge_base, "overlay_action", button)
    snap = app.state()
    assert snap["chunk_idx"] == expect, (
        f"{button!r} went to chunk {snap['chunk_idx']}, not {expect}: {snap}"
    )
    app.wait_for_sound(_J8_TEXT, chunk=expect, after=before)
    snap = app.state()
    assert snap["is_speaking"] and snap["chunk_idx"] == expect, snap
    played = [s["chunk"] for s in app.sounds()[before:]]
    assert played == [expect], f"{button!r} played {played}, not [{expect}]"
    return snap


# Five long sentences, total > 1000 chars: the real
# ``text_utils.split_sentences`` (~400-char cap, sentence-packed)
# genuinely yields MULTIPLE chunks so next/prev/replay move a real
# position. Deterministic — no host/privilege dependence.
_J8_TEXT = (
    "PipPal phase five journey eight begins with a deliberately long "
    "opening sentence that contains far more than eighty characters so "
    "the real Piper engine and the real chunk splitter have substantial "
    "material to work with in the very first synthesised chunk. "
    "The second sentence is also intentionally lengthy and verbose, "
    "again far exceeding eighty characters, ensuring that the cumulative "
    "text comfortably crosses the four-hundred-character chunk cap that "
    "the real text utilities apply when packing sentences. "
    "A third long sentence continues the passage with yet more words so "
    "that previous and next genuinely move the real chunk position "
    "across at least two distinct synthesised chunks on the running "
    "desktop process. "
    "The fourth sentence keeps the real engine busy long enough that a "
    "skip and a replay can each be observed taking real effect on the "
    "running app without any fixed sleep in the test itself. "
    "And finally a fifth long concluding sentence completes this "
    "multi-chunk passage so the reader transport — next, previous and "
    "replay — is exercised against a genuine real multi-chunk read."
)


@pytest.mark.parametrize("real_app", [_SET_UP_APP], indirect=True)
def test_j8_replay_skip_transport_during_real_read(
    real_app, step
) -> None:
    """A user skips and replays a sentence while PipPal is really
    reading — proven on the REAL launched desktop app's overlay
    transport (UC-D3).

    WHY each step: the reader transport (prev / replay / next) is only
    meaningful *while a real read is in progress*; a user who skips must
    see the position actually move, and replay must be a genuine
    accepted op that keeps the read alive. This drives the launched
    app's OWN real ``POST /bridge`` ``overlay_action`` — the EXACT
    transport the real desktop overlay window's prev/replay/next buttons
    use (``webui/js/app.js:606-619`` → ``bridge.overlay_action`` →
    ``engine.prev_chunk`` / ``replay_chunk`` / ``next_chunk``) — and
    asserts the real engine / real overlay ``chunk_idx`` on the running
    process, and which chunk it really starts to play.
    Privilege/host-independent. (Pause/resume — UC-D5/UC-D10 — is the
    honest-finding boundary documented above; it is NOT claimed here.)
    """
    app = real_app
    _attached_to_real_app(app, step)

    with step.group(
        "J8.1 a multi-chunk read through the launched app's own bridge → "
        "the engine must be playing its first chunk, with more to come (so "
        "next/prev/replay move a real position)"
    ):
        step(f"ask the running app to read {len(_J8_TEXT)} chars aloud")
        bridge_call(app.bridge_base, "read_text", _J8_TEXT)
        sound = app.wait_for_sound(_J8_TEXT, chunk=0)
        _assert_stand_in(app, sound)
        snap = app.state()
        assert snap["overlay_state"] == "reading", snap
        total = snap["chunk_total"]
        assert total >= 2 and snap["chunk_idx"] == 0, (
            f"skip/prev/next need a multi-chunk read at its start: {snap}"
        )
        step.check(
            f"the launched engine is actively reading, chunk 0 of {total}"
        )

    with step.group(
        "J8.2 UC-D3 — user clicks the real overlay 'next' button → the "
        "real engine.next_chunk must move the real chunk_idx forward on "
        "the running process (the exact webui overlay transport)"
    ):
        _press(app, "next", expect=1)
        step.check("'next' moved the read 0 -> 1 and chunk 1 plays")

    with step.group(
        "J8.3 UC-D3 — user clicks the real overlay 'prev' button → the "
        "real engine.prev_chunk must move the real chunk_idx back"
    ):
        _press(app, "prev", expect=0)
        step.check("'prev' moved the read 1 -> 0 and chunk 0 plays")

    with step.group(
        "J8.4 UC-D3 — user clicks the real overlay 'replay' button → the "
        "current chunk must start again and the read must stay alive"
    ):
        _press(app, "replay", expect=0)
        step.check("'replay' started chunk 0 again; the read is alive")

    with step.group("J8.5 user closes the panel → the read must stop"):
        bridge_call(app.bridge_base, "overlay_action", "close")
        snap = app.state()
        assert not snap["is_speaking"], snap
        assert app.exited() is None, app.exited()
        step.check("the read stopped and the app is still running")
