"""Configuration: config/default.toml, overlaid by config/local.toml or $LIVETX_CONFIG."""
from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass, field, fields, is_dataclass
from pathlib import Path

ROOT = Path(os.environ.get("LIVETX_ROOT", Path(__file__).resolve().parents[2]))

CHUNK_MS = (320, 560, 1120)
LANGUAGES = ("de", "en", "auto")
AUDIENCE_MODES = ("live", "story", "standby", "synthesis")     # synthesis: the slide across the talks (synthesis.py)
LAYOUTS = ("strip", "split")


@dataclass
class Server:
    host: str = "127.0.0.1"
    port: int = 8080


@dataclass
class Audio:
    source: str = "alsa"
    device: str = "hw:CARD=Rx,DEV=0"
    sample_rate: int = 48000
    channels: int = 2
    sample_format: str = "S24_3LE"
    file: str = ""
    file_speed: float = 1.0
    file_loop: bool = False
    record: bool = True
    record_rotate_min: float = 15
    silence_alarm_s: float = 10
    silence_dbfs: float = -75.0
    clip_dbfs: float = -0.5


@dataclass
class Speakers:
    names: list[str] = field(default_factory=lambda: ["Speaker 1", "Speaker 2"])


@dataclass
class Asr:
    streaming_model: str = "models/nemotron-3.5-asr-streaming-0.6b/nemotron-3.5-asr-streaming-0.6b.nemo"
    language: str = "auto"
    chunk_ms: int = 320
    final_model: str = "canary-1b-v2"
    vocab: str = "config/vocab.txt"
    boost_alpha: float = 1.0
    swiss_spelling: bool = True
    translate: bool = True


@dataclass
class Segment:
    vad_threshold: float = 0.5
    min_silence_ms: int = 500
    sentence_cut_s: float = 3.0
    hard_max_s: float = 20.0
    stream_idle_s: float = 2.0
    stream_pre_roll_ms: int = 1000
    pad_ms: int = 200
    crosstalk_margin_db: float = 6.0


@dataclass
class Storage:
    data_dir: str = "data"
    timezone: str = "Europe/Zurich"
    minute_grace_s: float = 3.0
    minute_hard_grace_s: float = 15.0


@dataclass
class Stage:
    token: str = ""


# Picture styles the operator can switch between.
# The programme file can add to them or reword one under [styles].
DEFAULT_STYLES = {
    "editorial": "flat editorial illustration, muted colours, clean geometric shapes, soft paper texture",
    "ink": "fine black ink line drawing on off-white paper with a single red accent colour, hand-drawn, "
           "generous white space",
    "papercraft": "isometric paper-craft diorama, layered cut paper, soft studio light, pastel palette",
    "riso": "two-colour risograph print in deep blue and warm orange, grainy halftone, bold simple shapes",
    "watercolour": "loose watercolour and pencil sketch, light airy washes, visible paper grain",
    "blueprint": "technical blueprint drawing, everything in fine white line work and hatching on a flat deep blue "
                 "ground, schematic and precise, pure geometry",
}
DEFAULT_STYLE = "editorial"
_STYLE_KEY = re.compile(r"^[a-z0-9][a-z0-9_-]{0,23}$")


@dataclass
class Event:
    programme: str = "config/event.toml"   # the talks of the event; the file is optional


@dataclass
class Talk:
    key: str
    title: str = ""
    speakers: list[str] = field(default_factory=list)   # one name per channel
    style: str = ""                                     # key of the picture style this talk starts in; "" = the event's
    vocab: list[str] = field(default_factory=list)      # extra lines in the format of config/vocab.txt


@dataclass
class Programme:
    """The talks of one event (config/event.toml). The operator starts a session from a talk;
    the story service reads the styles and the summary languages from GET /api/programme."""
    name: str = ""
    host: str = ""                                      # who has the second transmitter in a talk that names one speaker
    summary_languages: list[str] = field(default_factory=lambda: ["de", "en"])
    style: str = DEFAULT_STYLE                          # key of the style a talk starts in unless it names its own
    styles: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_STYLES))     # key -> description of the look
    talks: list[Talk] = field(default_factory=list)

    def talk(self, key: str) -> Talk | None:
        return next((t for t in self.talks if t.key == key), None)

    def names_for(self, talk: Talk) -> list[str]:
        """The names on the transmitters when this talk starts, one per channel: its speakers, and behind a
        single speaker the host of the event. The host leads through the talk and is not one of its
        speakers: the summary and the slide name the speakers only."""
        return list(talk.speakers) + ([self.host] if self.host and len(talk.speakers) == 1 else [])

    def vocab_lines(self) -> list[str]:
        return [line for t in self.talks for line in t.vocab]

    def public(self) -> dict:
        return {"event": {"name": self.name, "host": self.host, "summary_languages": list(self.summary_languages),
                          "style": self.style},
                "styles": public_styles(self.styles),
                "talks": [{"key": t.key, "title": t.title, "speakers": list(t.speakers), "names": self.names_for(t),
                           "style": t.style or None} for t in self.talks]}


