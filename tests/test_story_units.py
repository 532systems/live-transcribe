"""Story service (livestory): the parts on their own, without a transcription service and without models."""
import asyncio
import io
import json
import logging
import tomllib
from dataclasses import asdict

import httpx
import pytest
from PIL import Image

from livestory import __version__, config, prompts
from livestory.client import PushError, Spark1Client
from livestory.health import Heartbeat, read_telemetry
from livestory.imaging import PNG_MAGIC, FakeImager, ImageError, ImageWorkerClient, placeholder_png
from livestory.lane import BACKFILL, FIRST, LIVE, READING, Lane
from livestory.llm import FakeLLM, ChatServer, LLMError, parse_json_object
from livestory.minutes import repair_minute
from livestory.state import JobLog
from livestory.summary import limit_words, repair_summary
from livestory.translate import Piece, Translator, clean
from livestory.workers import image as image_worker

SID = "20261202-140000"


# ------------------------------------------------------------------------ lane
def test_lane_serves_by_priority_and_counts_the_waiting():
    async def scenario():
        lane, order, release = Lane(), [], asyncio.Event()

        async def job(priority, label, n=0, hold=None):
            async with lane.slot(priority, label, n):
                order.append(label)
                assert lane.running == label and lane.busy
                if hold:
                    await hold.wait()

        first = asyncio.create_task(job(BACKFILL, "first", hold=release))
        await asyncio.sleep(0)
        assert (lane.running, lane.waiting) == ("first", 0)
        waiting = [asyncio.create_task(job(*args)) for args in (
            (BACKFILL, "backfill 3", 3), (BACKFILL, "backfill 1", 1), (LIVE, "live 5", -5), (LIVE, "live 6", -6),
            (READING, "reading en", 2), (READING, "reading de", 1), (FIRST, "voice sample", 0), (LIVE, "live 6 again", -6))]
        doomed = asyncio.create_task(job(FIRST, "cancelled", -1))
        await asyncio.sleep(0)
        assert lane.waiting == 9 and order == ["first"]
        doomed.cancel()
        await asyncio.sleep(0)
        assert lane.waiting == 8                              # a job that gave up waiting is not counted, nor served
        release.set()
        await asyncio.gather(first, *waiting)
        # the minutes of a running talk before the readings of the one before it: a reading takes about a minute
        assert order == ["first", "voice sample", "live 6", "live 6 again", "live 5", "reading de", "reading en",
                         "backfill 1", "backfill 3"]
        assert (lane.busy, lane.running, lane.waiting) == (False, None, 0)

    asyncio.run(scenario())


def test_lane_is_released_by_an_error_and_by_a_cancelled_holder():
    async def scenario():
        lane = Lane()
        with pytest.raises(RuntimeError):
            async with lane.slot(LIVE, "breaks"):
                raise RuntimeError("model error")
        assert not lane.busy

        async def hold():
            async with lane.slot(LIVE, "holder"):
                await asyncio.sleep(10)

        holder = asyncio.create_task(hold())
        await asyncio.sleep(0)
        got = []

        async def next_one():
            async with lane.slot(BACKFILL, "next"):
                got.append(lane.running)

        waiter = asyncio.create_task(next_one())
        await asyncio.sleep(0)
        holder.cancel()
        await waiter
        assert got == ["next"] and not lane.busy

    asyncio.run(scenario())


def test_lane_is_passed_on_when_the_next_in_line_is_cancelled_at_the_handover():
    async def scenario():
        lane, got, release = Lane(), [], asyncio.Event()

        async def job(label, hold=None):
            async with lane.slot(LIVE, label):
                got.append(label)
                if hold:
                    await hold.wait()

        holder = asyncio.create_task(job("holder", release))
        await asyncio.sleep(0)
        first, second = asyncio.create_task(job("first")), asyncio.create_task(job("second"))
        await asyncio.sleep(0)
        release.set()
        await asyncio.sleep(0)                # the holder has let go and named `first`, which has not run yet
        assert lane.busy and lane.waiting == 1
        first.cancel()
        await asyncio.gather(holder, second)
        assert got == ["holder", "second"] and first.cancelled() and not lane.busy

    asyncio.run(scenario())


# ------------------------------------------------------------------------ prompts
PROGRAMME = {"event": {"name": "Tech Session", "summary_languages": ["de", "en"], "style": "flat illustration"},
             "talks": [{"key": "ai", "title": "Keynote 1", "speakers": ["Anna Muster", "Co-Host"], "style": None},
                       {"key": "pqc", "title": "Keynote 2", "speakers": ["Dr. Ben van Beispiel"], "style": "ink drawing"}]}


def test_programme_and_style():
    prog = prompts.Programme.from_api(PROGRAMME)
    assert (prog.style_for("pqc"), prog.style_for("ai"), prog.style_for(None), prog.style_for("nope")) == \
        ("ink drawing", "flat illustration", "flat illustration", "flat illustration")
    assert prog.speaker_names() == ["Anna Muster", "Co-Host", "Dr. Ben van Beispiel"]
    assert prog.summary_languages == ["de", "en"] and prog.name == "Tech Session"
    # no programme file on the other side, or nonsense: the defaults
    for empty in ({"event": None, "talks": []}, None, [], {"event": "x", "talks": [3, {"title": "no key"}]}):
        prog = prompts.Programme.from_api(empty)
        assert prog.style_for("ai") == prompts.DEFAULT_STYLE and prog.summary_languages == ["de", "en"]
        assert prog.speaker_names() == []
    odd = prompts.Programme.from_api({"event": {"summary_languages": ["en", "fr", "en"], "style": 7}})
    assert odd.summary_languages == ["en"] and odd.style == ""


def test_name_filter():
    terms = prompts.name_terms(["Anna Muster", "Co-Host", "Dr. Ben van Beispiel", "X"], "Tech Session")
    assert terms[0] == "Dr. Ben van Beispiel" and {"Anna Muster", "Anna", "Muster", "Co-Host", "Ben", "Beispiel",
                                                  "Tech Session"} <= set(terms)
    assert not {"van", "Dr.", "X", "Tech", "Session", "Co", "Host"} & set(terms)
    strip = lambda text: prompts.strip_names(text, terms)                                   # noqa: E731
    assert strip("Anna Muster stands on a bridge.") == "stands on a bridge."
    assert strip("A bridge built by ANNA  MUSTER, the co-host and ben.") == "A bridge built by, the and."
    assert strip("Muster's lighthouse at the tech   session") == "lighthouse at the"
    assert strip("An annual pattern on a van, a benchmark, a session") == "An annual pattern on a van, a benchmark, a session"
    assert strip("Anna, Ben, and a lighthouse") == "and a lighthouse"
    assert prompts.strip_names("  nothing   to remove ", []) == "nothing to remove"


def test_image_prompt_has_style_scene_and_the_fixed_rules():
    names = prompts.name_terms(["Anna Muster"], "Tech Session")
    p = prompts.image_prompt("ink drawing.", "Anna Muster hands a glowing key across a bridge at dawn.", names)
    assert p == f"ink drawing. hands a glowing key across a bridge at dawn. {prompts.RULES}"
    for rule in ("No lettering or text", "no logos or brand marks", "no recognisable real people", "no faces in close-up"):
        assert rule in p
    assert prompts.image_prompt("", "A key", []).startswith(prompts.DEFAULT_STYLE + ". A key. ")


