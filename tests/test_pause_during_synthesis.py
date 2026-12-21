"""Regression: a pause that lands while the first chunk is still being
synthesised must hold once the audio is ready.

Before the fix, ``playback._play_chunk`` armed the overlay with
``start_chunk`` (which clears ``WebOverlay.paused``) and started
``winsound.PlaySound`` without looking at ``engine._is_paused``. A pause
pressed during the loading phase therefore left the engine paused while
the audio played and the overlay showed "playing". On a slow machine the
synth takes long enough for this to happen to a real user; it is also
what made the web E2E ``test_queue_pause_stop_hotkey_dispatch_drives_real_engine``
fail on the loaded CI runner.

The synth here is gated on an event, so the pause lands inside the synth
on every run (no timing assumption).
"""

from __future__ import annotations

import threading
import time
import wave
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from pippal import playback as _playback
from pippal.engine import TTSEngine
from pippal.web_ui.overlay_state import WebOverlay

_DEADLINE_S = 10.0


def _make_wav(path: Path, duration_s: float) -> None:
    sample_rate = 22_050
    with wave.open(str(path), "wb") as f:
        f.setnchannels(1)
        f.setsampwidth(2)
        f.setframerate(sample_rate)
        f.writeframes(b"\x00\x00" * int(sample_rate * duration_s))


def _wait_until(predicate, what: str) -> None:
    deadline = time.monotonic() + _DEADLINE_S
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError(f"timed out waiting for: {what}")


def test_pause_during_first_chunk_synthesis_holds_audio_and_overlay(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    overlay = WebOverlay({"show_overlay": True, "auto_hide_ms": 50})
    engine = TTSEngine(MagicMock(), {"engine": "piper"}, overlay_ref=lambda: overlay)
    monkeypatch.setattr(_playback, "TEMP_DIR", tmp_path)
    monkeypatch.setattr(engine, "_maybe_play_onboarding", lambda: False)

    synth_started = threading.Event()
    synth_release = threading.Event()

    def _gated_synthesize(text: str, out_path: Path, backend: Any = None) -> bool:
        synth_started.set()
        assert synth_release.wait(_DEADLINE_S), "test never released the synth"
        _make_wav(out_path, duration_s=1.0)
        return True

    monkeypatch.setattr(engine, "_synthesize", _gated_synthesize)

    audio_calls: list[tuple[str, bool]] = []  # (wav path, engine paused at call time)
    audio_lock = threading.Lock()

    def _record_play_sound(sound: Any, flags: int) -> None:
        if sound is None:  # SND_PURGE
            return
        with audio_lock:
            audio_calls.append((str(sound), engine.is_paused))

    monkeypatch.setattr(_playback.winsound, "PlaySound", _record_play_sound)

    # The playback loop sleeps PAUSE_POLL_S only while it holds a paused
    # chunk, so each such sleep is the signal "the loop saw the pause and is
    # holding". It comes after everything _play_chunk does with the chunk.
    holding = threading.Event()

    def _observed_sleep(seconds: float) -> None:
        if seconds == _playback.PAUSE_POLL_S:
            holding.set()
        time.sleep(seconds)

    monkeypatch.setattr(
        _playback,
        "time",
        SimpleNamespace(time=time.time, monotonic=time.monotonic, sleep=_observed_sleep),
    )

    reader = threading.Thread(
        target=engine._read_text_impl,
        args=("A pause pressed while this sentence is still loading.",),
        daemon=True,
    )
    reader.start()
    try:
        assert synth_started.wait(_DEADLINE_S), "the read never reached the synth"
        with engine.lock:
            assert engine.is_speaking is True

        engine.pause_toggle()  # the user presses Pause during the loading phase
        assert engine.is_paused is True
        assert overlay.snapshot()["is_paused"] is True

        synth_release.set()
        # The audio is ready: the playback loop arms the chunk on the overlay.
        _wait_until(
            lambda: overlay.snapshot()["chunk_text"] != "",
            "the chunk to be armed on the overlay",
        )
        # The loop has now had its chance to start audio or to clear the
        # paused flag: it is genuinely holding in the paused branch of
        # _wait_for_chunk_end.
        assert holding.wait(_DEADLINE_S), "the loop never held the paused chunk"

        snap = overlay.snapshot()
        assert engine.is_paused is True
        assert snap["is_paused"] is True, (
            "the overlay lost the pause when the chunk became ready "
            f"(start_chunk cleared it): {snap!r}"
        )
        with audio_lock:
            played_while_paused = [p for p, paused in audio_calls if paused]
        assert played_while_paused == [], (
            f"audio started while the engine was paused: {played_while_paused!r}"
        )

        # Resume: the chunk now plays from where it was held (the start).
        engine.pause_toggle()
        assert engine.is_paused is False
        _wait_until(lambda: bool(audio_calls), "audio to start after resume")
        with audio_lock:
            assert all(not paused for _p, paused in audio_calls)
        assert overlay.snapshot()["is_paused"] is False
    finally:
        synth_release.set()
        engine.stop()
        reader.join(timeout=_DEADLINE_S)
    assert not reader.is_alive()
