"""The engine: capture -> meters/recording -> VAD + gate -> streaming ASR -> segments -> storage.

Threads
  loader    loads the models, then resumes an interrupted session if there is one
  capture   reads the source, meters, records FLAC, resamples; never touches the GPU,
            so capture cannot be blocked by recognition
  pipeline  VAD, segmentation, streaming recognition, minute buckets
  final     optional second pass over closed segments with an offline model

Clocks
  Session time is the audio clock: source frames captured / sample rate, plus the
  offset at which this run joined the session (0, or wall time since the session
  start when resuming after a restart). The FLAC files, segments and minutes all
  use it.
"""
from __future__ import annotations

import json
import logging
import math
import os
import queue
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from .asr.streaming import EMISSION_LAG_S
from .asr.textproc import Vocab, postprocess
from .audio.meter import Meter, db
from .audio.recorder import Recorder
from .audio.sources import make_source
from .audio.vad import WINDOW, Resampler, Vad
from .config import (AUDIENCE_MODES, CHUNK_MS, DEFAULT_STYLE, DEFAULT_STYLES, LANGUAGES, LAYOUTS, Config,
                     load_programme)
from .minutes import MinuteTracker
from .store import Store, now_epoch
from .synthesis import LANGUAGES as SLIDE_LANGUAGES, SynthesisLibrary, public as public_synthesis
from .voices import Take, VoiceLibrary, VoiceMaker

log = logging.getLogger(__name__)

SR = 16000
START_WINDOWS = 2            # consecutive speech windows (64 ms) that count as speech starting
SEG_PRE_ROLL = int(0.20 * SR)  # audio before the detected speech start that belongs to the segment
HANG = int(0.10 * SR)        # audio after the last speech window that still belongs to the segment
OVERLAP = int(1.0 * SR)      # audio decoded again when a stream has to be restarted in mid-speech
MIN_SPEECH_S = 0.6           # a segment with less detected speech and no recognised text is noise
MIN_UTTERANCE_S = 0.16       # ... and one with less than this is noise whatever was recognised: a breath or a
                             # rustle in a pause of the other microphone (0.03-0.13 s in recordings with two transmitters),
                             # from which the final model makes a sentence nobody said. "Ja." is longer
LID_MIN_S = 2.0              # shortest segment on which the final model's language identification is trusted
LID_VOTES = 2                # consecutive segments in another language before a stream is switched over
SENTENCE_END = (".", "?", "!")
# a full stop after one of these is usually not the end of a sentence
ABBREVIATIONS = {"dr", "prof", "dipl", "ing", "nr", "no", "st", "str", "mr", "mrs", "ms", "vs", "ca", "bzw", "usw",
                 "etc", "inc", "ltd", "co", "corp", "ag", "vgl", "evtl", "ggf", "inkl", "max", "min", "tel", "abs",
                 "art", "fig", "abb", "jr", "sr", "u.a", "z.b", "d.h", "e.g", "i.e", "u.s"}


def _is_abbreviation(tokens, i) -> bool:
    """Does the full stop in tokens[i] end an abbreviation, an initial or an ordinal number?"""
    if not tokens[i].piece.endswith("."):
        return False
    word, j = tokens[i].piece, i
    while not tokens[j].piece.startswith("\u2581") and j > 0:      # walk back to the start of the word
        j -= 1
        word = tokens[j].piece + word
    word = word.lstrip("\u2581").rstrip(".").lower()
    return len(word) <= 1 or word.isdigit() or word in ABBREVIATIONS


class Floor:
    """Who has the floor: which microphone counts as speaking, one 32 ms window after the other.
    One at a time.

    A voice reaches every microphone on the stage, the others only quieter. Comparing the microphones
    window by window (every one with speech in it that is within `margin_db` of the loudest counts) is
    not enough: between two syllables the near microphone drops while the far one still carries the
    echo of the room, so a transmitter that hears the speaker 15 dB quieter comes within the margin a
    few times per sentence. That is enough to open a segment and keep it open, and the final model
    turns such scraps into sentences nobody said. Hence:

    * Loudness is the mean power of the last LOUDNESS windows, not that of one window.
    * Only one microphone speaks. It keeps the floor for as long as it stays within KEEP_DB of the
      loudest, through pauses of up to HOLD windows (the gap between two words must not hand the
      floor to a microphone that merely hears the same voice); then the loudest one with speech in
      it, among those within the margin, takes over. Two transmitters that hear one voice about
      equally loud therefore write it once, not twice. The price: of two people talking at the same
      time, only one is written at any moment.

    Measured on two recordings in which the second transmitter only heard the speaker (the far
    microphone opened 23 and 59 segments when compared window by window, 0 and 4 with this rule)
    and on mixtures of two speakers.

    A microphone the operator has switched off is not listened to, and the others are not measured
    against it: it may well be the loudest, the host standing beside the speaker."""

    LOUDNESS = 10            # windows (0.32 s) over which a microphone's loudness is averaged
    HOLD = 12                # windows (0.38 s) of pause through which the floor is kept
    KEEP_DB = 3.0            # the floor is kept while within this of the loudest: a clearly louder microphone takes it

    def __init__(self, channels: int, threshold: float, margin_db: float):
        self.channels, self.threshold, self.margin_db = channels, threshold, margin_db
        self.reset()

    def reset(self):
        self._power = [deque(maxlen=self.LOUDNESS) for _ in range(self.channels)]
        self.holder: int | None = None           # the microphone that has the floor, or had it last
        self._pause = 0                          # windows since speech was last detected in it

    def step(self, probs: list[float], levels: list[float], mics: list[bool]) -> list[bool]:
        """One window: speech probability and level (dBFS) of every channel in, who speaks out."""
        for ch in range(self.channels):
            self._power[ch].append(10.0 ** (levels[ch] / 10.0))
        speech = [False] * self.channels
        on = [ch for ch in range(self.channels) if mics[ch]]
        if not on:
            return speech
        loud = [10.0 * math.log10(sum(p) / len(p) + 1e-20) for p in self._power]
        top = max(loud[ch] for ch in on)
        near = [ch for ch in on if loud[ch] >= top - self.margin_db]
        h = self.holder
        if h in near and loud[h] >= top - self.KEEP_DB and (probs[h] >= self.threshold or self._pause < self.HOLD):
            speech[h] = probs[h] >= self.threshold
            self._pause = 0 if speech[h] else self._pause + 1
            return speech
        voiced = [ch for ch in near if probs[ch] >= self.threshold]
        if voiced:
            self.holder = max(voiced, key=lambda ch: loud[ch])
            self._pause = 0
            speech[self.holder] = True
        return speech


