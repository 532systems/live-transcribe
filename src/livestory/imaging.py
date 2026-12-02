"""Pictures: the client for the image worker process, and a fake that draws a placeholder itself.

Both have the same coroutines:

    await imager.generate(prompt, seed)   -> Picture(png, gen_s, model)
    await imager.health()                 -> "ok" | "loading" | "down"
    await imager.aclose()

The placeholder drawing lives here because both the fake and the worker's `placeholder` backend
use it (workers/image.py). It is labelled as a placeholder in the picture itself, so nobody
takes it for the output of a model.
"""
from __future__ import annotations

import asyncio
import io
import random
import time
from dataclasses import dataclass

import httpx
from PIL import Image, ImageDraw, ImageFont

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
PAPER, INK, RED = (244, 243, 239), (22, 22, 21), (218, 41, 28)
GREYS_ON_PAPER = [(214, 214, 208), (184, 184, 178), (140, 140, 135), (90, 90, 86), (40, 40, 38)]
GREYS_ON_INK = [(49, 49, 47), (74, 74, 71), (116, 116, 111), (166, 166, 161), (220, 220, 214)]


class ImageError(Exception):
    """The picture could not be made."""


@dataclass
class Picture:
    png: bytes
    gen_s: float
    model: str


def placeholder_image(seed: int, width: int = 1024, height: int = 768, label: str = "") -> Image.Image:
    """A geometric composition on an 8 x 6 grid with one red element, different for every seed,
    and a band at the bottom that says what it is."""
    rng = random.Random(seed)
    cw, ch = width / 8, height / 6
    dark = rng.random() < 0.25
    ground, greys, line = (INK, GREYS_ON_INK, (116, 116, 111)) if dark else (PAPER, GREYS_ON_PAPER, (140, 140, 135))
    hair = max(1, width // 512)
    img = Image.new("RGB", (width, height), ground)
    d = ImageDraw.Draw(img)

    def box(x: float, y: float, w: float, h: float) -> tuple[int, int, int, int]:
        return (round(x * cw), round(y * ch), max(round(x * cw), round((x + w) * cw) - 1),
                max(round(y * ch), round((y + h) * ch) - 1))

    for _ in range(rng.randint(3, 5)):                       # rectangles snapped to the grid
        w, h = rng.randint(1, 4), rng.randint(1, 3)
        x, y = rng.randint(0, 8 - w), rng.randint(0, 5 - h)
        d.rectangle(box(x, y, w, h), fill=rng.choice(greys))
    for _ in range(rng.randint(2, 3)):                       # hairlines across the sheet
        if rng.random() < 0.5:
            y = round(rng.randint(1, 5) * ch)
            d.line((0, y, width, y), fill=line, width=hair)
        else:
            x = round(rng.randint(1, 7) * cw)
            d.line((x, 0, x, round(5 * ch)), fill=line, width=hair)
    r = rng.choice((0.5, 1.0, 1.5)) * min(cw, ch)            # one circle
    cx, cy = rng.randint(1, 7) * cw, rng.randint(1, 4) * ch
    d.ellipse((round(cx - r), round(cy - r), round(cx + r), round(cy + r)), outline=greys[-1], width=3 * hair)
    kind = rng.choice(("square", "bar", "disc"))             # the one red element
    x, y = rng.randint(0, 6), rng.randint(0, 3)
    if kind == "square":
        d.rectangle(box(x, y, 1, 1), fill=RED)
    elif kind == "bar":
        d.rectangle(box(x, y + 0.8, 2, 0.2), fill=RED)
    else:
        d.ellipse(box(x + 0.12, y + 0.12, 0.76, 0.76), fill=RED)
    band = round(5.5 * ch)                                   # label band: nobody should take this for a result
    d.rectangle((0, band, width, height), fill=ground)
    d.line((0, band, width, band), fill=line, width=hair)
    size = max(8, round(ch * 0.17))
    try:
        font = ImageFont.load_default(size=size)
    except TypeError:                                        # Pillow < 10.1
        font = ImageFont.load_default()
    text = "placeholder · no model" + (f" · {label}" if label else f" · seed {seed}")
    d.text((round(cw * 0.19), band + round((height - band - size) / 2)), text, fill=greys[-2], font=font)
    return img


def to_png(img: Image.Image) -> bytes:
    out = io.BytesIO()
    img.save(out, "PNG")
    return out.getvalue()


def placeholder_png(seed: int, width: int = 1024, height: int = 768, label: str = "") -> bytes:
    return to_png(placeholder_image(seed, width, height, label))


class ImageWorkerClient:
    """HTTP client for the image worker (workers/image.py): POST /generate, GET /health."""

    def __init__(self, url: str, *, model_name: str = "", width: int = 1024, height: int = 768, steps: int = 4,
                 guidance: float = 1.0, timeout_s: float = 60.0, transport: httpx.AsyncBaseTransport | None = None):
        self.model = model_name
        self.width, self.height, self.steps, self.guidance = width, height, steps, guidance
        self._http = httpx.AsyncClient(base_url=url.rstrip("/"), timeout=httpx.Timeout(timeout_s, connect=5.0),
                                       transport=transport, trust_env=False)

    async def generate(self, prompt: str, seed: int) -> Picture:
        body = {"prompt": prompt, "seed": seed, "width": self.width, "height": self.height,
                "steps": self.steps, "guidance": self.guidance}
        t0 = time.monotonic()
        try:
            try:
                r = await self._http.post("/generate", json=body)
            except (httpx.RemoteProtocolError, httpx.ConnectError, httpx.ReadError, httpx.WriteError):
                await asyncio.sleep(0.5)             # the worker had just closed an idle connection, or is restarting:
                r = await self._http.post("/generate", json=body)      # once more; the same seed gives the same picture
        except httpx.TimeoutException:
            raise ImageError("timeout") from None
        except httpx.HTTPError as e:
            raise ImageError(f"no connection ({type(e).__name__})") from None
        if r.status_code != 200:
            raise ImageError(f"HTTP {r.status_code}: {_detail(r)}")
        if not r.content.startswith(PNG_MAGIC):
            raise ImageError("the worker did not return a PNG")
        try:
            gen_s = float(r.headers["X-Gen-Seconds"])
        except (KeyError, ValueError):
            gen_s = time.monotonic() - t0                    # the worker did not say: what we waited
        return Picture(r.content, round(gen_s, 2), r.headers.get("X-Model") or self.model)

    async def health(self) -> str:
        try:
            r = await self._http.get("/health", timeout=2.0, headers={"Connection": "close"})
            status = r.json().get("status") if r.status_code == 200 else None
        except (httpx.HTTPError, ValueError, AttributeError):
            return "down"
        return {"ok": "ok", "loading": "loading"}.get(status, "down")

    async def aclose(self) -> None:
        await self._http.aclose()


def _detail(r: httpx.Response) -> str:
    try:
        return str(r.json().get("detail"))[:120]
    except (ValueError, AttributeError):
        return r.text[:120]


class FakeImager:
    """Draws the placeholder in this process (--fake-image): no worker, no model.

    delay   seconds every picture takes
    fail    seeds for which generate() raises ImageError (to try a failing picture)
    """

    model = "placeholder"

    def __init__(self, width: int = 1024, height: int = 768, delay: float = 0.0,
                 fail: frozenset[int] | set[int] = frozenset()):
        self.width, self.height, self.delay, self.fail = width, height, delay, fail
        self.calls: list[tuple[str, int]] = []

    async def generate(self, prompt: str, seed: int) -> Picture:
        self.calls.append((prompt, seed))
        t0 = time.monotonic()
        if self.delay:
            await asyncio.sleep(self.delay)
        if seed in self.fail:
            raise ImageError("simulated failure")
        png = await asyncio.to_thread(placeholder_png, seed, self.width, self.height)
        return Picture(png, round(time.monotonic() - t0, 2), self.model)

    async def health(self) -> str:
        return "ok"

    async def aclose(self) -> None:
        return None
