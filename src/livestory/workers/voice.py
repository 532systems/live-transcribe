"""The voice worker: a process of its own that keeps the voice model loaded and the cloned voices ready.

    python -m livestory.workers.voice [--config FILE] [--port P]

    GET    /health        {"status": "loading" | "ok" | "error", "model": "...", "detail": ..., "voices": [ids kept ready]}
    POST   /speak         {"text", "language": "de" | "en", "voice": "<id>"}
                          ->  audio/wav, headers X-Gen-Seconds, X-Audio-Seconds, X-Model; 404 if there is no such voice
    DELETE /voices/{id}   forget what was kept of a voice that has been removed

Backends ([voice] backend):
  placeholder   three tones, no model, nobody's voice, whatever voice is asked for; for tests and dry runs
  qwen3tts      Qwen3-TTS (Base) cloning a voice from <voices_dir>/<id>/reference.wav, whose words are in
                reference.txt beside it. Measured with the 1.7B model: 25 s of German speech
                in 19 s, 5 GB of GPU memory, from a 15-second reference; preparing a voice for cloning
                takes about 2.4 s, which is done at its first use and kept.

The voices are those of the voice library, mirrored into [voice] voices_dir by the story service
(livestory/voices.py); the worker starts without any and takes each as it is first asked for. They are
recordings of real people: never part of the repository, and there only with that person's consent.
"""
from __future__ import annotations

import argparse
import io
import logging
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import Body, FastAPI, HTTPException
from fastapi.responses import Response

from ..config import Voice as VoiceConfig
from ..voice import REFERENCE_AUDIO, REFERENCE_TEXT, VOICE_ID, chunks, placeholder_wav, wav_seconds

log = logging.getLogger("livestory.workers.voice")

MAX_TEXT_CHARS = 6000
LANGUAGES = {"de": "German", "en": "English"}
PAUSE_S = 0.35                 # between the pieces the text is spoken in
WARMUP = {"de": "Guten Tag.", "en": "Good afternoon."}


class VoiceMissing(LookupError):
    """There is no reference for that voice on this machine."""


class PlaceholderBackend:
    name = "placeholder"

    def load(self) -> None:
        return None

    def available(self) -> list[str]:
        return []

    def ready(self) -> list[str]:
        return []

    def forget(self, voice: str) -> bool:
        return False

    def speak(self, text: str, language: str, voice: str) -> bytes:
        return placeholder_wav(2.0)


class CloningBackend:
    """Voices as folders on disk, and what the model makes of each reference (its clone prompt) kept in
    memory from the first use on. A model implements load(), clone() and generate()."""

    name = "cloning"

    def __init__(self, voices_dir: Path):
        self.voices_dir = Path(voices_dir)
        self._prompts: dict[str, tuple[int, object]] = {}      # voice id -> (time stamp of its clip, clone prompt)

    def load(self) -> None:
        return None

    def clone(self, audio: Path, words: str):
        raise NotImplementedError

    def generate(self, text: str, language: str, prompt) -> bytes:
        raise NotImplementedError

    def available(self) -> list[str]:
        """The voices that can be cloned from, by what is on disk right now."""
        if not self.voices_dir.is_dir():
            return []
        return sorted(d.name for d in self.voices_dir.iterdir() if VOICE_ID.match(d.name)
                      and (d / REFERENCE_AUDIO).is_file() and (d / REFERENCE_TEXT).is_file())

    def ready(self) -> list[str]:
        return sorted(list(self._prompts))

    def forget(self, voice: str) -> bool:
        return self._prompts.pop(voice, None) is not None

    def prompt(self, voice: str):
        """The clone prompt of a voice, made on first use. The disk decides: a voice whose folder is gone
        is gone even if nobody said so, and a clip that was replaced is cloned again."""
        folder = self.voices_dir / voice
        audio, words = folder / REFERENCE_AUDIO, folder / REFERENCE_TEXT
        if not audio.is_file() or not words.is_file():
            self._prompts.pop(voice, None)
            raise VoiceMissing(voice)
        stamp = audio.stat().st_mtime_ns
        kept = self._prompts.get(voice)
        if kept is None or kept[0] != stamp:
            t0 = time.monotonic()
            kept = self._prompts[voice] = (stamp, self.clone(audio, " ".join(words.read_text(encoding="utf-8").split())))
            log.info("voice %s prepared in %.1f s", voice, time.monotonic() - t0)
        return kept[1]

    def speak(self, text: str, language: str, voice: str) -> bytes:
        return self.generate(text, language, self.prompt(voice))


