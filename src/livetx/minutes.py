"""Minute buckets: what the story stage works from, one picture per closed minute.

Minute n covers session time [60n, 60(n+1)). A segment belongs to the minute it
starts in. A minute is closed once the session clock is `grace` seconds past
its end and no segment that started in it is still open or awaiting its final
text; after `hard_grace` seconds it is closed regardless. A final that arrives
after its minute was closed updates the stored minute and is reported as
`minute_updated`.
"""
from __future__ import annotations


def build_minute(store, session: dict, n: int, closed_epoch: float) -> dict:
    segs = store.segments(session["id"], minute=n)
    speakers = []
    for s in segs:
        if s["speaker"] not in speakers:
            speakers.append(s["speaker"])
    return {
        "type": "minute", "session_id": session["id"], "n": n, "start": 60.0 * n, "end": 60.0 * (n + 1),
        "wall_start": store.wall(session["started_epoch"] + 60.0 * n),
        "text": " ".join(s["text"] for s in segs),
        "segment_ids": [s["id"] for s in segs], "speakers": speakers,
        "language": store.minute_language(session["id"], n),
        "closed_wall": store.wall(closed_epoch),
    }


class MinuteTracker:
    def __init__(self, store, session: dict, grace: float = 3.0, hard_grace: float = 15.0, first_open: int = 0):
        self.store, self.session = store, session
        self.grace, self.hard_grace = grace, hard_grace
        self.next_n = first_open                 # lowest minute not yet closed

    def due(self, t: float, earliest_pending_start: float | None, final: bool = False) -> list[int]:
        """Minutes to close now. `earliest_pending_start`: start of the oldest unfinished segment."""
        out = []
        while True:
            end = 60.0 * (self.next_n + 1)
            if final:
                if 60.0 * self.next_n >= t:
                    break                         # at session stop also close the last, partial minute
            else:
                blocked = earliest_pending_start is not None and earliest_pending_start < end
                if t < end + self.grace or (blocked and t < end + self.hard_grace):
                    break
            out.append(self.next_n)
            self.next_n += 1
        return out

    def close(self, n: int, epoch: float) -> dict:
        rec = build_minute(self.store, self.session, n, epoch)
        self.store.record(rec)
        # the event also says whether the story stage has already delivered a picture for this minute
        return {**rec, **self.store.minute_image_fields(self.session["id"], n)}

    def late_final(self, minute: int, epoch: float) -> dict | None:
        """A final arrived for an already closed minute: rebuild it."""
        if minute >= self.next_n:
            return None
        return self.close(minute, epoch)
