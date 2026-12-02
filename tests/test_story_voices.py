"""The voice library on the story side (docs/INTERFACE.md, "Voice library"), without GPU and without
sockets: the voice worker with many voices, the mirror of the library, and a narration per language
and voice. The transcription service is a small fake of the routes the library added, answered from
memory through an httpx mock transport; the events are handed to the orchestrator directly.

Every "voice" in here is three generated tones (placeholder_wav): no recording of a person is used.
"""
import asyncio
import json
import logging
import os
import re
import shutil
from contextlib import asynccontextmanager

import httpx
import pytest
from fastapi.testclient import TestClient

from livestory import config, voices
from livestory.app import App
from livestory.client import Spark1Client
from livestory.imaging import FakeImager
from livestory.llm import FakeLLM
from livestory.state import JobLog
from livestory.voice import FakeVoice, VoiceError, VoiceWorkerClient, narration_text, placeholder_wav
from livestory.workers import voice as voice_worker

SID = "20261202-140000"
TALK = ("Anna Muster zeigt heute, wie ML-KEM den klassischen Schlüsselaustausch ersetzt und warum das für Banken "
        "wichtig ist. Danach folgt die Migration in drei Schritten. Zuerst wird inventarisiert.")
WORDS = "Guten Tag. Ich lese einen kurzen Text vor, damit der Rechner meine Stimme lernt."
VERSIONS = {"de": {"language": "de", "title": "Der Vortrag", "text": "Erster Absatz.\n\nZweiter Absatz.", "highlights": []},
            "en": {"language": "en", "title": "The talk", "text": "First paragraph.\n\nSecond paragraph.", "highlights": []}}
SPOKEN = {x: narration_text(v["title"], v["text"]) for x, v in VERSIONS.items()}


# ---------------------------------------------------------------------------- the transcription service, faked
class Spark1:
    """What the story service sees of the transcription service once it has a voice library: one session,
    its summary with a narration per language and voice, and the voices. `requests` is everything asked."""

    def __init__(self):
        self.voices: dict[str, dict] = {}
        self.clips: dict[str, bytes] = {}
        self.samples: dict[tuple[str, str], bytes] = {}             # (voice, language) -> the delivered test sentence
        self.versions: dict[str, dict] = {}                         # language -> summary version of session SID
        self.narrations: list[tuple[str, str]] = []                 # (language, voice) of every delivered narration
        self.statuses: list[dict] = []                              # bodies of .../summary/audio/status
        self.selected = ""                                          # config.voice
        self.down = False                                           # True: no answer at all
        self.no_clip: set[str] = set()                              # voices whose reference clip cannot be had
        self.requests: list[tuple[str, str, dict]] = []

    def add(self, voice_id: str, status: str = "draft", samples: bool = False, **fields) -> None:
        self.clips[voice_id] = placeholder_wav(0.5 + 0.1 * len(self.clips))     # each a little different
        made = {x: f"/api/voices/{voice_id}/sample?language={x}&v=1" if samples else None for x in ("de", "en")}
        self.voices[voice_id] = {"id": voice_id, "name": "Three Tones", "status": status, "origin": "recording",
                                 "language": "de", "transcript": WORDS, "audio_url": f"/api/voices/{voice_id}/audio?v=1",
                                 "samples": made, "clone_error": None, **fields}

    def client(self) -> Spark1Client:
        return Spark1Client("http://spark1", "tok", transport=httpx.MockTransport(self.handle), retry_wait=0.0)

    def summary(self) -> dict | None:
        if not self.versions and not self.narrations:
            return None
        told = [{"language": x, "voice": v, "voice_name": "Three Tones", "wall": "2026-12-02T14:17:05+01:00",
                 "url": f"/api/sessions/{SID}/summary/audio?language={x}&voice={v}&v=1"} for x, v in self.narrations]
        return {"session_id": SID, "versions": dict(self.versions), "narrations": told,
                "audio_url": told[-1]["url"] if told else None}

    def session(self, stopped: bool = True) -> dict:
        return {"id": SID, "title": "Keynote 1", "talk": None, "started_wall": "2026-12-02T14:00:00+01:00",
                "stopped_wall": "2026-12-02T14:15:00+01:00" if stopped else None}

    def hello(self, stopped: bool = True, session: bool = True) -> dict:
        state = {"session": self.session(stopped) if session else None, "running": session and not stopped,
                 "config": {"style": "", "voice": self.selected}}
        return {"type": "hello", "state": state, "minutes": [], "images": [], "summary": self.summary() if session else None,
                "voices": list(self.voices.values()), "recording": None}

    def changed(self) -> dict:
        return {"type": "voices", "voices": list(self.voices.values()), "recording": None}

    def asked(self, method: str, pattern: str) -> list[tuple[str, dict]]:
        return [(path, query) for m, path, query in self.requests if m == method and re.fullmatch(pattern, path)]

    def handle(self, request: httpx.Request) -> httpx.Response:
        method, path, query = request.method, request.url.path, dict(request.url.params)
        self.requests.append((method, path, query))
        if self.down:
            raise httpx.ConnectError("down", request=request)
        if method == "POST" and request.headers.get("X-Stage-Token") != "tok":
            return httpx.Response(403, json={"detail": "missing or wrong X-Stage-Token"})
        wav = request.headers.get("Content-Type") == "audio/wav" and request.content.startswith(b"RIFF")
        body = json.loads(request.content) if request.headers.get("Content-Type") == "application/json" else {}
        missing = httpx.Response(404, json={"detail": "not found"})
        if (method, path) == ("GET", "/api/programme"):
            return httpx.Response(200, json={"event": {"summary_languages": ["de", "en"]}})
        if (method, path) == ("GET", "/api/voices"):
            return httpx.Response(200, json={"voices": list(self.voices.values()), "recording": None,
                                             "reading": {"de": "...", "en": "..."}, "limits": {"record_max_s": 60}})
        if (method, path) == ("GET", "/api/export/json"):
            if query.get("session") != SID:
                return missing
            return httpx.Response(200, json={"session": self.session(), "minutes": [],
                                             "segments": [{"start": 5.0, "speaker": "Anna Muster", "text": TALK}]})
        if m := re.fullmatch(r"/api/voices/([^/]+)/(audio|sample|status)", path):
            voice, what = self.voices.get(m[1]), m[2]
            if voice is None:
                return missing
            if (method, what) == ("GET", "audio"):
                return missing if m[1] in self.no_clip else httpx.Response(200, content=self.clips[m[1]])
            if (method, what) == ("POST", "sample") and query.get("language") in ("de", "en"):
                if not wav:
                    return httpx.Response(415, json={"detail": "body is not a WAV file"})
                self.samples[m[1], query["language"]] = request.content
                voice["samples"][query["language"]] = f"/api/voices/{m[1]}/sample?language={query['language']}&v=1"
                return httpx.Response(200, json=voice)
            if (method, what) == ("POST", "status") and "clone_error" in body:
                voice["clone_error"] = body["clone_error"]
                return httpx.Response(200, json=voice)
        if m := re.fullmatch(r"/api/sessions/([^/]+)/summary(/audio(/status)?)?", path):
            if m[1] != SID:
                return httpx.Response(404, json={"detail": "no such session"})
            if method == "GET" and not m[2]:
                return httpx.Response(200, json=self.summary()) if self.summary() else missing
            if method == "POST" and not m[2]:
                self.versions[body["language"]] = body
            elif method == "POST" and m[3]:
                self.statuses.append(body)
            elif method == "POST":
                if not wav:
                    return httpx.Response(415, json={"detail": "body is not a WAV file"})
                self.narrations.append((query.get("language"), query.get("voice")))
            return httpx.Response(200, json={"type": "summary", **(self.summary() or {})})
        return httpx.Response(422, json={"detail": f"the fake does not know {method} {path}"})


