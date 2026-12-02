"""Telemetry: parsing, sample shape, CSV behaviour, child-process lifecycle.

The GPU source is replaced by a small fake script in most tests so they do not
depend on the GPU; one test runs the real nvidia-smi and is skipped where it
does not exist.
"""
import csv
import os
import shutil
import sys
import time
from datetime import datetime

import pytest

from livetx import telemetry as tm
from livetx.telemetry import SAMPLE_KEYS, Telemetry, parse_gpu_line

FAKE_GPU = (
    "import sys, time\n"
    "while True:\n"
    "    print('2411, 3003, 14.20, 51, 9', flush=True)\n"
    "    time.sleep(0.05)\n"
)


def fake_cmd(code=FAKE_GPU):
    return [sys.executable, "-c", code]


def wait_for(cond, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.01)
    return False


def pid_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


@pytest.fixture
def zones(tmp_path):
    root = tmp_path / "thermal"
    for i, milli in enumerate([47700, 62500, 44400]):
        (root / f"thermal_zone{i}").mkdir(parents=True)
        (root / f"thermal_zone{i}" / "temp").write_text(f"{milli}\n")
    (root / "cooling_device0").mkdir()
    return root


@pytest.fixture
def tel(tmp_path, zones):
    made = []

    def make(**kw):
        kw.setdefault("interval", 0.05)
        kw.setdefault("gpu_cmd", fake_cmd())
        kw.setdefault("thermal_root", zones)
        t = Telemetry(tmp_path, **kw)
        made.append(t)
        return t

    yield make
    for t in made:
        t.stop()


# ------------------------------------------------------------------- parsing


def test_parse_gpu_line_normal():
    assert parse_gpu_line("396, 3003, 7.38, 41, 4\n") == {
        "gpu_clock_mhz": 396,
        "gpu_clock_max_mhz": 3003,
        "gpu_power_w": 7.38,
        "gpu_temp_c": 41,
        "gpu_util_pct": 4,
    }


def test_parse_gpu_line_types():
    p = parse_gpu_line("2411, 3003, 14, 51, 9")
    assert isinstance(p["gpu_clock_mhz"], int)
    assert isinstance(p["gpu_power_w"], float)
    assert isinstance(p["gpu_temp_c"], int)


def test_parse_gpu_line_na():
    assert parse_gpu_line("[N/A], 3003, [N/A], 41, [N/A]") == {
        "gpu_clock_mhz": None,
        "gpu_clock_max_mhz": 3003,
        "gpu_power_w": None,
        "gpu_temp_c": 41,
        "gpu_util_pct": None,
    }
    assert all(v is None for v in parse_gpu_line("[N/A], [N/A], [N/A], [N/A], [N/A]").values())
    assert parse_gpu_line("N/A, 3003, [Not Supported], 41, nan")["gpu_util_pct"] is None


@pytest.mark.parametrize(
    "line",
    [
        "",
        "\n",
        "396, 3003, 7.38",  # too few columns
        "396, 3003, 7.38, 41, 4, 99",  # too many
        "NVIDIA-SMI has failed because it couldn't communicate with the NVIDIA driver.",
        "Unable to determine the device handle for GPU0: Unknown Error",
    ],
)
def test_parse_gpu_line_not_data(line):
    assert parse_gpu_line(line) is None


def test_gpu_command_is_one_long_running_query():
    cmd = tm.gpu_command(1.0)
    assert cmd[0] == "nvidia-smi"
    assert "--query-gpu=clocks.current.sm,clocks.max.sm,power.draw,temperature.gpu,utilization.gpu" in cmd
    assert "--format=csv,noheader,nounits" in cmd
    assert cmd[-2:] == ["-l", "1"]
    assert "memory" not in " ".join(cmd)  # [N/A] on GB10


