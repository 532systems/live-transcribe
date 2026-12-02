"""Image, summary and narration stage: storage and HTTP layer (no GPU, no engine)."""
import io
import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

from livetx import export
from livetx.config import load
from livetx.minutes import MinuteTracker
from livetx.stage import sniff_audio, sniff_image, stage_router
from livetx.store import Store
from test_store import T0, seg


def picture(fmt="PNG", colour=(200, 30, 30)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (8, 6), colour).save(buf, fmt)
    return buf.getvalue()


WAV = b"RIFF" + (36).to_bytes(4, "little") + b"WAVEfmt " + bytes(24) + b"data" + bytes(4)


def filled(tmp_path):
    """A stopped session with two closed minutes."""
    store = Store(tmp_path)
    s = store.start_session("Keynote 1", T0, {})
    seg(store, s, 0, 5.0, 9.0, "Erste Minute.")
    seg(store, s, 1, 65.0, 69.0, "Zweite Minute.")
    mt = MinuteTracker(store, s)
    for n in mt.due(125.0, None):
        mt.close(n, T0 + 125)
    return store, s, mt


# ----------------------------------------------------------------------- store
def test_store_round_trip_and_rebuild(tmp_path):
    store, s, mt = filled(tmp_path)
    sid = s["id"]
    assert store.minute(sid, 0)["image_url"] is None and store.minute(sid, 0)["image_status"] is None
    assert store.images(sid) == [] and store.summary(sid) is None

    store.record({"type": "minute_image_status", "session_id": sid, "n": 0, "status": "rendering", "detail": None,
                  "wall": store.wall(T0 + 64)})
    assert store.minute(sid, 0)["image_status"] == "rendering" and store.minute(sid, 0)["image_url"] is None
    store.record({"type": "minute_image", "session_id": sid, "n": 0, "path": f"sessions/{sid}/images/minute_000.png",
                  "mime": "image/png", "bytes": 70, "prompt": "ein Schloss", "model": "m", "seed": "42", "gen_s": 12.5,
                  "caption": "Schloss", "wall": store.wall(T0 + 80)})
    img = store.image(sid, 0)
    assert img["status"] == "done" and img["url"] == f"/api/minutes/0/image?session={sid}&v=1"
    assert (img["prompt"], img["model"], img["seed"], img["gen_s"], img["caption"]) == ("ein Schloss", "m", 42, 12.5, "Schloss")
    m0 = store.minute(sid, 0)
    assert m0["image_url"] == img["url"] and m0["image_status"] == "done"
    assert [m["image_status"] for m in store.minutes(sid)] == ["done", None]
    assert store.image_file(sid, 0) == (tmp_path / "sessions" / sid / "images" / "minute_000.png", "image/png")

    # replaced: the URL changes so that browsers fetch it again
    store.record({"type": "minute_image", "session_id": sid, "n": 0, "path": f"sessions/{sid}/images/minute_000.jpg",
                  "mime": "image/jpeg", "bytes": 90, "wall": store.wall(T0 + 90)})
    assert store.image(sid, 0)["url"].endswith("v=2") and store.image(sid, 0)["prompt"] is None
    # hidden by the operator and shown again; a failed minute; one that is not closed yet
    store.record({"type": "minute_image_status", "session_id": sid, "n": 0, "status": "hidden", "by": "operator",
                  "wall": store.wall(T0 + 95)})
    assert store.minute(sid, 0)["image_status"] == "hidden" and store.image(sid, 0)["updated_wall"] == store.wall(T0 + 90)
    store.record({"type": "minute_image_status", "session_id": sid, "n": 1, "status": "failed", "detail": "out of memory",
                  "wall": store.wall(T0 + 130)})
    store.record({"type": "minute_image_status", "session_id": sid, "n": 7, "status": "rendering", "wall": store.wall(T0 + 131)})
    assert [(i["n"], i["status"]) for i in store.images(sid)] == [(0, "hidden"), (1, "failed"), (7, "rendering")]
    assert store.image(sid, 1)["detail"] == "out of memory" and store.image_file(sid, 1) is None

    store.record({"type": "summary_audio", "session_id": sid, "path": f"sessions/{sid}/summary/narration.wav",
                  "mime": "audio/wav", "bytes": 44, "wall": store.wall(T0 + 200)})      # audio before the text
    assert store.summary(sid)["text"] is None and store.summary(sid)["audio_url"].endswith("/summary/audio?v=1")
    store.record({"type": "summary", "session_id": sid, "title": "Titel", "text": "Absatz eins.\n\nAbsatz zwei.",
                  "language": "de", "highlights": [{"minute": 1, "caption": "Zwei"}], "wall": store.wall(T0 + 210)})
    before = (store.images(sid), store.summary(sid), store.minutes(sid))
    assert before[1]["title"] == "Titel" and before[1]["highlights"] == [{"minute": 1, "caption": "Zwei"}]
    assert before[1]["audio_url"].endswith("v=1")

    # a late final rebuilds the minute; its event carries the image fields too
    seg(store, s, 2, 59.0, 61.0, "Spaet.")
    late = mt.late_final(0, T0 + 220)
    assert late["image_status"] == "hidden" and late["image_url"].endswith("v=2") and late["text"].endswith("Spaet.")
    assert "image_url" not in json.loads((store.session_dir(sid) / "events.jsonl").read_text().splitlines()[-1])
    before = (store.images(sid), store.summary(sid), store.minutes(sid))

    for table in ("minute_images", "summaries", "summary_versions", "minutes"):
        store.db.execute(f"DELETE FROM {table}")
    assert store.images(sid) == [] and store.summary(sid) is None
    store.rebuild()
    assert (store.images(sid), store.summary(sid), store.minutes(sid)) == before
    store.record({"type": "minute_image_status", "session_id": sid, "n": 0, "status": "done", "by": "operator",
                  "wall": store.wall(T0 + 230)})
    assert store.image(sid, 0)["status"] == "done"


