"""Story service (livestory) end to end, without GPU: the orchestrator with the fake models against
the real receiving code of the transcription service (livetx.stage + livetx.store), over real
sockets. Only the engine is replaced: the test decides when a minute closes and a session stops.
"""
import asyncio
import json
import threading

import pytest
import uvicorn
from contextlib import asynccontextmanager
from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import Response

from livestory import __version__, config, prompts
from livestory.app import App
from livestory.imaging import PNG_MAGIC, FakeImager
from livestory.llm import FakeLLM
from livetx import export
from livetx.minutes import MinuteTracker
from livetx.stage import StageHealth, stage_router
from livetx.store import Store
from test_store import T0, seg
from test_story_units import until

PROGRAMME = {"event": {"name": "Tech Session", "summary_languages": ["de", "en"], "style": "flat illustration"},
             "talks": [{"key": "ai", "title": "Keynote 1", "speakers": ["Anna Muster", "Co-Host"], "style": None},
                       {"key": "pqc", "title": "Keynote 2", "speakers": ["Ben Beispiel"], "style": "ink drawing"}]}
LEVELS = json.dumps({"type": "levels", "rms": [-34.8, -68.2], "peak": [-21.5, -55.0], "clips": [0, 0],
                     "silent_for": [0.0, 12.4], "speech": [True, False]})
TELEMETRY = {"gpu_temp_c": 61, "zone_max_c": 72.5, "gpu_power_w": 48.0, "mem_available_gb": 61.2}
LONG = ("Anna Muster zeigt heute, wie ML-KEM den klassischen Schlüsselaustausch ersetzt und warum das für Banken wichtig ist. "
        "Danach folgt die Migration in drei Schritten. Zuerst wird inventarisiert.")
OTHER = ("Hybride Verfahren kombinieren klassische und neue Algorithmen, damit ein Fehler in einem der beiden nicht alles bricht. "
         "Das kostet etwas Bandbreite. Die Standards sind seit zwei Jahren fertig.")
SHORT = "Äh, ja, genau, also gut."


def public(session: dict | None) -> dict | None:
    """What livetx.engine.Engine._public_session hands out."""
    return {k: session.get(k) for k in ("id", "title", "started_wall", "stopped_wall", "talk")} if session else None


