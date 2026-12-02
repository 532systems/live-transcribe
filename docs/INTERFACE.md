# Interface

Everything is served by one process on one port (default `http://127.0.0.1:8080`,
see `[server]` in `config/default.toml`). No authentication: the service binds
to localhost unless configured otherwise. The one exception is the
token for the endpoints a second machine writes to, see
"Image, summary and narration stage" below.

- `GET /` — audience view
- `GET /operator` — operator view
- `GET /preflight` — the state of both machines on one page
- `GET /static/...` — bundled assets (CSS, JS, font)
- `GET /api/...`, `POST /api/...` — REST, JSON (a few routes are `PATCH` or `DELETE`)
- `WS /ws` — live events, JSON text frames, server to client only

| Chapter | What it covers |
|---|---|
| Concepts, Segment | the terms and the one object everything else refers to |
| WebSocket events | what a connected page or service is told, and when |
| REST | state, sessions, settings, transcript, minutes, exports |
| Programme and talks | the talks of an event, who is on which transmitter, picture styles |
| Microphone switches and display language | who is speaking, and the transcript in the language of the audience |
| Image, summary and narration stage | what the second machine pushes back: pictures, summaries, its heartbeat |
| Voice library | voices made on the operator page, and the narration in them |
| Synthesis | one slide across the talks |
| Preflight | is the setup ready, on both machines |
| The pages | what the audience view and the operator view do with all of this |
| Files on disk, Adding a consumer | where everything is kept; how another service joins |

## Concepts

| Term | Meaning |
|---|---|
| Session | One recording run, started and stopped by the operator (for example one talk). Id is the local start time, `YYYYMMDD-HHMMSS`. |
| Session time | Seconds since the session started, counted on the audio clock (samples captured ÷ sample rate). Monotonic. If the device is unplugged or the service restarts, session time keeps running with the wall clock, so timestamps before and after a gap line up. |
| Wall time | ISO 8601 with offset in the configured time zone (`[storage] timezone`, default `Europe/Zurich`), millisecond precision. |
| Segment | One utterance of one channel, from speech start to the next pause (about 0.66 s at the default chunk size: the pause plus the time the recogniser needs to deliver the last word). In speech without pauses a segment is closed at each sentence end once it is 3 s long, and unconditionally after 20 s. Has a stable `id` from its first partial to its final. Exactly one `final` is sent per `id`. |
| Minute | Bucket `n` covers session time `[60n, 60(n+1))`. A segment belongs to the minute it **starts** in. |
| Channel | `0` = transmitter 1 (left), `1` = transmitter 2 (right). One speaker per channel. |
| Programme, talk | The optional list of the talks of an event (`config/event.toml`). A session started from a talk carries its key. |
| Story service | The service on the second machine (`src/livestory`), also called the story stage or story machine: it listens to this service and pushes pictures, summaries, narrations, translations and the slide across the talks back. |

## Segment

The same object is sent as the `final` event, stored in
`data/sessions/<id>/events.jsonl` (with `"type": "segment"`) and returned by
`GET /api/segments`.

```json
{
  "type": "final",
  "id": "20261202-140000-00007",
  "session_id": "20261202-140000",
  "seq": 7,
  "channel": 0,
  "speaker": "Anna Muster",
  "language": "de",
  "start": 63.42,
  "end": 68.91,
  "wall_start": "2026-12-02T14:01:03.420+01:00",
  "wall_end": "2026-12-02T14:01:08.910+01:00",
  "t_final": 69.74,
  "minute": 1,
  "text": "ML-KEM ersetzt den klassischen Schlüsselaustausch.",
  "text_streaming": "ML Kem ersetzt den klassischen Schlüsselaustausch",
  "is_final": true,
  "confidence": null,
  "words": [
    {"w": "ML-KEM", "start": 63.52, "end": 64.08},
    {"w": "ersetzt", "start": 64.16, "end": 64.56}
  ],
  "source": "final:canary-1b-v2",
  "translation": {"en": "ML-KEM replaces the classical key exchange."}
}
```

