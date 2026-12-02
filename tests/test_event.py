"""The programme and what hangs on it (docs/INTERFACE.md): programme and talks, one summary per language, the
heartbeat of the story service, operator settings that survive a restart."""
import json

import pytest

from livetx import export
from livetx.asr.textproc import Vocab
from livetx.config import load, load_programme
from livetx.stage import StageHealth
from livetx.store import Store
from test_stage import api, app_client, filled  # noqa: F401  (fixtures)
from test_store import T0

PROGRAMME = '''
name = "Tech Session"
style = "riso"

[styles]
brand = "ink drawing with   a blue accent"

[[talk]]
key = "ai"
title = "Keynote 1"
speakers = ["Anna Muster", "Co-Host"]
vocab = ["Agentic AI | agentic A I", "lattice"]

[[talk]]
key = "pqc"
title = "Keynote 2"
speakers = ["Ben Beispiel"]
style = "brand"
'''


# ------------------------------------------------------------------ programme
def test_programme_file(tmp_path):
    assert load_programme(tmp_path / "missing.toml") is None
    f = tmp_path / "event.toml"
    f.write_text(PROGRAMME)
    prog = load_programme(f)
    assert prog.name == "Tech Session" and prog.summary_languages == ["de", "en"]
    assert [t.key for t in prog.talks] == ["ai", "pqc"] and prog.talk("pqc").style == "brand"
    assert prog.talk("nope") is None
    # the six built-in styles, plus the one of the file
    assert list(prog.styles) == ["editorial", "ink", "papercraft", "riso", "watercolour", "blueprint", "brand"]
    assert prog.styles["brand"] == "ink drawing with a blue accent"
    public = prog.public()
    assert public["event"] == {"name": "Tech Session", "host": "", "summary_languages": ["de", "en"], "style": "riso"}
    assert public["styles"][0]["key"] == "editorial" and public["styles"][0]["text"].startswith("flat editorial")
    assert public["styles"][-1] == {"key": "brand", "text": "ink drawing with a blue accent"}
    assert public["talks"][0] == {"key": "ai", "title": "Keynote 1", "speakers": ["Anna Muster", "Co-Host"],
                                  "names": ["Anna Muster", "Co-Host"], "style": None}
    assert public["talks"][1]["style"] == "brand" and public["talks"][1]["names"] == ["Ben Beispiel"]
    # the host of the event has the second transmitter where a talk names one speaker; he is not one of its speakers
    f.write_text('host = "Fredy Müller"\n' + PROGRAMME)
    hosted = load_programme(f).public()
    assert hosted["event"]["host"] == "Fredy Müller"
    assert [(t["speakers"], t["names"]) for t in hosted["talks"]] == [
        (["Anna Muster", "Co-Host"], ["Anna Muster", "Co-Host"]), (["Ben Beispiel"], ["Ben Beispiel", "Fredy Müller"])]
    f.write_text(PROGRAMME)
    vocab = Vocab.load(None, prog.vocab_lines())
    assert vocab.terms == ["Agentic AI", "lattice"] and vocab.apply("agentic a i") == "Agentic AI"

    for broken, message in ((PROGRAMME + '\n[[talk]]\nkey = "ai"\n', "used twice"),
                            (PROGRAMME + '\n[[talk]]\ntitle = "ohne"\n', "needs a key"),
                            (PROGRAMME.replace("speakers =", "speaker =", 1), "unknown config key"),
                            ('summary_languages = ["fr"]\n', "summary_languages"),
                            ('style = "oil painting"\n', "style must be one of"),
                            (PROGRAMME.replace('style = "brand"', 'style = "comic"'), "talk 'pqc': style"),
                            ('[styles]\n"Big One" = "x"\n', "lower-case key"),
                            ('[styles]\nink = ""\n', "description"),
                            ('colour = "red"\n', "unknown config key")):
        f.write_text(broken)
        with pytest.raises(ValueError, match=message):
            load_programme(f)


