"""Offline "final pass": re-transcribe one finished phrase with a non-streaming model.

The streaming recogniser (streaming.py) produces the live partials. When a
phrase ends, its audio (2-20 s, 16 kHz mono float32) is handed to
FinalRecognizer.transcribe() and the returned text replaces the partial.

Two models are supported, both loaded from a local .nemo file (no network):

parakeet-tdt-0.6b-v3   FastConformer-TDT transducer, 0.6 B parameters.
    * language: detected implicitly, cannot be pinned. The `language` argument
      is NOT used for decoding and the model does not report what it detected;
      FinalResult.language just echoes the argument (None in auto mode).
    * words: token timestamps of the TDT decoder (80 ms frames), grouped into
      the words of the final text.
    * confidence: NeMo's entropy-based token confidence (Tsallis, alpha 0.33),
      minimum over the tokens of a word; utterance = mean over words.
    * boosting: NeMo boosting tree in the greedy decoder.

canary-1b-v2           FastConformer encoder + Transformer decoder, 1 B parameters.
    * language: MUST be right. With the wrong language the model translates
      instead of transcribing (English audio + "de" gives German text).
      language=None runs the model's own language identification: one extra
      decoder step (~6 ms) on the already encoded audio, restricted to German
      vs English. The result is reported in FinalResult.language.
    * words: forced alignment of the text with the auxiliary CTC model shipped
      inside the .nemo file (this is what NeMo's transcribe(timestamps=True) does).
    * confidence: NeMo implements it only for the greedy decoder and boosting
      only for the beam decoder, so it is one or the other: with boost phrases
      -> beam size 1 + boosting, confidence None; without -> greedy + maximum
      token probability (the entropy measure is degenerate for this model).
    * invents text on silence and on fragments under ~0.5 s ("Ja.", sometimes a
      whole sentence); do not feed it non-speech.
    * translation: with translate=True the same encoded audio is decoded a second
      time into the other of the two languages (German <-> English), which is what
      the model does when source and target language differ. About 0.1 s for a
      sentence, 0.3 s for 15 s of speech (measured on recorded sessions).
      It is a translation of what was heard, not of the finished text: names and
      terms can come out differently in the two, and a half sentence translates badly.

Confidence values of the two models are on different scales; compare them
only within one model.

Things in NeMo 3.0.0 this module works around (all observed on this machine):

* model.transcribe() and the Canary decoder leave encoder/decoder in TRAINING
  mode (dropout active) when they return. Any direct forward call afterwards
  yields garbage. We never call model.transcribe() and call .eval() before
  every inference.
* The boosting tree defaults to use_triton=True, which compiles a C extension
  at the first decoding step and needs the Python headers (python3-dev). They
  are not installed here, so decoding crashes. use_triton=False works.
* The Canary aligner is not a registered sub-module, so model.eval() does not
  reach it.
* preserve_word_confidence raises inside the decoder whenever its own word
  split disagrees with the text ("8%", "a:"; a few clips in 400), and the
  word timestamps have the same disagreement. We ask for token confidence and
  token times only and group tokens into words here (_token_groups).
"""
from __future__ import annotations

import copy
import logging
import threading
import time
import warnings
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import torch

log = logging.getLogger(__name__)

SAMPLE_RATE = 16000
MODELS = ("parakeet-tdt-0.6b-v3", "canary-1b-v2")
LANGUAGES = ("de", "en")
OTHER = {"de": "en", "en": "de"}        # the language a segment is translated into
MIN_SAMPLES = SAMPLE_RATE // 4          # shorter input is zero-padded to this (encoder needs a few frames)
# Canary language identification: log p(de) - log p(en) after the prompt prefix. On the two
# reading-test recordings German segments scored +3.7 ... +15, English ones
# -6.5 ... -18, and the one misidentified segment (a German sentence full of English terms) -2.
# A segment therefore only moves away from the language its channel was last in when the
# evidence is at least this strong.
LID_SWITCH_MARGIN = 4.5


@dataclass
class FinalResult:
    text: str
    words: list[dict] = field(default_factory=list)    # [{"w", "start", "end", "conf"}], seconds from audio start
    language: str | None = None                        # "de"/"en" if the model reports or was told it
    confidence: float | None = None                    # 0..1, utterance level
    compute_s: float = 0.0
    lid_margin: float | None = None                    # Canary, language identified: log p(de) - log p(en)
    translation: dict = field(default_factory=dict)    # Canary with translate=True: {"en": text} or {"de": text}


