"""Session storage: an append-only JSONL log per session plus one SQLite database.

Every durable fact (session start/stop, final segment, closed minute, bookmark,
audio file, and what the story stage delivers: minute images, summary,
narration) is first appended to data/sessions/<id>/events.jsonl and fsynced,
then written to data/livetx.db. The JSONL is the source of truth; the database
is the query index and can be rebuilt from it (Store.rebuild). Image and audio
files themselves live next to the log in images/ and summary/.

A session without a stop time is considered interrupted and is resumed on the
next start: session time keeps counting from the original start, so closed
segments keep their timestamps and new ones line up after the gap.
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
  id TEXT PRIMARY KEY, title TEXT, started_epoch REAL, started_wall TEXT, stopped_wall TEXT, stopped_t REAL,
  settings TEXT);
CREATE TABLE IF NOT EXISTS segments (
  id TEXT PRIMARY KEY, session_id TEXT, seq INTEGER, channel INTEGER, speaker TEXT, language TEXT,
  start REAL, "end" REAL, wall_start TEXT, wall_end TEXT, t_final REAL, minute INTEGER,
  text TEXT, text_streaming TEXT, confidence REAL, words TEXT, source TEXT);
CREATE INDEX IF NOT EXISTS segments_session ON segments(session_id, start);
CREATE TABLE IF NOT EXISTS minutes (
  session_id TEXT, n INTEGER, start REAL, "end" REAL, wall_start TEXT, text TEXT, segment_ids TEXT,
  speakers TEXT, closed_wall TEXT, PRIMARY KEY (session_id, n));
CREATE TABLE IF NOT EXISTS bookmarks (
  id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, t REAL, wall TEXT, label TEXT);
CREATE TABLE IF NOT EXISTS audio_files (
  session_id TEXT, path TEXT, start REAL, wall_start TEXT, sample_rate INTEGER, channels INTEGER);
CREATE TABLE IF NOT EXISTS minute_images (
  session_id TEXT, n INTEGER, status TEXT, detail TEXT, hidden INTEGER DEFAULT 0, path TEXT, mime TEXT,
  bytes INTEGER, prompt TEXT, model TEXT, seed TEXT, gen_s REAL, caption TEXT, version INTEGER DEFAULT 0,
  updated_wall TEXT, PRIMARY KEY (session_id, n));
CREATE TABLE IF NOT EXISTS summaries (
  session_id TEXT PRIMARY KEY, title TEXT, text TEXT, language TEXT, highlights TEXT, updated_wall TEXT,
  audio_path TEXT, audio_mime TEXT, audio_bytes INTEGER, audio_version INTEGER DEFAULT 0, audio_wall TEXT);
CREATE TABLE IF NOT EXISTS summary_versions (
  session_id TEXT, language TEXT, title TEXT, text TEXT, highlights TEXT, updated_wall TEXT,
  PRIMARY KEY (session_id, language));
CREATE TABLE IF NOT EXISTS segment_translations (
  segment_id TEXT, session_id TEXT, language TEXT, text TEXT, by TEXT, PRIMARY KEY (segment_id, language));
CREATE INDEX IF NOT EXISTS segment_translations_session ON segment_translations(session_id);
CREATE TABLE IF NOT EXISTS narrations (
  session_id TEXT, language TEXT, voice TEXT, voice_name TEXT, path TEXT, mime TEXT, bytes INTEGER,
  version INTEGER DEFAULT 0, wall TEXT, PRIMARY KEY (session_id, language, voice));
"""
# `segment_translations` holds what a segment said in the other language: the one the final model made
# with the text ({"en": text} of the segment's record, `by` "final"), replaced by the one the story
# machine's language model delivers a moment later (record `segment_translation`, `by` "stage").
# It is a table of its own, and `segments` is left as it was, so that a database this build has
# written can still be used by the build before it.
# `summaries` holds the newest narration; its text columns are from before there was one summary per
# language. `narrations` holds one per language and voice; a narration from before that has neither.
MIGRATE = """
INSERT OR IGNORE INTO summary_versions (session_id, language, title, text, highlights, updated_wall)
  SELECT session_id, COALESCE(language, 'und'), title, text, highlights, updated_wall FROM summaries
  WHERE text IS NOT NULL;
INSERT OR IGNORE INTO narrations (session_id, language, voice, voice_name, path, mime, bytes, version, wall)
  SELECT session_id, 'und', '', NULL, audio_path, audio_mime, audio_bytes, audio_version, audio_wall FROM summaries
  WHERE audio_path IS NOT NULL
    AND NOT EXISTS (SELECT 1 FROM narrations n WHERE n.session_id = summaries.session_id);
"""
TABLES = ("sessions", "segments", "minutes", "bookmarks", "audio_files", "minute_images", "summaries",
          "summary_versions", "narrations", "segment_translations")