class Spark1:
    """The transcription service as the story service sees it: the real stage routes and store, the read
    routes it needs, and a /ws that sends `hello`, then `levels` and whatever the test announces."""

    def __init__(self, data_dir, token="tok"):
        self.store = Store(data_dir)
        self.token = token
        self.health = StageHealth()
        self.events: list[dict] = []                # everything that was broadcast
        self.session: dict | None = None
        self.running = False
        self.config: dict = {}                      # the operator's settings (state.config), e.g. {"voice": "<id>"}
        self.accept = True                          # False: WebSocket connections are refused
        self.mute = False                           # True: connections stay open, but nothing is sent on them
        self.connections = 0
        self._tracker, self._seq = None, 0
        self._clients: set[asyncio.Queue] = set()
        self._loop: asyncio.AbstractEventLoop | None = None

        @asynccontextmanager
        async def lifespan(app: FastAPI):
            self._loop = asyncio.get_running_loop()
            yield

        app = FastAPI(lifespan=lifespan)
        app.include_router(stage_router(self.store, self.emit, lambda: self.session and self.session["id"],
                                        lambda: self.token, self.health))
        for router in self.more_routers():
            app.include_router(router)

        @app.get("/api/programme")
        def programme():
            return PROGRAMME

        @app.get("/api/export/{fmt}")
        def export_(fmt: str, session: str | None = None):
            if not session or self.store.session(session) is None:
                raise HTTPException(404, "no such session")
            return Response(export.export(self.store, session, fmt), media_type=export.FORMATS[fmt] + "; charset=utf-8")

        @app.websocket("/ws")
        async def ws(sock: WebSocket):
            if not self.accept:
                await sock.close()
                return
            await sock.accept()
            self.connections += 1
            q: asyncio.Queue = asyncio.Queue()
            try:
                await sock.send_text(json.dumps(self.hello(), ensure_ascii=False))
                self._clients.add(q)
                while True:
                    try:
                        message = await asyncio.wait_for(q.get(), 0.05)
                    except asyncio.TimeoutError:
                        message = LEVELS            # the real service sends them 10 times a second
                    if message is None:             # the test cuts the connection
                        break
                    if not self.mute:
                        await sock.send_text(message)
            except (WebSocketDisconnect, RuntimeError):
                pass
            finally:
                self._clients.discard(q)

        self._server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning",
                                                     timeout_graceful_shutdown=1))
        self._thread = threading.Thread(target=self._server.run, daemon=True)
        self._thread.start()
        for _ in range(500):
            if self._server.started:
                break
            threading.Event().wait(0.01)
        assert self._server.started
        self.url = f"http://127.0.0.1:{self._server.servers[0].sockets[0].getsockname()[1]}"

    def more_routers(self) -> list:
        """For a test that needs further routes of the real service (see test_synthesis_e2e.py)."""
        return []

    def more_hello(self) -> dict:
        return {}

    # what the engine does
    def emit(self, event: dict):
        self.events.append(event)
        message = json.dumps(event, ensure_ascii=False)
        self._loop.call_soon_threadsafe(lambda: [q.put_nowait(message) for q in self._clients])

    def hello(self) -> dict:
        s = self.store.session(self.session["id"]) if self.session else None
        sid = s and s["id"]
        return {"type": "hello", "state": {"session": public(s), "running": self.running, "t": None, "ready": True,
                                           "config": dict(self.config)},
                "segments": [], "partials": [], "bookmarks": [], "stage": self.health.current(),
                "minutes": self.store.minutes(sid) if sid else [], "images": self.store.images(sid) if sid else [],
                "summary": self.store.summary(sid) if sid else None, **self.more_hello()}

    def start(self, title="Keynote 1", talk="ai") -> str:
        self.session = self.store.start_session(title, T0, {"talk": talk})
        self._tracker, self.running = MinuteTracker(self.store, self.session), True
        self.emit({"type": "session", "event": "started", "session": public(self.session)})
        return self.session["id"]

    def close_minute(self, n: int, text: str):
        """A minute in which `text` was said is over."""
        seg(self.store, self.session, self._seq, 60.0 * n + 5, 60.0 * n + 50, text, speaker="Anna Muster")
        self._seq += 1
        self.emit({**self._tracker.close(n, T0 + 60 * (n + 1) + 3), "type": "minute_closed"})

    def stop(self, t: float = 185.0):
        sid = self.session["id"]
        self.store.stop_session(sid, t, T0 + t)
        self.running = False
        self.emit({"type": "session", "event": "stopped", "session": public(self.store.session(sid))})

    # what a network does
    def cut(self, accept=False):
        """Drop every WebSocket client; with accept=False new ones are refused until `accept` is set again."""
        self.accept = accept
        self._loop.call_soon_threadsafe(lambda: [q.put_nowait(None) for q in self._clients])

    def heartbeats(self) -> list[dict]:
        return [e for e in self.events if e["type"] == "stage_status"]

    def shutdown(self):
        self.cut()
        self._server.should_exit = True
        self._thread.join(5)
        self.store.close()


@pytest.fixture
def spark1(tmp_path):
    server = Spark1(tmp_path / "spark1")
    yield server
    server.shutdown()


def story(spark1, tmp_path, llm=None, imager=None, **minutes) -> App:
    """The orchestrator with fake models, pointed at the test's transcription service."""
    cfg = config.Config()                           # built here, not loaded: a local config file must not leak in
    cfg.spark1.url, cfg.spark1.token, cfg.spark1.watchdog_s = spark1.url, "tok", 1.0
    cfg.image.width, cfg.image.height = 96, 72
    cfg.storage.data_dir = str(tmp_path / "story")
    cfg.voice.voices_dir = str(tmp_path / "voices")     # never the real mirror of the voice library
    cfg.heartbeat.interval_s = 0.1
    cfg.summary.min_words = 10
    for key, value in minutes.items():
        setattr(cfg.minutes, key, value)
    return App(cfg, llm or FakeLLM(), imager or FakeImager(96, 72), telemetry=lambda: dict(TELEMETRY), backoff=(0.05, 0.2))


@asynccontextmanager
async def running(app: App):
    task = asyncio.create_task(app.run())
    try:
        yield app
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def job_records(app: App, sid: str) -> list[dict]:
    """jobs.jsonl of a session, in the order it was written."""
    path = app.jobs.path(sid)
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def minute_outcomes(app: App, sid: str) -> list[tuple]:
    return sorted((r["n"], r["status"], r["kind"]) for r in job_records(app, sid) if r["type"] == "minute")


