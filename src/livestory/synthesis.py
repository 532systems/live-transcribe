"""The synthesis: one slide across the talks of an event, three bullets per talk and what follows when the
talks are taken together. It is shown as the AI's own take, so its material is the talks and nothing else;
what it adds is a conclusion, and that is kept apart from the material and marked as its own.

The guards, the first two without a model:

  1. Each talk is first reduced to claims, each with a quote. `ground` looks every quote up in the
     transcript and throws away the claims whose quote is not there.
  2. Everything after that is written from the claims only, and every line names the claims it rests
     on. A line is kept only if its sources exist; a talk's bullet cites that talk alone, a synthesis
     point one claim from each of two talks.
  3. Every bullet, and the grounds of every synthesis point (what its two claims say), is judged against
     its sources, one call per line (`check_lines`). What is rejected is written again once, told which
     of its words were not covered, and judged again; rejected twice, it is dropped.
  4. The conclusion of a synthesis point is judged against its grounds alone: does it follow, or does it
     need a further fact, tie the two talks together in a way nobody said, or only repeat
     (`follows_verdict`)? One that does not follow is dropped, not rewritten: there are others.

Nothing reaches the result without a verdict in its favour. Among the points that passed, a jury of the
models chooses which are shown; the next ones are kept as a reserve.

`make_synthesis` runs the calls and needs nothing but a language model (or two), so that the prompts
can be tried on transcripts without the service around them. `run_synthesis` is the job: it fetches the
talks, delivers the slide and has it read out (`run_synthesis_narration`).
"""
from __future__ import annotations

import asyncio
import logging
import random
import re
import time
from collections import Counter
from dataclasses import dataclass, field
from itertools import zip_longest
from typing import TYPE_CHECKING, Awaitable, Callable

from . import prompts
from .client import PushError
from .llm import LLMError, parse_json_object

if TYPE_CHECKING:
    from .app import App

log = logging.getLogger(__name__)

SHINGLE = 4                    # a quote is looked up by its runs of this many words
MIN_QUOTE_WORDS = 5
QUOTE_OVERLAP = 0.75           # this share of a quote's runs has to occur in the transcript
HARD_LIMIT = 1.5               # a line longer than its word limit x this does not fit the screen: dropped
MAX_BULLETS, MAX_POINTS = 3, 3
RESERVE_BULLETS = 1            # written and checked beside the three, shown if one of them is dropped
RESERVE_POINTS = 2             # ranked behind the three: one moves up when the operator hides a point
MAX_CANDIDATES = 30            # for the synthesis, from all runs together
ARGUE_TEMPERATURES = (0.4, 0.7, 0.9, 1.0)      # of the runs that look for candidates, so that they do not all find the same
JURY_TEMPERATURES = (0.0, 0.7)
NOTHING = {"nothing", "nichts", "nothing follows", "nichts folgt", "es folgt nichts"}
LANGUAGE_WORDS = 6             # a single line of at least this many words is tested for its language
MAX_HEADLINE_WORDS = 14
LETTERS = "ABCDEFGHJK"
_LINE_PREFIX = re.compile(r"^\[(\d+):(\d\d)\]\s+[^:]{0,80}:\s")


@dataclass
class Options:
    language: str = "de"                       # the language the slide is written in
    translations: tuple[str, ...] = ("en",)    # further versions, translated line by line from the first
    claims: tuple[int, int] = (8, 12)          # per talk
    bullet_words: int = 16
    grounds_words: int = 24                    # of a synthesis point: what its two claims say
    point_words: int = 16                      # of a synthesis point: what the AI concludes from that
    swiss_spelling: bool = True                # German without ß, as the transcripts are written
    min_words: int = 120                       # a talk with fewer spoken words cannot be part of a synthesis
    max_transcript_chars: int = 60000
    argue_runs: int = 3                        # candidates for the synthesis are looked for this many times at once
    #                                            (by the reading model) and pooled
    jurors: int = 4                            # ballots on which of the points that passed are shown
    timeout_s: float = 300.0                   # per call that reads a talk or writes the slide
    line_timeout_s: float = 60.0               # per call about one line
    parallel: int = 4                          # calls about single lines that run at the same time
    digest_tokens: int = 2400
    argue_tokens: int = 2000
    slide_tokens: int = 1500
    check_tokens: int = 220
    follows_tokens: int = 220
    jury_tokens: int = 80
    repair_tokens: int = 200
    translate_tokens: int = 2400


@dataclass
class Talk:
    letter: str
    session_id: str
    title: str
    speakers: list[str]
    lines: list[str]                           # "[mm:ss] Speaker: text"
    words: int = 0
    claims: list[dict] = field(default_factory=list)


# ---------------------------------------------------------------------------------- guard 1: quotes
def tokens(text: str) -> list[str]:
    """Words for comparing a quote with a transcript: lower case, ß as ss, no punctuation."""
    return re.findall(r"[^\W_]+", str(text).lower().replace("ß", "ss"))


def _shingles(words: list[str]) -> set[tuple]:
    return {tuple(words[i:i + SHINGLE]) for i in range(len(words) - SHINGLE + 1)}


def ground(raw_claims: list, lines: list[str]) -> tuple[list[dict], list[dict]]:
    """Look every quote up in the transcript. Returns (kept, dropped): the kept claims carry "time", the
    [mm:ss] of the line their quote is from, and "exact" (found word for word); the dropped ones "reason"."""
    per_line, times = [], []
    for line in lines:
        m = _LINE_PREFIX.match(line)
        times.append(f"{m.group(1)}:{m.group(2)}" if m else "")
        per_line.append(tokens(line[m.end():] if m else line))
    everything = [w for words in per_line for w in words]
    joined = " " + " ".join(everything) + " "
    known = _shingles(everything)
    line_shingles = [_shingles(words) for words in per_line]
    kept, dropped, seen = [], [], set()
    for c in raw_claims if isinstance(raw_claims, list) else []:
        statement = prompts.one_line(c.get("statement") if isinstance(c, dict) else None, 400)
        quote = " ".join(str(c.get("quote") or "").split())[:600] if isinstance(c, dict) else ""
        q = tokens(quote)
        reason = None
        if not statement:
            reason = "no statement"
        elif len(q) < MIN_QUOTE_WORDS:
            reason = "quote too short to look up"
        elif tuple(q) in seen:
            reason = "the same quote as an earlier claim"
        if reason is None:
            exact = " " + " ".join(q) + " " in joined
            runs = _shingles(q)
            overlap = len(runs & known) / len(runs) if runs else 0.0
            if not exact and overlap < QUOTE_OVERLAP:
                reason = f"quote is not in the transcript ({overlap:.0%} of it found)"
        if reason:
            dropped.append({"statement": statement, "quote": quote, "reason": reason})
            continue
        seen.add(tuple(q))
        best = max(range(len(per_line)), key=lambda i: len(runs & line_shingles[i]), default=0) if per_line else 0
        kept.append({"statement": statement, "quote": quote, "time": times[best] if times else "", "exact": exact})
    return kept, dropped


