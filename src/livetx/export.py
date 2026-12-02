"""Transcript exports: Markdown, SRT, WebVTT, JSON."""
from __future__ import annotations

import json

FORMATS = {"md": "text/markdown", "srt": "application/x-subrip", "vtt": "text/vtt", "json": "application/json"}


def clock(t: float, sep: str = ",", hours: bool = True) -> str:
    ms = int(round(t * 1000))
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d}{sep}{ms:03d}" if hours else f"{h * 60 + m:02d}:{s:02d}"


def to_markdown(session, segments, minutes, bookmarks, summary=None, images=None) -> str:
    """`images`: minute number -> path of its picture relative to the session directory."""
    out = [f"# {session['title'] or session['id']}", "",
           f"Session `{session['id']}` · started {session['started_wall']}"
           + (f" · stopped {session['stopped_wall']}" if session.get("stopped_wall") else " · running"), ""]
    images = images or {}
    versions = list((summary or {}).get("versions", {}).values())
    for v in versions:                              # one summary per language, German first
        tag = f" ({v['language']})" if len(versions) > 1 else ""
        out += [f"## Summary{tag}" + (f": {v['title']}" if v.get("title") else ""), "", v["text"], ""]
        for h in v.get("highlights") or []:
            out += [f"- Minute {h['minute']}: {h['caption']}".rstrip(": ")]
        out += [""] if v.get("highlights") else []
    if versions and summary.get("audio_path"):
        out += [f"Narration: [{summary['audio_path']}]({summary['audio_path']})", ""]
    marks = sorted(bookmarks, key=lambda b: b["t"])
    minute = None
    for s in segments:
        while marks and marks[0]["t"] <= s["start"]:
            b = marks.pop(0)
            out += [f"> **Bookmark {clock(b['t'], hours=False)}** {b['label']}".rstrip(), ""]
        if s["minute"] != minute:
            minute = s["minute"]
            out += [f"## Minute {minute} · {clock(60 * minute, hours=False)}", ""]
            if minute in images:
                out += [f"![Minute {minute}]({images[minute]})", ""]
        out += [f"**{s['speaker']}** `{clock(s['start'], hours=False)}` {s['text']}", ""]
    for b in marks:
        out += [f"> **Bookmark {clock(b['t'], hours=False)}** {b['label']}".rstrip(), ""]
    return "\n".join(out)


def to_srt(session, segments, minutes, bookmarks) -> str:
    out = []
    for i, s in enumerate(segments, 1):
        out += [str(i), f"{clock(s['start'])} --> {clock(max(s['end'], s['start'] + 0.2))}",
                f"{s['speaker']}: {s['text']}", ""]
    return "\n".join(out)


def to_vtt(session, segments, minutes, bookmarks) -> str:
    out = ["WEBVTT", ""]
    for s in segments:
        out += [s["id"], f"{clock(s['start'], '.')} --> {clock(max(s['end'], s['start'] + 0.2), '.')}",
                f"<v {s['speaker']}>{s['text']}", ""]
    return "\n".join(out)


def to_json(session, segments, minutes, bookmarks, summary=None) -> str:
    return json.dumps({"session": session, "segments": segments, "minutes": minutes, "bookmarks": bookmarks,
                       "summary": summary}, ensure_ascii=False, indent=2)


def export(store, session_id: str, fmt: str) -> str:
    session = store.session(session_id)
    if session is None:
        raise KeyError(session_id)
    args = (session, store.segments(session_id), store.minutes(session_id), store.bookmarks(session_id))
    if fmt in ("srt", "vtt"):
        return {"srt": to_srt, "vtt": to_vtt}[fmt](*args)
    # paths in the Markdown are relative to data/sessions/<id>/, where the files are
    sdir = store.session_dir(session_id)
    summary = store.summary(session_id)
    images = {}
    for img in store.images(session_id):
        found = store.image_file(session_id, img["n"])
        if found and img["status"] == "done":          # not the ones the operator took off the screen
            images[img["n"]] = found[0].relative_to(sdir).as_posix()
    if fmt == "md":
        audio = store.summary_audio_file(session_id)
        if summary and audio:
            summary = {**summary, "audio_path": audio[0].relative_to(sdir).as_posix()}
        return to_markdown(*args, summary=summary, images=images)
    return to_json(*args, summary=summary)


def bundle(store, session_id: str) -> bytes:
    """Everything of one session in a zip file: the transcript in all four formats, the pictures and the
    narrations. The Markdown file refers to the pictures by the paths they have inside the zip."""
    import io
    import zipfile
    if store.session(session_id) is None:
        raise KeyError(session_id)
    sdir = store.session_dir(session_id)
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for fmt in FORMATS:
            z.writestr(f"transcript.{fmt}", export(store, session_id, fmt))
        for folder in ("images", "summary"):               # pictures (also hidden ones) and narrations as stored
            for f in sorted((sdir / folder).glob("*")) if (sdir / folder).is_dir() else []:
                if f.is_file() and not f.name.startswith("."):
                    z.write(f, f"{folder}/{f.name}", compress_type=zipfile.ZIP_STORED)
    return out.getvalue()