class Qwen3TTSBackend(CloningBackend):
    """Qwen3-TTS Base, cloning each voice from its reference clip and the words spoken in it."""

    def __init__(self, model: str, voices_dir: Path, name: str = ""):
        super().__init__(voices_dir)
        self.model_id = model
        self.name = name or model.rstrip("/").rsplit("/", 1)[-1]
        self.model = None

    def _folder(self) -> str:
        """The model's folder on this disk: the id itself if it is one, else its snapshot in the hub cache.
        Loaded by repository id, the library asks the Hub first and fails without network although every
        file is cached (seen with HF_HUB_OFFLINE=1; the picture model does the same)."""
        import os

        from huggingface_hub import try_to_load_from_cache
        if os.path.isdir(self.model_id):
            return self.model_id
        config = try_to_load_from_cache(self.model_id, "config.json")
        if not isinstance(config, str):
            raise FileNotFoundError(f"{self.model_id} is not in the local Hugging Face cache; download it while online")
        return os.path.dirname(config)

    def load(self) -> None:
        import torch
        from qwen_tts import Qwen3TTSModel
        self.model = Qwen3TTSModel.from_pretrained(self._folder(), device_map="cuda:0", dtype=torch.bfloat16)

    def clone(self, audio: Path, words: str):
        return self.model.create_voice_clone_prompt(ref_audio=str(audio), ref_text=words, x_vector_only_mode=False)

    def generate(self, text: str, language: str, prompt) -> bytes:
        import numpy as np
        import soundfile as sf
        pieces = chunks(text) or [text]
        # all pieces in one batch: the model speaks them at the same time, which takes about as long as the longest
        wavs, rate = self.model.generate_voice_clone(text=pieces, language=[LANGUAGES[language]] * len(pieces),
                                                     voice_clone_prompt=prompt)
        pause = np.zeros(int(PAUSE_S * rate), dtype="float32")
        parts = []
        for wav in wavs:
            parts += [np.asarray(wav, dtype="float32"), pause]
        out = io.BytesIO()
        sf.write(out, np.concatenate(parts[:-1]), rate, format="WAV", subtype="PCM_16")
        return out.getvalue()


def make_backend(cfg: VoiceConfig, root: Path):
    if cfg.backend == "qwen3tts":
        voices_dir = Path(cfg.voices_dir)
        return Qwen3TTSBackend(cfg.model, voices_dir if voices_dir.is_absolute() else root / voices_dir, cfg.model_name)
    return PlaceholderBackend()


