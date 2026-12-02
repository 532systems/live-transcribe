"""Machine telemetry: GPU clock/power/temperature, thermal zones, memory, disk.

One sample per second, shaped like the `telemetry` event in docs/INTERFACE.md
(without `type`). The GPU values come from ONE long-running `nvidia-smi -l`
child that is read line by line; everything else is read from /proc and /sys.

"GB" values are binary (GiB, 1024**3 bytes), which is what `free -h`/`df -h`
show on this machine (MemTotal 127532228 kB -> 121.6).

Nothing in here raises into the caller: a source that cannot be read yields
None for its fields.
"""
from __future__ import annotations

import csv
import logging
import os
import shutil
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Sequence
from zoneinfo import ZoneInfo

log = logging.getLogger(__name__)

# Order matters: it is the column order nvidia-smi prints.
# memory.used is deliberately not queried: it is [N/A] on GB10 (unified memory).
GPU_QUERY = "clocks.current.sm,clocks.max.sm,power.draw,temperature.gpu,utilization.gpu"
GPU_FIELDS: tuple[tuple[str, type], ...] = (
    ("gpu_clock_mhz", int),
    ("gpu_clock_max_mhz", int),
    ("gpu_power_w", float),
    ("gpu_temp_c", int),
    ("gpu_util_pct", int),
)
GPU_NONE: dict[str, Any] = {name: None for name, _ in GPU_FIELDS}

SAMPLE_KEYS: tuple[str, ...] = (
    "wall",
    "gpu_clock_mhz",
    "gpu_clock_max_mhz",
    "gpu_power_w",
    "gpu_temp_c",
    "gpu_util_pct",
    "zones_c",
    "zone_max_c",
    "mem_total_gb",
    "mem_available_gb",
    "proc_rss_gb",
    "disk_free_gb",
    "uptime_s",
    "load1",
)
# CSV: every scalar key, then one column per thermal zone (thermal_zone0_c, ...).
CSV_SCALARS: tuple[str, ...] = tuple(k for k in SAMPLE_KEYS if k != "zones_c")

_KB_PER_GB = 1024.0**2
_B_PER_GB = 1024.0**3


def gpu_command(interval: float = 1.0) -> list[str]:
    cmd = ["nvidia-smi", f"--query-gpu={GPU_QUERY}", "--format=csv,noheader,nounits"]
    if interval >= 1.0:
        cmd += ["-l", str(max(1, round(interval)))]
    else:
        cmd += ["-lms", str(max(100, round(interval * 1000)))]
    return cmd


def parse_gpu_line(line: str) -> dict[str, Any] | None:
    """One line of `nvidia-smi --format=csv,noheader,nounits` -> GPU fields.

    Values nvidia-smi cannot report (`[N/A]`, `N/A`, `[Not Supported]`, ...)
    become None. Returns None if the line is not a data line at all (blank,
    wrong number of columns, an error message).
    """
    parts = [p.strip() for p in line.strip().split(",")]
    if len(parts) != len(GPU_FIELDS):
        return None
    out: dict[str, Any] = {}
    for (name, kind), raw in zip(GPU_FIELDS, parts):
        try:
            value = float(raw)
        except ValueError:
            out[name] = None
            continue
        if value != value or value in (float("inf"), float("-inf")):
            out[name] = None
        else:
            out[name] = round(value) if kind is int else value
    return out


def _zone_sort_key(name: str) -> tuple[int, str]:
    digits = "".join(c for c in name if c.isdigit())
    return (int(digits) if digits else 0, name)


def read_thermal_zones(root: str | os.PathLike = "/sys/class/thermal") -> dict[str, float]:
    """All thermal_zone*/temp (millidegrees) -> {"thermal_zone0": 47.7, ...}."""
    zones: dict[str, float] = {}
    try:
        names = sorted(
            (p.name for p in Path(root).glob("thermal_zone*")), key=_zone_sort_key
        )
    except OSError:
        return zones
    for name in names:
        try:
            raw = (Path(root) / name / "temp").read_text().strip()
            zones[name] = round(int(raw) / 1000.0, 1)
        except (OSError, ValueError):
            continue  # a zone can fail to read (EAGAIN/EINVAL) while others work
    return zones


