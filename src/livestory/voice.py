"""The narration: a summary of a talk, spoken by a voice model in a cloned voice.

Off unless [voice] enabled = true. The voices are those of the voice library on the transcription
machine (docs/INTERFACE.md, "Voice library"); voices.py keeps a copy of their reference recordings
here and the voice worker (workers/voice.py) clones from them. These are recordings of real people:
they live outside git (data/voice_ref/) and exist only with that person's consent, which the
operator confirms when making the voice.

    await voice.speak(text, language, voice_id)   -> Narration (WAV bytes, its length, what it took)
    await voice.forget(voice_id)                  the worker drops what it kept of a removed voice
    await voice.health()                          -> "ok" | "loading" | "down"
"""
from __future__ import annotations

import asyncio
import io
import logging
import math
import re
import struct
import time
import wave
from dataclasses import dataclass
from typing import TYPE_CHECKING

import httpx

from .client import PushError
from .lane import READING

if TYPE_CHECKING:
    from .app import App

log = logging.getLogger(__name__)

WAV_MAGIC = b"RIFF"
MAX_CHUNK_CHARS = 320          # a voice model drifts on long passages: it gets a few sentences at a time
VOICE_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")    # it becomes a directory name here and in the worker
LANGUAGES = ("de", "en")       # what the voice model is asked to speak; German first
REFERENCE_AUDIO, REFERENCE_TEXT = "reference.wav", "reference.txt"     # a voice on disk: <voices_dir>/<id>/ with these


class VoiceError(Exception):
    """The voice worker could not be asked or gave nothing usable. `retry_later` is True if the worker
    was not there or not ready, so that the same request can succeed in a moment."""

    def __init__(self, message: str, retry_later: bool = False):
        super().__init__(message)
        self.retry_later = retry_later


@dataclass
class Narration:
    wav: bytes
    audio_s: float             # length of the speech
    gen_s: float               # what the model took
    model: str


def as_spoken(text: str, words: dict[str, str] | None) -> str:
    """The text as it is handed to the voice: a word the voice gets wrong is replaced by a spelling it reads
    right ([voice.say] in story.toml, per language). Whole words as they are written, capitals included;
    the longest first, so that a name of two words goes before its parts. What is shown stays as it is."""
    for word in sorted(words or {}, key=len, reverse=True):
        text = re.sub(rf"(?<!\w){re.escape(word)}(?!\w)", lambda _m, to=words[word]: to, text)
    return text


async def speak(app: "App", text: str, language: str, voice: str) -> "Narration":
    """What every narration goes through: the words of [voice.say] respelt, then the voice worker."""
    return await app.voice.speak(as_spoken(text, app.cfg.voice.say.get(language)), language, voice)


def narration_text(title: str | None, text: str) -> str:
    """What is spoken: the headline as a sentence of its own, then the summary."""
    title = " ".join((title or "").split()).rstrip(".!?: ")
    body = "\n\n".join(" ".join(p.split()) for p in re.split(r"\n\s*\n", text or "") if p.strip())
    return f"{title}.\n\n{body}" if title and body else body or title


def chunks(text: str, limit: int = MAX_CHUNK_CHARS) -> list[str]:
    """The text in pieces of whole sentences, each at most `limit` characters; paragraphs are not joined."""
    out: list[str] = []
    for paragraph in re.split(r"\n\s*\n", text):
        cur = ""
        for sentence in re.split(r"(?<=[.!?…])\s+", " ".join(paragraph.split())):
            if not sentence:
                continue
            if cur and len(cur) + 1 + len(sentence) > limit:
                out.append(cur)
                cur = sentence
            else:
                cur = f"{cur} {sentence}".strip()
        if cur:
            out.append(cur)
    return out


def wav_seconds(data: bytes) -> float:
    with wave.open(io.BytesIO(data)) as w:
        return w.getnframes() / float(w.getframerate() or 1)


def placeholder_wav(seconds: float = 2.0, rate: int = 16000) -> bytes:
    """Three soft tones: stands in for speech where there is no voice model."""
    frames = bytearray()
    for i in range(int(seconds * rate)):
        tone = (392.0, 494.0, 587.0)[min(2, int(3 * i / (seconds * rate)))]
        frames += struct.pack("<h", int(6000 * math.sin(2 * math.pi * tone * i / rate)))
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(bytes(frames))
    return out.getvalue()


