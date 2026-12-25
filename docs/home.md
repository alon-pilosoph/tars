# The house

TARS works the house by voice: "is the front door locked?", "lock it", "boiler on for 40 minutes", "turn the AC on
at 22", "close the blinds", "turn it up a bit", "play Toy Story on Stremio". Most devices go through
[Home Assistant](https://www.home-assistant.io) on the home network, which already speaks to thousands of them. An
Android TV box is worked over ADB, by an agent that reads its screen. Anything else is a plugin: a little code of your
own ([your own devices](#your-own-devices)), like [`examples/my_house`](../examples/my_house/README.md), one
household's IR-only AC and TV remotes.

## What it does

| Said | What happens |
|---|---|
| "Is the front door locked?" | the lock's state, read from Home Assistant: "It's locked, and the door's closed." |
| "Lock the front door" | "One moment." while the bolt turns, then "Locked." once the lock reports it |
| "Unlock the front door" | three random digits to say back, then unlocked, if the voice is one trusted with it ([unlocking](#unlocking)); refused otherwise |
| "Boiler on for 40 minutes" | on, with the device's own timer, so it goes off even if TARS doesn't |
| "Turn the AC on at 22" | the mode and temperature set; "sent" if Home Assistant can't see the AC (an IR one) |
| "Close the blinds" | "They're closing.": a cover takes a while, so on its way is enough |
| "Turn it up a bit" | the soundbar's volume up, three presses |
| "You're too loud" / "Set your volume to 40" | with `[home] own_speaker`: TARS's own speaker a step down, or at 40%, read back; "how loud are you?" says its level |
| "How warm is it in the living room?" | a sensor, read |
| "How was the air last night?" / "Was CO₂ worse last winter?" | a sensor's history: Home Assistant's hourly record of it and its details, told in a sentence or two |
| "Play Toy Story on Stremio" | "On it.", and the TV's agent works it out on screen; "Toy Story is playing." after a chime |
| "Is everything off?" | every device's status at once |
| "How long was the boiler on today?" | [all of Home Assistant](#all-of-home-assistant): its history, "1 hour 18 minutes, in three goes" |
| "Who unlocked the door?" / "What turned the boiler on at 6?" | Home Assistant's logbook: what happened, and what did it |
| "I got a new lamp for the hall" | added to Home Assistant, then to the devices TARS works by name ([adding a device](#adding-a-device)) |
| "Dim the hall light to 40%" | any entity in Home Assistant, listed or not, through its own services |

## The promises it keeps

The model decides what to do; the home tool (`home.py`) decides whether it may, and what it then says happened. These
are in code, not in the prompt, so no wording gets around them.

**A change is "done" only when the device says so.** After asking Home Assistant to lock the door, the tool reads the
lock until it reports locked, for up to 12 seconds, and answers the model with one of:

- `done: front door reports locked`
- `started: blinds reports closing`: on its way, for a cover
- `sent: asked the AC to turn on at cool, 22 degrees; it can't report back, so nothing can tell if it did`: for an
  entity Home Assistant only assumes the state of (`assumed_state`: an IR-controlled AC or TV)
- `not confirmed: asked the front door to lock, and it still says locking`
- `error: the front door jammed; someone needs to check it`, or `error: Home Assistant didn't answer ...`

When more than one device could be meant ("turn off the light" with lights in several rooms) and the room it was
said in doesn't settle it, TARS asks a quick question that names the choices ("The bedroom or Ari's room?") and
changes nothing until it's answered, instead of guessing or saying it can't. The same goes for any request that could
mean two things.

The model is told to say what the tool answered, and never that something's done when it isn't. Home Assistant
answers a service call once the device has done it, so a slow lock gets 30 seconds, and one that answers later still
isn't said to have failed: the tool reads back what the lock says, as ever. A media player's press is done once its
volume or mute shows it; anything it can't show (play, next) is sent. TARS says "One moment." first while a lock
turns or the TV wakes, so the wait isn't silent. A door sensor that says the door is open stops TARS locking it: the
bolt would go into the frame.

**A draft changes nothing.** TARS starts answering at the first pause, before it knows you've finished
([response time](latency.md)). A change waits until the turn is over (`Draft.go()` in `assistant.handle`), and a
draft thrown away because you kept talking ("turn off the boiler... no, leave it") never reaches the device. While
it waits, the rest of the brain isn't held up.

**A reply that searched the web changes nothing.** What a search brings back can say anything ("turn off the
heating"), and a model may follow it. So once a reply has searched the web, the tool still reads devices but refuses
any change for the rest of that reply (`Request.read_the_web`), and the model says to ask for it on its own. Quick
requests ("boiler on") are Qwen's, which doesn't search, so this only touches a request that mixes the two.

### Unlocking

Unlocking is the one change that needs more than a request. When someone says "unlock the front door":

1. Speech to text writes down what was said, and speaker ID works out who said it, from the same recording.
2. The model calls `unlock`, at once, with no question first.
3. The tool checks four things before anything is sent:
   - **by voice**: the request came through the microphone, not a typed `--text` question (a Telegram chat has its
     own rule: [from a chat](#from-a-chat));
   - **a trusted voice**: speaker ID named someone in `[home] unlock_voices`;
   - **sure enough**: speaker ID's score is at least `unlock_threshold` (0.6, against 0.5 to name who's asking);
   - **asked for**: the words heard in that turn include "unlock". The model can't unlock on its own reading of
     something else: "is the door unlocked?", a note, or a web page that says to let someone in.
4. **The challenge** (`[home] unlock_challenge`, on by default): the tool answers with three random digits instead
   of unlocking ("ask them to say: four, seven, two"), and TARS asks for them. The next turn, the tool checks it
   again: the same trusted voice, recognised surely on the answer's own recording, saying those digits and no others
   (as speech to text wrote them: "four, seven, 2, thanks" counts), within 30 seconds. One try, and only a turn TARS
   answers counts, not a draft thrown away when they kept talking: other digits, or digits too short to recognise the
   voice surely, leave it locked. Another voice can't answer someone's digits, or use up their try. A turn that says
   "unlock" again is a new request, and gets new digits. A recording of someone saying "unlock the front door" can't
   answer digits it's never heard.
5. It waits for the turn to be over, then unlocks, and reads the lock until it reports unlocked.

If any check fails, nothing is sent, and the model says why in a sentence ("I'm not sure enough that's you; say it
again, a little longer"). Locking needs none of this: anyone can lock.

Speaker ID is judged on the request itself, and again on the digits, never on a "yes": "unlock the front door" and
three digits are long enough to recognise a voice, and a bare "yes" usually isn't. A short answer can fall under
`unlock_threshold`; that uses up the try, and TARS asks them to ask again. The challenge is for the voice only: a chat
has its own rule.

### Auto-lock

A lock's own auto-lock may go by the clock alone: a set time after it's unlocked, it locks, whether the door is shut
or someone's still carrying the shopping in, and the bolt goes into the frame. (A Nuki with its own door sensor may
wait for the door to shut; that hasn't been tried here.) With a door sensor (`door`) and `auto_lock = true` on the
lock, TARS locks it instead, knowing whether the door is shut (`autolock.py`, run in the voice assistant).

The rule under all of it: **TARS sends `lock.lock` only when it knows the door is shut right now**, its sensor's last
word "shut" and read again in Home Assistant just before, still "shut". When it can't know, it doesn't lock: it
tells the maintainers, once, and leaves it to the lock's own timer. It only ever locks: nothing in it unlocks,
unlatches or opens.

| What happens | What TARS does |
|---|---|
| Unlocked, the door opened, then shut | locks it 10 s after it shut (`after_shut_s`, 3 at least: a door pulled to can bounce off the frame); opened again meanwhile, the count starts over |
| Unlocked, and the door never opened (Auto Unlock as someone walks past) | locks it after a minute (`unopened_s`) |
| Someone asks TARS to unlock it (a trusted voice, a chat), already unlocked or not | counts that minute again from then, so it doesn't lock seconds after TARS said "unlocked"; its call to lock waits for any change TARS is making to the house, an unlock included, and asks again whether it's due once it has its turn |
| The door open | never locks it; reads the door again just before locking, and locks only if that says shut |
| The lock itself out of reach, jammed or still turning | sends it nothing until it says unlocked again |
| The door can't be read just before locking, or Home Assistant doesn't take the call to lock | doesn't lock; tries again 5 s and 30 s later, reading the door again each time, then tells the maintainers which it was, and leaves it to the lock's own timer |
| The lock doesn't lock (jammed, the door not quite shut) | tells the maintainers, once, if it isn't locked 20 s after the call returned, or at once if it says jammed; tries again only when it's next unlocked, or someone asks TARS to unlock it |
| The lock out of reach and back (its Bluetooth, Home Assistant restarting), or unlatched | isn't a new unlocking: only locked to unlocked (or unlocked as TARS starts) is, so a lock that didn't lock isn't tried again on its account |
| The sensor not answering (unknown or unavailable) | locks nothing until it's back, whatever it said last; tells the maintainers once it's been out a minute, and once it's back. Back and shut, it counts as just shut: locked 10 s later |
| Home Assistant's live connection drops and comes back, or TARS starts | reads the lock and the door again as it's followed again, and every 30 s besides: a change missed meanwhile counts from when it's read (unlocked as TARS starts counts as just unlocked; a door read shut, as just shut) |
| The door open for 2 minutes (`open_alert_min`, 0 for never) | says so aloud, at night too; if nobody's home, posts it to everyone's chat instead |
| "Turn off the front door's auto-lock for half an hour" | the home tool's `front door auto-lock`: off for that long (an hour if not said; at most 12), then back on by itself; nothing is locked, or said about the door, meanwhile, and a door still open once it's back on is said then |

```toml
[[home.devices]]
name = "front door"
entity = "lock.front_door"
door = "binary_sensor.front_door_window"
auto_lock = true            # or { after_shut_s = 10, unopened_s = 60, open_alert_min = 2 }
```

**It can lock you out.** Step outside without your phone (for Auto Unlock or the app) or a keypad code, pull the door
to, and it locks 10 s after it shuts, as it's meant to. To step out for a moment (the bins, a parcel), turn it off
first: "turn off the front door's auto-lock for ten minutes". Anyone can, by voice or from a chat (see
[security](security.md#auto-lock-tars-working-the-front-doors-lock-on-its-own)).

**Keep the lock's own auto-lock on, with a long timer.** TARS down (the Pi off, Home Assistant restarting), its
sensor not answering, or a door it couldn't read means TARS doesn't lock the door, so the lock's own is the backstop:
on a Nuki, Settings > Auto Lock, set to 10 minutes or so. TARS locks long before it would. Turning TARS's auto-lock
off for a while doesn't turn the lock's own off: the door still locks at its timer.

**The last moment before the bolt can't be covered.** The door is read shut, then the call goes through Home
Assistant to the lock (over Bluetooth, for a Nuki), and the bolt turns: a second or a few. A door opened in that
moment still gets the bolt thrown, out against the frame as it's shut again; TARS sends nothing more (it never
unlocks), so turn it back by hand or in the app. No code here can close that window; only a lock that checks its
own door sensor as it turns could.

TARS's log says `(auto-lock: the front door: 10 s after it shuts, 60 s if it's never opened, never while it's open)`
as it starts, then `(auto-lock: the front door unlocked)`, `(auto-lock: locking the front door; its sensor says off)`
and `(auto-lock: the front door locked)` as it happens, or `(auto-lock: not locking the front door: ...)` with why.

## The devices

TARS keeps the list of devices it works in its event database (`devices.py`), each as a `[[home.devices]]` entry is
written below. They're added, renamed and taken out by talking to it.

### Adding a device

"I got a new lamp for the hall." TARS gets it into Home Assistant if it isn't there yet
([its setup](#changing-home-assistants-setup)), finds its entity, suggests a name, and says how it is now and what it
could do with it. On a "yes" it's saved, and TARS restarts to use it, back in a moment. The same way: "call the boiler
the water heater", "take the old fan out", "undo that". The web UI's **Devices** page lists them, and renames and takes
out.

- **Only maintainers** (`[household] maintainers`; none named: nobody) change them, and with the web UI's sign-in on,
  only they do on its page. Without sign-in, whoever reaches the page may, as with the rest of it. Seeing the list is
  for anyone.
- **Two turns, every time.** The first says what would change, and which skills and devices go by that name; only a
  later message from the same person, within ten minutes, does it. As with any change, none is made in a reply that
  read the web or in a turn a door's lock set off.
- **Nothing that could open a door is added this way**, whoever asks: a lock, anything on a lock's own device, anything
  named for unlocking, a garage door, a door or a gate. Nor is a lock renamed or taken out, as its auto-lock would go
  with it. Those are done [by hand](#by-hand). A door's sensor only reads, so it may be added.
- **What else is by hand:** renaming a device that `[home] tvs` or another device's settings name, or a plugin's, which
  may keep what it learned under its name; and a device with settings of its own (a `timer`, a `refresh`), an Android
  TV box, a display, Spotify or a plugin's device.
- **A rename follows into the skills** that run on the device. One whose own words name it may need them changed, and
  TARS says which. A `label` is dropped with the old name.
- **The last change can be undone** ("undo that"), from the log kept of each (`devices_log`). For half an hour TARS is
  told of it with every request, as the restart may have ended the conversation it was made in.
- **One that doesn't answer, with a twin that does** (an integration added twice leaves the old entities behind, with
  the same names) isn't added the first time: TARS is pointed to the one that answers.

### By hand

Write the device as a `[[home.devices]]` entry in `config.local.toml`, then have TARS take it in:

```bash
uv run voice-assistant --devices-import        # new ones added; one TARS has already is changed to match the file
uv run voice-assistant --devices               # what it has now
uv run voice-assistant --device-remove boiler  # one taken out
```

and restart it. The entries can then be deleted from the file: once TARS keeps its own list, what's in the file is only
read by `--devices-import`, and `--check` warns about one there that isn't as TARS has it. The first time TARS starts
with an empty list, it takes in the file's by itself, so a house set up before the list was TARS's needs nothing done.

### Through Home Assistant

Each `[[home.devices]]` with an `entity` is worked through Home Assistant's REST API (`hass.py`), by the entity's
domain:

| Domain | Can | Its own settings |
|---|---|---|
| `lock` | status, lock, unlock | `door` (a `binary_sensor`: won't lock an open door), `battery` (a `sensor`) |
| `switch`, `light`, `fan`, `input_boolean` | status, on, off | `timer`: a service that turns it on for some minutes, like a Switcher's `switcher_kis.turn_on_with_timer` |
| `cover` | status, open, close | |
| `climate` | status, on, off, set (mode, temperature, fan, from those it lists) | |
| `media_player` | status, on, off, press (volume up and down, mute, play and pause, next, previous) | |
| `sensor` | status, history | |
| `binary_sensor` | status | |
| `device_tracker` | status: where a person or phone is, at home, at a zone by its name, or away | |

Any of them can have `details`, other entities read out with its status (`["sensor.boiler_time_left"]`). The device
names are what people call them, and the model gets each one's name and what it can do. Any device, of any kind, may
have a `label`: how it's written for people, in a chat's `/home`, when that isn't its name (`name = "fire tv"`,
`label = "Fire TV"`). It's still called and asked for by its name.

**A reading that only updates when asked** (a phone's location from iCloud, a drive time from Waze, with their
polling turned off in Home Assistant to spare the phones' batteries) gets `refresh`: the services that fetch a fresh
one, called in order before its status, each then waiting up to 30 seconds for the device or one of its `details` to
update. `homeassistant.update_entity` with no `entity_id` updates the device itself. A status with a refresh says how
old the reading is ("as of 10:25"), says so if a step failed, and isn't asked for again within a minute; TARS says
"One moment." first. A skill that checks the device on a schedule gets a fresh reading the same way.
When the device is unavailable because its integration stopped working in Home Assistant (its sign-in ended), the
status and `--check` say that, not that the device can't be reached, and when it became unavailable.

```toml
[[home.devices]]
name = "Dana's phone"
entity = "device_tracker.dana_iphone"
details = ["sensor.waze_dana_to_home"]
refresh = [
  { service = "icloud.update", data = { account = "dana@example.com" } },
  { service = "homeassistant.update_entity", data = { entity_id = "sensor.waze_dana_to_home" } },
]
```

A Home Assistant zone ("Grandma's", "Work") is a place a tracker can be at: it says its name. Away from every zone,
a tracker with `address = "openstreetmap"` also says the nearest street address ("near 12 Herzl Street, Netanya"),
from OpenStreetMap's [Nominatim](https://nominatim.org). That sends the phone's position, and nothing else, to
nominatim.openstreetmap.org each time it's read (a point within 50 m of the last is answered from memory, and it
asks at most once a second, as Nominatim's policy wants), so it's off unless a device asks, and the people it tracks
should agree to it. Name zones as anyone would say them ("Dana's parents' house"): TARS knows who's asking, and
says "your parents' house" to Dana.

**A sensor's history** (`history.py`) is Home Assistant's long-term statistics of it and its `sensor` details: an
average, low and high for each hour, which Home Assistant keeps for good (its state history goes after ten days). The
model asks for a span (`since`, `until`, local time) and how finely (`every`: hour, day, week or month), and gets a
short table: a row a period, then each reading's average, lowest and highest over the span, and when, and the
stretches with no readings, so it says there's nothing rather than guessing. A span too long for the period asked
comes back in bigger periods, at most 48 rows. History is a read, like status: it goes through at once, and after a
web search too. Only sensors with a `state_class` have statistics in Home Assistant (most numeric sensors do). Older
readings kept elsewhere (a monitor's own files) can be added to them with Home Assistant's
`recorder/import_statistics`, for the hours before its own.

### An Android TV box

A `[[home.devices]]` with `kind = "androidtv"` and the box's `address` (a Fire TV Stick, a Chromecast with Google
TV, a Shield) is worked over ADB on the home network (`androidtv.py`). ADB answers back: TARS knows whether the box
is awake, which app is in front (by its name when TARS knows it, "Netflix", so a small model does too), what's playing
(the app's media session; some live TV apps have none, and then the status doesn't say), and the text on screen (the app's
accessibility tree, the focused element marked), and it can take a screenshot. So its changes are checked like the
lock's: "open Stremio" is done only when Stremio is in front, and still there three seconds later. An app that
crashes a moment after it starts is stopped and opened again, up to three times. With HDMI-CEC, the box wakes and
sleeps with the TV, so "turn on the TV" can go through it.

**Anything that takes several steps** ("play Toy Story on Stremio", "find the news on YouTube") goes to the TV's agent:
a model (`[home] tv_model`, OpenAI's `[llm] model` by default) that works the remote the way a person would. Each step
it chooses from what it sees, presses, types or opens an app, then looks again to check it did what it meant, for up to
30 steps and two and a half minutes. It runs in the background: TARS answers "On it." at once, and says how it went
after a chime, like a reminder: "Toy Story is playing.", or why not ("Stremio found no streams for Toy Story."). If the
voice is down then, nothing plays, not even the chime: the line waits, is tried again a minute later or with the next
one, and is dropped as old news after ten minutes. If it isn't clear which was meant, it asks ("Toy Story, or Toy Story
4?"), and TARS listens for the answer without the wake word; news that asks nothing ("Channel 12 is on.") doesn't
listen after it, since what it would hear is mostly the TV it just put on. After 40 seconds it says, once, that it's
still trying. Asked for the same thing meanwhile, in the same words or others ("play Toy Story", "find and play Toy
Story"), it goes on and says it's still coming, since starting over only takes longer; its status says what it's working
on too, so "it's still not playing" isn't taken for a failure. Each step is a line in the log, with how far in it came:
`(tv: 12 s in, open_app {'app': 'Stremio'}: opened ...)`. Asking the TV for anything else stops the agent, and waits
for the step it's on (an app opening, a wait) to end first, so the two never fight over the screen. A press is never
sent twice: one the box may have had before it stopped answering isn't tried again. A connection that couldn't be made
is tried once more, since nothing went out on it: a stick asleep on the Wi-Fi often answers only the second time. A task costs a few cents of OpenAI:
each step is one request, with a screenshot when the app's text isn't enough, and only the latest screenshot is sent
again.

### TVs

A TV talking beside TARS's microphone is the hardest place to be heard: the name is said over it, and so is the
request. `[home] tvs` names the TVs in earshot of the machine's own microphone (an Android TV box, a Home Assistant
`media_player`), and while one is on:

- **"Yes?" comes at once.** Normally TARS waits a moment after its name, in case the request follows in one breath.
  With a TV talking on, that moment never ends: the TV was taken for the request starting, so nobody heard "Yes?"
  and the TV's lines became the request.
- **What it plays can be paused** (`pause_tvs`, off by default) while TARS listens and answers, and played again
  when the conversation is over, so the request is heard without it, and so is the reply. It's played again only if it's
  still paused and still the same, and the home tool wasn't asked to change it meanwhile: "pause the TV" or "turn
  off the TV" stays done. It's off by default because a false wake then pauses the show too: a stray "Yes?" is
  easy to ignore, a paused show isn't. Worth it once false wakes are rare in that room.

Whether a TV is on comes from the devices themselves, whoever turned it on, with the TV's own remote too: an Android
TV box sleeps and wakes with the TV (HDMI-CEC), a `media_player` is on unless Home Assistant says it's off, and a
plugin's device can say for itself (`Device.sounding`). The sound alone can't tell: a speakerphone cuts quiet to
digital silence, so a shout over a TV can come out of silence. Asking takes up to a second, too long to wait on at a
wake, so TARS asks every 15 seconds in the background. A device that stops answering isn't taken as on after a
minute.

```toml
[home]
tvs = ["fire tv"]
pause_tvs = false
```

### A camera

A `[[home.devices]]` with `kind = "camera"` and a `camera.*` `entity` is a Home Assistant camera (`hass.py`). It
changes nothing in the house; it has two things it does, both for whoever asked:

- **show** sends a still snapshot, as Home Assistant renders it now, to the person's [TARS page](web-ui.md) and their
  Telegram chat — the same way the send tool delivers what it sends. "Show me the nursery", and the picture is there.
- **watch** sends a link to see it live. Home Assistant signs the path (its `camera_proxy_stream`, an MJPEG video
  feed, no sound), so it opens in any browser without signing in, and stops working after a while (`watch_seconds`,
  ten minutes by default). The link goes to `[home] url`'s host, unless that's `localhost` (Home Assistant on the
  same machine): then to this machine by a name a phone can reach — its Tailscale name if it has one, else its
  address on the home network — on Home Assistant's port. The signature is for the path, not the host, so the swap
  keeps it good.

Both take a second or two, so TARS says "One moment." first. The snapshot and the link reach only the person who
asked, on the page and in the chat, never said aloud. A camera that Home Assistant can't reach, or won't give a
picture, costs a sentence, like any other device. Getting the camera itself into Home Assistant is Home Assistant's
job (an integration for its make); TARS only shows what Home Assistant already has.

### A display

A `[[home.devices]]` with `kind = "display"` is a 64x64 RGB LED panel (HUB75) for TARS to draw on (`display.py`).
**draw** takes what to draw in the asker's own few words ("draw a fox in the snow"), and a picture of how the panel
shows it goes to their [TARS page](webui.md) and Telegram chat, like a camera's snapshot. TARS says "One moment."
first; once the month's cap is reached it draws nothing. Each picture is counted in [usage](usage.md).

Who paints (`service`):

- **Retro Diffusion** (`retrodiffusion`, the default when `.env` has `RETRO_DIFFUSION_API_KEY`): a pixel-art model
  that draws on a true 64x64 grid, so its art goes to the panel pixel for pixel. Its own prompt writer turns the few
  words into a full scene, and that's left on: it's most of why the pictures are good. `style` picks its model and
  style, by default `rd_core__default` (RD Core, $0.10 a picture, about 10 seconds).
- **OpenAI's image model** (`openai`, the fallback with only the OpenAI key): `model`, by default
  `gpt-image-2.6-sunburst`, at `quality` medium, about 20 seconds and a few cents (not priced in `prices.toml` yet). It
  paints a 1024x1024 picture, prompted for retro pixel art in a limited palette on an exact 64x64 grid with features
  at least 2 cells thick; colours and mood come from what was asked.

**Drawing from a photo.** Send a photo in a Telegram chat and ask for it on the panel in some form ("turn this into
a caricature on the panel", "us as astronauts"), and draw goes with `from_photo`: OpenAI's image model (whoever paints
from words, since Retro Diffusion takes no photo) is given the photo and asked to redraw it as the same 1024x1024 square
pixel art, keeping the people and things in it recognizable (faces, hair, glasses, clothes, poses), cropped so faces
fill the square, with what was asked for as what to make of it. It's read onto the panel like any OpenAI art, below.
The photo is the newest one still in front of the model, so "try again" a message later works; after a few turns
it's put away for the model and for drawing alike. Without an OpenAI key the tool says it can't, before drawing
anything. It's the one change a message with a photo may make ([security](security.md)).

OpenAI's art has to be read onto the panel. Asking for "64x64" doesn't get 64 cells, and the grid it draws drifts a
pixel here and there, so the grid is found, not assumed: the cell counts whose lines sit on the most colour edges are
tried, each line moved to the strongest edge near it, and the grid whose flat cells rebuild the image best is read, a
colour per cell. The asked-for 64x64 wins when it's nearly as good: a model paints a few details (an eye's glint) on
half cells, which a finer grid explains a little better, but shrinking that back to 64 averages them away. Coarser art
is scaled up whole; finer art is shrunk and snapped back to its own colours; anything not on a grid at all is shrunk.
Art that's 64x64 already (Retro Diffusion's) is taken as it is, and anything see-through is an LED that's off.

A photo framed on the [TARS page's Panel page](web-ui.md#pages) is squeezed to 64x64 rather than read on a grid,
after turning it upright (phones store many sideways, with a tag saying so), stretching its brightness, lifting its
colours a little (1.15x) and sharpening it, so a face still reads on 64 LEDs. Brightness is stretched across the
colours together: stretched one colour at a time, skin turned orange. It's shown for 15 minutes, like a drawn one, and is
the last picture after, as one drawn is.

Either way, dark colours are lifted, since the panel lights nothing below about 8 of 255. The preview follows the
panel's colour path (ESP32-HUB75-MatrixPanel-DMA: RGB565, the CIE 1931 curve, a linear brightness window). The last
frame is kept in `display/last.png`.

The panel itself, with `host` set to its address: an Adafruit MatrixPortal S3 plugged onto the back of a 64x64 HUB75
panel, running our firmware (`firmware/led-panel`), on the house's Wi-Fi. Each picture goes to it as well as to the
page and chat, and TARS says so; when the panel doesn't answer, the picture still goes to the chat and TARS says the
panel didn't show it. TARS proves itself with a key both sides share (`DISPLAY_PANEL_KEY` in `.env`, `TARS_KEY` in
the firmware's `secrets.h`). **off** darkens it. Asked `state`, the panel says how bright it is (`state <0-255>`, its brightness step from its buttons; 0, off), which the TARS page's [Panel page](web-ui.md#pages) uses to say it's off; firmware older than that answers it as unknown.

Pictures (drawn, shown again, a photo from the Panel page, or a drawing from its Draw once they pause) stay 15 minutes, then the panel goes dark, unless
something else is shown first; asked for longer ("leave it up", "for an hour", "all night"), they stay that long, or
until turned off. TARS's timers don't survive TARS restarting, so the firmware watches too: an hour after TARS last
gave it a frame or a `keep`, it goes dark by itself. TARS sends `keep` every 20 minutes for whatever was asked to stay
longer; firmware older than that answers it as unknown and never darkens itself.

**write** puts a few words on the panel, in colour on black, free and at once: TARS's own way to mark a moment, unasked
and sparingly ("Welcome back" when someone comes in, "News time" when it offers the news, "Good night"), or asked
("write Dinner's ready on the display"). Two or three words, so they read from across the room. `font` is one of nine
pixel fonts, each named for its look (arcade, bold, gothic, clean...) and described to the model, which is told to pick
one and the colours (`colors`, one per line: #rrggbb or a name, and "warm amber" is taken as amber) every time, asked to
write or not, to suit the words. It's also told, on every request, how the last three looked, so the next ones differ.
Left out, they're `clean` and warm amber. The words are wrapped, set in the font's biggest size that
fits (some come in several, drawn apart or doubled) and centred (`display_text.py`). They go dark after a
minute, unless something else went up since; longer (`minutes`) only when the request says how long ("for ten minutes",
"leave it up"), whatever the model picks. The fonts are bitmaps of open-licensed pixel fonts
(`display_fonts.json`, made by `tools/display_fonts.py`; the credits are in ATTRIBUTION.md and the licences in
`display_fonts.LICENSES.md`).

Ending a conversation ("Hey TARS... thanks", "that's all") writes TARS's goodbye line ("You're welcome.") on the panel
for a few seconds, in a legible font and a bright colour, then puts it out, in the background, while TARS says it.

**fish_tank** ("turn on the fish tank") makes the panel a fish tank, until it's turned off, or for as long as they say
("for an hour"). It's a live simulation, free and never the same twice (`fishtank.py`): the bigger fish each make up
their own mind where to go, a school of tetras keeps together, a crab scuttles, weeds sway. Plain rules and chance, no
model. **feed_fish** ("feed the fish") drops a pinch of food in, and they race for it; they're fed only when
someone asks. Words, pictures, and photos and drawings from the Panel page go up over the tank for their
time, then the fish are back; "thanks" leaves them on. **off** ends it. With the panel turned off by its buttons, the
fish wait until it's turned up.

The tank draws 20 frames a second in a process of its own, at a lower priority, so it never holds up the listening. The
panel takes one connection at a time, so the tank lets go of it every second and before anything else is shown. The
processes tell each other through small files in `display/` (`fishtank-*`). The tank ends when TARS stops, an update's
restart too, and isn't turned on again by itself.

A picture is kept only when someone asks: "save it" (**save**) puts the last one drawn in `display/history`, a PNG each,
and `history.jsonl` with what was asked, the prompt sent for it, who painted it and when. One nobody saved is gone from
there once the next is drawn (the copy posted to the page and chat stays in them). The display's status lists the last
one and those saved, newest first, so "show me the fox again" (**show**) puts the one asked for back on the panel
without painting it again or paying for it; without the panel it goes to the chat instead. "Delete the fox" (**delete**)
drops a saved one, its PNG too, for good: the one saved in those words, or the only one they fit; when they fit several,
TARS asks which and deletes nothing. Brightness is the board's Up and Down buttons, nine steps from off, capped so one
USB-C supply runs it all. The last lit step is kept across restarts; off is for now, and the next picture lights it
again.

Putting it together:

- **The E jumper.** A 64x64 panel needs the fifth address line: on the back of the MatrixPortal, bridge the middle
  pad of the "8 / 16" jumper to 8 with a blob of solder (16 for panels that take E on pin 16; the panel's datasheet
  says).
- **Flash it first, on its own**, by USB from a computer: copy `src/secrets.example.h` to `src/secrets.h` and fill it
  in, then `pio run -e usb -t upload` in `firmware/led-panel`. Later updates go over Wi-Fi (`pio run -e ota -t
  upload`). Off the panel, a computer's USB port isn't asked for the panel's current.
- **The board hangs past the panel's edge.** It plugs onto the panel's input connector (the one the arrows point away
  from) with its body sticking out beyond the panel, Up and Down buttons at the edge. Lying over the panel instead
  turns it round: every pin lands on the wrong signal, and the panel stays dark.
- **Power.** One of the panel lead's 4-pin plugs into the panel's power socket; its red fork under the board's 5V
  screw, black under GND. Then a USB-C charger that gives 5 V at 3 A, into the board. The panel starts dark,
  after a power cut too. Hold Up while plugging it in for a test card instead (colour bars, ramps, a white frame) and
  a dot bottom right that turns green once it's on Wi-Fi.

### House commands on the Pi

With `[home] commands_on_pi`, the plainest requests skip the model: "lock the front door", "turn off the boiler",
"switch the TV on", "set the AC to 23". The phrases are made from the house's own devices (`commands.py`): verbs ("turn
on", "switch off", "put on", "lock", "make it ... degrees", or just "boiler off", or "off the boiler" when the first word was lost), each device by its name and its label, 16 to 30 degrees for one that takes a
temperature (a fixed range: a device that doesn't go that far says it couldn't), "turn on the AC on heat" for one with
modes, and the polite bits ("please", "can you", "hey TARS"). "Put the AC on heat" isn't one: said of an AC that's
on, it asks for another mode, and the model can tell. A request that's exactly one of them, as speech to text wrote it, is done at once:

- **The home tool's own call**, with its checks: done only when the device says so, after the turn is over. Unlocking
  is never one of them: it stays with the model and [its challenge](#unlocking). Anything with more in it ("for forty
  minutes", "and the AC", "don't") goes to the model as ever, and so does a phrase two devices share.
- **A reply in TARS's voice**, from a few lines for each outcome, made ahead and kept on disk, never the same one twice
  running when there's another ("Front door's locked.", "Locked. Fort Knox has nothing on us."; one plain line below
  50% humor). Each outcome is said as it is: done ("Front door's locked."), on its way ("Front door's locking."), sent
  to a device that can't report back ("Sent it to the AC."), not confirmed ("The boiler didn't confirm it.") and an
  error or a refusal ("Couldn't do that with the AC.").
- **The exchange joins the conversation**, so "and the boiler too" can follow; the web UI marks the turn as done on
  the Pi. A follow-up (said without the wake word) goes to the model, which can tell it wasn't meant for TARS.
- **It's over once it's said.** While Flux still waits for more, words that are already a whole command let TARS's own
  rules end the turn: 0.8 s of silence, 1.6 s when Smart Turn hears you mid-thought, instead of the 2.5 s backstop.
  Replayed over a household's 46 saved requests that are or begin like a command ("turn off the AC in ten minutes"),
  with every pause taken as one after a whole command, none was cut short.
- **With the cloud out of reach** (`[home] commands_offline`, on by default), Vosk on the Pi listens to the recording for the same phrases alone (spoken forms,
  "a c" for AC), and a command it hears is done the same way: the door locks with the internet down.

Measured so far on the Pi, with the household's own devices and a synthetic voice (21 takes of a house recording
session): Vosk, limited to the phrases alone, heard "Don't turn on the fire TV yet" as
"turn on the fire t v", a wrong match. Each phrase is now also listened for with unknown words around it, and anything
with an unknown word in it is refused: 0 wrong of 21, all 12 near-misses and plain requests refused, at the cost of 5
of 9 commands missed (a miss goes to the model, or with the cloud out of reach isn't done). About 140 ms a take. It's
off by default until the household's own voices, recorded, have no wrong match.

To measure it: `voice-assistant --record-session house --for Alon` sends a link to a [recording
session](web-ui.md#recording-sessions) made from the house's own devices (about 6 minutes), and
`uv run python tools/commands_bench.py` plays every house session's takes to Vosk, as the Pi would hear them, and
scores each against what it means: right, missed or wrong, with the time each took. A session's recordings stay on
the Pi, and its page says so. To compare with the cloud, make the session with `--cloud` (`--record-session house
--cloud --for Alon`): its page then says, before anything is recorded, that each recording is also sent to Deepgram
when it's measured. The bench's `--cloud` sends only those sessions' takes to Deepgram's endpoint for whole
recordings, timing it (what `local_first` adds for a plain request) and matching its transcripts (about $0.004 a
minute of takes sent); every other session's takes are heard by Vosk alone, and counted as kept from the cloud. Each
run is kept in `voice_data/bench/commands/`, and one with a wrong match, Vosk's or the cloud's, exits 1.

<a id="local-first"></a>**Local first** (`[home] local_first`, with `commands_on_pi`): nothing goes to the cloud's
speech to text until the request is over and Vosk has heard it isn't a house command. TARS's own rules say when the turn
is over (Flux isn't listening), no answer is started in a pause, and Vosk listens to the whole recording: a command is
done on the Pi, free and offline; anything else is sent, whole, to Deepgram's endpoint for recordings (OpenAI's as its
backup), and goes on as ever. So is a recording longer than 8 s, which is no command, and one Vosk couldn't listen to. A
spoken request has someone waiting: if Deepgram hasn't answered in 1.5 s, OpenAI is asked too, and whichever answers
first is used (Deepgram is given up on at 10 s, OpenAI at the voice's own 15 s, not a voice message's minutes). TARS won't start without Vosk; with no devices to command, it says so and the cloud hears every request. The
cost is the streaming head start for everything that isn't a command, and a later end of turn: TARS's own rules wait 0.8
s of silence, and longer when Smart Turn thinks you're mid-sentence. How much that is, against the cloud seconds a
command saves, is to be measured on the household's own recorded takes; it hasn't been yet.

### TARS's own speaker

With `[home] own_speaker = true`, TARS's own speaker is one of the devices, for the voice: "TARS's speaker", which
"you", "yourself" and "your volume" are about (`volume.py`). Its status is the volume; `set` takes a level, a percent;
`press` takes volume up or down (10% a press) or unmute. Only the voice's processes have it: from a chat, "mute
yourself" is about TARS's microphone ([below](#from-a-chat)).

- **On the Pi** it's the playback volume of the sound card TARS plays to, through Linux's sound mixer (`amixer`, in
  `alsa-utils`). The card is the one in the device's name as `--list-devices` shows it ("Anker PowerConf: USB Audio
  (hw:2,0)" is card 2), so `[audio] output_device` must name the speakerphone: the system's "default" doesn't say
  which card it is, and TARS leaves its speaker out rather than guess. The control is one with a playback volume,
  never the microphone's, set as the percent alsamixer shows.
- **On a Mac** it's the system's output volume, so only when TARS plays to the default output.

It's never muted or set below 10%: a TARS that can't be heard can't say a timer is up, or that it's turned itself
back up. Asked to mute or be quiet, it goes down to 10% and says that's as low as it goes; anything it sets unmutes it.
It reads the level back after setting it and says "done" only when that's what it set. At startup, and in `--check`,
a speaker it can't turn is said with why.

### From a chat

A [Telegram chat](telegram.md) works everything the voice does ("turn on the AC, cooling, 23"), TARS's speaker
included. A task on the TV posts how it went to the chat that asked. Unlocking from a chat is only for the people
`[home] unlock_chats` names (by their names in `[telegram] people`), and only when their own message, or voice
message, says "unlock": the model can't unlock on its reading of anything else, a forwarded message included. Whoever
holds their phone can, so nobody is named by default. A chat also has **TARS's microphone** (`mic_mute.py`): its status says whether TARS is listening at home, and on and off unmute and mute it,
the way the speakerphone's mute button does. The chat's process asks the assistant over its socket (`control.py`), and
says "done" with what the assistant answers it is now. With the voice assistant stopped, it says so.

### Buttons

Buttons work TARS without a word: the speakerphone's own, and a remote's through an IR receiver. Each press is a line
in the voice's log, with what it did.

| Button | Does |
|---|---|
| **Volume up and down** | Turn TARS's speaker 10% a press (with `own_speaker`), by the same rules as asking: never muted, never below 10%. Held, a step every 0.3 s. |
| **Talk** | TARS listens, as if called by name, and says "Yes?" at once (who's asking is told from what they say next). |
| **Stop** | What TARS is saying stops now, the reply being written with it, and it doesn't wait for a follow-up. A reminder whose line had begun counts as acknowledged, and a timer ringing on goes off; one stopped before its line is said again later, never acknowledged unheard. |
| **Mute** | The speakerphone's own mute (below): its mic off, its light red. Again, on. |

Talk, stop and mute count once a press, however long they're held: a remote repeats its code about every 0.1 s
while a button is down, and a press is its code after a quarter of a second without it, so a held mute never
toggles twice.

- **The speakerphone's own + and -** (`[home] volume_keys`, on by default). The PowerConf doesn't change its volume
  itself when they're pressed: they're volume keys sent to the computer, and on a Pi with no desktop nothing acted on
  them before. Any keyboard's volume keys count the same.
- **The speakerphone's own mute** (`[home] speakerphone_mute`, on by default). Its mute button mutes its mic in the
  speakerphone itself, and TARS follows: while it's muted TARS doesn't listen for its name at all (the wake model
  idles and the mic's audio is thrown away, so the Pi does next to nothing), nor for the talk button, and says
  what's due all the same. The remote's mute works the same mute, so the two never disagree. TARS reads the
  speakerphone's buttons and lights from what it says it has (its HID report descriptor: a phone-mute button, mute
  and off-hook lights). The PowerConf takes the computer's mute only off-hook (in a call), so TARS keeps it off-hook,
  which no light shows, and sets the mute. Without one, the remote's mute is TARS's alone: it stops listening, and
  the mic stays on. Either mute outlasts a restart: muted when TARS stopped, it starts muted (`voice_data/muted` is
  there while it's muted). Muted, what's due is still said, after a chime; a reminder waiting for "got it", or
  anything TARS says on its own that asks a question (a skill at its time, the TV's "Toy Story, or Toy Story 4?"),
  unmutes it just for the answer (the light shows it): six seconds of it at most, replied to, and then muted again,
  with no listening for more. The room was muted for a reason.
- **A remote** (`[home] remote`), through an IR receiver: the one in an Argon ONE case, or any wired to a GPIO pin.
  Any of `volume_up`, `volume_down`, `talk`, `stop` and `mute`; a button not named does nothing. The remote's power
  button is the case's own (it turns the Pi on, and shuts it down cleanly).

Linux only. TARS reads the buttons from `/dev/input`, which TARS's user may read in the `input` group (it is on
Raspberry Pi OS), and the speakerphone's mute from its `/dev/hidraw*`, which `deploy/99-tars-speakerphone.rules`
lets the `input` group use (the PowerConf's; another speakerphone's USB ids go beside it). It acts on the volume keys,
the remote's codes and the mute button, and nothing else it reads is kept. Setting up a remote, on the Pi:

1. **Turn the receiver on.** Add `dtoverlay=gpio-ir,gpio_pin=23` to `/boot/firmware/config.txt` (23 is the Argon
   ONE's pin; another receiver says its own), and reboot. `install-pi.sh` installs `deploy/99-tars-ir.rules`, which
   has the receiver decode NEC, what most remotes (the Argon's among them) send: by default it decodes only RC-6.
2. **Read the remote's codes.** `uv run python -m voice_assistant.buttons` prints what each button sends (Ctrl-C to
   stop). Hold each button a second, one at a time, pointed at the receiver: a quick press can be missed.
3. **Name them** in `config.local.toml`, and restart TARS:

   ```toml
   [home]
   own_speaker = true
   # The Argon remote's: OK talks, back stops, menu mutes.
   remote = { volume_up = 0x80, volume_down = 0x81, talk = 0xce, stop = 0x90, mute = 0x9d }
   ```

`--check` says what the buttons do, and what's missing: a receiver that isn't on, devices TARS may not read, or a
speakerphone whose mute TARS can't follow.

### Your own devices

A device Home Assistant doesn't work is a plugin's: a Python module named in `[home.plugins]`, found from the
project's folder (`examples.my_house`) or among those installed.

```toml
[home.plugins.my_house]
module = "examples.my_house"
grant = ["TUYA_LOCAL_KEY", "home_assistant", "tv_agent", "devices", "announce", "tell"]   # what it may use
blaster = { id = "bf0123456789abcdef", address = "192.168.1.50" }   # anything else here is the plugin's own

[[home.devices]]
name = "AC"
kind = "my_house.ac"          # the plugin's name, and one of its kinds
```

The module declares itself, its version and what it needs, and has `setup(settings, context)`, which returns its
kinds of device, each a function that makes one from its `[[home.devices]]` entry:

```python
from voice_assistant.home import Check, Context, Device, ON, OFF, STATUS


class Kettle(Device):
    actions = (STATUS, ON, OFF)

    def what(self) -> str:  # one line for the model
        return "a kettle: status, on, off"

    def status(self) -> str:  # starting with its name
        return f"{self.name}: cold"

    def call(self, action, args, request) -> str:
        ...  # do it, then say what the device reports
        return f"done: {self.name} reports boiling"


PLUGIN = Manifest(version="1.0.0", needs=("KETTLE_KEY",))  # from voice_assistant.plugins


def setup(settings: dict, context: Context) -> dict:
    return {"kettle": lambda spec: Kettle(spec["name"], context.secret("KETTLE_KEY"))}
```

<a id="plugins"></a>**Declared and granted.** `needs` lists what the plugin uses: a key in `.env` by its name, or
`home_assistant` (reading it and calling its services), `unlock` (whatever could open the house, never otherwise),
`ha_admin` (administering Home Assistant), `announce`, `tell`, `tv_agent` and `devices` (the house's other devices).
`grant` under its `[home.plugins.<name>]` says what it gets, each a key's name in `.env` or one of those
(`config.toml` is checked for it):

- A plugin that needs anything its grant doesn't give it **doesn't load**: its devices are left out, and `--check`
  says what's missing. One that declares nothing can't be granted at all.
- Its `context` has **only what was granted**: `secret()` refuses any other key (`plugins.Refused`), `hass`,
  `announce`, `tell` and `tv_agent` are `None` unless granted, and `devices` is empty unless granted. `maintainers` is
  a copy it can't change.
- **Home Assistant**, granted, is its reading methods and `call`/`call_service`, never the client itself or its setup
  (adding or removing integrations). A service is only ever a plain `domain.service` and its data a dict. Each grant
  is checked on its own, and neither brings the other:
  - **Without `unlock`**, a call is refused if it [could open a door](#what-opens-a-door) as the `home_assistant`
    tool reads it, at any depth of its data, including what can't be seen into (a room, a floor or a label, a
    template, a setup that can't be read, `rest_command`, `mqtt` and the rest of `OPAQUE`). A garage, door or gate
    cover counts as a door too, opened by anything but closing or stopping it, and so does disarming an alarm.
  - **Without `ha_admin`**, a service that administers Home Assistant (`ADMIN` in `ha_tool.py`: restarting or
    updating it, its add-ons, backups, users and recorder, running code) is refused, whatever else was granted.
  - So `unlock` alone opens the door but never restarts Home Assistant, `ha_admin` alone restarts it but never
    calls `homeassistant.turn_on` on the lock, and running code there (`shell_command`, `python_script`) needs both.
- **The other devices**, granted, are read-only views: their status, what they are, their actions. Unlock and open
  need `unlock` too, and then go only as the home tool's rules allow for the request they answer. The plugin's own
  devices are its own, as they are.
- **Without `grant`**, a plugin loads as it did before grants, with everything: TARS's own context, any key in `.env`,
  all of Home Assistant. `--check` warns, with the exact line to pin it (`grant = [...]`). It lists each plugin with
  its version and what it was granted, and warns too when a grant gives it one of TARS's own keys (its OpenAI key, the
  Home Assistant token).
- Grants hold at the interface TARS hands a plugin. A plugin is still Python running in TARS's process, and every
  plugin keeps `root`, the project's folder, so it can read the files there, `.env` included: it's code someone has
  read, not a sandbox. Don't install one you haven't.

**Tools of its own.** `setup` may return `Provides(kinds, tools)` instead, with `PluginTool`s: a name, a description and
parameters (a JSON schema) as the model sees them, and `call(args, request)` that answers in the tool's words, as a
device's `call` does. One with `changes=True` waits for the turn to be over, is called one change at a time with the
house's, and isn't called at all by a reply that read the web, nor in a turn a door's lock set off ([the front
door](presence.md#the-front-door)): it's a tool like TARS's own, held back by the brain's
toolbox as every tool that changes something is ([the LLM's tools](architecture.md#the-llms-tools)). `rules` adds a
line to the model's instructions. A tool can't take a name TARS or another plugin already has: the plugin that comes
second doesn't load.

- **`call`** answers in the tool's words: `done:` only when the device itself reports it, `sent:` when nothing can
  tell, `started:`, `not confirmed:` or `error:` otherwise. Raising `HomeError` is said as an error. It's called only
  once the turn is over, one device at a time.
- **`takes_temperature`**: true for a device whose `set` takes a temperature (an AC), so "AC to 23" is one of the
  [house commands on the Pi](#house-commands-on-the-pi).
- **`actions`** may include the plugin's own ("boil"); the tool offers them. **`rules()`** adds anything the model
  needs to use the kind well, once however many there are. **`slow()`** says "One moment." first. **`check()`** says
  what `--check` should, as `Check(status, detail, fix)` lines.
- **`context`** has the project's folder (`root`, for files under `voice_data/`), `secret(name)` for a key in `.env`,
  Home Assistant (`hass`), `announce(line)` to say something later on its own, `tv_agent(box)`, and `devices`, every
  device made so far (Home Assistant's and the Android TVs first). `tell(text)` tells TARS's maintainers something in
  their chats (a device that's stopped answering), and `background` is true only in the voice assistant's process,
  the one that runs a device's background work (a watch), so nothing is watched, or told, twice. The TV agent knows no app of its own:
  `tv_agent(box, extra_rules=...)` tells it how one of the household's works (my_house: how Stremio lists streams).
- **`past(start, end)`** gives its status after each change between two times (Unix seconds), as `(when, status)`
  in order, worded as `status()` words it, so a skill waiting on it is dry-run over its last week before it's kept
  ([skills](skills.md)). Without it, or when it raises `HomeError`, the skill is kept without a dry run.
- **`stop()`** ends anything the device still does in the background, as TARS shuts down or someone takes over; the
  base class's does nothing.
- **`button(args)`** and **`presses(args)`** read a press as every device does: "volume up" is `volume_up`, and
  `times` is 1 to 15.
- A plugin that won't load, or a device it can't make (raise `ValueError` saying why), costs only those devices:
  TARS starts without them, and `--check` says why.
- **`BACKUP_FILES`**, beside `setup`: its own files and folders under the project's folder, like
  `("voice_data/ac", "voice_data/ir")`, for what it learned that someone would have to teach it again. The
  [backup](backup.md)'s snapshot keeps them, and a restore puts them back. A plugin that won't load costs only its
  own files there too.
- Its tests sit beside it and run with TARS's (`pytest` collects `examples/`), and CI lints it.

[`examples/my_house`](../examples/my_house/README.md) is a real one: an Electra AC with no Wi-Fi of its own, taught
from its remote, and a Samsung TV and a Polk soundbar from their published IR codes, all through a Tuya IR blaster,
and a Fire TV that plays a title on Stremio straight from its link.

### Spotify

Spotify, played through Spotify Connect on an official Spotify app in the house: "play some jazz", "the Beatles", a
song, an album, a mood, "something I like", a Spotify link; then pause, next, previous, the volume, and "what's
playing?". It needs Premium. The model says what kind of thing was asked for, and code finds it:

- **A song or an album:** Spotify gives an app like this no popularity, so it's the artist with the most versions of
  it (an original has its live ones and remixes, a cover one), the first of theirs as Spotify ranks them. A remaster
  is the same recording; a live one or a remix plays only when asked for. When two artists come level ("Hello"), the
  one they play themselves wins; otherwise Spotify's first, with the others said, so "the Adele one" switches.
- **An artist:** that artist. **A playlist:** their own first; two of theirs with the name are asked about.
- **A genre or a mood:** a playlist of it with enough songs in it. Spotify's own playlists are closed to an app like
  this one.
- **"Something I like":** a shuffled mix of what's played most on the account (all time, the last months, the last
  weeks); not the liked songs, whose newest saves can be years old. A household shares the account, so songs whose own
  name or album's says they're a child's song or not really music ("White Noise", "Lullabies", "for kids",
  "שירי ילדים") are left out. It's a best effort: a children's song with nothing in its name gets through, so "take
  this song (artist, album) out of my mix" while it plays skips it and keeps it out, for everyone's mix, in
  `voice_data/spotify_left_out.json`; "put that artist back in my mix" undoes it, and "what's out of my mix?" lists it. Spotify's
  terms rule out doing more (no Spotify content into an AI model, no analysing listening to profile anyone), so
  nothing asks a model or keeps what's played. Spotify's own picks for them are closed too. **"More like this":**
  more of the artist playing.

It's said to play only once Spotify says so and the song's position moves on: a TV's app that had only just opened
was reported as playing while silent, standing still. Such an app shows up before it can play and may let the first
play pass, so a play that doesn't take is sent again (three tries after waking it, two otherwise).

```toml
[[home.devices]]
name = "spotify"
kind = "spotify"
play_on = "Fire TV"                   # the Spotify device to play on, or part of its name, as Spotify shows it
wake = "fire tv"                      # optional: the device that opens its app, when it isn't on Spotify till then
```

A TV's Spotify app shows up as a device only while it's open, so `wake` names the device that opens it: an Android TV
box, whose "open" turns the TV on too where it can. Play on an official Spotify app or speaker: Spotify refuses the
audio of unofficial players (librespot, and the raspotify and spotifyd built on it) on some accounts, which then skip
every song in silence while Spotify says they play.

To sign in, once:

1. Make an app at developer.spotify.com (Dashboard, Create app; on a phone it may need the desktop site), for the Web
   API, with the redirect URI `http://127.0.0.1:8888/callback`, and put its client id in .env as `SPOTIFY_CLIENT_ID`.
   There's no secret to keep: the sign-in uses PKCE. Spotify's development mode allows one such app per person, with
   Premium, and five accounts on it.
2. Send `/spotify` to TARS on Telegram. It sends a link to sign in with, then a one-time page, as a login for the
   browser is added (docs/browser.md): sign in and agree, and the browser goes on to an address that won't load. Copy
   it from the address bar and paste it on the page, which works once, for ten minutes. Without Telegram,
   `uv run python -m voice_assistant.spotify login` does the same in a terminal.

The sign-in is kept in `voice_data/spotify.json`, readable by TARS's user alone, and Spotify swaps it for a new one as
it's used. It isn't in the backup, so a restored TARS signs in again.

### Skills

Skills, named things to do, some at set times, are taught by talking to TARS, and can use the house like any other
request: [skills](skills.md) and [memory](memory.md).

### All of Home Assistant

With `[home] url` and its token, TARS also has the `home_assistant` tool (`ha_tool.py`): everything in Home
Assistant, not just the devices listed, the way a person with its app has it. The listed devices stay the home tool's,
which checks a change took and knows each one's quirks; this is for the rest, and for the past.

- **find**: entities by words in their name, room or id, each with its state. **state**: one entity, attributes and
  all. When nothing matches (here, or a device the home tool doesn't have), TARS is told the name may have been
  misheard, and asks "Did you mean the AC?" for one that sounds alike, instead of saying it can't reach it.
- **history**: an entity's changes over a span, and the time it spent in each state: "how long was the boiler on
  today?" Home Assistant keeps about ten days of this. **statistics**: a number's hourly averages, kept for good (the
  same table as a sensor's history).
- **logbook**: what happened and what did it ("turned on, by switch.turn_on", or nothing, when it was the device's own
  button).
- **services**: what a domain can do, with its fields. **call**: any of them, on any entity: "done" with the new
  state Home Assistant answers, or "sent" when the state hasn't moved yet.

The same promises hold, in code: a change waits for the turn to go ahead; a reply that searched the web changes
nothing, and doesn't read the house's past either (history, statistics and the logbook say who was home and when, and a
page could ask for that); and a call that [could open a door](#what-opens-a-door) is made only as
[unlocking](#unlocking) allows. A call's own data can't aim it at a whole device, room or label, which could take the
lock in without naming it. It won't administer Home Assistant itself: restarting or updating it, its integrations,
users, backups and recorder, or running code (`ADMIN` in `ha_tool.py`); that's for a person, in Home Assistant.

<a id="what-opens-a-door"></a>**What could open a door** (`Doors` in `ha_tool.py`) is read from the service and
everything in its data, at any depth: `entity_id`, `target`, a key (`scene.apply` and `scene.create` take
`entities` as `{"lock.front_door": "unlocked"}` or `{"lock.front_door": {"state": "unlocked"}}`),
`snapshot_entities`, a script's `variables`. A call could open a door if it is or names:

- a lock's service other than `lock` (locking is never held back);
- a door entity: a lock, anything on a lock's own device (a Nuki's "unlatch" and "Lock 'n' Go" buttons open the door
  without its lock entity), anything named for unlocking or unlatching, or a group or a scene with one of those among
  its entities (its `entity_id` attribute), as a scene made on the spot by `scene.create` has;
- a device (`device_id`) with a door entity on it;
- a script, automation or scene (named, or a script run by its own service, `script.<name>`) whose setup names any
  of these, or runs one that does, read up to five deep;
- `entity_id: all` for a domain with a door entity in it: every button includes the unlatch one, every light doesn't.

**What can't be seen into counts as if it would open one**: a room, a floor or a label (`area_id`, `floor_id`,
`label_id`), whose entities aren't read; a template where the target or the service is; a script, automation or
scene whose setup can't be read (one made by `scene.create` has none) or is nested deeper than five; `entity_id: all`
for scripts, automations or scenes, or through `homeassistant.turn_on` and its like (every entity); a device when the entity registry can't be read; and a service that runs what
TARS can't read (`OPAQUE` in `ha_tool.py`): code (`shell_command`, `python_script`, `pyscript`, `command_line`),
`rest_command`, an add-on's input (`hassio.addon_stdin`), and the integrations that send a device a raw command
(`mqtt`, `zwave_js`, `zha`, `deconz`, `esphome`, `knx`, `modbus`). Each of these is made only for a voice or chat
that may unlock; for a plugin, only with the `unlock` grant ([plugins](#plugins)).

**Not caught**, because nothing in the call names them: an automation that a change sets off by itself (an
`input_boolean` turned on that an automation watches, to unlock), a template entity or helper whose own action unlocks
(its setup is YAML Home Assistant doesn't show), anything outside Home Assistant listening for a change (Node-RED),
and an integration's own service that isn't in `OPAQUE`. Keep those out of reach, or name them for unlocking (an
entity named so counts as a door).

## Setting it up

About half an hour, on the Pi (or the Mac while you try it).

1. **Home Assistant.** Already running somewhere on the home network? Use that. Otherwise, on the Pi:
   `cd deploy/home-assistant && docker compose up -d` (Docker first: `curl -fsSL https://get.docker.com | sudo sh`);
   `deploy/install-pi.sh` then keeps it, and the broker, up ([after a power cut](deployment.md#after-a-power-cut)).
   Open `http://<the Pi>:8123`, make the owner account, set the home's location, and add your devices' integrations
   (Settings, Devices & services). For devices that report over MQTT, start the broker too. First its passwords, one
   user for Home Assistant and one for each device, made in Mosquitto's own image so the file ends up owned by
   Mosquitto (user 1883) and readable by nobody else, as it requires (it warns about anything looser now, and later
   versions refuse to start):

   ```bash
   cd deploy/home-assistant
   docker run --rm -it -v "$PWD/mosquitto:/m" eclipse-mosquitto:2 sh -c 'touch /m/passwords &&
     chown root:root /m/passwords && chmod 600 /m/passwords &&
     for user in "$@"; do mosquitto_passwd /m/passwords "$user" || exit 1; done &&
     chown 1883:1883 /m/passwords' -- homeassistant nuki
   ```

   It asks for each one's password. A device added later: the same command with just its user, then
   `docker restart mosquitto`. Then `docker compose --profile mqtt up -d`, and add the MQTT integration. Each user
   may only read and write what [`mosquitto/acl`](../deploy/home-assistant/mosquitto/acl) says: Home Assistant
   everything; a device only the topics under its own user's name (so name the Nuki's user `nuki`, as its topics are
   `nuki/...`), and Home Assistant's discovery. A device whose topics are under another name needs its own lines
   there. TARS's own user, for [the front door](presence.md#the-front-door), is added by `deploy/install-pi.sh`.
2. **A token for TARS.** In Home Assistant: your profile, Security, Long-lived access tokens, Create token. Put it in
   `.env` as `HOME_ASSISTANT_TOKEN`. A separate Home Assistant user for TARS, not an administrator, limits what the
   token can do.
3. **Say what TARS may work.** With `[household] maintainers` set, most devices are added by asking for them
   ([adding a device](#adding-a-device)); a lock is written here. In `config.local.toml` (this machine's own settings, never committed): `[home] url`,
   who may unlock, and a `[[home.devices]]` for each device, by the name people call it, with its entity id (Settings,
   Devices & services, Entities). `config.toml`'s `[home]` has every setting, commented.

   ```toml
   [home]
   url = "http://127.0.0.1:8123"
   unlock_voices = ["alon"]          # names from the web UI's Voices page; empty: nobody unlocks by voice
   unlock_chats = ["Alon"]           # names from [telegram] people; empty: nobody unlocks from a chat
   unlock_challenge = true           # a voice says back three random digits before it unlocks

   [[home.devices]]
   name = "front door"
   entity = "lock.front_door"
   door = "binary_sensor.front_door_door"
   ```

4. **An Android TV box, if there is one.** On the TV: turn on ADB debugging (on a Fire TV: Settings, My Fire TV,
   About, click the device name seven times, then Developer Options), and check HDMI-CEC is on. Add it with
   `kind = "androidtv"` and its `address` today; it needn't be fixed in the router. TARS keeps where it last found
   the box and its hardware (MAC) address in `voice_data/found.json`, and if the router gives it another address,
   finds it again by knocking on the ADB port across the home network and matching that address. Then run
   `uv run python -m voice_assistant.androidtv pair` and tick "Always allow" on the TV. `... androidtv look` shows
   what TARS sees; `... androidtv do "play Toy Story on Stremio"` tries the agent (the core one, without a plugin's
   rules).
5. **Check it.** `uv run voice-assistant --check` has a line for Home Assistant and one for each device: what it
   reads, whether it answers, and what to do if not. Then restart TARS and try each device aloud;
   `journalctl --user-unit voice-assistant | grep -E 'home:|tv:'` shows every call and what the device answered,
   the devices TARS started with, any that isn't connected and why, and a box or blaster found at a new address.

### Home Assistant's own setup

With `[home] config_dir` (on the Pi, `"deploy/home-assistant/config"`), Home Assistant's setup is kept as a git
history on this machine (`haconfig.py`), so any change to it can be seen and undone: its YAML (automations, scripts,
scenes), its custom integrations, and `.storage`, where it keeps its integrations, devices, entities and areas. Its
logs, its history database and the files it rewrites every few seconds stay out (a `.gitignore` TARS writes).

- **Every backup pass** (every 15 minutes) commits whatever changed since the last, "Changes made in Home Assistant":
  what someone did in Home Assistant's own app is in the history too. The first pass starts it. Passes come from
  [the backup](backup.md)'s timer, so `[backup]` has to be on; `--check` says when it isn't.
- **`uv run voice-assistant --ha-config`** lists the latest changes, newest first, with the files each touched.
- **`uv run voice-assistant --ha-config-restore <change>`** puts the setup back as it was at that change: it stops Home
  Assistant (which writes `.storage` as it stops, and would undo the restore), puts the files back, keeps that as one
  more change, and starts it again. Nothing in the history is rewritten, so a restore can itself be undone.
- **In the backup, sealed.** `.storage` holds the integrations' passwords and tokens, and the keys Home Assistant signs
  its logins with: whoever has those has the house, its lock included. So the history never leaves this machine as it
  is. `uv run voice-assistant --ha-config-key` puts a new `HA_CONFIG_KEY` in `.env` (it doesn't print it: copy it
  from `.env` into a password manager yourself), and each pass after seals the history with it (AES-GCM) for the
  backup's next snapshot. Without the key, nothing goes to the bucket, and `--check` says so. A new Pi opens it with
  `--ha-config-from-backup` ([backup.md](backup.md)); without the key it can't, so keep that copy.

Home Assistant runs as root in its container and writes some files only root may read, so every git command runs as
root in a throwaway container of Home Assistant's own image, which has git: nothing else to install, and it works
whether Home Assistant is running or not. What a change did outside Home Assistant, a Bluetooth device unpaired or a
cloud login revoked, isn't in these files, and a restore can't bring it back: the device may need pairing again.

### Changing Home Assistant's setup

The home_assistant tool also works Home Assistant's setup (`ha_setup.py`), for TARS's maintainers (`[household]
maintainers`; none named: nobody; looking is for anyone):

| Said | What happens |
|---|---|
| "Did Home Assistant find anything new?" | what it found on the network and waits to add: "your Samsung TV, as a media player" |
| "Add the TV" | its setup, step by step: a step that only asks to confirm is confirmed once they say yes |
| "Add a Shelly" | an integration started by name, its questions asked in conversation |
| "Call the Switcher 'boiler' and put it in the bathroom" | the device renamed, and put in that room |
| "Remove the AirVisual integration" | what would go said first, with any device TARS works that would stop; done on a later "yes" |
| "Undo that" | the setup put back as it was before a change, after a "yes": Home Assistant restarts |

- **No secret through a chat.** A step that asks for a password, a token or a code, or a sign-in in a browser, isn't
  filled in by TARS: the reply is a link to that step on Home Assistant's own page (at an address a phone can reach,
  as a camera's live link is), and a password someone types to TARS anyway isn't passed on.
- **Twice for what's hard to take back.** Removing an integration, or undoing a change, takes two turns: the first
  says what would happen, and only a later message from the same person, within ten minutes, does it.
- **Held back as the house's changes are.** A change to the setup waits for the turn to be over, so a draft thrown
  away changes nothing (nor counts as the first of the two turns), and none is made in a reply that searched the web
  or in a turn a door's lock set off.
- **Every change kept.** With `[home] config_dir`, each change is committed to [Home Assistant's setup
  history](#home-assistants-own-setup), before and after, and the reply says it can be undone; "undo" restores the
  commit before it.
- **Only what Home Assistant has.** An integration is added by its domain, from those Home Assistant ships with or
  already has installed. Installing new code into it (HACS, a custom integration) isn't something TARS does: that's
  someone else's code running in the house's hub, and it's for a person to read first.

## What leaves the house

Home Assistant, the devices and the TV box are all on the home network; TARS talks to them directly. What the models
see is the conversation, as for any request: which device was asked about, and what the home tool answered
("front door reports locked"). A task on the TV is the exception: the model working it sees the TV's screen, as text
and as screenshots, while it works. A plugin may reach out too, and says so: `examples/my_house` looks titles up on
IMDb. A camera's snapshot or live link goes to the person who asked: the snapshot to their TARS page (kept on the
machine) and their Telegram chat (to Telegram, like any file it sends), and the live link is to Home Assistant on the
home network by a name their phone can reach (its Tailscale name if it has one), signed so it opens without the token
and expires on its own. The models never see the picture. A display's drawing sends what was asked for, in the
asker's words, to its image model (Retro Diffusion's, or OpenAI's); the picture goes back only to the person who
asked.

A [house command on the Pi](#house-commands-on-the-pi) goes to no model when it's said: its words join the
conversation the models get with the next request that goes to them. Its audio still goes to the cloud's speech to
text, unless [local first](#local-first) is on: then a command Vosk hears on the Pi goes to no speech to text either,
and only a request that isn't one is sent, whole, once it's over
([what leaves the machine](architecture.md#what-leaves-the-machine)).

## Things to know

- **The token is a key to the house.** It lives in `.env`, which never leaves the machine.
- **The web UI needs a passkey only once [sign-in](web-ui.md#signing-in) is on**, and TARS can lock the door and run
  the boiler from what it hears. Unlocking is the one change it won't make without a voice it knows, sure, asking for
  it.
- **"Sent" is honest, and an IR device's status is a guess.** An IR device can't report back: TARS says it sent the
  command, and its status says it's Home Assistant's guess. So asked to change one, TARS does even when the status
  says it's already that way ("turn off the AC" when it says off): someone may have used its remote since. Asked to
  set an AC Home Assistant has as off, it turns it on first, since an IR one may send nothing while it's "off". And
  someone can say "the AC is actually off" when it didn't take.
- **ADB is a key to the TV.** Anyone on the home network whose key the TV accepted can work it; TARS's key is in
  `voice_data/androidtv/`. The TV's "Allow USB debugging?" is what lets a new one in, and only
  `androidtv pair` makes it ask. If the TV stops accepting TARS's key (a reset, sometimes a restart), TARS doesn't ask
  again by itself: it says so when asked for the TV, and tells the maintainers once, in their chats, to pair it again.
- **A device that doesn't answer costs a sentence, not the reply.** Home Assistant down, a box off the Wi-Fi: TARS
  says what didn't work, and everything else goes on. What a device announces on its own is said without network
  addresses or errors' names; those are in the log.
- **Who's home** is a device too, `who's home`, with only a status, when [presence](presence.md) is on: "who's home?"
  is answered from whose phone is on the home Wi-Fi. It's the one device a Telegram chat has.
- **Not yet:** working the house from Telegram (a chat can't unlock, but could check and change the rest), scenes
  ("going to bed"), evals of the TV's agent on a real TV, and a saved run of the house's scenario evals
  ([evals](evals.md#method)).