def test_new_tables_are_added_to_an_existing_database(tmp_path):
    store = Store(tmp_path)
    s = store.start_session("Alt", T0, {})
    store.db.execute("DROP TABLE minute_images")
    store.db.execute("DROP TABLE summaries")                      # a database written before this stage existed
    store.close()
    again = Store(tmp_path)
    assert again.session(s["id"])["title"] == "Alt" and again.images(s["id"]) == [] and again.minutes(s["id"]) == []


def test_exports_carry_summary_and_images(tmp_path):
    store, s, _ = filled(tmp_path)
    sid = s["id"]
    plain = export.export(store, sid, "md")
    assert "Summary" not in plain and "![" not in plain
    srt, vtt = export.export(store, sid, "srt"), export.export(store, sid, "vtt")
    for n, wall in ((0, 80), (1, 140)):
        store.record({"type": "minute_image", "session_id": sid, "n": n, "path": f"sessions/{sid}/images/minute_{n:03d}.png",
                      "mime": "image/png", "bytes": 70, "wall": store.wall(T0 + wall)})
    store.record({"type": "minute_image_status", "session_id": sid, "n": 1, "status": "hidden", "by": "operator",
                  "wall": store.wall(T0 + 150)})
    store.record({"type": "summary", "session_id": sid, "title": "Kurz gesagt", "text": "Das war der Vortrag.",
                  "language": "de", "highlights": [{"minute": 0, "caption": "Anfang"}], "wall": store.wall(T0 + 210)})
    store.record({"type": "summary_audio", "session_id": sid, "path": f"sessions/{sid}/summary/narration.wav",
                  "mime": "audio/wav", "bytes": 44, "wall": store.wall(T0 + 220)})
    md = export.export(store, sid, "md")
    assert md.index("## Summary: Kurz gesagt") < md.index("Das war der Vortrag.") < md.index("- Minute 0: Anfang") \
        < md.index("Narration: [summary/narration.wav](summary/narration.wav)") < md.index("## Minute 0 · 00:00")
    assert "## Minute 0 · 00:00\n\n![Minute 0](images/minute_000.png)\n" in md
    assert "minute_001" not in md                                  # hidden by the operator
    data = json.loads(export.export(store, sid, "json"))
    assert data["summary"]["title"] == "Kurz gesagt" and data["summary"]["audio_url"]
    assert [(m["image_status"], bool(m["image_url"])) for m in data["minutes"]] == [("done", True), ("hidden", True)]
    assert (export.export(store, sid, "srt"), export.export(store, sid, "vtt")) == (srt, vtt)


