"""The synthesis slide: the guards that keep it to what was said, and the order of the calls (no model)."""
import asyncio
import json
import re

import pytest

from livestory import prompts
from livestory.llm import FakeLLM, LLMError
from livestory.synthesis import (Options, Talk, candidates, check_verdict, follows_verdict, ground, looks_like,
                                 make_synthesis, points_only, repair_slide, shown, slide_lines, spoken_sections,
                                 talk_from_export, translated, with_texts, without)

LINES_A = ["[00:05] Anna: Angreifer können verschlüsselte Daten schon heute abgreifen, speichern und später entschlüsseln.",
           "[00:20] Anna: Dieses Vorgehen heisst harvest now, decrypt later. Betroffen sind alle Informationen, die lange vertraulich bleiben müssen.",
           "[01:10] Anna: Die neuen Verfahren sind standardisiert, und die Migration muss mit einem Inventar beginnen."]
LINES_B = ["[00:03] Ben: Ein Modell lässt sich täuschen, wenn jemand die Trainingsdaten gezielt verfälscht.",
           "[00:40] Ben: Wer ein Modell einsetzt, muss wissen, woher seine Daten kommen und wer sie verändern konnte.",
           "[02:00] Ben: Der Mensch behält die Verantwortung für das, was das System entscheidet."]
GROUNDS = "Die Migration beginnt mit einem Inventar; wer ein Modell einsetzt, muss wissen, woher seine Daten kommen."
SO = "In beiden Feldern kommt das Wissen über den eigenen Bestand zuerst."
POINT = {"id": "S-1", "text": SO, "grounds": GROUNDS, "sources": ["A3", "B2"], "move": "same mechanism"}


def fresh_talks() -> list[Talk]:
    return [Talk("A", "s1", "Quantum", ["Anna"], LINES_A, 40), Talk("B", "s2", "AI", ["Ben"], LINES_B, 40)]


def talks() -> list[Talk]:
    a, b = fresh_talks()
    a.claims = [{"id": f"A{i}", "statement": f"a{i}", "quote": "q", "time": "00:05", "exact": True} for i in (1, 2, 3)]
    b.claims = [{"id": f"B{i}", "statement": f"b{i}", "quote": "q", "time": "00:03", "exact": True} for i in (1, 2, 3)]
    return [a, b]


def slide_answer(**changes) -> dict:
    answer = {
        "talks": [{"talk": "A", "bullets": [{"text": f"Aussage A {i}", "sources": [f"A{i}"]} for i in (1, 2, 3)]},
                  {"talk": "B", "bullets": [{"text": f"Aussage B {i}", "sources": [f"B{i}"]} for i in (1, 2, 3)]}],
    }
    answer.update(changes)
    return answer


def slide_with_point() -> dict:
    slide, _ = repair_slide(slide_answer(), talks(), Options())
    return {**slide, "synthesis": [dict(POINT)]}


# ------------------------------------------------------------------ guard 1: quotes
def test_a_claim_is_kept_only_if_its_quote_is_in_the_transcript():
    kept, dropped = ground([
        {"statement": "Daten werden heute abgegriffen.", "quote": "Angreifer können verschlüsselte Daten schon heute abgreifen, speichern"},
        {"statement": "Erfunden.", "quote": "Quantencomputer brechen RSA in wenigen Stunden vollständig auf"},
        {"statement": "Zu kurz.", "quote": "harvest now"},
        {"statement": "", "quote": "Die neuen Verfahren sind standardisiert, und die Migration"},
        "not a claim",
    ], LINES_A)
    assert [(c["statement"], c["time"], c["exact"]) for c in kept] == [("Daten werden heute abgegriffen.", "00:05", True)]
    assert [d["reason"].split(" (")[0] for d in dropped] == ["quote is not in the transcript", "quote too short to look up",
                                                             "no statement", "no statement"]


def test_a_quote_may_differ_in_casing_punctuation_and_a_word():
    kept, dropped = ground([
        {"statement": "Name des Vorgehens.", "quote": "dieses vorgehen heißt Harvest Now Decrypt Later betroffen sind alle Informationen"},
        {"statement": "Ein Wort fehlt.", "quote": "Betroffen sind alle Informationen, die lange vertraulich bleiben"},
        {"statement": "Zusammengesetzt aus Fremdem.", "quote": "Betroffen sind alle Quantencomputer, die lange Daten abgreifen müssen heute"},
    ], LINES_A)
    assert [c["statement"] for c in kept] == ["Name des Vorgehens.", "Ein Wort fehlt."]
    assert kept[0]["time"] == "00:20" and len(dropped) == 1


def test_the_same_quote_does_not_carry_two_claims():
    quote = "Die neuen Verfahren sind standardisiert, und die Migration muss mit einem Inventar beginnen"
    kept, dropped = ground([{"statement": "Eins.", "quote": quote}, {"statement": "Zwei.", "quote": quote + "."}], LINES_A)
    assert len(kept) == 1 and dropped[0]["reason"] == "the same quote as an earlier claim"


