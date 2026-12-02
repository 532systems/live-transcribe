"""Preflight of the story machine: is it in the proper state for the table-top demo?

    python -m livestory.preflight [--config FILE] [--json] [--deep]        exit code 1 if a check fails

The same checks travel with the heartbeat (health.py), so the transcription machine shows them on
its /preflight page next to its own. The format and the helpers are those of livetx.preflight; every
command goes through its `run()`. No model code: the workers are asked over HTTP with short timeouts.

`--deep` additionally asks each model for one real piece of work (a sentence, a picture, a spoken
sentence) and says how long it took. Nothing is sent to the transcription service. Not during a
talk: the calls compete with the pictures being drawn.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from urllib.parse import urlsplit

import httpx

from livetx import demoenv, telemetry
from livetx import preflight as base
from livetx.preflight import check

from .config import Config

UNITS = ("llm", "image-worker", "voice-worker", "livestory")
WRITER_UNIT = "writer-llm"         # only where [synthesis] writer_url names a second language model
WEAK_SIGNAL_DBM = -75
HTTP_TIMEOUT_S = 2.0
STARTING_S = 600.0                 # a worker whose unit started less than this ago and does not answer yet: loading
HINT_UP = base.HINT_UP
HINT_SPARK1 = "is Spark 1 powered on? is its Wi-Fi network up?"


def _get(http: httpx.Client, url: str, **kw) -> httpx.Response:
    """GET on a connection of its own; one more try if the connection breaks (not on a timeout)."""
    try:
        return http.get(url, **kw)
    except (httpx.ConnectError, httpx.RemoteProtocolError, httpx.ReadError, httpx.WriteError):
        time.sleep(0.2)
        return http.get(url, **kw)


# ------------------------------------------------------------------------------------ network
def network_checks(cfg: Config, env: dict | None) -> list[dict]:
    """The Wi-Fi of the story machine: a client in the network the transcription machine provides."""
    if env is None:
        return [check("network", "Wi-Fi network", "warn", base.NO_DEMO_ENV, base.HINT_SETUP)]
    dev = base.wifi_device(env)
    if not dev:
        return [check("wifi", "Wi-Fi network", "fail", "this machine has no Wi-Fi device", base.HINT_SETUP)]
    ssid, ap_addr, peer_addr = env.get("SSID", ""), demoenv.address(env.get("AP_ADDR")), demoenv.address(env.get("PEER_ADDR"))
    wanted = bool(ap_addr) and urlsplit(cfg.spark1.url).hostname == ap_addr     # we are told to use the demo network
    link, addrs = base.wifi_link(dev), base.addresses(dev)
    signal = f", signal {link['signal_dbm']} dBm" if link["signal_dbm"] is not None else ""
    if link["ssid"] and link["ssid"] == ssid:
        if peer_addr and peer_addr not in addrs:
            mode = check("wifi", "Wi-Fi network", "fail",
                         f'joined "{ssid}"{signal}, but the address is {", ".join(addrs) or "missing"}, not {peer_addr}',
                         "run scripts/demo.sh arm")
        elif link["signal_dbm"] is not None and link["signal_dbm"] < WEAK_SIGNAL_DBM:
            mode = check("wifi", "Wi-Fi network", "warn", f'joined "{ssid}"{signal} (weak), address {peer_addr}',
                         "move the two machines closer together")
        else:
            mode = check("wifi", "Wi-Fi network", "ok", f'joined "{ssid}"{signal}, address {peer_addr or ", ".join(addrs)}')
    else:
        now = f'{dev} has joined "{link["ssid"]}"' if link["ssid"] else f"{dev} is not in any network"
        if wanted:
            mode = check("wifi", "Wi-Fi network", "fail", f'{now}, not "{ssid}", but [spark1] url points to {ap_addr}',
                         HINT_SPARK1 + " This machine joins by itself once it is (scripts/demo.sh arm)")
        else:
            mode = check("wifi", "Wi-Fi network", "warn", f"{now} (not the demo network)", base.HINT_ARM)
    armed = base.boot_check(env, "CLIENT_PROFILE", "Wi-Fi at power-on", "is joined")
    return [mode] + ([armed] if armed else [])


# ------------------------------------------------------------------------------------ the other machine
def spark1_checks(cfg: Config, http: httpx.Client) -> list[dict]:
    url = cfg.spark1.url.rstrip("/")
    t0 = time.monotonic()
    try:
        r = _get(http, url + "/api/state")
        ms = round((time.monotonic() - t0) * 1000)
    except httpx.HTTPError as e:
        return [check("spark1", "Spark 1 answers", "fail", f"{url} does not answer ({type(e).__name__})", HINT_SPARK1)]
    if r.status_code != 200:
        return [check("spark1", "Spark 1 answers", "fail", f"{url}/api/state: HTTP {r.status_code}",
                      "is that the transcription service? [spark1] url in config/story.local.toml")]
    out = [check("spark1", "Spark 1 answers", "ok", f"{url} answers in {ms} ms")]
    try:
        r = _get(http, url + "/api/stage/token-check", headers={"X-Stage-Token": cfg.spark1.token} if cfg.spark1.token else {})
    except httpx.HTTPError as e:
        return out + [check("token", "Stage token", "fail", f"no answer to the token check ({type(e).__name__})", HINT_SPARK1)]
    if r.status_code == 200:
        out.append(check("token", "Stage token", "ok", "accepted by Spark 1" if cfg.spark1.token
                         else "Spark 1 asks for none"))
    elif r.status_code == 403:
        out.append(check("token", "Stage token", "fail", "Spark 1 refuses the token of this machine",
                         "tokens differ: run scripts/demo.sh setup on both"))
    elif r.status_code == 404:
        out.append(check("token", "Stage token", "warn", "cannot be checked: no token-check route",
                         "Spark 1 runs older code"))
    else:
        out.append(check("token", "Stage token", "fail", f"token check: HTTP {r.status_code}", HINT_SPARK1))
    return out


# ------------------------------------------------------------------------------------ services and workers
def units_check(cfg: Config, serving: bool, states: dict) -> dict:
    """The four systemd user units in one line. `serving`: asked by the running story service itself."""
    found, grades, hints = [], ["ok"], []
    for name in [*UNITS, *(n for n in states if n not in UNITS)]:      # and the writing model's, where there is one
        u = states.get(name)
        if u is None:
            grades.append("fail")
            found.append(f"{name}: cannot be asked")
        elif u["active"] and u["enabled"]:
            found.append(f"{name}: active")
        elif u["active"]:
            grades.append("warn")
            found.append(f"{name}: active, not enabled")
            hints.append(f"{name} will not start at power-on")
        elif name == "voice-worker" and not cfg.voice.enabled:
            grades.append("warn")
            found.append(f"{name}: {u['state'] if u['installed'] else 'not installed'} (narration is switched off)")
        elif name == "livestory" and serving:
            grades.append("warn")
            found.append(f"{name}: {u['state'] if u['installed'] else 'not installed'}, started by hand")
            hints.append("livestory will not come back after a reboot")
        else:
            grades.append("fail")
            found.append(f"{name}: {u['state'] if u['installed'] else 'not installed'}")
    status = base.worst(grades)
    if status == "fail":
        hints.insert(0, "scripts/demo.sh up (not installed: scripts/demo.sh setup story first)")
    elif hints:
        hints.append(HINT_UP)
    return check("units", "Services", status, ", ".join(found), "; ".join(hints) or None)


def worker_check(key: str, title: str, unit: str, url: str, http: httpx.Client, states: dict, by_status: bool = False) -> dict:
    """GET <url>/health of a worker: ok, loading (with how long its unit has been running) or down."""
    detail = None
    try:
        r = _get(http, url.rstrip("/") + "/health", headers={"Connection": "close"})
        if by_status:                                  # a language-model server: 200 when ready, 503 while loading
            state = "ok" if r.status_code == 200 else "loading" if r.status_code == 503 else f"HTTP {r.status_code}"
        else:
            body = r.json() if r.status_code == 200 else {}
            state = body.get("status") if isinstance(body, dict) else None
            detail = body.get("detail") if isinstance(body, dict) else None
            state = state if state in ("ok", "loading", "error") else f"HTTP {r.status_code}"
    except httpx.HTTPError as e:
        state = f"no answer ({type(e).__name__})"
    except ValueError:
        state = "an answer that is not JSON"
    u = states.get(unit) or {}
    running = f" (its unit has been running for {base.span(u['running_s'])})" if u.get("running_s") is not None else ""
    if state.startswith("no answer") and u.get("running_s") is not None and u["running_s"] < STARTING_S:
        # a server that only opens its port once the model is loaded (vLLM) looks like this while it starts
        return check(key, title, "warn", f"{url}: no answer yet{running}", "wait: the models take a few minutes after power-on")
    if state == "ok":
        return check(key, title, "ok", f"{url}: ready")
    if state == "loading":
        return check(key, title, "warn", f"{url}: still loading{running}", "wait: the models take a few minutes after power-on")
    what = f"{url}: {state}" + (f" ({detail})" if detail else "") + running
    return check(key, title, "fail", what[:300], f"{HINT_UP}; journalctl --user -u {unit} -n 40")


def mirrored_voices(cfg: Config) -> list[str]:
    """Ids of the voices whose reference is on this disk (voices.py keeps them in step with Spark 1)."""
    from .voice import REFERENCE_AUDIO, REFERENCE_TEXT, VOICE_ID
    root = cfg.path(cfg.voice.voices_dir)
    if not root.is_dir():
        return []
    return sorted(f.name for f in root.iterdir() if f.is_dir() and VOICE_ID.match(f.name)
                  and (f / REFERENCE_AUDIO).is_file() and (f / REFERENCE_TEXT).is_file())


def voices_check(cfg: Config) -> dict:
    if not cfg.voice.enabled:
        return check("voices", "Voices mirrored", "warn", "narration is switched off ([voice] enabled = false)",
                     "set it in config/story.local.toml if the summary should be read out")
    found = mirrored_voices(cfg)
    if not found:
        return check("voices", "Voices mirrored", "warn", f"no voice in {cfg.path(cfg.voice.voices_dir)}",
                     "they are fetched from Spark 1 once it is connected; make one on its operator page")
    return check("voices", "Voices mirrored", "ok", f"{len(found)} voice{'s' * (len(found) != 1)} on this machine")


def memory_check() -> dict:
    total, available = telemetry.read_meminfo()
    if available is None:
        return check("memory", "Memory", "warn", "cannot read /proc/meminfo")
    status = "warn" if available < base.MEM_WARN_GB else "ok"
    return check("memory", "Memory", status, f"{available:g} GB available of {total:g} GB",
                 "little memory left: is something else running on this machine?")


def checks(cfg: Config, *, serving: bool = False, transport: httpx.BaseTransport | None = None) -> list[dict]:
    """All checks of the story machine. Blocking (commands and HTTP, a few seconds at worst): call it in a thread."""
    env = demoenv.load(cfg.path(demoenv.FILE))
    data_dir = cfg.path(cfg.storage.data_dir)
    states: dict = {}

    def units():
        for name in (*UNITS, *((WRITER_UNIT,) if cfg.synthesis.writer_url else ())):
            try:
                states[name] = base.unit_state(name)
            except Exception:
                states[name] = None
        return units_check(cfg, serving, states)

    with httpx.Client(transport=transport, trust_env=False, timeout=httpx.Timeout(HTTP_TIMEOUT_S, connect=1.0)) as http:
        specs = [("network", "Wi-Fi network", lambda: network_checks(cfg, env)),
                 ("spark1", "Spark 1 answers", lambda: spark1_checks(cfg, http)),
                 ("units", "Services", units),
                 ("linger", "Start at power-on", base.linger_check),
                 ("llm", "Language model", lambda: worker_check("llm", "Language model", "llm", cfg.llm.url,
                                                                http, states, by_status=True)),
                 ("image", "Picture worker", lambda: worker_check("image", "Picture worker", "image-worker", cfg.image.url,
                                                                  http, states))]
        if cfg.voice.enabled:
            specs.append(("voice_worker", "Voice worker", lambda: worker_check("voice_worker", "Voice worker", "voice-worker",
                                                                               cfg.voice.url, http, states)))
        if cfg.synthesis.writer_url:                   # the second language model, which writes the synthesis slide
            specs.append(("writer", "Writing model", lambda: worker_check("writer", "Writing model", WRITER_UNIT,
                                                                          cfg.synthesis.writer_url, http, states, by_status=True)))
        specs += [("voices", "Voices mirrored", lambda: voices_check(cfg)),
                  ("memory", "Memory", memory_check),
                  ("disk", "Disk", lambda: base.disk_check(data_dir if data_dir.exists() else data_dir.parent)),
                  ("thermal", "Temperature", base.thermal_check)]
        return base.collect(specs)


def report(cfg: Config, *, serving: bool = False, transport: httpx.BaseTransport | None = None) -> dict:
    return base.report("story", checks(cfg, serving=serving, transport=transport))


# ------------------------------------------------------------------------------------ --deep: one real call each
DEEP_SCHEMA = {"type": "object", "properties": {"sentence": {"type": "string"}}, "required": ["sentence"],
               "additionalProperties": False}
DEEP_SPEECH = {"de": "Die Technik ist bereit.", "en": "Everything is ready."}


async def deep_checks(cfg: Config, transport: httpx.AsyncBaseTransport | None = None) -> list[dict]:
    """One sentence from the language model, one picture, one spoken sentence; each with the seconds it took."""
    from .imaging import ImageWorkerClient
    from .llm import ChatServer, LLMError, parse_json_object
    from .voice import VoiceWorkerClient

    out: list[dict] = []

    async def timed(key: str, title: str, make, hint: str) -> None:
        t0 = time.monotonic()
        try:
            what = await make()
            out.append(check(key, title, "ok", f"{what} in {time.monotonic() - t0:.1f} s"))
        except Exception as e:
            out.append(check(key, title, "fail", f"{type(e).__name__}: {e} (after {time.monotonic() - t0:.1f} s)"[:300], hint))

    llm = ChatServer(cfg.llm.url, cfg.llm.model, cfg.llm.temperature, cfg.llm.timeout_s, transport=transport,
                      thinking=cfg.llm.thinking)
    img = cfg.image
    imager = ImageWorkerClient(img.url, model_name=img.model_name, width=img.width, height=img.height, steps=img.steps,
                               guidance=img.guidance, timeout_s=img.timeout_s, transport=transport)
    voice = VoiceWorkerClient(cfg.voice.url, timeout_s=cfg.voice.timeout_s, transport=transport)
    try:
        async def sentence() -> str:
            raw = await llm.complete_json(
                [{"role": "user", "content": 'Say in one short sentence that the demo is ready. Answer as JSON: {"sentence": "..."}'}],
                DEEP_SCHEMA, name="preflight", tag="preflight", max_tokens=80)
            sentence = str(parse_json_object(raw).get("sentence") or "").strip()
            if not sentence:
                raise LLMError("the answer holds no sentence")
            return f"a sentence ({len(sentence.split())} words)"

        async def picture() -> str:
            pic = await imager.generate("A paper plane on a wooden table, flat editorial illustration, muted colours", 1)
            return f"a picture of {len(pic.png) // 1024} kB from {pic.model or 'the worker'}"

        await timed("deep_llm", "Language model writes", sentence, f"journalctl --user -u llm -n 40; {HINT_UP}")
        await timed("deep_image", "Picture worker draws", picture, f"journalctl --user -u image-worker -n 40; {HINT_UP}")
        found = mirrored_voices(cfg) if cfg.voice.enabled else []
        if not cfg.voice.enabled:
            out.append(check("deep_voice", "Voice worker speaks", "warn", "not tried: narration is switched off"))
        elif not found:
            out.append(check("deep_voice", "Voice worker speaks", "warn", "not tried: no voice is mirrored yet",
                             "make a voice on the operator page of Spark 1"))
        else:
            async def spoken() -> str:
                said = await voice.speak(DEEP_SPEECH["de"], "de", found[0])
                return f"{said.audio_s:g} s of speech in the voice {found[0]}"

            await timed("deep_voice", "Voice worker speaks", spoken, f"journalctl --user -u voice-worker -n 40; {HINT_UP}")
    finally:
        for client in (llm, imager, voice):
            await client.aclose()
    return out


# ------------------------------------------------------------------------------------ command line
def main(argv: list[str] | None = None, *, cfg: Config | None = None, transport=None, out=None) -> int:
    from . import config as config_mod

    p = argparse.ArgumentParser(prog="python -m livestory.preflight",
                                description="Is the story machine ready for the demo? Exit code 1 if a check fails.")
    p.add_argument("--config", help="extra TOML file, as for python -m livestory")
    p.add_argument("--json", action="store_true", help="print the report as JSON instead of lines")
    p.add_argument("--deep", action="store_true",
                   help="also ask each model for one real piece of work (takes up to a minute; not during a talk)")
    args = p.parse_args(argv)
    out = out or sys.stdout
    if cfg is None:
        try:
            cfg = config_mod.load(*([args.config] if args.config else []))
        except (OSError, ValueError) as e:
            print(f"FAIL  configuration: {e}", file=out)
            return 1
    found = checks(cfg, transport=transport)
    if args.deep:
        found += base.collect([("deep", "Real calls", lambda: asyncio.run(deep_checks(cfg, transport)))])
    rep = base.report("story", found)
    if args.json:
        print(json.dumps(rep, ensure_ascii=False, indent=1), file=out)
    else:
        print(base.render([rep], colour=out.isatty()), file=out)
    return base.exit_code([rep])


if __name__ == "__main__":
    sys.exit(main())
