"""Sentence-by-sentence playback loop.

Drives one chunk at a time: synthesise, play, watch for seek/pause/
cancel, advance. Uses `winsound` for audio and reports state via the
overlay attached to the engine.

Lives outside `pippal.engine` so the engine module stays focused on
public-API + state ownership; the loop machinery is verbose enough to
deserve its own file."""

from __future__ import annotations

import logging
import tempfile
import threading
import time
import uuid
import wave
import winsound
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING

from . import plugins
from .config import DEFAULT_CONFIG
from .engines.base import TTSBackend
from .i18n import t as _t
from .paths import TEMP_DIR
from .text_utils import split_sentences
from .timing import (
    CHUNK_DEADLINE_PAD_S,
    MAX_LIVE_SYNTHS,
    PAUSE_POLL_S,
    PLAYBACK_POLL_S,
    PREFETCH_DRAIN_S,
)
from .wav_utils import safe_unlink, wav_duration

if TYPE_CHECKING:  # pragma: no cover
    from .engine import TTSEngine


# ---------------------------------------------------------------------------
# Structured playback diagnostics (Pro-agnostic, privacy-by-construction)
# ---------------------------------------------------------------------------
#
# WHY THIS LIVES IN CORE: the user's diagnostics Trace was empty on a real
# read because only the Pro Kokoro backend emitted any diag event — the
# DEFAULT Piper engine and this core playback loop (the path EVERY engine
# goes through) emitted ZERO events.  So a real read under Trace produced no
# genuine playback/synth event for any non-Kokoro engine.
#
# LEAK-SAFE BY CONSTRUCTION: core must NOT import or depend on an optional
# external diagnostics module.  Instead this emits a plain stdlib ``logging``
# record on a DEDICATED logger name with METADATA-ONLY structured fields
# carried in ``extra`` — never the read text.  The log message body is the
# empty string, so even an optional redaction layer (which blanks legacy
# record messages) has nothing to scrub.  An optional diagnostics handler
# (when installed on the root logger at trace/error) recognises this dedicated
# logger + the ``diag_evt`` marker and surfaces it as a structured,
# non-``legacy`` event, re-whitelisting every field through its own privacy
# guard.  When no optional handler is attached (the public core app, or
# diagnostics off) this is a cheap no-op: the record propagates to a root
# logger with no diag handler and is dropped.
#
# The fields are strictly metadata: chunk character COUNT (an int, never the
# text), chunk index/total, and the engine NAME (an enum-like id such as
# "piper"/"kokoro").  No document content can flow through here.
_PLAYBACK_DIAG_LOGGER_NAME = "pippal.playback"
_PLAYBACK_DIAG_LOGGER = logging.getLogger(_PLAYBACK_DIAG_LOGGER_NAME)

# The structured-event name a real chunk-start emits.  A consumer (Pro
# diagnostics) keys off this value; it is duplicated as a constant there.
PLAYBACK_DIAG_EVT_CHUNK = "playback.chunk"


def emit_playback_chunk_diag(
    *, char_count: int, chunk_index: int, chunk_total: int, engine: str | None
) -> None:
    """Emit a metadata-only structured ``playback.chunk`` diagnostic.

    Fired when a real chunk genuinely begins playing so that Trace contains a
    real playback event for EVERY engine (the default Piper read included),
    not just the Pro Kokoro path.

    Privacy: only the chunk's character COUNT, its index/total and the engine
    id are emitted — NEVER the read text.  The log message body is empty.
    This never raises: diagnostics must never break playback.
    """
    try:
        if not _PLAYBACK_DIAG_LOGGER.isEnabledFor(logging.DEBUG):
            # No handler wants DEBUG records (e.g. no Pro trace handler
            # installed) — skip the makeRecord cost entirely.
            return
        extra = {
            "diag_evt": PLAYBACK_DIAG_EVT_CHUNK,
            "char_count": int(char_count),
            "chunk_index": int(chunk_index),
            "chunk_total": int(chunk_total),
        }
        if engine:
            extra["engine"] = str(engine)
        _PLAYBACK_DIAG_LOGGER.debug("", extra=extra)
    except Exception:
        pass


class WaitResult(Enum):
    """Outcome of waiting for one chunk's playback."""

    COMPLETED = "completed"  # natural end of chunk
    SEEKED = "seeked"  # user requested prev/next/replay
    RETRYABLE = "retryable"  # playback fallback failed; keep current chunk
    CANCELLED = "cancelled"  # stop() bumped the token