@pytest.fixture
def event_client(tmp_path):
    """The whole app with a programme file, around an engine that is never started."""
    import numpy as np
    import soundfile as sf
    from fastapi.testclient import TestClient
    from livetx.engine import Engine
    from livetx.server import create_app
    (tmp_path / "event.toml").write_text(PROGRAMME)
    sf.write(tmp_path / "silence.wav", np.zeros((1600, 2), dtype="float32"), 16000)
    overrides = {"audio": {"source": "file", "file": str(tmp_path / "silence.wav"), "record": False},
                 "storage": {"data_dir": str(tmp_path / "data")}, "stage": {"token": "tok"},
                 "event": {"programme": str(tmp_path / "event.toml")}}

    def make():
        engine = Engine(load(overrides=overrides))
        client = TestClient(create_app(engine))
        client.engine = engine
        made.append(engine)
        return client

    made = []
    yield make
    for engine in made:
        engine.source.close()
        engine.store.close()


def test_session_from_a_talk(event_client):
    client = event_client()
    engine, events = client.engine, []
    engine.emit = events.append
    engine.ready = True
    assert client.get("/api/programme").json()["talks"][1]["key"] == "pqc"
    assert "Agentic AI" in engine.vocab.terms                      # the talks' vocabulary is boosted from the start
    assert client.post("/api/session/start", json={"talk": "nope"}).status_code == 422
    assert engine.session is None and events == []

    r = client.post("/api/session/start", json={"talk": "pqc"})
    assert r.status_code == 200 and r.json()["title"] == "Keynote 2" and r.json()["talk"] == "pqc"
    # one name in the programme: the second channel keeps the name it had
    assert engine.config["speakers"] == ["Ben Beispiel", "Speaker 2"]
    assert [e["type"] for e in events] == ["session", "config"] and events[0]["session"]["talk"] == "pqc"
    state = client.get("/api/state").json()
    assert state["session"]["talk"] == "pqc" and state["config"]["speakers"][0] == "Ben Beispiel"
    assert client.get("/api/sessions").json()[0]["talk"] == "pqc"
    assert json.loads(client.get("/api/export/json").text)["session"]["talk"] == "pqc"
    stored = engine.store.session(r.json()["id"])
    assert stored["settings"]["talk"] == "pqc" and stored["settings"]["speakers"][0] == "Ben Beispiel"


def test_session_without_a_talk_and_title_override(event_client):
    client = event_client()
    client.engine.ready = True
    r = client.post("/api/session/start", json={"talk": "ai", "title": "Anderer Titel"})
    assert r.json()["title"] == "Anderer Titel" and r.json()["talk"] == "ai"
    assert client.engine.config["speakers"] == ["Anna Muster", "Co-Host"]


def test_the_host_has_the_second_transmitter_and_names_sent_with_the_start_go_first(event_client, tmp_path):
    (tmp_path / "event.toml").write_text('host = "Fredy Müller"\n' + PROGRAMME)

    def started(body: dict):
        """A fresh service, one start (the engine of this fixture never runs, so a session never ends)."""
        client = event_client()
        client.engine.ready = True
        return client, client.post("/api/session/start", json=body)

    client, r = started({"talk": "pqc"})
    assert client.get("/api/programme").json()["talks"][1]["names"] == ["Ben Beispiel", "Fredy Müller"]
    assert r.status_code == 200 and client.engine.config["speakers"] == ["Ben Beispiel", "Fredy Müller"]
    assert client.engine.config["speakers_talk"] == "pqc"         # the names in the fields are this talk's
    assert client.engine.store.session(r.json()["id"])["settings"]["speakers"] == ["Ben Beispiel", "Fredy Müller"]
    # a talk with two names of its own keeps them
    client, r = started({"talk": "ai"})
    assert r.status_code == 200 and client.engine.config["speakers"] == ["Anna Muster", "Co-Host"]
    # what stands in the operator's fields is sent with the start and goes before the programme: with or without a talk
    client, r = started({"talk": "pqc", "speakers": ["Dr. Ben Beispiel", " Eine Vertretung "]})
    assert client.engine.config["speakers"] == ["Dr. Ben Beispiel", "Eine Vertretung"] and r.json()["talk"] == "pqc"
    client, r = started({"speakers": ["", "Gast"]})
    assert r.status_code == 200 and client.engine.config["speakers"] == ["Speaker 1", "Gast"]
    # names that are no list are turned down before anything starts or changes
    client, r = started({"talk": "pqc", "speakers": "Ben"})
    assert r.status_code == 422 and client.engine.session is None


