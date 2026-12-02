"""Preflight checks: the demo.local parser, every status of the main checks with faked command output,
a faked engine and a faked heartbeat, the two routes, the two command lines.

No GPU, no network, no real nmcli: every command the checks would run is answered by `Commands`.
"""
import asyncio
import io
import json
import time
from types import SimpleNamespace

import httpx
import numpy as np
import pytest
import soundfile as sf
from fastapi.testclient import TestClient

from livestory import config as story_config
from livestory import preflight as story
from livestory.health import Heartbeat
from livestory.imaging import PNG_MAGIC, FakeImager
from livestory.lane import Lane
from livestory.llm import FakeLLM
from livestory.voice import placeholder_wav
from livetx import demoenv, preflight, telemetry
from livetx.config import load
from livetx.stage import MAX_PREFLIGHT_CHECKS, StageHealth

DEMO_LOCAL = """# Table-top demo settings of this machine.
ROLE=transcribe
SSID="spark demo"      # quoted, with a space
PSK=correct-horse-battery
export WIFI_DEV=wlan9
AP_ADDR=192.168.77.1/24
PEER_ADDR=192.168.77.2   # the story machine
AP_PROFILE='demo-ap'
CLIENT_PROFILE=demo-client
TOKEN=0123456789abcdef
BAND=a

not a setting
"""
ENV = {"ROLE": "transcribe", "SSID": "spark demo", "WIFI_DEV": "wlan9", "AP_ADDR": "192.168.77.1/24",
       "PEER_ADDR": "192.168.77.2", "AP_PROFILE": "demo-ap", "CLIENT_PROFILE": "demo-client"}

PEER_MAC, LAPTOP_MAC = "aa:bb:cc:00:00:02", "aa:bb:cc:00:00:03"
IW_AP = "Interface wlan9\n\tifindex 7\n\taddr aa:bb:cc:00:00:01\n\tssid spark demo\n\ttype AP\n\tchannel 36 (5180 MHz)\n"
IW_CLIENT = "Interface wlan9\n\tifindex 7\n\tssid home net\n\ttype managed\n"
IW_IDLE = "Interface wlan9\n\tifindex 7\n\ttype managed\n"
ADDR_AP = "7: wlan9    inet 192.168.77.1/24 brd 192.168.77.255 scope global noprefixroute wlan9\\ valid_lft forever\n"
ADDR_PEER = "7: wlan9    inet 192.168.77.2/24 brd 192.168.77.255 scope global dynamic wlan9\\ valid_lft 600sec\n"
STATIONS = f"Station {PEER_MAC} (on wlan9)\n\tinactive time:\t25 ms\nStation {LAPTOP_MAC} (on wlan9)\n\tinactive time:\t40 ms\n"
NEIGH = f"192.168.77.2 lladdr {PEER_MAC} REACHABLE\n192.168.77.23 lladdr {LAPTOP_MAC} STALE\n192.168.77.9  FAILED\n"
LINK = "Connected to aa:bb:cc:00:00:01 (on wlan9)\n\tSSID: spark demo\n\tfreq: 5180\n\tsignal: -41 dBm\n"


def unit(load_state="loaded", active="active", enabled="enabled", running_s=300.0) -> str:
    since = int((time.monotonic() - running_s) * 1e6) if active == "active" else 0
    return f"LoadState={load_state}\nActiveState={active}\nUnitFileState={enabled}\nActiveEnterTimestampMonotonic={since}\n"


class Commands:
    """Stands in for preflight.run: a command is answered by the longest known beginning of its line.
    An answer is the output (exit code 0), an (exit code, output) pair, or an exception to raise."""

    def __init__(self, **answers):
        self.answers = {
            "iw dev wlan9 info": IW_AP, "iw dev wlan9 link": LINK, "iw dev wlan9 station dump": STATIONS,
            "ip -4 -o addr show dev wlan9": ADDR_AP, "ip neigh show dev wlan9": NEIGH, "ping": "",
            "nmcli -t -f connection.autoconnect connection show": "connection.autoconnect:yes\n",
            "systemctl --user show": unit(), "loginctl show-user": "Linger=yes\n"}
        self.calls: list[str] = []
        self.set(**answers)

    def set(self, **answers):
        """New answers; one for a shorter beginning replaces those for longer ones (set(nmcli=...) is for every nmcli)."""
        for key, value in answers.items():
            key = key.replace("_", " ")
            self.answers = {k: v for k, v in self.answers.items() if not k.startswith(key)}
            self.answers[key] = value

    def __call__(self, cmd, timeout=2.0):
        line = " ".join(cmd)
        self.calls.append(line)
        known = [k for k in self.answers if line.startswith(k)]
        if not known:
            return 1, f"unexpected command: {line}"
        answer = self.answers[max(known, key=len)]
        if isinstance(answer, Exception):
            raise answer
        return answer if isinstance(answer, tuple) else (0, answer)


@pytest.fixture
def system(monkeypatch):
    """A machine in the proper state: access point up, both others joined, unit running, plenty of room."""
    commands = Commands()
    monkeypatch.setattr(preflight, "run", commands)
    monkeypatch.setattr(demoenv, "load", lambda path: dict(ENV))
    monkeypatch.setattr(preflight, "own_cgroup", lambda: "0::/user.slice/user-1000.slice/user@1000.service/app.slice/livetx.service\n")
    monkeypatch.setattr(telemetry, "read_disk_gb", lambda path: (500.0, 3600.0))
    monkeypatch.setattr(telemetry, "read_thermal_zones", lambda *a: {"thermal_zone0": 48.0, "thermal_zone1": 52.5})
    monkeypatch.setattr(telemetry, "read_meminfo", lambda *a: (121.6, 60.0))
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    monkeypatch.setenv("TRANSFORMERS_OFFLINE", "1")
    return commands


def cfg_stub(tmp_path):
    return SimpleNamespace(path=lambda p: tmp_path / p, storage=SimpleNamespace(data_dir="data"))


def by_key(checks) -> dict:
    return {c["key"]: c for c in checks}


def status(checks, key) -> str:
    return by_key(checks)[key]["status"]


# ----------------------------------------------------------------------- config/demo.local
def test_demo_local_gives_the_known_keys_and_never_the_secrets(tmp_path):
    assert demoenv.parse(DEMO_LOCAL) == ENV
    assert "PSK" not in demoenv.parse(DEMO_LOCAL) and "TOKEN" not in demoenv.parse(DEMO_LOCAL)
    (tmp_path / "demo.local").write_text(DEMO_LOCAL)
    assert demoenv.load(tmp_path / "demo.local") == ENV and demoenv.load(tmp_path / "missing") is None
    assert demoenv.address("192.168.77.1/24") == "192.168.77.1" and demoenv.address(None) == ""
    assert demoenv.parse("SSID=first\nSSID=second\nWIFI_DEV=\n") == {"SSID": "second", "WIFI_DEV": ""}


