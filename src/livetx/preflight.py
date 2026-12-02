"""Preflight: is this machine in the proper state for the table-top demo, and what to do if not.

A check is  {"key", "title", "status": "ok" | "warn" | "fail", "detail", "hint"}  and a report is
{"role", "host", "wall", "checks", "summary": {"ok", "warn", "fail"}, "ready"}  (docs/INTERFACE.md,
"Preflight"). The running service answers GET /api/preflight with its own report and the one the
story machine sends with its heartbeat; the page /preflight and this command line show both:

    python -m livetx.preflight [--url http://127.0.0.1:8080] [--json]      exit code 1 if a check fails

`local_checks` need no running service (network, systemd, disk), `service_checks` look at the engine.
Every command goes through `run()` (short timeout, one place to replace in tests), and a check that
raises becomes a `fail` line of its own: one check never breaks the report.

Standard library and httpx only at import time: the story service imports the helpers from here.
"""
from __future__ import annotations

import argparse
import json
import os
import pwd
import re
import socket
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterable

from . import demoenv, telemetry

STATUSES = ("ok", "warn", "fail")
CMD_TIMEOUT_S = 2.0
DISK_FAIL_GB, DISK_WARN_GB = 5.0, 20.0
ZONE_WARN_C, ZONE_FAIL_C = 85.0, 95.0
MEM_WARN_GB = 8.0
LOCALHOST = ("127.0.0.1", "localhost", "::1")
UNIT = "livetx"

# what the presenter is told to do; the commands are those of scripts/demo.sh
HINT_SETUP = "run scripts/demo.sh setup on this machine"
HINT_UP = "scripts/demo.sh up"
HINT_ARM = "home mode: run scripts/demo.sh arm before packing"
HINT_ROOT = "services will not start at power-on; run sudo scripts/demo_root_setup.sh"
NO_DEMO_ENV = "demo network not set up on this machine (no config/demo.local)"

# the order of the lines of the transcription machine: network, service, models, audio, story machine, event
ORDER = ("wifi", "wifi_boot", "peer", "laptop", "network", "unit", "linger", "listen", "offline",
         "model_streaming", "model_final", "audio_device", "audio_levels",
         "story_heartbeat", "story_workers", "story_machine", "voice", "programme", "session", "disk", "thermal")


# ------------------------------------------------------------------------------------ building blocks
def run(cmd: list[str], timeout: float = CMD_TIMEOUT_S) -> tuple[int, str]:
    """Run a read-only command: (exit code, its output). 127 if it is not installed, 124 on a timeout.
    Everything the checks ask the system goes through here."""
    env = {**os.environ, "LC_ALL": "C", "PATH": os.environ.get("PATH", "/usr/bin:/bin") + ":/usr/sbin:/sbin"}
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL, env=env)
    except FileNotFoundError:
        return 127, f"{cmd[0]}: not installed"
    except subprocess.TimeoutExpired:
        return 124, f"{cmd[0]}: no answer within {timeout:g} s"
    except OSError as e:
        return 126, f"{cmd[0]}: {e}"
    return p.returncode, p.stdout + (p.stderr if p.returncode else "")


def check(key: str, title: str, status: str, detail: str, hint: str | None = None) -> dict:
    return {"key": key, "title": title, "status": status, "detail": detail, "hint": hint if status != "ok" else None}


def collect(specs: Iterable[tuple[str, str, Callable[[], dict | list | None]]]) -> list[dict]:
    """Run (key, title, function) one after the other. A function returns a check, a list of checks
    or None; one that raises gives a `fail` line with the error."""
    out: list[dict] = []
    for key, title, fn in specs:
        try:
            found = fn()
        except Exception as e:
            found = check(key, title, "fail", f"the check itself failed: {type(e).__name__}: {e}"[:300])
        out += [found] if isinstance(found, dict) else list(found or [])
    return out


def summary(checks: list[dict]) -> dict:
    return {s: sum(1 for c in checks if c.get("status") == s) for s in STATUSES}


def report(role: str, checks: list[dict]) -> dict:
    counts = summary(checks)
    return {"role": role, "host": socket.gethostname(), "wall": datetime.now().astimezone().isoformat(timespec="seconds"),
            "checks": checks, "summary": counts, "ready": counts["fail"] == 0}


