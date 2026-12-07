# Hearing "hey TARS"

"Hey TARS" is short and rhymes with everyday phrases ("hey cars", "hey stars", "hey guitars"), it has to be heard
locally on a Raspberry Pi on every 80 ms of audio, and it must not wake on the TV. TARS answers it with two stages: a
lenient microWakeWord streaming model, then a Vosk double-check with a small learned layer that turns down the
lookalikes. Both were trained without any household recordings, on synthetic speech from more than 2,000 voices, 342
real speakers reached through voice conversion and real lookalike words cut from audiobooks, and evaluated end to
end on voices and recordings they never trained on, in 8 listening conditions. The shipped pair answers 99% of
held-out synthetic voices in quiet and 93% of the owner's takes in quiet (a voice it never heard), lets 0–14% of
lookalikes through, and gave no false answer in an hour of TV or an hour of audiobooks
([results](#the-shipped-generic-pair)). The pair before it answered 73% of 486 cloned real speakers across all 8
conditions; those weren't on disk to measure the shipped pair on.

This page covers the problem, the design, how the models were built and measured, the results, the design decisions
and their evidence, the limitations, and the interrupt phrase "TARS stop" under development. The commands are in
[`training/`](../training/README.md).

## The problem

- **The phrase invites mistakes.** "Hey TARS" is two short syllables, and many common phrases differ by one sound. The
  owner says it with a soft *t*, which a recognizer often hears as "hey darts".
- **It runs all the time, on the Pi.** Every 80 ms block of audio goes through the detector, so it must cost almost
  nothing, and nothing leaves the house to decide whether TARS was called.
- **Two errors matter.** Not answering when called, and answering the TV or a conversation. Both are measured below.
- **It must work for a household it has never heard.** The committed models are what a new household starts with,
  so they can't be trained on that household's voices. They improve later from its real use
  ([self-learning](self-learning.md)).

## Design: two stages

```mermaid
flowchart LR
    mic[Mic, 80 ms blocks] --> s1["Stage 1: wake model<br/>microWakeWord, always on"]
    s1 -- "score ≥ 0.2" --> win["Last 3 s of audio"]
    s1 -- "0.12 ≤ score < 0.2, then quiet" --> near["Logged as a near-miss"]
    win --> s2["Stage 2: the double-check<br/>Vosk + a learned layer"]
    s2 -- "hey TARS" --> answer["Answer: listen"]
    s2 -- "'hey' + an unlikely word<br/>(hey cars, hey Mars…),<br/>or the name alone" --> ask["Ignore, or with ask on:<br/>'Did you call me?'"]
    s2 -- "something else" --> ignore["Ignore, keep listening"]
```

**Stage 1** is a [microWakeWord](https://github.com/kahrendt/microWakeWord) streaming model
(`models/generic/hey_tars.tflite`, 69 KB). It sees every 80 ms block and costs almost nothing, so it can be lenient:
the threshold is 0.2, low on purpose, because stage 2 filters what gets through. A score that comes close (60% of
the threshold) and then falls away is logged as a near-miss, which is often a real "hey TARS" said too softly.
One with under 150 ms of sound in it stays in the log and out of Review, since there's nothing to hear: a speakerphone
cuts a quiet room to pure zeros, and the shortest real "hey TARS" has about 490 ms.

**Stage 2** runs only when stage 1 fires. [Vosk](https://alphacephei.com/vosk/) (small English model, 0.15) listens
to the last 3 seconds with a grammar limited to "hey tars", "hey darts" (the soft *t*), 19 lookalikes ("hey cars",
"hey stars", "hey guitars", a bare "hey"…) and `[unk]`. A small logistic regression
(`models/generic/hey_tars_check.json`, 21 weights) turns how Vosk ranked those phrases into one confidence. Then:

- **answer** when it's confident the phrase was "hey TARS";
- **ask** "Did you call me?" when it heard "hey" plus a word nobody says to a speaker ("hey cars"), so a mumbled
  "hey TARS" still gets a chance (a "no", or silence, is logged as not for TARS), and when it heard the name alone,
  its "hey" lost or never said. Only with `[wake] ask = true`: it's off by default, because in three weeks in a
  living room with a TV, 3 of 33 close calls were someone calling TARS, and the other 30 were the TV (the same ads
  more than once) or people talking to each other. Neither stage's score, nor whether other speech was under the
  name, told the three apart. Off, a close call is ignored like any other lookalike, and whoever meant it says
  "hey TARS" again;
- **ignore** anything else, including plausible phrases like "hey there" or "hey Jarvis".

**Said in one breath.** Stage 1 fires a little after the name ends, so in "hey TARS, what's new" said without a pause,
the start of "what's" is already in the window by then, read off the mic with the name. On an answer, a second Vosk pass
with word times finds where the name ends (the name right after the last "hey"; if something else is there, it may be
the request, so nothing is taken), and the request is recorded from there if speech runs on from it without a break;
after a pause, or a "Yes?" said with the mic closed, it starts where the mic hears it, as before. The pass is its
own because asking the check for word times changes its alternatives, and so its confidence: on 17 of the household's
wake windows, a "bar" rose from 0.23 to 0.42, past the 0.3 threshold. It takes about 0.25 s on a Pi 4 and runs while
TARS gets on with the wake; the mic keeps what's said meanwhile. On the household's two clipped "hey TARS, what's new"
windows, the request went from "the new" to "what's new" and "that's new".

Code: `wake.py` (stage 1), `verify.py` (stage 2, the answer/ask/ignore decision, and where the name ends),
`recorder.py` (starting from what followed it). Settings: `[wake]` in `config.toml`.

### Two setups

| | Generic (default, committed) | Personal (local only) |
|---|---|---|
| Stage 1 | `models/generic/hey_tars.tflite`: synthetic voices and real lookalike words, never a household member | adds half of the owner's recordings |
| Stage 2 layer | synthetic, converted and accented voices | adds the owner's training half |
| Check window | 3.0 s | 2.5 s |
| Where | the repo; self-learning TARS starts from it | `models/personal/`, gitignored |

The generic setup is the default because self-learning TARS starts from it: it has to work acceptably for a
household it has never heard, then improve from that household's real use. The personal setup shows how far one
person's recordings take it.

## How the models were built

Training needs about 130 GB of audio, its own Python environments and a day or two of CPU, so it runs on a bigger
machine than the Pi. The pipeline has five parts: speech to learn from, background sound, the stage 1 recipe, the
stage 2 layer, and an evaluation that every candidate pair goes through before it's used.
[`training/README.md`](../training/README.md) has the run order, commands and times.

### Data strategy

No household recordings exist when TARS is first installed, and the generic setup must never use one. So the
training speech is synthetic, made in bulk from many text-to-speech engines and voices, and widened toward real
people in two ways: voice conversion into real speakers, and real lookalike words cut from audiobooks. Variety is the
point: many speakers, deliveries, pitches and speeds for "hey TARS", and the same for the lookalikes it must turn
down.

| Source | What | Used for |
|---|---|---|
| Piper, LibriTTS-R voices | 50k "hey TARS" and 50k lookalike clips, ~900 speakers | stage 1 |
| Piper, ~1,100 other voices | VCTK, L2-ARCTIC (accented English), ARCTIC, ARU, SEMAINE, LibriTTS-high and single voices | both |
| Kokoro | 28 voices and blends of pairs | both |
| OpenAI TTS | 8 voices, each in 164 deliveries (speaking styles, spellings, moods, pace, distance) plus 38 lookalikes; 3 more voices held out for testing | both |
| Pitch and tempo variants | ±4 semitones, 0.8–1.25× speed over the synthetic clips | stage 1 |
| Accented Piper voices | 92 non-English voices in 45 languages, with native spellings ("хэй тарс") | stage 2 |
| Voice conversion | the synthetic clips turned into real people's voices with kNN-VC: 342 speakers, 249 from LibriSpeech and 93 from VCTK (many English accents) with usable conversions | stage 2 |
| Real lookalikes | real people saying "stars", "cars", "guards"… cut from LibriSpeech train-clean-100 with a forced aligner (MMS) | both |
| microWakeWord negatives | the standard negative sets (speech, music, noise) | stage 1 |
| Cloned Common Voice speakers | 486 real speakers, cloned zero-shot (see [the evaluation](#how-it-was-measured)) | evaluation; stage 1 of the [large pair](#a-larger-stage-1-as-an-option) |

"TARS" is spelled `tarss` for espeak-based voices so it's said with an S, the way the household says it. Which
source goes into which stage was decided by measurement; see [what stage 1 learns from](#what-stage-1-learns-from)
and [what the double-check needs](#what-the-double-check-needs).

### Background sound and rooms

Training mixes clips into MUSAN music, speech and noise, synthesized babble and TV-in-a-room, AudioSet, FMA, and
simulated and real room responses (RIRS_NOISES, MIT). The test noise is a separate set no model trains on
([below](#how-it-was-measured)).

### Stage 1: the wake model

microWakeWord's mixednet, small enough for an ESP32 (69 KB; the 8-bit file scores the same). The base recipe: 20k
steps, learning rate 0.001, SpecAugment, batch 128, 1.5 s clips, and augmentation with background sound from −5 to
15 dB and room echo, on all the synthetic clips plus the real lookalikes at double weight. Features are stored as
uint16, which is lossless (the microfrontend's outputs are integers times 0.0390625).

The shipped generic model adds three things to it, each kept because it did better on real TV recordings that never
trained anything ([the shipped generic pair](#the-shipped-generic-pair); the steps are
[`training/stage1/recipe.sh`](../training/README.md#run-order)):

- **Harder negatives**, weighted 40 against the positives: cuts of real read speech, and a first model's own false
  wakes on the training audio (hard-negative mining).
- **Snapshot averaging.** microWakeWord keeps the checkpoint its own validation likes best, and on real recordings
  that choice varies widely: retrains of one recipe caught anywhere from 59% to 93% of the owner's takes over a TV.
  Saving the weights every 2,000 steps and averaging the last five (stochastic weight averaging) gives a model that
  lands in a narrow band instead.
- **Distillation from a committee.** Four averaged models (one trained with loud talk and TV at −10 to 10 dB) teach
  a fifth: each training batch's targets are half the labels and half the four's averaged scores. The student is
  trained with the loud backgrounds too, and averaged the same way. A committee of models beats any one of them, and
  the student keeps most of that in one small model.

The recipe was arrived at by training variants and scoring each on held-out data. Left out on the evidence: a longer
two-phase schedule, twice the steps, filtered positives, accented voices and voice conversions
([design decisions](#design-decisions)), and in the latest round made-up microphones, cut endings, TV and real
conversation as negatives (too timid: the conversation runs caught under half of what the others did), real
conversation right before the phrase, and distillation from a large model (no better than its weak teacher).

### Stage 2: the learned layer

For each clip, the features are how Vosk ranks each phrase in its grammar relative to its top guess. A logistic
regression learns "is it hey TARS?" from Kokoro, Piper-voice and OpenAI clips, the LibriSpeech and VCTK voice
conversions, the accented Piper clips and the real lookalikes, sampled down to 6,000 wake phrases and 7,000
lookalikes, each put through one random training condition (noise, room). It uses the assistant's own feature code
(`verify.TunedCheck`), so training and runtime can't drift apart. The generic layer uses no household recordings;
the personal one adds the owner's training half. The shipped generic layer (`train_check.py generic --hard`) adds
6,000 wake phrases and lookalikes with TV or babble at 0 and −5 dB, and 3,000 three-second stretches of TV, babble
and real conversation (People's Speech) with no wake phrase: the old layer had never heard a voice under a TV, and
turned down most of what the new stage 1 caught there. It was trained at a bar of 0.35, chosen on the PowerConf's
real TV recordings; at it, the layer lets fewer held-out lookalikes through than the old one did at 0.3 (4% against
8%). It ships at 0.5: a full day of TV in a living room let through TV lines the layer scored 0.35 to 0.46 ("hey
bars", "hey bar", "car"), while real wakes said over a TV that it passes score 0.87 and up, but for one in thirty.
Replayed through the live chain, 0.5 answers 19 of 30 real takes over a TV against 20, and removes three of the
five TV lines it answered. A household layer keeps the shipped bar.
Stage 2 is deterministic: rerunning it on the same data, in the
environment `training/setup/eval_env.sh` pins, gives the same layer.

### How it was measured

Candidates are tested the way the assistant runs: audio streams through stage 1 in 80 ms blocks, each test clip
gets 2 s of faint noise before and after (as in a live stream; stage 1 needs context), and a clip counts as answered
only when stage 1 fires and stage 2 says yes. Each clip is played in 8 conditions: quiet; TV
at 5, 10 and 15 dB; babble at 5, 10 and 15 dB; and TV at 10 dB across a real recorded room. The noise and rooms are
test-only (LibriSpeech test-clean babble, FMA, ESC-50, real room recordings, an hour of TV). Test audio never
overlaps training audio.

Each test set answers a different question, and a candidate is judged on all of them:

| Test set | Question it answers | Contents | Scored |
|---|---|---|---|
| Held-out synthetic voices | Regression: does a change still work on the kind of voice it was trained on? | 3 of the 11 OpenAI voices (coral, sage, verse), 90 wake phrases and 42 lookalikes | end to end |
| Speaker panel | Does stage 1 generalize to many real speakers? | 342 LibriSpeech and VCTK speakers, voice-converted with kNN-VC to say "hey TARS" and lookalikes | stage 1 alone: the learned layer trains on those same converted voices |
| Cloned Common Voice speakers | Does the pair generalize to real speakers and accents it never heard? | 486 speakers from the Irish, Scottish, Malaysian and US South English subsets; one wake phrase and one lookalike per speaker | end to end, only for candidates that never trained on them |
| The owner's recordings | Does it work for a real voice, in a real room, on a real mic? | 5 variations (normal, far, quick, quiet, TV on) × 6 takes, plus 42 lookalikes | end to end |
| False answers | Does it stay quiet when nobody calls it? | an hour of TV and an hour of audiobooks, through both stages; any answer counts | end to end |

The held-out synthetic voices measure regressions, not real people: they're the same engine as part of the training
data. The owner's takes 0–2 of each variation may train the personal setup; takes 3–5 never do. The generic setup
never trains on any, so its test uses all 30.

The cloned speakers come from [Mozilla Common Voice](https://commonvoice.mozilla.org/) (CC0), downloaded through the
Mozilla Data Collective. For each speaker, a 5–12 s reference of their own speech lets Chatterbox Turbo (MIT) clone
the voice zero-shot and say six "hey TARS" variants (spelling and punctuation vary the delivery) and six lookalikes
("hey stars", "hey cars", "hey Tara", "hey bars", "hey guards", "hey tarot"): 2,916 wake phrases and 2,916
lookalikes from the four subsets, a few hours on a Colab T4 GPU. The raw clips are used for testing, unfiltered.
Chatterbox's Perth watermark is kept, and the dataset terms forbid trying to identify speakers or rehosting the
audio, so the clips are never redistributed.

Benchmarks: `tools/wakeword_bench.py` (stage 1 alone), `tools/verifier_bench.py` (stage 2 alone),
`training/eval/pipeline.py` (both, end to end, on any of the sets) and `training/eval/candidates.py` (several stage-1
candidates on the speaker panel, ranked at equal strictness).

### Comparing and selecting candidates

Stage 1 training is non-deterministic: microWakeWord's augmentation is unseeded, and candidates trained on the same
data and recipe differ substantially. Across 30 retrains, both stages together answered between 19% and 73% of the
owner's training-half takes, averaged over the 8 conditions (the shipped pair: 64%). On the speaker panel, the best
stage 1 answered at least 80% of the wake phrases of 68% of its speakers, against 61% for the shipped one, at the
same strictness. That batch measured the spread rather than producing a release: its training data included voices
without a licence for redistributing a model trained on them, so none of its candidates could ship.

So the pipeline treats training as candidate generation, not as producing the model. Candidates are trained, each
is scored end to end on the held-out sets above, and one is installed only if it beats the pair in use. A
difference from a single run that is smaller than this spread is not treated as evidence; a recipe question is
settled with several candidates per option. For example, training stage 1 with the cloned voices (five candidates
with them, five without, same recipe) made no measurable difference, so they are used only as an evaluation set. That
experiment used an opt-in data source that wasn't kept, so it can't be rerun from the repo.

### Closing the loop: the household retrain

Once TARS runs in a home, every wake and near-miss is saved with its audio and labeled, mostly automatically
([self-learning](self-learning.md)). `training.household` copies those labeled wakes to a bigger machine, holds every
fifth out for testing, and trains one new candidate pair: the generic recipe plus the household's clips. It then
tests that candidate and the pair in use side by side on the household's held-out wakes, the held-out voices and
lookalikes in the 8 conditions, and false answers per hour on TV and audiobooks. It installs the candidate only if
it answers more of the household's real wakes (or lets fewer through that weren't for TARS) and is no worse on
anything else. Each run trains one candidate; running it again gives another, compared the same way
([commands](../training/README.md#training-a-households-own-models)).

## Results

The shipped pairs, measured as [above](#how-it-was-measured).

**Generic setup** (trained on no household voices)

| Test | Answered |
|---|---|
| Held-out synthetic voices, quiet | 99% |
| Same voices, TV or babble at 10–15 dB | 94–97% |
| Same voices, TV or babble at 5 dB | 80–90% |
| Same voices, across the room with the TV on | 82% |
| Lookalikes let through: held-out voices | 0–14% (7% on average, as before) |
| False answers in an hour of TV | 0 |
| False answers in an hour of audiobooks | 0 |

The previous pair, on the same tests: 97% quiet, 90–96% at 10–15 dB, 78–86% at 5 dB, 79% across the room, one false
answer in the TV hour. The cloned Common Voice speakers (73% and 1.6% lookalikes for the previous pair) weren't on
disk to repeat.

### The shipped generic pair

Measured on real recordings no model trained on: an hour of the living-room TV recorded on an iPhone and on TARS's
speakerphone, and the owner's clear takes laid over it with the voice 10, 5, 0 and −5 dB above the TV. The
speakerphone half chose between candidates; the iPhone half, below, only grades. Each stage 1 at its own threshold
for the same false wakes on the lab TV and audiobook hours, so the real recordings choose nothing.

| | Previous pair (threshold 0.2) | Shipped pair (0.47) |
|---|---|---|
| Stage 1 catches, voice +10 / +5 / 0 / −5 dB over the TV | 80 / 64 / 46 / 14% (at its fair threshold) | 93 / 81 / 63 / 28% |
| Answered by the whole chain, same takes | 68 / 41 / 16 / 9% | 71 / 44 / 20 / 12% |
| Stage 1 wakes an hour on real TV, iPhone / speakerphone | 21 / 65 | 8 / 5 |
| False answers on real TV | 0 / 1 an hour | 0 / 0 |

The new stage 1 is much better under a TV and wakes far less on it: on the speakerphone the double-check runs 5 times
an hour instead of 65, and there's that much less to review. The chain's answers rise less than stage 1's catches:
with the voice at or under the TV, Vosk mostly can't make out the phrase, and that's now the limit (see
[limitations](#limitations)).

### The open stage 1 (optional)

`models/generic/hey_tars.onnx` is a second generic stage 1, for a Pi: four small heads on openWakeWord's
pretrained speech embedding, averaged into one openWakeWord model ([training/open](../training/open/recipe.sh)). The
heads are a plain one and a conv-attention one, each trained once on the usual mixes and once with extra takes and
lookalikes at +5 to −10 dB. Each pair erred in different places and the average beat every one of them. Like the
microWakeWord model, it was trained on generic data only. It runs as `model = "models/generic/hey_tars.onnx"`,
`threshold = 0.59`, `sure = 0.88`.

| Same tests as above | microWakeWord (shipped) | Open, four heads |
|---|---|---|
| Stage 1 catches on the iPhone mixes, +10 / +5 / 0 / −5 dB | 93 / 81 / 63 / 28% | 100 / 90 / 65 / 37% |
| Stage 1 wakes an hour on real TV, iPhone / speakerphone | 8 / 5 | 11 / 9 |
| The owner's 34 requests over his TV on the speakerphone: stage 1 woke | 17 | 30 |
| Same 34, answered by the whole chain | 9 | 14 (20 with `sure`) |
| False answers: real TV hours, lab hours, 354 kept clips, 16 lookalike takes | 0 | 0 |
| Cost on a Raspberry Pi 4 | under 1% of a core | 24 ms per 80 ms block, 30% of one core |

Against 15 public "hey TARS" openWakeWord models, each at its own threshold for 10 false wakes an hour and ours made as
strict as it on every false-wake measure, the open stage 1 does as well or better on every other measure against
eight of them. The other seven each keep a lead on one to five measures: the small "people talking" and "far" sets of
the wake tests (8 and 12 takes), and for four of them the voice at or under the TV, by 1–4 points. The embedding is
the cost: the heads add about 1 ms.

**Personal setup**, the owner's 15 held-out takes, 2.5 s window

| Condition | Answered |
|---|---|
| Quiet | 93% |
| TV at 10–15 dB | 93% |
| Babble at 15 dB | 87% |
| Across the room with the TV on | 73% |
| TV at 5 dB | 67% |
| Babble at 5–10 dB | 47% |
| The owner's own lookalikes let through | 7% |
| False answers per hour (TV, audiobooks) | 0 |

**Cost** on the development Mac (Apple Silicon): stage 1 takes 0.09 ms per 80 ms block; the check takes about 21 ms
and only runs on a wake. Even a few times slower on a Raspberry Pi, that's comfortable.

## Design decisions

Each decision below names the constraint it answered, the options that were evaluated, the evidence, and the
trade-off accepted. Most options were trained or built and scored on held-out data. Two weren't scored that way:
open transcription in the double-check was ruled out from what it wrote, and voice conversion in stage 1 gave mixed
results rather than one number.

### How lenient stage 1 is

**Constraint:** most of the owner's missed takes were stage 1 never firing, but every wake the check turns down still
lands in Review.

A fresh wake model scored about 0.16 on silence, so a low threshold woke on its own resets. `reset()` now primes it
with a moment of faint noise, which made lower thresholds usable:

| Threshold | The owner, all 8 conditions | False answers per hour (TV, audiobooks) | Wakes per hour of TV for Review | Decision |
|---|---|---|---|---|
| 0.5 | 52% | 1, 0 | 6 | the old setting |
| **0.2** | **60%** | **1, 0** | **30** | **used** |
| 0.1 | 63% | 1, 0 | 56 | not used: twice the Review load for 3 points |

### Why two stages

**Constraint:** a detector that runs on every 80 ms block must be tiny, and a tiny model can't reliably tell "hey
TARS" from "hey cars"; and answering the TV has to stay rare.

| Option | Evidence | Decision |
|---|---|---|
| A lenient detector, then a check on each wake | stage 1 alone fires about 30 times an hour on TV and 14 on audiobooks; with the check, 1 and 0 | used |

A single detector made strict on its own wasn't trained as an option. Getting stage 1 alone from 6 fires an hour to
1 would take a much stricter detector, and the one attempt to make stage 1 stricter, training it only on positives
Vosk hears clearly, cost the owner's quiet takes 93% → 77% ([what stage 1 learns from](#what-stage-1-learns-from)).
That suggests, without proving it, that one strict detector would miss more real wakes than the pair.

**Trade-off:** a check of about 21 ms after each wake, and a second model to train and keep in step with the first.
In return, stage 1 can be tuned for recall (threshold 0.2) and stage 2 for precision.

### Choosing the detector

**Constraint:** streaming, small enough for the Pi, and good on a voice it never trained on.

| Option | Evidence | Decision |
|---|---|---|
| openWakeWord, custom "hey TARS" model (50k clips) | 27% of the owner's takes | not used |
| microWakeWord | the shipped pair answers 93% of the owner's takes in quiet; 69 KB, 0.09 ms per block | used |

**Trade-off:** microWakeWord's training needs its own environment and 20 GB of negative sets, and its augmentation
is unseeded, so runs differ; the [candidate selection](#comparing-and-selecting-candidates) absorbs that.

### What stage 1 learns from

**Constraint:** stage 1 must stay lenient and generalize to unheard voices; its mistakes are cheap because stage 2
follows. So it is given variety, even at the cost of label noise.

| Option | Evidence | Decision |
|---|---|---|
| Only positives Vosk hears as "hey TARS" (`data/clean.py`) | owner in quiet 93% → 77%: stage 1 learned one crisp "TARS" | not for stage 1; the filtered lists feed voice conversion |
| Accented Piper voices | other voices in quiet 96% → 72% | stage 2 only, where they help a little |
| Voice conversions into real speakers | mixed results | stage 2 only |
| Pitch and tempo variants | Vosk hears 72% of them as something else ("hey cars", "haters") | stage 1 only |
| Cloned Common Voice speakers | 5 candidates with, 5 without, same recipe: no measurable difference | not in the generic model |
| A longer schedule: 60k steps, a second phase with negative weight 50 | worse everywhere (owner 80%) | 20k steps; its augmentation is kept |
| Twice the training steps | overfit to the owner's voice | 20k steps |

**Trade-off:** stage 1 lets through more lookalikes than a strict model would, by design; stage 2 turns them down.
The cloned voices add nothing to training, so they serve where they add the most: as speakers no candidate has
heard.

### A larger stage 1, as an option

Larger wake models were trained with the cloned Common Voice speakers added: twice and four times as wide, and eight
times wider or deeper, eight runs in all. Scored on the speaker panel at the shipped pair's strictness (speakers
answered at least 80% of the time; the shipped model: 61%), only one beat it, a four-times-wide run at 69% (372 KB,
about 40% more time per block); the other two runs of that size scored 64% and 17%, so size alone doesn't guarantee
it. That model answers more of the owner's takes in loud noise (all 8 conditions 60% → 67%) but lets more lookalikes
through (others 4% → 10%), so it's a second pair rather than the default: `voice-assistant --install-models
models/generic-large` puts it in use, and the Models page switches back. It's rebuilt with `stage1.train generic
--large --cloned` ([commands](../training/README.md)).

### What the double-check needs

**Constraint:** decide "hey TARS" or not from 3 s of audio, on the Pi, in tens of milliseconds, including for a soft
*t*. Stage 2 needs clean labels, so it learns from the accented and converted voices that stage 1 doesn't use, and
not from the pitch and tempo variants.

| Option | Evidence | Decision |
|---|---|---|
| Open transcription (Whisper, Parakeet, Moonshine) | "TARS" came out as "Hate Dars", "Taurus" | not used |
| Forced-choice scoring with those recognizers | 70–77% | not used |
| A keyword spotter (sherpa-onnx) | 27–43% | not used |
| Vosk with a grammar of the phrase and its lookalikes, plus a learned layer | the [results](#results) above | used |
| Adding Moonshine-tiny forced-choice features to the layer | babble at 5 dB 33% → 60%, but 550 MB more of PyTorch and ~55 ms per check | not used |

**Trade-off:** a closed grammar can only say which listed phrase it heard, which is exactly the question; the
Moonshine features would help in loud babble, but at a size and per-check time judged too high for the Pi.

**Check window.** The generic stage 1 can fire up to a second after the phrase ends, so a 2 s window often cut off the
"hey": with a generic stage 1 that was also trained on voice conversions, other voices were answered 81% of the time at
2 s and 94% at 3 s. The generic setup uses 3 s and the personal one 2.5 s. Waiting 240 ms after a wake before running
the check did slightly worse, so the check runs at once.

**A very sure wake the check can't make out.** With the voice at or under the TV, the recognizer often makes out no
words at all (only its catch-all for unclear speech) even when the wake model is very sure. `[wake] sure` lets such a
wake stand when the model scored at least that high; any words the recognizer does hear, a lookalike or other speech,
still decide, so "hey cars" is turned down as before. A model is surest about 0.3 s after it first fires, as the rest
of the name comes in, so with `sure` on, TARS listens 4 more blocks (320 ms) and judges the wake on the highest score.
Most wakes don't need all of it: halfway (160 ms), a clear "TARS" is whole, so the check runs then, and a check at
least 0.8 sure of the name answers at once. Anything less (a slow "TARS" heard as "hey tar", or a pass the check is
less sure of) hears the 320 ms out and is checked again, exactly as before. On the 231 wakes kept on the Pi since the
open stage 1 went live, it answers the same ones the full listen-on does: 29 of the 36 answered got through halfway, at
0.93-0.96; the two it would have let through that the full check turns down scored 0.45-0.49 there. After a wake,
the model is reset so the same name doesn't fire twice; openWakeWord's reset takes about 0.6 s on a Pi 4, so a wake
TARS answers is reset when it next listens for its name, and only a wake turned down is reset on the spot.
Measured on the owner's 34 takes over his TV with an openWakeWord-embedding stage 1 of ours, streamed as it runs live:
answered 14 → 20 at `sure = 0.88`, with no false answers on two real TV hours, the lab's TV and audiobook hours, 354
kept clips of other sounds and 16 lookalike takes (the highest no-wake score with nothing made out was 0.82). The
value belongs to one model, so it is off (0) by default and household-trained models never use it. Live, on a
living room's speakerphone over two weeks, it was the wrong trade: the five wakes it let through were all the TV or
nothing at all, and none was a person calling. The lab's takes were said into a quiet mic with the TV beside it; live,
the TV's own "hey TARS"-ish lines are what the model is surest of when the recognizer hears nothing. Nor does a body's wake
(the Atom's): its score is its own model's, on a scale of its own, so the check's words decide it alone.

## A second chance over the TV (experimental)

With the voice at or under a TV's level, the double-check can't make out the phrase: the recognizer hears the TV's
words as much as the speaker's. Generic noise suppression doesn't help (RNNoise in front of the check cut answers
from 71% to 27%: TV speech is speech, so it goes with the voice). What does is target speaker extraction: given a
few seconds of one person's voice, a model keeps that voice and drops the rest.

`[extract]` (off by default) uses it as a second chance, never a filter. The double-check hears the raw audio first,
so a guest is judged as always. Only when it turns a wake down that was said over other speech (speech in the
window before the name, at a level near the name's) is each enrolled person's voice taken out of the same window
and checked again. The extraction runs on a server (`tools/extract_server.py`, WeSep's pretrained BSRNN + ECAPA):
0.2 s a wake on an Apple M-series GPU, 23 s on a Pi 4, so not on the Pi. The reference is a few of the person's
ordinary requests (`voice_data/enroll/<name>/`).

Measured offline on the owner's takes over a real TV hour (iPhone), with the reference made of five of his requests
TARS heard on other days:

| Voice over the TV | +10 dB | +5 dB | 0 dB | −5 dB |
|---|---|---|---|---|
| Answered, raw | 70% | 44% | 20% | 12% |
| Answered, with the second chance | 93% | 76% | 52% | 22% |

No extra false answers: none on the TV-only hours, none on the owner's own lookalikes ("hey cars"...) over the TV.

**It must sound like them.** Live, that wasn't enough: a TV line with something like "hey TARS" in it, lifted out
with the owner's voice as the reference, sometimes came out clean enough to pass the check. Over two weeks in a living
room, six of the seven wakes the second chance answered were the TV's. So a voice taken out of the mix answers only
if it then sounds like that person (speaker similarity to their reference, `again_same_voice`, 0.5): the TV's lines
came out at 0.08-0.41, the owner's own at 0.63.
With the wrong person's voice as the reference, extraction suppresses the speaker instead of inventing a wake, and
an extraction that kept almost nothing is dropped (`kept_least`). The same extraction on the request itself cut
Deepgram's word errors over the TV from 75-126% to 19-51%.

**The request, too.** After such a wake by an enrolled person, the conversation hears them alone
(`extract.RequestFocus`): every 0.48 s the last 3 s go to the server, the speech detector and the end-of-turn model
judge their extracted voice, and what's transcribed (as a finished recording; a stream would carry the TV) is that
voice. In TARS's own recorder, on the owner's requests
with real TV talking on after them, recordings that ended within 6 s of his last word went from 10-13 of 48 to 43-46
of 48 (voice 0 and 5 dB over the TV), about 1.3-1.5 s after it. The server takes about 0.2 s of GPU time per 0.48 s,
so it keeps up as he talks; if it fails, the recording carries on hearing the raw audio.

**With a TV on, without asking first** (`focus_when = "tv"`, the default). Live, deciding that a wake was said over
other speech, and by whom, rarely worked and cost the greeting: the speakerphone cuts the TV to silence the moment
someone close speaks up, so the window before the name looked quiet with a TV talking, and finding whose voice it was
held "Yes?" back by 2-4.5 s. A TV the house says is on ([home] tvs) settles the first question, and with one person
enrolled, the second needs no answer: the focus is tentative. Nothing is sent before "Yes?"; the recording hears the
raw audio as always until the enrolled voice comes out of the mix, and only from then on does their silence end the
turn and their voice alone get transcribed. Someone else talking (a guest, a household member not enrolled) comes out
as nothing, so they're heard exactly as without it.

Why it matters: an English-only recognizer handed a short request followed by a TV talking in another language often
gives back nothing at all, and with a TV in English it adds the TV's lines to the request. Offline, on the owner's
short commands over a real hour of TV recorded on a living room speakerphone (half the news in another language, half
an English reality show), with 8 s of TV after each, a recognizer (Parakeet 0.6B) given the whole recording got
2-21% of them word for word; given only the stretch of the request, 7-43%; with clean audio, 82%. On nine real
requests said over the TV, the tentative focus's transcript had 14% word errors against 29% for the whole recording
(the same recognizer), and the two whose recordings had run on with the TV for 8 and 12 s ended about 2 s in, when
the speaker stopped. A TV alone can come out of the extraction sounding like speech, so a wake with nobody talking may
end sooner, on a few of the TV's words instead of all of them, which the brain meets as it does the TV's lines
without the focus.

## Limitations

- **The owner's soft *t*** is the main reason for the generic setup's missed takes, and stage 1 never fired on most
  of them. The generic models never heard that voice; [self-learning](self-learning.md) is how they will.
- **Loud babble and distance** are the weak conditions: in the personal setup, 47% with people talking at 5–10 dB
  and 73% across the room with the TV on.
- **Most test voices are synthetic or synthesized from real speakers.** The only real wake-phrase recordings are the
  owner's, one person on one mic. The personal test half is 15 takes, so one take is about 7 points; on the generic
  setup's 30, about 3.
- **The speaker panel's timbres may be partly familiar.** Stage 1's Piper LibriTTS-R voices come from LibriTTS-R,
  which is built from LibriSpeech, so the panel's LibriSpeech speakers may overlap the speakers behind those training
  voices. The panel measures generalization to new deliveries of partly familiar timbres, not only to new people.
- **Selection and reporting.** Stage 1 candidates are ranked on the speaker panel and the owner's training half, and
  reported on sets not used for picking. The household retrain decides and reports on the same small held-out set,
  with no margin, so a one-take difference can decide an install.
- **Run-to-run spread.** Most recipe decisions above rest on one candidate per option, while retrains of the same
  recipe differ widely. The large differences (openWakeWord's 27% of the owner's takes, 96% against 72%, 93% against
  77%) were the basis for the decisions; the small ones would need several candidates per option to confirm.
- **A voice at or under the TV's level.** Stage 1 now catches 63% of the owner's takes with the voice as loud as the
  TV, but the double-check makes out only about a third of those (20% answered). Without echo cancellation or a
  beamforming mic, the recognizer hears the TV as much as the voice.
- **Cost on the Pi** isn't measured yet; the numbers above are from the development Mac.

## Measuring on real microphones

The results above come from synthetic voices with noise mixed in, and they didn't predict real use. On the Pi's
speakerphone, which gates quiet audio to silence and evens out loudness, a real "hey TARS" scored about 0.4 where the
lab's scored 0.99, and the generic model fired on half of what the double-check then turned down. So the generic
model is measured on real recordings too: [wake tests](web-ui.md#recording-sessions), recorded on phones, laptops and
TARS's own speakerphone, by several people, and the clips TARS has kept. They are only ever used to test a model,
never to train one, so a model that does better on them does better on microphones and voices it has never heard, not
on the owner's.

## On a microcontroller

The same stage 1 runs on an ESP32-S3, in [the Atom](atom.md), through ESPHome's `micro_wake_word`: its 8-bit build
(`firmware/models/hey_tars.tflite`, int8 features in and a uint8 score out, from the same training run as
`models/generic/hey_tars.tflite`), with the same audio front end, value for value. On recordings played at it, it
scored what the full-precision model scores on the Mac (0.89 to 0.99 on clean takes). Two things differ from the Pi:

- **The rule.** ESPHome averages a window of scores; the Pi fires on one. The Atom is set to a window of one at the
  Pi's 0.47, so both fire on the same score.
- **No double-check on the device.** Vosk doesn't fit, so the Atom sends the 3.6 s before the wake to the brain, which
  runs the same double-check on it as on the Pi's own audio. Stage 1 firing alone, as on a live trial at a lenient
  setting, does wake it on ordinary talk now and then: that's what the brain's check is for.

The larger openWakeWord stage 1 is too big for the chip (on a Pi 4 it takes 30% of a core); if the double-check
alone doesn't hold up on the Atom's wakes, it could score them on the brain instead.

## Next steps

Stage 1 is no longer the weak link: the double-check is, with the voice at or under the TV. A mic that cancels
what TARS hears from the room (echo cancellation and beamforming, as on the ReSpeaker XVF3800) attacks that at the
source, and its recordings will be measured the same way. Meanwhile every wake and near-miss is saved with its audio
and labeled, and both stages are retrained together on the household's own clips, then tested end to end against
the pair in use before anything is installed ([the household retrain](#closing-the-loop-the-household-retrain)).
The interrupt phrase is the other open piece of work, below.

## "TARS stop"

"TARS stop" is the interrupt phrase under development: said while TARS talks, it should cut the answer off
([roadmap](roadmap.md), step 3). It isn't in use yet. Its model, `models/generic/tars_stop.tflite`, is trained like
"hey TARS" (`stage1/train.py generic --phrase tars_stop`) and checked by Vosk with a "tars stop" grammar.

**Why "stop" is a negative.** A model trained without "stop" among its negatives learned the word "stop" rather than
the phrase, so "stop" on its own and in sentences ("please stop", "I can't stop laughing", "timer stopped") is among
what it must turn down. The check accepts "tars stop", "tar stop" (how it's heard said quickly) and "darts stop", and
turns down "stop" on its own or after another word, and "hey tars".

**Choosing the model.** Eight candidates trained on the same data varied widely: 21% to 62% of the owner's
training-half takes across the 8 conditions. The best of them, chosen on that half and reported on the other, at
threshold 0.2 with a 3 s window:

| Test | Result |
|---|---|
| Held-out voices: quiet / TV or babble at 15 dB / TV at 5 dB / babble at 5 dB | 99% / 96% / 87% / 62% |
| The owner, held-out half: quiet / all 8 conditions | 100% / 76% |
| Lookalikes let through | 18%, nearly all "guitars stop", "tar stop" and "tarts stop" |
| "hey TARS", the owner's lookalikes and sentences let through | 0% |
| False answers in an hour of TV / an hour of audiobooks | 0 / 0 |
| False interrupts in 23 minutes of TARS's own replies | 0 |

The reset fix is what made 0.2 usable here too; before it, stage 1 fired on the noise before the phrase below 0.4.
A learned layer like "hey TARS" has was tried and left out: better on synthetic voices, worse on the owner's (53% in
quiet), because Vosk hears most of the owner's takes as "tar stop", which synthetic voices almost never produce.

**Before it's used**, it needs echo cancellation: with TARS's own voice still in the signal at 10 dB below the
phrase, it catches about half of the "TARS stop" clips, and fewer as the voice gets louder. The next test is on the
Pi with echo cancellation on, then the owner's real takes through a household retrain.