def test_the_password_never_reaches_a_report(tmp_path, monkeypatch):
    monkeypatch.setattr(preflight, "run", Commands())  # the real loader, on a file that holds a password
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "demo.local").write_text(DEMO_LOCAL)
    rep = preflight.report("transcribe", preflight.local_checks(cfg_stub(tmp_path)))
    assert status(rep["checks"], "wifi") == "ok" and "spark demo" in by_key(rep["checks"])["wifi"]["detail"]
    text = json.dumps(rep) + preflight.render([rep])
    assert "correct-horse" not in text and "0123456789abcdef" not in text and "PSK" not in text


# ----------------------------------------------------------------------- the report and its helpers
def test_a_report_counts_its_checks():
    rep = preflight.report("story", [preflight.check("a", "A", "ok", "fine", "not shown"),
                                     preflight.check("b", "B", "warn", "hm", "do this"),
                                     preflight.check("c", "C", "fail", "bad")])
    assert rep["summary"] == {"ok": 1, "warn": 1, "fail": 1} and rep["ready"] is False and rep["role"] == "story"
    assert rep["host"] and rep["wall"][:4].isdigit() and [c["hint"] for c in rep["checks"]] == [None, "do this", None]
    assert set(rep["checks"][0]) == {"key", "title", "status", "detail", "hint"}
    assert preflight.report("story", rep["checks"][:2])["ready"] is True
    assert preflight.worst(["ok", "fail", "warn"]) == "fail" and preflight.worst([]) == "ok"
    assert (preflight.span(45), preflight.span(600), preflight.span(7800)) == ("45 s", "10 min", "2 h 10 min")


def test_a_check_that_raises_becomes_a_fail_line_and_the_others_still_run():
    def broken():
        raise RuntimeError("no bus")

    found = preflight.collect([("a", "A", lambda: preflight.check("a", "A", "ok", "fine")), ("b", "B", broken),
                               ("c", "C", lambda: None), ("d", "D", lambda: [preflight.check("d", "D", "warn", "hm")])])
    assert [(c["key"], c["status"]) for c in found] == [("a", "ok"), ("b", "fail"), ("d", "warn")]
    assert "RuntimeError: no bus" in found[1]["detail"] and found[1]["title"] == "B"


def test_run_survives_a_missing_command_and_a_slow_one():
    assert preflight.run(["no-such-command-for-preflight"])[0] == 127
    code, out = preflight.run(["sleep", "2"], timeout=0.1)
    assert code == 124 and "no answer" in out
    assert preflight.run(["true"]) == (0, "")


# ----------------------------------------------------------------------- transcription machine: local checks
def test_local_checks_of_a_machine_in_the_proper_state(tmp_path, system):
    checks = preflight.local_checks(cfg_stub(tmp_path), serving=True)
    assert [c["key"] for c in checks] == ["wifi", "wifi_boot", "peer", "laptop", "unit", "linger", "offline", "disk", "thermal"]
    assert all(c["status"] == "ok" and c["hint"] is None for c in checks), checks
    found = by_key(checks)
    assert 'access point "spark demo" on wlan9, address 192.168.77.1' == found["wifi"]["detail"]
    assert "armed" in found["wifi_boot"]["detail"] and "2 stations joined" in found["peer"]["detail"]
    assert "1 device besides Spark 2" in found["laptop"]["detail"] and "for 5 min" in found["unit"]["detail"]
    assert "nmcli -t -f connection.autoconnect connection show demo-ap" in system.calls
    assert "offline" not in by_key(preflight.local_checks(cfg_stub(tmp_path)))       # only the service's own process counts


def test_wifi_mode(tmp_path, system):
    cfg = cfg_stub(tmp_path)
    system.set(iw_dev_wlan9_info=IW_CLIENT, **{"ip -4 -o addr": "7: wlan9    inet 192.0.2.7/24 brd 192.0.2.255\n"})
    home = by_key(preflight.local_checks(cfg))
    assert home["wifi"]["status"] == "warn" and 'joined "home net" as a client' in home["wifi"]["detail"]
    assert home["wifi"]["hint"] == "home mode: run scripts/demo.sh arm before packing"
    assert "peer" not in home and "laptop" not in home             # nobody joins us while we are a client
    system.set(iw_dev_wlan9_info=IW_IDLE)
    assert status(preflight.local_checks(cfg), "wifi") == "fail"
    system.set(iw_dev_wlan9_info=(1, "command failed: No such device (-19)"))
    assert status(preflight.local_checks(cfg), "wifi") == "fail"
    system.set(iw_dev_wlan9_info=IW_AP)                             # access point, but the address is the old one
    wrong = by_key(preflight.local_checks(cfg))["wifi"]
    assert wrong["status"] == "fail" and "192.0.2.7, not 192.168.77.1" in wrong["detail"]
    system.set(iw_dev_wlan9_info=IW_AP.replace("spark demo", "other"), **{"ip -4 -o addr": ADDR_AP})
    assert status(preflight.local_checks(cfg), "wifi") == "warn"


def test_without_demo_local_the_network_is_a_warning_and_the_rest_still_runs(tmp_path, system, monkeypatch):
    monkeypatch.setattr(demoenv, "load", lambda path: None)
    checks = preflight.local_checks(cfg_stub(tmp_path), serving=True)
    assert [c["key"] for c in checks] == ["network", "unit", "linger", "offline", "disk", "thermal"]
    assert checks[0]["status"] == "warn"
    assert checks[0]["detail"] == "demo network not set up on this machine (no config/demo.local)"
    assert not any(line.startswith(("iw", "nmcli", "ping")) for line in system.calls)


def test_access_point_at_power_on(tmp_path, system):
    cfg = cfg_stub(tmp_path)
    system.set(nmcli="connection.autoconnect:no\n")
    unarmed = by_key(preflight.local_checks(cfg))["wifi_boot"]
    assert unarmed["status"] == "warn" and "not armed" in unarmed["detail"] and "demo.sh arm" in unarmed["hint"]
    system.set(nmcli=(10, "Error: demo-ap - no such connection profile."))
    missing = by_key(preflight.local_checks(cfg))["wifi_boot"]
    assert missing["status"] == "fail" and 'no Wi-Fi profile "demo-ap"' in missing["detail"]


