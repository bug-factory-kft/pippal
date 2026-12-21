"""Pause / resume / new read / navigation, checked by what the user hears.

Nothing here depends on how fast the machine is. The playback loop runs on a
virtual clock: it only wakes up when the test lets time pass (``advance``), so
between two ``advance`` calls every reader thread is parked at a known point.
Orderings that need another thread to act between two particular lines are
forced by hooks placed exactly there.

``Speaker`` stands in for ``winsound.PlaySound`` and keeps count of how many
seconds of each sentence were audible, so "heard exactly once" is a number.
"""

from __future__ import annotations

import threading
import wave
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from pippal import engine as engine_mod
from pippal import playback
from pippal.engine import TTSEngine
from pippal.web_ui.overlay_state import WebOverlay

_WATCHDOG_S = 30.0  # only ends a hung test, never decides a result
_CHUNK_S = 1.0
_RATE = 8_000


class VirtualClock:
    """``time`` for the reader threads; moves only inside ``advance``."""

    def __init__(self) -> None:
        self.now = 1_000.0
        self._cond = threading.Condition()
        self._live: set[int] = set()
        self._parked: dict[int, float] = {}
        self._free_run = False

    def time(self) -> float:
        return self.now

    monotonic = time

    def sleep(self, seconds: float) -> None:
        me = threading.get_ident()
        with self._cond:
            if self._free_run:
                return
            self._parked[me] = self.now + seconds
            self._cond.notify_all()
            self._cond.wait_for(lambda: self._free_run or me not in self._parked)
            self._parked.pop(me, None)

    def start(self, fn: Callable[..., Any], *args: Any) -> threading.Thread:
        """Run ``fn`` as a reader thread; return once it is parked or done."""

        def body() -> None:
            me = threading.get_ident()
            with self._cond:
                self._live.add(me)
            registered.set()
            try:
                fn(*args)
            finally:
                with self._cond:
                    self._live.discard(me)
                    self._cond.notify_all()

        registered = threading.Event()
        thread = threading.Thread(target=body, daemon=True)
        thread.start()
        assert registered.wait(_WATCHDOG_S)
        with self._cond:
            self._wait_settled()
        return thread

    def _wait_settled(self) -> None:
        assert self._cond.wait_for(lambda: self._live == set(self._parked), _WATCHDOG_S), (
            "a reader thread neither parked nor finished"
        )

    def advance(self, seconds: float) -> None:
        with self._cond:
            target = self.now + seconds
            while True:
                self._wait_settled()
                if not self._parked or min(self._parked.values()) > target:
                    self.now = target
                    return
                thread_id, wake = min(self._parked.items(), key=lambda item: item[1])
                self.now = max(self.now, wake)
                del self._parked[thread_id]
                self._cond.notify_all()

    def release_all(self) -> None:
        with self._cond:
            self._free_run = True
            self._cond.notify_all()


class Speaker:
    """The audio device: one sound at a time, a new one replaces the old."""

    def __init__(self, clock: VirtualClock) -> None:
        self._clock = clock
        self._playing: tuple[str, float, float] | None = None  # text, start, length
        self._heard: dict[str, float] = {}
        self.texts: dict[str, str] = {}  # wav stem -> sentence
        self.before_start: Callable[[], None] | None = None

    def _stop(self) -> None:
        if self._playing is None:
            return
        text, start, length = self._playing
        self._playing = None
        self._heard[text] = self._heard.get(text, 0.0) + min(length, self._clock.now - start)

    def play_sound(self, sound: str | None, _flags: int = 0) -> None:
        if sound is None:
            self._stop()
            return
        hook, self.before_start = self.before_start, None
        if hook is not None:
            hook()
        path = Path(sound)
        with wave.open(sound, "rb") as wav:
            length = wav.getnframes() / wav.getframerate()
        self._stop()
        self._playing = (self.texts[path.stem.split("_tail_")[0]], self._clock.now, length)

    @property
    def audible(self) -> str | None:
        """The sentence sounding right now, if any."""
        if self._playing is None:
            return None
        text, start, length = self._playing
        return text if self._clock.now - start < length else None

    def heard(self, text: str) -> float:
        total = self._heard.get(text, 0.0)
        if self._playing is not None and self._playing[0] == text:
            total += min(self._playing[2], self._clock.now - self._playing[1])
        return total


class Rig(SimpleNamespace):
    clock: VirtualClock
    speaker: Speaker
    overlay: WebOverlay
    engine: TTSEngine
    during_synth: dict[str, Callable[[], None]]
    diag: list[int]
    selection: list[str]

    def shows_paused(self) -> bool:
        return self.overlay.snapshot()["is_paused"]