class FinalRecognizer:
    """Thread-safe offline recogniser for single utterances. See the module docstring."""

    def __init__(self, name: str, models_dir: Path, device: str = "cuda",
                 boost_phrases: list[str] | None = None, boost_alpha: float = 1.0):
        if name not in MODELS:
            raise ValueError(f"unsupported final model {name!r}; choose one of {MODELS}")
        path = Path(models_dir) / name / f"{name}.nemo"
        if not path.exists():
            raise FileNotFoundError(f"{path} missing; run: hf download nvidia/{name} {name}.nemo --local-dir {path.parent}")
        t0 = time.monotonic()
        with _quiet_loggers():                      # NeMo's telemetry stub logs two lines at import
            import nemo.collections.asr as nemo_asr
            from nemo.utils import logging as nemo_logging

        self.name = name
        self.device = torch.device(device)
        self.boost_active = False
        self.confidence_active = False
        self._lock = threading.Lock()
        self._is_canary = name.startswith("canary")
        nemo_logging.setLevel(logging.ERROR)
        with warnings.catch_warnings(), _quiet_loggers():
            warnings.simplefilter("ignore")
            self.model = nemo_asr.models.ASRModel.restore_from(str(path), map_location=self.device).eval()
        self._aligner = getattr(self.model, "timestamps_asr_model", None) if self._is_canary else None
        for m in (self.model, self._aligner):
            if m is not None:                       # what model.transcribe() does for the duration of a call
                m.to(self.device)
                m.preprocessor.featurizer.dither = 0.0
                m.preprocessor.featurizer.pad_to = 0
        phrases = [p.strip() for p in (boost_phrases or []) if p and p.strip()]
        if boost_alpha <= 0:
            phrases = []
        if self._is_canary:
            self._setup_canary(phrases, boost_alpha)
        else:
            self._setup_parakeet(phrases, boost_alpha)
        self._warm_up()
        self.load_s = time.monotonic() - t0
        log.info("final model %s ready in %.1fs (boosting=%s, confidence=%s)",
                 name, self.load_s, self.boost_active, self.confidence_active)

    # ------------------------------------------------------------------ setup
    def _setup_parakeet(self, phrases: list[str], alpha: float):
        from omegaconf import open_dict

        def cfg(boost: bool):
            dec = copy.deepcopy(self.model.cfg.decoding)
            with open_dict(dec):
                dec.strategy = "greedy_batch"
                dec.compute_timestamps = True
                dec.confidence_cfg = {
                    "preserve_frame_confidence": True, "preserve_token_confidence": True,
                    "preserve_word_confidence": False, "exclude_blank": True,
                    "method_cfg": {"name": "entropy", "entropy_type": "tsallis", "alpha": 0.33, "entropy_norm": "exp"},
                }
                if boost:
                    dec.greedy.boosting_tree = {"key_phrases_list": list(phrases), "use_triton": False}
                    dec.greedy.boosting_tree_alpha = float(alpha)
            return dec

        self._apply_decoding(cfg, phrases)
        self.confidence_active = True
        self._subsampling = int(self.model.encoder.subsampling_factor)
        self._stride = float(self.model.cfg.preprocessor.window_stride)

    def _setup_canary(self, phrases: list[str], alpha: float):
        from omegaconf import open_dict

        def cfg(boost: bool):
            dec = copy.deepcopy(self.model.cfg.decoding)
            with open_dict(dec):
                if boost:
                    dec.strategy = "beam"
                    dec.beam.beam_size = 1
                    # depth_scaling 1.0 is NeMo's documented value for Canary (2.0 is for CTC/transducers)
                    dec.beam.boosting_tree = {"key_phrases_list": list(phrases), "use_triton": False,
                                              "depth_scaling": 1.0}
                    dec.beam.boosting_tree_alpha = float(alpha)
                else:
                    dec.strategy = "greedy"
                    dec.greedy = {"temperature": None, "n_samples": 1,
                                  "max_generation_delta": int(dec.beam.get("max_generation_delta", 50))}
                    dec.confidence_cfg = {
                        "preserve_frame_confidence": True, "preserve_token_confidence": True,
                        "preserve_word_confidence": False,
                        "method_cfg": {"name": "max_prob"},
                    }
            return dec

        self._apply_decoding(cfg, phrases)
        self.confidence_active = not self.boost_active
        def prompt(source: str, target: str):
            turns = [{"role": "user", "slots": {
                "decodercontext": "", "emotion": "<|emo:undefined|>",
                "source_lang": f"<|{source}|>", "target_lang": f"<|{target}|>",
                "pnc": "<|pnc|>", "itn": "<|noitn|>", "timestamp": "<|notimestamp|>", "diarize": "<|nodiarize|>"}}]
            ids = self.model.prompt.encode_dialog(turns=turns)["context_ids"]
            return ids.to(self.device).unsqueeze(0)

        self._prompts = {lang: prompt(lang, lang) for lang in LANGUAGES}           # same language = ASR, not translation
        self._translate_prompts = {lang: prompt(lang, OTHER[lang]) for lang in LANGUAGES}
        # the source-language slot is the first position where the two prompts differ;
        # everything before it is the prefix for language identification
        de, en = self._prompts["de"][0].tolist(), self._prompts["en"][0].tolist()
        self._lid_pos = next(i for i, (a, b) in enumerate(zip(de, en)) if a != b)
        self._lid_ids = [de[self._lid_pos], en[self._lid_pos]]

    def _apply_decoding(self, cfg, phrases: list[str]):
        """Switch the decoder; with phrases try boosting first and fall back to plain decoding."""
        if phrases:
            try:
                with _quiet_loggers():
                    self.model.change_decoding_strategy(cfg(True))
                self._smoke()                      # boosting only fails at the first decoding step
                self.boost_active = True
                return
            except Exception as e:                 # boosting is an optimisation, never a reason not to start
                log.warning("phrase boosting not enabled for %s: %s", self.name, e)
        with _quiet_loggers():
            self.model.change_decoding_strategy(cfg(False))

    def _smoke(self):
        """Run the decoder once on random encoder-shaped input to prove the configuration executes."""
        x = torch.randn(1, SAMPLE_RATE, device=self.device) * 0.01
        n = torch.tensor([x.shape[1]], device=self.device)
        self.model.eval()
        with torch.inference_mode():
            if self._is_canary:
                _, _, enc, mask = self.model.forward(input_signal=x, input_signal_length=n)
                turns = self.model.prompt.get_default_dialog_slots()
                ids = self.model.prompt.encode_dialog(turns=turns)["context_ids"].to(self.device).unsqueeze(0)
                self.model.decoding.decode_predictions_tensor(
                    encoder_hidden_states=enc, encoder_input_mask=mask, decoder_input_ids=ids, return_hypotheses=True)
            else:
                enc, enc_len = self.model.forward(input_signal=x, input_signal_length=n)
                self.model.decoding.rnnt_decoder_predictions_tensor(enc, enc_len, return_hypotheses=True)

    def _warm_up(self):
        """First calls are slow (CUDA kernels, cuDNN autotune, CUDA graphs); pay that at start-up."""
        rng = np.random.default_rng(0)
        for seconds in (1.0, 4.0, 12.0):
            noise = (rng.standard_normal(int(seconds * SAMPLE_RATE)) * 0.01).astype(np.float32)
            for lang in (("de", "en", None) if self._is_canary else (None,)):
                self.transcribe(noise, lang, translate=self._is_canary)

    # ------------------------------------------------------------------ inference
    def transcribe(self, audio: np.ndarray, language: str | None = None, prior: str | None = None,
                   translate: bool = False) -> FinalResult:
        """Transcribe one utterance (16 kHz mono float32). language: "de", "en" or None (auto).

        prior (Canary, language=None): the language this speaker was last heard in. The model's own
        identification overrides it only with a margin of LID_SWITCH_MARGIN.

        translate (Canary only): also translate the utterance into the other language; the result is
        FinalResult.translation, empty when there is no text or the translation failed."""
        if language is not None and language not in LANGUAGES:
            raise ValueError(f"language must be one of {LANGUAGES} or None, got {language!r}")
        audio = np.ascontiguousarray(audio, dtype=np.float32).reshape(-1)
        duration = len(audio) / SAMPLE_RATE
        t0 = time.perf_counter()
        if len(audio) == 0:
            return FinalResult("", [], language, None, 0.0)
        margin, translation = None, {}
        if len(audio) < MIN_SAMPLES:
            audio = np.pad(audio, (0, MIN_SAMPLES - len(audio)))
        with self._lock, torch.inference_mode(), warnings.catch_warnings():
            warnings.simplefilter("ignore")
            self.model.eval()                      # see module docstring: NeMo leaves modules in training mode
            x = torch.from_numpy(audio).to(self.device).unsqueeze(0)
            n = torch.tensor([x.shape[1]], device=self.device)
            if self._is_canary:
                text, words, language, margin, translation = self._canary(x, n, language, prior, translate)
            else:
                text, words = self._parakeet(x, n)
            if self.device.type == "cuda":
                torch.cuda.synchronize()
        for w in words:                            # frame rounding can overshoot the end by a few ms
            w["start"] = round(min(max(w["start"], 0.0), duration), 3)
            w["end"] = round(min(max(w["end"], w["start"]), duration), 3)
        confs = [w["conf"] for w in words if w["conf"] is not None]
        confidence = float(np.mean(confs)) if confs else None
        return FinalResult(text, words, language, confidence, time.perf_counter() - t0, margin, translation)

    def _parakeet(self, x, n):
        from nemo.collections.asr.parts.utils.timestamp_utils import process_timestamp_outputs

        enc, enc_len = self.model.forward(input_signal=x, input_signal_length=n)
        hyps = self.model.decoding.rnnt_decoder_predictions_tensor(enc, enc_len, return_hypotheses=True)
        hyp = process_timestamp_outputs(hyps, self._subsampling, self._stride)[0]
        text = (hyp.text or "").strip()
        if not text:
            return "", []
        stamps = hyp.timestamp.get("char", []) if isinstance(hyp.timestamp, dict) else []
        groups = self._token_groups(hyp, text)
        if groups is None or len(stamps) != len(hyp.y_sequence):      # not seen in the benchmark clips; keep the text
            log.warning("parakeet: tokens and text do not line up, word times are approximate")
            return text, _spread(text, x.shape[1] / SAMPLE_RATE, None)
        conf = self._word_conf(hyp, text, groups) or [None] * len(groups)
        words = [{"w": w, "start": float(stamps[g[0]]["start"]), "end": float(stamps[g[-1]]["end"]),
                  "conf": None if c is None else round(min(max(c, 0.0), 1.0), 4)}
                 for w, g, c in zip(text.split(), groups, conf)]
        return text, words

    def _canary(self, x, n, language, prior=None, translate=False):
        from nemo.collections.asr.parts.utils.rnnt_utils import Hypothesis
        from nemo.collections.asr.parts.utils.timestamp_utils import get_forced_aligned_timestamps_with_external_model

        _, _, enc, mask = self.model.forward(input_signal=x, input_signal_length=n)
        margin = None
        if language is None:
            language, margin = self._canary_lid(enc, mask)
            if prior in LANGUAGES and language != prior and abs(margin) < LID_SWITCH_MARGIN:
                language = prior
        hyps = self.model.decoding.decode_predictions_tensor(
            encoder_hidden_states=enc, encoder_input_mask=mask,
            decoder_input_ids=self._prompts[language], return_hypotheses=True)
        hyp = hyps[0][0] if isinstance(hyps[0], list) else hyps[0]
        text = (hyp.text or "").strip()
        hyp.text = text
        if not text:
            return "", [], language, margin, {}
        conf = self._word_conf(hyp, text) if self.confidence_active else None
        try:
            self._aligner.eval()
            log_probs, lens, _ = self._aligner.forward(input_signal=x, input_signal_length=n)
            ctc = Hypothesis(score=0.0, y_sequence=log_probs[0, :int(lens[0])].float().cpu(), text="")
            with _quiet_loggers():
                hyp = get_forced_aligned_timestamps_with_external_model(
                    audio=[ctc], external_ctc_model=self._aligner, main_model_predictions=[hyp], batch_size=1,
                    viterbi_device=self.device, timestamp_type=["word"], has_hypotheses=True, verbose=False)[0]
            words = _words(hyp, conf)
        except Exception as e:                     # alignment must never cost us the text
            log.warning("canary word alignment failed: %s", e)
            words = []
        if len(words) != len(text.split()):
            words = _spread(text, x.shape[1] / SAMPLE_RATE, conf)
        return text, words, language, margin, self._translate(enc, mask, language, text) if translate else {}

    def _translate(self, enc, mask, language: str, text: str) -> dict:
        """The utterance in the other language, from the audio that is already encoded: {"en": text}.
        Empty when the model wrote nothing, or something that cannot be a translation of `text`."""
        try:
            self.model.eval()                      # the decoder call before this one left it in training mode
            hyps = self.model.decoding.decode_predictions_tensor(
                encoder_hidden_states=enc, encoder_input_mask=mask,
                decoder_input_ids=self._translate_prompts[language], return_hypotheses=True)
            hyp = hyps[0][0] if isinstance(hyps[0], list) else hyps[0]
            out = (hyp.text or "").strip()
        except Exception as e:                     # a translation must never cost us the text
            log.warning("canary translation failed: %s", e)
            return {}
        # the decoder can run on after the end of a short utterance: far longer than what was said is not it
        if not out or len(out) > 3 * len(text) + 40:
            return {}
        return {OTHER[language]: out}

    def _token_groups(self, hyp, text: str) -> list[list[int]] | None:
        """Token indices of every whitespace-separated word of `text`, or None if they cannot be matched.

        Tokens are assigned by counting characters. NeMo's own word grouping follows the token boundaries
        and disagrees with the final text when the decoder glues punctuation to a word ("a :" -> "a:",
        "8 %" -> "8%"), which happened in a few of 400 benchmark clips.
        """
        ids = [int(t) for t in hyp.y_sequence]
        pieces = self.model.tokenizer.ids_to_tokens(ids)
        groups, i = [], 0
        for word in text.split():
            got, idx = 0, []
            while got < len(word) and i < len(pieces):
                piece = pieces[i].replace("\u2581", "")
                if piece and not (piece[0] == "<" and piece[-1] == ">"):      # skip bare word markers and special tokens
                    got += len(piece)
                    idx.append(i)
                i += 1
            if got != len(word):
                return None
            groups.append(idx)
        return groups

    def _word_conf(self, hyp, text: str, groups=None) -> list[float] | None:
        """Per-word confidence = minimum over the word's tokens; None if unavailable."""
        try:
            tc = hyp.token_confidence
            if tc is None or len(tc) != len(hyp.y_sequence):
                return None
            groups = groups or self._token_groups(hyp, text)
            return None if groups is None else [min(float(tc[i]) for i in g) for g in groups]
        except Exception as e:                     # confidence is a nicety, never a reason to lose the text
            log.debug("word confidence unavailable: %s", e)
            return None

    def _canary_lid(self, enc, mask) -> tuple[str, float]:
        """German or English? One decoder step after the prompt prefix, as the canary2 prompt format intends."""
        dec = self.model.decoding.decoding
        gen = getattr(dec, "greedy_search", None) or getattr(dec, "beam_search")
        prefix = self._prompts["de"][:, :self._lid_pos]
        log_probs, _, _ = gen._one_step_forward(prefix, enc, mask, None, 0)
        de, en = log_probs[0, -1, self._lid_ids].float().tolist()
        return ("de" if de >= en else "en"), de - en


