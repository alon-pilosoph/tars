# TARS

[![CI](https://github.com/alon-pilosoph/tars/actions/workflows/ci.yml/badge.svg)](https://github.com/alon-pilosoph/tars/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Python 3.14](https://img.shields.io/badge/python-3.14-blue.svg)
![Runs on a Raspberry Pi](https://img.shields.io/badge/runs%20on-Raspberry%20Pi-c51a4a.svg)

**A voice assistant for your home that you own and can take apart.** Say "hey TARS" to a Raspberry Pi and it
answers in about two seconds, with the dry humor of TARS from *Interstellar*. It works your house through Home
Assistant, reminds the right person until they say "got it", knows who's talking, and runs on cloud models or,
with a Mac or a PC with a GPU at home, with no API keys at all.

**[See how it works, from wake word to answer →](https://tars.alonp.dev)**

![The web UI: what TARS sent, then the conversations](docs/screenshots/home-desktop.png)

## What's different

- **Private by design.** The wake word runs on the device and is double-checked there; nothing leaves the house
  until it's sure. Or nothing leaves at all: hearing, the voice and the brain can [all run at home](docs/local.md).
- **It does things, and doesn't pretend.** A light is "done" only when the device reports it; a door unlocks only for
  a voice it trusts; nothing is ordered online until you tap Order ([the house](docs/home.md),
  [the browser](docs/browser.md)).
- **Measured, not demoed.** Whole-conversation evals, a capability benchmark for every model tried, a written threat
  model with a test for each defense, and updates that check themselves and roll back if a check fails
  ([evals](docs/evals.md), [security](docs/security.md), [updates](docs/deployment.md#updates)).

## Start

You need a Raspberry Pi 4 or 5 with a USB speakerphone, or a Mac to try it on, and [uv](https://docs.astral.sh/uv/).
On Linux (a Pi included), first `sudo apt install libportaudio2 libatomic1 alsa-utils`.

```bash
git clone https://github.com/alon-pilosoph/tars.git && cd tars
uv sync --all-extras                    # every optional part; about 750 MB installed
cp .env.example .env && chmod 600 .env  # an OpenAI key is enough to start; with no keys, see "Going local"
uv run voice-assistant --mic-test       # the microphone and the wake word, no keys needed
uv run voice-assistant --check          # what works, what's missing, and what to do about it
uv run voice-assistant                  # say "hey TARS", then ask something
```

Pick how it hears, thinks and speaks:

| | Keys in `.env` | Set up |
|---|---|---|
| **The fastest** | Deepgram, Cartesia, Cerebras, OpenAI | as shipped |
| **One key** | OpenAI | nothing more: TARS says at startup what it does instead of the rest |
| **Everything at home** | none | Parakeet, Piper or Kokoro, and a model on MLX, llama.cpp or Ollama, on a Mac (a Pi can hand them to one): [going local](#going-local) |

The first start downloads about 75 MB of models (about 300 MB with everything at home); the wake word's are in the repo.
On a Mac, allow your terminal to use the microphone when macOS asks.

- **The web UI:** `uv run voice-assistant --web` serves it at http://127.0.0.1:8080. Keep it on your network, and
  turn on its [passkey sign-in](docs/web-ui.md#signing-in) before anyone else can reach it.
- **Settings** are in [`config.toml`](config.toml). This machine's own (devices, people, the city it's in) go in
  `config.local.toml` next to it, which is never committed and wins over `config.toml`.
- **No microphone?** `--text` takes typed questions and answers aloud; `--ptt` uses Enter instead of the wake word.
  Neither sets timers or reminders, which need the wake-word loop that says them. TARS also runs chat-only, on Telegram
  and its web UI, from one Docker image ([without a microphone](docs/deployment.md#without-a-microphone)).
- **On a Pi,** `deploy/install-pi.sh` sets up the services, the web UI and updates
  ([running TARS at home](docs/deployment.md)).

## What it does

| TARS | How |
|---|---|
| **Talks** | a two-stage "hey TARS" made to ignore the TV ([wake word](docs/wake-word.md)); follow-ups without the name; "thanks" ends it; a quick question instead of "I can't" |
| **Remembers** | reminders and timers said until someone says "got it", sent to their phone if they're out ([reminders](docs/reminders.md)); each person's words for things and how they like their answers, shown and editable ([memory](docs/memory.md)) |
| **Runs the house** | lights, locks, AC, covers and sensors through Home Assistant; an agent that plays things on an Android TV; Spotify on any Spotify Connect speaker ([the house](docs/home.md)) |
| **Knows who's here** | who's talking, from their voice; who's home, from phones on the Wi-Fi and the front door's lock ([self-learning](docs/self-learning.md), [who's home](docs/presence.md)) |
| **Other rooms, phone, chat** | a body in every room, down to a small ESP32 board ([bodies](docs/bodies.md)); Telegram, with voice messages and photos ([Telegram](docs/telegram.md)); a phone number ([calls](docs/phone.md)) |
| **Runs errands** | orders and bookings on any website from a chat, with its own password vault ([the browser](docs/browser.md)) |
| **Learns** | its wake models are retrained on the household's own wakes, on a bigger machine, and installed only if they test better ([self-learning](docs/self-learning.md)); skills taught in plain words: "when I say bedtime…" ([skills](docs/skills.md)) |
| **Grows** | what it couldn't do becomes a wish; a maintainer taps Build it, Claude Code opens a pull request, and once it's reviewed and merged, TARS tells whoever asked ([wishes](docs/wishes.md)); each morning it tells the maintainers what went wrong, and the change it would make; Do it has Claude Code build the fix at home and open a pull request ([self-repair](docs/self-repair.md)) |

## How it works

```mermaid
flowchart LR
    mic["Mic: the Pi's,<br/>or a body's in another room"] --> wake["Wake word,<br/>on the device"] --> check[Double-check] --> stt[Speech to text] --> brain[Quick brain] --> voice[Voice] --> spk[Speaker]
    check -.-> sid["Who's speaking"] -.-> brain
    brain -.-> handoff["Hand-offs: the web,<br/>hard questions"]
    brain -.-> tools["Tools: the house, reminders,<br/>errands, memory, itself"]
```

Every stage has a cloud service, an at-home option, and a fallback when there's a key for one; every key is optional
([running on the keys there are](docs/architecture.md#running-on-the-keys-there-are)):

| Stage | As shipped | At home | Fallback |
|---|---|---|---|
| Speech to text | Deepgram Flux, streamed while you talk | Parakeet (or Whisper), once you've stopped | OpenAI, on the same recording |
| Brain | Qwen on Cerebras, handing web and hard questions to OpenAI | a model on MLX, llama.cpp or Ollama, on a machine with a GPU or Apple silicon | OpenAI |
| Voice | Cartesia Sonic | Piper, or Kokoro on a Mac | a spoken error line, made at startup |

## Going local

With a Mac at home, nothing has to leave the house. With no API keys, TARS hears with NVIDIA's Parakeet, speaks with
Piper or Kokoro, and thinks with Qwen3 4B, all open models on open-source servers on your own machines. The setups,
each timed the same way, from the end of speech to TARS's first sound, on the same 8 spoken questions
([how it was measured](docs/local.md#how-these-were-measured)):

| Setup | Hearing, voice, brain | End of speech to first sound |
|---|---|---|
| Everything on a Mac | Parakeet and Kokoro on mlx-audio, Qwen3 4B (8-bit) on MLX | 1.57-1.61 s |
| Everything on a Mac, quickest | Parakeet and Piper inside TARS, Qwen3 4B on MLX | 1.29-1.38 s |
| A Pi with a Mac at home | all three on the Mac, over the home Wi-Fi | 1.69-1.71 s |
| A Pi on its own | Parakeet 110M and Piper on the Pi, the brain a cloud key (Cerebras's free tier) | about 3.2-3.7 s |
| For comparison: the cloud | Deepgram Flux, Cartesia, Cerebras | 1.6-2.6 s |

What it costs: the 4B model gets every one of the capability benchmark's requests right on a Mac (156/156, MLX's
8-bit build), but there's no web search or thinking model without an OpenAI key; and the best local hearing, of 16
setups measured on 133 real requests said across a room, still disagrees with Deepgram on about a third of the words.
The Mac needs Apple silicon and about 10 GB of memory free while it serves. Or mix them: the brain on a Mac, which is
most of what a cloud home pays for, with Deepgram's hearing, Cartesia's voice and OpenAI's web search kept, and the
cloud's brain answering while the Mac sleeps ([local first](docs/local.md#local-first-the-cloud-when-its-needed)).
Every option tried, with its numbers and the setup steps: [running everything at home](docs/local.md).

## In numbers

| Measured | Result |
|---|---|
| [Wake word](docs/wake-word.md) | 99% of held-out voices in quiet, 71% with a TV 10 dB below the voice; over an hour of real TV, no false answers and 5 wakes an hour (was 65) |
| [Response time](docs/latency.md) | 2.2 s median from you stopping to its first sound, over 21 requests on a Pi 4; 1.6-2.6 s on the benchmark with Deepgram's EU servers, down from 3.5 s; everything at home on a Mac, 1.3-1.6 s ([at home](docs/local.md#how-long-a-turn-takes)) |
| [Quick model](docs/models.md) | 149/156 on the capability benchmark (26 requests, 6 runs each); a 4B model at home, 156/156 on a Mac with MLX's 8-bit build, 50/52 on four CPU cores with Ollama's (two runs of each) ([running everything at home](docs/local.md)) |
| [Whole conversations](docs/evals.md) | 50 scenarios through the real brain; the first 29, 143 of 145 runs right (99%), up from 87% before the fixes the evals found; all 50 on today's models, 134 of 150 ([the latest run](docs/evals.md#the-latest-run)) |

## Compared with

- **Home Assistant Assist and Voice PE:** TARS uses Home Assistant for the devices, but is its own agent:
  conversations across turns, memory for each person, reminders that follow people, errands on the web, and
  hand-offs between models.
- **OpenVoiceOS and Rhasspy:** skill frameworks for voice, offline first. TARS is one LLM agent with tools, evaluated
  as whole conversations, in the cloud by default and at home by setting.
- **Commercial smart speakers:** TARS's code, models and data, and the record of everything it did, stay with you.

## Docs

| Doc | What's in it |
|---|---|
| [How TARS fits together](docs/architecture.md) | the pipeline, failures, missing keys, privacy, the code map |
| [Running TARS at home](docs/deployment.md) | the Pi, services, enrolling voices, backup, updates, a test run |
| [Running everything at home](docs/local.md) | no keys: three setups (a Mac; a Pi with a Mac; a Pi on its own), every model and server tried, measured side by side |
| [Hearing "hey TARS"](docs/wake-word.md) | the two-stage wake word, its training and evaluation |
| [Training the models](training/README.md) | the training pipeline, from public data to the household's pair |
| [Response time](docs/latency.md) | where the time goes, and the steps from 3.5 s |
| [Choosing the quick model](docs/models.md) | the capability benchmark, every model tried, routers |
| [Evaluating whole conversations](docs/evals.md) | scenario evals: hand-offs, corrections, failures, and what they found |
| [A wake, from start to finish](docs/wakes.md) | the map: how a wake is heard, its status, what's kept and for how long, where to look |
| [Self-learning TARS](docs/self-learning.md) | what's kept, automatic labels, voices, retraining |
| [Reminders, timers and messages](docs/reminders.md) | setting, saying and acknowledging them |
| [Memory](docs/memory.md) | what TARS learns about each person, and how to correct it |
| [Skills](docs/skills.md) | taught by talking: "when I say bedtime…", "every day at 19:55, ask me…" |
| [The house](docs/home.md) | Home Assistant, an Android TV and its agent, unlocking, plugins |
| [Who's home](docs/presence.md) | phones on the Wi-Fi, asking the routers, the front door's lock |
| [Bodies: TARS in another room](docs/bodies.md) | network bodies, pairing, rooms, the protocol |
| [The Atom](docs/atom.md) | TARS's firmware for an ESP32 body (M5Stack Atom VoiceS3R) |
| [Calling TARS](docs/phone.md) | a phone number, one conversation per call; TARS calling you, and putting people through to each other |
| [The web UI](docs/web-ui.md) | pages, the Talk page, sign-in with a passkey, the API |
| [TARS on Telegram](docs/telegram.md) | setting it up, voice messages, where reminders go |
| [TARS's browser](docs/browser.md) | errands on any site, the vault, never committing without the person |
| [Evaluating the browser](docs/browser-evals.md) | sixteen live tasks, five agents compared |
| [Feeds](docs/feeds.md) and [reading pages](docs/pages.md) | RSS by talking, and "tell me more about that one" |
| [The wish granter](docs/wishes.md) | what TARS couldn't do, built by Claude Code once a maintainer taps Build it |
| [Self-repair](docs/self-repair.md) | TARS goes back over each conversation for what went wrong, asks the maintainers about each cause once, and builds the fix they say to |
| [What TARS uses, and what it costs](docs/usage.md) | every paid call counted by service and person, the monthly cap |
| [The house hub](docs/house-hub.md) | working the house from a brain that isn't at home |
| [Trying it on a simulated device](docs/simulator.md) | the Pi's software in a container |
| [Backing up to S3](docs/backup.md) | what goes to the bucket, and bringing it back |
| [Security](docs/security.md) | the threat model, the defense and test for each threat |
| [What's next](docs/roadmap.md) | the roadmap |

## Development

```bash
uv run pytest                                # offline tests: no devices or API keys
tools/ci.sh                                  # everything CI runs, but the end-to-end tests: before a push
uv run python -m evals --estimate            # what the scenario evals would cost; without it they run (paid APIs)
```

CI runs the tests with every extra installed, lint and format checks (`ruff`, Prettier), the web UI's unit and
end-to-end tests, a check that the committed web build is current, a check that a chat-only install imports none of
the voice's packages, and a dependency audit ([`.github/workflows/ci.yml`](.github/workflows/ci.yml)).

## License

The code is MIT (`LICENSE`). The "hey TARS" models in `models/generic/` are CC BY-NC-SA 4.0 (`models/LICENSE.md`),
since some of their training data is non-commercial only; every source and its terms are in `ATTRIBUTION.md`.
