import json

from livetx import export
from livetx.asr.textproc import Vocab, postprocess
from livetx.config import ROOT
from livetx.minutes import MinuteTracker
from livetx.store import Store

T0 = 1796216400.0      # 2026-12-02T14:00:00 in Europe/Zurich


def seg(store, session, seq, start, end, text, channel=0, speaker="Anna"):
    rec = {"type": "segment", "session_id": session["id"], "id": f"{session['id']}-{seq:05d}", "seq": seq,
           "channel": channel, "speaker": speaker, "language": "de", "start": start, "end": end,
           "wall_start": store.wall(T0 + start), "wall_end": store.wall(T0 + end), "t_final": end + 0.8,
           "minute": int(start // 60), "text": text, "text_streaming": text, "confidence": None,
           "words": [{"w": w, "start": start, "end": end} for w in text.split()], "source": "streaming"}
    store.record(rec)
    return rec


def test_wall_clock_is_zurich(tmp_path):
    store = Store(tmp_path)
    assert store.wall(T0) == "2026-12-02T14:00:00.000+01:00"
    assert store.wall(T0 - 150 * 86400).endswith("+02:00")        # summer time


def test_session_survives_crash_and_resumes(tmp_path):
    store = Store(tmp_path)
    s = store.start_session("Keynote 1", T0, {"language": "de"})
    assert s["id"] == "20261202-140000"
    seg(store, s, 0, 1.0, 4.0, "Guten Tag.")
    seg(store, s, 1, 5.0, 9.0, "Willkommen.")
    store.db.close()                                              # simulate a crash: no stop, no clean close
    store2 = Store(tmp_path)
    again = store2.open_session()
    assert again["id"] == s["id"] and again["stopped_wall"] is None
    assert [x["text"] for x in store2.segments(s["id"])] == ["Guten Tag.", "Willkommen."]
    assert store2.next_seq(s["id"]) == 2
    store2.stop_session(s["id"], 20.0, T0 + 20)
    assert store2.open_session() is None


def test_database_can_be_rebuilt_from_jsonl(tmp_path):
    store = Store(tmp_path)
    s = store.start_session("Keynote", T0, {})
    seg(store, s, 0, 1.0, 4.0, "Eins.")
    store.record({"type": "bookmark", "session_id": s["id"], "t": 2.0, "wall": store.wall(T0 + 2), "label": "x"})
    with open(store.session_dir(s["id"]) / "events.jsonl", "a") as f:
        f.write('{"type": "segment", "session_id": "' + s["id"] + '", "id": "torn')   # torn last line
    store.db.execute("DELETE FROM segments")
    store.rebuild()
    assert len(store.segments(s["id"])) == 1 and len(store.bookmarks(s["id"])) == 1
    lines = (store.session_dir(s["id"]) / "events.jsonl").read_text().splitlines()
    assert json.loads(lines[1])["text"] == "Eins."


def test_translation_of_a_segment_is_stored_and_rebuilt(tmp_path):
    store = Store(tmp_path)
    s = store.start_session("Keynote", T0, {})
    seg(store, s, 0, 1.0, 4.0, "Eins.")
    store.record({**seg(store, s, 1, 5.0, 9.0, "Guten Tag."), "translation": {"en": "Good day."}})
    assert [x["translation"] for x in store.segments(s["id"])] == [{}, {"en": "Good day."}]
    store.db.execute("DELETE FROM segments")
    store.rebuild()
    assert [x["translation"] for x in store.segments(s["id"])] == [{}, {"en": "Good day."}]


def test_the_segments_table_stays_as_older_builds_know_it(tmp_path):
    """Translations live in a table of their own: the build before this one writes a segment with
    seventeen values, and must still be able to after this build has opened the database."""
    store = Store(tmp_path)
    s = store.start_session("Neu", T0, {})
    store.record({**seg(store, s, 0, 1.0, 4.0, "Neu."), "translation": {"en": "New."}})
    assert len(store.db.execute("PRAGMA table_info(segments)")) == 17
    store.db.execute("INSERT OR REPLACE INTO segments VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                     (f"{s['id']}-00001", s["id"], 1, 0, "Anna", "de", 5.0, 6.0, "w", "w", 6.5, 0, "Alt.", "Alt.", None,
                      "[]", "streaming"))                      # what the older build does
    assert [(x["text"], x["translation"]) for x in store.segments(s["id"])] == [("Neu.", {"en": "New."}), ("Alt.", {})]
    store.record({**seg(store, s, 0, 1.0, 4.0, "Neu."), "translation": {}})         # written again without one
    assert store.segments(s["id"])[0]["translation"] == {}
    store.record({**seg(store, s, 0, 1.0, 4.0, "Neu."), "translation": {"en": "New."}})
    assert store.delete_session(s["id"]) is True               # the rows of the session go, its translations with them
    assert store.db.execute("SELECT COUNT(*) AS n FROM segment_translations").fetchone()["n"] == 0


