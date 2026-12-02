"""The voice library: voices the summary can be read out in, made on the operator page.

A voice is made from a reading through one of the microphones or from an uploaded audio or video
file. Either way the best 10 to 20 seconds of speech are cut out, levelled and transcribed; that
clip and its words are all the voice model on the second machine needs to clone the voice. Every
take is first a draft: the operator hears the clip and a test sentence in the cloned voice, then
keeps it, records again, or discards it. Only a kept voice can be selected for the narration.

    data/voices/<id>/voice.json       what is known about the voice
                     reference.wav    the clip (24 kHz mono)
                     sample-de.wav    the test sentences the story service delivered
                     sample-en.wav

These are recordings of real people. They live in the data directory, outside git, and are deleted
with it. docs/INTERFACE.md, "Voice library", is the contract.
"""
from __future__ import annotations

import difflib
import io
import json
import logging
import os
import re
import secrets
import shutil
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import numpy as np
import soxr
from fastapi import APIRouter, Body, Depends, Header, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse

log = logging.getLogger(__name__)

VOICE_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
LANGUAGES = ("de", "en")
EXTENSIONS = ("wav", "mp3", "m4a", "mp4", "flac", "ogg", "opus", "aac", "mov", "webm", "mkv")
RECORD_MAX_S = 60.0
UPLOAD_MAX_BYTES = 500 * 1024 * 1024
SAMPLE_MAX_BYTES = 20 * 1024 * 1024
DECODE_MAX_S = 600.0               # of an uploaded file, the first ten minutes are looked at
DECODE_RATE = 48000
REF_RATE = 24000                   # what the reference clip is stored in
VAD_RATE = 16000
VAD_WINDOW_S = 512 / VAD_RATE
MIN_SPEECH_S = 6.0                 # below this a clone is not worth trying
# The clip must stay short. Measured with Qwen3-TTS 1.7B: references of 5 to 15 s clone the
# speaker (similarity of the model's own speaker embedding 0.98 to 0.99); the same recording at 19.4 s
# gives 0.94 to 0.96, which is what a different person scores, and it sounds like a generic voice.
WHOLE_MAX_S = 15.0                 # a take up to this length is used whole (silence at both ends trimmed)
CUT_MIN_S, CUT_MAX_S, CUT_BEST_S = 10.0, 14.5, 13.0    # a longer one: its best stretch of this length
PAUSE_S = 0.25                     # a cut is made where nobody speaks for at least this long
EDGE_S = 0.2                       # silence kept before and after the clip
QUIET_DBFS = -50.0                 # speech quieter than this: the microphone was off or far away
CLIPPED_SHARE = 0.01               # this share of samples at full scale: overdriven
PEAK = 0.89                        # the clip is levelled to this peak (-1 dBFS)
MATCH_USE_GIVEN = 0.85             # a reading this close to the given text: the given text is the transcript

# What a person reads for a recording: 36 to 39 words, read in 12 to 15 s, with a spread of sounds. Not
# longer: a text of 54 words (19 s) made the clone worse, see WHOLE_MAX_S.
READING = {
    "de": ("Guten Tag. Ich lese diesen kurzen Text, damit der Rechner meine Stimme kennenlernt. "
           "Heute geht es um künstliche Intelligenz, um Quantencomputer und um die Frage, "
           "wie wir unsere Daten auch in zehn Jahren noch zuverlässig schützen."),
    "en": ("Good afternoon. I am reading this short text so that the machine can get to know my voice. "
           "Today is about artificial intelligence, quantum computers, and the question of how we "
           "keep our data safe ten years from now."),
}


class Unusable(ValueError):
    """The take cannot become a voice; the message says why, in words for the operator."""


# ---------------------------------------------------------------------------------- audio
def decode_media(path: Path) -> tuple[np.ndarray, int]:
    """The first audio track of an audio or video file as mono float32, and its sample rate."""
    import av
    parts, n = [], 0
    try:
        with av.open(str(path)) as container:
            if not container.streams.audio:
                raise Unusable("the file has no audio track")
            resampler = av.AudioResampler(format="flt", layout="mono", rate=DECODE_RATE)
            for frame in container.decode(container.streams.audio[0]):
                for out in resampler.resample(frame):
                    x = out.to_ndarray().reshape(-1)
                    parts.append(x)
                    n += len(x)
                if n >= DECODE_MAX_S * DECODE_RATE:
                    break
            for out in resampler.resample(None):
                parts.append(out.to_ndarray().reshape(-1))
    except Unusable:
        raise
    except Exception as e:                         # PyAV raises its own family of errors, and plain ones
        log.info("decode of %s failed: %s: %s", path.name, type(e).__name__, e)
        raise Unusable("this is not an audio or video file this machine can read") from None
    if not parts:
        raise Unusable("the file has no audio in it")
    return np.concatenate(parts).astype(np.float32), DECODE_RATE


