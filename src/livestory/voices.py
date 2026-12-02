"""The mirror of the voice library (docs/INTERFACE.md, "Voice library").

The transcription machine owns the voices; the voice model runs here and needs the reference clip of
a voice and its words on this disk. After every (re)connect and every `voices` event:

    sync(app)     fetch what is new, remove what was removed there, and speak the test sentence of every
                  voice that has none yet (the operator judges a draft by it)
    ensure(app, id)   before a narration: the reference of that voice is here, or was at least asked for

On disk, in [voice] voices_dir (data/voice_ref/, outside git: these are recordings of real people):

    <id>/reference.wav   the clip          <id>/reference.txt   its words
    <id>/mirror.json     written by this module. Only a folder that carries it is ever deleted: whatever
                         else somebody has put into voices_dir is not ours to remove.
"""
from __future__ import annotations

import asyncio
import json
import logging
import shutil
import time
from pathlib import Path
from typing import TYPE_CHECKING

from .client import PushError
from .lane import FIRST
from .state import wall_now
from .voice import LANGUAGES, REFERENCE_AUDIO, REFERENCE_TEXT, VOICE_ID, WAV_MAGIC, VoiceError

if TYPE_CHECKING:
    from .app import App

log = logging.getLogger(__name__)

MARKER = "mirror.json"
MAX_REFERENCE_BYTES = 50 * 1024 * 1024         # a clip of a minute is a few MB; anything near this is not one
SAMPLE_TEXT = {"de": "Guten Tag. So klingt meine Stimme, wenn der Rechner für mich spricht.",
               "en": "Good afternoon. This is what my voice sounds like when the machine speaks for me."}
WORKER_WAIT_S, WORKER_TRIES = 10.0, 12         # a test sentence waits this long for a worker that is still loading
SAMPLE_SETTLE_S = 60.0                         # a delivered test sentence is not made again within this time


def voices_dir(app: "App") -> Path:
    return app.cfg.path(app.cfg.voice.voices_dir)


def usable(folder: Path) -> bool:
    """True if the voice worker can clone from this folder."""
    return (folder / REFERENCE_AUDIO).is_file() and (folder / REFERENCE_TEXT).is_file()


def _write(root: Path, voice_id: str, wav: bytes, words: str, audio_url: str) -> None:
    """Put a voice in place in one step: the worker never sees a clip without its words."""
    tmp, final = root / f".{voice_id}.tmp", root / voice_id
    shutil.rmtree(tmp, ignore_errors=True)             # left over from a start that was interrupted
    tmp.mkdir(parents=True)
    (tmp / REFERENCE_AUDIO).write_bytes(wav)
    (tmp / REFERENCE_TEXT).write_text(words + "\n", encoding="utf-8")
    (tmp / MARKER).write_text(json.dumps({"id": voice_id, "audio_url": audio_url, "wall": wall_now()}) + "\n",
                              encoding="utf-8")
    if (final / MARKER).is_file():                     # ours, but incomplete: somebody removed a file from it
        shutil.rmtree(final)
    tmp.rename(final)


async def _fetch(app: "App", root: Path, voice: dict) -> bool:
    """Download one voice; True if it is on disk afterwards. A voice that cannot be fetched is tried again
    at the next sync."""
    voice_id, audio_url = voice["id"], voice.get("audio_url")
    words = " ".join(str(voice.get("transcript") or "").split())
    folder = root / voice_id
    if folder.exists() and not (folder / MARKER).is_file():
        log.warning("voice %s: %s exists and is not from the library; left as it is", voice_id, folder)
        return False
    # the path must be one of the library's: the request carries the stage token
    if not isinstance(audio_url, str) or not audio_url.startswith("/api/voices/") or not words:
        log.warning("voice %s cannot be used: %s", voice_id, "no transcript" if not words else "no audio_url")
        return False
    try:
        wav = await app.spark1.voice_audio(audio_url)
        if not wav.startswith(WAV_MAGIC) or len(wav) > MAX_REFERENCE_BYTES:
            raise ValueError("the reference clip is not a WAV file")
        await asyncio.to_thread(_write, root, voice_id, wav, words, audio_url)
    except (PushError, ValueError, OSError) as e:
        log.warning("voice %s could not be fetched (%s)", voice_id, e)
        return False
    log.info("voice %s (%s) fetched: %.1f MB, %d words", voice_id, voice.get("status"), len(wav) / 1e6,
             len(words.split()))
    return True


