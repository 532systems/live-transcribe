"""Voice library: cutting the reference clip, reading files, the operator's flow, narration per voice.

No GPU and no real voice: "speech" is noise, the speech detector is a level check, the recogniser a stub.
"""
import io
from fractions import Fraction
from types import SimpleNamespace

import numpy as np
import pytest
import soundfile as sf
from fastapi.testclient import TestClient

from livetx import voices
from livetx.config import load
from livetx.voices import READING, Unusable, VoiceLibrary, choose_span, decode_media, make_reference, match

RATE = 48000
WAV = b"RIFF" + (36).to_bytes(4, "little") + b"WAVEfmt " + bytes(24) + b"data" + bytes(4)


class LevelVad:
    """Stands in for the speech detector: a 32 ms window is speech if it is not silent."""

    def reset(self):
        pass

    def feed(self, x):
        n = len(x) // 512
        return [1.0 if float(np.sqrt(np.mean(x[i * 512:(i + 1) * 512] ** 2))) > 0.002 else 0.0 for i in range(n)]


def talk(*parts, rate=RATE, level=0.2, seed=1) -> np.ndarray:
    """Audio from (kind, seconds) pieces: "s" is speech (noise), "-" is silence."""
    rng = np.random.default_rng(seed)
    out = [rng.uniform(-level, level, int(sec * rate)) if kind == "s" else np.zeros(int(sec * rate)) for kind, sec in parts]
    return np.concatenate(out).astype(np.float32)


# ----------------------------------------------------------------------- the clip
def test_a_short_take_is_used_whole_with_the_silence_trimmed():
    ref = make_reference(talk(("-", 2), ("s", 6), ("-", 0.4), ("s", 7), ("-", 3)), RATE, LevelVad())
    assert 13.4 <= ref.seconds <= 14.0 and 12.5 <= ref.speech_s <= 13.2
    assert len(ref.pcm) == pytest.approx(ref.seconds * 24000, abs=50) and len(ref.audio16) == pytest.approx(ref.seconds * 16000, abs=50)
    assert float(np.max(np.abs(ref.pcm))) == pytest.approx(0.89, abs=0.03)       # levelled
    assert -28 < ref.level_db < -15                                             # measured before levelling


def test_a_long_take_gives_its_best_stretch_cut_in_pauses():
    # sparse speech first, then a dense passage of 4 s sentences with half-second pauses
    parts = [("s", 1), ("-", 3)] * 5 + [("s", 4), ("-", 0.5)] * 8 + [("-", 5)]
    x = talk(*parts)
    speech = np.asarray(LevelVad().feed(voices.soxr.resample(x, RATE, 16000)), dtype=np.float32) > 0.5
    a, b = choose_span(speech)
    start, end = a * voices.VAD_WINDOW_S, b * voices.VAD_WINDOW_S
    assert start >= 19.9 and 10.0 <= end - start <= 14.5                         # inside the dense passage
    assert (start - 20.0) % 4.5 == pytest.approx(0, abs=0.07) or (start - 20.0) % 4.5 == pytest.approx(4.5, abs=0.07)
    ref = make_reference(x, RATE, LevelVad())
    assert 10.0 <= ref.seconds <= 15.0 and ref.speech_s / ref.seconds > 0.8


def test_speech_without_any_pause_is_cut_to_thirteen_seconds():
    ref = make_reference(talk(("s", 40)), RATE, LevelVad())
    assert 12.9 <= ref.seconds <= 13.5


@pytest.mark.parametrize("audio, reason", [
    (talk(("-", 0.5)), "nothing was recorded"),
    (talk(("-", 5), ("s", 3), ("-", 5)), "only 3 s of speech"),
    (talk(("s", 10), level=0.001), "only 0 s of speech"),
    (np.clip(talk(("s", 10), level=3.0), -1, 1), "overdriven"),
])
def test_unusable_takes_are_refused_with_the_reason(audio, reason):
    with pytest.raises(Unusable, match=reason):
        make_reference(audio, RATE, LevelVad())