def test_minutes_close_with_grace_and_wait_for_pending(tmp_path):
    store = Store(tmp_path)
    s = store.start_session("Keynote", T0, {})
    seg(store, s, 0, 10.0, 15.0, "Erster Satz.")
    seg(store, s, 1, 50.0, 58.0, "Zweiter Satz.", channel=1, speaker="Ben")
    mt = MinuteTracker(store, s, grace=3.0, hard_grace=15.0)
    assert mt.due(62.9, None) == []
    assert mt.due(63.0, 57.0) == []                 # a segment that started in minute 0 is still open
    assert mt.due(63.5, 61.0) == [0]                # pending segment belongs to minute 1: no reason to wait
    m = mt.close(0, T0 + 63.5)
    assert m["text"] == "Erster Satz. Zweiter Satz." and m["speakers"] == ["Anna", "Ben"]
    assert m["segment_ids"] == [f"{s['id']}-00000", f"{s['id']}-00001"] and m["start"] == 0 and m["end"] == 60
    assert m["wall_start"] == "2026-12-02T14:00:00.000+01:00"
    assert mt.due(130.0, 70.0) == []                # blocked by a pending segment from minute 1
    assert mt.due(135.0, 70.0) == [1]               # hard grace reached
    mt.close(1, T0 + 135)
    seg(store, s, 2, 59.5, 66.0, "Spaet.")          # late final for the closed minute 0
    assert "Spaet." in mt.late_final(0, T0 + 136)["text"]
    assert store.minute(s["id"], 0)["text"].endswith("Spaet.")
    assert [m["n"] for m in store.minutes(s["id"], since=0)] == [1]
    assert mt.due(150.0, None, final=True) == [2]   # session stop closes the partial last minute
    assert mt.due(150.0, None, final=True) == []


def test_exports(tmp_path):
    store = Store(tmp_path)
    s = store.start_session("Keynote PQC", T0, {})
    seg(store, s, 0, 1.5, 4.25, "Guten Tag.")
    seg(store, s, 1, 61.0, 3725.5, "Zweite Minute.", speaker="Ben")
    store.record({"type": "bookmark", "session_id": s["id"], "t": 30.0, "wall": store.wall(T0 + 30), "label": "Demo"})
    md = export.export(store, s["id"], "md")
    assert md.startswith("# Keynote PQC") and "## Minute 1 · 01:00" in md and "**Ben** `01:01` Zweite Minute." in md
    assert md.index("Bookmark 00:30") < md.index("Zweite Minute")
    srt = export.export(store, s["id"], "srt")
    assert "1\n00:00:01,500 --> 00:00:04,250\nAnna: Guten Tag.\n" in srt and "01:02:05,500" in srt
    vtt = export.export(store, s["id"], "vtt")
    assert vtt.startswith("WEBVTT\n") and "00:00:01.500 --> 00:00:04.250\n<v Anna>Guten Tag." in vtt
    data = json.loads(export.export(store, s["id"], "json"))
    assert data["session"]["title"] == "Keynote PQC" and len(data["segments"]) == 2 and data["bookmarks"][0]["label"] == "Demo"


def test_vocab_replacements_and_swiss_spelling(tmp_path):
    (tmp_path / "vocab.txt").write_text("# a comment\nML-KEM | ML Kem, ML chem\nML-DSA | ML DSA, MLDSA\nNVIDIA | Nvidia, Invidia\n"
                                        "Kyber | Kiber\nAcme | Akme, Ack Me\nharvest now decrypt later\n", encoding="utf-8")
    v = Vocab.load(tmp_path / "vocab.txt")
    assert "ML-KEM" in v.terms and "harvest now decrypt later" in v.terms
    out = postprocess("Wir nutzen ml chem und MLDSA von nvidia, sagt ack me.  Das heißt Straße.", v, True)
    assert out == "Wir nutzen ML-KEM und ML-DSA von NVIDIA, sagt Acme. Das heisst Strasse."
    assert Vocab.load(ROOT / "config" / "vocab.txt").terms                   # the list that comes with the repository reads
    assert postprocess("Die Kiberattacke", v) == "Die Kiberattacke"          # whole words only
    assert postprocess("Straße", None, swiss_spelling=False) == "Straße"


def test_abbreviations_are_not_sentence_ends():
    from types import SimpleNamespace as T
    from livetx.engine import _is_abbreviation
    def toks(*pieces):
        return [T(piece=p) for p in pieces]
    for pieces, i in ((("▁Herr", "n", "▁G", "."), 3), (("▁Dr", "."), 1), (("▁am", "▁", "2", "."), 3),
                      (("▁z", ".", "B", "."), 3), (("▁Prof", "."), 1)):
        assert _is_abbreviation(toks(*pieces), i), pieces
    for pieces, i in ((("▁Das", "▁ist", "▁so", "."), 3), (("▁Besitz", "."), 1), (("▁Frage", "?"), 1),
                      (("▁Freu", "d", "."), 2)):
        assert not _is_abbreviation(toks(*pieces), i), pieces
