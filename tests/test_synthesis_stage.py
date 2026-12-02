"""The synthesis slide on the transcription machine: asking for it, receiving it, hiding a line, reading it
out (no GPU, no engine thread, no story service)."""
import json

import pytest

from livestory.voice import placeholder_wav
from livetx.config import load
from livetx.synthesis import SynthesisLibrary, clean_marks, clean_result, clean_slide
from test_store import T0, seg

PROGRAMME = '''
name = "Tech Session"

[[talk]]
key = "ai"
title = "Keynote 1"
speakers = ["Anna Muster"]

[[talk]]
key = "pqc"
title = "Keynote 2"
speakers = ["Ben Beispiel"]
'''
TOKEN = {"X-Stage-Token": "tok"}
PNG = bytes.fromhex("89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4890000000d4944415478da63fccfc0f01f00050001"
                    "ff5ab4a7dd0000000049454e44ae426082")


def result(**changes) -> dict:
    slide = {"headline": "Was muss man zuerst wissen?",
             "talks": [{"talk": "A", "bullets": [{"id": f"A-{i}", "text": f"Aussage A {i}", "sources": [f"A{i}"]} for i in (1, 2, 3)]},
                       {"talk": "B", "bullets": [{"id": f"B-{i}", "text": f"Aussage B {i}", "sources": [f"B{i}"]} for i in (1, 2)]}],
             "synthesis": [{"id": "S-1", "text": "In beiden Feldern kommt der eigene Bestand zuerst.", "sources": ["A3", "B2"],
                            "grounds": "Beide beginnen mit einem Inventar.", "move": "same mechanism", "unknown": 1}]}
    english = json.loads(json.dumps(slide).replace("Aussage", "Statement"))
    body = {"language": "de", "versions": {"de": slide, "en": english},
            "claims": {"A1": {"statement": "a", "quote": "q", "time": "00:05", "exact": True},
                       "B2": {"statement": "b", "quote": "q", "time": "01:10", "exact": False}, "nonsense": {}},
            "links": [{"id": "L-1", "kind": "same mechanism", "text": "Der eigene Bestand zuerst.", "grounds": "Inventar",
                       "sources": ["A3", "B2"], "score": 5, "by": "fake-llm"}],
            "talks": [{"letter": "A", "session_id": "?", "title": "Keynote 1", "speakers": ["Anna Muster"], "words": 300, "claims": 9},
                      {"letter": "B", "session_id": "?", "title": "Keynote 2", "speakers": ["Ben Beispiel"], "words": 280, "claims": 8}],
            "rejected": [{"id": "A-2", "kind": "bullet", "text": "alt", "reason": "eine Zahl", "rewritten": "neu", "kept": True,
                          "second_reason": ""}],
            "dropped": [{"talk": "A"}], "timings": {"total_s": 91.5, "bogus": "x"}, "notes": ["note", 7]}
    body.update(changes)
    return body


@pytest.fixture
def client(tmp_path, monkeypatch):
    """The whole app with a programme of two talks, around an engine that is never started.
    `client.events` collects what is broadcast."""
    import numpy as np
    import soundfile as sf
    from fastapi.testclient import TestClient
    from livetx import server
    from livetx.engine import Engine
    from livetx.server import create_app
    events: list[dict] = []
    monkeypatch.setattr(server.Hub, "emit", lambda self, event: events.append(event))
    (tmp_path / "event.toml").write_text(PROGRAMME)
    sf.write(tmp_path / "silence.wav", np.zeros((1600, 2), dtype="float32"), 16000)
    engine = Engine(load(overrides={"audio": {"source": "file", "file": str(tmp_path / "silence.wav"), "record": False},
                                    "storage": {"data_dir": str(tmp_path / "data")}, "stage": {"token": "tok"},
                                    "event": {"programme": str(tmp_path / "event.toml")}}))
    c = TestClient(create_app(engine))
    c.engine, c.events = engine, events
    yield c
    engine.source.close()
    engine.store.close()


def talk(client, key: str, title: str, at: float = 0.0, stop: bool = True) -> str:
    """A session started from a talk of the programme, with something said in it."""
    store = client.engine.store
    s = store.start_session(title, T0 + at, {"talk": key})
    seg(store, s, 0, 5.0, 9.0, "Es wurde etwas gesagt.")
    if stop:
        store.stop_session(s["id"], 60.0, T0 + at + 60)
    return s["id"]