def story(spark1: Spark1, tmp_path, voice=None, llm=None) -> App:
    """The orchestrator with fake models; its mirror of the voices is a folder of the test."""
    cfg = config.Config()                           # built here, not loaded: a local config file must not leak in
    cfg.storage.data_dir = str(tmp_path / "story")
    cfg.voice.voices_dir = str(tmp_path / "voices")
    cfg.summary.min_words = 10
    return App(cfg, llm or FakeLLM(), FakeImager(96, 72), voice=voice, spark1=spark1.client(), telemetry=dict)


@asynccontextmanager
async def service(spark1: Spark1, tmp_path, voice=None, **kw):
    app = story(spark1, tmp_path, voice, **kw)
    try:
        yield app
    finally:
        await app.close()


async def tell(app: App, *events: dict) -> None:
    """Hand the events to the service as its listener would, and wait until all work they caused is done."""
    for event in events:
        await app.on_event(event)
    await app.drain()


def narrations(app: App) -> list[dict]:
    path = app.jobs.path(SID)
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    return [r for r in map(json.loads, lines) if r["type"] == "narration"]


def put_voice(root, voice_id: str, words: str = WORDS, text: bool = True):
    """A voice folder as the mirror writes it (three tones, nobody's voice)."""
    folder = root / voice_id
    folder.mkdir(parents=True)
    (folder / "reference.wav").write_bytes(placeholder_wav(0.5))
    if text:
        (folder / "reference.txt").write_text(words + "\n", encoding="utf-8")
    return folder


# ---------------------------------------------------------------------------- the voice worker
class ToneBackend(voice_worker.CloningBackend):
    """A cloning backend without a model: the "clone prompt" of a voice is the words of its reference."""

    name = "tones"

    def __init__(self, voices_dir, broken=()):
        super().__init__(voices_dir)
        self.broken, self.cloned, self.spoken = set(broken), [], []

    def clone(self, audio, words):
        if audio.parent.name in self.broken:
            raise ValueError("cannot read the clip")
        self.cloned.append(audio.parent.name)
        return words

    def generate(self, text, language, prompt):
        self.spoken.append((text, language, prompt))
        return placeholder_wav(0.5)