# ---------------------------------------------------------------------------------- guard 2: sources
def _ids(value) -> list[str]:
    """Claim ids as the model wrote them ("[A3]", "a3", "A3, B1") in a clean, de-duplicated list."""
    found = re.findall(r"[A-Za-z]\d{1,2}", " ".join(str(v) for v in value) if isinstance(value, list) else str(value or ""))
    return list(dict.fromkeys(x.upper() for x in found))


def _words(text: str) -> int:
    return len(text.split())


def spelled(text: str, opts: Options) -> str:
    """The text as the screen shows it: one line, and in German without ß if the transcripts are written so
    (the model writes ß whatever it is told, and the audience reads ss everywhere else)."""
    text = prompts.one_line(text, 400)
    return text.replace("ß", "ss").replace("ẞ", "SS") if opts.swiss_spelling and opts.language == "de" else text


def _item(entry, claims: set[str], limit: int, allowed: Callable[[list[str]], bool], where: str,
          problems: list[str], opts: Options) -> dict | None:
    """One line of the model's answer as {"text", "sources"}, or None with the reason added to `problems`."""
    text = spelled(entry.get("text") if isinstance(entry, dict) else None, opts)
    sources = [s for s in _ids(entry.get("sources") if isinstance(entry, dict) else None) if s in claims]
    if not text:
        return None
    if _words(text) > round(limit * HARD_LIMIT):
        problems.append(f"{where}: {_words(text)} words, the limit is {limit}")
        return None
    if not sources or not allowed(sources):
        problems.append(f"{where}: sources {sources or 'missing'} do not fit")
        return None
    return {"text": text, "sources": sources}


def _across(talks: list[Talk]) -> Callable[[list[str]], bool]:
    """A connection cites at least two talks (if there are two)."""
    return (lambda sources: len({s[0] for s in sources}) >= 2) if len(talks) > 1 else (lambda sources: True)


def candidates(raw, talks: list[Talk], opts: Options) -> tuple[list[dict], list[str]]:
    """The candidates for the synthesis that a model wrote, as {"move", "grounds", "text", "sources"}, and
    what was wrong with the others. Kept: grounds and a conclusion that fit the slide, resting on one
    existing claim from each of two talks."""
    data = parse_json_object(raw)
    claims = {c["id"] for t in talks for c in t.claims}
    problems: list[str] = []
    out: list[dict] = []
    for entry in data.get("candidates") if isinstance(data.get("candidates"), list) else []:
        if not isinstance(entry, dict):
            continue
        grounds, text = spelled(entry.get("given"), opts), spelled(entry.get("so"), opts)
        sources = [s for s in _ids([entry.get("first"), entry.get("second")]) if s in claims]
        if not grounds or not text or text.strip(' ."\'').lower() in NOTHING:
            continue                               # the model found nothing to conclude from this pair, and said so
        if len(sources) != 2 or not _across(talks)(sources):
            problems.append(f"candidate: sources {sources or 'missing'} are not one claim from each of two talks")
        elif _words(grounds) > round(opts.grounds_words * HARD_LIMIT) or _words(text) > round(opts.point_words * HARD_LIMIT):
            problems.append(f"candidate: {_words(grounds)} and {_words(text)} words, the limits are "
                            f"{opts.grounds_words} and {opts.point_words}")
        else:
            out.append({"move": entry.get("move") if entry.get("move") in prompts.MOVES else "", "grounds": grounds,
                        "text": text, "sources": sources})
    return out, problems


def repair_slide(raw, talks: list[Talk], opts: Options) -> tuple[dict, list[str]]:
    """The model's answer as a slide with its bullets (no headline and no synthesis yet), and what was
    wrong with it (for the log). Raises LLMError if a talk is left without a bullet."""
    data = parse_json_object(raw)
    claims = {c["id"] for t in talks for c in t.claims}
    problems: list[str] = []
    entries = [e for e in data.get("talks") or [] if isinstance(e, dict)] if isinstance(data.get("talks"), list) else []
    by_letter = {str(e.get("talk") or "").strip().upper()[:1]: e for e in entries}
    out_talks = []
    for i, talk in enumerate(talks):
        entry = by_letter.get(talk.letter) or (entries[i] if i < len(entries) and len(by_letter) < len(talks) else {})
        bullets = []
        for b in entry.get("bullets") if isinstance(entry.get("bullets"), list) else []:
            kept = _item(b, claims, opts.bullet_words, lambda sources, letter=talk.letter: all(s[0] == letter for s in sources),
                         f"talk {talk.letter} bullet", problems, opts)
            if kept and len(bullets) < MAX_BULLETS + RESERVE_BULLETS:
                bullets.append({"id": f"{talk.letter}-{len(bullets) + 1}", **kept})
        if not bullets:
            raise LLMError(f"no usable bullet for talk {talk.letter}" + (f" ({problems[-1]})" if problems else ""))
        out_talks.append({"talk": talk.letter, "bullets": bullets})
    return {"headline": "", "talks": out_talks, "synthesis": []}, problems     # both are added later


def slide_lines(slide: dict) -> list[dict]:
    """Every line of the slide, as {"id", "kind", "text", "sources"}. A synthesis point is two lines: its
    grounds ("S-1G") and its conclusion ("S-1"). The headline is the question the whole slide answers, so
    it rests on the sources of all its lines."""
    bullets = [{"id": b["id"], "kind": "bullet", "text": b["text"], "sources": b["sources"]}
               for t in slide["talks"] for b in t["bullets"]]
    points = [line for p in slide["synthesis"] for line in (
        {"id": p["id"] + "G", "kind": "grounds", "text": p["grounds"], "sources": p["sources"]},
        {"id": p["id"], "kind": "synthesis", "text": p["text"], "sources": p["sources"]})]
    lines = bullets + points
    if slide.get("headline"):
        lines.append({"id": "H", "kind": "headline", "text": slide["headline"],
                      "sources": list(dict.fromkeys(s for x in lines for s in x["sources"]))})
    return lines


def shown(slide: dict) -> dict:
    """The slide as it is delivered: of each talk the first three bullets that are left (the reserve moves
    up where one was dropped). The synthesis keeps its reserve: the screen shows the first three points
    that the operator has not hidden."""
    return {**slide, "talks": [{**t, "bullets": t["bullets"][:MAX_BULLETS]} for t in slide["talks"]]}


