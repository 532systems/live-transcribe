"""Domain vocabulary and text clean-up applied to finished text.

config/vocab.txt, one term per line:

    Term
    Term | misrecognition 1, misrecognition 2

Terms are boosted in the recogniser; listed misrecognitions are replaced by the
term (case-insensitive, whole words, longest first).
"""
from __future__ import annotations

import re
from pathlib import Path


class Vocab:
    def __init__(self, terms: list[str], variants: dict[str, str]):
        self.terms = terms
        self.variants = variants
        self._rules = []
        for wrong in sorted(variants, key=len, reverse=True):
            pat = r"(?<!\w)" + r"[\s\-]*".join(re.escape(p) for p in re.split(r"[\s\-]+", wrong) if p) + r"(?!\w)"
            self._rules.append((re.compile(pat, re.IGNORECASE), variants[wrong]))
        # also fix the casing of the terms themselves ("nvidia" -> "NVIDIA")
        for term in sorted(terms, key=len, reverse=True):
            if term.lower() != term:
                self._rules.append((re.compile(r"(?<!\w)" + re.escape(term) + r"(?!\w)", re.IGNORECASE), term))

    @classmethod
    def load(cls, path: Path | str | None, extra: list[str] | None = None) -> "Vocab":
        """The vocabulary file plus `extra` lines in the same format (the talks of the programme)."""
        lines = Path(path).read_text(encoding="utf-8").splitlines() if path and Path(path).exists() else []
        terms, variants = [], {}
        for line in lines + list(extra or []):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            term, _, rest = line.partition("|")
            term = term.strip()
            if not term:
                continue
            if term not in terms:
                terms.append(term)
            for v in rest.split(","):
                if v.strip() and v.strip().lower() != term.lower():
                    variants[v.strip()] = term
        return cls(terms, variants)

    def apply(self, text: str) -> str:
        for pat, repl in self._rules:
            text = pat.sub(lambda m, r=repl: r, text)
        return text


def postprocess(text: str, vocab: Vocab | None = None, swiss_spelling: bool = True) -> str:
    text = re.sub(r"\s+", " ", text).strip()
    if vocab:
        text = vocab.apply(text)
    if swiss_spelling:
        text = text.replace("ß", "ss").replace("ẞ", "SS")
    return text