class Ring:
    """Last `seconds` of one channel at 16 kHz, addressed by absolute sample index."""

    def __init__(self, seconds: float = 90.0):
        self.cap = int(seconds * SR)
        self.buf = np.zeros(self.cap, dtype=np.float32)
        self.end = 0

    def append(self, x: np.ndarray):
        pos = self.end % self.cap
        n = len(x)
        first = min(n, self.cap - pos)
        self.buf[pos:pos + first] = x[:first]
        if first < n:
            self.buf[:n - first] = x[first:]
        self.end += n

    def get(self, a: int, b: int) -> np.ndarray:
        a = max(a, self.end - self.cap, 0)
        b = min(b, self.end)
        if b <= a:
            return np.zeros(0, dtype=np.float32)
        idx = np.arange(a, b) % self.cap
        return self.buf[idx]


@dataclass
class OpenSegment:
    id: str
    seq: int
    channel: int
    speaker: str
    start_idx: int                 # 16 kHz sample index (pipeline timeline) where the segment starts
    last_speech: int               # sample index after the last speech window
    tok_from: int                  # index into the stream's token list where this segment's tokens start
    after_cut: bool = False        # started at a sentence cut (no silence before it)
    speech_windows: int = 0
    text: str = ""
    language: str | None = None
    emitted: bool = False


@dataclass
class ChannelState:
    """One audio channel. The recogniser *stream* stays open across short pauses and holds the
    growing token list; *segments* are consecutive slices of that token list."""
    vad: Vad
    ring: Ring
    seg: OpenSegment | None = None
    run: int = 0                   # consecutive speech windows
    last_speech: int = 0
    prev_end: int = 0              # where the previous segment ended
    stream_start: int | None = None    # sample index of the stream's first sample; None = no stream
    stream_closed: int = 0         # where the previous stream stopped being fed
    tokens: list = field(default_factory=list)
    drop_before: float = 0.0       # stream seconds; earlier tokens repeat audio that was already transcribed
    stream_lang: str = "auto"      # language prompt of the open stream
    detected: str | None = None    # language the final model identified last on this channel
    votes: int = 0                 # consecutive finals whose language differs from stream_lang
    want_restart: bool = False     # set by the final thread: reopen the stream in `detected`
    last_language: str | None = None
    levels: deque = field(default_factory=lambda: deque(maxlen=3000))   # (window end idx, dBFS), ~96 s


@dataclass
class Session:
    info: dict
    t_offset: float
    seq: int
    minutes: MinuteTracker
    recorder: Recorder | None = None
    frames: int = 0                # source frames captured in this run
    stopping: bool = False
    stopped: threading.Event = field(default_factory=threading.Event)
    eof_since: float | None = None

    @property
    def id(self) -> str:
        return self.info["id"]


def _pct(values, q: float) -> float | None:
    if not values:
        return None
    return round(float(np.percentile(np.asarray(values), q)), 3)