def ready(client: TestClient) -> dict:
    for _ in range(500):
        health = client.get("/health").json()
        if health["status"] != "loading":
            return health
        asyncio.run(asyncio.sleep(0.01))
    raise AssertionError("the worker did not finish loading")


def test_placeholder_worker_speaks_in_any_voice_and_checks_the_id():
    with TestClient(voice_worker.create_app(config.Voice())) as c:
        assert ready(c) == {"status": "ok", "model": "placeholder", "detail": None, "voices": []}
        r = c.post("/speak", json={"text": "Guten Tag.", "language": "de", "voice": "v-3f9a1c2e"})
        assert r.status_code == 200 and r.headers["content-type"] == "audio/wav" and r.content.startswith(b"RIFF")
        assert float(r.headers["x-audio-seconds"]) == pytest.approx(2.0, abs=0.01) and r.headers["x-model"] == "placeholder"
        assert c.post("/speak", json={"text": "Guten Tag.", "language": "de"}).status_code == 422       # whose voice?
        for bad in ("", "../etc", "v/../../x", "V-UPPER", "-v", "v_1", "v" * 33, 7, None):
            assert c.post("/speak", json={"text": "Guten Tag.", "language": "de", "voice": bad}).status_code == 422, bad
        assert c.post("/speak", json={"text": "Bonjour.", "language": "fr", "voice": "v-1"}).status_code == 422
        assert c.post("/speak", json={"text": "", "language": "de", "voice": "v-1"}).status_code == 422
        assert c.delete("/voices/v-1").json() == {"voice": "v-1", "forgotten": False}
        assert c.delete("/voices/V_1").status_code == 422 and c.delete("/voices/..%2F..%2Fetc").status_code in (404, 422)


def test_worker_starts_without_any_voice_and_prepares_each_at_its_first_use(tmp_path):
    root = tmp_path / "voices"                                      # not even the folder is there
    backend = ToneBackend(root)
    with TestClient(voice_worker.create_app(config.Voice(), backend)) as c:
        assert ready(c) == {"status": "ok", "model": "tones", "detail": None, "voices": []}
        assert backend.spoken == []                                 # nothing to warm up with
        say = lambda voice, text="Hallo.": c.post("/speak", json={"text": text, "language": "de", "voice": voice})  # noqa: E731
        missing = say("v-one")
        assert missing.status_code == 404 and "v-one" in missing.json()["detail"]

        folder = put_voice(root, "v-one", "Die  Worte der\nAufnahme.")       # the mirror delivers it
        put_voice(root, "v-two")
        assert say("v-one").content.startswith(b"RIFF") and say("v-one", "Noch einmal.").status_code == 200
        assert backend.cloned == ["v-one"]                          # prepared once, kept
        assert backend.spoken == [("Hallo.", "de", "Die Worte der Aufnahme."), ("Noch einmal.", "de", "Die Worte der Aufnahme.")]
        assert say("v-two").status_code == 200 and c.get("/health").json()["voices"] == ["v-one", "v-two"]

        assert c.delete("/voices/v-one").json() == {"voice": "v-one", "forgotten": True}
        assert c.get("/health").json()["voices"] == ["v-two"] and c.delete("/voices/v-one").json()["forgotten"] is False
        assert say("v-one").status_code == 200 and backend.cloned == ["v-one", "v-two", "v-one"]   # still on disk: again

        stamp = (folder / "reference.wav").stat().st_mtime_ns + 5_000_000_000
        os.utime(folder / "reference.wav", ns=(stamp, stamp))       # the clip was replaced: the old clone is not used
        assert say("v-one").status_code == 200 and backend.cloned[-2:] == ["v-one", "v-one"]
        shutil.rmtree(folder)                                       # removed, and nobody said so
        assert say("v-one").status_code == 404 and c.get("/health").json()["voices"] == ["v-two"]
        put_voice(root, "v-half", text=False)                       # a clip without its words is not a voice
        assert say("v-half").status_code == 404


def test_worker_warms_up_with_the_first_voice_and_a_broken_one_does_not_stop_it(tmp_path):
    root = tmp_path / "voices"
    put_voice(root, "v-b", "Worte von b.")
    put_voice(root, "v-a", "Worte von a.")
    put_voice(root, "Not_A_Voice")
    put_voice(root, "v-0", text=False)
    (root / "reference.wav").write_bytes(placeholder_wav(0.2))     # the single reference of earlier days: ignored
    backend = ToneBackend(root)
    assert backend.available() == ["v-a", "v-b"]
    with TestClient(voice_worker.create_app(config.Voice(), backend)) as c:
        assert ready(c)["voices"] == ["v-a"]
    assert backend.spoken == [("Guten Tag.", "de", "Worte von a."), ("Good afternoon.", "en", "Worte von a.")]

    broken = ToneBackend(root, broken={"v-a"})                      # its clip cannot be read: the next one is taken
    with TestClient(voice_worker.create_app(config.Voice(), broken)) as c:
        assert ready(c) == {"status": "ok", "model": "tones", "detail": None, "voices": ["v-b"]}
        r = c.post("/speak", json={"text": "Hallo.", "language": "de", "voice": "v-a"})
        assert r.status_code == 500 and "cannot read the clip" in r.json()["detail"]
        assert c.post("/speak", json={"text": "Hallo.", "language": "de", "voice": "v-b"}).status_code == 200


