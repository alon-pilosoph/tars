# The web UI

The household's window into TARS: what was said, what TARS sent, the wakes it wasn't sure about, the reminders it's
holding, the voices it has heard, and whether it's all running. It runs on the same machine as the assistant (`voice-assistant --web`) and is
opened from a phone or laptop on the home network. It is a React app over a small FastAPI API, its build is
committed so the Pi needs no Node, and it is covered by unit tests, an end-to-end check against a real backend in CI,
and screenshot tests. The design came from Claude Design (the Day journal direction, in the Linen and ink blue
palette).

## Pages

| Page | What's there |
|---|---|
| **Home** | What TARS sent since the last Refresh, then conversations by day, newest first: who spoke (by voice, or in a [Telegram](telegram.md) chat, marked as one), what they said, what TARS answered and the things it sent, and where an answer failed. Rate an answer with the thumbs (on a phone, open the conversation for Good and Bad; the list shows only a rating already given), play what was said, name an unknown voice. Tap a conversation to open it: the recordings with a player, Fix text for a misheard transcript, Good and Bad, what TARS sent, how long each answer took and which model wrote it, what TARS heard, and Copy, "Not meant for TARS", Who was talking and Delete. With two or more named people, a filter by person. |
| **Sent** | Everything TARS sent (links, notes, lists, files), New first, filterable by person or Household. The whole house sees the same list, whoever's signed in. Opening, copying or ticking something marks it seen; it stays under New until the next Refresh. |
| **Review** | The wakes the double-check turned down although it heard the name ("hey tars", "guitars"): the one place it may be wrong in a way only a listener can tell, a handful a day. Everything else settles itself, from what happened next ([self-learning](self-learning.md#labels-mostly-automatic)), and a wake nobody answers goes with its audio after `keep_audio_days`. Play what woke it; answer "hey TARS" or "Not it". TARS's own guess is highlighted, and "Agree with all" answers every one it guessed with its guess, leaving your own answers and the ones it has no guess for. Filter by its guess (Thinks yes, Thinks no, No guess, each with how many) to find the one "hey TARS" among a hundred nos; "Agree with all" then answers only those shown. **Listen** plays those waiting one after another, each under TARS's guess with the clip's progress: one left to play to its end takes the guess and the next starts, a tap gives the other answer, one with no guess waits for an answer, and Back takes the last answer back. Only a clip that really played to its end with the page in view counts: hiding the page pauses it. |
| **Reminders** | Every timer, reminder and message: what TARS will say, for and from whom, how it was set (by voice, on this page or on Telegram), whether it's posted to a Telegram chat rather than said aloud, and where it stands (due, ringing, said 2 of 4 times, acknowledged by whom and how, missed, stopped). Got it or Turn off, Again in 10 min, Stop, and a form to set one, at a time or until someone TARS knows by voice (or by phone, with [who's home](presence.md)) is back. The tab counts what's waiting for a got it. |
| **Devices** | What TARS works in the house, by name ([adding a device](home.md#adding-a-device)): what each is, its Home Assistant entity, the skills that use it, and who had it added. Rename one or take it out (with sign-in, maintainers only); a lock is only changed by hand. Adding is by talking to TARS. |
| **Skills** | What TARS was taught by talking ([skills](skills.md)): every skill, everyone's and each person's, with what it does, what it's for, and when it runs by itself (a time, or someone coming home, a device changing); and what skills did by themselves lately, and why. Pause or resume one that runs by itself, delete a skill, or put back one TARS stopped asking something in. Teaching and changing are by talking to TARS, so there's no form. |
| **Memory** | What TARS knows about each person and the household ([memory](memory.md#the-memory-page)), but for the private: said or guessed, when, and what it came from. Edit, forget, or never learn again. |
| **Panel** | With an [LED panel](home.md#a-display) (a display with `host`): the panel itself, drawn LED by LED, every LED off until there's a photo. Choose a photo (the phone's camera roll, or the computer), or paste one (on a phone, hold the panel for the phone's own Paste; on a computer, Cmd+V or Ctrl+V anywhere on the page; the page says which), and frame it in Move and scale: on a phone full screen, as the phone's own photo picker does, on a computer a dialog; the photo is sharp in the square and dimmed around it, dragged and pinched (or scrolled, or the slider, or the arrow keys, + and −, 0 to reset; a double tap resets too) into place, always filling the square, with how the panel will show it beside. Choose, then Show on the panel: it's up for 15 minutes, or until something else is, and the last picture, so "save it" keeps it and "show the photo again" brings it back, by voice. Adjust frames it again from where it was; Turn the panel off darkens it. Only the framed square is sent, never the whole photo. The page says when the panel is off by its own buttons (Turn the panel off reads "The panel is off") or isn't answering. **Draw**, beside Photo, makes the panel a canvas: draw on it with a finger or the mouse, in nine colours that read well on LEDs or the eraser, Fine, Medium or Thick (1, 2 or 4 LEDs, square as the panel's are), with Undo (Cmd+Z or Ctrl+Z too) and Clear. Each stroke is on the real panel as it's drawn: the page sends the newest drawing whenever the last one has landed (about 50 ms at home), never a queue, so it catches up rather than lagging; a second after the last stroke it's up for 15 minutes like any picture, and the last picture, so "save it" keeps it. Switching between them keeps the photo and the drawing as they were. **Fish** makes the panel a [fish tank](home.md#a-display): the 24 places as small moving pictures, tapped to go there, with Surprise me, Feed the fish and who's in it; the page's panel is the real one, live, a few looks a second. Turned on by voice, it's there too. |
| **Voices** | The people TARS knows by voice, never anonymous voices. On top, "Who said this?": one recent request at a time that TARS can't place (two weeks back, ten at a time), with its guess; tap a name, Someone else, TV or radio, or Not sure, and the next one comes. Each answer is final, never asked again. Under each person: in each room, how well TARS knows them (five requests there and it does); the few of theirs that don't sound like the rest, to confirm; how to teach TARS their voice; and their requests, each with "Not them". Add someone. The voiceprints are rebuilt each night, once for all the day's answers, with the nightly look at memory ([people](../src/voice_assistant/people.py)). |
| **Models** | What listens: this machine's microphone and each body, with the wake model it hears "hey TARS" with (a body like the Atom runs its own, in its firmware, changed by flashing it; its wakes are double-checked here) and how many wakes it had and answered in the last week. Then this machine's wake model and double-check in use and how they tested, the labeled wakes waiting to be learned from, and the version history, where "Use this" switches back. Training itself runs on a bigger machine. |
| **Status** | Whether each part of TARS is running (the assistant, the web UI, Telegram), since when and which version; the day's wakes, answers and failed answers; each cloud service TARS uses, asked with TARS's own key, beside what the service's own status page says, and Home Assistant when `[home]` uses it; with `[presence]`, how each router last answered and who's home; how the backup's last pass went, and its timer, when `[backup]` is on; and the machine: CPU, load, memory, temperature, the Pi's power and heat warnings, storage and uptime. |
| **Talk** | TARS from this page, on a phone or a laptop, with `[bodies]` on ([talk](#talk)): tap, ask, hear it answer here. |

On a phone the pages are tabs along the bottom, Skills, Memory, Panel, Voices, Models and Status sit under the ⋯ at the top, and menus and
dialogs open as sheets from the bottom. The tab title counts what's new: "TARS (3)".

In a chat-only home (`[audio] enabled = false`: no microphone or speaker, TARS only on Telegram and here), the pages
about hearing aren't there: no Review, Voices or Models, and a link to one opens Home. Nothing is recorded there, so
conversations have no recordings to play, and the Status page doesn't expect the voice assistant.

| Home | Review, on a phone |
|---|---|
| ![Home](screenshots/home-desktop.png) | ![Review on a phone](screenshots/review-phone.png) |

Every page, on desktop and phone, is in [`screenshots/`](screenshots/) (the demo data, made with
`npm run screenshots`).

## Recording sessions

They record audio, so not with `[learning] log_events = false`, which says not to.

A page of its own, opened from a link TARS sends, that has one person say a list of phrases into TARS's own
speakerphone, one at a time: their voice, so speaker ID knows them from the start, or the house's commands, for
measuring [house commands on the Pi](home.md#house-commands-on-the-pi) on the household's own voices: each thing each
device does, asked the way people ask, from across the room and quietly too, words that name a device without asking
for anything, and plain requests. `voice-assistant --record-session voice|house --for NAME`
makes one and sends its link to NAME's Telegram chat (or prints it). The link is the session's only key, and works for
a day (a wake test's, a week) or until its person taps Finish.

A third kind, a wake test (`--record-session wake --for NAME`), is "hey TARS" as it's really said, for measuring
wake models on real microphones ([wake word](wake-word.md#measuring-on-real-microphones)): close and from across the
room, softly, run into a request, over the TV and over other people, and lookalikes it mustn't wake to ("hey cars",
"guitars"). Made with `--device NAME` (`--record-session wake --device "Alon's phone" --for Alon`), it's recorded on
the device the link is opened on instead of the speakerphone: the page asks for the microphone, beeps, ends each take
at a pause the way TARS does, and uploads it (a take from across the room counts down four chimes first, so the
device can be put down), and the session adds three minutes of the room with the TV on, for how
often a model wakes to nothing. The device keeps its own echo cancelling and noise suppression, as a real one would.
`--weak-spots` makes a shorter one of only what wake models do worst at: 30 takes from across the room and 30 over
other people talking, each with eight lookalikes said the same way, so one take is about 3 points instead of 8-12.
A browser only lets a page use the microphone over HTTPS, or at localhost on the same machine, so a phone needs
[HTTPS](#signing-in) for it. A wake test's takes stay on TARS and only ever test a model, never train one.

Where the recordings go is said on the first page, before anything is recorded, and again at the end. A voice
session's, and a house session's by default, stay on the Pi: none is sent anywhere (the backup doesn't copy them
either). A house session made with `--cloud` (`--record-session house --cloud --for NAME`) says instead that its
recordings are kept on the Pi and that, when they're measured, each one is also sent to Deepgram, a speech to text
service in the cloud, to compare how it hears them; the Telegram message says so too. Only such a session's takes are
ever sent: `tools/commands_bench.py --cloud` leaves every other session's to Vosk on the Pi
([measuring house commands](home.md#house-commands-on-the-pi)).

Each phrase is shown as it should be said, with how to say it ("From across the room", "Quietly"). A tap, a beep from
the speakerphone, and TARS records until you stop talking (or a second tap). Each take is checked straight away, and
one worth doing again says why: nothing heard, too quiet, too loud, cut off or too short. Hear it back, redo it, or
go on. A phrase can be left for later (no TV on, nobody around to talk): the page comes back to it at the end, which
offers what's left before Finish, and the link keeps everything until then. Tapping the phrase count opens all of
them, grouped as they're said, each recorded, worth redoing, left for later or not yet: any can be heard, redone or
recorded from there. While the page is open TARS doesn't listen for its name (a phrase can say "hey
TARS"), what's due is still said between takes, and three minutes after the page last asked for anything it listens
again by itself. A session left halfway carries on where it stopped. When a voice session is finished, its good takes
(at least five) become the person's voiceprint on the speakerphone. Its sentences are plain talking, in a normal
voice, close to the mic: nothing from across the room, quiet, or over the TV.

| The phrase, before a take | A take that needs doing again |
|---|---|
| ![A phrase to record, on a phone](screenshots/record-phone.png) | ![A take too quiet, on a phone](screenshots/record-problem-phone.png) |

The assistant does the recording, since it holds the speakerphone: the web UI asks it over a socket in the event
log's folder (`control.py`; [architecture](architecture.md#the-web-ui)), and keeps the takes in the event database
with their audio (`recording.py`).

## Design decisions

### Nothing moves by itself

**Constraint:** a card must never jump out from under your finger. So the page only changes when someone asks it
to. There's no polling and no refresh on focus: the **Refresh** button (and reloading the page) is the only thing
that brings in new conversations and wakes, and the only thing that moves finished items: seen things leave Home's
strip and Sent's "New", answered wakes move from "To check" to "Reviewed". Your own taps update what they touched and
nothing else.

In code this is one snapshot of ids taken at each Refresh (`store/load.ts`): reloads after an action only update
what the snapshot showed. Changes go to the server one at a time, in the order they were made, and a reload waits
for them, so two quick taps can't arrive out of order and a Refresh never reads what was there before your last
tap. The Status page loads its own data when it's opened, and with Refresh while it's open.

### Guarded by host and origin, and by a passkey

The server only answers to local addresses and names, Tailscale names and `[web] allowed_hosts` (421 otherwise), and
only accepts changes from its own page or a page at a name in `[web] allowed_hosts` (403 otherwise). That closes the
two ways a page elsewhere could reach it through someone's browser ([how](architecture.md#the-web-ui)). With sign-in
off, anyone on the home network can use it; with it on, only someone signed in with a passkey ([signing
in](#signing-in)). Either way Sent is one list for the whole house: a session says who's looking, not what they see.

## Signing in

With `[web] sign_in = true`, every page and API needs a session, made with a passkey: a key pair kept by the phone or
computer (its Face ID, fingerprint or PIN unlocks it), which signs a fresh challenge from TARS to sign in. There's
nothing to type and nothing a look-alike page could reuse: a passkey only answers the name it was made for.

| What | How |
|---|---|
| First | `[web] sign_in = true` ([HTTPS first](#signing-in)) and a restart of the web UI: an invite's link opens only once sign-in is on. The web UI is closed to everyone until they use theirs |
| A first passkey | `voice-assistant --web-invite Stacey`: a one-time link, sent to her Telegram chat if she has one (printed otherwise), good for a day. Opening it and tapping **Make a passkey** makes one and signs her in. |
| Another device | another invite, opened there; a person can have several passkeys |
| Signing in | **Sign in with a passkey** on `/sign-in`, where any page sends someone with no session; the phone offers the passkeys it has for TARS |
| A lost phone | `voice-assistant --web-sign-out Stacey`: signed out everywhere, her passkeys forgotten and her unused invites voided; then a new invite |

The session is a cookie that no script can read (HttpOnly), that no other site's page sends (SameSite=Strict), sent
only over HTTPS when the page is HTTPS (Secure), and good for 30 days. Kept in the database: only a hash of each
session and invite token, and each passkey's public key (`web_sessions`, `web_invites`, `passkeys`).

Without a session, everything answers 401 but the sign-in pages, the page's shell and its built files (which hold no
data), and recording sessions, whose links carry their own token. A page sends someone without one to
`/sign-in?next=<where they were>`, and signing in takes them back there, but only to a page of TARS itself: `next` is
resolved as the browser would, and anything on another site (`https://...`, `//...`, `/\...`, which the browser reads
as `//...`) or not a page at all (`javascript:`) goes to Home instead.

`tests/test_signin.py` walks every route and fails if one answers without a session, so a new one can't forget it. It
also fails on a kind of route it doesn't know how to ask, and on a websocket that lets anyone in: the session check is
HTTP middleware, which websockets don't pass through, so a websocket would need a check of its own (the web UI has
none today). The ceremonies are tested against a software passkey: a wrong origin, a replayed challenge, a passkey
TARS doesn't know, a used or day-old invite are all refused. And `checks/signin.spec.ts` signs in for real, in
Chromium with a virtual authenticator for the passkey ([the checks](#the-checks)).

**HTTPS first.** Browsers make and use passkeys only on HTTPS pages (or `localhost`). On a Pi on Tailscale:

```bash
sudo tailscale cert --cert-file /home/<user>/voice-assistant/tls/cert.pem --key-file /home/<user>/voice-assistant/tls/key.pem <pi-name>.<tailnet>.ts.net
sudo chown -R <user> ~/voice-assistant/tls
```

```toml
[web]
sign_in = true
tls_cert = "tls/cert.pem"
tls_key = "tls/key.pem"
link = "https://<pi-name>.<tailnet>.ts.net:8080"
```

Tailscale's certificates last 90 days: run the same `tailscale cert` again before then. A passkey belongs to the name
the page was opened by: one made at `https://<pi-name>.<tailnet>.ts.net:8080` works there, not at `homepi.local`, so
always use that address (`link` makes TARS's own links use it; with HTTPS, `--web-invite` won't make a link without
it). `--check` says whether sign-in is on, and fails if it's on without HTTPS, or `link` isn't an `https://` name.

### From outside the house

Away from home without Tailscale, the page can be reached through a Cloudflare Tunnel, behind Cloudflare Access, so
two locks stand in front of it and nothing at home listens to the internet (`cloudflared` dials out):

1. **Access first.** In Zero Trust, a self-hosted application for the name (say `home.example.com`), with one Allow
   policy listing the household's emails; Cloudflare's one-time email code is enough as the login. A long session
   (a month) keeps it from asking every day: the passkey still guards every page behind it.
2. **Then the route.** On the tunnel, a published application from that name to `https://localhost:8080`, with
   *Origin Server Name* set to the Tailscale name (`<pi-name>.<tailnet>.ts.net`) so the tunnel checks TARS's own
   certificate, and *Protect with Access* on (the team name and the application's AUD tag), so the tunnel itself
   refuses a request without Access's token, whatever the DNS says.
3. **TARS.** The name in `[web] allowed_hosts` (anything else is still answered 421), and `link` set to it, so
   invites and TARS's links work from anywhere:

```toml
[web]
allowed_hosts = ["home.example.com"]
link = "https://home.example.com"
```

Passkeys are per name, so everyone makes one at the new name (`--web-invite`); those made at the Tailscale name keep
working there.

4. **The Talk page.** Its audio goes to the body listener on a port of its own ([Talk](#talk)), which a tunnel that
   carries one name doesn't reach. So the tunnel gets a second route on the same name, *above* the first (routes are
   matched in order): path `^/talk-link$` to `https://localhost:8767` (the listener's secure port, `[bodies]
   secure_port`), with the same Origin Server Name and Access settings. And `[web] talk_path = "/talk-link"`: a Talk
   page opened by a name in `allowed_hosts` then asks for its link at `wss://<that name>/talk-link`, where Access's
   cookie goes with it, rather than on the port; by the Tailscale name, or at home, it still uses the port.

### A committed build

`npm run build` writes the page into `src/voice_assistant/webui_static/`, which is committed, so the Pi runs the web
UI with Python alone. The build ends by writing `source.txt` beside it, a hash of everything in `webui/` it was built
from (tests aside), and CI fails if that hash isn't the source's, so the build can't drift from the source. CI then
builds it again, for the end-to-end check. The hash, not the built files, is compared: a registry mirror a patch behind
gives the same page with other minified names.

### The Status page

**Each process says it's running.** The assistant, the web UI and Telegram each rewrite a small file every 30
seconds, `<events folder>/heartbeats/<name>.json`, with when they started and the commit they run (`health.py`). One
whose file is older than three beats has stopped: it crashed, was stopped, or froze whole. It works the same without
systemd (on a Mac), and where there is systemd, the unit's state is shown too when it isn't "active". The heartbeat
is written from a thread of its own, so it never touches the database and nothing the assistant does waits on it;
the flip side is that a process stuck inside its own loop still beats (the assistant's own watchdog exits when the
mic stops, which is how it has hung before).

**Each service is asked, and asked about.** The services are asked with the same checks as `--check`
(`check.service_checks`), each reading something small with TARS's key (a model, the voices, the key's or the bot's own
details; Home Assistant, when `[home]` uses it, is pinged with its token and has no status page; the routers, with
`[presence]`, aren't asked at all: the page shows how they last answered the assistant, which asks them every 30
seconds, so the web UI never signs into them as well ([who's home](presence.md))), and each one's own
status page is read (they all publish Statuspage's `/api/v2/status.json`). Both, because each answers a different
question: the key works, and the service says it's fine. They're all asked at once and given 10 seconds together: one
that hasn't answered by then is shown failing, so a service that hangs can't hold the page up. The answers are kept for
a minute, and while they're being asked, another page gets the last ones. Keys that aren't enough to run TARS at all are
one failing line, "API keys", saying which are missing, in place of the services that need them. **Trade-off:** the
checks spend no tokens, but they are requests on TARS's keys, so the page asks only when it's opened or refreshed, never
in the background.

**The backup says how its last pass went.** As `--check` says it (`check.last_pass`), from what the pass left in
`<events folder>/backup.json`: files in the bucket and only there, and when the last good pass was (flagged after an
hour), or why the last one failed; and whether the timer is running, where there's systemd. The bucket itself isn't
asked, so the page costs no S3 request. A `backup.json` that can't be read is one failing line, not a page that fails.

**What the paid services cost this month.** As `voice-assistant --usage` says it ([usage](usage.md)): the month's
estimated cost so far, against `[usage] monthly_cap_usd` when there's one (flagged from 80%), then by service and model
and by person, with how many calls had no price or were cut off before the provider said what they used, and the date
`prices.toml`'s prices were checked. It's read from the event database when the page asks, and asks no provider.

**The Pi says if it's short of power or too hot.** `vcgencmd get_throttled` reads the firmware's flags (under-voltage,
slowed down, throttled, at the soft temperature limit, each now and since it started) through `/dev/vcio`, so the web
UI's service keeps its devices ([the services](security.md#the-services-on-the-machine)). Without `vcgencmd` it isn't
a Pi, and the row isn't shown. On a Pi where the flags can't be read (the command fails, hangs, or prints something
else), the row is a warning saying why, and the web UI's log says it too: never "Fine", and never left out.

## Talk

The Talk page makes the browser a body of TARS's while it's open ([bodies](bodies.md#the-web-page)): one big button,
the conversation's words as they come, and TARS's voice from the page. A tap opens the microphone (the browser's
own echo cancelling, noise suppression and gain on) and starts a conversation, as the Pi's talk button does; TARS
greets, listens, answers, and listens for a follow-up; a tap while it speaks stops it. The microphone is closed
between conversations.

- **Who's speaking** is whoever's signed in: the page asks for a one-time ticket (`POST /api/talk/ticket`), and
  the brain takes the person from it, never from the page. With sign-in off, the voice is told as anywhere.
- **Never at home:** what's asked here never unlocks the front door, wherever the browser is.
- **The microphone needs a secure page:** HTTPS (`[web] tls_cert`), or `localhost`. The page says so plainly, as
  it does for a blocked microphone and for the voice assistant not answering. Over HTTPS the link is `wss://` on
  `[bodies] secure_port`, with the same certificate.
- **Inside** (`webui/src/talk/`): an AudioWorklet downsamples the microphone to 16 kHz (each sample the average of
  those it spans) and sends 20 ms pieces; the reply's 24 kHz audio is queued into Web Audio, and the page says
  `played` once the last of it has ended. `protocol.ts` is the page's half of the body link, with no browser in it,
  held to the same rules as the Python body and the Atom.
- **Tested:** `talk.test.ts` (the downsampling on known tones, and the protocol against the brain's button turn,
  the cap, a refused microphone and a dropped link), and `checks/talk.spec.ts`, a real turn in Chromium with its
  fake microphone against a scripted brain on the real body link (`tools/webui_demo.py serve --talk`).
- **Not yet:** tried on real phones (iOS Safari makes sound only after a tap and suspends in the background), and
  timed against the Pi.

## The API

JSON over HTTP, all under `/api`. Errors carry a readable reason: `{"detail": "..."}`, or for a malformed body
(422) a list of problems with a `msg` each. Requests from an unknown host get 421, and changes from another site
get 403 (see [architecture](architecture.md#the-web-ui)). A change to something switched off (reminders, regrouping
voices, versions of a setup that has none) gets 501, saying what's off. The page loads each list on its own: one that
fails is shown as it last loaded, saying so, and only when none answers is TARS unreachable.

| Method and path | Does |
|---|---|
| `GET /api/status` | Whether voices can be regrouped, how many requests a voiceprint needs, whether there's a Status page (`health`), a Talk page (`talk`) and a Panel page (`panel`) |
| `POST /api/panel/look` | A framed photo (the body: a JPEG or PNG, at most 4 MB) as the panel would show it, `{"frame"}`: 64x64 RGB, base64; shown nowhere |
| `POST /api/panel/show` | The same, on the panel, and kept as its last picture; 502 when the panel doesn't take it, 501 with no panel |
| `POST /api/panel/draw` | A drawing from Draw (the body: 64x64 RGB, 3 bytes a pixel, 12,288 bytes), on the panel at once; `?done=true` once they pause: it stays 15 minutes and is the last picture. 422 for any other size, 502 when the panel doesn't take it |
| `POST /api/panel/off` | The panel dark |
| `POST /api/panel/tank` | The fish tank, `{"place"}` (one of `/api/panel/places`; null, a surprise): `{"tank", "cast"}`, where it is and who's in it. 422 for a place there isn't, 502 when the panel doesn't take it |
| `POST /api/panel/feed` | Food for the fish; 409 when the tank isn't on |
| `GET /api/panel/places` | The fish tank's places, `[{"name", "title"}]` |
| `GET /api/panel/places/{name}/picture` | One of them, 64x64: two seconds of it as a GIF, or a PNG with `?moving=false` |
| `GET /api/panel/frame` | What the panel shows now, `{"frame"}`: 64x64 RGB, base64 |
| `GET /api/panel` | The panel now: `{"brightness"}` (0-255; 0, off with its buttons; null, firmware too old to say or no answer), `"reachable"`, and the fish tank's place (`"tank"`, null when it's off) and `"cast"` |
| `POST /api/talk/ticket` | A one-time ticket for the Talk page's body link, for whoever's signed in, good for a minute, with where to open it: `{"ticket", "scheme": "ws" \| "wss", "port", "person"}`; 409 with `[bodies]` off |
| `GET /api/health` | What the Status page shows: each process's heartbeat and systemd state, today's counts, the services (asked at most once a minute), the backup (`null` when it's off) and the machine |
| `GET /api/conversations` | The newest 200 conversations, with their turns, sent items and the wake that started each |
| `GET /api/conversations/{id}` | One conversation |
| `DELETE /api/conversations/{id}` | It, its turns, audio and items, and the wake that started it |
| `POST /api/turns/{id}/rating` | `{"rating": "good" \| "bad" \| null}`, TARS's turns only |
| `POST /api/turns/{id}/correction` | `{"text": "..."}` what was really said; the original text clears it |
| `GET /api/audio/turn/{id}` | What someone said, as WAV, from the [backup](backup.md)'s bucket once it's left the machine |
| `GET /api/items` | Everything sent |
| `POST /api/items/{id}/seen` | Marks it seen |
| `POST /api/items/{id}/entries/{n}` | `{"done": true}` ticks a list entry |
| `GET /api/items/{id}/file` | A sent file, always as a download |
| `DELETE /api/items/{id}` | One sent item |
| `GET /api/events` | What Review needs: the newest 500 wakes waiting for an answer and the newest 500 answered ones, with automatic labels and why (`?limit=n` for the newest n of everything) |
| `POST /api/events/agree` | `{ids}`: each of these nobody has answered takes TARS's guess as its answer, worked out on the server; answered ones and ones without a guess are left. Returns `{answered}` |
| `GET /api/audio/{event}/wake`, `/request` | What woke it, and the request after it, as WAV, from the backup's bucket once it's left the machine |
| `POST /api/events/{id}/label` | `{"label": "real" \| "not_real" \| null}` |
| `POST /api/events/{id}/cluster` | `{"cluster_id": n}` moves a request to a voice and pins it there |
| `DELETE /api/events/{id}` | A wake and its audio (its conversation stays) |
| `GET /api/clusters` | Voices, with sizes and their newest request clips |
| `POST /api/clusters` | `{"name": ..., "kind": ...}` a new voice; without `kind`, a person if it has a name, unknown if not |
| `POST /api/clusters/{id}` | `{"name": ..., "kind": ...}` rename, or mark "not a person"; without `kind`, a "not a person" voice stays one |
| `POST /api/clusters/merge` | `{"keep": a, "absorb": b}` |
| `GET /api/people` | The Voices page: the people, what each said where, the ones to confirm, and Who said this? with TARS's guesses |
| `POST /api/people` | Someone new, by name (the one there already, if the name is taken) |
| `POST /api/people/answer` | Whose a request is: a person, `tv`, or `unsure` (nobody's); final; the voiceprints are rebuilt that night |
| `POST /api/people/clean-start` | Every request that isn't a person's or the TV's set aside for good, and the voices nobody named gone |
| `POST /api/recluster` | Put the requests not yet in a voice into one (nothing already in a voice moves), and rebuild the voiceprints |
| `GET /api/models` | The pair in use and its test results, the version history, the labeled wakes since it was installed, and what listens (`listeners`: each microphone's room, kind, wake model and last week of wakes) |
| `POST /api/models/use` | `{"version": ...}` puts a version in use (`"installed"` is config.toml's) |
| `GET /api/reminders` | Whether reminders are on; up to 200 reminders, active ones first (soonest first), then the rest (newest first), each with what TARS will say; the names TARS knows by voice, and by phone with `[presence]`; and the defaults |
| `POST /api/reminders` | `{"kind", "text", "for_name", "from_name", "due" (Unix time) or "when_back": true, "needs_ack", "repeat_every_min", "max_tries"}`; 400 says what's wrong |
| `POST /api/reminders/{id}/ack` | Acknowledged on the page |
| `POST /api/reminders/{id}/snooze` | `{"minutes": n}` said again then, with all its tries |
| `POST /api/reminders/{id}/cancel` | Stopped before it's acknowledged |
| `POST /api/skills/{id}/put-back` | A skill as it was taught, before TARS dropped a question from it; 404 if it's as it was |
| `GET /api/devices` | The devices TARS works, and whether whoever's looking may change them (devices.Keeper.page) |
| `POST /api/devices/rename` | `{"name", "new_name"}`; 409 says why not, 403 for someone who isn't a maintainer. TARS restarts to use it |
| `POST /api/devices/remove` | `{"name"}`; the same |
| `GET /api/skills` | Every skill, and the last 50 runs by themselves (skills.Skills.page) |
| `POST /api/skills/{id}/pause` | `{"paused": true or false}` |
| `DELETE /api/skills/{id}` | Deleted; 404 if it's gone already |
| `GET /api/memories` | What TARS knows, but the private, and what it's never to learn (memory.Memory.page) |
| `POST /api/memories/{id}` | `{"text": "..."}`: put right; 404 if it's gone, history or private |
| `DELETE /api/memories/{id}` | Forgotten, with its history |
| `POST /api/memories/{id}/never` | Forgotten, and never to be learned again |
| `DELETE /api/never/{id}` | It may be learned again |
| `GET /api/session/{token}` | A [recording session](#recording-sessions): its phrases (not what a command means), takes and what's left for later; 404 once it's finished or its link has expired (a day; a wake test's, a week) |
| `POST /api/session/{token}/begin`, `/leave` | TARS stops listening for its name for the session, or listens again |
| `POST /api/session/{token}/record` | `{"prompt": id}`: the beep, then a take, answered once it's recording; 409 if TARS is in a conversation or muted, 503 if it isn't running |
| `GET /api/session/{token}/record/{id}` | The take as it goes (seconds, loudness for the meter); kept and checked once it has ended |
| `POST /api/session/{token}/record/{id}/stop` | Ends the take now, and keeps it |
| `POST /api/session/{token}/skip` | `{"prompt": id}`: left for later; a take for it later takes it off the list |
| `POST /api/session/{token}/finish` | When its person taps Finish, once every phrase has a take or was left for later: the link stops working, and a voice session becomes a voiceprint |
| `GET /api/session/{token}/takes/{id}/audio` | A take, as WAV |

## Working on it

```bash
cd webui
npm install
npm run dev        # hot reload on :5173, API proxied to :8080 (or $TARS_API)
npm test           # unit tests (Vitest): markdown, reminders, formatting, Status, Refresh, filters, pending edits
npm run build      # typecheck, then rebuild src/voice_assistant/webui_static/ (committed)
npm run e2e        # the functional checks against a real backend (below)
npm run visual     # the screenshot tests (below); npm run visual:update accepts an intended change
npm run screenshots  # docs/screenshots/, from the current build
npm run site       # the site's pages, site/ into site/dist/ (below)
```

Add `?demo` to the URL for built-in sample data with no server (`?demo=empty` for none, `?demo=long` for
everything long). Real links open a tab, a person, a conversation or an item (`src/params.ts`). With `?demo`, more
parameters open any state (a dialog, a menu, a clip playing; `src/demoParams.ts`), which the checks and screenshots
use.

**Layout:** `src/store/` holds the state (`core.ts`), what views derive from it (`selectors.ts`), loading and the
Refresh snapshot (`load.ts`), tabs and filters (`nav.ts`), menus, dialogs and scrolling (`ui.ts`), and the actions
by area (`items.ts`, `conversations.ts`, `voices.ts`, `models.ts`, `reminders.ts`, with the shared shapes in
`actions.ts`), and the Status page's own load (`health.ts`); `index.ts` exports all but `actions.ts`, which the
action files import directly. `src/components/` has one file per page or part. `src/demo.ts`, `src/demoParams.ts`
and `src/linkStates.ts` are only loaded with `?demo`.

## The checks

All three run headless with Playwright: in the installed Chrome locally; in CI, the end-to-end check and the site
build (`.github/workflows/pages.yml`, `npm run site`) run in Playwright's own Chromium.

- **`npm run e2e`** (`checks/e2e.spec.ts`, a few seconds): builds a throwaway copy of the demo log with
  `tools/webui_demo.py`, serves it, and uses the page like a person would: rate and undo, fix a transcript, tick a
  list, open a note, delete, move a voice, name one with Enter, filter, check that nothing moves until Refresh,
  switch wake models on the Models page, and read the Status page (the demo's services are pretend: no key or
  network is used). Every step is checked against what the server then says. The demo log's
  audio is committed (`tools/demo_audio/`, four synthetic voices made by `tools/make_demo_audio.py`), so it runs on
  any machine. A step that finds the demo missing what it needs fails rather than skipping. Then
  `checks/signin.spec.ts`, against a second backend with sign-in on (`tools/webui_demo.py serve --sign-in`, an
  empty log, at `localhost`, where browsers make passkeys without HTTPS): Chromium's virtual authenticator stands in
  for a phone's passkey to make one from an invite, be sent to sign-in without a session, sign out and back in to the
  page it was on, see a used invite refused, and see `?next=` pointing anywhere but TARS (`/\evil.example`,
  `//evil.example`, another site, `javascript:`) land on Home.
  Then `checks/talk.spec.ts` (`checks/talk.config.ts`): the Talk page against a third backend with a scripted
  brain on the real body link (`--talk`), in Chromium with its fake microphone: a tap streams the microphone's tone
  up, the reply plays to its end, and the page says it played and goes back to waiting.
- **`npm run visual`** (`checks/visual.spec.ts`, under 2 minutes): Playwright's `toHaveScreenshot()` on the states
  a link can open and after interactions (opening a menu, rating, ticking, a dialog), on desktop and phone. The page
  loads from the build on disk with a fixed clock, and each screenshot must match its baseline in `checks/screenshots/<platform>/`.
- **`npm run site`** (`checks/site.spec.ts`): builds [the site](https://tars.alonp.dev) from `site/` into
  `site/dist/`: the front page, How it works (one request through TARS) and Features (everything else it does),
  each one file with `site.css`, `site.js`, the fonts and icons inlined, and real pages of the demo (Review, Voices,
  Models, Reminders) cut into Features. It takes the link preview (`og.png`) from the front page, and fails if a
  placeholder it fills is missing or a panel is on no page.

After a change that's meant to look different, run `npm run visual:update`, look at the new images in the diff,
and commit them with the change. `npm test` runs the unit tests (Vitest), `npm run lint` the linter
([oxlint](https://oxc.rs), with React's hooks rules) and `npm run format` Prettier.

**In CI**, on every push: lint, the Prettier check, the unit tests, the committed-build check and the end-to-end
check.

## Limitations

- **The screenshot tests run locally only.** The baselines are per platform because fonts render differently on
  macOS and Linux, and the committed ones are macOS (`darwin`).
- **Sign-in is off by default**, since it needs HTTPS first; until it's on, anyone on the home network can use the
  page ([signing in](#signing-in)). With it on, everyone signed in sees the same house: there are no roles.
- **No live updates**, by design: new conversations and wakes appear on Refresh.