# ------------------------------------------------------------------ guard 2: sources
def test_a_candidate_rests_on_one_claim_from_each_of_two_talks():
    raw = {"candidates": [
        {"move": "together", "first": "A1", "second": "[b3]", "given": "Beides gilt.", "so": "Also folgt etwas."},
        {"move": "rule", "first": "A1", "second": "A2", "given": "Nur aus einem Vortrag.", "so": "Also nichts."},
        {"move": "nonsense", "first": "A2", "second": "B9", "given": "Den Beleg gibt es nicht.", "so": "Also nichts."},
        {"move": "difference", "first": "B2", "second": "A2", "given": "Hier so, dort anders.", "so": "nothing"},      # said so itself
        {"move": "difference", "first": "A3", "second": "B1", "given": " ".join(["lang"] * 60), "so": "Zu lang."},
        {"move": "erfunden", "first": "A3", "second": "B1", "given": "Das Maß ist groß.", "so": "Es heißt gut."},
        "not a candidate"]}
    found, problems = candidates(raw, talks(), Options())
    assert found == [{"move": "together", "grounds": "Beides gilt.", "text": "Also folgt etwas.", "sources": ["A1", "B3"]},
                     {"move": "", "grounds": "Das Mass ist gross.", "text": "Es heisst gut.", "sources": ["A3", "B1"]}]
    assert len(problems) == 3                      # one talk only, a claim that does not exist, too long


def test_a_slide_keeps_its_lines_and_numbers_them():
    slide, problems = repair_slide(json.dumps(slide_answer()), talks(), Options())
    assert problems == []
    assert [b["id"] for t in slide["talks"] for b in t["bullets"]] == ["A-1", "A-2", "A-3", "B-1", "B-2", "B-3"]
    assert slide["headline"] == "" and slide["synthesis"] == []      # both are added later
    slide = {**slide, "synthesis": [dict(POINT)]}
    # a synthesis point is two lines: what the talks said, and what the AI concludes from it
    assert [(x["id"], x["kind"]) for x in slide_lines(slide)][-2:] == [("S-1G", "grounds"), ("S-1", "synthesis")]
    assert slide_lines(slide)[-2]["text"] == GROUNDS and slide_lines(slide)[-1]["sources"] == ["A3", "B2"]
    lines = slide_lines({**slide, "headline": "Was muss man zuerst wissen?"})
    # the headline is the question the whole slide answers: it rests on the sources of all its lines
    assert lines[-1] == {"id": "H", "kind": "headline", "text": "Was muss man zuerst wissen?",
                         "sources": ["A1", "A2", "A3", "B1", "B2", "B3"]}


def test_a_bullet_may_cite_its_own_talk_only_and_sources_must_exist():
    answer = slide_answer()
    answer["talks"][0]["bullets"][0]["sources"] = ["B1"]             # another talk's claim
    answer["talks"][0]["bullets"][1]["sources"] = ["A9"]             # no such claim
    answer["talks"][0]["bullets"][2]["sources"] = "[a3], A3"         # written loosely: understood
    slide, problems = repair_slide(answer, talks(), Options())
    assert [(b["id"], b["sources"]) for b in slide["talks"][0]["bullets"]] == [("A-1", ["A3"])]
    assert len(problems) == 2


def test_a_line_that_does_not_fit_the_screen_is_dropped_and_a_talk_needs_a_bullet():
    answer = slide_answer()
    answer["talks"][1]["bullets"][0]["text"] = " ".join(["lang"] * 40)
    slide, problems = repair_slide(answer, talks(), Options())
    assert len(slide["talks"][1]["bullets"]) == 2 and len(problems) == 1
    answer["talks"][1]["bullets"] = []
    with pytest.raises(LLMError, match="no usable bullet for talk B"):
        repair_slide(answer, talks(), Options())


def test_three_bullets_and_a_reserve():
    answer = slide_answer()
    answer["talks"][0]["bullets"] += [{"text": "Vierter", "sources": ["A1"]}, {"text": "Fünfter", "sources": ["A2"]}]
    slide, _ = repair_slide(answer, talks(), Options())
    assert [b["id"] for b in slide["talks"][0]["bullets"]] == ["A-1", "A-2", "A-3", "A-4"]
    # the screen has three: the reserve is there for the case that the check drops one
    assert [b["id"] for b in shown(slide)["talks"][0]["bullets"]] == ["A-1", "A-2", "A-3"]
    assert [b["id"] for b in shown(without(slide, {"A-2"}))["talks"][0]["bullets"]] == ["A-1", "A-3", "A-4"]


# ------------------------------------------------------------------ what is left after the check
def test_a_slide_can_lose_lines_but_not_all_bullets_of_a_talk():
    slide = slide_with_point()
    left = without(with_texts(slide, {"A-1": "Neu gefasst"}), {"A-2", "S-1", "H"})
    assert [(b["id"], b["text"]) for b in left["talks"][0]["bullets"]] == [("A-1", "Neu gefasst"), ("A-3", "Aussage A 3")]
    assert left["synthesis"] == [] and left["headline"] == ""
    # a point goes with its grounds as with its conclusion, and each of the two can be reworded
    assert without(slide, {"S-1G"})["synthesis"] == []
    changed = with_texts(slide, {"S-1G": "Anders begründet", "S-1": "Anders geschlossen"})["synthesis"][0]
    assert (changed["grounds"], changed["text"], changed["sources"]) == ("Anders begründet", "Anders geschlossen", ["A3", "B2"])
    with pytest.raises(LLMError, match="no bullet of talk A"):
        without(slide, {"A-1", "A-2", "A-3"})


def test_translation_keeps_ids_and_sources_and_must_be_complete():
    slide = {**slide_with_point(), "headline": "Was muss man zuerst wissen?"}
    lines = slide_lines(slide)
    english = translated(slide, {"lines": [{"line": x["id"], "text": "en: " + x["text"]} for x in lines]})
    assert english["headline"].startswith("en: ") and english["synthesis"][0]["sources"] == ["A3", "B2"]
    assert english["synthesis"][0]["grounds"] == "en: " + GROUNDS and english["synthesis"][0]["text"] == "en: " + SO
    assert [b["id"] for t in english["talks"] for b in t["bullets"]] == [b["id"] for t in slide["talks"] for b in t["bullets"]]
    with pytest.raises(LLMError, match="translation lacks S-1G"):
        translated(slide, {"lines": [{"line": x["id"], "text": "x"} for x in lines if x["id"] != "S-1G"]})