def test_seed_is_deterministic():
    seeds = {(s, n): prompts.seed_for(s, n) for s in (SID, "20261202-150000") for n in range(50)}
    assert seeds[(SID, 3)] == prompts.seed_for(SID, 3) and len(set(seeds.values())) == len(seeds)
    assert all(0 <= v < 2**31 for v in seeds.values())
    assert prompts.seed_for(SID, 12) != prompts.seed_for(SID + "1", 2)        # no accidental concatenation clash


def test_minute_and_summary_messages():
    system, user = prompts.minute_messages("Keynote 1", 7, "Ein  Satz.\nNoch einer.",
                                           [(5, ["Alt eins", "Alt zwei"]), (6, [])])
    assert system["role"] == "system" and '"scene"' in system["content"] and '"notes"' in system["content"]
    assert "Talk title: Keynote 1" in user["content"] and "minute 5: Alt eins; Alt zwei" in user["content"]
    assert "minute 6" not in user["content"] and "Transcript of minute 7:\n<<<\nEin Satz. Noch einer.\n>>>" in user["content"]
    assert "(none)" in prompts.minute_messages("", 0, "x", [])[1]["content"]

    lines = prompts.transcript_lines([{"start": 5.2, "speaker": "Anna", "text": "Guten Tag."}, {"start": 3725, "text": " "},
                                      {"start": 125.9, "speaker": "Ben", "text": "Hello  there."}])
    assert lines == ["[00:05] Anna: Guten Tag.", "[02:05] Ben: Hello there."]
    system, user = prompts.summary_messages("de", "Keynote 1", ["Anna", "Ben"], {1: ["Notiz b"], 0: ["Notiz a", "a2"], 2: []},
                                            lines, [0, 2], 160, 60000)
    assert "in German" in system["content"] and "between 144 and 184 words" in system["content"]
    assert "Language of the summary: German (de)" in user["content"] and "Minutes with a picture: 0, 2" in user["content"]
    assert user["content"].index("[minute 0] Notiz a; a2") < user["content"].index("[minute 1] Notiz b")
    assert "[00:05] Anna: Guten Tag.\n[02:05] Ben: Hello there." in user["content"] and "Speakers: Anna, Ben" in user["content"]
    assert "in English" in prompts.summary_messages("en", "", [], {}, [], [], 160, 60000)[0]["content"]

    long = [f"[{i:02d}:00] Anna: " + "wort " * 20 for i in range(60)]
    clipped = prompts.clip_lines(long, 1000)
    assert clipped[0] == long[0] and clipped[-1] == long[-1] and len(clipped) < 12
    assert sum("left out" in x for x in clipped) == 1 and prompts.clip_lines(long, 10**6) == long


# ------------------------------------------------------------------------ repair of model output
def test_json_is_found_in_a_wrapped_answer():
    assert parse_json_object('{"a": 1}') == {"a": 1} and parse_json_object({"a": 1}) == {"a": 1}
    assert parse_json_object('Here you go:\n```json\n{"a": {"b": 2}}\n```\nAnything else?') == {"a": {"b": 2}}
    for bad in ("", "   ", None, "no json here", '{"a": 1', "[1, 2]", '"text"', "{broken}"):
        with pytest.raises(LLMError):
            parse_json_object(bad)


def test_minute_output_is_repaired():
    text = "Wir sprechen heute über Kryptografie. Und über mehr."
    good = repair_minute('{"scene": "A key on a table.", "caption": "Die neuen Standards", "notes": ["a", "b", "c"]}', text)
    assert good == {"scene": "A key on a table.", "caption": "Die neuen Standards", "notes": ["a", "b", "c"]}

    r = repair_minute({"scene": "A  key\non a table"}, text)                    # missing keys
    assert r == {"scene": "A key on a table", "caption": "Wir sprechen heute über Kryptografie", "notes": []}
    r = repair_minute({"scene": ["A key", "on a table"], "caption": 42, "notes": "- eins\n- zwei\n\n- drei\n- vier"}, text)
    assert r == {"scene": "A key on a table", "caption": "42", "notes": ["eins", "zwei", "drei"]}      # wrong types
    r = repair_minute({"scene": "x " * 2000, "caption": '"' + "sehr lang " * 40 + '".', "notes": [None, {"a": 1}, "ok", 7,
                                                                                                    "n " * 500, "zu viel"]}, text)
    assert len(r["scene"]) <= prompts.MAX_SCENE_CHARS and r["scene"].endswith("…")
    assert len(r["caption"]) <= prompts.MAX_CAPTION_CHARS and not r["caption"].startswith('"')
    assert r["notes"][:2] == ["ok", "7"] and len(r["notes"]) == 3 and len(r["notes"][2]) <= prompts.MAX_NOTE_CHARS
    assert repair_minute({"scene": "A key", "caption": {"de": "x"}, "notes": {"a": 1}}, text)["notes"] == []
    for unusable in ('{"caption": "ohne Bild"}', '{"scene": ""}', '{"scene": null}', '{"scene": {"a": 1}}', "not json"):
        with pytest.raises(LLMError):
            repair_minute(unusable, text)


def test_summary_output_is_repaired():
    raw = {"title": "  Der  Titel ", "text": "Erster Absatz.\n \nZweiter Absatz.\r\n\r\nDritter.",
           "highlights": [{"minute": 2, "caption": "Zwei"}, {"minute": "0", "caption": "Null"}, {"minute": 7, "caption": "kein Bild"},
                          {"minute": 2, "caption": "doppelt"}, {"caption": "ohne Minute"}, "x", {"minute": True}, {"minute": 3.0}]}
    r = repair_summary(json.dumps(raw), [0, 2, 3], 160)
    assert r == {"title": "Der Titel", "text": "Erster Absatz.\n\nZweiter Absatz.\n\nDritter.",
                 "highlights": [{"minute": 0, "caption": "Null"}, {"minute": 2, "caption": "Zwei"}, {"minute": 3, "caption": ""}]}
    assert repair_summary({"text": "Eins.\nZwei."}, [], 160) == {"title": "", "text": "Eins.\n\nZwei.", "highlights": []}
    assert repair_summary({"text": ["Eins.", "Zwei."], "highlights": "keine"}, [], 160)["text"] == "Eins.\n\nZwei."
    assert repair_summary({"text": "Eins.\\n\\nZwei."}, [], 160)["text"] == "Eins.\n\nZwei."
    many = repair_summary({"text": "x", "highlights": [{"minute": n, "caption": "c"} for n in range(9)]}, list(range(9)), 160)
    assert [h["minute"] for h in many["highlights"]] == [0, 1, 2, 3, 4]

    long = "\n\n".join(" ".join(f"Satz {p}-{i} hat genau sechs Wörter." for i in range(10)) for p in range(3))    # 180 words
    cut = repair_summary({"text": long}, [], 100)["text"]                     # the limit is 150 words
    assert len(cut.split()) == 150 and cut.endswith("Wörter.") and cut.count("\n\n") == 2
    assert repair_summary({"text": long}, [], 160)["text"] == long
    assert limit_words(["ein endloser satz " * 50], 10) == ["ein endloser satz ein endloser satz ein endloser satz ein …"]
    for unusable in ({"title": "ohne Text"}, {"text": "  "}, {"text": 3}, "nope"):
        with pytest.raises(LLMError):
            repair_summary(unusable, [], 160)