def test_magic_bytes():
    assert [sniff_image(picture(f)) for f in ("PNG", "JPEG", "WEBP")] == ["png", "jpg", "webp"]
    assert sniff_image(b"GIF89a....") is None and sniff_image(WAV) is None and sniff_image(b"") is None
    assert sniff_audio(WAV) == "wav" and sniff_audio(b"fLaC\0\0\0\x22") == "flac"
    assert sniff_audio(b"ID3\x04\0") == "mp3" and sniff_audio(b"\xff\xfb\x90\x64") == "mp3"
    assert sniff_audio(picture("WEBP")) is None and sniff_audio(b"") is None


def test_stage_token_is_configurable(tmp_path, monkeypatch):
    # the shipped default, not this machine's config/local.toml (scripts/demo.sh setup writes a token into it)
    from livetx import config
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "default.toml").write_text((config.ROOT / "config" / "default.toml").read_text())
    monkeypatch.setattr(config, "ROOT", tmp_path)
    assert load().stage.token == "" and load(overrides={"stage": {"token": "abc"}}).stage.token == "abc"


# ------------------------------------------------------------------------ HTTP
@pytest.fixture
def api(tmp_path):
    """The stage routes around a store, without an engine. `api.events` collects the broadcasts."""
    store, s, _ = filled(tmp_path)
    store.stop_session(s["id"], 125.0, T0 + 125)                   # images may arrive after the stop
    app, events, token = FastAPI(), [], {"value": ""}
    app.include_router(stage_router(store, events.append, lambda: s["id"], lambda: token["value"]))
    client = TestClient(app)
    client.store, client.sid, client.events, client.token = store, s["id"], events, token
    yield client
    store.close()


def test_translation_of_a_segment_from_the_story_machine(api):
    seg = api.store.segments(api.sid)[0]
    other = "en" if seg["language"] == "de" else "de"
    path = f"/api/segments/{seg['id']}/translation"
    api.store.record({**{k: seg[k] for k in seg if k not in ("translation", "translation_by", "is_final")},
                      "type": "segment", "translation": {other: "first one"}})          # as the final model made it
    assert api.store.segments(api.sid)[0]["translation_by"] == {other: "final"}
    r = api.post(path, json={"session_id": api.sid, "language": other, "text": "  the better one ", "model": "gemma4-26b"})
    assert r.status_code == 200
    assert api.events[-1] == {"type": "translation", "id": seg["id"], "session_id": api.sid, "language": other,
                              "text": "the better one", "by": "stage"}
    got = api.store.segments(api.sid)[0]
    assert got["translation"] == {other: "the better one"} and got["translation_by"] == {other: "stage"}
    assert got["text"] == seg["text"]
    for body, status in (({"language": seg["language"], "text": "x"}, 422), ({"language": other, "text": "   "}, 422),
                         ({"language": "fr", "text": "x"}, 422), ({"session_id": "other", "language": other, "text": "x"}, 404)):
        assert api.post(path, json=body).status_code == status
    assert api.post("/api/segments/nope/translation", json={"language": other, "text": "x"}).status_code == 404
    api.token["value"] = "secret"
    assert api.post(path, json={"language": other, "text": "x"}).status_code == 403
    api.store.db.execute("DELETE FROM segment_translations")
    api.store.rebuild()                                            # the journal has both, in order
    assert api.store.segments(api.sid)[0]["translation"] == {other: "the better one"}
    assert api.store.segments(api.sid)[0]["translation_by"] == {other: "stage"}


def png_headers(**extra):
    return {"Content-Type": "image/png", **extra}