def test_read_thermal_zones(zones):
    assert tm.read_thermal_zones(zones) == {
        "thermal_zone0": 47.7,
        "thermal_zone1": 62.5,
        "thermal_zone2": 44.4,
    }
    (zones / "thermal_zone1" / "temp").write_text("garbage")
    assert "thermal_zone1" not in tm.read_thermal_zones(zones)
    assert tm.read_thermal_zones(zones / "missing") == {}


def test_zone_order_is_numeric(tmp_path):
    for i in (10, 2, 0):
        (tmp_path / f"thermal_zone{i}").mkdir()
        (tmp_path / f"thermal_zone{i}" / "temp").write_text("40000")
    assert list(tm.read_thermal_zones(tmp_path)) == ["thermal_zone0", "thermal_zone2", "thermal_zone10"]


# -------------------------------------------------------------------- samples


def test_sample_keys_and_values(tel):
    t = tel()
    t.start()
    assert wait_for(lambda: t.latest is not None and t.latest["gpu_clock_mhz"] is not None)
    s = t.latest
    assert tuple(s) == SAMPLE_KEYS
    assert set(s) == {
        "wall", "gpu_clock_mhz", "gpu_clock_max_mhz", "gpu_power_w", "gpu_temp_c",
        "gpu_util_pct", "zones_c", "zone_max_c", "mem_total_gb", "mem_available_gb",
        "proc_rss_gb", "disk_free_gb", "uptime_s", "load1",
    }  # exactly the `telemetry` event of docs/INTERFACE.md, without `type`
    assert (s["gpu_clock_mhz"], s["gpu_clock_max_mhz"], s["gpu_power_w"]) == (2411, 3003, 14.2)
    assert (s["gpu_temp_c"], s["gpu_util_pct"]) == (51, 9)
    assert s["zones_c"] == {"thermal_zone0": 47.7, "thermal_zone1": 62.5, "thermal_zone2": 44.4}
    assert s["zone_max_c"] == 62.5
    assert 0 < s["mem_available_gb"] <= s["mem_total_gb"]
    assert 0 < s["proc_rss_gb"] < s["mem_total_gb"]
    assert s["disk_free_gb"] > 0 and t.disk_total_gb >= s["disk_free_gb"]
    assert s["uptime_s"] > 0 and s["load1"] >= 0


def test_wall_is_iso_zurich_with_milliseconds(tel):
    s = tel().sample()
    wall = s["wall"]
    # 2026-12-02T14:05:12.000+01:00
    assert len(wall) == 29 and wall[10] == "T" and wall[19] == "." and wall[23] in "+-"
    parsed = datetime.fromisoformat(wall)
    assert parsed.utcoffset().total_seconds() in (3600, 7200)  # CET / CEST
    assert abs(parsed.timestamp() - time.time()) < 5
    assert tel(tz="UTC").sample()["wall"].endswith("+00:00")


def test_missing_sources_give_none(tmp_path):
    t = Telemetry(
        tmp_path / "does" / "not" / "exist",
        interval=0.05,
        gpu_cmd=["/nonexistent/nvidia-smi"],
        thermal_root=tmp_path / "nothing",
    )
    t.start()
    try:
        assert wait_for(lambda: t.latest is not None)
        s = t.latest
        assert tuple(s) == SAMPLE_KEYS
        assert s["gpu_clock_mhz"] is None and s["gpu_power_w"] is None
        assert s["zones_c"] == {} and s["zone_max_c"] is None
        assert s["disk_free_gb"] is None
    finally:
        t.stop()


def test_bad_timezone_does_not_raise(tmp_path):
    t = Telemetry(tmp_path, tz="Not/AZone", gpu_cmd=fake_cmd())
    assert datetime.fromisoformat(t.sample()["wall"]).utcoffset() is not None


def test_on_sample_called_and_exceptions_are_contained(tel):
    seen = []

    def cb(sample):
        seen.append(sample)
        raise RuntimeError("consumer bug")

    t = tel(on_sample=cb)
    t.start()
    assert wait_for(lambda: len(seen) >= 3)  # still sampling after the callback raised
    assert seen[-1]["wall"] > seen[0]["wall"]