def worst(statuses: Iterable[str]) -> str:
    return max(statuses, key=STATUSES.index, default="ok")


def span(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 120:
        return f"{seconds} s"
    if seconds < 7200:
        return f"{seconds // 60} min"
    return f"{seconds // 3600} h {seconds % 3600 // 60:02d} min"


# ------------------------------------------------------------------------------------ asking the system
def wifi_device(env: dict) -> str | None:
    """The Wi-Fi device of the demo: WIFI_DEV, else the first wireless device of this machine."""
    if env.get("WIFI_DEV"):
        return env["WIFI_DEV"]
    try:
        return next((p.name for p in sorted(Path("/sys/class/net").iterdir()) if (p / "wireless").exists()), None)
    except OSError:
        return None


def wifi_info(dev: str) -> dict:
    """`iw dev <dev> info`: {"type": "AP" | "managed" | ... | None, "ssid": the network it is in, or None}."""
    rc, out = run(["iw", "dev", dev, "info"])
    info: dict = {"type": None, "ssid": None}
    for line in out.splitlines() if rc == 0 else ():
        word, _, rest = line.strip().partition(" ")
        if word in ("type", "ssid") and rest.strip():
            info[word] = rest.strip()
    return info


def wifi_link(dev: str) -> dict:
    """`iw dev <dev> link` (a client's view): {"ssid": ... | None, "signal_dbm": ... | None}."""
    rc, out = run(["iw", "dev", dev, "link"])
    link: dict = {"ssid": None, "signal_dbm": None}
    for line in out.splitlines() if rc == 0 else ():
        word, _, rest = line.strip().partition(":")
        if word == "SSID":
            link["ssid"] = rest.strip() or None
        elif word == "signal":
            m = re.search(r"-?\d+", rest)
            link["signal_dbm"] = int(m.group()) if m else None
    return link


def addresses(dev: str) -> list[str]:
    """IPv4 addresses of a device (`ip -4 -o addr show dev <dev>`)."""
    rc, out = run(["ip", "-4", "-o", "addr", "show", "dev", dev])
    return re.findall(r"\binet (\d+\.\d+\.\d+\.\d+)", out) if rc == 0 else []


def stations(dev: str) -> list[str] | None:
    """MAC addresses of the stations that have joined our access point, or None if that cannot be asked."""
    rc, out = run(["iw", "dev", dev, "station", "dump"])
    return re.findall(r"^Station ([0-9a-fA-F:]{17})", out, flags=re.MULTILINE) if rc == 0 else None


def neighbours(dev: str) -> dict[str, tuple[str | None, str]]:
    """`ip neigh show dev <dev>`: address -> (MAC or None, state such as REACHABLE, STALE, FAILED)."""
    rc, out = run(["ip", "neigh", "show", "dev", dev])
    found: dict[str, tuple[str | None, str]] = {}
    for line in out.splitlines() if rc == 0 else ():
        parts = line.split()
        if len(parts) >= 2:
            mac = parts[parts.index("lladdr") + 1] if "lladdr" in parts[:-1] else None
            found[parts[0]] = (mac, parts[-1])
    return found


def ping(addr: str) -> bool:
    return run(["ping", "-c1", "-W1", addr])[0] == 0


def autoconnect(profile: str) -> bool | None:
    """Does NetworkManager bring this profile up by itself (at boot)? None if there is no such profile."""
    rc, out = run(["nmcli", "-t", "-f", "connection.autoconnect", "connection", "show", profile])
    if rc != 0:
        return None
    return out.strip().rpartition(":")[2] == "yes"


def unit_state(name: str) -> dict:
    """A systemd user unit: {"installed", "active", "state", "enabled", "running_s"}."""
    rc, out = run(["systemctl", "--user", "show", name, "-p", "LoadState", "-p", "ActiveState", "-p", "UnitFileState",
                   "-p", "ActiveEnterTimestampMonotonic"])
    if rc != 0:
        raise RuntimeError(f"systemctl --user: {out.strip()[:120] or rc}")
    d = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
    active = d.get("ActiveState") == "active"
    since = d.get("ActiveEnterTimestampMonotonic") or ""
    # microseconds on the monotonic clock, which is the one time.monotonic() reads
    running_s = max(0.0, time.monotonic() - int(since) / 1e6) if active and since.isdigit() and int(since) else None
    return {"installed": d.get("LoadState") == "loaded", "active": active, "state": d.get("ActiveState") or "unknown",
            "enabled": d.get("UnitFileState") in ("enabled", "enabled-runtime"), "running_s": running_s}


def own_cgroup() -> str:
    """The control group of this process; a service started by systemd carries its unit's name in it."""
    try:
        return Path("/proc/self/cgroup").read_text()
    except OSError:
        return ""


def linger_check() -> dict:
    """Lingering: without it the user's services only start when somebody logs in."""
    user = pwd.getpwuid(os.getuid()).pw_name
    rc, out = run(["loginctl", "show-user", user, "-p", "Linger"])
    if rc == 0 and out.strip() == "Linger=yes":
        return check("linger", "Start at power-on", "ok", f"lingering is enabled for {user}: the services start without a login")
    found = out.strip()[:120] if rc else f"lingering is not enabled for {user}"
    return check("linger", "Start at power-on", "fail", found, HINT_ROOT)


def disk_check(path: Path | str) -> dict:
    free, total = telemetry.read_disk_gb(path)
    if free is None:
        return check("disk", "Disk", "fail", f"cannot read the free space of {path}")
    status = "fail" if free < DISK_FAIL_GB else "warn" if free < DISK_WARN_GB else "ok"
    return check("disk", "Disk", status, f"{free:g} GB free of {total:g} GB ({path})",
                 "free some space: recordings and pictures are stored here")


def thermal_check() -> dict:
    zones = telemetry.read_thermal_zones()
    zone_max_c = max(zones.values()) if zones else None
    if zone_max_c is None:
        return check("thermal", "Temperature", "warn", "no thermal zone can be read")
    status = "fail" if zone_max_c >= ZONE_FAIL_C else "warn" if zone_max_c >= ZONE_WARN_C else "ok"
    return check("thermal", "Temperature", status, f"hottest zone {zone_max_c:g} °C",
                 "give the machine air: nothing on top of it, the vents free")


def boot_check(env: dict, key: str, title: str, what: str) -> dict | None:
    """Is the Wi-Fi profile named by `key` set to come up at boot ("armed")?"""
    profile = env.get(key)
    if not profile:
        return None
    armed = autoconnect(profile)
    if armed is None:
        return check("wifi_boot", title, "fail", f'there is no Wi-Fi profile "{profile}" on this machine',
                     "run sudo scripts/demo_root_setup.sh, then scripts/demo.sh arm")
    if armed:
        return check("wifi_boot", title, "ok", f'armed: "{profile}" {what} at power-on')
    return check("wifi_boot", title, "warn", f'not armed: "{profile}" does not come up by itself at power-on', HINT_ARM)


# ------------------------------------------------------------------------------------ this machine
def network_checks(env: dict | None) -> list[dict]:
    """The Wi-Fi of the transcription machine: it is the access point of the demo network."""
    if env is None:
        return [check("network", "Wi-Fi network", "warn", NO_DEMO_ENV, HINT_SETUP)]
    dev = wifi_device(env)
    if not dev:
        return [check("wifi", "Wi-Fi network", "fail", "this machine has no Wi-Fi device", HINT_SETUP)]
    ssid, ap_addr, peer_addr = env.get("SSID", ""), demoenv.address(env.get("AP_ADDR")), demoenv.address(env.get("PEER_ADDR"))
    info, addrs = wifi_info(dev), addresses(dev)
    is_ap = info["type"] == "AP"
    if is_ap and ap_addr and ap_addr not in addrs:
        mode = check("wifi", "Wi-Fi network", "fail",
                     f'access point "{info["ssid"]}" is up on {dev}, but its address is {", ".join(addrs) or "missing"}, '
                     f"not {ap_addr}", "run scripts/demo.sh arm")
    elif is_ap and ssid and info["ssid"] != ssid:
        mode = check("wifi", "Wi-Fi network", "warn",
                     f'access point is up as "{info["ssid"]}" on {dev}, config/demo.local says "{ssid}"', "run scripts/demo.sh arm")
    elif is_ap:
        mode = check("wifi", "Wi-Fi network", "ok", f'access point "{info["ssid"]}" on {dev}, address {ap_addr or ", ".join(addrs)}')
    elif info["ssid"]:
        mode = check("wifi", "Wi-Fi network", "warn",
                     f'{dev} has joined "{info["ssid"]}" as a client ({", ".join(addrs) or "no address"})', HINT_ARM)
    else:
        mode = check("wifi", "Wi-Fi network", "fail", f"{dev} is neither an access point nor in any network",
                     "run scripts/demo.sh arm")
    out = [mode]
    armed = boot_check(env, "AP_PROFILE", "Access point at power-on", "comes up")
    if armed:
        out.append(armed)
    if not is_ap:                               # who has joined is only a question while we are the access point
        return out
    joined = stations(dev)
    answers = bool(peer_addr) and ping(peer_addr)
    peer_mac, state = neighbours(dev).get(peer_addr, (None, "unknown"))     # after the ping: the table is fresh
    peer_joined = bool(peer_mac) and joined is not None and peer_mac.lower() in [m.lower() for m in joined]
    count = "the stations cannot be listed" if joined is None else f"{len(joined)} station{'s' * (len(joined) != 1)} joined"
    if not peer_addr:
        out.append(check("peer", "Spark 2 on the network", "warn", "no PEER_ADDR in config/demo.local", HINT_SETUP))
    elif answers:
        out.append(check("peer", "Spark 2 on the network", "ok", f"{peer_addr} answers ({count})"))
    elif peer_joined:
        out.append(check("peer", "Spark 2 on the network", "ok", f"{peer_addr} has joined (it does not answer a ping; {count})"))
    else:
        out.append(check("peer", "Spark 2 on the network", "fail", f"{peer_addr} does not answer ({count})",
                         "is Spark 2 powered on? It joins by itself about a minute after power-on "
                         "(on Spark 2: scripts/demo.sh arm)"))
    if joined is None:
        out.append(check("laptop", "Laptop joined", "warn", "the stations cannot be listed (iw dev station dump)"))
    else:
        others = [m for m in joined if not (peer_mac and m.lower() == peer_mac.lower())]
        if others:
            out.append(check("laptop", "Laptop joined", "ok",
                             f"{len(others)} device{'s' * (len(others) != 1)} besides Spark 2 in the network"))
        else:
            out.append(check("laptop", "Laptop joined", "warn", "no device besides Spark 2 has joined",
                             f'join the Wi-Fi "{info["ssid"]}" with the laptop (scripts/demo.sh wifi shows the password)'))
    return out


def unit_check(serving: bool) -> dict:
    """The systemd user unit of the service. `serving`: we are asked by the running service itself."""
    title = f"Service {UNIT}"
    u = unit_state(UNIT)
    ours = f"/{UNIT}.service" in own_cgroup()
    if not u["installed"]:
        if serving:
            return check("unit", title, "warn", "the systemd unit is not installed; the service was started by hand",
                         "will not come back after a reboot; run scripts/demo.sh setup transcribe, then scripts/demo.sh up")
        return check("unit", title, "fail", "the systemd unit is not installed", "run scripts/demo.sh setup transcribe")
    if not u["active"]:
        if serving:
            return check("unit", title, "warn", f"the systemd unit is {u['state']}; the service was started by hand",
                         "will not come back after a reboot; " + HINT_UP)
        return check("unit", title, "fail", f"the systemd unit is {u['state']}", HINT_UP)
    since = f" for {span(u['running_s'])}" if u["running_s"] is not None else ""
    if serving and not ours:
        return check("unit", title, "warn", f"the unit is active{since}, but this instance was started by hand",
                     "this instance will not come back after a reboot")
    if not u["enabled"]:
        return check("unit", title, "warn", f"active{since}, but not enabled", "will not start at power-on; " + HINT_UP)
    return check("unit", title, "ok", f"active{since}, starts at power-on")


def offline_check() -> dict:
    off = [name for name in ("HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE") if os.environ.get(name) != "1"]
    if off:
        return check("offline", "Offline mode", "warn", f"{' and '.join(off)} not set to 1 in this process",
                     "a model library may try to reach the internet and wait; start the service with scripts/demo.sh up")
    return check("offline", "Offline mode", "ok", "the model libraries are told not to reach for the internet")


def local_checks(cfg, serving: bool = False) -> list[dict]:
    """What needs no running service. `serving` is True when the service itself asks: then a unit that is
    not running means "started by hand", and the environment of this process is the service's."""
    env = demoenv.load(cfg.path(demoenv.FILE))
    data_dir = cfg.path(cfg.storage.data_dir)
    specs = [("network", "Wi-Fi network", lambda: network_checks(env)),
             ("unit", f"Service {UNIT}", lambda: unit_check(serving)),
             ("linger", "Start at power-on", linger_check)]
    if serving:
        specs.append(("offline", "Offline mode", offline_check))
    specs += [("disk", "Disk", lambda: disk_check(data_dir if data_dir.exists() else data_dir.parent)),
              ("thermal", "Temperature", thermal_check)]
    return collect(specs)


# ------------------------------------------------------------------------------------ the running service
def service_checks(engine, health) -> list[dict]:
    """What only the running service knows: models, receiver, the story machine's heartbeat, the event."""
    from .stage import STAGE_SILENT_S                  # (stage needs fastapi; the helpers above must not)

    st = engine.state()
    cfg, alarms, models, device = engine.cfg, st.get("alarms") or {}, st.get("models") or {}, st.get("device") or {}
    beat = health.current() if health is not None else None
    live = beat is not None and beat.get("age_s", 1e9) <= STAGE_SILENT_S

    def listen():
        where = f"{cfg.server.host}:{cfg.server.port}"
        if cfg.server.host in LOCALHOST:
            return check("listen", "Open to the network", "fail",
                         f"listening on {where}: only reachable on this machine",
                         'set [server] host = "0.0.0.0" in config/local.toml (scripts/demo.sh setup transcribe does it), '
                         "then restart: " + HINT_UP)
        if not cfg.stage.token:
            return check("listen", "Open to the network", "fail", f"listening on {where} without a stage token",
                         "anybody in the network could store pictures: run scripts/demo.sh setup on both machines")
        return check("listen", "Open to the network", "ok", f"listening on {where}, stage token set")

    def streaming():
        name = models.get("streaming") or "streaming model"
        if st.get("error"):
            return check("model_streaming", "Streaming model", "fail", f"{name}: {st['error']}"[:300],
                         "recognition cannot start: journalctl --user -u livetx -n 40, then " + HINT_UP)
        if not st.get("ready"):
            return check("model_streaming", "Streaming model", "warn", f"{name} is still loading",
                         "wait: about a minute after the service started")
        took = f" (loaded in {models['load_s']:g} s)" if models.get("load_s") is not None else ""
        return check("model_streaming", "Streaming model", "ok", f"{name}{took}")

    def final():
        wanted = models.get("final_configured")
        if models.get("final_error"):
            return check("model_final", "Final-pass model", "fail", f"{wanted}: {models['final_error']}"[:300],
                         "the text stays as the streaming model heard it: journalctl --user -u livetx -n 40, then " + HINT_UP)
        if not wanted:
            return check("model_final", "Final-pass model", "warn", "none configured: the streaming text is final",
                         '[asr] final_model in the configuration is "none"')
        if not models.get("final"):
            return check("model_final", "Final-pass model", "warn", f"{wanted} is still loading",
                         "wait: it loads after the streaming model, about a minute more")
        return check("model_final", "Final-pass model", "ok", str(models["final"]))

    def receiver():
        status, what = device.get("status"), device.get("description") or "audio device"
        if status == "disconnected":
            return check("audio_device", "Receiver", "fail", f"{what}: disconnected",
                         "plug in the DJI receiver (USB cable, power); the service reconnects by itself")
        found, grades, hints = [what], ["ok"], []
        if cfg.audio.source == "file":
            grades.append("warn")
            found.append("replaying a file, not listening to the receiver")
            hints.append("start the service without --file for the event")
        elif status != "ok":
            grades.append("warn")
            found.append(f"status {status}")
            hints.append("wait a moment; if it stays: plug in the DJI receiver")
        if device.get("channels") != 2:
            grades.append("warn")
            found.append(f"{device.get('channels')} channel(s), expected 2")
            hints.append("the receiver should deliver one transmitter per channel")
        if alarms.get("mono"):
            grades.append("fail")
            found.append("the same signal on both channels (mono mode)")
            hints.append("switch the receiver to stereo, otherwise both speakers end up on one channel")
        if device.get("overruns"):
            grades.append("warn")
            found.append(f"{device['overruns']} overrun(s) in this talk")
            hints.append("audio was lost: is something else loading this machine?")
        else:
            found.append("no overruns")
        return check("audio_device", "Receiver", worst(grades), "; ".join(found), "; ".join(hints) or None)

    def levels():
        if device.get("status") != "ok" or cfg.audio.source == "file":
            return None                                 # no receiver: its line says so
        names = (st.get("config") or {}).get("speakers") or []
        silence, clip = alarms.get("silence") or [], alarms.get("clip") or []
        mics = (st.get("config") or {}).get("mics") or []
        found, grades, off = [], ["ok"], False
        for ch in range(int(device.get("channels") or 0)):
            name = names[ch] if ch < len(names) else f"channel {ch + 1}"
            if ch < len(mics) and mics[ch] is False:
                grades.append("warn")
                found.append(f"{name}: switched off")
                off = True
            elif ch < len(silence) and silence[ch]:
                grades.append("warn")
                found.append(f"{name}: no signal")
            elif ch < len(clip) and clip[ch]:
                grades.append("warn")
                found.append(f"{name}: clipping")
            else:
                found.append(f"{name}: signal")
        hint = "no signal: transmitter off or muted? Clipping: lower the gain on the transmitter"
        if off:
            hint = "switched off: nothing said into it is written; the switch is in the Audio panel of the operator page. " + hint
        return check("audio_levels", "Microphones", worst(grades), ", ".join(found), hint)

    def heartbeat():
        if beat is None:
            return check("story_heartbeat", "Story machine", "fail", "no heartbeat since this service started",
                         "Spark 2 not connected: is it powered on and on the network?")
        if not live:
            return check("story_heartbeat", "Story machine", "fail", f"last heartbeat {span(beat['age_s'])} ago",
                         "Spark 2 not connected: is it powered on and on the network?")
        what = f"{beat.get('state')}" + (f" ({beat['detail']})" if beat.get("detail") else "")
        age = f"heartbeat {beat['age_s']:g} s ago" + (f", version {beat['version']}" if beat.get("version") else "")
        if beat.get("state") == "error":
            return check("story_heartbeat", "Story machine", "fail", f"{what}; {age}",
                         "on Spark 2: scripts/demo.sh check, then scripts/demo.sh up")
        if beat.get("state") == "starting":
            return check("story_heartbeat", "Story machine", "warn", f"{what}; {age}", "wait: its models are loading")
        return check("story_heartbeat", "Story machine", "ok", f"{what}; {age}")

    def workers():
        if not live:
            return None
        states = beat.get("workers") or {}
        names = {"llm": "language model", "image": "pictures", "voice": "voice"}
        grade = {"ok": "ok", "loading": "warn", "down": "fail"}
        found, grades, hints = [], [], []
        for key, name in names.items():
            state = states.get(key)
            if state is None and key == "voice":
                grades.append("warn")
                found.append("voice: switched off")
                hints.append("no narration: [voice] enabled is false on Spark 2")
                continue
            grades.append(grade.get(state, "fail"))
            found.append(f"{name}: {state or 'not reported'}")
        if states.get("writer") is not None:           # only where a second language model writes the synthesis slide
            grades.append(grade.get(states["writer"], "fail"))
            found.append(f"writing model: {states['writer']}")
        if "fail" in grades:
            hints.insert(0, "on Spark 2: scripts/demo.sh up (journalctl --user -u llm / image-worker / voice-worker)")
        elif "loading" in states.values():
            hints.insert(0, "wait: the models are loading (a few minutes after power-on)")
        return check("story_workers", "Story workers", worst(grades), ", ".join(found), "; ".join(hints) or None)

    def story_machine():
        if not live:
            return None
        tele = beat.get("telemetry") or {}
        zone, mem = tele.get("zone_max_c"), tele.get("mem_available_gb")
        grades, hints = ["ok"], []
        if zone is not None and zone >= ZONE_WARN_C:
            grades.append("fail" if zone >= ZONE_FAIL_C else "warn")
            hints.append("give Spark 2 air: nothing on top of it, the vents free")
        if mem is not None and mem < MEM_WARN_GB:
            grades.append("warn")
            hints.append("little memory left on Spark 2: is something else running there?")
        found = [f"hottest zone {zone:g} °C" if zone is not None else "temperature unknown",
                 f"{mem:g} GB memory available" if mem is not None else "memory unknown"]
        return check("story_machine", "Story machine load", worst(grades), ", ".join(found), "; ".join(hints) or None)

    def voice():
        selected = engine.config.get("voice") or ""
        if not selected:
            return check("voice", "Narration voice", "warn", "no narration voice selected",
                         "select a voice on the operator page (Voices) if the summary should be read out")
        v = engine.voices.get(selected)
        if v is None:
            return check("voice", "Narration voice", "warn", f"the selected voice {selected} no longer exists",
                         "select a voice on the operator page (Voices)")
        missing = [x for x, url in (v.get("samples") or {}).items() if not url]
        if v.get("status") == "ready" and not missing and v.get("samples"):
            return check("voice", "Narration voice", "ok", f"{v.get('name')}: ready, both test sentences are there")
        what = f"{v.get('name')}: " + (f"test sentence missing in {', '.join(missing)}" if missing else f"status {v.get('status')}")
        if v.get("clone_error"):
            what += f" ({v['clone_error']})"
        return check("voice", "Narration voice", "warn", what[:300],
                     "Spark 2 speaks the test sentences once it is connected and its voice worker is ready")

    def programme():
        prog = engine.programme
        if prog is None:
            return check("programme", "Programme", "warn", "no programme file loaded",
                         "config/event.toml missing: talk titles and speaker names come from the operator")
        return check("programme", "Programme", "ok", f"{prog.name or 'event'}: {len(prog.talks)} talk(s)")

    def session():
        if not st.get("running"):
            return check("session", "Session", "ok", "no session running")
        info = st.get("session") or {}
        return check("session", "Session", "warn",
                     f'"{info.get("title") or "untitled"}" has been running for {span(st.get("t") or 0)}',
                     "fine if that is intended; otherwise stop it on the operator page")

    return collect([("listen", "Open to the network", listen), ("model_streaming", "Streaming model", streaming),
                    ("model_final", "Final-pass model", final), ("audio_device", "Receiver", receiver),
                    ("audio_levels", "Microphones", levels), ("story_heartbeat", "Story machine", heartbeat),
                    ("story_workers", "Story workers", workers), ("story_machine", "Story machine load", story_machine),
                    ("voice", "Narration voice", voice), ("programme", "Programme", programme),
                    ("session", "Session", session)])


def in_order(checks: list[dict]) -> list[dict]:
    return sorted(checks, key=lambda c: ORDER.index(c["key"]) if c["key"] in ORDER else len(ORDER))


def full(engine, health) -> dict:
    """The body of GET /api/preflight. Blocking (commands, up to about 2 s): call it in a thread."""
    from .stage import STAGE_SILENT_S

    checks = collect([("local", "This machine", lambda: local_checks(engine.cfg, serving=True)),
                      ("service", "Service", lambda: service_checks(engine, health))])
    beat = health.current() if health is not None else None
    live = beat is not None and beat["age_s"] <= STAGE_SILENT_S
    return {"transcribe": report("transcribe", in_order(checks)),
            "story": getattr(health, "preflight", None) if live else None}     # a stale report says nothing about now


# ------------------------------------------------------------------------------------ command line
GROUPS = {"transcribe": "Spark 1 – transcription", "story": "Spark 2 – pictures, summaries, voices"}
WORDS = {"ok": "OK  ", "warn": "WARN", "fail": "FAIL"}
COLOURS = {"ok": "32", "warn": "33", "fail": "31"}


def render(reports: list[dict | None], colour: bool = False, missing: str = "") -> str:
    """The reports as aligned lines and one summary line."""
    def paint(text: str, code: str) -> str:
        return f"\033[{code}m{text}\033[0m" if colour else text

    lines: list[str] = []
    counts = {s: 0 for s in STATUSES}
    for rep in reports:
        if rep is None:
            continue
        where = " · ".join(x for x in (rep.get("host"), str(rep.get("wall") or "")[11:19]) if x)
        lines.append(paint(GROUPS.get(rep.get("role"), str(rep.get("role"))), "1") + (f"  ({where})" if where else ""))
        width = max((len(c["title"]) for c in rep["checks"]), default=0)
        for c in rep["checks"]:
            counts[c["status"]] += 1
            lines.append(f"  {paint(WORDS[c['status']], COLOURS[c['status']])}  {c['title']:<{width}}  {c['detail']}")
            if c["status"] != "ok" and c.get("hint"):
                lines.append(f"        {'':<{width}}  -> {c['hint']}")
        lines.append("")
    if missing:
        lines += [missing, ""]
    plural = lambda n, word: f"{n} {word}{'s' * (n != 1)}"          # noqa: E731
    if counts["fail"]:
        lines.append(paint(f"NOT READY: {plural(counts['fail'], 'problem')}, {plural(counts['warn'], 'warning')}", "1;31"))
    else:
        lines.append(paint("READY" + (f" ({plural(counts['warn'], 'warning')})" if counts["warn"] else ""), "1;32"))
    return "\n".join(lines)


def _is_report(value) -> bool:
    return isinstance(value, dict) and isinstance(value.get("checks"), list) and all(
        isinstance(c, dict) and c.get("status") in STATUSES and isinstance(c.get("title"), str)
        and isinstance(c.get("detail"), str) for c in value["checks"])


def exit_code(reports: list[dict | None]) -> int:
    return 1 if any(c["status"] == "fail" for rep in reports if rep for c in rep["checks"]) else 0


def main(argv: list[str] | None = None, *, transport=None, out=None) -> int:
    import httpx

    from . import config as config_mod

    p = argparse.ArgumentParser(prog="python -m livetx.preflight",
                                description="Is the demo ready? Asks the running transcription service; "
                                            "exit code 1 if a check fails.")
    p.add_argument("--url", help="base URL of the service (default: the configured port on this machine)")
    p.add_argument("--json", action="store_true", help="print the answer of GET /api/preflight instead of lines")
    p.add_argument("--deep", action="store_true", help="accepted and ignored here (it belongs to livestory.preflight)")
    args = p.parse_args(argv)
    out = out or sys.stdout

    try:
        cfg = config_mod.load()
    except (OSError, ValueError) as e:
        print(f"FAIL  configuration: {e}", file=out)
        return 1
    host = cfg.server.host if cfg.server.host not in ("0.0.0.0", "::", "") else "127.0.0.1"
    url = (args.url or f"http://{host}:{cfg.server.port}").rstrip("/")
    try:
        with httpx.Client(transport=transport, trust_env=False, timeout=httpx.Timeout(8.0, connect=2.0)) as http:
            r = http.get(url + "/api/preflight")
        if r.status_code == 404:
            raise ValueError("the service runs older code without /api/preflight")
        r.raise_for_status()
        body = r.json()
        if not isinstance(body, dict) or not _is_report(body.get("transcribe")):
            raise ValueError("unexpected answer")
        if not _is_report(body.get("story")):
            body["story"] = None
    except (httpx.HTTPError, ValueError) as e:
        why = str(e) if isinstance(e, ValueError) else type(e).__name__
        down = check("service", "Service answers", "fail", f"service does not answer on {url} ({why})", HINT_UP)
        body = {"transcribe": report("transcribe", [down] + local_checks(cfg)), "story": None}
        missing = "Spark 2: unknown (it is seen through the transcription service)"
    else:
        missing = "" if body.get("story") else "Spark 2 sends no checks of its own (not connected, or older code)"
    reports = [body.get("transcribe"), body.get("story")]
    if args.json:
        print(json.dumps(body, ensure_ascii=False, indent=1), file=out)
    else:
        print(render(reports, colour=out.isatty(), missing=missing), file=out)
    return exit_code(reports)


if __name__ == "__main__":
    sys.exit(main())
