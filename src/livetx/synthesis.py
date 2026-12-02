"""The synthesis: one slide across the talks of an event, made by the story service after the last talk.

Three bullets per talk and what the talks have to do with each other, in German and English, with the
claims and quotes every line rests on (for the operator) and, if a voice is selected, a recording of it
being read out. It is the AI's own take beside those of the people on stage, so the operator can make it
again or hide a line, but not rewrite it.

    data/synthesis/<id>/synthesis.json                  the slide and everything about it
                        narration-<language>-<voice>.wav

Not tied to one session, so it is kept beside the sessions and not in their journals; it is deleted
with the rest of the data directory. docs/INTERFACE.md, "Synthesis", is the contract.
"""
from __future__ import annotations

import hmac
import json
import logging
import re
import shutil
import threading
import time
from pathlib import Path
from typing import Callable

from fastapi import APIRouter, Body, Depends, Header, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse

from .stage import (AUDIO_MIME, AUDIO_TYPES, MAX_AUDIO_BYTES, STAGE_SILENT_S, VOICE_ID, _clean, _media_type, _read_body,
                    _write_replacing, sniff_audio)
from .voices import _atomic

log = logging.getLogger(__name__)

SYNTHESIS_ID = re.compile(r"^y-\d{8}-\d{6}(-\d{1,3})?$")
LINE_ID = re.compile(r"^(H|S-[1-9]|[A-K]-[1-9])$")
CLAIM_ID = re.compile(r"^[A-K]\d{1,2}$")
LANGUAGES = ("de", "en")
MAX_TALKS = 10
PARTS = re.compile(r"^(headline|synthesis|talk:[A-K])$")


# ---------------------------------------------------------------------------------- what the story service sends
def _text(value, limit: int = 400) -> str:
    return _clean(value, limit) or ""


def _sources(value) -> list[str]:
    return [s for s in value if isinstance(s, str) and CLAIM_ID.match(s)][:40] if isinstance(value, list) else []


def _line(raw, ids: set[str]) -> dict | None:
    """One bullet or point: {"id", "text", "sources"}; None if it is not one, or its id is taken. A
    synthesis point also has "grounds": what its two claims say, of which "text" is the AI's conclusion."""
    if not isinstance(raw, dict) or not isinstance(raw.get("id"), str) or not LINE_ID.match(raw["id"]) \
            or raw["id"] in ids or not _text(raw.get("text")):
        return None
    ids.add(raw["id"])
    line = {"id": raw["id"], "text": _text(raw["text"]), "sources": _sources(raw.get("sources"))}
    if raw["id"].startswith("S-") and _text(raw.get("grounds")):
        line["grounds"] = _text(raw["grounds"])
    return line


def clean_slide(raw) -> dict:
    """A slide as the story service delivers it, reduced to what is known. Raises ValueError if it has no
    talk with a bullet."""
    if not isinstance(raw, dict):
        raise ValueError("a version must be an object")
    ids: set[str] = set()
    talks = []
    for t in raw.get("talks") if isinstance(raw.get("talks"), list) else []:
        letter = t.get("talk") if isinstance(t, dict) else None
        if not isinstance(letter, str) or not re.fullmatch(r"[A-K]", letter) or letter in {x["talk"] for x in talks}:
            continue
        bullets = [b for b in (_line(x, ids) for x in (t.get("bullets") if isinstance(t.get("bullets"), list) else [])[:6])
                   if b and b["id"].startswith(letter + "-")]
        if bullets:
            talks.append({"talk": letter, "bullets": bullets})
    if not talks:
        raise ValueError("a version needs at least one talk with a bullet")
    points = [p for p in (_line(x, ids) for x in (raw.get("synthesis") if isinstance(raw.get("synthesis"), list) else [])[:6])
              if p and p["id"].startswith("S-")]
    return {"headline": _text(raw.get("headline"), 200), "talks": talks[:MAX_TALKS], "synthesis": points}