def test_voice_model_backend_follows_the_config_and_needs_no_voice_to_be_made(tmp_path):
    backend = voice_worker.make_backend(config.Voice(backend="qwen3tts"), tmp_path)
    assert isinstance(backend, voice_worker.Qwen3TTSBackend) and backend.name == "Qwen3-TTS-12Hz-1.7B-Base"
    assert backend.voices_dir == tmp_path / "data/voice_ref" and backend.available() == [] and backend.ready() == []
    with pytest.raises(voice_worker.VoiceMissing):
        backend.speak("Hallo.", "de", "v-one")                     # before any model is imported or loaded
    assert voice_worker.make_backend(config.Voice(backend="qwen3tts", voices_dir="/abs/voices"), tmp_path).voices_dir \
        == type(tmp_path)("/abs/voices")
    assert isinstance(voice_worker.make_backend(config.Voice(), tmp_path), voice_worker.PlaceholderBackend)


def test_worker_client_names_the_voice_and_knows_a_worker_that_is_not_ready():
    seen = []

    def handler(request):
        seen.append((request.method, request.url.path, json.loads(request.content) if request.content else None))
        if request.method == "DELETE":
            if request.url.path.endswith("/v-gone"):
                raise httpx.ConnectError("refused", request=request)
            return httpx.Response(200, json={"forgotten": True})
        voice = seen[-1][2]["voice"]
        if voice == "v-none":
            return httpx.Response(404, json={"detail": "no voice v-none on this machine"})
        if voice == "v-early":
            return httpx.Response(503, json={"detail": "model is loading"})
        return httpx.Response(200, content=placeholder_wav(1.0), headers={"X-Gen-Seconds": "3.5", "X-Model": "m"})

    async def go():
        client = VoiceWorkerClient("http://voice", transport=httpx.MockTransport(handler))
        spoken = await client.speak("Guten Tag.", "de", "v-one")
        with pytest.raises(VoiceError, match="HTTP 404.*no voice v-none") as gone:
            await client.speak("Guten Tag.", "de", "v-none")
        with pytest.raises(VoiceError, match="HTTP 503") as early:
            await client.speak("Guten Tag.", "de", "v-early")
        await client.forget("v-one")
        await client.forget("v-gone")                               # not heard: logged, never an error
        await client.aclose()
        return spoken, gone.value.retry_later, early.value.retry_later

    spoken, gone, early = asyncio.run(go())
    assert (spoken.gen_s, spoken.model, gone, early) == (3.5, "m", False, True)
    assert seen[0] == ("POST", "/speak", {"text": "Guten Tag.", "language": "de", "voice": "v-one"})
    assert seen[-2:] == [("DELETE", "/voices/v-one", None), ("DELETE", "/voices/v-gone", None)]


# ---------------------------------------------------------------------------- the mirror of the library
def test_new_voices_are_fetched_and_a_removed_one_is_deleted_here_too(tmp_path):
    spark1, voice = Spark1(), FakeVoice()
    spark1.add("v-one", samples=True)
    spark1.add("v-two", "ready", samples=True, transcript="  Zwei  Zeilen\nText. ")
    spark1.add("../../etc", samples=True)                           # not an id: never becomes a path
    spark1.add("v-odd", "recording", samples=True)                  # a status this side does not know: not fetched
    root = tmp_path / "voices"
    # what somebody else keeps in that folder is none of the mirror's business, whatever it is called
    (root / "srf").mkdir(parents=True)
    (root / "srf" / "interview.mp3").write_bytes(b"ID3")
    put_voice(root, "by-hand")
    (root / "Old_Stuff").mkdir()
    (root / "reference.wav").write_bytes(placeholder_wav(0.2))
    foreign = sorted(p.name for p in root.iterdir())

    async def scenario():
        async with service(spark1, tmp_path, voice) as app:
            await tell(app, spark1.hello(session=False))
            first = sorted(p.name for p in root.iterdir())
            assert first == sorted([*foreign, "v-one", "v-two"])
            for voice_id in ("v-one", "v-two"):
                assert (root / voice_id / "reference.wav").read_bytes() == spark1.clips[voice_id]
                assert json.loads((root / voice_id / "mirror.json").read_text())["id"] == voice_id
            assert (root / "v-one" / "reference.txt").read_text(encoding="utf-8") == WORDS + "\n"
            assert (root / "v-two" / "reference.txt").read_text(encoding="utf-8") == "Zwei Zeilen Text.\n"

            del spark1.voices["v-one"]                              # the operator discards the draft
            await tell(app, spark1.changed(), spark1.changed())
            assert sorted(p.name for p in root.iterdir()) == sorted([*foreign, "v-two"])
            assert voice.forgotten == ["v-one"]                     # the worker is told, once
            spark1.voices.clear()                                   # ... and an empty library empties the mirror only
            await tell(app, spark1.changed())
            assert sorted(p.name for p in root.iterdir()) == foreign and voice.forgotten == ["v-one", "v-two"]
            assert (root / "srf" / "interview.mp3").exists() and (root / "by-hand" / "reference.txt").exists()

    asyncio.run(scenario())
    assert [path for path, _ in spark1.asked("GET", r"/api/voices/.+/audio")] == \
        ["/api/voices/v-one/audio", "/api/voices/v-two/audio"]      # each clip once, not at every sync
    assert spark1.asked("GET", r"/api/voices/.+/audio")[0][1] == {"v": "1"} and voice.calls == []


