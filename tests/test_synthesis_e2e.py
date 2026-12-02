"""The synthesis slide end to end, without GPU: the story service with the fake models against the real
routes and store of the transcription service, over real sockets (the stand-in of test_story_e2e.py with
the synthesis routes added). Two talks stop, the slide is asked for, made, delivered and read out."""
import asyncio
import json

import pytest

from livestory.llm import FakeLLM
from livestory.voice import FakeVoice
from livetx.config import Programme, Talk
from livetx.synthesis import SynthesisLibrary, public, synthesis_router
from livetx.minutes import MinuteTracker
from test_store import T0
from test_story_e2e import LONG, OTHER, Spark1, running, story
from test_story_e2e import public as public_session
from test_story_units import until

VOICE = "v-3f9a1c2e"
THIRD = "Zum Schluss geht es um die Verantwortung, die bei den Menschen bleibt und nicht bei einer Maschine liegt."
PROGRAMME = Programme(name="Tech Session", talks=[Talk(key="ai", title="Keynote 1"), Talk(key="pqc", title="Keynote 2")])


class Spark1WithSynthesis(Spark1):
    def more_routers(self) -> list:
        self.synthesis = SynthesisLibrary(self.store.dir / "synthesis")
        router = synthesis_router(self.synthesis, self.store, self.emit, lambda: PROGRAMME, lambda: self.token, self.health,
                                  get_voice=lambda: self.config.get("voice") or "")
        self.after_stop = router.after_stop
        return [router]

    def more_hello(self) -> dict:
        return {"synthesis": public(self.synthesis.current(), self.store)}

    def start(self, title="Keynote 1", talk="ai") -> str:
        """As the stand-in does, but every session at a time of its own: the time is where its id comes from."""
        self.started = getattr(self, "started", 0) + 1
        self.session = self.store.start_session(title, T0 + 3600 * self.started, {"talk": talk})
        self._tracker, self.running = MinuteTracker(self.store, self.session), True
        self.emit({"type": "session", "event": "started", "session": public_session(self.session)})
        return self.session["id"]

    def talk(self, title: str, key: str) -> str:
        """A whole talk of three minutes, started from the programme and stopped."""
        sid = self.start(title, key)
        for n, text in enumerate((LONG, OTHER, THIRD)):
            self.close_minute(n, f"{title}: {text}")
        self.stop()
        return sid

    def slide(self) -> dict | None:
        return self.synthesis.current()


@pytest.fixture
def spark1(tmp_path):
    server = Spark1WithSynthesis(tmp_path / "spark1")
    yield server
    server.shutdown()


def service(spark1, tmp_path, llm=None, voice=None):
    app = story(spark1, tmp_path, llm)
    app.cfg.synthesis.min_words, app.cfg.synthesis.argue_runs = 10, 1
    app.voice = voice
    return app


def synthesis_records(app, synthesis_id: str) -> list[dict]:
    path = app.jobs.path("synthesis-" + synthesis_id)
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def test_two_talks_stop_and_the_slide_is_made_delivered_and_read_out(spark1, tmp_path):
    async def scenario():
        voice = FakeVoice()
        async with running(service(spark1, tmp_path, voice=voice)) as app:
            await until(lambda: app.hellos == 1)
            spark1.emit({"type": "config", "config": {"voice": VOICE, "style": ""}})
            a = spark1.talk("Keynote 1", "ai")
            spark1.after_stop(a)
            assert spark1.slide() is None                      # one talk is not the whole programme
            b = spark1.talk("Keynote 2", "pqc")
            spark1.after_stop(b)
            await until(lambda: (spark1.slide() or {}).get("status") == "ready")
            await until(lambda: len(spark1.slide()["narrations"]) == 2)
            await app.drain()
            return a, b, voice, synthesis_records(app, spark1.slide()["id"])

    a, b, voice, records = asyncio.run(scenario())
    slide = public(spark1.slide(), spark1.store)
    assert slide["sessions"] == [a, b] and sorted(slide["versions"]) == ["de", "en"] and slide["language"] == "de"
    assert [(t["letter"], t["title"], t["session_id"]) for t in slide["talks"]] == [("A", "Keynote 1", a), ("B", "Keynote 2", b)]
    german = slide["versions"]["de"]
    assert [len(t["bullets"]) for t in german["talks"]] == [3, 3] and len(german["synthesis"]) == 1
    assert german["synthesis"][0]["sources"] == ["A1", "B1"] and slide["claims"]["A1"]["exact"] is True
    # a point of the synthesis arrives with what it rests on and what the AI concludes from it
    assert (german["synthesis"][0]["grounds"], german["synthesis"][0]["text"]) == ("Fake-Grundlage (kein Sprachmodell)",
                                                                                 "Fake-Schluss (kein Sprachmodell)")
    assert slide["links"][0]["grounds"] == "Fake-Grundlage (kein Sprachmodell)" and slide["links"][0]["score"] == 0
    # every claim's quote is something that was said in that talk
    said = {a: f"Keynote 1: {LONG} {OTHER} {THIRD}", b: f"Keynote 2: {LONG} {OTHER} {THIRD}"}
    for cid, claim in slide["claims"].items():
        assert claim["quote"].split()[2] in said[a if cid[0] == "A" else b]
    # what the operator saw while it was made
    steps = [e["synthesis"]["step"] for e in spark1.events if e["type"] == "synthesis" and e["synthesis"]["status"] == "rendering"]
    assert steps[0] == "fetching the talks" and "writing the slide and looking for what follows from the talks" in steps
    assert "checking what the synthesis rests on" in steps and steps[-1] == "translating into English"
    # read out in both languages, part by part, in the selected voice
    assert sorted((n["language"], n["voice"]) for n in slide["narrations"]) == [("de", VOICE), ("en", VOICE)]
    assert [m["part"] for m in slide["narrations"][0]["marks"]] == ["headline", "talk:A", "talk:B", "synthesis"]
    spoken = [text for text, language, _ in voice.calls if language == "de" and "Fake-" in text]    # not the talks' summaries
    assert spoken == ["Fake-Frage?", "Keynote 1, Anna Muster und Co-Host. Fake-Punkt 1 [A]. Fake-Punkt 2 [A]. Fake-Punkt 3 [A].",
                      "Keynote 2, Ben Beispiel. Fake-Punkt 1 [B]. Fake-Punkt 2 [B]. Fake-Punkt 3 [B].",
                      "Synthese. Fake-Grundlage (kein Sprachmodell). Fake-Schluss (kein Sprachmodell)."]
    done = [r for r in records if r["type"] == "synthesis"]
    assert [r["status"] for r in done] == ["done"] and done[0]["points"] == 1 and done[0]["languages"] == ["de", "en"]
    assert sorted(r["status"] for r in records if r["type"] == "synthesis_narration") == ["done", "done"]