def without(slide: dict, rejected: set[str]) -> dict:
    """The slide without the lines that were rejected for good. A synthesis point goes with either of its
    two lines. A slide may lose its headline and even its synthesis; raises LLMError if a talk is left
    without a bullet."""
    talks = [{"talk": t["talk"], "bullets": [b for b in t["bullets"] if b["id"] not in rejected]} for t in slide["talks"]]
    empty = [t["talk"] for t in talks if not t["bullets"]]
    if empty:
        raise LLMError(f"the check accepted no bullet of talk {', '.join(empty)}")
    return {**slide, "headline": "" if "H" in rejected else slide.get("headline", ""), "talks": talks,
            "synthesis": [p for p in slide["synthesis"] if p["id"] not in rejected and p["id"] + "G" not in rejected]}


def with_texts(slide: dict, texts: dict[str, str]) -> dict:
    """The slide with the text of some lines replaced (line id -> text); ids and sources stay."""
    return {**slide, "headline": texts.get("H", slide.get("headline", "")),
            "talks": [{"talk": t["talk"], "bullets": [{**b, "text": texts.get(b["id"], b["text"])} for b in t["bullets"]]}
                      for t in slide["talks"]],
            "synthesis": [{**p, "text": texts.get(p["id"], p["text"]), "grounds": texts.get(p["id"] + "G", p["grounds"])}
                          for p in slide["synthesis"]]}


_LABEL = re.compile(r"^Line\s+\S+:\s*")           # the label of the prompt, repeated in front of an answer


def _translation(text) -> str:
    return _LABEL.sub("", prompts.one_line(text, 400))


def translated(slide: dict, raw) -> dict:
    """The slide with its texts replaced by the translation. Raises LLMError if a line is missing: a slide
    half in one language is of no use."""
    data = parse_json_object(raw)
    given = {str(x.get("line") or "").strip().upper(): _translation(x.get("text"))
             for x in data.get("lines") if isinstance(x, dict)} if isinstance(data.get("lines"), list) else {}
    ids = [line["id"] for line in slide_lines(slide)]
    missing = [i for i in ids if not given.get(i.upper())]
    if missing:
        raise LLMError(f"translation lacks {', '.join(missing)}")
    return with_texts(slide, {i: given[i.upper()] for i in ids})


_COMMON = {"de": set("der die das und ist nicht ein eine einen mit auf für von zu den dem des sich auch wie bei wird werden "
                     "sind kann können dass durch oder nur wenn als aber noch nach über zur zum einer eines im am es sie wir".split()),
           "en": set("the and of is to that with for are on be as by can this it its from or not which their both while "
                     "without but at than what how they when into more only".split())}


def looks_like(language: str, texts: list[str], least: int = 12) -> bool:
    """A rough test that `texts` are in `language`, by its commonest words; True when it cannot tell
    (fewer than `least` words, or none of the commonest of any language)."""
    words = tokens(" ".join(texts))
    if language not in _COMMON or len(words) < least:
        return True
    count = {name: sum(w in common for w in words) for name, common in _COMMON.items()}
    return count[language] >= max(v for name, v in count.items() if name != language)


def line_limit(kind: str, opts: Options) -> int:
    return {"synthesis": opts.point_words, "grounds": opts.grounds_words, "headline": 10}.get(kind, opts.bullet_words)


# ---------------------------------------------------------------------------------- the calls
UNFOUNDED = "The conclusion does not follow from its grounds: "
# Words that point at the talks and carry nothing of their own. The check is told so, and still names
# them as "not covered" now and then ("Beide betonen", "In beiden Fällen", a speaker's name), which costs
# good lines: so the rule is also kept here.
_POINTERS = set("""beide beiden beides in im bei beim fall fällen talk talks vortrag vorträge vorträgen thema themen bereich
    bereichen feld feldern seite seiten sprecher sprecherin sprechende sprechenden referent referenten der die das den dem des
    eine einen und oder sagen sprechen spricht beschreiben beschreibt betonen betont nennen nennt zeigen zeigt dass während wo
    andere anderen both the a an of talk talks speaker speakers case cases field fields area areas and or say says describe
    describes stress stresses mention mentions show shows that while where one other""".split())


def points_only(words: str, talks: list[dict] | None) -> bool:
    """True if `words` do nothing but point at the talks: "in both talks", a title, a speaker's name."""
    names = {w for t in talks or [] for w in tokens(" ".join([t.get("letter") or "", t.get("title") or "", *(t.get("speakers") or [])]))}
    found = tokens(words)
    return bool(found) and all(w in _POINTERS or w in names or w.isdigit() for w in found)


def check_verdict(data: dict, talks: list[dict] | None = None) -> dict | None:
    """The check's answer as {"supported", "reason"}; None if the answer holds no verdict. `talks`: as for
    check_messages."""
    if not isinstance(data.get("supported"), bool):
        return None
    words = prompts.one_line(data.get("uncovered"), 300)
    pointing = points_only(words, talks)
    if words and not pointing:                     # the words it could not find are the verdict: a "true" beside them is a slip of the model
        return {"supported": False, "reason": words}
    return {"supported": data["supported"] or pointing, "reason": ""}


def follows_verdict(data: dict) -> dict | None:
    """The answer about a conclusion as {"supported", "reason"}; None if it holds no verdict. The fields the
    model fills in before its verdict count as well: a fact it names as missing, or words it names as making
    one talk's thing bear on the other's, turn the conclusion down whatever the verdict says after them."""
    verdict = data.get("verdict")
    if verdict not in prompts.FOLLOWS_VERDICTS:
        return None
    missing, across = prompts.one_line(data.get("missing"), 200), prompts.one_line(data.get("across"), 200)
    if not prompts.one_line(data.get("new"), 200) or verdict == "repeats":
        return {"supported": False, "reason": "The conclusion only says again what its grounds say."}
    if data.get("same") is not True or not prompts.one_line(data.get("second"), 200) or verdict == "beside":
        return {"supported": False, "reason": "The conclusion only places two statements side by side: it says nothing about both."}
    if across or verdict == "acts across":
        return {"supported": False, "reason": UNFOUNDED + (f"it ties the two talks together ({across})" if across
                                                           else "it ties the two talks together")}
    if missing or verdict == "needs more":
        return {"supported": False, "reason": UNFOUNDED + (f"it needs more ({missing})" if missing else "it needs more")}
    return {"supported": True, "reason": ""}