LANGUAGE_ORDER = {"de": 0, "en": 1}                 # order of the summary versions; anything else follows


def image_url(session_id: str, n: int, version: int) -> str:
    """Where the browsers fetch a minute image. `v` changes when the image is replaced."""
    return f"/api/minutes/{n}/image?session={session_id}&v={version}"


def audio_url(session_id: str, version: int) -> str:
    return f"/api/sessions/{session_id}/summary/audio?v={version}"


def narration_url(session_id: str, language: str, voice: str, version: int) -> str:
    return f"/api/sessions/{session_id}/summary/audio?language={language}&voice={voice}&v={version}"


class _Rows(list):
    """Result of a statement, fetched completely."""

    def fetchone(self):
        return self[0] if self else None

    def fetchall(self):
        return self


class _Db:
    """The one SQLite connection, shared by the pipeline thread and the HTTP worker threads.

    A connection must not run two statements at once (sqlite3 answers "bad parameter or other
    API misuse" when browsers fetch several pictures in parallel), so every statement runs
    under the store's lock and its rows are fetched before the lock is released.
    """

    def __init__(self, path: Path, lock):
        self._lock = lock
        self._con = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._con.row_factory = sqlite3.Row

    def execute(self, sql: str, args=()) -> _Rows:
        with self._lock:
            return _Rows(self._con.execute(sql, args).fetchall())

    def executescript(self, sql: str):
        with self._lock:
            self._con.executescript(sql)

    def close(self):
        with self._lock:
            self._con.close()


