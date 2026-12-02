"""Configuration: config/story.toml, overlaid by config/story.local.toml, $LIVESTORY_CONFIG and --config.

Only what belongs to this machine is in here (addresses, models, limits). The programme of the
event (picture styles, summary languages, speaker names) comes from the transcription service,
GET /api/programme, so that it exists in one place only.
"""
from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field, fields, is_dataclass
from pathlib import Path
from urllib.parse import urlsplit


ROOT = Path(os.environ.get("LIVESTORY_ROOT", Path(__file__).resolve().parents[2]))

IMAGE_BACKENDS = ("placeholder", "diffusers", "flux3")
VOICE_BACKENDS = ("placeholder", "qwen3tts")


@dataclass
class Spark1:
    url: str = "http://127.0.0.1:8080"
    token: str = ""
    watchdog_s: float = 10.0


@dataclass
class Llm:
    url: str = "http://127.0.0.1:8081"
    model: str = ""
    temperature: float = 0.4
    thinking: bool = False
    timeout_s: float = 60.0


@dataclass
class Image:
    url: str = "http://127.0.0.1:8082"
    backend: str = "placeholder"
    model_path: str = ""
    model_name: str = "placeholder"
    width: int = 1024
    height: int = 768
    steps: int = 4
    guidance: float = 1.0
    timeout_s: float = 60.0


@dataclass
class Minutes:
    min_words: int = 15
    deadline_s: float = 75.0
    scene_words: int = 0
    max_tokens: int = 600


@dataclass
class Summary:
    max_words: int = 160
    max_share: float = 0.5                     # of the spoken words: a summary is shorter than its talk
    min_words: int = 40
    max_tokens: int = 1500
    max_transcript_chars: int = 60000


@dataclass
class Voice:
    enabled: bool = False
    url: str = "http://127.0.0.1:8083"
    backend: str = "placeholder"
    model: str = "Qwen/Qwen3-TTS-12Hz-1.7B-Base"
    model_name: str = ""
    voices_dir: str = "data/voice_ref"
    timeout_s: float = 180.0
    say: dict = field(default_factory=dict)    # {"de": {"Beat": "…"}}: words the voice gets wrong, spelt so that it reads them right


@dataclass
class Synthesis:
    writer_url: str = ""                       # a second language model that writes the slide; "" = the one of [llm]
    writer_model: str = ""
    claims: int = 12                           # at most, per talk
    bullet_words: int = 16
    grounds_words: int = 24
    point_words: int = 16
    argue_runs: int = 3
    min_words: int = 120
    max_transcript_chars: int = 60000
    timeout_s: float = 300.0


@dataclass
class Translate:
    enabled: bool = True                       # translate the live transcript into the audience's language
    timeout_s: float = 6.0                     # per segment; later than that the pages show the other translation anyway
    max_age_s: float = 8.0                     # a segment that has waited this long is not translated any more
    context: int = 4                           # segments before it that the model is shown
    max_tokens: int = 220
    temperature: float = 0.1


@dataclass
class Storage:
    data_dir: str = "data/story"


@dataclass
class Heartbeat:
    interval_s: float = 5.0


