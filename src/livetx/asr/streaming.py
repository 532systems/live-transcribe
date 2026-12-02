"""Incremental cache-aware streaming recognition with NeMo.

NeMo ships a streaming buffer that works on whole files. For a live source we
need the same thing fed sample by sample, so this module re-implements the
two stateful parts:

* IncrementalMel   - log-mel features computed as audio arrives, identical to
                     what the model's preprocessor produces on the full signal.
* StreamingRecognizer - one cache-aware encoder/decoder stream per audio
                     channel, stepped whenever a full chunk of features exists.

A stream is open()ed at speech start, feed()s audio while it lasts and is
close()d by the engine after a long silence. Two measured facts decide when:
a stream carried across a language switch loses the first
phrase in the new language, and a stream that starts right on a word garbles
that word. So the engine keeps a stream through short pauses and starts a new
one only after a long silence, with a second of room sound in front.

Token times are seconds since the first sample fed after open().
"""
from __future__ import annotations

import copy
import logging
import threading
import time
from dataclasses import dataclass, field

import numpy as np
import torch

log = logging.getLogger(__name__)

SAMPLE_RATE = 16000
FRAME_S = 0.08                      # one encoder output frame
# The model emits a token some time after the word was spoken. Measured against forced alignment on
# two read recordings from the wireless microphones: median 0.32 s after the word
# start (5th-95th percentile 0.1-0.6 s), nearly the same at 320, 560 and 1120 ms chunks.
EMISSION_LAG_S = 0.32
RIGHT_CONTEXT = {320: 3, 560: 6, 1120: 13}
PROMPTS = {"de": "de-DE", "en": "en-US", "auto": "auto"}
LANG_TAG_TO_CODE = {"de-DE": "de", "en-US": "en", "en-GB": "en"}


class IncrementalMel:
    """Streaming log-mel front end matching the model preprocessor frame for frame."""

    CTX = 2  # frames of left context recomputed each call to hide edge effects

    def __init__(self, preprocessor, device):
        self.pre = preprocessor
        self.device = device
        f = preprocessor.featurizer
        self.hop = int(f.hop_length)
        self.half = int(f.n_fft) // 2
        self.audio = np.zeros(0, dtype=np.float32)
        self.audio_start = 0        # global sample index of self.audio[0]
        self.n_samples = 0          # total samples received
        self.n_frames = 0           # total frames produced

    def feed(self, samples: np.ndarray) -> torch.Tensor | None:
        """Append 16 kHz float32 samples; return new frames (n_mels, T) or None."""
        self.audio = np.concatenate((self.audio, samples.astype(np.float32, copy=False)))
        self.n_samples += len(samples)
        last = (self.n_samples - self.half) // self.hop       # last frame fully covered by real audio
        if last < self.n_frames:
            return None
        first_ctx = max(0, self.n_frames - self.CTX)
        seg_start = first_ctx * self.hop
        seg = self.audio[seg_start - self.audio_start:]
        x = torch.from_numpy(seg).to(self.device).unsqueeze(0)
        feats, _ = self.pre(input_signal=x, length=torch.tensor([x.shape[1]], device=self.device))
        new = feats[0, :, self.n_frames - first_ctx: last - first_ctx + 1]
        self.n_frames = last + 1
        # keep only what the next call needs
        keep_from = max(0, self.n_frames - self.CTX) * self.hop - self.half
        keep_from = max(keep_from, self.audio_start)
        self.audio = self.audio[keep_from - self.audio_start:]
        self.audio_start = keep_from
        return new


@dataclass
class Token:
    id: int
    piece: str
    t: float                        # seconds since the utterance stream was opened


@dataclass
class StepResult:
    channel: int
    tokens: list[Token]             # all tokens of the utterance so far
    n_new: int                      # how many of them are new in this step
    audio_end: float                # seconds of utterance audio covered by this step
    compute_s: float
    language: str | None = None     # set once the model has emitted a language tag


@dataclass
class _Stream:
    mel: IncrementalMel
    generation: int
    prompt: int = 0                        # index of this stream's language prompt
    feats: torch.Tensor | None = None      # (n_mels, T) frames not yet dropped
    feats_start: int = 0                   # frame index of feats[:, 0]
    idx: int = 0                           # frame index where the next chunk starts
    step: int = 0
    cache: tuple | None = None
    hyps: list | None = None
    pred: list | None = None
    tokens: list[Token] = field(default_factory=list)
    language: str | None = None