def clean_result(body) -> dict:
    """The body of POST /api/synthesis/{id}/result, cleaned. Raises ValueError if it cannot be used."""
    if not isinstance(body, dict) or not isinstance(body.get("versions"), dict):
        raise ValueError("versions is required")
    versions = {language: clean_slide(body["versions"][language]) for language in LANGUAGES if language in body["versions"]}
    if not versions:
        raise ValueError(f"versions needs one of {LANGUAGES}")
    language = body.get("language") if body.get("language") in versions else next(iter(versions))
    claims = {}
    for cid, c in (body.get("claims") if isinstance(body.get("claims"), dict) else {}).items():
        if isinstance(cid, str) and CLAIM_ID.match(cid) and isinstance(c, dict) and len(claims) < 200:
            claims[cid] = {"statement": _text(c.get("statement"), 500), "quote": _text(c.get("quote"), 700),
                           "time": _text(c.get("time"), 12), "exact": c.get("exact") is True}
    links = [{"id": _text(x.get("id"), 8), "kind": _text(x.get("kind"), 30), "text": _text(x.get("text")),
              "grounds": _text(x.get("grounds")), "sources": _sources(x.get("sources")),
              "score": x["score"] if isinstance(x.get("score"), int) and not isinstance(x.get("score"), bool) else 0}
             for x in (body.get("links") if isinstance(body.get("links"), list) else [])[:30] if isinstance(x, dict)]
    talks = [{"letter": t["letter"], "session_id": _text(t.get("session_id"), 80), "title": _text(t.get("title"), 300),
              "speakers": [_text(s, 80) for s in t.get("speakers") if isinstance(s, str)][:6]
              if isinstance(t.get("speakers"), list) else [],
              "words": t.get("words") if isinstance(t.get("words"), int) else None}
             for t in (body.get("talks") if isinstance(body.get("talks"), list) else [])[:MAX_TALKS]
             if isinstance(t, dict) and isinstance(t.get("letter"), str) and re.fullmatch(r"[A-K]", t["letter"])]
    rejected = [{"id": _text(r.get("id"), 8), "kind": _text(r.get("kind"), 20), "text": _text(r.get("text")),
                 "reason": _text(r.get("reason"), 300), "rewritten": _clean(r.get("rewritten"), 400),
                 "kept": r.get("kept") is True, "second_reason": _clean(r.get("second_reason"), 300)}
                for r in (body.get("rejected") if isinstance(body.get("rejected"), list) else [])[:60] if isinstance(r, dict)]
    timings = {str(k)[:30]: round(float(v), 2) for k, v in (body.get("timings") or {}).items()
               if isinstance(v, (int, float)) and not isinstance(v, bool)} if isinstance(body.get("timings"), dict) else {}
    notes = [_text(n, 300) for n in (body.get("notes") if isinstance(body.get("notes"), list) else [])[:40] if isinstance(n, str)]
    return {"language": language, "versions": versions, "claims": claims, "links": links, "talks": talks,
            "rejected": rejected, "dropped": len(body["dropped"]) if isinstance(body.get("dropped"), list) else 0,
            "timings": timings, "notes": notes}


def clean_marks(raw) -> list[dict]:
    """Where each part of a narration starts: [{"part": "headline" | "talk:A" | "synthesis", "t": seconds}]."""
    try:
        marks = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        raise ValueError("marks is not JSON") from None
    if marks is None:
        return []
    if not isinstance(marks, list) or len(marks) > 20:
        raise ValueError("marks must be a short list")
    out = []
    for m in marks:
        if not isinstance(m, dict) or not isinstance(m.get("part"), str) or not PARTS.match(m["part"]) \
                or not isinstance(m.get("t"), (int, float)) or isinstance(m.get("t"), bool) or not 0 <= m["t"] < 3600:
            raise ValueError('each mark needs {"part": "headline" | "talk:A" | "synthesis", "t": seconds}')
        out.append({"part": m["part"], "t": round(float(m["t"]), 2)})
    return sorted(out, key=lambda m: m["t"])


def clean_hidden(raw) -> list[str] | None:
    """The lines a narration left out because they were hidden when it was read, as it says so itself
    (a JSON list of line ids); None if it does not say."""
    if raw is None:
        return None
    try:
        lines = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        raise ValueError("hidden is not JSON") from None
    if not isinstance(lines, list) or len(lines) > 64 or not all(isinstance(x, str) and LINE_ID.match(x) for x in lines):
        raise ValueError('hidden must be a list of line ids such as ["A-2", "S-1"]')
    return sorted(set(lines))


class Outdated(ValueError):
    """A narration that was read from the slide as it was before a line was hidden or shown."""