def test_who_has_joined(tmp_path, system):
    cfg = cfg_stub(tmp_path)
    system.set(ping=(1, "1 packets transmitted, 0 received"))       # does not answer a ping, but it is a station of ours
    quiet = by_key(preflight.local_checks(cfg))
    assert quiet["peer"]["status"] == "ok" and "has joined" in quiet["peer"]["detail"] and quiet["laptop"]["status"] == "ok"
    system.set(**{"iw dev wlan9 station dump": f"Station {LAPTOP_MAC} (on wlan9)\n", "ip neigh": "192.168.77.2  FAILED\n"})
    gone = by_key(preflight.local_checks(cfg))
    assert gone["peer"]["status"] == "fail" and "192.168.77.2 does not answer (1 station joined)" == gone["peer"]["detail"]
    assert "powered on" in gone["peer"]["hint"] and gone["laptop"]["status"] == "ok"
    system.set(ping="", **{"iw dev wlan9 station dump": f"Station {PEER_MAC} (on wlan9)\n", "ip neigh": NEIGH})
    alone = by_key(preflight.local_checks(cfg))
    assert alone["peer"]["status"] == "ok" and alone["laptop"]["status"] == "warn" and "spark demo" in alone["laptop"]["hint"]
    system.set(**{"iw dev wlan9 station dump": (1, "command failed: Operation not permitted (-1)")})
    unknown = by_key(preflight.local_checks(cfg))
    assert unknown["peer"]["status"] == "ok" and unknown["laptop"]["status"] == "warn"


def test_service_unit(tmp_path, system, monkeypatch):
    cfg = cfg_stub(tmp_path)

    def look(serving):
        return by_key(preflight.local_checks(cfg, serving=serving))["unit"]

    assert look(True)["status"] == "ok" and look(False)["status"] == "ok"
    system.set(systemctl=unit(enabled="disabled"))
    assert look(True)["status"] == "warn" and "power-on" in look(True)["hint"]
    system.set(systemctl=unit("not-found", "inactive", ""))
    by_hand = look(True)
    assert by_hand["status"] == "warn" and "started by hand" in by_hand["detail"]
    assert "will not come back after a reboot" in by_hand["hint"]
    assert look(False)["status"] == "fail" and "not installed" in look(False)["detail"]
    system.set(systemctl=unit(active="failed"))
    assert look(True)["status"] == "warn" and look(False)["status"] == "fail" and look(False)["hint"] == "scripts/demo.sh up"
    assert "failed" in look(False)["detail"]
    system.set(systemctl=unit())
    monkeypatch.setattr(preflight, "own_cgroup", lambda: "0::/user.slice/user-1000.slice/session-4.scope\n")
    other = look(True)                                  # the unit runs, but we are a second instance from a shell
    assert other["status"] == "warn" and "this instance was started by hand" in other["detail"]
    assert look(False)["status"] == "ok"
    system.set(systemctl=(1, "Failed to connect to bus: No medium found"))
    assert look(False)["status"] == "fail" and "Failed to connect to bus" in look(False)["detail"]


def test_lingering_offline_mode_disk_and_temperature(tmp_path, system, monkeypatch):
    cfg = cfg_stub(tmp_path)

    def look():
        return by_key(preflight.local_checks(cfg, serving=True))

    system.set(loginctl="Linger=no\n")
    linger = look()["linger"]
    assert linger["status"] == "fail" and linger["hint"] == "services will not start at power-on; run sudo scripts/demo_root_setup.sh"
    monkeypatch.delenv("HF_HUB_OFFLINE")
    offline = look()["offline"]
    assert offline["status"] == "warn" and "HF_HUB_OFFLINE" in offline["detail"] and "TRANSFORMERS" not in offline["detail"]
    for free, expected in ((4.9, "fail"), (19.9, "warn"), (20.0, "ok")):
        monkeypatch.setattr(telemetry, "read_disk_gb", lambda path, free=free: (free, 100.0))
        assert look()["disk"]["status"] == expected
    monkeypatch.setattr(telemetry, "read_disk_gb", lambda path: (None, None))
    assert look()["disk"]["status"] == "fail"
    for hottest, expected in ((84.9, "ok"), (85.0, "warn"), (95.0, "fail")):
        monkeypatch.setattr(telemetry, "read_thermal_zones", lambda *a, hottest=hottest: {"thermal_zone0": 40.0, "z": hottest})
        assert look()["thermal"]["status"] == expected
    monkeypatch.setattr(telemetry, "read_thermal_zones", lambda *a: {})
    assert look()["thermal"]["status"] == "warn"


def test_a_command_that_blows_up_costs_one_line(tmp_path, system):
    system.set(loginctl=OSError("fork failed"), iw_dev_wlan9_info=RuntimeError("boom"))
    checks = preflight.local_checks(cfg_stub(tmp_path), serving=True)
    found = by_key(checks)
    assert found["linger"]["status"] == "fail" and "OSError: fork failed" in found["linger"]["detail"]
    assert found["network"]["status"] == "fail" and "RuntimeError: boom" in found["network"]["detail"]
    assert [found[k]["status"] for k in ("unit", "offline", "disk", "thermal")] == ["ok"] * 4


# ----------------------------------------------------------------------- transcription machine: the service
VOICE = {"id": "anna", "name": "Anna", "status": "ready", "clone_error": None,
         "samples": {"de": "/api/voices/anna/sample?language=de&v=1", "en": "/api/voices/anna/sample?language=en&v=1"}}
BEAT = {"state": "idle", "queue": 0, "workers": {"llm": "ok", "image": "ok", "voice": "ok"}, "version": "0.1.0",
        "telemetry": {"zone_max_c": 61.0, "mem_available_gb": 48.9}}


class FakeEngine:
    """What service_checks looks at, in the proper state; a test changes single values."""

    def __init__(self):
        self.cfg = SimpleNamespace(server=SimpleNamespace(host="0.0.0.0", port=8080), stage=SimpleNamespace(token="s3cret-token"),
                                   audio=SimpleNamespace(source="alsa"))
        self.config = {"voice": "anna", "speakers": ["Anna", "Ben"]}
        self.voices = SimpleNamespace(get=lambda voice_id: dict(VOICE) if voice_id == "anna" else None)
        self.programme = SimpleNamespace(name="Tech day", talks=[1, 2, 3])
        self.s = {"session": None, "running": False, "t": None, "ready": True, "error": None, "config": self.config,
                  "device": {"status": "ok", "description": "hw:CARD=Rx,DEV=0 (48000 Hz, 2 ch, S24_3LE)", "channels": 2,
                             "overruns": 0, "reconnects": 0},
                  "alarms": {"silence": [False, False], "clip": [False, False], "mono": False},
                  "models": {"streaming": "nemotron", "final": "canary-1b-v2", "final_configured": "canary-1b-v2",
                             "final_error": None, "load_s": 31.0}}

    def state(self):
        return self.s


