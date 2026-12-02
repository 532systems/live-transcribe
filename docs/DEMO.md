# Table-top demo: run sheet

Two machines, a laptop, the microphones. No switch, no cables between them, no screen or keyboard
on the machines. Machine 1 (transcription) is the Wi-Fi network; machine 2 (pictures, summaries,
voices) and the laptop join it.

```
 laptop ──Wi-Fi "spark-demo"──►  machine 1   192.168.77.1   pages on port 8080
                                    ▲
                                    └──────  machine 2   192.168.77.2
```

## At the table

1. Plug the receiver of the microphones into machine 1. Power on both machines.
2. Wait. Machine 1 is ready after about 2 minutes, machine 2 after about 5.
3. Laptop: join the Wi-Fi `spark-demo` (password: `scripts/demo.sh wifi` shows it; note it before
   you leave). The laptop will say "no internet"; that is correct.
4. Open **`http://192.168.77.1:8080/preflight`**. Both columns green: ready.
5. `http://192.168.77.1:8080/` is the audience view (this browser plays the narration; allow sound
   for the address once), `http://192.168.77.1:8080/operator` is yours.

Shutting down, from the laptop (machine 2 first; each asks for your password on that machine):

```
ssh -t USER@192.168.77.2 'cd ~/dev/live-transcribe && scripts/demo.sh shutdown'
ssh -t USER@192.168.77.1 'cd ~/dev/live-transcribe && scripts/demo.sh shutdown'
```

Or press the power button of each machine once, briefly, and wait for the light; do not hold it.
A running session is closed properly at the next start; nothing is lost.

## Running the talks (operator page)

Before the first talk, look at the **Models** panel on the right: it lists what each machine has loaded
and what for, and every line should say "ready" ("loading" shortly after a start; "down" or "no signal"
is a reason to open the preflight page).

For each talk: pick it from the programme (`K`). Its title and the names fill in: the speaker on
transmitter 1 and, where the programme names a host, the host on transmitter 2. Change a name in the
Speakers panel if somebody else has the transmitter (Enter saves; it can also be changed while the talk
runs, and applies to what is said from then on). Without a programme, type the title (Session panel)
and the names. Tick the voice that should read its summary (Voices panel), press **Start** (`S`).

**Microphones.** Both can stay on: only one microphone is written at a time, the one that is spoken
into (the louder one), so a transmitter that merely hears the speaker writes nothing. Of two people
talking at the same moment only one is written. Each microphone also has a switch in the **Audio** panel
(right): `M` is microphone 2, `Shift+M` microphone 1. A microphone that is off writes nothing whatever
happens; its meter still moves and it is still recorded. After a start of the machine both are on.

**Language on the audience display.** "Transcript language" under **Audience display**: **spoken** (`4`)
shows every sentence as it was said, **English** (`5`) shows what is said in German in English. The
English sentence comes about a second and a half after the German one ends; until then the German words
stand in grey (`P` hides those). Machine 2 translates the finished German text (the Models panel says
"Translates the live transcript" for its writing model). If machine 2 is away or slow, the display shows
after 3.5 seconds the translation machine 1 makes itself, which is rougher. The choice is kept when the
machines are restarted. In the Transcript panel of this page the text the audience reads is on top and the
other language under it.

The pages load themselves again when the service was updated; no reload by hand is needed after that.

When the talk is over press
**Stop** (`S`), then **story** (`8`): the pictures are there, both summaries after about 40 seconds, the
narration about a minute after Stop. **Play DE** is `V`, **Play EN** is `Shift+V`. If the next talk is
started right away, its pictures come first and the narration of the talk before follows a few minutes
later.

Review at the end: **story** (`8`), then pick each talk under **Talk shown** and press Play. Ticking
another voice first has the narration made again in it (about 15 seconds per language).

A talk nobody planned needs nothing prepared: title, name, Start. **Blackout / Whiteout** of the
audience display is `0` / `Shift+0`. The **Standby title** field under "Audience display" is what
standby (`9`) shows; it starts as the event's name and wins over the title of the next talk.
**Sessions…** next to "Talk shown" lists every session and deletes the ones not needed (trial runs),
with a second click to confirm. **Export**: "Everything (.zip)" holds transcript, pictures and
narrations of the talk shown.

## The slide after the last talk (panel Synthesis)

For an event whose last part is a look back at the talks: start every talk from the programme (`K` picks
it). When every talk of the programme has been held that day and the last one is stopped, the second
machine makes one slide across the talks by itself (a session of another day, a rehearsal for instance,
does not stand in for a talk that is still to come): three
points per talk, and under them the synthesis: up to three conclusions the AI draws from the two talks
together. Each conclusion stands under its grounds, a sentence in small type that says what the two talks
said; the grounds are from the transcripts and nothing else, the conclusion is the AI's own and is marked
as such (the arrow). It takes about three minutes; the panel **Synthesis** on the operator page says what
it is doing.

