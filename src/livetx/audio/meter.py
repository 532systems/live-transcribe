"""Level metering and audio alarms (silence, clipping, identical channels)."""
from __future__ import annotations

import numpy as np

FULL = float(2 ** 31)


def db(x: float) -> float:
    return float(20 * np.log10(max(x, 1e-10)))


class Meter:
    """Feed int32 blocks; every `window_s` it yields one levels dict and tracks alarm state.

    Alarms (per channel unless noted), each a bool in `alarms`:
      silence[ch]  - RMS below silence_dbfs for longer than silence_alarm_s
      clip[ch]     - a sample at or above clip_dbfs within the last clip_hold_s
      mono         - both channels sample-identical for mono_s while not silent
                     (the receiver is in mono mode: the same signal on both channels)
    """

    def __init__(self, rate: int, channels: int, silence_dbfs=-75.0, silence_alarm_s=10.0, clip_dbfs=-0.5,
                 window_s=0.1, clip_hold_s=3.0, mono_s=2.0):
        self.rate, self.channels = rate, channels
        self.silence_dbfs, self.silence_alarm_s = silence_dbfs, silence_alarm_s
        self.clip_level = 10 ** (clip_dbfs / 20) * FULL
        self.window = int(rate * window_s)
        self.clip_hold_s, self.mono_s = clip_hold_s, mono_s
        self.t = 0.0                                   # seconds of audio seen
        self._n = 0
        self._sumsq = np.zeros(channels)
        self._peak = np.zeros(channels)
        self._clips = np.zeros(channels, dtype=int)
        self._identical = True
        self.silent_for = np.zeros(channels)
        self.last_clip_t = np.full(channels, -1e9)
        self.clip_total = np.zeros(channels, dtype=int)
        self.identical_for = 0.0
        self.alarms = {"silence": [False] * channels, "clip": [False] * channels, "mono": False}

    def feed(self, pcm: np.ndarray) -> list[dict]:
        out = []
        i = 0
        while i < len(pcm):
            part = pcm[i:i + self.window - self._n]
            i += len(part)
            x = part.astype(np.float64)
            self._sumsq += (x * x).sum(axis=0)
            a = np.abs(x)
            self._peak = np.maximum(self._peak, a.max(axis=0))
            self._clips += (a >= self.clip_level).sum(axis=0)
            if self.channels > 1 and self._identical:
                self._identical = bool(np.array_equal(part[:, 0], part[:, 1]))
            self._n += len(part)
            if self._n >= self.window:
                out.append(self._emit())
        return out

    def _emit(self) -> dict:
        dur = self._n / self.rate
        self.t += dur
        rms = [db(np.sqrt(s / self._n) / FULL) for s in self._sumsq]
        peak = [db(p / FULL) for p in self._peak]
        for ch in range(self.channels):
            self.silent_for[ch] = self.silent_for[ch] + dur if rms[ch] < self.silence_dbfs else 0.0
            if self._clips[ch]:
                self.last_clip_t[ch] = self.t
                self.clip_total[ch] += int(self._clips[ch])
        loud = max(rms) >= self.silence_dbfs
        if self.channels > 1 and self._identical and loud:
            self.identical_for += dur
        elif loud:
            self.identical_for = 0.0
        self.alarms = {
            "silence": [bool(s >= self.silence_alarm_s) for s in self.silent_for],
            "clip": [bool(self.t - t <= self.clip_hold_s) for t in self.last_clip_t],
            "mono": bool(self.identical_for >= self.mono_s),
        }
        levels = {"rms": [round(v, 1) for v in rms], "peak": [round(v, 1) for v in peak],
                  "clips": [int(c) for c in self.clip_total], "silent_for": [round(float(s), 1) for s in self.silent_for]}
        self._n = 0
        self._sumsq[:] = 0
        self._peak[:] = 0
        self._clips[:] = 0
        self._identical = True
        return levels
