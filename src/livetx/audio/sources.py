"""Audio sources. Both deliver int32 PCM blocks (frames, channels), left-justified,
at the source's native rate, and keep the timeline running in real time:

* AlsaSource - `arecord` subprocess on the raw hardware device. If the device
  disappears it retries until it is back and delivers silence in the meantime,
  so audio time keeps tracking wall-clock time across an unplug.
* FileSource - WAV/FLAC/MP3 replayed at real-time speed (or faster for tests),
  silent until play() is called so that the file starts together with the session.
"""
from __future__ import annotations

import logging
import subprocess
import threading
import time
from dataclasses import dataclass

import numpy as np
import soundfile as sf

log = logging.getLogger(__name__)

BLOCK_S = 0.02
_FORMATS = {"S16_LE": (2, "<i2", 16), "S24_3LE": (3, None, 8), "S32_LE": (4, "<i4", 0)}


@dataclass
class Block:
    pcm: np.ndarray        # int32 (frames, channels)
    mono: float            # time.monotonic() when the block became available
    gap: bool = False      # True if this is filler silence (device absent / file ended)


def decode_pcm(buf: bytes, fmt: str, channels: int) -> np.ndarray:
    """Raw interleaved little-endian PCM -> int32 (frames, channels), left-justified."""
    width, dtype, shift = _FORMATS[fmt]
    if fmt == "S24_3LE":
        raw = np.frombuffer(buf, dtype=np.uint8).reshape(-1, 3)
        out = np.zeros((raw.shape[0], 4), dtype=np.uint8)
        out[:, 1:] = raw                       # value << 8; the top byte carries the sign
        return out.view("<i4").reshape(-1, channels)
    x = np.frombuffer(buf, dtype=dtype).astype(np.int32)
    return (x << shift).reshape(-1, channels)


class AlsaSource:
    def __init__(self, device: str, rate: int, channels: int, fmt: str = "S24_3LE", retry_s: float = 0.5):
        if fmt not in _FORMATS:
            raise ValueError(f"unsupported sample format {fmt}")
        self.device, self.rate, self.channels, self.fmt = device, rate, channels, fmt
        self.retry_s = retry_s
        self.frames = int(rate * BLOCK_S)
        self.block_bytes = self.frames * channels * _FORMATS[fmt][0]
        self.status = "starting"       # starting | ok | disconnected
        self.overruns = 0
        self.reconnects = 0
        self.last_error = ""
        self._seen_errors: set[str] = set()            # logged since the device was last working
        self._proc: subprocess.Popen | None = None
        self._next_try = 0.0
        self._next_gap = 0.0
        self._stopped = False

    def describe(self) -> str:
        return f"{self.device} ({self.rate} Hz, {self.channels} ch, {self.fmt})"

    def _spawn(self) -> bool:
        cmd = ["arecord", "-q", "-D", self.device, "-f", self.fmt, "-r", str(self.rate), "-c", str(self.channels),
               "-t", "raw", "--buffer-time=500000", "--period-time=20000"]
        try:
            self._proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0)
        except OSError as e:
            self.last_error = str(e)
            return False
        threading.Thread(target=self._watch_stderr, args=(self._proc,), daemon=True).start()
        return True

    def _watch_stderr(self, proc: subprocess.Popen):
        for line in proc.stderr:
            text = line.decode(errors="replace").strip()
            if not text:
                continue
            if "overrun" in text.lower():
                self.overruns += 1
                log.warning("ALSA overrun #%d: %s", self.overruns, text)
            else:
                if text not in self._seen_errors:      # while the device is absent the same lines repeat twice a second
                    if len(self._seen_errors) < 50:
                        self._seen_errors.add(text)
                    log.info("arecord: %s", text)
                self.last_error = text

    def _read_exact(self, n: int) -> bytes | None:
        buf = bytearray()
        while len(buf) < n:
            chunk = self._proc.stdout.read(n - len(buf))
            if not chunk:
                return None
            buf += chunk
        return bytes(buf)

    def read(self) -> Block | None:
        """Blocking. Returns real audio, or filler silence while the device is absent."""
        while not self._stopped:
            now = time.monotonic()
            if self._proc is None and now >= self._next_try:
                self._next_try = now + self.retry_s
                if self._spawn():
                    data = self._read_exact(self.block_bytes)      # first block confirms the device opened
                    if data is not None:
                        if self.status == "disconnected":
                            self.reconnects += 1
                            log.info("audio device reconnected")
                        self.status = "ok"
                        self._seen_errors.clear()
                        return Block(decode_pcm(data, self.fmt, self.channels), time.monotonic())
                    self._drop_proc()
            if self._proc is not None:
                data = self._read_exact(self.block_bytes)
                if data is not None:
                    return Block(decode_pcm(data, self.fmt, self.channels), time.monotonic())
                log.warning("audio device lost: %s", self.last_error or "arecord ended")
                self._drop_proc()
                self._next_gap = time.monotonic()
            # device absent: deliver silence in real time so the session clock keeps running
            if self.status != "disconnected":
                self.status = "disconnected"
                self._next_gap = time.monotonic()
            self._next_gap += BLOCK_S
            delay = self._next_gap - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            return Block(np.zeros((self.frames, self.channels), dtype=np.int32), time.monotonic(), gap=True)
        return None

    def _drop_proc(self):
        if self._proc is not None:
            try:
                self._proc.kill()
                self._proc.wait(timeout=2)
            except Exception:
                pass
            self._proc = None

    def close(self):
        self._stopped = True
        self._drop_proc()