| Field | Notes |
|---|---|
| `start`, `end` | Session time of the first and last speech in the segment. |
| `t_final` | Session time at which the final text was emitted. `t_final − end` is the audio-to-final latency. |
| `language` | `"de"` or `"en"`: the language of the text. With the Canary final pass it is identified per segment from the audio, whatever the language setting says (segments under 2 s take the channel's last identified language). Without a final pass it is the pinned language or, in `auto`, the streaming model's tag. |
| `text` | Final text after vocabulary replacement and Swiss spelling. |
| `text_streaming` | What the streaming model had produced when the segment closed (what the audience saw as the partial). Equal to `text` before clean-up when no final-pass model is configured. Can be empty if only the final-pass model recognised the speech. |
| `confidence` | 0–1, or `null` if the model in use does not provide it. |
| `words` | Word timings in session time. May be empty. Words are as recognised, before vocabulary replacement. With a final-pass model they come from its alignment (and carry `conf` when the model provides it); otherwise from the streaming model, accurate to roughly ±0.2 s. |
| `source` | `"final:<model name>"` when the final-pass model produced the text, `"streaming"` when no final-pass model is configured or it returned nothing. |
| `translation` | `{"en": "..."}` for a segment spoken in German, `{"de": "..."}` for one spoken in English: what was said, in the other language. First the one the final-pass model makes from the audio of the segment in the same step as `text` (a translation of what was heard, not of `text`; quick, and a rarer word or a name can come out wrong). `{}` or absent when none was made: no final-pass model or not `canary-1b-v2`, `[asr] translate = false`, the finished text is the streaming text, or the model wrote nothing usable. The vocabulary's replacements apply to it as to `text`. A moment later the story service's translation takes its place (see "Microphone switches and display language"). |
| `translation_by` | `{"en": "final"}` or `{"en": "stage"}`: who made the translation that stands in `translation`. Absent in the `final` event (there it is always the final-pass model's). |

## WebSocket events

Connect to `/ws`. The first frame is always `hello`; after that events arrive
as they happen. Every event is a JSON object with a `type`.

| Events | Described in |
|---|---|
| `hello`, `state`, `partial`, `final`, `segment_dropped`, `minute_closed`, `minute_updated`, `levels`, `alarms`, `stats`, `telemetry`, `session`, `config`, `bookmark` | this chapter |
| `translation` | Microphone switches and display language |
| `minute_image`, `summary`, `summary_play`, `stage_status` | Image, summary and narration stage |
| `voices`, `narration_request`, `narration_status` | Voice library |
| `synthesis`, `synthesis_request`, `synthesis_narration_request`, `synthesis_narration_status`, `synthesis_play` | Synthesis |

### `hello`

```json
{
  "type": "hello",
  "state": { "...": "same object as GET /api/state" },
  "segments": [ { "...": "the most recent finals of the session, oldest first (max 200)" } ],
  "partials": [ { "...": "currently open partials" } ],
  "minutes": [ { "...": "closed minutes of the session" } ],
  "bookmarks": [ { "id": 1, "t": 41.2, "wall": "2026-12-02T14:00:41.200+01:00", "label": "" } ],
  "images": [ { "...": "image state per minute, payload of minute_image without type" } ],
  "summary": null,
  "synthesis": null,
  "voices": [ { "...": "every voice of the voice library" } ],
  "recording": null,
  "stage": null,
  "build": "19ae3c2f5d1"
}
```

`segments`, `minutes`, `bookmarks`, `images` and `summary` are those of the
running session; while none is running, of the session the pages show (the one
brought back with `POST /api/review`, else the most recent one). `images` has
one entry for every minute the story stage has reported on, closed or not;
`summary` is the payload of the `summary` event without `type`, or `null`.
`synthesis` is the newest synthesis object (see "Synthesis"), or `null`.
`voices` and `recording` are as in `GET /api/voices`. `stage` is the last
heartbeat of the story service as `GET /api/stage/status` returns it, or `null`.

`build` names the newest change among the files of the pages; a page whose own
(`<meta name="livetx-build">`) is older loads itself again, once per build. A
display that stays open across an update of the service therefore never keeps
running the scripts from before it.

Besides a connection, two operator actions send a fresh `hello` to every
client: `POST /api/review` and `DELETE /api/sessions/{id}`.

### `state`

Sent when the overall state changes outside the other events: when the models
finish loading (`ready` becomes true) or fail to load (`error` is a string).
The payload replaces `hello.state`.

```json
{"type": "state", "state": { "...": "same object as GET /api/state" }}
```

### `partial`

Sent whenever the text of an open segment changes. Replace the previous
partial with the same `id`.

```json
{
  "type": "partial",
  "id": "20261202-140000-00008",
  "session_id": "20261202-140000",
  "seq": 8,
  "channel": 0,
  "speaker": "Anna Muster",
  "language": "de",
  "start": 70.05,
  "t": 71.31,
  "text": "Das bedeutet für uns"
}
```

### `final`

A segment object (above) with `"type": "final"`. Replaces the partial with the
same `id`.

### `segment_dropped`

The open segment turned out to contain no speech; remove its partial.

```json
{"type": "segment_dropped", "id": "20261202-140000-00009", "session_id": "20261202-140000"}
```

### `minute_closed`

Sent once per minute, about 3 s after the full minute (`minute_grace_s`), or
later if a segment that started in that minute is still open (at most
`minute_hard_grace_s` = 15 s after the minute). At session stop the last,
partial minute is closed too. The story service draws its picture on this event.

```json
{
  "type": "minute_closed",
  "session_id": "20261202-140000",
  "n": 1,
  "start": 60.0,
  "end": 120.0,
  "wall_start": "2026-12-02T14:01:00.000+01:00",
  "closed_wall": "2026-12-02T14:02:03.050+01:00",
  "text": "ML-KEM ersetzt den klassischen Schlüsselaustausch. Das bedeutet für uns ...",
  "segment_ids": ["20261202-140000-00007", "20261202-140000-00008"],
  "speakers": ["Anna Muster"],
  "language": "de",
  "image_url": null,
  "image_status": null
}
```

`language` is the language most of the minute was spoken in (`"de"` or `"en"`,
by length of text, as identified per segment), or `null` for a minute without
speech. The story service writes the caption of the minute's picture in it.

`image_status` is `null` (nothing heard from the story stage for this minute),
`"rendering"`, `"done"`, `"failed"`, `"skipped"` (too little was said for a picture) or `"hidden"` (done, but taken off the
audience view by the operator). `image_url` is set as soon as a picture is
stored, whatever the status; show it only when the status is `"done"`. At
`minute_closed` both are normally still `null`: the picture arrives later and
is announced by `minute_image`.

### `minute_updated`

Same payload as `minute_closed`. Sent if a final arrives after its minute
closed (only possible after the 15 s hard limit).

### `levels` (10 per second, also when no session is running)

```json
{
  "type": "levels",
  "rms": [-34.8, -68.2],
  "peak": [-21.5, -55.0],
  "clips": [0, 0],
  "silent_for": [0.0, 12.4],
  "speech": [true, false]
}
```

`rms` and `peak` in dBFS per channel over the last 100 ms (−200 = digital
silence, which is what the receiver sends when a transmitter is off).
`clips` = clipped samples since start. `silent_for` = seconds below the silence
threshold. `speech` = voice activity after the decision who is speaking: `true`
for one channel at most, and always `false` for a microphone that is switched
off (see "Microphone switches and display language").

### `alarms` (on every change, and in `hello.state`)

```json
{
  "type": "alarms",
  "silence": [false, true],
  "clip": [false, false],
  "mono": false,
  "device": "ok",
  "overruns": 0,
  "backlog": false,
  "language": [null, "en"]
}
```

| Field | Raised when |
|---|---|
| `silence[ch]` | Channel below `silence_dbfs` for more than `silence_alarm_s` (10 s): transmitter off, muted or out of range. Not raised for a microphone that is switched off. |
| `clip[ch]` | A sample at or above `clip_dbfs` within the last 3 s. |
| `mono` | Both channels sample-identical for 2 s: the receiver is in mono mode. |
| `device` | `"ok"`, `"disconnected"` (unplugged; reconnecting), `"starting"`, or `"eof"` (file replay finished). |
| `overruns` | ALSA overruns = dropped audio. Must stay 0. Counted from the moment the models are ready, and from the start of each talk. |
| `backlog` | Recognition is more than 2 s behind the audio. |
| `language[ch]` | The language is pinned, but the final-pass model has identified another language (`"de"` / `"en"`) on this channel in two consecutive segments. `null` otherwise. The finished text is in the spoken language regardless; the live text follows the pin. |

### `stats` (1 per second while a session runs)

```json
{
  "type": "stats",
  "t": 312.4,
  "latency": {
    "partial": {"median": 0.61, "p95": 0.93, "n": 400},
    "final": {"median": 0.74, "p95": 1.12, "n": 57}
  },
  "rtf": 0.047,
  "backlog_s": 0.02,
  "segments": 57,
  "open_segments": 1
}
```

`latency.partial`: seconds from a word being spoken to its first appearance in
a partial (last 400 words). The streaming model reports a word about 0.32 s
after it was spoken (measured); that lag is included, so
this is the delay the audience experiences. `latency.final`: seconds from the
end of a phrase to its final (last 100 segments). `rtf`: model compute time ÷ audio time.
`backlog_s`: audio captured and waiting to be processed.

### `telemetry` (1 per second, always)

```json
{
  "type": "telemetry",
  "wall": "2026-12-02T14:05:12.000+01:00",
  "gpu_clock_mhz": 2411,
  "gpu_clock_max_mhz": 3003,
  "gpu_power_w": 14.2,
  "gpu_temp_c": 51,
  "gpu_util_pct": 9,
  "zones_c": {"thermal_zone0": 64.5, "thermal_zone1": 57.0},
  "zone_max_c": 64.5,
  "mem_total_gb": 121.6,
  "mem_available_gb": 108.3,
  "proc_rss_gb": 6.9,
  "disk_free_gb": 3410.2,
  "uptime_s": 86400,
  "load1": 0.8
}
```

Any value can be `null` if its source is unavailable. The same columns are
written to `data/sessions/<id>/telemetry.csv` once per second during a session.

### `session`

```json
{"type": "session", "event": "started", "session": {"id": "20261202-140000", "title": "Keynote 1", "started_wall": "2026-12-02T14:00:00.000+01:00", "stopped_wall": null, "talk": "ai"}}
```

`event` is `"started"`, `"stopped"` or `"resumed"` (after a restart; the
session id, its segments and its clock are the same as before, and a client
that reconnects gets them in `hello`).

Every session object (this event, `state.session`, `GET /api/sessions`, the
JSON export) carries `talk`: the key of the talk of the programme it was
started from, or `null` for a session started without one.

### `config`

Sent when a setting changes: the operator changed it, or a session started and
that changed one.

```json
{"type": "config", "config": {"language": "de", "chunk_ms": 560, "speakers": ["Anna Muster", "Ben Beispiel"], "speakers_talk": "ai",
  "show_partials": true, "theme": "light", "final_model": "canary-1b-v2", "audience_mode": "live", "layout": "strip", "images": true,
  "standby_title": "Tech Session", "next_title": "", "style": "editorial", "voice": "", "blank": "", "synthesis_language": "de",
  "mics": [true, true], "display_language": ""}}
```

Settings of the recognition:

| Key | Values | Meaning |
|---|---|---|
| `language` | `"de"` / `"en"` / `"auto"` | Steers the live (partial) text: `"de"` / `"en"` pin it for all channels; `"auto"` lets every channel follow the language the final-pass model last identified on it (the streaming model's own detection is used until the first segment is finished). |
| `chunk_ms` | `320` / `560` / `1120` | Chunk size of the streaming recogniser. |
| `speakers` | one name per channel | The names on the transmitters. A change applies to what is said from then on. |
| `speakers_talk` | `""` or the key of a talk | For which talk of the programme the names in `speakers` were last filled in (see "Programme and talks"). |
| `mics` | `[true, true]`, one per channel | A microphone that is `false` writes no text (see "Microphone switches and display language"). |
| `final_model` | name, or `"none"` | The configured final-pass model. Read-only: `POST /api/config` does not change it. |

`language` and `chunk_ms` apply to segments that start after the change; a
segment that is open at that moment is closed at its last recognised word and
continued as another segment under the changed setting.

Settings of the audience display, so that the operator can change the
projector from the laptop:

| Key | Values | Audience view |
|---|---|---|
| `show_partials` | `true` / `false` | text that is still being recognised is shown in grey, or not at all |
| `theme` | `"light"` / `"dark"` | |
| `audience_mode` | `"live"` / `"story"` / `"standby"` / `"synthesis"` | the transcript; the illustrated summary of the session; a title only; the slide across the talks |
| `layout` | `"strip"` / `"split"` | live mode: transcript across the full width, or transcript left and the latest picture large on the right |
| `images` | `true` / `false` | `false` suppresses every picture (tiles stay neutral, layout falls back to strip) |
| `display_language` | `""` / `"de"` / `"en"` | the language the live transcript is shown in; `""`: as spoken (see "Microphone switches and display language") |
| `blank` | `""` / `"black"` / `"white"` | the display shows nothing but that colour |
| `synthesis_language` | `"de"` / `"en"` | which version of the slide across the talks is shown |
| `standby_title` | string, max 120 | what standby shows. Starts as the `name` of the event in `config/event.toml` (empty without one); the operator view has a field for it. It stays through the talks |
| `next_title` | string, max 120 | title of the next talk: standby shows it while `standby_title` is empty and no session is running; the operator view sets it from its session title field and from the talk picked |

Settings the story service follows:

| Key | Values | Meaning |
|---|---|---|
| `style` | key of a picture style | The look the next picture is drawn in (see "Programme and talks"). |
| `voice` | `""` or the id of a `ready` voice | The voice the summary and the slide are read out in; `""`: no narration (see "Voice library"). |

Starting a session sets `audience_mode` back to `"live"` and clears
`next_title`; started from a talk, it also sets `style`, `speakers` and
`speakers_talk` (a `config` event follows the `session` event if that changed
anything). A `standby_title` that equals the event's name is not written to the
settings file, so it follows a later change of that name; one the operator
typed, or emptied, is kept.

The settings are kept in `data/settings.json` and survive a restart: the
display settings, the names, `style`, `voice` and `display_language` always;
`language`, `chunk_ms` and `mics` only when a session was interrupted
(otherwise the configuration decides the first two and every microphone is
on, so that a switch left off cannot silence the next talk); `blank` never.

### `bookmark`

```json
{"type": "bookmark", "session_id": "20261202-140000", "id": 3, "t": 412.7, "wall": "2026-12-02T14:06:52.700+01:00", "label": "Demo starts"}
```

## REST

Errors are `{"detail": "..."}` with a 4xx status: 409 for an action that does
not fit the current state, 422 for an invalid value, 404 for something that
does not exist. POST bodies are JSON objects; `{}` or no body is accepted
where every field is optional.

### `GET /api/state`

```json
{
  "session": {"id": "20261202-140000", "title": "Keynote 1", "started_wall": "2026-12-02T14:00:00.000+01:00", "stopped_wall": null, "talk": "ai"},
  "review": null,
  "running": true,
  "t": 312.4,
  "ready": true,
  "config": { "...": "as in the config event" },
  "device": {"status": "ok", "description": "hw:CARD=Rx,DEV=0 (48000 Hz, 2 ch, S24_3LE)", "channels": 2, "overruns": 0, "reconnects": 0},
  "alarms": {"silence": [false, false], "clip": [false, false], "mono": false, "device": "ok", "overruns": 0, "backlog": false, "language": [null, null]},
  "error": null,
  "models": {"streaming": "nemotron-3.5-asr-streaming-0.6b", "final": "canary-1b-v2", "translation": true, "final_configured": "canary-1b-v2", "final_error": null, "boosting": true, "boosting_backend": "triton", "load_s": 28.4,
             "list": [{"key": "streaming", "name": "nemotron-3.5-asr-streaming-0.6b", "state": "ok", "detail": null},
                      {"key": "final", "name": "canary-1b-v2", "state": "ok", "detail": null},
                      {"key": "vad", "name": "silero-vad", "state": "ok", "detail": null}]}
}
```

`session` is the running session, or while none is running (`running` tells
which) the session the pages show: the one brought back for review, else the
most recent one; `null` if there is none. `review` is the id of a session
brought back with `POST /api/review`, else `null`. `t` is `null` when no
session is running.
`ready` is false until the streaming model is loaded; `error` is a message if
that failed. The final-pass model loads afterwards: `models.final` is `null`
until it is ready (finals are the streaming text until then, `source`
`"streaming"`), and `models.final_error` is set if it could not be loaded.
`models.translation` is `true` while finished text comes with its first
translation (see `translation` under "Segment").
`models.list` says the same in the form in which the story machine reports its
own models (`models` of `POST /api/stage/status`): one entry per model with
`key` (`streaming`: the live text, `final`: the finished text, absent when none
is configured, `vad`: the speech detector), `name`, `state` (`"ok"`,
`"loading"` or `"down"`) and `detail` (why it is down). The operator page lists
both machines' models from these, with what each is for.

Changes of `device.description` or `device.reconnects` are not pushed; poll
this endpoint if you need them. `device.overruns` counts like the `overruns`
alarm.

### `POST /api/session/start`

Body (optional): `{"title": "Keynote 1", "speakers": ["Anna Muster", "Ben Beispiel"], "talk": "ai"}`.
`speakers` sets the names of the channels as `POST /api/config` does, before
the first segment (422 if it is not a list). `talk` starts the session from a
talk of the programme: the talk's picture style is applied, its title is used
unless `title` is given, and its `names` become the speaker names unless
`speakers` is given (422 for an unknown key; see "Programme and talks"). The
operator page sends what stands in its title and speaker fields. Returns the
session. 409 if one is running or the models are still loading.

### `POST /api/session/stop`

Closes open segments, closes remaining minutes, stops recording. Returns the
session. 409 if none is running. The story service then writes the summaries;
if this stop completes the programme, the slide across the talks is asked for
(see "Synthesis").

### `POST /api/config`

Body: any subset of the keys of the `config` event except `final_model`, for
example `{"language": "auto", "layout": "split", "mics": [true, false], "display_language": "en"}`.
Returns the full config and broadcasts a `config` event. 422 for a value that
is not allowed: one outside the lists above, a `style` that is not a key of
the picture styles, a `voice` that is not `""` or the id of a kept voice, a
`speakers_talk` that is not `""` or the key of a talk. `next_title` is ignored
(stays empty) while a session is running. A `speakers` or `mics` list shorter
than the number of channels changes the first channels only.

### `POST /api/bookmark`

Body (optional): `{"label": "Demo starts"}`. Marks the current session time. Returns the bookmark. 409 if no session is running.

### `GET /api/sessions`

List of all sessions, newest first.

### `DELETE /api/sessions/{id}`

Deletes a finished session for good: its transcript, recording, pictures,
summary and narrations are removed from the transcription machine (rows and
`data/sessions/<id>/`). 404 for an unknown id, 409 while it is running or
still being closed. Every client gets a fresh `hello`; the pages show the most
recent session that is left, and a review of the deleted one ends. Answer:
`{"deleted": "<id>", "session": "<id shown after that, or null>"}`. The story
service's own working notes of that session (`jobs.jsonl` on the second
machine) stay until `data/story/` is deleted there. The operator view asks for
a second click before it sends this.

### `POST /api/review`

Shows a talk that is over on all pages again, for a review at the end. Body:
`{"session": "<id>"}`, or `{"session": null}` for the most recent one. Only
while no session runs (409 otherwise); 422 for an unknown id. Every client
gets a fresh `hello` for that session, as after a reconnect; `state.review` is
its id, or `null` when it is the most recent one anyway. The story service
then makes up for anything that talk still lacks. Starting a session ends the
review. Everything that refers to "the current session" (narration, play,
export) means the talk shown. Answer: `{"review": "<id>" | null, "session": "<id shown>"}`.

### `GET /api/segments?session=<id>&since_seq=<n>`

Final segments with `seq > n` (default: all), ordered by start. `session`
defaults to the running session, else the one the pages show, here and below.

### `GET /api/minutes/{n}?session=<id>`

One closed minute (payload as in `minute_closed`, without `type`). 404 if that
minute is not closed yet.

### `GET /api/minutes?since={n}&session=<id>`

All closed minutes with number greater than `n` (default: all), ascending. A
polling consumer keeps the highest `n` it has seen and passes it as `since`.

```json
[
  {"session_id": "20261202-140000", "n": 2, "start": 120.0, "end": 180.0, "wall_start": "2026-12-02T14:02:00.000+01:00", "closed_wall": "2026-12-02T14:03:03.020+01:00", "text": "...", "segment_ids": ["20261202-140000-00012"], "speakers": ["Anna Muster"], "language": "de", "image_url": "/api/minutes/2/image?session=20261202-140000&v=1", "image_status": "done"}
]
```

### `GET /api/export/{format}?session=<id>`

`format` is `md`, `srt`, `vtt`, `json` or `zip`. Returned as a file download.
`json` is `{"session", "segments", "minutes", "bookmarks", "summary"}` with the
payloads described here (`summary` is `null` if there is none); its `session`
is the stored record, which has `started_epoch`, `stopped_t` and the `settings`
the session was started with besides the public fields. `md` begins
with the summaries if there are any and references each minute's picture under
its heading, with paths relative to `data/sessions/<id>/`
(`images/minute_003.png`, and the newest narration under `summary/`); pictures
the operator has hidden are left out. `srt` and `vtt` contain the transcript
only. `zip` is everything of a talk in one file: the transcript in all four
formats, `images/` and `summary/` (the narrations). 404 for another format.

### `GET /api/telemetry`

The latest telemetry sample (payload as in the `telemetry` event, without `type`).

## Programme and talks

`config/event.toml` (optional) lists the talks of the event. See
`config/event.example.toml`.

### `GET /api/programme`

```json
{
  "event": {"name": "Tech Session", "host": "Ben Beispiel", "summary_languages": ["de", "en"], "style": "editorial"},
  "styles": [
    {"key": "editorial", "text": "flat editorial illustration, muted colours, clean geometric shapes, soft paper texture"},
    {"key": "ink", "text": "fine black ink line drawing on off-white paper with a single red accent colour, ..."}
  ],
  "talks": [
    {"key": "ai", "title": "Keynote 1", "speakers": ["Anna Muster"], "names": ["Anna Muster", "Ben Beispiel"], "style": "ink"}
  ]
}
```

`event` is `null` and `talks` is empty when there is no programme file;
`styles` is always there. `summary_languages` are the languages the story
service writes a summary in. The story service reads the programme from this
route, so the file exists on the transcription machine only.

### Who is on which transmitter

A talk's `speakers` are the people who give
it; the summary and the synthesis slide name them. `event.host` (`host` in the
programme file, `""` if none) is who leads through the event: in a talk that
names one speaker the host has the second transmitter. `names` is the result,
one name per channel: the talk's speakers, and behind a single one the host.
A talk that names two speakers keeps both.

The operator page puts a talk's title and `names` into its fields when the
talk is picked
(`POST /api/config {"next_title": "...", "speakers": [...], "speakers_talk": "<key>"}`),
so that the operator sees and can change them before the start, and sends what
stands in them with the start. The
setting `speakers_talk` says for which talk the names in `speakers` were last
filled in (`""`: none; a start from a talk sets it too). A page that merely
suggests a talk (it was loaded, or a session has stopped) fills the names only
if `speakers_talk` is another talk's, so a name the operator changed stays
when the page is loaded again, on that screen or another.

### Picture styles

`styles` lists the looks the operator can switch between,
in display order: six are built in (`editorial`, `ink`, `papercraft`, `riso`,
`watercolour`, `blueprint`) and the programme file can add to them or reword
one in its `[styles]` table. `event.style` and a talk's `style` are keys of
that list; a talk's `style` is `null` when it starts in the event's.

The style in use is the setting `style` in `config` (`state.config.style`, the
`config` event, `POST /api/config {"style": "<key>"}`; 422 for a key that is
not in the list). Starting a session from a talk sets it to that talk's style.
The story service draws every picture in the style that is set at the moment
it starts on the picture, so a switch applies from the next picture on;
pictures already drawn keep their look.

## Microphone switches and display language

### Who is speaking

One microphone at a time (`Floor` in `src/livetx/engine.py`). A voice reaches
every microphone on a stage, the others only quieter; if each of them counted,
a transmitter that merely hears the speaker would write the talk a second time
in scraps. A microphone has the
floor while it is within 3 dB of the loudest one (loudness over 0.32 s), through pauses of up to 0.38 s;
then the loudest one with speech in it, among those within `[segment] crosstalk_margin_db` of the loudest,
takes over. `speech` in `levels` is therefore `true` for one channel at most.
Of two people talking at the same moment only one is written. A segment with
less than 0.16 s of speech is dropped whatever was recognised in it.

`config.mics` has one switch per microphone (`[true, true]`). A microphone that
is `false` writes no text, and the others are not measured against it when the
service decides who is speaking. It is still metered (`levels`) and recorded;
its `speech` in `levels` is `false` and it raises no silence alarm. A shorter
list changes the first channels only. After a start of the service every
microphone is on, unless a talk was interrupted: that one goes on with the
switches it had.

### The transcript in the language of the audience

`config.display_language` (`""`, `"de"`, `"en"`) is the language the audience
display shows the live transcript in. `""`: as spoken. Otherwise a segment
spoken in the other language is shown in its `translation`, and until that is
there as spoken, in the colour of text still in the making. The setting is
kept across restarts.

Every finished segment gets up to two translations (fields `translation` and
`translation_by` under "Segment").

**The first** comes with the `final` event: the final-pass model writes it
from the audio of the segment in the same step as `text`.
`state.models.translation` is `true` while that happens. Measured on recorded
sessions: it adds about 0.1 s to a sentence and 0.3 s to 15 s of speech
(`final` arrives that much later).

**The better one** comes from the story service (`src/livestory/translate.py`): for every `final`
event whose language is not `config.display_language` (and only while that is set) its language model
translates `text`, with the four segments before it as context, and delivers the result:

| Route | |
|---|---|
| `POST /api/segments/{id}/translation` (stage token) | Body `{"language": "en", "text": "...", "model": "gemma4-26b", "session_id": "..."}`. 404 for an unknown segment (or one of another session than `session_id`), 422 when `language` is the one spoken or `text` is empty. Stored in the session's journal as `segment_translation`; answers with, and broadcasts, the event below. |

```json
{"type": "translation", "id": "20261202-140000-00012", "session_id": "20261202-140000", "language": "en", "text": "He had five golden points and no name of his own yet.", "by": "stage"}
```

The heartbeat of the story service carries `"translate": true` while it does this (the feature is on and
the model for it is up); `stage_status` passes it on. The audience display then keeps a finished segment as
spoken, in the colour of text in the making, until this translation arrives, for at most 3.5 s; after that,
and whenever the story service does not say `translate`, it shows the first translation at once. Measured
across the two machines (a reading of 36 s, 8 segments): the story service's translation
arrived 0.33 to 0.81 s after `final`, median 0.58 s; `final` itself about 1.0 s after the sentence.

## Image, summary and narration stage

The receiving side for the story service (`src/livestory`): a second
machine listens to this service, produces one picture per closed minute and,
once a session has stopped, a summary per language and its narration, and
**pushes** them here. They are stored with the session, broadcast to the
dashboards and handed to a dashboard that connects later in `hello`. Nothing
on this side waits for the stage: without it the minute tiles simply stay
neutral.

The story service runs without models for trials:
`python -m livestory --fake-llm --fake-image --fake-voice` draws labelled
placeholder pictures, assembles the summary from the transcript and narrates
with three tones.

What the stage does:

1. Subscribe to `/ws` and act on `minute_closed` (text of the minute in the
   event), or poll `GET /api/minutes?since=n`.
2. Optionally `POST /api/minutes/{n}/image/status` `rendering`, then
   `POST /api/minutes/{n}/image` with the picture (or status `failed`).
3. On `session` `stopped`: `GET /api/export/json?session=<id>` for the whole
   talk, then `POST /api/sessions/{id}/summary` once per language and
   `POST /api/sessions/{id}/summary/audio` for each narration.
4. Every 5 s: `POST /api/stage/status`, its heartbeat.

The story service also translates the live transcript ("Microphone switches
and display language"), clones the voices and reads the summaries out ("Voice
library") and writes the slide across the talks ("Synthesis").

**Token.** With `[stage] token = "..."` in the configuration, every endpoint
the story service writes to requires the header `X-Stage-Token: <token>` and
answers 403 without it: the `POST` endpoints of steps 2 to 4,
`GET /api/stage/token-check`, `POST /api/segments/{id}/translation` and the
routes marked "stage token" in the chapters "Voice library" and "Synthesis".
With the default empty token they are open, like the rest of the service; the
service refuses to listen on anything but localhost without a token. Reading,
and the operator's controls (`hide`, `summary/play`, `POST /api/config`),
never need the token.

**Session.** The minute endpoints take `?session=<id>`; the default is the
running session, else the one the pages show. A picture may arrive for a minute
that is not closed yet and for a session that has already stopped. 404 for an
unknown session.

### `POST /api/minutes/{n}/image/status`

Body: `{"status": "rendering" | "failed" | "skipped", "detail": "..."}` (`detail`
optional, shown to the operator). Optional progress report; the tile shows "in
progress" and the operator view the state. `"skipped"` says that this minute
gets no picture because too little was said (`detail`: `"3 words"`): the tile
stays neutral and the operator view shows "no picture" instead of "pending". Returns the `minute_image` event it
broadcasts. 422 for another status or a negative `n`.

### `POST /api/minutes/{n}/image`

The body is the picture itself: `Content-Type: image/png`, `image/jpeg` or
`image/webp`, at most 20 MB. Metadata travels as query parameters, all
optional:

| Parameter | Meaning |
|---|---|
| `prompt` | the prompt the picture was generated from |
| `model`, `seed` | what produced it |
| `gen_s` | generation time in seconds |
| `caption` | one line shown under the large picture on the audience view |
| `session` | session id, see above |

```
POST /api/minutes/3/image?gen_s=17.8&seed=42&model=flux&caption=Die%20neuen%20Standards&prompt=...
Content-Type: image/png
X-Stage-Token: <token, if one is configured>

<bytes>
```

415 for another content type, and for a body that is not PNG, JPEG or WebP by
its first bytes (the bytes decide the stored type, not the header); 413 above
20 MB. The file is stored as `data/sessions/<id>/images/minute_<nnn>.<ext>`; a
later upload for the same minute replaces it (and is shown again if the
operator had hidden the one before). Returns the `minute_image` event it
broadcasts, status `"done"`.

### `GET /api/minutes/{n}/image?session=<id>`

The stored picture. 404 if there is none. Also served while the picture is
hidden on the audience view (the operator can still look at it). The `v`
parameter in the URLs this service hands out changes whenever the picture is
replaced, so a browser fetches it again.

### `POST /api/minutes/{n}/image/hide`

Operator control. Body: `{"hidden": true | false}` (default `true`). Takes
the picture of minute `n` off the audience view, or puts it back: the status
becomes `"hidden"` / `"done"` and a `minute_image` event is broadcast. The file
stays stored. 404 if that minute has no picture.

### `GET /api/images?session=<id>`

Image state of every minute the stage has reported on (the payload of
`minute_image` without `type`), ascending. Same as `hello.images`.

### `POST /api/sessions/{id}/summary`

```json
{
  "title": "Post-Quanten-Kryptografie: inventarisieren, priorisieren, hybrid migrieren",
  "text": "First paragraph.\n\nSecond paragraph.",
  "language": "de",
  "highlights": [{"minute": 3, "caption": "Die neuen Standards"}]
}
```

`text` is required; paragraphs are separated by an empty line. `highlights`
give single minutes a caption in the contact sheet of the story view. One
version is stored **per language**: the `language` of the body (`"de"` or
`"en"`; a body without it is stored as `"und"`) selects the version, and a
second `POST` replaces only that language. Returns the `summary` event it
broadcasts. 422 if `text` is missing, `language` is another one, or a
highlight has no numeric `minute`.

### `POST /api/sessions/{id}/summary/audio?language=de&voice=<id>`

The body is a narration: `Content-Type: audio/wav`, `audio/flac` or
`audio/mpeg`, at most 100 MB; checked by its first bytes like the pictures
(415 otherwise). `language` and `voice` say which summary version it reads and
in which voice of the voice library; it is stored as
`data/sessions/<id>/summary/narration-<language>-<voice id>.<ext>`, and a
second upload for the same pair replaces it. Both parameters are optional: a
narration delivered without them is stored as `summary/narration.<ext>`.
Returns the `summary` event it broadcasts, with the narration in `narrations`
and as `audio_url`. Summary and narration can arrive in either order.

### `GET /api/sessions/{id}/summary`, `GET /api/sessions/{id}/summary/audio?language=&voice=`

The summary (payload of the `summary` event without `type`) and a narration
file: the one in that language and voice; without `voice` the newest in that
language; without parameters the newest of the session. 404 if there is none
yet.

### `POST /api/summary/play`

Operator control. Body: `{"action": "play" | "stop"}`, optionally
`"language": "de"` and `"session": "<id>"` (default: the running session, else
the one the pages show). Broadcasts `summary_play`; the audience view plays or
stops the narration, so the sound comes from the machine connected to the
room. `play` with a language plays the narration of that version in the
selected voice (409 if there is none); without a language the newest one of
the session (409 if the session has no narration). Nothing is stored. 422 for
another action.

### `POST /api/stage/status`

The heartbeat. Needs the token like the other stage endpoints. The
story service sends it every 5 s:

```json
{
  "state": "busy",
  "detail": "minute 7: picture",
  "queue": 1,
  "workers": {"llm": "ok", "image": "ok", "voice": "ok", "writer": "ok"},
  "models": [{"key": "llm", "name": "qwen38-27b", "state": "ok"}, {"key": "image", "name": "FLUX 3 Image Klein", "state": "ok"},
             {"key": "voice", "name": "Qwen3-TTS-12Hz-1.7B-Base", "state": "ok"}, {"key": "writer", "name": "gemma4-26b", "state": "ok"}],
  "last": {"prompt_s": 2.1, "image_s": 9.4, "summary_s": null, "voice_s": null},
  "telemetry": {"gpu_temp_c": 61, "zone_max_c": 72.5, "gpu_power_w": 48.0, "gpu_util_pct": 97,
                "gpu_clock_mhz": 2890, "gpu_clock_max_mhz": 3003, "mem_total_gb": 121.6, "mem_available_gb": 48.9,
                "load1": 1.4, "uptime_s": 86400, "disk_free_gb": 3050.0,
                "zones_c": {"thermal_zone0": 72.5, "thermal_zone1": 66.0}},
  "translate": true,
  "version": "0.1.0"
}
```

`state` is required: `"starting"`, `"idle"`, `"busy"` or `"error"`. Everything
else is optional; `workers` values are `"ok"`, `"loading"` or `"down"`.
`workers.voice` and `last.voice_s` are only there when narration is switched
on in the story service, `workers.writer` only where a second
language model writes the synthesis slide. `models` names the model behind
each worker as the story machine is set up (at most eight; an entry without a
key or with an unknown state is dropped): the operator page lists them beside
this machine's own (`state.models.list`), with what each is for.
`telemetry` is the load and temperature of the second machine, with the names
and units of this service's own `telemetry` event; a value it cannot read is
`null`. `translate` is `true` while the story service translates the live
transcript. Nothing is stored. It is broadcast as the event `stage_status`
(the same object plus `"type"` and `"received_wall"`) and returned.

The body may also carry `"preflight"`, the story machine's own report; that
part is kept apart and is not in the event (see "Preflight").

### `GET /api/stage/status`

The last heartbeat plus `"age_s"` (seconds since it
was received, by this machine's clock), or JSON `null` if the stage has never
reported. `hello.stage` is the same object. The operator view shows an alarm
when no `stage_status` has arrived for 15 s.

### Event `minute_image`

Sent when the stage reports progress, delivers a picture, or the operator
hides / shows one. Replaces what is known about the image of minute `n`.

```json
{
  "type": "minute_image",
  "session_id": "20261202-140000",
  "n": 3,
  "status": "done",
  "url": "/api/minutes/3/image?session=20261202-140000&v=1",
  "caption": "Die neuen Standards",
  "gen_s": 17.8,
  "prompt": "...",
  "model": "flux",
  "seed": 42,
  "detail": null,
  "updated_wall": "2026-12-02T14:04:21.300+01:00"
}
```

`status` is `"rendering"`, `"done"`, `"failed"`, `"skipped"` or `"hidden"`. `url` is `null`
until a picture is stored. `detail` is the text the stage sent with a status.
`updated_wall` is the time of the last message **from the stage** for this
minute (hiding does not change it).

### Event `summary`

Sent when a summary version or a narration is stored. The same payload,
without `type`, is `hello.summary`, the answer of
`GET /api/sessions/{id}/summary` and `summary` in the JSON export.

```json
{
  "type": "summary",
  "session_id": "20261202-140000",
  "versions": {
    "de": {"language": "de", "title": "...", "text": "...", "highlights": [{"minute": 3, "caption": "..."}], "updated_wall": "..."},
    "en": {"language": "en", "title": "...", "text": "...", "highlights": [], "updated_wall": "..."}
  },
  "title": "...", "text": "...", "language": "de", "highlights": [{"minute": 3, "caption": "..."}],
  "audio_url": "/api/sessions/20261202-140000/summary/audio?v=2",
  "narrations": [{"language": "de", "voice": "v-3f9a1c2e", "voice_name": "Anna Muster",
                  "url": "/api/sessions/20261202-140000/summary/audio?language=de&voice=v-3f9a1c2e&v=2",
                  "wall": "2026-12-02T14:17:05.800+01:00"}],
  "updated_wall": "2026-12-02T14:16:40.100+01:00",
  "audio_wall": "2026-12-02T14:17:05.800+01:00"
}
```

`versions` is ordered `de`, `en`, then anything else. The top-level `title`,
`text`, `language` and `highlights` repeat the first version (all `null` / `[]`
while only a narration exists); `updated_wall` is the newest of the versions.
The story view shows the versions side by side. `narrations` lists every
narration stored, one per language and voice; `audio_url` is the newest of
them (`null` until one is stored) and `audio_wall` its time. A narration
delivered without language and voice appears with `"language": "und", "voice": ""`.

### Event `summary_play`

```json
{"type": "summary_play", "action": "play", "session_id": "20261202-140000", "language": "de", "voice": "v-3f9a1c2e",
 "audio_url": "/api/sessions/20261202-140000/summary/audio?language=de&voice=v-3f9a1c2e&v=2"}
```

`language`, `voice` and `audio_url` say what to play (`language` and `voice`
are `null` when the newest narration was asked for); a `stop` carries only
`action` and `session_id`.

## Voice library

The operator makes voices on the spot and picks one for the narration. A voice
is made from a reading through one of the microphones or from an uploaded audio
or video file. Every take is first a **draft**: the operator hears the cut
reference clip and a test sentence in the cloned voice, then keeps it, records
again, or discards it. Only a kept voice (`ready`) can be selected.

The transcription machine owns the library (`data/voices/<id>/`); the story
service mirrors it and removes what was removed here. Voices are recordings of
real people: a voice may only be made with that person's agreement, which the
operator confirms for every take (`consent`). They stay outside git (`data/`
is ignored) and are deleted with the rest of `data/`.

### The voice object

```json
{"id": "v-3f9a1c2e", "name": "Anna Muster", "status": "draft",
 "origin": "recording", "language": "de", "seconds": 14.9, "speech_s": 13.2,
 "level_db": -18.4, "match": 0.97, "transcript": "Guten Tag. Ich lese …",
 "created_wall": "2026-12-02T13:41:12+01:00",
 "audio_url": "/api/voices/v-3f9a1c2e/audio?v=1",
 "samples": {"de": "/api/voices/v-3f9a1c2e/sample?language=de&v=1", "en": null},
 "clone_error": null}
```

| Field | Meaning |
|---|---|
| `status` | `draft` (to be judged) or `ready` (kept, selectable) |
| `origin` | `recording` or `upload` |
| `language` | language heard in the reference, `de`, `en` or `null` |
| `seconds`, `speech_s`, `level_db` | length of the reference clip, speech in it, its level before normalising (dBFS RMS) |
| `match` | for a reading: share of the given text that was heard (0 to 1); `null` otherwise |
| `transcript` | the words of the reference clip (the voice model needs them) |
| `samples` | the test sentences spoken in the cloned voice, per language; `null` until the story service delivered it |
| `clone_error` | set if the story service could not clone or speak this voice |

### Routes for the operator page

| Route | Body | Answer |
|---|---|---|
| `GET /api/voices` | | `{"voices": [...], "recording": null \| {"channel": 0, "seconds": 3.2}, "reading": {"de": "...", "en": "..."}, "limits": {"record_max_s": 60, "upload_max_mb": 500, "extensions": ["wav","mp3","m4a","mp4", ...]}}` |
| `POST /api/voices/record/start` | `{"channel": 0}` | `{"recording": {...}}`; 409 if a recording is running or the audio device delivers nothing |
| `POST /api/voices/record/stop` | `{"name", "language": "de"\|"en"\|null, "consent": true}` | the voice just made (`draft`); 422 with the reason if the take is unusable (it is dropped) |
| `POST /api/voices/record/cancel` | | `{"recording": null}` |
| `POST /api/voices/upload?name=&filename=&consent=1` | the file itself (any content type) | the voice just made (`draft`); 413 too large, 415 wrong kind of file, 422 unusable with the reason |
| `POST /api/voices/{id}/keep` | | the voice, then `ready` |
| `PATCH /api/voices/{id}` | `{"name"}` | the voice |
| `DELETE /api/voices/{id}` | | `{"deleted": "<id>"}`; a selected voice is unselected |
| `GET /api/voices/{id}/audio` | | the reference clip (WAV) |
| `GET /api/voices/{id}/sample?language=de` | | the test sentence (WAV); 404 until delivered |

`language` in `record/stop` is the language of the reading text that was read
(`reading[language]`); `null` if the person spoke freely. `consent` must be
`true` (`consent=1` for an upload): the operator confirms that the person has
agreed. An unusable take is refused with one of: fewer than 6 s of speech, far
too quiet, clipped, no audio track, nothing recorded.

`config.voice` (`POST /api/config`) is `""` for no narration or the id of a
`ready` voice.

### Routes for the story service (stage token)

| Route | Body | Effect |
|---|---|---|
| `POST /api/voices/{id}/sample?language=de` | WAV | stored as that voice's test sentence |
| `POST /api/voices/{id}/status` | `{"clone_error": "..."}` (or `null`) | shown with the voice |
| `POST /api/sessions/{id}/summary/audio?language=de&voice=<id>` | WAV, FLAC or MP3 | the narration of that summary version in that voice (see "Image, summary and narration stage") |
| `POST /api/sessions/{id}/summary/audio/status` | `{"language", "voice", "status": "rendering"\|"failed", "detail"}` | event `narration_status`; nothing is stored |

The story service reads `GET /api/voices` and `audio_url` of each voice.

### Narration per language and voice

Narration is off unless `[voice] enabled = true` in the story service's
configuration. With it, the story service speaks each summary version in the
selected voice as soon as the version is delivered (German first), and pushes
the recording with `POST /api/sessions/{id}/summary/audio`. A narration that
is missing when the story service connects (it was not running, or narration
was switched on afterwards) is produced then, for the session the pages show.
The `summary` object lists the narrations (`narrations`, `audio_url`).

| Route | Body | Effect |
|---|---|---|
| `POST /api/summary/narrate` | `{"language": "de", "session": "<id>"?}` | asks the story service for the narration of that version in the selected voice: event `narration_request`. 409 if no voice is selected, that version does not exist, or the story service is not connected |
| `POST /api/summary/play` | `{"action": "play"\|"stop", "language": "de"?, "session"?}` | `play` with a language plays the narration in the selected voice (409 if there is none); without a language the newest one |
| `GET /api/sessions/{id}/summary/audio?language=&voice=` | | that narration; without parameters the newest |

### Events

| Event | Fields |
|---|---|
| `voices` | `voices` (all voice objects), `recording` (as in `GET /api/voices`); sent on every change. `hello` carries the same two fields |
| `narration_request` | `session_id`, `language`, `voice` |
| `narration_status` | `session_id`, `language`, `voice`, `status` (`rendering`, `failed`), `detail` |
| `summary_play` | `action`, `session_id`, and for a `play`: `language`, `voice`, `audio_url` (what to play) |

## Synthesis

One slide across the talks of an event: three bullets per talk and what follows when the talks are taken
together. The story service makes it when the last talk of the programme has stopped; the audience display
shows it in its own mode. It is presented as the AI's own take. Its material is the talks and nothing else;
what it adds is a conclusion, and the slide keeps the two apart: every synthesis point shows what the talks
said (its **grounds**) and, set off from that, what the AI concludes. The operator can have the slide made
again or hide a line, but not rewrite it.

How it is kept to the talks (`src/livestory/synthesis.py`):

1. Each talk is reduced to at most twelve **claims**, each with a **quote** copied from the transcript. A
   program looks every quote up in the transcript; a claim whose quote is not there is thrown away. The
   claims are written in the language of the slide whatever language the talk was held in (asked for once
   more if they are not).
2. Everything after that is written from the claims only. The **bullets** of each talk name claims of that
   talk. A talk gets four, the fourth as a reserve: the screen shows the first three that passed the check.
3. At the same time the **candidates for the synthesis** are looked for, three attempts pooled. A candidate
   takes one claim from each of two talks and has two parts: its grounds, one sentence that says what the
   two claims say and nothing else, and its conclusion, one sentence that says what follows and that
   neither speaker said. The prompt shows four ways of getting from two claims to a conclusion (a rule of
   one talk applied to a situation of the other; a difference between the fields on one question; what
   follows when both hold at once; the same mechanism in both), on an example that is in no talk.
4. Every bullet and the grounds of every candidate are **checked** against the claims they name, one call
   per line. The check names the words of the line that no claim covers. A line in another language than
   the slide's is turned down without asking the model. A rejected line is written again once and checked
   again; rejected twice, it is dropped.
5. The conclusion of every candidate whose grounds passed is **checked against its grounds alone**: does it
   follow, or does it need a further fact, tie the two talks together in a way nobody said ("the backdoor
   uses the years of the migration"), say one kind of thing about the one talk and another about the other,
   or only repeat its grounds? One that does not follow is dropped, not rewritten: there are others.
6. Among the candidates that passed both checks a **jury** chooses: four ballots (two per model where there
   are two), each with the candidates in another order, each naming its best three. The points are shown
   in that order, one per pair of claims: the first three are the slide, up to two more are kept as a
   **reserve** that moves up when the operator hides a point.
7. The **headline** is written last, as a question to which the lines on the slide are the answer, and
   checked like a line. Without a point that passes, the slide has the talks only; without a headline that
   passes, the display shows the titles of the talks in its place.
8. The other language is a translation of the checked slide, line for line, and every translated line is
   **compared with its original**, one call per line: a translation can turn a sentence into something
   nobody said. A line that differs is translated again once; if it differs again, that version goes
   without it (a synthesis point goes with either of its two lines).

What the checks cannot do: a conclusion that reads well and does not quite follow gets through from time
to time, more often when the talks have little to do with each other (in trials about one point in three
that reached the slide was weak; docs/DEMO.md, "The slide after the last talk"). That is why the
operator's panel shows the grounds and the claims behind every point, and why there is a reserve behind
the three.

With `[synthesis] writer_url` set on the story machine, a second language model writes the bullets and the
headline, rewrites rejected lines and translates; the first reads the talks, looks for the candidates and
checks; both sit on the jury. If the second one does not answer when the slide is due, the first does
everything.

### The synthesis object

`GET /api/synthesis` (404 if none was ever asked for), `hello.synthesis` and the `synthesis` event carry
the newest one:

```json
{"id": "y-20261202-150312", "status": "ready", "step": null, "detail": null,
 "sessions": ["20261202-140000", "20261202-143000"], "created_wall": "...", "updated_wall": "...",
 "language": "de",
 "talks": [{"letter": "A", "session_id": "20261202-140000", "title": "AI", "speakers": ["Dr. Anna Muster"],
            "words": 4180, "image_url": "/api/minutes/7/image?session=20261202-140000&v=1"}],
 "versions": {"de": {"headline": "Wer entscheidet, bevor der Schaden sichtbar wird?",
                     "talks": [{"talk": "A", "bullets": [{"id": "A-1", "text": "...", "sources": ["A1", "A2"]}]}],
                     "synthesis": [{"id": "S-1", "grounds": "what the two claims say", "text": "what the AI concludes",
                                    "sources": ["A5", "B6"]}]},
              "en": {"...": "the same lines, translated"}},
 "claims": {"A1": {"statement": "...", "quote": "...", "time": "00:25", "exact": true}},
 "links": [{"id": "L-3", "kind": "difference", "grounds": "...", "text": "...", "sources": ["A5", "B6"], "score": 9}],
 "rejected": [{"id": "B-1", "kind": "bullet", "text": "...", "reason": "the words that were not covered",
               "rewritten": "...", "kept": true, "second_reason": ""}],
 "hidden": ["A-2"], "dropped": 0, "timings": {"total_s": 104.2}, "notes": [],
 "narrations": [{"language": "de", "voice": "v-3f9a1c2e", "voice_name": "Anna",
                 "url": "/api/synthesis/audio?id=y-20261202-150312&language=de&voice=v-3f9a1c2e&v=1",
                 "marks": [{"part": "headline", "t": 0.0}, {"part": "talk:A", "t": 3.1}, {"part": "synthesis", "t": 21.4}]}]}
```

`status` is `requested` (asked for, the story service has not taken it on), `rendering` (`step` says what
it is doing), `ready` or `failed` (`detail` says why). `language` is the one the slide was written in; the
other versions are its translation, line for line, with the same ids. Line ids: `A-1` .. for the bullets of
talk A (`A-4` is the reserve, on the slide only where one of the three was dropped), `S-1` .. for the
synthesis points, `H` for the headline, which is a question (an empty string if none passed the check: the
display then shows the titles of the talks). A synthesis point has `grounds` (what its two claims say) and
`text` (what the AI concludes from that). The
points are in the jury's order and there can be up to five: the pages show, and the narration reads, the
first three that are not hidden, so that hiding one brings the next one up. `links` are all candidates
that passed both checks, in that order, with the `score` the ballots gave them (3 for a first place, 2, 1).
A `reason` in `rejected` is the words of the line that no claim covers, or a sentence that says what else
was wrong (not in the language of the slide; the conclusion does not follow from its grounds; the
translation differs from the line; no verdict). An id `L-n` there is a candidate for the synthesis that
did not make it: `kind` `grounds` (what it rests on was not covered) or `conclusion`; an id such as
`S-1 en` or `S-1G en` is a line of the translation (`G`: the grounds of that point).
`image_url` is the
picture that stands for a talk: the first highlight of its summary that has one, else its newest; never a
hidden one. `hidden` lists the lines the operator took off the slide: the pages do not show them and they
are not read out. `claims`, `links` and `rejected` are for the operator: what every line rests on and
what the check did. `marks` say at which second of a narration each part starts.

### When the slide is made

Without anybody doing anything, when a session stops and every talk of the programme then has a stopped
session that started on the same day as the one that just stopped (of each talk the newest of that day),
unless a slide was already asked for exactly these sessions. Sessions of other days do not count here: a
rehearsal of the day before cannot stand in for a talk that has not been given. A talk that is given
again on the day therefore gets another slide; a session that was not started from the programme never
does. `POST /api/synthesis/request` makes one by hand, whatever the day.

### Routes for the operator

| Call | Does |
|---|---|
| `POST /api/synthesis/request` `{"sessions": ["<id>", ...]}` | Make the slide (again). Without `sessions`: the newest finished session of every talk of the programme, whatever the day, in its order (409 if a talk has none). 409 while the story machine is not connected or a named session is still running; 404 for an unknown session. Answers the synthesis object just made and broadcasts `synthesis` and `synthesis_request` `{id, sessions}`. |
| `POST /api/synthesis/line` `{"line": "A-2", "hidden": true}` | Take a line off the slide, in every language, or put it back (a synthesis point, `S-n`, with its grounds; the next point of the reserve then takes its place). The recordings of the slide being read then do not fit the slide and are removed. 404 if the slide has no such line. There is no route that changes a text. |
| `POST /api/synthesis/narrate` `{"language": "de"}` | Have the slide read out in the selected voice (`config.voice`). Broadcasts `synthesis_narration_request` `{id, language, voice}`. 409 without a voice, without that version, or while the story machine is not connected. |
| `POST /api/synthesis/play` `{"action": "play", "language": "de"}` or `{"action": "stop"}` | Start or stop the reading on the audience view. Broadcasts `synthesis_play` `{action, id, language, voice, audio_url, marks}`. 409 if the slide has not been read in that language in the selected voice. Nothing is stored. |

`config.audience_mode = "synthesis"` puts the slide on the audience display, `config.synthesis_language`
(`"de"` or `"en"`) chooses the version. The audience page shows the slide whatever the mode when it is
opened as `/?mode=synthesis` (the operator's preview).

### Routes for the story service (stage token)

| Call | Does |
|---|---|
| `POST /api/synthesis/{id}/status` `{"status": "rendering" \| "failed", "step": "...", "detail": "..."}` | What it is working on, or why it gave up. Ignored once the slide is ready. |
| `POST /api/synthesis/{id}/result` | The slide: `language`, `versions`, `claims`, `links`, `talks`, `rejected`, `dropped`, `timings`, `notes`, as the story service's `make_synthesis` returns them. Reduced to the known fields; 422 if no version has a talk with a bullet. What was hidden or read out before is void. |
| `POST /api/synthesis/{id}/audio/status` `{"language", "voice", "status": "rendering" \| "failed", "detail"}` | Broadcast as `synthesis_narration_status`; nothing is stored. |
| `POST /api/synthesis/{id}/audio?language=de&voice=<id>&marks=<JSON>&hidden=<JSON>` (body: WAV, FLAC or MP3) | The slide read out in that voice. `marks`: `[{"part": "headline" \| "talk:A" \| "synthesis", "t": seconds}]`. `hidden`: the lines the reading left out because they were hidden when it was read, e.g. `["A-2"]`. 409 if the slide hides other lines by then: the reading would say a line the operator took off. The story service notices that itself and reads again, up to three times. Without `hidden` nothing is compared. |

`GET /api/synthesis/audio?id=&language=&voice=` serves a recording.

On disk: `data/synthesis/<id>/synthesis.json` and `narration-<language>-<voice>.<ext>`. Not part of any
session, so not in a session's journal or its exports; it is deleted with the rest of `data/`.
The story service keeps what it did in `data/story/synthesis-<id>/jobs.jsonl`.

## Preflight

Is the table-top setup ready, on both machines, and what to do if not. The checks are made by
`src/livetx/preflight.py` (transcription machine) and `src/livestory/preflight.py` (story machine);
the page `/preflight` shows both, and so does `scripts/demo.sh check` in a shell.

A **check** is one line:

```json
{"key": "audio_device", "title": "Receiver", "status": "fail",
 "detail": "hw:CARD=Rx,DEV=0 (48000 Hz, 2 ch, S24_3LE): disconnected",
 "hint": "plug in the DJI receiver (USB cable, power); the service reconnects by itself"}
```

`status` is `"ok"`, `"warn"` or `"fail"`; `detail` says what was found, `hint` what to do (`null` for
`ok`, and where there is nothing to do). A check that could not be made is a `fail` line with the error
as `detail`. A **report** is the checks of one machine:

```json
{"role": "transcribe", "host": "machine-1", "wall": "2026-12-02T13:31:05+01:00",
 "checks": [ ... ], "summary": {"ok": 14, "warn": 2, "fail": 1}, "ready": false}
```

`role` is `"transcribe"` or `"story"`; `ready` is true when no check failed (warnings do not count).
Neither a report nor a check ever carries the Wi-Fi password or the stage token.

### `GET /api/preflight`

Open and read-only. `{"transcribe": <report>, "story": <report> | null}`: the report of this machine,
made for the request (the answer is reused for 2 s), and the last one the story machine sent with its
heartbeat. `story` is `null` when no heartbeat has arrived for 15 s, or when the heartbeat carries no
report; the check `story_heartbeat` of the transcription report tells the two apart.

The transcription report covers: the Wi-Fi (`wifi`: access point of the demo network, a client of
another network, or nothing; `wifi_boot`: the access point comes up at power-on; `peer`: the story
machine has joined; `laptop`: another device has joined), the service (`unit`, `linger`, `listen`,
`offline`), the models (`model_streaming`, `model_final`), the receiver (`audio_device`,
`audio_levels`), the story machine as its heartbeat shows it (`story_heartbeat`, `story_workers`,
`story_machine`), the event (`voice`, `programme`, `session`) and the machine (`disk`, `thermal`).
The network checks read `config/demo.local` (written by `scripts/demo.sh setup`); without that file
there is one `warn` line, `network`, in their place.

`GET /preflight` is the page: a banner (ready, not ready with the number of problems, the story machine
not connected, or connection lost) and the two reports side by side, asked for again every 5 s.

### `GET /api/stage/token-check`

Needs the stage token like the endpoints the story stage writes to. Returns `{"ok": true}`, or 403
with a missing or wrong `X-Stage-Token`. It changes nothing: the story machine's preflight uses it to
find out whether its token is the one this service expects.

### `preflight` in the heartbeat

`POST /api/stage/status` may carry `"preflight": <report>`, the story machine's own report (it makes
one every 30 s at most and sends the last one with every heartbeat). The transcription service
keeps the known fields of at most 40 checks (`key` 40, `title` 80, `detail` and `hint` 300
characters), counts `summary` and `ready` again, and returns it as `story` of `GET /api/preflight`.
It is **not** part of the `stage_status` event, of `GET /api/stage/status` or of `hello.stage`.

### Command line

```
.venv/bin/python -m livetx.preflight [--url http://127.0.0.1:8080] [--json]               # transcription machine
PYTHONPATH=src .venv-story/bin/python -m livestory.preflight [--config FILE] [--json] [--deep]   # story machine
```

Both print one line per check (`OK` / `WARN` / `FAIL`, with the hint on the next line) and a summary
line, and exit with 0 if no check failed, else 1. The first asks the running service for
`GET /api/preflight` and prints both reports; if the service does not answer it prints its local
checks and a `FAIL` line (`service`). `--json` prints the answer of `GET /api/preflight` (first) or the one
report (second). `--deep` additionally asks each model on the story machine for one real piece of
work (a sentence, a picture, a spoken sentence in the first mirrored voice) and reports the seconds;
nothing is sent to the transcription service.

## The pages

Audience view (`config.audience_mode`, `config.layout`, `config.images`):
live mode shows the transcript, in the language `config.display_language`
names, and a picture on its minute tile when the status is `"done"`, a
thin line for `"rendering"` and the neutral tile otherwise; the split layout
adds the latest picture large beside the transcript. Story mode shows title,
the summary versions side by side and all pictures of the session; while a
narration plays, a marker walks through the pictures in proportion to the
playback time (narration and minutes are not aligned beyond that). Synthesis
mode shows the slide across the talks in the version
`config.synthesis_language` names; `/?mode=synthesis` shows it whatever the
mode. Standby shows `standby_title`; when that is empty the running session's
title, else `next_title`, else a placeholder (`/?event=<name>` replaces the
placeholder). `config.blank` puts black or white over all of it.

The browser on the projector plays the narrations and must be allowed to play
sound without a click for this address, otherwise the page shows "Click to
enable sound" and waits for one.

Operator view: state and thumbnail per closed minute, a preview with prompt,
caption, model and seed on click, a "Story stage" block (last message,
delivered and failed pictures, average generation time, summary, narration),
the models of both machines with what each is for, the voice library, the
panel for the slide across the talks, a switch per microphone, and the list
of sessions (review, delete). The controls have keys: `S` start / stop, `K`
pick the talk from the programme, `B` bookmark, `1` `2` `3` language, `7` `8`
`9` `6` audience mode live / story / standby / slide, `4` `5` transcript as
spoken / in English, `L` layout, `I` images on / off, `P` partials, `H` hide /
show the latest picture, `Y` next picture style, `M` / `Shift+M` microphone 2
/ 1, `0` / `Shift+0` blackout / whiteout, `V` / `Shift+V` play / stop the
German / English narration, `G` read the slide, `X` export; `?` lists them
all.

Both pages load themselves again when the service has newer page files
(`hello.build`), and run without a backend, on canned data, when opened with
`?demo=1`.

## Files on disk

On the transcription machine:

```
data/
  settings.json                   what the operator last set (display, names, language, voice); read at start
  synthesis/<id>/                 the slide across the talks: synthesis.json and its narrations (see "Synthesis")
  voices/<voice id>/              the voice library (recordings of real people)
    voice.json                    name, status, transcript, figures
    reference.wav                 the clip the voice is cloned from (24 kHz mono)
    sample-de.wav, sample-en.wav  the test sentences from the story service
  livetx.db                       SQLite index (rebuildable from the JSONL files)
  sessions/<session id>/
    events.jsonl                  append-only log: session_start, segment, segment_translation, minute, bookmark,
                                  audio_file, session_stop, minute_image, minute_image_status, summary, summary_audio
    audio/audio_<nnn>_<start ms>.flac   raw capture, 24-bit, native rate, rotated every 15 min
    telemetry.csv                 one row per second
    images/minute_<nnn>.<ext>     picture of minute n from the story stage (png, jpg or webp)
    summary/narration-<language>-<voice id>.<ext>   narration of that summary version in that voice (wav, flac or mp3)
    summary/narration.<ext>       a narration delivered without language and voice
```

Drafts in `voices/` stay until they are kept or discarded, also across a restart.

`<start ms>` in an audio file name is the session time of its first sample, so
`segment.start − file start` is the offset of a segment inside the file.

Records of the story stage in `events.jsonl` (one JSON object per line, all
with `session_id` and `wall`): `minute_image` `{n, path, mime, bytes, prompt,
model, seed, gen_s, caption}`, `minute_image_status` `{n, status, detail}`
(with `"by": "operator"` for hide / show, where `status` is `"hidden"` or
`"done"`), `summary` `{title, text, language, highlights}`, `summary_audio`
`{path, mime, bytes, language, voice, voice_name}`, `segment_translation`
`{id, language, text, by, model}`. `path` is relative to `data/`.

On the second machine:

```
data/
  story/<session id>/jobs.jsonl          what the story service did for that session: prompts, notes, timings
  story/synthesis-<id>/jobs.jsonl        the same for a slide across the talks
  voice_ref/<voice id>/                  the mirror of the voice library: reference.wav, reference.txt, mirror.json
```

Only folders with a `mirror.json` are ever removed from the mirror
(`data/voice_ref/<voice id>/`).

## Adding a consumer (image stage, summary, voice)

Subscribe to `/ws` and act on `minute_closed`, or poll
`GET /api/minutes?since=n`. For a whole talk, call
`GET /api/export/json?session=<id>` after the `session` `stopped` event. To
bring results back into the dashboards, push them as described under "Image,
summary and narration stage".