def test_a_slide_asked_for_while_the_story_service_was_away_is_made_when_it_connects(spark1, tmp_path):
    a, b = spark1.talk("Keynote 1", "ai"), spark1.talk("Keynote 2", "pqc")
    spark1.after_stop(b)
    assert spark1.slide()["status"] == "requested"

    async def scenario():
        async with running(service(spark1, tmp_path)) as app:
            await until(lambda: spark1.slide()["status"] == "ready")
            await app.drain()

    asyncio.run(scenario())
    assert spark1.slide()["sessions"] == [a, b] and spark1.slide()["narrations"] == []          # narration is off


def test_a_slide_that_cannot_be_made_says_why(spark1, tmp_path):
    async def scenario():
        async with running(service(spark1, tmp_path, llm=FakeLLM(fail={"digest B"}))) as app:
            await until(lambda: app.hellos == 1)
            spark1.talk("Keynote 1", "ai")
            b = spark1.talk("Keynote 2", "pqc")
            spark1.after_stop(b)
            await until(lambda: spark1.slide()["status"] == "failed")
            await app.drain()
            return synthesis_records(app, spark1.slide()["id"])

    records = asyncio.run(scenario())
    assert spark1.slide()["detail"] == "simulated failure" and spark1.slide()["versions"] == {}
    assert [r["status"] for r in records] == ["failed"]


def test_a_talk_in_which_too_little_was_said_gives_no_slide(spark1, tmp_path):
    async def scenario():
        app = service(spark1, tmp_path)
        app.cfg.synthesis.min_words = 500
        async with running(app):
            await until(lambda: app.hellos == 1)
            spark1.talk("Keynote 1", "ai")
            spark1.after_stop(spark1.talk("Keynote 2", "pqc"))
            await until(lambda: spark1.slide()["status"] == "failed")
            await app.drain()

    asyncio.run(scenario())
    assert "too little for a slide" in spark1.slide()["detail"]


def test_a_hidden_line_is_not_read_out_and_the_operator_can_ask_for_the_reading(spark1, tmp_path):
    async def scenario():
        voice = FakeVoice()
        async with running(service(spark1, tmp_path, voice=voice)) as app:
            await until(lambda: app.hellos == 1)
            spark1.talk("Keynote 1", "ai")
            spark1.after_stop(spark1.talk("Keynote 2", "pqc"))
            await until(lambda: (spark1.slide() or {}).get("status") == "ready")
            await app.drain()
            assert voice.calls == [] and spark1.slide()["narrations"] == []      # no voice selected: nothing is read
            sid = spark1.slide()["id"]
            spark1.synthesis.hide(sid, "A-2", True)
            spark1.synthesis.hide(sid, "S-1", True)
            spark1.emit({"type": "synthesis_narration_request", "id": sid, "language": "de", "voice": VOICE})
            await until(lambda: len(spark1.slide()["narrations"]) == 1)
            await app.drain()
            return voice

    voice = asyncio.run(scenario())
    texts = [text for text, _, _ in voice.calls]
    assert not any("Fake-Punkt 2 [A]" in text for text in texts) and any("Fake-Punkt 1 [A]" in text for text in texts)
    assert not any(text.startswith("Synthese.") for text in texts)
    assert [m["part"] for m in spark1.slide()["narrations"][0]["marks"]] == ["headline", "talk:A", "talk:B"]


