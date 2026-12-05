---
name: what-just-happened
description: Investigate something TARS just did wrong (slow "Yes?", no answer, a wrong or empty reply, music that didn't play, a missed wake) from the machine TARS runs on, its service log and its event database. Use when the user says TARS misbehaved, asks "what just happened", "why didn't TARS answer", "check the logs", or gives a time ("I called it at 11:58").
---

# What just happened

Reconstruct what TARS heard, decided and did around a moment the user describes, explain each thing that went wrong
with evidence from the log, and propose fixes. Read-only: change nothing until the user picks a fix.

## Arguments

Free text: what the user noticed, and when ("it said one second and nothing happened", "11:58", "the last
half hour"). With no time, "just now" means the last 30 minutes of the machine's own clock.

## 1. Reach the machine TARS runs on

- **On that machine already** (the repo is at `~/voice-assistant` and `systemctl --user status voice-assistant`
  answers): run the commands below locally.
- **Otherwise over SSH**: the target is `$TARS_SSH` (`user@host`) if set; else ask the user once for it and suggest
  they keep it in their own environment or Claude memory, never in this repo. If the `.local` name doesn't resolve,
  try its IP address. Keep each command non-interactive (`ssh -o ConnectTimeout=8 ...`).

First, in one call: the machine's `date` (the log and the user's times are its local time), the running version
(`git -C ~/voice-assistant log --oneline -1`), and the size of the window
(`journalctl --user-unit voice-assistant.service --since ... | wc -l`).

## 2. Read the log for the window

```sh
journalctl --user-unit voice-assistant.service --since "HH:MM" --until "HH:MM" --no-pager -o short-precise | cut -c1-400
```

Start a few minutes before the moment described: a missed or slow wake usually shows up as rejected tries before it.
`--user-unit` (not `--user --unit`). The journal may be kept only since the last boot. Other units, when the moment
involves them: `voice-assistant-web.service` (the web page and Talk page), `voice-assistant-telegram.service`.

### Reading the lines

| Line | Means |
|---|---|
| `(heard 'X', not 'hey tars'; still listening; wake W, check C, room)` | The wake model fired at W, but the double-check (offline speech recognizer) heard X and scored C, below its bar (`threshold` in the check model's JSON, `[wake] check_model`): ignored. A run of these just before an answered wake is often the user's own first tries |
| `(heard 'hey tars': answering; wake W, check C, room)` | The wake was confirmed |
| `Listening...` | Recording the request starts |
| `(a TV is on: greeting at once)` | A TV in `[home] tvs` is on, so "Yes?" was said at once |
| `Bot:  Yes?` + `(greeted Xs after the wake word)` | The greeting and how late it came. No greeting line after a wake: with `[recorder] greet = "pause"`, speech followed the name within `greet_after_s`, so TARS took it as the request starting |
| `(reading Xs heard while getting ready)` | Setting up after the wake took X s |
| `You (name):  '...'` | The final transcript and who spoke (`unknown` = no voiceprint match). Compare it with what the user says they said: a wrong word here is speech to text, not the model |
| `(tool NAME {args}: result)` / `(home: ...)` | A tool call and what came back. The result is what the model was told |
| `Bot:  ...` | What TARS said, sentence by sentence |
| `[waited ... \| stt ... \| greeted ... \| llm first sentence ... \| tts first audio ... \| TOTAL to first sound ...]` | The turn's timings: where a slow answer's time went |
| `(listening Ns for a follow-up)` | The follow-up window after a reply |
| `(not meant for me, going quiet)` | Speech in the follow-up window judged not addressed to TARS |
| `(didn't hear anything)` | Woken, but nobody spoke |
| `(tv watch: a TV is on / the TVs are off)` | The TV watcher's state changes |
| `(NAME said 'X' and stopped; OpenAI answers)` | The quick model only said a filler line or a promise, and the turn went on to OpenAI |
| `(NAME said nothing)`, `(NAME wrote a tool call out as text)` | Quick-model failures, handed over |
| `(spotify: ...)`, `done: playing ... (Spotify says so)` | Spotify plays and their confirmation |
| `Error: ...`, tracebacks | A failed turn: read the traceback before anything else |

The time between a `You` line and the line before it is how long the recording ran. A long recording with a garbled
transcript means other sound (people talking, music, a TV) kept it going.

## 3. The event database, when the log isn't enough

`~/voice-assistant/voice_data/events/events.db` (SQLite; `ts` columns are Unix seconds). The machine may have no
`sqlite3` binary: use the project's Python, read-only:

```sh
cd ~/voice-assistant && .venv/bin/python - <<'EOF'
import sqlite3, datetime
db = sqlite3.connect("file:voice_data/events/events.db?mode=ro", uri=True)
start = datetime.datetime(2026, 1, 1, 11, 40).timestamp()  # the window's start, local time
for row in db.execute(
    "SELECT ts, role, substr(text, 1, 80), answered_by, quick_service, failed_at, error FROM turns"
    " WHERE ts > ? ORDER BY id LIMIT 40", (start,)
):
    print(datetime.datetime.fromtimestamp(row[0]).strftime("%H:%M:%S"), *row[1:])
EOF
```

- `turns`: every line said either way. `answered_by` is which model answered (`quick`, `look_up` = the quick model
  handed over to OpenAI, `ponder`, `fallback`, `openai`), `quick_service` which quick service (Cerebras, Groq),
  `failed_at`/`error` where a turn broke, `timings` the turn's timings.
- `events`: every wake and near-miss (`kind` = `wake` / `near_miss`), with `wake_score`, `heard`, `confidence`,
  `outcome`, `room`, and the audio's path (`audio`, `utterance_audio`).
- `usage`: each paid call (service, model, tokens, seconds).

Audio files hold the household's voices: listen or measure on the machine itself; never upload them anywhere.

## 4. Explain, then find the cause in the code

Build a timeline (time, what happened, the evidence line) and map each thing the user noticed to it. For each:

- Say plainly what TARS saw and did, in the user's terms first ("it heard you, but the music garbled the name").
- Find the code behind it in this repo, at the commit the machine runs (`git show <sha>:path`): `git grep` the log
  line's fixed text. Read the logic before naming a cause; say when it's a guess.
- Look for a pattern: the same failure earlier in the journal, or in `turns`/`events`, shows whether it's a one-off.

Typical causes: the double-check rejecting a real call over noise; `greet = "pause"` waiting for a pause that never
comes; speech to text mishearing a name; the quick model promising without acting; a device's API saying something
happened when it didn't; a long recording kept open by background sound.

## 5. Report and propose

- What happened, one short section per symptom, with the decisive log line quoted.
- What was fine (a symptom that was the user's own doing, or worked as designed).
- Fixes: for each, what changes, the trade-off, and whether it's a config change on the machine or code. Recommend
  one; don't build or change anything until the user picks.

## Rules

- Read-only until the user agrees: no restarts, no config edits, no replays that call paid services (speech to text,
  models, voices); give a cost estimate and ask first for those.
- Transcripts, names and audio from the log are the household's: they stay in the conversation. Never put them in
  commits, PRs, tests or docs; use invented examples there.
- A config change on the machine: back up the file first (`cp config.local.toml config.local.toml.bak-<why>`), and
  check the service came back (`journalctl` shows `Say 'hey tars'...`).