def test_the_language_of_a_text_is_told_by_its_commonest_words():
    german = ["Angriffe können korrekt gebaute Modelle täuschen, und die Toolbox ist offen für alle, die sie nutzen wollen"]
    english = ["Attacks can fool correctly built models, and the toolbox is open for all of those who want to use it"]
    assert looks_like("de", german) and not looks_like("de", english)
    assert looks_like("en", english) and not looks_like("en", german)
    assert looks_like("de", ["Zu kurz"]) and looks_like("fr", english)       # cannot tell: no objection


# ------------------------------------------------------------------ the calls in order
class Scripted:
    """A language model for tests: each kind of call is answered by a function of its tag and prompt."""

    def __init__(self, **answers):
        self.answers = answers                     # name -> answer, or function (tag, user message, how often asked) -> answer
        self.calls: list[tuple[str, dict]] = []
        self.prompts: dict[str, str] = {}
        self.systems: dict[str, str] = {}
        self.count: dict[str, int] = {}

    async def complete_json(self, messages, schema, *, name, tag="", **options):
        self.calls.append((tag, options))
        self.prompts[tag] = messages[-1]["content"]
        self.systems[tag] = messages[0]["content"]
        self.count[tag] = self.count.get(tag, 0) + 1
        answer = self.answers[name]
        if callable(answer):
            answer = answer(tag, messages[-1]["content"], self.count[tag])
        if isinstance(answer, Exception):
            raise answer
        return json.dumps(answer, ensure_ascii=False)

    def tags(self, prefix: str = "") -> list[str]:
        return [tag for tag, _ in self.calls if tag.startswith(prefix)]


def digest(tag, user, n):
    lines = LINES_A if tag == "digest A" else LINES_B
    return {"claims": [{"statement": f"Aussage {i + 1}", "quote": line.split(": ", 1)[1]} for i, line in enumerate(lines)]}


def argue(tag, user, n):
    return {"candidates": [{"move": "same mechanism", "first": "A3", "second": "B2", "given": GROUNDS, "so": SO}]}


FOLLOWS = {"first": "was zuerst kommt", "second": "was zuerst kommt", "same": True, "new": "der Bestand zuerst",
           "missing": "", "across": "", "verdict": "follows"}


def translate(tag, user, n):
    return {"lines": [{"line": x, "text": f"English {x}"} for x in re.findall(r"^Line (\S+):", user, flags=re.MULTILINE)]}


def supported(*but: str):
    """A check that accepts every line except those whose text contains one of `but`."""
    def check(tag, user, n):
        line = next(x for x in user.splitlines() if x.startswith("Line ("))
        found = next((word for word in but if word in line), "")
        return {"uncovered": found, "supported": not found}
    return check


def model(**changes) -> Scripted:
    answers = {"digest": digest, "argue": argue, "synthesis": slide_answer(), "check": supported(), "follows": FOLLOWS,
               "jury": {"best": [1]}, "headline": {"headline": "Was muss man zuerst wissen?"},
               "compare": {"differs": "", "same": True},
               "repair": lambda tag, user, n: {"text": "Neu gefasst und kürzer"}, "translate": translate}
    answers.update(changes)
    return Scripted(**answers)


def test_digest_write_conclude_check_translate():
    llm = model()
    steps = []

    async def step(name):
        steps.append(name)

    result = asyncio.run(make_synthesis(llm, fresh_talks(), Options(argue_runs=1), step))
    assert [tag for tag, _ in llm.calls][:2] == ["digest A", "digest B"]
    bullets = ("A-1", "A-2", "A-3", "B-1", "B-2", "B-3")
    # the grounds of the candidate and the bullets are checked against their claims, then the headline written from them
    assert sorted(llm.tags("check")) == sorted(["check L-1", "check H"] + [f"check {x}" for x in bullets])
    # the conclusion is judged against its grounds alone: the claims are not in that prompt
    assert llm.tags("follows") == ["follows L-1"] and llm.prompts["follows L-1"] == f"First sentence: {GROUNDS}\nConclusion: {SO}"
    assert not llm.tags("jury") and not llm.tags("repair")         # one point passed: nothing to choose between
    assert llm.tags("compare") == [f"compare en {x}" for x in (*bullets, "S-1G", "S-1", "H")]
    assert llm.prompts["compare en S-1"] == f"Original (German): {SO}\nTranslation (English): English S-1"
    order = llm.tags()
    assert order.index("argue 1") < order.index("check L-1") < order.index("follows L-1") < order.index("headline")
    assert order.index("synthesis") < order.index("check A-1") < order.index("headline") < order.index("check H") < order.index("translate en")
    # the headline asks what the conclusions answer; what they rest on is not its business
    assert "- Aussage A 1" in llm.prompts["headline"] and f"- {SO}" in llm.prompts["headline"] and GROUNDS not in llm.prompts["headline"]
    assert result["versions"]["de"]["headline"] == "Was muss man zuerst wissen?" and result["versions"]["en"]["headline"] == "English H"
    options = dict(llm.calls)
    assert options["argue 1"]["thinking"] is False and options["argue 1"]["temperature"] == 0.4
    assert options["follows L-1"]["temperature"] == 0.0 and options["check L-1"]["temperature"] == 0.0
    assert steps == ["reading the talks", "writing the slide and looking for what follows from the talks",
                     "checking what the synthesis rests on", "choosing the points of the synthesis", "translating into English"]
    assert set(result["versions"]) == {"de", "en"} and result["rejected"] == [] and result["dropped"] == []
    assert sorted(result["claims"]) == ["A1", "A2", "A3", "B1", "B2", "B3"] and result["claims"]["B3"]["time"] == "02:00"
    assert result["versions"]["de"]["synthesis"] == [POINT]
    assert result["links"] == [{"id": "L-1", "kind": "same mechanism", "text": SO, "grounds": GROUNDS, "sources": ["A3", "B2"],
                                "score": 0, "by": ""}]
    english = result["versions"]["en"]["synthesis"][0]
    assert (english["grounds"], english["text"], english["sources"]) == ("English S-1G", "English S-1", ["A3", "B2"])
    # everything after the digest is written from the claims, never from the transcripts
    for tag in ("argue 1", "synthesis"):
        assert "[A1] Aussage 1" in llm.prompts[tag] and "[00:05]" not in llm.prompts[tag]
    # the check is told which names only point at a talk
    assert llm.prompts["check L-1"].startswith('The talks: A = "Quantum" by Anna; B = "AI" by Ben.\n\nLine (grounds): Die Migration beginnt')
    assert "[B2] Aussage 2" in llm.prompts["check L-1"]
    assert "synthesis: 1 candidates, 1 whose grounds are covered by their claims, 1 whose conclusion follows as well" in result["notes"]


