"""Pytest fixtures for the PipPal **Tier-2 user-journey** suite.

==========================================================================
TWO-TIER MODEL — why this package exists separately from e2e/web
==========================================================================

* **Tier-1 (``e2e/web``)** — per-control real-effect E2E driven in
  *served / headless* mode (a local server + headless Chromium + the
  real ``/bridge`` backend). It is the **per-PR merge gate**
  (``ui-web-e2e.yml`` → required check *Web UI E2E (served, headless
  Chromium)*). It is fast, deterministic, runnable on the Session-0 CI
  runner, and is **not** modified by this package.

* **Tier-2 (this package, ``e2e/journey``)** — genuine *user-journey /
  use-case* tests that drive the **actually launched desktop app**: a
  real ``reader_app_web.py`` process, a real pywebview **WebView2**
  window appearing in the interactive logged-in session, attached to
  by Playwright over the Chrome DevTools Protocol and driven with real
  clicks / keystrokes on the real window. Each journey is framed by
  *why the user activates each control* and asserts a **real effect**
  at every step (disk / engine / state / overlay / history). It is the
  **release / journey lane**, run on-demand by the logged-in user (or a
  user-session scheduled task) via ``e2e/journey/run-journey.ps1`` — it
  CANNOT run on the Session-0 CI runner, which has no visible desktop.

==========================================================================
HOW A JOURNEY DRIVES THE REAL WINDOW
==========================================================================

``launched_real_app`` (``_journey_app.py``; the fixtures only choose the
profile) does, per journey:

1. allocate a fresh isolated ``PIPPAL_DATA_DIR`` temp profile (first-run
   journeys: NOT pre-seeded, so the real app shows its real onboarding
   surface; "already set up" journeys: pre-seeded via the ``seed=``
   request param);
2. allocate a free TCP port for the WebView2 CDP endpoint and a free
   port + random token for the hermetic IPC command server (the
   already-landed opt-in ``PIPPAL_CMD_SERVER_PORT`` /
   ``PIPPAL_CMD_SERVER_TOKEN`` core hooks — production never sets them,
   so ``command_server.py`` / ``open_file.py`` behaviour is unchanged);
3. spawn ``e2e/journey/app_launcher.py`` (a test-only shim that flips on
   ``webview.settings['REMOTE_DEBUGGING_PORT']`` and then calls the
   **unmodified** ``pippal.web_ui.app_web.main()``) as a fresh
   subprocess with that environment, from THIS checkout (its own
   ``src`` — never a globally installed pippal);
4. wait for the CDP ``/json/version`` endpoint, then Playwright
   ``chromium.connect_over_cdp`` and attach to the real pywebview page;
5. assert it really is the **real app** window (not headless): the CDP
   browser build string is ``Edg/...`` (the WebView2 runtime; headless
   Chromium reports ``HeadlessChrome``), the page URL is the app's
   ``http://127.0.0.1:<bridge>/index.html?view=...`` and the live DOM
   carries the app's ``#brand-name`` / ``data-ready`` markers;
6. yield a small ``RealApp`` handle (the connected page + helpers);
   Every wait goes through ``_journey_wait.wait_until``: it ends with
   the outcome, with a failure the app reports, or with the single hang
   guard. Playwright's default timeout is that same guard;
7. tear the app down cleanly (terminate the process tree, close the
   Playwright connection, delete the temp profile).

Journeys are independent and order-independent — every journey is its
own fresh real app instance + fresh profile.
"""

from __future__ import annotations

import logging
import os
import shutil
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

_THIS_DIR = Path(__file__).resolve().parent
CHECKOUT = _THIS_DIR.parents[1]

# Make the journey package dir importable so test modules can
# ``from _journey_helpers import ...`` regardless of pytest's rootdir.
if str(_THIS_DIR) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR))

# Make THIS checkout's src importable in the pytest process too, so the
# fixtures can use the real pippal.onboarding to pre-seed a profile with
# the exact schema the launched app's loader expects.
_SRC = CHECKOUT / "src"
if _SRC.is_dir() and str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from _journey_app import RealApp, launched_real_app  # noqa: E402

# ==========================================================================
# Human-readable step logging (mirrors e2e/web/conftest.py so a passing
# journey run narrates exactly what the real flow did).
# ==========================================================================

_STEP_LOG = logging.getLogger("e2e.journey.step")