# ------------------------------------------------------------------------ state file
def test_job_log_round_trip_and_resume(tmp_path):
    jobs = JobLog(tmp_path)
    assert jobs.minute(SID, 0) is None and not jobs.settled(SID, 0) and jobs.notes(SID, 0) == []
    assert not jobs.path(SID).exists()                           # asking does not create anything
    jobs.record({"type": "minute", "session_id": SID, "n": 0, "status": "done", "notes": ["a", "b"], "seed": 5,
                 "prompt": "p", "caption": "Ä", "prompt_s": 1.5, "image_s": 9.0})
    jobs.record({"type": "minute", "session_id": SID, "n": 1, "status": "skipped", "detail": "3 words"})
    jobs.record({"type": "minute", "session_id": SID, "n": 2, "status": "undelivered", "notes": ["alt"]})
    jobs.record({"type": "minute", "session_id": SID, "n": 3, "status": "failed", "detail": "skipped: too late"})
    jobs.record({"type": "summary", "session_id": SID, "language": "de", "status": "done", "title": "T"})
    jobs.record({"type": "minute", "session_id": "20261202-150000", "n": 0, "status": "done", "notes": ["other talk"]})
    assert [jobs.settled(SID, n) for n in range(5)] == [True, True, False, True, False]
    lines = [json.loads(x) for x in jobs.path(SID).read_text(encoding="utf-8").splitlines()]
    assert len(lines) == 5 and all(x["wall"] for x in lines) and lines[0]["caption"] == "Ä"
    jobs.close()
    with open(jobs.path(SID), "a") as f:
        f.write('{"type": "minute", "session_id": "' + SID + '", "n": 4, "status": "do')      # power loss in mid-write

    again = JobLog(tmp_path)                                     # a restart
    assert [again.settled(SID, n) for n in range(5)] == [True, True, False, True, False]
    assert again.notes(SID, 0) == ["a", "b"] and again.notes(SID, 2) == ["alt"] and again.minute(SID, 0)["seed"] == 5
    assert again.summary(SID, "de")["title"] == "T" and again.summary(SID, "en") is None
    assert list(again.minutes(SID)) == [0, 1, 2, 3] and again.notes("20261202-150000", 0) == ["other talk"]
    again.record({"type": "minute", "session_id": SID, "n": 2, "status": "done", "notes": ["neu"]})   # redone after the outage
    again.close()
    third = JobLog(tmp_path)
    assert third.settled(SID, 2) and third.notes(SID, 2) == ["neu"] and third.minute(SID, 4) is None
    assert len(third.path(SID).read_text().splitlines()) == 7    # the torn line stays, on a line of its own


# ------------------------------------------------------------------------ configuration
@pytest.fixture
def config_root(tmp_path, monkeypatch):
    (tmp_path / "config").mkdir()
    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.delenv("LIVESTORY_CONFIG", raising=False)
    return tmp_path / "config"


def test_config_files_are_overlaid_in_order(config_root, tmp_path, monkeypatch):
    assert config.load() == config.Config()                      # no file at all: the built-in defaults
    (config_root / "story.toml").write_text('[spark1]\nurl = "http://a:1"\ntoken = "one"\n[minutes]\nmin_words = 20\n')
    (config_root / "story.local.toml").write_text('[spark1]\ntoken = "two"\n[image]\nsteps = 8\nguidance = 2\n')
    cfg = config.load()
    assert (cfg.spark1.url, cfg.spark1.token, cfg.minutes.min_words, cfg.image.steps) == ("http://a:1", "two", 20, 8)
    assert cfg.image.guidance == 2.0 and isinstance(cfg.image.guidance, float)
    (tmp_path / "env.toml").write_text('[spark1]\ntoken = "three"\n')
    (tmp_path / "extra.toml").write_text('[spark1]\ntoken = "four"\n')
    monkeypatch.setenv("LIVESTORY_CONFIG", str(tmp_path / "env.toml"))
    assert config.load().spark1.token == "three"
    assert config.load(tmp_path / "extra.toml").spark1.token == "four"
    assert config.load(tmp_path / "extra.toml", overrides={"spark1": {"token": "five"}}).spark1.token == "five"
    assert cfg.path("data/story") == tmp_path / "data" / "story" and cfg.path("/abs") == type(tmp_path)("/abs")
    with pytest.raises(OSError):
        config.load(tmp_path / "missing.toml")                   # named on the command line and not there


@pytest.mark.parametrize("text, message", [
    ('[spark1]\nadress = "x"\n', "unknown config key: spark1.adress"),
    ('[spark2]\nurl = "x"\n', "unknown config key: spark2"),
    ('colour = "red"\n', "unknown config key: colour"),
    ('spark1 = "http://a"\n', "is a section"),
    ('[minutes]\nmin_words = "many"\n', "minutes.min_words must be int"),
    ('[image]\nwidth = 1024.5\n', "image.width must be int"),
    ('[image]\nbackend = "comfy"\n', "image.backend"),
    ('[image]\nbackend = "diffusers"\n', "model_path"),
    ('[spark1]\nurl = "192.168.77.1:8080"\n', "spark1.url"),
    ('[minutes]\ndeadline_s = 0\n', "minutes.deadline_s"),
])
def test_config_mistakes_are_errors(config_root, text, message):
    (config_root / "story.local.toml").write_text(text)
    with pytest.raises(ValueError, match=message):
        config.load()


def test_shipped_config_lists_every_setting_with_its_default():
    shipped = tomllib.loads((config.ROOT / "config" / "story.toml").read_text(encoding="utf-8"))
    assert shipped == asdict(config.Config())


def test_entry_point_reports_a_config_mistake(config_root, monkeypatch, capsys):
    import sys
    from livestory import __main__ as entry
    (config_root / "story.local.toml").write_text('[llm]\nurl = 5\n')
    monkeypatch.setattr(sys, "argv", ["livestory", "--fake-llm", "--fake-image"])
    with pytest.raises(SystemExit) as stop:
        entry.main()
    assert stop.value.code == 2 and "llm.url must be str" in capsys.readouterr().err


# ------------------------------------------------------------------------ pushes to the transcription service
def scripted(*answers):
    """An httpx transport that gives the scripted answers in turn (an exception class = a connection error)."""
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        answer = answers[min(len(seen), len(answers)) - 1]
        if isinstance(answer, type):
            raise answer("scripted", request=request)
        return httpx.Response(answer, json={"detail": f"answer {len(seen)}"})

    return httpx.MockTransport(handler), seen


def test_pushes_are_retried_on_connection_errors_and_5xx_only():
    async def scenario():
        transport, seen = scripted(httpx.ConnectError, 503, 200)
        client = Spark1Client("http://spark1:8080/", "tok", retry_wait=0.001, transport=transport)
        await client.image_status(SID, 3, "failed", "skipped: too late")
        assert len(seen) == 3 and all(r.headers["X-Stage-Token"] == "tok" for r in seen)
        assert seen[-1].url.path == "/api/minutes/3/image/status" and seen[-1].url.params["session"] == SID
        assert json.loads(seen[-1].content) == {"status": "failed", "detail": "skipped: too late"}
        await client.aclose()

        for answers, tries, status, later in (((500,), 3, 500, True), ((httpx.ReadTimeout,), 3, None, True),
                                              ((422,), 1, 422, False), ((403,), 1, 403, True), ((503, 404), 2, 404, False)):
            transport, seen = scripted(*answers)
            client = Spark1Client("http://spark1:8080", retry_wait=0.001, transport=transport)
            with pytest.raises(PushError) as err:
                await client.post_summary(SID, {"text": "x", "language": "de"})
            assert (len(seen), err.value.status, err.value.retry_later) == (tries, status, later), answers
            assert "X-Stage-Token" not in seen[0].headers                 # no token configured: none sent
            await client.aclose()

        transport, seen = scripted(200)
        client = Spark1Client("https://spark1", "tok", transport=transport)
        assert client.ws_url == "wss://spark1/ws" and Spark1Client("http://h:8080/").ws_url == "ws://h:8080/ws"
        await client.post_image(SID, 4, PNG_MAGIC + b"...", prompt="p" * 5000, model="m", seed=77, gen_s=9.4567, caption="Über uns")
        request = seen[0]
        assert request.headers["Content-Type"] == "image/png" and request.content.startswith(PNG_MAGIC)
        assert dict(request.url.params) == {"session": SID, "prompt": "p" * 2000, "model": "m", "seed": "77",
                                            "gen_s": "9.46", "caption": "Über uns"}
        await client.aclose()

    asyncio.run(scenario())