def test_a_rejected_line_is_written_again_once_and_dropped_if_rejected_again():
    def repair(tag, user, n):
        assert "Not covered by these claims: " in user
        return {"text": "Aussage A 2, vorsichtiger" if tag == "repair A-2" else "immer noch erfunden"}

    llm = model(check=supported("Aussage A 2", "Aussage B 1", "erfunden"), repair=repair)
    result = asyncio.run(make_synthesis(llm, fresh_talks(), Options(argue_runs=1)))
    slide = result["versions"]["de"]
    assert llm.tags("repair") == ["repair A-2", "repair B-1"] and llm.count["check A-2"] == 2
    # A-2 came back with the same uncovered words and is gone; B-1 was rewritten into something else that is rejected too
    assert [b["id"] for t in slide["talks"] for b in t["bullets"]] == ["A-1", "A-3", "B-2", "B-3"]
    assert [(r["id"], r["kept"], r["rewritten"]) for r in result["rejected"]] == [("A-2", False, "Aussage A 2, vorsichtiger"),
                                                                              ("B-1", False, "immer noch erfunden")]
    assert [b["id"] for t in result["versions"]["en"]["talks"] for b in t["bullets"]] == ["A-1", "A-3", "B-2", "B-3"]

    llm = model(check=supported("Aussage B 3"), repair=lambda tag, user, n: {"text": "Der Mensch entscheidet"})
    result = asyncio.run(make_synthesis(llm, fresh_talks(), Options(argue_runs=1)))
    assert result["versions"]["de"]["talks"][1]["bullets"][2] == {"id": "B-3", "text": "Der Mensch entscheidet", "sources": ["B3"]}
    assert result["rejected"][0]["kept"] is True and result["rejected"][0]["reason"] == "Aussage B 3"


def test_grounds_that_say_more_than_their_claims_are_rewritten_or_the_point_is_gone():
    # what a point rests on is a line like any other: rewritten once, and the conclusion is then judged against the new wording
    llm = model(check=supported("Inventar"), repair=lambda tag, user, n: {"text": "Zuerst kommt in beiden Feldern eine Liste."})
    result = asyncio.run(make_synthesis(llm, fresh_talks(), Options(argue_runs=1)))
    point = result["versions"]["de"]["synthesis"][0]
    assert (point["grounds"], point["text"]) == ("Zuerst kommt in beiden Feldern eine Liste.", SO)
    assert llm.prompts["follows L-1"].startswith("First sentence: Zuerst kommt in beiden Feldern eine Liste.\n")
    assert [(r["id"], r["kind"], r["kept"]) for r in result["rejected"]] == [("L-1", "grounds", True)]

    llm = model(check=supported("Inventar"), repair=lambda tag, user, n: {"text": ""})
    result = asyncio.run(make_synthesis(llm, fresh_talks(), Options(argue_runs=1)))
    assert result["links"] == [] and result["versions"]["de"]["synthesis"] == [] and not llm.tags("follows")
    assert any("the slide has the talks only" in note for note in result["notes"])
    assert [len(t["bullets"]) for t in result["versions"]["de"]["talks"]] == [3, 3]
    assert result["versions"]["de"]["headline"] == "Was muss man zuerst wissen?"       # asked of the bullets alone