class StreamingRecognizer:
    def __init__(self, model_path: str, n_channels: int = 2, chunk_ms: int = 560, language: str = "de",
                 boost_phrases: list[str] | None = None, boost_alpha: float = 1.0, device: str = "cuda"):
        import nemo.collections.asr as nemo_asr
        from nemo.utils import logging as nemo_logging
        from omegaconf import OmegaConf, open_dict

        nemo_logging.setLevel(logging.ERROR)
        t0 = time.monotonic()
        self.device = torch.device(device)
        self.model = nemo_asr.models.ASRModel.restore_from(str(model_path), map_location=self.device).eval()
        self.lock = threading.RLock()
        # preprocessor without dither/padding, as NeMo's own streaming buffer does
        cfg = copy.deepcopy(self.model._cfg)
        OmegaConf.set_struct(cfg.preprocessor, False)
        cfg.preprocessor.dither = 0.0
        cfg.preprocessor.pad_to = 0
        self.pre = self.model.from_config_dict(cfg.preprocessor).to(self.device).eval()
        self.boost_active = False
        self.boost_backend = None
        self._base_decoding = copy.deepcopy(self.model.cfg.decoding)
        self._open_dict = open_dict
        self.lang_tag_ids = {}
        for i, piece in enumerate(self.model.tokenizer.vocab):
            if len(piece) == 7 and piece[0] == "<" and piece[-1] == ">" and piece[3] == "-":
                self.lang_tag_ids[i] = piece[1:-1]
        self.n_channels = n_channels
        self.generation = 0             # bumped on chunk-size change; older streams must be reopened
        self.streams: list[_Stream | None] = [None] * n_channels
        self.set_language(language)
        self.set_chunk_ms(chunk_ms)
        self._warm_up(boost_phrases if boost_alpha > 0 else None, boost_alpha)
        self.load_s = time.monotonic() - t0
        log.info("streaming model ready in %.1fs (boosting=%s)", self.load_s, self.boost_backend or "off")

    # ------------------------------------------------------------------ setup
    def _set_boosting(self, phrases, alpha, use_triton):
        dec = copy.deepcopy(self._base_decoding)
        if phrases:
            with self._open_dict(dec):
                dec.strategy = "greedy_batch"
                dec.greedy.boosting_tree = {"key_phrases_list": list(phrases), "use_triton": use_triton}
                dec.greedy.boosting_tree_alpha = float(alpha)
        self.model.change_decoding_strategy(dec)
        self.model.decoding.set_strip_lang_tags(False)

    def _warm_up(self, phrases, alpha):
        """Run one real utterance so the first live phrase is not slow, and so that a broken
        boosting set-up shows now rather than in front of the audience.

        NeMo's boosting tree has two implementations: a GPU kernel compiled through Triton (needs
        gcc and the Python development headers at start-up) and plain PyTorch (about 6 ms slower
        per step). Try them in that order, then no boosting.
        """
        noise = (np.random.default_rng(0).standard_normal(2 * SAMPLE_RATE) * 0.01).astype(np.float32)
        options = [("triton", True), ("pytorch", False)] if phrases else []
        for backend, use_triton in options + [(None, None)]:
            try:
                self._set_boosting(phrases if backend else None, alpha, use_triton)
                self.open(0)
                self.feed(0, noise)
                self.close(0)
                self.boost_backend, self.boost_active = backend, backend is not None
                return
            except Exception as e:
                self.streams[0] = None
                log.warning("decoder set-up with boosting=%s failed (%s: %s)", backend, type(e).__name__,
                            str(e).splitlines()[0][:200] if str(e) else "")
        raise RuntimeError("the streaming decoder does not run even without phrase boosting")

    def set_language(self, language: str):
        """Default language of streams opened from now on ("de", "en" or "auto")."""
        with self.lock:
            self._prompt_index(language)
            self.language = language

    def _prompt_index(self, language: str) -> int:
        return int(self.model.cfg.model_defaults.prompt_dictionary[PROMPTS[language]])

    def set_chunk_ms(self, chunk_ms: int):
        """Switch chunk size. Streams opened before the switch become stale (see is_stale)."""
        if chunk_ms not in RIGHT_CONTEXT:
            raise ValueError(f"unsupported chunk size {chunk_ms}")
        with self.lock:
            self.model.encoder.set_default_att_context_size(att_context_size=[56, RIGHT_CONTEXT[chunk_ms]])
            self.scfg = self.model.encoder.streaming_cfg
            self.chunk_ms = chunk_ms
            self.generation += 1

    # ------------------------------------------------------------------ utterances
    def open(self, channel: int, language: str | None = None):
        """Start a fresh stream on a channel. Each stream has its own language prompt, so two
        microphones can carry different languages at the same time."""
        with self.lock:
            self.streams[channel] = _Stream(mel=IncrementalMel(self.pre, self.device), generation=self.generation,
                                            prompt=self._prompt_index(language or self.language))

    def is_open(self, channel: int) -> bool:
        return self.streams[channel] is not None

    def is_stale(self, channel: int) -> bool:
        st = self.streams[channel]
        return st is not None and st.generation != self.generation

    def feed(self, channel: int, samples: np.ndarray) -> list[StepResult]:
        """Feed 16 kHz mono float32 audio to the open stream; run every step that is ready."""
        out = []
        with self.lock, torch.inference_mode():
            st = self.streams[channel]
            if st is None or st.generation != self.generation:
                return out
            self._append(st, samples)
            while (r := self._step(channel, st, flush=False)) is not None:
                out.append(r)
        return out

    def close(self, channel: int) -> StepResult | None:
        """Flush and discard the stream. Returns the last result (tokens complete) or None."""
        with self.lock, torch.inference_mode():
            st = self.streams[channel]
            self.streams[channel] = None
            if st is None or st.generation != self.generation or st.mel.n_samples == 0:
                return None
            # one chunk of silence so the tail of the speech clears the look-ahead, then flush
            self._append(st, np.zeros(int(SAMPLE_RATE * self.chunk_ms / 1000) + 2 * st.mel.half, dtype=np.float32))
            last = None
            while (r := self._step(channel, st, flush=False)) is not None:
                last = r
            r = self._step(channel, st, flush=True)
            return r or last or StepResult(channel, st.tokens, 0, st.mel.n_samples / SAMPLE_RATE, 0.0, st.language)

    def _append(self, st: _Stream, samples: np.ndarray):
        new = st.mel.feed(samples)
        if new is not None:
            st.feats = new if st.feats is None else torch.cat((st.feats, new), dim=1)

    def _step(self, channel: int, st: _Stream, flush: bool) -> StepResult | None:
        c = self.scfg
        first = st.step == 0
        chunk = c.chunk_size[0 if first else 1]
        shift = c.shift_size[0 if first else 1]
        pec = c.pre_encode_cache_size[0 if first else 1]
        avail = st.mel.n_frames - st.idx
        if st.feats is None or (avail < chunk and not flush) or (flush and avail < self.model.encoder.subsampling_factor):
            return None
        t0 = time.perf_counter()
        a = st.idx - pec - st.feats_start
        x = st.feats[:, max(a, 0): st.idx + min(chunk, avail) - st.feats_start]
        if a < 0:
            x = torch.nn.functional.pad(x, (-a, 0))
        x = x.unsqueeze(0)
        if st.cache is None:
            st.cache = self.model.encoder.get_initial_cache_state(batch_size=1)
        n_before = len(st.tokens)
        self.model._inference_prompt_index = st.prompt      # what set_inference_prompt() sets; per stream here
        pred, _, c1, c2, c3, hyps = self.model.conformer_stream_step(
            processed_signal=x,
            processed_signal_length=torch.tensor([x.shape[-1]], device=self.device),
            cache_last_channel=st.cache[0], cache_last_time=st.cache[1], cache_last_channel_len=st.cache[2],
            keep_all_outputs=flush,
            previous_hypotheses=st.hyps, previous_pred_out=st.pred,
            drop_extra_pre_encoded=0 if first else c.drop_extra_pre_encoded,
            return_transcription=False,
        )
        st.cache, st.hyps, st.pred = (c1, c2, c3), hyps, pred
        st.idx += shift
        st.step += 1
        hyp = hyps[0]
        if len(hyp.y_sequence) > n_before:             # convert only what is new: a stream can run for minutes
            ids = torch.as_tensor(hyp.y_sequence)[n_before:].tolist()
            frames = torch.as_tensor(hyp.timestamp)[n_before:].tolist()
            pieces = self.model.tokenizer.ids_to_tokens(ids)
            for tid, piece, frame in zip(ids, pieces, frames):
                if tid in self.lang_tag_ids:
                    tag = self.lang_tag_ids[tid]
                    st.language = LANG_TAG_TO_CODE.get(tag, tag[:2])
                st.tokens.append(Token(tid, piece, frame * FRAME_S))
        keep = st.idx - c.pre_encode_cache_size[1]      # drop features no later step needs
        if keep > st.feats_start:
            st.feats = st.feats[:, keep - st.feats_start:]
            st.feats_start = keep
        if self.device.type == "cuda":
            torch.cuda.synchronize()
        return StepResult(channel=channel, tokens=st.tokens, n_new=len(st.tokens) - n_before,
                          audio_end=min(st.idx * st.mel.hop, st.mel.n_samples) / SAMPLE_RATE,
                          compute_s=time.perf_counter() - t0, language=st.language)

    def text(self, tokens: list[Token]) -> str:
        """Decode tokens to text, dropping language tags."""
        ids = [t.id for t in tokens if t.id not in self.lang_tag_ids]
        return self.model.tokenizer.ids_to_text(ids).strip() if ids else ""

    def words(self, tokens: list[Token]) -> list[dict]:
        """Group tokens into words with start/end times (seconds since open(), emission lag removed)."""
        out, cur = [], None
        for tok in tokens:
            if tok.id in self.lang_tag_ids:
                continue
            piece, t = tok.piece, max(tok.t - EMISSION_LAG_S, 0.0)
            if piece.startswith("\u2581") or cur is None:
                if cur and cur["w"]:
                    out.append(cur)
                cur = {"w": piece.lstrip("\u2581"), "start": t, "end": t + FRAME_S}
            else:
                cur["w"] += piece
                cur["end"] = t + FRAME_S
        if cur and cur["w"]:
            out.append(cur)
        return out