def test_the_service_notes_for_which_talk_the_names_were_filled_in(event_client):
    client = event_client()
    assert client.get("/api/state").json()["config"]["speakers_talk"] == ""
    # what the operator page sends when a talk is picked: its names, and whose they are
    config = client.post("/api/config", json={"speakers": ["Ben Beispiel", "Gast"], "speakers_talk": "pqc"}).json()
    assert (config["speakers"], config["speakers_talk"]) == (["Ben Beispiel", "Gast"], "pqc")
    # a name changed afterwards leaves the note alone: the page does not fill the names of that talk again
    assert client.post("/api/config", json={"speakers": ["Ben Beispiel", "Jemand anders"]}).json()["speakers_talk"] == "pqc"
    assert client.post("/api/config", json={"speakers_talk": "nope"}).status_code == 422
    assert client.post("/api/config", json={"speakers_talk": 7}).status_code == 422
    # ... and it is there again after a restart
    again = event_client().get("/api/state").json()["config"]
    assert (again["speakers"], again["speakers_talk"]) == (["Ben Beispiel", "Jemand anders"], "pqc")
    assert client.post("/api/config", json={"speakers_talk": ""}).json()["speakers_talk"] == ""


def test_the_state_lists_the_models_of_this_machine(event_client):
    client = event_client()
    engine = client.engine
    models = client.get("/api/state").json()["models"]["list"]
    # nothing is loaded in this test: the engine is never started
    assert [m["key"] for m in models][0] == "streaming" and models[-1] == {"key": "vad", "name": "silero-vad", "state": "loading",
                                                                         "detail": None}
    assert {m["state"] for m in models} == {"loading"} and all(m["name"] for m in models)
    engine.ready = True
    models = {m["key"]: m for m in client.get("/api/state").json()["models"]["list"]}
    assert models["streaming"]["state"] == "ok" and models["vad"]["state"] == "ok"
    if "final" in models:                          # the model for the finished text loads after the others
        assert models["final"]["state"] == "loading"
        engine.final_error = "no such model"
        failed = {m["key"]: m for m in client.get("/api/state").json()["models"]["list"]}["final"]
        assert (failed["state"], failed["detail"]) == ("down", "no such model")
    engine.ready, engine.error = False, "CUDA out of memory"
    first = client.get("/api/state").json()["models"]["list"][0]
    assert (first["state"], first["detail"]) == ("down", "CUDA out of memory")


def test_no_programme_file(app_client):
    programme = app_client.get("/api/programme").json()
    assert programme["event"] is None and programme["talks"] == []
    assert [s["key"] for s in programme["styles"]] == ["editorial", "ink", "papercraft", "riso", "watercolour", "blueprint"]
    assert app_client.get("/api/state").json()["config"]["style"] == "editorial"
    assert app_client.post("/api/config", json={"style": "blueprint"}).json()["style"] == "blueprint"
    app_client.engine.ready = True
    assert app_client.post("/api/session/start", json={"talk": "ai"}).status_code == 422
    r = app_client.post("/api/session/start", json={"title": "Frei"})
    assert r.status_code == 200 and r.json()["talk"] is None