def test_a_conclusion_has_to_follow_from_its_grounds():
    ok = dict(FOLLOWS)
    assert follows_verdict(ok) == {"supported": True, "reason": ""}
    assert follows_verdict({**ok, "verdict": "vielleicht"}) is None
    # it only repeats, or says one thing about the one talk and another about the other
    assert follows_verdict({**ok, "new": ""}) == {"supported": False, "reason": "The conclusion only says again what its grounds say."}
    assert follows_verdict({**ok, "verdict": "repeats"})["supported"] is False
    for answer in ({**ok, "same": False}, {**ok, "second": ""}, {**ok, "verdict": "beside"}):
        assert follows_verdict(answer)["reason"].startswith("The conclusion only places two statements side by side")
    # what the model names on the way counts, whatever verdict it writes after it
    assert follows_verdict({**ok, "across": "nutzt die Migration"})["reason"].endswith("it ties the two talks together (nutzt die Migration)")
    assert follows_verdict({**ok, "missing": "was es kostet"})["reason"].endswith("it needs more (was es kostet)")
    assert follows_verdict({**ok, "verdict": "needs more"})["reason"].endswith("it needs more")
    assert follows_verdict({**ok, "verdict": "acts across"})["supported"] is False

    # in the pipeline: the candidate is dropped, not rewritten, and the slide goes out with the talks only
    llm = model(follows={**FOLLOWS, "across": "nutzt", "verdict": "acts across"})
    result = asyncio.run(make_synthesis(llm, fresh_talks(), Options(argue_runs=1)))
    assert result["links"] == [] and result["versions"]["de"]["synthesis"] == [] and not llm.tags("repair")
    assert [(r["id"], r["kind"], r["text"], r["kept"], r["rewritten"]) for r in result["rejected"]] == [("L-1", "conclusion", SO, False, None)]
    assert result["rejected"][0]["reason"] == "The conclusion does not follow from its grounds: it ties the two talks together (nutzt)"
    assert "synthesis: 1 candidates, 1 whose grounds are covered by their claims, 0 whose conclusion follows as well" in result["notes"]

    # a conclusion in another language is turned down without a model
    english = {"move": "rule", "first": "A1", "second": "B1", "so": "This follows from both of them without doubt",
               "given": "Die Daten werden heute abgegriffen und das Modell wird später getäuscht."}
    llm = model(argue=lambda tag, user, n: {"candidates": [*argue(tag, user, n)["candidates"], english]})
    result = asyncio.run(make_synthesis(llm, fresh_talks(), Options(argue_runs=1)))
    assert llm.tags("follows") == ["follows L-1"] and [x["id"] for x in result["links"]] == ["L-1"]
    assert result["rejected"][0]["id"] == "L-2" and "not written in German" in result["rejected"][0]["reason"]


def test_candidates_of_several_runs_are_pooled_and_a_jury_ranks_what_passed():
    pairs = [("A1", "B1"), ("A2", "B2"), ("A3", "B3"), ("A1", "B2"), ("A2", "B3"), ("A3", "B1")]

    def argue_many(tag, user, n):
        mine = pairs[:3] if tag == "argue 1" else pairs[3:]
        again = {"move": "rule", "first": "A1", "second": "B1", "given": "Noch einmal A1 und B1.", "so": "Zweiter Schluss A1 B1."}
        return {"candidates": [{"move": "together", "first": a, "second": b, "given": f"Grundlage {a} {b}.", "so": f"Schluss {a} {b}."}
                               for a, b in mine] + [again]}

    def jury(tag, user, n):
        number = {so: int(k) for k, so in re.findall(r"^(\d+)\. given: .*\n   so: (.*)$", user, flags=re.MULTILINE)}
        return {"best": [number["Schluss A3 B3."], number["Zweiter Schluss A1 B1."], number["Schluss A2 B2."]]}

    llm = model(argue=argue_many, jury=jury,
                follows=lambda tag, user, n: {**FOLLOWS, "missing": "etwas", "verdict": "needs more"} if tag == "follows L-2" else FOLLOWS)
    result = asyncio.run(make_synthesis(llm, fresh_talks(), Options(argue_runs=2)))
    assert llm.tags("argue") == ["argue 1", "argue 2"]
    assert dict(llm.calls)["argue 1"]["temperature"] == 0.4 and dict(llm.calls)["argue 2"]["temperature"] == 0.7
    # pooled in turn (the first of each run first), the same candidate from two runs once: seven, of which L-2 does not follow
    assert "synthesis: 7 candidates, 7 whose grounds are covered by their claims, 6 whose conclusion follows as well" in result["notes"]
    assert [(r["id"], r["kind"]) for r in result["rejected"]] == [("L-2", "conclusion")]
    # two ballots, each with the candidates in another order
    assert llm.tags("jury") == ["jury 1", "jury 2"] and llm.prompts["jury 1"] != llm.prompts["jury 2"]
    assert llm.prompts["jury 1"].count(" given: ") == 6 and "Schluss A1 B2." not in llm.prompts["jury 1"]
    # by the ballots; behind them the ones nobody chose; of two candidates on the same two claims the better one only
    assert [(x["text"], x["score"]) for x in result["links"]] == [
        ("Schluss A3 B3.", 6), ("Zweiter Schluss A1 B1.", 4), ("Schluss A2 B2.", 2), ("Schluss A2 B3.", 0), ("Schluss A3 B1.", 0)]
    points = result["versions"]["de"]["synthesis"]
    assert [(x["id"], x["text"]) for x in points] == [("S-1", "Schluss A3 B3."), ("S-2", "Zweiter Schluss A1 B1."), ("S-3", "Schluss A2 B2."),
                                                      ("S-4", "Schluss A2 B3."), ("S-5", "Schluss A3 B1.")]
    assert points[1]["grounds"] == "Noch einmal A1 und B1." and points[1]["move"] == "rule"
    # three are the slide and what the headline is about; the two behind them are a reserve, translated like the rest
    assert "- Schluss A2 B2." in llm.prompts["headline"] and "Schluss A2 B3." not in llm.prompts["headline"]
    assert "Line S-5G: Grundlage A3 B1." in llm.prompts["translate en"] and len(result["versions"]["en"]["synthesis"]) == 5