@dataclass(slots=True)
class PlaybackSession:
    """One run of `play_one` — owns the per-call state so the playback
    loop can pass it around instead of dragging seven parameters."""

    chunks: list[str]
    chunk_paths: list[Path]
    backend: TTSBackend | None = None
    prefetch_threads: dict[int, threading.Thread] = field(default_factory=dict)
    # Set once the read is over: a synth still running then deletes its own
    # output, because nobody else will.
    closed: bool = False


# ---------------------------------------------------------------------------
# Top-level flows
# ---------------------------------------------------------------------------


def synthesize_and_play(
    engine: TTSEngine,
    text: str,
    my_token: int,
    backend: TTSBackend | None = None,
) -> None:
    """Play `text`, then drain `engine._queue`. Tokens guard cancellation."""
    # A pause pressed on an earlier read must not mute this one. The engine's
    # own entry points already dropped it; this covers extension handlers,
    # which take a token themselves. A pause pressed on this read (while it
    # was still loading) carries this token and is kept.
    with engine.lock:
        if my_token == engine.token and engine._pause_token != my_token:
            engine._is_paused = False
    engine._sync_overlay_paused()
    play_one(engine, text, my_token, backend=backend)
    while True:
        with engine.lock:
            if my_token != engine.token:
                return
            if not engine._queue:
                engine.is_speaking = False
                # The read is over: a pause that arrived on its very last
                # moment has nothing left to hold.
                engine._is_paused = False
                break
            next_text = engine._queue.pop(0)
        engine._remember(next_text)
        play_one(engine, next_text, my_token, backend=backend)
    engine._sync_overlay_paused()
    ov = engine._overlay()
    if ov is not None:
        ov.set_state("done")


def play_one(
    engine: TTSEngine,
    text: str,
    my_token: int,
    backend: TTSBackend | None = None,
) -> None:
    """Drive the per-text playback loop. Returns when the text has
    finished playing, the user cancelled, or synthesis failed."""
    chunks = split_sentences(plugins.apply_text_transforms(text))
    if not chunks:
        return
    # Pin a single backend for the whole text. Without this, a mid-text
    # mood change (apply_mood -> reset_backend) would cause the next
    # chunk to use a fresh backend with a new voice, swapping the
    # speaker mid-paragraph. Translate already passes its own one-off
    # backend, so respect that.
    if backend is None:
        backend = engine._get_backend()
    session = PlaybackSession(
        chunks=chunks,
        chunk_paths=_chunk_paths(my_token, len(chunks)),
        backend=backend,
    )

    if not _prepare_first_chunk(engine, session, my_token):
        return

    idx = 0
    while True:
        if engine._is_cancelled(my_token):
            _cancel_exit(session)
            return

        # Take a pending navigation, move on or finish — one step under the
        # lock. A press that lands between two chunks, or on the last moment
        # of the read, is either honoured here or finds no read to navigate;
        # it is never dropped after ``seek`` accepted it.
        with engine.lock:
            if my_token != engine.token:
                break
            if engine._skip_to is not None:
                idx = max(0, min(len(session.chunks) - 1, engine._skip_to))
                engine._skip_to = None
            if idx >= len(session.chunks):
                engine._chunks = []
                engine._chunk_paths = []
                break
            engine._chunk_idx = idx

        if not _ensure_chunk_ready(engine, session, idx, my_token):
            # Either the user moved on (cancel or a pending _skip_to; both
            # are handled at the top of the loop, so a superseded synth jumps
            # to the settled target) or the synth genuinely FAILED: then step
            # over this one chunk so it does not wedge the read.
            with engine.lock:
                if engine._skip_to is None:
                    idx += 1
            continue
        if engine._is_cancelled(my_token):
            _cancel_exit(session)
            return

        _kick_prefetch(engine, session, idx + 1)
        next_idx = _play_chunk(engine, session, idx, my_token)
        if next_idx is None:
            return  # cancelled — _play_chunk already cleaned up
        idx = next_idx

    _cancel_exit(session)


# ---------------------------------------------------------------------------
# Per-chunk helpers
# ---------------------------------------------------------------------------