# ------------------------------------------------------------------ operator settings on disk
def test_settings_survive_a_restart(event_client):
    client = event_client()
    client.post("/api/config", json={"layout": "split", "theme": "dark", "images": False, "audience_mode": "standby",
                                     "next_title": "Keynote 2", "speakers": ["A", "B"], "show_partials": False,
                                     "language": "en", "chunk_ms": 560})
    saved = json.loads((client.engine.store.dir / "settings.json").read_text())
    assert saved["layout"] == "split" and saved["language"] == "en"
    assert "standby_title" not in saved                            # the event's name is not the operator's setting
    client.engine.store.close()

    again = event_client().engine                                  # no talk was interrupted
    c = again.config
    assert (c["layout"], c["theme"], c["images"], c["audience_mode"], c["next_title"], c["show_partials"]) == \
        ("split", "dark", False, "standby", "Keynote 2", False)
    assert c["speakers"] == ["A", "B"]
    assert (c["language"], c["chunk_ms"]) == ("auto", 320)         # those come from the configuration again

    again.ready = True
    again.start_session("Läuft")                                   # ... and is then killed
    again.set_config(language="en", chunk_ms=560)
    again.store.close()
    resumed = event_client().engine
    assert (resumed.config["language"], resumed.config["chunk_ms"]) == ("en", 560)
    assert resumed.config["audience_mode"] == "live"


def test_broken_settings_file_is_ignored(event_client):
    client = event_client()
    path = client.engine.store.dir / "settings.json"
    client.engine.store.close()
    for content in ("{ not json", "[1, 2]", json.dumps({"layout": "grid", "theme": "dark", "images": "yes"})):
        path.write_text(content)
        c = event_client().engine.config
        assert (c["layout"], c["images"]) == ("strip", True)
        made_dark = content.startswith('{"layout"')
        assert c["theme"] == ("dark" if made_dark else "light")   # the valid key of a partly broken file still counts
        made_dark and path.unlink()


def test_show_partials_must_be_boolean(app_client):
    assert app_client.post("/api/config", json={"show_partials": "no"}).status_code == 422
    assert app_client.post("/api/config", json={"speakers": "Anna"}).status_code == 422
    assert app_client.post("/api/config", json={"show_partials": False}).json()["show_partials"] is False


# ------------------------------------------------------------------ one summary per language
def test_summary_versions(api):
    base = f"/api/sessions/{api.sid}/summary"
    assert api.post(base, json={"text": "x", "language": "fr"}).status_code == 422
    en = api.post(base, json={"title": "Post-quantum", "text": "English text.", "language": "en",
                              "highlights": [{"minute": 1, "caption": "Standards"}]}).json()
    assert list(en["versions"]) == ["en"] and (en["language"], en["title"]) == ("en", "Post-quantum")
    de = api.post(base, json={"title": "Post-Quanten", "text": "Deutscher Text.", "language": "de"}).json()
    assert list(de["versions"]) == ["de", "en"]                   # German first, whatever arrived first
    assert (de["language"], de["title"], de["text"], de["highlights"]) == ("de", "Post-Quanten", "Deutscher Text.", [])
    assert de["versions"]["en"]["highlights"] == [{"minute": 1, "caption": "Standards"}]
    assert de["updated_wall"] == max(v["updated_wall"] for v in de["versions"].values())
    assert api.events[-1] == de and api.get(base).json() == {k: v for k, v in de.items() if k != "type"}

    # a second German summary replaces the German one only
    again = api.post(base, json={"text": "Neuer Text.", "language": "de"}).json()
    assert again["versions"]["de"]["text"] == "Neuer Text." and again["versions"]["de"]["title"] is None
    assert again["versions"]["en"]["text"] == "English text."

    md = export.export(api.store, api.sid, "md")
    assert md.index("## Summary (de)") < md.index("## Summary (en): Post-quantum") < md.index("## Minute 0")
    assert "- Minute 1: Standards" in md
    assert json.loads(export.export(api.store, api.sid, "json"))["summary"]["versions"]["en"]["title"] == "Post-quantum"

    before = api.store.summary(api.sid)
    api.store.db.execute("DELETE FROM summary_versions")
    assert api.store.summary(api.sid) is None
    api.store.rebuild()
    assert api.store.summary(api.sid) == before