def test_image_status_and_upload(api):
    r = api.post("/api/minutes/0/image/status", json={"status": "rendering"})
    assert r.status_code == 200 and r.json()["status"] == "rendering" and r.json()["url"] is None
    assert api.events[-1] == {"type": "minute_image", **api.store.image(api.sid, 0)}
    assert api.get("/api/minutes/0/image").status_code == 404
    assert api.post("/api/minutes/0/image/status", json={"status": "done"}).status_code == 422
    assert api.post("/api/minutes/0/image/status", json={}).status_code == 422
    assert api.post("/api/minutes/-1/image/status", json={"status": "failed"}).status_code == 422
    assert api.post("/api/minutes/0/image/status?session=nope", json={"status": "failed"}).status_code == 404

    body = picture("PNG")
    r = api.post("/api/minutes/0/image", content=body, headers=png_headers(),
                 params={"prompt": "ein Schloss am See", "model": "flux", "seed": "7", "gen_s": "17.83", "caption": "Schloss"})
    ev = r.json()
    assert r.status_code == 200 and ev == api.events[-1]
    assert (ev["type"], ev["n"], ev["status"], ev["caption"], ev["gen_s"], ev["seed"]) == ("minute_image", 0, "done", "Schloss", 17.83, 7)
    assert ev["url"] == f"/api/minutes/0/image?session={api.sid}&v=1" and ev["session_id"] == api.sid
    stored = api.store.dir / "sessions" / api.sid / "images" / "minute_000.png"
    assert stored.read_bytes() == body
    got = api.get(ev["url"])
    assert got.status_code == 200 and got.content == body and got.headers["content-type"] == "image/png"
    log = [json.loads(x) for x in (api.store.session_dir(api.sid) / "events.jsonl").read_text().splitlines()]
    assert [x["type"] for x in log[-2:]] == ["minute_image_status", "minute_image"]
    assert log[-1]["path"] == f"sessions/{api.sid}/images/minute_000.png" and log[-1]["prompt"] == "ein Schloss am See"

    # minute payloads and the list
    api.app.add_api_route("/api/minutes", lambda: api.store.minutes(api.sid))
    m = api.get("/api/minutes").json()
    assert [(x["image_status"], x["image_url"]) for x in m] == [("done", ev["url"]), (None, None)]
    assert [i["n"] for i in api.get("/api/images").json()] == [0]

    # a minute that is not closed yet, and an explicit session
    r = api.post(f"/api/minutes/9/image?session={api.sid}", content=picture("WEBP"), headers={"Content-Type": "image/webp"})
    assert r.status_code == 200 and r.json()["url"].startswith("/api/minutes/9/image")
    assert api.get("/api/minutes/9/image").headers["content-type"] == "image/webp"


def test_image_content_type_is_checked_and_replacement_works(api):
    assert api.post("/api/minutes/0/image", content=picture(), headers={"Content-Type": "image/gif"}).status_code == 415
    assert api.post("/api/minutes/0/image", content=picture(), headers={"Content-Type": "application/json"}).status_code == 415
    assert api.post("/api/minutes/0/image", content=b"<html>not an image</html>", headers=png_headers()).status_code == 415
    assert api.post("/api/minutes/0/image", content=b"", headers=png_headers()).status_code == 415
    assert api.events == [] and api.store.images(api.sid) == []
    huge = api.post("/api/minutes/0/image", content=picture() + bytes(20 * 1024 * 1024), headers=png_headers())
    assert huge.status_code == 413

    first = api.post("/api/minutes/0/image", content=picture("PNG"), headers=png_headers()).json()
    # the header says PNG, the bytes are JPEG: stored as what it is, and the PNG is gone
    jpeg = picture("JPEG")
    second = api.post("/api/minutes/0/image", content=jpeg, headers=png_headers(charset="x")).json()
    assert first["url"].endswith("v=1") and second["url"].endswith("v=2")
    files = sorted(p.name for p in (api.store.session_dir(api.sid) / "images").iterdir())
    assert files == ["minute_000.jpg"]
    got = api.get("/api/minutes/0/image")
    assert got.content == jpeg and got.headers["content-type"] == "image/jpeg"