1. Meanwhile the audience display can stay on standby (`9`).
2. When the panel says "ready": read the synthesis first. Every point shows its grounds and its conclusion;
   a click shows the claims and quotes behind it. Ask of each: does the conclusion really follow from the
   line above it, and is it worth saying? **hide** takes a point off the slide, and the next one of the
   reserve (marked "reserve" in the panel, up to two) takes its place. The text cannot be changed;
   **Make again** has the whole slide written anew. **Preview** shows it in a tab of its own.
3. What reaches the audience is one row at the top of the panel. **Show** (`6`) puts the slide on the
   audience display; the button then reads "Showing", and a click on it takes the slide off again
   (standby). **DE** / **EN** choose the version, on the display at once.
4. **Play** (`G`) reads it out, in the language chosen and in the voice named above the row; the square
   beside it stops the reading. The voice is the one ticked in the Voices panel (a click on the name
   leads there).
5. The readings are made without anybody asking, in both languages, about 40 seconds each: when the slide
   is made, when another voice is ticked, and when a line is hidden or shown (a reading that was under way
   is made again, so a hidden line is never read). **Play** says "wait…" until the reading is there; it
   says "Read" if there is none (a click has it made), which happens when one failed or the voice was
   ticked during a talk.

The slide says on itself that it is the AI's synthesis. A talk that was not started from the programme is
not part of it. **Make again** takes the newest finished session of every talk of the programme, whatever
its day, and needs every talk to have one.

What to expect, and why step 2 matters: the checks keep out what was not said in the talks, and most
conclusions that do not follow. Not all: in the trials about one point in three that reached the slide
was weak (it restated the talks, or its conclusion was a stretch), and with two talks that have little to
do with each other most were. Hiding the weak ones takes seconds and is what the reserve is for. If
nothing stands up to the checks, the slide has the talks only and the panel says so; the panel also lists
what was turned down and why. The English version can lack a line whose translation did not say the same.
**Make again** writes a new slide from the same talks: the points differ every time, so if the first one
is thin, a second try is worth its three minutes.

## If the preflight page shows a problem

Every line says what to do. The common ones:

| It says | Do this |
|---|---|
| Page does not load at all | Is the laptop in `spark-demo`? Is machine 1 on for 2 minutes? Then ssh (below) and `scripts/demo.sh up` |
| Receiver: disconnected | Replug the receiver into machine 1; it is found again within seconds |
| A channel is silent | Transmitter off or muted |
| A microphone "Switched off: not written" | Its switch in the Audio panel is off (`M` / `Shift+M`) |
| Audience display shows German although the transcript language is English | The translation comes with the finished sentence. If finished sentences stay German: Models panel, the model for the finished text must be "ready" |
| The English is rough, names come out wrong | Machine 2 is not translating: Models panel, its writing model must be "ready"; preflight page |
| Machine 2 not connected | It needs up to 5 minutes after power-on. Longer: ssh to it and `scripts/demo.sh check` |
| A worker "loading" | Wait; the language model takes about 4 minutes |
| No narration voice selected | Operator page, panel Voices |

From the laptop's terminal (your ssh key is on both machines):

```
ssh USER@192.168.77.1      # machine 1
ssh USER@192.168.77.2      # machine 2
cd ~/dev/live-transcribe
scripts/demo.sh check      # the same list as the page, for this machine
scripts/demo.sh up         # start everything and wait until ready
scripts/demo.sh status
journalctl --user -u livetx -n 50          # machine 1; on machine 2: llm, image-worker, voice-worker, livestory
                                           # (and writer-llm, where a second language model writes the slide)
```

Nothing on the machines needs the internet, and none of this needs sudo.

## Before leaving home

On machine 1, last thing:

```
scripts/demo.sh wifi       # note the password
scripts/demo.sh check      # machine 2 as well
scripts/demo.sh arm        # on both: machine 1 is the Wi-Fi network at every boot, machine 2 joins only that
```

Then shut both down and pack: two machines with power supplies, receiver and transmitters
(charged), laptop with charger.

## Back home

An armed machine joins no Wi-Fi but `spark-demo` (otherwise one that found another known network
first would stay there). So `scripts/demo.sh home` on **both**, machine 2 first while machine 1 still
is the network (over ssh from the laptop), or at each machine's own keyboard.

## Setting it up from scratch (once per machine)

```
scripts/demo.sh setup transcribe          # machine 1: writes config/demo.local (name, password, token), config/local.toml, the units
# copy config/demo.local to machine 2, then there:
scripts/demo.sh setup story
# on each machine, in a terminal:
sudo scripts/demo_root_setup.sh --show    # prints what it will do
sudo scripts/demo_root_setup.sh           # firewall for 192.168.77.0/24, start at power-on, the Wi-Fi profile, one polkit rule
scripts/demo.sh up
```

`sudo scripts/demo_root_setup.sh --undo` takes the system changes back; `scripts/demo.sh down --remove`
removes the units.

## What is where

| | |
|---|---|
| `config/demo.local` | network name, password, addresses, token (not in git, same on both machines except `ROLE`) |
| `config/local.toml`, `config/story.local.toml` | the address to listen on / to talk to, and the token |
| `~/.config/systemd/user/*.service` | the units, copies of `deploy/*.service` |
| `data/logs/demo_boot.log` | per boot: when which part became ready |
| `journalctl --user -u <unit>` | the services' own logs |