def test_the_synthesis_is_read_as_grounds_then_conclusion_and_only_what_is_on_the_screen():
    slide = slide_with_point()
    slide["synthesis"] = [{**POINT, "id": f"S-{i}", "grounds": f"Grundlage {i}", "text": f"Schluss {i}"} for i in range(1, 6)]
    synthesis = {"versions": {"de": slide}, "hidden": ["S-2", "A-1"],
                 "talks": [{"letter": "A", "title": "Quantum", "speakers": ["Anna"]}, {"letter": "B", "title": "AI", "speakers": ["Ben"]}]}
    parts = dict(spoken_sections(synthesis, "de"))
    # the first three points that are not hidden: the reserve has moved up
    assert parts["synthesis"] == "Synthese. Grundlage 1. Schluss 1. Grundlage 3. Schluss 3. Grundlage 4. Schluss 4."
    assert parts["talk:A"] == "Quantum, Anna. Aussage A 2. Aussage A 3."
    slide["synthesis"] = [{"id": "S-1", "text": "Ein Punkt von früher", "sources": ["A1", "B1"]}]      # made before points had grounds
    assert dict(spoken_sections(synthesis, "de"))["synthesis"] == "Synthese. Ein Punkt von früher."


def test_two_models_share_the_work():
    reader, writer = model(), model()
    asyncio.run(make_synthesis(reader, fresh_talks(), Options(argue_runs=2), writer=writer))
    # the one reads the talks, looks for what follows from them and judges; the other writes
    assert {tag.split()[0] for tag in reader.tags()} == {"digest", "argue", "check", "follows", "compare"}
    assert {tag.split()[0] for tag in writer.tags()} == {"synthesis", "headline", "translate"}
    assert reader.tags("argue") == ["argue 1", "argue 2"]

    def two(tag, user, n):                         # a second candidate: now there is something to choose, and both choose
        other = {"move": "together", "first": "A1", "second": "B1", "given": "Grundlage A1 B1.", "so": "Schluss A1 B1."}
        return {"candidates": [*argue(tag, user, n)["candidates"], other]}

    reader, writer = model(argue=two), model()
    asyncio.run(make_synthesis(reader, fresh_talks(), Options(argue_runs=1), writer=writer))
    assert reader.tags("jury") == ["jury 1", "jury 3"] and writer.tags("jury") == ["jury 2", "jury 4"]


def test_no_slide_when_the_quotes_are_not_in_the_talk_or_a_talk_keeps_no_bullet():
    invented = {"claims": [{"statement": "x", "quote": "das hat in diesem Vortrag wirklich niemand jemals gesagt"}] * 5}
    with pytest.raises(LLMError, match="talk A: only 0 claims"):
        asyncio.run(make_synthesis(model(digest=lambda tag, user, n: invented if tag == "digest A" else digest(tag, user, n)),
                                   fresh_talks(), Options(argue_runs=1)))
    with pytest.raises(LLMError, match="no bullet of talk A"):
        asyncio.run(make_synthesis(model(check=supported("Aussage A", "Neu gefasst")), fresh_talks(), Options(argue_runs=1)))


def test_the_reserve_bullet_moves_up_when_one_of_the_three_is_dropped():
    answer = slide_answer()
    answer["talks"][0]["bullets"].append({"text": "Aussage A 4", "sources": ["A1"]})
    answer["talks"][1]["bullets"].append({"text": "Aussage B 4", "sources": ["B1"]})
    llm = model(synthesis=answer, check=supported("Aussage A 2", "Neu gefasst"))
    result = asyncio.run(make_synthesis(llm, fresh_talks(), Options(argue_runs=1)))
    assert "check A-4" in llm.tags("check") and "check B-4" in llm.tags("check")
    for slide in result["versions"].values():
        assert [b["id"] for b in slide["talks"][0]["bullets"]] == ["A-1", "A-3", "A-4"]      # the reserve took the place
        assert [b["id"] for b in slide["talks"][1]["bullets"]] == ["B-1", "B-2", "B-3"]      # not needed: not shown
    assert "English B-4" not in json.dumps(result["versions"]["en"]) and "Line B-4" not in llm.prompts["translate en"]


def test_a_single_line_in_another_language_is_written_again_without_asking_the_check():
    answer = slide_answer()
    answer["talks"][0]["bullets"][0]["text"] = "Die Aussage A 1 ist nicht nur eine Aussage"      # so that the slide as a whole reads as German
    answer["talks"][1]["bullets"][1]["text"] = "Attackers store data and decrypt it later"

    def repair(tag, user, n):
        assert "The line is not written in German. Say the same in German." in user and "Not covered" not in user
        return {"text": "Angreifer speichern Daten und entschlüsseln sie später"}

    llm = model(synthesis=answer, repair=repair)
    result = asyncio.run(make_synthesis(llm, fresh_talks(), Options(argue_runs=1)))
    assert llm.tags("synthesis") == ["synthesis"] and llm.tags("repair") == ["repair B-2"]
    assert llm.count["check B-2"] == 1                           # only the rewrite went to the model
    assert result["versions"]["de"]["talks"][1]["bullets"][1]["text"] == "Angreifer speichern Daten und entschlüsseln sie später"
    assert result["rejected"][0]["kept"] is True and "not written in German" in result["rejected"][0]["reason"]