# ---------------------------------------------------------------------------------- on disk
class SynthesisLibrary:
    """The slides on disk; the newest one is the current one."""

    def __init__(self, directory: Path, wall: Callable[[], str] = lambda: time.strftime("%Y-%m-%dT%H:%M:%S%z")):
        self.dir, self._wall = Path(directory), wall
        self._lock = threading.RLock()
        self._items: dict[str, dict] = {}
        self.dir.mkdir(parents=True, exist_ok=True)
        for folder in sorted(self.dir.iterdir()):
            if not folder.is_dir() or not SYNTHESIS_ID.match(folder.name):
                continue
            try:
                item = json.loads((folder / "synthesis.json").read_text(encoding="utf-8"))
                if item["id"] != folder.name or not isinstance(item["sessions"], list):
                    raise ValueError("not a synthesis")
            except (OSError, ValueError, KeyError, TypeError) as e:
                log.warning("synthesis %s cannot be read (%s); left as it is", folder.name, e)
                continue
            self._items[item["id"]] = item

    def _save(self, item: dict) -> dict:
        _atomic(self.dir / item["id"] / "synthesis.json", json.dumps(item, ensure_ascii=False, indent=1).encode())
        return item

    def _get(self, synthesis_id: str) -> dict:
        item = self._items.get(synthesis_id)
        if item is None:
            raise KeyError(synthesis_id)
        return item

    def current(self) -> dict | None:
        with self._lock:
            return max(self._items.values(), key=lambda x: x["created_epoch"], default=None)

    def get(self, synthesis_id: str) -> dict | None:
        with self._lock:
            return self._items.get(synthesis_id)

    def with_sessions(self, sessions: list[str]) -> dict | None:
        """The newest slide that was asked for these very sessions, whatever became of it."""
        with self._lock:
            found = [x for x in self._items.values() if x["sessions"] == sessions]
            return max(found, key=lambda x: x["created_epoch"], default=None)

    def request(self, sessions: list[str]) -> dict:
        with self._lock:
            base = "y-" + time.strftime("%Y%m%d-%H%M%S")
            sid, n = base, 1
            while sid in self._items or (self.dir / sid).exists():
                n += 1
                sid = f"{base}-{n}"
            (self.dir / sid).mkdir()
            item = {"id": sid, "status": "requested", "step": None, "detail": None, "sessions": list(sessions),
                    "created_wall": self._wall(), "created_epoch": time.time(), "updated_wall": self._wall(),
                    "language": None, "versions": {}, "claims": {}, "links": [], "talks": [], "rejected": [],
                    "dropped": 0, "timings": {}, "notes": [], "hidden": [], "narrations": []}
            self._items[sid] = item
            return self._save(item)

    def set_status(self, synthesis_id: str, status: str, step: str | None, detail: str | None) -> dict:
        with self._lock:
            item = self._get(synthesis_id)
            if item["status"] == "ready":          # a late "rendering" must not hide a slide that is there
                return item
            item.update(status=status, step=step, detail=detail, updated_wall=self._wall())
            return self._save(item)

    def set_result(self, synthesis_id: str, result: dict) -> dict:
        """`result`: from clean_result. The slide is ready; what was hidden or read out before is void."""
        with self._lock:
            item = self._get(synthesis_id)
            for old in item["narrations"]:
                (self.dir / synthesis_id / old["file"]).unlink(missing_ok=True)
            item.update(result, status="ready", step=None, detail=None, hidden=[], narrations=[], updated_wall=self._wall())
            return self._save(item)

    def lines(self, item: dict) -> set[str]:
        slide = next(iter(item["versions"].values()), None)
        if slide is None:
            return set()
        return ({b["id"] for t in slide["talks"] for b in t["bullets"]} | {p["id"] for p in slide["synthesis"]}
                | ({"H"} if slide["headline"] else set()))

    def hide(self, synthesis_id: str, line: str, hidden: bool) -> dict:
        """Take a line off the slide, in every language, or put it back. A recording made before no longer
        says what the slide shows, so the recordings go."""
        with self._lock:
            item = self._get(synthesis_id)
            if line not in self.lines(item):
                raise ValueError(f"the slide has no line {line}")
            now = sorted(set(item["hidden"]) - {line} | ({line} if hidden else set()))
            if now != item["hidden"]:
                for old in item["narrations"]:
                    (self.dir / synthesis_id / old["file"]).unlink(missing_ok=True)
                item.update(hidden=now, narrations=[], updated_wall=self._wall())
                self._save(item)
            return item

    def add_narration(self, synthesis_id: str, language: str, voice: str, voice_name: str | None, ext: str,
                      data: bytes, marks: list[dict], hidden: list[str] | None = None) -> dict:
        """Keep a narration. `hidden`: the lines it left out; if the slide hides other lines by now, the
        narration says a line the operator took off (or misses one that is back) and is refused."""
        with self._lock:
            item = self._get(synthesis_id)
            if language not in item["versions"]:
                raise ValueError(f"the slide has no version in '{language}'")
            if hidden is not None and sorted(hidden) != sorted(item["hidden"]):
                raise Outdated("a line was hidden or shown after this was read: it no longer says what the slide shows")
            path = _write_replacing(self.dir / synthesis_id, f"narration-{language}-{voice}", ext, data)
            previous = next((x for x in item["narrations"] if (x["language"], x["voice"]) == (language, voice)), None)
            entry = {"language": language, "voice": voice, "voice_name": voice_name, "file": path.name,
                     "mime": AUDIO_MIME[ext], "bytes": len(data), "marks": marks, "wall": self._wall(),
                     "version": (previous["version"] + 1) if previous else 1}
            item["narrations"] = [x for x in item["narrations"] if x is not previous] + [entry]
            item["updated_wall"] = self._wall()
            return self._save(item)

    def narration(self, item: dict, language: str, voice: str) -> dict | None:
        return next((x for x in item["narrations"] if (x["language"], x["voice"]) == (language, voice)), None)

    def narration_file(self, synthesis_id: str, language: str, voice: str) -> tuple[Path, str] | None:
        with self._lock:
            item = self._items.get(synthesis_id)
            entry = self.narration(item, language, voice) if item else None
            return (self.dir / synthesis_id / entry["file"], entry["mime"]) if entry else None

    def delete(self, synthesis_id: str) -> None:
        with self._lock:
            self._get(synthesis_id)
            del self._items[synthesis_id]
            shutil.rmtree(self.dir / synthesis_id, ignore_errors=True)


