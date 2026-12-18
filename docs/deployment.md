# Running TARS at home

How to run TARS on a Mac while working on it, and on a Raspberry Pi 4 (or 5) as the household's assistant: install,
operation, storage and backup, and a first test run.

TARS is local-first: the Pi listens, records, serves the web UI and learns voiceprints. Nothing leaves the house
until a wake is confirmed, and then only the turn itself, and only to the services `.env` has keys for:

- **Deepgram,** on its EU servers: your request's audio, and a voice message sent on Telegram, for speech to text.
- **Cartesia:** TARS's reply text, a sentence at a time, for its voice.
- **Cerebras:** the conversation so far (requests tagged with who's speaking, and TARS's replies), for the answer.
- **OpenAI:** the same conversation for turns that need the web or the TARS page, or when Cerebras
  can answer, and a request's recording (or a Telegram voice message) when Deepgram fails. With an Android TV box in
  `[home]`, the TV's agent also sends it the TV's screen, as text and screenshots, step by step, while it works a
  task in the background ([the house](home.md#what-leaves-the-house)).
- **Telegram,** with `[telegram]` on: what's written and said in the household's chats with TARS, and what it sends
  there ([TARS on Telegram](telegram.md)).
- **Your own S3 bucket,** with `[backup]` on: a copy of everything TARS keeps, encrypted at rest, every 15 minutes
  ([backing up to S3](backup.md)).

With `[presence]` on, TARS also signs into the home network's routers every 30 seconds, on the home network, to see
whose phone is connected ([who's home](presence.md)); that never leaves the house either.

Without the backup, the event log, the audio kept for learning, voiceprints and the web UI never leave it
([what leaves the machine](architecture.md#what-leaves-the-machine)).

```
                 home network (Wi-Fi)                               internet
┌──────────────── Raspberry Pi 4 ────────────────┐
│ voice-assistant.service                        │── request audio / text ──► Deepgram, Cerebras, OpenAI, Cartesia
│   wake → double-check → answer                 │     (only after "hey TARS")
│   writes voice_data/events/ (SQLite + WAVs)    │
│ voice-assistant-web.service  :8080             │◄── phone / laptop browser (http://<pi>.local:8080)
│   the React page + API over the same log       │◄── away from home: Tailscale (optional)
│   regroup voices, switch wake models           │
│ voice-assistant-backup.timer (optional)        │── every 15 min, encrypted ──► an S3 bucket
│ voice-assistant-telegram.service (optional)    │── asks for new messages ──► Telegram ◄── the household's phones
└────────────────────────────────────────────────┘
```

## On the Mac, with a USB speakerphone

```bash
uv sync --all-extras && cp .env.example .env    # then your keys in .env: OpenAI, Deepgram, Cartesia, Cerebras
uv run voice-assistant --list-devices
```

Plug the speakerphone in and look for its name in the list. If it isn't marked as the default (`*`), put part of
its name in `config.local.toml` (this machine's own settings, never committed, over `config.toml`):

```toml
[audio]
input_device = "PowerConf"
output_device = "PowerConf"
```

Set
`[llm] home_city` and `home_country` to where the house is (empty in the repo), so "what's the weather?" is
about home. Then:

```bash
uv run voice-assistant --mic-test   # speak: the level, speech and wake-word meters should move; no API key needed
uv run voice-assistant              # say "hey TARS" and ask something
uv run voice-assistant --web        # in a second terminal: http://127.0.0.1:8080
```

The first start downloads the double-check's recognizer (40 MB), the speech detector (2 MB), the end-of-turn model
(8 MB) and the speaker model (25 MB) into `models/`. Expect about 2 seconds from when you stop talking to TARS's first
sound, as on the Pi in use (a benchmark gets 1.2-1.5 s), a little more when you sounded mid-thought: Deepgram's Flux
decides when you're done, and TARS prepares the answer meanwhile ([response time](latency.md)). A question TARS hands
to OpenAI (the web, the news) starts with a short "Let's see." or the like. macOS asks for microphone access the first
time; if TARS hears nothing, check System Settings → Privacy & Security → Microphone for your terminal.

## Without a microphone

TARS can run with no microphone or speaker at all, on Telegram and the web UI only: on a small server, a laptop or
any machine with Docker. `[audio] enabled = false` says so. Then the voice assistant refuses to start (saying so),
`--check` skips the audio checks with one line, the Status page doesn't expect the voice assistant, the web UI has no
pages about hearing, and a reminder due aloud goes to its person's Telegram chat ([reminders](reminders.md#on-telegram)).
Settings that are for a microphone or speaker (`[audio] echo_cancel`, `[home] own_speaker`, `commands_on_pi`,
`remote`) are refused with it off.

It needs none of the voice's packages: `uv sync --frozen` without extras installs TARS without them (the optional
extra `voice`: the sound devices, which need PortAudio, the wake word and its check, and the models that hear), on a
machine with no sound card. A command that does need them (`voice-assistant`, `--mic-test`, `--list-devices`,
`--enroll`, `--text`) says so and how to get them.

### With Docker

[`deploy/docker/`](../deploy/docker/) has an image of chat-only TARS and a `compose.yaml` that runs its Telegram and
web UI processes over one folder. From nothing:

1. **A bot.** On Telegram, message [@BotFather](https://t.me/BotFather), send `/newbot`, pick a name and a username
   ending in `bot`, and keep the token.
2. **A model key.** An OpenAI API key: it answers, and writes down voice messages.
3. **Your chat id.** Open the bot and send it anything, then open `https://api.telegram.org/bot<token>/getUpdates` in
   a browser: it's under `message.chat.id`.
4. **Four files' worth**, next to `deploy/docker/compose.yaml` (or in a folder of your own with a copy of it):

   ```bash
   cd deploy/docker
   printf 'OPENAI_API_KEY=sk-...\nTELEGRAM_BOT_TOKEN=123456:ABC...\n' > .env
   printf '[audio]\nenabled = false\n\n[telegram]\nenabled = true\npeople = { Alon = 123456789 }\n' > config.local.toml
   mkdir -m 700 voice_data      # TARS's folder: the container runs as uid 1000, so on Linux: sudo chown 1000 voice_data
   ```

5. **Start it.** `docker compose up -d --build` (about two minutes the first time), then
   `docker compose exec web voice-assistant --check`, which should pass with no audio warnings. (Run inside the web
   UI's container, it can see the web UI; a container of its own can't.)
6. **Say hello.** Send the bot "hi": TARS answers. The web UI is at <http://127.0.0.1:8080> on that machine.

`docker compose logs -f telegram` follows it. The image runs as a user of its own with a read-only filesystem, no
capabilities and nothing written outside `voice_data/`, and the web UI listens on this machine only: to reach it from
elsewhere, put it behind a proxy with HTTPS and turn on [sign-in](web-ui.md#signing-in). TARS's own updater
(`[updates]`) is for a git checkout on a Pi and stays off: a container is updated by building or pulling a new image
(`git pull && docker compose up -d --build`). On a Mac with Colima (`brew install colima docker docker-compose &&
colima start`), the first build and start took under two minutes.

## Install on the Pi

On Raspberry Pi OS (64-bit, Bookworm or later), with the speakerphone plugged in:

```bash
git clone https://github.com/alon-pilosoph/tars.git ~/voice-assistant
~/voice-assistant/deploy/install-pi.sh
```

[`deploy/install-pi.sh`](../deploy/install-pi.sh) installs the system packages in
[`deploy/pi-packages.txt`](../deploy/pi-packages.txt) (PortAudio and ALSA's tools; TARS's browser runs on a
[Fly Sprite](browser.md#on-a-sprite), for which it installs the `sprite` command) and uv, the Python packages (every one has a
ready-made build for the Pi, so nothing compiles; the web UI's build is committed, so the Pi needs no Node), gives
TARS its own user on the household's Mosquitto when there are doors to listen to
([the front door](presence.md#the-front-door)),
downloads the models, lists the audio devices, and installs and starts the systemd user units, at boot too: the
assistant and the web UI, TARS on Telegram with `[telegram]` on ([setting it up](telegram.md#setting-it-up)), and the
backup's timer with `[backup]` on ([backing up to S3](backup.md)), and, when Home Assistant runs from
`deploy/home-assistant` on the Pi, a timer that brings its containers back if any is down
([after a power cut](#after-a-power-cut)). Then it runs `voice-assistant --check`.

Every key is optional: it says what TARS does without the ones `.env` doesn't have, and stops only when hearing,
thinking or speaking has no service at all; add keys and run it again
([running on the keys there are](architecture.md#running-on-the-keys-there-are)). It's safe to rerun, and it
restarts the services, so after a `git pull` it puts the new code in use. A mistake in `config.toml`, or a stage left
with no key, stops a service instead of restarting it every few seconds: `journalctl` says what's wrong. So does a
missing speakerphone, and plugging it in starts TARS again
([`deploy/99-tars-speakerphone.rules`](../deploy/99-tars-speakerphone.rules)).

When TARS gets something wrong (a slow "Yes?", no answer, a reply that promised and did nothing), run
`/what-just-happened` in Claude Code from a clone of this repo, with what you noticed and when ("it said one second
and nothing happened, around 11:45"). It reads the service's log and the event database on the Pi over SSH (set
`TARS_SSH=user@host`, or it asks), lays out what TARS heard and did, finds the code behind each step, and proposes
fixes, changing nothing until you pick one ([`.claude/skills/what-just-happened`](../.claude/skills/what-just-happened/SKILL.md)).

On the Pi, set `[audio] input_device` and `output_device` to the speakerphone's name in `config.local.toml`: the
system's default output is the headphone jack. A speakerphone that only works at its own rate (the Anker PowerConf
takes 48 kHz and nothing else, and on Linux nothing converts for it) is opened at that rate, and TARS converts to and
from it. If the Pi doesn't see the speakerphone at all, `journalctl -k | grep -i -E "usb|over-current"` says why:
over-current on all four ports at once is a damaged cable (try another, with a data line), and nothing at all is a
cable that only charges. A speakerphone that's heard but silent (`--check` says "very quiet") may have its own mute
on: the PowerConf's light is red then.

Each service is sandboxed ([the services](security.md#the-services-on-the-machine)): it writes only to the project's
folder and `~/.cache` (Telegram also to `~/.sprites`, the `sprite` command's login, for the browser's link), can't use
`sudo`, and has a `/tmp` of its own. Something
of your own that writes elsewhere (a plugin's files outside `voice_data/`) gets "Read-only file system": keep it under
the project's folder. What the services make is readable by their user alone (`UMask=0077`): to read their files as
someone else, use that user.

By hand, the steps are at the top of each unit:
[`deploy/voice-assistant.service`](../deploy/voice-assistant.service),
[`deploy/voice-assistant-web.service`](../deploy/voice-assistant-web.service),
[`deploy/voice-assistant-telegram.service`](../deploy/voice-assistant-telegram.service), and
[`deploy/voice-assistant-backup.service`](../deploy/voice-assistant-backup.service) with
[`deploy/voice-assistant-backup.timer`](../deploy/voice-assistant-backup.timer), and
[`deploy/voice-assistant-update.service`](../deploy/voice-assistant-update.service) with its timer, and
[`deploy/voice-assistant-home.service`](../deploy/voice-assistant-home.service) with its timer. A rerun with
`[telegram]`, `[backup]`, `[browser]` or `[updates]` off stops and disables that unit.

### Updates

With `[updates] enabled = true` (and `[household] maintainers`, who are told), TARS updates itself: what's merged into
`[updates] branch` (`main`) is on the Pi within minutes, with no SSH. A timer runs `voice-assistant --update` every
ten minutes ([`deploy/voice-assistant-update.timer`](../deploy/voice-assistant-update.timer)), and each pass
(`updater.py`):

1. **Fetches the branch.** Nothing new: done.
   **The Pi on a branch of its own** (a live test, with changes that aren't merged): what's merged isn't installed
   over it. With everything merged already in it, it's up to date. Otherwise the maintainers are told, once for each
   new version: "There's an update for me (...), but I'm running a version with changes of my own (the branch: how
   many), so I won't install it over them", and someone merges it in by hand or switches it back.
2. **Decides whether it may install by itself.** Not when the update changes the database (a new step in
   `store.MIGRATIONS`, which code can't take back) or the system (packages in `deploy/pi-packages.txt` not installed
   yet, a changed device rule): the maintainers get "There's an update for me (...). It changes ..., so I'm asking
   first." in their chats, with an **Install** button, and it waits for a tap, which installs it at once. The system's
   part is done by `deploy/tars-system`, the one thing TARS may run as root, through a sudoers rule for it alone
   ([security](security.md#the-services-on-the-machine)), so no password is asked. Only a change to `tars-system`
   itself is left to a person: they're told to run `git pull && deploy/install-pi.sh`, which asks for sudo once to
   install it.
3. **Waits for a quiet moment:** nobody's spoken to TARS for three minutes, and no errand is running.
4. **Keeps what it would need to go back:** the database (through SQLite's backup API) and `config.local.toml`, under
   `voice_data/events/updates/`. The five newest copies stay.
5. **Installs:** fast-forwards the checkout and runs `deploy/install-pi.sh`, then `--check --silent` must find
   nothing ✗ (silent: the voice is made but not said, and nothing is listened to, since it may be the middle of the
   night), and every service must still be running a minute later.
6. **Goes back if any of that fails:** the services stopped, the checkout back where it was, the database restored
   (when the update had changed it) and the config, the installer run again. That version isn't tried again; a newer
   one is.
7. **Tells the maintainers** either way, in plain words: "I've updated myself: ...", or what failed and that it went
   back. The update trigger then runs too, so anyone who asked to hear what's new does ([skills](skills.md)).

What it can't catch is an update that starts and checks fine but behaves wrongly: what's merged still matters.
`journalctl --user-unit voice-assistant-update` shows each pass; `systemctl --user start voice-assistant-update`
runs one now.

### After a power cut

The Pi comes back by itself, with nobody logged in: the services start at boot (lingering), TARS waits for Home
Assistant and the network and follows the house again once they answer, and a body (an Atom in another room)
connects again on its own. Home Assistant and Mosquitto have Docker's restart policy, which isn't always enough: after
one cut Docker brought Home Assistant back and left Mosquitto down without a word. So `voice-assistant-home.timer`
runs `docker compose up -d` in `deploy/home-assistant` two minutes after boot and every five minutes after; a
container that's down, then, is back within five. To stop one on purpose, disable the timer first
(`systemctl --user disable --now voice-assistant-home.timer`), or it comes back. An update that changes
`compose.yaml` restarts Home Assistant from `install-pi.sh`, before its check, and the check waits for Home Assistant
to finish starting (up to four minutes; 30 s when it doesn't answer at all), since until then its devices aren't
there and the update would take itself back.

Two things software can't do:

- **The case has to switch on by itself.** An Argon ONE (V2, or M.2, for the Pi 4) waits for its button when power
  comes back, unless the jumper on its board is moved from pins 1-2 to 2-3 ("always on"). Unplug it, open the case,
  move the jumper. Other cases with a power button may have a setting like it.
- **A cut in the middle of a write can harm the SD card.** Shut down first when you can (`sudo shutdown now`);
  [the backup](backup.md) is there for when a card does die. A UPS HAT, or a power bank that passes power through,
  rides out short cuts.

The system journal on Raspberry Pi OS is kept in memory, so what happened just before a cut is gone after it. To keep
it (`journalctl -b -1` then shows the boot before), once: `sudo mkdir -p /var/log/journal && sudo systemctl restart
systemd-journald`.

### Merging with a comment

A comment of just `#automerge` on a pull request, from the repository's owner, squash-merges it once its checks pass
([`.github/workflows/automerge.yml`](../.github/workflows/automerge.yml)): a merge from the GitHub app on a phone, or
from wherever the pull request was read. It reacts 👀 when it starts and 🚀 once merged; when a check fails, or
something's pushed after the comment, it doesn't merge and says why on the pull request, and a fresh `#automerge`
tries again. Anyone else's comment, or one with more in it, does nothing.

It merges as the owner, with their token, so one is needed once: a fine-grained personal access token for this
repository alone, with **Contents**, **Pull requests** and **Workflows** read and write (Workflows, for a pull request
that changes a workflow), saved as the repository's Actions secret `AUTOMERGE_TOKEN`. Without it, `#automerge` fails
and says the secret's missing. The owner's merge is what `main`'s ruleset lets past its required approval, as one by
hand is ([wishes](wishes.md#setting-it-up)), and it sets off CI and the site's deploy on `main`, which a merge by the
workflow's own token wouldn't.

### Trying it on a simulated Pi first

[`deploy/sim/run.sh`](../deploy/sim/run.sh) runs TARS on a simulated Pi 4 in a container, from this clone: the Pi's
OS and architecture, the packages `install-pi.sh` installs (the same list), its user, cores and memory. Any Docker
engine does. See [the simulator](simulator.md) for what it is and isn't, and its devices.

```bash
deploy/sim/run.sh test                              # TARS's tests, on the simulated Pi
deploy/sim/run.sh uv run python -m voice_assistant.browser view https://wolt.com   # anything, run on it
```

## Recognizing people from the start

Voices are grouped in the web UI as people use TARS, and naming one makes a voiceprint. To recognize someone before
that, send them a [recording session](web-ui.md#recording-sessions): a link to a page on their phone that has them
say twelve sentences into TARS's own speakerphone, plain talking, and makes their voiceprint on it from them. A
voiceprint is per mic: in a room with a body (the Atom), a dozen requests to it, named on the Voices page, make that
mic's ([self-learning](self-learning.md)).

```bash
uv run voice-assistant --record-session voice --for NAME   # the link, to NAME's Telegram chat if they have one
```

The older way works on a machine where TARS isn't running, at a terminal beside the mic:

```bash
uv run voice-assistant --record-voice NAME   # ~10 min guided session: wake phrases and read-aloud sentences
uv run voice-assistant --enroll NAME         # NAME's voiceprint from those sentences
```

## Things to know

- **Reaching it.** Open `http://<pi-name>.local:8080` on the home network. Until sign-in is on
  ([signing in](web-ui.md#signing-in): passkeys, over HTTPS from a Tailscale certificate), anyone there can use it, so
  never forward the port to the internet; to use it away from home, put the Pi and the phone on
  [Tailscale](https://tailscale.com) and open `http://<pi-name>:8080`. It only answers to IP addresses, `localhost`,
  `*.local`, `*.ts.net` and single-label names; add any other name to `[web] allowed_hosts`. For a name of your
  own, such as `home.example.com`, point its DNS A record at the Pi's Tailscale address (`100.x.y.z`): it resolves
  anywhere, but only connects from your tailnet.
- **Storage.** A wake window is 3 s (96 KB), a request about 4 s (130 KB), and near-misses keep at most 10 an hour.
  A quiet home makes about 12 MB a day; with a TV on, wakes the check turns away can make it 30 MB or more. Audio
  training wouldn't learn from is dropped after `[learning] keep_audio_days` (7), and a near-miss's row with it; audio
  with an answer, or an automatic label training uses, is kept, since it's the training data. With the backup on, a
  request's audio leaves the card after a month.
- **Backup.** SD cards die, and the labels are the valuable part. With `[backup]` on, everything TARS keeps goes to an
  S3 bucket every 15 minutes, with a snapshot of the database, voiceprints, wake models and `config.local.toml`
  every six hours, and old audio leaves the Pi for the bucket ([backing up to S3](backup.md)).
- **Separate processes, one log** ([how](architecture.md#the-web-ui)). Speaker ID picks up new voiceprints on its own.
- **Upgrades.** `git pull && deploy/install-pi.sh`. The database upgrades itself the first time any of TARS's
  processes opens it after the pull: the assistant, the web UI, Telegram or a backup pass.
- **When something's wrong**, `uv run voice-assistant --check` checks everything in one go: the API keys (a warning
  with what TARS does without any that are missing), both audio devices, the local models, echo cancellation (only
  when it's on; it warns when the devices' delay is over 0.5 s), the voiceprints, OpenAI, Cerebras, Deepgram,
  Cartesia and Telegram (each with how long it took, Deepgram on the servers `deepgram_host` names, Telegram's bot
  token when `[telegram]` is on, and any without a key or not in use skipped), the voice (it says "TARS is ready."),
  the mic (3 s of listening: muted, too quiet or fine), storage, the web UI, Home Assistant and each device in the
  house (with `[home]` devices), TARS's own speaker (with `[home] own_speaker`: its volume, or why it can't be
  turned), each router (with `[presence]`: signed into, and whose phone it sees), the backup (the bucket, and how the
  last pass went), the browser (with `[browser]`: its model, the link to its Sprite, which wakes it, and errands waiting
  while nothing runs them) and the systemd services. Each problem comes with what to do about it, and
  it exits 1 if anything is broken. It never hangs on a device: one that
  doesn't open in time is a failure. Without a terminal, the web UI's **Status** page shows much of the same when
  it's opened or refreshed: whether each process is running, the services with their own status pages, Home
  Assistant, how the backup's last pass went, and the Pi's temperature, power and disk.

## A first test run

With `[learning] log_events = true` and speaker ID on, run the assistant and the web UI side by side
(`uv run voice-assistant`, and `uv run voice-assistant --web --host 0.0.0.0` in a second terminal), then spend 20
minutes on this:

| Do | Expect in the web UI (press Refresh) |
| --- | --- |
| 8× "hey TARS" plus a real request (the weather, a quick fact…) | conversations on Home, each with your voice |
| 2× "hey TARS", then say nothing | two wakes under Review: "Nobody spoke", no guess |
| "hey cars", "hey Mars", "hey stars" | nothing (with `[wake] ask` on: "Did you call me?"; answer "no" and the wake is guessed not real) |
| "hey TARS" quietly from across the room | maybe a near-miss; said again louder, it's guessed real |
| 10 minutes of TV in the background | ideally nothing; any false wake shows up in Review |
| "send me a lasagna recipe" | a link or a note under Sent, and "It's on the TARS page." |
| a second person, 5+ requests | a second voice in Voices |

Then answer the wakes in Review, and in Voices name your voice and press Regroup voices: the next bare "hey TARS"
should get "Yes?". Note down false wakes from the TV, missed wakes, wrong guesses, and anything that felt slow.

## Design decisions

### Where the learning happens

| What | Learns from | Where | How long |
| --- | --- | --- | --- |
| **Voiceprints** (who's talking) | requests in a named voice (5+) | the Pi, on Regroup voices | seconds |
| **The wake model and its double-check**, as a pair | synthetic voices plus the household's labeled wakes and near-misses | a bigger machine, now and then | tens of minutes ([`training/`](../training/README.md)) |

**Decision: the Pi runs the models; a bigger machine trains them.** Voiceprints rebuild in a few minutes, once a night, so
the Pi does that itself. Training a wake pair takes tens of minutes and needs the training data folder, so it runs elsewhere and
the Pi only runs the pairs; see [self-learning](self-learning.md#learning-from-it) for how they're installed and
switched. The experiments where more wake model training made it worse, and accented clips hurt it, were single
runs, and stage 1 varies widely from run to run
([training](../training/README.md#reproducibility)). So a new pair should be trained rarely, once
there's a good number of new labeled wakes, more than once per attempt, and always tested end to end before it's
installed.

### If this ever became a product

For many households the picture flips: devices upload events to cloud storage, the UI is hosted with accounts, and
training runs as cloud jobs, where the payoff is a generic model improving from every household's opted-in labels.
That brings authentication, consent and retention for recordings made inside homes, and hosting costs. For one
household, the Pi-only setup is simpler and private, which is why TARS is built that way.

## Limitations

- **The web UI is for the home network, or a tailnet away from home**; never forward its port. Turn on sign-in
  ([passkeys](web-ui.md#signing-in)) so being on the Wi-Fi isn't enough.
- **The backup is AWS's.** It needs an S3 bucket and an IAM key ([backing up to S3](backup.md)); without them,
  nothing leaves the Pi but the turns themselves.
- **Measured on the development Mac.** The wake stages' cost and the response times come from the Mac; the Pi should
  be comfortable (stage 1 is tiny), but running the wake model and the voice's playback at once on the Pi is still to
  be checked ([what's next](roadmap.md#3-tars-stop-interrupting-a-reply)).