def _words(hyp, conf=None) -> list[dict]:
    stamps = (hyp.timestamp or {}).get("word", []) if isinstance(hyp.timestamp, dict) else []
    if conf is None or len(conf) != len(stamps):
        conf = [None] * len(stamps)
    out = []
    for w, c in zip(stamps, conf):
        if w["start"] < 0 or w["end"] < 0:          # aligner could not place the word
            return []
        out.append({"w": w["word"], "start": float(w["start"]), "end": float(w["end"]),
                    "conf": None if c is None else round(min(max(float(c), 0.0), 1.0), 4)})
    return out


def _spread(text: str, duration: float, conf) -> list[dict]:
    """Fallback when alignment fails: spread the words evenly over the audio."""
    ws = text.split()
    if conf is None or len(conf) != len(ws):
        conf = [None] * len(ws)
    step = duration / max(len(ws), 1)
    return [{"w": w, "start": i * step, "end": (i + 1) * step,
             "conf": None if c is None else round(min(max(float(c), 0.0), 1.0), 4)}
            for i, (w, c) in enumerate(zip(ws, conf))]


class _quiet_loggers:
    """Silence NeMo's and the root logger's chatter around calls that are known to be noisy."""

    def __enter__(self):
        self._levels = []
        for name in ("nemo_logger", "nemo", "hydra.utils", "nv_one_logger", "pytorch_lightning", "lightning",
                     "lightning.pytorch"):
            lg = logging.getLogger(name)
            self._levels.append((lg, lg.level))
            lg.setLevel(logging.CRITICAL)
        return self

    def __exit__(self, *exc):
        for lg, level in self._levels:
            lg.setLevel(level)
        return False