@dataclass
class Reference:
    pcm: np.ndarray                # the clip at REF_RATE, levelled
    audio16: np.ndarray            # the same at 16 kHz, for the recogniser
    seconds: float
    speech_s: float
    level_db: float                # of the speech in it, before levelling (dBFS RMS)


def _runs(speech: np.ndarray) -> list[tuple[int, int]]:
    """Stretches of speech as (first window, window after the last), pauses under PAUSE_S bridged."""
    gap = max(1, round(PAUSE_S / VAD_WINDOW_S))
    runs: list[tuple[int, int]] = []
    start = None
    for i, s in enumerate(speech):
        if s and start is None:
            start = i
        elif not s and start is not None:
            runs.append((start, i))
            start = None
    if start is not None:
        runs.append((start, len(speech)))
    merged: list[tuple[int, int]] = []
    for a, b in runs:
        if merged and a - merged[-1][1] < gap:
            merged[-1] = (merged[-1][0], b)
        else:
            merged.append((a, b))
    return merged


def choose_span(speech: np.ndarray) -> tuple[int, int]:
    """Which windows become the clip: everything between first and last speech if that is short
    enough, else the stretch of 12 to 18 s that starts and ends in a pause and holds the most speech."""
    runs = _runs(speech)
    if not runs:
        raise Unusable("no speech was found in it")
    first, last = runs[0][0], runs[-1][1]
    w = VAD_WINDOW_S
    if (last - first) * w <= WHOLE_MAX_S:
        return first, last
    filled = np.concatenate(([0], np.cumsum(speech)))
    best, span = -1.0, None
    for i, (a, _) in enumerate(runs):
        for _, b in runs[i:]:
            length = (b - a) * w
            if length < CUT_MIN_S:
                continue
            if length > CUT_MAX_S:
                break
            score = (filled[b] - filled[a]) / (b - a) - 0.01 * abs(length - CUT_BEST_S)
            if score > best:
                best, span = score, (a, b)
    if span is None:                               # no pauses where they are needed: the densest 15 s
        n = round(CUT_BEST_S / w)
        counts = filled[n:] - filled[:-n]
        a = int(np.argmax(counts))
        span = (a, a + n)
    return span


def make_reference(x: np.ndarray, rate: int, vad) -> Reference:
    """Cut, check and level the clip a voice is cloned from. Raises Unusable with the reason."""
    x = np.ascontiguousarray(x, dtype=np.float32).reshape(-1)
    if len(x) < rate:
        raise Unusable("nothing was recorded")
    if float(np.mean(np.abs(x) >= 0.999)) > CLIPPED_SHARE:
        raise Unusable("the recording is overdriven (clipped); lower the gain or keep more distance to the microphone")
    x16 = x if rate == VAD_RATE else soxr.resample(x, rate, VAD_RATE, quality="HQ")
    vad.reset()
    speech = np.asarray(vad.feed(x16), dtype=np.float32) > 0.5
    total = float(speech.sum()) * VAD_WINDOW_S
    if total < MIN_SPEECH_S:
        raise Unusable(f"only {total:.0f} s of speech were found; at least {MIN_SPEECH_S:.0f} s are needed")
    a, b = choose_span(speech)
    speech_s = float(speech[a:b].sum()) * VAD_WINDOW_S
    if speech_s < MIN_SPEECH_S:
        raise Unusable(f"the best stretch holds only {speech_s:.0f} s of speech; at least {MIN_SPEECH_S:.0f} s are needed")
    win = round(VAD_WINDOW_S * VAD_RATE)
    spoken = np.concatenate([x16[i * win:(i + 1) * win] for i in range(a, b) if speech[i]])
    level_db = 20 * float(np.log10(max(float(np.sqrt(np.mean(spoken ** 2))), 1e-9)))
    if level_db < QUIET_DBFS:
        raise Unusable(f"far too quiet ({level_db:.0f} dBFS); is the transmitter switched on and not muted?")
    t0 = max(0.0, a * VAD_WINDOW_S - EDGE_S)
    t1 = min(len(x) / rate, b * VAD_WINDOW_S + EDGE_S)
    cut = x[round(t0 * rate):round(t1 * rate)]

    def levelled(to_rate: int) -> np.ndarray:      # after resampling: that can raise the peaks
        y = cut if rate == to_rate else soxr.resample(cut, rate, to_rate, quality="HQ")
        return (y * np.float32(min(PEAK / max(float(np.max(np.abs(y))), 1e-6), 31.6))).astype(np.float32)   # at most +30 dB

    return Reference(pcm=levelled(REF_RATE), audio16=levelled(VAD_RATE), seconds=round(len(cut) / rate, 2),
                     speech_s=round(speech_s, 2), level_db=round(level_db, 1))


