"""The Tier-2 journey harness itself, without a window and without a sound.

The journeys only run on a visible desktop. What they rest on can be checked
here: the wait (``e2e/journey/_journey_wait.py``), the stand-in voice and the
playback journal (``_journey_voice.py``). The second half drives the real
``TTSEngine``, playback loop, overlay, bridge and bridge server with a voice
that is only as fast as the test lets it be, so nothing here depends on how
fast the machine is.
"""

from __future__ import annotations

import logging
import socket
import sys
import threading
import time
import wave
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "e2e" / "journey"))

import _journey_helpers
import _journey_voice
import _journey_wait
from _journey_app import RealApp
from _journey_helpers import BridgeError, bridge_call
from _journey_wait import AppFailed, AppHung, wait_until

from pippal import playback, plugins
from pippal.engine import TTSEngine
from pippal.engines import PiperBackend
from pippal.web_ui.bridge import PipPalBridge
from pippal.web_ui.overlay_state import WebOverlay
from pippal.web_ui.server import start_web_ui_server

_TEXT = " ".join(f"Sentence number {i} is long enough to fill a chunk." for i in range(30))


# ----- the wait ------------------------------------------------------------


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """A clock that only moves when the wait sleeps."""
    fake = SimpleNamespace(now=0.0)

    def _sleep(seconds: float) -> None:
        fake.now += seconds

    monkeypatch.setattr(
        _journey_wait,
        "time",
        SimpleNamespace(monotonic=lambda: fake.now, sleep=_sleep),
    )
    return fake


def test_wait_returns_the_outcome_at_once(clock: SimpleNamespace) -> None:
    assert wait_until(lambda: "there", what="it") == "there"
    assert clock.now == 0


def test_wait_survives_an_app_that_is_not_reachable_yet(clock: SimpleNamespace) -> None:
    answers = iter([ConnectionRefusedError("no"), None, "there"])

    def _condition() -> str | None:
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        return answer

    assert wait_until(_condition, what="it") == "there"


def test_wait_fails_at_once_when_the_app_reports_a_failure(clock: SimpleNamespace) -> None:
    with pytest.raises(AppFailed, match="the sound: synthesis failed"):
        wait_until(lambda: None, what="the sound", failed=lambda: "synthesis failed")
    assert clock.now == 0


def test_wait_prefers_an_outcome_that_arrived_with_the_failure(clock: SimpleNamespace) -> None:
    answers = iter([None, "there"])
    assert wait_until(lambda: next(answers), what="it", failed=lambda: "over") == "there"


def test_wait_does_not_hide_a_broken_condition(clock: SimpleNamespace) -> None:
    with pytest.raises(KeyError):
        wait_until(lambda: {}["typo"], what="it")
    assert clock.now == 0


def test_wait_ends_a_real_hang(clock: SimpleNamespace) -> None:
    with pytest.raises(AppHung, match="no it and no reported failure"):
        wait_until(lambda: None, what="it")
    assert clock.now == pytest.approx(_journey_wait.HANG_GUARD_S, abs=1)


def test_wait_measures_a_hang_from_the_last_progress(clock: SimpleNamespace) -> None:
    done_at = 10 * _journey_wait.HANG_GUARD_S
    assert wait_until(
        lambda: clock.now >= done_at,
        what="a long download",
        progress=lambda: int(clock.now),
    )
    with pytest.raises(AppHung):
        wait_until(lambda: None, what="it", progress=lambda: "stuck at 40%")