# ------------------------------------------------------------------------ language model
def test_the_client_speaks_the_openai_chat_api():
    """Checks our side of the contract only: there is no server to run against."""
    async def scenario():
        seen = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            if request.url.path == "/health":
                return httpx.Response(200, json={"status": "ok"})
            return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {
                "role": "assistant", "content": '{"scene": "A key"}', "reasoning_content": "thinking ..."}}]})

        llm = ChatServer("http://127.0.0.1:8081/", "gpt-oss", 0.3, transport=httpx.MockTransport(handler))
        messages = [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}]
        assert await llm.complete_json(messages, prompts.MINUTE_SCHEMA, name="minute", max_tokens=321) == '{"scene": "A key"}'
        body = json.loads(seen[0].content)
        assert seen[0].url.path == "/v1/chat/completions" and body["messages"] == messages
        assert (body["temperature"], body["max_tokens"], body["model"]) == (0.3, 321, "gpt-oss")
        assert body["response_format"]["type"] == "json_schema"
        assert body["response_format"]["json_schema"]["schema"] == prompts.MINUTE_SCHEMA
        assert await llm.health() == "ok"
        await llm.aclose()

        answers = {"loading": httpx.Response(503, json={"error": {"message": "Loading model"}}),
                   "empty": httpx.Response(200, json={"choices": [{"message": {"content": ""}}]}),
                   "shape": httpx.Response(200, json={"oops": 1}), "text": httpx.Response(200, text="not json")}
        for kind, health in (("loading", "loading"), ("empty", "ok"), ("shape", "ok"), ("text", "ok")):
            llm = ChatServer("http://x", transport=httpx.MockTransport(lambda request, kind=kind: answers[kind]))
            with pytest.raises(LLMError):
                await llm.complete_json(messages, {}, name="minute")
            assert await llm.health() == health
            await llm.aclose()

        def refuse(request):
            raise httpx.ConnectError("refused", request=request)

        llm = ChatServer("http://x", transport=httpx.MockTransport(refuse))
        with pytest.raises(LLMError, match="no connection"):
            await llm.complete_json(messages, {}, name="minute")
        assert await llm.health() == "down"
        await llm.aclose()

    asyncio.run(scenario())


def test_fake_llm_is_deterministic_and_can_fail():
    async def scenario():
        text = "Erster Satz über Schlüssel. Zweiter Satz. Dritter Satz. Vierter Satz."
        messages = prompts.minute_messages("Keynote 1", 3, text, [])
        llm = FakeLLM(fail={"minute 4"}, answers={"minute 5": "garbage"})
        one = await llm.complete_json(messages, prompts.MINUTE_SCHEMA, name="minute", tag="minute 3")
        assert one == await llm.complete_json(messages, prompts.MINUTE_SCHEMA, name="minute", tag="minute 3")
        out = repair_minute(one, text)
        assert "Erster Satz über Schlüssel." in out["scene"] and out["caption"] == "Erster Satz über Schlüssel"
        assert out["notes"] == ["Erster Satz über Schlüssel.", "Zweiter Satz.", "Dritter Satz."]
        with pytest.raises(LLMError):
            await llm.complete_json(messages, prompts.MINUTE_SCHEMA, name="minute", tag="minute 4")
        assert await llm.complete_json(messages, prompts.MINUTE_SCHEMA, name="minute", tag="minute 5") == "garbage"
        assert [c[1] for c in llm.calls] == ["minute 3", "minute 3", "minute 4", "minute 5"] and await llm.health() == "ok"

        messages = prompts.summary_messages("en", "Keynote 1", ["Anna"], {}, ["[00:05] Anna: Guten Tag. Mehr.",
                                                                              "[01:05] Anna: Zweite Minute."], [0, 1], 160, 60000)
        s = repair_summary(await FakeLLM().complete_json(messages, prompts.SUMMARY_SCHEMA, name="summary", tag="summary en"),
                           [0, 1], 160)
        assert s["title"] == "Keynote 1 (fake summary, en)" and [h["minute"] for h in s["highlights"]] == [0, 1]
        assert "Guten Tag." in s["text"] and "Zweite Minute." in s["text"] and s["text"].count("\n\n") == 2

    asyncio.run(scenario())


# ------------------------------------------------------------------------ pictures
def test_placeholder_is_a_labelled_png_and_depends_on_the_seed():
    a, b = placeholder_png(1, 256, 192), placeholder_png(2, 256, 192)
    assert a.startswith(PNG_MAGIC) and a == placeholder_png(1, 256, 192) and a != b
    img = Image.open(io.BytesIO(a))
    assert img.size == (256, 192) and img.mode == "RGB"
    band = img.crop((0, 180, 256, 192))                          # the label band is the plain ground with grey text on it
    assert len(band.getcolors(1000)) > 1
    assert Image.open(io.BytesIO(placeholder_png(3))).size == (1024, 768)


class SlowBackend(image_worker.PlaceholderBackend):
    """A model that takes its time to load, and can refuse to."""

    def __init__(self, fail=False):
        super().__init__("slow-model")
        import threading
        self.go, self.fail = threading.Event(), fail

    def load(self):
        self.go.wait(5)
        if self.fail:
            raise RuntimeError("out of memory")

    def generate(self, prompt, seed, width, height, steps, guidance):
        if prompt == "boom":
            raise RuntimeError("CUDA error")
        return super().generate(prompt, seed, width, height, steps, guidance)


async def until(condition, timeout=5.0):
    """Wait until condition() is true; the usual way to wait in these tests."""
    deadline = asyncio.get_running_loop().time() + timeout
    while not condition():
        assert asyncio.get_running_loop().time() < deadline, "timed out waiting"
        await asyncio.sleep(0.01)


