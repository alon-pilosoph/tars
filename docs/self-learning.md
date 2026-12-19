# Self-learning TARS

The short version, with a diagram: [a wake, from start to finish](wakes.md).

The generic wake models are trained without any household's voices, so they start out weakest on the voices they
will hear most: the owner's soft *t* is the main reason the generic setup misses a take. Self-learning closes that
gap from real use. TARS keeps every wake and near-miss with its audio, labels most of them automatically from what
happened next, and groups requests by voice for speaker ID. Both wake stages are then retrained together, as a pair,
on a bigger machine, and the new pair is installed only if it tests better end to end than the one in use, with
every version kept and one tap to switch back. Everything it learns from stays on the machine it runs on, and in
the household's own S3 bucket when the [backup](backup.md) is on.

## The problem

- **The models need the household's own wakes**, especially the ones they missed, and those only exist once TARS is
  in use ([hearing "hey TARS"](wake-word.md)).
- **Labeling has to be nearly free.** Nobody reviews hundreds of wakes, so most labels must come from what happened
  next, and a person's answer is only asked for when nothing else explains a wake.
- **Logging must never cost a reply**, and a bad or half-copied model must never stop TARS listening.
- **The Pi doesn't train.** It runs the pairs; training happens elsewhere and comes back as a tested pair.

## What it keeps