class FileSource:
    def __init__(self, path: str, speed: float = 1.0, loop: bool = False):
        self.path = str(path)
        self.f = sf.SoundFile(self.path)
        self.rate, self.channels = self.f.samplerate, self.f.channels
        self.speed, self.loop = speed, loop
        self.frames = int(self.rate * BLOCK_S)
        self.status = "ok"             # ok | eof
        self.overruns = 0
        self.reconnects = 0
        self.last_error = ""
        self.playing = False           # silence until play(): the file starts with the session
        self._t0 = None
        self._delivered = 0
        self._stopped = False

    def describe(self) -> str:
        return f"file {self.path} ({self.rate} Hz, {self.channels} ch, x{self.speed:g})"

    def play(self):
        """Start (or restart) the file from the beginning."""
        self.f.seek(0)
        self.status = "ok"
        self.playing = True

    def read(self) -> Block | None:
        if self._stopped:
            return None
        if self._t0 is None:
            self._t0 = time.monotonic()
        gap = False
        live = self.playing and self.status == "ok"
        pcm = self._read(self.frames) if live else np.zeros((0, self.channels), dtype=np.int32)
        if len(pcm) < self.frames:
            if self.loop and live:
                self.f.seek(0)
                pcm = np.concatenate((pcm, self._read(self.frames - len(pcm))))
            else:
                if self.playing:
                    self.status = "eof"
                pad = np.zeros((self.frames - len(pcm), self.channels), dtype=np.int32)
                gap = len(pcm) == 0
                pcm = np.concatenate((pcm.reshape(-1, self.channels), pad))
        self._delivered += self.frames
        delay = self._t0 + self._delivered / self.rate / self.speed - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        return Block(pcm, time.monotonic(), gap=gap)

    def _read(self, n: int) -> np.ndarray:
        # read as float: libsndfile returns zeros when a float file is read as integers
        x = self.f.read(n, dtype="float32", always_2d=True).astype(np.float64)
        return np.clip(np.rint(x * 2 ** 31), -2 ** 31, 2 ** 31 - 1).astype(np.int32)

    def close(self):
        self._stopped = True
        self.f.close()


def make_source(cfg):
    a = cfg.audio
    if a.source == "file":
        return FileSource(cfg.path(a.file), speed=a.file_speed, loop=a.file_loop)
    return AlsaSource(a.device, a.sample_rate, a.channels, a.sample_format)