def test_stale_gpu_values_are_dropped(tel):
    t = tel(gpu_cmd=fake_cmd("print('2411, 3003, 14.20, 51, 9', flush=True)\nimport time; time.sleep(60)"))
    t.start()
    assert wait_for(lambda: t.latest is not None and t.latest["gpu_clock_mhz"] == 2411)
    t._gpu_at -= 10  # pretend the last line is 10 s old
    assert t.sample()["gpu_clock_mhz"] is None


# ------------------------------------------------------------------------ CSV


def read_csv(path):
    with open(path, newline="") as f:
        return list(csv.reader(f))


def test_csv_header_rows_and_append_after_restart(tel, tmp_path):
    path = tmp_path / "session" / "telemetry.csv"  # parent dir is created
    t = tel()
    t.start()
    t.start_csv(path)
    assert wait_for(lambda: path.exists() and len(read_csv(path)) >= 3)
    t.stop_csv()
    rows = read_csv(path)
    header = rows[0]
    assert header == [
        "wall", "gpu_clock_mhz", "gpu_clock_max_mhz", "gpu_power_w", "gpu_temp_c",
        "gpu_util_pct", "zone_max_c", "mem_total_gb", "mem_available_gb", "proc_rss_gb",
        "disk_free_gb", "uptime_s", "load1",
        "thermal_zone0_c", "thermal_zone1_c", "thermal_zone2_c",
    ]
    n = len(rows)
    assert all(len(r) == len(header) for r in rows)
    first = dict(zip(header, rows[1]))
    assert first["thermal_zone1_c"] == "62.5" and first["zone_max_c"] == "62.5"
    datetime.fromisoformat(first["wall"])

    # no rows while no CSV is active
    time.sleep(0.2)
    assert len(read_csv(path)) == n

    # same instance, same file again: appended, header not repeated
    t.start_csv(path)
    assert wait_for(lambda: len(read_csv(path)) >= n + 2)
    t.stop()  # stop() also closes the CSV
    rows = read_csv(path)
    n2 = len(rows)
    assert sum(r == header for r in rows) == 1

    # a new process/instance after a restart: still one header, rows appended
    t2 = tel()
    t2.start()
    t2.start_csv(path)
    assert wait_for(lambda: len(read_csv(path)) >= n2 + 2)
    t2.stop()
    rows = read_csv(path)
    assert sum(r == header for r in rows) == 1
    assert all(len(r) == len(header) for r in rows)
    walls = [r[0] for r in rows[1:]]
    assert walls == sorted(walls)


def test_csv_rows_are_flushed_immediately(tel, tmp_path):
    path = tmp_path / "telemetry.csv"
    t = tel()
    t.start()
    t.start_csv(path)
    # read through a second handle while the writer still has the file open
    assert wait_for(lambda: len(read_csv(path)) >= 2)
    assert t._csv_file is not None and not t._csv_file.closed


def test_csv_gpu_none_is_empty_cell(tel, tmp_path):
    path = tmp_path / "telemetry.csv"
    t = tel(gpu_cmd=fake_cmd("import time\nwhile True:\n    print('[N/A], 3003, [N/A], 41, 4', flush=True)\n    time.sleep(0.05)\n"))
    t.start()
    assert wait_for(lambda: t.latest is not None and t.latest["gpu_temp_c"] == 41)
    t.start_csv(path)
    assert wait_for(lambda: len(read_csv(path)) >= 2)
    t.stop()
    rows = read_csv(path)
    row = dict(zip(rows[0], rows[-1]))
    assert row["gpu_clock_mhz"] == "" and row["gpu_power_w"] == ""
    assert row["gpu_clock_max_mhz"] == "3003" and row["gpu_temp_c"] == "41"