def beating(body=BEAT, age_s=0.0) -> StageHealth:
    health = StageHealth()
    health.update(body, "2026-11-23T18:00:00+01:00")
    health._at -= age_s
    return health


def test_service_checks_of_a_service_in_the_proper_state():
    checks = preflight.service_checks(FakeEngine(), beating())
    assert [c["key"] for c in checks] == ["listen", "model_streaming", "model_final", "audio_device", "audio_levels",
                                          "story_heartbeat", "story_workers", "story_machine", "voice", "programme", "session"]
    assert all(c["status"] == "ok" for c in checks), [c for c in checks if c["status"] != "ok"]
    found = by_key(checks)
    assert found["audio_device"]["title"] == "Receiver" and "s3cret-token" not in json.dumps(checks)
    assert found["audio_levels"]["detail"] == "Anna: signal, Ben: signal"
    assert "Anna: ready, both test sentences" in found["voice"]["detail"] and "3 talk(s)" in found["programme"]["detail"]
    assert "language model: ok, pictures: ok, voice: ok" == found["story_workers"]["detail"]


def test_listening_and_models():
    engine = FakeEngine()
    engine.cfg.server.host = "127.0.0.1"
    local = by_key(preflight.service_checks(engine, beating()))["listen"]
    assert local["status"] == "fail" and "only reachable on this machine" in local["detail"]
    engine.cfg.server.host, engine.cfg.stage.token = "0.0.0.0", ""
    assert status(preflight.service_checks(engine, beating()), "listen") == "fail"
    engine.s.update(ready=False)
    engine.s["models"].update(final=None)
    loading = by_key(preflight.service_checks(engine, beating()))
    assert loading["model_streaming"]["status"] == "warn" and loading["model_final"]["status"] == "warn"
    assert "still loading" in loading["model_final"]["detail"]
    engine.s.update(error="CUDA out of memory")
    engine.s["models"].update(final_error="checkpoint not found")
    broken = by_key(preflight.service_checks(engine, beating()))
    assert broken["model_streaming"]["status"] == "fail" and "CUDA out of memory" in broken["model_streaming"]["detail"]
    assert broken["model_final"]["status"] == "fail" and "checkpoint not found" in broken["model_final"]["detail"]
    engine.s["models"].update(final_error=None, final_configured=None)
    assert status(preflight.service_checks(engine, beating()), "model_final") == "warn"


def test_receiver_and_microphones():
    engine = FakeEngine()
    engine.s["device"]["status"] = "disconnected"
    gone = by_key(preflight.service_checks(engine, beating()))
    assert gone["audio_device"]["status"] == "fail" and "plug in the DJI receiver" in gone["audio_device"]["hint"]
    assert "audio_levels" not in gone
    engine.s["device"].update(status="ok", overruns=3)
    engine.s["alarms"].update(silence=[False, True], mono=True)
    found = by_key(preflight.service_checks(engine, beating()))
    assert found["audio_device"]["status"] == "fail" and "mono" in found["audio_device"]["detail"]
    assert "3 overrun(s)" in found["audio_device"]["detail"] and "stereo" in found["audio_device"]["hint"]
    assert found["audio_levels"]["status"] == "warn" and found["audio_levels"]["detail"] == "Anna: signal, Ben: no signal"
    assert "transmitter off or muted?" in found["audio_levels"]["hint"]
    engine.s["alarms"].update(mono=False)
    assert status(preflight.service_checks(engine, beating()), "audio_device") == "warn"       # the overruns
    engine.s["device"].update(overruns=0, channels=1)
    assert status(preflight.service_checks(engine, beating()), "audio_device") == "warn"
    engine.s["device"].update(channels=2)
    engine.cfg.audio.source = "file"
    replay = by_key(preflight.service_checks(engine, beating()))
    assert replay["audio_device"]["status"] == "warn" and "replaying a file" in replay["audio_device"]["detail"]


def test_story_machine_seen_through_its_heartbeat():
    engine = FakeEngine()
    never = by_key(preflight.service_checks(engine, StageHealth()))
    assert never["story_heartbeat"]["status"] == "fail" and "story_workers" not in never and "story_machine" not in never
    assert never["story_heartbeat"]["hint"] == "Spark 2 not connected: is it powered on and on the network?"
    stale = by_key(preflight.service_checks(engine, beating(age_s=16)))
    assert stale["story_heartbeat"]["status"] == "fail" and "16 s ago" in stale["story_heartbeat"]["detail"]
    assert "story_workers" not in stale
    assert status(preflight.service_checks(engine, beating(age_s=14)), "story_heartbeat") == "ok"

    def look(**changes):
        return by_key(preflight.service_checks(engine, beating({**BEAT, **changes})))

    loading = look(state="starting", detail="image loading", workers={"llm": "ok", "image": "loading", "voice": "ok"})
    assert loading["story_heartbeat"]["status"] == "warn" and loading["story_workers"]["status"] == "warn"
    assert "pictures: loading" in loading["story_workers"]["detail"]
    down = look(state="error", detail="llm down", workers={"llm": "down", "image": "loading", "voice": "ok"})
    assert down["story_heartbeat"]["status"] == "fail" and down["story_workers"]["status"] == "fail"
    assert "language model: down" in down["story_workers"]["detail"]
    silent = look(workers={"llm": "ok", "image": "ok"})                     # narration is switched off over there
    assert silent["story_workers"]["status"] == "warn" and "voice: switched off" in silent["story_workers"]["detail"]
    assert look(workers={"image": "ok", "voice": "ok"})["story_workers"]["status"] == "fail"
    assert look(telemetry={"zone_max_c": 86.0, "mem_available_gb": 48.9})["story_machine"]["status"] == "warn"
    assert look(telemetry={"zone_max_c": 96.0, "mem_available_gb": 48.9})["story_machine"]["status"] == "fail"
    tight = look(telemetry={"zone_max_c": 60.0, "mem_available_gb": 7.5})["story_machine"]
    assert tight["status"] == "warn" and "7.5 GB memory available" in tight["detail"]
    assert look(telemetry={})["story_machine"]["status"] == "ok"


