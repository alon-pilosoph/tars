# TARS

[![CI](https://github.com/alon-pilosoph/tars/actions/workflows/ci.yml/badge.svg)](https://github.com/alon-pilosoph/tars/actions/workflows/ci.yml)

A household voice assistant you can take apart: say "hey TARS", ask something, and it answers in TARS's voice.
It runs on a Raspberry Pi 4 (or 5) with a USB speakerphone, or on a Mac while you work on it.

**[See how it works, from wake word to answer, and everything it does →](https://tars.alonp.dev)**

## At a glance

| Part | Result |
|---|---|
| [Wake word](docs/wake-word.md) | Two stages, on the device: 99% of held-out voices in quiet; over an hour of real TV, answers 71% of takes 10 dB above it (93% with the [second chance](docs/wake-word.md#a-second-chance-over-the-tv-experimental)), gives no false answers, and wakes on the TV alone 5 times an hour (was 65). A larger option for a Pi hears 30 of the owner's 34 requests over his loud TV; the best of 22 published "hey TARS" models, 23 |
| [Response time](docs/latency.md) | 2.2 s from you stopping to the first sound in use on the Pi; 1.2-1.5 s on a benchmark, down from about 3.5 s |
| [Quick model](docs/models.md) | Qwen on Cerebras, then OpenAI; 149/156 on the capability benchmark at low reasoning |
| [Whole conversations](docs/evals.md) | 48 scenarios played through the real brain, hand-offs followed through: 143/145 runs right on the 29 measured so far (from 76/87); run on request from a pull request comment |
| [Self-learning](docs/self-learning.md) | Retrains its wake models from the household's use, installs them only if better |
| [Runs on](docs/deployment.md) | Raspberry Pi 4 or 5 with a USB speakerphone (a Pi 4 with 8 GB and an Anker PowerConf here), or a Mac; [bodies](docs/bodies.md) in other rooms, down to an ESP32; or chat-only, from one Docker image |
| [Updates](docs/deployment.md#updates) | Installs what's merged at a quiet moment, checks itself, and takes it back if anything fails |

## Highlights

- **Nothing leaves the house before the wake word's double-check agrees** ([wake word](docs/wake-word.md)). Over a
  loud TV, an optional **second chance** takes each enrolled person's own voice out of the mix and checks again, then
  hears the rest of their request in their voice alone (target speaker extraction, on a GPU server; experimental).
  A TV that's on says so itself ([TVs](docs/home.md#tvs)): TARS greets at once, and can pause the show while you talk.
- **Answers are drafted before you finish**, and thrown away if you keep talking ([response time](docs/latency.md)).
- **A quick model that hands off**: web questions to OpenAI, hard ones to a thinking model ([models](docs/models.md)).
- **Evaluated as whole conversations**: hand-offs followed through, corrections, failures mid-conversation, every turn
  checked, with costs estimated and capped ([evals](docs/evals.md)).
- **Reminders, timers and messages** that repeat until someone says "got it" ([reminders](docs/reminders.md)).
- **Works the house** through Home Assistant: locks, switches, lights, covers, the AC, the TV, and sensors with their
  history ("how was the air last night?"). A change is "done" only when the device reports it, nothing is done by a
  draft, and the door unlocks only for a trusted voice that asked, then said back three random digits; with a door
  sensor, TARS locks it once the door is shut, and only when the sensor says so just then. An agent plays
  things on an Android TV, checking the screen step by step, and Spotify on any speaker or TV its app runs on;
  anything else is a plugin ([the house](docs/home.md)).
- **Knows who's home** from whose phone is on the home Wi-Fi, asking the routers themselves: no app on anyone's
  phone; and from the front door's Nuki, whose keys it learns, so whoever unlocks it is home as they walk in, and,
  with a sensor on the door, welcomed by a skill as it shuts behind them. A
  reminder for someone who's out goes to their Telegram chat, and a message waiting for someone is said once they're
  back ([who's home](docs/presence.md)). "Where's Dana?" and "how long to get home?" are read fresh when asked, from
  the phone's location and a drive time in Home Assistant ([the house](docs/home.md#through-home-assistant)).
- **Knows who's talking**, locally and in parallel, so it adds no latency ([self-learning](docs/self-learning.md)).
  To know someone from the start, TARS sends them a link to a short recording session on its own speakerphone
  ([recording sessions](docs/web-ui.md#recording-sessions)).
- **Gets to know each person**: their words for things, how they like to be answered, the people around them,
  what's coming up (asked about after). Learned as it goes, by looking back on each conversation, and used without
  ever saying so. The web UI's **Memory** page shows what it knows about each person and why, to put right, forget,
  or never learn again ([memory](docs/memory.md)).
- **In every room**: another machine, or a small ESP32 board, is TARS's ears and voice in another room, each room its
  own conversation, with reminders said where their person was last heard ([bodies](docs/bodies.md),
  [the Atom](docs/atom.md)).
- **A phone number**: call TARS from anywhere, the car included. One conversation until you hang up, with the same
  voice and brain: answers prepared before you finish, talking over it stops it, and it keeps only what you heard.
  What a call shouldn't do on its own waits for a tap in your chat ([calling TARS](docs/phone.md)).
- **Talks like a person, not a command line**: "thanks" or "that's all" ends the conversation, and a request that
  could mean two things gets a quick question, not "I can't" ([how TARS fits together](docs/architecture.md)).
- **Never a bare "can't"**: TARS knows itself (its version, what's new, its own docs, its records and log), combines
  what it has before refusing, and notes a real gap as a wish. A maintainer taps **Build it**, Claude Code opens a pull
  request, and whoever asked hears "I can do it now" once it's installed. Each night it also reads back its own day
  and offers what it would build to do better ([the wish granter](docs/wishes.md),
  [its own ideas](docs/wishes.md#tarss-own-ideas)).
- **Changes its own settings by asking**: "be less jokey", "you keep cutting me off", within bounds, logged and applied
  by a restart; never who may unlock, the keys or the models ([the LLM's tools](docs/architecture.md#the-llms-tools)).
- **Updates itself**: what's merged is installed at a quiet moment, checked, and taken back if it fails; a change to
  the database or the system waits for a maintainer's tap ([updates](docs/deployment.md#updates)).
- **Every paid service is optional** ([what runs instead](docs/architecture.md#running-on-the-keys-there-are)), and
  with none at all, TARS hears, speaks and thinks at home: faster-whisper, Piper and a model on Ollama
  ([running everything at home](docs/local.md)).
- **Knows what it used and what that cost**, per service and per person (`--usage`, [usage](docs/usage.md)).
- **A household web UI**: conversations, what TARS sent, wakes to review, reminders, voices, and a Status page:
  every part running, the services, the backup, the Pi ([web UI](docs/web-ui.md)). Its **Talk** page is TARS from a
  phone or a laptop: tap, ask, hear it answer there, as whoever's signed in ([talk](docs/web-ui.md#talk)).
- **On Telegram too**: write to it, send it a voice message, or a photo or a PDF to look at (asked aloud, it asks for
  one when it needs to see something), and get its reminders and what it sends on your phone, with nothing at home opened to the internet ([Telegram](docs/telegram.md)).
- **Errands on any website**, asked aloud or in a chat: TARS's own browser orders on Wolt or books a table, with
  nothing built for any one site. It signs in from its own vault (a code by email or in the chat), and nothing is
  ordered until you tap Order on the checkout it shows you ([the browser](docs/browser.md)).
- **Backed up to S3** every 15 minutes, with a snapshot of the database every six hours; old audio leaves the Pi for
  the bucket ([backup](docs/backup.md)).
- **Secured as a home device should be**: a written threat model with a test for each defense; the web UI signs in
  with a passkey; each service is sandboxed to its own folder; plugins get only what they're granted; every tool says
  what it may change, and one toolbox holds each call to the same guards; dependencies audited on every push
  ([security](docs/security.md)).

How a request is answered:

```mermaid
flowchart LR
    mic["Mic: the Pi's,<br/>or a body's in another room"] --> wake[Wake model] --> check[Double-check] --> stt[Speech to text] --> brain[Quick brain] --> voice[Voice] --> spk[Speaker]
    check -.->|turned down over speech| extract["Second chance: each enrolled<br/>voice taken out of the mix"] -.->|"hey TARS"| stt
    check -.-> sid["Who's speaking<br/>(during the check)"] -.-> brain
    brain -.-> handoff["Hand-offs: the web, hard questions"]
    brain -.-> tools["Tools: the house, reminders,<br/>errands, memory, itself"]
    check -.->|local first| vosk[House command?<br/>Vosk on the Pi] -.->|no| stt
    vosk -.->|yes| house[Done, a reply made ahead] -.-> spk
```

The wake word runs on the device. Speech to text is Deepgram's Flux, the voice is Cartesia's Sonic, the quick brain is
Qwen on Cerebras, and hand-offs go to OpenAI for web search and hard questions. With `[home] local_first` (off by
default), Vosk on the Pi listens first once you've finished: a house command is done there, with no speech to text or
model in the cloud; anything else goes to the cloud whole ([local first](docs/home.md#local-first)).

How it learns:

```mermaid
flowchart LR
    wake[Wake word] --> kept[Wakes kept] --> labels[Labelled] --> train[New pair trained] --> test[Tested] -->|better| wake
    talk[A conversation] --> look["Looked back on,<br/>once it's quiet"] --> mem[Memories, per person] --> talk
    voices["'Who said this?'"] --> prints[Voiceprints, per mic, nightly] --> sid[Speaker ID]
```

How it grows:

```mermaid
flowchart LR
    ask["Someone asks for<br/>what TARS can't do"] --> wish[A wish, to the maintainers] -->|Build it| pr[Claude Code opens a PR] --> ci[CI] -->|reviewed, merged| upd["The updater installs it,<br/>checks it, or takes it back"] --> told["'I can do it now'"]
```

![The web UI's Home page: what TARS sent, then the conversations](docs/screenshots/home-desktop.png)

## Quick start

Needs [uv](https://docs.astral.sh/uv/). On Linux (a Pi included), first `sudo apt install libportaudio2 libatomic1 alsa-utils`.

```bash
git clone https://github.com/alon-pilosoph/tars.git && cd tars
uv sync --all-extras                   # every extra: the voice, running at home, echo cancellation, Claude, Android TV, S3 backup
cp .env.example .env                   # then your API keys: OpenAI, Deepgram, Cartesia, Cerebras, or some
uv run voice-assistant --check         # keys, devices, models, services, voice and mic: what's wrong, what to do
uv run voice-assistant --mic-test      # loudness, speech and wake-word meters; no API key needed
uv run voice-assistant                 # say "hey TARS", then ask something
uv run voice-assistant --web           # in a second terminal: the web UI at http://127.0.0.1:8080
```

No API keys? Everything can run at home, with faster-whisper, Piper and a model on Ollama:
[running everything at home](docs/local.md). No microphone or speaker? TARS also runs chat-only, on Telegram and the web UI, from a Docker image or with
`uv sync` and no extras: [without a microphone](docs/deployment.md#without-a-microphone).

Also `--ptt` (press Enter instead of the wake word), `--text` (type, hear answers) and `--list-devices`. On a Pi,
`deploy/install-pi.sh` does it all ([at home](docs/deployment.md)). Keep the web UI on your network, and turn on its
passkey sign-in ([signing in](docs/web-ui.md#signing-in)).

## Configure

Everything is in [`config.toml`](config.toml): audio devices by name, wake sensitivity, turn-taking, each stage's model.
What's this machine's own (the speakerphone's name, who's on Telegram) goes in `config.local.toml` next to it: never
committed, its settings replace `config.toml`'s, so `git pull` never meets a local edit.
Every key in `.env` is optional, as long as something can hear, think and speak; TARS says at startup what it does
without the missing ones ([running on the keys there are](docs/architecture.md#running-on-the-keys-there-are)).

The persona is TARS from *Interstellar*: for its speaker-in-a-metal-box sound, set `[tts] effect = "tars"`; for a plain
assistant, edit the system prompt.

## Docs

| Doc | What's in it |
|---|---|
| [Hearing "hey TARS"](docs/wake-word.md) | the two-stage wake word, its training and evaluation |
| [Training the models](training/README.md) | the training pipeline, from public data to the household's pair |
| [Response time](docs/latency.md) | where the time goes, and the steps from 3.5 s |
| [Choosing the quick model](docs/models.md) | the capability benchmark, every model tried, routers |
| [Running everything at home](docs/local.md) | no keys: faster-whisper, Piper and a model on Ollama; which model, what's different |
| [Evaluating whole conversations](docs/evals.md) | scenario evals: hand-offs followed through, corrections, failures, and what they found |
| [How TARS fits together](docs/architecture.md) | the pipeline, failures, missing keys, privacy, the code map |
| [Self-learning TARS](docs/self-learning.md) | what's kept, automatic labels, voices, retraining |
| [Reminders, timers and messages](docs/reminders.md) | setting, saying and acknowledging them |
| [The web UI](docs/web-ui.md) | pages, the Refresh rule, the API, checks |
| [TARS on Telegram](docs/telegram.md) | setting it up, what it does, where reminders go, what Telegram gets |
| [The house](docs/home.md) | Home Assistant's devices, an Android TV and its agent, unlocking, plugins, setting it up |
| [Who's home](docs/presence.md) | phones on the Wi-Fi, asking the routers, the front door's lock, the rules, where it's used |
| [The wish granter](docs/wishes.md) | what TARS couldn't do, built by Claude Code once a maintainer taps Build it, and told to whoever asked |
| [Skills](docs/skills.md) | taught by talking: "when I say bedtime…", "every day at 19:55, ask me…", "turn the AC back on at 5am", "when Stacey gets home…" |
| [Memory](docs/memory.md) | what TARS knows about each person: their words for things, how they like answers, who's who, what's coming up, learned as it goes and used without saying so |
| [Feeds](docs/feeds.md) | RSS feeds found, followed and summed up by talking: "find me feeds about gaming", "what's new in gaming?" |
| [Reading pages](docs/pages.md) | "tell me more about that one": a link's page read the quick way or in the browser, signed in where they subscribe, learned per site |
| [TARS's browser](docs/browser.md) | errands on any site from a chat, signing in from the vault, never committing without the person |
| [Evaluating the browser](docs/browser-evals.md) | sixteen live tasks; the prototype, Luna, Sol, Opus and Claude Code compared; on a simulated Pi |
| [Bodies: TARS in another room](docs/bodies.md) | network bodies, pairing, rooms, the protocol, the rules each side keeps |
| [The Atom](docs/atom.md) | an ESP32 body: TARS's firmware for the M5Stack Atom VoiceS3R, setting one up, what was measured |
| [Running TARS at home](docs/deployment.md) | the Pi, services, enrolling voices, backup, a test run |
| [Trying it on a simulated device](docs/simulator.md) | the Pi's software in a container: tests, the browser, a service; device profiles |
| [What TARS uses, and what it costs](docs/usage.md) | every paid call counted by service and person, `--usage`, the monthly cap |
| [The house hub](docs/house-hub.md) | working the house from a brain that isn't at home: the split, the link, unlocking checked twice |
| [Backing up to S3](docs/backup.md) | what goes to the bucket, making room on the Pi, archiving, bringing it back |
| [Security](docs/security.md) | what TARS protects, the defense and test for each threat, what's still open |
| [What's next](docs/roadmap.md) | real use, security, interrupting, plugins and updates, automations and skills, memory |

## Development

```bash
uv run pytest                                # offline tests: no devices or API keys
uv run ruff check src tests tools training evals examples && uv run ruff format src tests tools training evals examples
uv run python -m evals --estimate            # what the scenario evals would cost; without it they run (paid APIs)
cd webui && npm install
npm test && npm run lint && npm run format   # the web UI's unit tests, lint and formatting
npm run build                                # rebuilds the committed page in src/voice_assistant/webui_static/
npm run e2e && npm run visual                # against a real backend, and the screenshot baselines (macOS)
npm run site                                 # the site (How it works, Features), from site/ into site/dist/
```

CI runs the tests with every extra installed, lint and format checks, a check that the committed web build is
current, an end-to-end run, and a check that a chat-only install (no extras, no PortAudio) imports none of the voice's
packages; the site deploys only after CI passes on `main`.

## License

The code is MIT (`LICENSE`). The "hey TARS" models in `models/generic/` are CC BY-NC-SA 4.0 (`models/LICENSE.md`),
since some of their training data is non-commercial only; every source and its terms are in `ATTRIBUTION.md`.