def _chunk_paths(my_token: int, count: int) -> list[Path]:
    """Return fresh temp paths for one playback session.

    ``my_token`` is only process-local and starts from 0 after restart,
    so include a session nonce to avoid replaying stale WAVs that were
    left behind by a crash or failed cleanup in a previous process.
    """
    session_id = uuid.uuid4().hex
    return [TEMP_DIR / f"out_{my_token}_{session_id}_{i}.wav" for i in range(count)]


def _prepare_first_chunk(
    engine: TTSEngine,
    session: PlaybackSession,
    my_token: int,
) -> bool:
    """Synth the first chunk synchronously so playback starts fast.
    Publishes session state under engine.lock for the mini-player."""
    if not engine._synthesize(session.chunks[0], session.chunk_paths[0], backend=session.backend):
        ov = engine._overlay()
        if ov is not None:
            ov.show_message(_t("overlay.msg.synthesis_failed"))
        return False
    if not engine._is_cancelled(my_token):
        with engine.lock:
            if my_token == engine.token:
                engine._chunks = session.chunks
                engine._chunk_paths = session.chunk_paths
                engine._chunk_idx = 0
                engine._skip_to = None
                return True
    safe_unlink(session.chunk_paths[0])
    return False


def _wav_ready(path: Path) -> bool:
    return path.exists() and path.stat().st_size > 0


def _start_synth(engine: TTSEngine, session: PlaybackSession, idx: int) -> None:
    """Synthesise chunk ``idx`` on its own thread, the only writer of its WAV."""
    path = session.chunk_paths[idx]

    def run() -> None:
        ok = False
        try:
            ok = bool(engine._synthesize(session.chunks[idx], path, backend=session.backend))
        finally:
            if session.closed or not ok:
                safe_unlink(path)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    session.prefetch_threads[idx] = thread


def _ensure_chunk_ready(
    engine: TTSEngine,
    session: PlaybackSession,
    idx: int,
    my_token: int | None = None,
) -> bool:
    """Block until session.chunk_paths[idx] is a usable WAV, however long the
    synth takes. Returns False only if the synth failed, or as soon as the
    user navigates elsewhere, stops or starts another read.

    There is no time limit of our own: a slow chunk must not be skipped, and
    giving up on a hung engine is the backend's job. An engine that never
    returns cannot wedge the reader either, because the synth always runs on
    its own thread and the user can walk away from it."""
    existing = session.prefetch_threads.get(idx)
    if (existing is None or not existing.is_alive()) and _wav_ready(session.chunk_paths[idx]):
        session.prefetch_threads.pop(idx, None)
        return True
    # The chunk is not there yet, so announce the loader via the authoritative
    # synth event. (An already-prefetched chunk returns above, so the loader
    # never shows for it — the "loader longer than the load" symptom.)
    # ``start_chunk`` ends it once the chunk plays.
    ov = engine._overlay()
    if ov is not None and hasattr(ov, "begin_synth"):
        ov.begin_synth()
    ready = _wait_for_synth(engine, session, idx, my_token)
    if not ready and ov is not None and hasattr(ov, "end_synth"):
        ov.end_synth()
    return ready


def _wait_for_synth(
    engine: TTSEngine,
    session: PlaybackSession,
    idx: int,
    my_token: int | None,
) -> bool:
    """Wait for the synth of chunk ``idx``, starting it if nobody has. A failed
    prefetch gets one more try. See ``_ensure_chunk_ready``."""

    def moved_on() -> bool:
        return engine._synth_superseded(target_idx=idx) or (
            my_token is not None and engine._is_cancelled(my_token)
        )

    started = False
    while True:
        thread = session.prefetch_threads.get(idx)
        while thread is not None and thread.is_alive():
            if moved_on():
                # Leave the thread registered: a later seek back to this idx
                # waits for the same writer instead of racing it.
                return False
            # Wakes the moment the synth ends. The timeout is only how often
            # we look for a stop or a navigation: extensions cancel by plain
            # state changes that nothing signals.
            thread.join(timeout=PLAYBACK_POLL_S)
        session.prefetch_threads.pop(idx, None)
        if _wav_ready(session.chunk_paths[idx]):
            return not moved_on()
        if started:
            return False
        # Synths the user walked away from keep running. Do not let a burst of
        # presses pile up engine processes on a machine that is already slow.
        while sum(t.is_alive() for t in session.prefetch_threads.values()) >= MAX_LIVE_SYNTHS:
            if moved_on():
                return False
            time.sleep(PLAYBACK_POLL_S)
        if moved_on():
            return False
        _start_synth(engine, session, idx)
        started = True