def test_image_worker_and_its_client():
    async def scenario():
        cfg = config.Image(width=160, height=120, model_name="test-model")
        backend = SlowBackend()
        app = image_worker.create_app(cfg, backend)
        worker = app.state.worker
        client = ImageWorkerClient("http://worker", model_name="configured", width=160, height=120, steps=4, guidance=1.0,
                                   transport=httpx.ASGITransport(app=app))
        worker.start()                                           # what the lifespan does when uvicorn runs the app
        assert await client.health() == "loading"
        with pytest.raises(ImageError, match="503.*loading"):
            await client.generate("a lighthouse", 5)
        backend.go.set()
        await until(lambda: worker.status == "ok")
        assert await client.health() == "ok"

        picture = await client.generate("a lighthouse", 5)
        assert picture.png.startswith(PNG_MAGIC) and picture.model == "slow-model" and 0 <= picture.gen_s < 5
        assert Image.open(io.BytesIO(picture.png)).size == (160, 120)
        assert picture.png == (await client.generate("a lighthouse", 5)).png != (await client.generate("a lighthouse", 6)).png
        with pytest.raises(ImageError, match="500.*CUDA error"):
            await client.generate("boom", 1)
        assert await client.health() == "ok"                     # one failed picture does not take the worker down

        raw = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://worker")
        assert (await raw.get("/health")).json() == {"status": "ok", "model": "slow-model", "detail": None}
        r = await raw.post("/generate", json={"prompt": "defaults for the rest"})
        assert r.status_code == 200 and r.headers["content-type"] == "image/png" and float(r.headers["X-Gen-Seconds"]) >= 0
        for bad in ({}, {"prompt": " "}, {"prompt": "x", "seed": "7"}, {"prompt": "x", "width": 8}, {"prompt": "x", "steps": 0},
                    {"prompt": "x", "height": 99999}, {"prompt": "x", "guidance": "high"}, {"prompt": "x", "seed": True}):
            assert (await raw.post("/generate", json=bad)).status_code == 422, bad
        await raw.aclose()
        await client.aclose()

        broken = image_worker.create_app(cfg, SlowBackend(fail=True))
        broken.state.worker.backend.go.set()
        broken.state.worker.start()
        await until(lambda: broken.state.worker.status == "error")
        client = ImageWorkerClient("http://worker", transport=httpx.ASGITransport(app=broken))
        assert await client.health() == "down" and "out of memory" in broken.state.worker.health()["detail"]
        with pytest.raises(ImageError, match="503"):
            await client.generate("a lighthouse", 5)
        await client.aclose()

        nobody = ImageWorkerClient("http://127.0.0.1:9", timeout_s=1)      # nothing listens on the discard port
        assert await nobody.health() == "down"
        with pytest.raises(ImageError):
            await nobody.generate("a lighthouse", 5)
        await nobody.aclose()

    asyncio.run(scenario())


def test_image_worker_backend_follows_the_config():
    assert isinstance(image_worker.make_backend(config.Image()), image_worker.PlaceholderBackend)
    backend = image_worker.make_backend(config.Image(backend="diffusers", model_path="models/flux2-klein-4b/", model_name=""))
    assert isinstance(backend, image_worker.DiffusersBackend) and backend.name == "flux2-klein-4b" and backend.pipe is None


def test_fake_imager():
    async def scenario():
        imager = FakeImager(96, 72, fail={13})
        picture = await imager.generate("a lighthouse", 5)
        assert Image.open(io.BytesIO(picture.png)).size == (96, 72) and picture.model == "placeholder"
        assert picture.png == (await imager.generate("another prompt", 5)).png and await imager.health() == "ok"
        with pytest.raises(ImageError):
            await imager.generate("a lighthouse", 13)

    asyncio.run(scenario())


# ------------------------------------------------------------------------ heartbeat
class StubApp:
    """What the heartbeat looks at."""

    def __init__(self, spark1=None):
        self.cfg = config.Config()
        self.cfg.heartbeat.interval_s = 0.05
        self.lane, self.llm, self.imager, self.spark1 = Lane(), FakeLLM(), FakeImager(), spark1
        self.last = {"prompt_s": 2.1, "image_s": 9.4, "summary_s": None}
        self.hellos = 0


def test_heartbeat_states():
    async def scenario():
        app = StubApp()
        beat = Heartbeat(app, lambda: {})
        ok = {"llm": "ok", "image": "ok"}
        assert beat.status(ok, {})["state"] == "starting"                       # not connected yet
        app.hellos = 1
        idle = beat.status(ok, {"gpu_temp_c": 61})
        assert idle == {"state": "idle", "detail": None, "queue": 0, "workers": ok, "version": __version__,
                        "models": [{"key": "llm", "name": "", "state": "ok"}, {"key": "image", "name": "placeholder", "state": "ok"}],
                        "last": {"prompt_s": 2.1, "image_s": 9.4, "summary_s": None}, "telemetry": {"gpu_temp_c": 61},
                        "translate": False}                                     # no translator on this stub
        # it says that it translates the live transcript while the model that does so is there
        app.translator, app.writer = Translator(app), None
        assert beat.status(ok, {})["translate"] is True and beat.status({"llm": "loading", "image": "ok"}, {})["translate"] is False
        app.writer = FakeLLM()
        assert beat.status(ok, {})["translate"] is False and beat.status({**ok, "writer": "ok"}, {})["translate"] is True
        app.cfg.translate.enabled = False
        assert beat.status({**ok, "writer": "ok"}, {})["translate"] is False
        del app.translator, app.writer
        # the model behind each worker by the name this machine is set up with
        app.cfg.llm.model, app.cfg.image.model_name, app.cfg.synthesis.writer_model = "qwen38-27b", "FLUX 3 Image Klein", "gemma4-26b"
        app.cfg.voice.backend = "qwen3tts"
        named = beat.models({"llm": "ok", "image": "loading", "voice": "ok", "writer": "down"})
        assert named == [{"key": "llm", "name": "qwen38-27b", "state": "ok"}, {"key": "image", "name": "FLUX 3 Image Klein", "state": "loading"},
                         {"key": "voice", "name": "Qwen3-TTS-12Hz-1.7B-Base", "state": "ok"},
                         {"key": "writer", "name": "gemma4-26b", "state": "down"}]
        async with app.lane.slot(LIVE, "minute 7: picture"):
            waiting = asyncio.create_task(app.lane._acquire(BACKFILL, 0))
            await asyncio.sleep(0)
            busy = beat.status(ok, {})
            assert (busy["state"], busy["detail"], busy["queue"]) == ("busy", "minute 7: picture", 1)
            waiting.cancel()
        loading = beat.status({"llm": "ok", "image": "loading"}, {})
        assert (loading["state"], loading["detail"]) == ("starting", "image loading")
        down = beat.status({"llm": "down", "image": "loading"}, {})
        assert (down["state"], down["detail"]) == ("error", "llm down")

    asyncio.run(scenario())


def test_failing_heartbeat_is_logged_once_per_outage(caplog):
    async def scenario():
        transport, seen = scripted(httpx.ConnectError, httpx.ConnectError, httpx.ConnectError, 200, 200, 403, 403, 200)
        app = StubApp(Spark1Client("http://spark1", attempts=1, transport=transport))
        beat = Heartbeat(app, lambda: {"gpu_temp_c": 50, "zone_max_c": 60.5, "gpu_power_w": 12.0, "mem_available_gb": 100.0})
        task = asyncio.create_task(beat.run())
        await until(lambda: len(seen) >= 8)
        task.cancel()
        body = json.loads(seen[3].content)
        assert body["state"] == "starting" and body["workers"] == {"llm": "ok", "image": "ok"} and body["version"] == __version__
        assert body["telemetry"]["zone_max_c"] == 60.5 and seen[3].url.path == "/api/stage/status"
        assert beat.sent >= 3
        await app.spark1.aclose()

    with caplog.at_level(logging.INFO, logger="livestory.health"):
        asyncio.run(scenario())
    messages = [r.getMessage() for r in caplog.records if r.name == "livestory.health"]
    assert [("does not get through" in m, "gets through again" in m) for m in messages] == \
        [(True, False), (False, True), (True, False), (False, True)]


def test_telemetry_sample_has_load_and_temperatures():
    from livestory.health import TELEMETRY_KEYS, TELEMETRY_NONE
    from livetx.stage import STAGE_TELEMETRY
    sample = read_telemetry()                                    # real sources of this machine; any of them may be missing
    assert set(sample) == set(TELEMETRY_KEYS) | {"zones_c"} == set(TELEMETRY_NONE)
    assert set(TELEMETRY_KEYS) == set(STAGE_TELEMETRY)           # what is sent is what the receiver keeps
    assert all(v is None or isinstance(v, (int, float)) for k, v in sample.items() if k != "zones_c")
    assert isinstance(sample["zones_c"], dict) and all(isinstance(v, float) for v in sample["zones_c"].values())
    assert sample["mem_available_gb"] is None or sample["mem_available_gb"] > 0