def test_test_sentences_are_spoken_once_per_voice_and_language_and_delivered(tmp_path):
    spark1, voice = Spark1(), FakeVoice(delay=0.05)
    spark1.add("v-one")
    spark1.add("v-two", "ready")
    spark1.voices["v-two"]["samples"]["de"] = "/api/voices/v-two/sample?language=de&v=1"       # has its German one
    spark1.add("v-bad", clone_error="could not be cloned")          # tried and reported before: not again

    async def scenario():
        async with service(spark1, tmp_path, voice) as app:
            # the library changes twice while the first test sentence is still being spoken
            await tell(app, spark1.hello(session=False), spark1.changed(), spark1.changed())
            assert sorted(voice.calls) == sorted([(voices.SAMPLE_TEXT["de"], "de", "v-one"),
                                                  (voices.SAMPLE_TEXT["en"], "en", "v-one"),
                                                  (voices.SAMPLE_TEXT["en"], "en", "v-two")])
            assert sorted(spark1.samples) == [("v-one", "de"), ("v-one", "en"), ("v-two", "en")]
            assert all(wav.startswith(b"RIFF") for wav in spark1.samples.values())
            assert spark1.voices["v-one"]["samples"]["de"] and spark1.voices["v-one"]["clone_error"] is None
            await tell(app, spark1.changed())                       # what its own deliveries cause: nothing more to do
            # a list of voices that is older than the delivery does not start the sentence a second time
            spark1.voices["v-one"]["samples"]["de"] = None
            await tell(app, spark1.changed(), spark1.hello(session=False))
            assert len(voice.calls) == 3 and not app.lane.busy

    asyncio.run(scenario())
    assert sorted((path, query["language"]) for path, query in spark1.asked("POST", r"/api/voices/.+/sample")) == \
        [("/api/voices/v-one/sample", "de"), ("/api/voices/v-one/sample", "en"), ("/api/voices/v-two/sample", "en")]
    assert not spark1.asked("POST", r"/api/voices/.+/status")


def test_voice_that_cannot_be_cloned_is_reported_and_not_tried_again(tmp_path):
    spark1, voice = Spark1(), FakeVoice(fail={"v-bad"})
    spark1.add("v-bad")
    spark1.add("v-good")

    async def scenario():
        async with service(spark1, tmp_path, voice) as app:
            await tell(app, spark1.hello(session=False))
            assert spark1.voices["v-bad"]["clone_error"] == "simulated failure" and spark1.voices["v-bad"]["samples"]["de"] is None
            assert sorted(spark1.samples) == [("v-good", "de"), ("v-good", "en")] and spark1.voices["v-good"]["clone_error"] is None
            calls = len(voice.calls)
            await tell(app, spark1.changed(), spark1.hello(session=False))
            assert len(voice.calls) == calls == 4

    asyncio.run(scenario())


def test_test_sentence_waits_for_a_worker_that_is_still_loading(tmp_path, monkeypatch):
    monkeypatch.setattr(voices, "WORKER_WAIT_S", 0.01)
    monkeypatch.setattr(voices, "WORKER_TRIES", 4)

    class Loading(FakeVoice):
        def __init__(self, refusals):
            super().__init__()
            self.refusals = refusals

        async def speak(self, text, language, voice):
            if len(self.calls) < self.refusals:
                self.calls.append((text, language, voice))
                raise VoiceError("HTTP 503: model is loading", retry_later=True)
            return await super().speak(text, language, voice)

    async def scenario(refusals):
        spark1, voice = Spark1(), Loading(refusals)
        spark1.add("v-one")
        async with service(spark1, tmp_path / str(refusals), voice) as app:
            await tell(app, spark1.hello(session=False))
        return spark1.voices["v-one"], len(voice.calls)

    patient, calls = asyncio.run(scenario(3))                       # ready in time: no error is shown with the voice
    assert patient["clone_error"] is None and all(patient["samples"].values()) and calls == 5
    never, calls = asyncio.run(scenario(100))                       # it never comes: said so, after the last try
    assert never["clone_error"] == "HTTP 503: model is loading" and never["samples"] == {"de": None, "en": None}
    assert calls == 8