Everything lives in `voice_data/events/` (gitignored): one SQLite database (`events.db`) and the audio and sent
files next to it. The database is always there; `[learning] log_events` in `config.toml` turns recording on or off:
off, no wake, near-miss or audio is kept (a conversation is kept as text, without what was said by voice), and
everything else in the database goes on (reminders, sent items, skills, who's home, the web UI, the backup).

| Record | Written when | Holds |
|---|---|---|
| **Wake** | stage 1 fires | the 3 s the check heard, stage 1's score, what the check heard and how sure it was, the outcome (answer / ask / ignore), what followed |
| **Near-miss** | stage 1's score reaches 60% of its threshold, then falls away | the audio and the peak score |
| **Request** | the first thing said after a wake | its audio, transcript, speaker ID's guess and a voice embedding, on the wake |
| **Conversation** | someone says something after a wake | every turn: what each person said (with audio), what TARS said, turns that weren't meant for TARS |
| **Item** | TARS sends something | a link, note, list or text file, for a person or for the household |
| **Voice** | Regroup voices, or a person names, moves or merges one | a name, whether it's a person, and which requests belong to it |

A few rules keep the log honest:

- **Nothing is kept until stage 1 fires or comes close.** A "Yes?" or "Did you call me?" nobody answers, or
  a wake followed by noise, doesn't start a conversation; the conversation starts at the first thing someone says.
- **Writing never costs a reply.** Every write goes through `journal.py`, which catches its own failures (disk full,
  the database locked by the web UI), prints a warning and carries on. Near-misses are written off the mic loop.
- **The first request is stored once**, on its wake; the conversation's first turn points at the same audio.
- **Deleting** a conversation removes its turns, audio, items and the wake that started it. Deleting a wake alone
  keeps its conversation, without the wake or the request's audio. Ids are never reused, so a deleted row can't
  come back attached to something new.
- **Old audio that teaches nothing is dropped.** After `[learning] keep_audio_days` (7 by default), the audio of
  wakes and near-misses training wouldn't learn from is deleted. A wake's row stays; a near-miss's row goes too, as
  there's nothing left in it (with a TV on, thousands a day). So a wake waits in Review a week. That's a near-miss nobody marked
  real in Review, a wake nobody spoke after, and a wake the double-check turned away that nobody answered in Review
  (the check's own verdict isn't training data). Audio with a person's answer, or with an automatic label training uses, is kept.
  This runs at startup and once a day.
- **A noisy room doesn't fill the card.** Of each clock hour's near-misses, only the `[learning] near_misses_an_hour`
  (10) closest to waking keep their audio; the rest keep their row. One a real wake followed within 10 seconds, or
  answered in Review, always keeps it, and none is judged before 30 seconds have passed.

The assistant and the web UI share the database ([how](architecture.md#the-web-ui)), and an older one is upgraded
automatically when either starts. Code: `store.py` (the database and files), `events.py` (wakes, near-misses, voices),
`conversations.py` (conversations, turns, items), `journal.py` (what gets written when).

## Labels, mostly automatic

Each wake needs one answer for training: was it really "hey TARS"? Most answer themselves, from what happened next.
Each also gets one **status**, which Review, the Models page, training and pruning all go by (`events.status`), so
their numbers always agree. The rules run when reading, so they can change without touching stored data:

| What happened | TARS's guess | Status |
|---|---|---|
| a request followed, and the check heard the name | real | learned from |
| "Did you call me?" and they answered | real | learned from |
| the reply wasn't meant for TARS | not real | learned from |
| "Did you call me?" and nobody answered | not real | learned from |
| the check turned it down, though it heard the name ("hey tars", "guitars", "stars") | not real | **waits in Review** |
| the check turned it down on other words ("hey cars", "nothing clear") | not real | settled |
| a request followed, but the check didn't hear the name (answered by its learned layer, the sure rule or a second chance) | none: often a TV, whose next words count as a request | settled |
| a near-miss followed within 10 s by a real wake | real (a missed "hey TARS"?) | settled |
| it woke and nobody spoke; a lone near-miss | none | settled |

A person's answer always wins, and makes any wake learned from. Only one kind waits for a person: a wake the check
turned down although it heard the name, the one place the check may be wrong in a way only a listener can tell, a
handful a day. Of the first 362 such turned-down wakes one household answered, one was really "hey TARS", and it had
been heard as "guitars". Everything else settles itself: nothing learns from it, and its audio goes after
`keep_audio_days`. The web UI's **Review** tab shows the waiting ones, and its **Listen** button plays them one clip
after another under TARS's guess: a clip left to play to its end takes the guess, a tap gives the other answer, and
Back takes the last answer back. A wake that led to a conversation can still be marked
"Not meant for TARS" from the conversation's menu (a TV line TARS answered, for example).

## Voices

The Voices page shows people, not voices ([people.py](../src/voice_assistant/people.py)): what it asks is "Who said
this?", one recent request at a time with TARS's guess (the person it sounds most like on the same mic, when that's
clear), and, under each person, the few of theirs that sound least like the rest. Every answer pins the request, and
the voiceprints are rebuilt from the people's requests that night, after 4:00 with the nightly look at memory, once
for all the day's answers (a rebuild hears every named request again, minutes of the Pi's processor). The grouping below still runs behind it, but
no voice nobody named is ever shown.

The voice embedding of each wake's first request (WeSpeaker ResNet34, the model speaker ID uses) goes into leader
clustering when the Voices page's Regroup voices runs: each request not yet in a voice joins the one it sounds most
like, as that voice is heard on the same mic (a voice through another mic scores lower), if it's similar enough
(cosine similarity 0.5) and clearly the closest (0.05 ahead of the next); otherwise it starts a new one. **Nothing
already in a voice is ever moved by regrouping**: what the page shows changes only when someone changes it (moving
a request with its ⋯, merging, naming, "not a person"). A voice marked "not a person" takes in later requests that
sound like it, so the TV keeps being set aside. Tried on the household's own requests (2026-11-19), a stricter bar
only shattered the speakerphone's old ones into single requests; mixed voices are for a person to sort out, one
request at a time, or leave unnamed, as only named voices are learned from. "Not a person" is never trained on.

Regrouping also rebuilds the voiceprints speaker ID uses, from exactly the named people with 5 or more requests
(two voices with the same name count as one person). **A voiceprint is a person's on one mic**: a voice doesn't sound
the same through the Atom as through the speakerphone (measured: a voiceprint from one only just passed on the other,
and short requests failed), so each person gets one for every mic (room) they have 5 or more requests on, and one of
all of them together. A request is held to the voiceprint of the mic that heard it; without one of that mic's, to the
one of all of them, and without that, to their other mics' together. A name that's gone (renamed, merged away, marked
not a person) stops being recognized, and a voice named after someone enrolled with `--enroll` or a
[voice session](web-ui.md#recording-sessions) replaces that voiceprint on the same mic (a session's, and
`--enroll`'s, are the speakerphone's own: `[bodies] room`, or `home`); other enrolled voiceprints stay. The file is
replaced in one step, and the running assistant picks it up before its next greeting or request, without a
restart.

To be known in a room, a person talks to its body: a dozen ordinary requests, "hey TARS" first, plain talking, then
names their voice on the Voices page. A body never opens its mic on the brain's say-so, so there's no recording
session through one; the requests are the session.

Correcting a conversation's voice ("that was Stacey, not Alon") applies to the request that came with the wake, to
the conversation's other turns speaker ID heard the same way, and to what TARS sent "for whoever asked". Regrouping
alone doesn't override speaker ID's name for a conversation: only a voice a person pinned, named or marked counts.

Code: `clustering.py`, `speaker.py`.

## Learning from it

Both stages are retrained together, as a pair, on a bigger machine than the Pi, with `uv run --group training python
-m training.household --pi <pi>`: the wake model's training takes tens of minutes and needs the training data
folder, which `training/setup/prepare.sh` fills
(see [`training/`](../training/README.md#training-a-households-own-models)).
Each run trains one candidate pair, tests it and the pair in use side by side on the household's held-out wakes and
the standard test sets, and installs it only if it answers more of the household's real wakes (or lets fewer
through that weren't for TARS) and is no worse on anything else
([how candidates are compared](wake-word.md#closing-the-loop-the-household-retrain)). The web UI doesn't train
anything. Its Models page shows the pair in use and how it tested, how much new labeled data is waiting, and the
version history, where "Use this" switches back.

**What training learns from** (`events.learning_label`): every wake whose status is "learned from", with a person's
label winning over the automatic one. Near-misses marked real are the most valuable: they're the "hey TARS" the wake
model missed. What settles itself is left out. "The check heard something else" is only the check's own opinion:
when it wrongly turns down a soft "t" and nobody reviews it, learning from that would teach both stages to ignore
that voice harder. A near-miss is a missed "hey TARS" only by when it came, so any sound in those seconds would be
taught as one. And a request after a wake the check didn't hear the name in is too often the TV: in one household's
first seven weeks, 48 of 249 automatic "real" wakes were such, and a closer listen heard other words in 41 of them.
Trained on with them, a retrained wake model let more lookalikes and TV through.

**Versions** (`versions.py`). A trained pair (the wake model, the check's learned layer, and the threshold and check
window they were tuned for, with the test results it was chosen on) is installed with `voice-assistant
--install-models FOLDER` into `<learning folder>/wake_models/<setup>/v1/`, `v2/`..., and `history.json` says which
one is in use. The installed pair is `config.toml`'s `[wake]` settings. `--based-on VERSION` refuses to install a
pair that was tested against a version that's no longer in use. The running assistant looks every few seconds and
switches the whole pair without a restart, as it does after "Use this". A setup is named after the installed
check's folder, so switching `config.toml` to `models/personal/` starts a separate history.

Nothing about versions can stop TARS listening. Every file is written to a temporary file, flushed to disk and
swapped in, and a pair is copied into place all at once, so a power cut can't leave half of one. A pair is checked
before it's installed (the wake model loads, the layer parses, the settings make sense). If the history can't be
read, a pair is missing or damaged, or the installed pair has changed since the versions were made from it (an update
replaced it), TARS uses the installed pair and the Models page says why; the next install or "Use this" starts a new
history and keeps the old file aside. Version numbers are never reused. If a new pair fails to load while TARS runs,
it keeps listening with the one it has.

## Limitations

- **Labels come from behavior, not from listening.** The automatic rules can be wrong (a request that followed a TV
  wake, for example), and a wake the double-check wrongly turned down teaches nothing until someone answers it in
  Review.
- **One candidate per run.** Stage 1 training varies from run to run, so a run that isn't installed says little on
  its own; running it again gives another candidate, compared the same way.
- **The gate is strict on purpose.** A candidate that does better on some tests but worse on any other, such as one
  more lookalike or false answer let through, isn't installed without a person's yes. On the owner's 72 recordings, a
  run that improved other voices from 94.4% to 97.8% in quiet but let more lookalikes through (3.0% to 4.8%) and gave
  one false answer an hour on audiobooks wasn't installed
  ([details](../training/README.md#training-a-households-own-models)).
- **Training needs a second machine** with the prepared data folder (about 80 GB); the Pi can't retrain itself.

## Next steps

The first real household data comes from a week of real use ([roadmap](roadmap.md), step 1). At the end of it, what's
left in Review is answered and the voices are named, and the Models page shows how many real, missed and not-real
wakes there are to train on, which is what the household retrain learns from.