# ------------------------------------------------------------------------ a whole talk
def test_pictures_for_the_minutes_and_both_summaries(spark1, tmp_path):
    async def scenario():
        llm, imager = FakeLLM(), FakeImager(96, 72)
        async with running(story(spark1, tmp_path, llm, imager)) as app:
            await until(lambda: app.hellos == 1)
            sid = spark1.start()
            spark1.close_minute(0, LONG)
            await until(lambda: spark1.store.minute(sid, 0)["image_status"] == "done")
            spark1.close_minute(1, SHORT)
            spark1.close_minute(2, OTHER)
            await until(lambda: [m["image_status"] for m in spark1.store.minutes(sid)] == ["done", "skipped", "done"])
            spark1.stop()
            await until(lambda: list((spark1.store.summary(sid) or {}).get("versions", {})) == ["de", "en"])
            await app.drain()
            sent = len(spark1.heartbeats())                    # one more heartbeat, from after all the work
            await until(lambda: len(spark1.heartbeats()) > sent and spark1.heartbeats()[-1]["state"] == "idle")
            return sid, llm, imager, job_records(app, sid)

    sid, llm, imager, records = asyncio.run(scenario())
    store = spark1.store

    # a stored picture for each minute with enough words, with what produced it
    for n, text in ((0, LONG), (2, OTHER)):
        img = store.image(sid, n)
        path, mime = store.image_file(sid, n)
        assert img["status"] == "done" and mime == "image/png" and path.read_bytes().startswith(PNG_MAGIC)
        assert img["seed"] == prompts.seed_for(sid, n) and img["model"] == "placeholder" and img["gen_s"] >= 0
        assert img["caption"] == prompts.short_caption(text)
        assert img["prompt"].startswith("flat illustration. ") and img["prompt"].endswith(prompts.RULES)
    prompt = store.image(sid, 0)["prompt"]
    assert "wie ML-KEM den klassischen Schlüsselaustausch ersetzt" in prompt       # the scene the fake model made
    assert "anna" not in prompt.lower() and "muster" not in prompt.lower()         # ... without the speaker's name
    # none for the minute in which hardly anything was said, and nothing was posted about it
    skipped = store.image(sid, 1)                    # too few words: no picture, and the operator is told why
    assert (skipped["status"], skipped["url"], skipped["detail"].endswith("words")) == ("skipped", None, True)
    assert [i["n"] for i in store.images(sid) if i["url"]] == [0, 2]
    assert [e["status"] for e in spark1.events if e["type"] == "minute_image" and e["n"] == 0] == ["rendering", "done"]

    # both summaries, each in its version, with highlights only for minutes that have a picture
    summary = store.summary(sid)
    for language in ("de", "en"):
        version = summary["versions"][language]
        assert version["title"] == f"Keynote 1 (fake summary, {language})" and "ML-KEM" in version["text"]
        # the stand-in model repeats the transcript: what is stored is cut below the length of the talk
        spoken = sum(len(s["text"].split()) for s in store.segments(sid))
        assert version["text"].count("\n\n") >= 1 and len(version["text"].split()) < spoken
        assert [h["minute"] for h in version["highlights"]] == [0, 2]
    assert [c[1] for c in llm.calls] == ["minute 0", "minute 2", "summary de", "summary en"]
    assert [seed for _, seed in imager.calls] == [prompts.seed_for(sid, 0), prompts.seed_for(sid, 2)]
    # the summary got the transcript in the agreed form and the notes of the minutes
    asked = llm.calls[2][2][1]["content"]
    assert "[00:05] Anna Muster: Anna Muster zeigt heute" in asked and "[02:05] Anna Muster: Hybride Verfahren" in asked
    assert "[minute 0] Anna Muster zeigt heute" in asked and "Speakers: Anna Muster" in asked
    # the second minute's prompt carried the notes of the first for continuity
    assert "minute 0: Anna Muster zeigt heute" in llm.calls[1][2][1]["content"]

    # heartbeats arrived, in the shape of INTERFACE.md
    beats = spark1.heartbeats()
    assert len(beats) >= 2 and {b["state"] for b in beats} <= {"starting", "idle", "busy"}
    last = beats[-1]
    assert (last["state"], last["queue"], last["version"]) == ("idle", 0, __version__)
    assert last["workers"] == {"llm": "ok", "image": "ok"} and {k: last["telemetry"][k] for k in TELEMETRY} == TELEMETRY
    assert last["last"]["prompt_s"] is not None and last["last"]["image_s"] is not None and last["last"]["summary_s"] is not None
    assert spark1.health.current()["age_s"] < 5

    # jobs.jsonl: every outcome with what is needed to repeat or explain it
    minutes = {r["n"]: r for r in records if r["type"] == "minute"}
    assert [(n, r["status"], r["kind"]) for n, r in sorted(minutes.items())] == \
        [(0, "done", "live"), (1, "skipped", "live"), (2, "done", "live")]
    assert minutes[0]["prompt"] == prompt and minutes[0]["seed"] == prompts.seed_for(sid, 0)
    assert minutes[0]["caption"] == store.image(sid, 0)["caption"] and len(minutes[0]["notes"]) == 3
    assert all(minutes[0][k] >= 0 for k in ("prompt_s", "image_s", "total_s")) and minutes[1]["detail"] == "5 words"
    summaries = {r["language"]: r for r in records if r["type"] == "summary"}
    assert {k: r["status"] for k, r in summaries.items()} == {"de": "done", "en": "done"}
    assert summaries["de"]["text"] == summary["versions"]["de"]["text"] and summaries["de"]["summary_s"] >= 0


