"""What the journey launcher adds to the app: a stand-in voice and a journal.

Runs inside the launched app, before ``app_web.main()``. Both parts use
official core seams, so no app code is changed or patched:

* **Stand-in voice** (``plugins.register_engine``). Most journeys are about
  what the app does *around* a read: the transport buttons, a setting, the
  onboarding. A real ``piper.exe`` run costs them many seconds of full CPU
  load and proves nothing they claim. ``StandInVoice`` writes a valid silent
  WAV at once, so long that it never ends by itself during a journey: the
  position only moves when the test presses a button. Everything else stays
  real, including the readiness checks, which still look for the real
  ``piper.exe`` and the real voice files.
* **Playback journal** (core's ``pippal.playback`` diagnostic record). Core
  emits it when a chunk's sound has really started. The journal keeps every
  one, so a journey can wait for "chunk 1 was started" and find it however
  late it looks; ``engine_state`` only shows the present.
"""

from __future__ import annotations

import array
import json
import logging
import struct
import sys
import wave
from pathlib import Path
from typing import Any

from _journey_wait import HANG_GUARD_S

VOICE_ENV = "PIPPAL_JOURNEY_VOICE"
STAND_IN = "stand-in"
PLAYBACK_LOG_ENV = "PIPPAL_JOURNEY_PLAYBACK_LOG"

# Longer than any journey may stand still: several waits can follow each
# other on one chunk, and each of them ends at the hang guard at the latest.
STAND_IN_CHUNK_S = int(5 * HANG_GUARD_S)

# The PCM format of the real voice the journeys use.
_RATE = 22050
_FRAME_BYTES = 2


def write_silent_wav(path: Path, seconds: float) -> None:
    """Write a valid mono 16-bit PCM WAV of silence.

    Only the header is written; the file is then extended, which the file
    system fills with zeros. The length of the sound costs no time."""
    data = int(seconds * _RATE) * _FRAME_BYTES
    header = b"RIFF" + struct.pack("<I", 36 + data) + b"WAVE"
    header += b"fmt " + struct.pack(
        "<IHHIIHH", 16, 1, 1, _RATE, _RATE * _FRAME_BYTES, _FRAME_BYTES, 16
    )
    header += b"data" + struct.pack("<I", data)
    with path.open("wb") as f:
        f.write(header)
        f.truncate(len(header) + data)


def register_stand_in_voice() -> type:
    """Replace the ``piper`` engine with the stand-in voice."""
    from pippal import plugins
    from pippal.engines import PiperBackend

    class StandInVoice(PiperBackend):
        """Piper without the synthesis: availability and readiness are the
        real checks, only the WAV is not made by ``piper.exe``."""

        name = STAND_IN

        def synthesize(self, text: str, out_path: Path) -> bool:
            if not self.is_ready():
                print("[stand-in voice] piper.exe or the voice is missing",
                      file=sys.stderr, flush=True)
                return False
            write_silent_wav(out_path, STAND_IN_CHUNK_S)
            return True

    plugins.register_engine("piper", StandInVoice)
    return StandInVoice


class PlaybackJournal(logging.Handler):
    """Append one JSON line per started chunk, with facts about its WAV.

    Core emits the record on the playback thread right after the sound has
    started, so the WAV is certainly still there. Later it is deleted."""

    def __init__(self, path: Path, temp_dir: Path) -> None:
        super().__init__(logging.DEBUG)
        self._path = path
        self._temp_dir = temp_dir

    def emit(self, record: logging.LogRecord) -> None:
        if getattr(record, "diag_evt", None) != "playback.chunk":
            return
        try:
            line = {
                "at": record.created,
                "chunk": record.chunk_index,
                "total": record.chunk_total,
                "engine": getattr(record, "engine", None),
                **self._wav_facts(record.chunk_index),
            }
            with self._path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(line) + "\n")
        except Exception:
            self.handleError(record)

    def _wav_facts(self, chunk: int) -> dict[str, Any]:
        wavs = list(self._temp_dir.glob(f"out_*_{chunk}.wav"))
        if not wavs:
            return {"wav": None}
        wav = max(wavs, key=lambda p: p.stat().st_mtime)
        with wave.open(str(wav), "rb") as w:
            seconds = w.getnframes() / w.getframerate()
            # A few seconds are enough to tell speech from silence.
            sample = w.readframes(5 * w.getframerate())
        return {
            "wav": wav.name,
            "seconds": seconds,
            "peak": max((abs(s) for s in array.array("h", sample)), default=0),
        }


def install_playback_journal(path: Path, temp_dir: Path) -> None:
    logger = logging.getLogger("pippal.playback")
    logger.setLevel(logging.DEBUG)
    logger.addHandler(PlaybackJournal(path, temp_dir))


def read_playback_journal(path: Path) -> list[dict[str, Any]]:
    """Every chunk whose sound was started so far, in order."""
    if not path.exists():
        return []
    lines = path.read_text("utf-8").splitlines(keepends=True)
    # A line without its newline is still being written.
    return [json.loads(line) for line in lines if line.endswith("\n")]


def arm(env: dict[str, str]) -> str:
    """Set the launched app up as its environment asks. Returns a summary."""
    from pippal.paths import TEMP_DIR

    voice = env.get(VOICE_ENV, "")
    if voice == STAND_IN:
        register_stand_in_voice()
    elif voice:
        raise SystemExit(f"unknown {VOICE_ENV}: {voice!r}")
    log = env.get(PLAYBACK_LOG_ENV)
    if log:
        install_playback_journal(Path(log), TEMP_DIR)
    return f"voice={voice or 'real piper'}"
