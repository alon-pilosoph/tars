# One household's own devices

This is how one house plugs into TARS: a [plugin](../../docs/home.md#your-own-devices) for what Home Assistant
doesn't work there, and the Home Assistant setup for what it does. It's an example, not something to follow: your
devices will differ, and most of them need no plugin at all.

| Device | How | Here |
|---|---|---|
| Nuki smart lock | Home Assistant, over MQTT | `lock.front_door` in config |
| Switcher water heater | Home Assistant, with its own timer | `switch.boiler` in config |
| Electra AC, no Wi-Fi of its own | the plugin: a Tuya IR blaster, codes learned from its remote | `ac.py`, `ac_onboard.py` |
| Samsung TV, Polk Signa S2 soundbar | the plugin: the same blaster, their published IR codes | `ir.py` |
| Soehnle Airfresh Clean Connect 500 air purifier | the plugin: Bluetooth LE from the machine TARS runs on | `purifier.py` |
| Fire TV Stick | TARS's Android TV box, with "play" going straight to Stremio, or to live Channel 11 and 12 | `direct_play.py`, `channels.py` |

The blaster (`blaster.py`) is shared: one Tuya "Smart IR" on the home network, worked locally with
[tinytuya](https://github.com/jasonacox/tinytuya), never through Tuya's cloud.

## The config

In `config.local.toml`, beside `config.toml` (its devices are then taken in with `voice-assistant --devices-import`,
[by hand](../../docs/home.md#by-hand)):

```toml
[home]
url = "http://127.0.0.1:8123"
unlock_voices = ["alon"]

[home.plugins.my_house]
module = "examples.my_house"
grant = ["TUYA_LOCAL_KEY", "PURIFIER_ATOM_KEY", "STREMIO_AUTH_KEY", "home_assistant", "tv_agent", "devices", "announce", "tell"]
blaster = { id = "bf0123456789abcdef", address = "192.168.1.50", version = "3.5", control_type = 2 }

[[home.devices]]
name = "front door"
entity = "lock.front_door"
battery = "sensor.front_door_battery"

[[home.devices]]
name = "boiler"
entity = "switch.boiler"
details = ["sensor.boiler_remaining_time"]
timer = { service = "switcher_kis.turn_on_with_timer", field = "timer_minutes", max = 150 }

[[home.devices]]
name = "AC"
kind = "my_house.ac"
state = "binary_sensor.ac_light"      # optional: a light sensor on the AC's own indicator, in Home Assistant

[[home.devices]]
name = "TV"
kind = "my_house.remote"
codes = "samsung-tv"
awake_from = "fire tv"                # the Fire TV sleeps and wakes with the TV (HDMI-CEC): it says if the TV is on

[[home.devices]]
name = "soundbar"
kind = "my_house.remote"
codes = "polk-re9641"

[[home.devices]]
name = "fire tv"
kind = "my_house.firetv"
address = "192.168.1.60"
```

and in `.env`, beside `HOME_ASSISTANT_TOKEN`, the blaster's local key as `TUYA_LOCAL_KEY`. `uv sync --all-extras`
installs tinytuya (the `my-house` extra) and adb-shell (`tv`).

## The AC

An AC remote sends its whole screen with every press: mode, temperature, fan, swing. Electra's also sends power as a
toggle: one bit that means "switch over". The same press turns the AC on when it's off and off when it's on, and a
press without that bit changes the settings and leaves the power alone. That's why the Smart Life app's on button
sometimes did nothing: its "on" was a settings-only code, and its "off" was the toggle.

So TARS makes its own codes. It starts from the one published for Electra's remotes
([IRelectra](https://github.com/barakwei/IRelectra): 34 bits, Manchester, power as a toggle), and if the AC doesn't
answer to it, `ac_onboard` records the AC's own remote, works out which bits are the toggle, the mode, the
temperature, the fan and the swing, and checks the result against every press it heard, bit for bit. From that
profile (`voice_data/ac/profile.json`) TARS makes any setting the remote could, and decides itself whether to send
the toggle:

- **on**, **off**: the toggle, even when TARS thinks the AC is already that way: whoever asks can see it, and TARS
  can't. Not within a minute of TARS sending that same toggle itself, though: that's the same ask twice (said again,
  or retried), and a second toggle would switch the AC straight back. An **on** then sends only its settings.
- **set** (a temperature, a mode, a fan speed): only the settings, never the power. Unless the words heard ask for it
  to come on ("turn on the AC on heat"): then it's an **on** with those settings, whatever the model called it, so an
  AC someone turned off with the remote doesn't stay off while TARS says it's done.
- **is_on**, **is_off**: someone says "the AC is on", and TARS corrects what it thinks, sending nothing.

IR goes one way: TARS knows what it sent, not what the AC did. It keeps what it believes in `voice_data/ac/state.json`,
says "sent", not "it's on", and is corrected when someone used the wall controller. A light sensor on the AC's indicator
(`state`: any `binary_sensor` in Home Assistant, on when the light is) makes it sure: TARS reads the light before
deciding to toggle (and goes by it, not by who asks), checks it changed, and sends the toggle once more if the first was
missed, but never on a slow sensor's old reading, which would turn the AC straight back (`ac.py` says how).

## The TV and the soundbar

Their codes are published, one fixed code per button (`ir.py`): Samsung's from
[IRDB](https://github.com/probonopd/irdb), Polk's RE9641 remote (the Signa S2's) from
[Flipper-IRDB](https://github.com/Lucaslhm/Flipper-IRDB). The soundbar does volume, mute, bass, voice, night and its
sound modes; the TV its inputs and menus, and on and off. Besides the power button, which switches it either way,
Samsung has codes that only turn it on and only off, so "turn on the TV" can never turn it off. Not every set takes
them: `python -m examples.my_house.ir test TV` tries each on yours. If yours ignores them, TARS uses the power button
instead, but only when the Fire TV says the TV is the other way.

## The Fire TV

It's TARS's own Android TV box ([the house](../../docs/home.md#an-android-tv-box)), with one change: "play Ratatouille"
goes straight to Stremio, in seconds and with no model working the screen. The title is looked up on IMDb's public
search suggestions (Stremio's add-ons go by IMDb's ids), its page opened by link
(`stremio:///detail/movie/tt0382932/tt0382932`, or a series' `.../tt13443470:1:3` for season 1 episode 3), the first
stream chosen, and it's said to be playing only once the stick's media session says so. A series without an episode
opens its page, and TARS asks which. Another app, or a title IMDb doesn't find, goes to the agent as usual, told how
Stremio lists streams (the plugin's own rule for it). The title asked for is all that goes to IMDb.

### The Stremio library

With `STREMIO_AUTH_KEY` in `.env`, "play The Iron Giant" looks in the household's own Stremio library first
(`stremio.py`), by all or part of the name, so it's the film they added and not another of that name. If several fit, TARS asks which. It
then asks the account's stream add-ons for copies and picks one that starts soon: 1080p, up to 8 GB for a film or 3 GB
for an episode, ready on a debrid service or well shared, and no cinema recordings or other languages' dubs. That very
copy is opened from the beginning; if it doesn't start, the title's page is opened and its first stream chosen, as
without the account. It never goes on from where it was left off: that place is cleared in the account before it plays,
and if the stick says it's playing from further in all the same, it's cleared and started once more, and TARS says so if
that didn't help. A title that isn't in the library is found on IMDb, and its copy chosen the same way.

The key is a signed-in session's: sign in at [web.stremio.com](https://web.stremio.com) and take `auth.key` from
`profile` in the page's local storage. It opens the whole account, so keep it in `.env` only; signing out there ends
it. All TARS changes in the account is the place where a title it's about to play was left off. A plugin with a `grant`
needs `STREMIO_AUTH_KEY` in it.

It's put on in the background, Stremio opened and the copy chosen while the TV comes on (a link to a copy crashes
Stremio if it's what starts it), and TARS speaks up only if something goes wrong; asking for something else, or pressing a button, stops it. Names get misheard, so the library's titles are given to
speech to text to lean towards, and one that still isn't clear comes back to the model with the library's list, for it
to choose from. "Streamio" is Stremio too.

### Live channels

"Put on Channel 12" and "put on Channel 11" go through fixed steps, with no model working the screen (`channels.py`):
Channel 12 in Keshet's 12+, Channel 11 in Kan Box, both Android TV apps sideloaded on the Fire TV. Neither takes a link
to its live channel, so the app is closed, opened again to start from a known screen, and worked by its remote, each
step waiting for what the app shows. It runs in the background, up to a minute, and TARS says how it went. It's on only
once the box says the app is making sound and its menu has gone, since neither app has a media session and 12+'s home
page plays previews; so an ad before the channel counts. That page's banner changes, so the 12 LIVE tile is found by
where it is, and its position would need updating if the app changes.

"Put the news on", with no channel said, asks which of the two before anything changes. Behind a VPN 12+ says it's for
subscribers: TARS says that, rather than that nothing played.

`play` with a link as the title (`app = "youtube"`) opens that video, for a skill (docs/home.md#skills) or a link sent
in a chat. YouTube may
stop at "who's watching", so with no sound a press takes the profile that has the focus and the link is sent again.
On a Fire TV it takes a `youtu.be` link and opens its home page, so a short link is made the long kind first. The box
can only say there's sound, not which video it is, and that home page has ads that make sound.

With `youtube = "smarttube"` on the Fire TV, YouTube links play in [SmartTube](https://github.com/yuliskov/SmartTube)
instead, a YouTube app for TVs installed from its own releases, with no ads and no "who's watching" (the YouTube app is
used if it isn't installed). A video starts from its link, 25 to 37 s from cold on a Fire TV Stick; a playlist opens as
a list with its first video focused, which one press starts. Behind a VPN, YouTube refuses SmartTube its streams and
it spins forever, so it's left out of the VPN. Its 2025 releases had a stolen signing key: check a release's signature
before installing it, and leave its own updates off.

### The TV and soundbar with it

Waking the Fire TV doesn't turn this TV on, so with `tv_address` and `tv_input` set, anything that needs the picture
goes through `screen.py` first: a channel, a title, an app, a task, "turn on the TV". If the TV is off, it's turned on
by IR, and TARS waits for the TV to say so over the network (Samsung's `:8001/api/v2/`, no pairing). Then its input is
chosen by IR, and the soundbar's power button pressed. If the TV is already on, only its input is chosen.

With `tv_address`, the Fire TV also asks the TV itself whether it's on, for [`[home] tvs`](../../docs/home.md#tvs): on
any input, and whichever remote turned it on. When the TV doesn't answer, the Fire TV's own awake or asleep stands in.

The soundbar can't say whether it's on, and its one button switches it either way. So it's pressed only when the TV
was certainly off, and again when TARS turns the TV off. Turned off with the TV's own remote, the soundbar stays on,
and the next time TARS turns the TV on it switches the soundbar off: "turn on the soundbar" fixes that.

## The air purifier

A Soehnle AC500 has no Wi-Fi and no Home Assistant integration of its own, but its Bluetooth takes commands and reports
its state, with no pairing. `purifier.py` speaks that protocol, as [narolinus/soehnle-ac500](https://github.com/narolinus/soehnle-ac500)
worked it out: on, off, fan, auto and night modes, UV and its 2, 4 or 8 hour timer. A change is "done" once its own
status shows it. Set `address`, found with any Bluetooth scanner, where it shows as `AC500`; it has to be in range of
the machine TARS runs on.

Left unplugged for days it stops taking commands until it's turned on once at its panel. TARS says so rather than
trying. Coming back from a short power cut it stays in standby and still listens.

Its Bluetooth can also be switched off at its own panel, and then nothing reaches it at all (it's what made it
"disappear" in November 2026; being turned off doesn't do it, a night's watch showed). So the voice assistant watches
it: every five minutes it listens ten seconds for its broadcast, never connecting, and when it's gone unheard for a
quarter of an hour, TARS's maintainers are told once, in their chats ("press its Bluetooth button, or unplug it for ten
seconds"), and again when it's back. A request it answers counts as heard. When it's the Pi that can't listen at all
(its Bluetooth stuck, which a Pi's sometimes is), twice running, TARS switches the Pi's Bluetooth off and on
(`bluetoothctl`, allowed to the `bluetooth` group) and listens again; only if that doesn't fix it are the maintainers
told, and never as the purifier being gone. Two of them in range show as `AC500` with
different addresses: the one in a room away is faint (around -88 dBm) and may not answer at all from there.
`watch = false` on a purifier stops its watch: it's still worked, best effort, but nobody is told when it goes quiet
(for one whose link is known to be flaky, until it gets an Atom).

### A purifier in another room

One out of the Pi's range is reached through an M5Stack Atom Lite beside it, running our own firmware
([`firmware/atom-lite-bt`](../../firmware/atom-lite-bt/src/main.cpp)): it keeps a Bluetooth connection to the purifier
ready, and TARS uses it over Wi-Fi, a request at a time, so a command is confirmed by the purifier's own status in
about a second and a half. The protocol stays in `purifier.py`; the Atom only carries the bytes. Give the purifier
`atom`, the Atom's address on the home network, and put the key it shares with the Atom in `.env` as
`PURIFIER_ATOM_KEY` (the plugin's grant names it, as above):

```toml
[[home.devices]]
name = "bedroom purifier"
kind = "my_house.purifier"
address = "48:87:2D:00:00:01"
atom = "tars-bt-bedroom.local"
```

What the purifier does, which the firmware works around (found in November 2026): it takes a request's commands only
on a fresh connection, after the hello frames, so each connection carries one request and is replaced after; and it
drops a connection after about 13 seconds without a hello, so the ready one gets a hello every few seconds. Through
ESPHome's Bluetooth proxy, and ESPHome's own Bluetooth stack, connections hung or never came up; NimBLE, which the
firmware uses, connected every time.

While the Atom holds its purifier, nothing else can connect to it (Soehnle's app included).

The watch asks the Atom when the purifier last answered. When it's the Atom that doesn't answer (unplugged, or off the
Wi-Fi), twice running, the maintainers are told so, once, and again when it's back; never as the purifier being gone.
The Atom's light: green, all well; orange, the purifier hasn't answered for a minute; red, no Wi-Fi.

### The purifier beside the Pi, held ready too

Made fresh for each request, a connection from the Pi's own Bluetooth took about eight seconds (its aluminium case
dulls it), before the command itself. So the purifier in the Pi's own range is held ready the same way, by the purifier
bridge ([`bridge.py`](bridge.py)): the Atom's firmware in Python, on the Pi, which every TARS process (voice,
Telegram, the web UI) goes through, since the purifier takes one connection at a time. Give that purifier
`atom = "127.0.0.1"`, and run the bridge as a service:

```sh
cp examples/my_house/tars-purifier-bridge.service ~/.config/systemd/user/   # its address is on ExecStart's line
systemctl --user daemon-reload && systemctl --user enable --now tars-purifier-bridge
```

It heals itself, in steps, and the maintainers hear only about what none of them fixed:

- **A request** that hits a Bluetooth error is tried again on a fresh connection (the purifier device's own tries).
- **The bridge**, failing to connect for two minutes, switches the Pi's Bluetooth off and on; still failing after
  five and a half, it stops, and systemd starts it afresh (`Restart=always`): a fresh process is what brought it back
  when restarting Bluetooth alone didn't (2026-11-19). The watch's "is the purifier there?" is answered at once,
  never behind a reconnect, so a busy bridge isn't taken for a dead one.
- **The voice assistant**, when the bridge doesn't answer two looks in a row, restarts it (`systemctl --user restart
  tars-purifier-bridge`, as the same user) and listens again; only if it still doesn't answer are the maintainers
  told.

## Setting it up

The house's Home Assistant runs on the Pi ([setting it up](../../docs/home.md#setting-it-up)), with the MQTT broker
for the Nuki (`docker compose --profile mqtt up -d`).

1. **The Nuki.** In the Nuki app, the lock's settings, MQTT (under Smart Home, or Features & Configuration): host the
   Pi's address, port 1883, user `nuki` with its Mosquitto password, and Home Assistant auto discovery on. Leave
   Wi-Fi power mode on Automatic. The lock connects to the Pi, so the Pi's address mustn't change: use its name on the
   home network if the app takes one (the router's, like `homepi.lan`), or fix the address, in the router or, if the
   router can't, on the Pi itself (an address outside the router's range). The lock, its door sensor and its
   battery appear in Home Assistant within a few minutes; if not, reload the MQTT integration. Use the ids they have
   (`lock.front_door_2` is fine).
2. **The Switcher.** Home Assistant finds it on the home network: add the Switcher integration. A newer Switcher asks
   for the account's email and a token, from the page the
   [integration's documentation](https://www.home-assistant.io/integrations/switcher_kis) links to.
3. **The blaster.** `uv run python -m tinytuya scan` lists Tuya devices on the network with their id, address and
   version. The local key is only in Tuya's cloud, once: at platform.tuya.com, make a free account and a Cloud
   project (Smart Home, data center Central Europe for a Smart Life account made in Israel); in it, Devices, Link App
   Account, and scan the code with the Smart Life app; then `uv run python -m tinytuya wizard` with the project's
   Access ID and Secret. It writes `devices.json` (git ignores it): the blaster is the entry whose category is
   `wnykq`. Put its key in `.env` as `TUYA_LOCAL_KEY`, its id, address and version in the plugin's `blaster`, and
   delete `devices.json`, `tinytuya.json`, `snapshot.json` and `tuya-raw.json`. Its address needn't be fixed: if the
   router gives it another, TARS finds it again by its id, which it announces on the home network every few seconds
   (`voice_data/found.json` keeps where it is now).
   If `--check` says the blaster "didn't say which IR protocol it speaks" (a v3.5 Smart IR doesn't), set
   `control_type`: 2 for the newer protocol, or 1; the one the TV obeys with `python -m examples.my_house.ir press TV
   power` is it.
4. **The AC.** `uv run python -m examples.my_house.ac_onboard published` writes Electra's published profile, then
   `... ac_onboard try`, watching the AC: it sends four codes and asks what the AC did each time (settings without
   the toggle, the toggle, 26 degrees without it, the toggle again). Four yeses mark the profile checked. If the
   second didn't turn the AC on, record its remote instead: with the remote 30 cm from the blaster,
   `... ac_onboard capture` asks for one button at a time and what the remote's screen shows after it; then
   `... ac_onboard fit`, which writes the profile only if it makes every press again bit for bit, and `try`.
5. **The TV and the soundbar.** `uv run python -m examples.my_house.ir press soundbar volume_up` should make it
   louder, and `... ir test TV`, with the TV on, tries its on, off and power codes and saves what worked.
6. **The Fire TV.** As any Android TV box ([setting it up](../../docs/home.md#setting-it-up), step 4).
7. **The Atom, for a purifier in another room.** In `firmware/atom-lite-bt`, copy `src/secrets.example.h` to
   `src/secrets.h` and fill it in (`openssl rand -base64 32` for its key, which goes in TARS's `.env` too), set
   `NAME` and `PURIFIER` (the purifier's address) in `platformio.ini`, plug the Atom into a computer with
   [PlatformIO](https://platformio.org) and `pio run -e usb -t upload`. After that it needs only power, beside the
   purifier, from a USB-A port (a USB-C charger gives the Atom Lite nothing); updates go over Wi-Fi
   (`pio run -e ota -t upload`).

`uv run voice-assistant --check` then has a line for each: the blaster answers, the AC's profile was tried on the
AC, the TV's codes were tried on it, and the Fire TV answers.

## Moving from the first version

Before this was a plugin, all of it was part of TARS (the `house-v1` tag). To move a house set up then:

- `mv voice_data/firetv voice_data/androidtv`: the Fire TV's ADB key, so it isn't paired again.
- In `config.local.toml`: `[home] blaster` moves to `[home.plugins.my_house] blaster`, beside
  `module = "examples.my_house"`; the AC's `kind = "ac"` becomes `"my_house.ac"`; an `ir` device becomes
  `kind = "my_house.remote"` (and the TV gains `awake_from = "fire tv"`); the Fire TV becomes `"my_house.firetv"`;
  the lock and the boiler drop `kind`, and the boiler's `remaining` becomes `details = [...]` with its `timer`.
- `voice_data/ac/` and `voice_data/ir/` stay as they are: the AC's profile, what TARS thinks of it, and which TV codes
  worked. The plugin's `BACKUP_FILES` names both, so with the [backup](../../docs/backup.md) on they're in its
  snapshot.