# ------------------------------------------------------------------------ outages
def test_minute_missed_while_disconnected_is_backfilled(spark1, tmp_path):
    async def scenario():
        llm = FakeLLM()
        async with running(story(spark1, tmp_path, llm)) as app:
            await until(lambda: app.hellos == 1)
            sid = spark1.start()
            spark1.cut()
            await until(lambda: not app.spark1.connected)
            spark1.close_minute(0, LONG)                       # nobody is listening
            spark1.close_minute(1, SHORT)
            await asyncio.sleep(0.3)                           # several refused attempts
            assert spark1.store.image(sid, 0) is None and app.hellos == 1 and llm.calls == []
            spark1.accept = True
            await until(lambda: spark1.store.minute(sid, 0)["image_status"] == "done")
            await app.drain()
            assert app.hellos == 2
            records = job_records(app, sid)
            assert minute_outcomes(app, sid) == [(0, "done", "backfill"), (1, "skipped", "backfill")]

            # a later reconnect finds nothing to do: minute 0 has its picture, minute 1 is settled here
            spark1.cut(accept=True)
            await until(lambda: app.hellos == 3)
            await app.drain()
            assert job_records(app, sid) == records and len(llm.calls) == 1
            # ... and a minute that is announced a second time is not done a second time
            spark1.emit(next(e for e in spark1.events if e["type"] == "minute_closed" and e["n"] == 0))
            spark1.emit({"type": "minute_closed", "session_id": "../../etc", "n": 0, "text": LONG})   # nonsense
            spark1.emit({"type": "minute_closed", "session_id": sid, "n": -1, "text": LONG})
            sent = len(spark1.heartbeats())
            await until(lambda: len(spark1.heartbeats()) > sent + 1)
            await app.drain()
            assert job_records(app, sid) == records and len(llm.calls) == 1 and app.spark1.connected

    asyncio.run(scenario())


def test_silent_connection_is_dropped_by_the_watchdog(spark1, tmp_path):
    async def scenario():
        app = story(spark1, tmp_path)
        app.spark1.watchdog_s = 0.3
        async with running(app):
            await until(lambda: app.hellos == 1)
            await asyncio.sleep(0.5)
            assert app.hellos == 1 and spark1.connections == 1     # levels keep the connection alive
            spark1.mute = True                                     # the line goes quiet without closing
            await until(lambda: app.hellos >= 2)
            spark1.mute = False
            sid = spark1.start()
            spark1.close_minute(0, LONG)                           # and the new connection works
            await until(lambda: spark1.store.minute(sid, 0)["image_status"] == "done")

    asyncio.run(scenario())


