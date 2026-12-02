"""HTTP + WebSocket server. See docs/INTERFACE.md for the contract."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Body, FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from . import export, preflight
from .config import public_styles
from .engine import Engine
from .stage import StageHealth, stage_router
from .synthesis import synthesis_router
from .voices import voices_router

log = logging.getLogger(__name__)
WEB = Path(__file__).parent / "web"
DROPPABLE = {"levels", "telemetry", "stats"}        # periodic events a slow client may miss


class FreshStatic(StaticFiles):
    """Scripts and stylesheets are checked with the server on every load, like the pages that
    use them. Without the header a browser keeps them for a time of its own choosing, and a
    new page then runs with an old script: a button that does nothing."""

    def file_response(self, *args, **kwargs) -> Response:
        response = super().file_response(*args, **kwargs)
        response.headers["Cache-Control"] = "no-cache"
        return response


class Hub:
    """Fans engine events (emitted from worker threads) out to WebSocket clients."""

    def __init__(self):
        self.loop: asyncio.AbstractEventLoop | None = None
        self.clients: set[asyncio.Queue] = set()

    def emit(self, event: dict):
        if self.loop is None or not self.clients:
            return
        msg = json.dumps(event, ensure_ascii=False)
        self.loop.call_soon_threadsafe(self._fanout, event["type"], msg)

    def _fanout(self, kind: str, msg: str):
        for q in self.clients:
            if q.full():
                if kind in DROPPABLE:
                    continue
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            q.put_nowait(msg)


def build() -> str:
    """The newest change time among the files of the pages. A page carries the build it was loaded
    with (`stamped`), every hello the one on disk: a page that finds itself older loads itself
    again (core.js). Without that, a display that stays open across an update of the service keeps
    running the scripts from before it."""
    try:
        return f"{max(f.stat().st_mtime_ns for f in WEB.rglob('*') if f.suffix in ('.html', '.js', '.css')) // 1_000_000:x}"
    except (OSError, ValueError):
        return ""


def stamped(html: str) -> str:
    """The page with the change time of each script and stylesheet in its address, so that a
    changed file has a new address and no copy a browser kept can stand in for it; and with the
    build of the pages (`build`) in its head."""
    def stamp(m: re.Match) -> str:
        try:
            return f'{m[1]}?v={(WEB / m[1].lstrip("/")).stat().st_mtime_ns // 1_000_000:x}"'
        except OSError:
            return m[0]
    html = html.replace("<head>", f'<head>\n  <meta name="livetx-build" content="{build()}">', 1)
    return re.sub(r'(/static/(?:js|css)/[\w.-]+)"', stamp, html)


def create_app(engine: Engine) -> FastAPI:
    hub = Hub()
    health = StageHealth()
    engine.emit = hub.emit

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        hub.loop = asyncio.get_running_loop()
        engine.start()
        yield
        await asyncio.to_thread(engine.shutdown)

    app = FastAPI(title="livetx", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.engine, app.state.hub, app.state.health = engine, hub, health

    def page(name: str):
        f = WEB / name
        if f.exists():
            return HTMLResponse(stamped(f.read_text(encoding="utf-8")), headers={"Cache-Control": "no-cache"})
        return HTMLResponse(f"<p>{name} is not installed.</p>", status_code=503)

    @app.get("/")
    def audience():
        return page("audience.html")

    @app.get("/operator")
    def operator():
        return page("operator.html")

    @app.get("/preflight")
    def preflight_page():
        return page("preflight.html")

    if (WEB / "static").exists():
        app.mount("/static", FreshStatic(directory=WEB / "static"), name="static")

    def sid(session: str | None) -> str:
        s = session or engine.current_session_id()
        if not s or engine.store.session(s) is None:
            raise HTTPException(404, "no such session")
        return s

    def guarded(fn, *a, **kw):
        try:
            return fn(*a, **kw)
        except RuntimeError as e:
            raise HTTPException(409, str(e))
        except ValueError as e:
            raise HTTPException(422, str(e))

    @app.get("/api/state")
    def state():
        return engine.state()

    @app.get("/api/programme")
    def programme():
        if engine.programme:
            return engine.programme.public()
        return {"event": None, "styles": public_styles(engine.styles), "talks": []}

    @app.post("/api/session/start")
    def session_start(body: dict = Body(default={})):
        talk = body.get("talk")
        return guarded(engine.start_session, str(body.get("title") or "").strip()[:120],
                       str(talk) if talk else None, body.get("speakers"))

    @app.post("/api/session/stop")
    def session_stop():
        return guarded(engine.stop_session)

    @app.post("/api/config")
    def config(body: dict = Body(default={})):
        allowed = {k: body[k] for k in engine.CONFIG_KEYS if k in body}
        return guarded(engine.set_config, **allowed)

    @app.post("/api/bookmark")
    def bookmark(body: dict = Body(default={})):
        return guarded(engine.bookmark, str(body.get("label", "")))

    @app.get("/api/sessions")
    def sessions():
        return [engine._public_session(s) for s in engine.store.sessions()]

    @app.delete("/api/sessions/{session_id}")
    def session_delete(session_id: str):
        """Operator: remove a finished session for good (transcript, recording, pictures, summary,
        narrations). Everybody gets a fresh hello, as after a reconnect."""
        if engine.store.session(session_id) is None:
            raise HTTPException(404, "no such session")
        guarded(engine.delete_session, session_id)
        hub.emit({**engine.hello(), "stage": health.current(), "build": build()})
        return {"deleted": session_id, "session": engine.current_session_id()}

    @app.post("/api/review")
    def review(body: dict = Body(default={})):
        """Operator: show an earlier talk on all pages again (for the review at the end), or with
        {"session": null} the most recent one. Everybody gets a fresh hello, as after a reconnect."""
        chosen = guarded(engine.set_review, body.get("session"))
        hub.emit({**engine.hello(), "stage": health.current(), "build": build()})
        return {"review": chosen, "session": engine.current_session_id()}

    @app.get("/api/segments")
    def segments(session: str | None = None, since_seq: int = -1):
        return engine.store.segments(sid(session), since_seq)

    @app.get("/api/minutes/{n}")
    def minute(n: int, session: str | None = None):
        m = engine.store.minute(sid(session), n)
        if m is None:
            raise HTTPException(404, f"minute {n} is not closed yet")
        return m

    @app.get("/api/minutes")
    def minutes(since: int = -1, session: str | None = None):
        return engine.store.minutes(sid(session), since)

    @app.get("/api/export/{fmt}")
    def export_(fmt: str, session: str | None = None):
        if fmt == "zip":                           # transcript in every format, the pictures and the narrations
            s = sid(session)
            return Response(export.bundle(engine.store, s), media_type="application/zip",
                            headers={"Content-Disposition": f'attachment; filename="session-{s}.zip"'})
        if fmt not in export.FORMATS:
            raise HTTPException(404, f"format must be one of {list(export.FORMATS) + ['zip']}")
        s = sid(session)
        return Response(export.export(engine.store, s, fmt), media_type=export.FORMATS[fmt] + "; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="transcript-{s}.{fmt}"'})

    @app.get("/api/telemetry")
    def telemetry():
        return JSONResponse(engine.telemetry.latest if engine.telemetry else None)

    preflight_lock = threading.Lock()
    preflight_last: dict = {"at": 0.0, "body": None}
    app.state.preflight_last = preflight_last

    @app.get("/api/preflight")
    def preflight_report():
        """Is the demo ready (preflight.py)? Open and read-only. The checks run commands, so this is a
        plain function (FastAPI runs it in a worker thread, not on the event loop); the answer is
        reused for 2 s, and the lock keeps several open pages from running the commands side by side."""
        with preflight_lock:
            if preflight_last["body"] is None or time.monotonic() - preflight_last["at"] > 2.0:
                preflight_last["body"] = preflight.full(engine, health)
                preflight_last["at"] = time.monotonic()
            return preflight_last["body"]

    # images, summary and narration pushed by the story stage, and the operator's controls for them
    app.include_router(stage_router(engine.store, hub.emit, engine.current_session_id,
                                    lambda: engine.cfg.stage.token, health,
                                    get_voice=lambda: engine.config.get("voice") or "",
                                    voice_name=engine.voices.name))
    # voices for the narration, made on the operator page
    app.include_router(voices_router(engine.voice_maker, lambda: engine.cfg.stage.token))
    # the slide across the talks of the event, made by the story service when the last talk has stopped
    synthesis = synthesis_router(engine.synthesis, engine.store, hub.emit, lambda: engine.programme,
                                 lambda: engine.cfg.stage.token, health,
                                 get_voice=lambda: engine.config.get("voice") or "", voice_name=engine.voices.name)
    app.include_router(synthesis)
    engine.after_stop = synthesis.after_stop

    @app.websocket("/ws")
    async def ws(sock: WebSocket):
        await sock.accept()
        q: asyncio.Queue = asyncio.Queue(maxsize=2000)
        try:
            await sock.send_text(json.dumps({**engine.hello(), "stage": health.current(), "build": build()}, ensure_ascii=False))
            # fill the periodic panels right away instead of after the next tick
            latest = engine.telemetry.latest if engine.telemetry else None
            for event in (engine.last_stats, {"type": "telemetry", **latest} if latest else None,
                          {"type": "alarms", **engine.alarms}):
                if event:
                    await sock.send_text(json.dumps(event, ensure_ascii=False))
            hub.clients.add(q)
            while True:
                await sock.send_text(await q.get())
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            hub.clients.discard(q)

    return app
