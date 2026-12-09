# Running everything at home

TARS can run with no API keys at all: it hears with NVIDIA's Parakeet (or Whisper), speaks with Piper or Kokoro, and
thinks with a model on a machine in the house. Nothing said to it leaves the home network. Each of the three is its own
setting, so any one can run at home while the others stay in the cloud.

| Stage | At home | Setting |
|---|---|---|
| Hearing | [Parakeet](https://huggingface.co/nvidia/parakeet-tdt-0.6b-v2) or [faster-whisper](https://github.com/SYSTRAN/faster-whisper) inside TARS, or a speech-to-text server at home that speaks OpenAI's API ([mlx-audio](https://github.com/Blaizzy/mlx-audio)'s, [whisper.cpp](https://github.com/ggml-org/whisper.cpp)'s) | `[stt] provider = "local"`, `local_model`, `local_url` |
| Voice | [Piper](https://github.com/OHF-Voice/piper1-gpl) inside TARS, or a speech server at home that speaks OpenAI's API (mlx-audio's [Kokoro](https://huggingface.co/hexgrad/Kokoro-82M)) | `[tts] provider = "piper"`, or `"local"` with `local_url` |
| Brain | any server that speaks OpenAI's chat completions: [MLX](https://github.com/ml-explore/mlx-lm)'s `mlx_lm.server`, [llama.cpp](https://github.com/ggml-org/llama.cpp)'s `llama-server`, [Ollama](https://ollama.com), LM Studio, vLLM | `[llm] local_model`, `local_url` |

The wake word, its double-check, the speech detector and speaker ID always run on the machine, as they do with keys
([what leaves the machine](architecture.md#what-leaves-the-machine)). What you give up: hearing that's less sure of
far-field speech than Deepgram's ([hearing](#hearing)), a plainer voice than Cartesia's, and, without an OpenAI key,
web search and the thinking model ([what's different](#whats-different-without-openai)).

## Three ways to set it up

Each timed the same way, from the end of speech to TARS's first sound ([how long a turn takes](#how-long-a-turn-takes)):

| Setup | Hearing | Voice | Brain | End of speech to first sound |
|---|---|---|---|---|
| **Everything on a Mac** | Parakeet 0.6B, on mlx-audio | Kokoro, on mlx-audio | Qwen3 4B, 8-bit, on MLX | **1.57-1.61 s** |
| **Everything on a Mac, quickest** | Parakeet 0.6B, inside TARS | Piper, inside TARS | Qwen3 4B, 8-bit, on MLX | **1.29-1.38 s** |
| **A Pi with a Mac at home** | the Mac's | the Mac's | the Mac's | **1.69-1.71 s** |
| **A Pi on its own** | Parakeet 110M, on the Pi | Piper, on the Pi | a cloud key (Cerebras's free tier) | **about 3.2-3.7 s** |
| For comparison: the cloud | Deepgram's Flux | Cartesia | Cerebras | 1.6-2.6 s ([response time](latency.md)) |

**Everything on a Mac** is the best there is at home: Kokoro's voice and the closest local hearing, within the
cloud's range. It needs a Mac with Apple silicon and about 10 GB of memory free while it runs (the brain peaked at
6.5 GB; mlx-audio held 3.1 GB). **The quickest** hears and speaks inside TARS, with only the brain to run beside it:
quicker than the cloud, with Piper's plainer voice and hearing a little less sure ([hearing](#hearing)).

**A Pi with a Mac at home**: TARS, its microphone and speaker on the Pi; the hearing, the voice and the brain on the
Mac, over the home Wi-Fi. As fast as everything on the Mac: the Pi's own work is the wake word and the recording.
When the Mac is asleep or away, TARS can't answer; with a cloud key as well, it falls back to the cloud brain.

**A Pi on its own**: a Pi 4 can hear (Parakeet 110M, about half a second) and speak (Piper, about a second to its first
audio), but can't think fast enough: a 4B model on its CPU takes tens of seconds. The brain is a cloud key, and the
time above was measured with the Mac's brain standing in for it (0.6 s to its first sentence, as Cerebras's 0.5 s).

### Everything on a Mac

1. **TARS:** `uv sync --all-extras` (the `local` extra brings Parakeet's sherpa-onnx, faster-whisper and Piper).
2. **The brain**, in its own Python environment:

   ```bash
   pip install mlx-lm
   mlx_lm.server --model mlx-community/Qwen3-4B-Instruct-2507-8bit --port 8090 \
     --prompt-cache-size 1 --kv-bits 8              # --host 0.0.0.0 for a Pi to reach it
   ```

3. **The hearing and the voice**, mlx-audio's server, in its own environment (measured with Python 3.12; Kokoro's
   English needs misaki and spaCy's small English model):

   ```bash
   uv venv ~/mlx-audio --python 3.12 && source ~/mlx-audio/bin/activate
   uv pip install "mlx-audio[server]" "misaki[en]" \
     "en_core_web_sm @ https://github.com/explosion/spacy-models/releases/download/en_core_web_sm-3.8.0/en_core_web_sm-3.8.0-py3-none-any.whl"
   python -m mlx_audio.server --port 8103          # --host 0.0.0.0 for a Pi to reach it
   ```

   It loads each model on its first request (a few seconds); TARS asks it for a word and to hear half a second of
   silence as it starts, so both are ready by the first request.

4. **TARS's settings**, in `config.local.toml` next to `config.toml` (yours, never committed):

   ```toml
   [stt]
   provider = "local"
   local_url = "http://localhost:8103/v1"
   local_model = "mlx-community/parakeet-tdt-0.6b-v2"

   [tts]
   provider = "local"
   local_url = "http://localhost:8103/v1"
   model = "mlx-community/Kokoro-82M-bf16"
   voice = "am_michael"            # Kokoro's voices: af_*, am_*, bf_*, bm_* (American, British; female, male)
   instructions = ""

   [llm]
   local_model = "mlx-community/Qwen3-4B-Instruct-2507-8bit"
   local_url = "http://localhost:8090/v1"
   cerebras_model = ""
   ```

   The simpler setup, without step 3: `[stt] local_model = "parakeet-0.6b"` with no `local_url`, and
   `[tts] provider = "piper"`.

5. **`uv run voice-assistant --check`,** with an empty `.env`. It says what runs at home, whether the models are
   downloaded yet, whether the speech-to-text server answers, how long the brain takes for one word, and one line for
   what's off without OpenAI.

### A Pi with a Mac at home

On the Mac, steps 2 and 3 above with `--host 0.0.0.0`. On the Pi, `uv sync --all-extras` and the same
`config.local.toml` with the Mac's address in place of `localhost` (`http://192.168.1.20:8103/v1` and
`http://192.168.1.20:8090/v1`, say). Give the Mac a fixed address on the router, and keep it from sleeping while it
serves (System Settings, Energy).

### A Pi on its own

```toml
[stt]
provider = "local"
local_model = "parakeet-110m"     # the default; downloaded the first time (about 135 MB)

[tts]
provider = "piper"                # en_US-joe-medium, downloaded the first time (about 60 MB)
```

and a key for the brain in `.env` (`CEREBRAS_API_KEY`, free; [the keys](../.env.example)).

### Local first, the cloud when it's needed

Each stage is its own setting, so a home can keep what's cheap and good in the cloud and bring the rest home. The mix
that costs least for what it gives up: the quick brain on a Mac, which is most of a cloud home's cost (it reads TARS's
instructions on every turn), with Deepgram's hearing and Cartesia's voice kept, which cost little and are better than
any local option, and OpenAI for what only it can do. On the Pi, in `config.local.toml`:

```toml
[llm]
local_model = "mlx-community/Qwen3-4B-Instruct-2507-8bit"
local_url = "http://192.168.1.20:8090/v1"     # the Mac
# cerebras_model stays: it answers when the Mac is asleep or away
```

and nothing else changes. The model on the Mac answers first; a request for the web, a hard question, a photo or an
errand is handed to OpenAI's model, as Cerebras's Qwen hands them over ([handing over](#handing-over)); when the Mac
doesn't answer, TARS asks Cerebras, half a second later at most, and the turn goes on. Telegram's chats ask the brains
in the same order.

On the Mac, [`deploy/mac/brain.sh`](../deploy/mac/brain.sh) `install` sets the model up to run at every login and
come back if it stops, and prints the two lines for the Pi ([keeping it running](#keeping-it-running)). Give the Mac a
fixed address on the router.

## How long a turn takes

[`tools/latency_bench.py`](../tools/latency_bench.py): the same 8 spoken questions the cloud is timed on, played at
real-time pace into TARS as a microphone would, with the reply going to a silent speaker that notes when its first
sound would have played. Medians over each run's 8 turns; the Mac's three setups three runs each, taken in turn so they shared the
same conditions, the Pi's two or three each:

| Setup | Waiting to be sure you've finished | Hearing | The brain's first sentence | The voice's first audio | End of speech to first sound |
|---|---|---|---|---|---|
| Mac: mlx-audio (Parakeet 0.6B, Kokoro), MLX | 0.80 s | 0.10 s | 0.60-0.68 s | 0.21-0.24 s | **1.57-1.61 s** |
| Mac: inside TARS (Parakeet 0.6B, Piper), MLX | 0.80 s | 0.13-0.14 s | 0.54-0.55 s | 0.09-0.10 s | **1.29-1.38 s** |
| Mac: inside TARS (faster-whisper `base.en`, Piper), MLX | 0.80 s | 0.27 s | 0.52-0.57 s | 0.08-0.11 s | **1.44-1.53 s** |
| Pi, with everything on the Mac | 0.80 s | 0.14 s | 0.66-0.67 s | 0.36-0.37 s | **1.69-1.71 s** |
| Pi on its own (Parakeet 110M, Piper; the Mac's brain standing in) | 0.80 s | 0.70-0.89 s | 0.63-0.65 s | 1.20-1.61 s | **3.16-3.68 s** |

The stages overlap (the brain starts during the wait), so they add up to more than the total. The Mac is a MacBook
with an M1 Max and 32 GB; the Pi a Pi 4 with 8 GB, on Wi-Fi, with TARS's own service running alongside. The longest
part at home is the pause: Deepgram's Flux decides you've finished from your words as well, and at home the recorder
waits for 0.8 s of quiet. A request with a tool takes another round of the model: a timer, through the Mac's
microphone, took 4.3 s to its first sound.

**Two fixes the Pi needed.** A reply's sentences are all sent to the voice as they're written, which is right for a
cloud voice, but on a Pi's four cores Piper made them side by side and the first, the one being waited for, took 2.5-3.6 s
instead of about one. Piper now makes one piece at a time, in order, and starts a reply on its first clause once it has
four words ("Octopuses have three hearts,"): the Pi on its own went from 5.0-5.2 s to 3.2-3.7 s.

## Choosing the brain

The quick brain sets reminders and timers, sends lists and notes, and works the house, all through tools, and has to
get the details right. [`tools/capability_bench.py`](../tools/capability_bench.py) asks it the same 26 requests the
cloud models are measured on ([choosing the quick model](models.md)), free against a model at home:

```bash
uv run python tools/capability_bench.py --brain local --url http://localhost:8090/v1 \
  --model mlx-community/Qwen3-4B-Instruct-2507-8bit
```

The same model, Qwen3 4B Instruct, served four ways, with TARS's instructions and settings; rows in
[`models.jsonl`](models.jsonl):

| Build | Served by | Runs of each | All | First words (median) | A tool call (median) |
|---|---|---|---|---|---|
| 8-bit | MLX, MacBook Pro (M4 Pro, 48 GB) | 6 | **156/156** | 0.18 s | 1.51 s |
| 8-bit | MLX, MacBook (M1 Max, 32 GB), `--prompt-cache-size 1 --kv-bits 8` | 6 | **155/156** | 0.08 s | 1.21 s |
| 8-bit (GGUF Q8_0) | llama.cpp's `llama-server`, the M1 Max | 2 | **51/52** | 0.26 s | 1.93 s |
| 8-bit | Ollama, 4 CPU cores in a virtual machine | 2 | **50/52** | 2.0 s | 11 s |
| 4-bit | MLX, the M1 Max | 6 | **121-150/156** (between versions) | 0.13 s | 1.1 s |
| Qwen 27B, TARS's quick model | Cerebras, the same day: `main`'s instructions / these | 6 | **145/156 / 148/156** | 0.50 s | 1.06 s |

**Take the 8-bit build.** On MLX the 8-bit build got every request right, on two different Macs; the 4-bit build
wrote some tool calls out as text ("Cancel_reminder({"id": 1})") and answered hard questions with the bare word
"Ponder", and scored anywhere from 121 to 150 across versions of TARS's instructions. On Ollama the 4-bit build loops
(below). The one miss on llama.cpp was a claimed action: "I set a timer for twelve minutes" with no call made.

**How much a difference means.** A model at home answers the same request nearly the same way every time, so the runs
add little: one changed request is 6 points of 156. Read a few points between rows as noise, not as one being better.

**Pick an instruct model, not a thinking one.** Qwen3 8B thinks before every answer: with earlier instructions it
scored as the 4B did (44 of 52 each) and took 3.8 s to its first word, 15 s with a tool. A bigger instruct model wasn't
better either: the 30B mixture-of-experts scored 126/156 with earlier instructions, writing reminders out as text.

### Handing over

The quick model answers what it can and hands the rest over: what's live to OpenAI's model with web search
(`<look-up>`), what needs real thinking to the thinking model (`<ponder>`). `capability_bench.py --cases handoff`
asks 30 requests on the line between them, 6 times each: 10 for the web, 5 that need thinking, and 15 a quick model
should answer itself (sums, facts, how-tos, small talk); rows in [`handoffs.jsonl`](handoffs.jsonl):

| Quick model | The web | Thinking | Itself | All |
|---|---|---|---|---|
| Qwen3 4B, 8-bit, MLX on the M1 Max, before | 60/60 | 21/30 | 81/90 | 162/180 |
| **the same, with these instructions** | **60/60** | **30/30** | **81/90** | **171/180** |
| TARS's quick model, Qwen 27B on Cerebras, before | 59/60 | 22/30 | 90/90 | 171/180 |
| **the same, with these instructions** | **59/60** | **30/30** | **90/90** | **179/180** |

What the 4B did: it said it couldn't plan a five-year-old's birthday party rather than handing it over (4 of 6),
and sent sums and dates to the web: what day Christmas falls on (6 of 6), when a 2-hour-35 train from 3:40 arrives
(3 of 6). The instructions now say that planning, comparing or working something out is never what it can't do;
the refusals are gone, and on the 26 capability requests it still gets 156/156. The same wording took Cerebras's
27B from 22/30 to 30/30 on the hard questions, and from 148/156 to 150/156 on the capability requests. Its remaining misses are hand-offs
that weren't needed, which cost a second and a web search, never a wrong answer. Attempts to have it work out dates
itself had it guess opening hours and the full moon instead, so they were dropped. It decides in 0.14 s (median),
Cerebras in 0.52 s, so a handed-over answer starts sooner from a Mac.

### Where to run the brain

It needs a GPU or Apple silicon, and memory:
- **MLX:** with `--prompt-cache-size 1 --kv-bits 8`, the server peaked at 6.5 GB over the whole benchmark (8-bit
  model, 155/156); left to itself it kept every request's cache and peaked at 24 GB.
- **Ollama:** the 8-bit build with its 16,384-token context takes 7.3 GB (the 4-bit, 5.4 GB). One in a 4 GB machine was
  stopped for running out of memory.

On four CPU cores (a virtual machine on the M1 Max), Ollama's first answer after loading took 26-47 s, reading TARS's
instructions at about 75 tokens a second; after that, with the instructions kept, 2-3 s, and 11 s with a tool. A
Pi's cores are slower still. A cloud key for the brain alone (Cerebras's free tier) also works.

**What the server keeps.** TARS sends a model at home its instructions and tools first, unchanged from one request to
the next, then the conversation, and what changes (the time, the reminders, what it knows of the person) in a system
message at the end, so the server reads only the new part. When TARS wakes, it asks the model for one word in exactly
that shape, at most once a minute, so the model is loaded and has read the instructions by the time the request is
finished: on Ollama's CPU, the answer after a wake took 2.0 s, and one after the clock's minute changed 3.4 s; a wake
that left the tools out made the server let go of them, and the next answer took 18-22 s. With Cerebras or Groq set up
too, the model at home is asked first, and the cloud one half a second later if it hasn't started answering.

### Keeping it running

For a home that asks the Mac first all day, the model has to stay loaded and answer as fast after an hour of quiet
as after a minute, without taking over the Mac. Each way of running it was asked one of TARS's own requests (its
instructions and tools, through TARS's brain) right after starting, then after 1, 5, 15 and 30 minutes of nothing, on
the M1 Max, overnight:

| How it ran | First request after starting | First words after 1-30 min idle | Memory it held | Idle |
|---|---|---|---|---|
| **MLX's server, started at login by launchd, `ProcessType` Interactive** | 7.2 s | **0.36-0.41 s** | **5.3 GB** | 0.1% CPU |
| the same, started by hand in a terminal | | 0.39-0.41 s | 5.3 GB | 0% |
| the same, launchd's default for a background agent | 6.4 s | 0.80-0.83 s | 5.2 GB | 0% |
| llama.cpp's server, 8-bit GGUF, `-c 16384` | 4.5 s | 0.23-0.31 s | 6.6 GB (2.4 GB of its own, the rest the model file, mapped) | 0.1% |

- **Nothing fades with time.** An hour of quiet costs nothing: the answer after 30 minutes came as fast as after one.
- **The first request after a start reads TARS's instructions** (7 s); TARS asks the model for a word when it wakes,
  so that happens while someone is still talking, and only once after each start.
- **macOS slows a background agent.** Started by launchd as a background service, the model took twice as long;
  marked Interactive, it's as fast as in a terminal. `deploy/mac/brain.sh` marks it so.
- **MLX or llama.cpp.** llama.cpp's server started 0.1-0.15 s sooner, but held more (the model file it maps counts once
  macOS keeps it in memory) and, on the hand-off requests, 166/180 against MLX's 171/180, both 156/156 on the
  capability requests. Either is fine; the script uses MLX.

`brain.sh install` gives it its own Python, downloads the model once (4.3 GB) and adds the login item, with the
settings above (`--prompt-cache-size 1 --kv-bits 8`, about 5 GB held); `brain.sh status` says whether it's running,
how much it holds and how long a short answer takes; `brain.sh uninstall` takes the login item and its Python away again (the model stays in Hugging Face's cache until
you delete it). A Mac that sleeps
stops answering, and TARS's cloud brain answers instead until it wakes.

### Loops

A small model can fall into a loop: one tool call written over and over until it runs out of room (Ollama passes a
tool call on only once it's finished, so TARS hears nothing until its wait runs out), or one phrase said over and
over. Asked to set a timer, and for a joke:

| Build | Sampling | The timer, looped | The joke, looped |
|---|---|---|---|
| Ollama `qwen3:4b-instruct` (4-bit, Q4_K_M) | temperature 0.7 (Ollama's) / 0 | 6 of 8 / 8 of 8 | |
| Ollama `qwen3:4b-instruct-2507-q8_0` (8-bit), with the spelling example | 0.7 | 1 of 16 | 0 of 16 |
| the same, without it | 0.7 | 0 of 16 | 0 of 16 |
| MLX `Qwen3-4B-Instruct-2507-8bit` | 0.7, as TARS asks | 0 of 16 | 0 of 16 |

"When spelling a word, put spaces between the letters, like J O H N" had the model end a joke with "J O H N, I S T, T
A R S, A L O N" and carry on; the example is gone and the rule stays. A presence penalty and lower temperatures did no
better. TARS asks a model at home for temperature 0.7, Qwen's recommendation (`[llm] local_temperature`), and a reply
whose last 30 characters it has already said twice ends there rather than being read aloud.

### What running small models changed

A 4B model reads TARS's instructions more literally than the cloud model they were written against. Each fix answers
something it did; the cloud models get the same wording. On Cerebras, the same day, TARS's quick model scored 148/156
with these instructions and 145/156 with `main`'s.

| What it did | Why | The change |
|---|---|---|
| Said "Your timer is done." right after setting it | the tool answered with what TARS will say when it's due | the answer says to confirm now, and that the line is for later |
| Set "November 3rd at 10" for when the person is next home | it gave this year's date, already gone, and gave up | a date is taken as said ("november 3") and TARS works out the year |
| Set "remind me at six to..." as a timer | the instructions never said what a timer is | the tool says what each kind is |
| Wrote `ponder` instead of handing a hard question over | a sentence about a tool it didn't have came right before | that sentence only for a model that has the tool |
| Made up the weather, with no web search | "can't look things up" was one item in a list | a rule of its own: it doesn't know what changes from day to day |
| Ended a joke with "J O H N, I S T, ..." | the spelling rule's example | the example is gone |
| Asked "do you want the news on?" with the news on, without looking | a skill's own turn never said to look first, and the TV's status named the app by its package | the turn says to look, never guess, and the status says "in Netflix" |
| "It's 6:07 PM. That's right, I just told you." | the time was appended to the person's own message | it goes in a system message at the end |

Outside the instructions: replies came out in lowercase now and then ("i'm tars"), so a model at home has its
sentences' first letters, a lone "i" and TARS's name put right as they stream; other names can stay lowercase ("the
capital of Australia is canberra"), which only shows in writing. Still wrong now and then: "tell Stacey dinner's at
eight when she's back" written out as text rather than set, and a small model's odd extra line.

Its weak spot is a [skill](skills.md) running by itself, with nobody there to notice. One that says plainly what to
check and what to say came out right 20 times of 20, but a one-off ("turn the AC back on") started with the right tool
call 5 times of 20: the rest were skipped, or said to be done with nothing done. Keep those to simple, explicit
instructions, or have the cloud model answer, if the house counts on them.

## Hearing

[`tools/hearing_bench.py`](../tools/hearing_bench.py) hands the same recordings to each setup the way TARS hands
over a request once you've stopped, and times it until the words come back: what hearing adds after the end of speech.
The recordings are 133 real requests (8.9 minutes) from one home, said across the room to a speakerphone, some over
the TV; they aren't published. They're compared word by word with what Deepgram heard at the time, which makes
mistakes of its own (a device's name heard as a similar-sounding word), so the last column says how often a setup disagrees with
Deepgram, not how often it's wrong; lower is closer. Rows in [`hearing.jsonl`](hearing.jsonl):

| Where | Setup | Time (median, 90th) | Words that differ from Deepgram |
|---|---|---|---|
| Mac | **Parakeet 0.6B v2, mlx-audio's server** (MLX) | 0.05 s, 0.10 s | **36%** |
| Mac | Parakeet 0.6B v3, parakeet-mlx * | 0.07 s, 0.20 s | 35%, but see below |
| Mac | Parakeet 0.6B v2, int8, inside TARS (`parakeet-0.6b`) | 0.08 s, 0.30 s | 39% |
| Mac | faster-whisper `large-v3-turbo`, int8 CPU * | 2.80 s, 3.13 s | 39% |
| Mac | whisper.cpp `small.en`, server (Metal) | 0.15 s, 0.27 s | 42% |
| Mac | whisper.cpp `large-v3-turbo` (q5_0), server (Metal) | 0.61 s, 0.68 s | 42% |
| Mac | Parakeet 110M, int8, inside TARS (`parakeet-110m`) | 0.03 s, 0.11 s | 43% |
| Mac | faster-whisper `small.en`, inside TARS | 0.63 s, 1.18 s | 44% |
| Mac | faster-whisper `distil-large-v3` * | 2.86 s, 3.17 s | 46% |
| Mac | faster-whisper `base.en`, inside TARS | 0.22 s, 0.53 s | 47% |
| Mac | Moonshine base, int8 (sherpa-onnx) * | 0.05 s, 0.21 s | 53% |
| Pi 4 | **Parakeet 110M, int8 (`parakeet-110m`)** * | 0.58 s, 2.46 s | **43%** |
| Pi 4 | Parakeet 0.6B v2, int8 (`parakeet-0.6b`) * | 1.83 s, 7.81 s | 39% |
| Pi 4 | Moonshine base, int8 * | 0.89 s, 3.94 s | 52% |
| Pi 4 | faster-whisper `tiny.en` * | 2.92 s, 9.87 s | 56% |
| Pi 4 | faster-whisper `base.en` * | 5.79 s, 13.5 s | 54% |
| Pi 4, from the Mac | Parakeet 0.6B v2, mlx-audio's server, over Wi-Fi | 0.14 s (in a whole turn) | as on the Mac |

\* Run through the library itself, the same way (the same recordings, model loaded first, one at a time, timed from
handing the audio over to the words), for engines TARS doesn't run, and on the Pi, where TARS's tools weren't
installed; the Pi's rows were run with TARS's own service using the same CPU, as it would in use.

**What came of it.** Parakeet is both faster and closer than Whisper at every size: on a Pi 4, the 110M model is ten
times faster than faster-whisper `base.en` and closer to Deepgram (43% against 54%), so it's the default for
`[stt] provider = "local"`. On a Mac, mlx-audio's Parakeet, at full precision on the GPU, was the closest of all.
Parakeet v3 was a little closer still but is multilingual: it wrote one short English word as a sentence of
Portuguese, so the English-only v2 is the one to use. Whisper's larger models weren't worth their time, and Moonshine,
fast as it is, was the furthest from Deepgram.

**Still behind Deepgram.** Even the best local hearing disagrees with Deepgram on about a third of the words of these
recordings, and much of that is the room: speech across it, over the TV, cut short. Requests said clearly ("turn off
the AC", "put the news on") come out the same; what's said far away or over other voices often doesn't. Deepgram's
mistakes are in the count too, so the true gap is smaller than the table makes it look, but it's there. What else
there is to try: a correct transcript for these recordings to measure against (the [web UI](web-ui.md)'s Review page
takes corrections), and taking the TV out of the recording first.

**What else it does.** faster-whisper is given the household's words (people, devices) as hotwords, as Deepgram is;
Parakeet takes none. Without Deepgram's Flux, the recorder's pause rule decides when you've finished ([response
time](latency.md)). With `[home] local_first`, Vosk listens for a house command first, then the rest is written down as
above. Telegram's voice messages go the same way as spoken requests.

## The voice

[`tools/voice_bench.py`](../tools/voice_bench.py) asks each voice for the same 12 sentences (typical replies, one to
twenty words), one at a time, the way TARS does, and times two things for every voice, whether it streams or not:
until its first audio arrives, and until all of it has. Rows in [`voices.jsonl`](voices.jsonl):

| Where | Voice | First audio (median, slowest) | A whole sentence (median) | Times real time |
|---|---|---|---|---|
| Mac | Piper joe, inside TARS | 0.10 s, 0.15 s | 0.11 s | 31 |
| Mac | **Kokoro, mlx-audio's server** (MLX) | 0.14 s, 0.22 s | 0.14 s | 26 |
| Mac | Kokoro, kokoro-onnx int8 (CPU) * | 0.69 s, 1.19 s | 0.69 s | 4.5 |
| Mac | Kokoro, sherpa-onnx (CPU) * | 0.94 s, 1.80 s | 0.94 s | 3.1 |
| Pi 4 | **Piper joe, inside TARS** | 1.16 s, 2.58 s | 1.41 s | 2.0 |
| Pi 4 | Piper ryan (low quality), inside TARS | 0.68 s, 1.67 s | 0.89 s | 2.6 |
| Pi 4 | Kokoro, the Mac's mlx-audio server over Wi-Fi | 0.15 s, 0.22 s | 0.17 s | 23 |

\* Run through the library itself, the same way.

**Kokoro** sounds more natural than Piper, and on a Mac's GPU it costs only a few hundredths of a second more; on a
Mac's CPU it's five to seven times slower, and on a Pi 4's CPU it ran at a quarter of real time (about 10 s a
sentence, measured earlier with other sentences), so a Pi on its own speaks with Piper. Through mlx-audio's server, it
needs nothing in TARS's own environment: TARS speaks to it as it speaks to OpenAI. Its model and voices are
Apache-2.0; mlx-audio is MIT.

**Piper** joe is CC0. Any of [Piper's voices](https://huggingface.co/rhasspy/piper-voices) works: set `[tts]
piper_voice`, and it's downloaded on the next start; many are for non-commercial use only, so check a voice's
`MODEL_CARD`. Of the freely licensed English male voices, joe was the deepest (about 96 Hz) and the easiest for
faster-whisper to understand (3% of words wrong over six of TARS's lines, against 8-19% for bryce, norman and john).
A low-quality voice is faster on a Pi (ryan, above), but thinner. Piper's voices are brought to 24 kHz like every
other voice, a sentence at a time, so a [body in another room](bodies.md) plays them as it plays the rest.
`[tts] effect = "tars"` works on every voice. Piper is GPL-3.0 and an optional extra: TARS's own code stays MIT, and
an install with Piper in it is also under Piper's terms ([attribution](../ATTRIBUTION.md)).

## How these were measured

Every setup in a table was given the same input and timed between the same two points, so the numbers compare:

- **The same input.** The hearing tables, the same 133 recordings; the voice tables, the same 12 sentences; the turn
  table, the same 8 spoken questions with the same room tone around them.
- **The same points.** Hearing: from handing the finished recording over to having its words. The voice: from asking
  for a sentence to its first audio, and to its last, for every voice, so one that streams and one that doesn't are
  timed alike. A turn: from the end of speech, found in the audio itself, to the first sound.
- **Warm, one at a time.** Each setup loads its model with one untimed request first; nothing else of the benchmark's
  runs alongside. On the Pi, TARS's own service was running, as it would be.
- **Through TARS where it can.** `tools/hearing_bench.py` and `tools/voice_bench.py` use the same code TARS uses, from
  whatever `--set` picks, so a row is what TARS would do. Rows marked * were run through the library directly, the
  same way, for what TARS doesn't run.
- **The same machines.** A MacBook (M1 Max, 32 GB) and a Raspberry Pi 4 (8 GB), on the same home Wi-Fi.

To run them on your own machine and recordings:

```bash
uv run python tools/hearing_bench.py --clips path/to/recordings --set stt.provider=local --set stt.local_model=parakeet-110m
uv run python tools/voice_bench.py --set tts.provider=piper
uv run python tools/latency_bench.py --set stt.provider=local --set tts.provider=piper \
  --set llm.local_model=mlx-community/Qwen3-4B-Instruct-2507-8bit --set llm.local_url=http://localhost:8090/v1
```

`--clips` is a folder of 16 kHz mono WAVs and a `set.json` listing them, each with what was said:
`[{"file": "1.wav", "text": "turn off the lights"}]`. The cloud's hearing and voices can be run the same way with
their keys in `.env` (a fraction of a cent a run); they aren't in these tables yet.

## What's different without OpenAI

With no `OPENAI_API_KEY`, the local model answers everything, as Qwen does in the cloud without one
([running on the keys there are](architecture.md#running-on-the-keys-there-are)):

- **No web search.** "What's the weather?" gets "I can't look that up", never a guess.
- **No thinking model.** Hard questions are answered by the local model itself.
- **No images or files to look at** on Telegram, and no errands in [TARS's browser](browser.md), which needs a larger
  model to drive it.
- **No phone calls**: [calling TARS](phone.md) needs Deepgram's Flux, which hears the call as it streams.

Add an OpenAI key later and all of these come back, with the local model still answering first.

## Usage and cost

The local model's calls are counted in the [usage](usage.md) table as `Local model`, at no cost; hearing and the voice
at home aren't counted. The monthly cap never stops a home that runs everything at home, since nothing in it is paid
for; in a home with some stages in the cloud, a turn past the cap is still stopped, since it would call one.