def test_hang_guard_is_above_the_piper_limit_of_the_core(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    limits = []

    def _run(*_a: object, **kwargs: object) -> SimpleNamespace:
        limits.append(kwargs["timeout"])
        return SimpleNamespace(returncode=1, stderr=b"")

    monkeypatch.setattr("pippal.engines.piper.subprocess.run", _run)
    monkeypatch.setattr("pippal.engines.piper.is_installed_voice", lambda *_a, **_k: True)
    PiperBackend({}).synthesize("x", tmp_path / "x.wav")
    assert limits and limits[0] < _journey_wait.HANG_GUARD_S


# ----- the stand-in voice --------------------------------------------------


def test_stand_in_wav_is_valid_silence_of_the_asked_length(tmp_path: Path) -> None:
    path = tmp_path / "silence.wav"
    _journey_voice.write_silent_wav(path, 1.5)
    with wave.open(str(path), "rb") as w:
        assert w.getparams()[:4] == (1, 2, 22050, 33075)
        assert w.readframes(33075) == bytes(2 * 33075)


def test_stand_in_outlasts_the_hang_guard() -> None:
    assert _journey_voice.STAND_IN_CHUNK_S > 2 * _journey_wait.HANG_GUARD_S


@pytest.fixture
def piper_registration() -> Iterator[None]:
    before = plugins.get_engine("piper")
    yield
    plugins.register_engine("piper", before)


def test_launcher_uses_the_real_piper_unless_asked(piper_registration: None) -> None:
    real = plugins.get_engine("piper")
    assert _journey_voice.arm({}) == "voice=real piper"
    assert plugins.get_engine("piper") is real
    with pytest.raises(SystemExit):
        _journey_voice.arm({_journey_voice.VOICE_ENV: "typo"})
    _journey_voice.arm({_journey_voice.VOICE_ENV: _journey_voice.STAND_IN})
    assert plugins.get_engine("piper").__name__ == "StandInVoice"


def test_stand_in_refuses_without_the_real_piper_files(
    piper_registration: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    voice = _journey_voice.register_stand_in_voice()({})
    monkeypatch.setattr(voice, "is_ready", lambda: False)
    assert voice.synthesize("x", tmp_path / "x.wav") is False
    assert not (tmp_path / "x.wav").exists()


# ----- a read through the real engine, driven like a journey ----------------


class _Rig:
    """The real app parts behind a ``RealApp`` handle, without a process."""

    def __init__(self, app: RealApp, voice: type) -> None:
        self.app = app
        self.voice = voice
        self.may_synthesise = threading.Event()
        self.synthesis_works = True


@pytest.fixture
def rig(
    piper_registration: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> Iterator[_Rig]:
    monkeypatch.setattr(playback, "TEMP_DIR", tmp_path)
    voice = _journey_voice.register_stand_in_voice()
    monkeypatch.setattr(voice, "is_ready", lambda self: True)
    monkeypatch.setattr(voice, "is_available", lambda self: True)

    journal = tmp_path / "playback.jsonl"
    logger = logging.getLogger("pippal.playback")
    level, handlers = logger.level, list(logger.handlers)
    _journey_voice.install_playback_journal(journal, tmp_path)

    config = {"engine": "piper", "show_overlay": True}
    overlay = WebOverlay(config)
    engine = TTSEngine(SimpleNamespace(), config, overlay_ref=lambda: overlay)
    server, port = start_web_ui_server(PipPalBridge(engine, config, overlay))
    log = tmp_path / "app.log"
    log.write_text("[voice] the app log\n", "utf-8")
    rig = _Rig(
        RealApp(
            profile=tmp_path,
            cdp_port=0,
            cmd_port=0,
            cmd_token="",
            proc=SimpleNamespace(poll=lambda: None),
            log_path=log,
            playback_log=journal,
            bridge_base=f"http://127.0.0.1:{port}",
        ),
        voice,
    )
    write = voice.synthesize

    def _synthesize(self: PiperBackend, text: str, out_path: Path) -> bool:
        assert rig.may_synthesise.wait(60)
        return rig.synthesis_works and write(self, text, out_path)

    monkeypatch.setattr(voice, "synthesize", _synthesize)
    yield rig
    rig.may_synthesise.set()
    engine.stop()
    server.shutdown()
    server.server_close()
    logger.setLevel(level)
    logger.handlers[:] = handlers


def test_position_moves_only_by_the_buttons(rig: _Rig) -> None:
    """Each synthesis finishes when it likes; the order of events is fixed."""
    app = rig.app
    app.bridge("read_text", _TEXT)
    assert app.sounds() == []
    assert app.read_over(_TEXT) is None, "a slow synthesis is not a failure"

    threading.Timer(0.2, rig.may_synthesise.set).start()
    assert app.wait_for_sound(_TEXT, chunk=0)["engine"] == "stand-in"
    assert app.state()["overlay_state"] == "reading"
    assert app.state()["backend_class"] == "StandInVoice"

    for button, chunk in (("next", 1), ("prev", 0), ("replay", 0)):
        before = len(app.sounds())
        app.bridge("overlay_action", button)
        # Already true when the press is answered, not some time later.
        assert app.state()["chunk_idx"] == chunk
        app.wait_for_sound(_TEXT, chunk=chunk, after=before)
        assert [s["chunk"] for s in app.sounds()[before:]] == [chunk]


def test_failed_synthesis_is_reported_and_not_waited_out(rig: _Rig) -> None:
    rig.synthesis_works = False
    rig.may_synthesise.set()
    rig.app.bridge("read_text", _TEXT)
    with pytest.raises(AppFailed, match=r"the read ended.*\n\[voice\] the app log"):
        rig.app.wait_for_sound(_TEXT, chunk=0)


def test_another_chunk_than_expected_is_reported_at_once(rig: _Rig) -> None:
    rig.may_synthesise.set()
    rig.app.bridge("read_text", _TEXT)
    with pytest.raises(AssertionError, match="played chunk 0, not 1"):
        rig.app.wait_for_sound(_TEXT, chunk=1)


def test_app_exit_is_reported_and_not_waited_out(rig: _Rig) -> None:
    rig.app.bridge("read_text", _TEXT)
    rig.app.proc = SimpleNamespace(poll=lambda: 7)
    with pytest.raises(AppFailed, match=r"the app process exited \(code 7\)"):
        rig.app.wait_for_sound(_TEXT, chunk=0)


def test_bridge_error_is_final_and_not_retried(rig: _Rig) -> None:
    with pytest.raises(BridgeError, match="unknown overlay action"):
        wait_until(
            lambda: bridge_call(rig.app.bridge_base, "overlay_action", "typo"),
            what="an answer",
        )


def test_hanging_bridge_is_named_and_not_blamed_on_the_step(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Also when only the ``failed`` question hangs, which the wait asks
    more leniently than the condition."""
    monkeypatch.setattr(_journey_helpers, "HANG_GUARD_S", 0.2)
    with socket.create_server(("127.0.0.1", 0)) as silent:
        base = f"http://127.0.0.1:{silent.getsockname()[1]}"
        with pytest.raises(BridgeError, match="bridge engine_state did not answer"):
            wait_until(
                lambda: False,
                what="the sound of chunk 0",
                failed=lambda: bridge_call(base, "engine_state"),
            )


def test_journal_knows_when_a_sound_started(rig: _Rig) -> None:
    rig.may_synthesise.set()
    before = time.time()
    rig.app.bridge("read_text", _TEXT)
    sound = rig.app.wait_for_sound(_TEXT, chunk=0)
    assert before <= sound["at"] <= time.time()