def test_token_protects_the_stage_endpoints_only(api):
    api.token["value"] = "s3cret"
    calls = [("/api/minutes/0/image/status", {"json": {"status": "rendering"}}),
             ("/api/minutes/0/image", {"content": picture(), "headers": png_headers()}),
             (f"/api/sessions/{api.sid}/summary", {"json": {"text": "Kurz."}}),
             (f"/api/sessions/{api.sid}/summary/audio", {"content": WAV, "headers": {"Content-Type": "audio/wav"}})]
    for path, kw in calls:
        assert api.post(path, **kw).status_code == 403, path
        headers = {**kw.get("headers", {}), "X-Stage-Token": "wrong"}
        assert api.post(path, **{**kw, "headers": headers}).status_code == 403, path
    assert api.events == []
    for path, kw in calls:
        headers = {**kw.get("headers", {}), "X-Stage-Token": "s3cret"}
        assert api.post(path, **{**kw, "headers": headers}).status_code == 200, path
    # reading and the operator's controls stay open, like the rest of the service
    assert api.get("/api/minutes/0/image").status_code == 200
    assert api.get(f"/api/sessions/{api.sid}/summary").status_code == 200
    assert api.post("/api/minutes/0/image/hide", json={"hidden": True}).status_code == 200
    assert api.post("/api/summary/play", json={"action": "play"}).status_code == 200


def test_hide_and_show(api):
    assert api.post("/api/minutes/0/image/hide", json={"hidden": True}).status_code == 404     # nothing to hide
    api.post("/api/minutes/0/image/status", json={"status": "rendering"})
    assert api.post("/api/minutes/0/image/hide", json={"hidden": True}).status_code == 404
    url = api.post("/api/minutes/0/image", content=picture(), headers=png_headers()).json()["url"]
    assert api.post("/api/minutes/0/image/hide", json={"hidden": "yes"}).status_code == 422
    r = api.post("/api/minutes/0/image/hide", json={"hidden": True})
    assert r.status_code == 200 and r.json()["status"] == "hidden" and r.json()["url"] == url
    assert api.events[-1]["type"] == "minute_image" and api.events[-1]["status"] == "hidden"
    assert api.store.minute(api.sid, 0)["image_status"] == "hidden"
    assert api.get(url).status_code == 200                         # the operator can still look at it
    r = api.post("/api/minutes/0/image/hide", json={"hidden": False})
    assert r.json()["status"] == "done" and api.events[-1]["status"] == "done"
    api.post("/api/minutes/0/image/hide", json={})                 # default: hide
    assert api.store.image(api.sid, 0)["status"] == "hidden"
    # a new picture for the minute is a new picture: shown again
    assert api.post("/api/minutes/0/image", content=picture(), headers=png_headers()).json()["status"] == "done"