class Worker:
    def __init__(self, backend):
        self.backend = backend
        self.status, self.detail = "loading", None
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._load, name="voice-load", daemon=True)
            self._thread.start()

    def _load(self) -> None:
        t0 = time.monotonic()
        try:
            self.backend.load()
        except Exception as e:
            log.exception("could not load the voice model")
            self.status, self.detail = "error", f"{type(e).__name__}: {e}"[:300]
            return
        self._warm_up()
        self.status = "ok"
        log.info("voice model %s ready after %.1f s", self.backend.name, time.monotonic() - t0)

    def _warm_up(self) -> None:
        """The first call in each language is the slow one: make it now, with the first voice that is there.
        Without any voice there is nothing to warm up with, and a voice that cannot be used says nothing
        about the model: neither keeps the worker from being ready for the voices still to come."""
        for voice in self.backend.available():
            try:
                with self._lock:
                    for language, text in WARMUP.items():
                        self.backend.speak(text, language, voice)
                return
            except Exception as e:
                log.warning("warm-up with voice %s failed (%s: %s)", voice, type(e).__name__, e)
        log.info("no warm-up: no usable voice yet")

    def health(self) -> dict:
        return {"status": self.status, "model": self.backend.name, "detail": self.detail,
                "voices": self.backend.ready()}

    def speak(self, text: str, language: str, voice: str) -> tuple[bytes, float]:
        with self._lock:
            t0 = time.monotonic()
            wav = self.backend.speak(text, language, voice)
            return wav, time.monotonic() - t0


def create_app(cfg: VoiceConfig, backend=None, root: Path | None = None) -> FastAPI:
    worker = Worker(backend or make_backend(cfg, root or Path.cwd()))

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        worker.start()
        yield

    app = FastAPI(title="livestory voice worker", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.worker = worker

    @app.get("/health")
    async def health():
        return worker.health()

    @app.post("/speak")
    def speak(body: dict = Body(default={})):
        if worker.status != "ok":
            raise HTTPException(503, f"model is {worker.status}" + (f": {worker.detail}" if worker.detail else ""))
        text, language, voice = body.get("text"), body.get("language"), body.get("voice")
        if not isinstance(text, str) or not text.strip() or len(text) > MAX_TEXT_CHARS:
            raise HTTPException(422, f"text must be a text of at most {MAX_TEXT_CHARS} characters")
        if language not in LANGUAGES:
            raise HTTPException(422, f"language must be one of {sorted(LANGUAGES)}")
        if not isinstance(voice, str) or not VOICE_ID.match(voice):        # checked before it is part of any path
            raise HTTPException(422, "voice must be the id of a voice")
        try:
            wav, took = worker.speak(text.strip(), language, voice)
        except VoiceMissing:
            raise HTTPException(404, f"no voice {voice} on this machine")
        except Exception as e:
            log.exception("speaking failed")
            raise HTTPException(500, f"{type(e).__name__}: {e}"[:300])
        return Response(wav, media_type="audio/wav",
                        headers={"X-Gen-Seconds": f"{took:.2f}", "X-Audio-Seconds": f"{wav_seconds(wav):.2f}",
                                 "X-Model": worker.backend.name})

    @app.delete("/voices/{voice}")
    async def forget(voice: str):
        if not VOICE_ID.match(voice):
            raise HTTPException(422, "voice must be the id of a voice")
        return {"voice": voice, "forgotten": worker.backend.forget(voice)}

    return app


def main():
    p = argparse.ArgumentParser(prog="livestory.workers.voice", description="Voice worker of the story service")
    p.add_argument("--config", help="extra TOML file overlaid on config/story.toml and config/story.local.toml")
    p.add_argument("--port", type=int, help="port on 127.0.0.1 (default: the port of [voice] url)")
    p.add_argument("-v", "--verbose", action="store_true")
    args = p.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s", datefmt="%H:%M:%S")

    import os

    import uvicorn

    from .. import config as config_mod
    for name, value in (("HF_HUB_OFFLINE", "1"), ("TRANSFORMERS_OFFLINE", "1"), ("HF_HUB_DISABLE_TELEMETRY", "1")):
        os.environ.setdefault(name, value)             # nothing at runtime may reach for the network
    try:
        cfg = config_mod.load(*([args.config] if args.config else []))
    except (OSError, ValueError) as e:
        p.error(str(e))
    port = args.port or urlsplit(cfg.voice.url).port or 8083
    app = create_app(cfg.voice, root=config_mod.ROOT)
    log.info("voice worker (%s) on http://127.0.0.1:%d", cfg.voice.backend, port)
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")


if __name__ == "__main__":
    main()