def _words(text: str) -> list[str]:
    return re.findall(r"[^\W_]+", text.lower())


def match(given: str, heard: str) -> float:
    """How much of the given text was heard, 0 to 1 (order matters; casing and punctuation do not)."""
    a, b = _words(given), _words(heard)
    if not a or not b:
        return 0.0
    return round(difflib.SequenceMatcher(None, a, b, autojunk=False).ratio(), 2)


def wav_bytes(pcm: np.ndarray, rate: int) -> bytes:
    import soundfile as sf
    out = io.BytesIO()
    sf.write(out, np.clip(pcm, -1.0, 1.0), rate, format="WAV", subtype="PCM_16")
    return out.getvalue()


class Take:
    """A recording in progress: one channel of what the capture thread reads, up to RECORD_MAX_S."""

    def __init__(self, channel: int, rate: int, max_s: float = RECORD_MAX_S):
        self.channel, self.rate = channel, rate
        self._left = int(max_s * rate)
        self._parts: list[np.ndarray] = []
        self._n = 0

    def feed(self, pcm: np.ndarray) -> None:
        """pcm: int32 (n, channels), as the audio sources deliver it. Called from the capture thread."""
        if self._left <= 0:
            return
        x = pcm[:self._left, self.channel].copy()
        self._parts.append(x)
        self._left -= len(x)
        self._n += len(x)

    @property
    def seconds(self) -> float:
        return round(self._n / self.rate, 1)

    def audio(self) -> np.ndarray:
        parts = list(self._parts)
        if not parts:
            return np.zeros(0, dtype=np.float32)
        return np.concatenate(parts).astype(np.float32) / np.float32(2 ** 31)


# ---------------------------------------------------------------------------------- the library
def _atomic(path: Path, data: bytes) -> None:
    tmp = path.with_name(f".{path.name}.part")
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


