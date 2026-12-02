"""Everything that decides what the models are asked: templates, picture style, name filter, seed.

Kept in one module so that the wording can be tuned for another model without touching
the job logic. The picture rules (no lettering, no logos, no real people) are fixed here on
purpose; the programme file of the event only describes a look.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import Iterable

DEFAULT_STYLE = "flat editorial illustration, muted colours, clean geometric shapes, soft paper texture"
RULES = "No lettering or text, no logos or brand marks, no recognisable real people, no faces in close-up."
# The same rules for a model that is prompted with a full scene caption (FLUX 3): its captions state what
# is present, not what is absent, so the rules are written that way too.
# Naming signs, pages and labels at all makes the model draw them, covered in scribbles (measured), so the
# sentence names only what is there: plain surfaces, shapes and lines.
RULES_AS_PRESENT = ("All surfaces are plain and blank; the picture consists of shapes, lines and colour only. "
                    "Every object is unbranded. Any people are anonymous simplified figures at a distance.")
LANGUAGE_NAMES = {"de": "German", "en": "English"}
DEFAULT_LANGUAGES = ("de", "en")

# The fake language model finds the parts of a prompt by these markers; keep them in step with the templates.
TEXT_OPEN, TEXT_CLOSE = "<<<", ">>>"
PICTURES_LABEL = "Minutes with a picture:"
SUMMARY_LANGUAGE_LABEL = "Language of the summary:"

MAX_SCENE_CHARS, MAX_CAPTION_CHARS, MAX_NOTE_CHARS, MAX_NOTES, MAX_HIGHLIGHTS = 600, 140, 200, 3, 5
MAX_LONG_SCENE_CHARS = 2800            # a full scene caption of up to about 400 words
MAX_MINUTE_TEXT_CHARS = 6000           # a minute of fast speech is about 1,500 characters

# Name parts that are ordinary words in a picture description ("a delivery van") are not filtered alone.
_PARTICLES = {"von", "van", "der", "den", "des", "del", "della", "the", "und", "and", "zur"}


# ---------------------------------------------------------------------------- programme
@dataclass
class Programme:
    """What GET /api/programme of the transcription service says about the event."""
    name: str = ""
    style: str = ""                                           # key of the event's style (or a description)
    styles: dict[str, str] = field(default_factory=dict)      # key -> description of the look
    summary_languages: list[str] = field(default_factory=lambda: list(DEFAULT_LANGUAGES))
    talks: dict[str, dict] = field(default_factory=dict)      # key -> {"title", "speakers", "style"}

    @classmethod
    def from_api(cls, data) -> "Programme":
        """Read the response defensively: a part that is missing or odd falls back to its default."""
        prog = cls()
        if not isinstance(data, dict):
            return prog
        event = data.get("event") if isinstance(data.get("event"), dict) else {}
        prog.name = _text(event.get("name"))
        prog.style = _text(event.get("style"))
        for entry in data.get("styles") if isinstance(data.get("styles"), list) else []:
            if isinstance(entry, dict) and _text(entry.get("key")) and _text(entry.get("text")):
                prog.styles[_text(entry["key"])] = " ".join(entry["text"].split())
        languages = event.get("summary_languages")
        if isinstance(languages, list):
            wanted = [x for x in languages if x in LANGUAGE_NAMES]
            prog.summary_languages = list(dict.fromkeys(wanted)) or list(DEFAULT_LANGUAGES)
        for talk in data.get("talks") if isinstance(data.get("talks"), list) else []:
            if not isinstance(talk, dict) or not _text(talk.get("key")):
                continue
            speakers = talk.get("speakers") if isinstance(talk.get("speakers"), list) else []
            prog.talks[_text(talk["key"])] = {"title": _text(talk.get("title")), "style": _text(talk.get("style")),
                                              "speakers": [_text(s) for s in speakers if _text(s)]}
        return prog

    def style_for(self, talk: str | None, current: str | None = None) -> str:
        """The description of the look to draw in: the style the operator has selected (`current`),
        else the talk's, else the event's, else the built-in one. Each is a key of `styles`; a
        value that is not a key is taken as the description itself."""
        for choice in (current, self.talks.get(talk or "", {}).get("style"), self.style):
            if choice and choice in self.styles:
                return self.styles[choice]
            if choice and " " in choice:                      # a description, not a key
                return choice.strip()
        return DEFAULT_STYLE

    def speaker_names(self) -> list[str]:
        """Every speaker of the event, not only of the current talk: a talk may mention the others."""
        return list(dict.fromkeys(s for t in self.talks.values() for s in t["speakers"]))


def _text(value) -> str:
    return value.strip() if isinstance(value, str) else ""


# ---------------------------------------------------------------------------- pictures
def seed_for(session_id: str, n: int) -> int:
    """The same picture again when a minute is redone: the seed depends on session and minute only."""
    digest = hashlib.sha256(f"{session_id}:{n}".encode()).digest()
    return int.from_bytes(digest[:4], "big") & 0x7FFFFFFF


def name_terms(speakers: Iterable[str], event_name: str = "") -> list[str]:
    """What to take out of a picture description: full names, their parts, and the event's name."""
    terms: set[str] = set()
    for name in speakers:
        name = " ".join(str(name).split())
        if len(name) < 2:
            continue
        terms.add(name)
        parts = name.split(" ")
        if len(parts) > 1:                 # first and last name alone are names too; titles like "Dr." are not
            terms.update(p for p in parts if len(p) >= 3 and p.replace("-", "").isalpha()
                         and p.lower() not in _PARTICLES)
    event_name = " ".join(event_name.split())
    if len(event_name) >= 2:
        terms.add(event_name)
    return sorted(terms, key=lambda t: (-len(t), t.lower()))        # longest first: "Anna Muster" before "Anna"


def strip_names(text: str, terms: Iterable[str]) -> str:
    """Remove the terms as whole words, whatever their case, and tidy what is left."""
    terms = [t for t in terms if t]
    if not terms:
        return " ".join(text.split())
    pattern = r"(?<!\w)(?:" + "|".join(re.escape(t).replace(r"\ ", r"\s+") for t in terms) + r")(?:['’]s)?(?!\w)"
    text = re.sub(pattern, " ", text, flags=re.IGNORECASE)
    text = re.sub(r"\s+", " ", text)
    text = re.sub(r"\s+([,.;:!?])", r"\1", text)                    # "bridge , and" -> "bridge, and"
    text = re.sub(r"([,;:])(?:\s*[,;:])+", r"\1", text)             # ", ," left by a removed item of a list
    return text.strip(" ,;:")


