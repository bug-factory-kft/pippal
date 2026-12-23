"""A slow engine, prev/next presses and one-shot messages.

Uses the rig of ``test_pause_state_machine`` (virtual clock, counted audio).
Here the synth threads run on that clock too, so "the engine needs 30 s" costs
nothing and every ordering is exact.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from pippal import playback
from pippal.i18n import t
from pippal.timing import OVERLAY_MESSAGE_MS
from pippal.web_ui import overlay_state
from pippal.web_ui.overlay_state import WebOverlay
from pippal.web_ui.overlay_window import OverlayWindowController
from tests import test_pause_state_machine as machine

rig = machine.rig
Rig = machine.Rig
_CHUNK_S = machine._CHUNK_S
_once = machine._once
_assert_finished = machine._assert_finished

_NEVER = 1e9


@pytest.fixture()
def slow(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> dict[str, float]:
    """Seconds the engine needs per sentence (default none). Fill it in."""
    clock = rig.clock

    class ClockThread:
        def __init__(
            self, target: Callable[..., None], args: tuple[Any, ...] = (), daemon: bool = True
        ) -> None:
            self._thread = threading.Thread(target=self._body, args=(target, args), daemon=daemon)
            self._registered = threading.Event()

        def _body(self, target: Callable[..., None], args: tuple[Any, ...]) -> None:
            me = threading.get_ident()
            with clock._cond:
                clock._live.add(me)
            self._registered.set()
            try:
                target(*args)
            finally:
                with clock._cond:
                    clock._live.discard(me)
                    clock._cond.notify_all()

        def start(self) -> None:
            self._thread.start()
            assert self._registered.wait(machine._WATCHDOG_S)

        def is_alive(self) -> bool:
            return self._thread.ident in clock._live

        def join(self, timeout: float = _NEVER) -> None:
            give_up = clock.now + timeout
            while self.is_alive() and clock.now < give_up and not clock._free_run:
                clock.sleep(min(0.04, give_up - clock.now))

    seconds: dict[str, float] = {}
    synthesize = rig.engine._synthesize

    def slow_synthesize(text: str, out_path: Path, backend: Any = None) -> bool:
        if text in seconds:
            clock.sleep(seconds[text])
        return synthesize(text, out_path, backend=backend)

    monkeypatch.setattr(rig.engine, "_synthesize", slow_synthesize)
    monkeypatch.setattr(playback, "threading", SimpleNamespace(Thread=ClockThread))
    return seconds


def _runs(rig: Rig, reader: threading.Thread) -> bool:
    return reader.ident in rig.clock._live


# ---------------------------------------------------------------------------
# A slow engine never costs a sentence
# ---------------------------------------------------------------------------


def test_a_slow_sentence_is_waited_for_not_skipped(rig: Rig, slow: dict[str, float]) -> None:
    slow["b"] = 60.0
    rig.clock.start(rig.engine._read_text_impl, "a|b|c")
    rig.clock.advance(50.0)
    assert rig.speaker.heard("a") == _once()
    assert rig.speaker.heard("c") == 0.0, "the slow sentence was skipped"
    assert rig.engine.is_speaking is True

    rig.clock.advance(20.0)
    assert [rig.speaker.heard(text) for text in "abc"] == [_once()] * 3
    assert rig.diag == [0, 1, 2]
    _assert_finished(rig)


def _record_synths(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, broken: str = ""
) -> list[tuple[str, bool]]:
    """Every synth as (sentence, whether the reader's own thread ran it).
    The engine fails on the ``broken`` sentence."""
    synthesize = rig.engine._synthesize
    calls: list[tuple[str, bool]] = []
    reader: list[int] = []

    def recorded(text: str, out_path: Path, backend: Any = None) -> bool:
        reader.append(threading.get_ident())  # the first chunk is always the reader's
        calls.append((text, threading.get_ident() == reader[0]))
        return text != broken and synthesize(text, out_path, backend=backend)

    monkeypatch.setattr(rig.engine, "_synthesize", recorded)
    return calls


def test_a_failed_prefetch_is_retried_on_the_reader_thread(
    rig: Rig, slow: dict[str, float], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Extensions override ``_synthesize`` and note a failure they see on the
    reader's own thread. A sentence that fails twice is stepped over."""
    calls = _record_synths(rig, monkeypatch, broken="b")
    rig.clock.start(rig.engine._read_text_impl, "a|b|c")
    rig.clock.advance(5.0)
    assert calls == [("a", True), ("b", False), ("b", True), ("c", True)]
    assert rig.speaker.heard("c") == _once()
    assert rig.diag == [0, 2]
    _assert_finished(rig)


def test_a_sentence_nobody_prefetched_is_made_on_the_reader_thread(
    rig: Rig, slow: dict[str, float], monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _record_synths(rig, monkeypatch)
    loader: list[bool] = []
    rig.during_synth["c"] = lambda: loader.append(rig.overlay.snapshot()["is_synthesizing"])
    rig.clock.start(rig.engine._read_text_impl, "a|b|c")
    rig.clock.advance(0.3)
    rig.engine.next_chunk()
    rig.engine.next_chunk()
    rig.clock.advance(0.2)
    assert calls == [("a", True), ("b", False), ("c", True)]
    assert loader == [True]
    assert rig.speaker.audible == "c"
    assert rig.overlay.snapshot()["is_synthesizing"] is False


def test_a_sentence_never_has_two_writers(
    rig: Rig, slow: dict[str, float], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Replaying "a" gets to the prefetch of "b" again while it still runs."""
    slow["b"] = 30.0
    calls = _record_synths(rig, monkeypatch)
    rig.clock.start(rig.engine._read_text_impl, "a|b")
    for _ in range(3):
        rig.clock.advance(0.3)
        rig.engine.replay_chunk()
    rig.clock.advance(40.0)
    assert [text for text, _ in calls].count("b") == 1
    assert rig.speaker.heard("b") == _once()
    _assert_finished(rig)


def test_next_leaves_a_sentence_the_engine_never_delivers(
    rig: Rig, slow: dict[str, float]
) -> None:
    slow["b"] = _NEVER
    rig.clock.start(rig.engine._read_text_impl, "a|b|c")
    rig.clock.advance(3.0)
    assert rig.speaker.audible is None

    rig.engine.next_chunk()
    rig.clock.advance(0.2)
    assert rig.speaker.audible == "c"
    assert rig.overlay.snapshot()["overlay_state"] == "reading"


@pytest.mark.parametrize("how", ["stop", "new read"])
def test_a_hung_engine_does_not_hold_the_reader(
    rig: Rig, slow: dict[str, float], how: str
) -> None:
    slow["b"] = _NEVER
    reader = rig.clock.start(rig.engine._read_text_impl, "a|b|c")
    rig.clock.advance(3.0)

    if how == "stop":
        rig.engine.stop()
        assert rig.overlay.snapshot()["overlay_state"] == "done"
    else:
        rig.clock.start(rig.engine._read_text_impl, "new")
        assert rig.speaker.audible == "new"
    rig.clock.advance(playback.PREFETCH_DRAIN_S + 0.2)
    assert not _runs(rig, reader)
    rig.clock.advance(5.0)
    assert rig.speaker.heard("c") == 0.0
    _assert_finished(rig)


@pytest.mark.parametrize("how", ["stop", "new read", "next, then stop"])
def test_a_slow_sentence_nobody_waits_for_leaves_no_wav(
    rig: Rig, slow: dict[str, float], tmp_path: Path, how: str
) -> None:
    """The wav is the sound of the user's text, and nothing else deletes it."""
    slow["b"] = 30.0
    rig.clock.start(rig.engine._read_text_impl, "a|b|c")
    rig.clock.advance(3.0)
    assert rig.speaker.audible is None  # waiting for "b"

    if how == "next, then stop":
        rig.engine.next_chunk()
        rig.clock.advance(0.2)
        assert rig.speaker.audible == "c"
    if how == "new read":
        rig.clock.start(rig.engine._read_text_impl, "new")
    else:
        rig.engine.stop()
    rig.clock.advance(40.0)
    assert [path.name for path in tmp_path.glob("*.wav")] == []


def test_waiting_for_a_sentence_asks_the_extension_hook(
    rig: Rig, slow: dict[str, float]
) -> None:
    """An extension cancels its own read: no new token, nothing signalled."""
    slow["b"] = _NEVER
    owner, reader = machine._owned_read(rig, "a|b|c")
    rig.clock.advance(3.0)
    assert _runs(rig, reader)
    owner.cancelled.set()
    rig.clock.advance(playback.PREFETCH_DRAIN_S + 0.2)
    assert not _runs(rig, reader)
    assert rig.speaker.heard("c") == 0.0


# ---------------------------------------------------------------------------
# prev/next: the loader never covers a playing sentence, no press is lost
# ---------------------------------------------------------------------------


def _during_the_press(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, call: str, action: Callable[[], None]
) -> list[bool]:
    """Run ``action`` just before the pressing thread's next ``call`` on the
    overlay goes through."""
    real = getattr(rig.overlay, call)
    test_thread = threading.current_thread()
    fired: list[bool] = []

    def hooked(*args: Any, **kwargs: Any) -> None:
        if not fired and threading.current_thread() is test_thread:
            fired.append(True)
            action()
        real(*args, **kwargs)

    monkeypatch.setattr(rig.overlay, call, hooked)
    return fired


@pytest.mark.parametrize("call", ["start_chunk", "set_state"])
def test_the_loader_does_not_cover_the_sentence_already_playing(
    rig: Rig, slow: dict[str, float], monkeypatch: pytest.MonkeyPatch, call: str
) -> None:
    """The reader gets plenty of time while the press is still talking to the
    overlay, so it takes the step if it already can."""
    rig.clock.start(rig.engine._read_text_impl, "a|b|c")
    rig.clock.advance(0.3)
    fired = _during_the_press(rig, monkeypatch, call, lambda: rig.clock.advance(0.2))
    rig.engine.next_chunk()
    assert fired == [True]
    rig.clock.advance(0.2)

    snap = rig.overlay.snapshot()
    assert rig.speaker.audible == "b"
    assert (snap["overlay_state"], snap["chunk_text"]) == ("reading", "b")


@pytest.mark.parametrize("how", ["ends", "is stopped"])
def test_a_press_while_the_read_goes_away_does_not_leave_the_loader(
    rig: Rig, slow: dict[str, float], monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    rig.clock.start(rig.engine._read_text_impl, "a")
    rig.clock.advance(0.3)

    def read_goes_away() -> None:
        if how == "is stopped":
            rig.engine.stop()
        rig.clock.advance(5.0)

    # The stop's own "done" comes from this thread too: hook start_chunk.
    fired = _during_the_press(rig, monkeypatch, "start_chunk", read_goes_away)
    rig.engine.next_chunk()
    assert fired == [True]
    rig.clock.advance(5.0)
    _assert_finished(rig)


def test_a_press_after_stop_does_nothing(rig: Rig, slow: dict[str, float]) -> None:
    rig.clock.start(rig.engine._read_text_impl, "a|b")
    rig.clock.advance(0.3)
    rig.engine.stop()
    rig.engine.next_chunk()
    rig.clock.advance(5.0)
    _assert_finished(rig)


def test_a_press_while_a_new_read_loads_does_not_act_on_the_old_one(
    rig: Rig, slow: dict[str, float]
) -> None:
    rig.clock.start(rig.engine._read_text_impl, "a|b")
    rig.clock.advance(0.3)
    seen: list[str] = []

    def press() -> None:
        rig.engine.next_chunk()
        seen.append(rig.overlay.snapshot()["overlay_state"])

    rig.during_synth["new"] = press
    rig.clock.start(rig.engine._read_text_impl, "new")
    assert seen == ["loading"]
    rig.clock.advance(5.0)
    assert rig.speaker.heard("new") == _once()
    _assert_finished(rig)


def test_stop_as_the_first_sentence_gets_ready_leaves_nothing_to_navigate(
    rig: Rig, slow: dict[str, float], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stop lands after the reader asked whether it is cancelled, before it
    publishes its sentences."""
    is_cancelled = rig.engine._is_cancelled
    armed: list[bool] = []

    def then_stop(token: int) -> bool:
        answer = is_cancelled(token)
        if armed:
            armed.clear()
            rig.engine.stop()
        return answer

    monkeypatch.setattr(rig.engine, "_is_cancelled", then_stop)
    rig.during_synth["a"] = lambda: armed.append(True)
    rig.clock.start(rig.engine._read_text_impl, "a|b")
    rig.engine.next_chunk()
    rig.clock.advance(5.0)
    assert rig.speaker.heard("a") == 0.0
    _assert_finished(rig)


def _press_between_two_chunks(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, after_play: int, press: Callable[[], None]
) -> None:
    """Press when ``_play_chunk`` has returned for the ``after_play``-th time
    but the loop has not moved on yet."""
    real = playback._play_chunk
    plays = [0]

    def play_then_press(*args: Any, **kwargs: Any) -> int | None:
        result = real(*args, **kwargs)
        plays[0] += 1
        if plays[0] == after_play:
            press()
        return result

    monkeypatch.setattr(playback, "_play_chunk", play_then_press)


def test_a_second_next_while_the_first_is_being_taken_counts(
    rig: Rig, slow: dict[str, float], monkeypatch: pytest.MonkeyPatch
) -> None:
    _press_between_two_chunks(rig, monkeypatch, 1, rig.engine.next_chunk)
    rig.clock.start(rig.engine._read_text_impl, "a|b|c")
    rig.clock.advance(0.3)
    rig.engine.next_chunk()
    rig.clock.advance(0.3)
    assert rig.speaker.audible == "c"
    assert rig.speaker.heard("b") == 0.0
    rig.clock.advance(5.0)
    _assert_finished(rig)


def test_prev_on_the_last_moment_of_the_read_counts(
    rig: Rig, slow: dict[str, float], monkeypatch: pytest.MonkeyPatch
) -> None:
    _press_between_two_chunks(rig, monkeypatch, 2, rig.engine.prev_chunk)
    rig.clock.start(rig.engine._read_text_impl, "a|b")
    rig.clock.advance(10.0)
    assert rig.speaker.heard("a") == pytest.approx(2 * _CHUNK_S, abs=1e-3)
    assert rig.speaker.heard("b") == pytest.approx(2 * _CHUNK_S, abs=1e-3)
    _assert_finished(rig)


def test_two_presses_from_two_threads_add_up(
    rig: Rig, slow: dict[str, float], monkeypatch: pytest.MonkeyPatch
) -> None:
    second = threading.Thread(target=rig.engine.next_chunk, daemon=True)

    def press_again() -> None:
        second.start()
        second.join(0.2)  # its chance to overtake; the result may not depend on it

    rig.clock.start(rig.engine._read_text_impl, "a|b|c")
    rig.clock.advance(0.3)
    _during_the_press(rig, monkeypatch, "start_chunk", press_again)
    rig.engine.next_chunk()
    second.join(machine._WATCHDOG_S)
    rig.clock.advance(0.2)
    assert rig.speaker.audible == "c"


# ---------------------------------------------------------------------------
# One-shot messages stay for their time
# ---------------------------------------------------------------------------


class _Timers:
    """Stands in for ``threading.Timer`` in the overlay; fires on request."""

    def __init__(self) -> None:
        self.armed: Any = None
        timers = self

        class Timer:
            daemon = True

            def __init__(self, seconds: float, fn: Callable[..., None], args: Any = ()) -> None:
                self.seconds = seconds
                self.fire = lambda: fn(*args)

            def start(self) -> None:
                timers.armed = self

            def cancel(self) -> None:
                if timers.armed is self:
                    timers.armed = None

        self.Timer = Timer
        self.Lock = threading.Lock


@pytest.fixture()
def timers(monkeypatch: pytest.MonkeyPatch) -> _Timers:
    fake = _Timers()
    monkeypatch.setattr(overlay_state, "threading", fake)
    return fake


def _assert_message_runs_its_time(overlay: WebOverlay, timers: _Timers, message: str) -> None:
    snap = overlay.snapshot()
    assert (snap["overlay_state"], snap["overlay_message"]) == ("done", message)
    assert snap["is_synthesizing"] is False
    assert timers.armed.seconds == OVERLAY_MESSAGE_MS / 1000
    timers.armed.fire()
    snap = overlay.snapshot()
    assert (snap["overlay_state"], snap["overlay_message"]) == ("idle", "")


def _break_synth(rig: Rig, monkeypatch: pytest.MonkeyPatch, broken: str) -> None:
    synthesize = rig.engine._synthesize
    monkeypatch.setattr(
        rig.engine,
        "_synthesize",
        lambda text, path, backend=None: text != broken and synthesize(text, path),
    )


def test_synthesis_failed_stays_on_screen(
    rig: Rig, timers: _Timers, monkeypatch: pytest.MonkeyPatch
) -> None:
    _break_synth(rig, monkeypatch, "text")
    rig.clock.start(rig.engine._read_text_impl, "text")
    assert rig.engine.is_speaking is False
    _assert_message_runs_its_time(rig.overlay, timers, t("overlay.msg.synthesis_failed"))


def test_synthesis_failed_of_a_queued_text_stays_on_screen(
    rig: Rig, timers: _Timers, monkeypatch: pytest.MonkeyPatch
) -> None:
    _break_synth(rig, monkeypatch, "queued")
    rig.clock.start(rig.engine._read_text_impl, "text")
    rig.selection.append("queued")
    rig.clock.start(rig.engine._queue_selection_impl)
    rig.clock.advance(5.0)
    assert rig.speaker.heard("text") == _once()
    _assert_message_runs_its_time(rig.overlay, timers, t("overlay.msg.synthesis_failed"))


def test_no_text_selected_is_not_cut_by_the_end_of_the_read(rig: Rig, timers: _Timers) -> None:
    rig.clock.start(rig.engine._read_text_impl, "text")
    rig.clock.advance(0.9)
    rig.selection.append("")
    rig.clock.start(rig.engine._queue_selection_impl)
    rig.clock.advance(1.0)
    assert rig.engine.is_speaking is False
    _assert_message_runs_its_time(rig.overlay, timers, t("overlay.msg.no_text_selected"))


def test_a_message_whose_timer_is_gone_does_not_stay_for_good(rig: Rig, timers: _Timers) -> None:
    """Resuming restarts the sentence's clock, which cancels a pending hide."""
    rig.clock.start(rig.engine._read_text_impl, "text")
    rig.clock.advance(0.3)
    rig.engine.pause_toggle()
    rig.selection.append("")
    rig.clock.start(rig.engine._queue_selection_impl)
    rig.engine.pause_toggle()
    rig.clock.advance(0.2)
    assert timers.armed is None
    rig.clock.advance(5.0)
    assert rig.overlay.snapshot()["overlay_message"] == ""
    assert timers.armed.seconds == rig.overlay.config["auto_hide_ms"] / 1000
    _assert_finished(rig)


def test_the_end_of_a_read_drops_the_loader_under_a_message(timers: _Timers) -> None:
    overlay = WebOverlay({"show_overlay": True})
    overlay.show_message("message")
    overlay.begin_synth()
    overlay.set_state("done")
    _assert_message_runs_its_time(overlay, timers, "message")


def test_a_new_read_replaces_the_message_at_once(
    rig: Rig, timers: _Timers, monkeypatch: pytest.MonkeyPatch
) -> None:
    _break_synth(rig, monkeypatch, "text")
    rig.clock.start(rig.engine._read_text_impl, "text")
    seen: list[dict[str, Any]] = []
    rig.during_synth["new"] = lambda: seen.append(rig.overlay.snapshot())
    rig.clock.start(rig.engine._read_text_impl, "new")

    assert (seen[0]["overlay_state"], seen[0]["overlay_message"]) == ("loading", "")
    assert rig.overlay.snapshot()["overlay_state"] == "reading"
    assert timers.armed is None, "the old message could still hide the new read"
    rig.clock.advance(5.0)
    assert rig.speaker.heard("new") == _once()
    # An ordinary end: no message, the configured auto-hide.
    assert rig.overlay.snapshot()["overlay_message"] == ""
    assert timers.armed.seconds == rig.overlay.config["auto_hide_ms"] / 1000
    _assert_finished(rig)


def test_stop_does_not_leave_the_queued_message_behind(rig: Rig, timers: _Timers) -> None:
    rig.clock.start(rig.engine._read_text_impl, "text")
    rig.selection.append("queued")
    rig.clock.start(rig.engine._queue_selection_impl)
    assert rig.overlay.snapshot()["overlay_message"] == t("overlay.msg.queued", {"count": 1})
    rig.engine.stop()
    assert rig.overlay.snapshot()["overlay_message"] == ""
    assert timers.armed.seconds == rig.overlay.config["auto_hide_ms"] / 1000


def test_the_window_stays_open_for_the_message(timers: _Timers) -> None:
    window = OverlayWindowController({"show_overlay": True})
    calls: list[str] = []
    window.set_window_callbacks(lambda: calls.append("show"), lambda: calls.append("hide"))
    window.set_state("loading")
    window.show_message("message")
    window.set_state("done")
    assert calls == ["show"]
    timers.armed.fire()
    assert calls == ["show", "hide"]