def story_is_there(client):
    assert client.post("/api/stage/status", json={"state": "idle"}, headers=TOKEN).status_code == 200


def of(events: list[dict], kind: str) -> list[dict]:
    return [e for e in events if e["type"] == kind]


def ready(client) -> tuple[str, list[str]]:
    """Two talks stopped, the slide asked for and delivered. Returns its id and the sessions."""
    a, b = talk(client, "ai", "Keynote 1"), talk(client, "pqc", "Keynote 2", 600)
    client.engine.after_stop(b)
    sid = client.get("/api/synthesis").json()["id"]
    body = result()
    body["talks"][0]["session_id"], body["talks"][1]["session_id"] = a, b
    assert client.post(f"/api/synthesis/{sid}/result", json=body, headers=TOKEN).status_code == 200
    return sid, [a, b]


# ------------------------------------------------------------------ asking for it
def test_the_slide_is_asked_for_when_the_last_talk_of_the_programme_has_stopped(client):
    assert client.get("/api/synthesis").status_code == 404
    a = talk(client, "ai", "Keynote 1")
    client.engine.after_stop(a)
    assert client.get("/api/synthesis").status_code == 404 and not of(client.events, "synthesis_request")
    b = talk(client, "pqc", "Keynote 2", 600)
    client.engine.after_stop(b)
    request = of(client.events, "synthesis_request")
    assert len(request) == 1 and request[0]["sessions"] == [a, b]             # in the programme's order
    current = client.get("/api/synthesis").json()
    assert (current["id"], current["status"], current["sessions"]) == (request[0]["id"], "requested", [a, b])
    assert of(client.events, "synthesis")[-1]["synthesis"]["status"] == "requested"
    client.engine.after_stop(b)                                                # told twice: asked once
    assert len(of(client.events, "synthesis_request")) == 1
    assert client.engine.hello()["synthesis"]["id"] == current["id"]           # a page that connects later has it


def test_a_talk_given_again_gets_a_new_slide_and_a_session_outside_the_programme_none(client):
    a, b = talk(client, "ai", "Keynote 1"), talk(client, "pqc", "Keynote 2", 600)
    client.engine.after_stop(b)
    extra = talk(client, "", "Fragen", 1200)
    client.engine.after_stop(extra)
    assert len(of(client.events, "synthesis_request")) == 1
    again = talk(client, "ai", "Keynote 1", 1800)
    client.engine.after_stop(again)
    assert [e["sessions"] for e in of(client.events, "synthesis_request")] == [[a, b], [again, b]]


def test_a_session_of_another_day_does_not_stand_in_for_a_talk_still_to_come(client):
    """A rehearsal of the second talk lies in the store. When the first talk stops, the slide must wait: written
    now, it would keep the story machine busy while the second talk's first pictures are due."""
    rehearsal = talk(client, "pqc", "Keynote 2", -86400)                       # the day before
    a = talk(client, "ai", "Keynote 1")
    client.engine.after_stop(a)
    assert of(client.events, "synthesis_request") == []                        # the second talk was not held today
    story_is_there(client)
    assert client.post("/api/synthesis/request", json={}).json()["sessions"] == [a, rehearsal]     # by hand: any day
    b = talk(client, "pqc", "Keynote 2", 600)
    client.engine.after_stop(b)
    assert [e["sessions"] for e in of(client.events, "synthesis_request")] == [[a, rehearsal], [a, b]]


def test_the_operator_asks_for_it_again(client):
    a, b = talk(client, "ai", "Keynote 1"), talk(client, "pqc", "Keynote 2", 600)
    assert client.post("/api/synthesis/request", json={}).status_code == 409           # nobody there to make it
    story_is_there(client)
    first = client.post("/api/synthesis/request", json={}).json()
    second = client.post("/api/synthesis/request", json={"sessions": [b, a]}).json()
    assert first["sessions"] == [a, b] and second["sessions"] == [b, a] and first["id"] != second["id"]
    assert client.get("/api/synthesis").json()["id"] == second["id"]                    # the newest is the current one
    running = talk(client, "ai", "Keynote 1", 2400, stop=False)
    for sessions, status in (([a, a], 422), ([], 422), ("x", 422), ([a, "nope"], 404), ([a, running], 409)):
        assert client.post("/api/synthesis/request", json={"sessions": sessions}).status_code == status, sessions