def test_far_too_quiet_speech_is_refused():
    class Keen(LevelVad):                          # a detector that still hears it
        def feed(self, x):
            return [1.0] * (len(x) // 512)
    with pytest.raises(Unusable, match="far too quiet"):
        make_reference(talk(("s", 10), level=0.0015), RATE, Keen())


def test_match_ignores_case_and_punctuation():
    assert match("Guten Tag. Ich lese diesen Text.", "guten tag ich lese diesen text") == 1.0
    assert 0.5 < match("Guten Tag. Ich lese diesen Text.", "Guten Tag, ich lese einen Text") < 1.0
    assert match("Guten Tag.", "") == 0.0 and match(READING["de"], READING["en"]) < 0.2


# ----------------------------------------------------------------------- files
def media(path, *, audio_codec=None, video=False, seconds=2.0):
    """Write a small audio or video file with PyAV (the tests need no recordings)."""
    import av
    with av.open(str(path), "w") as c:
        vs = None
        if video:
            vs = c.add_stream("mpeg4", rate=5)
            vs.width, vs.height, vs.pix_fmt = 64, 48, "yuv420p"
        if audio_codec:
            rate = 44100
            st = c.add_stream(audio_codec, rate=rate)
            t = np.arange(int(seconds * rate)) / rate
            tone = (0.3 * np.sin(2 * np.pi * 440 * t)).astype(np.float32).reshape(1, -1)
            frame = av.AudioFrame.from_ndarray(tone, format="fltp", layout="mono")
            frame.sample_rate, frame.time_base = rate, Fraction(1, rate)
            rs = av.AudioResampler(format=st.codec_context.format, layout=st.codec_context.layout, rate=rate,
                                   frame_size=st.codec_context.frame_size or None)
            for f in [*rs.resample(frame), *rs.resample(None)]:
                c.mux(st.encode(f))
            c.mux(st.encode(None))
        if vs is not None:
            for i in range(int(seconds * 5)):
                img = av.VideoFrame.from_ndarray(np.full((48, 64, 3), 40 * (i % 5), dtype=np.uint8), format="rgb24")
                c.mux(vs.encode(img))
            c.mux(vs.encode(None))
    return path


@pytest.mark.parametrize("name, kw", [
    ("a.wav", {"audio_codec": "pcm_s16le"}), ("a.mp3", {"audio_codec": "libmp3lame"}),
    ("a.m4a", {"audio_codec": "aac"}), ("a.mp4", {"audio_codec": "aac", "video": True}),
])
def test_audio_and_video_files_are_read(tmp_path, name, kw):
    pcm, rate = decode_media(media(tmp_path / name, **kw))
    assert rate == 48000 and pcm.dtype == np.float32 and pcm.ndim == 1
    assert len(pcm) / rate == pytest.approx(2.0, abs=0.15)
    assert 0.15 < float(np.sqrt(np.mean(pcm ** 2))) < 0.25                       # the tone, not silence


def test_files_without_usable_audio_are_refused(tmp_path):
    with pytest.raises(Unusable, match="no audio track"):
        decode_media(media(tmp_path / "silent.mp4", video=True))
    (tmp_path / "notes.mp3").write_bytes(b"this is not audio at all" * 50)
    with pytest.raises(Unusable, match="not an audio or video file"):
        decode_media(tmp_path / "notes.mp3")


# ----------------------------------------------------------------------- the library
def a_reference():
    return make_reference(talk(("s", 12)), RATE, LevelVad())


def test_library_keeps_voices_and_drafts_across_a_restart(tmp_path):
    lib = VoiceLibrary(tmp_path / "voices")
    kept = lib.create(name="  Anna   Muster ", origin="recording", ref=a_reference(), transcript="Guten Tag.",
                      language="de", matched=0.97)
    draft = lib.create(name="", origin="upload", ref=a_reference(), transcript="Hello.", language="en", matched=None)
    assert kept["name"] == "Anna Muster" and kept["status"] == "draft" and draft["name"] == "Voice 2"
    assert kept["audio_url"] == f"/api/voices/{kept['id']}/audio?v=1" and kept["samples"] == {"de": None, "en": None}
    assert not lib.is_ready(kept["id"])
    assert lib.keep(kept["id"])["status"] == "ready" and lib.is_ready(kept["id"])
    assert lib.rename(kept["id"], "Anna M.")["name"] == "Anna M."
    with pytest.raises(ValueError):
        lib.rename(kept["id"], "   ")
    v = lib.set_sample(kept["id"], "de", WAV)
    assert v["samples"] == {"de": f"/api/voices/{kept['id']}/sample?language=de&v=1", "en": None}
    assert lib.set_sample(kept["id"], "de", WAV)["samples"]["de"].endswith("v=2")
    info = sf.info(lib.file(kept["id"], "reference.wav"))
    assert (info.samplerate, info.channels) == (24000, 1)
    assert lib.file("../etc", "passwd") is None and lib.file(kept["id"], "nothing.wav") is None
    (tmp_path / "voices" / ".incoming").mkdir()
    (tmp_path / "voices" / ".incoming" / "left.mp4").write_bytes(b"x")

    again = VoiceLibrary(tmp_path / "voices")                                    # a restart
    assert [(v["id"], v["status"]) for v in again.list()] == [(kept["id"], "ready"), (draft["id"], "draft")]
    assert again.name(kept["id"]) == "Anna M." and again.file(draft["id"], "reference.wav") is not None
    assert not (tmp_path / "voices" / ".incoming").exists()                      # a half-uploaded file is not a voice
    (tmp_path / "voices" / draft["id"] / "reference.wav").unlink()               # an incomplete folder is removed
    again = VoiceLibrary(tmp_path / "voices")
    assert [v["id"] for v in again.list()] == [kept["id"]] and not (tmp_path / "voices" / draft["id"]).exists()
    again.delete(kept["id"])
    assert again.list() == [] and not (tmp_path / "voices" / kept["id"]).exists()
    with pytest.raises(KeyError):
        again.delete(kept["id"])


# ----------------------------------------------------------------------- the operator's flow
class Heard:
    """Stands in for the recogniser: answers with a fixed text."""
    name = "stub"

    def __init__(self, text, language="de"):
        self.text, self.language, self.calls = text, language, []

    def transcribe(self, audio, language=None, prior=None):
        self.calls.append((len(audio), language))
        return SimpleNamespace(text=self.text, language=language or self.language)


@pytest.fixture
def app(tmp_path, monkeypatch):
    """The whole app around an engine that is never started (no models, no threads).
    `app.events` collects what would be broadcast to the dashboards."""
    from livetx import server
    from livetx.engine import Engine
    from livetx.server import create_app
    events = []
    monkeypatch.setattr(server.Hub, "emit", lambda self, event: events.append(event))
    sf.write(tmp_path / "silence.wav", np.zeros((1600, 2), dtype="float32"), 16000)
    cfg = load(overrides={"audio": {"source": "file", "file": str(tmp_path / "silence.wav"), "record": False},
                          "storage": {"data_dir": str(tmp_path / "data")}, "stage": {"token": "tok"},
                          "event": {"programme": str(tmp_path / "no-event.toml")}})    # not this machine's programme
    engine = Engine(cfg)
    engine.voice_maker._vad = LevelVad()
    engine.final = Heard(READING["de"])
    client = TestClient(create_app(engine))
    client.engine, client.events = engine, events
    yield client
    engine.source.close()
    engine.store.close()


def speak_into(engine, seconds, channel=0, level=0.2):
    """What the capture thread does while a recording runs."""
    x = (talk(("s", seconds), rate=engine.rate, level=level) * 2 ** 31).astype(np.int64).clip(-2 ** 31, 2 ** 31 - 1)
    block = np.zeros((len(x), engine.n_ch), dtype=np.int32)
    block[:, channel] = x.astype(np.int32)
    for i in range(0, len(block), 960):
        engine.voice_take.feed(block[i:i + 960])


def record(app, seconds=14, **body):
    assert app.post("/api/voices/record/start", json={"channel": body.pop("channel", 0)}).status_code == 200
    speak_into(app.engine, seconds)
    return app.post("/api/voices/record/stop", json={"name": "Anna", "language": "de", "consent": True, **body})


def test_reading_becomes_a_draft_that_is_kept_or_discarded(app):
    listing = app.get("/api/voices").json()
    assert listing["voices"] == [] and listing["recording"] is None and set(listing["reading"]) == {"de", "en"}
    assert listing["limits"]["record_max_s"] == 60 and "mp4" in listing["limits"]["extensions"]
    assert 30 <= len(READING["de"].split()) <= 45 and 30 <= len(READING["en"].split()) <= 45   # longer clones worse

    r = app.post("/api/voices/record/start", json={"channel": 1})
    assert r.status_code == 200 and r.json() == {"recording": {"channel": 1, "seconds": 0.0}}
    assert app.events[-1]["type"] == "voices" and app.events[-1]["recording"]["channel"] == 1
    assert app.post("/api/voices/record/start", json={"channel": 0}).status_code == 409        # one at a time
    speak_into(app.engine, 14, channel=1)
    assert app.get("/api/voices").json()["recording"] == {"channel": 1, "seconds": 14.0}
    assert app.post("/api/voices/record/stop", json={"name": "Anna", "language": "de"}).status_code == 422   # no consent
    r = app.post("/api/voices/record/stop", json={"name": "Anna", "language": "de", "consent": True})
    assert r.status_code == 200, r.text
    v = r.json()
    assert (v["status"], v["origin"], v["language"], v["name"], v["match"]) == ("draft", "recording", "de", "Anna", 1.0)
    assert v["transcript"] == READING["de"] and 13.5 <= v["seconds"] <= 14.5 and v["clone_error"] is None
    assert app.engine.final.calls[-1][1] == "de"                                # the language of the text was given
    assert app.events[-1]["type"] == "voices" and app.events[-1]["recording"] is None
    assert [x["id"] for x in app.events[-1]["voices"]] == [v["id"]]
    assert app.get(v["audio_url"]).headers["content-type"] == "audio/wav"
    assert app.post("/api/voices/record/stop", json={"name": "x", "consent": True}).status_code == 409   # nothing running

    # a draft cannot be selected; a kept voice can
    assert app.post("/api/config", json={"voice": v["id"]}).status_code == 422
    assert app.post(f"/api/voices/{v['id']}/keep").json()["status"] == "ready"
    assert app.post("/api/config", json={"voice": v["id"]}).json()["voice"] == v["id"]
    assert app.patch(f"/api/voices/{v['id']}", json={"name": "Anna Muster"}).json()["name"] == "Anna Muster"
    with app.websocket_connect("/ws") as ws:
        hello = ws.receive_json()
        assert hello["voices"][0]["name"] == "Anna Muster" and hello["recording"] is None
        assert hello["state"]["config"]["voice"] == v["id"]

    # deleting the selected voice unselects it
    assert app.delete(f"/api/voices/{v['id']}").json() == {"deleted": v["id"]}
    assert app.engine.config["voice"] == "" and app.get("/api/voices").json()["voices"] == []
    assert app.get(v["audio_url"]).status_code == 404 and app.delete(f"/api/voices/{v['id']}").status_code == 404
    assert app.post("/api/config", json={"voice": ""}).status_code == 200


def test_a_reading_that_strays_from_the_text_gets_what_was_heard(app):
    app.engine.final = Heard("Hallo zusammen, ich erzähle einfach etwas ganz anderes als auf dem Zettel steht.")
    v = record(app).json()
    assert v["match"] < 0.5 and v["transcript"].startswith("Hallo zusammen")
    # free speech: no text was given, the language is the one heard
    app.engine.final = Heard("Hello everyone, this is just me talking freely for a little while.", "en")
    v = record(app, language=None).json()
    assert v["match"] is None and v["language"] == "en" and v["transcript"].startswith("Hello everyone")
    # without the recogniser a reading still works (the given text is taken), free speech does not
    app.engine.final = None
    v = record(app).json()
    assert v["match"] is None and v["transcript"] == READING["de"]
    assert record(app, language=None).status_code == 409


def test_an_unusable_take_is_dropped_with_the_reason_and_cancel_works(app):
    r = record(app, seconds=3)
    assert r.status_code == 422 and "only 3 s of speech" in r.json()["detail"]
    assert app.engine.voice_take is None and app.get("/api/voices").json()["voices"] == []
    app.engine.final = Heard("äh")
    r = record(app, language=None)
    assert r.status_code == 422 and "hardly any words" in r.json()["detail"]
    assert app.post("/api/voices/record/start", json={"channel": 5}).status_code == 422
    assert app.post("/api/voices/record/start", json={"channel": 0}).status_code == 200
    assert app.post("/api/voices/record/cancel").json() == {"recording": None}
    assert app.engine.voice_take is None and app.events[-1]["recording"] is None
    # the recording stops collecting after the limit
    app.post("/api/voices/record/start", json={"channel": 0})
    app.engine.voice_take._left = app.engine.rate * 2
    speak_into(app.engine, 5)
    assert app.engine.voice_take.seconds == 2.0
    app.post("/api/voices/record/cancel")


def test_upload_of_a_file(app, tmp_path):
    app.engine.final = Heard("Dies ist ein hochgeladener Ausschnitt mit genug Worten darin.", "de")
    x = talk(("-", 1), ("s", 30), ("-", 1), rate=44100)
    buf = io.BytesIO()
    sf.write(buf, x, 44100, format="WAV", subtype="PCM_16")
    r = app.post("/api/voices/upload?filename=Interview%20Anna.wav&consent=1", content=buf.getvalue())
    assert r.status_code == 200, r.text
    v = r.json()
    assert (v["origin"], v["name"], v["status"], v["language"], v["match"]) == ("upload", "Interview Anna", "draft", "de", None)
    assert 12.9 <= v["seconds"] <= 13.5 and app.engine.final.calls[-1][1] is None   # language found by the recogniser
    assert list((app.engine.voices.dir / ".incoming").iterdir()) == []              # the original is not kept

    assert app.post("/api/voices/upload?filename=a.wav", content=buf.getvalue()).status_code == 422       # no consent
    assert app.post("/api/voices/upload?filename=a.txt&consent=1", content=b"hello").status_code == 415
    assert app.post("/api/voices/upload?filename=a.mp3&consent=1", content=b"").status_code == 422
    r = app.post("/api/voices/upload?filename=a.mp3&name=X&consent=1", content=b"not audio" * 100)
    assert r.status_code == 422 and "not an audio or video file" in r.json()["detail"]
    video = media(tmp_path / "clip.mp4", audio_codec="aac", video=True, seconds=3).read_bytes()
    r = app.post("/api/voices/upload?filename=clip.mp4&consent=1", content=video)
    assert r.status_code == 422 and "of speech" in r.json()["detail"]                # read fine, but a tone is no speech


def test_the_story_service_delivers_test_sentences_and_failures(app):
    v = record(app).json()
    url = f"/api/voices/{v['id']}"
    assert app.get(url + "/sample?language=de").status_code == 404
    assert app.post(url + "/sample?language=de", content=WAV).status_code == 403                 # token needed
    tok = {"X-Stage-Token": "tok"}
    assert app.post(url + "/sample?language=fr", content=WAV, headers=tok).status_code == 422
    assert app.post(url + "/sample?language=de", content=b"nope", headers=tok).status_code == 415
    assert app.post("/api/voices/v-unknown/sample?language=de", content=WAV, headers=tok).status_code == 404
    r = app.post(url + "/sample?language=de", content=WAV, headers=tok)
    assert r.status_code == 200 and r.json()["samples"] == {"de": f"{url}/sample?language=de&v=1", "en": None}
    assert app.events[-1]["type"] == "voices" and app.events[-1]["voices"][0]["samples"]["de"]
    assert app.get(url + "/sample?language=de").content == WAV

    assert app.post(url + "/status", json={"clone_error": "out of memory"}).status_code == 403
    r = app.post(url + "/status", json={"clone_error": "out of  memory"}, headers=tok)
    assert r.json()["clone_error"] == "out of memory" and app.events[-1]["voices"][0]["clone_error"] == "out of memory"
    assert app.post(url + "/sample?language=en", content=WAV, headers=tok).json()["clone_error"] is None   # it worked after all


def test_narration_per_language_and_voice(app):
    e, tok = app.engine, {"X-Stage-Token": "tok"}
    session = e.store.start_session("Keynote", 1_795_000_000.0, {})
    sid = session["id"]
    e.store.stop_session(sid, 60.0, 1_795_000_060.0)
    anna, ben = record(app).json()["id"], record(app).json()["id"]
    for vid, name in ((anna, "Anna"), (ben, "Ben")):
        app.post(f"/api/voices/{vid}/keep")
        app.patch(f"/api/voices/{vid}", json={"name": name})
    base = f"/api/sessions/{sid}/summary"
    wav = {"Content-Type": "audio/wav", **tok}

    # asking for a narration needs a voice, a summary in that language, and the story machine
    assert "no voice" in app.post("/api/summary/narrate", json={"language": "de"}).json()["detail"]
    app.post("/api/config", json={"voice": anna})
    assert "no summary" in app.post("/api/summary/narrate", json={"language": "de"}).json()["detail"]
    for language in ("de", "en"):
        assert app.post(base, json={"text": f"Text {language}", "title": "T", "language": language}, headers=tok).status_code == 200
    assert "not connected" in app.post("/api/summary/narrate", json={"language": "de"}).json()["detail"]
    assert app.post("/api/stage/status", json={"state": "idle"}, headers=tok).status_code == 200
    assert app.post("/api/summary/narrate", json={"language": "fr"}).status_code == 422
    r = app.post("/api/summary/narrate", json={"language": "de"})
    assert r.status_code == 200
    assert app.events[-1] == {"type": "narration_request", "session_id": sid, "language": "de", "voice": anna}

    # the story service says it is speaking, then delivers
    r = app.post(base + "/audio/status", json={"language": "de", "voice": anna, "status": "rendering"}, headers=tok)
    assert r.status_code == 200 and app.events[-1] == {"type": "narration_status", "session_id": sid, "language": "de",
                                                       "voice": anna, "status": "rendering", "detail": None}
    assert app.post(base + "/audio/status", json={"language": "de", "voice": anna, "status": "x"}, headers=tok).status_code == 422
    assert app.post(base + f"/audio?language=de&voice={anna}", content=WAV, headers={"Content-Type": "audio/wav"}).status_code == 403
    assert app.post(base + "/audio?language=de&voice=..%2Fx", content=WAV, headers=wav).status_code == 422
    assert app.post(base + f"/audio?language=de&voice={anna}", content=WAV, headers=wav).status_code == 200
    other = WAV + bytes(8)
    assert app.post(base + f"/audio?language=en&voice={anna}", content=other, headers=wav).status_code == 200
    assert app.post(base + f"/audio?language=de&voice={ben}", content=other, headers=wav).status_code == 200
    summary = app.get(base).json()
    assert [(n["language"], n["voice"], n["voice_name"]) for n in summary["narrations"]] == \
        [("de", anna, "Anna"), ("de", ben, "Ben"), ("en", anna, "Anna")]
    assert summary["narrations"][0]["url"] == f"{base}/audio?language=de&voice={anna}&v=1"
    assert app.events[-1]["type"] == "summary" and len(app.events[-1]["narrations"]) == 3
    assert app.get(summary["narrations"][0]["url"]).content == WAV
    assert app.get(summary["narrations"][1]["url"]).content == other
    assert app.get(summary["audio_url"]).content == other                         # the newest
    assert app.get(base + "/audio?language=en").content == other
    assert app.get(base + f"/audio?language=en&voice={ben}").status_code == 404

    # playing: the narration in the selected voice, in the language asked for
    r = app.post("/api/summary/play", json={"action": "play", "language": "en"})
    assert r.status_code == 200 and app.events[-1] == {
        "type": "summary_play", "action": "play", "session_id": sid, "language": "en", "voice": anna,
        "audio_url": f"{base}/audio?language=en&voice={anna}&v=1"}
    app.post("/api/config", json={"voice": ben})
    assert app.post("/api/summary/play", json={"action": "play", "language": "en"}).status_code == 409    # Ben has no English one
    assert app.post("/api/summary/play", json={"action": "play", "language": "de"}).json()["voice"] == ben
    app.post("/api/config", json={"voice": ""})
    assert app.post("/api/summary/play", json={"action": "play", "language": "de"}).status_code == 409

    # a second delivery replaces the first and changes its address; a rebuild from the event log gives the same
    app.post(base + f"/audio?language=de&voice={anna}", content=other, headers=wav)
    before = app.get(base).json()
    assert before["narrations"][1]["url"].endswith(f"voice={anna}&v=2") or before["narrations"][0]["url"].endswith("v=2")
    e.store.rebuild()
    assert app.get(base).json() == before


def test_a_narration_from_before_the_voice_library_still_plays(app):
    e, tok = app.engine, {"X-Stage-Token": "tok", "Content-Type": "audio/wav"}
    sid = e.store.start_session("Keynote", 1_795_000_000.0, {})["id"]
    e.store.stop_session(sid, 60.0, 1_795_000_060.0)
    assert app.post(f"/api/sessions/{sid}/summary/audio", content=WAV, headers=tok).status_code == 200
    summary = app.get(f"/api/sessions/{sid}/summary").json()
    assert [(n["language"], n["voice"]) for n in summary["narrations"]] == [("und", "")]
    assert summary["audio_url"] and app.get(summary["audio_url"]).content == WAV
    assert app.post("/api/summary/play", json={"action": "play"}).json()["audio_url"] == summary["audio_url"]


def test_everything_of_a_session_in_one_zip(app):
    import io
    import zipfile
    e, tok = app.engine, {"X-Stage-Token": "tok"}
    sid = e.store.start_session("Keynote", 1_795_000_000.0, {})["id"]
    e.store.stop_session(sid, 60.0, 1_795_000_060.0)
    folder = e.store.session_dir(sid) / "images"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "minute_000.png").write_bytes(b"\x89PNG picture")
    app.post(f"/api/sessions/{sid}/summary", json={"text": "Text", "title": "T", "language": "de"}, headers=tok)
    app.post(f"/api/sessions/{sid}/summary/audio?language=de&voice=v-abc", content=WAV, headers={**tok, "Content-Type": "audio/wav"})
    r = app.get(f"/api/export/zip?session={sid}")
    assert r.status_code == 200 and r.headers["content-type"] == "application/zip"
    assert f'filename="session-{sid}.zip"' in r.headers["content-disposition"]
    with zipfile.ZipFile(io.BytesIO(r.content)) as z:
        assert sorted(z.namelist()) == ["images/minute_000.png", "summary/narration-de-v-abc.wav", "transcript.json",
                                        "transcript.md", "transcript.srt", "transcript.vtt"]
        assert z.read("images/minute_000.png") == b"\x89PNG picture" and z.read("summary/narration-de-v-abc.wav") == WAV
        assert "# " in z.read("transcript.md").decode() and "Text" in z.read("transcript.md").decode()
    assert app.get("/api/export/zip?session=nope").status_code == 404 and app.get("/api/export/pdf").status_code == 404