def test_voice_programme_and_session():
    engine = FakeEngine()
    engine.config["voice"] = ""
    none = by_key(preflight.service_checks(engine, beating()))["voice"]
    assert none["status"] == "warn" and none["detail"] == "no narration voice selected"
    engine.config["voice"] = "anna"
    engine.voices = SimpleNamespace(get=lambda voice_id: {**VOICE, "samples": {"de": VOICE["samples"]["de"], "en": None}})
    partly = by_key(preflight.service_checks(engine, beating()))["voice"]
    assert partly["status"] == "warn" and "test sentence missing in en" in partly["detail"]
    engine.voices = SimpleNamespace(get=lambda voice_id: None)
    assert status(preflight.service_checks(engine, beating()), "voice") == "warn"
    engine.programme = None
    missing = by_key(preflight.service_checks(engine, beating()))["programme"]
    assert missing["status"] == "warn" and missing["hint"].startswith("config/event.toml missing")
    engine.s.update(running=True, t=754.0, session={"id": "x", "title": "Post-quantum cryptography"})
    running = by_key(preflight.service_checks(engine, beating()))["session"]
    assert running["status"] == "warn" and '"Post-quantum cryptography" has been running for 12 min' == running["detail"]


def test_a_broken_engine_costs_single_lines():
    engine = FakeEngine()
    engine.voices, engine.programme = None, SimpleNamespace(name="x")       # .get and .talks are missing
    found = by_key(preflight.service_checks(engine, beating()))
    assert found["voice"]["status"] == "fail" and found["programme"]["status"] == "fail"
    assert "AttributeError" in found["voice"]["detail"] and found["session"]["status"] == "ok"


# ----------------------------------------------------------------------- the routes
@pytest.fixture
def app(tmp_path, system):
    """The whole app around an engine that is never started (no models, no threads)."""
    from livetx.engine import Engine
    from livetx.server import create_app
    sf.write(tmp_path / "silence.wav", np.zeros((1600, 2), dtype="float32"), 16000)
    cfg = load(overrides={"audio": {"source": "file", "file": str(tmp_path / "silence.wav"), "record": False},
                          "storage": {"data_dir": str(tmp_path / "data")}, "stage": {"token": "tok"},
                          "server": {"host": "127.0.0.1"}, "event": {"programme": str(tmp_path / "no-event.toml")}})
    engine = Engine(cfg)
    client = TestClient(create_app(engine))                # not entered: the lifespan does not run
    client.engine = engine
    yield client
    engine.source.close()
    engine.store.close()


def fresh(client) -> dict:
    client.app.state.preflight_last["body"] = None         # do not wait for the 2 s the answer is reused
    r = client.get("/api/preflight")
    assert r.status_code == 200
    return r.json()


def story_report(n=3, **over) -> dict:
    checks = [{"key": f"k{i}", "title": f"Check {i}", "status": "ok", "detail": "fine", "hint": None} for i in range(n)]
    return {"role": "story", "host": "spark2", "wall": "2026-11-23T18:00:00+01:00", "checks": checks,
            "summary": {"ok": n, "warn": 0, "fail": 0}, "ready": True, **over}


def test_preflight_route_gives_both_reports(app):
    body = fresh(app)
    one = body["transcribe"]
    assert set(body) == {"transcribe", "story"} and body["story"] is None
    assert set(one) == {"role", "host", "wall", "checks", "summary", "ready"} and one["role"] == "transcribe"
    assert sum(one["summary"].values()) == len(one["checks"]) and one["ready"] is (one["summary"]["fail"] == 0)
    found = by_key(one["checks"])
    assert [c["key"] for c in one["checks"]] == [k for k in preflight.ORDER if k in found]       # in the order of the page
    assert found["wifi"]["status"] == "ok" and found["story_heartbeat"]["status"] == "fail"
    assert found["listen"]["status"] == "fail"                       # the test app is configured for localhost
    assert found["model_streaming"]["status"] == "warn" and found["programme"]["status"] == "warn"
    assert found["audio_device"]["status"] == "warn" and found["session"]["status"] == "ok"

    beat = {**BEAT, "preflight": story_report(warn_me="dropped")}
    assert app.post("/api/stage/status", json=beat).status_code == 403
    sent = app.post("/api/stage/status", json=beat, headers={"X-Stage-Token": "tok"})
    assert sent.status_code == 200 and "preflight" not in sent.json()          # the broadcast event stays small
    assert "preflight" not in app.get("/api/stage/status").json()
    body = fresh(app)
    assert status(body["transcribe"]["checks"], "story_heartbeat") == "ok"
    assert body["story"] == story_report() and "warn_me" not in body["story"]

    app.app.state.health._at -= 20                                    # the story machine fell silent
    body = fresh(app)
    assert body["story"] is None and status(body["transcribe"]["checks"], "story_heartbeat") == "fail"


def test_the_story_report_is_cleaned_and_capped(app):
    report = story_report(60)
    report["checks"][0].update(status="fail", detail="x" * 1000, hint="  do this  ", extra="dropped")
    report["checks"][1].update(status="exploded")                    # not a status: left out
    report["checks"][2] = "not a check"
    report["checks"][3].update(status="warn", title="", detail=None)       # no title: left out
    report["checks"][4].update(status="warn", detail=None, hint=17)
    report.update(host="h" * 200, summary={"ok": 999}, ready=True)
    app.post("/api/stage/status", json={**BEAT, "preflight": report}, headers={"X-Stage-Token": "tok"})
    story = fresh(app)["story"]
    assert len(story["checks"]) == MAX_PREFLIGHT_CHECKS == 40
    assert story["checks"][0] == {"key": "k0", "title": "Check 0", "status": "fail", "detail": "x" * 300, "hint": "do this"}
    assert story["checks"][1] == {"key": "k4", "title": "Check 4", "status": "warn", "detail": "", "hint": "17"}
    assert story["summary"] == {"ok": 38, "warn": 1, "fail": 1} and story["ready"] is False and len(story["host"]) == 80
    for junk in ("a string", {"checks": "no list"}, None, [1, 2]):
        app.post("/api/stage/status", json={**BEAT, "preflight": junk}, headers={"X-Stage-Token": "tok"})
        assert fresh(app)["story"] is None
    assert app.post("/api/stage/status", json=BEAT, headers={"X-Stage-Token": "tok"}).status_code == 200


def test_the_answer_is_reused_for_two_seconds(app, monkeypatch):
    runs = []
    monkeypatch.setattr(preflight, "full", lambda engine, health: runs.append(1) or {"transcribe": {}, "story": None})
    for _ in range(3):
        assert app.get("/api/preflight").json() == {"transcribe": {}, "story": None}
    assert len(runs) == 1
    app.app.state.preflight_last["at"] -= 2.1
    app.get("/api/preflight")
    assert len(runs) == 2


def test_token_check_route(app):
    assert app.get("/api/stage/token-check", headers={"X-Stage-Token": "tok"}).json() == {"ok": True}
    assert app.get("/api/stage/token-check").status_code == 403
    assert app.get("/api/stage/token-check", headers={"X-Stage-Token": "wrong"}).status_code == 403


