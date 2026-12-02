"""Receiving side for the story stage (docs/INTERFACE.md): one image per minute, and per
session a summary with an optional narration. A second machine pushes them here; this module
stores them with the session and tells the dashboards.

The routes depend only on the store, a broadcast function and two getters, so they can be
tested (and reused) without the engine.
"""
from __future__ import annotations

import hmac
import os
import re
import time
from pathlib import Path
from typing import Callable

from fastapi import APIRouter, Body, Depends, Header, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse

from .store import Store, now_epoch

MAX_IMAGE_BYTES = 20 * 1024 * 1024
MAX_AUDIO_BYTES = 100 * 1024 * 1024
MAX_MINUTE = 24 * 60
IMAGE_TYPES = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp"}
AUDIO_TYPES = {"audio/wav": "wav", "audio/x-wav": "wav", "audio/wave": "wav", "audio/flac": "flac",
               "audio/x-flac": "flac", "audio/mpeg": "mp3", "audio/mp3": "mp3"}
AUDIO_MIME = {"wav": "audio/wav", "flac": "audio/flac", "mp3": "audio/mpeg"}
IMAGE_MIME = {ext: mime for mime, ext in IMAGE_TYPES.items()}
STAGE_STATUSES = ("rendering", "failed", "skipped")    # skipped: too little was said for a picture
SUMMARY_LANGUAGES = ("de", "en")
STAGE_STATES = ("starting", "idle", "busy", "error")
STAGE_SILENT_S = 15.0              # no heartbeat for this long: the story service counts as not connected
VOICE_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")    # as in voices.py
WORKER_STATES = ("ok", "loading", "down")
# load and temperatures of the second machine, under the names of this service's own `telemetry` event
STAGE_TELEMETRY = ("gpu_temp_c", "zone_max_c", "gpu_power_w", "gpu_util_pct", "gpu_clock_mhz", "gpu_clock_max_mhz",
                   "mem_total_gb", "mem_available_gb", "load1", "uptime_s", "disk_free_gb")
PREFLIGHT_STATUSES = ("ok", "warn", "fail")
MAX_PREFLIGHT_CHECKS = 40


def sniff_image(data: bytes) -> str | None:
    """File extension by magic bytes, or None if this is not PNG, JPEG or WebP."""
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:3] == b"\xff\xd8\xff":
        return "jpg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


def sniff_audio(data: bytes) -> str | None:
    """File extension by magic bytes, or None if this is not WAV, FLAC or MP3."""
    if data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        return "wav"
    if data[:4] == b"fLaC":
        return "flac"
    if data[:3] == b"ID3" or (len(data) > 1 and data[0] == 0xFF and data[1] & 0xE0 == 0xE0):
        return "mp3"
    return None


def _media_type(request: Request) -> str:
    return request.headers.get("content-type", "").split(";")[0].strip().lower()


async def _read_body(request: Request, limit: int) -> bytes:
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > limit:
        raise HTTPException(413, f"body is larger than {limit // (1024 * 1024)} MB")
    chunks, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise HTTPException(413, f"body is larger than {limit // (1024 * 1024)} MB")
        chunks.append(chunk)
    return b"".join(chunks)


def _write_replacing(directory: Path, stem: str, ext: str, data: bytes) -> Path:
    """Write `<stem>.<ext>` atomically and remove an earlier upload with another extension."""
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / f"{stem}.{ext}"
    tmp = directory / f".{stem}.{ext}.part"
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, target)
    for other in directory.glob(f"{stem}.*"):
        if other != target:
            other.unlink(missing_ok=True)
    return target


def _clean(value, limit: int) -> str | None:
    if value is None:
        return None
    value = str(value).strip()
    return value[:limit] or None


def _number(value, lo: float, hi: float) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not lo <= value <= hi:
        return None
    return round(float(value), 2)