# What a scene description says an object means ("a block representing the fifty qubits") or says about
# writing ("with no visible labels") reaches the image model as words to draw: in one trial a
# blueprint came out annotated "Theoretical Limit of fifty qubits". Such clauses are cut before the prompt is
# built; a clause runs to the next comma, semicolon or full stop.
_MEANING = re.compile(
    r"(?:,\s*|\s+)(?:which\s+|that\s+)?(?:represent(?:s|ing)|symboli[sz](?:es|ing)|signif(?:ies|ying)|"
    r"indicat(?:es|ing)|suggest(?:s|ing)|stand(?:s|ing)\s+for|evok(?:es|ing)|as\s+a\s+metaphor\s+for)\b[^,.;]*",
    re.IGNORECASE)
_WRITING_NOUNS = r"(?:text|texts|labels?|lettering|letters|writing|inscriptions?|captions?|annotations?|numerals|digits)"
# "with no visible text", "without any labels": only the phrase goes, the rest of the clause stays
_WRITING_PHRASE = re.compile(
    r"(?:,\s*|\s+)(?:and\s+|but\s+)?(?:with|without|bearing|showing|carrying|free\s+of|devoid\s+of)\s+"
    r"(?:(?:no|any|some|visible|readable|small|abstract|plain)\s+)*" + _WRITING_NOUNS + r"\b(?:\s+or\s+\w+)?",
    re.IGNORECASE)
_WRITING_ADJECTIVE = re.compile(r"(?:,\s*|\s+and\s+|\s+)\b(?:un)?labell?ed\b", re.IGNORECASE)
# whatever still speaks of writing: the whole clause
_WRITING_CLAUSE = re.compile(r"(?:(?<=[,.;])|^)[^,.;]*\b" + _WRITING_NOUNS + r"\b[^,.;]*[,;]?", re.IGNORECASE)


def strip_meaning(scene: str) -> str:
    """The scene without the clauses that explain what things stand for or talk about writing."""
    out = _MEANING.sub("", scene)
    out = _WRITING_ADJECTIVE.sub("", _WRITING_PHRASE.sub("", out))
    out = _WRITING_CLAUSE.sub("", out)
    out = re.sub(r"\s+([,.;])", r"\1", out)
    out = re.sub(r"([,;])\s*(?=[.;])", "", out)                      # ", ." left by a removed last clause
    out = re.sub(r"\.(?:\s*\.)+", ".", out)                           # an emptied sentence
    return re.sub(r"\s{2,}", " ", out).strip(" ,;").lstrip(". ")


def image_prompt(style: str, scene: str, names: Iterable[str] = (), caption: bool = False) -> str:
    """The prompt the image model gets: style, then the scene without names, then the fixed rules.

    `caption`: the scene is a full scene caption for a model trained on such captions; the rules
    then follow as statements of what is there.
    """
    scene = strip_names(scene, names).rstrip(". ")
    style = " ".join((style or DEFAULT_STYLE).split()).rstrip(". ")
    if not caption:
        return f"{style}. {scene}. {RULES}"
    scene = strip_meaning(scene).rstrip(". ")
    # A long caption full of objects and materials outweighs a style named once at the start (measured:
    # "blueprint" came out as photographic renders), so the style also closes the caption.
    return f"{style[:1].upper() + style[1:]}. {scene}. The whole picture is drawn as {style}. {RULES_AS_PRESENT}"


# ---------------------------------------------------------------------------- minute
MINUTE_SCHEMA = {
    "type": "object",
    "properties": {
        "scene": {"type": "string"},
        "caption": {"type": "string"},
        "notes": {"type": "array", "items": {"type": "string"}, "maxItems": MAX_NOTES},
    },
    "required": ["scene", "caption", "notes"],
    "additionalProperties": False,
}

MINUTE_SYSTEM = """\
You turn one minute of a live talk into a picture idea, a caption and notes. \
The transcript comes from speech recognition: it can contain errors and filler words; work with what is meant.

Answer with one JSON object with exactly these keys:

{scene}

"caption": ONE short line, at most 10 words, {language}, saying what \
the minute was about. No quotation marks, no full stop at the end.

"notes": up to three notes of one line each, in that same language, with the main statements of this minute. \
They are the material for a summary written after the talk. Fewer notes if less was said."""


SCENE_SHORT = """\
"scene": English, one or two sentences, at most 60 words. ONE picture that illustrates the main idea of this \
minute as a visual metaphor or a concrete scene. Describe only what can be seen: objects, setting, light, \
composition. Nothing written appears in the picture: no words, letters, numbers, signs, logos or brand names. \
No real persons and no names; if people are needed, they are anonymous figures seen from a distance or from \
behind. Do not name a drawing style; the style is added separately."""

# For an image model that is trained on full scene captions and gives generic pictures for short prompts
# (FLUX 3 Image Klein). The wording follows what its makers ask of a caption: layout that can be
# reconstructed from the words, concrete colours and materials, definite statements, nothing negated.
SCENE_CAPTION = """\
"scene": English, ONE continuous paragraph of about {words} words: the complete description of ONE picture \
that illustrates the main idea of this minute as a visual metaphor or a concrete scene. It is the exact text an \
image model receives. First decide on one simple, clear picture idea with at most four main elements; then \
describe it so that the layout can be reconstructed from the words: what is in the centre, on the left, on the \
right, in the foreground and in the background, each element with concrete colours, materials and state, then \
the light. Write definite statements in plain prose ("In the centre, a ..."), never "the image shows", no \
alternatives, no judgements of mood or quality. The picture is drawn in the style named in the line "Picture \
style", and your description must already be a description of that drawing, not of a photograph: describe \
every element the way that medium shows it (in a line drawing as outlines and hatching, in a blueprint as \
white line work on the blue ground, in a paper-craft scene as cut and folded paper, in a two-colour print in \
those two colours only) and use only colours the style allows. Do not start with the style itself: it is put \
in front of your text. Nothing readable and nothing that looks like writing appears in the picture: do not use written or \
printed pages, open books with text, handwriting, signatures, formulas, charts, screens with content, signs, \
labels or logos as elements at all; show the idea through objects, materials and their arrangement instead. \
The image model draws any word it is given as lettering, so describe only what is visible: never say what \
an element stands for (no "representing", "symbolising", "indicating", "a metaphor for"), never use names, \
numbers or technical terms from the talk in the scene, and do not mention text, labels or symbols at all, \
not even to say that there are none. No real persons and no names; if people are needed, they are anonymous \
simplified figures seen from a distance or from behind. If the line "Pictures so far" names earlier pictures \
of this talk, choose different main objects and a different setting than those."""


