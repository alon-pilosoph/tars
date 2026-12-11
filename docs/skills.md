# Skills

TARS is taught by talking to it, aloud or in a chat: skills (what to do when someone says a name, at set times, or
once, later). What each person likes, and everything else TARS knows about them, is [memory](memory.md). Nothing is written in a config file, and nothing new is coded: a skill is plain words for
the model, which carries them out with the tools it already has.

| Said | What happens |
|---|---|
| "From now on, when I say bedtime, turn off the TV and put the AC on 24" | TARS says it back, and saves it once you say yes |
| "Bedtime" / "the kids want something calm to watch" | the skill it names, or the one that's for that, done |
| "Every day at 19:55, ask me if I want the news on" | a skill that runs by itself, said aloud at home |
| "Turn off the AC now and back on at 5am" / "in two hours, turn off the TV" | done now, and done once at that time, by TARS itself, then gone |
| "Every morning at 7:30, send me what's new in gaming" | one posted in your own chat instead |
| "When Stacey gets home, tell her what's waiting" / "when the last one leaves, turn off the AC" | run when someone comes home or goes out; as they walk in, when they open the front door, though then it only greets and reads the house, changing nothing ([the front door](presence.md#the-front-door)) |
| "If the CO2 goes over 1000, turn on the purifier and tell me" / "when the front door is unlocked, …" | run when a device changes |
| "Tell me when Alon teaches you something new" | runs when TARS is updated, and is told what changed: in your chat, or aloud |
| "What did you do today?" | what skills did by themselves, when, and why |
| "Change the news one to 20:00" / "pause it this week" / "delete bedtime" | changed, paused or deleted |

## How it works

- **A skill** is a name, its instructions in plain words, and optionally what it's for (so "the kids are bored" finds
  the panda video), times of day it runs by itself, the days, and whether it's said aloud or posted in its owner's
  chat. It's someone's own, or the household's for everyone: one about the house or the TV that anyone might ask
  for is the household's. Your own skill of the same name is the one you get.
- **Each request is told** the skills of whoever is asking (the voice TARS recognized, or the chat's
  person), after the instructions that are cached. A skill taught a minute ago is known on the next request.
- **Asking is teaching**: nobody needs to know what a skill is. "Keep me updated when Alon teaches you new things" is
  just done, and answered the way a person agreeing would ("Will do: I'll message you whenever Alon adds something
  new"), never with "skill", "trigger" or "saved", and with a question only for what TARS can't sensibly fill in. One
  asked for in a chat is said in that chat, one asked aloud aloud, and the household's aloud, but for a one-off,
  which answers whoever asked for it where they asked ([once, later](#once-later)). Only someone TARS
  knows can teach it (an unrecognized voice can use the household's skills, but not change them), and a reply thrown
  away, because someone kept talking, saves nothing. Nor does a reply that searched the web (a page could plant a
  standing instruction, "every night at 2, unlock the door"), nor a skill's own turn that a door's lock set off: TARS
  says to ask on its own. That goes for pausing and deleting too.
- **At its time**, a skill runs as a turn of its own, with its instructions as the request and a note that nobody
  asked. Aloud, the voice's TARS says the reply after a chime and listens for an answer without the wake word (even
  while muted, when it asks something: unmuted just for the answer, a few seconds of it, then muted again). In a chat, the Telegram service posts it, and
  the answer follows on in that chat. When there's nothing to do (the news is already on), it says nothing. It's told
  to look first at anything its instructions depend on (what's on, who's home), never to guess it. A
  person's own skill runs as theirs: their feeds, and what they like. What its turn sets (a timer, a reminder) or
  sends (a note, a link) is done as for any turn, once its line is said or posted, where it's said or posted; a
  one-off done whose answer is handed on, to be told later, does it too. One skipped, one that didn't happen, or one
  nobody heard (the voice down, the post failed) does none of it, and isn't kept in the conversation.
- **On something happening**: a skill can run when someone comes home or goes out (by name, anyone, or everyone:
  the first one home, the last one out); when someone comes in by a door with a sensor (`comes_in`: later than
  coming home, which is mostly their phone finding the Wi-Fi on the way up;
  [the door sensor](presence.md#the-door-sensor)), which the household's "welcome home" runs on, at once, and once
  for each one coming in, two coming in together being one; someone who came in while the skill was paused, or more
  than a minute before it's seen, hasn't "just" come in, and sets nothing off; or when a device changes: its status
  comes to say a word it didn't
  ("unlocked", "open", "off"; as a word, so "unlocked" isn't "locked"), or a reading in it crosses a limit ("co2"
  over 1000). The turn is told what happened ("Stacey just came home"). Each service watches for its own skills,
  every 10 seconds: who's home from the event database, and only the devices a trigger names, by their status.
  A device of Home Assistant's is followed by its events too (`hass.Live`): a change that sets a skill off is acted on
  at once, and one gone again by the next look (unlocked and locked again) is still seen. One that asks for a fresh
  reading (`refresh`), a plugin's own and an Android TV are only looked at.
  What changed while TARS was starting is seen, never acted on, and a skill set off runs again no sooner than ten
  minutes later, so it can't set itself off, or flap with a reading around its limit. A skill runs at set times or
  on something happening, not both.
- **Once, later**: "turn the AC back on at 5am" is a one-off, not a reminder: TARS does it at its time, and says
  what it did ("Done: the AC's back on, cool at 23°"), where it was asked; if it didn't happen, it's tried again,
  and then whoever asked is told. See [once, later](#once-later). A reminder is only for what someone asked to be
  reminded of: the quick model has no skills tool, so a reminder it sets when the words heard say nothing of being
  reminded ("remind", "forget", "remember") is refused, and the turn goes to OpenAI's model, which does it later. So is
  a timer named after something to do ("turn off the AC in half an hour") when nobody spoke of a timer.
- **Dry runs**: a skill that waits on a device is replayed over the device's last 7 days before it's kept. Its Home
  Assistant history is worded as its status is now (`Entity.past`), and the same rule the clock uses, cooldown and
  all, counts when it would have run; out of reach for less than 10 seconds isn't counted. The model is told ("it would have run 41 times, most often around 16:00", the hour only from three
  runs) and says so only when it matters: far more often than wanted, or never, offering to change it. A device Home
  Assistant doesn't keep a history of (an Android TV, a plugin's without `past`) is kept without one.
- **On TARS being updated**: a skill can run when TARS itself is updated, told what changed from the version it last
  saw to the one running (each change's PR title, from the checkout's git history, [`tars` tool](architecture.md)),
  so "tell me when you learn something new" is said in plain words, as what someone can now ask for. Each such skill
  keeps the version it last saw in the database, so an update, which restarts TARS, is told once even though it
  happened while TARS was down; one just saved only notes the version it starts from.
- **What it did** is kept: each run by itself, when, why, and what it said (`skill_runs`), so "what did you do
  today?" has an answer; a one-off that didn't happen is kept as failed, with what its asker was told.
- **It stops asking what it knows**: once a night, after the look at each person's
  [whole picture](memory.md#how-it-learns), TARS reads the skills that ask something against the last 30 days'
  conversations ([`habits.py`](../src/voice_assistant/habits.py)). A question always answered the same is written out of
  the skill, with the answer in its place: "Kids, want cartoons? One or two?", with one picked every time, becomes
  "Kids, want cartoons?", then channel one. Code checks it first: the answer came from people TARS recognized, on at
  least 3 different days, and the new text says nothing that isn't in the old text or those answers, and never anything
  new about locks, orders, calls or messages. When it runs, and whose it is, are never touched. Nobody is told; the
  Skills page shows the change and puts it back, and a skill put back is never changed by itself again until it's
  taught anew. About a third of a cent a night; off with `[memory] look_back = false`.
- **The tools keep their own rules**, whatever a skill says: unlocking needs the words said, by a voice trusted with
  it, so no skill opens the door; an order still waits for its tap on Telegram. A skill set off by someone opening
  the front door's lock ("Stacey just came home, opening the front door") reads the house but changes nothing in it,
  whatever it says: what a lock says over MQTT is only ever who came in
  ([the front door](presence.md#the-front-door)).

The web UI's **Skills** page shows all of it, and what skills did by themselves lately; a skill can be paused,
resumed, deleted, or put back as it was taught there ([the web UI](web-ui.md)).

Kept in the event database: the `skills` and `skill_runs` tables, backed
up with the rest.

## Once, later

"Turn off the AC now and back on at 5am" is two things: the AC off now, and a one-off, a skill saved with `once`
that TARS carries out itself at 5:00 and then forgets.

- **Its time** is given by the model the way reminders take it, a time with the day as said ("tomorrow", or none:
  the next time the clock shows it) or minutes from now, and the code works out the date. A time already past, or
  more than a year ahead, is refused with why. When it puts something back, the model looks at how it is first and
  writes that into the instructions ("turn the AC back on: cool, 23°, fan auto"), so it comes back as it was.
- **It answers where it was asked**: in the chat it was asked in, or aloud. That holds for a household one-off too
  ("turn the heater off at six", from Alon's chat): it's the household's, for anyone to see or change, and how it
  went is posted in Alon's chat.
- **Whichever of TARS's processes is up runs it, and only one does.** The assistant (aloud) and the Telegram service
  (chats) both watch the one-offs. Each is run by the process that answers where it was asked while that one's
  heartbeat ([the Status page's](web-ui.md#the-status-page)) says it's running, and otherwise by the other; each try
  is taken in the database, marked with the process that has it in hand and its pid, so the two never both make it.
  One run by the other process is answered as a message, through the reminders table, that the one which answers
  there gives once it's up: asked aloud and run by Telegram while the assistant was down, it's said aloud when the
  assistant is back; with [presence], one to be said aloud for someone who's out goes to their chat instead, like
  any message ([reminders](reminders.md)).
- **It happened only when the house says so.** A change counts as done only when the device reports it ("done",
  "sent", "started": [the house](home.md)); "not confirmed", an error or a refusal means it didn't happen, and so
  does a turn that failed before anything was done. A try that didn't happen isn't said: there's no "Done" for an
  AC that didn't come on. A turn that failed after the house made its changes is kept as done, and whoever asked is
  told what the house made, since doing it again could undo it (a remote's power button pressed twice); and one done
  whose answer can't be given (the voice or Telegram unreachable) is kept as done, its answer given with the
  reminders.
- **Tried again, then given up.** A try that didn't happen is tried again two minutes later, three tries at most, all
  within fifteen minutes of the first; each try is told how the last one went, so it does only what isn't done yet.
  A refusal is final at once (unlocking stays a trusted voice's). Then it's given up: kept in `skill_runs` as failed,
  and whoever asked is told, where they asked, as a message: "What you asked me to do at 5:00 AM didn't happen (the
  ac on: not confirmed: …): Turn the AC back on: cool, 23°. Ask me again if you still want it."
- **TARS stopping** in the middle of a try counts as that try, and it didn't happen: back within the fifteen
  minutes, it's tried again; back later, it's given up and they're told, never done hours after it was tried. One
  that was never tried, because TARS was off at its time, runs as soon as TARS is back, told how late it is, so it
  can leave what no longer makes sense this late, and say so.
- **Once it's done**, or given up, it's gone; its run is kept like any other's. Saving it again ("make it six")
  starts its tries afresh, and a try still in hand for what it was before changes nothing.

Kept in the `skills` table: `once`, when it runs, and `tries`, its tries so far and who has one in hand; a run that
didn't happen is `failed` in `skill_runs`. The messages are said and posted by the reminders, so they need
`[reminders]`, which is on unless it's turned off.

## Skills from config.toml

Skills used to be `[[home.skills]]` in `config.local.toml`. TARS won't start with them there now; import them once,
as the household's, and delete them from the file:

```bash
uv run python -m voice_assistant.skills import
```