def test_summary_and_narration(api):
    base = f"/api/sessions/{api.sid}/summary"
    assert api.get(base).status_code == 404 and api.get(base + "/audio").status_code == 404
    assert api.post("/api/sessions/19990101-000000/summary", json={"text": "x"}).status_code == 404
    assert api.post(base, json={"title": "ohne Text"}).status_code == 422
    assert api.post(base, json={"text": "x", "highlights": [{"minute": "drei"}]}).status_code == 422
    assert api.post(base, json={"text": "x", "highlights": "keine"}).status_code == 422
    assert api.post("/api/summary/play", json={"action": "play"}).status_code == 409           # nothing to play yet
    assert api.events == []

    body = {"title": "Post-Quanten-Kryptografie", "text": "Erster Absatz.\n\nZweiter Absatz.", "language": "de",
            "highlights": [{"minute": 0, "caption": "Die Bedrohung"}, {"minute": 1}]}
    r = api.post(base, json=body)
    ev = r.json()
    assert r.status_code == 200 and ev == api.events[-1] and ev["type"] == "summary" and ev["session_id"] == api.sid
    assert (ev["title"], ev["text"], ev["language"], ev["audio_url"]) == (body["title"], body["text"], "de", None)
    assert ev["highlights"] == [{"minute": 0, "caption": "Die Bedrohung"}, {"minute": 1, "caption": ""}]
    assert api.get(base).json() == {k: v for k, v in ev.items() if k != "type"}

    assert api.post(base + "/audio", content=WAV, headers={"Content-Type": "audio/ogg"}).status_code == 415
    assert api.post(base + "/audio", content=b"not audio at all", headers={"Content-Type": "audio/wav"}).status_code == 415
    r = api.post(base + "/audio", content=WAV, headers={"Content-Type": "audio/wav"})
    assert r.status_code == 200 and r.json()["audio_url"] == f"{base}/audio?v=1" and r.json()["title"] == body["title"]
    assert api.events[-1]["type"] == "summary" and api.events[-1]["audio_url"] == f"{base}/audio?v=1"
    got = api.get(r.json()["audio_url"])
    assert got.status_code == 200 and got.content == WAV and got.headers["content-type"] == "audio/wav"
    assert (api.store.session_dir(api.sid) / "summary" / "narration.wav").read_bytes() == WAV
    flac = b"fLaC" + bytes(40)
    assert api.post(base + "/audio", content=flac, headers={"Content-Type": "audio/flac"}).json()["audio_url"].endswith("v=2")
    assert [p.name for p in (api.store.session_dir(api.sid) / "summary").iterdir()] == ["narration.flac"]

    r = api.post("/api/summary/play", json={"action": "play"})          # without a language: the newest narration
    assert r.status_code == 200 and api.events[-1] == {"type": "summary_play", "action": "play", "session_id": api.sid,
                                                       "language": None, "voice": None, "audio_url": f"{base}/audio?v=2"}
    r = api.post("/api/summary/play", json={"action": "stop"})
    assert r.status_code == 200 and api.events[-1] == {"type": "summary_play", "action": "stop", "session_id": api.sid}
    assert api.post("/api/summary/play", json={"action": "pause"}).status_code == 422
    assert api.post("/api/summary/play", json={}).status_code == 422


# ------------------------------------------- the whole app, without loading models
@pytest.fixture
def app_client(tmp_path):
    """create_app around an engine that is never started (no models, no threads)."""
    import numpy as np
    import soundfile as sf
    from livetx.engine import Engine
    from livetx.server import create_app
    sf.write(tmp_path / "silence.wav", np.zeros((1600, 2), dtype="float32"), 16000)
    cfg = load(overrides={"audio": {"source": "file", "file": str(tmp_path / "silence.wav"), "record": False},
                          "storage": {"data_dir": str(tmp_path / "data")}, "stage": {"token": "tok"},
                          # never this machine's own programme (config/event.toml is local and not in git)
                          "event": {"programme": str(tmp_path / "no-event.toml")}})
    engine = Engine(cfg)
    client = TestClient(create_app(engine))                       # not entered: the lifespan does not run
    client.engine = engine
    yield client
    engine.source.close()
    engine.store.close()