class VoiceLibrary:
    """The voices on disk. Drafts stay until the operator keeps or discards them, also across a
    restart of the service: a take is not lost because the service started again before its review."""

    def __init__(self, directory: Path, wall: Callable[[], str] = lambda: time.strftime("%Y-%m-%dT%H:%M:%S%z")):
        self.dir, self._wall = Path(directory), wall
        self._lock = threading.RLock()
        self._voices: dict[str, dict] = {}
        self.dir.mkdir(parents=True, exist_ok=True)
        shutil.rmtree(self.incoming, ignore_errors=True)
        for folder in sorted(self.dir.iterdir()):
            if not folder.is_dir() or not VOICE_ID.match(folder.name):
                continue
            try:
                v = json.loads((folder / "voice.json").read_text(encoding="utf-8"))
                usable = v["id"] == folder.name and v.get("status") in ("draft", "ready") \
                    and (folder / "reference.wav").is_file()
            except (OSError, ValueError, KeyError, TypeError):
                usable = False
            if usable:
                self._voices[v["id"]] = v
            else:
                log.info("voice library: removing %s (an incomplete folder)", folder.name)
                shutil.rmtree(folder, ignore_errors=True)

    @property
    def incoming(self) -> Path:
        return self.dir / ".incoming"

    # ------------------------------------------------------------------ reading
    def public(self, v: dict) -> dict:
        vid, versions = v["id"], v.get("sample_versions") or {}
        return {**{k: v.get(k) for k in ("id", "name", "status", "origin", "language", "seconds", "speech_s",
                                         "level_db", "match", "transcript", "created_wall", "clone_error")},
                "audio_url": f"/api/voices/{vid}/audio?v=1",
                "samples": {x: f"/api/voices/{vid}/sample?language={x}&v={versions[x]}" if versions.get(x) else None
                            for x in LANGUAGES}}

    def list(self) -> list[dict]:
        with self._lock:
            return [self.public(v) for v in sorted(self._voices.values(), key=lambda v: v["created_epoch"])]

    def get(self, voice_id: str) -> dict | None:
        with self._lock:
            v = self._voices.get(voice_id)
            return self.public(v) if v else None

    def name(self, voice_id: str) -> str | None:
        with self._lock:
            v = self._voices.get(voice_id)
            return v["name"] if v else None

    def is_ready(self, voice_id: str) -> bool:
        with self._lock:
            return self._voices.get(voice_id, {}).get("status") == "ready"

    def file(self, voice_id: str, name: str) -> Path | None:
        if not VOICE_ID.match(voice_id) or voice_id not in self._voices:
            return None
        path = self.dir / voice_id / name
        return path if path.is_file() else None

    # ------------------------------------------------------------------ writing
    def _save(self, v: dict) -> None:
        _atomic(self.dir / v["id"] / "voice.json", json.dumps(v, ensure_ascii=False, indent=1).encode())

    def clean_name(self, name) -> str:
        name = " ".join(str(name or "").split())[:60]
        if name:
            return name
        with self._lock:
            return f"Voice {len(self._voices) + 1}"

    def create(self, *, name: str, origin: str, ref: Reference, transcript: str, language: str | None,
               matched: float | None) -> dict:
        with self._lock:
            vid = "v-" + secrets.token_hex(4)
            while vid in self._voices or (self.dir / vid).exists():
                vid = "v-" + secrets.token_hex(4)
            (self.dir / vid).mkdir()
            _atomic(self.dir / vid / "reference.wav", wav_bytes(ref.pcm, REF_RATE))
            v = {"id": vid, "name": self.clean_name(name), "status": "draft", "origin": origin, "language": language,
                 "seconds": ref.seconds, "speech_s": ref.speech_s, "level_db": ref.level_db, "match": matched,
                 "transcript": transcript, "created_wall": self._wall(), "created_epoch": time.time(),
                 "consent_wall": self._wall(), "clone_error": None, "sample_versions": {}}
            self._save(v)
            self._voices[vid] = v
            return self.public(v)

    def _change(self, voice_id: str, **fields) -> dict:
        with self._lock:
            v = self._voices.get(voice_id)
            if v is None:
                raise KeyError(voice_id)
            v.update(fields)
            self._save(v)
            return self.public(v)

    def keep(self, voice_id: str) -> dict:
        return self._change(voice_id, status="ready")

    def rename(self, voice_id: str, name) -> dict:
        name = " ".join(str(name or "").split())[:60]
        if not name:
            raise ValueError("name must not be empty")
        return self._change(voice_id, name=name)

    def set_clone_error(self, voice_id: str, detail: str | None) -> dict:
        return self._change(voice_id, clone_error=detail)

    def set_sample(self, voice_id: str, language: str, data: bytes) -> dict:
        with self._lock:
            v = self._voices.get(voice_id)
            if v is None:
                raise KeyError(voice_id)
            _atomic(self.dir / voice_id / f"sample-{language}.wav", data)
            versions = dict(v.get("sample_versions") or {})
            versions[language] = int(versions.get(language) or 0) + 1
            return self._change(voice_id, sample_versions=versions, clone_error=None)

    def delete(self, voice_id: str) -> None:
        with self._lock:
            if self._voices.pop(voice_id, None) is None:
                raise KeyError(voice_id)
            shutil.rmtree(self.dir / voice_id, ignore_errors=True)