async def check_lines(llm, lines: list[dict], claims: dict[str, dict], opts: Options, gate: asyncio.Semaphore,
                      talks: list[dict] | None = None) -> dict[str, dict]:
    """Guard 3: line id -> {"supported", "reason"}, and "language": True where the line was turned down
    for its language, which needs no model. A line the model gave no usable verdict on, in two attempts,
    counts as not supported. `talks`: {"letter", "title", "speakers"} each, the names a line may use."""
    name = prompts.LANGUAGE_NAMES.get(opts.language, opts.language)

    async def one(line: dict) -> dict:
        if not looks_like(opts.language, [line["text"]], LANGUAGE_WORDS):
            return {"supported": False, "language": True,
                    "reason": f"The line is not written in {name}. Say the same in {name}."}
        problem = ""
        for _ in (1, 2):
            try:
                async with gate:
                    raw = await llm.complete_json(prompts.check_messages(line, claims, talks), prompts.CHECK_SCHEMA,
                                                  name="check", tag=f"check {line['id']}", max_tokens=opts.check_tokens,
                                                  thinking=False, temperature=0.0, timeout_s=opts.line_timeout_s)
                verdict = check_verdict(parse_json_object(raw), talks)
                if verdict is not None:
                    return verdict
                problem = "no verdict in the answer"
            except LLMError as e:
                problem = str(e)
        return {"supported": False, "reason": f"the check gave no verdict ({problem})"}

    return dict(zip((line["id"] for line in lines), await asyncio.gather(*(one(line) for line in lines))))