def test_sync_that_fails_is_only_logged_and_made_up_for_later(tmp_path, caplog):
    spark1, voice = Spark1(), FakeVoice()
    spark1.add("v-one", samples=True)
    spark1.add("v-two", samples=True)
    root = tmp_path / "voices"

    async def scenario():
        async with service(spark1, tmp_path, voice) as app:
            await tell(app, spark1.hello(session=False))
            spark1.add("v-new")
            del spark1.voices["v-one"]
            spark1.down = True                                      # the other machine is gone at that moment
            await tell(app, spark1.changed(), spark1.hello(session=False))
            assert sorted(p.name for p in root.iterdir()) == ["v-one", "v-two"]      # nothing is removed on a guess
            assert voice.forgotten == [] and voice.calls == []
            spark1.down = False
            spark1.no_clip = {"v-new"}                              # the list is there, one clip is not
            await tell(app, spark1.changed())
            assert sorted(p.name for p in root.iterdir()) == ["v-two"] and voice.calls == []    # no clip, no test sentence
            assert spark1.voices["v-new"]["clone_error"] is None
            spark1.no_clip = set()
            await tell(app, spark1.hello(session=False))            # ... fetched at the next occasion
            assert sorted(p.name for p in root.iterdir()) == ["v-new", "v-two"] and len(voice.calls) == 2
            assert not [p for p in root.iterdir() if p.name.startswith(".")]         # nothing half-written is left

    with caplog.at_level(logging.WARNING):
        asyncio.run(scenario())
    messages = [r.getMessage() for r in caplog.records]
    assert sum("voice library could not be synchronised" in m for m in messages) >= 1
    assert any("voice v-new could not be fetched" in m for m in messages)
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]          # no job died of it


def test_odd_answers_of_the_library_do_no_harm(tmp_path, caplog):
    spark1, voice = Spark1(), FakeVoice()
    spark1.add("v-one", samples=True)
    spark1.add("v-mute", transcript="")                             # no words: the model cannot clone from it
    spark1.add("v-far", audio_url="http://elsewhere/api/voices/v-far/audio")       # the token must not travel there
    spark1.add("v-html")
    spark1.clips["v-html"] = b"<html>not a clip</html>"

    async def scenario():
        async with service(spark1, tmp_path, voice) as app:
            await tell(app, spark1.hello(session=False))
            assert [p.name for p in (tmp_path / "voices").iterdir()] == ["v-one"] and voice.calls == []
            original = spark1.handle
            spark1.handle = lambda request: httpx.Response(200, json={"voices": "none"}) \
                if request.url.path == "/api/voices" else original(request)
            app.spark1 = spark1.client()
            await tell(app, spark1.changed())                       # not a list of voices: nothing is removed
            assert [p.name for p in (tmp_path / "voices").iterdir()] == ["v-one"] and voice.forgotten == []

    with caplog.at_level(logging.WARNING):
        asyncio.run(scenario())
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert [path for path, _ in spark1.asked("GET", r".*/audio")] == ["/api/voices/v-one/audio", "/api/voices/v-html/audio"]


def test_voices_are_not_mirrored_while_narration_is_off(tmp_path):
    spark1 = Spark1()
    spark1.add("v-one")

    async def scenario():
        async with service(spark1, tmp_path) as app:                # no voice worker
            await tell(app, spark1.hello(session=False), spark1.changed())

    asyncio.run(scenario())
    assert not spark1.asked("GET", "/api/voices.*") and not (tmp_path / "voices").exists()


# ---------------------------------------------------------------------------- narration per language and voice
def test_each_summary_is_spoken_in_the_selected_voice_german_first(tmp_path):
    spark1, voice = Spark1(), FakeVoice(delay=0.02)
    spark1.add("v-one", "ready", samples=True)
    spark1.selected = "v-one"

    async def scenario():
        async with service(spark1, tmp_path, voice) as app:
            await tell(app, spark1.hello(stopped=False))
            assert voice.calls == []
            await tell(app, {"type": "session", "event": "stopped", "session": spark1.session()})
            return narrations(app), dict(app.last)

    records, last = asyncio.run(scenario())
    spoken = {x: narration_text(spark1.versions[x]["title"], spark1.versions[x]["text"]) for x in ("de", "en")}
    assert voice.calls == [(spoken["de"], "de", "v-one"), (spoken["en"], "en", "v-one")]
    assert spark1.narrations == [("de", "v-one"), ("en", "v-one")]
    assert spark1.asked("POST", r"/api/sessions/.+/summary/audio") == \
        [(f"/api/sessions/{SID}/summary/audio", {"language": "de", "voice": "v-one"}),
         (f"/api/sessions/{SID}/summary/audio", {"language": "en", "voice": "v-one"})]
    assert sorted(spark1.statuses, key=lambda s: s["language"]) == \
        [{"language": "de", "voice": "v-one", "status": "rendering"}, {"language": "en", "voice": "v-one", "status": "rendering"}]
    assert [(r["language"], r["voice"], r["status"], r["model"]) for r in records] == \
        [("de", "v-one", "done", "fake-voice"), ("en", "v-one", "done", "fake-voice")]
    assert records[0]["audio_s"] > 0 and records[0]["words"] == len(spoken["de"].split()) and last["voice_s"] is not None


