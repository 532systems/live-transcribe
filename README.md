# live-transcribe

Live transcription of talks, with pictures, summaries and a closing slide, on two NVIDIA DGX Spark
class machines (GB10, arm64) and without internet at the venue.

- **Machine 1, transcription** (`src/livetx`): two wireless microphones in, German / English text
  out, an audience view for the projector and an operator view. Runs alone if machine 2 is absent.
- **Machine 2, story** (`src/livestory`): listens to machine 1 and pushes back what it makes, which
  machine 1 stores and shows.

## What it does

- **Live transcript** in German and English: words appear half a second after they are spoken and
  are replaced by the finished sentence when the speaker pauses. Two microphones, one speaker name
  each; only the microphone that is spoken into is written.
- **The transcript in the audience's language**: a talk held in German can be shown in English
  (and the other way round), about a second and a half behind the speaker.
- **One picture for every minute** of a talk, drawn from what was said in that minute, in one of
  six styles the operator can switch.
- **A summary of every talk** in German and English when it ends, and, if wanted, read out in the
  cloned voice of a person who has agreed to that.
- **One slide across the talks** after the last one: three points per talk and up to three
  conclusions the AI draws from the talks together, each shown with the grounds it rests on.
- **An operator page** that runs all of it from a laptop, and a **preflight page** that says
  whether both machines are ready and what to do if not.

![The operator page while a talk is running](docs/img/operator.png)