def minute_system(scene_words: int = 0, language: str | None = None) -> str:
    """The instructions of the minute call; `scene_words` > 0 asks for a full scene caption of that
    length; `language` is the language the minute was spoken in, if the transcription identified it."""
    scene = SCENE_CAPTION.format(words=scene_words) if scene_words > 0 else SCENE_SHORT
    # Left to itself a model answers a German minute full of English technical terms in English.
    where = f"in {LANGUAGE_NAMES[language]} (the language of this minute, whatever terms it borrows)" \
        if language in LANGUAGE_NAMES else "in the language most of this minute was spoken in"
    return MINUTE_SYSTEM.format(scene=scene, language=where)


def minute_messages(title: str, n: int, text: str, previous: list[tuple[int, list[str]]], style: str = "",
                    scene_words: int = 0, language: str | None = None,
                    drawn: list[tuple[int, str]] | None = None) -> list[dict]:
    """`previous`: (minute, notes) of the minutes just before this one, for continuity; `drawn`:
    (minute, scene) of the pictures before it, so that a talk does not get the same motif again and again."""
    earlier = [f"minute {m}: " + "; ".join(notes) for m, notes in previous if notes]
    motifs = [f"minute {m}: " + " ".join(scene.split()[:22]) + " ..." for m, scene in drawn or [] if scene]
    closing = [f"Write the caption and the notes in {LANGUAGE_NAMES[language]}; the scene in English."] \
        if language in LANGUAGE_NAMES else []
    user = "\n".join([
        f"Talk title: {title or '(not given)'}",
        *([f"Picture style: {style or DEFAULT_STYLE}"] if scene_words > 0 else []),
        *(["Pictures so far (do not repeat their main objects):", *motifs] if motifs and scene_words > 0 else []),
        "Notes of the minutes before (context only, do not repeat them):",
        *(earlier or ["(none)"]),
        "",
        f"Transcript of minute {n}:",
        TEXT_OPEN,
        " ".join(text.split())[:MAX_MINUTE_TEXT_CHARS],
        TEXT_CLOSE,
        *closing,
    ])
    return [{"role": "system", "content": minute_system(scene_words, language)}, {"role": "user", "content": user}]


