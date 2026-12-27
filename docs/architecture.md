# How TARS fits together

TARS is a few processes on one machine (a Mac while developing, a Raspberry Pi 4 at home) sharing one folder of
data: the assistant, which listens and answers; the web UI, which shows and edits what the assistant kept; and,
optionally, TARS on Telegram, which answers the household's chats ([TARS on Telegram](telegram.md)) and runs the
errands TARS's browser does on websites, with a virtual screen for that browser on a machine without one
([TARS's browser](browser.md)), and the backup, which copies what TARS keeps to an S3 bucket every 15 minutes
([backing up to S3](backup.md)). Five principles shape
the design:

- **Local until it's sure.** The wake word, the double-check, the speech detector and speaker ID run on the machine.
  Nothing leaves it before a wake is confirmed ([what leaves the machine](#what-leaves-the-machine)), but for the
  backup, when it's on, which copies everything TARS keeps to the household's own S3 bucket later. After a wake,
  Deepgram's Flux, in the cloud, decides when you're done by default; the local end of turn (silence, then Smart
  Turn) is the fallback. With `[home] local_first`, the local end of turn always decides, and a house command Vosk
  hears on the machine goes to no speech to text or model when it's said ([local first](home.md#local-first)).
- **Streamed and overlapped.** Speech to text runs while you talk, the answer is drafted before your turn is
  confirmed over, and the voice speaks a sentence at a time ([response time](latency.md)).
- **Every stage behind a small interface**, so a provider or a local model is one class and a config change.
- **A failure costs at most a turn.** Each cloud stage has a fallback or a spoken error, and a failed write never
  costs a reply. A microphone that stops delivering audio is the exception: the assistant exits, and systemd
  restarts it ([when something fails](#when-something-fails)).
- **Every paid service is optional.** Any subset of the API keys runs, as long as something can hear, think and
  speak ([running on the keys there are](#running-on-the-keys-there-are)).

```mermaid
flowchart LR
    subgraph assistant ["voice-assistant (the assistant)"]
        mic[Mic] --> wake["Stage 1: wake model"] --> check["Stage 2: double-check"] --> rec["Record until you stop"]
        rec --> stt["Speech to text (streamed)"] --> llm["LLM, with web search and send"] --> tts["Text to speech"] --> spk[Speaker]
        rec --> sid["Speaker ID (in parallel)"] --> llm
        journal["journal.py"]
    end
    subgraph web ["voice-assistant --web (the web UI)"]
        api["FastAPI: /api/…"] --- page["React page"]
    end
    data[("voice_data/events/<br/>events.db + audio + files")]
    journal --> data
    api <--> data
    stt <-.-> deepgram["Deepgram"]
    tts <-.-> cartesia["Cartesia"]
    llm <-.-> cerebras["Cerebras"]
    llm <-.-> openai["OpenAI"]
    phone["Phone / laptop browser"] <--> page
```

## The assistant

One mic stream, read in 80 ms blocks from one queue, so nothing fights over the audio device. On each block:

1. **Stage 1** (microWakeWord, local) scores the block. Close calls are logged as near-misses.
2. **Stage 2** (Vosk with a grammar plus a learned layer, local) decides: answer or ignore (or, with `[wake] ask` on, ask "Did you call me?" on a close call).
   See [hearing "hey TARS"](wake-word.md).
3. **Recording** runs until you've finished. [Silero VAD](https://github.com/snakers4/silero-vad) (local, 2 MB)
   hears you start, from straight after the name when you said it all in one breath ("hey TARS, what's new"); Deepgram's [Flux](https://deepgram.com/learn/introducing-flux-conversational-speech-recognition)
   decides when you're done, from your words as well as the pause. If Flux fails, the local rules take over: after
   `end_silence_s` (0.8 s) of silence, [Smart Turn](https://github.com/pipecat-ai/smart-turn) (local, 8 MB) may keep
   waiting up to `max_pause_s` (1.6 s). A bare "hey TARS" followed by a pause gets "Yes?", the same for everyone, and
   waits: naming who called took a voice match the greeting had to wait for.
4. **Speech to text** is Flux too, streamed while you talk, so the words come with its decision; if the stream
   fails, OpenAI transcribes the same recording. **Speaker ID** (WeSpeaker ResNet34 on ONNX, local) runs at the same
   time, so knowing who's talking adds no latency. The request reaches the LLM tagged `[Speaker: Alon]`. With
   `[home] local_first`, nothing is streamed: the local rules end the turn, Vosk listens to the recording for a house
   command, and only anything else is sent, whole, to Deepgram's endpoint for recordings, with OpenAI's behind it
   ([local first](home.md#local-first)).
5. **The LLM** answers in TARS's voice, streamed: Qwen on Cerebras (about 0.6 s to its first sentence, at low
   reasoning with its tools). When the answer needs the
   web or the TARS page, Qwen replies `<look-up>`, and that turn goes to OpenAI's model (the Responses API, with web
   search and the send tool), which also answers when Cerebras can't; all of them share one
   conversation. Each finished sentence goes to **text to speech** (Cartesia's Sonic voice James; or a Deepgram
   voice, or OpenAI's Onyx) straight away, and playback starts on the first audio chunk, so TARS starts talking while
   the reply is still being written. With `[tts] effect = "tars"`, a speaker-in-a-metal-box effect is applied as it
   streams (off by default). All of this starts early, when Flux thinks you may be done, while the recording goes on:
   if you carry on talking the draft is thrown away, and it's only played, logged and allowed to send anything once
   your turn is confirmed over (see [response time](latency.md)).
6. **Follow-ups:** after answering, it listens a few more seconds without the wake word. "Thanks", "that's all",
   "never mind" on their own end it: one short line made ahead ("Anytime.", "Okay."), no model, and no more
   listening (`closing.py`). Not when TARS just asked something, where "no thanks" is the answer, nor after a
   reminder, where "thanks" acknowledges it; and not "stop" or "good night", which are about something. The LLM answers `<skip>`
   when what it overheard wasn't meant for it, or is a fragment that asks for nothing ("eight hours."), and TARS
   stays quiet and forgets it. A `<skip>` for a request said by name, or a chat message, is forgotten too, but
   answered with "Sorry, I didn't catch that. Say it again?", and so is an answer to TARS's question that comes out
   as no words, once. Once said (or typed back, or posted), that line is part of the conversation, so what comes next
   is taken as the answer to it, not as an untethered follow-up to skip. What nobody heard isn't part of it: a reply,
   or a skill's line, that couldn't be said or posted is forgotten. The conversation is sent to the LLM until it's
   been quiet for `memory_minutes`, each reply with the tool calls behind it and the start of what they answered (not
   a web page's or a feed's words): shown only "the fox is on the panel", a model learns to say so and draw nothing.
   "Hey TARS" said during a follow-up is a call like any other: the wake model and its double-check listen to what's
   being recorded (`verify.NameWatch`), and once they hear the name the recording is dropped and TARS greets, however
   much talk there is around it. A follow-up transcribed as only the name is one too, and one that starts with "hey
   TARS" is never taken for overheard.

The conversation (`assistant.py`) reaches the room only through its **body** (`body.py`), which does a few things
for it: wait for a wake, and say what woke it (its name, a near miss, or something due), with the audio that woke it,
for the greeting's name, and what followed the name; record one utterance, handing the draft its audio as it comes, the
pause, the resume and the turn's state; play audio as it comes, and say whether it was cut short; stop playing; and
throw away what's heard while nobody listens (muted, or held by a recording session). `LocalBody` is the Pi's: the
wake word and its double-check, the mic and the recorder, the speaker, and the echo canceller between them; while it
plays, the mic is shut, unless the greeting is being said over it. The voice makes a reply's audio before it reaches
the body, a sentence at a time, so the reply still starts while it's being written. `wiring.local_body` opens it for
the assistant, typed questions have one with only the speaker, and the tests drive the assistant through a
`FakeBody`'s scripted wakes and utterances.

Every stage sits behind a small interface (`Body`, `Trigger`, `Transcriber`, `Brain`, `Voice`), so a local model is
one new class and a config change. Every turn the brain answers, by voice, in a chat or a skill's own, is a `Reply`
(`llm.py`): it reads the start of the reply for `<skip>` and `<ack>`, forgets a skip at once (or answers it with
"Sorry, I didn't catch that", when it was said to TARS), forgets a reply that fails to start, and is streamed as it's
written. A reply stays in the conversation unless it's dropped, once: when it fails, is thrown away as a draft, or
isn't said (a skill with nothing to say, a one-off that didn't happen, a post that didn't arrive). Latency is printed for every turn, by stage, and `tools/latency_bench.py` measures it end
to end. When TARS wakes, it connects to Cerebras, OpenAI and the voice while you're still talking.

### When something fails

| What fails | What TARS does |
|---|---|
| Deepgram's speech-to-text stream, or Flux never sending a turn's last words | OpenAI transcribes the same recording, and the rest of that request, so a stalled stream costs its timeout once |
| Flux's end of turn | the local rules (Silero VAD, then Smart Turn) take over for that turn |
| With `[home] local_first`: Deepgram's endpoint for recordings, within 10 s | OpenAI transcribes the same recording, within 15 s and with no retry; Vosk failing to listen sends the recording to the cloud as if it were no command |
| Cerebras: an error, or "too many requests" | OpenAI's model answers, and Cerebras is skipped for two minutes, or for as long as it asks after "too many requests" |
| Qwen's reply runs into its cap (2,000 tokens) | OpenAI's model carries on, told what was already said, so nothing is said twice |
| Qwen writes a tool call out as text (`<toolcall>`, `<function=`, also HTML-escaped) | the reply is cut off there, unsaid, and OpenAI takes the turn |
| Qwen writes a marker HTML-escaped (`&lt;look-up&gt;`, `&lt;skip&gt;`) | it still counts as the marker: it isn't spoken, and does what the marker does |
| The voice | gives up after 4 s without audio, then says a spoken error line ("That didn't work. Not my finest moment. Try again.", plainer below 50% humor), made at startup so it plays even when the voice service is what failed; a reminder or how a task on the TV went waits, with no chime, and is tried again a minute later; the lines made ahead are tried again once a minute, not at every chance |
| Speaker ID | the request answered as from an unknown voice |
| The microphone stops delivering audio, muted too | the assistant exits so systemd restarts it |
| A write to the event log | `journal.py` absorbs it; the reply goes ahead |

### Running on the keys there are

**Constraint:** TARS uses up to five services with a key each (Deepgram, Cartesia, Groq, Cerebras and OpenAI), and not
every household will have an account with each, or keep it paid. A missing key shouldn't mean a TARS that won't
start, or one that fails on the first request.

**Design:** at startup, `config.with_keys` cuts `config.toml`'s setup down to the services `.env` has keys for, and
the rest of the code only sees the setup that runs:

| No key for | What runs instead |
|---|---|
| Cerebras | OpenAI's model answers everything |
| Deepgram | OpenAI transcribes once you've stopped (the local rules decide when). Cartesia still speaks; with `[tts] provider = "deepgram"`, OpenAI's voice speaks instead |
| Cartesia | Deepgram's Flux voice Wes speaks, or OpenAI's without Deepgram |
| OpenAI | Deepgram hears (Flux) and Cartesia speaks; Qwen answers everything itself, hard questions included, with no web search or speech-to-text backup; it's told it can't look things up, nor set reminders or send without its own tools (`quick_tools`), so asked to, it says so |
| Any of them | Whatever is set to run at home needs no key: Parakeet or faster-whisper hears (`[stt] provider = "local"`, or a speech-to-text server at home with `local_url`), Piper speaks (`[tts] provider = "piper"`, or a speech server at home with `provider = "local"`), and a model at home answers (`[llm] local_model`, on Ollama or any server that speaks OpenAI's chat completions). With all three, TARS runs with an empty `.env` ([running everything at home](local.md)) |

Each change prints one line at startup ("no OPENAI_API_KEY: Qwen answers everything, with no web search, thinking
model or backup"). TARS stops, naming the keys, only when hearing, thinking or speaking has no service left. `--check`
reports the same lines as a warning, and `deploy/install-pi.sh` runs the same function, so the three never disagree.

**Trade-off:** a cut-down TARS is less capable, and says so once at startup rather than on every turn. Without
OpenAI, a failed quick service has nothing behind it, so when every one is being skipped they're asked anyway.
`tests/test_config.py` covers each case.

### The LLM's tools

**One toolbox** (`toolbox.py`). The brain names no tool. Each provider (send and the reminders, the brain's own; the
house, with any plugin's own tools; errands; feeds; skills; TARS itself) hands it a `Toolset`: its tools, the rules
that describe them, and, for `abilities()`, what they let a model do and what a model without them hands over. Every
model's calls go through the one `Toolbox`, by name, and each model is offered its part of it: OpenAI's model all of
it, Qwen with `quick_tools` the reminders, send without links, and the house. Every `Tool` says what calling it may
change, with no default, so none is offered without saying: `READS`, nothing; `CHANGES`, something at once, which the
toolbox refuses in a reply that read the web and in a turn a door's lock set off (`Request.by_door`), and makes only
once the turn goes ahead (`held_back`; a plugin's tool with `changes=True`); `COLLECTS`, only what it puts on the turn
(sent items, reminder changes), made once the reply is kept; `ITS_OWN`, for a tool that tells reads from changes
action by action and holds back each change in its own code, at least as `held_back` does (the house's unlock rules,
Home Assistant's, an errand, a feed followed, a skill taught, TARS's settings and wishes: [which guard holds
what](security.md#what-each-tool-may-change)). Only a
`COLLECTS` tool is called holding the conversation; the rest may wait, so it's released meanwhile. Web search isn't
in the toolbox: it's OpenAI's own, run on its side, and the brain marks the reply that used it
(`Request.read_the_web`) for every tool to go by; a `Tool` whose answers are words from anywhere (`outside`: the
feeds) marks it too, once it's answered. A tool that refuses for that tells the brain (`toolbox.held_for_the_web`),
which writes the reply once more without the web: the first try dropped, web search and `outside` tools taken away
(`REDO_WITHOUT_WEB`). A toolset may have `markers`: something the model writes for its provider
(the feeds' `<told 2 5>`, the stories it told), taken out of the words as they stream, held back only while they could
still be one, and handed to the provider once the reply is over. A new tool is a provider with a `toolset()`, given to
the brain (`tools=`), with nothing in `llm.py` to change.

- **Web search** (OpenAI's built-in tool, `[llm] web_search`): for current questions and real links. When the
  model starts a search with nothing said yet, TARS says "Looking it up." so the wait isn't silent.
- **Send** (`[llm] send`): a strict function tool for a link, a note (short
  markdown), a list, or a text file (`.txt`, `.md`, `.csv`, `.ics`), for whoever asked or for the household. The
  assistant checks every call (links must be http(s), a file needs a known type and its text) and returns errors to
  the model (see tool rounds below). Sent
  things appear in the web UI; TARS says "It's on the TARS page." It never reads a link aloud. The same thing (kind and
  title) sent twice in one reply is sent once, whichever model asks the second time. Something sent "for
  whoever asked" goes to the household when speaker ID didn't know who asked.
- **Tool rounds**, for every tool: a reply gets up to ten, a backstop a model only reaches checking and acting on many
  things in a row. The last can't call tools, so TARS always says something, and the model is told it ran out of steps,
  so it says what it did and what's left rather than inventing a reason. A call that failed twice in one reply, the
  same tool with the same arguments, isn't made a third time: the model is told to say what went wrong, and its next
  round is the last. Every call and its result goes in the log, `(tool feeds {...}: error: ...)`, cut at 300
  characters.
- **Reminders** (`remind`, `cancel_reminder`, `snooze_reminder`): see [reminders](reminders.md).
- **The house** (`home`, over the devices TARS keeps, `devices.py`): devices through Home Assistant, an Android TV box over ADB with an
  agent for tasks that take several steps on screen, and a plugin's own. A change is "done" only when the device
  reports it, waits until the turn is over (a draft thrown away changes nothing), and unlocking has rules in code: by
  voice, a trusted voice recognised surely on the request itself, and the word "unlock" heard. See
  [the house](home.md).
- **Errands** (`browse`, with `[browser]`): an errand on a website, in TARS's own browser. It's queued, run by the
  Telegram service, and answered in the asker's chat, and aloud too if it was asked aloud; nothing is ordered until
  they tap Order on their phone ([TARS's browser](browser.md)).
- **TARS itself** (`tars`, `myself.py`): TARS knowing itself, so "what's new?", "how do I teach you a skill?" and "why
  did you do that?" are answered from what's true. `about`: its version, what's set up and whether each process is
  running (the Status page's heartbeats). `changes`: what changed in it lately, from the checkout's own git history (a
  PR's title each). `docs`: the sections of its own docs that match. `records`: what was said and done, with which
  model answered and what failed; `log`: its services' journal, every tool call and its result. A Telegram chat is only
  its own person's to read (the others are counted, not shown), what was said aloud is the household's, the log's
  chat lines are left out, and neither is read in a reply that searched the web. Its rules also tell every model to
  look before saying it can't tell something about itself. `wish`, `wishes`, `granted`: what someone asked for that
  TARS really couldn't do is noted (once the turn is over, and never in a reply that searched the web nor in a turn
  a door's lock set off, as for a change), with what stopped it and what would make it possible (the `wishes` table), and
  posted at once to the Telegram chat of each of TARS's maintainers (`[household] maintainers`, as a message the
  Telegram service posts, whichever process noted it; never back to the one who asked); "what did people ask for that
  you couldn't do?" lists them, and only a maintainer marks one granted (with none named, anyone TARS knows). With
  `[wishes]` on, the maintainers get a Build it button instead, which has Claude Code build it on GitHub; TARS follows
  the pull request and tells whoever asked once it's installed (`wishes.py`, [the wish granter](wishes.md)). `settings`, `set`: what about TARS can be changed by asking ("be less
  jokey", "you cut me off", "remember our chats longer"; `settings.py`): only what `ADJUSTABLE` lists, each within
  bounds (the wake threshold can't go where TARS would never wake), never who may unlock or set up the house, the keys
  or the models. A change is written as its own line in `config.local.toml`, the rest of the file as it was, kept only
  if the whole config still loads, logged with who asked and what it was (`settings_log`), and applied by a restart of
  TARS's services eight seconds later (`systemd-run`), once the reply's been said. Only for someone TARS knows, or
  someone asking aloud at home, only once the turn is over, and never in a reply that searched the web nor in a turn
  a door's lock set off.

Requests to OpenAI use `store=False`. The send tool is off in `--text` mode and when logging is off, since there'd
be nowhere to put what it sends.

**Who does what.** Each model is told, from one list (`abilities()` in `llm.py`), what it can do itself, what it
hands over and how, and what TARS can't do at all, so it never claims something it can't do and never hands over
something it could have done. Turning a feature off in config changes both prompts. The "can't" list follows what's
set up (no "can't play music" with a Spotify device, nor "can't work the house" with all of Home Assistant), and a
model is told to combine what it has before saying it can't do something (a skill that runs when something happens, a
reminder or message, the house, the web, what it knows of itself); when nothing does, it says exactly what stops it
and what would make it possible, and notes it as a wish (below). Qwen hands over:

| Marker | When | To | TARS says first |
|---|---|---|---|
| `<look-up>` | the web: weather, news, prices, a real link; and reminders, sending and the house, unless `quick_tools` is on | OpenAI's `model`, with all the tools | a line Qwen picks as it hands over ("Let's see.", "Let me check.", "Looking it up.", "On it."), or "Let's see." if it picks none |
| `<ponder>` | real thinking: planning, comparing options, several steps | `think_model` (default `model`) at `think_effort`, for at most `think_timeout_s` (0, the default here: no limit) | "Let me think about that for a moment.", unless Qwen already said a line |

A reply from Qwen that ends on a promise with no tool call behind it ("Hebrew ones, is that it? Give me one second.",
"Let me check", "Hang on") is handed over too, as if it had written `<look-up>`: its turn is over when its reply is, so
otherwise nothing would follow (`llm.ends_on_promise`). Not after its own tools did something: "Done. One moment." is
then the whole reply. One that goes on after the promise ("One moment. The fox is on the panel.") is cut there and
handed over the same way: with nothing done, what follows is made up (`llm.until_an_empty_promise`).

With `[llm] quick_tools` on, Qwen has the reminder tools and the send tool (notes, lists and files, but not links, which
need web search) and uses them itself, saving those turns the hand-off. A request with a part of each ("set a timer, and
what's the weather?") gets both: Qwen does its part with its tools, then hands the rest over, and what its tools did
goes along, so nothing is done twice (the tools also turn down a repeat). Told only to reply with the marker "and
nothing else", Qwen deliberated over which to do until it ran out of tokens, and the turn fell to OpenAI as if Qwen had
failed ([evals](evals.md#what-it-found)). Now and then, in a long reply, Qwen writes a tool call out as text
(`<toolcall> <function=send> ...`) instead of making it. Its words go to the voice as they come, so the reply is cut off
at the first sign of one (`TOOL_CALL_TEXT`, also when written HTML-escaped), unsaid, and OpenAI takes the turn. An
HTML-escaped marker (`&lt;look-up&gt;`, `&lt;skip&gt;`, `&lt;ack&gt;`) still counts as the marker: it isn't spoken, and
does what the marker does. Its replies are capped at 2,000 tokens: one that runs out goes to OpenAI, which is told what
was said and carries on from it. A tool round never
says again what the reply already said. `tools/capability_bench.py` checks it gets them right; [choosing the quick
model](models.md) has every model and reasoning effort tried, and how to try the next. The marker isn't `<think>`
because Qwen 3 models write their own reasoning between those tags.

**Why a quick model that hands off, rather than one model for everything:** Qwen on Cerebras starts its first sentence
in about 0.6 s against about 0.7 s for OpenAI's model, and answers what it can itself. The turns that need the web
or real thinking go to models that are slower but stronger, and TARS says so first, so the wait isn't silent.

## What it keeps, and where

Everything the assistant writes goes to `voice_data/events/` (gitignored) through `journal.py`, whose writes can
fail without costing a reply. The layout, retention and labeling rules are in [self-learning](self-learning.md).
Voiceprints live in `voice_data/voiceprints.npz`; the personal wake models in `models/personal/` (gitignored). The
short lines made ahead ("Yes?", "Did you call me?", the error lines) are kept in `voice_data/phrases/`, one folder per
`[tts]` setup, so TARS can still say something went wrong after a restart with the network down. After changing the
voice effect's code (`effects.py`), delete that folder so the lines are made again. With `[backup]` on, all of it is
copied to an S3 bucket, and a request's audio leaves the machine after a month, living on in the bucket
([backing up to S3](backup.md)). What each call used of the paid services is a row in the event database's `usage` table, kept
400 days ([usage](usage.md)).

## What leaves the machine

- **Before the wake is confirmed, nothing.** Stage 1, stage 2, the speech detector and the fallback end-of-turn
  model run locally.
- **After it,** five services each get part of the turn (with the default `config.toml`); one with no key in `.env`
  gets nothing:
  - **Deepgram**, on its EU servers (`deepgram_host`), gets your request's audio, streamed for speech to text from
    when you start speaking after a wake. With `[home] local_first`, it gets it only once the turn is over, whole,
    and not at all for a house command (below).
  - **Cartesia** gets TARS's reply text, a sentence at a time, to speak it.
  - **Cerebras** gets the conversation so far (its text, with each request's `[Speaker: name]` tag and TARS's replies)
    and answers first.
  - **OpenAI** gets the same conversation for the turns Qwen hands over (anything that needs the web or the TARS page)
    or can't answer, and runs those turns' web searches. With `[llm] home_city` and `home_country` set, both models
    and the web search are told the city and country, so "what's the weather?" is about home; nothing closer. It also
    transcribes a request's recording when Deepgram's stream fails. With `[stt] provider = "openai"`, or no Deepgram
    key, it gets the audio instead of Deepgram. It gets the reply text, to speak it, with `[tts] provider =
    "openai"`, with `provider = "deepgram"` and no Deepgram key, or with neither a Cartesia nor a Deepgram key.
    Without a Cartesia key but with Deepgram's, Deepgram gets the reply text instead.
  - **None of them**, for a stage that runs at home: with `[stt] provider = "local"` the audio stays on the machine
    (or, with `[stt] local_url`, goes only to that server at home), with `[tts] provider = "piper"` so does the reply
    text (or, with `"local"`, it goes only to that server at home), and with `[llm] local_model` the conversation goes only to
    the server at `local_url`. With all three and no OpenAI key, a turn leaves the house only if a skill, a feed or an
    errand fetches something for it ([running everything at home](local.md)).
- **With `[home] commands_on_pi`,** a request that's exactly a house command, as speech to text wrote it, goes to no
  model: it's done through Home Assistant on the home network and answered from a line made ahead. Its words and the
  reply join the conversation, so the models get them as text with the next request in that conversation that goes to
  them (until it's been quiet for `memory_minutes`). The audio still goes to Deepgram as above.
- **With `[home] local_first` too,** the request's audio stays on the machine while you talk: it's kept in memory,
  TARS's own rules (Silero VAD, then Smart Turn) say when the turn is over, and Vosk listens to the recording on the
  machine. Then:
  - **A house command Vosk hears** (in a recording of 8 s or less, the silence at its end included) sends nothing to
    any speech to text service: neither its audio nor its words. Done and answered as above, its words reach the
    models only as part of the conversation, later, if a request after it goes to them. Said as a follow-up or as the
    answer to "Did you call me?", it's no house command (the model decides those): its audio still stays on the
    machine, and the words Vosk heard go to the models as the request.
  - **Anything else** (not a command, longer than 8 s, or a recording Vosk couldn't listen to) is sent whole once the
    turn is over, the silence at its end included, to Deepgram's endpoint for recordings on `deepgram_host`; if
    Deepgram fails, to OpenAI's. With `[stt] provider = "openai"`, or no Deepgram key, it goes to OpenAI alone. From
    there the turn goes on as above: the models get the conversation, the voice the reply.
  - **What still goes out for a house command:** the voice (Cartesia) makes the reply lines from their text (the
    devices' names and each outcome, nothing anyone said) when they aren't on disk yet, at startup or on a wake, and a
    line missing from disk is said live, its text sent to the voice then. On the wake itself, before anything is
    heard, TARS connects to the models and the voice as it always does, sending nothing of the request. With
    `[backup]` on, the recording goes to the bucket like any request's.
- **With `[telegram]` on,** Telegram gets what's written and said in the household's chats with TARS, its replies
  there, and the reminders and things TARS sends to them ([TARS on Telegram](telegram.md#what-it-sends-telegram)).
  A voice message there goes to Deepgram (or OpenAI) to be written down, as a request at home does. TARS asks
  Telegram for new messages, so nothing at home is opened to the internet.
- **With `[home]` devices,** Home Assistant, the devices and an Android TV box are all on the home network. The
  models see only what the home tool answered, as part of the conversation; the TV's agent (OpenAI) also sees the
  TV's screen while it works a task. A plugin says what it sends: `examples/my_house` looks titles up on IMDb
  ([the house](home.md#what-leaves-the-house)).
- **With `[browser]` on,** for an errand: OpenAI gets the pages the browser works (their text, and now and then a
  screenshot), which can be the person's own accounts on those sites (an order history, a saved address), and reads
  a site's sign-in email for its code or link. The sites get what any visitor's browser sends them, and the logins
  TARS keeps for them, each only to its own site. The person's mailbox is read over IMAP, read-only, for sign-in
  emails from the site being signed in to. A one-time page for a missing login is served on this machine
  (`[browser] login_port`) while it waits, on the home network or Tailscale ([TARS's browser](browser.md#what-leaves-the-machine)).
- **A house recording session made with `--cloud`:** its takes go to Deepgram's endpoint for recordings when
  `tools/commands_bench.py --cloud` measures them, as the session's page told the person before they recorded. Every
  other recording session's takes stay on the machine: the bench leaves them to Vosk, and the backup doesn't copy them
  ([recording sessions](web-ui.md#recording-sessions)).
- **When the web UI's Status page is opened,** each service TARS uses is asked for something small with its key (a
  model, the voices, the key's or the bot's own details: no conversation, no tokens), and each one's public status
  page is read (nothing is sent to it).
- **With `[backup]` on,** your own S3 bucket gets everything TARS keeps: the recordings, the files it sent, and every
  six hours the database (transcripts and voice embeddings included), the voiceprints, the wake models trained on
  the household and `config.local.toml`, encrypted at rest ([backing up to S3](backup.md#what-it-sends-aws)). `.env`
  never goes.
- **Never, without `[backup]`:** the event log, the audio kept for learning, voiceprints, and anything else the web UI
  shows. The web UI is served from the same machine, and talks to nothing else but the Status page's checks and,
  with `[backup]` on, that bucket, to play a recording that's moved there.

## The web UI

`voice-assistant --web` is a separate process: a FastAPI server (`webui.py`) over the same database, serving the
React page built from `webui/` (committed as `src/voice_assistant/webui_static/`, so the Pi needs no Node). The
assistant writes and the web UI reads and edits (as does TARS on Telegram, when it's on): SQLite in WAL mode lets
them all work at once, and every change of more than one row is one transaction. Each runs as its own service, so a
crash in one never takes another down. The web UI is described in [the web UI](web-ui.md).

**A stream is never closed under the thread reading it.** A reply interrupted from another thread (you kept talking,
or it ran out of time) is hung up on instead (`hangup.py`): its connection is shut down, which wakes its reader at
once, and the reader closes it as it leaves. Closing it from the other thread would free its file descriptor while
the reader is still in it; the database, opened every few seconds, takes the freed number, and the reader's TLS
writes an alert into the database's first bytes, which makes it unreadable.

**Each process writes a heartbeat**, `voice_data/events/heartbeats/<name>.json`, every 30 seconds (`health.py`), and
the web UI's Status page reads them: a process whose heartbeat is older than three beats has stopped, crashed or
frozen whole, on a Mac as on the Pi ([the Status page](web-ui.md#the-status-page)). It's written from a thread of
its own, never touches the database, and one that can't be written costs a line in the log. The assistant and
Telegram read each other's too, with its pid: a one-off ("turn the heater off at six") is run by the one that
answers where it was asked while that one is running, and otherwise by the other ([once, later](skills.md#once-later)).

**With `[web] sign_in`, it needs a passkey** (`signin.py`, [signing in](web-ui.md#signing-in)); without it, it's
meant for the home network. Either way, it protects itself against the two ways a web page elsewhere could reach it
through someone's browser:

- **Host allow-list:** it only answers requests addressed to an IP address, `localhost`, `*.local`, `*.ts.net`, a
  single-label name (`tars`, the Pi's hostname) or a name in `[web] allowed_hosts`. Anything else gets 421, which
  stops DNS-rebinding attacks.
- **Same-origin changes:** a request that changes something (POST, DELETE) must come from the TARS page itself or a
  page at a name in `[web] allowed_hosts` (`npm run dev`'s page counts, its proxy passing its own address on);
  anything else gets 403, a page on another port of `localhost` included.

To use it away from home, put the Pi and the phone on Tailscale rather than forwarding a port.

**The web UI asks the assistant for one thing: takes.** A [recording session](web-ui.md#recording-sessions) records
on the speakerphone, which only the assistant holds, so the web UI asks it over a Unix socket in the event log's
folder (`control.py`): a line of JSON each way, readable by TARS's user only. The assistant records on its own
thread, between listening for its name (`takes.py`): a take asked for in the middle of a conversation is refused
rather than kept waiting, and the hold a session puts on the wake word lapses on its own. A wake test made for a
device is the exception: the page records on its own device and uploads each take, and the web UI only asks the
assistant to hold.

## Code map

The assistant is `src/voice_assistant/`:

| Area | Files |
|---|---|
| Audio in and out | `body.py` (the body the conversation hears and speaks through, and `LocalBody`, the Pi's), `bodylink.py` (a body on another machine over a WebSocket: [bodies](bodies.md)), `bodykeys.py` (pairing them), `audio.py` (mic stream, devices by name, playback: the devices need the optional extra `voice`, imported only where one is opened; the WAV helpers serve the chat side too), `effects.py` (the TARS speaker box), `echo.py` (the WebRTC echo canceller that takes TARS's greeting back out of what the mic heard), `mic_test.py` (the `--mic-test` meter), `phone.py` (a phone call, from Twilio, as a body: [calling TARS](phone.md)), `ringing.py` (the calls TARS makes), `calls.py` (a call's conversation, turns taken by Flux), `approvals.py` (what a call does only once it's approved in a chat) |
| Hearing "hey TARS" | `wake.py` (stage 1, push-to-talk), `verify.py` (stage 2), `versions.py` (trained pairs, which is in use, switching live) |
| Hearing when you're done | `stt.py` (Flux), `recorder.py`, `vad.py` (Silero), `turn.py` (Smart Turn, the fallback) |
| Understanding and answering | `stt.py` (Deepgram, OpenAI as backup), `llm.py` (Qwen with its own tools on Cerebras, OpenAI with its tools, the thinking model, and `Reply`, a turn's reply and its markers), `hangup.py` (stopping a stream from another thread without closing it under its reader), `toolbox.py` (the brain's tools, from whoever provides them, each saying what it may change), `speech.py` (sentence pipelining), `tts.py`, `phrases.py` (the short lines made ahead), `draft.py` (start early, speak late), `errors.py` (a service failing, told from a bug) |
| Reminders | `reminders.py` (the table, what's due, where it's said, what to say, the brain's tools), and in `assistant.py` saying them and hearing "got it" |
| Telegram | `telegram_menu.py` (the menu's commands and their cards of buttons, with no model), `telegram.py` (`--telegram`: the household's chats, posting reminders and what TARS sent, the Bot API, an errand's approvals, login links and codes) |
| The browser | `browser/` ([TARS's browser](browser.md)): `errands.py` (the `browse` tool and the queue of errands), `agent.py` (the loop), `brain.py`, `openai_brain.py` and `anthropic_brain.py` (its models), `page.py` (the page as the model reads it), `session.py` (steps on it), `gate.py` (what's never pressed without a yes), `money.py` (amounts, however written), `tools.py`, `login.py`, `login_page.py`, `codes.py`, `vault.py` and `mail.py` (signing in), `notes.py` (what it learns of a site), `trace.py`, `run.py`, `chrome.py` (TARS's own Chrome), `sprite.py` and `way_out.py` (that Chrome on a Fly Sprite, and its way out to the internet through home), `mcp_server.py` and `claude.py` (Claude Code as its brain); `telegram_errands.py` (an errand's questions and answer in a chat); `homenet.py` (what's at home, for the browser and the web UI) |
| The house | `home.py` (the `home` tool, its rules, the `Device` interface, loading plugins), `plugins.py` (a plugin's manifest, its grant and the context scoped to it, its own tools), `hass.py` (Home Assistant and its devices by domain), `androidtv.py` (an Android TV box over ADB, and the agent that works it), `found.py` (finding a device again when the router gives it another address, kept in `voice_data/found.json`), `volume.py` (TARS's own speaker as a device: its sound card's volume through amixer, or the Mac's), `commands.py` (house commands done on the Pi without the model, their replies made ahead, and Vosk hearing them offline), and in `assistant.py` saying how a task went (`Announcements`); a plugin's devices in its own module, like `examples/my_house` |
| Who's home | `routers.py` (the home network's routers, signed into as their own pages do it, and who's connected), `presence.py` (whose phone is whose, the rules, the board in the event log, the watcher, the `who's home` device), `doors.py` (a Nuki's lock actions over MQTT, someone opening the door from outside home at once, whose key is whose, learned, and the broker watched), `mosquitto.py` (TARS's own user on the household's Mosquitto, from the installer), and in `reminders.py` reminders following people to their chat (`ChatWhenOut`) and waiting messages said when they're home (`on_arrival`) |
| Who's talking | `speaker.py` (voiceprints), `clustering.py` (grouping voices), `enroll.py` (recording people at a terminal), `recording.py` (recording sessions: scripts, checks, takes), `takes.py` (the assistant's side of them), `control.py` (the socket the web UI asks the assistant over) |
| The main loop | `assistant.py` (the conversation, through its body: wake, listen, answer, follow-ups, errors, timing), `__main__.py` (the command line), `entrypoints.py` (what each option runs: the assistant, `--text`, `--web`, `--telegram`, `--backup` and the rest), `wiring.py` (each part made from `config.toml`, and the `Household`: the parts the processes share), `config.py` (`config.toml`, and `with_keys`, which cuts it down to the keys there are) |
| What's kept | `store.py` (database, audio, upgrades), `events.py` (wakes and labels), `conversations.py` (turns and sent things), `journal.py` (writes that never cost a reply), `usage.py` and `prices.toml` (what each call used of the paid services, and the cost: [usage](usage.md)), `files.py` (crash-safe writes), `backup.py` (`--backup`: to S3, making room, snapshots, lifecycle, bringing back) |
| Downloads | `models.py` (the small local models, on first use) |
| Checking a setup | `check.py` (`--check`: keys, devices, models, echo cancellation, voiceprints, the services and Telegram, voice, mic, storage, the web UI, Home Assistant and each device in the house, each router, the backup, and systemd's services) |
| Is it all running | `health.py` (heartbeats, today's counts, the services and their status pages, the machine: what the Status page shows) |
| The web UI | `webui.py` (server and API), `webui/` (the React page), `tools/webui_demo.py` (demo data) |

Each process starts the same way: `__main__.py` picks the option's entrypoint, which makes a `Household` from
`config.toml` and asks it for what it uses: the event log, who's home, the voiceprints, the reminders, the skills, the
feeds, the wishes and TARS knowing itself. Each is made when it's first asked for, once, so the web UI never loads what
the brain uses, and making one starts nothing: the process starts its own heartbeat, and only the assistant asks the
routers and listens to the doors. What each process makes its own way, the house (with its own way of saying things),
the brain and the errands, the entrypoint makes itself.

Around it: `training/` (the scripts that made the wake models, [training/README.md](../training/README.md)),
`tools/` (benchmarks: `latency_bench.py`, `turn_bench.py`, `wakeword_bench.py`, `verifier_bench.py`;
`capability_bench.py` and `router_bench.py` for the quick model's tools and hand-offs; `echo_bench.py` for echo
cancellation in the room; `commands_bench.py` for house commands on the Pi, on house recording sessions' takes),
`evals/` (whole conversations played through the brain, hand-offs followed through, [docs/evals.md](evals.md)),
`deploy/` (the Pi's install script and services, `home-assistant/`: Home Assistant in Docker, and `browser-host/`:
the browser's Fly Sprite, [on a Sprite](browser.md#on-a-sprite)), `examples/`
(plugins: one household's own devices, [examples/my_house](../examples/my_house/README.md)) and `tests/`.