class _StepLogger:
    """Concise per-journey step recorder.

    ``step("...")`` logs a user ACTION (``→``) with the *why*;
    ``step.check("...")`` logs an asserted REAL effect (``✓``);
    ``step.group("...")`` brackets a multi-step journey leg.
    """

    def __init__(self, log: logging.Logger, nodeid: str) -> None:
        self._log = log
        self._nodeid = nodeid
        self._depth = 0

    def _emit(self, mark: str, msg: str) -> None:
        indent = "  " * (self._depth + 1)
        self._log.info("%s%s %s", indent, mark, msg)

    def __call__(self, msg: str) -> None:
        self._emit("→", msg)

    def check(self, msg: str) -> None:
        self._emit("✓", msg)

    def info(self, msg: str) -> None:
        self._emit(" ", msg)

    class _Group:
        def __init__(self, outer: _StepLogger, msg: str) -> None:
            self._outer = outer
            self._msg = msg

        def __enter__(self) -> None:
            self._outer._emit("→", self._msg)
            self._outer._depth += 1

        def __exit__(self, *exc: object) -> None:
            self._outer._depth -= 1

    def group(self, msg: str) -> _StepLogger._Group:
        return _StepLogger._Group(self, msg)


@pytest.fixture
def step(request: pytest.FixtureRequest) -> _StepLogger:
    logger = _StepLogger(_STEP_LOG, request.node.nodeid)
    logger.info(f"start {request.node.name}")
    return logger


def pytest_configure(config: pytest.Config) -> None:
    """Scope the step-log formatting to the journey run ONLY.

    This conftest is loaded *only* when pytest collects ``e2e/journey``
    (the default ``pytest`` runs ``tests/`` and never imports this
    file), so configuring the live-log format here cannot affect the
    default suite or the Tier-1 ``e2e/web`` suite.
    """
    config.option.log_cli_format = "%(message)s"
    config.option.log_cli_date_format = "%H:%M:%S"
    if not config.getoption("log_cli_level"):
        config.option.log_cli_level = "INFO"
    config.addinivalue_line(
        "markers", "journey: a Tier-2 real-launched-app user-journey test"
    )


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item: pytest.Item) -> Iterator[None]:
    """Put the launched app's own log next to a failed journey step.

    On the CI runner the machine is reset after the job, so the job log is
    the only place where it survives."""
    outcome = yield
    report = outcome.get_result()
    if report.when != "call" or not report.failed:
        return
    for value in getattr(item, "funcargs", {}).values():
        if isinstance(value, RealApp):
            report.sections.append(
                ("Launched app log (tail)", value.app_log()[-6000:])
            )


@pytest.fixture(scope="session", autouse=True)
def require_live_windows() -> None:
    """Override the parent ``e2e/conftest.py`` Tk-live gate.

    That gate is for the Tk live-desktop suite. The journey suite has
    its own requirement: a Windows host with a *visible* interactive
    session (a real pywebview WebView2 window must be able to appear).
    It does NOT need ``PIPPAL_E2E_LIVE``; the runner script sets the
    journey-specific opt-in instead.
    """
    if sys.platform != "win32":
        pytest.skip("Tier-2 journeys drive the real Windows desktop app")
    if os.environ.get("PIPPAL_JOURNEY_LIVE") != "1":
        pytest.skip(
            "set PIPPAL_JOURNEY_LIVE=1 or run e2e/journey/run-journey.ps1 "
            "(Tier-2 needs a visible interactive desktop session)"
        )
    return None


# ==========================================================================
# Real launched-app harness
# ==========================================================================


def _seed_profile(profile: Path, seed: str) -> None:
    """Pre-seed a profile for an "already set up" journey.

    ``seed='first_run'`` (default) → leave the profile EMPTY: the real
    app then shows its genuine first-run onboarding surface (no
    activation marker, no voice).

    ``seed='activated'`` → write a *complete* ``first_run_activation``
    via the real ``pippal.onboarding`` so the schema matches the
    launched app's loader and onboarding is NOT force-shown.
    """
    if seed == "first_run":
        return
    if seed == "activated":
        from pippal.onboarding import (
            FirstRunActivationState,
            activation_state_path,
            save_activation_state,
        )

        save_activation_state(
            FirstRunActivationState(
                completed_at="2026-01-01T00:00:00Z",
                completed_with="sample",
                last_failure=None,
            ),
            path=activation_state_path(profile),
        )
        return
    raise ValueError(f"unknown profile seed: {seed!r}")