def read_meminfo(path: str = "/proc/meminfo") -> tuple[float | None, float | None]:
    """(MemTotal, MemAvailable) in GB."""
    total = avail = None
    try:
        with open(path) as f:
            for line in f:
                if line.startswith("MemTotal:"):
                    total = round(int(line.split()[1]) / _KB_PER_GB, 2)
                elif line.startswith("MemAvailable:"):
                    avail = round(int(line.split()[1]) / _KB_PER_GB, 2)
                if total is not None and avail is not None:
                    break
    except (OSError, ValueError, IndexError):
        pass
    return total, avail


def read_proc_rss_gb(path: str = "/proc/self/status") -> float | None:
    """Resident set size of this process in GB."""
    try:
        with open(path) as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return round(int(line.split()[1]) / _KB_PER_GB, 3)
    except (OSError, ValueError, IndexError):
        pass
    return None


def read_uptime_s(path: str = "/proc/uptime") -> int | None:
    try:
        with open(path) as f:
            return int(float(f.read().split()[0]))
    except (OSError, ValueError, IndexError):
        return None


def read_load1() -> float | None:
    try:
        return round(os.getloadavg()[0], 2)
    except OSError:
        return None


def read_disk_gb(path: str | os.PathLike) -> tuple[float | None, float | None]:
    """(free, total) in GB for the file system holding `path`."""
    try:
        usage = shutil.disk_usage(path)
        return round(usage.free / _B_PER_GB, 1), round(usage.total / _B_PER_GB, 1)
    except OSError:
        return None, None


def csv_row(sample: dict[str, Any], columns: Sequence[str]) -> list[Any]:
    """Values of `sample` in the order of `columns`; unknown / None -> ''."""
    zones = sample.get("zones_c") or {}
    row: list[Any] = []
    for col in columns:
        if col in CSV_SCALARS:
            value = sample.get(col)
        elif col.endswith("_c") and col[:-2] in zones:
            value = zones[col[:-2]]
        else:
            value = None
        row.append("" if value is None else value)
    return row


