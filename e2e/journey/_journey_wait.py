"""The one wait of the Tier-2 journeys: for an outcome, not for a clock.

A journey step ends in one of three ways:

* the outcome it waits for is there -> it moves on at once;
* the app reports a failure (its process exited, the read ended, the page
  shows an error) -> it fails at once and says what the app reported;
* neither happens, ever -> the app hangs.

Only the last one needs a clock, and ``HANG_GUARD_S`` is that clock, for
every step and for every Playwright call. It says nothing about how fast
the app has to be, so do not tune it per test: a step that needs a shorter
or a longer limit is missing a signal, not a number.
"""

from __future__ import annotations

import http.client
import time
from collections.abc import Callable
from typing import Any

# Core gives one ``piper.exe`` run 180 s before it reports the synthesis as
# failed (``pippal/engines/piper.py``). The guard has to stay above that, so
# that a stuck engine is reported by the app itself and not by this clock.
HANG_GUARD_S: float = 240.0

# The same guard in the unit Playwright takes.
HANG_GUARD_MS: float = HANG_GUARD_S * 1000.0

# Pause between two looks. It only sets how soon an outcome is noticed.
POLL_S: float = 0.1

# "Not reachable right now". Anything else is a real answer or a bug in the
# test, and waiting longer would only hide it.
_NOT_YET = (OSError, http.client.HTTPException)


class AppFailed(AssertionError):
    """The app reported a failure while a journey waited for it."""


class AppHung(AssertionError):
    """The app neither got there nor reported a failure."""


def wait_until(
    condition: Callable[[], Any],
    *,
    what: str,
    failed: Callable[[], str | None] | None = None,
    progress: Callable[[], Any] | None = None,
) -> Any:
    """Return the first truthy value of ``condition``.

    ``failed`` returns a description as soon as the app has reported a
    failure, otherwise ``None``. ``progress`` returns any value that changes
    while a long job (a download) is moving: the hang guard then measures the
    time since the last change instead of the length of the job.
    """
    last: Any = None
    seen = _ask(progress)
    quiet_since = time.monotonic()
    while True:
        try:
            last = condition()
            if last:
                return last
        except _NOT_YET as exc:
            last = f"<{type(exc).__name__}: {exc}>"

        reason = _ask(failed)
        if reason:
            # The outcome may have arrived between the two questions.
            last = _ask(condition)
            if last:
                return last
            raise AppFailed(f"the app failed while waiting for {what}: {reason}")

        now = _ask(progress)
        if now != seen:
            seen = now
            quiet_since = time.monotonic()
        if time.monotonic() - quiet_since >= HANG_GUARD_S:
            raise AppHung(
                f"the app hangs: no {what} and no reported failure in "
                f"{HANG_GUARD_S:.0f} s (last look: {last!r})"
            )
        time.sleep(POLL_S)


def _ask(question: Callable[[], Any] | None) -> Any:
    if question is None:
        return None
    try:
        return question()
    except _NOT_YET:
        return None