def test_summaries_from_before_the_versions_are_kept(tmp_path):
    store, s, _ = filled(tmp_path)
    store.db.execute("INSERT INTO summaries (session_id,title,text,language,highlights,updated_wall) VALUES (?,?,?,?,?,?)",
                     (s["id"], "Alt", "Alter Text.", None, "[]", store.wall(T0 + 200)))
    store.close()
    again = Store(tmp_path)
    assert again.summary(s["id"])["versions"]["und"]["text"] == "Alter Text." and again.summary(s["id"])["title"] == "Alt"


# ------------------------------------------------------------------ heartbeat of the story service
def test_stage_heartbeat(api):
    assert api.get("/api/stage/status").json() is None
    assert api.post("/api/stage/status", json={}).status_code == 422
    assert api.post("/api/stage/status", json={"state": "sleeping"}).status_code == 422
    assert api.events == []
    body = {"state": "busy", "detail": "minute 7: picture", "queue": 1, "workers": {"llm": "ok", "image": "broken"},
            "models": [{"key": "llm", "name": "qwen38-27b", "state": "ok", "more": 1}, {"key": "image", "name": "x", "state": "broken"},
                       {"key": "voice", "state": "loading"}, "nonsense", {"name": "no key", "state": "ok"}],
            "last": {"prompt_s": 2.123, "image_s": 9.4, "summary_s": None, "other": 1},
            "telemetry": {"gpu_temp_c": 61, "zone_max_c": 72.5, "gpu_power_w": "hot"}, "version": "0.1.0", "junk": [1]}
    ev = api.post("/api/stage/status", json=body).json()
    assert ev == api.events[-1] and ev["type"] == "stage_status" and ev["received_wall"]
    assert (ev["state"], ev["detail"], ev["queue"], ev["version"]) == ("busy", "minute 7: picture", 1, "0.1.0")
    assert ev["workers"] == {"llm": "ok"}                          # only the known states are passed on
    # the models behind the workers, by name: what the operator page lists for the second machine
    assert ev["models"] == [{"key": "llm", "name": "qwen38-27b", "state": "ok"}, {"key": "voice", "name": "", "state": "loading"}]
    assert ev["last"] == {"prompt_s": 2.12, "image_s": 9.4, "summary_s": None, "voice_s": None}
    tele = ev["telemetry"]
    assert (tele["gpu_temp_c"], tele["zone_max_c"], tele["gpu_power_w"], tele["mem_available_gb"]) == (61.0, 72.5, None, None)
    assert tele["gpu_util_pct"] is None and tele["load1"] is None and tele["zones_c"] == {}
    full = {"state": "idle", "telemetry": {"gpu_util_pct": 97, "gpu_clock_mhz": 2890, "load1": 1.4, "uptime_s": 86400,
                                           "mem_total_gb": 121.6, "zones_c": {"thermal_zone0": 72.5, "thermal_zone1": "x"}}}
    tele = api.post("/api/stage/status", json=full).json()["telemetry"]
    assert (tele["gpu_util_pct"], tele["gpu_clock_mhz"], tele["load1"], tele["uptime_s"]) == (97.0, 2890.0, 1.4, 86400.0)
    assert tele["zones_c"] == {"thermal_zone0": 72.5, "thermal_zone1": None}
    api.post("/api/stage/status", json=body)
    assert "junk" not in ev
    got = api.get("/api/stage/status").json()
    assert got["state"] == "busy" and 0 <= got["age_s"] < 5
    # nothing of this is stored with the session
    assert "stage_status" not in (api.store.session_dir(api.sid) / "events.jsonl").read_text()

    api.token["value"] = "s3cret"
    assert api.post("/api/stage/status", json={"state": "idle"}).status_code == 403
    assert api.post("/api/stage/status", json={"state": "idle"}, headers={"X-Stage-Token": "s3cret"}).status_code == 200
    assert api.get("/api/stage/status").json()["state"] == "idle"  # reading stays open