def _piper_repro_dir() -> Path | None:
    """Return the piper-repro root directory, or None if not available.

    Resolution order:

    1. ``PIPPAL_PIPER_REPRO_DIR`` environment variable — set this to
       the root of a local piper-repro directory to run journeys that
       need a real piper engine or voice.
    2. ``~/piper-repro`` — conventional default location.

    Returns ``None`` when neither location exists so callers can skip
    gracefully instead of failing with a hardcoded path.
    """
    env_val = os.environ.get("PIPPAL_PIPER_REPRO_DIR")
    if env_val:
        return Path(env_val)
    default = Path.home() / "piper-repro"
    if default.exists():
        return default
    return None


def _install_cached_piper(profile: Path) -> Path:
    """Make the launched real app find a REAL piper engine.

    Set ``PIPPAL_PIPER_REPRO_DIR`` to the root of a local piper-repro
    directory (must contain ``piper/piper.exe``) to enable this step.
    Falls back to ``~/piper-repro`` if unset; skips the test when
    neither location exists.
    """
    dst = CHECKOUT / "piper"
    if (dst / "piper.exe").exists():
        return dst / "piper.exe"
    repro = _piper_repro_dir()
    if repro is None:
        pytest.skip(
            "real piper engine not available: set PIPPAL_PIPER_REPRO_DIR "
            "to the piper-repro root (must contain piper/piper.exe) "
            "to run this test"
        )
    src = repro / "piper"
    if not (src / "piper.exe").exists():
        pytest.skip(
            f"piper runtime not found at {src}; set PIPPAL_PIPER_REPRO_DIR "
            "to a directory containing piper/piper.exe to run this test"
        )
    shutil.copytree(src, dst, dirs_exist_ok=True)
    return dst / "piper.exe"


def _install_cached_voice(profile: Path) -> str:
    """Copy the locally-cached real ``en_US-ryan-high`` voice.

    Set ``PIPPAL_PIPER_REPRO_DIR`` to the root of a local piper-repro
    directory (must contain ``voices/``) to enable this step.
    Falls back to ``~/piper-repro`` if unset; skips the test when
    neither location exists.
    """
    from pippal.paths import VOICES_DIR

    repro = _piper_repro_dir()
    if repro is None:
        pytest.skip(
            "real voice not available: set PIPPAL_PIPER_REPRO_DIR "
            "to the piper-repro root (must contain voices/) "
            "to run this test"
        )
    src_dir = repro / "voices"
    VOICES_DIR.mkdir(parents=True, exist_ok=True)
    name = "en_US-ryan-high.onnx"
    for fn in (name, f"{name}.json"):
        s = src_dir / fn
        if not s.exists():
            pytest.skip(
                f"cached voice file missing: {s}; set "
                "PIPPAL_PIPER_REPRO_DIR to a directory containing "
                "voices/en_US-ryan-high.onnx to run this test"
            )
    for fn in (name, f"{name}.json"):
        shutil.copy2(src_dir / fn, VOICES_DIR / fn)
    return name


@pytest.fixture
def real_app(request: pytest.FixtureRequest) -> Iterator[RealApp]:
    """Launch ONE fresh real PipPal desktop app for THIS journey.

    Parametrise via ``@pytest.mark.parametrize`` or an indirect marker
    using ``request.param`` keys:

    * ``seed``: ``'first_run'`` (default — empty profile, real
      onboarding shows) or ``'activated'`` (activation pre-seeded).
    * ``with_piper``: ``True`` to copy the cached real piper into the
      checkout so the engine can really synthesise.
    * ``with_voice``: ``True`` to copy the cached real
      ``en_US-ryan-high`` voice into the fresh profile.
    * ``stand_in_voice``: ``True`` to let the app speak with the stand-in
      voice instead of running piper (``_journey_voice.py``). For journeys
      that need a read, but are not about speech synthesis. The piper and
      voice files are still needed: the app's readiness checks are real.
    """
    param: dict[str, Any] = getattr(request, "param", {}) or {}

    def _prepare(profile: Path) -> None:
        _seed_profile(profile, param.get("seed", "first_run"))
        if param.get("with_piper", False):
            _install_cached_piper(profile)
        if param.get("with_voice", False):
            _install_cached_voice(profile)

    with launched_real_app(
        request.node.name,
        prepare=_prepare,
        stand_in_voice=bool(param.get("stand_in_voice", False)),
    ) as app:
        yield app
