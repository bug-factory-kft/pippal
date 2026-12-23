"""PipPal Tier-2 user-journey E2E — Phase-4 resilience journey.

The Core "Phase 4" Tier-2 row of ``docs/USE_CASE_BACKLOG.md``:

* **J6 / UC-B21** — corrupt-``config.json`` ``.bak``-rename recovery as
  a real launched-app journey. A returning user's ``config.json`` got
  corrupted (a truncated/garbled write, a disk glitch). They launch
  PipPal. The real app must **not** lose all settings or crash: the
  real ``pippal.config.load_config`` (``config.py:84-96``) detects the
  parse error, renames the bad file to ``config.json.bak`` (so the user
  can recover it), tells them in stderr, and returns the layered
  defaults — so the **real launched app** comes up cleanly on defaults
  and the ``.bak`` exists on disk.

This is the same two-tier model as ``test_journeys.py`` (J1–J5): a
**real launched** ``app_web.main()`` pywebview/WebView2 desktop window,
attached over CDP and asserted against the *real running process* (its
live ``POST /bridge`` config + its on-disk profile), with a real
per-journey recording artifact (ffmpeg ``.mp4`` / contact-sheet,
exactly as the conftest wires for J1–J5).

WHY its own fixture: the shared ``real_app`` fixture only knows the
``first_run`` / ``activated`` seeds, and the corrupt ``config.json`` has to
be there BEFORE the launched ``app_web.main()`` runs ``load_config()``,
which is exactly when the real recovery happens. ``corrupt_config_app``
goes through the same ``launched_real_app`` and only prepares the profile
differently. The seam is purely profile *content* (a corrupt file on disk),
identical for any caller — privilege/host-independent.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import pytest
from _journey_app import RealApp, launched_real_app
from _journey_helpers import bridge_call, config_on_disk

pytestmark = pytest.mark.journey


# A deliberately CORRUPT config.json: not valid JSON at all, so the real
# ``json.loads`` in ``pippal.config.load_config`` genuinely raises and
# the real recovery (.bak rename + layered defaults) genuinely runs. It
# also carries a recognisable marker so we can prove the EXACT bytes the
# user had were preserved into the .bak (not silently destroyed).
_CORRUPT_MARKER = "PIPPAL-UC-B21-CORRUPT-MARKER"
_CORRUPT_CONFIG_BYTES = (
    '{ "engine": "piper", "voice": "broken'  # unterminated string / object
    + f' {_CORRUPT_MARKER} <<< not valid JSON >>> \x00\x01\x02'
).encode("utf-8", "surrogatepass")


@pytest.fixture
def corrupt_config_app(request: pytest.FixtureRequest) -> Iterator[RealApp]:
    """Launch ONE fresh REAL PipPal desktop app whose profile already
    contains a CORRUPT ``config.json`` (written before the process
    starts, so the real ``load_config`` recovery genuinely runs at
    launch)."""

    def _corrupt(profile: Path) -> None:
        (profile / "config.json").write_bytes(_CORRUPT_CONFIG_BYTES)

    with launched_real_app(request.node.name, prepare=_corrupt) as app:
        yield app


def _attached_to_real_app(app: RealApp, step) -> None:
    """Assert we are driving the REAL desktop app, not headless Chromium
    (identical check to test_journeys.py's helper)."""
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


# ==========================================================================
# J6 — UC-B21: corrupt-config.json .bak-rename recovery (real launched app)
# ==========================================================================


def test_j6_corrupt_config_recovers_to_defaults_and_bak(
    corrupt_config_app, step
) -> None:
    """A returning user's ``config.json`` got corrupted. They launch
    PipPal — it must NOT crash or silently destroy their file: the real
    app comes up on the layered defaults and the corrupt file is
    preserved as ``config.json.bak`` so they can recover it.

    WHY each step: a real user whose config file is damaged (a power
    loss mid-write, a disk glitch) must still get a *working* PipPal,
    must not have their (possibly partially-recoverable) file silently
    deleted, and must not be shown a crash — that is the entire point of
    the ``load_config`` recovery (``config.py:84-96``). This asserts the
    REAL launched app's live config + its on-disk profile, not a mock.
    """
    app = corrupt_config_app
    _attached_to_real_app(app, step)

    profile: Path = app.profile
    config_path = profile / "config.json"
    bak_path = profile / "config.json.bak"

    with step.group(
        "J6.1 the real app launched at all — it did NOT crash on the "
        "corrupt config (a damaged file must never brick PipPal)"
    ):
        # Reaching _attached_to_real_app already proves the real
        # app_web.main() got past load_config() and rendered a real
        # window. Make the liveness explicit against the real process.
        assert app.proc.poll() is None, (
            f"the real app process exited (code {app.proc.returncode}) "
            f"— a corrupt config.json must NOT crash the launch; "
            f"app log:\n{app.app_log()[-2000:]}"
        )
        step.check(
            "the REAL launched app process is alive and rendered a real "
            "window despite the corrupt config.json (no crash)"
        )

    with step.group(
        "J6.2 the real load_config recovery renamed the corrupt file to "
        "config.json.bak (the user's bytes are preserved, not destroyed)"
    ):
        # The real load_config (config.py:89-91) does
        # path.replace(path + '.bak') on a parse error, before it opens any
        # window. We are attached to one, so there is nothing to wait for.
        assert bak_path.exists(), (
            f"config.json.bak was not created — the real load_config "
            f"recovery (config.py:89-91) did not run; "
            f"profile listing: {sorted(p.name for p in profile.iterdir())}"
        )
        # The .bak holds the user's EXACT original corrupt bytes (the
        # real recovery renames, it does not rewrite/sanitise) — so they
        # really can recover it.
        bak_bytes = bak_path.read_bytes()
        assert _CORRUPT_MARKER.encode() in bak_bytes, (
            "config.json.bak does not contain the user's original "
            "bytes — the recovery must PRESERVE the file, not "
            "regenerate it"
        )
        assert bak_bytes == _CORRUPT_CONFIG_BYTES, (
            "config.json.bak is not a byte-for-byte copy of the user's "
            "original corrupt file — the recovery must rename, not "
            "rewrite"
        )
        step.check(
            "REAL config.json.bak exists on disk and is a byte-for-byte "
            "copy of the user's original corrupt file "
            "(config.py:89-91) — their data is preserved, recoverable"
        )

    with step.group(
        "J6.3 the real app is running on the LAYERED DEFAULTS — the "
        "corrupt override did NOT leak into the live config"
    ):
        # The running app's OWN live config, read via the same real
        # POST /bridge transport the desktop UI uses (not a copy).
        live_cfg = bridge_call(app.bridge_base, "get_config")
        defaults = bridge_call(app.bridge_base, "get_defaults")
        assert isinstance(live_cfg, dict) and live_cfg, (
            f"the real bridge returned no live config: {live_cfg!r}"
        )
        # Every key the corrupt file tried to set must equal the real
        # layered default (recovery returned dict(defaults), not the
        # garbled data). 'voice' is the recognisable corrupt key.
        assert live_cfg.get("voice") == defaults.get("voice"), (
            f"the live 'voice' is {live_cfg.get('voice')!r}, not the "
            f"layered default {defaults.get('voice')!r} — the corrupt "
            f"config leaked into the running app"
        )
        assert live_cfg.get("engine") == defaults.get("engine"), (
            f"live 'engine'={live_cfg.get('engine')!r} != default "
            f"{defaults.get('engine')!r}"
        )
        # The corrupt marker must appear NOWHERE in the live config.
        assert _CORRUPT_MARKER not in json.dumps(live_cfg), (
            f"the corrupt marker leaked into the live config: "
            f"{live_cfg!r}"
        )
        step.check(
            "the REAL running app's live config equals the layered "
            "defaults (corrupt 'voice'/'engine' did NOT leak; the "
            "marker is absent) — load_config returned dict(defaults)"
        )

    with step.group(
        "J6.4 no corrupt config.json remains in place — only the "
        "recovered .bak (a fresh save would write clean defaults-only)"
    ):
        # After the real recovery, config.json was renamed AWAY. The app
        # may or may not have re-persisted (it only writes on a real
        # Save); whatever is at config.json now must NOT be the corrupt
        # bytes — the user is never silently left on a broken file.
        if config_path.exists():
            now_bytes = config_path.read_bytes()
            assert now_bytes != _CORRUPT_CONFIG_BYTES, (
                "config.json is STILL the original corrupt bytes — the "
                "recovery did not move it out of the way"
            )
            assert _CORRUPT_MARKER.encode() not in now_bytes, (
                "the corrupt marker is still in config.json — recovery "
                "did not replace/remove the bad file"
            )
            # If it exists it must be valid JSON (a real clean rewrite).
            parsed = json.loads(now_bytes.decode("utf-8"))
            assert isinstance(parsed, dict), parsed
            assert _CORRUPT_MARKER not in json.dumps(parsed)
            on_disk_note = "config.json was cleanly rewritten (valid JSON)"
        else:
            on_disk_note = (
                "config.json is absent (renamed to .bak; the app runs "
                "on in-memory defaults until a real Save)"
            )
        # Cross-check via the helper the other journeys use.
        disk_cfg = config_on_disk(profile)
        assert _CORRUPT_MARKER not in json.dumps(disk_cfg), disk_cfg
        step.check(
            f"no corrupt config.json remains — {on_disk_note}; the user "
            f"is on a working PipPal with their original file safe in "
            f".bak (UC-B21 proven on the REAL launched app)"
        )