class Telemetry:
    """Samples the machine once per `interval` seconds on a background thread.

        t = Telemetry("data", on_sample=broadcast)
        t.start()
        t.start_csv("data/sessions/<id>/telemetry.csv")
        ...
        t.latest          # most recent sample dict, or None before the first
        t.stop_csv()
        t.stop()

    `on_sample(sample)` is called from the telemetry thread; an exception in it
    is logged and swallowed.
    """

    def __init__(
        self,
        disk_path: str | os.PathLike,
        tz: str = "Europe/Zurich",
        interval: float = 1.0,
        on_sample: Callable[[dict[str, Any]], None] | None = None,
        *,
        gpu_cmd: Sequence[str] | None = None,
        thermal_root: str | os.PathLike = "/sys/class/thermal",
    ) -> None:
        self.disk_path = Path(disk_path)
        self.interval = max(0.05, float(interval))
        self.on_sample = on_sample
        try:
            self._tz: ZoneInfo | None = ZoneInfo(tz)
        except Exception:  # unknown key or no tz database: fall back to system local time
            log.warning("telemetry: unknown time zone %r, using system local time", tz)
            self._tz = None
        self._gpu_cmd = list(gpu_cmd) if gpu_cmd is not None else gpu_command(self.interval)
        self._thermal_root = thermal_root

        self.latest: dict[str, Any] | None = None
        self.disk_total_gb: float | None = None  # not part of the sample (INTERFACE.md has no such key)

        self._stop = threading.Event()
        self._sampler: threading.Thread | None = None
        self._gpu_thread: threading.Thread | None = None

        self._proc: subprocess.Popen | None = None
        self._proc_lock = threading.Lock()
        self._gpu: dict[str, Any] = dict(GPU_NONE)
        self._gpu_at = 0.0  # monotonic time of the last parsed nvidia-smi line
        self._gpu_lock = threading.Lock()
        self._gpu_fresh = threading.Event()  # a line arrived since the last sample

        self._csv_lock = threading.Lock()
        self._csv_file = None
        self._csv_writer = None
        self._csv_columns: list[str] = []
        self._csv_failed = False

    # ---------------------------------------------------------------- lifecycle

    def start(self) -> None:
        if self._sampler is not None and self._sampler.is_alive():
            return
        try:
            self._stop.clear()
            self._gpu_thread = threading.Thread(
                target=self._gpu_loop, name="telemetry-gpu", daemon=True
            )
            self._sampler = threading.Thread(
                target=self._sample_loop, name="telemetry", daemon=True
            )
            self._gpu_thread.start()
            self._sampler.start()
        except Exception:
            log.exception("telemetry: could not start")

    def stop(self) -> None:
        """Stop sampling, terminate the nvidia-smi child, close the CSV."""
        try:
            self._stop.set()
            self._kill_child()
            current = threading.current_thread()
            for thread in (self._sampler, self._gpu_thread):
                if thread is not None and thread is not current:
                    thread.join(timeout=5.0)
            self._kill_child()  # in case the reader spawned one while we were stopping
            self._sampler = self._gpu_thread = None
            self.stop_csv()
        except Exception:
            log.exception("telemetry: error while stopping")

    def __enter__(self) -> "Telemetry":
        self.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.stop()

    # ---------------------------------------------------------------------- CSV

    def start_csv(self, path: str | os.PathLike) -> None:
        """Append one row per sample to `path` until stop_csv().

        A new or empty file gets a header; an existing file keeps its header
        and new rows follow its columns (so a session resumed after a restart
        stays one consistent table).
        """
        try:
            path = Path(path)
            self.stop_csv()
            path.parent.mkdir(parents=True, exist_ok=True)
            columns: list[str] = []
            ends_with_newline = True
            if path.exists() and path.stat().st_size > 0:
                with open(path, newline="") as f:
                    columns = next(csv.reader(f), [])
                with open(path, "rb") as f:
                    f.seek(-1, os.SEEK_END)
                    ends_with_newline = f.read(1) == b"\n"
            f = open(path, "a", newline="")
            try:
                writer = csv.writer(f, lineterminator="\n")
                if not columns:
                    zones = read_thermal_zones(self._thermal_root)
                    columns = list(CSV_SCALARS) + [f"{name}_c" for name in zones]
                    writer.writerow(columns)
                elif not ends_with_newline:
                    f.write("\n")  # last row was cut off by a power loss: start a clean line
                f.flush()
            except Exception:
                f.close()
                raise
            with self._csv_lock:
                self._csv_file, self._csv_writer, self._csv_columns = f, writer, columns
                self._csv_failed = False
        except Exception:
            log.exception("telemetry: could not open CSV %s", path)

    def stop_csv(self) -> None:
        with self._csv_lock:
            f, self._csv_file, self._csv_writer = self._csv_file, None, None
        if f is not None:
            try:
                f.close()
            except Exception:
                log.exception("telemetry: error closing CSV")

    def _write_csv(self, sample: dict[str, Any]) -> None:
        with self._csv_lock:
            if self._csv_writer is None:
                return
            try:
                self._csv_writer.writerow(csv_row(sample, self._csv_columns))
                self._csv_file.flush()  # a power-off loses at most this row
                self._csv_failed = False
            except Exception:
                if not self._csv_failed:  # log once, not every second (e.g. disk full)
                    log.exception("telemetry: CSV write failed")
                self._csv_failed = True

    # ----------------------------------------------------------------- sampling

    def sample(self) -> dict[str, Any]:
        """Build one sample now (also usable without start())."""
        with self._gpu_lock:
            gpu = dict(self._gpu)
            age = time.monotonic() - self._gpu_at
        if age > max(3.0, 3.0 * self.interval):
            gpu = dict(GPU_NONE)  # nvidia-smi is gone or stuck: do not show stale numbers
        zones = read_thermal_zones(self._thermal_root)
        mem_total, mem_available = read_meminfo()
        disk_free, self.disk_total_gb = read_disk_gb(self.disk_path)
        now = datetime.now(self._tz) if self._tz is not None else datetime.now().astimezone()
        return {
            "wall": now.isoformat(timespec="milliseconds"),
            **gpu,
            "zones_c": zones,
            "zone_max_c": max(zones.values()) if zones else None,
            "mem_total_gb": mem_total,
            "mem_available_gb": mem_available,
            "proc_rss_gb": read_proc_rss_gb(),
            "disk_free_gb": disk_free,
            "uptime_s": read_uptime_s(),
            "load1": read_load1(),
        }

    def _sample_loop(self) -> None:
        # nvidia-smi ticks on its own 1 s clock, nearly in phase with ours. If
        # its line for this second has not arrived yet, wait a moment for it
        # instead of reporting the previous second's values twice.
        grace = min(0.25, self.interval / 4)
        callback_failed = False
        next_tick = time.monotonic()
        while not self._stop.is_set():
            try:
                if not self._gpu_fresh.is_set():
                    self._gpu_fresh.wait(grace)
                if self._stop.is_set():
                    break
                self._gpu_fresh.clear()
                sample = self.sample()
                self.latest = sample
                self._write_csv(sample)
                if self.on_sample is not None:
                    try:
                        self.on_sample(sample)
                        callback_failed = False
                    except Exception:
                        if not callback_failed:  # log once per streak, not every second
                            log.exception("telemetry: on_sample callback failed")
                        callback_failed = True
            except Exception:
                log.exception("telemetry: sampling failed")
            next_tick += self.interval
            delay = next_tick - time.monotonic()
            if delay < 0:  # we fell behind (suspend, stall): skip, do not burst
                next_tick = time.monotonic()
                delay = 0.0
            self._stop.wait(delay)

    # ---------------------------------------------------------------------- GPU

    def _gpu_loop(self) -> None:
        backoff = 1.0
        warned = False
        while not self._stop.is_set():
            proc = None
            got_line = False
            try:
                with self._proc_lock:
                    if self._stop.is_set():
                        break
                    # If this process dies without stop(), the child gets
                    # SIGPIPE on its next line and exits by itself.
                    proc = subprocess.Popen(
                        self._gpu_cmd,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.DEVNULL,
                        stdin=subprocess.DEVNULL,
                        text=True,
                        bufsize=1,
                    )
                    self._proc = proc
                assert proc.stdout is not None
                for line in proc.stdout:
                    parsed = parse_gpu_line(line)
                    if parsed is None:
                        continue
                    got_line = True
                    with self._gpu_lock:
                        self._gpu = parsed
                        self._gpu_at = time.monotonic()
                    self._gpu_fresh.set()
            except FileNotFoundError:
                if not warned:
                    log.warning("telemetry: %s not found, GPU values will be null", self._gpu_cmd[0])
            except Exception:
                if not warned:
                    log.exception("telemetry: GPU reader failed")
            finally:
                if proc is not None:
                    self._reap(proc)
            if self._stop.is_set():
                break
            if not warned:
                log.warning("telemetry: GPU query ended, restarting it (further restarts are silent)")
                warned = True
            # Restart quickly after a run that worked, slowly if it never does.
            backoff = 1.0 if got_line else min(backoff * 2, 30.0)
            self._stop.wait(backoff)

    def _reap(self, proc: subprocess.Popen) -> None:
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2.0)
            if proc.stdout is not None:
                proc.stdout.close()
        except Exception:
            log.exception("telemetry: could not stop the GPU query process")

    def _kill_child(self) -> None:
        with self._proc_lock:
            proc = self._proc
        if proc is None or proc.poll() is not None:
            return
        try:
            proc.terminate()
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=2.0)
        except Exception:
            log.exception("telemetry: could not stop the GPU query process")


if __name__ == "__main__":  # quick look: python -m livetx.telemetry [seconds]
    import json
    import sys

    seconds = float(sys.argv[1]) if len(sys.argv) > 1 else 3.0
    with Telemetry(".", on_sample=lambda s: print(json.dumps(s), flush=True)):
        time.sleep(seconds)