def _preflight_report(raw) -> dict | None:
    """The story machine's own checks as its heartbeat carries them (preflight.py), reduced to the
    known fields: at most 40 checks, short strings, the counts recomputed. None if it is not a report."""
    if not isinstance(raw, dict) or not isinstance(raw.get("checks"), list):
        return None
    checks = []
    for c in raw["checks"]:
        if len(checks) >= MAX_PREFLIGHT_CHECKS:
            break
        if not isinstance(c, dict) or c.get("status") not in PREFLIGHT_STATUSES:
            continue
        key, title = _clean(c.get("key"), 40), _clean(c.get("title"), 80)
        if key and title:
            checks.append({"key": key, "title": title, "status": c["status"],
                           "detail": _clean(c.get("detail"), 300) or "", "hint": _clean(c.get("hint"), 300)})
    counts = {s: sum(1 for c in checks if c["status"] == s) for s in PREFLIGHT_STATUSES}
    return {"role": "story", "host": _clean(raw.get("host"), 80), "wall": _clean(raw.get("wall"), 40),
            "checks": checks, "summary": counts, "ready": counts["fail"] == 0}


class StageHealth:
    """The last heartbeat of the story service. Kept in memory only: it describes the other
    machine as it is now, and after a restart of this service the next one is 5 s away."""

    def __init__(self):
        self.last: dict | None = None
        self.preflight: dict | None = None     # its own checks, for GET /api/preflight; not part of `last`
        self._at = 0.0

    def update(self, body: dict, wall: str) -> dict:
        """Keep the known fields of a heartbeat; raises ValueError if it has no valid state."""
        if body.get("state") not in STAGE_STATES:
            raise ValueError(f"state must be one of {STAGE_STATES}")
        queue = body.get("queue")
        workers = body.get("workers") if isinstance(body.get("workers"), dict) else {}
        models = body.get("models") if isinstance(body.get("models"), list) else []
        last = body.get("last") if isinstance(body.get("last"), dict) else {}
        tele = body.get("telemetry") if isinstance(body.get("telemetry"), dict) else {}
        zones = tele.get("zones_c") if isinstance(tele.get("zones_c"), dict) else {}
        self.last = {
            "state": body["state"], "detail": _clean(body.get("detail"), 300),
            "queue": queue if isinstance(queue, int) and not isinstance(queue, bool) and 0 <= queue < 10000 else None,
            "workers": {str(k)[:20]: v for k, v in list(workers.items())[:8] if v in WORKER_STATES},
            # the model behind each worker, by name, for the operator's list of what is loaded where
            "models": [{"key": m["key"][:20], "name": _clean(m.get("name"), 80) or "", "state": m["state"]}
                       for m in models[:8] if isinstance(m, dict) and isinstance(m.get("key"), str) and m["key"]
                       and m.get("state") in WORKER_STATES],
            "last": {k: _number(last.get(k), 0, 3600) for k in ("prompt_s", "image_s", "summary_s", "voice_s")},
            "telemetry": {**{k: _number(tele.get(k), -50, 1e9) for k in STAGE_TELEMETRY},
                          "zones_c": {str(k)[:24]: _number(v, -50, 200) for k, v in list(zones.items())[:16]}},
            "version": _clean(body.get("version"), 40), "received_wall": wall,
            # it translates the live transcript right now: the pages wait a moment for its translation
            "translate": body.get("translate") is True,
        }
        # kept beside `last`, which is broadcast with every heartbeat and should stay small
        self.preflight = _preflight_report(body.get("preflight"))
        self._at = time.monotonic()
        return self.last

    def current(self) -> dict | None:
        """The last heartbeat with its age in seconds, or None if there has never been one."""
        if self.last is None:
            return None
        return {**self.last, "age_s": round(time.monotonic() - self._at, 1)}