def test_no_narration_while_no_voice_is_selected(tmp_path):
    spark1, voice = Spark1(), FakeVoice()
    spark1.add("v-one", "ready", samples=True)

    async def scenario():
        async with service(spark1, tmp_path, voice) as app:
            await tell(app, spark1.hello(stopped=False))
            assert app.selected_voice is None
            await tell(app, {"type": "config", "config": {"voice": "v-one"}}, {"type": "config", "config": {"style": "ink"}})
            assert app.selected_voice == "v-one"                    # a config that does not mention the voice keeps it
            await tell(app, {"type": "config", "config": {"voice": "../v-one"}})
            assert app.selected_voice is None                       # not an id: treated as none
            await tell(app, {"type": "config", "config": {"voice": "v-one"}}, {"type": "config", "config": {"voice": ""}})
            assert app.selected_voice is None                       # the operator switched the narration off again
            await tell(app, {"type": "session", "event": "stopped", "session": spark1.session()})
            assert sorted(spark1.versions) == ["de", "en"]
            await tell(app, spark1.hello())                         # nor at the next connect
            return narrations(app)

    assert asyncio.run(scenario()) == [] and voice.calls == [] and spark1.narrations == [] and spark1.statuses == []


def test_operator_asks_for_a_narration_in_another_voice(tmp_path):
    spark1, voice = Spark1(), FakeVoice(delay=0.05)
    spark1.add("v-one", "ready", samples=True)
    spark1.add("v-two", "ready", samples=True)
    spark1.selected, spark1.versions = "v-one", {"en": VERSIONS["en"]}
    ask = {"type": "narration_request", "session_id": SID, "language": "en", "voice": "v-two"}

    async def scenario():
        async with service(spark1, tmp_path, voice) as app:
            await tell(app, ask, ask)                               # asked twice while it is being made: made once
            assert voice.calls == [(SPOKEN["en"], "en", "v-two")] and spark1.narrations == [("en", "v-two")]
            assert spark1.statuses == [{"language": "en", "voice": "v-two", "status": "rendering"}]
            assert (tmp_path / "voices" / "v-two" / "reference.wav").exists()      # fetched for it: there was no sync yet
            await tell(app, ask)                                    # asked again later: made again
            assert len(voice.calls) == 2 and spark1.narrations == [("en", "v-two")] * 2

            # what cannot be spoken is said so, not passed over in silence
            spark1.statuses.clear()
            await tell(app, {**ask, "language": "de"}, {**ask, "session_id": "20261202-999999"})
            assert spark1.statuses[:2] == [{"language": "de", "voice": "v-two", "status": "rendering"},
                                           {"language": "de", "voice": "v-two", "status": "failed",
                                            "detail": "there is no summary in 'de' to speak"}]
            assert len(voice.calls) == 2
            failed = narrations(app)[-1]
            assert (failed["language"], failed["voice"], failed["status"]) == ("de", "v-two", "failed")
            other = app.jobs.narration("20261202-999999", "en", "v-two")
            assert other["status"] == "failed" and "HTTP 404" in other["detail"]
            # ... and what is not a request at all is dropped
            before = len(spark1.requests)
            await tell(app, {**ask, "voice": "../../etc"}, {**ask, "language": "fr"}, {**ask, "session_id": "../x"},
                       {"type": "narration_request"})
            assert len(spark1.requests) == before and len(voice.calls) == 2

    asyncio.run(scenario())


def test_narration_that_fails_is_reported_to_the_operator(tmp_path):
    spark1 = Spark1()
    spark1.add("v-one", "ready", samples=True)
    spark1.selected, spark1.versions = "v-one", dict(VERSIONS)
    ask = {"type": "narration_request", "session_id": SID, "language": "de", "voice": "v-one"}

    async def scenario():
        async with service(spark1, tmp_path, FakeVoice(fail=True)) as app:
            await tell(app, ask)
            record = narrations(app)
        async with service(spark1, tmp_path / "off") as app:        # narration is not switched on at all
            await tell(app, {**ask, "language": "en"})
            return record, narrations(app)

    record, off = asyncio.run(scenario())
    assert [(r["status"], r["detail"], r["voice"]) for r in record] == [("failed", "simulated failure", "v-one")]
    assert spark1.statuses == [{"language": "de", "voice": "v-one", "status": "rendering"},
                               {"language": "de", "voice": "v-one", "status": "failed", "detail": "simulated failure"},
                               {"language": "en", "voice": "v-one", "status": "failed",
                                "detail": "narration is switched off on the story machine"}]
    assert off == [] and spark1.narrations == []