# ---------------------------------------------------------------------------------- making voices
class VoiceMaker:
    """Turns a take into a draft voice. Needs the engine for the microphones, the recogniser and
    the events; one take is worked on at a time."""

    def __init__(self, engine, library: VoiceLibrary):
        self.engine, self.library = engine, library
        self._busy = threading.Lock()
        self._vad = None

    # ------------------------------------------------------------------ state for the dashboards
    def recording(self) -> dict | None:
        take = self.engine.voice_take
        return {"channel": take.channel, "seconds": take.seconds} if take else None

    def snapshot(self) -> dict:
        return {"voices": self.library.list(), "recording": self.recording()}

    def announce(self) -> None:
        self.engine.emit({"type": "voices", **self.snapshot()})

    # ------------------------------------------------------------------ recording
    def record_start(self, channel) -> dict:
        e = self.engine
        if not isinstance(channel, int) or isinstance(channel, bool) or not 0 <= channel < e.n_ch:
            raise ValueError(f"channel must be between 0 and {e.n_ch - 1}")
        if e.voice_take is not None:
            raise RuntimeError("a recording is already running")
        if e.source.status not in ("ok", "eof"):
            raise RuntimeError(f"the audio device delivers nothing ({e.source.status}); is the receiver plugged in?")
        e.voice_take = Take(channel, e.rate)
        self.announce()
        return {"recording": self.recording()}

    def record_cancel(self) -> dict:
        self.engine.voice_take = None
        self.announce()
        return {"recording": None}

    def record_stop(self, name, language, consent) -> dict:
        e = self.engine
        take = e.voice_take
        if take is None:
            raise RuntimeError("no recording is running")
        if language is not None and language not in LANGUAGES:
            raise ValueError(f"language must be one of {LANGUAGES} or null")
        if consent is not True:
            raise ValueError("consent must be true: the person has to agree to their voice being used")
        e.voice_take = None
        try:
            return self._make(take.audio(), take.rate, name, "recording", language)
        finally:
            self.announce()

    # ------------------------------------------------------------------ upload
    def from_file(self, path: Path, name) -> dict:
        try:
            pcm, rate = decode_media(path)
            return self._make(pcm, rate, name, "upload", None)
        finally:
            self.announce()

    # ------------------------------------------------------------------ the work
    def _make(self, pcm: np.ndarray, rate: int, name, origin: str, read_language: str | None) -> dict:
        with self._busy:
            if self._vad is None:
                from .audio.vad import Vad
                self._vad = Vad()
            ref = make_reference(pcm, rate, self._vad)
            given = READING[read_language] if read_language else None
            final = self.engine.final
            if final is None and given is None:
                raise RuntimeError("the recogniser that writes down the words is not loaded yet; try again in a moment")
            heard, language = "", read_language
            if final is not None:
                result = final.transcribe(ref.audio16, read_language)
                heard, language = " ".join(result.text.split()), result.language or read_language
            matched = match(given, heard) if given and final is not None else None
            if given and (final is None or matched >= MATCH_USE_GIVEN):
                transcript = given                 # the exact wording and punctuation, which the voice model profits from
            elif len(_words(heard)) >= 5:
                transcript = heard
            else:
                raise Unusable("hardly any words could be understood in it")
            voice = self.library.create(name=name, origin=origin, ref=ref, transcript=transcript,
                                        language=language if language in LANGUAGES else None, matched=matched)
            log.info("voice %s (%s) from a %s: %.1f s, %.1f s of speech, %.0f dBFS%s", voice["id"], voice["name"],
                     origin, ref.seconds, ref.speech_s, ref.level_db,
                     f", reading matched {matched:.0%}" if matched is not None else "")
            return voice

    # ------------------------------------------------------------------ what the operator decides
    def keep(self, voice_id: str) -> dict:
        voice = self.library.keep(voice_id)
        self.announce()
        return voice

    def rename(self, voice_id: str, name) -> dict:
        voice = self.library.rename(voice_id, name)
        self.announce()
        return voice

    def delete(self, voice_id: str) -> dict:
        self.library.delete(voice_id)
        if self.engine.config.get("voice") == voice_id:
            self.engine.set_config(voice="")
        self.announce()
        return {"deleted": voice_id}

    def delivered(self, voice: dict) -> dict:
        self.announce()
        return voice


