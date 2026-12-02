"""The orchestrator: listens to the transcription service and starts the jobs.

One asyncio loop, no model code. Every job is a task of its own; they meet in the lane, which
lets one model call run at a time. What the jobs share hangs on the App object:

    cfg, spark1 (client), lane, llm, imager, voice, jobs (jobs.jsonl), programme, sessions, last (timings)
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Callable

from .client import PushError, Spark1Client
from .config import Config
from .health import Heartbeat, read_telemetry
from .lane import Lane
from .minutes import MinuteJob, report_failed, report_skipped, run_minute
from .prompts import Programme
from .state import JobLog
from . import voices
from .summary import run_summary
from .synthesis import LETTERS, run_synthesis, run_synthesis_narration
from .translate import Translator
from .voice import LANGUAGES, VOICE_ID, run_narration

log = logging.getLogger(__name__)

SESSION_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")      # it becomes a directory name here
MAX_MINUTE = 24 * 60


class App:
    def __init__(self, cfg: Config, llm, imager, *, voice=None, writer=None, spark1: Spark1Client | None = None,
                 telemetry: Callable[[], dict] = read_telemetry, backoff: tuple[float, float] = (1.0, 5.0),
                 preflight: Callable[[], dict] | None = None):
        self.cfg, self.llm, self.imager = cfg, llm, imager
        self.voice = voice                         # None: no narration (the default)
        self.writer = writer                       # None: the model of [llm] also writes the synthesis slide
        self.spark1 = spark1 or Spark1Client(cfg.spark1.url, cfg.spark1.token, watchdog_s=cfg.spark1.watchdog_s,
                                             backoff=backoff)
        self.lane = Lane()
        self.jobs = JobLog(cfg.path(cfg.storage.data_dir))
        self.programme = Programme()
        self.programme_ok = False                  # the programme was fetched since the last (re)connect
        self.style: str | None = None              # key of the picture style the operator has selected, as last heard
        self.selected_voice: str | None = None     # id of the voice the operator has selected for the narration, if any
        self.voices_lock = asyncio.Lock()          # one pass over the mirror of the voice library at a time
        self.samples: dict[tuple[str, str], float] = {}    # (voice, language) -> when its test sentence was delivered
        self._voices_stale = False                 # the library changed while a sync was running
        self.sessions: dict[str, dict] = {}        # session id -> {"id", "title", "talk", ...} as last heard
        self.last: dict[str, float | None] = {"prompt_s": None, "image_s": None, "summary_s": None, "voice_s": None}
        self.hellos = 0                            # how often a connection was established
        self.translator = Translator(self)         # the live transcript in the audience's language (translate.py)
        self.heartbeat = Heartbeat(self, telemetry, preflight)      # preflight: this machine's own checks, sent along
        # running jobs: ("minute", session, n), ("summary", session), ("narration", session, language, voice),
        # ("sample", voice, language), ("voices",), ("synthesis", id), ("synthesis narration", id, language, voice)
        self._tasks: dict[tuple, asyncio.Task] = {}

    # ------------------------------------------------------------------ lifecycle
    async def run(self) -> None:
        """Listen and send heartbeats until cancelled."""
        loops = [asyncio.create_task(self.spark1.listen(self.on_event), name="listen"),
                 asyncio.create_task(self.heartbeat.run(), name="heartbeat"),
                 asyncio.create_task(self.translator.run(), name="translate")]
        try:
            await asyncio.gather(*loops)
        finally:
            await self.close(loops)

    async def close(self, loops: list[asyncio.Task] = ()) -> None:
        """Stop everything. Jobs in flight leave no record, so they are taken on again after a restart."""
        tasks = [*loops, *self._tasks.values()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for part in (self.spark1, self.llm, self.writer, self.imager, self.voice):
            if part is not None:
                await part.aclose()
        self.jobs.close()

    async def drain(self, timeout: float = 30.0) -> None:
        """Wait until no job is running (for tests and scripts)."""
        deadline = time.monotonic() + timeout
        while self._tasks:
            if time.monotonic() > deadline:
                raise TimeoutError(f"jobs still running: {sorted(self._tasks)}")
            await asyncio.sleep(0.01)

    def _spawn(self, key: tuple, coro) -> None:
        task = asyncio.create_task(coro, name=" ".join(str(k) for k in key))
        self._tasks[key] = task

        def done(t: asyncio.Task) -> None:
            if self._tasks.get(key) is t:
                del self._tasks[key]
            if not t.cancelled() and t.exception() is not None:        # the jobs catch everything themselves
                log.error("job %s died", key, exc_info=t.exception())

        task.add_done_callback(done)

    # ------------------------------------------------------------------ events
    async def on_event(self, ev: dict) -> None:
        kind = ev.get("type")
        if kind == "final":
            self.translator.offer(ev)
        elif kind == "minute_closed":
            self._on_minute(ev)
        elif kind == "session":
            await self._on_session(ev)
        elif kind == "config":
            self._on_config(ev.get("config"))
        elif kind == "voices":
            self.sync_voices()
        elif kind == "narration_request":
            self._on_narration_request(ev)
        elif kind == "synthesis_request":
            self._on_synthesis(ev)
        elif kind == "synthesis_narration_request":
            self._on_synthesis_narration_request(ev)
        elif kind == "hello":
            await self._on_hello(ev)

    def _remember(self, session) -> str | None:
        """Keep title and talk of a session object; returns its id, or None if it is not usable."""
        if not isinstance(session, dict) or not isinstance(session.get("id"), str) \
                or not SESSION_ID.match(session["id"]):
            return None
        self.sessions[session["id"]] = session
        return session["id"]

    async def _fetch_programme(self) -> None:
        try:
            self.programme = Programme.from_api(await self.spark1.programme())
            self.programme_ok = True
        except (PushError, ValueError) as e:       # keep the one we had; tried again when the next session starts
            self.programme_ok = False
            log.warning("could not fetch the programme (%s); using %s", e,
                        "the previous one" if self.programme.talks or self.programme.style else "the defaults")

    async def _on_hello(self, ev: dict) -> None:
        """A connection is (re)established: catch up on what was missed for the session it shows."""
        self.hellos += 1
        await self._fetch_programme()
        state = ev.get("state") if isinstance(ev.get("state"), dict) else {}
        self._on_config(state.get("config"))
        self.sync_voices()
        self._on_synthesis(ev.get("synthesis"), catching_up=True)
        sid = self._remember(state.get("session"))
        if sid is None:
            log.info("connected; no session yet")
            return
        started = 0
        for m in ev.get("minutes") if isinstance(ev.get("minutes"), list) else []:
            if not isinstance(m, dict) or m.get("session_id", sid) != sid or not self._minute_no(m.get("n")):
                continue
            n, record = m["n"], self.jobs.minute(sid, m["n"])
            if m.get("image_status") not in (None, "rendering") or ("minute", sid, n) in self._tasks:
                continue
            if not self.jobs.settled(sid, n):
                self._spawn(("minute", sid, n), run_minute(self, MinuteJob(sid, n, str(m.get("text") or ""), False,
                                                                           time.monotonic(), m.get("language"))))
                started += 1
            elif m.get("image_status") == "rendering" and record["status"] == "failed":
                # we gave up on it but could not say so at the time: the tile would stay "in progress"
                self._spawn(("minute", sid, n), report_failed(self, sid, n, record.get("detail") or "failed"))
            elif m.get("image_status") is None and record["status"] == "skipped" \
                    and str(record.get("detail") or "").endswith("words"):
                # too little was said, decided before this was reported: the operator would read "pending"
                self._spawn(("minute", sid, n), report_skipped(self, sid, n, record["detail"]))
        stopped = not state.get("running") and bool(state["session"].get("stopped_wall"))
        missing = []
        if stopped:
            summary = ev.get("summary") if isinstance(ev.get("summary"), dict) else {}
            have = summary.get("versions") if isinstance(summary.get("versions"), dict) else {}
            missing = [x for x in self.programme.summary_languages
                       if x not in have and (self.jobs.summary(sid, x) or {}).get("status") != "skipped"]
            if missing:
                self._start_summary(sid, missing)
            # a version is there but was never spoken in the selected voice (or could not be delivered)
            voice = self.selected_voice if self.voice else None
            narrations = summary.get("narrations") if isinstance(summary.get("narrations"), list) else []
            spoken = {(x.get("language"), x.get("voice")) for x in narrations if isinstance(x, dict)}
            for language in LANGUAGES if voice else ():
                version = have.get(language)
                if isinstance(version, dict) and version.get("text") and (language, voice) not in spoken \
                        and (self.jobs.narration(sid, language, voice) or {}).get("status") not in ("done", "failed"):
                    self.start_narration(sid, language, version.get("title"), version["text"])
        log.info("connected; session %s (%s): %d minutes to catch up%s", sid, "stopped" if stopped else "running",
                 started, f", summary missing in {missing}" if missing else "")

    def _on_config(self, config) -> None:
        """The operator's settings; the picture style among them applies from the next picture on, the
        voice from the next narration on."""
        style = config.get("style") if isinstance(config, dict) else None
        if isinstance(style, str) and style and style != self.style:
            log.info("picture style: %s", style)
            self.style = style
        shown = config.get("display_language") if isinstance(config, dict) else None
        if isinstance(shown, str) and shown != self.translator.target:
            log.info("live transcript is shown %s", f"in {shown!r}: translating into it" if shown else "as spoken: no translation")
            self.translator.target = shown
        voice = config.get("voice") if isinstance(config, dict) else None
        if isinstance(voice, str):                 # "" is the operator's "no narration"; a config without it says nothing
            if voice and not VOICE_ID.match(voice):
                log.warning("selected voice %r is not a voice id; no narration", voice[:40])
                voice = ""
            if (voice or None) != self.selected_voice:
                log.info("narration voice: %s", voice or "none")
                self.selected_voice = voice or None

    @staticmethod
    def _minute_no(n) -> bool:
        return isinstance(n, int) and not isinstance(n, bool) and 0 <= n < MAX_MINUTE

    def _on_minute(self, ev: dict) -> None:
        sid, n = ev.get("session_id"), ev.get("n")
        if not isinstance(sid, str) or not SESSION_ID.match(sid) or not self._minute_no(n):
            return
        if ("minute", sid, n) in self._tasks or self.jobs.settled(sid, n):
            return                                 # announced twice (or already caught up on): once is enough
        self._spawn(("minute", sid, n), run_minute(self, MinuteJob(sid, n, str(ev.get("text") or ""), True,
                                                                   time.monotonic(), ev.get("language"))))

    async def _on_session(self, ev: dict) -> None:
        sid = self._remember(ev.get("session"))
        if sid is None:
            return
        if ev.get("event") == "stopped":
            self._start_summary(sid, list(self.programme.summary_languages))
        elif not self.programme_ok:
            await self._fetch_programme()

    def start_narration(self, session_id: str, language: str, title: str | None, text: str | None,
                        voice: str | None = None) -> None:
        """Speak that summary version in the given voice, or in the one the operator has selected. Nothing
        happens if narration is off, no voice is selected, or this very narration is being made already.
        Without `text` the job fetches the version itself."""
        voice = voice or self.selected_voice
        if self.voice is None or not voice or not VOICE_ID.match(voice) or language not in LANGUAGES \
                or ("narration", session_id, language, voice) in self._tasks:
            return
        self._spawn(("narration", session_id, language, voice),
                    run_narration(self, session_id, language, voice, title, text))

    def _on_narration_request(self, ev: dict) -> None:
        """The operator asks for the narration of one summary version in one voice."""
        sid, language, voice = ev.get("session_id"), ev.get("language"), ev.get("voice")
        if not isinstance(sid, str) or not SESSION_ID.match(sid) or language not in LANGUAGES \
                or not isinstance(voice, str) or not VOICE_ID.match(voice):
            log.warning("narration request that cannot be served: %r", {k: ev.get(k) for k in
                                                                        ("session_id", "language", "voice")})
            return
        if self.voice is None:                     # asked for, but narration is off here: say so, do not stay silent
            self._spawn(("narration", sid, language, voice), self._refuse_narration(sid, language, voice))
            return
        self.start_narration(sid, language, None, None, voice)

    async def _refuse_narration(self, session_id: str, language: str, voice: str) -> None:
        log.warning("narration %s of %s asked for, but narration is switched off ([voice] enabled)", language, session_id)
        try:
            await self.spark1.narration_status(session_id, language, voice, "failed",
                                               "narration is switched off on the story machine")
        except PushError as e:
            log.warning("could not say so (%s)", e)

    # ------------------------------------------------------------------ the synthesis slide
    def _on_synthesis(self, synthesis, catching_up: bool = False) -> None:
        """A slide is asked for (`synthesis_request`), or the one a new connection shows still waits for
        us: it was asked for while we were away, or we were stopped while making it."""
        if not isinstance(synthesis, dict) or not isinstance(synthesis.get("id"), str) or not SESSION_ID.match(synthesis["id"]):
            return
        sid, sessions = synthesis["id"], synthesis.get("sessions")
        if catching_up and synthesis.get("status") == "ready":
            voice = self.selected_voice if self.voice else None
            spoken = {(x.get("language"), x.get("voice")) for x in synthesis.get("narrations") or [] if isinstance(x, dict)}
            for language in synthesis.get("versions") or {} if voice else ():
                if (language, voice) not in spoken:
                    self.start_synthesis_narration(sid, language)
            return
        if catching_up and synthesis.get("status") not in ("requested", "rendering"):
            return
        if not isinstance(sessions, list) or not 1 <= len(sessions) <= len(LETTERS) \
                or not all(isinstance(s, str) and SESSION_ID.match(s) for s in sessions):
            log.warning("synthesis %s cannot be made: sessions %r", sid, sessions)
            return
        if ("synthesis", sid) not in self._tasks:
            self._spawn(("synthesis", sid), run_synthesis(self, sid, list(sessions)))

    def start_synthesis_narration(self, synthesis_id: str, language: str, voice: str | None = None) -> None:
        """Read the slide out in the given voice, or in the one the operator has selected. Nothing happens
        if narration is off, no voice is selected, or this very narration is being made already."""
        voice = voice or self.selected_voice
        key = ("synthesis narration", synthesis_id, language, voice)
        if self.voice is None or not voice or not VOICE_ID.match(voice) or language not in LANGUAGES or key in self._tasks:
            return
        self._spawn(key, run_synthesis_narration(self, synthesis_id, language, voice))

    def _on_synthesis_narration_request(self, ev: dict) -> None:
        sid, language, voice = ev.get("id"), ev.get("language"), ev.get("voice")
        if not isinstance(sid, str) or not SESSION_ID.match(sid) or language not in LANGUAGES \
                or not isinstance(voice, str) or not VOICE_ID.match(voice):
            log.warning("request to read the synthesis out that cannot be served: %r",
                        {k: ev.get(k) for k in ("id", "language", "voice")})
            return
        if self.voice is None:
            self._spawn(("synthesis narration", sid, language, voice), self._refuse_synthesis_narration(sid, language, voice))
            return
        self.start_synthesis_narration(sid, language, voice)

    async def _refuse_synthesis_narration(self, synthesis_id: str, language: str, voice: str) -> None:
        try:
            await self.spark1.synthesis_audio_status(synthesis_id, language, voice, "failed",
                                                     "narration is switched off on the story machine")
        except PushError as e:
            log.warning("could not say so (%s)", e)

    # ------------------------------------------------------------------ voice library
    def sync_voices(self) -> None:
        """Bring the mirror of the voice library up to date, in the background (the event stream does not
        wait for downloads). One sync at a time; a change that arrives meanwhile leads to one more."""
        if self.voice is None:                     # no narration, no voice worker: nothing here needs the voices
            return
        if ("voices",) in self._tasks:
            self._voices_stale = True
            return
        self._spawn(("voices",), self._sync_voices())

    async def _sync_voices(self) -> None:
        while True:
            self._voices_stale = False
            await voices.sync(self)
            if not self._voices_stale:
                return

    def start_sample(self, voice: str, language: str) -> None:
        """Speak the test sentence of a voice, unless that is being done or was done a moment ago (the
        list of voices that asked for it can be older than the delivery)."""
        delivered = self.samples.get((voice, language))
        if ("sample", voice, language) in self._tasks \
                or (delivered is not None and time.monotonic() - delivered < voices.SAMPLE_SETTLE_S):
            return
        self._spawn(("sample", voice, language), voices.run_sample(self, voice, language))

    def _start_summary(self, session_id: str, languages: list[str]) -> None:
        if ("summary", session_id) in self._tasks:
            return
        self._spawn(("summary", session_id), run_summary(self, session_id, languages))
