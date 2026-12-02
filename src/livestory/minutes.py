"""The minute job: the text of one closed minute -> scene, caption and notes -> picture -> push.

It takes the GPU lane twice, once for the language model and once for the image model, and
lets go in between, so that a newer minute can go first. Whatever happens, the
outcome is written to jobs.jsonl and, if the minute was announced as "rendering", the
transcription service is told when no picture will come.
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

from . import prompts
from .client import PushError
from .imaging import ImageError
from .lane import BACKFILL, LIVE
from .llm import LLMError, parse_json_object

if TYPE_CHECKING:
    from .app import App

log = logging.getLogger(__name__)

TOO_LATE = "skipped: too late"


@dataclass
class MinuteJob:
    session_id: str
    n: int
    text: str
    live: bool                 # announced by `minute_closed` just now; False for a minute found at (re)connect
    received: float            # time.monotonic() when this machine learned of the minute
    language: str | None = None    # the language most of the minute was spoken in, if the event says so


class _TooLate(Exception):
    pass


def repair_minute(raw, text: str, caption: bool = False) -> dict:
    """The model's answer as {"scene", "caption", "notes"}, whatever shape it came in.

    Missing or odd parts are replaced (caption from the minute's first words, no notes), long
    ones are cut. Only a missing scene cannot be repaired: without it there is no picture.
    """
    data = parse_json_object(raw)
    scene = prompts.one_line(data.get("scene"), prompts.MAX_LONG_SCENE_CHARS if caption else prompts.MAX_SCENE_CHARS)
    if not scene:
        raise LLMError("answer has no scene")
    caption = prompts.one_line(data.get("caption"), prompts.MAX_CAPTION_CHARS).strip("\"'“”„«» ").rstrip(".")
    notes = data.get("notes")
    if isinstance(notes, str):
        notes = notes.splitlines()
    if not isinstance(notes, list):
        notes = []
    notes = [prompts.one_line(x, prompts.MAX_NOTE_CHARS).lstrip("-–•* ") for x in notes
             if isinstance(x, (str, int, float))]
    return {"scene": scene, "caption": caption or prompts.short_caption(text),
            "notes": [x for x in notes if x][:prompts.MAX_NOTES]}


async def report_failed(app: "App", session_id: str, n: int, detail: str) -> bool:
    """Tell the transcription service that no picture will come for this minute."""
    try:
        await app.spark1.image_status(session_id, n, "failed", detail)
        return True
    except PushError as e:
        log.warning("minute %d: could not report the failure (%s)", n, e)
        return False


async def report_skipped(app: "App", session_id: str, n: int, detail: str) -> bool:
    """Tell the transcription service that this minute gets no picture because too little was said."""
    try:
        await app.spark1.image_status(session_id, n, "skipped", detail)
        return True
    except PushError as e:                           # also a transcription service from before it knew "skipped"
        log.info("minute %d: could not report that it has no picture (%s)", n, e)
        return False


async def run_minute(app: "App", job: MinuteJob) -> None:
    cfg, sid, n = app.cfg.minutes, job.session_id, job.n
    t0 = time.monotonic()
    words = len(job.text.split())
    rec: dict = {"type": "minute", "session_id": sid, "n": n, "kind": "live" if job.live else "backfill",
                 "words": words}

    def finish(status: str, detail: str | None = None, **extra) -> None:
        app.jobs.record({**rec, "status": status, "detail": detail, "total_s": round(time.monotonic() - t0, 2),
                         **extra})
        level = logging.INFO if status in ("done", "skipped") else logging.WARNING
        log.log(level, "minute %d (%s): %s%s", n, rec["kind"], status, f" ({detail})" if detail else "")

    def check_deadline() -> None:
        # measured on this machine's clock from the moment the event arrived: the two machines' clocks may differ.
        # Once the talk has stopped no newer minute is waiting, and the last picture queues behind the
        # summaries: late is then better than never.
        stopped = bool((app.sessions.get(sid) or {}).get("stopped_wall"))
        if job.live and not stopped and time.monotonic() - job.received > cfg.deadline_s:
            raise _TooLate

    if words < cfg.min_words:
        finish("skipped", f"{words} words")          # the tile stays neutral; the operator sees why
        await report_skipped(app, sid, n, f"{words} words")
        return

    priority, order = (LIVE, -n) if job.live else (BACKFILL, n)
    phase = "start"
    try:
        check_deadline()
        await app.spark1.image_status(sid, n, "rendering")

        phase = "prompt"
        session = app.sessions.get(sid) or {}
        long = cfg.scene_words > 0                   # the image model wants a full scene caption (FLUX 3)
        async with app.lane.slot(priority, f"minute {n}: prompt", order):
            check_deadline()
            # Everything that can change while the job waits is read now, when it is its turn: the
            # style the operator has selected (many minutes can be queued after a reconnect), and
            # what the minutes before it produced.
            style = app.programme.style_for(session.get("talk"), app.style)
            rec["style"] = app.style
            previous = [(m, app.jobs.notes(sid, m)) for m in (n - 2, n - 1) if m >= 0]
            drawn = [(m, (app.jobs.minute(sid, m) or {}).get("scene") or "") for m in range(max(0, n - 4), n)]
            messages = prompts.minute_messages(session.get("title") or "", n, job.text, previous, style,
                                               cfg.scene_words, job.language, [d for d in drawn if d[1]])
            t = time.monotonic()
            raw = await app.llm.complete_json(messages, prompts.MINUTE_SCHEMA, name="minute", tag=f"minute {n}",
                                              max_tokens=cfg.max_tokens)
            rec["prompt_s"] = app.last["prompt_s"] = round(time.monotonic() - t, 2)
        out = repair_minute(raw, job.text, long)
        programme = app.programme
        prompt = prompts.image_prompt(style, out["scene"],
                                      prompts.name_terms(programme.speaker_names(), programme.name), long)
        seed = prompts.seed_for(sid, n)
        rec.update(scene=out["scene"], caption=out["caption"], notes=out["notes"], prompt=prompt, seed=seed)

        phase = "picture"
        async with app.lane.slot(priority, f"minute {n}: picture", order):
            check_deadline()
            picture = await app.imager.generate(prompt, seed)
            rec["image_s"] = app.last["image_s"] = picture.gen_s
            rec["model"] = picture.model

        phase = "push"
        await app.spark1.post_image(sid, n, picture.png, prompt=prompt, model=picture.model, seed=seed,
                                    gen_s=picture.gen_s, caption=out["caption"])
        finish("done")
    except asyncio.CancelledError:
        raise                                        # shutting down: no record, so it is redone after the restart
    except _TooLate:
        finish("failed", TOO_LATE, reported=await report_failed(app, sid, n, TOO_LATE))
    except PushError as e:
        if e.retry_later:
            finish("undelivered", str(e)[:200])      # taken on again at the next (re)connect
        else:
            finish("failed", f"{phase}: {e}"[:200],
                   reported=await report_failed(app, sid, n, "refused by the receiver"))
    except Exception as e:
        detail = f"{phase}: {e or type(e).__name__}"[:200]
        if not isinstance(e, (LLMError, ImageError)):
            log.exception("minute %d: unexpected error", n)
        finish("failed", detail, reported=await report_failed(app, sid, n, detail))