# ---------------------------------------------------------------------------- summary
SUMMARY_SCHEMA = {
    "type": "object",
    "properties": {
        "title": {"type": "string"},
        "text": {"type": "string"},
        "highlights": {
            "type": "array",
            "maxItems": MAX_HIGHLIGHTS,
            "items": {
                "type": "object",
                "properties": {"minute": {"type": "integer"}, "caption": {"type": "string"}},
                "required": ["minute", "caption"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["title", "text", "highlights"],
    "additionalProperties": False,
}

SUMMARY_SYSTEM = """\
You write the summary of a talk for the audience that has just heard it. It is shown on a large screen beside \
pictures of the talk. The transcript comes from speech recognition: names and technical terms can be misheard; \
prefer the spelling of the talk title and the notes, and leave out what you cannot make sense of.

Answer with one JSON object with exactly these keys:

"title": a headline of at most 12 words that states the main message of the talk.

"text": {length} Plain prose: no lists, \
no headings, no markup. Say what the talk said, in the order that makes it clearest. Report only what was \
actually explained: what a speaker merely announces for later ("I will also cover ...") is not content \
unless the transcript then contains it. No remarks about the talk itself or how it was given.

Never invent anything. Every statement of the summary must be something a speaker said in the transcript. \
Add no background knowledge, no explanation, no example, no consequence, no recommendation and no conclusion \
of your own, even when it is true and fits the topic. Where the transcript says little, the summary says \
little; where a passage is garbled, leave it out rather than guess what was meant. The same holds for the \
title: it states what was said, not what should follow from it.

"highlights": at most five entries with "minute" (a number) and "caption" (at most 8 words) for the moments \
that mattered most. Use only minute numbers from the line "{pictures_label}". An empty list if that line \
names none.

Write title, text and captions in {language}, whatever language the talk was held in.{spelling}"""


def summary_target(spoken: int | None, max_words: int, max_share: float = 0.5) -> int:
    """How many words the summary of a talk of `spoken` words aims at: `max_words` for a talk of full
    length, for a short one at most `max_share` of what was said. A summary is shorter than its talk."""
    if spoken is None:
        return max_words
    return max(1, min(max_words, int(spoken * max_share)))


def summary_length(target: int, max_words: int, spoken: int | None) -> str:
    """The sentence of the instructions that sets the length of the text."""
    if target >= max_words:
        # measured with a 160-word target: "about 160" gave 104-125 words, "between 160 and 200" gave 198-215
        low, top = round(max_words * 0.9), round(max_words * 1.15)
        return (f"between {low} and {top} words in three paragraphs, separated by an empty line. "
                f"Use that room: a summary shorter than {low} words leaves out too much.")
    shape = ("two or three paragraphs, separated by an empty line" if target >= 100 else
             "one or two paragraphs, separated by an empty line" if target >= 45 else
             "one paragraph of two or three sentences" if target >= 25 else "one or two sentences")
    return (f"at most {target} words, {shape}. This was a short talk of only about {spoken} words, and a "
            f"summary is much shorter than what it summarises: keep the essential and drop the rest. Fewer "
            f"words are fine. Do not explain, extend, conclude or add anything to reach a length.")


def summary_messages(language: str, title: str, speakers: list[str], notes: dict[int, list[str]],
                     transcript: list[str], pictures: list[int], max_words: int, max_chars: int,
                     spoken: int | None = None, max_share: float = 0.5) -> list[dict]:
    """`notes`: minute -> its notes; `transcript`: "[mm:ss] Speaker: text" lines; `pictures`: minutes with one;
    `spoken`: the words of the talk (None: a talk of full length)."""
    spelling = " Keep the spelling conventions of the transcript (for example ss where it writes ss)." \
        if language == "de" else ""
    target = summary_target(spoken, max_words, max_share)
    system = SUMMARY_SYSTEM.format(length=summary_length(target, max_words, spoken),
                                   pictures_label=PICTURES_LABEL, spelling=spelling,
                                   language=LANGUAGE_NAMES.get(language, language))
    note_lines = [f"[minute {n}] " + "; ".join(items) for n, items in sorted(notes.items()) if items]
    user = "\n".join([
        f"{SUMMARY_LANGUAGE_LABEL} {LANGUAGE_NAMES.get(language, language)} ({language})",
        f"Talk title: {title or '(not given)'}",
        f"Speakers: {', '.join(speakers) or '(not given)'}",
        f"{PICTURES_LABEL} {', '.join(str(n) for n in pictures) or '(none)'}",
        "",
        "Notes per minute:",
        *(note_lines or ["(none)"]),
        "",
        "Transcript:",
        TEXT_OPEN,
        *clip_lines(transcript, max_chars),
        TEXT_CLOSE,
    ])
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


def transcript_lines(segments: list[dict]) -> list[str]:
    """Final segments of the JSON export as "[mm:ss] Speaker: text" lines."""
    out = []
    for s in segments:
        text = " ".join(str(s.get("text") or "").split())
        if not text:
            continue
        start = s.get("start") if isinstance(s.get("start"), (int, float)) else 0
        out.append(f"[{int(start) // 60:02d}:{int(start) % 60:02d}] {s.get('speaker') or 'Speaker'}: {text}")
    return out


def clip_lines(lines: list[str], max_chars: int) -> list[str]:
    """Keep a very long transcript inside the model's context: the beginning and the end stay,
    the middle is left to the notes."""
    if sum(len(x) + 1 for x in lines) <= max_chars:
        return lines
    head, tail, used = [], [], 0
    i, j = 0, len(lines) - 1
    while i <= j:                                   # take lines from both ends in turn
        for take_head in (True, False):
            if i > j:
                break
            line = lines[i] if take_head else lines[j]
            if used + len(line) + 1 > max_chars:
                return head + ["[... the middle of the talk is left out here; see the notes ...]"] + tail[::-1]
            used += len(line) + 1
            if take_head:
                head.append(line)
                i += 1
            else:
                tail.append(line)
                j -= 1
    return head + tail[::-1]


# ---------------------------------------------------------------------------- synthesis
# One slide across the talks of an event (synthesis.py): three bullets per talk and what follows when the
# talks are taken together. A digest per talk (claims with quotes); the bullets, written from the claims
# only and checked line by line against them; and the synthesis points, each in two parts that are kept
# apart: its grounds (what one claim of each of two talks says, checked like a bullet) and its conclusion
# (the AI's own, checked for whether it follows from the grounds). A jury of the models ranks what passed.
MOVES = ("rule", "difference", "together", "same mechanism")
CLAIMS_LABEL = "Claims:"

DIGEST_SCHEMA = {
    "type": "object",
    "properties": {
        "claims": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"statement": {"type": "string"}, "quote": {"type": "string"}},
                "required": ["statement", "quote"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["claims"],
    "additionalProperties": False,
}

DIGEST_SYSTEM = """\
You read the transcript of one talk and list what the speaker claimed. This list is all a second step will \
know of the talk, so it has to carry the substance: the main statements, the reasons given for them, and what \
the speaker asks the audience to do or to expect. The transcript comes from speech recognition: names and \
technical terms can be misheard and passages can be garbled; leave out what you cannot make sense of.

Answer with one JSON object with the key "claims": between {low} and {high} entries, in the order of the talk. \
A short talk has fewer: never stretch what was said to reach a number.

Each entry has:

"statement": one sentence of at most 30 words that says what the speaker said, written in {language} whatever \
language the talk was held in, as close to the speaker's meaning as you can, with the limits the speaker set \
("in some cases", "for now", "can"). A statement, not a topic: "Attackers can store \
encrypted data today and decrypt it later", not "Risks of quantum computers".

"quote": the passage of the transcript that says it, copied exactly, word for word and in its own language, 8 \
to 35 words from one place. Do not correct, shorten, translate or join passages. A program looks every quote up in the transcript, \
and a claim whose quote is not found there is thrown away.

What the speaker concludes or asks of the audience, often at the end, is a claim like the others: do not \
leave it out.

Only what a speaker actually said in this transcript. No background knowledge, no explanation, no example and \
no conclusion of your own, even when it is true and fits the topic. What is merely announced ("I will come \
to ...") is not a claim unless the transcript then contains it. Greetings, thanks, organisational remarks and \
anything about how the talk was given are not claims."""

ARGUE_SCHEMA = {
    "type": "object",
    "properties": {
        "candidates": {
            "type": "array",
            "items": {
                "type": "object",
                # the move and the two claims come before the sentences: the model has to choose what it
                # reasons from before it words anything
                "properties": {"move": {"type": "string", "enum": list(MOVES)}, "first": {"type": "string", "maxLength": 6},
                               "second": {"type": "string", "maxLength": 6}, "given": {"type": "string", "maxLength": 300},
                               "so": {"type": "string", "maxLength": 200}},
                "required": ["move", "first", "second", "given", "so"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["candidates"],
    "additionalProperties": False,
}

# Why the moves and the example: asked only for "what connects the talks", both models listed what the talks
# share ("both ask for an inventory first"), which the audience has just heard twice. Asked for an insight
# in general terms, they wrote slogans. Shown four ways of getting from two claims to a conclusion, on a
# subject that is in no talk, about one candidate in four holds up (measured on two pairs of
# talks; see FOLLOWS_SYSTEM for how the others are found). The reasoning mode of neither model is used:
# Qwen3.8-27B and Gemma 4 26B both reasoned past 5,000 tokens on this step without reaching an answer.
ARGUE_SYSTEM = """\
An audience has just heard {count} talks at the same event. Now several people each present their own take \
on the talks, and then they discuss. You are one of them: the AI. Your take is shown on a slide and read \
out, next to the takes of experienced people, and it is worth showing only if it tells the audience \
something they did not already take home from the talks.

Your material is given below: for each talk, the claims its speaker made, each with the passage of the \
transcript it rests on. It is all you have. You know nothing else: not about the subject, not about the \
speakers, not about the world. No fact, name, number, example or recommendation from anywhere else may \
appear in what you write. What you add is thinking: a conclusion of your own that the claims carry.

Four moves lead to such a conclusion. Each takes one claim from each of two talks.

"rule": one speaker states a general rule or demand (who has to decide, what has to come first, what has \
to be known before acting). Another talk describes a situation that falls under it. What does the rule \
demand there that the other speaker did not say?
"difference": on one and the same question the two fields differ: what can be seen, proven, repaired, \
undone or waited for in the one and not in the other. What does that difference mean for somebody who has \
to deal with both?
"together": a development from one talk and a duration, a limit or a condition from the other. What \
follows when both hold at once?
"same mechanism": the same mechanism is at work in both fields. What does that say about how to deal with \
both? Not: both mention the same topic.

Every point has two parts that are kept apart. "given" says what the two claims say, and only that: it is \
checked word by word against the claims. "so" is your conclusion from it: it is yours and is shown as \
yours, so it may say what no speaker said, but it has to follow from "given" alone, without any further \
fact about the subject.

An example on two other talks, to show the moves and not the subject. Talk X, on bridges: [X1] Damage in a \
bridge grows for years before anyone can see it. [X2] Repairing one bridge takes three years. [X3] Without \
measuring, nobody knows which bridge has to come first. Talk Y, on the shortage of engineers: [Y1] In ten \
years a third of the engineers will have retired. [Y2] Training an engineer takes five years. [Y3] Whoever \
trains has to decide today what for.
difference, X1 and Y1. given: "Ein Brückenschaden wächst jahrelang unsichtbar; die Pensionierung eines \
Drittels der Ingenieure in zehn Jahren ist bekannt." so: "Das eine Risiko muss man suchen, das andere kann \
man nur noch verschlafen."
together, X2 and Y1. given: "Eine Sanierung dauert drei Jahre, und in zehn Jahren fehlt ein Drittel der \
Ingenieure." so: "Die heutige Mannschaft schafft noch drei Sanierungen in Folge."
rule, X3 and Y3. given: "Ohne Messung weiss niemand, welche Brücke zuerst drankommt; wer ausbildet, muss \
heute entscheiden, wofür." so: "Wer ohne Messung ausbildet, entscheidet trotzdem: blind."
same mechanism, X1 and Y2. given: "Brückenschäden wachsen jahrelang unsichtbar, und eine Ausbildung dauert \
fünf Jahre." so: "In beiden Feldern ist zu spät, wer wartet, bis der Mangel sichtbar ist."
None of this example may appear in your answer.

Answer with one JSON object with the key "candidates": six, with every move at least once. Each has these \
keys, in this order:
"move": one of the four.
"first": the id of one claim of one talk. "second": the id of one claim of another talk.
"given": one sentence of at most {grounds_words} words: what these two claims say, in their words and with \
their limits ("can", "plausible", "for now"), so that somebody who heard the talks recognises both. No \
judgement, no conclusion, nothing the claims do not say.
"so": the conclusion in one sentence of at most {point_words} words: what follows from "given" and was said \
by neither speaker. Said plainly, without hedging, and understandable to somebody who reads only this \
sentence. It never makes the thing of one talk act on the thing of the other (cause it, use it, run during \
it, protect it) unless a claim says so: that two things are true at the same time does not make one act on \
the other. If nothing follows, write "nothing".

Use different pairs of claims, and prefer pairs that are not the obvious ones: that both speakers ask for \
the same first step, or name the same person in charge, was said in the talks; it is worth a point only if \
something follows from it.

Language: "given" and "so" are written in {language}; names and technical terms stay as the claims spell \
them.{spelling}"""

SLIDE_ITEM = {
    "type": "object",
    "properties": {"text": {"type": "string"}, "sources": {"type": "array", "items": {"type": "string"}}},
    "required": ["text", "sources"],
    "additionalProperties": False,
}
SYNTHESIS_SCHEMA = {
    "type": "object",
    "properties": {
        "talks": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"talk": {"type": "string"}, "bullets": {"type": "array", "items": SLIDE_ITEM}},
                "required": ["talk", "bullets"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["talks"],
    "additionalProperties": False,
}

SYNTHESIS_SYSTEM = """\
You prepare one slide for an audience that has just heard {count} talks at the same event. After the talks \
several people present their own take on them. This slide is the take of an AI, and it is shown and read out \
as such. You write the part that says what each talk said. For each talk you are given a list of claims the \
speaker made, each with the passage of the transcript it rests on. This is all you know. You have no other \
knowledge: not about the subject, not about the speakers, not about the world.

Answer with one JSON object with the key "talks": one entry per talk, in the given order, with "talk" (its \
letter) and "bullets": exactly four. Each bullet has "text", one statement of at most {bullet_words} words \
that carries a main message of that talk, and "sources", the ids of the one to three claims of that talk it \
states, for example ["A2", "A5"]. The first three are the slide: together they are what somebody should \
remember of the talk: what the speaker warned of, what the speaker asked for, what the speaker concluded. \
The fourth is a reserve, the next most important message: it is shown only if one of the three does not \
pass the check. A bullet is a full statement about its subject: not a topic, not an instruction to the \
audience ("Use ...", "Build ..."; what a speaker asked for is said as a statement: "... is needed", "... \
comes first"), and not a sentence about the talk ("The talk showed ..."). Keep the limits the claims set \
("can", "in some cases", "for now"), and say no more than the claims do: no wider term than the one a claim \
uses.

The hard rule: a bullet says what its claims say and adds nothing else. No fact, name, number, example, \
cause, consequence, judgement or recommendation from anywhere else, even when it is true and fits. Every \
line is checked against its sources afterwards, and a line that adds something is removed.

Language: every "text" is written in {language}. The claims may be in another language; \
what you take from them you say in {language}. Only names and technical terms stay as the claims spell them. \
Write plainly and concretely, without buzzwords.{spelling}"""

HEADLINE_SCHEMA = {
    "type": "object",
    "properties": {"headline": {"type": "string", "maxLength": 200}},
    "required": ["headline"],
    "additionalProperties": False,
}

# Written last, from the lines that passed the check: asked for together with the slide, the headline
# was often about a point that the check then dropped, or so wide that it fitted any two talks.
HEADLINE_SYSTEM = """\
You are given the lines of one slide: what an audience should remember of {count} talks it has just heard, \
and how the talks bear on each other. You write its headline. The lines are all you know.

The headline is one question of at most ten words about the subject of the talks, and the lines are its \
answer. If the slide has synthesis points, take it from their conclusions: it asks what they answer ("Who \
decides ...?", "What comes first ...?", "When does ... show?", "What can be proven ...?", or whatever they \
turn on here). If it has none, it asks what the bullets of all the talks answer. It is a question about the subject, never \
about the talks themselves ("What do the talks have in common?", "What connects ...?"). It asks; it states \
nothing, and it takes nothing for granted that the lines do not say. Use the words of the lines and not \
wider ones: a question that would fit any talks on these subjects ("How do we protect ourselves against \
new threats?") is worthless.

Answer with one JSON object with the key "headline", written in {language}.{spelling}"""

CHECK_SCHEMA = {
    "type": "object",
    "properties": {"uncovered": {"type": "string", "maxLength": 200}, "supported": {"type": "boolean"}},
    "required": ["uncovered", "supported"],
    "additionalProperties": False,
}
# One line per call, and the model names the words it cannot find instead of arguing. Measured
# against 18 lines labelled by hand: asked about a whole slide at once, the model argued with itself inside
# the answer until its room was used up; a first one-line version rejected 5 lines wrongly (mostly across
# languages); this one got 15 right in 8 s (1 wrongly rejected, 2 overstatements let through); with the
# model's reasoning mode on, 7 of 20 calls ended without an answer and the 20 took 343 s.
CHECK_SYSTEM = """\
You check one line of a slide against the claims it cites. Each claim comes with the passage of a transcript \
it rests on. The claims are all you know.

Go through the line part by part. For every part, look for it in the cited claims taken together: the line \
may combine several claims, and each part needs to be covered by only one of them. The line and the claims \
can be in different languages; compare what they mean, not the words. A paraphrase, a summary, a translation, \
or another word for the same thing is covered. A limit that the line repeats from a claim ("in some cases", \
"for relevant sizes") is covered, not added.

The line is not supported only if some part of it is covered by none of its claims: a fact, a name, a number, \
an example, a cause, a consequence, a judgement ("complex", "fundamental") or a recommendation that no claim \
contains; or if it claims more than they do: "must" where a claim says "can", "all" where it says "some", or \
a general statement where every claim that covers it is about a limited case.

Words that only point at the talks or the speakers ("both talks", "in the first talk", "the speakers say", \
"while", "where the one ... the other") carry no content of their own and are never uncovered. The same holds \
for the titles of the talks and the names of their speakers, as listed above the line, and for a field named \
after a title ("in the quantum talk", "the AI speaker").

A line marked "grounds" places what a claim of one talk says beside what a claim of another talk says; a \
conclusion is drawn from it elsewhere. It is supported if each side is covered by its claim. It concludes \
nothing itself: a judgement, a cause or a consequence in it that no claim contains is an addition. A line \
marked "headline" is a question: it is supported if what it asks about is what its claims speak about and \
it takes nothing for granted that they do not say.

Answer with one JSON object with exactly these keys, in this order: "uncovered", the exact words of the line \
that no cited claim covers (an empty string if every part is covered); then "supported", true or false."""

# A synthesis point has two parts. Its grounds say what the talks said and are checked like any other line.
# Its conclusion is the AI's own and is checked here, against the grounds alone: asked together with the
# claims, the model turned every conclusion down as "not covered" (1 of 14 good ones kept); asked
# without examples whether a conclusion follows, it wanted the conclusion itself as a missing premise (7 of
# 12 calibration cases right); the examples, on a subject that is in no talk, brought that to 11 of 12.
FOLLOWS_VERDICTS = ("follows", "needs more", "acts across", "repeats", "beside")
FOLLOWS_SCHEMA = {
    "type": "object",
    "properties": {"first": {"type": "string", "maxLength": 80}, "second": {"type": "string", "maxLength": 80},
                   "same": {"type": "boolean"}, "new": {"type": "string", "maxLength": 120},
                   "missing": {"type": "string", "maxLength": 160}, "across": {"type": "string", "maxLength": 120},
                   "verdict": {"type": "string", "enum": list(FOLLOWS_VERDICTS)}},
    "required": ["first", "second", "same", "new", "missing", "across", "verdict"],
    "additionalProperties": False,
}

FOLLOWS_SYSTEM = """\
You are given two sentences. The first says what was said in two talks, one thing from each. The second is \
a conclusion that an AI drew from the first; it is shown to an audience as the AI's own thought. You decide \
whether the conclusion is fair. The two sentences are all you know; use no knowledge of the subject.

A conclusion says something the first sentence does not say in so many words: that is what it is for, and \
it is no reason to turn it down. It follows if somebody who accepts the first sentence would agree with it \
after a moment's thought, without looking anything up: by plain logic, by counting, by comparing the two \
things on the question they share, by applying a rule that the sentence states to a case that it also \
states, or by seeing what the two have in common. It may put the matter more sharply than the first \
sentence does.

It does not follow in these cases:
"needs more": it brings in something the first sentence does not contain: a further fact about the \
subject, a number, a cause, a cost, a demand for some measure; or it says more than the sentence carries \
("always", "the only", "total", "never", "every"); or it contradicts the sentence; or it is so loosely \
worded that one cannot tell what it claims.
"acts across": it makes the thing of one talk bear on the thing of the other: that the one causes, uses, \
endangers, decides, governs or runs during the other, or that what holds for the one therefore holds for \
the other's thing, although the first sentence only says that both are the case. A person responsible for \
the one is not thereby responsible for the other; a danger in the one is not thereby a danger to the other.
"repeats": it only says again what the first sentence says, or one half of it, in the same or in more \
general words, and concludes nothing.
"beside": it says one kind of thing about the thing of the one talk and another kind of thing about the \
thing of the other, so that the two halves share no question ("the one is free to use, the other is small"; \
"in the one the result is enough, in the other the structure decides"). A conclusion speaks of both in one \
respect: whether one sees it coming, how long it takes, who decides, whether it ends. Different answers in \
the same respect are a conclusion ("the one ends, the other stays"); different respects are two facts.

Examples, on a subject of their own:
First: "Ein Brückenschaden wächst jahrelang unsichtbar; die Pensionierung eines Drittels der Ingenieure in \
zehn Jahren ist bekannt." Conclusion: "Das eine Risiko muss man suchen, das andere kann man nur noch \
verschlafen." follows: it compares the two on whether one can see them coming, and says what that means.
Same first sentence. Conclusion: "Bei Brücken ist der Schaden das Problem, bei Ingenieuren die \
Pensionierung." repeats: the two halves again, nothing concluded.
First: "Brücken werden alle sechs Jahre geprüft; die Ausbildung eines Ingenieurs dauert fünf Jahre." \
Conclusion: "Brücken sind streng geregelt, die Ausbildung ist dagegen lang." beside: how strictly \
something is regulated here, how long something takes there.
Same first sentence. Conclusion: "Bei Brücken zählt die Kontrolle, bei Ingenieuren die Geduld." beside: \
what matters for the one, what matters for the other, and nothing that holds of both.
First: "Eine Sanierung dauert drei Jahre, und in zehn Jahren fehlt ein Drittel der Ingenieure." Conclusion: \
"Die heutige Mannschaft schafft noch drei Sanierungen in Folge." follows: counting.
Same first sentence. Conclusion: "Deshalb müssen die Löhne der Ingenieure steigen." needs more: wages and a \
measure are nowhere in the sentence.
Same first sentence. Conclusion: "Die eigentliche Last liegt bei den Ingenieuren, nicht bei den Brücken." \
needs more: the sentence weighs nothing against anything.
First: "Ohne Messung weiss niemand, welche Brücke zuerst drankommt; wer ausbildet, muss heute entscheiden, \
wofür." Conclusion: "Wer ohne Messung ausbildet, entscheidet trotzdem: blind." follows: the rule of the one \
half applied to the decision in the other; that deciding without knowing is deciding blind needs no \
further fact.
First: "Brückenschäden wachsen jahrelang unsichtbar, und eine Ausbildung dauert fünf Jahre." Conclusion: \
"Wer wartet, bis der Mangel sichtbar ist, kommt in beiden Feldern zu spät." follows: in both, the effect \
shows years after the cause.
Same first sentence. Conclusion: "Ein Schaden von heute kann die Ausbildung der nächsten fünf Jahre \
gefährden." acts across: nothing says that damage in a bridge touches the training.
Same first sentence. Conclusion: "Wer die Brücken verantwortet, muss auch über die Ausbildung entscheiden." \
acts across.
Same first sentence. Conclusion: "Brückenschäden bleiben lange unsichtbar." repeats.

Answer with one JSON object with exactly these keys, in this order:
"first": the question that the conclusion answers about the thing of the one talk, in two to five words \
("whether one sees it coming", "how long it takes", "how strictly it is regulated"). "second": the question \
it answers about the thing of the other talk. A conclusion that says one thing of both at once ("in both \
fields ...", "whoever waits ...", "the team still manages ...") has that one question as "first" and as \
"second". An empty string where it says nothing about that talk's thing.
"same": true only if "first" and "second" are one and the same question, whatever the answers are ("the \
one has to be looked for, the other is known": whether one sees it coming, twice). False if they are two \
questions: then the verdict is "beside".
"new": what the conclusion says that the first sentence does not, in a few words (an empty string if \
nothing: then it repeats).
"missing": a fact that would have to be true for the conclusion to hold and that the first sentence does \
not contain, in a few words (an empty string if none). Not the conclusion itself in other words: the step \
from the sentence to the conclusion is no missing fact.
"across": the words of the conclusion that make the thing of one talk bear on the thing of the other, if \
the first sentence does not say so (an empty string if there are none).
"verdict": one of "follows", "needs more", "acts across", "repeats", "beside"."""

# Which of the conclusions that passed are worth showing. Each juror gets the candidates in another order.
# Measured on hand-labelled candidates: one juror alone picked a bad candidate about as often
# as a good one; that is why the checks come first and the jury only ranks what they let through.
JURY_SCHEMA = {
    "type": "object",
    "properties": {"best": {"type": "array", "items": {"type": "integer"}, "minItems": 1, "maxItems": 3}},
    "required": ["best"],
    "additionalProperties": False,
}

JURY_SYSTEM = """\
An audience has just heard {count} talks. An AI presents its own take on them, next to the takes of \
experienced people, and a discussion follows. You are given numbered candidates for that take. Each has \
what the talks said ("given") and what the AI concludes from it ("so").

Choose the three that are most worth the audience's time, the best first. Worth it is a conclusion that \
somebody who heard the talks did not already take home, that says something specific about these subjects, \
and that the panel could argue about. Not worth it: a conclusion that only says again what the speakers \
said, that would fit any talks, or that is vague ("is important", "is a process", "needs attention"). Do \
not choose two candidates that make the same point.

Answer with one JSON object with the key "best": the numbers of your three, the best first."""

REPAIR_SCHEMA = {
    "type": "object",
    "properties": {"text": {"type": "string", "maxLength": 400}},
    "required": ["text"],
    "additionalProperties": False,
}

REPAIR_SYSTEM = """\
A line of a slide was rejected: some of its words are covered by none of the claims it cites, or it is not \
written in the language of the slide. You write it again so that it says only what those claims say. Each \
claim comes with the passage of a transcript it rests on; the claims are all you know.

Keep what the line was trying to say as far as the claims carry it, and keep the limits the claims set: if a \
claim is about one case, some cases or a possibility, the line is too. It stays one full statement of at most \
{limit} words in {language}, plain and concrete. Names and technical terms stay as the claims spell them.

A line marked "grounds" says what one claim of each of two talks says, side by side, and nothing else: no \
judgement and no conclusion. A line marked "headline" is a question of at most ten words that its claims \
answer; it states nothing.

Answer with one JSON object with the key "text"."""

COMPARE_SCHEMA = {
    "type": "object",
    "properties": {"differs": {"type": "string", "maxLength": 200}, "same": {"type": "boolean"}},
    "required": ["differs", "same"],
    "additionalProperties": False,
}

# A translation is not judged against the claims a second time (measured: that turned down
# English lines whose German original had just passed, by chance of wording), but against its original.
COMPARE_SYSTEM = """\
You compare one line of a slide with its translation into {target}. The translation has to say what the \
original says: nothing added, nothing left out, not stronger and not weaker, and no statement turned into \
its opposite. Names and technical terms may stand as they are in either language. Style does not matter: \
another word order or a freer wording that means the same is the same.

Answer with one JSON object with exactly these keys, in this order: "differs", in a few words what the \
translation says that the original does not, or the original says and the translation does not (an empty \
string if they say the same); then "same", true or false."""

TRANSLATE_SCHEMA = {
    "type": "object",
    "properties": {
        "lines": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"line": {"type": "string"}, "text": {"type": "string"}},
                "required": ["line", "text"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["lines"],
    "additionalProperties": False,
}

TRANSLATE_SYSTEM = """\
You translate the lines of a slide from {source} into {target}. Answer with one JSON object with the key \
"lines": one entry per line, in the given order, with "line" (its id) and "text" (the translation).

Translate what is there: add nothing, leave nothing out, explain nothing, and do not make a line stronger or \
weaker than it is. Keep names and technical terms as they are written. Keep every line about as short as the \
original."""


def digest_messages(title: str, speakers: list[str], transcript: list[str], max_chars: int,
                    low: int = 8, high: int = 12, language: str = "de") -> list[dict]:
    """`transcript`: "[mm:ss] Speaker: text" lines of one talk; `language`: of the statements (the slide's)."""
    user = "\n".join([
        f"Talk title: {title or '(not given)'}",
        f"Speakers: {', '.join(speakers) or '(not given)'}",
        "",
        "Transcript:",
        TEXT_OPEN,
        *clip_lines(transcript, max_chars),
        TEXT_CLOSE,
    ])
    system = DIGEST_SYSTEM.format(low=low, high=high, language=LANGUAGE_NAMES.get(language, language))
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


def claim_lines(claims: list[dict]) -> list[str]:
    """Claims as the model reads them: "[A3] statement" and the quote underneath."""
    out = []
    for c in claims:
        out += [f"[{c['id']}] {c['statement']}", f'     "{c["quote"]}"']
    return out


def _talks_with_claims(talks: list[dict]) -> list[str]:
    parts = []
    for t in talks:
        parts += [f"Talk {t['letter']}: {t['title'] or '(no title)'} ({', '.join(t['speakers']) or 'speaker not given'})",
                  CLAIMS_LABEL, *claim_lines(t["claims"]), ""]
    return parts


def _spelling(language: str) -> str:
    return " Keep the spelling conventions of the claims (for example ss where they write ss)." if language == "de" else ""


def argue_messages(language: str, talks: list[dict], grounds_words: int, point_words: int) -> list[dict]:
    """`talks`: {"letter", "title", "speakers", "claims"} each."""
    name = LANGUAGE_NAMES.get(language, language)
    system = ARGUE_SYSTEM.format(count=len(talks), grounds_words=grounds_words, point_words=point_words, language=name,
                                 spelling=_spelling(language))
    user = "\n".join([*_talks_with_claims(talks), f"Write every \"given\" and every \"so\" in {name} ({language})."])
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


def synthesis_messages(language: str, talks: list[dict], bullet_words: int, again: str = "") -> list[dict]:
    """`again`: what was wrong with an earlier answer, said to the model so that it does better this time."""
    name = LANGUAGE_NAMES.get(language, language)
    system = SYNTHESIS_SYSTEM.format(count=len(talks), bullet_words=bullet_words, language=name, spelling=_spelling(language))
    parts = [*_talks_with_claims(talks), f"Write every bullet in {name} ({language})."]
    if again:
        parts += ["", again]
    return [{"role": "system", "content": system}, {"role": "user", "content": "\n".join(parts)}]


def jury_messages(count: int, candidates: list[dict]) -> list[dict]:
    """`candidates`: {"grounds", "text"} each, numbered from 1 in the given order."""
    user = "\n".join(f"{i + 1}. given: {c['grounds']}\n   so: {c['text']}" for i, c in enumerate(candidates))
    return [{"role": "system", "content": JURY_SYSTEM.format(count=count)}, {"role": "user", "content": user}]


def _line_with_claims(line: dict, claims: dict[str, dict], talks: list[dict] | None = None) -> list[str]:
    """`talks`: {"letter", "title", "speakers"} each: the names a line may use to point at a talk."""
    names = [f'{t["letter"]} = "{t.get("title") or "(no title)"}"'
             + (f' by {", ".join(t["speakers"])}' if t.get("speakers") else "") for t in talks or []]
    return [*([f"The talks: {'; '.join(names)}.", ""] if names else []),
            f"Line ({line['kind']}): {line['text']}", "Cited claims:",
            *claim_lines([claims[s] for s in line["sources"] if s in claims])]


def headline_messages(language: str, talks: list[dict], slide: dict, again: str = "") -> list[dict]:
    """`talks`: {"letter", "title", "speakers"} each; `slide`: the lines that passed the check."""
    name = LANGUAGE_NAMES.get(language, language)
    about = {t["letter"]: t for t in talks}
    parts = []
    for t in slide["talks"]:
        talk = about.get(t["talk"], {})
        parts += [f"Talk {t['talk']}: {talk.get('title') or '(no title)'}", *(f"- {b['text']}" for b in t["bullets"]), ""]
    parts += ["Synthesis:", *(f"- {p['text']}" for p in slide["synthesis"])] if slide["synthesis"] else ["(no synthesis points)"]     # the conclusions
    parts += ["", f"Write the headline in {name} ({language})."]
    if again:
        parts += ["", again]
    system = HEADLINE_SYSTEM.format(count=len(slide["talks"]), language=name, spelling=_spelling(language))
    return [{"role": "system", "content": system}, {"role": "user", "content": "\n".join(parts)}]


def check_messages(line: dict, claims: dict[str, dict], talks: list[dict] | None = None) -> list[dict]:
    """`line`: {"kind", "text", "sources"}; `claims`: id -> claim."""
    return [{"role": "system", "content": CHECK_SYSTEM},
            {"role": "user", "content": "\n".join(_line_with_claims(line, claims, talks))}]


def follows_messages(given: str, conclusion: str) -> list[dict]:
    """The grounds of a synthesis point and what the AI concludes from them."""
    return [{"role": "system", "content": FOLLOWS_SYSTEM},
            {"role": "user", "content": f"First sentence: {given}\nConclusion: {conclusion}"}]


def repair_messages(language: str, line: dict, claims: dict[str, dict], reason: str, limit: int,
                    talks: list[dict] | None = None, covered: bool = False) -> list[dict]:
    """`reason`: the words of the line that the check found in no claim; or, with `covered`, what else
    was wrong with the line (said as a sentence)."""
    name = LANGUAGE_NAMES.get(language, language)
    why = reason if covered else f"Not covered by these claims: {reason}"
    user = "\n".join([*_line_with_claims(line, claims, talks), "", why, "", f"Write the line again in {name} ({language})."])
    return [{"role": "system", "content": REPAIR_SYSTEM.format(limit=limit, language=name)}, {"role": "user", "content": user}]


def compare_messages(source: str, target: str, original: str, translation: str) -> list[dict]:
    """Does `translation` (in `target`) say what `original` (in `source`) says?"""
    a, b = LANGUAGE_NAMES.get(source, source), LANGUAGE_NAMES.get(target, target)
    return [{"role": "system", "content": COMPARE_SYSTEM.format(target=b)},
            {"role": "user", "content": f"Original ({a}): {original}\nTranslation ({b}): {translation}"}]


def translate_messages(source: str, target: str, lines: list[dict]) -> list[dict]:
    """`lines`: {"id", "text"} each."""
    system = TRANSLATE_SYSTEM.format(source=LANGUAGE_NAMES.get(source, source), target=LANGUAGE_NAMES.get(target, target))
    user = "\n".join(f"Line {line['id']}: {line['text']}" for line in lines)
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


# ---------------------------------------------------------------------------- small text helpers
def first_sentence(text: str, limit: int = 160) -> str:
    text = " ".join((text or "").split())
    m = re.search(r"(.+?[.!?])(\s|$)", text)
    s = m.group(1) if m else text
    return s if len(s) <= limit else s[:limit].rsplit(" ", 1)[0] + " …"


def short_caption(text: str, words: int = 6) -> str:
    """The first words of a text: the caption when the model gave none."""
    parts = first_sentence(text).rstrip(".!?… ").split()
    return " ".join(parts[:words]) + (" …" if len(parts) > words else "")


def one_line(value, limit: int) -> str:
    """Any value as one line of at most `limit` characters, cut at a word."""
    if isinstance(value, (list, tuple)):
        value = " ".join(str(v) for v in value if isinstance(v, (str, int, float)))
    if not isinstance(value, (str, int, float)) or isinstance(value, bool):
        return ""
    text = " ".join(str(value).split())
    if len(text) <= limit:
        return text
    return text[:max(1, limit - 2)].rsplit(" ", 1)[0].rstrip(" ,;:") + " …"
