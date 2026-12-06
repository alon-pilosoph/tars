# Response time

How long TARS takes to answer, from the moment you stop talking to its first sound: where that time goes, how the
pipeline is built to overlap it, and the measured steps that took a benchmark from about 3.5 s to 1.2-1.5 s (with Groq,
since turned off). In use on the Pi, TARS answers in about 2 s: half the answers within 2.2 s
([in use](#in-use-on-the-pi)).

The constraints shape every choice below. A voice assistant feels slow well before it feels wrong, so every stage is
streamed and started as early as possible. But cutting someone off mid-sentence is worse than a slow answer, so
nothing that speeds up the answer may change what TARS heard. And when speed and the sound of the voice conflict,
TARS picks speed.

## Where the time goes

Median over 8 spoken questions, three runs, on the development Mac ([method](#how-its-measured)):

| Stage | Time | What happens |
|---|---|---|
| Waiting to be sure you're done | ~0.5 s | Deepgram's Flux decides, from your words as well as the pause |
| Speech to text | ~0 s | Flux sends the words with its decision |
| The brain's first sentence | ~0.6-0.7 s | Qwen on Cerebras at low reasoning, streamed (on Groq: ~0.4 s, off by default; OpenAI's Luna: ~0.7 s, and it still answers anything that needs the web) |
| The voice's first audio | ~0.3 s | Cartesia's Sonic voice James, a sentence at a time (Deepgram's Aura-2 Zeus from its EU servers: ~0.4 s; OpenAI's Onyx: ~1.1 s) |
| **From you stopping to TARS's first sound** | **about 2 s in use on the Pi** | the answer is prepared during the wait, so these overlap; the benchmark's runs took 1.6-2.6 s with Cerebras, 1.3-1.4 s with Groq |

A turn that needs the web adds Qwen's hand-off (about 0.3 s) and a web search. Any turn Qwen hands to OpenAI to look
up (the web, the news, the house) starts with a short line Qwen picks as it hands over ("Let's see.", "Let me
check."), made ahead so it plays at once, so the few seconds before OpenAI's first word aren't silent; a question
handed to the thinking model starts with "Let me think about that for a moment." instead.

## In use on the Pi

Median over the 21 spoken requests answered on the Pi from 5 to 10 November 2026, with Qwen on Cerebras alone and
Cartesia's James, from `timings` in the `turns` table ([timings on every answer](#timings-on-every-answer)):

| Stage | On the Pi, in use | The benchmark, on the development Mac |
|---|---|---|
| Waiting to be sure you're done | 0.88 s | 0.52 s |
| The brain's first sentence | 1.01 s | 0.42 s (Qwen on Groq) |
| The voice's first audio | 0.29 s | 0.39 s |
| **From you stopping to TARS's first sound** | **2.2 s** (90% within 2.9 s) | **1.32-1.41 s** |

Three things account for most of the second:

- **Most requests worked the house** ("put the news on", "is the boiler on?"), so the first sentence waits for Qwen to
  ask a device and the device to answer. The benchmark's questions need no tool.
- **Short replies take longer to call over.** Many requests were a word or two ("twelve", "yeah"), and Flux waits
  longer to be sure of those than of a whole sentence.
- **The stages added up.** In 19 of the 21 turns the total was at least the sum of the three stages, give or take a
  tenth of a second, and so was the benchmark's. An answer started during the pause should come in under that sum.
  Each turn now keeps how long before the turn was over the brain was asked (`head_start`, 0 when it was asked only
  after), which tells whether Flux's "maybe done" comes too late to help or the early start isn't happening.

Groq made no difference to these numbers: it had written 3 of 27 quick replies before it was turned off, and the median
before (2.5 s over 23 turns) is within the spread of the one after.

These numbers are for the default setup. With `[home] local_first`, off by default, nothing is streamed and none of
the stages overlap the wait; that path hasn't been measured end to end yet ([local first](#local-first)).

## How the stages overlap

```mermaid
sequenceDiagram
    participant You
    participant Rec as Recorder (local)
    participant DG as Deepgram Flux
    participant Draft as Answer draft
    participant Out as Speaker
    You->>Rec: "What's the capital of Australia?"
    Rec-->>DG: audio, while you talk
    DG->>Rec: maybe done
    Rec->>Draft: start early (the words so far, speaker ID)
    Draft->>Draft: Qwen writes, James speaks the first sentence
    DG->>Rec: done
    Rec->>Out: confirmed: play the draft
```

### Start early, speak late

When Flux thinks you may be done, TARS prepares the answer in the background while the recording goes on
(`draft.py`). If you carry on talking, the draft is thrown away and the brain forgets it, without waiting for it, so
a draft stuck in a web search can't hold up the next one. A draft is only played, logged, and allowed to send
anything to the web page once your turn is confirmed over. The waiting rule therefore decides only *when TARS
speaks*, never what it heard: answering early can't cause a cut-off. With `[home] local_first`, no draft is started:
nothing is transcribed until the turn is over ([local first](#local-first)).

### The end of your turn

[Flux](https://deepgram.com/learn/introducing-flux-conversational-speech-recognition) (`stt.FluxSession`,
`recorder.py`) hears your words as well as the pause, so "and the..." isn't taken for the end of a sentence. Silero
VAD (local) still hears when you start talking. If Flux fails, local rules take over for that turn: after 0.8 s of
silence, [Smart Turn](https://github.com/pipecat-ai/smart-turn) (a small local model that listens to how your last
words sounded) may extend the wait to 1.6 s, and a draft starts a quarter second into a pause. `[stt] provider =
"deepgram"` makes the local rules the only ones, and so does `[home] local_first`, which starts no draft in a pause.

### Local first

With `[home] local_first` (and `commands_on_pi`; both off by default), nothing goes to the cloud while you talk
(`commands.LocalFirstTranscriber`). The recording is kept on the Pi, the local rules end the turn, and Vosk listens to
it for a house command; only anything else goes to the cloud, whole:

```mermaid
sequenceDiagram
    participant You
    participant Rec as Recorder (local)
    participant Vosk as Vosk (local)
    participant DG as Deepgram, whole recording
    participant Out as Speaker
    You->>Rec: "Lock the front door."
    Rec->>Rec: 0.8 s of silence (Smart Turn may wait to 1.6 s)
    Rec->>Vosk: the whole recording
    alt a house command
        Vosk->>Out: done through Home Assistant, a reply made ahead
    else anything else
        Vosk->>DG: the whole recording
        DG->>Out: the words, then the brain and the voice, started only now
    end
```

What that changes, stage by stage:

| Stage | Local first | Measured |
|---|---|---|
| Waiting to be sure you're done | the local rules on every turn: 0.8 s of silence, up to 1.6 s when Smart Turn hears you mid-thought | on the development Mac ([who decides](#who-decides-that-youve-finished)): a whole sentence called over after 0.88 s against Flux's 1.05 s, but all 18 sentences with a 1.2 s pause in them cut off, against Flux's 1 |
| Vosk listening | every recording of 8 s or less, command or not | about 140 ms a take on the Pi, over 21 takes of a house recording session ([house commands](home.md#house-commands-on-the-pi)) |
| A house command | no speech to text, model or voice in the cloud: the home tool's call, then a line from disk, once the device has answered | not yet measured on the Pi |
| Anything else | the whole recording uploaded to Deepgram's endpoint for recordings (Nova-3) and transcribed, then the brain and the voice as in the table above, with nothing drafted during the wait; Deepgram gets 10 s, then OpenAI 15 s, with no retry | not yet measured on the Pi |

Each turn's timings show it once it's on: `end_of_speech` is the local wait, and `stt` is Vosk's listening plus, for
anything that isn't a command, the cloud's transcription. `tools/latency_bench.py` doesn't build the local-first
path (it makes the pipeline without the house), so it has no end-to-end number yet; that, and whether a command's
saved seconds are worth the slower and cut-off-prone turn for everything else, is to be measured on the household's
own recorded takes ([local first](home.md#local-first)).

### Answering a choice

An answer to a choice TARS just offered ("Which channel, 11 or 12?") comes fast, and its first sound is the easiest
to lose. So the next recording's speech to text is told what to expect: the choices, numbers also as words, go to
Deepgram as keyterms (`assistant.offered`, `stt.with_keyterms`; Flux and Nova-3). The brain is told that a short reply
there is the pick, first sound cut off or not ("well" is twelve), where a wrong pick is harmless; for a door or a
purchase it asks again. A reply to a question that comes out as no words at all gets "Sorry, I didn't catch that",
once.

Every request also leans towards the household's own words: "TARS", the names of the people with voiceprints, and the
house's devices as they're said ("AC", "TV", a device's label), after any choices just offered and within Flux's 100
(`stt.HouseholdWords`). Without them, "turn off the AC, please" could come out as a device the house doesn't have.

### The voice

A warm connection to Cartesia sends a sentence's first audio in about 0.2 s, and opening one takes about 0.6 s (0.8 s
to the first audio in all), so `tts.CartesiaSpeech`, like `tts.DeepgramSpeech`, keeps two open from the wake word.
Only a few sentences synthesize at once, within what each service allows: two on Cartesia's free plan, three on
Deepgram, whose Flux voices take five connections at a time on its EU servers. Playing a sentence takes longer than
making one, so the rest waiting their turn costs nothing, and a reply thrown away stops its sentences and frees their
connections. The speaker (`audio.Speaker`) skips any silence a voice starts a reply on (James starts within about 0.15
s of it; Zeus, the voice before it, after 0.2-0.5 s) and hands the mic back at the last sound, so a short "Yes?" frees
the mic 0.7 s after it starts, of which 0.1 s is a margin for the room's echo. Measured in the room on the
PowerConf, nothing of TARS reaches the mic once its last sound has played, and an answer to a question it asked
starts 0.25-0.35 s after that: a 0.3 s margin cut the start off "twelve" two times in four ("well", "hello?").

### The greeting and the open mic

With `[recorder] greet = "always"`, TARS says "Yes?" the moment the wake word passes its double-check, so
you always know it's listening. The double-check (21 ms on the development Mac) and speaker ID for the name (43 ms)
are all it waits for, and the line is made ahead. Each turn records how long after the wake word the greeting
started (`greet` in its timings).

With `[audio] echo_cancel`, the greeting is said with the mic open. WebRTC's echo canceller (`echo.py`, AEC3, through
LiveKit's SDK) is given everything the speaker plays and takes it back out of what the mic hears, so you can carry
straight on from "hey TARS" without your first words being lost. If a trace of the greeting gets through, its words
are taken off the start of what was heard (`echo.without_echo`); if that's all there was, TARS keeps listening. On
recorded speech through a simulated room, it removed about 30 dB once it had learned the room (a second or two), and
speech recognition heard nothing of TARS's own voice.

Both are off by default until measured in a real room (see [limitations](#limitations)): `greet = "pause"` says
"Yes?" only once nothing has followed the wake word for `greet_after_s` (0.8 s). If the canceller can't start or
fails, TARS carries on with the mic closed while it speaks; `--check` says so, and warns when the devices' delay is
more than the 0.5 s the canceller can take.

### When a service fails

The voice gives up after 4 s without audio instead of the client's 15 s, and TARS says so in its own voice, from
lines synthesized at startup ("I lost that one somewhere between here and the server. Ask me again."; plainer below
50% humor). If Deepgram fails, OpenAI transcribes the same recording, and every transcript after it in that
request, so a stream that's connected but stalled costs its wait once: 5 s for Nova's transcript, or 1 s for the last
words Flux never sent. A short line keeps a conversation waiting at most 3 s while it's made ("Yes?" the first time
with a new voice), and what TARS says on its own at most 10 s, after which it's tried again later.

Qwen runs on Cerebras, then OpenAI's Luna answers (`QuickChat` in `llm.py`). With Groq set up too, Groq is asked first:

- **A hedge, not a timeout.** If the service asked hasn't started answering within 0.5 s (`HEDGE_S`), the next one is
  asked too, and the first to say anything is kept. The others are closed before any of their tools run, so a reminder
  is never set twice.
- **A failed service is skipped** for the next two minutes, so an outage doesn't cost every turn its timeout. After
  "too many requests" it's skipped for as long as the service asks (`Retry-After`), or a minute if it doesn't say.
  With every service out, Luna answers.
- **An interrupted reply isn't a failure.** When you carry on talking and the draft is stopped, nothing is skipped
  and no other service is asked.
- **A reply that runs into Qwen's cap** (2,000 tokens on Cerebras) is carried on by Luna, told what was already said.
  With Groq set up, whose cap is 500, one that runs out there before anything was said or done is written on Cerebras.

A failed answer is kept in its conversation with where it failed (speech to text, the answer, or the voice) and why,
and Home shows it.

### Timings on every answer

Each of TARS's turns keeps the same stages as the log line (`timings` in the `turns` table, in seconds, with
`head_start`: how long before the turn was over the brain was asked, 0 when it was asked only after), which model
wrote it (`answered_by`: `quick` for Qwen, `look_up` when Qwen handed the turn over, `ponder` when it went to the
thinking model, `fallback` when Qwen couldn't answer on any service or ran into its cap, `openai` with no quick service
set up), and where Qwen's reply came from (`quick_service`, hand-offs included). Home shows the
time to first sound and the model under each answer; hovering shows each stage. For a week's numbers, by service:

```sql
SELECT answered_by, quick_service, count(*), avg(json_extract(timings, '$.total'))
FROM turns WHERE role = 'tars' GROUP BY answered_by, quick_service;
```

## How it's measured

```bash
uv run python tools/latency_bench.py
uv run python tools/latency_bench.py --set recorder.end_silence_s=0.6 --set stt.provider=deepgram
uv run python tools/latency_bench.py --set tts.provider=openai --set tts.model=gpt-4o-mini-tts
uv run python tools/turn_bench.py      # cut-offs: the local end of turn against Flux, on your own sentences
```

`tools/latency_bench.py` speaks 8 questions once (Deepgram's Aura voice, cached in `voice_data/bench/`), plays them
to the assistant at real-time pace over real room tone taken from your recordings, and measures from where the voice
ends in the audio to when the first reply sound would play (its speaker skips a voice's leading silence too). It uses
the real services, so a run costs a few cents, and the numbers move by a few tenths between runs with the network and
the model, so compare medians over several runs. `--set` overrides any `config.toml` setting for one run. Every turn
also prints its own stage timings in the assistant's log.

To compare two setups, each gets three clean runs on the same day, alternating between them, so the network and the
services' load are shared. A run counts only if none of its turns had a failure, a refusal, a fallback or a timeout.
The benchmark's 1.2-1.5 s comes from such a comparison of three voices on one day ([which voice?](#which-voice)). Each
headline is only comparable with the setups measured on its own day: on the day of the four-setup comparison
([where Qwen and Deepgram run](#where-should-qwen-and-deepgram-run)), the setup before it took 1.7-2.5 s against an
older headline of 1.1-1.6 s, and the setup it chose measured 1.3-1.4 s there but 1.3-1.5 s with Zeus a week later.

`tools/turn_bench.py` measures cut-offs: it plays the owner's 25 recorded sentences whole, and again with a pause
spliced in after an unfinished word ("and", "the", "to"...), 0.5, 0.8 or 1.2 s long.

## How it got here

From the first setup to the current one, each measured with `latency_bench.py`; medians from you stopping to TARS's
first sound.

| Step | Time | Why it helped |
|---|---|---|
| OpenAI throughout: the recording uploaded and transcribed after a 0.5 s silence | ~3.5 s | the starting point: nothing is transcribed until the recording is finished |
| Deepgram Nova-3 streamed, a local end of turn (Silero VAD and Smart Turn), Onyx's voice, Luna | 2.6-3.0 s | the words are transcribed while you talk, so the text is ready a moment after you stop |
| Flux decides the end of the turn | 2.0-2.6 s | Flux sends the words with its decision, so speech to text costs nothing after the wait |
| Deepgram's Aura-2 Zeus voice instead of Onyx | 2.1-2.5 s | first audio in about 0.4 s instead of 1.1 s; from this step on the total is counted to the first *audible* sound, which includes the silence Zeus starts on, so the total barely moves |
| Qwen on Cerebras answers first, Luna takes what needs the web | 1.8-2.0 s | the first sentence comes in about 0.3 s (Qwen without reasoning) instead of Luna's 0.7 s |
| The speaker skips the silence a voice starts on | 1.1-1.6 s | Zeus opens a reply with 0.2-0.5 s of silence, which no longer plays |
| Deepgram's EU servers for Flux and the voice | 1.6-2.6 s | the voice's first audio in 0.39 s instead of 0.58 s, and Flux's wait 0.12 s shorter; measured against 1.7-2.5 s for the step before on the same day ([how it's measured](#how-its-measured)) |
| Qwen on Groq first, Cerebras as a hedge | 1.3-1.4 s | Qwen's first sentence in 0.42 s instead of 0.70 s, and the runs barely moved |
| Cartesia's Sonic voice James instead of Zeus, without the speaker-box effect | 1.2-1.5 s | the voice's first audio in 0.27 s instead of 0.41 s; measured against 1.3-1.5 s for Zeus the same day ([which voice?](#which-voice)) |

## Design decisions

Each decision answers one question, and the main choices were measured against alternatives.

### Who decides that you've finished?

**Constraint:** a cut-off is the worst error a voice assistant makes, worse than a slow answer.

| Option | Evidence | Outcome |
|---|---|---|
| Silence alone, with webrtcvad and rules for its false alarms (tonal hums, lone noise blocks) | brittle: every rule fixed one case and broke another | replaced by Silero VAD |
| Silero VAD and Smart Turn, Smart Turn allowed to end the turn after 0.24 s when it says "finished" | 1.6 s total, but it cut sentences in half | Smart Turn may only extend the wait |
| Silero VAD and Smart Turn, Smart Turn only extending the wait | turn over 0.88 s after a whole sentence; cut off **18 of 18** sentences in a 1.2 s pause | kept as the fallback |
| Flux | turn over 1.05 s after a whole sentence (90% within 1.29 s); cut off 1 of 18 in a 1.2 s pause | **chosen** |

The cut-off test in full (`turn_bench.py`):

| | Silero VAD and Smart Turn | Flux |
|---|---|---|
| Turn over after a whole sentence | 0.88 s | 1.05 s median, 90% within 1.29 s |
| Cut-offs in a 0.5 / 0.8 / 1.2 s pause | 0 / 0 / **18 of 18** | 0 / 1 / 1 of 18 |

**Decision: Flux, with the local rules as the fallback.** Smart Turn, checked after 0.8 s of silence, scored 17 of
the 18 unfinished sentences as done, so it almost never extended the wait.
**Trade-off:** Flux is about 0.2 s slower to call a whole sentence finished, and the turn's audio goes to Deepgram
(it already did, for speech to text).

### Which model writes the first sentence?

**Constraint:** the quick model runs on every turn, so its first sentence is on the critical path, and its rate
limit has to cover a household's use.

First sentence with TARS's prompt, without reasoning or tools of its own, over 24 questions:

| Model | First sentence | Free-key limit |
|---|---|---|
| Qwen on Cerebras | 0.27 s (slowest 0.41 s) | 450 requests a minute |
| Qwen on Groq | 0.16 s | 8,000 tokens a minute (about 10 of these requests, without tools) |
| gpt-oss-20b on Groq | 0.35 s | 8,000 tokens a minute |
| gpt-oss-120b on Groq | 0.38 s | 8,000 tokens a minute |
| gpt-oss-120b on Cerebras | 0.27 s | 5 requests a minute |

**Decision: Qwen, with OpenAI's Luna (~0.7 s) behind it.** Qwen sounded the most like TARS; gpt-oss was correct but
plain. Where it runs is the next decision.
**Trade-off:** a second model in the loop, which must know what to hand over. In this test, with no tools of its own,
Qwen replied `<look-up>` for the web or the TARS page and the turn went to Luna. Asked 12 questions that need that
and 12 that don't, six times each, it handed off 70 of the 72 it should have and answered all 72 others itself. As
TARS is set up, Qwen has its own tools for reminders and sending (`quick_tools`) and runs at low reasoning, with first
words in about 0.4 s; [choosing the quick model](models.md) benchmarks those across models and reasoning efforts.

### Where should Qwen and Deepgram run?

**Constraint:** from Israel, every request crosses to the services' servers and back, on every turn. Groq serves Qwen
from Frankfurt and Cerebras from the US; Deepgram has US and EU servers (`deepgram_host`).

Four setups, three clean runs each, alternated on the same day ([method](#how-its-measured)); the stage columns are
medians over every turn of the three runs:

| Setup | Run medians, you stopping to first sound | Flux's wait | Qwen's first sentence | The voice's first audio |
|---|---|---|---|---|
| Qwen on Cerebras, Deepgram US (the setup before) | 1.67, 2.48, 2.35 s | 0.64 s | 0.61 s | 0.58 s |
| Qwen on Cerebras, Deepgram EU | 1.60, 2.62, 2.03 s | 0.52 s | 0.70 s | 0.39 s |
| Qwen on Groq, Deepgram US | 1.63, 1.59, 1.65 s | 0.64 s | 0.38 s | 0.57 s |
| **Qwen on Groq, Deepgram EU** | **1.32, 1.36, 1.41 s** | 0.52 s | 0.42 s | 0.39 s |

Deepgram's EU servers cut the voice's first audio by about 0.2 s, but with Qwen on Cerebras the runs still spread from
1.6 to 2.6 s. Groq cut Qwen's first sentence by about 0.25 s, and its runs held within 0.1 s of each other. Together
they took every run under 1.45 s. Groq answered every turn in these runs; the hedge never needed Cerebras.

**Decision: Qwen on Groq first, the same Qwen on Cerebras as a hedge and a fallback, and Deepgram's EU servers.**
Both services run the same weights, so whichever answers, it's the same model with the same prompt
([choosing the quick model](models.md#what-tars-uses-qwen-at-low-reasoning-on-cerebras)).
**Trade-off:** Groq's free key allows 8,000 tokens a minute, 1,000 of them written, plus a daily allowance; with
TARS's instructions and tools that is about two requests a minute, which a conversation can use up. When Groq says
"too many requests", Cerebras answers until Groq is ready again, so a busy minute costs about 0.2 s a turn rather than
the answer, and a slow start on Groq costs a second request on Cerebras.

**Decision since: Qwen on Cerebras alone.** On the Pi, from 17 October to 4 November 2026, Groq wrote 3 of 27 quick
replies and Cerebras 24; the logs show it returning nothing six times and running into its rate limit. A benchmark's
quick run hid what a free key does in use. Groq stays as an option (`[llm] groq_model`), off by default.

### Which voice?

**Constraint:** the voice's first audio is the last stage before TARS is heard, on every sentence, and a reply that
sometimes starts late is noticed more than one that is always a little slower.

First, each voice alone: the first *audible* sound of a sentence on a warm connection, from the development Mac, 8
sentences per voice (Zeus and Wes: 36 each, in alternating rounds), Deepgram on its EU servers:

| Option | First audible sound | Outcome |
|---|---|---|
| OpenAI's Onyx | 0.97-1.19 s | sounds best and takes delivery instructions; too slow |
| Onyx at 1.2x speed (`speed`, pitch kept) | about 20% more words a second | sounded bad |
| ElevenLabs Flash | 0.2-0.45 s | not chosen |
| Deepgram's Aura-2 Zeus, with the speaker-box effect | 0.29 s median, 90% within 0.33 s | the voice until October 2026; 2 of its 36 sentences, both one word ("Done.", "Canberra."), came back silent |
| Deepgram's Flux Cliff and Miles | first audio in 0.13 s, but some sentences start with up to 0.9 s (Cliff) or 3 s (Miles) of silence | not chosen |
| Deepgram's Flux Wes, Tanner, Donovan, Conor and Jack | 0.13-0.18 s median, 90% within 0.13-0.21 s | Wes compared below |
| Cartesia's Sonic-3.6, eight deep or deadpan voices | 0.20-0.26 s median, 90% within 0.22-0.33 s | James compared below |

Then the two picked by ear against Zeus, end to end, three clean runs each, alternated on the same day
([method](#how-its-measured)), Qwen on Groq; the stage columns are medians over every turn of the three runs, and a
late start is a sentence whose audio began with 0.3 s of silence or more:

| Voice | Run medians, you stopping to first sound | The voice's first audio | Late starts |
|---|---|---|---|
| Deepgram's Aura-2 Zeus, with the speaker-box effect (the voice before) | 1.26, 1.52, 1.31 s | 0.41 s (90% within 0.48 s) | none past its usual 0.2-0.5 s lead-in, which TARS skips |
| Deepgram's Flux Wes | 1.19, 1.14, 1.32 s | 0.27 s (90% within 0.32 s) | 2 of 64 sentences, none at a reply's start; the day before, 24 of 207 and 8 of 64 reply starts, up to 1.6 s late |
| **Cartesia's Sonic-3.6 James** | **1.20, 1.20, 1.48 s** | **0.27 s** (90% within 0.32 s) | **none in 75 sentences (101 over two days); the longest lead-in 0.16 s** |

Wes and James are equally fast, 0.14 s ahead of Zeus at the voice; the spread in the totals is the brain's (James's
1.48 s run had Qwen's slowest first sentences). The difference is that Flux voices sometimes send a second of silence
before the first word, more on some days and hours than others.

**Decision: Cartesia's James, without the speaker-box effect**, for being as fast as the fastest and steady. The
effect is still there (`[tts] effect = "tars"`). Without a Cartesia key, Deepgram's Wes speaks (`DEEPGRAM_VOICE`).
**Trade-off:** a fifth service and key. Cartesia's free plan makes two sentences at once and covers 20,000
characters a month (about 25 minutes of speech), which a household in daily use outgrows; its Pro plan, $5 a month,
covers 100,000 and three at once (October 2026). Onyx still sounds the best and takes delivery
instructions; TARS picks latency over voice, and Onyx stays a setting (`[tts] provider = "openai"`). A new voice is
worth measuring before it's used (`tools/latency_bench.py --set tts.cartesia_voice=...`).

### Can a reply start sooner?

| Option | Evidence | Outcome |
|---|---|---|
| Skip the silence a voice starts a reply on | 1.8-2.0 s → 1.1-1.6 s | kept |
| Speak the reply's first clause before its sentence ends | no measurable gain: most replies are one sentence | dropped |
| OpenAI's Realtime API (speech in, speech out) | reported around 1 s | not tried: it ties the brain to OpenAI's realtime models |

### What happens when the voice stalls?

A backup voice worked, but the voice changed mid-reply. **Decision:** a 4 s timeout and a spoken error line in
TARS's own voice ([when a service fails](#when-a-service-fails)). **Trade-off:** that turn is lost, and TARS says so.

## Limitations

- **The benchmark is the development Mac's**; the numbers move by a few tenths between runs, and the four-setup
  comparison ran while the Mac was also training models. [In use on the Pi](#in-use-on-the-pi) is a first week of
  mostly testing, 21 requests.
- **Spliced pauses aren't real hesitations** (no "um", no stretched last word), which may flatter Flux in the
  cut-off test.
- **Starting early costs brain calls.** Flux's early "maybe done", where a draft starts, came 0.65 s after the end of
  a sentence and was taken back in 20 of the 54 paused ones: about one extra brain call in three.
- **Web turns are slower**: Qwen's hand-off, then a web search. [Choosing the quick model](models.md#web-questions)
  follows one through.
- **The open-mic greeting is unmeasured in a real room.** Its numbers come from a simulated room, and when you talk
  over TARS, some of the overlapping words can be lost, as with any echo canceller. Measure it with
  `uv run python tools/echo_bench.py` (`--talk` to talk over it) before turning `echo_cancel` and `greet = "always"`
  on.
- **Local first is unmeasured end to end.** Only Vosk's own time is measured on the Pi; the end of turn, the
  recording's upload and a command's whole turn there aren't, and `latency_bench.py` can't run that path yet
  ([local first](#local-first)).

## Settings

| Setting | In `config.toml` | What it does |
|---|---|---|
| `[stt] provider` | `"flux"` | `flux`: Deepgram's Flux transcribes while you talk and decides when you're done. `deepgram`: Nova-3 transcribes while you talk, and the local rules below decide. `openai`: the finished recording is sent after the local rules decide (slowest, one key fewer) |
| `[llm] groq_model` | `""` | the quick brain on Groq, asked first with Cerebras as its hedge, when set and with a `GROQ_API_KEY` |
| `[llm] cerebras_model` | `"qwen-3.8-27b"` | the quick brain, on Cerebras; empty, or no `CEREBRAS_API_KEY`: not used. Neither: OpenAI's `model` answers everything (~0.3 s slower) |
| `[stt] deepgram_host`, `[tts] deepgram_host` | `"api.deepgram.com"` | Deepgram's servers: the US's, or `api.eu.deepgram.com` for the EU (from Israel, the EU's gave the voice's first audio ~0.2 s sooner) |
| `[tts] provider`, `model`, `cartesia_voice` | `"cartesia"`, `"sonic-3.6"`, James's id | the voice; `deepgram` with a Flux or Aura-2 voice as the model; `openai` with `gpt-4o-mini-tts` takes delivery instructions but starts ~0.8 s later |
| `[tts] effect` | `""` | `"tars"`: a speaker in a metal box, applied as the voice streams |
| `[recorder] end_silence_s` | `0.8` | without Flux: silence that ends your turn |
| `[recorder] max_pause_s` | `1.6` | without Flux: how long a pause may be when you sounded mid-thought |
| `[recorder] end_of_turn` | `"smart"` | without Flux: `silence` turns Smart Turn off |
| `[recorder] greet` | `"pause"` | when to say "Yes?" after the wake word: `always` at once, `pause` only after `greet_after_s` of nothing, `never` |
| `[recorder] greet_after_s` | `0.8` | the pause after the name that gets "Yes?": on 88 wakes, a request said in one breath started within 0.69 s of it; the silence is counted from the wake's own audio, so it runs while the wake is checked |
| `[audio] echo_cancel` | `false` | take TARS's own sound out of what the mic hears, so the mic stays open while it greets you; off until checked in the room with `tools/echo_bench.py` |
| `[recorder] answer_early_s` | `0.25` | without Flux: when the answer starts being prepared; `0` waits for the end. Not used with `[home] local_first` |
| `[home] local_first` | `false` | with `commands_on_pi`: the recording stays on the Pi until the turn is over and Vosk has found it isn't a house command; anything else is then sent whole, with no streaming and no draft ([local first](#local-first)) |
| `[recorder] vad_threshold` | `0.5` | how sure the speech detector must be |
| `[llm] humor` | `75` | the persona's humor setting, and which error lines TARS uses |

## Next steps

Measure the echo canceller in the room, then keep the mic open while TARS answers too, so "hey TARS" can interrupt
a reply ([what's next](roadmap.md#3-tars-stop-interrupting-a-reply)).