# ---------------------------------------------------------------------------------- as the pages see it
def narration_url(synthesis_id: str, language: str, voice: str, version: int) -> str:
    return f"/api/synthesis/audio?id={synthesis_id}&language={language}&voice={voice}&v={version}"


def picture_of(store, session_id: str) -> str | None:
    """The picture that stands for a talk on the slide: the first highlight of its summary that has one,
    else its newest. A hidden picture is never used."""
    if store.session(session_id) is None:
        return None
    shown = {img["n"]: img["url"] for img in store.images(session_id) if img["status"] == "done" and img["url"]}
    summary = store.summary(session_id)
    for version in (summary["versions"].values() if summary else ()):
        for h in version["highlights"]:
            if h.get("minute") in shown:
                return shown[h["minute"]]
    return shown[max(shown)] if shown else None


def public(item: dict | None, store) -> dict | None:
    """The synthesis as `GET /api/synthesis`, the `synthesis` event and `hello` carry it."""
    if item is None:
        return None
    talks = [{**t, "image_url": picture_of(store, t["session_id"])} for t in item["talks"]]
    narrations = [{"language": n["language"], "voice": n["voice"], "voice_name": n["voice_name"], "marks": n["marks"],
                   "wall": n["wall"], "url": narration_url(item["id"], n["language"], n["voice"], n["version"])}
                  for n in item["narrations"]]
    keep = ("id", "status", "step", "detail", "sessions", "created_wall", "updated_wall", "language", "versions",
            "claims", "links", "rejected", "dropped", "timings", "notes", "hidden")
    return {**{k: item[k] for k in keep}, "talks": talks, "narrations": narrations}


def day_of(session_id: str) -> str:
    """The local day a session started on: its id is that moment, YYYYMMDD-HHMMSS."""
    return session_id[:8]


def sessions_of_the_programme(store, programme, day: str | None = None) -> list[str] | None:
    """The newest stopped session of every talk of the programme, in the programme's order; None if a talk
    has none yet (or there is no programme). With `day` (see day_of) only sessions started on that day count."""
    if programme is None or not programme.talks:
        return None
    found = []
    stopped = [s for s in store.sessions() if s.get("stopped_wall")          # newest first
               and (day is None or day_of(s["id"]) == day)]
    for talk in programme.talks:
        session = next((s for s in stopped if s.get("talk") == talk.key), None)
        if session is None:
            return None
        found.append(session["id"])
    return found