def test_csv_existing_header_is_kept(tel, tmp_path, zones):
    """Appending to a file whose header differs (other zones, other order)."""
    path = tmp_path / "telemetry.csv"
    old_header = ["wall", "thermal_zone1_c", "gpu_power_w", "thermal_zone9_c", "legacy"]
    path.write_text(",".join(old_header) + "\n2026-01-01T00:00:00.000+01:00,50.0,8.0,40.0,x")  # no final newline
    t = tel()
    t.start()
    t.start_csv(path)
    assert wait_for(lambda: len(read_csv(path)) >= 4)
    t.stop()
    rows = read_csv(path)
    assert rows[0] == old_header
    assert rows[1] == ["2026-01-01T00:00:00.000+01:00", "50.0", "8.0", "40.0", "x"]
    assert all(len(r) == len(old_header) for r in rows)
    last = dict(zip(old_header, rows[-1]))
    assert last["thermal_zone1_c"] == "62.5" and last["gpu_power_w"] == "14.2"
    assert last["thermal_zone9_c"] == "" and last["legacy"] == ""


def test_csv_empty_existing_file_gets_header(tel, tmp_path):
    path = tmp_path / "telemetry.csv"
    path.touch()
    t = tel()
    t.start_csv(path)
    t.stop_csv()
    assert read_csv(path)[0][0] == "wall"


def test_csv_unwritable_path_does_not_raise(tel, tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    t = tel()
    t.start()
    t.start_csv(blocker / "sub" / "telemetry.csv")  # parent is a file
    assert wait_for(lambda: t.latest is not None)
    t.stop_csv()


# ------------------------------------------------------------ child lifecycle


def test_stop_terminates_child(tel):
    t = tel()
    t.start()
    assert wait_for(lambda: t._proc is not None and t.latest is not None)
    proc = t._proc
    assert proc.poll() is None and pid_alive(proc.pid)
    t.stop()
    assert proc.poll() is not None
    assert not t._sampler and not t._gpu_thread
    latest = t.latest
    time.sleep(0.2)
    assert t.latest is latest  # no more samples after stop


def test_child_is_restarted_when_it_dies(tel):
    t = tel()
    t.start()
    assert wait_for(lambda: t._proc is not None and t.latest is not None)
    first = t._proc
    first.kill()
    assert wait_for(lambda: t._proc is not first and t._proc.poll() is None, timeout=6)
    t._gpu_at = 0.0
    assert wait_for(lambda: t._gpu_at > 0)  # the new child delivers values
    second = t._proc
    t.stop()
    assert second.poll() is not None


def test_start_and_stop_are_idempotent(tel):
    t = tel()
    t.stop()  # before start
    t.start()
    t.start()
    assert wait_for(lambda: t._proc is not None)
    proc = t._proc
    t.stop()
    t.stop()
    assert proc.poll() is not None


def test_restart_same_instance(tel):
    t = tel()
    t.start()
    assert wait_for(lambda: t.latest is not None)
    t.stop()
    t.latest = None
    t.start()
    assert wait_for(lambda: t.latest is not None and t.latest["gpu_clock_mhz"] == 2411)


@pytest.mark.skipif(shutil.which("nvidia-smi") is None, reason="nvidia-smi not installed")
def test_real_nvidia_smi(tmp_path):
    """The real long-running query: values arrive, and stop() ends the process."""
    t = Telemetry(tmp_path)
    t.start()
    try:
        assert wait_for(lambda: t._proc is not None and t._gpu_at > 0, timeout=10)
        proc = t._proc
        assert proc.args[0] == "nvidia-smi"
        s = t.sample()
        assert tuple(s) == SAMPLE_KEYS
        # every GPU field is a number or None ([N/A]); the max clock is known on any GPU we care about
        for key in ("gpu_clock_mhz", "gpu_clock_max_mhz", "gpu_power_w", "gpu_temp_c", "gpu_util_pct"):
            assert s[key] is None or isinstance(s[key], (int, float))
    finally:
        t.stop()
    assert proc.poll() is not None
    assert not pid_alive(proc.pid)