def test_the_page_is_served_and_linked(app):
    page = app.get("/preflight")
    assert page.status_code == 200 and "/api/preflight" in page.text and 'href="/operator"' in page.text
    assert "http://" not in page.text and "https://" not in page.text          # nothing from outside
    assert 'href="/preflight"' in app.get("/operator").text


# ----------------------------------------------------------------------- command line of the transcription machine
def answering(body, code=200, seen=None) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(str(request.url))
        return httpx.Response(code, json=body)
    return httpx.MockTransport(handler)


def refusing() -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)
    return httpx.MockTransport(handler)


def api_body(*statuses, story=None) -> dict:
    checks = [preflight.check(f"k{i}", f"Check number {i}", s, f"detail {i}", f"hint {i}") for i, s in enumerate(statuses)]
    return {"transcribe": preflight.report("transcribe", checks), "story": story}


def test_command_line_prints_both_groups_and_exits_with_zero(system):
    out, seen = io.StringIO(), []
    story_rep = story_report(2)
    code = preflight.main(["--url", "http://spark1:8080/"], transport=answering(api_body("ok", "warn", story=story_rep), seen=seen), out=out)
    text = out.getvalue()
    assert code == 0 and seen == ["http://spark1:8080/api/preflight"] and "\033[" not in text
    lines = text.splitlines()
    assert lines[0].startswith("Spark 1 – transcription  (") and "Spark 2 – pictures, summaries, voices  (spark2 · 18:00:00)" in lines
    assert "  OK    Check number 0  detail 0" in lines and "  WARN  Check number 1  detail 1" in lines
    assert lines[lines.index("  WARN  Check number 1  detail 1") + 1].strip() == "-> hint 1"
    assert "hint 0" not in text and "  OK    Check 1  fine" in lines
    assert lines[-1] == "READY (1 warning)"


def test_command_line_exits_with_one_on_a_failed_check(system):
    out = io.StringIO()
    assert preflight.main(["--url", "http://x"], transport=answering(api_body("ok", "fail", "fail", "warn")), out=out) == 1
    text = out.getvalue()
    assert "  FAIL  Check number 1  detail 1" in text and "-> hint 2" in text
    assert "Spark 2 sends no checks of its own" in text and text.splitlines()[-1] == "NOT READY: 2 problems, 1 warning"
    failing_story = story_report(1)
    failing_story["checks"][0]["status"] = "fail"
    assert preflight.main(["--url", "http://x"], transport=answering(api_body("ok", story=failing_story)), out=io.StringIO()) == 1
    assert preflight.main(["--url", "http://x", "--deep"], transport=answering(api_body("ok")), out=io.StringIO()) == 0


def test_command_line_falls_back_to_the_local_checks(system):
    for transport, why in ((refusing(), "ConnectError"), (answering({"detail": "Not Found"}, 404), "older code"),
                           (answering({"something": "else"}), "unexpected answer")):
        out = io.StringIO()
        assert preflight.main(["--url", "http://127.0.0.1:8080"], transport=transport, out=out) == 1
        text = out.getvalue()
        assert "service does not answer on http://127.0.0.1:8080 (" in text and why in text and "-> scripts/demo.sh up" in text
        assert "OK    Wi-Fi network" in text and "Start at power-on" in text and "Spark 2: unknown" in text
        assert text.splitlines()[-1].startswith("NOT READY: 1 problem")


def test_command_line_json_and_colours(system):
    out = io.StringIO()
    assert preflight.main(["--json", "--url", "http://x"], transport=answering(api_body("ok", "warn")), out=out) == 0
    body = json.loads(out.getvalue())
    assert body["story"] is None and [c["status"] for c in body["transcribe"]["checks"]] == ["ok", "warn"]
    out = io.StringIO()
    assert preflight.main(["--json", "--url", "http://x"], transport=refusing(), out=out) == 1
    body = json.loads(out.getvalue())
    assert body["story"] is None and body["transcribe"]["checks"][0]["key"] == "service" and not body["transcribe"]["ready"]
    coloured = preflight.render([api_body("ok", "fail")["transcribe"]], colour=True)
    assert "\033[31mFAIL\033[0m" in coloured and "\033[32mOK  \033[0m" in coloured

    class Terminal(io.StringIO):
        def isatty(self):
            return True

    out = Terminal()
    preflight.main(["--url", "http://x"], transport=answering(api_body("ok")), out=out)
    assert "\033[1;32mREADY\033[0m" in out.getvalue()


# ----------------------------------------------------------------------- story machine
def story_cfg(tmp_path, voices=("anna",)) -> story_config.Config:
    cfg = story_config.Config()
    cfg.spark1.url, cfg.spark1.token = "http://192.168.77.1:8080", "s3cret-stage-token"
    cfg.voice.enabled, cfg.voice.voices_dir = True, str(tmp_path / "voice_ref")
    cfg.storage.data_dir = str(tmp_path / "story")
    for voice in voices:
        folder = tmp_path / "voice_ref" / voice
        folder.mkdir(parents=True)
        (folder / "reference.wav").write_bytes(b"RIFF")
        (folder / "reference.txt").write_text("words")
    (tmp_path / "voice_ref" / "not-a-voice").mkdir(parents=True, exist_ok=True)       # no reference in it
    return cfg


def machines(**over):
    """Stands in for Spark 1 and the three workers. `over`: "host:port/path" -> (status, json) or an exception."""
    answers = {"192.168.77.1:8080/api/state": (200, {"ready": True}), "192.168.77.1:8080/api/stage/token-check": (200, {"ok": True}),
               "127.0.0.1:8081/health": (200, {"status": "ok"}), "127.0.0.1:8082/health": (200, {"status": "ok", "model": "flux"}),
               "127.0.0.1:8083/health": (200, {"status": "ok"}),
               "127.0.0.1:8081/v1/chat/completions": (200, {"choices": [{"message": {"content": '{"sentence": "The demo is ready."}'},
                                                                         "finish_reason": "stop"}]}),
               "127.0.0.1:8082/generate": (200, PNG_MAGIC + bytes(2048)), "127.0.0.1:8083/speak": (200, placeholder_wav(0.5)),
               **over}
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        answer = answers.get(f"{request.url.host}:{request.url.port}{request.url.path}", (404, {"detail": "Not Found"}))
        if isinstance(answer, Exception) or (isinstance(answer, type) and issubclass(answer, Exception)):
            raise answer("simulated", request=request)
        code, body = answer
        return httpx.Response(code, content=body) if isinstance(body, bytes) else httpx.Response(code, json=body)

    transport = httpx.MockTransport(handler)
    transport.seen = seen
    return transport