def public_styles(styles: dict[str, str]) -> list[dict]:
    return [{"key": key, "text": text} for key, text in styles.items()]


def load_programme(path: Path | str) -> Programme | None:
    """Read the programme file, or None if there is none. A typo in it is an error, not a silent default."""
    path = Path(path)
    if not path.exists():
        return None
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    talks = data.pop("talk", [])
    styles = data.pop("styles", {})
    prog = Programme()
    _overlay(prog, data, "event.toml: ")
    if not isinstance(styles, dict):
        raise ValueError("event.toml: styles are written as a [styles] table of key = \"description\"")
    for key, text in styles.items():                    # added to the built-in ones; the same key rewords one
        if not _STYLE_KEY.match(key) or not isinstance(text, str) or not text.strip():
            raise ValueError(f"event.toml: style {key!r} needs a short lower-case key and a description")
        prog.styles[key] = " ".join(text.split())
    if not isinstance(talks, list):
        raise ValueError("event.toml: talks are written as [[talk]] tables")
    for i, entry in enumerate(talks):
        talk = Talk(key="")
        _overlay(talk, entry, f"event.toml: talk {i + 1}: ")
        if not talk.key or not isinstance(talk.key, str):
            raise ValueError(f"event.toml: talk {i + 1} needs a key")
        if prog.talk(talk.key):
            raise ValueError(f"event.toml: talk key {talk.key!r} is used twice")
        if talk.style and talk.style not in prog.styles:
            raise ValueError(f"event.toml: talk {talk.key!r}: style must be one of {list(prog.styles)}, "
                             f"got {talk.style!r} (new looks go into the [styles] table)")
        prog.talks.append(talk)
    if prog.style not in prog.styles:
        raise ValueError(f"event.toml: style must be one of {list(prog.styles)}, got {prog.style!r} "
                         "(new looks go into the [styles] table)")
    bad = [x for x in prog.summary_languages if x not in ("de", "en")]
    if bad or not prog.summary_languages:
        raise ValueError(f"event.toml: summary_languages must be a list of 'de' / 'en', got {prog.summary_languages}")
    return prog


@dataclass
class Config:
    server: Server = field(default_factory=Server)
    audio: Audio = field(default_factory=Audio)
    speakers: Speakers = field(default_factory=Speakers)
    asr: Asr = field(default_factory=Asr)
    segment: Segment = field(default_factory=Segment)
    storage: Storage = field(default_factory=Storage)
    stage: Stage = field(default_factory=Stage)
    event: Event = field(default_factory=Event)

    def path(self, p: str) -> Path:
        """Resolve a config path relative to the repo root."""
        q = Path(p)
        return q if q.is_absolute() else ROOT / q

    def validate(self) -> None:
        if self.asr.chunk_ms not in CHUNK_MS:
            raise ValueError(f"asr.chunk_ms must be one of {CHUNK_MS}, got {self.asr.chunk_ms}")
        if self.asr.language not in LANGUAGES:
            raise ValueError(f"asr.language must be one of {LANGUAGES}, got {self.asr.language!r}")
        if self.audio.source not in ("alsa", "file"):
            raise ValueError(f"audio.source must be 'alsa' or 'file', got {self.audio.source!r}")


def _overlay(obj, data: dict, where: str = "") -> None:
    known = {f.name: f for f in fields(obj)}
    for key, value in data.items():
        if key not in known:
            raise ValueError(f"unknown config key: {where}{key}")
        cur = getattr(obj, key)
        if is_dataclass(cur):
            _overlay(cur, value, f"{where}{key}.")
        else:
            if isinstance(cur, float) and isinstance(value, int):
                value = float(value)
            setattr(obj, key, value)


def load(*extra: str | Path, overrides: dict | None = None) -> Config:
    """Load default.toml, then local.toml / $LIVETX_CONFIG / extra files, then overrides."""
    cfg = Config()
    files = [ROOT / "config" / "default.toml", ROOT / "config" / "local.toml"]
    if os.environ.get("LIVETX_CONFIG"):
        files.append(Path(os.environ["LIVETX_CONFIG"]))
    files += [Path(e) for e in extra]
    for f in files:
        if f.exists():
            _overlay(cfg, tomllib.loads(f.read_text()))
    if overrides:
        _overlay(cfg, overrides)
    cfg.validate()
    return cfg
