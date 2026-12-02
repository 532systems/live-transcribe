"""What this service has done, per session: data/story/<session id>/jobs.jsonl, append-only.

Every outcome of a minute job, of a summary and of a narration is one JSON line, fsynced. The file is read
back at start, so that after a restart the notes of the earlier minutes are still there for
the summary and no finished minute is done a second time.

Outcomes of a minute:
  done         picture delivered
  skipped      too few words: no picture on purpose
  failed       gave up (too late, model error); not tried again
  undelivered  the transcription service could not be reached; tried again at the next connect
"""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime
from pathlib import Path

log = logging.getLogger(__name__)

SETTLED = ("done", "failed", "skipped")        # outcomes after which a minute is not taken on again


def wall_now() -> str:
    """Local wall-clock time, ISO 8601 with offset (for people reading the file; nothing compares it)."""
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


class JobLog:
    def __init__(self, data_dir: Path | str):
        self.dir = Path(data_dir)
        self._minutes: dict[str, dict[int, dict]] = {}       # session id -> minute -> its last record
        self._summaries: dict[str, dict[str, dict]] = {}     # session id -> language -> its last record
        # session id -> (language, voice id) -> its last record. Records from before the voice library have
        # no voice (and the oldest no language): they are kept under "" (and "und"), as the other side does.
        self._narrations: dict[str, dict[tuple[str, str], dict]] = {}
        self._files: dict[str, object] = {}
        self._loaded: set[str] = set()

    def path(self, session_id: str) -> Path:
        return self.dir / session_id / "jobs.jsonl"

    # ------------------------------------------------------------------ reading
    def _load(self, session_id: str) -> None:
        if session_id in self._loaded:
            return
        self._loaded.add(session_id)
        self._minutes.setdefault(session_id, {})
        self._summaries.setdefault(session_id, {})
        path = self.path(session_id)
        if not path.exists():
            return
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                self._apply(json.loads(line))
            except (ValueError, KeyError, TypeError):
                continue                                     # a torn last line after a crash
        log.info("session %s: read back %d minute records and %d summary records", session_id,
                 len(self._minutes[session_id]), len(self._summaries[session_id]))

    def _apply(self, r: dict) -> None:
        sid = r["session_id"]
        if r["type"] == "minute":
            self._minutes.setdefault(sid, {})[int(r["n"])] = r
        elif r["type"] == "summary":
            self._summaries.setdefault(sid, {})[str(r["language"])] = r
        elif r["type"] == "narration":
            self._narrations.setdefault(sid, {})[(str(r.get("language") or "und"), str(r.get("voice") or ""))] = r

    # ------------------------------------------------------------------ writing
    def record(self, record: dict) -> dict:
        """Append one outcome (needs `type`, `session_id` and `n` or `language`; a narration also has
        its `voice`) and remember it."""
        sid = record["session_id"]
        self._load(sid)
        record = {**record, "wall": wall_now()}
        f = self._files.get(sid)
        if f is None:
            path = self.path(sid)
            path.parent.mkdir(parents=True, exist_ok=True)
            torn = path.exists() and path.stat().st_size > 0 and not path.read_bytes().endswith(b"\n")
            f = self._files[sid] = open(path, "a", encoding="utf-8")
            if torn:
                f.write("\n")                                # the last line was cut off: start a clean one
        f.write(json.dumps(record, ensure_ascii=False) + "\n")
        f.flush()
        os.fsync(f.fileno())
        self._apply(record)
        return record

    # ------------------------------------------------------------------ queries
    def minute(self, session_id: str, n: int) -> dict | None:
        self._load(session_id)
        return self._minutes[session_id].get(n)

    def minutes(self, session_id: str) -> dict[int, dict]:
        self._load(session_id)
        return dict(sorted(self._minutes[session_id].items()))

    def settled(self, session_id: str, n: int) -> bool:
        """True if this minute has an outcome that must not be redone."""
        r = self.minute(session_id, n)
        return r is not None and r.get("status") in SETTLED

    def notes(self, session_id: str, n: int) -> list[str]:
        r = self.minute(session_id, n)
        return [x for x in (r.get("notes") or []) if isinstance(x, str)] if r else []

    def summary(self, session_id: str, language: str) -> dict | None:
        self._load(session_id)
        return self._summaries[session_id].get(language)

    def narration(self, session_id: str, language: str, voice: str = "") -> dict | None:
        """The last record of the narration of that summary version in that voice."""
        self._load(session_id)
        return self._narrations.get(session_id, {}).get((language, voice))

    def close(self) -> None:
        for f in self._files.values():
            f.close()
        self._files.clear()