def test_without_every_talk_the_operator_has_to_name_the_sessions(client):
    story_is_there(client)
    a = talk(client, "ai", "Keynote 1")
    assert client.post("/api/synthesis/request", json={}).status_code == 409
    assert client.post("/api/synthesis/request", json={"sessions": [a]}).json()["sessions"] == [a]


# ------------------------------------------------------------------ receiving it
def test_progress_failure_and_the_result(client):
    a, b = talk(client, "ai", "Keynote 1"), talk(client, "pqc", "Keynote 2", 600)
    client.engine.after_stop(b)
    sid = client.get("/api/synthesis").json()["id"]
    assert client.post(f"/api/synthesis/{sid}/status", json={"status": "rendering", "step": "reading the talks"}).status_code == 403
    r = client.post(f"/api/synthesis/{sid}/status", json={"status": "rendering", "step": "reading the talks"}, headers=TOKEN)
    assert (r.json()["status"], r.json()["step"]) == ("rendering", "reading the talks")
    assert client.post(f"/api/synthesis/{sid}/status", json={"status": "done"}, headers=TOKEN).status_code == 422
    assert client.post("/api/synthesis/y-20260101-000000/status", json={"status": "failed"}, headers=TOKEN).status_code == 404
    r = client.post(f"/api/synthesis/{sid}/status", json={"status": "failed", "detail": "the check accepted no bullet"}, headers=TOKEN)
    assert (r.json()["status"], r.json()["detail"]) == ("failed", "the check accepted no bullet")

    body = result()
    body["talks"][0]["session_id"], body["talks"][1]["session_id"] = a, b
    assert client.post(f"/api/synthesis/{sid}/result", json={"versions": {}}, headers=TOKEN).status_code == 422
    got = client.post(f"/api/synthesis/{sid}/result", json=body, headers=TOKEN).json()
    assert (got["status"], got["step"], got["detail"], got["language"]) == ("ready", None, None, "de")
    assert sorted(got["versions"]) == ["de", "en"] and got["versions"]["en"]["talks"][0]["bullets"][0]["text"] == "Statement A 1"
    # a point of the synthesis keeps what it rests on beside what the AI concludes; nothing else of what was sent
    assert got["versions"]["de"]["synthesis"] == [{"id": "S-1", "text": "In beiden Feldern kommt der eigene Bestand zuerst.",
                                                   "sources": ["A3", "B2"], "grounds": "Beide beginnen mit einem Inventar."}]
    assert got["links"] == [{"id": "L-1", "kind": "same mechanism", "text": "Der eigene Bestand zuerst.", "grounds": "Inventar",
                             "sources": ["A3", "B2"], "score": 5}]
    assert sorted(got["claims"]) == ["A1", "B2"] and got["claims"]["B2"] == {"statement": "b", "quote": "q", "time": "01:10",
                                                                           "exact": False}
    assert got["rejected"][0]["rewritten"] == "neu" and got["dropped"] == 1
    assert got["timings"] == {"total_s": 91.5} and got["notes"] == ["note"]
    assert [t["title"] for t in got["talks"]] == ["Keynote 1", "Keynote 2"] and got["hidden"] == [] and got["narrations"] == []
    assert of(client.events, "synthesis")[-1]["synthesis"]["status"] == "ready"
    # a status that arrives late does not take the slide away
    late = client.post(f"/api/synthesis/{sid}/status", json={"status": "rendering", "step": "x"}, headers=TOKEN).json()
    assert late["status"] == "ready"
    # and it is all still there after a restart
    again = SynthesisLibrary(client.engine.synthesis.dir)
    assert again.current()["versions"]["de"]["headline"] == "Was muss man zuerst wissen?"


