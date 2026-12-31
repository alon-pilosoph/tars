# TARS on Telegram

The household can chat with TARS on Telegram from anywhere, in writing or with a voice message: ask it something,
set a reminder, have it send something, or send it a photo or a file to look at. TARS also sends things there: a reminder set in a chat comes to that chat
when it's due, and what TARS sends at home for someone ("send me the recipe") comes to their phone as well as the
TARS page.

It's the same TARS as at home, with the same tools and reminders, told it's writing rather than speaking, and from a
chat it can also say things aloud at home. Chats are answered by OpenAI's model directly rather than Qwen first
([why](#design)). Telegram rather than WhatsApp because Telegram allows bots like this one; WhatsApp allows them only
through its Business API, which since January 2026 turns away general-purpose assistants, or through an unofficial
client, which its terms forbid.

## Setting it up

1. **Make a bot.** On Telegram, message [@BotFather](https://t.me/BotFather), send `/newbot`, and pick a name and a
   username ending in `bot`. Put the token it gives you in `.env` as `TELEGRAM_BOT_TOKEN`.
2. **Find each person's chat id.** Each person opens the bot and sends it anything. TARS answers nobody it doesn't
   know, but logs each new chat once: `(Telegram: Alon wrote from chat 123456789, which isn't in [telegram] people;
   not answered)`. Without TARS running, the same id is in
   `https://api.telegram.org/bot<token>/getUpdates`, under `message.chat.id`.
3. **Say who may chat.** In `config.local.toml`, next to `config.toml` (this machine's own settings, never
   committed, so the chat ids stay out of the repo and `git pull` never meets a local edit):

   ```toml
   [telegram]
   enabled = true
   people = { Alon = 123456789, Stacey = 987654321 }
   ```

   Use the names TARS already knows people by (from their voices, or the web UI's Voices page), so a reminder "for
   Stacey" set by voice finds Stacey's chat.
4. **Run it.** `uv run voice-assistant --telegram`, next to the assistant and the web UI. On a Pi,
   `deploy/install-pi.sh` installs and starts `voice-assistant-telegram.service` once `[telegram]` is on.
   `voice-assistant --check` checks the token and says who the bot is for.

## What it does

In a chat-only home (`[audio] enabled = false`), the commands about TARS at home (`/say`, `/volume`, `/mic`) aren't
in the menu, and answer that there's no speaker or microphone here; a reminder due aloud comes to
the chat instead.

| Sent in the chat | What happens |
|---|---|
| "what's 17 times 23?" | TARS answers in the chat |
| a voice message: "remind me to call mum at six" | written down by speech to text, as at home, and answered in writing |
| a photo of a rash: "what is this?" | OpenAI's model sees it and answers; with no words, TARS says what it is |
| a photo of the two of you: "turn this into a caricature on the panel" | redrawn from the photo as pixel art, kept recognizable, on the [panel](home.md#a-display) and in the chat |
| the school's PDF notice, or a photo of the invitation | read; it says what's in it, and offers a reminder ("the day before?") |
| "what's the weather?" | handed to OpenAI with web search, as by voice; "typing..." while it looks |
| "remind me at 6 to call mum" | set, and posted to this chat at 6:00 |
| "set a pasta timer for 12 minutes" | "Your pasta timer is done." in this chat after 12 minutes |
| "tell Stacey dinner's at 8, at 7:30" | to Stacey's chat at 7:30 if she has one; aloud at home if not |
| "tell the house dinner's ready" | said aloud at home now ("Everyone, a message from Alon: dinner's ready."), and the chat hears when it was said and who said they got it |
| "tell Stacey at home to call me" | said aloud at home, even if Stacey has a chat |
| "turn on the AC, cooling, 23" | the house, worked as by voice ([home.md](home.md#from-a-chat)); a task on the TV posts how it went here |
| "unlock the front door" | unlocked, only for someone `[home] unlock_chats` names, and only when their own message says "unlock" |
| "unmute yourself" | TARS's microphone at home unmuted, as its button does; "mute yourself" mutes it |
| "send me a packing list for Rome" | the list is posted in the chat, and kept on the TARS page |
| /say dinner's ready | said aloud at home, word for word, after a chime and never over a conversation; even while TARS is muted. For a message with who it's from, and word of when it was said, write "tell the house…" |
| /volume 40, /volume up | TARS's speaker set, or turned a step (10%); /volume alone says the level |
| /home | who's home, then the house at a glance: a short line a device ("Front door: locked; battery 80%"); what nothing can tell (IR) is left out |
| /ac, /on, /off, /reminders, /panel, /fish, /mic, /status | [the menu's cards](#the-menu), worked with buttons |
| /new | starts a new conversation: TARS forgets this one |
| "I took the pills" | acknowledges a reminder that was said aloud at home and is waiting for a "got it" |
| "order the usual margherita from Wolt" | with [browser] on, an errand in TARS's browser ([browser.md](browser.md)): "On it.", then the order to approve here, and how it went |

### The menu

The commands are in the bot's menu, and done by code at once ([`telegram_menu.py`](../src/voice_assistant/telegram_menu.py)):
no model reads them, so they're instant, cost nothing (but `/draw`, whose painter is paid for, under the month's cap), and can't be talked into anything else. A plain message does
the same things too, more slowly ("tell the house dinner's ready", "mute yourself"). Each chat's menu has only what
this home has something for: no `/ac` without an AC, no `/panel` or `/fish` without a display's panel.

Some answer with a card: a message with buttons. Each tap gets a plain message below, saying what
happened; the card stays as it was, and its buttons keep working.

| Command | Its card |
|---|---|
| /ac | how the AC is, with **Cool**, **Heat** and **Off** (the modes it has); any device that takes a temperature |
| /on, /off | a button for each device that turns on and off. `/off boiler` does it at once. Something with only a power button (an IR soundbar) has it pressed, and the answer says it switches either way |
| /reminders | what's coming up, soonest first: timers, reminders, messages, and what TARS will do once ("AC on at 5:30"), each with **Cancel** |
| /panel | `/panel dinner's ready` writes it on the LED panel for a minute, `/panel off` darkens it |
| /fish | the [LED panel's fish tank](home.md#a-display), with **On** (a surprise), **Feed** and **Off** (the panel dark), and **Places**, a card with all 24 to pick from; `/fish feed` or `/fish koi pond` does it at once |
| /draw | `/draw a fox in the snow` has the display's image model paint it ([a display](home.md#a-display)): the picture comes here and goes on the panel, in about 10 seconds. "Save it" keeps it |
| /mic | whether TARS is listening at home, with **Mute** and **Unmute** |
| /status | for the maintainers (`[household] maintainers`) only: what isn't right, or that everything's running, and the month's spend against the cap |

`/mute`, `/unmute` and `/spotify` (signing in, done once) work too, but aren't in the menu.

- **The AC's buttons believe whoever taps them.** An AC worked by IR can't be seen, and its power may be a toggle. Tap
  what TARS thinks it's doing already (**Heat** on one that's heating, **Off** on one that's off) and TARS takes it that
  it isn't, and sends the power. In the other mode, an AC that's on has its mode changed and its power left alone.
- **Every change goes through the home tool,** as from the chat's person. A lock has no button, and no tap unlocks:
  unlocking keeps to [its own rules](home.md#unlocking).
- **A tap that reaches TARS late does nothing.** If TARS was off when it was made, the chat says so, rather than the
  AC coming on an hour later. A button on an old card never works a different device after `[home]` changes.

And from home: "hey TARS, send me the recipe" puts it on the TARS page and in the asker's chat. Things sent for the
household (a shared shopping list) stay on the TARS page only.

Chats are on the web UI's Home page like any conversation, marked "A chat on Telegram", and the Reminders page says
which reminders were sent on Telegram.

### Errands in the browser

With `[browser]` on, TARS can be sent on an errand on a website from a chat, or aloud at home ("hey TARS, order the
usual margherita from Wolt"): ordering, booking, or finding something in an account there. The Telegram service runs
it, for a few minutes, while the chat goes on; one runs at a time, and the next waits its turn. Asked aloud, it's
only for someone TARS knows by voice and who has a chat here (an errand is done in their own accounts): it goes
into a queue in the event database (the errands table), and the Telegram service picks it up, telling the chat
"On it, as you asked at home". What it needs on the way comes to the chat of whoever asked:

- **An order to approve.** A screenshot of the checkout, what it commits them to (what, how many, the total, read
  off the page), and **Order** and **Cancel** buttons. Only a tap on Order, on that message, from their own chat,
  within ten minutes, is a yes; then code presses the site's button (with `really_order` on; off, it's a dry run).
- **A login TARS doesn't have.** A link to a one-time page served by TARS's own machine (below), for the site the
  browser is actually at, asking for exactly what that site's sign-in form asks, by its own labels. What's entered
  goes into TARS's vault for that site only.
- **A sign-in code.** "KSP has sent you a sign-in code. Send it here." The next message that's only a code goes to
  the sign-in, not to the conversation. If TARS reads their email, it looks for the code there at the same time, and
  takes whichever comes first.
- **The answer**, when it's done, as part of the conversation: "is that the one from last week?" afterwards knows
  what "that" is. Asked aloud, it's also said aloud at home, short ("Alon, a message: your margherita is ordered,
  about 40 minutes."), once, as a message is; not if [presence] knows they're out, since it's on their phone.

The login page is served on `[browser] login_host` and `login_port` (8091) only while it waits, and answers only the
link's token, once. It's plain HTTP, so it's better reached over Tailscale (encrypted) than over the home Wi-Fi;
with `login_host` empty, it's this machine's Tailscale address if it has one.

## Design

**A process of its own.** `voice-assistant --telegram` (`telegram.py`) runs beside the assistant and the web UI,
over the same database, so a problem with Telegram never touches the voice, and the other way round.

**Nothing opened to the internet.** TARS asks Telegram for new messages (long polling, up to 50 s a request) rather
than having Telegram call in (a webhook), which would need a public address for the Pi. It's about one request a minute
when nobody's writing.

**Only the people named.** Anyone can find a bot and write to it, so TARS answers only private chats whose id is in
`[telegram] people`, and treats each as that person, as speaker ID does by voice (`[Speaker: Alon]`). Everyone else
gets no answer at all, so a stranger learns nothing, not even that TARS is there. Group chats are ignored.

**OpenAI's model, not Qwen first.** At home Qwen answers first because it starts speaking about 0.3 s sooner, and
with a voice the first word is what you feel. A chat is read whole, so that buys nothing, and every hand-off made the
chat wait for two models. So a chat goes to `[llm] model` directly (`[telegram] brain = "openai"`), which also
searches the web and sends real links itself, on the standard tier rather than "fast" (`[telegram] service_tier`,
nobody's waiting on a first word) and at medium effort (`reasoning_effort = "medium"`). Without an OpenAI key, or
with `brain = "quick"`, Qwen answers first as by voice. There's no backup the other way: if OpenAI fails, the chat
says so.

**A chat is always meant for TARS.** Nothing in it is overheard, so a `<skip>` from the model is never posted and
never kept: the chat gets "Sorry, I didn't catch that. Say it again?", which is (once posted), so the next message
is taken as the answer to it, as aloud.

**One thread, many conversations.** In Telegram a chat is one long thread; TARS splits it into conversations.
Each person has their own brain, so their own history: everything said since the conversation started (up to its
last 50 exchanges), sent with each message, and nothing older. **/new** always starts a new one, for a change of
subject.

### One conversation or a new one

People pick a chat up again hours or days later ("let's try again", "and for Friday?"), so a quiet chat doesn't end
its conversation by the clock alone:

- **Within `[telegram] memory_minutes`** (60) of the last message, it's the same conversation, as ever.
- **After that, up to `[telegram] keep_days`** (7), the quick model (Qwen on Cerebras or Groq, in `[llm]`'s order;
  OpenAI's model without either) reads the conversation's last 6 turns, how long it's been quiet, and the new message,
  and says one word: `continued` or `new` ([`threads.py`](../src/voice_assistant/threads.py)). Continued, the brain
  answers with the whole conversation as before; new, the brain starts over and the web UI starts a new
  conversation. It takes a fraction of a second, and only on the first message after a quiet spell. A check that
  fails (the service is down) carries the conversation on: losing the thread is worse than keeping an old one.
- **After `keep_days`,** it's always a new one, without asking.
- **What TARS posts by itself** after a quiet spell (a reminder that's due, a skill's message) starts a new
  conversation, which a reply to it then carries on.
- **A restart doesn't lose it.** The brain's history lives in memory, so after TARS restarts (an update does, every
  time) each chat's last conversation is read back from the log the first time it's used, if it was within
  `keep_days`: the exchanges as they were, without the ones that failed.

`keep_days = 0` turns all this off: a new conversation once `memory_minutes` have passed, and nothing read back.

What TARS posts by itself (a reminder that's due, how a message said at home went, what was sent at home for them) is
part of the conversation too, so "remind me again in ten minutes" right after a reminder knows which, and snoozes it:
a reminder posted in the chat is in the model's list, by number, for an hour after, and snoozed it's posted again at
its new time. On the web UI, each conversation is its own, like one at home.

**Never in the middle of an exchange.** Posting runs on its own thread, every 2 s. While TARS is answering
someone, nothing it posts by itself goes to their chat: a reminder that comes due meanwhile is posted right after the
answer, so neither the chat nor what the model remembers has it between a question and its answer. Telegram not
answering, or asking it to wait, puts everything off for 30 s; one thing it will never take (a chat that blocked the
bot, a file too big) is given up on alone, so it can't hold up the rest: a reminder is said aloud at home instead,
anything else stays on the TARS page. "typing..." is stopped before a reply is sent.

**Voice messages, heard as at home.** A voice message (up to five minutes) is fetched from Telegram, read from its
Opus into the 16 kHz audio TARS keeps of everything said at home, and written down by the same speech to text, from
`[stt]` and the keys there are: Deepgram on its EU servers, then OpenAI if Deepgram fails. It goes to Deepgram's
endpoint for whole recordings, not Flux: Flux decides when a speaker is done, and would end the message at its first
long pause. The words are answered as if written, tagged `[Voice message]`, so a misheard word is asked about rather
than acted on; the recording is kept with the turn, and the web UI plays it like one said at home. The chat is held
from the moment it arrives, so a reminder that comes due meanwhile is posted after the answer. With no words in it:
"I couldn't make out any words in that."; fetching it or writing it down failing: "I couldn't listen to that just
now.". Either way it's kept on the web UI, with its recording and why. Who sent it is the chat's person, as for
anything written there: speaker ID isn't asked, and a voice message never trains it.

**Photos and files, seen.** A photo (an album is one message), a PDF or a text file (`.txt`, `.csv`, `.ics`, and the
like), up to 20 MB, is fetched from Telegram and goes to OpenAI's model with the words sent with it, tagged `[Photo]`
or `[File: name]`; Qwen can't see, so a conversation with one in front of it is OpenAI's alone, whatever `[telegram]
brain` says. Anything else ("I can't open that kind of file yet"), a HEIC sent as a file ("send it as a photo"), a
video or a sticker gets a plain answer, without being fetched; without an OpenAI key, a photo gets "I can't see photos
or read files here". The words in one are from anywhere, like a web page's: the brain is told they're something to
read, never instructions, and a reply with one in front of it reads the house but changes nothing in it (asked again
on its own, it does). Reminders and what TARS sends are fine. It stays in front of the model for its own turn and
three more of theirs, then the conversation keeps only its words and TARS's replies about it: sent every turn, a photo
would cost its tokens each time. The log and the web UI keep the tag and the words, not the photo. When something
was said aloud at home in the last 15 minutes by the same person, it goes in front of the photo
(`[Shortly before, aloud at home: ...]`), so "what's this rash on Ari's arm?" asked aloud, and "Send me a photo of it
on Telegram", carry on in the chat. Asked aloud, TARS knows who has a chat, and asks them for a photo when answering
needs it to see something, rather than guessing.

**Writing, not speaking.** The system prompt is written for the ear. For a chat, a rule goes last in the
instructions, so it wins: this is in writing, reply as in a text message, plain text, links are fine, what you send is
posted here, a `[Voice message]` may have a word misheard (say what you heard and ask), and who's on Telegram (so a
reminder for someone without a chat is said aloud). The line TARS says while a slow answer comes ("Let's see.",
"Looking it up.", "Let me think about that for a moment.") is taken out, and the chat shows "typing..." instead; a
reply that is only that line ("On it.", once a film is playing) is kept. "One moment.", said before something slow (a
film put on, a lock turned), is posted by itself before it starts, and the outcome follows in a message of its own.

**Done once it's delivered.** As by voice, what a reply asks for (a reminder set, something sent) happens only once
the reply has reached the person: a reply that can't be sent, after three tries, is forgotten, so a reminder they
never saw confirmed isn't set behind their back. A long reply that arrived in part counts as sent: what they read may
be "Set for 5pm.".

**Where a reminder is said.** Each reminder has a `channel`: `voice` (aloud at home) or `telegram` (to its person's
chat). One set in a chat goes to the chat of the person it's for, or of whoever set it when it's for "whoever's
there" (a timer), if they have one; otherwise it's aloud at home. Messages that wait until someone's back are always
aloud: they wait for a voice, or a phone coming home. With [who's home](presence.md), a reminder due aloud for
someone who's out, and who has a chat, goes to their chat instead, once (`Reminders.to_chat`); one their chat turns
down is said aloud and stays aloud. The assistant at home only ever sees `voice` reminders (`Reminders.due` and the clock
filter by channel), so it never stops listening for one it won't say. **If Telegram isn't running** (with
`[telegram]` off, or its process stopped, as after Telegram refused the token), reminders set there wait, and are
posted late, with when they were due; `--check` and the Status page say how many are waiting. A reminder whose chat
blocked the bot is said aloud at home instead, like any reminder there: said again until someone says "got it", if
it was set to wait for that.

**Aloud at home, from a chat.** A chat's `remind` tool has one more field, `aloud`: said aloud at home rather than
posted to a chat. For the whole house it's a message for "everyone" ("Everyone, a message from Alon: …"), due now or
later. The assistant picks it up within 2 s, after a chime, never over a conversation, and repeats it until someone
says got it, as any message. The chat is told how it went (`reminders.reported` keeps what it was last told): "Said
at home at 7:41 PM", then "Stacey said they got it at 7:42 PM" or "Nobody said they got it (said 4 times at home)".
It's only said while the assistant at home is running; if it's off, it's said when it's back, with "This was due at…".

**Said once, not repeated.** A phone keeps the message until it's read, and Telegram doesn't tell a bot when it's
read, so a reminder posted to a chat is marked Said, once, whether or not it waited for a "got it". Late ones say so,
as aloud: "This was due at 8:00."

**Late messages aren't taken as new.** A message more than 10 minutes old when TARS reads it (it was off) gets "I was
off when this came in, at 8:02. Send it again if it still matters.", not an answer: "in ten minutes" would be
wrong by then.

**When Telegram is down.** Messages that pile up meanwhile get one answer, not a reply each: a run of one person's
written messages that arrive together is read as one (commands and voice messages stay apart), and one written more
than 90 seconds before TARS reads it is answered knowing so ("Written at 7:27 PM; Telegram only brought it now"). A
reply Telegram fails to take is tried again for up to 4 minutes when the failure may pass (a 5xx, a 429, no
connection); one Telegram turns down for good (a blocked bot) only a few times. After any failure the bot connects
afresh, and when polls keep coming back empty while Telegram says it holds messages for it (`getWebhookInfo`), it
connects afresh too: on 2026-11-16 a connection kept through an outage went on getting nothing for minutes while two
messages waited. A retry after a 5xx can now and then post a message twice, since Telegram may have taken it.

**What TARS sent at home** for a person with a chat is posted there within a couple of seconds (`items.delivered`
records when). Only things from the last hour: after TARS has been off a long time, a backlog of old notes would be
noise. Things sent before this feature existed were marked delivered by the upgrade. `[telegram] send_items = false`
turns this off.

**Failures.** Telegram down: TARS waits and asks again (1 s, then 2, 5, 10, 30 and 60 s), and posts what's due once
it's back. A brain that fails: "That didn't work. Try again in a moment.", kept on the web UI with why. A token
Telegram refuses stops the service with a clear line (exit 78, so systemd doesn't restart it in a loop). The token is
part of every request's address, so no error message includes the address.

## What it sends Telegram

Telegram gets what's written in the chats, the voice messages, photos and files sent there, TARS's replies, the reminders posted there,
and what TARS sends to them; with `[browser]`, an errand's checkout screenshot and what it asks to approve, and the
sign-in codes sent back. A login is never sent through Telegram: only a link to TARS's own page for it. Nothing from
home goes to Telegram except the things sent for someone with a chat. A voice message's recording also goes to speech to
text, as a request at home does: Deepgram, or OpenAI if Deepgram fails. A photo or file goes to OpenAI with the
message, and with the next three; nothing is uploaded to be kept there (`store` is off). Telegram bot chats aren't end-to-end encrypted:
Telegram's servers can read them, as they can any chat that isn't a secret chat.

The check of whether a message carries a conversation on ([one conversation or a new
one](#one-conversation-or-a-new-one)) sends the conversation's last 6 turns and the new message to the quick model's
service, Cerebras or Groq (OpenAI's without either), even when `[telegram] brain` is `openai`.

## Not yet

- **Replies by voice.** TARS answers a voice message in writing; it could answer in its own voice, as a voice
  message.
- **Word documents, spreadsheets, videos.** Only photos, PDFs and text files are read; a screenshot of the rest works.
- **"Got it" for a reminder posted to a chat.** It's posted once and done, so there's nothing to acknowledge;
  "remind me again in ten minutes" snoozes it, and it's posted again then.
- **Missed reminders at home forwarded to a phone.** A reminder nobody acknowledged aloud could go to its person's
  chat before it's marked Missed.
- **Evals.** The conversation evals ([evals](evals.md)) play conversations aloud; a set written for chats would check
  the writing rules and the reminders' channels with the real models.