def test_words_that_only_point_at_the_talks_are_never_what_a_line_lacks():
    named = [{"letter": "A", "title": "Quantum", "speakers": ["Dr. Anna Muster"]}, {"letter": "B", "title": "AI", "speakers": ["Ben"]}]
    for words in ("Beide betonen", "In beiden Fällen", "In beiden Talks", "Muster", "Dr. Anna Muster, Ben", "beim Quantum Talk", "both talks"):
        assert points_only(words, named), words
    for words in ("massiv", "In beiden Fällen entsteht der Schaden sofort", "Beide fordern", "Meier", ""):
        assert not points_only(words, named), words
    assert check_verdict({"uncovered": "", "supported": True}) == {"supported": True, "reason": ""}
    assert check_verdict({"uncovered": "massiv", "supported": True}) == {"supported": False, "reason": "massiv"}
    assert check_verdict({"uncovered": ""}) is None
    # the check called the line unsupported for such words alone: the verdict is turned round here
    assert check_verdict({"uncovered": "Beide betonen", "supported": False}, named) == {"supported": True, "reason": ""}
    assert check_verdict({"uncovered": "Beide betonen", "supported": False}) == {"supported": True, "reason": ""}
    assert check_verdict({"uncovered": "Muster", "supported": False})["supported"] is False        # no talks given: a name counts


def test_claims_in_another_language_are_asked_for_again():
    english = "The attackers can store the data today and this is what they will decrypt with it later on"

    def digest_wrong(tag, user, n):
        answer = digest(tag.removesuffix(" again"), user, n)
        if tag == "digest B":
            for c in answer["claims"]:
                c["statement"] = english
        return answer

    llm = model(digest=digest_wrong)
    result = asyncio.run(make_synthesis(llm, fresh_talks(), Options(argue_runs=1)))
    assert llm.tags("digest") == ["digest A", "digest B", "digest B again"]
    assert "has to be written in German" in llm.prompts["digest B again"]
    assert result["claims"]["B1"]["statement"] == "Aussage 1" and any("asked again" in n for n in result["notes"])


def test_a_check_that_gives_no_verdict_counts_against_the_line():
    def check(tag, user, n):
        return LLMError("timeout") if tag == "check B-2" else {"uncovered": "", "supported": True}

    llm = model(check=check)
    result = asyncio.run(make_synthesis(llm, fresh_talks(), Options(argue_runs=1)))
    assert llm.count["check B-2"] == 4                           # twice for the line, twice for its rewrite
    assert [b["id"] for b in result["versions"]["de"]["talks"][1]["bullets"]] == ["B-1", "B-3"]
    assert "the check gave no verdict" in result["rejected"][0]["reason"]
    # and so for a conclusion: asked twice, then the point is gone
    llm = model(follows=LLMError("timeout"))
    result = asyncio.run(make_synthesis(llm, fresh_talks(), Options(argue_runs=1)))
    assert llm.count["follows L-1"] == 2 and result["versions"]["de"]["synthesis"] == []
    assert "the check gave no verdict" in result["rejected"][0]["reason"]


def test_a_slide_in_the_wrong_language_is_asked_for_again():
    english = slide_answer()
    for t in english["talks"]:
        for b in t["bullets"]:
            b["text"] = "The attackers can store the data and this is what they will do with it"

    def write(tag, user, n):
        return english if tag == "synthesis" else slide_answer()

    llm = model(synthesis=write)
    result = asyncio.run(make_synthesis(llm, fresh_talks(), Options(argue_runs=1)))
    assert llm.tags("synthesis") == ["synthesis", "synthesis again"] and "not written in German" in llm.prompts["synthesis again"]
    assert result["versions"]["de"]["talks"][0]["bullets"][0]["text"] == "Aussage A 1"
    with pytest.raises(LLMError, match="the slide was not written in German"):
        asyncio.run(make_synthesis(model(synthesis=english), fresh_talks(), Options(argue_runs=1)))


def test_a_run_that_finds_no_candidate_does_not_stop_the_slide():
    llm = model(argue=LLMError("timeout"))
    result = asyncio.run(make_synthesis(llm, fresh_talks(), Options(argue_runs=2)))
    assert sorted(llm.tags("argue")) == ["argue 1", "argue 1 again", "argue 2", "argue 2 again"]
    assert result["versions"]["de"]["synthesis"] == [] and [len(t["bullets"]) for t in result["versions"]["de"]["talks"]] == [3, 3]
    assert any("no candidate for the synthesis could be used" in n for n in result["notes"])


def test_a_missing_translation_leaves_the_first_language():
    llm = model(translate=lambda tag, user, n: {"lines": []})
    result = asyncio.run(make_synthesis(llm, fresh_talks(), Options(argue_runs=1)))
    assert set(result["versions"]) == {"de"} and any("translation into en" in n for n in result["notes"])


def test_the_fake_language_model_gives_a_slide_that_passes_the_guards():
    llm = FakeLLM()
    result = asyncio.run(make_synthesis(llm, fresh_talks(), Options()))
    assert result["rejected"] == [] and result["dropped"] == [] and set(result["versions"]) == {"de", "en"}
    assert [len(t["bullets"]) for t in result["versions"]["de"]["talks"]] == [3, 3]
    point = result["versions"]["de"]["synthesis"][0]
    assert point["sources"] == ["A1", "B1"] and point["grounds"].startswith("Fake-Grundlage") and point["text"].startswith("Fake-Schluss")
    assert result["versions"]["en"]["headline"] == "(translated) Fake-Frage?"
    assert all(c["exact"] for c in result["claims"].values())


def test_a_talk_from_the_export_of_the_transcription_service():
    data = {"session": {"id": "s1", "title": "Keynote 1"},
            "segments": [{"start": 65.2, "speaker": "Anna", "text": " Guten  Tag. "}, {"start": 70, "speaker": "Ben", "text": "Hallo"},
                         {"start": 80, "speaker": "Anna", "text": ""}]}
    talk = talk_from_export("A", "s1", data)
    assert (talk.title, talk.speakers, talk.words, talk.lines) == ("Keynote 1", ["Anna", "Ben"], 3,
                                                                   ["[01:05] Anna: Guten Tag.", "[01:10] Ben: Hallo"])
    assert talk_from_export("A", "s1", data, title="AI", speakers=["Dr. X"]).speakers == ["Dr. X"]