def test_hello_carries_the_stage_health(app_client):
    with app_client.websocket_connect("/ws") as ws:
        assert ws.receive_json()["stage"] is None
    app_client.post("/api/stage/status", json={"state": "idle", "queue": 0}, headers={"X-Stage-Token": "tok"})
    with app_client.websocket_connect("/ws") as ws:
        stage = ws.receive_json()["stage"]
    assert stage["state"] == "idle" and stage["queue"] == 0 and "age_s" in stage


def test_health_age():
    health = StageHealth()
    assert health.current() is None
    health.update({"state": "idle"}, "2026-12-02T14:00:00.000+01:00")
    health._at -= 20
    assert 20 <= health.current()["age_s"] < 21


# ------------------------------------------------------------------ exposed only with a token
def test_refuses_to_listen_on_the_network_without_a_token(tmp_path, monkeypatch, capsys):
    import sys
    from livetx import __main__ as entry
    # the last configuration file wins: this test must refuse even on a machine whose local.toml has a token
    (tmp_path / "no_token.toml").write_text('[stage]\ntoken = ""\n')
    monkeypatch.setattr(sys, "argv", ["livetx", "--host", "0.0.0.0", "--data-dir", str(tmp_path),
                                      "--config", str(tmp_path / "no_token.toml")])
    monkeypatch.delenv("LIVETX_CONFIG", raising=False)
    with pytest.raises(SystemExit) as stop:
        entry.main()
    assert stop.value.code == 2 and "[stage] token" in capsys.readouterr().err


# ------------------------------------------------------------------ picture styles
def test_style_follows_the_talk_and_the_operator(event_client):
    client = event_client()
    engine, events = client.engine, []
    engine.emit = events.append
    engine.ready = True
    assert engine.config["style"] == "riso"                        # the event's style until a talk starts
    assert client.post("/api/config", json={"style": "comic"}).status_code == 422
    assert client.post("/api/config", json={"style": "watercolour"}).json()["style"] == "watercolour"
    assert events[-1]["type"] == "config" and events[-1]["config"]["style"] == "watercolour"

    r = client.post("/api/session/start", json={"talk": "pqc"})    # this talk names its own style
    assert engine.config["style"] == "brand" and events[-1]["config"]["style"] == "brand"
    assert engine.store.session(r.json()["id"])["settings"]["style"] == "brand"
    assert client.post("/api/config", json={"style": "ink"}).json()["style"] == "ink"     # switched during the talk
    engine.session = None                                          # as if stopped
    client.post("/api/session/start", json={"talk": "ai"})         # no style of its own: the event's
    assert engine.config["style"] == "riso"


def test_selected_style_survives_a_restart(event_client):
    client = event_client()
    client.post("/api/config", json={"style": "papercraft"})
    client.engine.store.close()
    assert event_client().engine.config["style"] == "papercraft"


# ------------------------------------------------------------------ the language of a minute
def test_minute_carries_the_language_most_of_it_was_spoken_in(tmp_path):
    from livetx.minutes import MinuteTracker
    from test_store import seg
    store = Store(tmp_path)
    s = store.start_session("Keynote 1", T0, {})
    seg(store, s, 0, 5.0, 9.0, "Ein langer deutscher Satz über Kryptografie und Schlüssel.")
    rec = seg(store, s, 1, 12.0, 14.0, "Harvest now.")
    store.db.execute("UPDATE segments SET language='en' WHERE id=?", (rec["id"],))
    mt = MinuteTracker(store, s)
    closed = [mt.close(n, T0 + 125) for n in mt.due(125.0, None)]
    assert [m["language"] for m in closed] == ["de", None]          # minute 1 had no speech
    assert store.minute(s["id"], 0)["language"] == "de" and store.minutes(s["id"])[1]["language"] is None
    store.db.execute("UPDATE segments SET language='en'")
    assert store.minute(s["id"], 0)["language"] == "en"