def _kick_prefetch(
    engine: TTSEngine,
    session: PlaybackSession,
    target_idx: int,
) -> None:
    """Start synthesising chunk `target_idx` in the background if nobody
    else already is."""
    if target_idx >= len(session.chunks):
        return
    if _wav_ready(session.chunk_paths[target_idx]):
        return
    existing = session.prefetch_threads.get(target_idx)
    if existing is not None and existing.is_alive():
        return
    _start_synth(engine, session, target_idx)


def _claim_audio_start(engine: TTSEngine, my_token: int) -> bool:
    """Decide, in one step under the engine lock, whether this read may start
    a sound now: not cancelled, not paused, no navigation pending. A yes also
    clears the "silenced" mark, so any later silencing is seen as one that
    may have hit the sound about to start."""
    if engine._is_cancelled(my_token):  # see _wait_for_chunk_end
        return False
    with engine.lock:
        if (
            my_token != engine.token
            or engine._is_paused
            or engine._skip_to is not None
        ):
            return False
        engine._audio_cut_at = None
        return True


def _play_chunk(
    engine: TTSEngine,
    session: PlaybackSession,
    idx: int,
    my_token: int,
) -> int | None:
    """Play `session.chunks[idx]` and wait for completion. Returns the
    next idx to play, or None if cancelled."""
    chunks = session.chunks
    wav_path = session.chunk_paths[idx]
    dur = wav_duration(wav_path)

    # Arm the overlay's "reading" state and publish karaoke word timings
    # BEFORE attempting winsound playback so the overlay always transitions
    # to "reading" with chunk_text populated even if audio output fails
    # (e.g. no audio device, format mismatch, exclusive-mode lock).
    # Without this, a PlaySound exception caused the overlay to stay stuck
    # in "loading" and jump directly to "done" — the karaoke window was
    # always empty/black on any read that couldn't play audio.
    ov = engine._overlay()
    if ov is not None:
        # Re-assert "reading" on EVERY chunk entry, not just idx 0. A seek
        # (engine.seek) flips the overlay to "thinking" to show the loader
        # while the target chunk may re-synthesise; without this unconditional
        # re-assert, a forward/back to any non-zero chunk left the overlay
        # stuck in "thinking"/loading forever (the BIG multi-page nav wedge).
        # ``start_chunk`` clears the synth flag (audio-ready event) so the
        # loader hides as soon as this chunk's audio is about to play.
        ov.set_state("reading")
        offset = _karaoke_offset_s(engine)
        ov.start_chunk(chunks[idx], dur, idx, len(chunks), offset_s=offset)

        # ``start_chunk`` clears the overlay's paused flag. The engine may be
        # paused (a pause pressed while this chunk was still loading, or a
        # prev/next/replay during a pause), so show its real state again.
        engine._sync_overlay_paused()

    def audio_started() -> None:
        # The chunk's sound has genuinely started — emit a metadata-only
        # structured playback diagnostic so Trace records a real playback
        # event for EVERY engine on the real read path (the default Piper read
        # included), not only the Pro Kokoro synth path.  char_count is a
        # length only; the read text never leaves this process via diagnostics.
        backend = session.backend
        emit_playback_chunk_diag(
            char_count=len(chunks[idx]),
            chunk_index=idx,
            chunk_total=len(chunks),
            engine=getattr(backend, "name", None) if backend is not None else None,
        )

    # While the engine is paused nothing starts here: ``_wait_for_chunk_end``
    # holds the chunk and starts it from its beginning on resume.
    started = _claim_audio_start(engine, my_token)
    if started:
        try:
            winsound.PlaySound(
                str(wav_path),
                winsound.SND_FILENAME | winsound.SND_ASYNC,
            )
        except Exception:
            safe_unlink(wav_path)
            return idx + 1
        audio_started()

    result = _wait_for_chunk_end(
        engine,
        my_token,
        dur,
        wav_path,
        chunks,
        idx,
        started=started,
        on_first_start=audio_started,
    )
    if result is WaitResult.CANCELLED:
        _cancel_exit(session)
        return None
    if result is WaitResult.SEEKED:
        try:
            winsound.PlaySound(None, winsound.SND_PURGE)
        except Exception:
            pass
        with engine.lock:
            target = engine._skip_to if my_token == engine.token else None
            if target is not None:
                target = max(0, min(len(chunks) - 1, target))
                # Taken and made current in one step, so a press right now
                # counts from the new chunk.
                engine._skip_to = None
                engine._chunk_idx = target
        if target is not None:
            return target
    if result is WaitResult.RETRYABLE:
        return idx

    safe_unlink(wav_path)
    return idx + 1