def test_picture_that_could_not_be_delivered_is_made_again_after_the_reconnect(spark1, tmp_path):
    async def scenario():
        imager = FakeImager(96, 72)
        async with running(story(spark1, tmp_path, imager=imager)) as app:
            await until(lambda: app.hellos == 1)
            sid = spark1.start()
            spark1.token = "changed"                               # every push is refused with 403 from now on
            spark1.close_minute(0, LONG)
            await until(lambda: app.jobs.minute(sid, 0) is not None)
            assert app.jobs.minute(sid, 0)["status"] == "undelivered" and spark1.store.image(sid, 0) is None
            assert imager.calls == []                              # refused at the first push: no model time spent
            spark1.token = "tok"
            spark1.cut(accept=True)
            await until(lambda: spark1.store.minute(sid, 0)["image_status"] == "done")
            await app.drain()
            assert [(r["status"], r["kind"]) for r in job_records(app, sid)] == [("undelivered", "live"), ("done", "backfill")]

    asyncio.run(scenario())


# ------------------------------------------------------------------------ deadline and failures
def test_late_live_minute_is_given_up_but_backfill_has_no_deadline(spark1, tmp_path):
    async def scenario():
        sid = spark1.start()
        spark1.close_minute(0, LONG)                               # closed before the story service was there
        llm, imager = FakeLLM(delay=0.6), FakeImager(96, 72)
        async with running(story(spark1, tmp_path, llm, imager, deadline_s=0.4)) as app:
            await until(lambda: app.hellos == 1)
            await until(lambda: spark1.store.minute(sid, 0)["image_status"] == "done")
            spark1.close_minute(1, OTHER)                          # live: its picture would start 0.6 s after the event
            await until(lambda: app.jobs.settled(sid, 1))
            await app.drain()
            records = {r["n"]: r for r in job_records(app, sid)}

        late = spark1.store.image(sid, 1)
        assert (late["status"], late["detail"], late["url"]) == ("failed", "skipped: too late", None)
        assert (records[1]["status"], records[1]["detail"], records[1]["kind"]) == ("failed", "skipped: too late", "live")
        assert records[1]["reported"] is True and len(records[1]["notes"]) == 3      # the notes are kept for the summary
        assert (records[0]["status"], records[0]["kind"]) == ("done", "backfill")
        assert [seed for _, seed in imager.calls] == [prompts.seed_for(sid, 0)]      # no picture was made for the late one

    asyncio.run(scenario())


def test_failing_models_are_reported_and_do_not_stop_the_service(spark1, tmp_path):
    async def scenario():
        sid = spark1.start()
        llm = FakeLLM(fail={"minute 0"}, answers={"minute 1": "I cannot answer that."})
        imager = FakeImager(96, 72, fail={prompts.seed_for(sid, 2)})
        async with running(story(spark1, tmp_path, llm, imager)) as app:
            await until(lambda: app.hellos == 1)
            for n in range(4):
                spark1.close_minute(n, LONG if n % 2 else OTHER)
            await until(lambda: [m["image_status"] for m in spark1.store.minutes(sid)] == ["failed"] * 3 + ["done"])
            await app.drain()
            assert [spark1.store.image(sid, n)["detail"] for n in range(3)] == \
                ["prompt: simulated failure", "prompt: answer is not JSON", "picture: simulated failure"]
            records = {r["n"]: r for r in job_records(app, sid)}
            assert [records[n]["status"] for n in range(4)] == ["failed"] * 3 + ["done"]
            assert "notes" not in records[0] and len(records[2]["notes"]) == 3 and records[2]["prompt"]
            assert not app.lane.busy and app.lane.waiting == 0

    asyncio.run(scenario())


def test_failure_that_could_not_be_reported_is_reported_at_the_next_connect(spark1, tmp_path):
    async def scenario():
        sid = spark1.start()
        async with running(story(spark1, tmp_path, FakeLLM(delay=0.3, fail={"minute 0"}))) as app:
            await until(lambda: app.hellos == 1)
            spark1.close_minute(0, LONG)
            await until(lambda: spark1.store.minute(sid, 0)["image_status"] == "rendering")
            spark1.token = "changed"                               # the receiver stops accepting while the model works
            await until(lambda: app.jobs.settled(sid, 0))
            record = app.jobs.minute(sid, 0)
            assert (record["status"], record["reported"]) == ("failed", False)
            assert spark1.store.minute(sid, 0)["image_status"] == "rendering"      # the tile says "in progress" for ever
            spark1.token = "tok"
            spark1.cut(accept=True)
            await until(lambda: spark1.store.minute(sid, 0)["image_status"] == "failed")
            await app.drain()
            assert spark1.store.image(sid, 0)["detail"] == "prompt: simulated failure" and len(job_records(app, sid)) == 1

    asyncio.run(scenario())