# ---------------------------------------------------------------------------------- routes
def voices_router(maker: VoiceMaker, get_token: Callable[[], str] = lambda: "") -> APIRouter:
    router = APIRouter()
    library = maker.library

    def check_token(x_stage_token: str | None = Header(default=None)):
        import hmac
        token = get_token()
        if token and not hmac.compare_digest(token.encode(), (x_stage_token or "").encode()):
            raise HTTPException(403, "missing or wrong X-Stage-Token")

    def guarded(fn, *a, **kw):
        try:
            return fn(*a, **kw)
        except KeyError:
            raise HTTPException(404, "no such voice")
        except Unusable as e:
            raise HTTPException(422, str(e))
        except RuntimeError as e:
            raise HTTPException(409, str(e))
        except ValueError as e:
            raise HTTPException(422, str(e))

    def known(voice_id: str) -> str:
        if not VOICE_ID.match(voice_id) or library.get(voice_id) is None:
            raise HTTPException(404, "no such voice")
        return voice_id

    @router.get("/api/voices")
    def voices():
        return {**maker.snapshot(), "reading": READING,
                "limits": {"record_max_s": RECORD_MAX_S, "upload_max_mb": UPLOAD_MAX_BYTES // (1024 * 1024),
                           "extensions": list(EXTENSIONS)}}

    @router.post("/api/voices/record/start")
    def record_start(body: dict = Body(default={})):
        return guarded(maker.record_start, body.get("channel", 0))

    @router.post("/api/voices/record/stop")
    def record_stop(body: dict = Body(default={})):
        return guarded(maker.record_stop, body.get("name"), body.get("language"), body.get("consent"))

    @router.post("/api/voices/record/cancel")
    def record_cancel():
        return maker.record_cancel()

    @router.post("/api/voices/upload")
    async def upload(request: Request, name: str = "", filename: str = "", consent: str = ""):
        if consent not in ("1", "true"):
            raise HTTPException(422, "consent=1 is required: the person has to agree to their voice being used")
        ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
        if ext not in EXTENSIONS:
            raise HTTPException(415, f"the file must be one of: {', '.join(EXTENSIONS)}")
        declared = request.headers.get("content-length", "")
        limit_mb = UPLOAD_MAX_BYTES // (1024 * 1024)
        if declared.isdigit() and int(declared) > UPLOAD_MAX_BYTES:
            raise HTTPException(413, f"the file is larger than {limit_mb} MB")
        library.incoming.mkdir(parents=True, exist_ok=True)
        path = library.incoming / f"{secrets.token_hex(8)}.{ext}"
        try:
            size = 0
            with open(path, "wb") as f:
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > UPLOAD_MAX_BYTES:
                        raise HTTPException(413, f"the file is larger than {limit_mb} MB")
                    f.write(chunk)
            if size == 0:
                raise HTTPException(422, "the file is empty")
            shown = name or filename.rsplit("/", 1)[-1].rsplit(".", 1)[0]
            return await run_in_threadpool(guarded, maker.from_file, path, shown)
        finally:
            path.unlink(missing_ok=True)           # the original is not kept, only the clip cut from it

    @router.post("/api/voices/{voice_id}/keep")
    def keep(voice_id: str):
        return guarded(maker.keep, known(voice_id))

    @router.patch("/api/voices/{voice_id}")
    def rename(voice_id: str, body: dict = Body(default={})):
        return guarded(maker.rename, known(voice_id), body.get("name"))

    @router.delete("/api/voices/{voice_id}")
    def delete(voice_id: str):
        return guarded(maker.delete, known(voice_id))

    @router.get("/api/voices/{voice_id}/audio")
    def audio(voice_id: str):
        path = library.file(voice_id, "reference.wav")
        if path is None:
            raise HTTPException(404, "no such voice")
        return FileResponse(path, media_type="audio/wav", headers={"Cache-Control": "no-cache"})

    @router.get("/api/voices/{voice_id}/sample")
    def sample(voice_id: str, language: str = "de"):
        path = library.file(voice_id, f"sample-{language}.wav") if language in LANGUAGES else None
        if path is None:
            raise HTTPException(404, "no test sentence in that language for this voice yet")
        return FileResponse(path, media_type="audio/wav", headers={"Cache-Control": "no-cache"})

    # ------------------------------------------------------------------ what the story service delivers
    @router.post("/api/voices/{voice_id}/sample", dependencies=[Depends(check_token)])
    async def sample_upload(voice_id: str, request: Request, language: str = "de"):
        known(voice_id)
        if language not in LANGUAGES:
            raise HTTPException(422, f"language must be one of {LANGUAGES}")
        declared = request.headers.get("content-length", "")
        if declared.isdigit() and int(declared) > SAMPLE_MAX_BYTES:
            raise HTTPException(413, "the test sentence is too large")
        data = await request.body()
        if len(data) > SAMPLE_MAX_BYTES:
            raise HTTPException(413, "the test sentence is too large")
        if not (data[:4] == b"RIFF" and data[8:12] == b"WAVE"):
            raise HTTPException(415, "body is not a WAV file")
        voice = await run_in_threadpool(guarded, library.set_sample, voice_id, language, data)
        return maker.delivered(voice)

    @router.post("/api/voices/{voice_id}/status", dependencies=[Depends(check_token)])
    def status(voice_id: str, body: dict = Body(default={})):
        detail = body.get("clone_error")
        detail = " ".join(str(detail).split())[:300] if detail else None
        return maker.delivered(guarded(library.set_clone_error, known(voice_id), detail))

    return router