async def mirror(app: "App") -> list[dict]:
    """One pass: make voices_dir hold exactly the voices of the library. Returns the library's voices that
    are usable here. Raises PushError / ValueError if the library cannot be read; nothing is removed then."""
    async with app.voices_lock:                        # a sync and a narration may ask at the same time
        listed = [v for v in await app.spark1.voices() if isinstance(v.get("id"), str) and VOICE_ID.match(v["id"])]
        root = voices_dir(app)
        wanted = {v["id"] for v in listed}             # whatever its status: a voice that is listed is not removed
        here = [v for v in listed if v.get("status") in ("draft", "ready")
                and (usable(root / v["id"]) or await _fetch(app, root, v))]
        for folder in sorted(root.iterdir()) if root.is_dir() else []:
            # only what this module put there, and only by a name that cannot lead out of voices_dir
            if not VOICE_ID.match(folder.name) or folder.name in wanted or folder.is_symlink() \
                    or not folder.is_dir() or not (folder / MARKER).is_file():
                continue
            try:
                await asyncio.to_thread(shutil.rmtree, folder)
            except OSError as e:
                log.warning("voice %s could not be removed (%s)", folder.name, e)
                continue
            await app.voice.forget(folder.name)
            log.info("voice %s removed: it is no longer in the library", folder.name)
        return here


async def ensure(app: "App", voice_id: str) -> None:
    """Before a voice is used: if its reference is not here yet (it was made while this service was away,
    or the sync is still on its way), fetch it now. If that fails the worker says what is missing."""
    if usable(voices_dir(app) / voice_id):
        return
    try:
        await mirror(app)
    except (PushError, ValueError, OSError) as e:
        log.warning("voice %s is not here and the library could not be read (%s)", voice_id, e)


async def sync(app: "App") -> None:
    """Mirror the library and start the test sentences that are missing. A sync that fails is only logged:
    the next `voices` event or the next connect tries again."""
    try:
        here = await mirror(app)
    except (PushError, ValueError, OSError) as e:
        log.warning("voice library could not be synchronised (%s); trying again at the next change or connect", e)
        return
    for voice in here:
        samples = voice.get("samples") if isinstance(voice.get("samples"), dict) else {}
        if voice.get("clone_error") is not None:
            continue                                   # it was tried and reported; the operator records again
        for language in LANGUAGES:
            if samples.get(language) is None:
                app.start_sample(voice["id"], language)


async def run_sample(app: "App", voice_id: str, language: str) -> None:
    """Speak the test sentence in one voice and deliver it; say so if the voice cannot be cloned. Takes the
    lane like a summary: the operator is waiting in front of the draft."""
    try:
        for attempt in range(WORKER_TRIES):
            try:
                async with app.lane.slot(FIRST, f"voice sample {language}", 0):
                    sample = await app.voice.speak(SAMPLE_TEXT[language], language, voice_id)
                break
            except VoiceError as e:                    # the worker is starting: that says nothing about the voice
                if not e.retry_later or attempt == WORKER_TRIES - 1:
                    raise
                await asyncio.sleep(WORKER_WAIT_S)
        await app.spark1.post_voice_sample(voice_id, language, sample.wav)
        app.samples[voice_id, language] = time.monotonic()
        log.info("voice %s: test sentence %s delivered (%.1f s of speech in %.1f s)", voice_id, language,
                 sample.audio_s, sample.gen_s)
        return
    except asyncio.CancelledError:
        raise
    except PushError as e:
        if e.retry_later or e.status == 404:           # not reachable (tried again at the next sync), or the voice is gone
            log.warning("voice %s: test sentence %s not delivered (%s)", voice_id, language, e)
            return
        reason = f"sample refused: {e}"
    except Exception as e:
        if not isinstance(e, VoiceError):
            log.exception("voice sample: unexpected error")
        reason = str(e or type(e).__name__)
    log.warning("voice %s: test sentence %s failed (%s)", voice_id, language, reason)
    try:
        await app.spark1.voice_status(voice_id, reason[:200])
    except PushError as e:
        log.warning("voice %s: the failure could not be reported (%s)", voice_id, e)