The operator page during a talk. Left: the talk, the recognition settings and what the audience
display shows. Middle: the transcript with the other language under each sentence, then the
pictures from the second machine, minute by minute. Right: both microphones, the delay from sound
to text, and the models of both machines. The pictures in this file come from the simulator that
is built into the pages (see [Looking at the pages without the machines](#looking-at-the-pages-without-the-machines)):
the sentences are samples, the names are made up, and the small pictures are placeholders the
simulator draws itself.

## Architecture

Two services, one per machine, and one rule between them: the story service is a client of the
transcription service. It listens to its event stream and pushes results back over REST; the
transcription service never calls it. The transcript therefore depends on nothing machine 2 does:
with machine 2 off, slow or restarting, machine 1 transcribes as before and the pages show what
has arrived so far.

```
                 machine 1: livetx                                  machine 2: livestory

  2 microphones ─► USB receiver, 2 channels
                        │
                     capture ───► meters, alarms, FLAC recording
                        │
                   who has the floor (one microphone at a time)
                        │
                 streaming recogniser ───► live text
                        │  pause or end of a sentence
                   final recogniser ───► finished text, its language,
                        │                 a first translation
                        ▼
              events.jsonl + SQLite            events (WebSocket)        orchestrator
                        │              ─────────────────────────────►        │
                        ▼                                                    ├─ language model: a minute's scene, the summaries
               minutes, sessions                                             ├─ image model: one picture per minute
                        │                                                    ├─ writing model: translation, the slide
                        ▼              ◄─────────────────────────────        └─ voice model: narration
     pages: audience, operator, preflight   results (REST, with a token)
```

### Machine 1: from sound to text

One Python process (`python -m livetx`), one port, four threads:

- **capture** reads the receiver (48 kHz, one transmitter per channel) or an audio file, drives
  the level meters and alarms and writes the recording. It never touches the GPU, so recognition
  falling behind shows up as backlog and not as lost audio.
- **pipeline** detects speech per channel (Silero VAD on the CPU), decides which microphone has
  the floor, feeds the streaming recogniser (Nemotron 3.5 ASR) and closes a segment at a pause or
  a confirmed end of a sentence.
- **final** gives every closed segment to a second, offline model (Canary 1b v2), which
  identifies its language, writes the finished text that replaces the live text, and translates
  it into the other language from the same audio.
- **loader** loads the models and, after a restart, resumes a session that was running.

Everything durable is appended to `events.jsonl` and synced to disk before it goes into SQLite;
the database can be rebuilt from the logs. A FastAPI server hands the same events to the pages
over one WebSocket (`/ws`) and takes commands over REST (`/api/...`). The pages are plain HTML,
CSS and JavaScript without a build step; opened with `?demo=1` they run without a backend.

Machine 1 also keeps what machine 2 delivers (pictures, summaries, narrations, the slide) and the
voice library, so that the pages have one source for everything.

### Machine 2: from text to pictures, summaries and the slide

The orchestrator (`python -m livestory`) is one asyncio loop without model code. The models run
in processes of their own on localhost, each loaded once and kept warm: two language-model
servers (vLLM, OpenAI-compatible API), the image worker and the voice worker. Each event of
machine 1 starts a job:

- **A minute closes.** The language model turns its text into a scene description of about 200
  words, a caption and notes; the image model draws the scene; the picture is pushed to machine 1
  about 30 seconds after the minute closed. A minute with fewer than 15 words gets no picture,
  and one whose turn comes more than 75 seconds late is given up, because the talk has moved on.
  The rules for pictures (no lettering, no logos, no real people) are part of the prompts; the
  look is a named style that the operator switches.
- **A sentence is finished.** If the audience display is set to another language than the one
  spoken, the writing model translates the sentence from its text, with the sentences before it
  as context (median 0.6 s). The pages wait up to 3.5 s for this translation and show machine 1's
  own, rougher one if it does not come.
- **A talk stops.** The summaries are written from the whole transcript and the notes of the
  minutes, one call per language at the same time. If a voice is selected, each summary is then
  read out by the voice model.
- **The last talk of the programme stops.** The slide is made in steps that each guard the next:
  every talk is reduced to claims with a quote, and a claim whose quote is not found in the
  transcript is thrown away; every line of the slide names the claims it rests on and is judged
  against them by a separate call, rewritten once if rejected and dropped if rejected twice; a
  conclusion is judged against its grounds alone, and one that does not follow is dropped.
  Nothing reaches the slide without a verdict in its favour, and the operator can still hide a
  line.

The image model, the voice model and the scene descriptions take turns in one queue (`lane.py`),
one model call at a time: first what somebody is waiting for at the screen, then the minutes of a
running talk (the newest first), then readings in a voice, then minutes that were missed. A talk
that starts while the summary of the one before is still being read out therefore gets its
pictures first.

Every outcome is one line in `data/story/<session>/jobs.jsonl`, read back at start, so that after
a restart nothing is done twice and what could not be delivered is sent again. Every five seconds
machine 2 tells machine 1 how it is doing (its models, its queue, temperature and memory), which
is what the operator sees in the Models panel and on the preflight page.

### Between the machines

One interface, described completely in [docs/INTERFACE.md](docs/INTERFACE.md): the event stream
(`hello` with the whole state, then `partial`, `final`, `minute_closed`, `session`, `config` and
the others), the REST routes, and the files on disk. Machine 2 authenticates with a token
(`X-Stage-Token`); machine 1 refuses to listen beyond localhost without one. The pages have no
login: whoever can reach port 8080 can read the transcript and operate the service, so it belongs
on a network of its own, as in the table-top setup below. Nothing leaves the two machines: all
models are read from local caches with the network libraries set to offline.

### Decisions that are not obvious from the code

- **Two passes.** A streaming model writes the live text and an offline model writes the finished
  text from the same audio. On wireless microphones this halves the errors and costs about half
  a second per sentence.
- **One microphone at a time.** A voice reaches every microphone on the stage, the others only
  quieter. The microphone that has the floor keeps it through the gaps between words, so a
  transmitter that merely hears the speaker writes nothing. The price: of two people talking at
  the same moment, one is written.
- **The language setting cannot put wrong text on the screen.** The language of every segment is
  identified from its audio; each microphone's live text follows the language last heard on it.
- **Session time is the audio clock.** Segments, minutes and recording files count captured
  samples. If the receiver is unplugged, silence is inserted in real time, so timestamps before
  and after a gap line up with the recording.
- **What the AI says is kept apart from what was said.** Summaries are written from the
  transcript alone. On the slide, the grounds of a point come from the talks and are checked
  against them; the conclusion is marked as the AI's own.
- **Pictures are never waited for.** A late picture is dropped, a failed one is reported on its
  tile, and the transcript runs on either way.

### Where things are

| Part | File |
|---|---|
| Audio sources, meters and alarms, recorder, voice activity | `src/livetx/audio/` |
| Streaming recogniser, final recogniser, vocabulary and spelling | `src/livetx/asr/` |
| Threads, the floor, segments, sessions, operator settings | `src/livetx/engine.py` |
| Storage and recovery, minutes, exports | `src/livetx/store.py`, `minutes.py`, `export.py` |
| HTTP and WebSocket server, the pages | `src/livetx/server.py`, `src/livetx/web/` |
| What machine 2 delivers: pictures, summaries, narrations, the slide | `src/livetx/stage.py`, `synthesis.py` |
| Voice library | `src/livetx/voices.py` |
| Preflight checks of both machines | `src/livetx/preflight.py`, `src/livestory/preflight.py` |
| Orchestrator, queue, job log, heartbeat | `src/livestory/app.py`, `lane.py`, `state.py`, `health.py` |
| Jobs: minute, summary, narration, translation, slide | `src/livestory/minutes.py`, `summary.py`, `voice.py`, `translate.py`, `synthesis.py` |
| Everything the models are asked | `src/livestory/prompts.py` |
| Model clients and the model processes | `src/livestory/llm.py`, `imaging.py`, `src/livestory/workers/` |

## What runs where

| Machine | Process | Port | Model |
|---|---|---|---|
| 1 | `python -m livetx` | 8080 | Nemotron 3.5 ASR streaming (live text), Canary 1b v2 (finished text, first translation) |
| 2 | `scripts/serve_llm.sh` (vLLM) | 8081, localhost | Qwen3.8-27B, NVFP4, speculative decoding: scenes and summaries, and it reads the talks for the slide |
| 2 | `python -m livestory.workers.image` | 8082, localhost | FLUX 3 Image Klein, without its prompt upsampler |
| 2 | `python -m livestory.workers.voice` (optional) | 8083, localhost | Qwen3-TTS 1.7B: narration in a cloned voice |
| 2 | `scripts/serve_writer.sh` (vLLM, optional) | 8084, localhost | Gemma 4 26B-A4B, NVFP4: translates the live transcript and writes the slide |
| 2 | `python -m livestory` | none | no model: the orchestrator |

Without the writing model, the first language model does its work as well.

Measured on a GB10:

| | |
|---|---|
| Live text on screen | 0.5 s after it is spoken |
| Finished text | 0.8 s after a phrase ends |
| The sentence in the audience's language | about 1.5 s after it ends |
| Picture of a minute | about 30 s after the minute closed (17 s description, 13 s drawing) |
| Both summaries | about 40 s after the talk stopped |
| Narration of a summary of 200 words | about 20 s after its text |
| The slide across two talks | 3 to 4 minutes after the last talk stopped |
| Memory on machine 2 | 88 GB of 121 GB with all four models loaded |

## Setting up machine 1

```
bash scripts/fetch.sh                  # online, once: .venv from requirements.lock, speech models with checksums
cp config/event.example.toml config/event.toml     # talks, speaker names, start style per talk
.venv/bin/python -m livetx             # http://127.0.0.1:8080/ (audience) and /operator
```

To let machine 2 and the operator's laptop reach it, set in `config/local.toml` (not in git):

```toml
[server]
host = "0.0.0.0"

[stage]
token = "choose-a-long-random-string"
```

The service refuses to listen beyond localhost without a token. `config/vocab.txt` holds the
names and terms the recogniser should get right; the list that comes with the repository is an
example.

## Setting up machine 2

Two environments, so that the picture stack and the language-model server do not disturb each other:

```
python3 -m venv .venv-story
.venv-story/bin/pip install --index-url https://download.pytorch.org/whl/cu130 "torch==2.14.1+cu130" torchvision
.venv-story/bin/pip install diffusers transformers accelerate safetensors sentencepiece protobuf pillow \
    huggingface_hub fastapi "uvicorn[standard]" httpx websockets numpy
python3 -m venv .venv-llm
.venv-llm/bin/pip install "vllm==0.34.0"
```

Models, online and once (FLUX 3 Image Klein is gated: accept its licence on Hugging Face with the
account whose token is on the machine):

```
.venv-story/bin/hf download nvidia/Qwen3.8-27B-NVFP4
.venv-story/bin/python -c "from diffusers import ModularPipeline; ModularPipeline.from_pretrained('black-forest-labs/flux-3-image-klein').load_components()"
.venv-story/bin/hf download nvidia/Gemma-4-26B-A4B-NVFP4 --local-dir models/gemma-4-26b-a4b-nvfp4    # the writing model, optional
```

On a slow line, `scripts/fetch_model.sh` fetches a model in several streams and resumes.

Settings of this machine in `config/story.local.toml` (not in git):

```toml
[spark1]
url = "http://192.168.77.1:8080"      # machine 1
token = "the same string as on machine 1"

[llm]
model = "qwen38-27b"
timeout_s = 90.0

[image]
backend = "flux3"
model_path = "black-forest-labs/flux-3-image-klein"
model_name = "FLUX 3 Image Klein"
steps = 16
timeout_s = 90.0

[minutes]
scene_words = 200
max_tokens = 1000

[synthesis]                            # only with the writing model
writer_url = "http://127.0.0.1:8084"
writer_model = "gemma4-26b"
```

Then:

```
scripts/story.sh start        # language model, picture worker, orchestrator; logs in logs/
scripts/story.sh status
scripts/story.sh stop
scripts/serve_writer.sh       # the writing model, in a shell of its own
```

All of them read their models from the local disk with the network switched off. For machines
that start everything at power-on, see "Table-top setup" below.

## Narration in a cloned voice (optional, off by default)

After a talk, the summary is read out in the voice of a person, in German and in English.
Voices are made on the operator page, in the panel "Voices":

- **Record a voice**: the person reads the text shown there (about 36 words, 12 to 15 s) into
  one of the transmitters.
- **Upload a file**: an audio or video file (wav, mp3, m4a, mp4, ...). The best 10 to 14.5 s of
  speech are cut out; the original is not kept.

Every take is first a draft. The review window plays the cut clip, shows the words that were
heard and, about 10 s later, a test sentence in the cloned voice in both languages. Then
**Keep**, **Record again** or **Discard**. A take with under 6 s of speech, far too quiet or
overdriven is refused at once with the reason. Only a kept voice can be selected for the
narration. `V` plays the German narration on the audience view, `Shift+V` the English one; if
the voice was changed after the talk, the narration is produced again first (about 20 s).

**These are voices of real people. Conditions:**

1. The person has agreed to their voice being cloned for the occasion; the operator confirms this
   with a tick for every take. For a voice prepared in advance, get the agreement **in writing**.
2. Reference clips, their transcripts and every generated narration stay on the two machines,
   outside git (`data/` is ignored), and are deleted afterwards.
3. The audience is told that the voice is synthetic.

Setup on machine 2:

```
python3 -m venv .venv-voice
.venv-voice/bin/pip install --index-url https://download.pytorch.org/whl/cu130 "torch==2.14.1+cu130" torchaudio
.venv-voice/bin/pip install qwen-tts soundfile fastapi "uvicorn[standard]" httpx
.venv-story/bin/hf download Qwen/Qwen3-TTS-12Hz-1.7B-Base        # online, once (4.5 GB)
```

Then in `config/story.local.toml`:

```toml
[voice]
enabled = true
backend = "qwen3tts"
```

`scripts/story.sh start` starts the voice worker with the others once `.venv-voice` exists.
Machine 2 copies the voices from machine 1 by itself (`data/voice_ref/<id>/`) and removes those
that were deleted there. The browser that shows the audience view plays the narration and must
be allowed to play sound without a click for this address.

Machine 1 needs nothing but the Python package `av` from `requirements.txt` (it reads the
uploaded files; no system package). Without a voice selected nothing is narrated; the rest of
the service is unaffected.

## Table-top setup: two machines and a laptop, nothing else

For a presentation without a switch, cables or a screen on the machines: machine 1 is itself the
Wi-Fi network (`192.168.77.1`), machine 2 and the laptop join it, and all services start at
power-on as systemd user units (`deploy/`). `scripts/demo.sh` brings a machine into the proper
state and checks it (`setup`, `up`, `check`, `arm`, `home`); `sudo scripts/demo_root_setup.sh`
does the one-time system part (firewall for the demo network, start without a login, the Wi-Fi
profile). The state of both machines is on one page, `http://192.168.77.1:8080/preflight`, which
calls them Spark 1 and Spark 2. The run sheet is [docs/DEMO.md](docs/DEMO.md).

## Operating it

- [docs/DEMO.md](docs/DEMO.md): the run sheet, from power-on to the slide after the last talk.
- [docs/INTERFACE.md](docs/INTERFACE.md): every event, REST call and file.
- Operator keys: `S` start / stop a talk, `K` pick the talk from the programme, `Y` next picture
  style, `H` hide the latest picture, `M` / `Shift+M` switch a microphone off, `4` / `5`
  transcript as spoken / in English, `7` `8` `9` audience view live / story / standby, `6` show
  the slide, `?` all keys.
- Picture styles: `editorial`, `ink`, `papercraft`, `riso`, `watercolour`, `blueprint`, more in
  the `[styles]` table of `config/event.toml`. Each talk names the style it starts in.

### What the operator sees

A transmitter that falls silent, a microphone that clips, a receiver that is unplugged,
recognition that falls behind, a second machine that stops reporting: each comes to the top of
the page, with what to do about it.

![The alarm bar at the top of the operator page](docs/img/operator-alarms.png)

The slide across the talks is read by a person before the audience sees it. The **Synthesis**
panel (left and middle: one panel, shown in two parts) has the row that puts the slide on the
audience display and has it read out, and under it every line of the slide with a **hide** link:
the three points of each talk, then each conclusion under the grounds it rests on, the reserve
that moves up when a conclusion is hidden, and what the checks turned down. The **Voices** panel
(right) is the library of voices for the narration: recorded at a microphone or uploaded, each
with its reference and a sample in both languages to listen to, and a draft is reviewed before
it can be selected.

<p>
  <img src="docs/img/operator-synthesis-talks.png" width="32%" align="top" alt="Synthesis panel: the row that controls the slide, and the three points of each talk">
  <img src="docs/img/operator-synthesis-points.png" width="32%" align="top" alt="Synthesis panel: the conclusions under their grounds, the reserve, and what the checks turned down">
  <img src="docs/img/operator-voices.png" width="32%" align="top" alt="Voices panel: two voices that are ready, a draft to review, one that failed and one that is being cloned">
</p>

### Looking at the pages without the machines

The pages bring their own simulator. With the service running, add `?demo=1` to an address, for
instance `http://192.168.77.1:8080/operator?demo=1`. Without it, a static file server is enough:

```
python3 -m http.server 8000 --bind 127.0.0.1 --directory src/livetx/web
```

Then open `http://localhost:8000/operator.html?demo=1&demo_prefill=1&demo_images=1`; the audience
view is `audience.html`, with the same parameters. The simulator plays sample sentences, draws a
placeholder for every minute's picture and answers the buttons itself. The head of
`src/livetx/web/static/js/demo.js` lists everything it can show. The pictures in this file were
taken this way.

## Data

Machine 1 keeps everything under `data/`: transcript, raw microphone recording, pictures,
summaries, voices, the slide. Machine 2 keeps what it asked the models and what they answered
under `data/story/`. The recordings contain people's voices: delete both directories when they
are no longer needed.

## Tests

```
.venv/bin/python -m pytest -m "not gpu"
```

They need neither a GPU nor models: the story service runs against stand-ins for its models and
against the real routes and store of the transcription service.

## Licence

The code in this repository is licensed under the Apache License 2.0, see [LICENSE](LICENSE) and
[NOTICE](NOTICE). The Inter typeface that the pages use comes with it under the SIL Open Font
License 1.1 (`src/livetx/web/static/fonts/Inter-LICENSE.txt`).

The models are not part of this repository. Each is downloaded from its publisher under its own
licence. The table gives what the model cards state; the cards are what counts.

| Model | Licence on its model card |
|---|---|
| Nemotron 3.5 ASR streaming 0.6b | OpenMDW 1.1 |
| Canary 1b v2, Parakeet TDT 0.6b v3 | CC BY 4.0 |
| Qwen3.8-27B (NVFP4), Gemma 4 26B-A4B (NVFP4), Qwen3-TTS 1.7B | Apache 2.0 |
| FLUX 3 Image Klein | FLUX Kommunity License; the model is gated, and the licence sets conditions for what its pictures may be used for |
| FLUX.2 klein 4B (the other picture backend, `backend = "diffusers"`) | Apache 2.0 |

## About this repository

It is generated: exported from a development repository and not edited by hand, so a pull request
cannot be merged here as it is; issues are welcome. `EXPORTED_FROM` names the development commit
it was built from. Measurements in detail, test recordings and the evaluation scripts are kept
there.