# ---------------------------------------------------------------------------------- routes
def synthesis_router(library: SynthesisLibrary, store, emit: Callable[[dict], None], get_programme: Callable[[], object],
                     get_token: Callable[[], str] = lambda: "", health=None, get_voice: Callable[[], str] = lambda: "",
                     voice_name: Callable[[str], str | None] = lambda voice: None) -> APIRouter:
    """Routes of the synthesis slide. The operator's are open like the rest of the service; the ones the
    story service writes to need the stage token.

    get_programme()   the programme of the event (config.Programme) or None
    health            where the heartbeat of the story service is kept (stage.StageHealth)
    get_voice()       id of the voice the operator selected for the narration; "" = none
    """
    router = APIRouter()

    def check_token(x_stage_token: str | None = Header(default=None)):
        token = get_token()
        if token and not hmac.compare_digest(token.encode(), (x_stage_token or "").encode()):
            raise HTTPException(403, "missing or wrong X-Stage-Token")

    def announce(item: dict) -> dict:
        event = {"type": "synthesis", "synthesis": public(item, store)}
        emit(event)
        return event["synthesis"]

    def known(synthesis_id: str | None) -> dict:
        item = library.get(synthesis_id) if synthesis_id else library.current()
        if item is None or (synthesis_id and not SYNTHESIS_ID.match(synthesis_id)):
            raise HTTPException(404, "no such synthesis")
        return item

    def story_connected() -> bool:
        beat = health.current() if health is not None else None
        return beat is not None and beat["age_s"] <= STAGE_SILENT_S

    def request_for(sessions: list[str]) -> dict:
        item = library.request(sessions)
        announce(item)
        emit({"type": "synthesis_request", "id": item["id"], "sessions": item["sessions"]})
        return item

    def after_stop(session_id: str) -> None:
        """A talk has stopped: if every talk of the programme has now been held on this day, and no slide was
        asked for exactly these sessions yet, ask for it. A session of another day (a rehearsal, an earlier
        run of the programme) does not stand in for a talk that is still to come: the slide would be written
        while that talk runs, and the story machine is then busy when its pictures are due. Asking by hand
        (POST /api/synthesis/request) takes the newest session of every talk whatever its day.
        Called by the engine; never raises."""
        try:
            sessions = sessions_of_the_programme(store, get_programme(), day=day_of(session_id))
            if sessions and len(sessions) >= 2 and session_id in sessions and library.with_sessions(sessions) is None:
                log.info("every talk of the programme has stopped: asking for the synthesis of %s", ", ".join(sessions))
                request_for(sessions)
        except Exception:
            log.exception("could not ask for the synthesis")

    router.after_stop = after_stop                 # the server hands it to the engine

    @router.get("/api/synthesis")
    def synthesis_get():
        item = library.current()
        if item is None:
            raise HTTPException(404, "no synthesis yet")
        return public(item, store)

    @router.post("/api/synthesis/request")
    def synthesis_request(body: dict = Body(default={})):
        """Operator: make the slide (again). Without `sessions`, for the talks of the programme."""
        sessions = body.get("sessions")
        if sessions is None:
            sessions = sessions_of_the_programme(store, get_programme())
            if sessions is None:
                raise HTTPException(409, "not every talk of the programme has a finished session yet; name the sessions")
        if not isinstance(sessions, list) or not 1 <= len(sessions) <= MAX_TALKS or len(set(map(str, sessions))) != len(sessions) \
                or not all(isinstance(s, str) for s in sessions):
            raise HTTPException(422, f"sessions must be a list of one to {MAX_TALKS} different session ids")
        for s in sessions:
            session = store.session(s)
            if session is None:
                raise HTTPException(404, f"no such session: {s}")
            if not session.get("stopped_wall"):
                raise HTTPException(409, f"session {s} is still running")
        if not story_connected():
            raise HTTPException(409, "the story machine is not connected; it makes the slide")
        return public(request_for(sessions), store)

    @router.post("/api/synthesis/{synthesis_id}/status", dependencies=[Depends(check_token)])
    def synthesis_status(synthesis_id: str, body: dict = Body(default={})):
        known(synthesis_id)
        if body.get("status") not in ("rendering", "failed"):
            raise HTTPException(422, "status must be 'rendering' or 'failed'")
        return announce(library.set_status(synthesis_id, body["status"], _clean(body.get("step"), 80),
                                           _clean(body.get("detail"), 400)))

    @router.post("/api/synthesis/{synthesis_id}/result", dependencies=[Depends(check_token)])
    def synthesis_result(synthesis_id: str, body: dict = Body(default={})):
        known(synthesis_id)
        try:
            result = clean_result(body)
        except ValueError as e:
            raise HTTPException(422, str(e))
        return announce(library.set_result(synthesis_id, result))

    def spoken(language, voice) -> tuple[str, str]:
        if language not in LANGUAGES:
            raise HTTPException(422, f"language must be one of {LANGUAGES}")
        if not isinstance(voice, str) or not VOICE_ID.match(voice):
            raise HTTPException(422, "voice is not the id of a voice")
        return language, voice

    @router.post("/api/synthesis/{synthesis_id}/audio/status", dependencies=[Depends(check_token)])
    def synthesis_audio_status(synthesis_id: str, body: dict = Body(default={})):
        """The story service is reading the slide out, or could not. Nothing is stored."""
        known(synthesis_id)
        language, voice = spoken(body.get("language"), body.get("voice"))
        if body.get("status") not in ("rendering", "failed"):
            raise HTTPException(422, "status must be 'rendering' or 'failed'")
        event = {"type": "synthesis_narration_status", "id": synthesis_id, "language": language, "voice": voice,
                 "status": body["status"], "detail": _clean(body.get("detail"), 300)}
        emit(event)
        return event

    @router.post("/api/synthesis/{synthesis_id}/audio", dependencies=[Depends(check_token)])
    async def synthesis_audio(synthesis_id: str, request: Request, language: str | None = None, voice: str | None = None,
                              marks: str | None = None, hidden: str | None = None):
        known(synthesis_id)
        language, voice = spoken(language, voice)
        if _media_type(request) not in AUDIO_TYPES:
            raise HTTPException(415, "content type must be audio/wav, audio/flac or audio/mpeg")
        try:
            where, left_out = clean_marks(marks), clean_hidden(hidden)
        except ValueError as e:
            raise HTTPException(422, str(e))
        data = await _read_body(request, MAX_AUDIO_BYTES)
        ext = sniff_audio(data)
        if ext is None:
            raise HTTPException(415, "body is not a WAV, FLAC or MP3 file")
        try:
            item = await run_in_threadpool(library.add_narration, synthesis_id, language, voice, voice_name(voice), ext,
                                           data, where, left_out)
        except ValueError as e:
            raise HTTPException(409, str(e))
        return announce(item)

    @router.get("/api/synthesis/audio")
    def synthesis_audio_get(id: str, language: str, voice: str):
        found = library.narration_file(id, *spoken(language, voice)) if SYNTHESIS_ID.match(id) else None
        if found is None or not found[0].exists():
            raise HTTPException(404, "no such recording")
        return FileResponse(found[0], media_type=found[1], headers={"Cache-Control": "no-cache"})

    @router.post("/api/synthesis/line")
    def synthesis_line(body: dict = Body(default={})):
        """Operator: take one line off the slide (or put it back). The text itself cannot be changed."""
        item = known(body.get("id"))
        line, hidden = body.get("line"), body.get("hidden", True)
        if not isinstance(line, str) or not LINE_ID.match(line) or not isinstance(hidden, bool):
            raise HTTPException(422, 'needs {"line": "A-2" | "S-1" | "H", "hidden": true | false}')
        try:
            return announce(library.hide(item["id"], line, hidden))
        except ValueError as e:
            raise HTTPException(404, str(e))

    @router.post("/api/synthesis/narrate")
    def synthesis_narrate(body: dict = Body(default={})):
        """Operator: have the slide read out in the selected voice."""
        item = known(body.get("id"))
        language = body.get("language")
        if language not in item["versions"]:
            raise HTTPException(409, f"there is no slide in '{language}' yet")
        voice = get_voice()
        if not voice:
            raise HTTPException(409, "no voice is selected for the narration")
        if not story_connected():
            raise HTTPException(409, "the story machine is not connected; it speaks the narration")
        event = {"type": "synthesis_narration_request", "id": item["id"], "language": language, "voice": voice}
        emit(event)
        return event

    @router.post("/api/synthesis/play")
    def synthesis_play(body: dict = Body(default={})):
        """Operator: start or stop the reading on the audience view. Nothing is stored."""
        action = body.get("action")
        if action not in ("play", "stop"):
            raise HTTPException(422, "action must be 'play' or 'stop'")
        item = known(body.get("id"))
        event = {"type": "synthesis_play", "action": action, "id": item["id"]}
        if action == "play":
            language, voice = body.get("language"), get_voice()
            entry = library.narration(item, language, voice) if voice and language in LANGUAGES else None
            if entry is None:
                raise HTTPException(409, f"the slide has not been read out in '{language}' in the selected voice yet")
            event.update(language=language, voice=voice, marks=entry["marks"],
                         audio_url=narration_url(item["id"], language, voice, entry["version"]))
        emit(event)
        return event

    return router
