"""Per-channel voice activity detection (Silero VAD, CPU) and 48k -> 16k resampling."""
from __future__ import annotations

import numpy as np
import soxr
import torch

SAMPLE_RATE = 16000
WINDOW = 512                      # Silero's fixed window at 16 kHz = 32 ms
WINDOW_S = WINDOW / SAMPLE_RATE


class Resampler:
    """Streaming resampler, one instance per source; int32 (n, ch) in, float32 (m, ch) out at 16 kHz."""

    def __init__(self, rate: int, channels: int):
        self.rate, self.channels = rate, channels
        self._rs = None if rate == SAMPLE_RATE else soxr.ResampleStream(rate, SAMPLE_RATE, channels,
                                                                        dtype="float32", quality="HQ")

    def feed(self, pcm: np.ndarray) -> np.ndarray:
        x = pcm.astype(np.float32) / np.float32(2 ** 31)
        return x if self._rs is None else self._rs.resample_chunk(x)


class Vad:
    """Feed 16 kHz float32 audio of any length; returns one speech probability per 32 ms window."""

    def __init__(self):
        from silero_vad import load_silero_vad
        self.model = load_silero_vad()
        self._buf = np.zeros(0, dtype=np.float32)
        torch.set_num_threads(max(1, min(4, torch.get_num_threads())))

    def feed(self, samples: np.ndarray) -> list[float]:
        self._buf = np.concatenate((self._buf, samples))
        probs = []
        n = len(self._buf) // WINDOW
        with torch.inference_mode():
            for i in range(n):
                w = torch.from_numpy(self._buf[i * WINDOW:(i + 1) * WINDOW])
                probs.append(float(self.model(w, SAMPLE_RATE)))
        self._buf = self._buf[n * WINDOW:]
        return probs

    def reset(self):
        self.model.reset_states()
        self._buf = np.zeros(0, dtype=np.float32)
