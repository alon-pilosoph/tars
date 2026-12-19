# A wake, from start to finish

What happens to each "hey TARS", in one place: how it's heard, what's kept and for how long, who looks at it, and
how TARS learns from it. The details are in [hearing "hey TARS"](wake-word.md) and [self-learning](self-learning.md);
this page is the map.

```mermaid
flowchart TD
    mic["A microphone hears sound"] --> s1{"Stage 1: the wake model<br/>(on the Pi, or on an Atom's chip)"}
    s1 -- "close, but under the threshold" --> nm["Near-miss<br/>kept, at most 10 an hour with audio"]
    s1 -- "over the threshold" --> s2{"Stage 2: the double-check<br/>(always on the Pi)"}
    s2 -- "heard the name" --> answer["Answer: 'Yes?'"]
    s2 -- "'hey' + an unlikely word" --> ask["'Did you call me?'"]
    s2 -- "something else" --> ignore["Ignore"]
    answer --> next["What happened next:<br/>a request, silence, 'not for you'"]
    ask --> next
    ignore --> status
    next --> status{"One status per wake"}
    nm --> status
    status -- "learned from" --> train["Kept for good:<br/>training data"]
    status -- "waits in Review" --> review["Review: a person answers it<br/>(a handful a day)"]
    status -- "settled" --> gone["Its audio goes after a week"]
    review -- "answered" --> train
    review -- "not answered in a week" --> gone
    train --> retrain["Retrain on a bigger machine,<br/>installed only if it tests better"]
```

## Hearing it

1. **Stage 1, the wake model**, listens to every 80 ms of sound. The Pi runs it itself; an Atom runs its own copy on
   its chip, in its firmware, and sends the moment before the wake to the Pi. A score close to the threshold without
   reaching it (60% of the way) is a **near-miss**: perhaps a "hey TARS" said too softly.
2. **Stage 2, the double-check**, runs on the Pi for every wake, whichever microphone heard it. It listens to the
   last few seconds again and decides: **answer** ("Yes?"), **ask** ("Did you call me?", for "hey" plus a word
   nobody says to a speaker), or **ignore**. A TV says things close to "hey TARS" dozens of times a day; this is
   what keeps it from answering them.
3. **What happened next** is noted: a request, silence after "Yes?", or "that wasn't for you".

## One status per wake

Every wake gets one status, from what happened (`events.status`). Review, the Models page, training and the audio
clean-up all go by it, so their numbers agree:

| Status | Which wakes | Review | Training | Audio |
|---|---|---|---|---|
| **Learned from** | A person answered it; or a request followed a wake the check heard the name in; or "Did you call me?" got an answer, or none; or the reply wasn't for TARS | no | yes | kept for good |
| **Waits in Review** | The check turned it down although it heard the name ("hey tars", "guitars"): the one place it may be wrong in a way only a listener can tell | yes | once answered | a week, unless answered |
| **Settled** | Everything else: wakes turned down on other words (mostly TV), near-misses, wakes nobody spoke after, and a request after a wake the check didn't hear the name in (often a TV whose next words were taken for a request) | no | no | a week |

The full rules are in [self-learning](self-learning.md#labels-mostly-automatic).

## What's kept, and for how long

| What | Where | How long |
|---|---|---|
| Every wake's row (when, what the check heard, what happened) | the event database on the Pi | for good |
| A near-miss's row | the event database | until its audio goes, a week |
| A wake's 3 s of audio | `voice_data/events/audio/` on the Pi | for good if it's learned from; else a week (`[learning] keep_audio_days`) |
| A near-miss's audio | the same | the 10 closest each hour, then as above |
| A request's audio | the same | as its wake; with the backup on, it leaves the Pi after a month and stays in the bucket |
| A copy of everything kept | the S3 bucket, with `[backup]` on | what the Pi keeps, no more: what the Pi drops is deleted there too |

A change that makes the Pi drop most of its audio at once (a shorter `keep_audio_days`, say) makes the backup stop
rather than delete most of the bucket, and an update waits on the backup. Once you're sure, run
`voice-assistant --backup --delete-anyway` on the Pi once ([backup](backup.md)).

## Learning from it

The labeled wakes are the training data. They keep accumulating, since nothing learned from is ever pruned. On a
bigger machine, `training.household` copies them from the Pi, trains a new wake model and double-check, tests the
new pair against the one in use on held-out wakes and the standard tests, and installs it only if it's better on
everything ([training](../training/README.md#training-a-households-own-models)). The Pi switches to it within
seconds, and the Models page can switch back. An Atom's model is in its firmware: a better one is flashed onto it.

A retrain needs enough real wakes to beat a model that already answers most of them; on one household's first two
months, it didn't yet ([training](../training/README.md#the-open-stage-1-an-onnx-wake-model)).

## Where to look

| To see | Look at |
|---|---|
| Wakes waiting for you | the web page's **Review** tab |
| What listens, each microphone's last week, the models in use, what's been collected for the next training | the **Models** tab |
| Whether everything's working, today's wakes, the backup | the **Status** tab |
| Why TARS did something just now | the assistant's log on the Pi: `journalctl --user-unit voice-assistant.service` |
| Updates and backups | `journalctl --user-unit voice-assistant-update.service` (and `-backup.service`) |
| Every wake, with its row and audio | `voice_data/events/` on the Pi (the database and `audio/`) |
| Training runs and their results | `DATA/household/<run>/` on the training machine |