def test_a_name_the_voice_gets_wrong_is_spelt_for_it_and_shown_as_it_is(spark1, tmp_path):
    async def scenario():
        voice = FakeVoice()
        app = service(spark1, tmp_path, voice=voice)
        app.cfg.voice.say = {"de": {"Anna": "Ah-na"}, "en": {"Anna": "Ann-ah"}}
        async with running(app):
            await until(lambda: app.hellos == 1)
            spark1.emit({"type": "config", "config": {"voice": VOICE, "style": ""}})
            spark1.talk("Keynote 1", "ai")
            spark1.after_stop(spark1.talk("Keynote 2", "pqc"))
            await until(lambda: len((spark1.slide() or {}).get("narrations", [])) == 2)
            await app.drain()
            return voice

    voice = asyncio.run(scenario())
    first = {language: text for text, language, _ in voice.calls if text.startswith("Keynote 1,")}
    assert first["de"].startswith("Keynote 1, Ah-na Muster und Co-Host.") and first["en"].startswith("Keynote 1, Ann-ah Muster and Co-Host.")
    assert public(spark1.slide(), spark1.store)["talks"][0]["speakers"] == ["Anna Muster", "Co-Host"]


def test_a_line_hidden_while_the_slide_is_read_is_not_in_the_reading(spark1, tmp_path):
    class Interrupted(FakeVoice):
        """The operator hides a bullet while the first reading of the slide is under way."""

        async def speak(self, text, language, voice):
            if "Fake-Punkt 2 [A]" in text and not spark1.slide()["hidden"]:
                spark1.synthesis.hide(spark1.slide()["id"], "A-2", True)
            return await super().speak(text, language, voice)

    async def scenario():
        voice = Interrupted()
        async with running(service(spark1, tmp_path, voice=voice)) as app:
            await until(lambda: app.hellos == 1)
            spark1.talk("Keynote 1", "ai")
            spark1.after_stop(spark1.talk("Keynote 2", "pqc"))
            await until(lambda: (spark1.slide() or {}).get("status") == "ready")
            await app.drain()
            spark1.emit({"type": "synthesis_narration_request", "id": spark1.slide()["id"], "language": "de", "voice": VOICE})
            await until(lambda: len(spark1.slide()["narrations"]) == 1)
            await app.drain()
            return voice

    voice = asyncio.run(scenario())
    first = [text for text, _, _ in voice.calls if text.startswith("Keynote 1")]
    assert len(first) == 2 and "Fake-Punkt 2 [A]" in first[0] and "Fake-Punkt 2 [A]" not in first[1]     # read again, without it
    assert spark1.slide()["hidden"] == ["A-2"] and len(spark1.slide()["narrations"]) == 1


def test_a_second_model_that_writes_is_watched_like_the_other_workers(spark1, tmp_path):
    async def scenario():
        app = service(spark1, tmp_path)
        app.writer = FakeLLM()
        async with running(app):
            await until(lambda: len(spark1.heartbeats()) >= 2)
            reader = app.llm
            spark1.talk("Keynote 1", "ai")
            spark1.after_stop(spark1.talk("Keynote 2", "pqc"))
            await until(lambda: (spark1.slide() or {}).get("status") == "ready")
            await app.drain()
            return reader, app.writer

    reader, writer = asyncio.run(scenario())
    assert spark1.heartbeats()[-1]["workers"] == {"llm": "ok", "image": "ok", "writer": "ok"}
    assert {name for name, _, _ in writer.calls} == {"synthesis", "headline", "translate"}                # it writes
    # the other reads the talks, looks for what follows from them and judges
    assert {"digest", "check", "follows", "argue"} <= {name for name, _, _ in reader.calls}
    assert not {"synthesis", "headline", "translate"} & {name for name, _, _ in reader.calls}


def test_without_the_second_model_the_first_writes_the_slide(spark1, tmp_path):
    class Down(FakeLLM):
        async def health(self) -> str:
            return "down"

    async def scenario():
        app = service(spark1, tmp_path)
        app.writer = Down()
        async with running(app):
            await until(lambda: app.hellos == 1)
            spark1.talk("Keynote 1", "ai")
            spark1.after_stop(spark1.talk("Keynote 2", "pqc"))
            await until(lambda: (spark1.slide() or {}).get("status") == "ready")
            await until(lambda: len(spark1.heartbeats()) >= 1)
            await app.drain()
            return app.writer

    writer = asyncio.run(scenario())
    assert writer.calls == [] and "the writing model did not answer" in spark1.slide()["notes"][0]
    assert spark1.heartbeats()[-1]["workers"]["writer"] == "down"