def test_what_the_story_service_sends_is_reduced_to_what_is_known():
    slide = clean_slide({"headline": " Frage? ", "extra": 1,
                         "talks": [{"talk": "A", "bullets": [{"id": "A-1", "text": " Eins ", "sources": ["A1", "x", 7], "more": 1},
                                                             {"id": "B-1", "text": "falscher Vortrag", "sources": []},
                                                             {"id": "A-1", "text": "doppelt", "sources": []},
                                                             {"id": "A-2", "text": "", "sources": []}]},
                                   {"talk": "A", "bullets": [{"id": "A-3", "text": "zweimal A", "sources": []}]},
                                   {"talk": "zz", "bullets": []}, "nonsense"],
                         "synthesis": [{"id": "S-1", "text": "Punkt", "sources": ["A1", "B1"]}, {"id": "A-9", "text": "kein Punkt"}]})
    assert slide == {"headline": "Frage?", "talks": [{"talk": "A", "bullets": [{"id": "A-1", "text": "Eins", "sources": ["A1"]}]}],
                     "synthesis": [{"id": "S-1", "text": "Punkt", "sources": ["A1", "B1"]}]}
    for bad in ({"talks": []}, {"talks": [{"talk": "A", "bullets": []}]}, "x"):
        with pytest.raises(ValueError):
            clean_slide(bad)
    with pytest.raises(ValueError, match="versions"):
        clean_result({"versions": {"fr": {}}})
    assert clean_result(result(language="xx"))["language"] == "de"
    assert clean_marks('[{"part": "talk:A", "t": 3.2}, {"part": "headline", "t": 0}]') == [{"part": "headline", "t": 0.0},
                                                                                         {"part": "talk:A", "t": 3.2}]
    assert clean_marks(None) == []
    for bad in ("{", '[{"part": "elsewhere", "t": 1}]', '[{"part": "headline", "t": -1}]', '{"part": "headline"}'):
        with pytest.raises(ValueError):
            clean_marks(bad)


def test_each_talk_gets_the_picture_of_its_first_highlight(client):
    sid, (a, b) = ready(client)
    assert [t["image_url"] for t in client.get("/api/synthesis").json()["talks"]] == [None, None]
    for n in (0, 1):
        assert client.post(f"/api/minutes/{n}/image?session={a}", content=PNG, headers={**TOKEN, "Content-Type": "image/png"}).status_code == 200
    urls = [t["image_url"] for t in client.get("/api/synthesis").json()["talks"]]
    assert urls[0].startswith(f"/api/minutes/1/image?session={a}") and urls[1] is None      # no summary: the newest
    client.post(f"/api/sessions/{a}/summary", headers=TOKEN,
                json={"text": "Zusammenfassung", "language": "de", "highlights": [{"minute": 0, "caption": "Start"}]})
    assert client.get("/api/synthesis").json()["talks"][0]["image_url"].startswith(f"/api/minutes/0/image?session={a}")
    client.post(f"/api/minutes/0/image/hide?session={a}", json={"hidden": True})            # a hidden picture is never used
    assert client.get("/api/synthesis").json()["talks"][0]["image_url"].startswith(f"/api/minutes/1/image?session={a}")


# ------------------------------------------------------------------ the operator's hand
def test_a_line_can_be_hidden_but_not_changed(client):
    sid, _ = ready(client)
    got = client.post("/api/synthesis/line", json={"line": "A-2"}).json()
    assert got["hidden"] == ["A-2"] and got["versions"]["de"]["talks"][0]["bullets"][1]["text"] == "Aussage A 2"
    assert client.post("/api/synthesis/line", json={"line": "S-1", "hidden": True}).json()["hidden"] == ["A-2", "S-1"]
    assert client.post("/api/synthesis/line", json={"line": "A-2", "hidden": False}).json()["hidden"] == ["S-1"]
    assert of(client.events, "synthesis")[-1]["synthesis"]["hidden"] == ["S-1"]
    for body, status in (({"line": "B-3"}, 404), ({"line": "Z-1"}, 422), ({"line": "A-1", "hidden": "yes"}, 422),
                         ({"line": "A-1", "text": "umgeschrieben", "id": "y-20260101-000000"}, 404)):
        assert client.post("/api/synthesis/line", json=body).status_code == status, body
    assert "umgeschrieben" not in json.dumps(client.get("/api/synthesis").json())