def test_summary_language_that_fails_leaves_the_other_and_is_tried_again(spark1, tmp_path):
    async def scenario():
        sid = spark1.start()
        spark1.close_minute(0, LONG)
        llm = FakeLLM(fail={"summary de"})
        async with running(story(spark1, tmp_path, llm)) as app:
            await until(lambda: spark1.store.minute(sid, 0)["image_status"] == "done")
            spark1.stop(65.0)
            await until(lambda: len([r for r in job_records(app, sid) if r["type"] == "summary"]) == 2)
            await app.drain()
            assert list(spark1.store.summary(sid)["versions"]) == ["en"]
            summaries = {r["language"]: r for r in job_records(app, sid) if r["type"] == "summary"}
            assert (summaries["de"]["status"], summaries["de"]["detail"]) == ("failed", "simulated failure")
            assert summaries["en"]["status"] == "done"

            # at the next connect the stopped session still lacks German: only that one is asked for again
            llm.fail = ()
            spark1.cut(accept=True)
            await until(lambda: list(spark1.store.summary(sid)["versions"]) == ["de", "en"])
            await app.drain()
            assert [c[1] for c in llm.calls] == ["minute 0", "summary de", "summary en", "summary de"]
            assert spark1.store.summary(sid)["versions"]["de"]["title"] == "Keynote 1 (fake summary, de)"

    asyncio.run(scenario())


# ------------------------------------------------------------------------ restart
def test_restart_does_not_redo_finished_minutes_and_keeps_the_notes(spark1, tmp_path):
    async def scenario():
        sid = spark1.start()
        first = FakeLLM()
        async with running(story(spark1, tmp_path, first)) as app:
            await until(lambda: app.hellos == 1)
            spark1.close_minute(0, LONG)
            spark1.close_minute(1, SHORT)
            await until(lambda: spark1.store.minute(sid, 0)["image_status"] == "done" and app.jobs.settled(sid, 1))
            await app.drain()
            before = job_records(app, sid)
        assert [c[1] for c in first.calls] == ["minute 0"] and len(before) == 2

        # the service is restarted in the middle of the talk. Minute 1 has no picture on the other side
        # (`image_status` null), but this side knows that it was skipped on purpose.
        second = FakeLLM()
        async with running(story(spark1, tmp_path, second)) as app:
            await until(lambda: app.hellos == 1)
            await app.drain()
            assert second.calls == [] and job_records(app, sid) == before
            assert len(app.jobs.notes(sid, 0)) == 3                    # read back from jobs.jsonl
            spark1.close_minute(2, OTHER)
            await until(lambda: spark1.store.minute(sid, 2)["image_status"] == "done")
            spark1.stop()
            await until(lambda: list((spark1.store.summary(sid) or {}).get("versions", {})) == ["de", "en"])
            await app.drain()
            assert [c[1] for c in second.calls] == ["minute 2", "summary de", "summary en"]
            # the notes of minute 0, made before the restart, are in the summary's input
            assert "[minute 0] Anna Muster zeigt heute" in second.calls[1][2][1]["content"]
            assert minute_outcomes(app, sid) == [(0, "done", "live"), (1, "skipped", "live"), (2, "done", "live")]

    asyncio.run(scenario())


def test_connecting_to_a_stopped_session_catches_up_on_pictures_and_summary(spark1, tmp_path):
    async def scenario():
        sid = spark1.start(talk="pqc")
        spark1.close_minute(0, LONG)
        spark1.close_minute(1, OTHER)
        spark1.stop(125.0)                                             # the whole talk happened without the story service
        async with running(story(spark1, tmp_path)) as app:
            await until(lambda: list((spark1.store.summary(sid) or {}).get("versions", {})) == ["de", "en"])
            await until(lambda: [m["image_status"] for m in spark1.store.minutes(sid)] == ["done", "done"])
            await app.drain()
            assert spark1.store.image(sid, 0)["prompt"].startswith("ink drawing. ")     # the style of this talk
            assert {(r["type"], r["status"]) for r in job_records(app, sid)} == {("minute", "done"), ("summary", "done")}

    asyncio.run(scenario())