class VoiceWorkerClient:
    """HTTP client for the voice worker (workers/voice.py): POST /speak, DELETE /voices/{id}, GET /health."""

    def __init__(self, url: str, *, timeout_s: float = 180.0, transport: httpx.AsyncBaseTransport | None = None):
        self._http = httpx.AsyncClient(base_url=url.rstrip("/"), timeout=httpx.Timeout(timeout_s, connect=5.0),
                                       transport=transport, trust_env=False)

    async def speak(self, text: str, language: str, voice: str) -> Narration:
        t0 = time.monotonic()
        try:
            r = await self._http.post("/speak", json={"text": text, "language": language, "voice": voice})
        except httpx.TimeoutException:
            raise VoiceError("timeout") from None
        except httpx.HTTPError as e:
            raise VoiceError(f"no connection ({type(e).__name__})", retry_later=True) from None
        if r.status_code != 200:
            raise VoiceError(f"HTTP {r.status_code}: {r.text[:160]}", retry_later=r.status_code == 503)
        if not r.content.startswith(WAV_MAGIC):
            raise VoiceError("the worker did not return a WAV file")
        try:
            gen_s = float(r.headers["X-Gen-Seconds"])
        except (KeyError, ValueError):
            gen_s = time.monotonic() - t0
        return Narration(r.content, round(wav_seconds(r.content), 2), round(gen_s, 2), r.headers.get("X-Model") or "")

    async def forget(self, voice: str) -> None:
        """Tell the worker that a voice is gone. Best effort: the worker also looks for the reference on
        disk before every use, so a call that does not get through only leaves a little memory in use."""
        try:
            await self._http.delete(f"/voices/{voice}", timeout=5.0)
        except httpx.HTTPError as e:
            log.warning("could not tell the voice worker to forget %s (%s)", voice, type(e).__name__)

    async def health(self) -> str:
        try:
            r = await self._http.get("/health", timeout=2.0, headers={"Connection": "close"})
            status = r.json().get("status") if r.status_code == 200 else None
        except (httpx.HTTPError, ValueError, AttributeError):
            return "down"
        return {"ok": "ok", "loading": "loading"}.get(status, "down")

    async def aclose(self) -> None:
        await self._http.aclose()


class FakeVoice:
    """Stands in for the voice worker: tones instead of speech, no model, no voice of anybody. Any voice id
    is accepted; `fail` is True (everything fails) or the voice ids that cannot be cloned."""

    model = "fake-voice"

    def __init__(self, delay: float = 0.0, fail: bool | set[str] | tuple[str, ...] = False):
        self.delay, self.fail = delay, fail
        self.calls: list[tuple[str, str, str]] = []        # (text, language, voice) of every request
        self.forgotten: list[str] = []

    async def speak(self, text: str, language: str, voice: str) -> Narration:
        self.calls.append((text, language, voice))
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.fail is True or (self.fail and voice in self.fail):
            raise VoiceError("simulated failure")
        wav = placeholder_wav()
        return Narration(wav, round(wav_seconds(wav), 2), self.delay, self.model)

    async def forget(self, voice: str) -> None:
        self.forgotten.append(voice)

    async def health(self) -> str:
        return "ok"

    async def aclose(self) -> None:
        return None


async def _say(app: "App", session_id: str, language: str, voice: str, status: str, detail: str | None = None) -> None:
    """Tell the operator how this narration is doing. Best effort: it changes nothing here if it is not heard."""
    try:
        await app.spark1.narration_status(session_id, language, voice, status, detail)
    except PushError as e:
        log.warning("narration %s of %s: status %r was not accepted (%s)", language, session_id, status, e)


async def run_narration(app: "App", session_id: str, language: str, voice: str, title: str | None = None,
                        text: str | None = None) -> None:
    """Speak one summary version in one voice and deliver it. Without `text` (the operator asked for this
    narration) the version is fetched first. Takes the lane like a summary would: nothing else is drawn or
    written while the voice model runs, and it goes before the pictures that are still waiting."""
    from . import voices                               # (voices imports this module)
    t0 = time.monotonic()

    def finish(status: str, detail: str | None = None, **extra) -> None:
        app.jobs.record({"type": "narration", "session_id": session_id, "language": language, "voice": voice,
                         "status": status, "detail": detail, "total_s": round(time.monotonic() - t0, 2), **extra})
        log.log(logging.INFO if status == "done" else logging.WARNING, "narration %s of %s in voice %s: %s%s",
                language, session_id, voice, status, f" ({detail})" if detail else "")

    try:
        await _say(app, session_id, language, voice, "rendering")
        if text is None:
            try:
                summary = await app.spark1.summary(session_id)
                version = summary["versions"][language]
                title, text = version.get("title"), version["text"]
                if not isinstance(text, str) or not text.strip():
                    raise KeyError(language)
            except (KeyError, TypeError, ValueError):
                raise VoiceError(f"there is no summary in {language!r} to speak") from None
        spoken = narration_text(title, text)
        await voices.ensure(app, voice)
        async with app.lane.slot(READING, f"narration {language}", 1 + LANGUAGES.index(language)):
            narration = await speak(app, spoken, language, voice)
            app.last["voice_s"] = narration.gen_s
        await app.spark1.post_narration(session_id, narration.wav, language, voice)
        finish("done", voice_s=narration.gen_s, audio_s=narration.audio_s, model=narration.model,
               words=len(spoken.split()))
    except asyncio.CancelledError:
        raise
    except PushError as e:                             # the summary could not be fetched or the narration not delivered
        detail = str(e)[:200]
        if e.retry_later:
            finish("undelivered", detail)              # nobody there to tell; taken on again at the next connect
        else:
            finish("failed", detail)
            await _say(app, session_id, language, voice, "failed", detail)
    except Exception as e:
        if not isinstance(e, VoiceError):
            log.exception("narration: unexpected error")
        detail = str(e or type(e).__name__)[:200]
        finish("failed", detail)
        await _say(app, session_id, language, voice, "failed", detail)
