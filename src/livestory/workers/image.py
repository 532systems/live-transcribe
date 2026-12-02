"""The image worker: a process of its own that keeps the image model loaded and warm.

    python -m livestory.workers.image [--config FILE] [--port P]

    GET  /health    {"status": "loading" | "ok" | "error", "model": "...", "detail": ...}
    POST /generate  {"prompt", "seed", "width", "height", "steps", "guidance"}  ->  image/png,
                    header X-Gen-Seconds (and X-Model)

A process of its own, so that a crash or a hang of the model does not take the orchestrator
down and systemd can restart it alone. It binds to localhost only: the orchestrator on the same
machine is its one client. The model is loaded in a background thread (health answers
"loading" meanwhile), and one picture is generated at a time.

Backends ([image] backend):
  placeholder   draws a labelled placeholder with Pillow; no model, for tests and dry runs
  diffusers     a classic diffusers pipeline from a model folder (FLUX.2 klein 4B)
  flux3         FLUX 3 Image Klein through the diffusers modular pipeline, without its prompt
                upsampler: the prompt has to be a full scene caption
"""
from __future__ import annotations

import argparse
import logging
import threading
import time
from contextlib import asynccontextmanager
from urllib.parse import urlsplit

from fastapi import Body, FastAPI, HTTPException
from fastapi.responses import Response

from ..config import Image as ImageConfig
from ..imaging import placeholder_image, to_png

log = logging.getLogger("livestory.workers.image")      # not __name__: this module is also run as __main__

MAX_SIDE, MAX_STEPS, MAX_PROMPT_CHARS = 2048, 100, 6000
WARMUP_SIDE = 256


class PlaceholderBackend:
    """No model: the drawn placeholder, labelled as such in the picture."""

    def __init__(self, name: str = "placeholder"):
        self.name = name or "placeholder"

    def load(self) -> None:
        return None

    def generate(self, prompt: str, seed: int, width: int, height: int, steps: int, guidance: float):
        return placeholder_image(seed, width, height)


class DiffusersBackend:
    """A diffusers text-to-image pipeline on CUDA, loaded from a model folder.

    DiffusionPipeline picks the pipeline class from the folder's model_index.json. Run with
    FLUX.2 klein 4B (Flux2KleinPipeline, 4 steps, guidance 1.0).
    """

    def __init__(self, model_path: str, name: str = ""):
        self.model_path = model_path
        self.name = name or model_path.rstrip("/").rsplit("/", 1)[-1]
        self.pipe = None
        self._torch = None

    def load(self) -> None:
        import torch                                   # imported here: the orchestrator and the tests never need it
        from diffusers import DiffusionPipeline
        self._torch = torch
        pipe = DiffusionPipeline.from_pretrained(self.model_path, torch_dtype=torch.bfloat16, local_files_only=True)
        self.pipe = pipe.to("cuda")

    def generate(self, prompt: str, seed: int, width: int, height: int, steps: int, guidance: float):
        torch = self._torch
        generator = torch.Generator(device="cpu").manual_seed(seed)     # CPU generator: same picture on any GPU
        with torch.inference_mode():
            result = self.pipe(prompt=prompt, num_inference_steps=steps, guidance_scale=guidance, width=width,
                               height=height, generator=generator)
        return result.images[0]


class Flux3Backend:
    """FLUX 3 Image Klein (distilled, 16 steps, no guidance) on CUDA.

    It is a diffusers *modular* pipeline whose first step is a prompt upsampler: a second 9B
    model that turns a short request into a full scene caption (45 s and 42 GB with it on this
    machine, 13 s and 23 GB without). The story service's own language model writes that caption,
    so the step is taken out here. The model is named by its Hugging Face repository id (or a
    folder) and read from the local hub cache; with HF_HUB_OFFLINE=1 (set in main) nothing is fetched.
    """

    def __init__(self, repo: str, name: str = ""):
        self.repo = repo
        self.name = name or repo.rstrip("/").rsplit("/", 1)[-1]
        self.pipe = None
        self._torch = None

    def _folder(self) -> str:
        """The model's folder on this disk: `repo` itself if it is one, else its snapshot in the hub cache.

        The pipeline must be started from the folder, not from the repository id: started from the
        id, the transformer loader asks the Hub for the current revision and fails without network
        even though every file is cached (seen with HF_HUB_OFFLINE=1)."""
        import os

        from huggingface_hub import try_to_load_from_cache
        if os.path.isdir(self.repo):
            return self.repo
        index = try_to_load_from_cache(self.repo, "modular_model_index.json")
        if not isinstance(index, str):
            raise FileNotFoundError(f"{self.repo} is not in the local Hugging Face cache; download it while online")
        return os.path.dirname(index)

    def load(self) -> None:
        import torch
        from diffusers import ModularPipeline
        self._torch = torch
        folder = self._folder()
        blocks = ModularPipeline.from_pretrained(folder).blocks
        blocks.sub_blocks.pop("prompt_upsampler")
        pipe = blocks.init_pipeline(folder)
        pipe.load_components(dtype={"vae": torch.float32, "default": torch.bfloat16})
        missing = [name for name in ("text_encoder", "tokenizer", "vae", "transformer") if getattr(pipe, name, None) is None]
        if missing:                                    # load_components only logs a component it could not load
            raise RuntimeError(f"could not load {', '.join(missing)} from {folder}")
        pipe.to("cuda")
        self.pipe = pipe

    def generate(self, prompt: str, seed: int, width: int, height: int, steps: int, guidance: float):
        generator = self._torch.Generator().manual_seed(seed)
        return self.pipe(prompt=prompt, width=width, height=height, num_inference_steps=steps, generator=generator,
                         output="images")[0]