def _tail_wav_from_elapsed(wav_path: Path, elapsed_s: float) -> tuple[Path, float] | None:
    """Create a temporary WAV containing only frames after `elapsed_s`."""
    try:
        with wave.open(str(wav_path), "rb") as src:
            params = src.getparams()
            frame_rate = src.getframerate()
            total_frames = src.getnframes()
            start_frame = max(0, min(total_frames, int(elapsed_s * frame_rate)))
            remaining_frames = total_frames - start_frame
            if remaining_frames <= 0:
                return None
            src.setpos(start_frame)
            frames = src.readframes(remaining_frames)
    except (OSError, wave.Error):
        return None

    try:
        tail_file = tempfile.NamedTemporaryFile(
            prefix=f"{wav_path.stem}_tail_",
            suffix=".wav",
            dir=wav_path.parent,
            delete=False,
        )
    except OSError:
        return None
    tail_path = Path(tail_file.name)
    tail_file.close()
    try:
        with wave.open(str(tail_path), "wb") as dst:
            dst.setparams(params)
            dst.writeframes(frames)
    except (OSError, wave.Error):
        safe_unlink(tail_path)
        return None

    return tail_path, remaining_frames / frame_rate


def _wait_for_chunk_end(
    engine: TTSEngine,
    my_token: int,
    dur: float,
    wav_path: Path,
    chunks: list[str],
    idx: int,
    *,
    started: bool = True,
    on_first_start: Callable[[], None] | None = None,
) -> WaitResult:
    """Block until the chunk finishes, the user seeks, or playback is
    cancelled. Cleanup of files and prefetch threads happens at the
    `_play_chunk` cancel branch via `_cancel_exit`.

    ``started`` says whether the caller already started the chunk's sound.
    If not (the engine was paused), the chunk is held at its beginning and
    this loop starts it as soon as the engine is not paused, however short
    the pause was."""
    deadline = time.time() + dur + CHUNK_DEADLINE_PAD_S
    playback_started_at = time.monotonic()
    resume_tail_path: Path | None = None
    ov = engine._overlay()
    # Where the chunk is held, in seconds; None while its sound is running.
    held_at: float | None = None if started else 0.0
    # A silencing mark seen during this hold has been dealt with.
    cut_handled = False

    def purge_audio() -> None:
        try:
            winsound.PlaySound(None, winsound.SND_PURGE)
        except Exception:
            pass

    def cleanup_resume_tail(*, purge_first: bool = False) -> None:
        nonlocal resume_tail_path
        if resume_tail_path is None:
            return
        if purge_first:
            purge_audio()
        safe_unlink(resume_tail_path)
        resume_tail_path = None

    def play_original_chunk() -> bool:
        nonlocal deadline, playback_started_at
        cleanup_resume_tail(purge_first=True)
        try:
            winsound.PlaySound(
                str(wav_path),
                winsound.SND_FILENAME | winsound.SND_ASYNC,
            )
        except Exception:
            return False
        if ov is not None:
            offset = _karaoke_offset_s(engine)
            ov.start_chunk(chunks[idx], dur, idx, len(chunks), offset_s=offset)
            engine._sync_overlay_paused()
        playback_started_at = time.monotonic()
        deadline = time.time() + dur + CHUNK_DEADLINE_PAD_S
        return True

    while True:
        # One consistent look at everything another thread can change. A new
        # read replaces the token and clears the pause in one step, so an old
        # loop can never take that for a resume.
        with engine.lock:
            cancelled = my_token != engine.token
            seeked = engine._skip_to is not None
            paused = engine._is_paused
            cut_at = engine._audio_cut_at
        # ``_is_cancelled`` is the overridable hook: an extension can cancel
        # one read through it without a new token. It takes the engine lock
        # itself, so it is asked outside of it.
        if cancelled or engine._is_cancelled(my_token):
            if held_at is None:
                # Our sound may have started after the canceller silenced the
                # output. The new read may be playing by now too, so leave
                # the mark that makes its loop recover.
                engine._silence_audio()
            cleanup_resume_tail()
            return WaitResult.CANCELLED
        if seeked:
            # prev/next/replay: hand the seek back WITHOUT restarting
            # playback. If the engine is paused, it stays paused and the
            # target chunk is held at its beginning.
            cleanup_resume_tail(purge_first=True)
            return WaitResult.SEEKED

        if held_at is None:
            if not paused and cut_at is None:
                if time.time() >= deadline:
                    break
                time.sleep(PLAYBACK_POLL_S)
                continue
            # Paused, or silenced by a pause that is already over (or by a
            # late purge from another thread). Remember where the sound
            # stopped; the mark is exact even if this thread woke up late.
            stopped_at = cut_at if cut_at is not None else time.monotonic()
            held_at = max(0.0, min(dur, stopped_at - playback_started_at))
            cut_handled = False

        if paused:
            if cut_at is not None and not cut_handled:
                # The pause may have silenced the output just before our
                # sound started: silence it for certain.
                purge_audio()
                cut_handled = True
            time.sleep(PAUSE_POLL_S)
            continue

        if started and dur > 0 and held_at >= dur:
            # Paused after the last sample: nothing is left to play.
            break
        if not _claim_audio_start(engine, my_token):
            continue  # paused, cancelled or navigated since the look above

        if not started:
            # Held since it was loaded: this is the chunk's first sound.
            if not play_original_chunk():
                return WaitResult.RETRYABLE
            started = True
            held_at = None
            if on_first_start is not None:
                on_first_start()
            continue

        # Resumed: continue from the remaining WAV frames instead of
        # replaying the full chunk from the beginning when possible.
        elapsed_s = held_at
        held_at = None
        tail = _tail_wav_from_elapsed(wav_path, elapsed_s)
        if tail is None:
            if not play_original_chunk():
                return WaitResult.RETRYABLE
            continue
        cleanup_resume_tail(purge_first=True)
        resume_tail_path, remaining_dur = tail
        try:
            winsound.PlaySound(
                str(resume_tail_path),
                winsound.SND_FILENAME | winsound.SND_ASYNC,
            )
        except Exception:
            if not play_original_chunk():
                return WaitResult.RETRYABLE
            continue
        if ov is not None:
            # Single source of truth for resume-elapsed: hand the
            # audio tail's ``elapsed_s`` to the overlay clock directly
            # via ``resume_elapsed_s`` (NOT folded into ``offset_s``).
            # ``set_paused(False)`` no longer rebases ``_chunk_start``,
            # so this is the only rebase on resume — the double-reset
            # race that restarted the karaoke highlight from word 0 is
            # gone, and the highlight stays within one word of audio.
            ov.start_chunk(
                chunks[idx],
                remaining_dur,
                idx,
                len(chunks),
                offset_s=_karaoke_offset_s(engine),
                resume_elapsed_s=elapsed_s,
            )
            engine._sync_overlay_paused()
        playback_started_at = time.monotonic() - elapsed_s
        deadline = time.time() + remaining_dur + CHUNK_DEADLINE_PAD_S
    cleanup_resume_tail()
    return WaitResult.COMPLETED


def _karaoke_offset_s(engine: TTSEngine) -> float:
    """How far the karaoke timer is shifted into the future to compensate
    for winsound startup latency."""
    return (
        float(
            engine.config.get("karaoke_offset_ms", DEFAULT_CONFIG["karaoke_offset_ms"]),
        )
        / 1000.0
    )


def _cleanup_chunk_paths(paths: list[Path]) -> None:
    for p in paths:
        safe_unlink(p)


def _cancel_exit(session: PlaybackSession) -> None:
    """Drain any in-flight synth threads (best-effort, one short timeout for
    all of them) before unlinking chunk files. A synth that outlives the
    drain removes its own wav when it ends, see ``_start_synth``."""
    session.closed = True
    drain_until = time.monotonic() + PREFETCH_DRAIN_S
    for t in list(session.prefetch_threads.values()):
        if t.is_alive():
            t.join(timeout=max(0.0, drain_until - time.monotonic()))
    session.prefetch_threads.clear()
    _cleanup_chunk_paths(session.chunk_paths)
