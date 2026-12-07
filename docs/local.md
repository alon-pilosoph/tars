# Running everything at home

TARS can run with no API keys at all: it hears with Whisper, speaks with Piper, and thinks with a model on a machine
in the house. Nothing said to it leaves the home network. Each of the three is its own setting, so any one can run at
home while the others stay in the cloud.

| Stage | At home | Setting | The trade-off |
|---|---|---|---|
| Hearing | [faster-whisper](https://github.com/SYSTRAN/faster-whisper) on this machine, or any speech-to-text server at home that speaks OpenAI's API ([whisper.cpp](https://github.com/ggml-org/whisper.cpp)'s, for one) | `[stt] provider = "local"`, `local_model`, `local_url` | written down once you've stopped, not while you talk; less accurate than Deepgram on real far-field speech ([hearing](#hearing)) |
| Voice | [Piper](https://github.com/OHF-Voice/piper1-gpl) | `[tts] provider = "piper"` | a plainer voice than Cartesia's |
| Brain | any server that speaks OpenAI's chat completions: [MLX](https://github.com/ml-explore/mlx-lm)'s `mlx_lm.server`, [llama.cpp](https://github.com/ggml-org/llama.cpp)'s `llama-server`, [Ollama](https://ollama.com), LM Studio, vLLM | `[llm] local_model`, `local_url` | no web search or thinking model without OpenAI |

The wake word, its double-check, the speech detector and speaker ID always run on the machine, as they do with keys
([what leaves the machine](architecture.md#what-leaves-the-machine)).

**What it needs:** a Mac with Apple silicon, or a PC with a GPU, for the brain. A Raspberry Pi 4 can be the
microphone, speaker and voice, but is too slow to hear or think ([hearing](#hearing), [where to run the
brain](#where-to-run-the-brain)).

## Two ways to set it up

**Everything on a Mac.** TARS, its hearing (faster-whisper), its voice (Piper) and its brain (MLX) on one Mac: a
whole turn took 1.7-1.8 s from the end of speech to the first sound ([how long a turn takes](#how-long-a-turn-takes)).

**A Pi with a Mac or PC at home.** TARS runs on the Pi, with its microphone, speaker and voice; the brain and the
hearing run on the other machine, over the home network. From a Pi 4, a 3-second request came back written down from
a MacBook's whisper.cpp in 0.25-0.33 s, against 5.8 s on the Pi's own CPU.

### Steps

1. **TARS's machine:** `uv sync --all-extras` brings faster-whisper and Piper (the `local` extra).
2. **The brain, on the Mac or PC** (memory: [where to run the brain](#where-to-run-the-brain)). On a Mac, MLX:

   ```bash
   pip install mlx-lm      # its own Python environment
   mlx_lm.server --model mlx-community/Qwen3-4B-Instruct-2507-8bit --port 8090 \
     --prompt-cache-size 1 --kv-bits 8    # --host 0.0.0.0 for a Pi to reach it
   ```

   Or llama.cpp's server, on any machine with a GPU (`-c 16384 --jinja`, with an 8-bit GGUF of the same model), or
   Ollama, started with a context long enough for TARS's instructions and tools (about 3,000 tokens, more with the
   house and skills; its default is 4,096):

   ```bash
   OLLAMA_CONTEXT_LENGTH=16384 OLLAMA_KEEP_ALIVE=-1 ollama serve     # OLLAMA_HOST=0.0.0.0 for another machine
   ollama pull qwen3:4b-instruct-2507-q8_0                           # 4.3 GB; the 8-bit build: see below
   ```

3. **For a Pi, the hearing on the Mac or PC:** whisper.cpp's server, with an English model
   ([whisper.cpp's models](https://huggingface.co/ggerganov/whisper.cpp)):

   ```bash
   brew install whisper-cpp
   whisper-server -m ggml-small.en.bin --host 0.0.0.0 --port 8101 --inference-path /v1/audio/transcriptions
   ```

4. **TARS's settings,** in `config.local.toml` next to `config.toml` (yours, never committed):

   ```toml
   [stt]
   provider = "local"
   # For a Pi, the server from step 3; leave it out to hear with faster-whisper on this machine.
   local_url = "http://192.168.1.20:8101/v1"
   local_model = "small.en"

   [tts]
   provider = "piper"

   [llm]
   local_model = "mlx-community/Qwen3-4B-Instruct-2507-8bit"
   local_url = "http://192.168.1.20:8090/v1"   # localhost on the Mac itself; Ollama's is :11434/v1
   cerebras_model = ""
   ```

5. **`uv run voice-assistant --check`,** with an empty `.env`. It says what runs at home, whether the models are
   downloaded yet, whether the speech-to-text server answers, how long the brain takes for one word, and one line for
   what's off without OpenAI.

The first start downloads what runs on TARS's own machine (faster-whisper's model, about 145 MB for `base.en`, and the
voice, about 60 MB), so it needs the network once; after that nothing is fetched.

## How long a turn takes

`tools/latency_bench.py`, everything at home on a MacBook (M1 Max, 32 GB): the same 8 spoken questions it times the
cloud on, played at real-time pace, timed from the end of speech to TARS's first sound. Three runs, medians:

| Stage | Time |
|---|---|
| Waiting to be sure you've finished (the recorder's pause rule) | 0.80 s |
| faster-whisper `base.en` | 0.27 s |
| The brain's first sentence (MLX, 8-bit), started during the wait | 0.65-0.78 s |
| Piper's first audio | 0.14-0.15 s |
| **From the end of speech to the first sound** | **1.67-1.81 s** (1.20-2.04 s over all turns) |

That's within the cloud setup's range on the same benchmark (1.6-2.6 s, [response time](latency.md)). The longest
part is the pause: Deepgram's Flux decides you've finished from your words as well, and at home the recorder waits for
0.8 s of quiet. A request with a tool takes another round of the model: a timer, through the Mac's microphone, took
4.3 s to its first sound.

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
| "It's 6:07 PM. That's right, I just told you." | the time was appended to the person's own message | it goes in a system message at the end |

Outside the instructions: replies came out in lowercase now and then ("i'm tars"), so a model at home has its
sentences' first letters, a lone "i" and TARS's name put right as they stream; other names can stay lowercase ("the
capital of Australia is canberra"), which only shows in writing. Still wrong now and then: "tell Stacey dinner's at
eight when she's back" written out as text rather than set, and a small model's odd extra line.

## Hearing

**On a Pi 4, faster-whisper is too slow.** Whisper reads a whole 30-second window however short the request. On a
real Pi 4 (8 GB, with TARS running), on a 3-second request:

| On the Pi 4 | 3-second request | 12 synthetic requests, words wrong |
|---|---|---|
| faster-whisper `tiny.en` | 3.0 s | 1.4% |
| faster-whisper `base.en` (the default) | 5.8 s | 1.4% |
| [Moonshine](https://github.com/moonshine-ai/moonshine) tiny, 8-bit ([sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx)) | 0.9 s | 4.1% |
| Moonshine base, 8-bit | 1.3 s | 0.0% |
| A streaming zipformer (sherpa-onnx), after the end of speech | 0.4 s | 19% |

Moonshine (MIT) is built for short audio and is four to six times faster than faster-whisper there; it isn't wired
into TARS yet. The [simulated Pi 4](simulator.md) gave faster-whisper about four times too fast, so don't size a Pi by
it. Sent from the Pi to a MacBook's GPU over the home Wi-Fi instead (`[stt] local_url`), the same request came back in
0.25 s with whisper.cpp's `small.en`.

**On real speech, local hearing is behind Deepgram.** 40 real requests, recorded by a household's speakerphone across
the room, compared word by word with what Deepgram's Flux heard (which makes mistakes of its own, so this says how
often they disagree, not who is right):

| Where | Model | Time (median) | Words that differ from Deepgram |
|---|---|---|---|
| Pi 4 | faster-whisper `tiny.en`, `base.en` | 3.0 s, 5.8 s | 62%, 46% |
| Pi 4 | the same, with the household's words as hotwords | | 50%, 45% |
| Pi 4 | Moonshine tiny, base | 0.6 s, 0.9 s | 64%, 55% |
| MacBook, from the Pi | whisper.cpp `small.en`, `large-v3-turbo` (GPU) | 0.25 s, 0.68 s | 46%, 42% |
| MacBook, from the Pi | faster-whisper `small.en`, `medium.en` (CPU) | 0.79 s, 2.16 s | 42%, 42% |

TARS gives faster-whisper the household's words (people, devices) as hotwords, as it gives Deepgram. As a prompt
through the server's API they didn't help, so they aren't sent there. Without Deepgram's Flux, the recorder's pause rule
decides when you've finished ([response time](latency.md)). With `[home] local_first`, Vosk listens for a house
command first, then the rest is written down as above.

**What else it does:** faster-whisper runs on the CPU in int8, with its own speech filter, so a cough, the TV or a hum
comes back as nothing rather than a made-up "You". Telegram's voice messages go the same way as spoken requests.

## The voice

**Piper** speaks a sentence at a time: on the M1 Max its first audio in about 85 ms, at about 23 times real time; on a
quiet Pi 4, 0.87 s, and a whole sentence in 1.2 s. Its voices are brought to 24 kHz like every other voice, so a [body
in another room](bodies.md) plays them as it plays the rest; each sentence is resampled whole, which costs nothing
measurable. Any of [Piper's voices](https://huggingface.co/rhasspy/piper-voices) works: set `[tts] piper_voice`, and
it's downloaded on the next start. The default, joe, is CC0; many others are for non-commercial use only, so check a
voice's `MODEL_CARD`. Of the freely licensed English male voices, joe was the deepest (about 96 Hz) and the easiest for
faster-whisper to understand (3% of words wrong over six of TARS's lines, against 8-19% for bryce, norman and john).
`[tts] effect = "tars"` works on it too.

**Kokoro** (Apache-2.0) ran at 7-8 times real time on the M1 Max, but at a quarter of real time
on a Pi 4 (10 s a sentence), and its Python package doesn't support Python 3.14 yet, so it isn't an option for TARS
for now.

Piper is GPL-3.0 and an optional extra: TARS's own code stays MIT, and an install with Piper in it is also under Piper's
terms ([attribution](../ATTRIBUTION.md)).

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