def test_operator_switches_the_picture_style_during_a_talk(spark1, tmp_path, monkeypatch):
    monkeypatch.setitem(PROGRAMME, "styles", [{"key": "ink", "text": "black ink drawing"},
                                              {"key": "riso", "text": "two-colour riso print"}])

    async def scenario():
        async with running(story(spark1, tmp_path)) as app:
            await until(lambda: app.hellos == 1)
            sid = spark1.start()
            spark1.emit({"type": "config", "config": {"style": "ink", "layout": "split"}})
            spark1.close_minute(0, LONG)
            await until(lambda: spark1.store.minute(sid, 0)["image_status"] == "done")
            spark1.emit({"type": "config", "config": {"style": "riso"}})        # switched: from the next picture on
            spark1.close_minute(1, OTHER)
            await until(lambda: spark1.store.minute(sid, 1)["image_status"] == "done")
            spark1.emit({"type": "config", "config": {"style": "unknown"}})     # not a style the programme has
            spark1.close_minute(2, LONG)
            await until(lambda: spark1.store.minute(sid, 2)["image_status"] == "done")
            await app.drain()
            return sid, job_records(app, sid)

    sid, records = asyncio.run(scenario())
    prompts_by_minute = [spark1.store.image(sid, n)["prompt"] for n in range(3)]
    assert prompts_by_minute[0].startswith("black ink drawing. ")
    assert prompts_by_minute[1].startswith("two-colour riso print. ")
    assert prompts_by_minute[2].startswith("flat illustration. ")              # falls back to the event's style
    assert [r["style"] for r in records if r["type"] == "minute"] == ["ink", "riso", "unknown"]


def test_queued_minutes_are_drawn_in_the_style_set_when_their_turn_comes(spark1, tmp_path, monkeypatch):
    """After a reconnect many minutes wait in the lane at once; a style switch must reach those still waiting."""
    monkeypatch.setitem(PROGRAMME, "styles", [{"key": "ink", "text": "black ink drawing"}])
    sid = spark1.start()
    spark1.close_minute(0, LONG)
    spark1.close_minute(1, OTHER)                                  # both closed before the story service connects

    async def scenario():
        llm = FakeLLM(delay=0.3)
        async with running(story(spark1, tmp_path, llm)) as app:
            await until(lambda: len(llm.calls) == 1)               # minute 0 is at the language model, minute 1 waits
            spark1.emit({"type": "config", "config": {"style": "ink"}})
            await until(lambda: [m["image_status"] for m in spark1.store.minutes(sid)] == ["done", "done"])
            await app.drain()
            return int(llm.calls[0][1].split()[-1]), job_records(app, sid)

    first, records = asyncio.run(scenario())                       # whichever minute reached the lane first
    waiting = 1 - first
    assert spark1.store.image(sid, first)["prompt"].startswith("flat illustration. ")
    assert spark1.store.image(sid, waiting)["prompt"].startswith("black ink drawing. ")
    styles = {r["n"]: r["style"] for r in records if r["type"] == "minute"}
    assert styles == {first: None, waiting: "ink"}


# ---------------------------------------------------------------------------- narration
# Against the real receiving code of the transcription service. Its voice library (GET /api/voices, a
# narration per language and voice, `summary.narrations`) is covered with a fake of those routes in
# test_story_voices.py; here only what holds whether or not this livetx already has them: the summaries
# are spoken in the voice the operator selected and the narration arrives.
VOICE = "v-3f9a1c2e"


def story_with_voice(spark1, tmp_path, voice, llm=None):
    app = story(spark1, tmp_path, llm)
    app.voice = voice
    return app


def narration_records(app: App, sid: str) -> list[dict]:
    return [r for r in job_records(app, sid) if r["type"] == "narration"]


def test_no_narration_unless_it_is_switched_on(spark1, tmp_path):
    spark1.config = {"voice": VOICE}                               # selected over there, but not switched on here

    async def scenario():
        async with running(story(spark1, tmp_path)) as app:
            await until(lambda: app.hellos == 1)
            sid = spark1.start()
            spark1.close_minute(0, LONG)
            spark1.stop()
            await until(lambda: list((spark1.store.summary(sid) or {}).get("versions", {})) == ["de", "en"])
            await app.drain()
            return sid, job_records(app, sid)

    sid, records = asyncio.run(scenario())
    assert spark1.store.summary(sid)["audio_url"] is None
    assert not [r for r in records if r["type"] == "narration"]
    assert set(spark1.heartbeats()[-1]["workers"]) == {"llm", "image"}


