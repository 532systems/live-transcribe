"""Raw audio recording to FLAC, rotated on the session clock.

Files are named `audio_<index>_<start ms>.flac`; <start ms> is the session time
of the file's first sample, so a file plus an offset maps directly onto
segment timestamps for a later offline pass.
"""
from __future__ import annotations

import logging
from pathlib import Path

import numpy as np
import soundfile as sf

log = logging.getLogger(__name__)


class Recorder:
    @property
    def t(self) -> float:
        """Session time of the next sample to be written."""
        return self.start_t + self.frames_total / self.rate

    def __init__(self, directory: Path, rate: int, channels: int, rotate_s: float, start_t: float = 0.0,
                 on_file=None):
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.rate, self.channels = rate, channels
        self.rotate_frames = int(rotate_s * rate)
        self.on_file = on_file                 # callback(path, start_t) when a file is opened
        self.start_t = start_t
        self.index = len(list(self.dir.glob("audio_*.flac")))
        self.frames_total = 0
        self._f: sf.SoundFile | None = None
        self._frames_in_file = 0
        self._since_flush = 0

    def _open(self):
        path = self.dir / f"audio_{self.index:03d}_{int(round(self.t * 1000)):09d}.flac"
        self._f = sf.SoundFile(path, "w", samplerate=self.rate, channels=self.channels, format="FLAC",
                               subtype="PCM_24")
        self._frames_in_file = 0
        self.index += 1
        log.info("recording to %s", path.name)
        if self.on_file:
            self.on_file(path, self.t)

    def write(self, pcm: np.ndarray):
        i = 0
        while i < len(pcm):
            if self._f is None:
                self._open()
            n = min(len(pcm) - i, self.rotate_frames - self._frames_in_file)
            self._f.write(pcm[i:i + n])
            i += n
            self._frames_in_file += n
            self.frames_total += n
            self._since_flush += n
            if self._frames_in_file >= self.rotate_frames:
                self._f.close()
                self._f = None
        if self._f is not None and self._since_flush >= self.rate:      # at most ~1 s lost on a crash
            self._f.flush()
            self._since_flush = 0

    def close(self):
        if self._f is not None:
            self._f.close()
            self._f = None