@pytest.fixture
def story_system(system):
    """The story machine in the proper state: joined to the demo network, four units running."""
    system.set(**{"ip -4 -o addr": ADDR_PEER})
    return system


def test_story_checks_of_a_machine_in_the_proper_state(tmp_path, story_system):
    transport = machines()
    checks = story.checks(story_cfg(tmp_path), transport=transport)
    assert [c["key"] for c in checks] == ["wifi", "wifi_boot", "spark1", "token", "units", "linger", "llm", "image",
                                          "voice_worker", "voices", "memory", "disk", "thermal"]
    assert all(c["status"] == "ok" for c in checks), [c for c in checks if c["status"] != "ok"]
    found = by_key(checks)
    assert found["wifi"]["detail"] == 'joined "spark demo", signal -41 dBm, address 192.168.77.2'
    assert "answers in" in found["spark1"]["detail"] and found["token"]["detail"] == "accepted by Spark 1"
    assert found["units"]["detail"].count("active") == 4 and "1 voice on this machine" == found["voices"]["detail"]
    token_check = next(r for r in transport.seen if r.url.path == "/api/stage/token-check")
    assert token_check.headers["X-Stage-Token"] == "s3cret-stage-token" and "s3cret" not in json.dumps(checks)
    assert "nmcli -t -f connection.autoconnect connection show demo-client" in story_system.calls
    assert not any(r.method != "GET" for r in transport.seen)       # nothing is posted anywhere
    rep = story.report(story_cfg(tmp_path / "again"), transport=machines())
    assert rep["role"] == "story" and rep["ready"] is True and rep["summary"]["ok"] == 13


def test_story_network(tmp_path, story_system):
    cfg = story_cfg(tmp_path)

    def wifi():
        return by_key(story.checks(cfg, transport=machines()))["wifi"]

    story_system.set(**{"iw dev wlan9 link": LINK.replace("spark demo", "home net")})
    away = wifi()
    assert away["status"] == "fail" and '"home net", not "spark demo"' in away["detail"] and "192.168.77.1" in away["detail"]
    assert away["hint"].startswith("is Spark 1 powered on? is its Wi-Fi network up?")
    story_system.set(**{"iw dev wlan9 link": "Not connected.\n"})
    assert wifi()["status"] == "fail" and "not in any network" in wifi()["detail"]
    cfg.spark1.url = "http://127.0.0.1:8080"                        # at home both services run on one machine
    assert wifi()["status"] == "warn"
    story_system.set(**{"iw dev wlan9 link": LINK.replace("spark demo", "home net")})
    assert wifi()["status"] == "warn" and "not the demo network" in wifi()["detail"]
    story_system.set(**{"iw dev wlan9 link": LINK, "ip -4 -o addr": ADDR_AP})
    assert wifi()["status"] == "fail" and "192.168.77.1, not 192.168.77.2" in wifi()["detail"]
    story_system.set(**{"iw dev wlan9 link": LINK.replace("-41", "-80"), "ip -4 -o addr": ADDR_PEER})
    assert wifi()["status"] == "warn" and "weak" in wifi()["detail"]
    story_system.set(nmcli="connection.autoconnect:no\n")
    assert status(story.checks(cfg, transport=machines()), "wifi_boot") == "warn"


def test_story_sees_the_transcription_machine(tmp_path, story_system):
    cfg = story_cfg(tmp_path)

    def look(**over):
        return by_key(story.checks(cfg, transport=machines(**over)))

    silent = look(**{"192.168.77.1:8080/api/state": httpx.ConnectError})
    assert silent["spark1"]["status"] == "fail" and "token" not in silent       # one problem, one line
    assert silent["spark1"]["hint"] == "is Spark 1 powered on? is its Wi-Fi network up?"
    assert look(**{"192.168.77.1:8080/api/state": httpx.ConnectTimeout})["spark1"]["status"] == "fail"
    assert look(**{"192.168.77.1:8080/api/state": (500, {})})["spark1"]["status"] == "fail"
    refused = look(**{"192.168.77.1:8080/api/stage/token-check": (403, {"detail": "missing or wrong X-Stage-Token"})})
    assert refused["token"]["status"] == "fail" and refused["token"]["hint"] == "tokens differ: run scripts/demo.sh setup on both"
    older = look(**{"192.168.77.1:8080/api/stage/token-check": (404, {"detail": "Not Found"})})
    assert older["token"]["status"] == "warn" and older["token"]["hint"] == "Spark 1 runs older code"
    cfg.spark1.token = ""
    assert look()["token"]["detail"] == "Spark 1 asks for none"


def test_story_units_and_workers(tmp_path, story_system):
    cfg = story_cfg(tmp_path)

    def look(serving=False, **over):
        return by_key(story.checks(cfg, serving=serving, transport=machines(**over)))

    loading = look(**{"127.0.0.1:8081/health": (503, {}), "127.0.0.1:8082/health": (200, {"status": "loading"})})
    assert loading["llm"]["status"] == "warn" and "its unit has been running for 5 min" in loading["llm"]["detail"]
    assert loading["image"]["status"] == "warn" and "still loading" in loading["image"]["detail"]
    starting = look(**{"127.0.0.1:8081/health": httpx.ConnectError})           # the port opens once the model is loaded
    assert starting["llm"]["status"] == "warn" and "no answer yet" in starting["llm"]["detail"]
    story_system.set(systemctl=unit(running_s=3600.0))
    down = look(**{"127.0.0.1:8081/health": httpx.ConnectError, "127.0.0.1:8082/health": (200, {"status": "error", "detail": "no CUDA"}),
                   "127.0.0.1:8083/health": (500, {})})
    assert down["llm"]["status"] == "fail" and "no answer (ConnectError)" in down["llm"]["detail"]
    assert "journalctl --user -u llm" in down["llm"]["hint"]
    assert down["image"]["status"] == "fail" and "error (no CUDA)" in down["image"]["detail"]
    assert down["voice_worker"]["status"] == "fail" and "HTTP 500" in down["voice_worker"]["detail"]

    story_system.set(**{"systemctl --user show image-worker": unit(active="failed"),
                        "systemctl --user show livestory": unit("not-found", "inactive", "")})
    stopped = look()["units"]
    assert stopped["status"] == "fail" and "image-worker: failed" in stopped["detail"] and "livestory: not installed" in stopped["detail"]
    assert "llm: active" in stopped["detail"] and "scripts/demo.sh up" in stopped["hint"]
    story_system.set(**{"systemctl --user show image-worker": unit()})
    by_hand = look(serving=True)["units"]                       # asked by the service itself: it runs, only not as a unit
    assert by_hand["status"] == "warn" and "livestory: not installed, started by hand" in by_hand["detail"]
    story_system.set(**{"systemctl --user show livestory": unit(enabled="disabled")})
    assert look()["units"]["status"] == "warn" and "not start at power-on" in look()["units"]["hint"]
    story_system.set(**{"systemctl --user show livestory": (1, "Failed to connect to bus")})
    assert look()["units"]["status"] == "fail" and "livestory: cannot be asked" in look()["units"]["detail"]
    story_system.set(loginctl="Linger=no\n")
    assert look()["linger"]["status"] == "fail"