def test_pictures_so_far_are_named_so_that_motifs_do_not_repeat():
    scene = "In the centre, a glass prism splits light on a wooden table. " + "More words. " * 30
    long = prompts.minute_messages("K", 5, "Text.", [], "ink", 200, "de", [(3, scene), (4, "")])
    assert "Pictures so far (do not repeat their main objects):" in long[1]["content"]
    assert "minute 3: In the centre, a glass prism splits light on a wooden table." in long[1]["content"]
    assert "minute 4" not in long[1]["content"] and len(long[1]["content"]) < 700
    assert "Pictures so far" not in prompts.minute_messages("K", 5, "Text.", [], "ink", 0, "de", [(3, scene)])[1]["content"]
    assert "signatures" in long[0]["content"] and "announces for later" in prompts.summary_messages(
        "de", "K", [], {}, [], [], 160, 1000)[0]["content"]


# ---------------------------------------------------------------------------- full scene captions (FLUX 3)
def test_caption_mode_asks_for_a_full_scene_caption_and_states_the_rules_as_present():
    short = prompts.minute_messages("Keynote 1", 3, "Ein Satz.", [])
    long = prompts.minute_messages("Keynote 1", 3, "Ein Satz.", [], "ink drawing", 200)
    assert "at most 60 words" in short[0]["content"] and "Picture style" not in short[1]["content"]
    assert "about 200 words" in long[0]["content"] and "at most 60 words" not in long[0]["content"]
    assert "Picture style: ink drawing" in long[1]["content"]
    assert prompts.TEXT_OPEN in long[1]["content"] and '"caption"' in long[0]["content"] and "{" not in long[0]["content"][:40]
    p = prompts.image_prompt("ink drawing", "In the centre, Anna Muster holds a key", ["Anna Muster"], caption=True)
    assert p == f"Ink drawing. In the centre, holds a key. The whole picture is drawn as ink drawing. {prompts.RULES_AS_PRESENT}"
    assert "no " not in prompts.RULES_AS_PRESENT.lower().split()          # nothing is negated in a caption


def test_long_scene_is_kept_in_caption_mode():
    from livestory.minutes import repair_minute
    scene = " ".join(["word"] * 300)
    raw = json.dumps({"scene": scene, "caption": "Kurz", "notes": []})
    assert repair_minute(raw, "Text")["scene"].endswith("…") and len(repair_minute(raw, "Text")["scene"]) <= prompts.MAX_SCENE_CHARS
    assert repair_minute(raw, "Text", caption=True)["scene"] == scene


def test_flux3_backend_and_config():
    cfg = config.Image(backend="flux3", model_path="black-forest-labs/flux-3-image-klein", model_name="")
    backend = image_worker.make_backend(cfg, "/somewhere/else")           # a repository id, never resolved as a path
    assert isinstance(backend, image_worker.Flux3Backend) and backend.repo == cfg.model_path
    assert backend.name == "flux-3-image-klein" and backend.pipe is None
    with pytest.raises(ValueError, match="model_path"):
        config.load(overrides={"image": {"backend": "flux3"}})
    with pytest.raises(ValueError, match="scene_words"):
        config.load(overrides={"minutes": {"scene_words": 5000}})
    assert config.load(overrides={"minutes": {"scene_words": 200}}).minutes.scene_words == 200