def test_idle_replay_file_raises_no_silence_alarm(app_client):
    engine = app_client.engine                                    # a file source that was never started
    engine.meter.alarms["silence"] = [True, True]                 # what the meter says after 10 s of zeros
    assert engine._alarm_state()["silence"] == [False, False]
    engine.source.playing = True                                  # during the replay a silent channel is an alarm
    assert engine._alarm_state()["silence"] == [True, True]
    engine.source.status = "eof"
    assert engine._alarm_state()["silence"] == [False, False]


def test_standby_title_starts_as_the_event_name_and_the_operator_can_change_or_empty_it(event_client):
    client = event_client()
    name = client.engine.programme.name
    assert name and client.get("/api/state").json()["config"]["standby_title"] == name
    settings = client.engine.store.dir / "settings.json"

    client.post("/api/config", json={"next_title": "Keynote 1"})                   # the two are separate
    assert client.engine.config["standby_title"] == name
    assert client.post("/api/config", json={"standby_title": "  Pause bis 15:30  "}).json()["standby_title"] == "Pause bis 15:30"
    assert client.post("/api/config", json={"standby_title": 7}).status_code == 422
    assert client.post("/api/session/start", json={"title": "Keynote 1"}).status_code in (200, 409)
    assert client.engine.config["standby_title"] == "Pause bis 15:30"              # it stays through the talks
    client.engine.store.close()
    assert event_client().engine.config["standby_title"] == "Pause bis 15:30"      # ... and through a restart

    client = event_client()
    assert client.post("/api/config", json={"standby_title": ""}).json()["standby_title"] == ""
    assert json.loads(settings.read_text())["standby_title"] == ""
    client.engine.store.close()
    assert event_client().engine.config["standby_title"] == ""                     # emptied on purpose stays empty

    client = event_client()
    client.post("/api/config", json={"standby_title": name})                       # back to the event's name
    assert "standby_title" not in json.loads(settings.read_text())
    client.engine.store.close()


def test_a_settings_file_from_before_the_standby_title_keeps_its_announced_talk(event_client):
    first = event_client()
    settings = first.engine.store.dir / "settings.json"
    first.engine.store.close()
    settings.write_text(json.dumps({"layout": "split", "standby_title": "Keynote 2"}))
    c = event_client().engine.config
    assert (c["standby_title"], c["next_title"], c["layout"]) == (first.engine.programme.name, "Keynote 2", "split")


# ------------------------------------------------------------------ microphone switches, display language
def floor_run(windows, mics=(True, True)):
    """Feed (probability, level) pairs per channel through a Floor; who spoke in each window."""
    from livetx.engine import Floor
    floor = Floor(2, 0.5, 6.0)
    return [floor.step([w[0][0], w[1][0]], [w[0][1], w[1][1]], list(mics)) for w in windows]


SPEECH, QUIET = 0.9, 0.1


def test_the_far_microphone_does_not_write_the_same_voice_again():
    """A reading with both transmitters on: the host's hears the reader 15 dB quieter, and between two
    syllables the reader's own microphone drops below it for a window or two."""
    word = [((SPEECH, -25.0), (SPEECH, -40.0))] * 8
    dip = [((SPEECH, -52.0), (SPEECH, -44.0))] * 2          # the echo of the room is still in the far one
    gap = [((QUIET, -60.0), (SPEECH, -46.0))] * 3           # ... and the detector still calls it speech
    spoke = floor_run((word + dip + word + gap) * 6)
    assert not any(s[1] for s in spoke)                     # nothing opens on the far microphone
    assert sum(s[0] for s in spoke) == 6 * 18               # the near one speaks whenever speech is detected in it


def test_one_voice_equally_loud_in_two_microphones_is_written_once():
    both = [((SPEECH, -25.0 + (i % 3)), (SPEECH, -26.0 + ((i + 1) % 3))) for i in range(120)]      # within 2 dB, to and fro
    spoke = floor_run(both)
    assert all(sum(s) == 1 for s in spoke)                  # one of them at any moment, never both
    assert sum(1 for a, b in zip(spoke, spoke[1:]) if a != b) == 0      # ... and the same one throughout