def test_display_config_and_hello(app_client):
    engine = app_client.engine
    cfg = app_client.get("/api/state").json()["config"]
    assert (cfg["audience_mode"], cfg["layout"], cfg["images"], cfg["next_title"]) == ("live", "strip", True, "")
    assert cfg["standby_title"] == ""                              # no programme, no event name
    r = app_client.post("/api/config", json={"audience_mode": "story", "layout": "split", "images": False,
                                             "next_title": "  Keynote 2  "})
    assert r.status_code == 200
    assert {k: r.json()[k] for k in ("audience_mode", "layout", "images", "next_title")} == \
        {"audience_mode": "story", "layout": "split", "images": False, "next_title": "Keynote 2"}
    assert r.json()["language"] == cfg["language"] and r.json()["theme"] == "light"
    for bad in ({"audience_mode": "party"}, {"layout": "grid"}, {"images": "yes"}, {"next_title": 3}):
        assert app_client.post("/api/config", json=bad).status_code == 422, bad
    assert engine.config["layout"] == "split"

    s = engine.store.start_session("Keynote 1", T0, {})
    sid = s["id"]
    seg(engine.store, s, 0, 5.0, 9.0, "Erste Minute.")
    MinuteTracker(engine.store, s).close(0, T0 + 63)
    assert app_client.post("/api/minutes/0/image", content=picture(), headers=png_headers()).status_code == 403
    tok = {"X-Stage-Token": "tok"}
    assert app_client.post("/api/minutes/0/image", content=picture(), headers=png_headers(**tok),
                           params={"caption": "Bild"}).status_code == 200
    assert app_client.post("/api/minutes/1/image/status", json={"status": "rendering"}, headers=tok).status_code == 200
    assert app_client.post(f"/api/sessions/{sid}/summary", json={"title": "T", "text": "Text."}, headers=tok).status_code == 200

    m = app_client.get("/api/minutes").json()
    assert len(m) == 1 and m[0]["image_status"] == "done" and m[0]["image_url"] == f"/api/minutes/0/image?session={sid}&v=1"
    assert app_client.get("/api/minutes/0").json()["image_url"] == m[0]["image_url"]
    assert app_client.get(m[0]["image_url"]).status_code == 200
    with app_client.websocket_connect("/ws") as ws:
        hello = ws.receive_json()
    assert hello["type"] == "hello" and hello["state"]["config"]["audience_mode"] == "story"
    assert hello["minutes"][0]["image_status"] == "done"
    assert [(i["n"], i["status"], i["caption"]) for i in hello["images"]] == [(0, "done", "Bild"), (1, "rendering", None)]
    assert hello["summary"]["title"] == "T" and hello["summary"]["audio_url"] is None
    md = app_client.get(f"/api/export/md?session={sid}").text
    assert "## Summary: T" in md and "![Minute 0](images/minute_000.png)" in md


def test_pages_and_their_scripts_are_always_checked_with_the_server(app_client):
    """A browser that keeps an old script next to a new page shows a button that does nothing."""
    import re
    page = app_client.get("/").text
    stamped = re.findall(r'"(/static/(?:js|css)/[^"]+)"', page)
    assert len(stamped) == 3 and all(re.search(r"\?v=[0-9a-f]+$", url) for url in stamped), stamped
    assert '"/static/fonts/InterVariable.woff2"' in page         # the stylesheet names it without a stamp
    for path in ("/", "/operator", "/preflight", *stamped, "/static/js/core.js"):
        r = app_client.get(path)
        assert r.status_code == 200 and r.headers["cache-control"] == "no-cache", path
        if path.startswith("/static/"):                # unchanged files are not sent again
            again = app_client.get(path, headers={"If-None-Match": r.headers["etag"]})
            assert again.status_code == 304 and again.headers["cache-control"] == "no-cache", path


def test_blank_covers_the_audience_display_and_is_not_kept(app_client):
    for colour in ("black", "white", ""):
        assert app_client.post("/api/config", json={"blank": colour}).json()["blank"] == colour
    assert app_client.post("/api/config", json={"blank": "grey"}).status_code == 422


def test_starting_a_session_returns_the_audience_view_to_live(app_client):
    engine, events = app_client.engine, []
    engine.emit = events.append
    engine.ready = True                                           # as if the models were loaded
    app_client.post("/api/config", json={"audience_mode": "standby", "next_title": "Keynote 2", "layout": "split"})
    assert app_client.post("/api/session/start", json={"title": "Keynote 2"}).status_code == 200
    cfg = app_client.get("/api/state").json()["config"]
    assert (cfg["audience_mode"], cfg["next_title"], cfg["layout"]) == ("live", "", "split")
    assert [e["type"] for e in events[-2:]] == ["session", "config"] and events[-1]["config"]["audience_mode"] == "live"
    # while a talk runs there is no "next talk" to announce
    assert app_client.post("/api/config", json={"next_title": "zu spät"}).json()["next_title"] == ""
    n = len(events)
    assert app_client.post("/api/session/start", json={}).status_code == 409 and len(events) == n


