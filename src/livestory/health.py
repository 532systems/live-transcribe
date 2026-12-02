"""Heartbeat: every few seconds the transcription service is told how this machine is doing
(POST /api/stage/status, docs/INTERFACE.md), so the operator sees a problem here without
looking at this machine.
"""
from __future__ import annotations

import asyncio
import logging
import subprocess
import time
from typing import TYPE_CHECKING, Callable

from livetx import telemetry

from . import __version__
from .client import PushError

if TYPE_CHECKING:
    from .app import App

log = logging.getLogger(__name__)

TELEMETRY_KEYS = ("gpu_temp_c", "zone_max_c", "gpu_power_w", "gpu_util_pct", "gpu_clock_mhz", "gpu_clock_max_mhz",
                  "mem_total_gb", "mem_available_gb", "load1", "uptime_s", "disk_free_gb")
TELEMETRY_NONE = {**{key: None for key in TELEMETRY_KEYS}, "zones_c": {}}
PREFLIGHT_EVERY_S = 30.0          # the machine's own checks (preflight.py) are run again this often at most
PREFLIGHT_KEEP_S = 120.0          # and a report older than this is not sent any more


def read_telemetry() -> dict:
    """One sample of this machine's load and temperatures, as the heartbeat carries it (the same names
    as the transcription service's own `telemetry` event). Blocking (about 30 ms): call it in a thread.

    livetx.telemetry.Telemetry keeps a `nvidia-smi -l` child and two threads for one sample per
    second; for one sample every five seconds this asks nvidia-smi once and reads the same
    files with the same parsers. A source that cannot be read gives None.
    """
    gpu = None
    try:
        out = subprocess.run(["nvidia-smi", f"--query-gpu={telemetry.GPU_QUERY}", "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=3.0, stdin=subprocess.DEVNULL).stdout
        gpu = telemetry.parse_gpu_line(out.splitlines()[0]) if out.strip() else None
    except (OSError, subprocess.SubprocessError, IndexError):
        pass
    gpu = gpu or telemetry.GPU_NONE
    zones = telemetry.read_thermal_zones()
    mem_total, mem_available = telemetry.read_meminfo()
    return {"gpu_temp_c": gpu["gpu_temp_c"], "zone_max_c": max(zones.values()) if zones else None,
            "gpu_power_w": gpu["gpu_power_w"], "gpu_util_pct": gpu.get("gpu_util_pct"),
            "gpu_clock_mhz": gpu.get("gpu_clock_mhz"), "gpu_clock_max_mhz": gpu.get("gpu_clock_max_mhz"),
            "mem_total_gb": mem_total, "mem_available_gb": mem_available, "load1": telemetry.read_load1(),
            "uptime_s": telemetry.read_uptime_s(), "disk_free_gb": telemetry.read_disk_gb("/")[0], "zones_c": zones}


async def _worker_state(check, retry_after: float = 0.3) -> str:
    """ "ok", "loading" or "down". A worker is only called down when a second look, a moment later,
    says so too: one failed request is not a dead worker (the servers close an
    idle connection after 5 s, the heartbeat comes every 5 s, and now and then the two meet), and
    "down" raises an alarm in front of the operator."""
    for attempt in (0, 1):
        try:
            state = await check()
        except Exception:
            state = "down"
        if state in ("ok", "loading"):
            return state
        if attempt == 0:
            await asyncio.sleep(retry_after)
    return "down"


class Heartbeat:
    def __init__(self, app: "App", read: Callable[[], dict] = read_telemetry,
                 preflight: Callable[[], dict] | None = None):
        self.app = app
        self.read = read
        self.preflight = preflight        # blocking function that gives this machine's preflight report; None: none is sent
        self.sent = 0                     # heartbeats that got through
        self._failing = False             # inside an outage: it was logged once
        self._report: dict | None = None  # the last preflight report and when it was made / asked for
        self._report_at = self._report_asked = float("-inf")
        self._report_task: asyncio.Task | None = None

    def _own_checks(self) -> dict | None:
        """The last preflight report, if it is fresh enough to send; starts a new run in the background
        when the last one is 30 s old. The heartbeat never waits for it and never fails with it."""
        try:
            now = time.monotonic()
            if self.preflight is not None and now - self._report_asked >= PREFLIGHT_EVERY_S \
                    and (self._report_task is None or self._report_task.done()):
                self._report_asked = now
                self._report_task = asyncio.create_task(self._run_preflight(), name="preflight")
            return self._report if now - self._report_at <= PREFLIGHT_KEEP_S else None
        except Exception:
            return None

    async def _run_preflight(self) -> None:
        try:
            report = await asyncio.to_thread(self.preflight)
            if isinstance(report, dict):
                self._report, self._report_at = report, time.monotonic()
        except asyncio.CancelledError:
            raise
        except Exception as e:                         # the report is simply left out until a run works again
            log.debug("preflight checks failed: %s", e)

    def status(self, workers: dict[str, str], tele: dict) -> dict:
        """The heartbeat body for the state of things right now."""
        app = self.app
        down = [name for name, state in workers.items() if state == "down"]
        loading = [name for name, state in workers.items() if state == "loading"]
        if down:
            state, detail = "error", " and ".join(down) + " down"
        elif not app.hellos or loading:
            state = "starting"
            detail = (" and ".join(loading) + " loading") if loading else "waiting for the transcription service"
        elif app.lane.busy:
            state, detail = "busy", app.lane.running
        else:
            state, detail = "idle", None
        # does this machine translate the live transcript right now? The pages wait a moment for its
        # translation of a sentence only while it says so
        tr = getattr(app, "translator", None)
        translating = bool(tr and tr.cfg.enabled
                           and workers.get("writer" if getattr(app, "writer", None) is not None else "llm") == "ok")
        return {"state": state, "detail": detail, "queue": app.lane.waiting, "workers": workers,
                "models": self.models(workers), "last": dict(app.last), "telemetry": tele, "version": __version__,
                "translate": translating}

    def models(self, workers: dict[str, str]) -> list[dict]:
        """The model behind each worker, by the name this machine is set up with, and how it is doing: the
        operator page lists them. A worker without a model of its own (the drawn placeholder pictures, the
        three tones) is listed by the name of its backend."""
        cfg = self.app.cfg
        names = {"llm": cfg.llm.model, "writer": cfg.synthesis.writer_model,
                 "image": cfg.image.model_name or cfg.image.backend,
                 "voice": cfg.voice.model_name or (cfg.voice.model.rsplit("/", 1)[-1] if cfg.voice.backend != "placeholder"
                                                   else cfg.voice.backend)}
        return [{"key": key, "name": names.get(key) or "", "state": state} for key, state in workers.items()]

    async def beat(self) -> dict:
        checks = {"llm": self.app.llm.health, "image": self.app.imager.health}
        voice = getattr(self.app, "voice", None)
        if voice is not None:                      # narration is on: its worker is watched like the others
            checks["voice"] = voice.health
        writer = getattr(self.app, "writer", None)
        if writer is not None:                     # a second language model writes the synthesis slide
            checks["writer"] = writer.health
        states = await asyncio.gather(*(_worker_state(check) for check in checks.values()))
        workers = dict(zip(checks, states))
        try:
            tele = await asyncio.to_thread(self.read)
        except Exception:
            tele = dict(TELEMETRY_NONE)
        body = self.status(workers, tele)
        report = self._own_checks()
        if report is not None:
            body["preflight"] = report
        try:
            await self.app.spark1.post_stage_status(body)
        except PushError as e:
            if not self._failing:         # once per outage, not every five seconds
                log.warning("heartbeat does not get through (%s); further failures are not logged", e)
            self._failing = True
        else:
            if self._failing:
                log.info("heartbeat gets through again")
            self._failing = False
            self.sent += 1
        return body

    async def run(self) -> None:
        interval = self.app.cfg.heartbeat.interval_s
        while True:
            t0 = time.monotonic()
            try:
                await self.beat()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("heartbeat failed")
            await asyncio.sleep(max(0.05, interval - (time.monotonic() - t0)))