def test_an_earlier_talk_can_be_brought_back_for_the_review(app):
    e, tok = app.engine, {"X-Stage-Token": "tok"}
    alpha = e.store.start_session("Alpha", 1_795_000_000.0, {})["id"]
    e.store.stop_session(alpha, 60.0, 1_795_000_060.0)
    beta = e.store.start_session("Beta", 1_795_000_100.0, {})["id"]
    e.store.stop_session(beta, 60.0, 1_795_000_160.0)
    for sid, text in ((alpha, "Alpha in short"), (beta, "Beta in short")):
        app.post(f"/api/sessions/{sid}/summary", json={"text": text, "title": "T", "language": "de"}, headers=tok)
    assert [s["title"] for s in app.get("/api/sessions").json()] == ["Beta", "Alpha"]
    assert app.get("/api/state").json()["session"]["id"] == beta and app.get("/api/state").json()["review"] is None

    r = app.post("/api/review", json={"session": alpha})
    assert r.status_code == 200 and r.json() == {"review": alpha, "session": alpha}
    hello = app.events[-1]                                  # everybody is told as after a reconnect
    assert hello["type"] == "hello" and hello["state"]["session"]["title"] == "Alpha" and hello["state"]["review"] == alpha
    assert hello["summary"]["versions"]["de"]["text"] == "Alpha in short" and "stage" in hello
    assert app.get(f"/api/sessions/{alpha}/summary").json()["text"] == "Alpha in short"
    # what refers to "the current session" now means Alpha: narration, play, export
    app.post(f"/api/sessions/{alpha}/summary/audio", content=WAV, headers={**tok, "Content-Type": "audio/wav"})
    assert app.post("/api/summary/play", json={"action": "play"}).json()["session_id"] == alpha
    assert f"session-{alpha}.zip" in app.get("/api/export/zip").headers["content-disposition"]

    assert app.post("/api/review", json={"session": "nope"}).status_code == 422
    assert app.post("/api/review", json={"session": beta}).json() == {"review": None, "session": beta}   # the latest needs no review
    app.post("/api/review", json={"session": alpha})
    assert app.post("/api/review", json={"session": None}).json() == {"review": None, "session": beta}
    # a new talk ends any review; while it runs no earlier talk can be shown
    app.post("/api/review", json={"session": alpha})
    e._begin(e.store.start_session("Gamma", 1_795_000_200.0, {}), resumed=False)
    assert e.review is None and app.get("/api/state").json()["session"]["title"] == "Gamma"
    assert app.post("/api/review", json={"session": alpha}).status_code == 409
    e.session.recorder and e.session.recorder.close()