def test_parallel_reads_and_writes_share_the_database(tmp_path):
    """Browsers fetch several pictures at once while the pipeline writes: one connection, many threads."""
    from concurrent.futures import ThreadPoolExecutor
    store, s, _ = filled(tmp_path)
    sid = s["id"]
    for n in range(2):
        store.record({"type": "minute_image", "session_id": sid, "n": n, "path": f"sessions/{sid}/images/minute_{n:03d}.png",
                      "mime": "image/png", "bytes": 70, "wall": store.wall(T0 + 80)})

    def read(i):
        for _ in range(60):
            assert store.session(sid)["id"] == sid and store.image_file(sid, i % 2) is not None
            assert len(store.minutes(sid)) == 2 and len(store.segments(sid)) >= 2
        return True

    def write(i):
        for k in range(30):
            seg(store, s, 100 + i * 100 + k, 70.0 + k, 71.0 + k, "Noch ein Satz.")
            store.record({"type": "minute_image_status", "session_id": sid, "n": 5 + i, "status": "rendering",
                          "wall": store.wall(T0 + 90)})
        return True

    with ThreadPoolExecutor(12) as pool:
        results = list(pool.map(read, range(8))) + list(pool.map(write, range(4)))
        mixed = [pool.submit(read, i) for i in range(8)] + [pool.submit(write, 10 + i) for i in range(4)]
        results += [f.result() for f in mixed]
    assert all(results) and len(store.segments(sid)) == 2 + 8 * 30


def test_a_finished_session_can_be_deleted_for_good(app_client):
    engine, store = app_client.engine, app_client.engine.store
    first = store.start_session("Probe", T0, {})
    seg(store, first, 0, 5.0, 9.0, "Erste Minute.")
    MinuteTracker(store, first).close(0, T0 + 63)
    store.record({"type": "bookmark", "session_id": first["id"], "t": 3.0, "wall": store.wall(T0 + 3), "label": "x"})
    (store.session_dir(first["id"]) / "audio").mkdir()
    (store.session_dir(first["id"]) / "audio" / "audio_000.flac").write_bytes(b"fLaC")
    store.stop_session(first["id"], 70.0, T0 + 70)
    second = store.start_session("Keynote 1", T0 + 3600, {})
    seg(store, second, 0, 1.0, 2.0, "Bleibt.")

    assert app_client.delete("/api/sessions/nope").status_code == 404
    r = app_client.delete(f"/api/sessions/{second['id']}")                 # not stopped: running or being closed
    assert r.status_code == 409 and "stop it first" in r.json()["detail"]
    store.stop_session(second["id"], 10.0, T0 + 3610)

    assert app_client.post("/api/review", json={"session": first["id"]}).json()["session"] == first["id"]
    r = app_client.delete(f"/api/sessions/{first['id']}")
    assert r.status_code == 200 and r.json() == {"deleted": first["id"], "session": second["id"]}
    assert engine.review is None                                           # the pages show the one that is left
    assert [s["id"] for s in app_client.get("/api/sessions").json()] == [second["id"]]
    assert not (store.dir / "sessions" / first["id"]).exists() and not list(store.dir.glob(".deleting-*"))
    for table in ("segments", "minutes", "bookmarks"):
        assert store.db.execute(f"SELECT COUNT(*) AS n FROM {table} WHERE session_id=?", (first["id"],)).fetchone()["n"] == 0
    assert len(store.segments(second["id"])) == 1                          # the other session is untouched
    assert app_client.get("/api/segments", params={"session": first["id"]}).status_code == 404
    assert app_client.delete(f"/api/sessions/{first['id']}").status_code == 404
    store.rebuild()                                                        # nothing is left to come back from
    assert [s["id"] for s in store.sessions()] == [second["id"]]


def test_a_minute_without_enough_words_is_reported_as_skipped(api):
    r = api.post("/api/minutes/0/image/status", json={"status": "skipped", "detail": "3 words"})
    assert r.status_code == 200 and (r.json()["status"], r.json()["detail"], r.json()["url"]) == ("skipped", "3 words", None)
    assert api.post("/api/minutes/0/image/status", json={"status": "bored"}).status_code == 422