def test_the_floor_passes_to_who_speaks_next():
    a_talks = [((SPEECH, -25.0), (SPEECH, -40.0))] * 40     # each is heard 15 dB quieter by the other's microphone
    pause = [((QUIET, -65.0), (QUIET, -65.0))] * 6          # 0.2 s
    b_talks = [((SPEECH, -40.0), (SPEECH, -25.0))] * 40
    spoke = floor_run(a_talks + pause + b_talks + pause + a_talks)
    assert all(s == [True, False] for s in spoke[:40])
    late = next(i for i, s in enumerate(spoke[46:86]) if s[1])
    assert late <= 5                                        # B is written from within 0.16 s of starting (the segment reaches back 0.2 s)
    assert all(s == [False, True] for s in spoke[46 + late:86])
    assert all(s == [True, False] for s in spoke[92 + 5:])
    # ... and at once when B answers without any pause but clearly louder
    spoke = floor_run(a_talks + [((SPEECH, -45.0), (SPEECH, -22.0))] * 20)
    assert next(i for i, s in enumerate(spoke[40:]) if s[1]) <= 8 and not any(sum(s) == 2 for s in spoke)


def test_a_switched_off_microphone_is_not_listened_to():
    loud_host = [((SPEECH, -40.0), (SPEECH, -20.0))] * 30   # the microphone that is off may be the louder one
    assert all(s == [True, False] for s in floor_run(loud_host, mics=(True, False)))
    assert all(s == [False, True] for s in floor_run(loud_host))
    assert not any(any(s) for s in floor_run(loud_host, mics=(False, False)))
    assert not any(any(s) for s in floor_run([((QUIET, -25.0), (QUIET, -25.0))] * 30))      # loud, but not speech


def test_microphone_switches_and_display_language_are_settings(event_client):
    client = event_client()
    engine, events = client.engine, []
    engine.emit = events.append
    config = client.get("/api/state").json()["config"]
    assert config["mics"] == [True, True] and config["display_language"] == ""
    assert client.post("/api/config", json={"mics": [True, False]}).json()["mics"] == [True, False]
    assert events[-1]["type"] == "config" and events[-1]["config"]["mics"] == [True, False]
    assert client.post("/api/config", json={"mics": [False]}).json()["mics"] == [False, False]     # the rest stays
    for bad in ("off", [1, 0], [True, "no"]):
        assert client.post("/api/config", json={"mics": bad}).status_code == 422
    assert client.post("/api/config", json={"display_language": "en"}).json()["display_language"] == "en"
    assert client.post("/api/config", json={"display_language": "fr"}).status_code == 422
    assert client.post("/api/config", json={"display_language": ""}).json()["display_language"] == ""


def test_a_silent_microphone_that_is_switched_off_raises_no_alarm(event_client):
    engine = event_client().engine
    engine.meter.alarms["silence"] = [True, True]
    assert engine._alarm_state()["silence"] == [False, False]       # the replay file is not playing: no alarm at all
    engine.source.status, engine.source.playing = "ok", True
    assert engine._alarm_state()["silence"] == [True, True]
    engine.set_config(mics=[True, False])
    assert engine._alarm_state()["silence"] == [True, False]


def test_microphones_are_all_on_after_a_restart_unless_a_talk_was_interrupted(event_client):
    client = event_client()
    client.post("/api/config", json={"mics": [True, False], "display_language": "en"})
    client.engine.store.close()

    again = event_client().engine                                  # no talk was interrupted
    assert again.config["mics"] == [True, True]                    # a switch left off cannot silence the next talk
    assert again.config["display_language"] == "en"                # what the display shows is kept

    again.ready = True
    again.start_session("Läuft")                                   # ... and is then killed
    again.set_config(mics=[True, False])
    again.store.close()
    assert event_client().engine.config["mics"] == [True, False]   # the talk goes on as it was
