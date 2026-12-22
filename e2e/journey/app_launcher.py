"""Tier-2 journey harness: launch the REAL PipPal desktop app with the
WebView2 CDP endpoint enabled, then hand control to the unmodified
production ``main()``.

This is **not** production code and is **not** imported by the app. It
is the entry point the journey conftest spawns as a fresh subprocess
per journey (``py -3.11 e2e/journey/app_launcher.py``). It does four
additive things, none of which change app code:

1. Reads ``PIPPAL_JOURNEY_CDP_PORT`` (set by the conftest to a free
   port) and assigns it to ``webview.settings['REMOTE_DEBUGGING_PORT']``
   *before* ``webview.start()`` runs. pywebview's WebView2 backend
   appends ``--remote-debugging-port=<port>`` to the WebView2
   ``AdditionalBrowserArguments`` from that setting (see
   ``webview/platforms/edgechromium.py``), so the **real** pywebview
   window exposes a Chrome DevTools Protocol endpoint Playwright can
   ``connect_over_cdp`` to and drive with real clicks/keystrokes.

2. Imports ``main`` from the **journey checkout's own** ``src`` (the
   ``reader_app_web.py`` shim's sys.path rule) so the launched app is
   this branch's code, never a globally installed pippal.

3. Hands the environment to ``_journey_voice.arm``: a journey that is not
   about speech synthesis gets a stand-in voice through the official
   ``plugins.register_engine`` seam (``PIPPAL_JOURNEY_VOICE=stand-in``;
   unset means the real piper), and started chunks are written to a journal
   the test can wait on (``PIPPAL_JOURNEY_PLAYBACK_LOG``).

4. Calls the unmodified ``pippal.web_ui.app_web.main()``.

``PIPPAL_DATA_DIR`` (fresh per journey), ``PIPPAL_CMD_SERVER_PORT`` /
``PIPPAL_CMD_SERVER_TOKEN`` (the already-landed opt-in hermetic IPC
hooks) and any piper/voice placement are all arranged by the conftest
in the child's environment before this process starts.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

# Use THIS checkout's src (identical rule to reader_app_web.py) so the
# launched real app is the feat/web-ui-migration code, not a globally
# pip-installed pippal that happens to be importable on this machine.
_HERE = Path(__file__).resolve()
_CHECKOUT = _HERE.parents[2]
_SRC = _CHECKOUT / "src"
if _SRC.is_dir() and str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))


# Playwright starts its own Chromium with these switches, but it attaches to
# this WebView2, so they have to be passed here. Without them Chromium puts a
# covered or hidden window to sleep: it stops painting it and lowers the
# priority of its process. A page in that state answers a busy machine late
# or not at all, and which window covers which is chance in a test run.
_KEEP_WINDOWS_AWAKE = (
    "--disable-backgrounding-occluded-windows",
    "--disable-renderer-backgrounding",
    "--disable-background-timer-throttling",
)


def _enable_cdp() -> int:
    """Turn on the WebView2 remote-debugging endpoint on the REAL window.

    Returns the port so the caller can log it. Raises if the port env
    var is missing (the conftest always sets it; a bare manual run can
    export it too).
    """
    port_raw = os.environ.get("PIPPAL_JOURNEY_CDP_PORT")
    if not port_raw:
        raise SystemExit(
            "PIPPAL_JOURNEY_CDP_PORT not set — this launcher must be "
            "spawned by e2e/journey/conftest.py (or export the port)."
        )
    port = int(port_raw)

    import webview

    # pywebview reads this module-global setting when it builds the
    # WebView2 CreationProperties (before webview.start()). Setting it
    # here, in the launcher, leaves production app_web.py untouched.
    webview.settings["REMOTE_DEBUGGING_PORT"] = port
    # WebView2 appends the switches of this env var to the ones the app
    # passes. The port is here too, so the CDP endpoint comes up even if a
    # pywebview version differs.
    extra = os.environ.get("WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS", "").split()
    for flag in (f"--remote-debugging-port={port}", *_KEEP_WINDOWS_AWAKE):
        if flag not in extra:
            extra.append(flag)
    os.environ["WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS"] = " ".join(extra)
    return port


def main() -> None:
    port = _enable_cdp()
    # Visible breadcrumb in the app's stdout/stderr log the conftest
    # captures — proves the launcher armed CDP before the UI started.
    print(f"[journey-launcher] CDP armed on 127.0.0.1:{port}", flush=True)
    print(f"[journey-launcher] PIPPAL_DATA_DIR={os.environ.get('PIPPAL_DATA_DIR')}",
          flush=True)

    import _journey_voice

    from pippal.web_ui.app_web import main as app_main

    # After the import: importing pippal registers the real piper engine.
    print(f"[journey-launcher] {_journey_voice.arm(dict(os.environ))}", flush=True)

    app_main()


if __name__ == "__main__":
    main()