async def make_synthesis(llm, talks: list[Talk], opts: Options | None = None,
                         step: Callable[[str], Awaitable[None]] | None = None, writer=None) -> dict:
    """Digest, write, conclude, check, choose, translate. `talks` come with letter, title, speakers and
    transcript lines; their claims are filled in here. `step(name)` is told what is being worked on. Raises
    LLMError when no slide that passes the guards can be made.

    Two models can share the work: `llm` reads the talks (the claims with their quotes), looks for what
    follows from them and judges every line and every conclusion; `writer` writes the bullets and the
    headline, rewrites what was rejected and translates. Both sit on the jury. Without a `writer`, `llm`
    does everything.

    Returns {"language", "versions": {language: slide}, "claims": {id: claim}, "links", "dropped",
    "rejected", "timings", "notes", "talks"}. A slide is {"headline", "talks": [{"talk", "bullets"}],
    "synthesis"}; a bullet is {"id", "text", "sources"}, a synthesis point {"id", "text", "grounds",
    "sources", "move"}: "grounds" says what its two claims say, "text" what the AI concludes. The points
    are in the jury's order: the first three are the slide, up to two more are a reserve. The synthesis
    is empty if no candidate passed. "links": every candidate that passed both checks, in that order,
    with its "score". "dropped": claims whose quote was not found. "rejected": lines and candidates
    ("L-n") that a check did not accept, with what became of them."""
    opts = opts or Options()
    writer = writer or llm
    name = prompts.LANGUAGE_NAMES.get(opts.language, opts.language)
    gate = asyncio.Semaphore(max(1, opts.parallel))
    timings: dict[str, float] = {}
    started = time.monotonic()
    notes: list[str] = []
    dropped: list[dict] = []
    history: list[dict] = []
    passed: set[tuple] = set()                     # (kind, text, sources) the check accepted: the verdict stands, a second
    #                                                call about the same words can only differ by chance

    async def say(what: str) -> None:
        if step is not None:
            await step(what)

    async def timed(key: str, coro):
        t = time.monotonic()
        try:
            return await coro
        finally:
            timings[key] = round(timings.get(key, 0.0) + time.monotonic() - t, 2)

    async def twice(call: Callable[[str], Awaitable], what: str):
        """`call(again)` with one more attempt, told what was wrong, if the answer cannot be used or is
        not in the language of the slide. `call` returns (result, texts to test the language on)."""
        again = ""
        for attempt in (1, 2):
            try:
                result, texts = await call(again)
            except LLMError as e:
                if attempt == 2:
                    raise
                notes.append(f"{what}, first attempt: {e}")
                again = f"Your last answer could not be used: {e}. Follow the instructions exactly."
                continue
            if looks_like(opts.language, texts):
                return result
            notes.append(f"{what}, attempt {attempt}: not written in {name}")
            again = f"Your last answer was not written in {name}. Every text has to be in {name}."
        raise LLMError(f"{what} was not written in {name}")

    async def verify(lines: list[dict]) -> tuple[dict[str, str], set[str]]:
        """Guard 3 for `lines`: check, write the rejected ones again once, check those again. Returns the
        texts that changed (line id -> text) and the ids of the lines that are dropped."""
        def key(line: dict) -> tuple:
            return line["kind"], line["text"], tuple(line["sources"])

        verdicts = await timed("check_s", check_lines(llm, [x for x in lines if key(x) not in passed], claims, opts, gate, described))
        verdicts.update({line["id"]: {"supported": True, "reason": ""} for line in lines if key(line) in passed})
        rejected = [line for line in lines if not verdicts[line["id"]]["supported"]]
        passed.update(key(line) for line in lines if verdicts[line["id"]]["supported"])
        if not rejected:
            return {}, set()

        async def repair(line: dict) -> str:
            limit = line_limit(line["kind"], opts)
            try:
                async with gate:
                    verdict = verdicts[line["id"]]
                    raw = await writer.complete_json(
                        prompts.repair_messages(opts.language, line, claims, verdict["reason"], limit, described,
                                                covered=bool(verdict.get("language"))),
                        prompts.REPAIR_SCHEMA, name="repair", tag=f"repair {line['id']}", max_tokens=opts.repair_tokens,
                        thinking=False, timeout_s=opts.line_timeout_s)
                text = spelled(parse_json_object(raw).get("text"), opts)
            except LLMError as e:
                notes.append(f"repair of {line['id']}: {e}")
                return ""
            fits = text and _words(text) <= round(limit * HARD_LIMIT) and looks_like(opts.language, [text], LANGUAGE_WORDS)
            return text if fits and text != line["text"] else ""

        rewritten = await timed("repair_s", asyncio.gather(*(repair(line) for line in rejected)))
        again = [{**line, "text": text} for line, text in zip(rejected, rewritten) if text]
        second = await timed("check_s", check_lines(llm, again, claims, opts, gate, described)) if again else {}
        accepted = {line["id"]: line["text"] for line in again if second[line["id"]]["supported"]}
        passed.update(key(line) for line in again if line["id"] in accepted)
        for line, text in zip(rejected, rewritten):
            history.append({"id": line["id"], "kind": line["kind"], "text": line["text"], "sources": line["sources"],
                            "reason": verdicts[line["id"]]["reason"], "rewritten": text or None,
                            "kept": line["id"] in accepted,
                            "second_reason": second[line["id"]]["reason"] if line["id"] in second else None})
        return accepted, {line["id"] for line in rejected} - set(accepted)

    # ---- 1. what each talk said, with quotes that are looked up
    await say("reading the talks")

    async def digest(talk: Talk) -> None:
        messages = prompts.digest_messages(talk.title, talk.speakers, talk.lines, opts.max_transcript_chars,
                                           *opts.claims, language=opts.language)
        for attempt in (1, 2):
            raw = await llm.complete_json(messages, prompts.DIGEST_SCHEMA, name="digest",
                                          tag=f"digest {talk.letter}" + (" again" if attempt == 2 else ""),
                                          max_tokens=opts.digest_tokens, thinking=False, timeout_s=opts.timeout_s)
            kept, lost = ground(parse_json_object(raw).get("claims"), talk.lines)
            # a talk held in another language: the statements still have to be in the slide's, since the
            # lines are written from them and the operator reads them as the sources
            if attempt == 2 or looks_like(opts.language, [c["statement"] for c in kept]):
                break
            notes.append(f"talk {talk.letter}: the claims were not written in {name}, asked again")
            messages[-1]["content"] += (f"\n\nYour last answer had its statements in another language. Every \"statement\" "
                                        f"has to be written in {name}; every \"quote\" stays word for word as the transcript has it.")
        talk.claims = [{"id": f"{talk.letter}{i + 1}", **c, "statement": spelled(c["statement"], opts)}
                       for i, c in enumerate(kept[:opts.claims[1] + 2])]
        dropped.extend({"talk": talk.letter, **c} for c in lost)
        if len(talk.claims) < 3:
            raise LLMError(f"talk {talk.letter}: only {len(talk.claims)} claims with a quote that is in the transcript")

    await timed("digest_s", asyncio.gather(*(digest(t) for t in talks)))
    claims = {c["id"]: c for t in talks for c in t.claims}
    described = [{"letter": t.letter, "title": t.title, "speakers": t.speakers, "claims": t.claims} for t in talks]

    # ---- 2. what each talk said: the bullets, from its claims, every line checked
    async def write(again: str):
        raw = await writer.complete_json(
            prompts.synthesis_messages(opts.language, described, opts.bullet_words, again),
            prompts.SYNTHESIS_SCHEMA, name="synthesis", tag="synthesis" + (" again" if again else ""),
            max_tokens=opts.slide_tokens, thinking=False, timeout_s=opts.timeout_s)
        slide, problems = repair_slide(raw, talks, opts)
        notes.extend(problems)
        return slide, [line["text"] for line in slide_lines(slide)]

    async def bullets() -> dict:
        slide = await timed("write_s", twice(write, "the slide"))
        changed, gone = await verify(slide_lines(slide))
        return shown(without(with_texts(slide, changed), gone))

    # ---- 3. what follows when the talks are taken together: candidates, each with its grounds and its
    #         conclusion; the grounds checked like a line, the conclusion against the grounds. The candidates
    #         are the reading model's: measured with Qwen3.8-27B reading and Gemma 4 26B writing,
    #         of the candidates that passed the checks 3 in 4 of the reader's held up when read by a person,
    #         and 1 in 2 of the writer's, which tied the two talks together more freely.
    models = [llm, writer] if writer is not llm else [llm]
    ranked: list[dict] = []

    async def argue(n: int) -> list[dict]:
        model = llm

        async def call(again: str):
            messages = prompts.argue_messages(opts.language, described, opts.grounds_words, opts.point_words)
            if again:
                messages[-1]["content"] += "\n\n" + again
            raw = await model.complete_json(
                messages, prompts.ARGUE_SCHEMA, name="argue", tag=f"argue {n + 1}" + (" again" if again else ""),
                max_tokens=opts.argue_tokens, thinking=False, temperature=ARGUE_TEMPERATURES[n % len(ARGUE_TEMPERATURES)],
                timeout_s=opts.timeout_s)
            found, problems = candidates(raw, talks, opts)
            notes.extend(problems)
            by = str(getattr(model, "model", "") or "")        # which model it came from, for the log
            return [{**x, "by": by} for x in found], [x["grounds"] + " " + x["text"] for x in found]

        try:
            return await twice(call, "the candidates for the synthesis")
        except LLMError as e:                      # another run may have found some
            notes.append(f"candidates for the synthesis, run {n + 1}: {e}")
            return []

    async def follows(x: dict) -> dict:
        if not looks_like(opts.language, [x["text"]], LANGUAGE_WORDS):
            return {"supported": False, "reason": f"The conclusion is not written in {name}."}
        problem = ""
        for _ in (1, 2):
            try:
                async with gate:
                    raw = await llm.complete_json(prompts.follows_messages(x["grounds"], x["text"]), prompts.FOLLOWS_SCHEMA,
                                                  name="follows", tag=f"follows {x['id']}", max_tokens=opts.follows_tokens,
                                                  thinking=False, temperature=0.0, timeout_s=opts.line_timeout_s)
                verdict = follows_verdict(parse_json_object(raw))
                if verdict is not None:
                    return verdict
                problem = "no verdict in the answer"
            except LLMError as e:
                problem = str(e)
        return {"supported": False, "reason": f"the check gave no verdict ({problem})"}

    async def rank(valid: list[dict]) -> list[dict]:
        """`valid` in the order in which they are worth showing: by the ballots of the jury, then by how
        many candidates rest on the same two claims, and only the best of each such pair."""
        score = [0] * len(valid)
        if len(valid) > 1:
            jurors = [(m, t) for t in JURY_TEMPERATURES for m in models][:max(1, opts.jurors)]

            async def ballot(n: int, model, temperature: float) -> list[int]:
                order = list(range(len(valid)))
                random.Random(n).shuffle(order)    # every juror reads them in another order
                try:
                    raw = await model.complete_json(
                        prompts.jury_messages(len(talks), [valid[i] for i in order]), prompts.JURY_SCHEMA, name="jury",
                        tag=f"jury {n + 1}", max_tokens=opts.jury_tokens, thinking=False, temperature=temperature,
                        timeout_s=opts.line_timeout_s)
                    best = parse_json_object(raw).get("best")
                except LLMError as e:
                    notes.append(f"jury, ballot {n + 1}: {e}")
                    return []
                return [order[k - 1] for k in dict.fromkeys(best if isinstance(best, list) else [])
                        if isinstance(k, int) and not isinstance(k, bool) and 1 <= k <= len(order)][:MAX_POINTS]

            for chosen in await asyncio.gather(*(ballot(n, m, t) for n, (m, t) in enumerate(jurors))):
                for place, i in enumerate(chosen):
                    score[i] += MAX_POINTS - place
        pairs = Counter(frozenset(x["sources"]) for x in valid)
        out, taken = [], set()
        for i in sorted(range(len(valid)), key=lambda i: (-score[i], -pairs[frozenset(valid[i]["sources"])], i)):
            pair = frozenset(valid[i]["sources"])
            if pair not in taken:
                taken.add(pair)
                out.append({**valid[i], "score": score[i]})
        return out

    async def points() -> list[dict]:
        if len(talks) < 2:
            return []
        pooled = await timed("argue_s", asyncio.gather(*(argue(n) for n in range(max(1, opts.argue_runs)))))
        found, seen = [], set()
        for of_run in zip_longest(*pooled):        # the first of each run first
            for x in of_run:
                if x and (x["grounds"], x["text"]) not in seen and len(found) < MAX_CANDIDATES:
                    seen.add((x["grounds"], x["text"]))
                    found.append({**x, "id": f"L-{len(found) + 1}"})
        if not found:
            notes.append("no candidate for the synthesis could be used: the slide has the talks only")
            return []
        await say("checking what the synthesis rests on")
        changed, gone = await verify([{"id": x["id"], "kind": "grounds", "text": x["grounds"], "sources": x["sources"]}
                                      for x in found])
        covered = [{**x, "grounds": changed.get(x["id"], x["grounds"])} for x in found if x["id"] not in gone]
        verdicts = await timed("check_s", asyncio.gather(*(follows(x) for x in covered)))
        for x, verdict in zip(covered, verdicts):
            if not verdict["supported"]:
                history.append({"id": x["id"], "kind": "conclusion", "text": x["text"], "grounds": x["grounds"],
                                "sources": x["sources"], "reason": verdict["reason"], "rewritten": None, "kept": False,
                                "second_reason": None})
        valid = [x for x, verdict in zip(covered, verdicts) if verdict["supported"]]
        notes.append(f"synthesis: {len(found)} candidates, {len(covered)} whose grounds are covered by their claims, "
                     f"{len(valid)} whose conclusion follows as well")
        if not valid:
            notes.append("no candidate for the synthesis passed the checks: the slide has the talks only")
            return []
        await say("choosing the points of the synthesis")
        ranked.extend(await timed("jury_s", rank(valid)))
        return [{"id": f"S-{i + 1}", "text": x["text"], "grounds": x["grounds"], "sources": x["sources"], "move": x["move"]}
                for i, x in enumerate(ranked[:MAX_POINTS + RESERVE_POINTS])]

    await say("writing the slide and looking for what follows from the talks")
    both = [asyncio.ensure_future(bullets()), asyncio.ensure_future(points())]
    try:
        slide, found = await asyncio.gather(*both)
    finally:
        for task in both:                          # one failed: the other is not waited for
            task.cancel()
    slide = {**slide, "synthesis": found}

    # ---- 4. the headline, last: a question to which the lines that are shown are the answer
    async def head(again: str):
        on_screen = {**slide, "synthesis": slide["synthesis"][:MAX_POINTS]}
        raw = await writer.complete_json(
            prompts.headline_messages(opts.language, described, on_screen, again), prompts.HEADLINE_SCHEMA, name="headline",
            tag="headline" + (" again" if again else ""), max_tokens=opts.repair_tokens, thinking=False,
            timeout_s=opts.line_timeout_s)
        text = spelled(parse_json_object(raw).get("headline"), opts)[:160]
        if not text or _words(text) > MAX_HEADLINE_WORDS:
            raise LLMError(f"a headline of {_words(text)} words")
        return text, [text]

    try:
        slide = {**slide, "headline": await timed("write_s", twice(head, "the headline"))}
        changed, gone = await verify([line for line in slide_lines(slide) if line["id"] == "H"])
        slide = without(with_texts(slide, changed), gone)
    except LLMError as e:                          # a slide without a headline is still a slide
        notes.append(f"headline: {e}")
        slide = {**slide, "headline": ""}
    if not slide["headline"]:
        notes.append("no headline passed the check: the display shows the titles of the talks")
    versions = {opts.language: slide}

    # ---- 5. the same slide in the other languages, each line compared with its original
    async def faithful(target: str, version: dict) -> dict:
        """A translation can turn a line into something nobody said. Every translated line is compared
        with its original; one that differs is translated again once, and left out of this version if
        it differs again."""
        original = {line["id"]: line["text"] for line in slide_lines(slide)}
        there = prompts.LANGUAGE_NAMES.get(target, target)

        async def compare(line: dict) -> dict:
            if not looks_like(target, [line["text"]], LANGUAGE_WORDS):
                return {"supported": False, "reason": f"it is not written in {there}"}
            problem = ""
            for _ in (1, 2):
                try:
                    async with gate:
                        raw = await llm.complete_json(
                            prompts.compare_messages(opts.language, target, original[line["id"]], line["text"]),
                            prompts.COMPARE_SCHEMA, name="compare", tag=f"compare {target} {line['id']}",
                            max_tokens=opts.check_tokens, thinking=False, temperature=0.0, timeout_s=opts.line_timeout_s)
                    data = parse_json_object(raw)
                    if isinstance(data.get("same"), bool):
                        differs = prompts.one_line(data.get("differs"), 300)
                        return {"supported": data["same"] and not differs, "reason": differs or "it does not say the same"}
                    problem = "no verdict in the answer"
                except LLMError as e:
                    problem = str(e)
            return {"supported": False, "reason": f"the comparison gave no verdict ({problem})"}

        async def again(line: dict, reason: str) -> str:
            messages = prompts.translate_messages(opts.language, target, [{"id": line["id"], "text": original[line["id"]]}])
            messages[-1]["content"] += (f'\n\nA first translation of this line, "{line["text"]}", was turned down: '
                                        f'{reason}. Translate it again, closer to the original.')
            try:
                async with gate:
                    raw = await writer.complete_json(messages, prompts.TRANSLATE_SCHEMA, name="translate",
                                                     tag=f"translate {target} {line['id']}", max_tokens=opts.repair_tokens,
                                                     thinking=False, timeout_s=opts.line_timeout_s)
                given = [x.get("text") for x in parse_json_object(raw).get("lines") or [] if isinstance(x, dict)]
                text = _translation(given[0]) if given else ""
            except LLMError as e:
                notes.append(f"translation of {line['id']} into {target}: {e}")
                return ""
            return text if text != line["text"] else ""

        lines = slide_lines(version)
        first = dict(zip((x["id"] for x in lines), await timed("check_s", asyncio.gather(*(compare(x) for x in lines)))))
        bad = [line for line in lines if not first[line["id"]]["supported"]]
        if not bad:
            return version
        retried = await timed("translate_s", asyncio.gather(*(again(line, first[line["id"]]["reason"]) for line in bad)))
        second_lines = [{**line, "text": text} for line, text in zip(bad, retried) if text]
        second = dict(zip((x["id"] for x in second_lines),
                          await timed("check_s", asyncio.gather(*(compare(x) for x in second_lines)))))
        fixed = {line["id"]: line["text"] for line in second_lines if second[line["id"]]["supported"]}
        for line, text in zip(bad, retried):
            history.append({"id": f"{line['id']} {target}", "kind": line["kind"], "text": line["text"], "sources": line["sources"],
                            "reason": f"The translation differs from the line: {first[line['id']]['reason']}",
                            "rewritten": text or None, "kept": line["id"] in fixed,
                            "second_reason": second[line["id"]]["reason"] if line["id"] in second else None})
        gone = {line["id"] for line in bad} - set(fixed)
        if gone:
            notes.append(f"translation into {target}: {', '.join(sorted(gone))} did not say the same as the original twice and "
                         f"{'is' if len(gone) == 1 else 'are'} left out of that version")
        return without(with_texts(version, fixed), gone)

    for target in opts.translations:
        if target == opts.language:
            continue
        await say(f"translating into {prompts.LANGUAGE_NAMES.get(target, target)}")
        lines = [{"id": line["id"], "text": line["text"]} for line in slide_lines(slide)]
        try:
            raw = await timed("translate_s", writer.complete_json(
                prompts.translate_messages(opts.language, target, lines), prompts.TRANSLATE_SCHEMA, name="translate",
                tag=f"translate {target}", max_tokens=opts.translate_tokens, thinking=False, temperature=0.0,
                timeout_s=opts.timeout_s))
            versions[target] = await faithful(target, translated(slide, raw))
        except LLMError as e:                      # the first language is the one that matters
            notes.append(f"translation into {target}: {e}")
    timings["total_s"] = round(time.monotonic() - started, 2)       # the bullets and the synthesis are worked on at once
    links = [{"id": x["id"], "kind": x["move"], "text": x["text"], "grounds": x["grounds"], "sources": x["sources"],
              "score": x["score"], "by": x["by"]} for x in ranked]
    return {"language": opts.language, "versions": versions, "claims": claims, "links": links, "dropped": dropped,
            "rejected": history, "timings": timings, "notes": notes,
            "talks": [{"letter": t.letter, "session_id": t.session_id, "title": t.title, "speakers": t.speakers,
                       "words": t.words, "claims": len(t.claims)} for t in talks]}