class Engine:
    # what POST /api/config may change
    CONFIG_KEYS = ("language", "chunk_ms", "speakers", "speakers_talk", "show_partials", "theme",
                   "audience_mode", "layout", "images", "standby_title", "next_title", "style", "voice", "blank",
                   "synthesis_language", "mics", "display_language")
    DISPLAY_LANGUAGES = ("", "de", "en")

    def __init__(self, cfg: Config, emit=None):
        self.cfg = cfg
        self.emit = emit or (lambda event: None)
        self.store = Store(cfg.path(cfg.storage.data_dir), cfg.storage.timezone)
        self.programme = load_programme(cfg.path(cfg.event.programme))
        self.vocab = Vocab.load(cfg.path(cfg.asr.vocab), self.programme.vocab_lines() if self.programme else None)
        # picture styles the operator can switch between; the story service draws the next picture in the current one
        self.styles = dict(self.programme.styles) if self.programme else dict(DEFAULT_STYLES)
        self.event_name = self.programme.name.strip()[:120] if self.programme else ""
        self.source = make_source(cfg)
        self.n_ch = self.source.channels
        self.rate = self.source.rate
        names = list(cfg.speakers.names)
        self.config = {
            "language": cfg.asr.language, "chunk_ms": cfg.asr.chunk_ms,
            "speakers": (names + [f"Speaker {i + 1}" for i in range(len(names), self.n_ch)])[:self.n_ch],
            # key of the programme talk whose names were put into `speakers` (by picking it on the operator
            # page, or by starting from it); "" = none. The page fills the names once per talk, so that a
            # name the operator changed stays when the page is loaded again, there or on another screen
            "speakers_talk": "",
            "show_partials": True, "theme": "light", "final_model": cfg.asr.final_model,
            # what the audience view shows; the operator switches these
            "audience_mode": "live", "layout": "strip", "images": True,
            # standby shows `standby_title` (it starts as the name of the event); when that is empty,
            # the title of the next talk as the operator page announces it
            "standby_title": self.event_name, "next_title": "",
            "style": self.programme.style if self.programme else DEFAULT_STYLE,
            "voice": "",                     # id of the voice the summary is read out in; "" = no narration
            "blank": "",                     # "black" or "white": the audience display shows nothing but that colour
            "synthesis_language": "de",      # which version of the synthesis slide the audience display shows
            # one switch per microphone: a channel that is off writes no text and does not take part in
            # deciding who is speaking (two transmitters on one stage both hear the speaker). It is still
            # metered and recorded
            "mics": [True] * self.n_ch,
            # the language the audience display shows the transcript in: "" = as spoken, "de"/"en" = what
            # was said in the other language is shown in its translation (made with the finished text)
            "display_language": "",
        }
        # voices made on the operator page (voices.py); a recording in progress is fed by the capture thread
        self.voices = VoiceLibrary(self.store.dir / "voices", wall=lambda: self.store.wall(time.time()))
        self.voice_maker = VoiceMaker(self, self.voices)
        # the slide across the talks of the event, made by the story service (synthesis.py)
        self.synthesis = SynthesisLibrary(self.store.dir / "synthesis", wall=lambda: self.store.wall(time.time()))
        self.after_stop = None               # called with the id of a session that has just stopped (set by the server)
        self.voice_take: Take | None = None
        # an earlier talk the operator has brought back for the review at the end (None: the most recent one)
        self.review: str | None = None
        self._settings_file = self.store.dir / "settings.json"
        self._restore_settings()
        self.meter = Meter(self.rate, self.n_ch, cfg.audio.silence_dbfs, cfg.audio.silence_alarm_s,
                           cfg.audio.clip_dbfs)
        self.resampler = Resampler(self.rate, self.n_ch)
        self.rec = None                      # StreamingRecognizer
        self.final = None                    # FinalRecognizer or None
        self.telemetry = None
        self.ready = False
        self.load_s = None
        self.final_load_s = None
        self.final_error = None
        self.error = None
        self.session: Session | None = None
        self._sess_lock = threading.Lock()
        self._lock = threading.RLock()       # segment/minute bookkeeping shared by pipeline and final threads
        self._q: queue.Queue = queue.Queue()
        self._final_q: queue.Queue = queue.Queue()
        self._threads: list[threading.Thread] = []
        self._stop = threading.Event()
        self.alarms = self._alarm_state()
        self.last_stats: dict | None = None
        self.language_mismatch: list[str | None] = [None] * self.n_ch
        self._heard: str | None = None       # the language the final model identified last, on whichever channel
        self.speech = [False] * self.n_ch
        self.floor = Floor(self.n_ch, cfg.segment.vad_threshold, cfg.segment.crosstalk_margin_db)
        # pipeline state (owned by the pipeline thread)
        self._ch: list[ChannelState] = []
        self._wbuf = np.zeros((0, self.n_ch), dtype=np.float32)
        self._n16 = 0
        self._ref = (0.0, time.monotonic())  # (session time, monotonic time) of the newest audio seen
        self._pending: dict[str, dict] = {}  # segments waiting for the final pass
        self._partials: dict[str, dict] = {}
        self._lat_partial: deque = deque(maxlen=400)
        self._lat_final: deque = deque(maxlen=100)
        self._compute_s = 0.0
        self._audio_s = 0.0
        self._n_final = 0
        self._next_stats = 0.0

    # ================================================================== lifecycle
    def start(self):
        for name, fn in (("loader", self._load), ("capture", self._capture), ("pipeline", self._pipeline),
                         ("final", self._final_worker)):
            t = threading.Thread(target=fn, name=name, daemon=True)
            t.start()
            self._threads.append(t)
        try:
            from .telemetry import Telemetry
            self.telemetry = Telemetry(self.store.dir, tz=self.cfg.storage.timezone,
                                       on_sample=lambda s: self.emit({"type": "telemetry", **s}))
            self.telemetry.start()
        except Exception as e:  # telemetry must never keep the transcription from starting
            log.warning("telemetry not started: %s", e)

    def shutdown(self):
        """Stop threads. A running session is left open on purpose: it resumes on the next start."""
        self._stop.set()
        self.source.close()
        if self.telemetry:
            self.telemetry.stop()
        sess = self.session
        if sess and sess.recorder:
            sess.recorder.close()
        for t in self._threads:
            t.join(timeout=3)
        self.store.close()

    def _load(self):
        try:
            from .asr.streaming import StreamingRecognizer
            t0 = time.monotonic()
            a = self.cfg.asr
            self.rec = StreamingRecognizer(self.cfg.path(a.streaming_model), n_channels=self.n_ch,
                                           chunk_ms=self.config["chunk_ms"], language=self.config["language"],
                                           boost_phrases=self.vocab.terms, boost_alpha=a.boost_alpha)
            self._ch = [ChannelState(vad=Vad(), ring=Ring()) for _ in range(self.n_ch)]
            self.load_s = round(time.monotonic() - t0, 1)
            self._overrun_base = self.source.overruns      # what was dropped while loading does not count
            self.ready = True
            log.info("streaming model ready in %.1fs", self.load_s)
            interrupted = self.store.open_session()
            if interrupted:
                self._begin(interrupted, resumed=True)
            self.emit({"type": "state", "state": self.state()})
        except Exception as e:
            log.exception("model loading failed")
            self.error = str(e)
            self.emit({"type": "state", "state": self.state()})
            return
        # The final-pass model loads after transcription is already running: until it is there,
        # finals are the streaming text. This keeps a restart short.
        if self.cfg.asr.final_model != "none":
            try:
                from .asr.final import FinalRecognizer
                t0 = time.monotonic()
                final = FinalRecognizer(self.cfg.asr.final_model, self.cfg.path("models"),
                                        boost_phrases=self.vocab.terms, boost_alpha=self.cfg.asr.boost_alpha)
                self.final = final
                self.final_load_s = round(time.monotonic() - t0, 1)
                if self.session is None:               # as above: loading keeps the machine busy, nothing listens yet
                    self._overrun_base = self.source.overruns
                log.info("final-pass model %s ready in %.1fs", final.name, self.final_load_s)
            except Exception as e:
                log.exception("final-pass model failed to load; continuing with streaming text as final")
                self.final_error = str(e)
            self.emit({"type": "state", "state": self.state()})

    # ================================================================== public API
    def state(self) -> dict:
        sess = self.session
        info = sess.info if sess else self._shown()
        src = self.source
        return {
            "session": self._public_session(info),
            "review": self.review if sess is None else None,
            "running": sess is not None and not sess.stopping,
            "t": round(self._session_time(sess), 2) if sess else None,
            "ready": self.ready,
            "error": self.error,
            "config": dict(self.config),
            "device": {"status": src.status, "description": src.describe(), "channels": self.n_ch,
                       "overruns": self._overruns(), "reconnects": src.reconnects},
            "alarms": dict(self.alarms),
            "models": {"streaming": Path(self.cfg.asr.streaming_model).stem,
                       "final": self.final.name if self.final else None,
                       "translation": self._translates(),      # finished text also comes in the other language
                       "final_configured": None if self.cfg.asr.final_model == "none" else self.cfg.asr.final_model,
                       "final_error": self.final_error,
                       "boosting": bool(self.rec and self.rec.boost_active),
                       "boosting_backend": self.rec.boost_backend if self.rec else None, "load_s": self.load_s,
                       "list": self._models()},
        }

    def _models(self) -> list[dict]:
        """The models of this machine as {"key", "name", "state", "detail"}, state "ok", "loading" or "down",
        in the form in which the story machine reports its own (`models` of its heartbeat): the operator
        page lists both. The recognition and the speech detector load together; the model for the
        finished text follows, and until it is there the live text is the finished text."""
        first = "ok" if self.ready else "down" if self.error else "loading"
        out = [{"key": "streaming", "name": Path(self.cfg.asr.streaming_model).stem, "state": first,
                "detail": self.error if first == "down" else None},
               {"key": "vad", "name": "silero-vad", "state": first, "detail": None}]
        if self.cfg.asr.final_model != "none":
            state = "ok" if self.final else "down" if self.final_error or self.error else "loading"
            out.insert(1, {"key": "final", "name": self.final.name if self.final else self.cfg.asr.final_model,
                           "state": state, "detail": self.final_error if state == "down" else None})
        return out

    def _translates(self) -> bool:
        """Does the finished text come with its translation? Only the Canary model translates."""
        return bool(self.cfg.asr.translate and self.final and self.final.name.startswith("canary"))

    @staticmethod
    def _public_session(info: dict | None) -> dict | None:
        if not info:
            return None
        return {k: info.get(k) for k in ("id", "title", "started_wall", "stopped_wall", "talk")}

    # ------------------------------------------------------------------ operator settings on disk
    def _restore_settings(self):
        """What the operator last set survives a restart: the display settings and names always,
        language and chunk size only when a talk was interrupted (otherwise the configuration
        files and the command line decide them). The microphone switches likewise: a service that
        starts without a talk under way starts with every microphone on, so that a switch left off
        the day before cannot silence a talk."""
        try:
            saved = json.loads(self._settings_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(saved, dict):
            return
        resuming = self.store.open_session() is not None
        if "next_title" not in saved and "standby_title" in saved:
            saved["next_title"] = saved.pop("standby_title")       # a file from before the two were separate
        for key in self.CONFIG_KEYS:
            if key not in saved or key == "blank" or (key in ("language", "chunk_ms", "mics") and not resuming):
                continue                           # a blanked screen is of the moment, never of the next start
            try:
                self.config.update(self._validate({key: saved[key]}))
            except ValueError as e:
                log.warning("settings.json: ignoring %s: %s", key, e)

    def _save_settings(self):
        tmp = self._settings_file.with_suffix(".json.part")
        try:
            saved = {k: self.config[k] for k in self.CONFIG_KEYS}
            if saved["standby_title"] == self.event_name:
                del saved["standby_title"]         # not the operator's own: it follows the event's name
            tmp.write_text(json.dumps(saved, ensure_ascii=False, indent=1), encoding="utf-8")
            os.replace(tmp, self._settings_file)
        except OSError as e:                       # a display setting is not worth stopping for
            log.warning("could not save settings: %s", e)

    def hello(self) -> dict:
        sid = self.current_session_id()
        segs = self.store.segments(sid)[-200:] if sid else []
        return {"type": "hello", "state": self.state(), "segments": segs,
                "partials": list(self._partials.values()),
                "minutes": self.store.minutes(sid) if sid else [],
                "bookmarks": self.store.bookmarks(sid) if sid else [],
                "images": self.store.images(sid) if sid else [],
                "summary": self.store.summary(sid) if sid else None,
                "synthesis": public_synthesis(self.synthesis.current(), self.store),
                **self.voice_maker.snapshot()}

    def _shown(self) -> dict | None:
        """The session the pages show while none is running: the one brought back for review, else the latest."""
        chosen = self.store.session(self.review) if self.review else None
        return chosen or self.store.latest_session()

    def current_session_id(self) -> str | None:
        if self.session:
            return self.session.id
        shown = self._shown()
        return shown["id"] if shown else None

    def set_review(self, session_id: str | None) -> str | None:
        """Bring an earlier talk back onto the pages (transcript, pictures, summary, narration), or with
        None return to the most recent one. Only between talks. The caller sends a fresh hello to everybody."""
        if self.session is not None:
            raise RuntimeError("a session is running; stop it before showing an earlier talk")
        if not session_id:
            self.review = None
            return None
        if self.store.session(str(session_id)) is None:
            raise ValueError("no such session")
        latest = self.store.latest_session()
        self.review = None if latest and latest["id"] == session_id else str(session_id)
        return self.review

    def delete_session(self, session_id: str) -> None:
        """Remove a finished session with everything that belongs to it. The pages then show the most
        recent one that is left. The caller sends a fresh hello to everybody."""
        info = self.store.session(str(session_id))
        if info is None:
            raise ValueError("no such session")
        if (self.session is not None and self.session.id == info["id"]) or not info["stopped_wall"]:
            raise RuntimeError("that session is running or still being closed; stop it first")
        if self.review == info["id"]:
            self.review = None
        if not self.store.delete_session(info["id"]):
            raise RuntimeError("the session's files could not be removed completely; see data/.deleting-*")
        log.info("session %s (%s) deleted", info["id"], info["title"] or "untitled")

    def start_session(self, title: str = "", talk: str | None = None, speakers: list | None = None) -> dict:
        """Start a session, optionally from a talk of the programme: its title applies, and its names (its
        speakers, and the host of the event behind a single one). `title` and `speakers` given here go
        first: the operator page fills its fields from the talk when it is picked and sends what stands
        in them, so that a name changed there is the name the session starts with."""
        entry = None
        if talk:
            entry = self.programme.talk(talk) if self.programme else None
            if entry is None:
                raise ValueError(f"unknown talk {talk!r}")
        if not self.ready:
            raise RuntimeError("models are still loading")
        if self.session is not None:
            raise RuntimeError("a session is already running")
        names = self._validate({"speakers": speakers})["speakers"] if speakers is not None else None   # before anything changes
        before = dict(self.config)
        if entry:
            title = title or entry.title
            if names is None and entry.speakers:
                names = self._validate({"speakers": self.programme.names_for(entry)})["speakers"]
            self.config["style"] = entry.style or self.programme.style       # each talk starts in its own look
            self.config["speakers_talk"] = entry.key                         # the names now are this talk's
        if names is not None:
            self.config["speakers"] = names
        # a talk begins: the audience view goes back to the transcript, the "next talk" title is used up
        self.config.update(audience_mode="live", next_title="")
        display_changed = self.config != before
        self._save_settings()
        info = self.store.start_session(title, now_epoch(), {**self.config, "talk": entry.key if entry else None})
        self._begin(info, resumed=False)
        if display_changed:
            self.emit({"type": "config", "config": dict(self.config)})
        return self._public_session(info)

    def _begin(self, info: dict, resumed: bool):
        self.review = None                    # a new talk: the pages show it, not an earlier one
        self._overrun_base = self.source.overruns          # the count on the pages is that of this talk
        t_offset = max(0.0, now_epoch() - info["started_epoch"]) if resumed else 0.0
        closed = self.store.minutes(info["id"])
        sess = Session(info=info, t_offset=t_offset, seq=self.store.next_seq(info["id"]),
                       minutes=MinuteTracker(self.store, info, self.cfg.storage.minute_grace_s,
                                             self.cfg.storage.minute_hard_grace_s,
                                             first_open=(closed[-1]["n"] + 1) if closed else 0))
        if self.cfg.audio.record:
            sdir = self.store.session_dir(info["id"])
            sess.recorder = Recorder(
                sdir / "audio", self.rate, self.n_ch, self.cfg.audio.record_rotate_min * 60, start_t=t_offset,
                on_file=lambda p, t, s=info: self.store.record({
                    "type": "audio_file", "session_id": s["id"], "path": str(p.relative_to(self.store.dir)),
                    "start": round(t, 3), "wall_start": self.store.wall(s["started_epoch"] + t),
                    "sample_rate": self.rate, "channels": self.n_ch}))
        if self.telemetry:
            self.telemetry.start_csv(self.store.session_dir(info["id"]) / "telemetry.csv")
        with self._sess_lock:
            if hasattr(self.source, "play"):
                self.source.play()                 # file replay starts with the session
            self._q.put(("start", sess))
            self.session = sess
        log.info("session %s %s at t=%.1fs", info["id"], "resumed" if resumed else "started", t_offset)
        self.emit({"type": "session", "event": "resumed" if resumed else "started",
                   "session": self._public_session(info)})

    def stop_session(self, wait: bool = True) -> dict | None:
        sess = self.session
        if sess is None:
            raise RuntimeError("no session is running")
        sess.stopping = True                       # the capture thread hands over to the pipeline
        if wait:
            sess.stopped.wait(timeout=20)
        return self._public_session(self.store.session(sess.id))

    def _validate(self, changes: dict) -> dict:
        """The valid, normalised part of `changes` (keys of CONFIG_KEYS that are not None);
        raises ValueError for a value that is not allowed. Changes nothing."""
        out = {k: changes[k] for k in self.CONFIG_KEYS if changes.get(k) is not None}
        if "language" in out and out["language"] not in LANGUAGES:
            raise ValueError(f"language must be one of {LANGUAGES}")
        if "chunk_ms" in out and out["chunk_ms"] not in CHUNK_MS:
            raise ValueError(f"chunk_ms must be one of {CHUNK_MS}")
        if "speakers" in out:
            if not isinstance(out["speakers"], list):
                raise ValueError("speakers must be a list of names")
            names = [str(n).strip()[:60] for n in out["speakers"]][:self.n_ch]
            out["speakers"] = [n or f"Speaker {i + 1}" for i, n in enumerate(names)] \
                + self.config["speakers"][len(names):]
        if "speakers_talk" in out and out["speakers_talk"] != "" and not (
                isinstance(out["speakers_talk"], str) and self.programme and self.programme.talk(out["speakers_talk"])):
            raise ValueError('speakers_talk must be "" or the key of a talk of the programme')
        for key in ("show_partials", "images"):
            if key in out and not isinstance(out[key], bool):
                raise ValueError(f"{key} must be true or false")
        if "theme" in out and out["theme"] not in ("light", "dark"):
            raise ValueError("theme must be 'light' or 'dark'")
        if "audience_mode" in out and out["audience_mode"] not in AUDIENCE_MODES:
            raise ValueError(f"audience_mode must be one of {AUDIENCE_MODES}")
        if "layout" in out and out["layout"] not in LAYOUTS:
            raise ValueError(f"layout must be one of {LAYOUTS}")
        if "blank" in out and out["blank"] not in ("", "black", "white"):
            raise ValueError('blank must be "", "black" or "white"')
        if "synthesis_language" in out and out["synthesis_language"] not in SLIDE_LANGUAGES:
            raise ValueError(f"synthesis_language must be one of {SLIDE_LANGUAGES}")
        if "display_language" in out and out["display_language"] not in self.DISPLAY_LANGUAGES:
            raise ValueError(f"display_language must be one of {self.DISPLAY_LANGUAGES}")
        if "mics" in out:
            if not isinstance(out["mics"], list) or not all(isinstance(m, bool) for m in out["mics"]):
                raise ValueError("mics must be a list of true/false, one per microphone")
            out["mics"] = (out["mics"] + self.config["mics"][len(out["mics"]):])[:self.n_ch]
        if "style" in out and out["style"] not in self.styles:
            raise ValueError(f"style must be one of {list(self.styles)}")
        if "voice" in out and out["voice"] != "" and not (isinstance(out["voice"], str)
                                                          and self.voices.is_ready(out["voice"])):
            raise ValueError('voice must be "" or the id of a voice that was kept')
        for key in ("standby_title", "next_title"):
            if key in out:
                if not isinstance(out[key], str):
                    raise ValueError(f"{key} must be a string")
                out[key] = out[key].strip()[:120]
        return out

    def set_config(self, **changes) -> dict:
        changes = self._validate(changes)
        if self.rec and changes.get("language", self.config["language"]) != self.config["language"]:
            self.rec.set_language(changes["language"])
            self.rec.set_chunk_ms(self.rec.chunk_ms)         # restart open streams under the new prompt
            self.language_mismatch = [None] * self.n_ch
        if self.rec and changes.get("chunk_ms", self.config["chunk_ms"]) != self.config["chunk_ms"]:
            self.rec.set_chunk_ms(changes["chunk_ms"])
        if "next_title" in changes and self.session is not None:
            changes["next_title"] = ""          # while a talk is running there is nothing to announce
        self.config.update(changes)
        self._save_settings()
        self.emit({"type": "config", "config": dict(self.config)})
        return dict(self.config)

    def bookmark(self, label: str = "") -> dict:
        sess = self.session
        if sess is None:
            raise RuntimeError("no session is running")
        t = round(self._session_time(sess), 2)
        rec = {"type": "bookmark", "session_id": sess.id, "t": t,
               "wall": self.store.wall(sess.info["started_epoch"] + t), "label": label.strip()[:200]}
        self.store.record(rec)
        rec["id"] = self.store.bookmarks(sess.id)[-1]["id"]
        self.emit(rec)
        return rec

    # ================================================================== capture thread
    def _session_time(self, sess: Session) -> float:
        return sess.t_offset + sess.frames / self.rate

    def _overruns(self) -> int:
        """Dropped audio that matters: since the models were ready, and from the start of a talk since that
        start. While the models load the machine is busy and nothing listens yet; an overrun then (there is one at
        every start-up) lost nothing and must not stand as a warning for the rest of the day."""
        return max(0, self.source.overruns - getattr(self, "_overrun_base", 0))

    def _alarm_state(self) -> dict:
        m = self.meter.alarms
        # a replay file that is not playing (before the session, after its end) delivers silence by
        # design: that is not a transmitter that went off
        idle_file = getattr(self.source, "playing", None) is False or self.source.status == "eof"
        mics = self.config["mics"]           # a microphone that is switched off here may be silent
        return {"silence": [False] * self.n_ch if idle_file else [s and on for s, on in zip(m["silence"], mics)],
                "clip": list(m["clip"]), "mono": m["mono"],
                "device": self.source.status, "overruns": self._overruns(),
                "backlog": self._q.qsize() * 0.02 > 2.0,
                "language": list(getattr(self, "language_mismatch", [None] * self.n_ch))}

    def _capture(self):
        while not self._stop.is_set():
            block = self.source.read()
            if block is None:
                break
            for levels in self.meter.feed(block.pcm):
                self.emit({"type": "levels", **levels, "speech": list(self.speech)})
            take = self.voice_take
            if take is not None:                       # a voice is being recorded (voices.py)
                take.feed(block.pcm)
            alarms = self._alarm_state()
            if alarms != self.alarms:
                self.alarms = alarms
                self.emit({"type": "alarms", **alarms})
            x16 = self.resampler.feed(block.pcm)
            with self._sess_lock:
                sess = self.session
                if sess is None:
                    continue
                if sess.stopping:
                    if sess.recorder:
                        sess.recorder.close()
                    self.session = None
                    self._q.put(("stop", sess))
                    continue
                if sess.recorder:
                    sess.recorder.write(block.pcm)
                sess.frames += len(block.pcm)
                self._q.put(("audio", sess, x16, self._session_time(sess), block.mono))
            if self.source.status == "eof":            # file replay finished: let the tail settle, then stop
                sess.eof_since = sess.eof_since or time.monotonic()
                if time.monotonic() - sess.eof_since > 3.0 / max(self.cfg.audio.file_speed, 1.0) + 1.0:
                    sess.stopping = True

    # ================================================================== pipeline thread
    def _pipeline(self):
        sess = None
        while not self._stop.is_set():
            try:
                item = self._q.get(timeout=0.25)
            except queue.Empty:
                continue
            try:
                if item[0] == "start":
                    sess = item[1]
                    self._reset_pipeline()
                elif item[0] == "stop":
                    self._finish_session(item[1])
                    sess = None
                elif sess is not None and item[1] is sess:
                    _, _, x16, t_end, mono = item
                    self._ref = (t_end, mono)
                    self._wbuf = np.concatenate((self._wbuf, x16))
                    while len(self._wbuf) >= WINDOW:
                        self._window(sess, self._wbuf[:WINDOW])
                        self._wbuf = self._wbuf[WINDOW:]
            except Exception:
                log.exception("pipeline error (continuing)")

    def _reset_pipeline(self):
        for st in self._ch:
            st.vad.reset()
            st.ring = Ring()
            st.seg, st.run, st.prev_end, st.last_speech = None, 0, 0, 0
            st.stream_start, st.stream_closed, st.tokens, st.drop_before = None, 0, [], 0.0
            st.detected, st.votes, st.want_restart = None, 0, False
            st.levels.clear()
            if self.rec.is_open(self._ch.index(st)):
                self.rec.close(self._ch.index(st))
        self.floor.reset()
        self._heard = None
        self._wbuf = np.zeros((0, self.n_ch), dtype=np.float32)
        self._n16 = 0
        self._partials.clear()
        self._pending.clear()
        self._lat_partial.clear()
        self._lat_final.clear()
        self._compute_s = self._audio_s = 0.0
        self._n_final = 0
        self._next_stats = 0.0

    def _t(self, sess: Session, idx: int) -> float:
        """Session time of a 16 kHz pipeline sample index."""
        return sess.t_offset + idx / SR

    def _mono_of(self, t: float) -> float:
        """Monotonic time at which audio with session time t was captured."""
        ref_t, ref_mono = self._ref
        return ref_mono - (ref_t - t)

    def _window(self, sess: Session, w: np.ndarray):
        end = self._n16 + WINDOW
        seg_cfg = self.cfg.segment
        probs, levels = [], []
        for ch, st in enumerate(self._ch):
            x = w[:, ch]
            st.ring.append(x)
            probs.append(st.vad.feed(x)[0])
            levels.append(db(float(np.sqrt(np.mean(x * x)))))
            st.levels.append((end, levels[-1]))
        speech = self.floor.step(probs, levels, self.config["mics"])
        self.speech = speech
        self._n16 = end
        for ch, st in enumerate(self._ch):
            self._advance(sess, ch, st, speech[ch], w[:, ch], end)
        now_t = self._t(sess, end)
        with self._lock:
            starts = [self._t(sess, st.seg.start_idx) for st in self._ch if st.seg] \
                + [p["start"] for p in self._pending.values()]
            for n in sess.minutes.due(now_t, min(starts) if starts else None):
                self.emit({**sess.minutes.close(n, now_epoch()), "type": "minute_closed"})
        if now_t >= self._next_stats:
            self._next_stats = now_t + 1.0
            self.last_stats = self._stats(sess, now_t)
            self.emit(self.last_stats)

    def _advance(self, sess: Session, ch: int, st: ChannelState, speech: bool, audio: np.ndarray, end: int):
        c = self.cfg.segment
        st.run = st.run + 1 if speech else 0
        if speech:
            st.last_speech = end
        starting = st.run == START_WINDOWS
        onset = end - st.run * WINDOW

        # ---- recogniser stream: opened at speech, kept through short pauses, closed after a long one
        if st.stream_start is None:
            if starting:
                start = max(onset - int(c.stream_pre_roll_ms / 1000 * SR), st.stream_closed, 0)
                self._stream_open(sess, ch, st, start, end)
        elif self.rec.is_stale(ch) or st.want_restart:  # settings changed, or the speaker changed language
            st.want_restart = False
            self._stream_restart(sess, ch, st, end)
        else:
            self._stream_feed(sess, ch, st, audio, end)

        # ---- segments
        seg = st.seg
        if seg is None:
            if starting and st.stream_start is not None:
                self._seg_open(sess, ch, st, max(onset - SEG_PRE_ROLL, st.prev_end), len(st.tokens), end)
            elif st.stream_start is not None and end - st.last_speech >= c.stream_idle_s * SR:
                self.rec.close(ch)                      # long silence: next speech gets a fresh stream
                st.stream_start, st.stream_closed, st.tokens = None, end, []
            return
        if speech:
            seg.last_speech = end
            seg.speech_windows += 1
        duration = (end - seg.start_idx) / SR
        # Without a final pass the streaming tokens are the final text, and those of the last word
        # arrive up to one chunk after it was spoken: wait for them. With one, the pause is enough.
        settle = c.min_silence_ms / 1000 if self.final else max(c.min_silence_ms / 1000, self.rec.chunk_ms / 1000 + 0.1)
        if end - seg.last_speech >= settle * SR:
            self._seg_close(sess, ch, st, min(seg.last_speech + HANG, end), self._seg_tokens(st, seg), "pause")
        elif duration >= c.sentence_cut_s:
            cut = self._sentence_cut(seg, st, end)
            if cut:
                idx, keep = cut
                old_last_speech = seg.last_speech
                self._seg_close(sess, ch, st, idx, self._seg_tokens(st, seg)[:keep], "cut")
                self._seg_open(sess, ch, st, idx, seg.tok_from + self._abs_keep(st, seg, keep), end, after_cut=True)
                st.seg.last_speech = max(old_last_speech, idx)
            elif duration >= c.hard_max_s:
                self._seg_close(sess, ch, st, end, self._seg_tokens(st, seg), "max")
                self._seg_open(sess, ch, st, end, len(st.tokens), end, after_cut=True)

    # ---------------------------------------------------------------- streams
    def _stream_open(self, sess: Session, ch: int, st: ChannelState, start: int, end: int,
                     drop_before: float = 0.0, measure: bool = True):
        # Pinned: the operator's language. Auto: what the final model last identified on this
        # channel, which is more accurate for the live text than the streaming model's own guess.
        pinned = self.config["language"] != "auto"
        st.stream_lang = self.config["language"] if pinned else (st.detected or "auto")
        st.votes = 0
        self.rec.open(ch, st.stream_lang)
        st.stream_start, st.tokens, st.drop_before = start, [], drop_before
        self._stream_feed(sess, ch, st, st.ring.get(start, end), end, measure=measure)

    def _stream_restart(self, sess: Session, ch: int, st: ChannelState, end: int):
        """The open stream became unusable (settings changed): close the running segment with what
        it has and continue in a new stream that re-decodes the last second for context."""
        was_speaking = st.seg is not None and end - st.seg.last_speech < 0.3 * SR
        if st.seg:
            self._seg_close(sess, ch, st, end, self._seg_tokens(st, st.seg), "max")
        self.rec.close(ch)
        st.stream_closed = end
        start = max(end - OVERLAP, st.stream_start)
        self._stream_open(sess, ch, st, start, end, drop_before=(end - start) / SR - 0.15, measure=False)
        if was_speaking:
            self._seg_open(sess, ch, st, end, len(st.tokens), end, after_cut=True)

    def _stream_feed(self, sess: Session, ch: int, st: ChannelState, audio: np.ndarray, end: int,
                     measure: bool = True):
        if len(audio) == 0:
            return
        self._audio_s += len(audio) / SR
        for r in self.rec.feed(ch, audio):
            self._compute_s += r.compute_s
            if not r.n_new:
                continue
            new = r.tokens[-r.n_new:]
            st.tokens = list(r.tokens)
            seg = st.seg
            if seg is None:
                continue
            # The model often writes the full stop (and language tag) of a sentence only when the next
            # one begins. At the start of a segment they belong to the segment before; skip them.
            while seg.tok_from < len(st.tokens) and not seg.text:
                tok = st.tokens[seg.tok_from]
                if tok.id in self.rec.lang_tag_ids or tok.piece.lstrip("\u2581") in ("", ".", ",", "?", "!", ";", ":"):
                    seg.tok_from += 1
                else:
                    break
            if measure:
                now, t0 = time.monotonic(), self._t(sess, st.stream_start)
                for tok in new:
                    if tok.id not in self.rec.lang_tag_ids and tok.t >= st.drop_before:
                        # from the moment the word was spoken, not from the model's (later) token time
                        self._lat_partial.append(now - self._mono_of(t0 + tok.t - EMISSION_LAG_S))
            seg.language = r.language if self.config["language"] == "auto" and r.language else seg.language
            text = postprocess(self.rec.text(self._seg_tokens(st, seg)), self.vocab, self.cfg.asr.swiss_spelling)
            if text and text != seg.text:
                seg.text = text
                seg.emitted = True
                ev = {"type": "partial", "id": seg.id, "session_id": sess.id, "seq": seg.seq,
                      "channel": ch, "speaker": seg.speaker, "language": seg.language or st.last_language or "de",
                      "start": round(self._t(sess, seg.start_idx), 2), "t": round(self._t(sess, end), 2),
                      "text": text}
                self._partials[seg.id] = ev
                self.emit(ev)

    # ---------------------------------------------------------------- segments
    @staticmethod
    def _seg_tokens(st: ChannelState, seg: OpenSegment) -> list:
        toks = st.tokens[seg.tok_from:]
        if st.drop_before > 0:
            toks = [t for t in toks if t.t >= st.drop_before]
        return toks

    @staticmethod
    def _abs_keep(st: ChannelState, seg: OpenSegment, keep: int) -> int:
        """Offset into st.tokens[seg.tok_from:] of the keep-th token that survives drop_before."""
        if st.drop_before <= 0:
            return keep
        kept = 0
        for i, t in enumerate(st.tokens[seg.tok_from:]):
            if kept == keep:
                return i
            kept += t.t >= st.drop_before
        return len(st.tokens) - seg.tok_from

    def _seg_open(self, sess: Session, ch: int, st: ChannelState, start: int, tok_from: int, end: int,
                  after_cut: bool = False):
        seq = sess.seq
        sess.seq += 1
        st.seg = OpenSegment(id=f"{sess.id}-{seq:05d}", seq=seq, channel=ch, speaker=self.config["speakers"][ch],
                             start_idx=start, last_speech=end, tok_from=tok_from, after_cut=after_cut,
                             language=None if self.config["language"] == "auto" else self.config["language"])

    def _sentence_cut(self, seg: OpenSegment, st: ChannelState, end: int):
        """Find a sentence end to cut at: (sample index, number of segment tokens kept) or None."""
        toks = self._seg_tokens(st, seg)
        base = st.stream_start
        for i in range(len(toks) - 3, 0, -1):           # need a little of the next sentence to be sure
            if toks[i].piece.endswith(SENTENCE_END) and toks[i].id not in self.rec.lang_tag_ids \
                    and not _is_abbreviation(toks, i):
                keep = i + 1
                while keep < len(toks) and (toks[keep].id in self.rec.lang_tag_ids or toks[keep].piece == "\u2581"):
                    keep += 1                            # a language tag belongs to the sentence it follows
                if keep >= len(toks):
                    continue
                # token times run late by EMISSION_LAG_S: the sentence ended, and the next one began,
                # that much earlier than its tokens say. Search the gap between the two.
                lo = base + int((toks[i].t - EMISSION_LAG_S - 0.30) * SR)
                hi = base + int((toks[keep].t - EMISSION_LAG_S - 0.10) * SR)
                hi = max(hi, lo + 5 * WINDOW)
                if hi - seg.start_idx < 1.5 * SR:
                    return None                          # do not create very short segments
                cands = [(lv, idx) for idx, lv in st.levels if max(lo, seg.start_idx + SR // 2) < idx <= hi]
                if not cands:
                    return None
                return min(cands)[1] - WINDOW // 2, keep  # middle of the quietest 32 ms window
        return None

    def _seg_close(self, sess: Session, ch: int, st: ChannelState, end_idx: int, tokens: list, reason: str):
        seg = st.seg
        st.seg = None
        st.prev_end = end_idx
        self._partials.pop(seg.id, None)
        text = self.rec.text(tokens)
        speech_s = seg.speech_windows * WINDOW / SR
        if speech_s < MIN_UTTERANCE_S or (not text and (self.final is None or speech_s < MIN_SPEECH_S)):
            if seg.emitted:
                self.emit({"type": "segment_dropped", "id": seg.id, "session_id": sess.id})
            return
        tag = next((self.rec.lang_tag_ids[t.id] for t in reversed(tokens) if t.id in self.rec.lang_tag_ids), None)
        language = seg.language or (tag[:2] if tag else None) or st.last_language or "de"
        st.last_language = language
        start_t, end_t, stream_t = self._t(sess, seg.start_idx), self._t(sess, end_idx), self._t(sess, st.stream_start)
        rec = {
            "id": seg.id, "session_id": sess.id, "seq": seg.seq, "channel": ch, "speaker": seg.speaker,
            "language": language, "start": round(start_t, 2), "end": round(end_t, 2),
            "wall_start": self.store.wall(sess.info["started_epoch"] + start_t),
            "wall_end": self.store.wall(sess.info["started_epoch"] + end_t),
            "minute": int(start_t // 60), "text_streaming": text,
            "words": [{"w": w["w"], "start": round(stream_t + w["start"], 2), "end": round(stream_t + w["end"], 2)}
                      for w in self.rec.words(tokens)],
        }
        if self.final is None:
            self._emit_final(sess, rec, text, rec["words"], None, "streaming")
            return
        # padding only where there is silence: at a cut the neighbouring word is right there
        pad = int(self.cfg.segment.pad_ms / 1000 * SR)
        a = max(seg.start_idx - (0 if seg.after_cut else pad), 0)
        b = end_idx + (pad if reason == "pause" else 0)
        with self._lock:
            self._pending[seg.id] = rec
        pinned = None if self.config["language"] == "auto" else self.config["language"]
        # Canary identifies German vs English itself, and it translates if it is told the wrong
        # language - so it is not told: a forgotten language switch must not put a translation on
        # the screen. Only on very short segments, where identification is unreliable, does it get
        # the language this channel was last heard in.
        identify = self.final.name.startswith("canary") and (b - a) / SR >= LID_MIN_S
        # the language this channel is expected to be in; one that has not been identified yet is
        # expected to be in the language of the talk (a first short remark in a German talk is German)
        prior = st.detected or pinned or self._heard
        language = None if identify else prior if self.final.name.startswith("canary") else pinned
        self._final_q.put((sess, rec, st.ring.get(a, b), self._t(sess, a), language, seg.emitted, identify, prior))

    def _emit_final(self, sess: Session, rec: dict, text: str, words: list, confidence, source: str):
        t_final = self._t(sess, self._n16)
        rec = {**rec, "text": postprocess(text, self.vocab, self.cfg.asr.swiss_spelling), "words": words,
               "confidence": confidence, "source": source, "t_final": round(t_final, 2), "is_final": True}
        with self._lock:
            self.store.record({"type": "segment", **rec})
            self._pending.pop(rec["id"], None)
            self._n_final += 1
            self._lat_final.append(time.monotonic() - self._mono_of(rec["end"]))
            self.emit({**rec, "type": "final"})
            late = sess.minutes.late_final(rec["minute"], now_epoch())
            if late:
                self.emit({**late, "type": "minute_updated"})

    def _final_worker(self):
        while not self._stop.is_set():
            try:
                sess, rec, audio, t0, language, shown, identify, prior = self._final_q.get(timeout=0.25)
            except queue.Empty:
                continue
            try:
                translate = self._translates()
                res = self.final.transcribe(audio, language, prior if identify else None, translate=translate)
                self._compute_s += res.compute_s
                if res.text.strip():
                    words = [{"w": w["w"], "start": round(t0 + w["start"], 2), "end": round(t0 + w["end"], 2),
                              **({"conf": round(w["conf"], 3)} if w.get("conf") is not None else {})}
                             for w in res.words]
                    if res.language:
                        rec = {**rec, "language": res.language}
                        self._ch[rec["channel"]].last_language = res.language
                    if res.translation:                  # {"en": text}: what was said, in the other language
                        rec = {**rec, "translation": {lang: postprocess(text, self.vocab, self.cfg.asr.swiss_spelling)
                                                      for lang, text in res.translation.items()}}
                    if identify and res.language:
                        self._language_heard(rec["channel"], res.language)
                    self._emit_final(sess, rec, res.text, words, res.confidence, f"final:{self.final.name}")
                elif rec["text_streaming"]:              # the offline model heard nothing: keep the live text
                    self._emit_final(sess, rec, rec["text_streaming"], rec["words"], None, "streaming")
                else:                                    # neither model heard words
                    with self._lock:
                        self._pending.pop(rec["id"], None)
                    if shown:
                        self.emit({"type": "segment_dropped", "id": rec["id"], "session_id": sess.id})
            except Exception:
                log.exception("final pass failed; keeping streaming text")
                if rec["text_streaming"]:
                    self._emit_final(sess, rec, rec["text_streaming"], rec["words"], None, "streaming")
                else:
                    with self._lock:
                        self._pending.pop(rec["id"], None)
            finally:
                self._final_q.task_done()

    def _language_heard(self, ch: int, language: str):
        """The final model identified `language` on a channel (final thread)."""
        st = self._ch[ch]
        st.detected = self._heard = language
        if st.stream_lang in ("auto", language):
            st.votes = 0
            self.language_mismatch[ch] = None
            return
        st.votes += 1
        if st.votes < LID_VOTES:
            return
        if self.config["language"] == "auto":
            st.want_restart = True                       # the pipeline reopens the stream in `language`
        else:
            self.language_mismatch[ch] = language        # pinned by the operator: tell them, do not override

    def _stats(self, sess: Session, now_t: float) -> dict:
        lp, lf = list(self._lat_partial), list(self._lat_final)
        return {
            "type": "stats", "session_id": sess.id, "t": round(now_t, 2),
            "latency": {"partial": {"median": _pct(lp, 50), "p95": _pct(lp, 95), "n": len(lp)},
                        "final": {"median": _pct(lf, 50), "p95": _pct(lf, 95), "n": len(lf)}},
            "rtf": round(self._compute_s / self._audio_s, 4) if self._audio_s else None,
            "backlog_s": round(self._q.qsize() * 0.02, 2),
            "segments": self._n_final, "open_segments": sum(1 for st in self._ch if st.seg),
        }

    def _finish_session(self, sess: Session):
        end = self._n16
        for ch, st in enumerate(self._ch):
            if st.stream_start is None:
                continue
            flushed = self.rec.close(ch)                # flush: the stream ends here, so its tail can come out
            if flushed is not None:
                st.tokens = list(flushed.tokens)
            if st.seg:
                self._seg_close(sess, ch, st, min(max(st.seg.last_speech + HANG, st.seg.start_idx), end),
                                self._seg_tokens(st, st.seg), "pause")
            st.stream_start, st.stream_closed, st.tokens = None, end, []
        self._final_q.join()
        now_t = sess.t_offset + sess.frames / self.rate
        with self._lock:
            for n in sess.minutes.due(now_t, None, final=True):
                self.emit({**sess.minutes.close(n, now_epoch()), "type": "minute_closed"})
        self.last_stats = self._stats(sess, now_t)
        self.emit(self.last_stats)
        if self.telemetry:
            self.telemetry.stop_csv()
        self.store.stop_session(sess.id, now_t, now_epoch())
        self.speech = [False] * self.n_ch
        log.info("session %s stopped at t=%.1fs, %d segments", sess.id, now_t, self._n_final)
        self.emit({"type": "session", "event": "stopped", "session": self._public_session(self.store.session(sess.id))})
        sess.stopped.set()
        if self.after_stop is not None:      # the last talk of the programme: time for the synthesis slide
            self.after_stop(sess.id)