def test_story_voices_memory_and_narration_switched_off(tmp_path, story_system, monkeypatch):
    cfg = story_cfg(tmp_path, voices=())
    found = by_key(story.checks(cfg, transport=machines()))
    assert found["voices"]["status"] == "warn" and "no voice in" in found["voices"]["detail"]
    monkeypatch.setattr(telemetry, "read_meminfo", lambda *a: (121.6, 7.9))
    assert status(story.checks(cfg, transport=machines()), "memory") == "warn"
    cfg.voice.enabled = False
    story_system.set(**{"systemctl --user show voice-worker": unit(active="inactive")})
    off = by_key(story.checks(cfg, transport=machines()))
    assert "voice_worker" not in off and off["voices"]["status"] == "warn" and "switched off" in off["voices"]["detail"]
    assert off["units"]["status"] == "warn" and "narration is switched off" in off["units"]["detail"]


def test_story_without_demo_local(tmp_path, story_system, monkeypatch):
    monkeypatch.setattr(demoenv, "load", lambda path: None)
    checks = story.checks(story_cfg(tmp_path), transport=machines())
    assert checks[0]["key"] == "network" and checks[0]["status"] == "warn" and "no config/demo.local" in checks[0]["detail"]
    assert all(c["status"] == "ok" for c in checks[1:])


def test_deep_checks_make_one_real_call_each(tmp_path, story_system):
    cfg = story_cfg(tmp_path)
    transport = machines()
    found = asyncio.run(story.deep_checks(cfg, transport))
    assert [(c["key"], c["status"]) for c in found] == [("deep_llm", "ok"), ("deep_image", "ok"), ("deep_voice", "ok")]
    assert "a sentence (4 words) in 0." in found[0]["detail"] and "a picture of 2 kB" in found[1]["detail"]
    assert "0.5 s of speech in the voice anna in " in found[2]["detail"]
    calls = [(r.method, r.url.port, r.url.path) for r in transport.seen]
    assert calls == [("POST", 8081, "/v1/chat/completions"), ("POST", 8082, "/generate"), ("POST", 8083, "/speak")]
    assert json.loads(transport.seen[2].content) == {"text": "Die Technik ist bereit.", "language": "de", "voice": "anna"}

    broken = asyncio.run(story.deep_checks(cfg, machines(**{"127.0.0.1:8082/generate": (500, {"detail": "out of memory"})})))
    assert [c["status"] for c in broken] == ["ok", "fail", "ok"] and "out of memory" in broken[1]["detail"]
    none = asyncio.run(story.deep_checks(story_cfg(tmp_path / "empty", voices=()), machines()))
    assert (none[2]["status"], none[2]["detail"]) == ("warn", "not tried: no voice is mirrored yet")


def test_story_command_line(tmp_path, story_system):
    cfg = story_cfg(tmp_path)
    out = io.StringIO()
    assert story.main([], cfg=cfg, transport=machines(), out=out) == 0
    lines = out.getvalue().splitlines()
    assert lines[0].startswith("Spark 2 – pictures, summaries, voices") and lines[-1] == "READY"
    assert sum(line.startswith("  OK  ") for line in lines) == 13 and "Real calls" not in out.getvalue()

    out = io.StringIO()
    code = story.main(["--json", "--deep"], cfg=cfg, transport=machines(**{"127.0.0.1:8083/speak": (503, {"detail": "loading"})}), out=out)
    rep = json.loads(out.getvalue())
    assert code == 1 and rep["role"] == "story" and rep["ready"] is False and len(rep["checks"]) == 16
    assert [c["status"] for c in rep["checks"][-3:]] == ["ok", "ok", "fail"]

    out = io.StringIO()
    transport = machines(**{"192.168.77.1:8080/api/stage/token-check": (403, {})})
    assert story.main([], cfg=cfg, transport=transport, out=out) == 1
    assert "  FAIL  Stage token" in out.getvalue() and "-> tokens differ: run scripts/demo.sh setup on both" in out.getvalue()
    assert out.getvalue().splitlines()[-1] == "NOT READY: 1 problem, 0 warnings"


# ----------------------------------------------------------------------- the report travels with the heartbeat
class Posts:
    """Stands in for the client of the transcription service: keeps the heartbeats."""

    def __init__(self):
        self.bodies: list[dict] = []

    async def post_stage_status(self, body):
        self.bodies.append(json.loads(json.dumps(body)))


class StubApp:
    def __init__(self):
        self.cfg = story_config.Config()
        self.lane, self.llm, self.imager, self.spark1 = Lane(), FakeLLM(), FakeImager(), Posts()
        self.last, self.hellos = {}, 1


def test_heartbeat_carries_the_report_without_waiting_for_it():
    async def scenario():
        runs = []

        def slow_checks():
            runs.append(time.monotonic())
            time.sleep(0.15)
            return story_report(2)

        app = StubApp()
        beat = Heartbeat(app, lambda: {}, slow_checks)
        t0 = time.monotonic()
        first = await beat.beat()
        assert "preflight" not in first and time.monotonic() - t0 < 0.1          # the checks run beside it
        await beat._report_task
        second = await beat.beat()
        assert second["preflight"] == story_report(2) and app.spark1.bodies[1]["preflight"]["host"] == "spark2"
        await beat.beat()
        assert len(runs) == 1                                                    # not again within 30 s
        beat._report_asked -= 31
        await beat.beat()
        await beat._report_task
        assert len(runs) == 2
        beat._report_at -= 121                                                   # too old to be worth sending
        assert "preflight" not in await beat.beat()

    asyncio.run(scenario())


def test_heartbeat_survives_checks_that_fail():
    async def scenario():
        def broken():
            raise RuntimeError("no systemd here")

        app = StubApp()
        beat = Heartbeat(app, lambda: {}, broken)
        await beat.beat()
        await beat._report_task
        body = await beat.beat()
        assert "preflight" not in body and body["state"] == "idle" and len(app.spark1.bodies) == 2
        plain = Heartbeat(app, lambda: {})                                       # none configured: none sent, none run
        assert "preflight" not in await plain.beat() and plain._report_task is None

    asyncio.run(scenario())