@pytest.fixture()
def rig(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    clock = VirtualClock()
    speaker = Speaker(clock)
    overlay = WebOverlay({"show_overlay": True, "auto_hide_ms": 600_000})
    overlay._clock = clock.time
    engine = TTSEngine(
        MagicMock(),
        {"engine": "piper", "karaoke_offset_ms": 0},
        overlay_ref=lambda: overlay,
    )
    during_synth: dict[str, Callable[[], None]] = {}

    def synthesize(text: str, out_path: Path, backend: Any = None) -> bool:
        hook = during_synth.pop(text, None)
        if hook is not None:
            hook()
        speaker.texts[out_path.stem] = text
        with wave.open(str(out_path), "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(_RATE)
            wav.writeframes(b"\0\0" * int(_RATE * _CHUNK_S))
        return True

    selection: list[str] = []
    diag: list[int] = []
    monkeypatch.setattr(engine, "_synthesize", synthesize)
    monkeypatch.setattr(engine, "_get_backend", lambda: None)
    monkeypatch.setattr(engine, "_maybe_play_onboarding", lambda: False)
    monkeypatch.setattr(engine, "_activation_is_pending", lambda: False)
    monkeypatch.setattr(
        engine_mod.clipboard_capture,
        "capture_for_action",
        lambda _engine, _action: selection.pop(0),
    )
    monkeypatch.setattr(playback, "TEMP_DIR", tmp_path)
    monkeypatch.setattr(playback, "split_sentences", lambda text: text.split("|"))
    monkeypatch.setattr(playback, "time", clock)
    monkeypatch.setattr(engine_mod, "time", clock, raising=False)
    monkeypatch.setattr(playback.winsound, "PlaySound", speaker.play_sound)
    monkeypatch.setattr(
        playback, "emit_playback_chunk_diag", lambda **kw: diag.append(kw["chunk_index"])
    )
    yield Rig(
        clock=clock,
        speaker=speaker,
        overlay=overlay,
        engine=engine,
        during_synth=during_synth,
        diag=diag,
        selection=selection,
    )
    clock.release_all()
    engine.stop()


def _once() -> Any:
    return pytest.approx(_CHUNK_S, abs=1e-3)


def _assert_finished(rig: Rig) -> None:
    assert rig.engine.is_speaking is False
    assert rig.engine.is_paused is False
    snap = rig.overlay.snapshot()
    assert snap["overlay_state"] == "done"
    assert snap["is_paused"] is False


# ---------------------------------------------------------------------------
# A new read is always heard
# ---------------------------------------------------------------------------


def _new_read(rig: Rig, how: str, text: str) -> threading.Thread:
    if how == "read":
        return rig.clock.start(rig.engine._read_text_impl, text)
    if how == "replay":
        return rig.clock.start(rig.engine._replay_text_impl, text)
    if how == "selection":
        rig.selection.append(text)
        return rig.clock.start(rig.engine._speak_selection_impl)

    def extension_handler() -> None:
        # What an extension's action does: takes a token by itself, without
        # knowing about the pause flag.
        engine = rig.engine
        with engine.lock:
            engine.token += 1
            token = engine.token
            engine.is_speaking = True
        playback.synthesize_and_play(engine, text, token)

    assert how == "extension"
    return rig.clock.start(extension_handler)


@pytest.mark.parametrize("how", ["read", "replay", "selection", "extension"])
def test_new_read_during_a_pause_is_heard(rig: Rig, how: str) -> None:
    rig.clock.start(rig.engine._read_text_impl, "old")
    rig.clock.advance(0.4)
    rig.engine.pause_toggle()
    rig.clock.advance(0.4)
    assert rig.speaker.audible is None

    _new_read(rig, how, "new")
    assert rig.engine.is_paused is False
    assert rig.shows_paused() is False
    assert rig.overlay.snapshot()["overlay_state"] == "reading"
    rig.clock.advance(5.0)

    assert rig.speaker.heard("new") == _once()
    assert rig.speaker.heard("old") < _CHUNK_S  # the old read did not come back
    _assert_finished(rig)


def test_new_read_during_a_live_read_is_not_cut_by_the_old_loop(rig: Rig) -> None:
    """The old loop notices the cancellation after the new sound started; its
    clean-up must not leave the new read silent."""
    rig.clock.start(rig.engine._read_text_impl, "old")
    rig.clock.advance(0.4)
    rig.clock.start(rig.engine._read_text_impl, "new")
    assert rig.speaker.audible == "new"
    rig.clock.advance(5.0)

    assert rig.speaker.heard("new") == _once()
    _assert_finished(rig)


def test_pause_on_the_last_moment_does_not_outlive_the_read(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_wait = playback._wait_for_chunk_end

    def wait_then_pause(*args: Any, **kwargs: Any) -> playback.WaitResult:
        result = real_wait(*args, **kwargs)
        rig.engine.pause_toggle()  # after the last chunk, before "done"
        return result

    monkeypatch.setattr(playback, "_wait_for_chunk_end", wait_then_pause)
    rig.clock.start(rig.engine._read_text_impl, "old")
    rig.clock.advance(5.0)
    monkeypatch.setattr(playback, "_wait_for_chunk_end", real_wait)

    _assert_finished(rig)

    rig.clock.start(rig.engine._read_text_impl, "new")
    rig.clock.advance(5.0)
    assert rig.speaker.heard("new") == _once()
    _assert_finished(rig)


def test_pause_during_the_no_voice_clip_does_not_outlive_it(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pippal import onboarding

    clip_may_end = threading.Event()

    class GatedTimer(threading.Timer):
        def run(self) -> None:
            assert clip_may_end.wait(_WATCHDOG_S)
            self.function(*self.args, **self.kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(onboarding, "play_no_voice_clip", lambda overlay: 0.01)
        patched.setattr(engine_mod.threading, "Timer", GatedTimer)
        rig.engine._start_onboarding()
        timer = rig.engine._onboarding_timer
        assert timer is not None
        rig.engine.pause_toggle()
        assert rig.engine.is_paused is True
        clip_may_end.set()
        timer.join(_WATCHDOG_S)

    assert rig.engine.is_paused is False
    assert rig.engine.is_speaking is False
    assert rig.shows_paused() is False


# ---------------------------------------------------------------------------
# Queueing
# ---------------------------------------------------------------------------


def test_queueing_during_a_pause_keeps_the_pause(rig: Rig) -> None:
    rig.clock.start(rig.engine._read_text_impl, "first")
    rig.clock.advance(0.4)
    rig.engine.pause_toggle()
    rig.clock.advance(0.4)

    rig.selection.append("queued")
    rig.clock.start(rig.engine._queue_selection_impl)
    rig.clock.advance(3.0)
    assert rig.engine.queue_length() == 1
    assert rig.engine.is_paused is True
    assert rig.shows_paused() is True
    assert rig.speaker.audible is None
    assert rig.speaker.heard("queued") == 0.0

    rig.engine.pause_toggle()
    rig.clock.advance(5.0)
    assert rig.speaker.heard("first") == _once()
    assert rig.speaker.heard("queued") == _once()
    _assert_finished(rig)


def test_queueing_with_no_live_read_is_heard_despite_a_stale_pause(rig: Rig) -> None:
    with rig.engine.lock:
        rig.engine._is_paused = True
    rig.overlay.set_paused(True)

    rig.selection.append("queued")
    rig.clock.start(rig.engine._queue_selection_impl)
    rig.clock.advance(5.0)
    assert rig.speaker.heard("queued") == _once()
    _assert_finished(rig)


def test_queueing_after_an_empty_selection_is_heard(rig: Rig) -> None:
    """Read with nothing selected cancels the current read; the engine must
    then count as idle, or the queued text waits for a read that is gone."""
    rig.clock.start(rig.engine._read_text_impl, "old")
    rig.clock.advance(0.4)
    rig.engine.pause_toggle()
    rig.selection.append("")
    rig.clock.start(rig.engine._speak_selection_impl)
    rig.clock.advance(1.0)
    assert rig.engine.is_speaking is False
    assert rig.engine.is_paused is False
    assert rig.shows_paused() is False

    rig.selection.append("queued")
    rig.clock.start(rig.engine._queue_selection_impl)
    rig.clock.advance(5.0)
    assert rig.speaker.heard("queued") == _once()
    _assert_finished(rig)


# ---------------------------------------------------------------------------
# Pause while loading; resume at any moment
# ---------------------------------------------------------------------------


def test_pause_while_loading_holds_and_resume_plays_from_the_start(rig: Rig) -> None:
    rig.during_synth["text"] = rig.engine.pause_toggle
    rig.clock.start(rig.engine._read_text_impl, "text")
    rig.clock.advance(5.0)
    assert rig.engine.is_paused is True
    assert rig.shows_paused() is True
    assert rig.overlay.snapshot()["elapsed"] == 0.0
    assert rig.speaker.heard("text") == 0.0
    assert rig.diag == [], "a chunk that never sounded was reported as playing"

    rig.engine.pause_toggle()
    rig.clock.advance(5.0)
    assert rig.speaker.heard("text") == _once()
    assert rig.diag == [0]
    _assert_finished(rig)


def test_resume_before_the_wait_loop_first_looks_loses_nothing(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Paused while loading, resumed after ``_play_chunk`` skipped the sound
    but before the wait loop's first step."""
    real_wait = playback._wait_for_chunk_end

    def resume_then_wait(*args: Any, **kwargs: Any) -> playback.WaitResult:
        assert rig.engine.is_paused is True
        rig.engine.pause_toggle()
        return real_wait(*args, **kwargs)

    monkeypatch.setattr(playback, "_wait_for_chunk_end", resume_then_wait)
    rig.during_synth["text"] = rig.engine.pause_toggle
    rig.clock.start(rig.engine._read_text_impl, "text")
    rig.clock.advance(5.0)

    assert rig.speaker.heard("text") == _once()
    assert rig.diag == [0]
    _assert_finished(rig)


def _when_the_loop_shows_the_pause(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, action: Callable[[], None]
) -> list[bool]:
    """Run ``action`` between the reader's look at the pause flag and its
    ``set_paused(True)`` on the overlay."""
    real_set_paused = rig.overlay.set_paused
    test_thread = threading.current_thread()
    armed = [False]
    fired: list[bool] = []

    def set_paused(paused: bool) -> None:
        if paused and armed[0] and threading.current_thread() is not test_thread:
            armed[0] = False
            fired.append(True)
            action()
        real_set_paused(paused)

    def pause_during_load() -> None:
        rig.engine.pause_toggle()
        armed[0] = True

    monkeypatch.setattr(rig.overlay, "set_paused", set_paused)
    rig.during_synth["text"] = pause_during_load
    return fired


def test_resume_while_the_loop_is_showing_the_pause(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    fired = _when_the_loop_shows_the_pause(rig, monkeypatch, rig.engine.pause_toggle)
    rig.clock.start(rig.engine._read_text_impl, "text")
    assert fired == [True]
    rig.clock.advance(0.4)
    assert rig.engine.is_paused is False
    assert rig.shows_paused() is False
    assert rig.speaker.audible == "text"

    rig.clock.advance(5.0)
    assert rig.speaker.heard("text") == _once()
    _assert_finished(rig)


def test_stop_while_the_loop_is_showing_the_pause(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    fired = _when_the_loop_shows_the_pause(rig, monkeypatch, rig.engine.stop)
    rig.clock.start(rig.engine._read_text_impl, "text")
    assert fired == [True]
    rig.clock.advance(5.0)

    assert rig.speaker.heard("text") == 0.0
    # The raw overlay flag, not only the merged engine_state().
    assert rig.overlay.paused is False
    _assert_finished(rig)


def test_pause_between_the_check_and_the_sound_is_silent(rig: Rig) -> None:
    """The pause silences the output just before the sound starts."""
    rig.speaker.before_start = rig.engine.pause_toggle
    rig.clock.start(rig.engine._read_text_impl, "text")
    assert rig.engine.is_paused is True
    assert rig.speaker.audible is None
    rig.clock.advance(3.0)
    assert rig.speaker.heard("text") == 0.0

    rig.engine.pause_toggle()
    rig.clock.advance(5.0)
    assert rig.speaker.heard("text") == _once()
    _assert_finished(rig)


def test_pause_and_resume_between_two_polls_loses_nothing(rig: Rig) -> None:
    """The loop never sees the paused flag, only a sound that went silent."""
    rig.clock.start(rig.engine._read_text_impl, "text")
    rig.clock.advance(0.41)
    rig.engine.pause_toggle()
    rig.engine.pause_toggle()
    rig.clock.advance(5.0)
    assert rig.speaker.heard("text") == _once()
    _assert_finished(rig)


def test_pause_and_resume_mid_chunk_is_heard_exactly_once(rig: Rig) -> None:
    rig.clock.start(rig.engine._read_text_impl, "text")
    rig.clock.advance(0.41)
    rig.engine.pause_toggle()
    rig.clock.advance(2.0)
    assert rig.speaker.heard("text") == pytest.approx(0.41, abs=1e-3)
    rig.engine.pause_toggle()
    rig.clock.advance(5.0)
    assert rig.speaker.heard("text") == _once()
    _assert_finished(rig)


def test_pause_after_the_last_sample_does_not_replay_the_chunk(rig: Rig) -> None:
    """The loop waits a little past the end of the sound. A pause there holds,
    but there is nothing left of the chunk to play."""
    rig.clock.start(rig.engine._read_text_impl, "text")
    rig.clock.advance(_CHUNK_S + playback.CHUNK_DEADLINE_PAD_S / 2)
    assert rig.engine.is_speaking is True
    rig.engine.pause_toggle()
    rig.clock.advance(1.0)
    assert rig.engine.is_paused is True
    rig.engine.pause_toggle()
    rig.clock.advance(5.0)
    assert rig.speaker.heard("text") == _once()
    _assert_finished(rig)


# ---------------------------------------------------------------------------
# Navigation during a pause
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "button,target", [("prev_chunk", "a"), ("replay_chunk", "b"), ("next_chunk", "c")]
)
def test_navigation_during_a_pause_moves_but_stays_paused(
    rig: Rig, button: str, target: str
) -> None:
    rig.clock.start(rig.engine._read_text_impl, "a|b|c")
    rig.clock.advance(1.5)
    assert rig.speaker.audible == "b"
    rig.engine.pause_toggle()
    rig.clock.advance(0.4)
    heard_before = rig.speaker.heard(target)

    getattr(rig.engine, button)()
    rig.clock.advance(3.0)
    snap = rig.overlay.snapshot()
    assert rig.engine.is_paused is True
    assert snap["is_paused"] is True
    assert snap["chunk_text"] == target
    assert snap["overlay_state"] == "reading"
    assert rig.speaker.audible is None
    assert rig.speaker.heard(target) == heard_before

    rig.engine.pause_toggle()
    rig.clock.advance(0.2)
    assert rig.speaker.audible == target
    rig.clock.advance(_CHUNK_S)
    assert rig.speaker.heard(target) - heard_before == _once()
    rig.clock.advance(5.0)
    _assert_finished(rig)


# ---------------------------------------------------------------------------
# An extension cancels one read without a new token
# ---------------------------------------------------------------------------


class _OwnedRead:
    """A read an extension runs through a proxy with its own cancellation.

    Once cancelled, ``_is_cancelled`` says so although the token is still
    current, and writes to the engine are dropped.
    """

    def __init__(self, engine: TTSEngine) -> None:
        object.__setattr__(self, "engine", engine)
        object.__setattr__(self, "cancelled", threading.Event())

    def __getattr__(self, name: str) -> Any:
        return getattr(self.engine, name)

    def __setattr__(self, name: str, value: Any) -> None:
        if not self.cancelled.is_set():
            setattr(self.engine, name, value)

    def _is_cancelled(self, token: int) -> bool:
        return self.cancelled.is_set() or self.engine._is_cancelled(token)


def _owned_read(rig: Rig, text: str) -> tuple[_OwnedRead, threading.Thread]:
    owner = _OwnedRead(rig.engine)
    with rig.engine.lock:
        rig.engine.token += 1
        token = rig.engine.token
        rig.engine.is_speaking = True
    return owner, rig.clock.start(playback.synthesize_and_play, owner, text, token)


def test_extension_cancel_stops_the_sound_at_once(rig: Rig) -> None:
    owner, thread = _owned_read(rig, "first|second")
    rig.clock.advance(0.3)
    assert rig.speaker.audible == "first"

    owner.cancelled.set()
    rig.clock.advance(0.2)
    assert rig.speaker.audible is None
    rig.clock.advance(5.0)
    assert rig.speaker.heard("first") < 0.5
    assert rig.speaker.heard("second") == 0.0
    thread.join(_WATCHDOG_S)
    assert not thread.is_alive()


@pytest.mark.parametrize("cancel_first", [True, False], ids=["cancel-pause", "pause-cancel"])
def test_extension_cancel_around_a_pause_stays_silent_after_resume(
    rig: Rig, cancel_first: bool
) -> None:
    owner, thread = _owned_read(rig, "first|second")
    rig.clock.advance(0.3)
    steps = [owner.cancelled.set, rig.engine.pause_toggle]
    for step in steps if cancel_first else reversed(steps):
        step()
    rig.engine.pause_toggle()  # resume before the loop could look
    rig.clock.advance(5.0)

    assert rig.speaker.audible is None
    assert rig.speaker.heard("first") < 0.5
    assert rig.speaker.heard("second") == 0.0
    thread.join(_WATCHDOG_S)
    assert not thread.is_alive()