class Store:
    def __init__(self, data_dir: Path | str, tz: str = "Europe/Zurich"):
        self.dir = Path(data_dir)
        (self.dir / "sessions").mkdir(parents=True, exist_ok=True)
        self.tz = ZoneInfo(tz)
        self._lock = threading.RLock()
        self.db = _Db(self.dir / "livetx.db", self._lock)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript(SCHEMA)
        # a database whose table does not say who made a translation gets the column
        if "by" not in [r["name"] for r in self.db.execute("PRAGMA table_info(segment_translations)")]:
            self.db.execute("ALTER TABLE segment_translations ADD COLUMN by TEXT")
        self.db.executescript(MIGRATE)
        self._logs: dict[str, object] = {}
        for left in self.dir.glob(".deleting-*"):          # a deletion that a crash interrupted
            shutil.rmtree(left, ignore_errors=True)

    # ------------------------------------------------------------------ time
    def wall(self, epoch: float) -> str:
        """ISO 8601 wall-clock time in the configured zone, millisecond precision."""
        return datetime.fromtimestamp(epoch, self.tz).isoformat(timespec="milliseconds")

    def session_dir(self, session_id: str) -> Path:
        d = self.dir / "sessions" / session_id
        d.mkdir(parents=True, exist_ok=True)
        return d

    # ------------------------------------------------------------------ log
    def _append(self, session_id: str, record: dict):
        f = self._logs.get(session_id)
        if f is None:
            f = self._logs[session_id] = open(self.session_dir(session_id) / "events.jsonl", "a", encoding="utf-8")
        f.write(json.dumps(record, ensure_ascii=False) + "\n")
        f.flush()
        os.fsync(f.fileno())

    def _apply(self, r: dict):
        """Write one log record into SQLite (also used by rebuild)."""
        t, sid = r["type"], r["session_id"]
        if t == "session_start":
            self.db.execute("INSERT OR IGNORE INTO sessions (id,title,started_epoch,started_wall,settings) "
                            "VALUES (?,?,?,?,?)", (sid, r["title"], r["started_epoch"], r["started_wall"],
                                                   json.dumps(r.get("settings", {}))))
        elif t == "session_stop":
            self.db.execute("UPDATE sessions SET stopped_wall=?, stopped_t=? WHERE id=?", (r["wall"], r["t"], sid))
        elif t == "segment":
            self.db.execute(
                "INSERT OR REPLACE INTO segments VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (r["id"], sid, r["seq"], r["channel"], r["speaker"], r["language"], r["start"], r["end"],
                 r["wall_start"], r["wall_end"], r["t_final"], r["minute"], r["text"], r.get("text_streaming"),
                 r.get("confidence"), json.dumps(r.get("words") or [], ensure_ascii=False), r.get("source")))
            self.db.execute("DELETE FROM segment_translations WHERE segment_id=?", (r["id"],))
            for language, text in (r.get("translation") or {}).items():
                self.db.execute("INSERT OR REPLACE INTO segment_translations VALUES (?,?,?,?,?)",
                                (r["id"], sid, str(language), str(text), "final"))
        elif t == "segment_translation":
            self.db.execute("INSERT OR REPLACE INTO segment_translations VALUES (?,?,?,?,?)",
                            (r["id"], sid, r["language"], r["text"], r.get("by") or "stage"))
        elif t == "minute":
            self.db.execute("INSERT OR REPLACE INTO minutes VALUES (?,?,?,?,?,?,?,?,?)",
                            (sid, r["n"], r["start"], r["end"], r["wall_start"], r["text"],
                             json.dumps(r["segment_ids"]), json.dumps(r["speakers"], ensure_ascii=False),
                             r["closed_wall"]))
        elif t == "bookmark":
            self.db.execute("INSERT INTO bookmarks (session_id,t,wall,label) VALUES (?,?,?,?)",
                            (sid, r["t"], r["wall"], r.get("label", "")))
        elif t == "audio_file":
            self.db.execute("INSERT INTO audio_files VALUES (?,?,?,?,?,?)",
                            (sid, r["path"], r["start"], r["wall_start"], r["sample_rate"], r["channels"]))
        elif t == "minute_image":                  # a picture was stored (again): it replaces the previous one
            self.db.execute(
                "INSERT INTO minute_images (session_id,n,status,detail,hidden,path,mime,bytes,prompt,model,seed,"
                "gen_s,caption,version,updated_wall) VALUES (?,?,'done',NULL,0,?,?,?,?,?,?,?,?,1,?) "
                "ON CONFLICT(session_id,n) DO UPDATE SET status='done', detail=NULL, hidden=0, path=excluded.path, "
                "mime=excluded.mime, bytes=excluded.bytes, prompt=excluded.prompt, model=excluded.model, "
                "seed=excluded.seed, gen_s=excluded.gen_s, caption=excluded.caption, "
                "version=minute_images.version+1, updated_wall=excluded.updated_wall",
                (sid, r["n"], r["path"], r["mime"], r.get("bytes"), r.get("prompt"), r.get("model"),
                 None if r.get("seed") is None else str(r["seed"]), r.get("gen_s"), r.get("caption"), r["wall"]))
        elif t == "minute_image_status":
            if r.get("by") == "operator":          # hide / show on the audience view; the picture stays stored
                self.db.execute("UPDATE minute_images SET hidden=? WHERE session_id=? AND n=?",
                                (1 if r["status"] == "hidden" else 0, sid, r["n"]))
            else:                                  # progress reported by the story stage
                self.db.execute(
                    "INSERT INTO minute_images (session_id,n,status,detail,updated_wall) VALUES (?,?,?,?,?) "
                    "ON CONFLICT(session_id,n) DO UPDATE SET status=excluded.status, detail=excluded.detail, "
                    "updated_wall=excluded.updated_wall", (sid, r["n"], r["status"], r.get("detail"), r["wall"]))
        elif t == "summary":                       # one version per language; a new one replaces only its own
            self.db.execute(
                "INSERT OR REPLACE INTO summary_versions (session_id,language,title,text,highlights,updated_wall) "
                "VALUES (?,?,?,?,?,?)",
                (sid, r.get("language") or "und", r.get("title"), r["text"],
                 json.dumps(r.get("highlights") or [], ensure_ascii=False), r["wall"]))
        elif t == "summary_audio":
            self.db.execute(
                "INSERT INTO summaries (session_id,audio_path,audio_mime,audio_bytes,audio_version,audio_wall) "
                "VALUES (?,?,?,?,1,?) ON CONFLICT(session_id) DO UPDATE SET audio_path=excluded.audio_path, "
                "audio_mime=excluded.audio_mime, audio_bytes=excluded.audio_bytes, "
                "audio_version=summaries.audio_version+1, audio_wall=excluded.audio_wall",
                (sid, r["path"], r["mime"], r.get("bytes"), r["wall"]))
            self.db.execute(
                "INSERT INTO narrations (session_id,language,voice,voice_name,path,mime,bytes,version,wall) "
                "VALUES (?,?,?,?,?,?,?,1,?) ON CONFLICT(session_id,language,voice) DO UPDATE SET "
                "voice_name=excluded.voice_name, path=excluded.path, mime=excluded.mime, bytes=excluded.bytes, "
                "version=narrations.version+1, wall=excluded.wall",
                (sid, r.get("language") or "und", r.get("voice") or "", r.get("voice_name"), r["path"], r["mime"],
                 r.get("bytes"), r["wall"]))

    def record(self, record: dict):
        with self._lock:
            self._append(record["session_id"], record)
            self._apply(record)

    def rebuild(self):
        """Recreate the database content from all events.jsonl files."""
        with self._lock:
            for table in TABLES:
                self.db.execute(f"DELETE FROM {table}")
            for log in sorted((self.dir / "sessions").glob("*/events.jsonl")):
                for line in log.read_text(encoding="utf-8").splitlines():
                    try:
                        self._apply(json.loads(line))
                    except (json.JSONDecodeError, KeyError):
                        continue                      # a torn last line after a crash

    # ------------------------------------------------------------------ sessions
    def start_session(self, title: str, epoch: float, settings: dict) -> dict:
        sid = datetime.fromtimestamp(epoch, self.tz).strftime("%Y%m%d-%H%M%S")
        rec = {"type": "session_start", "session_id": sid, "title": title, "started_epoch": epoch,
               "started_wall": self.wall(epoch), "settings": settings}
        self.record(rec)
        return self.session(sid)

    def stop_session(self, session_id: str, t: float, epoch: float):
        with self._lock:
            self.record({"type": "session_stop", "session_id": session_id, "t": round(t, 3), "wall": self.wall(epoch)})
            f = self._logs.pop(session_id, None)   # reopened if the story stage delivers something later
            if f:
                f.close()

    def delete_session(self, session_id: str) -> bool:
        """Remove a session for good: its rows and its directory (journal, recording, pictures, summary,
        narrations). False if there is none. The caller makes sure nothing writes to it any more."""
        with self._lock:
            if self.session(session_id) is None:
                return False
            f = self._logs.pop(session_id, None)
            if f:
                f.close()
            src, gone = self.dir / "sessions" / session_id, self.dir / f".deleting-{session_id}"
            shutil.rmtree(gone, ignore_errors=True)
            if src.exists():
                os.replace(src, gone)              # first out of reach of rebuild(), then the rows, then the files
            for table in TABLES:
                self.db.execute(f"DELETE FROM {table} WHERE {'id' if table == 'sessions' else 'session_id'}=?",
                                (session_id,))
            shutil.rmtree(gone, ignore_errors=True)
            return not gone.exists()

    def session(self, session_id: str) -> dict | None:
        row = self.db.execute("SELECT * FROM sessions WHERE id=?", (session_id,)).fetchone()
        if not row:
            return None
        d = dict(row)
        d["settings"] = json.loads(d["settings"] or "{}")
        d["talk"] = d["settings"].get("talk")      # key of the programme entry it was started from
        return d

    def sessions(self) -> list[dict]:
        rows = self.db.execute("SELECT id FROM sessions ORDER BY started_epoch DESC").fetchall()
        return [self.session(r["id"]) for r in rows]

    def open_session(self) -> dict | None:
        """The most recent session that was started but never stopped (crash or power loss)."""
        row = self.db.execute("SELECT id FROM sessions WHERE stopped_wall IS NULL ORDER BY started_epoch DESC "
                              "LIMIT 1").fetchone()
        return self.session(row["id"]) if row else None

    def latest_session(self) -> dict | None:
        row = self.db.execute("SELECT id FROM sessions ORDER BY started_epoch DESC LIMIT 1").fetchone()
        return self.session(row["id"]) if row else None

    # ------------------------------------------------------------------ queries
    @staticmethod
    def _segment(row) -> dict:
        d = dict(row)
        d["words"] = json.loads(d["words"] or "[]")
        d["translation"] = {}                       # {"en": text}; filled in by segments(), empty: none was made
        d["translation_by"] = {}                    # {"en": "final" | "stage"}: who made it
        d["is_final"] = True
        return d

    def segment(self, segment_id: str) -> dict | None:
        """One segment by its id (without its translations), or None."""
        row = self.db.execute("SELECT * FROM segments WHERE id=?", (segment_id,)).fetchone()
        return self._segment(row) if row else None

    def segments(self, session_id: str, since_seq: int = -1, minute: int | None = None) -> list[dict]:
        q, args = "SELECT * FROM segments WHERE session_id=? AND seq>?", [session_id, since_seq]
        if minute is not None:
            q += " AND minute=?"
            args.append(minute)
        with self._lock:                            # the segments and their translations as of one moment
            out = [self._segment(r) for r in self.db.execute(q + ' ORDER BY start, seq', args)]
            by_id = {d["id"]: d for d in out}
            for r in self.db.execute("SELECT segment_id, language, text, by FROM segment_translations WHERE session_id=?",
                                     (session_id,)):
                if r["segment_id"] in by_id:
                    by_id[r["segment_id"]]["translation"][r["language"]] = r["text"]
                    by_id[r["segment_id"]]["translation_by"][r["language"]] = r["by"] or "final"
        return out

    def next_seq(self, session_id: str) -> int:
        row = self.db.execute("SELECT MAX(seq) AS m FROM segments WHERE session_id=?", (session_id,)).fetchone()
        return (row["m"] + 1) if row["m"] is not None else 0

    def minute_language(self, session_id: str, n: int) -> str | None:
        """The language most of a minute was spoken in (by length of text), as identified per segment."""
        row = self.db.execute("SELECT language, SUM(LENGTH(text)) AS size FROM segments WHERE session_id=? "
                              "AND minute=? AND language IS NOT NULL GROUP BY language ORDER BY size DESC, "
                              "language LIMIT 1", (session_id, n)).fetchone()
        return row["language"] if row else None

    def _minute(self, row) -> dict:
        d = dict(row)
        d["segment_ids"] = json.loads(d["segment_ids"])
        d["speakers"] = json.loads(d["speakers"])
        d["language"] = self.minute_language(d["session_id"], d["n"])
        d.update(self.minute_image_fields(d["session_id"], d["n"]))
        return d

    def minute(self, session_id: str, n: int) -> dict | None:
        row = self.db.execute("SELECT * FROM minutes WHERE session_id=? AND n=?", (session_id, n)).fetchone()
        return self._minute(row) if row else None

    def minutes(self, session_id: str, since: int = -1) -> list[dict]:
        rows = self.db.execute("SELECT * FROM minutes WHERE session_id=? AND n>? ORDER BY n", (session_id, since))
        return [self._minute(r) for r in rows]

    def bookmarks(self, session_id: str) -> list[dict]:
        return [dict(r) for r in self.db.execute("SELECT * FROM bookmarks WHERE session_id=? ORDER BY t",
                                                 (session_id,))]

    def audio_files(self, session_id: str) -> list[dict]:
        return [dict(r) for r in self.db.execute("SELECT * FROM audio_files WHERE session_id=? ORDER BY start",
                                                 (session_id,))]

    # ------------------------------------------------------------------ story stage
    @staticmethod
    def _image(row) -> dict:
        """Public state of one minute's image (the `minute_image` event without its type)."""
        d = dict(row)
        seed = d["seed"]
        return {
            "session_id": d["session_id"], "n": d["n"],
            "status": "hidden" if d["hidden"] and d["path"] else d["status"],
            "url": image_url(d["session_id"], d["n"], d["version"]) if d["path"] else None,
            "caption": d["caption"], "gen_s": d["gen_s"], "prompt": d["prompt"], "model": d["model"],
            "seed": int(seed) if seed is not None and seed.lstrip("-").isdigit() else seed,
            "detail": d["detail"], "updated_wall": d["updated_wall"],
        }

    def image(self, session_id: str, n: int) -> dict | None:
        row = self.db.execute("SELECT * FROM minute_images WHERE session_id=? AND n=?", (session_id, n)).fetchone()
        return self._image(row) if row else None

    def images(self, session_id: str) -> list[dict]:
        """Image state of every minute the story stage has reported on, closed or not."""
        return [self._image(r) for r in self.db.execute("SELECT * FROM minute_images WHERE session_id=? ORDER BY n",
                                                        (session_id,))]

    def image_file(self, session_id: str, n: int) -> tuple[Path, str] | None:
        """(path on disk, media type) of the stored picture."""
        row = self.db.execute("SELECT path, mime FROM minute_images WHERE session_id=? AND n=? AND path IS NOT NULL",
                              (session_id, n)).fetchone()
        return (self.dir / row["path"], row["mime"]) if row else None

    def minute_image_fields(self, session_id: str, n: int) -> dict:
        """The two fields every minute payload carries about its image."""
        img = self.image(session_id, n)
        return {"image_url": img["url"] if img else None, "image_status": img["status"] if img else None}

    def summary(self, session_id: str) -> dict | None:
        """The summary of a session: one version per language, and the narration if there is one."""
        rows = self.db.execute("SELECT * FROM summary_versions WHERE session_id=?", (session_id,))
        versions = {}
        for r in sorted(rows, key=lambda r: (LANGUAGE_ORDER.get(r["language"], 9), r["language"])):
            versions[r["language"]] = {"language": r["language"], "title": r["title"], "text": r["text"],
                                       "highlights": json.loads(r["highlights"] or "[]"),
                                       "updated_wall": r["updated_wall"]}
        audio = self.db.execute("SELECT * FROM summaries WHERE session_id=? AND audio_path IS NOT NULL",
                                (session_id,)).fetchone()
        if not versions and not audio:
            return None
        spoken = self.db.execute("SELECT * FROM narrations WHERE session_id=?", (session_id,)).fetchall()
        narrations = [{"language": n["language"], "voice": n["voice"], "voice_name": n["voice_name"],
                       "url": narration_url(session_id, n["language"], n["voice"], n["version"]), "wall": n["wall"]}
                      for n in sorted(spoken, key=lambda n: (LANGUAGE_ORDER.get(n["language"], 9), n["wall"] or ""))]
        first = next(iter(versions.values()), None)   # repeated at the top level for consumers of one language
        return {"session_id": session_id, "versions": versions,
                "title": first["title"] if first else None, "text": first["text"] if first else None,
                "language": first["language"] if first else None, "highlights": first["highlights"] if first else [],
                "audio_url": audio_url(session_id, audio["audio_version"]) if audio else None,
                "narrations": narrations,
                "updated_wall": max(v["updated_wall"] for v in versions.values()) if versions else None,
                "audio_wall": audio["audio_wall"] if audio else None}

    def summary_audio_file(self, session_id: str, language: str | None = None,
                           voice: str | None = None) -> tuple[Path, str] | None:
        """The narration in that language and voice; without a language the newest one of the session,
        without a voice the newest one in that language."""
        if language is None:
            row = self.db.execute("SELECT audio_path AS path, audio_mime AS mime FROM summaries WHERE session_id=? "
                                  "AND audio_path IS NOT NULL", (session_id,)).fetchone()
        elif voice is None:
            row = self.db.execute("SELECT path, mime FROM narrations WHERE session_id=? AND language=? "
                                  "ORDER BY wall DESC LIMIT 1", (session_id, language)).fetchone()
        else:
            row = self.db.execute("SELECT path, mime FROM narrations WHERE session_id=? AND language=? AND voice=?",
                                  (session_id, language, voice)).fetchone()
        return (self.dir / row["path"], row["mime"]) if row else None

    def narration(self, session_id: str, language: str, voice: str) -> dict | None:
        """That narration as it appears in the summary object, or None."""
        row = self.db.execute("SELECT * FROM narrations WHERE session_id=? AND language=? AND voice=?",
                              (session_id, language, voice)).fetchone()
        if row is None:
            return None
        return {"language": language, "voice": voice, "voice_name": row["voice_name"], "wall": row["wall"],
                "url": narration_url(session_id, language, voice, row["version"])}

    def close(self):
        with self._lock:
            for f in self._logs.values():
                f.close()
            self._logs.clear()
            self.db.close()


def now_epoch() -> float:
    return datetime.now(timezone.utc).timestamp()