def test_no_narration_while_the_operator_has_selected_no_voice(spark1, tmp_path):
    from livestory.voice import FakeVoice

    async def scenario():
        voice = FakeVoice()
        async with running(story_with_voice(spark1, tmp_path, voice)) as app:
            await until(lambda: app.hellos == 1)
            sid = spark1.start()
            spark1.emit({"type": "config", "config": {"voice": ""}})
            spark1.close_minute(0, LONG)
            spark1.stop()
            await until(lambda: list((spark1.store.summary(sid) or {}).get("versions", {})) == ["de", "en"])
            await app.drain()
            return sid, voice, job_records(app, sid)

    sid, voice, records = asyncio.run(scenario())
    assert voice.calls == [] and spark1.store.summary(sid)["audio_url"] is None
    assert not [r for r in records if r["type"] == "narration"]
    assert spark1.heartbeats()[-1]["workers"] == {"llm": "ok", "image": "ok", "voice": "ok"}     # its worker is watched


def test_summaries_are_spoken_in_the_selected_voice_and_delivered(spark1, tmp_path):
    from livestory.voice import FakeVoice, narration_text

    async def scenario():
        voice = FakeVoice()
        async with running(story_with_voice(spark1, tmp_path, voice)) as app:
            await until(lambda: app.hellos == 1)
            sid = spark1.start()
            spark1.emit({"type": "config", "config": {"voice": VOICE, "style": ""}})     # the operator selects it
            spark1.close_minute(0, LONG)
            spark1.stop()
            await until(lambda: len(narration_records(app, sid)) == 2)
            await app.drain()
            sent = len(spark1.heartbeats())
            await until(lambda: len(spark1.heartbeats()) > sent)
            return sid, voice, narration_records(app, sid)

    sid, voice, records = asyncio.run(scenario())
    summary = spark1.store.summary(sid)
    spoken = {x: narration_text(v["title"], v["text"]) for x, v in summary["versions"].items()}
    assert sorted(voice.calls) == [(spoken["de"], "de", VOICE), (spoken["en"], "en", VOICE)]      # each version, in that voice
    assert sorted((r["language"], r["voice"], r["status"]) for r in records) == [("de", VOICE, "done"), ("en", VOICE, "done")]
    assert all(r["audio_s"] > 0 and r["model"] == "fake-voice" for r in records)
    assert summary["audio_url"]
    assert spark1.heartbeats()[-1]["workers"] == {"llm": "ok", "image": "ok", "voice": "ok"}


def test_narration_that_failed_is_recorded_and_one_missed_is_caught_up(spark1, tmp_path):
    from livestory.voice import FakeVoice
    spark1.config = {"voice": VOICE}                               # selected before the story service connects

    async def scenario():
        async with running(story_with_voice(spark1, tmp_path, FakeVoice(fail=True))) as app:
            await until(lambda: app.hellos == 1)
            sid = spark1.start()
            spark1.close_minute(0, LONG)
            spark1.stop()
            await until(lambda: len(narration_records(app, sid)) == 2)
            await app.drain()
            failed = narration_records(app, sid)
        assert spark1.store.summary(sid)["audio_url"] is None
        # a service that starts later, with a working voice and no record of its own, speaks what is missing
        voice = FakeVoice()
        async with running(story_with_voice(spark1, tmp_path / "other", voice)) as second:
            await until(lambda: len(narration_records(second, sid)) == 2)
            await second.drain()
            assert spark1.store.summary(sid)["audio_url"]
            # ... and at the next connect it is not spoken again
            spark1.cut(accept=True)
            await until(lambda: second.hellos == 2)
            await second.drain()
        return failed, voice.calls

    failed, calls = asyncio.run(scenario())
    assert sorted((r["language"], r["voice"], r["status"], r["detail"]) for r in failed) == \
        [("de", VOICE, "failed", "simulated failure"), ("en", VOICE, "failed", "simulated failure")]
    assert sorted((language, v) for _, language, v in calls) == [("de", VOICE), ("en", VOICE)]