def test_reasoning_is_switched_off_unless_asked_for():
    seen = []

    def handler(request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": "{}"}, "finish_reason": "stop"}]})

    async def go():
        for thinking in (False, True):
            llm = ChatServer("http://llm", transport=httpx.MockTransport(handler), thinking=thinking)
            await llm.complete_json([{"role": "user", "content": "x"}], prompts.MINUTE_SCHEMA, name="minute")
            await llm.aclose()

    asyncio.run(go())
    assert seen[0]["chat_template_kwargs"] == {"enable_thinking": False} and "chat_template_kwargs" not in seen[1]


# ---------------------------------------------------------------------------- switchable picture styles
def test_style_is_the_operators_choice_then_the_talks_then_the_events():
    prog = prompts.Programme.from_api({
        "event": {"name": "Tech Session", "style": "riso"},
        "styles": [{"key": "riso", "text": "two-colour  risograph print"}, {"key": "ink", "text": "ink drawing"},
                   {"key": "", "text": "nameless"}, "junk"],
        "talks": [{"key": "ai", "title": "K1", "speakers": [], "style": "ink"}, {"key": "pqc", "title": "K2", "style": None}],
    })
    assert prog.styles == {"riso": "two-colour risograph print", "ink": "ink drawing"}
    assert prog.style_for("ai") == "ink drawing" and prog.style_for("pqc") == "two-colour risograph print"
    assert prog.style_for("ai", "riso") == "two-colour risograph print"     # what the operator selected wins
    assert prog.style_for("ai", "gone") == "ink drawing"                    # an unknown key falls through
    assert prog.style_for(None, None) == "two-colour risograph print"
    assert prompts.Programme().style_for("ai", "ink") == prompts.DEFAULT_STYLE
    # a description instead of a key still works (older programme files)
    assert prompts.Programme.from_api({"event": {"style": "oil on canvas"}}).style_for(None) == "oil on canvas"


# ---------------------------------------------------------------------------- the language of a minute is given
def test_minute_prompt_names_the_language_when_the_transcription_knows_it():
    known = prompts.minute_messages("Keynote 1", 3, "Wir nutzen Harvest now, decrypt later.", [], language="de")
    unknown = prompts.minute_messages("Keynote 1", 3, "Wir nutzen Harvest now, decrypt later.", [], language=None)
    odd = prompts.minute_messages("Keynote 1", 3, "x", [], language="fr")
    assert "in German (the language of this minute" in known[0]["content"]
    assert known[1]["content"].rstrip().endswith("Write the caption and the notes in German; the scene in English.")
    for messages in (unknown, odd):
        assert "in the language most of this minute was spoken in" in messages[0]["content"]
        assert messages[1]["content"].rstrip().endswith(prompts.TEXT_CLOSE)


# ---------------------------------------------------------------------------- one failed request is not a dead worker
def test_worker_is_down_only_when_a_second_look_agrees():
    from livestory.health import _worker_state

    def checker(*answers):
        left = list(answers)

        async def check():
            answer = left.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer
        return check, left

    async def go():
        out = []
        for answers in (("ok",), ("down", "ok"), (httpx.RemoteProtocolError("closed"), "ok"), ("down", "down"),
                        ("loading",), ("strange", "ok"), (RuntimeError("x"), RuntimeError("y"))):
            check, left = checker(*answers)
            out.append((await _worker_state(check, retry_after=0.01), len(left)))
        return out

    assert asyncio.run(go()) == [("ok", 0), ("ok", 0), ("ok", 0), ("down", 0), ("loading", 0), ("ok", 0), ("down", 0)]


def test_model_calls_survive_a_connection_the_server_had_closed():
    seen = {"llm": 0, "image": 0}

    def llm_handler(request):
        seen["llm"] += 1
        if request.url.path == "/v1/chat/completions" and seen["llm"] == 1:
            raise httpx.RemoteProtocolError("Server disconnected without sending a response.")
        return httpx.Response(200, json={"choices": [{"message": {"content": "{\"scene\": \"A key\"}"}, "finish_reason": "stop"}]})

    def image_handler(request):
        seen["image"] += 1
        if seen["image"] == 1:
            raise httpx.ReadError("connection reset")
        return httpx.Response(200, content=placeholder_png(1, 32, 24), headers={"X-Gen-Seconds": "1.5", "X-Model": "m"})

    async def go():
        llm = ChatServer("http://llm", transport=httpx.MockTransport(llm_handler))
        imager = ImageWorkerClient("http://img", transport=httpx.MockTransport(image_handler))
        text = await llm.complete_json([{"role": "user", "content": "x"}], prompts.MINUTE_SCHEMA, name="minute")
        picture = await imager.generate("a key", 1)
        await llm.aclose(); await imager.aclose()
        return text, picture

    text, picture = asyncio.run(go())
    assert text == '{"scene": "A key"}' and seen["llm"] == 2
    assert picture.png.startswith(PNG_MAGIC) and picture.gen_s == 1.5 and seen["image"] == 2


# ---------------------------------------------------------------------------- nothing the image model would write out
def test_scene_loses_what_things_stand_for_and_talk_of_writing():
    scene = ("In the centre, a large lattice representing a quantum computer, drawn with fine white lines, sits on a blue "
             "ground. To the left, a small block with a single line represents the theoretical limit of fifty qubits, "
             "placed near the edge. On the right, a circle with a slash indicates the failure to factorize numbers. "
             "The lines are precise and unlabelled, with plain tick marks. A sheet with no visible text lies in front; "
             "its texture is rough, symbolizing age.")
    out = prompts.strip_meaning(scene)
    assert out == ("In the centre, a large lattice, drawn with fine white lines, sits on a blue ground. To the left, a "
                   "small block with a single line, placed near the edge. On the right, a circle with a slash. "
                   "The lines are precise, with plain tick marks. A sheet lies in front; its texture is rough.")
    for word in ("qubit", "represent", "indicat", "label", "text ", "symboli"):
        assert word not in out
    assert "texture" in out                                          # "text" inside another word is left alone
    plain = "In the centre, a grey sphere rests on a table. Soft light falls from the left."
    assert prompts.strip_meaning(plain) == plain
    assert prompts.strip_meaning("No text or labels appear anywhere. The light is soft.") == "The light is soft."
    p = prompts.image_prompt("ink drawing", "A key, representing trust, lies on a table.", [], caption=True)
    assert p.startswith("Ink drawing. A key, lies on a table. The whole picture")
    # the short form (FLUX.2) is left as the model wrote it
    assert "representing trust" in prompts.image_prompt("ink drawing", "A key, representing trust, lies on a table.")


# ---------------------------------------------------------------------------- narration in a cloned voice
def test_a_word_the_voice_gets_wrong_is_spelt_for_it():
    from livestory.voice import as_spoken
    say = {"Beat": "Be-at", "Beat Muster": "Beatus Muster", "Q-Day": "Kju Dei"}
    assert as_spoken("AI, Dr. Beat Keller. Beat sagt, der Q-Day kommt.", say) == "AI, Dr. Be-at Keller. Be-at sagt, der Kju Dei kommt."
    assert as_spoken("Beat Muster und Beate, der Beatles-Beat, Upbeat, beat.", say) == \
        "Beatus Muster und Beate, der Beatles-Be-at, Upbeat, beat."            # whole words as written; two words before one
    assert as_spoken("Nichts davon.", say) == "Nichts davon." and as_spoken("Beat", None) == "Beat" and as_spoken("Beat", {}) == "Beat"
    assert as_spoken("Beat", {"Beat": r"B\1 \g<0>"}) == r"B\1 \g<0>"           # the spelling is taken as it stands


def test_the_table_of_such_words_in_the_configuration():
    cfg = config.load(overrides={"voice": {"say": {"de": {"Beat": "Be-at"}, "en": {"Beat": "Bay-at"}}}})
    assert cfg.voice.say["en"] == {"Beat": "Bay-at"}
    for bad in ({"fr": {"Beat": "Bé-at"}}, {"de": "Beat"}, {"de": {"Beat": ""}}, {"de": {"Beat": 3}}):
        with pytest.raises(ValueError, match="voice.say"):
            config.load(overrides={"voice": {"say": bad}})


def test_narration_text_and_chunks():
    from livestory.voice import chunks, narration_text
    text = narration_text("Quantensichere Kryptografie:  Stand der Technik.", "Erster Satz. Zweiter Satz!\n\nNeuer  Absatz?")
    assert text == "Quantensichere Kryptografie: Stand der Technik.\n\nErster Satz. Zweiter Satz!\n\nNeuer Absatz?"
    assert narration_text(None, "Nur Text.") == "Nur Text." and narration_text("Nur Titel", "") == "Nur Titel"
    assert chunks(text) == ["Quantensichere Kryptografie: Stand der Technik.", "Erster Satz. Zweiter Satz!", "Neuer Absatz?"]
    long = " ".join(f"Satz Nummer {i} ist ein ganzer Satz mit einigen Wörtern." for i in range(20))
    pieces = chunks(long, limit=200)
    assert all(len(p) <= 200 for p in pieces) and " ".join(pieces) == long and len(pieces) > 4
    assert all(p.endswith(".") for p in pieces)                    # only whole sentences
    assert chunks("") == []


def test_voice_client_fake_and_worker():
    from livestory.voice import FakeVoice, VoiceError, VoiceWorkerClient, placeholder_wav, wav_seconds
    from livestory.workers import voice as voice_worker
    from fastapi.testclient import TestClient
    wav = placeholder_wav(1.5)
    assert wav.startswith(b"RIFF") and abs(wav_seconds(wav) - 1.5) < 0.01

    def handler(request):
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        body = json.loads(request.content)
        if body["text"] == "kaputt":
            return httpx.Response(200, content=b"<html>", headers={"X-Gen-Seconds": "1"})
        return httpx.Response(200, content=wav, headers={"X-Gen-Seconds": "7.25", "X-Model": "m"})

    async def go():
        client = VoiceWorkerClient("http://voice", transport=httpx.MockTransport(handler))
        n = await client.speak("Guten Tag.", "de", "v-one")
        with pytest.raises(VoiceError, match="WAV"):
            await client.speak("kaputt", "de", "v-one")
        health = await client.health()
        await client.aclose()
        fake = FakeVoice(fail={"v-bad"})
        f = await fake.speak("Hello.", "en", "v-one")
        with pytest.raises(VoiceError):
            await fake.speak("Hello.", "en", "v-bad")                 # that voice cannot be cloned
        with pytest.raises(VoiceError):
            await FakeVoice(fail=True).speak("x", "de", "v-one")
        await fake.forget("v-one")
        return n, health, f, fake

    n, health, f, fake = asyncio.run(go())
    assert (n.gen_s, n.model, health) == (7.25, "m", "ok") and abs(n.audio_s - 1.5) < 0.01
    assert f.wav.startswith(b"RIFF") and fake.calls == [("Hello.", "en", "v-one"), ("Hello.", "en", "v-bad")]
    assert fake.forgotten == ["v-one"]

    # the worker process with the placeholder backend (more of it in test_story_voices.py)
    with TestClient(voice_worker.create_app(config.Voice())) as c:
        for _ in range(200):
            if c.get("/health").json()["status"] == "ok":
                break
            asyncio.run(asyncio.sleep(0.01))
        assert c.get("/health").json() == {"status": "ok", "model": "placeholder", "detail": None, "voices": []}
        r = c.post("/speak", json={"text": "Guten Tag.", "language": "de", "voice": "v-one"})
        assert r.status_code == 200 and r.headers["content-type"] == "audio/wav" and r.content.startswith(b"RIFF")
        assert float(r.headers["x-audio-seconds"]) == pytest.approx(2.0, abs=0.01)
        assert c.post("/speak", json={"text": "Bonjour.", "language": "fr", "voice": "v-one"}).status_code == 422
        assert c.post("/speak", json={"text": "", "language": "de", "voice": "v-one"}).status_code == 422


def test_voice_is_off_by_default_and_its_settings_are_checked():
    cfg = config.load()
    assert cfg.voice.enabled is False and cfg.voice.backend == "placeholder" and cfg.voice.voices_dir == "data/voice_ref"
    with pytest.raises(ValueError, match="voice.backend"):
        config.load(overrides={"voice": {"backend": "elevenlabs"}})
    with pytest.raises(ValueError, match="voice.voices_dir"):
        config.load(overrides={"voice": {"voices_dir": " "}})
    with pytest.raises(ValueError, match="voice.timeout_s"):
        config.load(overrides={"voice": {"timeout_s": 0}})


def test_a_key_that_is_not_known_is_a_mistake(config_root):
    (config_root / "story.local.toml").write_text('[voice]\nlangauge = "de"\n')
    with pytest.raises(ValueError, match="unknown config key: voice.langauge"):
        config.load()


def test_a_summary_is_shorter_than_its_talk():
    """A talk of 58 words was once summarised in 190: the target was 160 words whatever had been said."""
    assert [prompts.summary_target(n, 160) for n in (None, 2000, 485, 300, 58, 40, 2)] == [160, 160, 160, 150, 29, 20, 1]
    full = prompts.summary_messages("en", "", [], {}, [], [], 160, 60000, 2000)[0]["content"]
    assert "between 144 and 184 words in three paragraphs" in full and "Use that room" in full
    assert full == prompts.summary_messages("en", "", [], {}, [], [], 160, 60000)[0]["content"]
    for spoken, shape in ((300, "at most 150 words, two or three paragraphs"), (100, "at most 50 words, one or two paragraphs"),
                          (58, "at most 29 words, one paragraph of two or three sentences"), (40, "at most 20 words, one or two sentences")):
        short = prompts.summary_messages("de", "", [], {}, [], [], 160, 60000, spoken)[0]["content"]
        assert shape in short and f"only about {spoken} words" in short, spoken
        assert "Use that room" not in short and "between" not in short
    for system in (full, short):
        assert "Never invent anything." in system and "no conclusion" in system

    sentence = "Eins zwei drei vier fünf sechs sieben acht neun zehn."           # ten words
    long = " ".join([sentence] * 12)                                             # what a model wrote regardless
    for spoken in (58, 40, 100, 300):
        target = prompts.summary_target(spoken, 160)
        words = len(repair_summary({"text": long}, [], target, spoken)["text"].split())
        assert 0 < words <= round(target * 1.5) and words < spoken, (spoken, words)
    assert len(repair_summary({"text": long}, [], 160, 100)["text"].split()) < 100   # even with a target that is too high
    assert repair_summary({"text": long}, [], 160)["text"] == long                   # a talk of full length: as before


# ------------------------------------------------------------------------ live translation
class Deliveries:
    """Stands in for the client of the transcription service: keeps what was delivered."""

    def __init__(self):
        self.sent, self.down = [], False

    async def post_translation(self, *what):
        if self.down:
            raise PushError("POST: no answer (ConnectError)")
        self.sent.append(what)


def final(i, text, language="de", **more):
    return {"type": "final", "session_id": SID, "id": f"{SID}-{i:05d}", "language": language, "text": text, **more}


async def translated(tr):
    worker = asyncio.create_task(tr.run())
    await tr.queue.join()
    worker.cancel()


def test_live_transcript_is_translated_into_the_language_of_the_display():
    async def scenario():
        app = StubApp(Deliveries())
        app.writer = None
        tr = Translator(app)
        assert tr.offer(final(0, "Guten Tag.")) is False                        # the display shows the talk as spoken
        tr.target = "en"
        assert tr.offer(final(1, "Good day.", "en")) is False                   # spoken in that language anyway
        assert tr.offer(final(2, "  ")) is False and tr.offer({"type": "final"}) is False
        assert tr.offer(final(3, "Guten  Tag.", translation={"en": "Good day (first)."})) and tr.offer(final(4, "Wie geht es?"))
        await translated(tr)
        assert app.spark1.sent == [(SID, f"{SID}-00003", "en", "[fake translation] Guten Tag.", "fake-llm"),
                                   (SID, f"{SID}-00004", "en", "[fake translation] Wie geht es?", "fake-llm")]
        system, user = (m["content"] for m in app.llm.calls[-1][2])
        assert "talk is in German" in system and "reads it in English" in system
        # each piece comes with what was said before it and how that was translated
        assert "Guten Tag.\n  -> [fake translation] Guten Tag." in user and user.endswith("Next piece:\nWie geht es?")
        assert app.llm.asked[f"translate {SID}-00004"]["temperature"] == 0.1
        assert (tr.done, tr.failed, tr.skipped) == (2, 0, 0) and tr.last_s is not None

        # the writer model does it when there is one: it has nothing else to do during a talk
        app.writer = FakeLLM()
        tr.offer(final(5, "Danke."))
        await translated(tr)
        assert app.writer.calls and len(app.llm.calls) == 2
    asyncio.run(scenario())


def test_live_translation_gives_up_on_a_piece_and_goes_on(caplog):
    async def scenario():
        app = StubApp(Deliveries())
        app.writer = None
        app.llm = FakeLLM(fail=lambda name, tag: tag.endswith("00001"), answers={f"translate {SID}-00002": '"Fine."',
                                                                                 f"translate {SID}-00003": "x" * 500})
        tr = Translator(app)
        tr.target = "en"
        for i, text in enumerate(("Erstens.", "Zweitens.", "Gut.", "Kurz.", "Fünftens.")):
            tr.offer(final(i, text, translation={"en": f"first {i}"}))
        tr.queue.put_nowait(Piece(SID, f"{SID}-00009", "de", "en", "Zu spät.", "too late", -1e9))      # waited for ages
        with caplog.at_level(logging.WARNING, logger="livestory.translate"):
            await translated(tr)
        sent = {seg[-5:]: text for _, seg, _, text, _ in app.spark1.sent}
        assert sent == {"00000": "[fake translation] Erstens.", "00002": "Fine.", "00004": "[fake translation] Fünftens."}
        assert (tr.done, tr.failed, tr.skipped) == (3, 2, 1)
        assert len([r for r in caplog.records if "further failures are not logged" in r.message]) == 2      # per outage
        # what could not be translated stays in the context, with the translation it came with
        assert list(tr.history[SID])[-3:] == [("Kurz.", "first 3"), ("Fünftens.", "[fake translation] Fünftens."),
                                             ("Zu spät.", "too late")]
        app.spark1.down = True                                                 # the transcription service is away
        tr.offer(final(6, "Sechstens."))
        await translated(tr)
        assert tr.failed == 3 and len(app.spark1.sent) == 3
    asyncio.run(scenario())


def test_answer_of_the_translator_is_cleaned():
    assert clean('  "He held on\n tight."  ', "Er hielt sich fest.") == "He held on tight."
    assert clean('"Stop," he said.', "«Halt», sagte er.") == '"Stop," he said.'           # the quotation marks are the speaker's
    assert clean("Translation: Good day.", "Guten Tag.") == "Good day."
    assert clean("", "Guten Tag.") == "" and clean("word " * 60, "Guten Tag.") == ""        # nothing, or far more than was said