def talk_from_export(letter: str, session_id: str, data: dict, title: str = "", speakers: list[str] | None = None) -> Talk:
    """A talk from the JSON export of the transcription service (GET /api/export/json)."""
    session = data.get("session") if isinstance(data.get("session"), dict) else {}
    segments = [s for s in data.get("segments") or [] if isinstance(s, dict)]
    named = list(dict.fromkeys(str(s["speaker"]) for s in segments if s.get("speaker")))
    return Talk(letter=letter, session_id=session_id, title=title or str(session.get("title") or ""),
                speakers=speakers if speakers is not None else named, lines=prompts.transcript_lines(segments),
                words=sum(len(str(s.get("text") or "").split()) for s in segments))


# ---------------------------------------------------------------------------------- the job
JOBS = "synthesis-"            # its outcomes are kept in data/story/synthesis-<id>/jobs.jsonl
READINGS = 3                   # a narration is read again when a line was hidden or shown meanwhile: at most this often


async def run_synthesis(app: "App", synthesis_id: str, session_ids: list[str]) -> None:
    """Make the slide for these sessions (one talk each, in this order) and deliver it. The transcription
    service asked for it (`synthesis_request`) and is told what is being worked on, and why if it fails."""
    cfg = app.cfg.synthesis
    t0 = time.monotonic()

    def finish(status: str, detail: str | None = None, **extra) -> None:
        app.jobs.record({"type": "synthesis", "session_id": JOBS + synthesis_id, "sessions": session_ids,
                         "status": status, "detail": detail, "total_s": round(time.monotonic() - t0, 2), **extra})
        log.log(logging.INFO if status == "done" else logging.WARNING, "synthesis %s of %s: %s%s", synthesis_id,
                ", ".join(session_ids), status, f" ({detail})" if detail else "")

    async def say(step: str) -> None:
        try:
            await app.spark1.synthesis_status(synthesis_id, "rendering", step=step)
        except PushError as e:                     # the operator sees no progress; the work goes on
            log.warning("synthesis %s: step %r was not accepted (%s)", synthesis_id, step, e)

    try:
        await say("fetching the talks")
        exports = await asyncio.gather(*(app.spark1.export_json(s) for s in session_ids))
        talks = []
        for letter, session_id, data in zip(LETTERS, session_ids, exports):
            session = data.get("session") if isinstance(data.get("session"), dict) else {}
            key = session.get("talk") or (app.sessions.get(session_id) or {}).get("talk") or ""
            planned = app.programme.talks.get(key, {})
            talk = talk_from_export(letter, session_id, data, title=planned.get("title") or "",
                                    speakers=planned.get("speakers") or None)
            if talk.words < cfg.min_words:
                raise LLMError(f'"{talk.title or session_id}" has only {talk.words} spoken words: too little for a slide')
            talks.append(talk)
        languages = [x for x in app.programme.summary_languages if x in prompts.LANGUAGE_NAMES] or ["de"]
        first = "de" if "de" in languages else languages[0]        # German on the screen, the others on a key
        opts = Options(language=first, translations=tuple(x for x in languages if x != first),
                       claims=(min(8, cfg.claims), cfg.claims), bullet_words=cfg.bullet_words,
                       grounds_words=cfg.grounds_words, point_words=cfg.point_words,
                       min_words=cfg.min_words, max_transcript_chars=cfg.max_transcript_chars,
                       argue_runs=cfg.argue_runs, timeout_s=cfg.timeout_s)
        writer, fallback = app.writer, None
        if writer is not None and await writer.health() != "ok":
            # better a slide written by the reading model than none because the second one is not there
            fallback = "the writing model did not answer: the reading model wrote the slide as well"
            log.warning("synthesis %s: %s", synthesis_id, fallback)
            writer = None
        result = await make_synthesis(app.llm, talks, opts, say, writer=writer)
        if fallback:
            result["notes"].insert(0, fallback)
        await app.spark1.post_synthesis(synthesis_id, {k: result[k] for k in (
            "language", "versions", "claims", "links", "talks", "rejected", "dropped", "timings", "notes")})
        slide = result["versions"][first]
        finish("done", languages=sorted(result["versions"]), timings=result["timings"], claims=len(result["claims"]),
               links=len(result["links"]), points=len(slide["synthesis"]), rejected=len(result["rejected"]),
               notes=result["notes"], slide=slide)
        for language in result["versions"]:        # read out in the selected voice, if narration is on
            app.start_synthesis_narration(synthesis_id, language)
    except asyncio.CancelledError:
        raise
    except PushError as e:                         # the talks could not be fetched or the slide not delivered
        finish("undelivered" if e.retry_later else "failed", str(e)[:200])
        if not e.retry_later:
            await _failed(app, synthesis_id, str(e)[:200])
    except Exception as e:
        if not isinstance(e, (LLMError, ValueError)):
            log.exception("synthesis: unexpected error")
        detail = str(e or type(e).__name__)[:300]
        finish("failed", detail)
        await _failed(app, synthesis_id, detail)