def test_the_prompts_name_their_limits_and_the_language():
    described = [{"letter": "A", "title": "T", "speakers": ["S"], "claims": []}]
    system = prompts.synthesis_messages("de", described, 16)[0]["content"]
    assert "at most 16 words" in system and "written in German" in system
    system = prompts.argue_messages("de", described, 24, 14)[0]["content"]
    assert "at most 24 words" in system and "at most 14 words" in system and "written in German" in system
    digest_system = prompts.digest_messages("T", ["S"], ["[00:00] S: x"], 1000, language="en")[0]["content"]
    assert "between 8 and 12 entries" in digest_system and "written in English" in digest_system
    # a conclusion is judged against its grounds alone: nothing of the claims is in that prompt
    user = prompts.follows_messages("Beides gilt.", "Also folgt etwas.")[1]["content"]
    assert user == "First sentence: Beides gilt.\nConclusion: Also folgt etwas."


def test_the_headline_is_written_from_the_lines_that_are_left():
    # a line the check dropped is not what the headline may be about
    llm = model(check=supported("Aussage A 2", "Neu gefasst"))
    asyncio.run(make_synthesis(llm, fresh_talks(), Options(argue_runs=1)))
    assert "- Aussage A 1" in llm.prompts["headline"] and "Aussage A 2" not in llm.prompts["headline"]
    # too long twice, or turned down by the check with no usable rewrite: the slide goes out without one
    long = {"headline": " ".join(["Wort"] * 20)}
    llm = model(headline=long)
    result = asyncio.run(make_synthesis(llm, fresh_talks(), Options(argue_runs=1)))
    assert llm.tags("headline") == ["headline", "headline again"] and result["versions"]["de"]["headline"] == ""
    assert any("no headline passed the check" in n for n in result["notes"]) and "check H" not in llm.tags("check")
    llm = model(headline={"headline": "Wer hat das erfunden?"}, check=supported("erfunden", "Neu gefasst"))
    result = asyncio.run(make_synthesis(llm, fresh_talks(), Options(argue_runs=1)))
    assert result["versions"]["de"]["headline"] == "" and result["versions"]["en"]["headline"] == ""
    assert [b["id"] for b in result["versions"]["de"]["talks"][0]["bullets"]] == ["A-1", "A-2", "A-3"]


def test_a_translated_line_has_to_say_what_its_original_says():
    def compare(tag, user, n):                     # the first translation of the conclusion says something else
        wrong = user.endswith("Translation (English): English S-1")
        return {"differs": "says the opposite" if wrong else "", "same": not wrong}

    def translate_again(tag, user, n):
        if tag == "translate en S-1":
            assert 'A first translation of this line, "English S-1", was turned down: says the opposite.' in user
            return {"lines": [{"line": "S-1", "text": "Line S-1: What one has comes first."}]}      # the label is not part of the line
        return translate(tag, user, n)

    llm = model(compare=compare, translate=translate_again)
    result = asyncio.run(make_synthesis(llm, fresh_talks(), Options(argue_runs=1)))
    assert llm.tags("translate") == ["translate en", "translate en S-1"] and llm.count["compare en S-1"] == 2
    assert result["versions"]["en"]["synthesis"][0]["text"] == "What one has comes first."
    assert [(r["id"], r["kept"], r["reason"]) for r in result["rejected"]] == [
        ("S-1 en", True, "The translation differs from the line: says the opposite")]
    assert not llm.tags("check en")                # the claims are not asked a second time: the original passed

    # it differs twice: the point is left out of the English version, the German one keeps it
    llm = model(compare=compare, translate=lambda tag, user, n: {"lines": [{"line": "S-1", "text": "English S-1"}]}
                if tag == "translate en S-1" else translate(tag, user, n))
    result = asyncio.run(make_synthesis(llm, fresh_talks(), Options(argue_runs=1)))
    assert result["versions"]["en"]["synthesis"] == [] and len(result["versions"]["de"]["synthesis"]) == 1
    assert any("S-1 did not say the same as the original twice and is left out" in n for n in result["notes"])

    # a translated line that is still in the language of the slide is caught without a model
    llm = model(translate=lambda tag, user, n: {"lines": [
        {"line": x, "text": "Das ist immer noch nicht in der anderen Sprache und wird so nicht gezeigt" if x == "A-1" else f"English {x}"}
        for x in re.findall(r"^Line (\S+):", user, flags=re.MULTILINE)]})
    result = asyncio.run(make_synthesis(llm, fresh_talks(), Options(argue_runs=1)))
    assert "compare en A-1" not in llm.tags("compare") and result["rejected"][0]["id"] == "A-1 en"
    assert [b["id"] for b in result["versions"]["en"]["talks"][0]["bullets"]] == ["A-2", "A-3"]


def test_german_is_written_without_eszett_as_the_transcripts_are():
    answer = slide_answer()
    answer["talks"][0]["bullets"][0]["text"] = "Das Maß ist groß"
    slide, _ = repair_slide(answer, talks(), Options())
    assert slide["talks"][0]["bullets"][0]["text"] == "Das Mass ist gross"
    slide, _ = repair_slide(answer, talks(), Options(swiss_spelling=False))
    assert slide["talks"][0]["bullets"][0]["text"] == "Das Maß ist groß"
    result = asyncio.run(make_synthesis(model(headline={"headline": "Wie groß ist das Problem?"}), fresh_talks(), Options(argue_runs=1)))
    assert result["versions"]["de"]["headline"] == "Wie gross ist das Problem?"