def test_narration_survives_a_status_that_is_not_accepted_and_records_what_it_could_not_deliver(tmp_path):
    spark1, voice = Spark1(), FakeVoice()
    spark1.add("v-one", "ready", samples=True)
    spark1.selected, spark1.versions = "v-one", dict(VERSIONS)
    original = spark1.handle

    def moody(request):                                             # this service does not know the status route
        if request.url.path.endswith("/audio/status"):
            return httpx.Response(405, json={"detail": "Method Not Allowed"})
        if request.url.path.endswith("/summary/audio") and request.url.params.get("language") == "en":
            raise httpx.ConnectError("gone", request=request)
        return original(request)

    async def scenario():
        spark1.handle = moody
        async with service(spark1, tmp_path, voice) as app:
            await tell(app, {"type": "narration_request", "session_id": SID, "language": "de", "voice": "v-one"},
                       {"type": "narration_request", "session_id": SID, "language": "en", "voice": "v-one"})
            first = narrations(app)
            spark1.handle = original
            app.spark1 = spark1.client()
            await tell(app, spark1.hello())                         # the connection is back: English is made up for
            return first, narrations(app)

    first, records = asyncio.run(scenario())
    assert [(r["language"], r["status"]) for r in first] == [("de", "done"), ("en", "undelivered")]
    assert [(r["language"], r["status"]) for r in records[2:]] == [("en", "done")]
    assert spark1.narrations == [("de", "v-one"), ("en", "v-one")] and len(voice.calls) == 3


def test_reconnect_catches_up_on_what_was_not_spoken_in_the_selected_voice(tmp_path):
    spark1, voice = Spark1(), FakeVoice()
    spark1.add("v-one", "ready", samples=True)
    spark1.add("v-two", "ready", samples=True)
    spark1.selected, spark1.versions = "v-one", dict(VERSIONS)
    spark1.narrations = [("de", "v-one"), ("en", "v-two"), ("und", "")]     # German is there; English in another voice only

    async def scenario():
        async with service(spark1, tmp_path, voice) as app:
            await tell(app, spark1.hello(stopped=False))            # the talk is still running: nothing to catch up
            assert voice.calls == []
            await tell(app, spark1.hello())
            assert voice.calls == [(SPOKEN["en"], "en", "v-one")] and spark1.narrations[-1] == ("en", "v-one")
            await tell(app, spark1.hello())                         # both are there now
            assert len(voice.calls) == 1
            # the other machine lost them: German was never made here and is; English was, and is not made twice
            spark1.narrations = []
            await tell(app, spark1.hello())
            assert voice.calls[1:] == [(SPOKEN["de"], "de", "v-one")]
            # the operator selects another voice: the next connect speaks both versions in it, German first
            spark1.selected = "v-two"
            await tell(app, spark1.hello())
            assert voice.calls[2:] == [(SPOKEN["de"], "de", "v-two"), (SPOKEN["en"], "en", "v-two")]
        # a narration that failed is not tried at every connect; a service that knows nothing of it tries
        broken = FakeVoice(fail=True)
        spark1.narrations = []
        async with service(spark1, tmp_path / "second", broken) as app:
            await tell(app, spark1.hello(), spark1.hello())
        assert [(language, v) for _, language, v in broken.calls] == [("de", "v-two"), ("en", "v-two")]

    asyncio.run(scenario())


def test_narration_records_from_before_the_voice_library_are_still_read(tmp_path):
    path = tmp_path / SID / "jobs.jsonl"
    path.parent.mkdir()
    path.write_text("\n".join(json.dumps(r) for r in (
        {"type": "summary", "session_id": SID, "language": "de", "status": "done", "title": "T"},
        {"type": "narration", "session_id": SID, "language": "de", "status": "done", "audio_s": 25.0},   # one voice, no id
        {"type": "narration", "session_id": SID, "status": "failed", "detail": "timeout"},               # older still
    )) + "\n", encoding="utf-8")
    jobs = JobLog(tmp_path)
    assert jobs.narration(SID, "de")["audio_s"] == 25.0 and jobs.narration(SID, "und")["detail"] == "timeout"
    assert jobs.narration(SID, "de", "v-one") is None and jobs.narration(SID, "en") is None
    assert jobs.summary(SID, "de")["title"] == "T"
    jobs.record({"type": "narration", "session_id": SID, "language": "de", "voice": "v-one", "status": "undelivered"})
    jobs.record({"type": "narration", "session_id": SID, "language": "de", "voice": "v-two", "status": "done"})
    jobs.record({"type": "narration", "session_id": SID, "language": "de", "voice": "v-one", "status": "done"})
    jobs.close()
    again = JobLog(tmp_path)                                        # a restart
    assert again.narration(SID, "de", "v-one")["status"] == "done" and again.narration(SID, "de", "v-two")["status"] == "done"
    assert again.narration(SID, "en", "v-one") is None and again.narration(SID, "de")["audio_s"] == 25.0
    assert again.narration("20261202-150000", "de", "v-one") is None