def stage_router(store: Store, emit: Callable[[dict], None], current_session_id: Callable[[], str | None],
                 get_token: Callable[[], str] = lambda: "", health: StageHealth | None = None,
                 get_voice: Callable[[], str] = lambda: "",
                 voice_name: Callable[[str], str | None] = lambda voice: None) -> APIRouter:
    """Routes of the image, summary and narration stage.

    emit(event)            broadcast to the WebSocket clients
    current_session_id()   the running session, else the most recent one, else None
    get_token()            shared secret for the endpoints the story stage writes to; "" = open
    health                 where the heartbeat of the story service is kept
    get_voice()            id of the voice the operator selected for the narration; "" = none
    voice_name(id)         its name, or None if there is no such voice
    """
    router = APIRouter()
    health = health or StageHealth()

    def check_token(x_stage_token: str | None = Header(default=None)):
        token = get_token()
        if token and not hmac.compare_digest(token.encode(), (x_stage_token or "").encode()):
            raise HTTPException(403, "missing or wrong X-Stage-Token")

    def sid(session: str | None) -> str:
        s = session or current_session_id()
        if not s or store.session(s) is None:
            raise HTTPException(404, "no such session")
        return s

    def minute_no(n: int) -> int:
        if not 0 <= n < MAX_MINUTE:
            raise HTTPException(422, f"minute must be between 0 and {MAX_MINUTE - 1}")
        return n

    def wall() -> str:
        return store.wall(now_epoch())

    def image_event(session_id: str, n: int) -> dict:
        return {"type": "minute_image", **store.image(session_id, n)}

    def summary_event(session_id: str) -> dict:
        return {"type": "summary", **store.summary(session_id)}

    # ------------------------------------------------------------------ the live transcript, translated
    @router.post("/api/segments/{segment_id}/translation", dependencies=[Depends(check_token)])
    def segment_translation(segment_id: str, body: dict = Body(default={})):
        """The story machine's translation of one finished segment (its language model, from the text).
        It takes the place of the one the final model made with the text; the pages are told."""
        seg = store.segment(segment_id)
        if seg is None or (body.get("session_id") not in (None, seg["session_id"])):
            raise HTTPException(404, "no such segment")
        language, text = body.get("language"), _clean(body.get("text"), 2000)
        if language not in SUMMARY_LANGUAGES or language == seg["language"]:
            raise HTTPException(422, f"language must be one of {SUMMARY_LANGUAGES} and not the one spoken")
        if not text:
            raise HTTPException(422, "text is missing")
        store.record({"type": "segment_translation", "session_id": seg["session_id"], "id": segment_id,
                      "language": language, "text": text, "by": "stage", "model": _clean(body.get("model"), 80),
                      "wall": wall()})
        event = {"type": "translation", "id": segment_id, "session_id": seg["session_id"], "language": language,
                 "text": text, "by": "stage"}
        emit(event)
        return event

    # ------------------------------------------------------------------ heartbeat of the story service
    @router.post("/api/stage/status", dependencies=[Depends(check_token)])
    def stage_status(body: dict = Body(default={})):
        try:
            status = health.update(body, wall())
        except ValueError as e:
            raise HTTPException(422, str(e))
        event = {"type": "stage_status", **status}
        emit(event)
        return event

    @router.get("/api/stage/status")
    def stage_status_get():
        return health.current()

    @router.get("/api/stage/token-check", dependencies=[Depends(check_token)])
    def token_check():
        """For the story machine's preflight: is its token the one this service expects? Changes nothing."""
        return {"ok": True}

    # ------------------------------------------------------------------ minute images
    @router.post("/api/minutes/{n}/image/status", dependencies=[Depends(check_token)])
    def image_status(n: int, body: dict = Body(default={}), session: str | None = None):
        s, n = sid(session), minute_no(n)
        if body.get("status") not in STAGE_STATUSES:
            raise HTTPException(422, f"status must be one of {STAGE_STATUSES}")
        store.record({"type": "minute_image_status", "session_id": s, "n": n, "status": body["status"],
                      "detail": _clean(body.get("detail"), 500), "wall": wall()})
        event = image_event(s, n)
        emit(event)
        return event

    @router.post("/api/minutes/{n}/image", dependencies=[Depends(check_token)])
    async def image_upload(n: int, request: Request, session: str | None = None, prompt: str | None = None,
                           model: str | None = None, seed: str | None = None, gen_s: float | None = None,
                           caption: str | None = None):
        s, n = sid(session), minute_no(n)
        if _media_type(request) not in IMAGE_TYPES:
            raise HTTPException(415, f"content type must be one of {sorted(IMAGE_TYPES)}")
        data = await _read_body(request, MAX_IMAGE_BYTES)
        ext = sniff_image(data)                     # the bytes decide, not the header
        if ext is None:
            raise HTTPException(415, "body is not a PNG, JPEG or WebP image")

        def save() -> dict:
            path = _write_replacing(store.session_dir(s) / "images", f"minute_{n:03d}", ext, data)
            store.record({"type": "minute_image", "session_id": s, "n": n,
                          "path": str(path.relative_to(store.dir)), "mime": IMAGE_MIME[ext], "bytes": len(data),
                          "prompt": _clean(prompt, 4000), "model": _clean(model, 200), "seed": _clean(seed, 40),
                          "gen_s": None if gen_s is None else round(gen_s, 2), "caption": _clean(caption, 300),
                          "wall": wall()})
            return image_event(s, n)

        event = await run_in_threadpool(save)
        emit(event)
        return event

    @router.get("/api/minutes/{n}/image")
    def image_get(n: int, session: str | None = None):
        found = store.image_file(sid(session), n)
        if found is None or not found[0].exists():
            raise HTTPException(404, f"no image for minute {n}")
        return FileResponse(found[0], media_type=found[1], headers={"Cache-Control": "no-cache"})

    @router.post("/api/minutes/{n}/image/hide")
    def image_hide(n: int, body: dict = Body(default={}), session: str | None = None):
        """Operator: take a picture off the audience view (or put it back). The file stays stored."""
        s = sid(session)
        hidden = body.get("hidden", True)
        if not isinstance(hidden, bool):
            raise HTTPException(422, "hidden must be true or false")
        if store.image_file(s, n) is None:
            raise HTTPException(404, f"no image for minute {n}")
        store.record({"type": "minute_image_status", "session_id": s, "n": n,
                      "status": "hidden" if hidden else "done", "by": "operator", "wall": wall()})
        event = image_event(s, n)
        emit(event)
        return event

    @router.get("/api/images")
    def images(session: str | None = None):
        return store.images(sid(session))

    # ------------------------------------------------------------------ summary and narration
    @router.post("/api/sessions/{session_id}/summary", dependencies=[Depends(check_token)])
    def summary_post(session_id: str, body: dict = Body(default={})):
        s = sid(session_id)
        text = body.get("text")
        if not isinstance(text, str) or not text.strip():
            raise HTTPException(422, "text is required")
        language = body.get("language")
        if language is not None and language not in SUMMARY_LANGUAGES:
            raise HTTPException(422, f"language must be one of {SUMMARY_LANGUAGES}")
        raw = body.get("highlights") or []
        if not isinstance(raw, list) or len(raw) > 200:
            raise HTTPException(422, "highlights must be a list")
        highlights = []
        for h in raw:
            minute = h.get("minute") if isinstance(h, dict) else None
            if not isinstance(minute, int) or isinstance(minute, bool) or not 0 <= minute < MAX_MINUTE:
                raise HTTPException(422, 'each highlight needs {"minute": <number>, "caption": "..."}')
            highlights.append({"minute": minute, "caption": _clean(h.get("caption"), 300) or ""})
        store.record({"type": "summary", "session_id": s, "title": _clean(body.get("title"), 300),
                      "text": text.strip()[:20000], "language": language or "und",
                      "highlights": highlights, "wall": wall()})
        event = summary_event(s)
        emit(event)
        return event

    @router.get("/api/sessions/{session_id}/summary")
    def summary_get(session_id: str):
        summary = store.summary(sid(session_id))
        if summary is None:
            raise HTTPException(404, "no summary for this session yet")
        return summary

    def spoken(language: str | None, voice: str | None) -> tuple[str | None, str | None]:
        """Language and voice of a narration as given in a query or body, checked."""
        if language is not None and language not in SUMMARY_LANGUAGES:
            raise HTTPException(422, f"language must be one of {SUMMARY_LANGUAGES}")
        if voice is not None and not VOICE_ID.match(voice):
            raise HTTPException(422, "voice is not the id of a voice")
        return language, voice

    @router.post("/api/sessions/{session_id}/summary/audio/status", dependencies=[Depends(check_token)])
    def audio_status(session_id: str, body: dict = Body(default={})):
        """The story service is speaking a narration, or could not. Nothing is stored."""
        s = sid(session_id)
        language, voice = spoken(body.get("language"), body.get("voice"))
        if body.get("status") not in STAGE_STATUSES:
            raise HTTPException(422, f"status must be one of {STAGE_STATUSES}")
        event = {"type": "narration_status", "session_id": s, "language": language, "voice": voice,
                 "status": body["status"], "detail": _clean(body.get("detail"), 300)}
        emit(event)
        return event

    @router.post("/api/sessions/{session_id}/summary/audio", dependencies=[Depends(check_token)])
    async def audio_upload(session_id: str, request: Request, language: str | None = None, voice: str | None = None):
        s = sid(session_id)
        language, voice = spoken(language, voice)
        if _media_type(request) not in AUDIO_TYPES:
            raise HTTPException(415, "content type must be audio/wav, audio/flac or audio/mpeg")
        data = await _read_body(request, MAX_AUDIO_BYTES)
        ext = sniff_audio(data)
        if ext is None:
            raise HTTPException(415, "body is not a WAV, FLAC or MP3 file")

        def save() -> dict:
            stem = f"narration-{language or 'und'}-{voice or 'x'}" if language or voice else "narration"
            path = _write_replacing(store.session_dir(s) / "summary", stem, ext, data)
            store.record({"type": "summary_audio", "session_id": s, "path": str(path.relative_to(store.dir)),
                          "mime": AUDIO_MIME[ext], "bytes": len(data), "wall": wall(), "language": language,
                          "voice": voice, "voice_name": voice_name(voice) if voice else None})
            return summary_event(s)

        event = await run_in_threadpool(save)
        emit(event)
        return event

    @router.get("/api/sessions/{session_id}/summary/audio")
    def audio_get(session_id: str, language: str | None = None, voice: str | None = None):
        found = store.summary_audio_file(sid(session_id), *spoken(language, voice))
        if found is None or not found[0].exists():
            raise HTTPException(404, "no narration for this session yet")
        return FileResponse(found[0], media_type=found[1], headers={"Cache-Control": "no-cache"})

    @router.post("/api/summary/narrate")
    def summary_narrate(body: dict = Body(default={})):
        """Operator: have the summary in that language spoken in the selected voice."""
        s = sid(body.get("session"))
        language, _ = spoken(body.get("language"), None)
        if language is None:
            raise HTTPException(422, f"language must be one of {SUMMARY_LANGUAGES}")
        voice = get_voice()
        if not voice:
            raise HTTPException(409, "no voice is selected for the narration")
        summary = store.summary(s)
        if summary is None or language not in summary["versions"]:
            raise HTTPException(409, f"there is no summary in '{language}' for this session yet")
        beat = health.current()
        if beat is None or beat["age_s"] > STAGE_SILENT_S:
            raise HTTPException(409, "the story machine is not connected; it speaks the narration")
        event = {"type": "narration_request", "session_id": s, "language": language, "voice": voice}
        emit(event)
        return event

    @router.post("/api/summary/play")
    def summary_play(body: dict = Body(default={})):
        """Operator: start or stop the narration on the audience view. Nothing is stored.
        With a language it is the narration in the selected voice, without one the newest."""
        action = body.get("action")
        if action not in ("play", "stop"):
            raise HTTPException(422, "action must be 'play' or 'stop'")
        s = sid(body.get("session"))
        language, _ = spoken(body.get("language"), None)
        event = {"type": "summary_play", "action": action, "session_id": s}
        if action == "play" and language is not None:
            voice = get_voice()
            narration = store.narration(s, language, voice) if voice else None
            if narration is None:
                raise HTTPException(409, f"no narration in '{language}' in the selected voice for this session yet")
            event.update(language=language, voice=voice, audio_url=narration["url"])
        elif action == "play":
            summary = store.summary(s)
            if summary is None or not summary["audio_url"]:
                raise HTTPException(409, "no narration for this session yet")
            event.update(language=None, voice=None, audio_url=summary["audio_url"])
        emit(event)
        return event

    return router