@dataclass
class Config:
    spark1: Spark1 = field(default_factory=Spark1)
    llm: Llm = field(default_factory=Llm)
    image: Image = field(default_factory=Image)
    minutes: Minutes = field(default_factory=Minutes)
    summary: Summary = field(default_factory=Summary)
    voice: Voice = field(default_factory=Voice)
    synthesis: Synthesis = field(default_factory=Synthesis)
    translate: Translate = field(default_factory=Translate)
    storage: Storage = field(default_factory=Storage)
    heartbeat: Heartbeat = field(default_factory=Heartbeat)

    def path(self, p: str) -> Path:
        """Resolve a config path relative to the repo root."""
        q = Path(p)
        return q if q.is_absolute() else ROOT / q

    def validate(self) -> None:
        if self.image.backend not in IMAGE_BACKENDS:
            raise ValueError(f"image.backend must be one of {IMAGE_BACKENDS}, got {self.image.backend!r}")
        for name, url in (("spark1.url", self.spark1.url), ("llm.url", self.llm.url), ("image.url", self.image.url),
                          ("voice.url", self.voice.url),
                          *([("synthesis.writer_url", self.synthesis.writer_url)] if self.synthesis.writer_url else [])):
            parts = urlsplit(url)
            if parts.scheme not in ("http", "https") or not parts.hostname:
                raise ValueError(f"{name} must be an http(s) URL, got {url!r}")
        positive = (("spark1.watchdog_s", self.spark1.watchdog_s), ("llm.timeout_s", self.llm.timeout_s),
                    ("image.timeout_s", self.image.timeout_s), ("image.width", self.image.width),
                    ("image.height", self.image.height), ("image.steps", self.image.steps),
                    ("minutes.deadline_s", self.minutes.deadline_s), ("minutes.max_tokens", self.minutes.max_tokens),
                    ("summary.max_words", self.summary.max_words), ("summary.max_tokens", self.summary.max_tokens),
                    ("summary.max_transcript_chars", self.summary.max_transcript_chars),
                    ("voice.timeout_s", self.voice.timeout_s), ("heartbeat.interval_s", self.heartbeat.interval_s),
                    ("synthesis.claims", self.synthesis.claims - 2), ("synthesis.bullet_words", self.synthesis.bullet_words),
                    ("synthesis.grounds_words", self.synthesis.grounds_words),
                    ("synthesis.point_words", self.synthesis.point_words), ("synthesis.argue_runs", self.synthesis.argue_runs),
                    ("synthesis.min_words", self.synthesis.min_words), ("synthesis.timeout_s", self.synthesis.timeout_s),
                    ("synthesis.max_transcript_chars", self.synthesis.max_transcript_chars))
        for name, value in positive:
            if value <= 0:
                raise ValueError(f"{name} must be greater than 0, got {value}")
        if not 0 < self.summary.max_share <= 0.5:
            raise ValueError(f"summary.max_share must be above 0 and at most 0.5, got {self.summary.max_share}")
        if self.image.backend in ("diffusers", "flux3") and not self.image.model_path:
            raise ValueError(f'image.backend = "{self.image.backend}" needs image.model_path')
        if self.voice.backend not in VOICE_BACKENDS:
            raise ValueError(f"voice.backend must be one of {VOICE_BACKENDS}, got {self.voice.backend!r}")
        if not self.voice.voices_dir.strip():
            raise ValueError("voice.voices_dir must name a folder")
        for language, words in self.voice.say.items():
            if language not in ("de", "en") or not isinstance(words, dict) \
                    or not all(isinstance(x, str) and x.strip() for pair in words.items() for x in pair):
                raise ValueError(f'voice.say needs a table of words per language, e.g. [voice.say.de] with "Beat" = "…"; '
                                 f"got {language!r}: {words!r}")
        if not 0 <= self.minutes.scene_words <= 400:
            raise ValueError(f"minutes.scene_words must be between 0 and 400, got {self.minutes.scene_words}")


def _overlay(obj, data: dict, where: str = "") -> None:
    """Copy `data` onto the dataclass. A key or a type that does not fit is an error, not a silent default."""
    known = {f.name for f in fields(obj)}
    for key, value in data.items():
        if key not in known:
            raise ValueError(f"unknown config key: {where}{key}")
        cur = getattr(obj, key)
        if is_dataclass(cur):
            if not isinstance(value, dict):
                raise ValueError(f"config key {where}{key} is a section, not a value")
            _overlay(cur, value, f"{where}{key}.")
            continue
        if isinstance(cur, float) and isinstance(value, int) and not isinstance(value, bool):
            value = float(value)
        if type(value) is not type(cur):
            raise ValueError(f"config key {where}{key} must be {type(cur).__name__}, got {value!r}")
        setattr(obj, key, value)


def load(*extra: str | Path, overrides: dict | None = None) -> Config:
    """Load story.toml, then story.local.toml / $LIVESTORY_CONFIG / extra files, then overrides."""
    cfg = Config()
    files = [ROOT / "config" / "story.toml", ROOT / "config" / "story.local.toml"]
    if os.environ.get("LIVESTORY_CONFIG"):
        files.append(Path(os.environ["LIVESTORY_CONFIG"]))
    for f in files:
        if f.exists():
            _overlay(cfg, tomllib.loads(f.read_text(encoding="utf-8")))
    for f in (Path(e) for e in extra):                 # named on the command line: a missing file is a mistake
        _overlay(cfg, tomllib.loads(f.read_text(encoding="utf-8")))
    if overrides:
        _overlay(cfg, overrides)
    cfg.validate()
    return cfg