def make_backend(cfg: ImageConfig, model_path: str | None = None):
    if cfg.backend == "diffusers":
        return DiffusersBackend(model_path or cfg.model_path, cfg.model_name)
    if cfg.backend == "flux3":
        return Flux3Backend(cfg.model_path, cfg.model_name)      # a repository id, not a path
    return PlaceholderBackend(cfg.model_name)


class Worker:
    """The loaded model and its state."""

    def __init__(self, backend, steps: int = 1, guidance: float = 1.0):
        self.backend = backend
        self._warmup = (steps, guidance)               # warm up with the settings of the real calls, at a small size
        self.status, self.detail = "loading", None
        self._lock = threading.Lock()                  # one generation at a time
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        """Load and warm up in the background, so that /health answers from the first second."""
        if self._thread is None:
            self._thread = threading.Thread(target=self._load, name="image-load", daemon=True)
            self._thread.start()

    def _load(self) -> None:
        t0 = time.monotonic()
        try:
            self.backend.load()
            with self._lock:                           # the first generation is the slow one: do it before anyone waits
                self.backend.generate("warm-up: a grey sphere on a table", 0, WARMUP_SIDE, WARMUP_SIDE, *self._warmup)
        except Exception as e:
            log.exception("could not load the image model")
            self.status, self.detail = "error", f"{type(e).__name__}: {e}"[:300]
            return
        self.status = "ok"
        log.info("image model %s ready after %.1f s", self.backend.name, time.monotonic() - t0)

    def health(self) -> dict:
        return {"status": self.status, "model": self.backend.name, "detail": self.detail}

    def generate(self, prompt: str, seed: int, width: int, height: int, steps: int,
                 guidance: float) -> tuple[bytes, float]:
        with self._lock:
            t0 = time.monotonic()
            image = self.backend.generate(prompt, seed, width, height, steps, guidance)
            took = time.monotonic() - t0               # the model's time; encoding the PNG is not part of it
        return to_png(image), took


def _integer(body: dict, key: str, default: int, lo: int, hi: int) -> int:
    value = body.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int) or not lo <= value <= hi:
        raise HTTPException(422, f"{key} must be a whole number between {lo} and {hi}")
    return value


def create_app(cfg: ImageConfig, backend=None) -> FastAPI:
    worker = Worker(backend or make_backend(cfg), cfg.steps, cfg.guidance)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        worker.start()
        yield

    app = FastAPI(title="livestory image worker", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.worker = worker

    @app.get("/health")
    async def health():                                # async: answers also while a generation holds the thread pool
        return worker.health()

    @app.post("/generate")
    def generate(body: dict = Body(default={})):
        if worker.status != "ok":
            raise HTTPException(503, f"model is {worker.status}" + (f": {worker.detail}" if worker.detail else ""))
        prompt = body.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > MAX_PROMPT_CHARS:
            raise HTTPException(422, f"prompt must be a text of at most {MAX_PROMPT_CHARS} characters")
        seed = _integer(body, "seed", 0, 0, 2**63 - 1)
        width = _integer(body, "width", cfg.width, 64, MAX_SIDE)
        height = _integer(body, "height", cfg.height, 64, MAX_SIDE)
        steps = _integer(body, "steps", cfg.steps, 1, MAX_STEPS)
        guidance = body.get("guidance", cfg.guidance)
        if isinstance(guidance, bool) or not isinstance(guidance, (int, float)) or not 0 <= guidance <= 30:
            raise HTTPException(422, "guidance must be a number between 0 and 30")
        try:
            png, took = worker.generate(prompt.strip(), seed, width, height, steps, float(guidance))
        except Exception as e:
            log.exception("generation failed")
            raise HTTPException(500, f"{type(e).__name__}: {e}"[:300])
        return Response(png, media_type="image/png",
                        headers={"X-Gen-Seconds": f"{took:.2f}", "X-Model": worker.backend.name})

    return app


def main():
    p = argparse.ArgumentParser(prog="livestory.workers.image", description="Image worker of the story service")
    p.add_argument("--config", help="extra TOML file overlaid on config/story.toml and config/story.local.toml")
    p.add_argument("--port", type=int, help="port on 127.0.0.1 (default: the port of [image] url)")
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
    port = args.port or urlsplit(cfg.image.url).port or 8082
    model_path = str(cfg.path(cfg.image.model_path)) if cfg.image.model_path else None
    app = create_app(cfg.image, make_backend(cfg.image, model_path))
    log.info("image worker (%s) on http://127.0.0.1:%d", cfg.image.backend, port)
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")


if __name__ == "__main__":
    main()