async def _failed(app: "App", synthesis_id: str, detail: str) -> None:
    try:
        await app.spark1.synthesis_status(synthesis_id, "failed", detail=detail)
    except PushError as e:
        log.warning("synthesis %s: the failure could not be reported (%s)", synthesis_id, e)


# ---------------------------------------------------------------------------------- reading it out
SPOKEN = {"de": {"and": "und", "synthesis": "Synthese"}, "en": {"and": "and", "synthesis": "Synthesis"}}


def _sentence(text: str) -> str:
    text = " ".join(str(text or "").split())
    return text if not text or text[-1] in ".!?…" else text + "."


def spoken_sections(synthesis: dict, language: str) -> list[tuple[str, str]]:
    """What is read out, part by part, as (part, text): the headline, each talk with its bullets, the
    synthesis (of each point its grounds, then its conclusion). Lines the operator has hidden are left
    out, and so is a part that has none left; of the synthesis the first three points that are not hidden
    are read, as the screen shows them."""
    slide = synthesis["versions"][language]
    hidden = set(synthesis.get("hidden") or [])
    words = SPOKEN.get(language, SPOKEN["en"])
    about = {t.get("letter"): t for t in synthesis.get("talks") or [] if isinstance(t, dict)}
    out: list[tuple[str, str]] = []
    if slide.get("headline") and "H" not in hidden:
        out.append(("headline", _sentence(slide["headline"])))
    for t in slide["talks"]:
        bullets = [_sentence(b["text"]) for b in t["bullets"] if b["id"] not in hidden]
        if not bullets:
            continue
        talk = about.get(t["talk"], {})
        speakers = f" {words['and']} ".join(str(s) for s in talk.get("speakers") or [])
        intro = ", ".join(x for x in (str(talk.get("title") or ""), speakers) if x)
        out.append((f"talk:{t['talk']}", " ".join(([_sentence(intro)] if intro else []) + bullets)))
    points = [_sentence(text) for p in [p for p in slide["synthesis"] if p["id"] not in hidden][:MAX_POINTS]
              for text in (p.get("grounds"), p["text"]) if text]
    if points:
        out.append(("synthesis", " ".join([words["synthesis"] + "."] + points)))
    return out


