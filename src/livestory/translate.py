"""The live transcript in the language of the audience.

The transcription service already writes every finished segment in the other language as well, with
the model that recognised it, from the sound. That is quick and rough: a rarer word or a name
comes out wrong ("Zacke" as "snail"). Here the same segment is translated
from its finished text by a language model, with what was said before it as context, and delivered
to the transcription service, which hands it to the pages. Measured with the writer
model (Gemma 4 26B): 0.3 to 1.3 s per segment, median 0.6 s. The pages show this translation when it
comes in time, and the other one when it does not.

* Only what the audience display is set to show is translated (`config.display_language`): nothing
  while it shows the talk as spoken, and nothing that was spoken in that language anyway.
* One segment after the other, in the order spoken: each is context for the next. A segment that has
  waited longer than `max_age_s` is not translated any more (the pages have long shown the other
  translation); it still joins the context.
* Not through the lane. A picture description holds the lane for a quarter of a minute; the model
  servers take several requests at once, and the writer model has nothing else to do during a talk.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from collections import deque
from dataclasses import dataclass

from .client import PushError
from .llm import LLMError

log = logging.getLogger(__name__)

LANGUAGE_NAMES = {"de": "German", "en": "English"}
SEGMENT_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,80}$")
MAX_SOURCE_CHARS = 1500            # a segment is at most 20 s of speech; more than this is not one
MAX_SESSIONS = 4                   # whose context is kept

SYSTEM = (
    "You are the interpreter of a live talk. The talk is in {source}; the audience reads it in {target}, "
    "piece by piece, as subtitles. You get what was said so far and the next piece of the transcript. "
    "Translate that piece, and only it, into natural {target}. It may be a part of a sentence: then "
    "translate that part so that it continues what came before. The transcript is made by speech "
    "recognition and can contain a misheard word: translate what the speaker evidently said. Keep names, "
    "numbers and technical terms exact. Add nothing, leave nothing out, explain nothing. Answer with the "
    "translation alone.")


@dataclass
class Piece:
    session_id: str
    segment_id: str
    language: str                  # the language it was spoken in
    target: str                    # the language it is wanted in
    text: str
    fallback: str                  # the translation the transcription service made itself, if any
    at: float                      # time.monotonic() when it arrived


def messages(piece: Piece, history) -> list[dict]:
    said = "\n".join(f"{source}\n  -> {target}" if target else source for source, target in history) or "(nothing yet)"
    system = SYSTEM.format(source=LANGUAGE_NAMES[piece.language], target=LANGUAGE_NAMES[piece.target])
    return [{"role": "system", "content": system},
            {"role": "user", "content": f"Said so far, with its translation:\n{said}\n\nNext piece:\n{piece.text}"}]


def clean(answer: str, source: str) -> str:
    """The translation out of the model's answer: one line, without a label or quotation marks the model
    put around it. "" if what is left cannot be a translation of `source`."""
    text = " ".join(str(answer).split())
    text = re.sub(r"^(?:translation|übersetzung)\s*:\s*", "", text, flags=re.IGNORECASE)
    pairs = {'"': '"', "“": "”", "„": "“", "«": "»", "'": "'"}
    if len(text) > 1 and pairs.get(text[0]) == text[-1] and source.strip()[:1] not in pairs:
        text = text[1:-1].strip()
    if not text or len(text) > 3 * len(source) + 60:
        return ""                                  # nothing, or far more than was said: not a translation of it
    return text


class Translator:
    def __init__(self, app):
        self.app = app
        self.cfg = app.cfg.translate
        self.target = ""                           # what the audience display is set to: "", "de" or "en"
        self.queue: asyncio.Queue[Piece] = asyncio.Queue(maxsize=100)
        self.history: dict[str, deque] = {}        # session id -> the last pieces as (text, translation)
        self.done = self.skipped = self.failed = 0
        self.last_s: float | None = None           # how long the latest one took, from its arrival to its delivery
        self._failing = False

    @property
    def model(self):
        """The writer model when there is one: it is idle during a talk. Else the one of [llm]."""
        return self.app.writer if self.app.writer is not None else self.app.llm

    def offer(self, ev: dict) -> bool:
        """A `final` event of the transcription service. True if the segment was taken on."""
        if not self.cfg.enabled or self.target not in LANGUAGE_NAMES:
            return False
        sid, seg, language, text = ev.get("session_id"), ev.get("id"), ev.get("language"), ev.get("text")
        if not all(isinstance(x, str) for x in (sid, seg, language, text)) or not SEGMENT_ID.match(seg) \
                or not SEGMENT_ID.match(sid) or language not in LANGUAGE_NAMES or language == self.target \
                or not text.strip() or len(text) > MAX_SOURCE_CHARS:
            return False
        own = ev.get("translation") if isinstance(ev.get("translation"), dict) else {}
        fallback = own.get(self.target) if isinstance(own.get(self.target), str) else ""
        try:
            self.queue.put_nowait(Piece(sid, seg, language, self.target, " ".join(text.split()), fallback, time.monotonic()))
        except asyncio.QueueFull:                  # minutes behind: the pages show the other translation
            self.skipped += 1
            return False
        return True

    async def run(self) -> None:
        while True:
            piece = await self.queue.get()
            try:
                await self.one(piece)
            except asyncio.CancelledError:
                raise
            except Exception:                      # one segment must not end the translation of the talk
                log.exception("translation of %s failed", piece.segment_id)
            finally:
                self.queue.task_done()

    def _context(self, session_id: str) -> deque:
        if session_id not in self.history:
            while len(self.history) >= MAX_SESSIONS:
                del self.history[next(iter(self.history))]
            self.history[session_id] = deque(maxlen=max(0, self.cfg.context))
        return self.history[session_id]

    def _trouble(self, piece: Piece, why: str) -> None:
        self.failed += 1
        if not self._failing:                      # once per outage, not once per sentence
            log.warning("translation of %s into %s: %s; further failures are not logged", piece.segment_id,
                        piece.target, why)
        self._failing = True

    async def one(self, piece: Piece) -> str | None:
        """Translate one piece and deliver it. Returns the translation, or None if there is none."""
        history = self._context(piece.session_id)
        if time.monotonic() - piece.at > self.cfg.max_age_s:
            history.append((piece.text, piece.fallback))
            self.skipped += 1
            return None
        try:
            answer = await self.model.complete(messages(piece, history), max_tokens=self.cfg.max_tokens,
                                               temperature=self.cfg.temperature, timeout_s=self.cfg.timeout_s,
                                               tag=f"translate {piece.segment_id}")
        except LLMError as e:
            history.append((piece.text, piece.fallback))
            self._trouble(piece, str(e))
            return None
        text = clean(answer, piece.text)
        history.append((piece.text, text or piece.fallback))
        if not text:
            self._trouble(piece, "the answer is not a translation")
            return None
        try:
            await self.app.spark1.post_translation(piece.session_id, piece.segment_id, piece.target, text,
                                                   getattr(self.model, "model", "") or "")
        except PushError as e:
            self._trouble(piece, f"could not be delivered ({e})")
            return None
        if self._failing:
            log.info("translations get through again")
        self._failing = False
        self.done += 1
        self.last_s = round(time.monotonic() - piece.at, 2)
        return text