def test_reading_it_out(client):
    sid, _ = ready(client)
    voice = "v-3f9a1c2e"
    wav, marks = placeholder_wav(1.0), json.dumps([{"part": "headline", "t": 0}, {"part": "talk:A", "t": 2.5}, {"part": "synthesis", "t": 9}])
    assert client.post("/api/synthesis/play", json={"action": "play", "language": "de"}).status_code == 409    # no voice, no recording
    assert client.post("/api/synthesis/narrate", json={"language": "de"}).status_code == 409                   # no voice selected
    client.engine.config["voice"] = voice
    assert client.post("/api/synthesis/narrate", json={"language": "de"}).status_code == 409                   # nobody there to speak
    story_is_there(client)
    assert client.post("/api/synthesis/narrate", json={"language": "fr"}).status_code == 409
    asked = client.post("/api/synthesis/narrate", json={"language": "de"}).json()
    assert asked == {"type": "synthesis_narration_request", "id": sid, "language": "de", "voice": voice}
    status = client.post(f"/api/synthesis/{sid}/audio/status", headers=TOKEN,
                         json={"language": "de", "voice": voice, "status": "rendering"}).json()
    assert status["type"] == "synthesis_narration_status" and of(client.events, "synthesis_narration_status")

    put, to = f"/api/synthesis/{sid}/audio", {"language": "de", "voice": voice}
    wav_type = {**TOKEN, "Content-Type": "audio/wav"}
    assert client.post(put, content=wav, params={**to, "marks": marks}, headers={"Content-Type": "audio/wav"}).status_code == 403
    assert client.post(put, content=b"not audio", params={**to, "marks": marks}, headers=wav_type).status_code == 415
    assert client.post(put, content=wav, params={**to, "marks": "[1]"}, headers=wav_type).status_code == 422
    assert client.post(put, content=wav, params={"language": "xx", "voice": voice}, headers=wav_type).status_code == 422
    got = client.post(put, content=wav, params={**to, "marks": marks}, headers=wav_type).json()
    narration = got["narrations"][0]
    assert (narration["language"], narration["voice"], [m["part"] for m in narration["marks"]]) == ("de", voice,
                                                                                                    ["headline", "talk:A", "synthesis"])
    assert client.get(narration["url"]).content == wav
    assert client.get(f"/api/synthesis/audio?id={sid}&language=en&voice={voice}").status_code == 404

    play = client.post("/api/synthesis/play", json={"action": "play", "language": "de"}).json()
    assert (play["type"], play["action"], play["audio_url"], play["marks"]) == ("synthesis_play", "play", narration["url"],
                                                                                 narration["marks"])
    assert client.post("/api/synthesis/play", json={"action": "play", "language": "en"}).status_code == 409    # not read in English yet
    assert client.post("/api/synthesis/play", json={"action": "stop"}).json() == {"type": "synthesis_play", "action": "stop", "id": sid}
    assert client.post("/api/synthesis/play", json={"action": "pause"}).status_code == 422
    # a recording made again replaces the earlier one under a new address
    again = client.post(put, content=placeholder_wav(0.5), params={**to, "marks": "[]"}, headers=wav_type).json()["narrations"]
    assert len(again) == 1 and again[0]["url"] != narration["url"]
    # hiding a line makes the recording wrong: it goes
    assert client.post("/api/synthesis/line", json={"line": "A-1"}).json()["narrations"] == []
    assert client.get(again[0]["url"]).status_code == 404
    # a recording that was still being read when the line went says that line: it is not taken
    late = client.post(put, content=wav, params={**to, "marks": marks, "hidden": "[]"}, headers=wav_type)
    assert late.status_code == 409 and "hidden or shown" in late.json()["detail"]
    assert client.get("/api/synthesis").json()["narrations"] == []
    assert client.post(put, content=wav, params={**to, "marks": marks, "hidden": '["A-9", 7]'}, headers=wav_type).status_code == 422
    # one read without it is
    fresh = client.post(put, content=wav, params={**to, "marks": marks, "hidden": '["A-1"]'}, headers=wav_type)
    assert fresh.status_code == 200 and len(fresh.json()["narrations"]) == 1


def test_the_display_mode_and_the_language_of_the_slide(client):
    assert client.engine.config["synthesis_language"] == "de"
    config = client.post("/api/config", json={"audience_mode": "synthesis", "synthesis_language": "en"}).json()
    assert (config["audience_mode"], config["synthesis_language"]) == ("synthesis", "en")
    assert client.post("/api/config", json={"synthesis_language": "fr"}).status_code == 422