def join_wavs(clips: list[bytes], pause_s: float = 0.6) -> tuple[bytes, list[float]]:
    """One WAV file from several of the same format, with a pause after each, and the second at which
    each of them starts. Raises VoiceError if they differ in format."""
    import io
    import wave

    from .voice import VoiceError
    fmt, parts, starts, t = None, [], [], 0.0
    for clip in clips:
        with wave.open(io.BytesIO(clip)) as w:
            this = (w.getnchannels(), w.getsampwidth(), w.getframerate())
            data = w.readframes(w.getnframes())
        if fmt is None:
            fmt = this
        elif this != fmt:
            raise VoiceError("the parts of the narration differ in format")
        channels, width, rate = fmt
        starts.append(round(t, 2))
        silence = b"\0" * (int(pause_s * rate) * channels * width)
        parts += [data, silence]
        t += (len(data) + len(silence)) / (channels * width * rate)
    if fmt is None:
        raise VoiceError("nothing to read out")
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(fmt[0])
        w.setsampwidth(fmt[1])
        w.setframerate(fmt[2])
        w.writeframes(b"".join(parts))
    return out.getvalue(), starts


async def run_synthesis_narration(app: "App", synthesis_id: str, language: str, voice: str) -> None:
    """Read the slide out in one voice, part by part, and deliver it as one recording with the second at
    which each part starts (`marks`), so that the audience view can show what is being read."""
    from . import voices
    from .lane import READING
    from .voice import LANGUAGES, VoiceError, speak
    t0 = time.monotonic()

    def finish(status: str, detail: str | None = None, **extra) -> None:
        app.jobs.record({"type": "synthesis_narration", "session_id": JOBS + synthesis_id, "language": language,
                         "voice": voice, "status": status, "detail": detail,
                         "total_s": round(time.monotonic() - t0, 2), **extra})
        log.log(logging.INFO if status == "done" else logging.WARNING, "narration %s of synthesis %s in voice %s: %s%s",
                language, synthesis_id, voice, status, f" ({detail})" if detail else "")

    async def say(status: str, detail: str | None = None) -> None:
        try:
            await app.spark1.synthesis_audio_status(synthesis_id, language, voice, status, detail)
        except PushError as e:
            log.warning("narration of synthesis %s: status %r was not accepted (%s)", synthesis_id, status, e)

    async def slide() -> tuple[dict, list[str]]:
        synthesis = await app.spark1.synthesis()
        if synthesis.get("id") != synthesis_id or language not in (synthesis.get("versions") or {}):
            raise VoiceError(f"there is no slide {synthesis_id} in {language!r} to read out")
        return synthesis, sorted(synthesis.get("hidden") or [])

    try:
        await say("rendering")
        await voices.ensure(app, voice)
        synthesis, hidden = await slide()
        for _ in range(READINGS):
            sections = spoken_sections(synthesis, language)
            if not sections:
                raise VoiceError("every line of the slide is hidden")
            async with app.lane.slot(READING, f"synthesis narration {language}", 1 + LANGUAGES.index(language)):
                clips = [await speak(app, text, language, voice) for _, text in sections]
            read, (synthesis, hidden) = hidden, await slide()
            if read == hidden:                      # what was read is what the slide still shows
                break
            log.info("narration %s of synthesis %s: a line was hidden or shown meanwhile, reading it again",
                     language, synthesis_id)
        else:
            raise VoiceError("lines were hidden or shown while it was read, every time; ask for it again")
        wav, starts = join_wavs([c.wav for c in clips])
        marks = [{"part": part, "t": start} for (part, _), start in zip(sections, starts)]
        await app.spark1.post_synthesis_audio(synthesis_id, wav, language, voice, marks, hidden)
        finish("done", voice_s=round(sum(c.gen_s for c in clips), 2), audio_s=round(sum(c.audio_s for c in clips), 2),
               parts=[part for part, _ in sections], words=sum(len(text.split()) for _, text in sections))
    except asyncio.CancelledError:
        raise
    except PushError as e:
        detail = str(e)[:200]
        finish("undelivered" if e.retry_later else "failed", detail)
        if not e.retry_later:
            await say("failed", detail)
    except Exception as e:
        if not isinstance(e, VoiceError):
            log.exception("narration of the synthesis: unexpected error")
        detail = str(e or type(e).__name__)[:200]
        finish("failed", detail)
        await say("failed", detail)
