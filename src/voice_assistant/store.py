"""Where self-learning TARS keeps everything: one SQLite database plus the audio and files next to it.

The assistant and the web UI share the folder (voice_data/events/, gitignored) from two processes, so the database
runs in WAL mode and every multi-step change is one IMMEDIATE transaction. events.py (wakes, near-misses, voices),
conversations.py (turns, sent items), reminders.py (timers, reminders, messages), presence.py (who's home),
recording.py (recording sessions and their takes), browser/errands.py (the errands queued for TARS's browser) and
feeds.py (the feeds each person follows), pages.py (how each site's pages are read), skills.py (what TARS is
taught: skills), memory.py (what TARS knows about each person and the household) and myself.py (the wishes: what
TARS was asked for and couldn't do) build on this.
"""

import secrets
import sqlite3
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path

import numpy as np

from .audio import save_wav
from .config import ConfigError

DB_FILE = "events.db"  # in the event log's folder

# How far TARS has looked back on each conversation for what to remember (reflect.py): it can go on later, in a chat.
NEVER_LEARN = """CREATE TABLE never_learn (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    person TEXT NOT NULL,            -- whose it was, as memories.person has it
    about TEXT NOT NULL DEFAULT '',
    text TEXT NOT NULL,              -- what the look back isn't to keep again (memory.Memory.never)
    at REAL NOT NULL
)"""
LOOKED_BACK = """CREATE TABLE looked_back (
    conversation_id INTEGER PRIMARY KEY,
    through_turn INTEGER NOT NULL,   -- the last turn looked at
    at REAL NOT NULL,
    tries INTEGER NOT NULL DEFAULT 0 -- looks that failed since the last that worked
)"""

# As self-repair shipped (a step that has shipped never changes); MISTAKES is it now.
MISTAKES_V1 = """CREATE TABLE mistakes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at REAL NOT NULL,                -- when it was found (repair.py)
    conversation_id INTEGER NOT NULL,
    turn_id INTEGER,                 -- where it went wrong, if the model said
    signs TEXT NOT NULL,             -- what brought the conversation to the model: "asked again at turn 12, ..."
    wanted TEXT NOT NULL,            -- what the person wanted
    happened TEXT NOT NULL,          -- what TARS did instead
    cause TEXT NOT NULL,             -- the likely cause
    cause_key TEXT NOT NULL,         -- a slug for the cause: the same cause seen twice is one line in the report
    not_code INTEGER NOT NULL DEFAULT 0, -- 1: not the code's to fix (a device off, an outage)
    told REAL,                       -- when the morning report had it; NULL: not yet
    verdict TEXT,                    -- fix | fine, a maintainer's tap; NULL: no answer yet
    verdict_by TEXT,
    verdict_at REAL
)"""
MISTAKES = """CREATE TABLE mistakes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at REAL NOT NULL,                -- when it was found (repair.py)
    conversation_id INTEGER NOT NULL,
    turn_id INTEGER,                 -- where it went wrong, if the model said
    signs TEXT NOT NULL,             -- what brought the conversation to the model: "asked again at turn 12, ..."
    wanted TEXT NOT NULL,            -- what the person wanted
    happened TEXT NOT NULL,          -- what TARS did instead
    cause TEXT NOT NULL,             -- the likely cause
    cause_key TEXT NOT NULL,         -- a slug for the cause: the same cause seen twice is one line in the report
    not_code INTEGER NOT NULL DEFAULT 0, -- 1: not the code's to fix (a device off, an outage)
    told REAL,                       -- when the morning report had it; NULL: not yet
    verdict TEXT,                    -- fix | fine | fixed, its cause's answer; NULL: none yet
    verdict_by TEXT,
    verdict_at REAL,
    severity TEXT,                   -- state | wrong | repeat | slow | other: how much it mattered to the person
    proposal TEXT                    -- the change TARS would make, in plain words
)"""
CAUSES = """CREATE TABLE causes (
    key TEXT PRIMARY KEY,            -- a mistake's cause_key (repair.py)
    title TEXT NOT NULL,             -- the cause, in a few plain words: "False wakes"
    asked REAL,                      -- when a maintainer was asked about it; NULL: never (each cause is asked once)
    verdict TEXT,                    -- fix (Do it) | fine (Leave it); NULL: no answer yet
    verdict_by TEXT,
    verdict_at REAL,
    fixed_at REAL                    -- when its fix was installed: a mistake after it, and it's asked again
)"""
FIXES = """CREATE TABLE fixes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at REAL NOT NULL,                -- when a maintainer said to build it (fixer.py)
    kind TEXT NOT NULL,              -- repair: a cause's fix | wish: a wish built at home
    ref TEXT NOT NULL,               -- the cause's key, or the wish's id
    title TEXT NOT NULL,             -- what it is, in a few words
    state TEXT NOT NULL,             -- queued | running | waiting | ready | merged | installed | failed
    branch TEXT,                     -- claude/fix-<id>-...
    pr INTEGER,
    head TEXT,                       -- the pull request's latest commit, as last seen
    sha TEXT,                        -- its merge commit
    tries INTEGER NOT NULL DEFAULT 0, -- runs of the fixer: the first, then one each time CI failed
    checked TEXT,                    -- the commit it was last sent back for
    moved REAL,                      -- when it last moved: a run, a new commit
    note TEXT                        -- why it failed, when it did
)"""
REPAIR_CHECKED = """CREATE TABLE repair_checked (
    conversation_id INTEGER PRIMARY KEY,
    through_turn INTEGER NOT NULL,   -- the last turn checked
    at REAL NOT NULL,
    tries INTEGER NOT NULL DEFAULT 0 -- checks that failed since the last that worked
)"""

# AUTOINCREMENT so an id is never reused: the web UI deletes rows while the assistant adds them, and a reused id
# would silently attach a new wake to an old conversation (or delete it along with one).
DEVICES = """CREATE TABLE devices (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,       -- lower case: what it's called by (devices.py)
    spec TEXT NOT NULL,              -- JSON: the device, as a [[home.devices]] entry has it, its name included
    added REAL NOT NULL,
    person TEXT                      -- who had TARS add it; NULL: from config.toml, or by hand
)"""
DEVICES_LOG = """CREATE TABLE devices_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at REAL NOT NULL,
    person TEXT,                     -- who asked; NULL: by hand, on the machine
    what TEXT NOT NULL,              -- imported | added | renamed | removed | undid
    before TEXT,                     -- JSON: the device as it was; NULL: there was none
    after TEXT                       -- JSON: as it became; NULL: it's gone
)"""
TABLES = {
    "events": """CREATE TABLE events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    kind TEXT NOT NULL,              -- wake | near_miss
    wake_score REAL,
    outcome TEXT,                    -- answer | ask | ignore (wakes only)
    heard TEXT,                      -- what the double-check heard
    confidence REAL,                 -- the double-check's learned-layer confidence, if any
    wake_model TEXT,
    check_model TEXT,
    audio TEXT,                      -- the window the double-check heard (relative to the folder)
    utterance_audio TEXT,            -- the request that followed, if any
    transcript TEXT,
    follow TEXT,                     -- asked | said_nothing | not_for_us
    speaker TEXT,                    -- speaker ID's guess at the time
    speaker_score REAL,
    embedding BLOB,                  -- voice embedding of the request (for clustering)
    label TEXT,                      -- real | not_real, given by a person (wins over auto_label)
    cluster_id INTEGER,
    cluster_pinned INTEGER DEFAULT 0, -- 1 = a person put it there; re-clustering leaves it alone
    room TEXT                         -- the room whose body heard it (rooms.py); NULL: before rooms
)""",
    "clusters": """CREATE TABLE clusters (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT,                       -- a person's name once someone names the cluster
    kind TEXT DEFAULT 'unknown',     -- person | not_person | unknown
    created REAL NOT NULL
)""",
    "conversations": """CREATE TABLE conversations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started REAL NOT NULL,
    ended REAL,
    wake_event_id INTEGER,           -- the wake that started it (events.id), if any
    via TEXT,                        -- telegram: a chat on Telegram; NULL = by voice
    room TEXT                        -- the room it was held in (rooms.py); NULL: before rooms, or not by voice
)""",
    "turns": """CREATE TABLE turns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id INTEGER NOT NULL,
    ts REAL NOT NULL,
    role TEXT NOT NULL,              -- person | tars
    text TEXT,
    audio TEXT,                      -- person turns: what they said (the first request shares the wake's copy)
    speaker TEXT,                    -- person turns: speaker ID's guess at the time
    not_for_tars INTEGER DEFAULT 0,  -- person turns: overheard, TARS stayed quiet
    corrected_text TEXT,             -- person turns: what they really said, typed in the web UI
    rating TEXT,                     -- tars turns: good | bad, from the web UI
    timings TEXT,                    -- tars turns: JSON seconds by stage, as in the assistant's log (see TIMINGS)
    answered_by TEXT,                -- tars turns: quick | look_up | ponder | fallback | openai | pi (llm.QUICK...)
    failed_at TEXT,                  -- tars turns that failed: stt | llm | tts | other
    error TEXT,                      -- tars turns that failed: what went wrong
    quick_service TEXT               -- tars turns: the service whose quick reply was used (Groq, Cerebras)
)""",
    "reminders": """CREATE TABLE reminders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created REAL NOT NULL,
    kind TEXT NOT NULL,              -- timer | reminder | message
    text TEXT,                       -- what to say; a timer's optional label
    for_name TEXT,                   -- who it's for, by name; NULL = whoever is there
    from_name TEXT,                  -- who set it, if known
    set_via TEXT NOT NULL,           -- voice | web | telegram
    conversation_id INTEGER,         -- the conversation it was set in, by voice
    due REAL,                        -- when; NULL = when for_name's voice is next heard
    needs_ack INTEGER NOT NULL,      -- 1 = said again until acknowledged
    repeat_every_s REAL NOT NULL,
    max_tries INTEGER NOT NULL,
    status TEXT NOT NULL,            -- scheduled | waiting | acknowledged | said | missed | cancelled
    tries INTEGER NOT NULL DEFAULT 0,
    next_at REAL,                    -- when it's next said; NULL while waiting for someone's voice, or when over
    last_said REAL,
    acked_at REAL,
    acked_by TEXT,                   -- the recognized voice; NULL = unknown voice, or the web UI
    acked_via TEXT,                  -- voice | web | telegram
    channel TEXT NOT NULL DEFAULT 'voice', -- where it's said: voice (aloud) | telegram (their chat) | phone (a call)
    reported TEXT,                   -- set in a chat, said aloud: the last status told back to that chat
    kept_aloud INTEGER NOT NULL DEFAULT 0  -- 1: Telegram couldn't post it, so it stays aloud whoever's out
)""",
    "items": """CREATE TABLE items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id INTEGER,
    turn_id INTEGER,                 -- the TARS turn that sent it
    ts REAL NOT NULL,
    kind TEXT NOT NULL,              -- link | note | list | file
    title TEXT NOT NULL,
    scope TEXT NOT NULL,             -- person | household
    for_name TEXT,                   -- scope person: who asked (speaker ID), if known
    seen INTEGER DEFAULT 0,
    url TEXT, site TEXT, description TEXT,  -- link
    body TEXT,                       -- note: short markdown
    entries TEXT,                    -- list: JSON [{"text": ..., "done": false}]
    file TEXT, mime TEXT, size INTEGER,     -- file: where it's stored (relative to the folder)
    file_name TEXT,                  -- file: the name it downloads as
    delivered REAL                   -- when it was posted to its person's Telegram chat, if it was
)""",
    "remote_files": """CREATE TABLE remote_files (
    path TEXT PRIMARY KEY,           -- as the rows that keep it name it (relative to the folder)
    uploaded REAL NOT NULL,          -- when it went to the bucket ([backup], backup.py)
    size INTEGER NOT NULL,           -- as uploaded: a copy fetched back must be as long
    offloaded REAL,                  -- when it was removed from the machine, being in the bucket; NULL = on both
    fetched REAL                     -- when it was last brought back from the bucket, if it was
)""",
    "meta": """CREATE TABLE meta (
    key TEXT PRIMARY KEY,            -- "id": this database's own, which a backup marks its bucket with (backup.py);
                                     -- "presence_routers": how each router last answered the assistant (presence.py)
    value TEXT NOT NULL
)""",
    "errands": """CREATE TABLE errands (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created REAL NOT NULL,
    person TEXT NOT NULL,            -- whose: their accounts, their chat
    goal TEXT NOT NULL,              -- the errand, as the brain put it
    asked_via TEXT NOT NULL,         -- voice (aloud at home) | telegram
    status TEXT NOT NULL,            -- queued | running | done | failed
    started REAL,                    -- when the Telegram service took it
    ended REAL,
    answer TEXT                      -- what the person was told
)""",
    "presence": """CREATE TABLE presence (
    person TEXT PRIMARY KEY,         -- as [presence] people names them
    home INTEGER,                    -- 1 home, 0 out; NULL until the routers have said (presence.py)
    since REAL,                      -- when they came home or went out, as far as the routers can tell
    last_seen REAL,                  -- when a router last saw their phone
    updated REAL NOT NULL,           -- when the assistant last wrote this row
    via TEXT                         -- home: the door they opened from outside to come in (doors.py); NULL: by phone
)""",
    "usage": """CREATE TABLE usage (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at REAL NOT NULL,                -- when the call ended
    service TEXT NOT NULL,           -- openai, cerebras, groq, anthropic, deepgram, cartesia
    kind TEXT NOT NULL,              -- llm, stt or tts (usage.py)
    model TEXT NOT NULL,             -- the model, or the voice
    person TEXT NOT NULL DEFAULT '', -- who it was for (person_key); '' when not known
    channel TEXT NOT NULL DEFAULT '',-- voice, telegram, web, errand, skill or background
    room TEXT NOT NULL DEFAULT '',   -- where it was heard, once there are rooms
    input INTEGER NOT NULL DEFAULT 0,      -- tokens, for llm
    output INTEGER NOT NULL DEFAULT 0,
    reasoning INTEGER NOT NULL DEFAULT 0,  -- of output
    cached INTEGER NOT NULL DEFAULT 0,     -- of input
    searches INTEGER NOT NULL DEFAULT 0,   -- web searches made in the call
    seconds REAL NOT NULL DEFAULT 0,       -- audio heard, for stt
    characters INTEGER NOT NULL DEFAULT 0, -- text spoken, for tts
    reported INTEGER NOT NULL DEFAULT 1    -- 0: the provider said nothing of it (a call cut off): counted, not measured
)""",
    "usage_told": """CREATE TABLE usage_told (
    month TEXT NOT NULL,             -- YYYY-MM
    share INTEGER NOT NULL,          -- the cap's percent the maintainers were told of: 80 or 100 (usage.py)
    at REAL NOT NULL,
    PRIMARY KEY (month, share)
)""",
    "door_events": """CREATE TABLE door_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at REAL NOT NULL,
    door TEXT NOT NULL,              -- as [[presence.doors]] names it
    action INTEGER NOT NULL,         -- the lock's: 1 unlock, 2 lock, 3 unlatch, 4 Lock 'n' Go... (doors.ACTIONS)
    trigger INTEGER NOT NULL,        -- 0 an app (Auto Unlock too), 1 by hand, 2 its button, 6 auto lock, 172 MQTT...
    key TEXT NOT NULL,               -- key:<the app's auth id> or code:<the keypad code's id>
    auto_unlock INTEGER NOT NULL,    -- 1: the phone's Auto Unlock did it
    person TEXT,                     -- whose key it is (person_key), as known then; NULL: nobody's named it
    guess TEXT,                      -- an unnamed key's opening: whose phone came home around then, if just one did
    guess_at REAL,                   -- when that phone came home: two openings in one homecoming are one arrival
    settled INTEGER NOT NULL DEFAULT 0  -- 1: compared with who came home (guess is final)
)""",
    "door_keys": """CREATE TABLE door_keys (
    key TEXT PRIMARY KEY,            -- as door_events.key
    person TEXT NOT NULL,            -- person_key, learned from their phone coming home as the door opened
    learned REAL NOT NULL
)""",
    "sessions": """CREATE TABLE sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    token TEXT NOT NULL UNIQUE,      -- the link's key (recording.py)
    kind TEXT NOT NULL,              -- voice | house | wake
    person TEXT NOT NULL,            -- whose voice, as TARS knows them
    created REAL NOT NULL,
    expires REAL NOT NULL,
    prompts TEXT NOT NULL,           -- JSON: what to say, in order (recording.Prompt)
    skipped TEXT NOT NULL DEFAULT '[]', -- JSON: the prompts skipped, by id
    finished REAL,                   -- when the last prompt was done; the link works no more
    cloud INTEGER NOT NULL DEFAULT 0, -- 1: a house session whose takes may also go to Deepgram, as its page said
    mic TEXT NOT NULL DEFAULT 'tars', -- tars: recorded on TARS's speakerphone; here: on the page's own device
    device TEXT NOT NULL DEFAULT ''  -- with mic = here, the device's name ("Alon's phone")
)""",
    "takes": """CREATE TABLE takes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id INTEGER NOT NULL,
    prompt TEXT NOT NULL,            -- the prompt's id; one take a prompt (a redo replaces it)
    ts REAL NOT NULL,
    audio TEXT,                      -- NULL when nothing was heard
    seconds REAL NOT NULL,
    problem TEXT,                    -- nothing | quiet | loud | cut_off | short (recording.check); NULL = fine
    stopped TEXT NOT NULL            -- silence | tap | nobody: how the take ended (recording.py)
)""",
    "feeds": """CREATE TABLE feeds (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    person TEXT NOT NULL,            -- whose: as person_key has them (feeds.py)
    category TEXT NOT NULL,          -- theirs, in their words: "gaming", "israeli news"
    name TEXT NOT NULL,              -- the feed's, as it's told: "Ynet"
    url TEXT NOT NULL,               -- the feed itself, found from the site if a site was given
    added REAL NOT NULL
)""",
    "feed_seen": """CREATE TABLE feed_seen (
    person TEXT NOT NULL,
    link TEXT NOT NULL,              -- a story handed to the model for them: "what's new" is what isn't here
    at REAL NOT NULL,
    PRIMARY KEY (person, link)
)""",
    "page_sites": """CREATE TABLE page_sites (
    site TEXT PRIMARY KEY,           -- its host, without www: "haaretz.co.il" (pages.py)
    way TEXT NOT NULL,               -- quick | browser: how its pages are read
    paywalled INTEGER NOT NULL,      -- its pages say they're for subscribers
    learned REAL NOT NULL            -- tried the quick way again thirty days after
)""",
    "page_subscriptions": """CREATE TABLE page_subscriptions (
    person TEXT NOT NULL,            -- as person_key has them
    site TEXT NOT NULL,
    subscribes INTEGER NOT NULL,     -- what they said, yes or no: never asked again
    at REAL NOT NULL,
    PRIMARY KEY (person, site)
)""",
    "skills": """CREATE TABLE skills (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner TEXT NOT NULL,             -- a person's name, as TARS knows them, or "household" (skills.py)
    name TEXT NOT NULL,              -- lower case: what it's asked for by
    instructions TEXT NOT NULL,      -- what to do, in plain words
    purpose TEXT NOT NULL DEFAULT '', -- what it's for, so it's found by more than its name
    at TEXT NOT NULL DEFAULT '[]',   -- JSON: times of day it runs by itself, "19:55"
    days TEXT NOT NULL DEFAULT '[]', -- JSON: "mon"...; empty: every day
    say TEXT NOT NULL DEFAULT 'aloud', -- aloud | chat: where it says what it has to, run by itself
    paused INTEGER NOT NULL DEFAULT 0,
    created REAL NOT NULL,
    updated REAL NOT NULL,
    updated_by TEXT NOT NULL,        -- who taught it, or last changed it
    trigger TEXT,                    -- JSON: something happening it runs on (skills.trigger); NULL: none
    once REAL,                       -- when it runs, the one time, then it's gone; NULL: not a one-off
    tries TEXT,                      -- JSON: a one-off's tries so far, and who has one in hand (skills.OneOffs)
    before TEXT,                     -- as it was taught, once TARS dropped a question from it (habits.py); else NULL
    keep_asking INTEGER NOT NULL DEFAULT 0 -- put back by someone: TARS never changes it by itself
)""",
    "skill_runs": """CREATE TABLE skill_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    skill_id INTEGER,                -- the skill's, which may have been deleted since
    name TEXT NOT NULL,
    owner TEXT NOT NULL,
    at REAL NOT NULL,
    why TEXT NOT NULL,               -- "at 19:55", "Stacey just came home"
    said TEXT NOT NULL,              -- what it said; "" when there was nothing to do
    failed INTEGER NOT NULL DEFAULT 0 -- a one-off that didn't happen, given up; said: what they were told
)""",
    "wishes": """CREATE TABLE wishes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at REAL NOT NULL,
    person TEXT,                     -- who asked, as TARS knew them; NULL: not known
    via TEXT NOT NULL,               -- voice | chat | idea (TARS's own, from its nightly look: ideas.py)
    asked TEXT NOT NULL,             -- what they wanted, in a sentence
    why TEXT NOT NULL,               -- what stopped TARS, and what would make it possible
    granted REAL,                    -- when it was done (marked, or its build installed); NULL: still wished for
    build TEXT,                      -- its build (wishes.py): offered, left, building, ready, merged, failed, granted
    issue INTEGER,                   -- the GitHub issue asking for it
    pr INTEGER,                      -- the pull request that builds it
    sha TEXT,                        -- the pull request's merge commit
    tries INTEGER NOT NULL DEFAULT 0,  -- times its CI failed and it was sent back to be fixed
    checked TEXT,                    -- the commit it was last sent back for
    built_at REAL,                   -- when a maintainer said to build it
    head TEXT,                       -- the pull request's latest commit, as last seen
    moved REAL                       -- when its build last moved: a new commit, or sent back to be fixed
)""",
    "bodies": """CREATE TABLE bodies (
    device TEXT PRIMARY KEY,         -- the id in its key (bodykeys.py), like kitchen-3f9a1c
    room TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT '',
    public_key TEXT NOT NULL,        -- hex: the public half of its Ed25519 key; the private half is the body's alone
    created REAL NOT NULL,
    last_seen REAL,                  -- when it last connected
    revoked REAL                     -- when --body-remove took it away; NULL: paired
)""",
    "talk_tickets": """CREATE TABLE talk_tickets (
    token TEXT PRIMARY KEY,          -- sha256 of a one-time ticket the Talk page's body link shows (bodykeys.py)
    person TEXT,                     -- who's signed in on the page; NULL: sign-in is off, and nobody is known
    expires REAL NOT NULL,
    used REAL                        -- when a body link came with it; NULL: not yet
)""",
    "web_invites": """CREATE TABLE web_invites (
    token TEXT PRIMARY KEY,          -- sha256 of the one-time token in the link (signin.py)
    person TEXT NOT NULL,
    expires REAL NOT NULL,
    used REAL                        -- when a passkey was made with it; NULL: not yet
)""",
    "passkeys": """CREATE TABLE passkeys (
    id TEXT PRIMARY KEY,             -- the credential's id, base64url
    person TEXT NOT NULL,
    public_key BLOB NOT NULL,        -- COSE
    sign_count INTEGER NOT NULL,
    created REAL NOT NULL,
    last_used REAL,
    device TEXT                      -- the browser it was made in, as it said (its user agent)
)""",
    "web_sessions": """CREATE TABLE web_sessions (
    token TEXT PRIMARY KEY,          -- sha256 of the session cookie
    person TEXT NOT NULL,
    created REAL NOT NULL,
    expires REAL NOT NULL
)""",
    "settings_log": """CREATE TABLE settings_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at REAL NOT NULL,
    person TEXT,                     -- who asked TARS to change it; NULL: not known
    name TEXT NOT NULL,              -- section.key, as settings.ADJUSTABLE names it
    old TEXT NOT NULL,               -- JSON: what it was
    new TEXT NOT NULL                -- JSON: what it became
)""",
    "looked_back": LOOKED_BACK,
    "memories": """CREATE TABLE memories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    person TEXT NOT NULL,            -- as person_key has them; '' for the household's (memory.py)
    kind TEXT NOT NULL,              -- fact | like | style | thread | person
    about TEXT NOT NULL DEFAULT '',  -- its topic: "the car", "Ari", "answers"
    text TEXT NOT NULL,              -- in plain words, with dates written out
    said INTEGER NOT NULL DEFAULT 1, -- they said it; 0: TARS noticed it (a guess)
    private INTEGER NOT NULL DEFAULT 0, -- only ever in their own chat
    due REAL,                        -- a thread: when it happens
    until REAL,                      -- when it stops mattering; NULL: it lasts
    asked REAL,                      -- a thread: when TARS asked how it went
    source TEXT NOT NULL,            -- voice | chat | web | look back | moved
    turn_id INTEGER,                 -- the turn it came from, if one did
    created REAL NOT NULL,
    changed REAL NOT NULL,
    replaced REAL,                   -- when a correction replaced it, kept as history; NULL: as it is now
    replaced_by INTEGER              -- the memory that replaced it
)""",
    "never_learn": NEVER_LEARN,
    "mistakes": MISTAKES,
    "repair_checked": REPAIR_CHECKED,
    "causes": CAUSES,
    "fixes": FIXES,
    "devices": DEVICES,
    "devices_log": DEVICES_LOG,
}
INDEXES = [
    "CREATE INDEX events_ts ON events(ts)",
    "CREATE INDEX events_cluster ON events(cluster_id)",
    "CREATE INDEX turns_conversation ON turns(conversation_id)",
    "CREATE INDEX turns_audio ON turns(audio)",  # the first request's audio is shared with its wake
    "CREATE INDEX items_conversation ON items(conversation_id)",
    "CREATE INDEX reminders_status ON reminders(status)",
    "CREATE INDEX errands_status ON errands(status)",
    "CREATE INDEX takes_session ON takes(session_id)",
    "CREATE UNIQUE INDEX feeds_person_url ON feeds(person, url)",
    "CREATE INDEX memories_person ON memories(person)",
    "CREATE INDEX door_events_key ON door_events(key)",
    "CREATE INDEX usage_at ON usage(at)",
]
# Step n brings a database from version n - 1 (PRAGMA user_version) to n; a new database is made at the latest
# version from TABLES and INDEXES. A change to them needs a new step here, and a step that has shipped never changes.
MIGRATIONS = [
    [
        "ALTER TABLE turns DROP COLUMN speaker_score",
        "ALTER TABLE turns DROP COLUMN embedding",
        "CREATE INDEX events_cluster ON events(cluster_id)",
        "CREATE INDEX turns_audio ON turns(audio)",
    ],
    [
        "ALTER TABLE turns ADD COLUMN timings TEXT",
        "ALTER TABLE turns ADD COLUMN answered_by TEXT",
        "ALTER TABLE turns ADD COLUMN failed_at TEXT",
        "ALTER TABLE turns ADD COLUMN error TEXT",
    ],
    [
        (
            "CREATE TABLE reminders (id INTEGER PRIMARY KEY AUTOINCREMENT, created REAL NOT NULL, kind TEXT NOT NULL, "
            "text TEXT, for_name TEXT, from_name TEXT, set_via TEXT NOT NULL, conversation_id INTEGER, due REAL, "
            "needs_ack INTEGER NOT NULL, repeat_every_s REAL NOT NULL, max_tries INTEGER NOT NULL, "
            "status TEXT NOT NULL, tries INTEGER NOT NULL DEFAULT 0, next_at REAL, last_said REAL, acked_at REAL, "
            "acked_by TEXT, acked_via TEXT)"
        ),
        "CREATE INDEX reminders_status ON reminders(status)",
    ],
    ["ALTER TABLE turns ADD COLUMN quick_service TEXT"],
    [
        "ALTER TABLE conversations ADD COLUMN via TEXT",
        "ALTER TABLE reminders ADD COLUMN channel TEXT NOT NULL DEFAULT 'voice'",
        "ALTER TABLE reminders ADD COLUMN reported TEXT",
        "ALTER TABLE items ADD COLUMN delivered REAL",
        "UPDATE items SET delivered = ts",  # what was sent before Telegram isn't posted to a chat now
    ],
    [
        """CREATE TABLE remote_files (
    path TEXT PRIMARY KEY,
    uploaded REAL NOT NULL,
    size INTEGER NOT NULL,
    offloaded REAL,
    fetched REAL
)""",
        "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    ],
    [
        (
            "CREATE TABLE presence (person TEXT PRIMARY KEY, home INTEGER, since REAL, last_seen REAL, "
            "updated REAL NOT NULL)"
        ),
        "ALTER TABLE reminders ADD COLUMN kept_aloud INTEGER NOT NULL DEFAULT 0",
    ],
    [
        (
            "CREATE TABLE errands (id INTEGER PRIMARY KEY AUTOINCREMENT, created REAL NOT NULL, person TEXT NOT NULL, "
            "goal TEXT NOT NULL, asked_via TEXT NOT NULL, status TEXT NOT NULL, started REAL, ended REAL, answer TEXT)"
        ),
        "CREATE INDEX errands_status ON errands(status)",
    ],
    [
        (
            "CREATE TABLE sessions (id INTEGER PRIMARY KEY AUTOINCREMENT, token TEXT NOT NULL UNIQUE, "
            "kind TEXT NOT NULL, person TEXT NOT NULL, created REAL NOT NULL, expires REAL NOT NULL, "
            "prompts TEXT NOT NULL, skipped TEXT NOT NULL DEFAULT '[]', finished REAL)"
        ),
        (
            "CREATE TABLE takes (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id INTEGER NOT NULL, "
            "prompt TEXT NOT NULL, ts REAL NOT NULL, audio TEXT, seconds REAL NOT NULL, problem TEXT, "
            "stopped TEXT NOT NULL)"
        ),
        "CREATE INDEX takes_session ON takes(session_id)",
    ],
    [
        (
            "CREATE TABLE feeds (id INTEGER PRIMARY KEY AUTOINCREMENT, person TEXT NOT NULL, category TEXT NOT NULL, "
            "name TEXT NOT NULL, url TEXT NOT NULL, added REAL NOT NULL)"
        ),
        (
            "CREATE TABLE feed_seen (person TEXT NOT NULL, link TEXT NOT NULL, at REAL NOT NULL, "
            "PRIMARY KEY (person, link))"
        ),
        "CREATE UNIQUE INDEX feeds_person_url ON feeds(person, url)",
    ],
    [
        (
            "CREATE TABLE skills (id INTEGER PRIMARY KEY AUTOINCREMENT, owner TEXT NOT NULL, name TEXT NOT NULL, "
            "instructions TEXT NOT NULL, purpose TEXT NOT NULL DEFAULT '', at TEXT NOT NULL DEFAULT '[]', "
            "days TEXT NOT NULL DEFAULT '[]', say TEXT NOT NULL DEFAULT 'aloud', paused INTEGER NOT NULL DEFAULT 0, "
            "created REAL NOT NULL, updated REAL NOT NULL, updated_by TEXT NOT NULL)"
        ),
        (
            "CREATE TABLE preferences (id INTEGER PRIMARY KEY AUTOINCREMENT, person TEXT NOT NULL, "
            "about TEXT NOT NULL DEFAULT '', text TEXT NOT NULL, guessed INTEGER NOT NULL DEFAULT 0, at REAL NOT NULL)"
        ),
        "CREATE INDEX preferences_person ON preferences(person)",
    ],
    [
        "ALTER TABLE skills ADD COLUMN trigger TEXT",
        (
            "CREATE TABLE skill_runs (id INTEGER PRIMARY KEY AUTOINCREMENT, skill_id INTEGER, name TEXT NOT NULL, "
            "owner TEXT NOT NULL, at REAL NOT NULL, why TEXT NOT NULL, said TEXT NOT NULL)"
        ),
    ],
    [
        (
            "CREATE TABLE wishes (id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL, person TEXT, "
            "via TEXT NOT NULL, asked TEXT NOT NULL, why TEXT NOT NULL, granted REAL)"
        ),
    ],
    [
        (
            "CREATE TABLE settings_log (id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL, person TEXT, "
            "name TEXT NOT NULL, old TEXT NOT NULL, new TEXT NOT NULL)"
        ),
    ],
    [
        "CREATE TABLE web_invites (token TEXT PRIMARY KEY, person TEXT NOT NULL, expires REAL NOT NULL, used REAL)",
        (
            "CREATE TABLE passkeys (id TEXT PRIMARY KEY, person TEXT NOT NULL, public_key BLOB NOT NULL, "
            "sign_count INTEGER NOT NULL, created REAL NOT NULL, last_used REAL, device TEXT)"
        ),
        (
            "CREATE TABLE web_sessions (token TEXT PRIMARY KEY, person TEXT NOT NULL, created REAL NOT NULL, "
            "expires REAL NOT NULL)"
        ),
    ],
    [
        "ALTER TABLE presence ADD COLUMN via TEXT",
        (
            "CREATE TABLE door_events (id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL, door TEXT NOT NULL, "
            "action INTEGER NOT NULL, trigger INTEGER NOT NULL, key TEXT NOT NULL, auto_unlock INTEGER NOT NULL, "
            "person TEXT, guess TEXT, guess_at REAL, settled INTEGER NOT NULL DEFAULT 0)"
        ),
        "CREATE TABLE door_keys (key TEXT PRIMARY KEY, person TEXT NOT NULL, learned REAL NOT NULL)",
        "CREATE INDEX door_events_key ON door_events(key)",
    ],
    [
        "ALTER TABLE skills ADD COLUMN once REAL",
        "ALTER TABLE skills ADD COLUMN tries TEXT",
        "ALTER TABLE skill_runs ADD COLUMN failed INTEGER NOT NULL DEFAULT 0",
    ],
    [
        "ALTER TABLE wishes ADD COLUMN build TEXT",
        "ALTER TABLE wishes ADD COLUMN issue INTEGER",
        "ALTER TABLE wishes ADD COLUMN pr INTEGER",
        "ALTER TABLE wishes ADD COLUMN sha TEXT",
        "ALTER TABLE wishes ADD COLUMN tries INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE wishes ADD COLUMN checked TEXT",
        "ALTER TABLE wishes ADD COLUMN built_at REAL",
        "ALTER TABLE wishes ADD COLUMN head TEXT",
        "ALTER TABLE wishes ADD COLUMN moved REAL",
    ],
    ["ALTER TABLE sessions ADD COLUMN cloud INTEGER NOT NULL DEFAULT 0"],
    [
        """CREATE TABLE usage (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at REAL NOT NULL,                -- when the call ended
    service TEXT NOT NULL,           -- openai, cerebras, groq, anthropic, deepgram, cartesia
    kind TEXT NOT NULL,              -- llm, stt or tts (usage.py)
    model TEXT NOT NULL,             -- the model, or the voice
    person TEXT NOT NULL DEFAULT '', -- who it was for (person_key); '' when not known
    channel TEXT NOT NULL DEFAULT '',-- voice, telegram, web, errand, skill or background
    room TEXT NOT NULL DEFAULT '',   -- where it was heard, once there are rooms
    input INTEGER NOT NULL DEFAULT 0,      -- tokens, for llm
    output INTEGER NOT NULL DEFAULT 0,
    reasoning INTEGER NOT NULL DEFAULT 0,  -- of output
    cached INTEGER NOT NULL DEFAULT 0,     -- of input
    searches INTEGER NOT NULL DEFAULT 0,   -- web searches made in the call
    seconds REAL NOT NULL DEFAULT 0,       -- audio heard, for stt
    characters INTEGER NOT NULL DEFAULT 0, -- text spoken, for tts
    reported INTEGER NOT NULL DEFAULT 1    -- 0: the provider said nothing of it (a call cut off): counted, not measured
)""",
        "CREATE INDEX usage_at ON usage(at)",
        """CREATE TABLE usage_told (
    month TEXT NOT NULL,             -- YYYY-MM
    share INTEGER NOT NULL,          -- the cap's percent the maintainers were told of: 80 or 100 (usage.py)
    at REAL NOT NULL,
    PRIMARY KEY (month, share)
)""",
    ],
    [
        (
            "CREATE TABLE page_sites (site TEXT PRIMARY KEY, way TEXT NOT NULL, paywalled INTEGER NOT NULL, "
            "learned REAL NOT NULL)"
        ),
        (
            "CREATE TABLE page_subscriptions (person TEXT NOT NULL, site TEXT NOT NULL, subscribes INTEGER NOT NULL, "
            "at REAL NOT NULL, PRIMARY KEY (person, site))"
        ),
    ],
    [
        "ALTER TABLE sessions ADD COLUMN mic TEXT NOT NULL DEFAULT 'tars'",
        "ALTER TABLE sessions ADD COLUMN device TEXT NOT NULL DEFAULT ''",
    ],
    [
        """CREATE TABLE bodies (
    device TEXT PRIMARY KEY,         -- the id in its key (bodykeys.py), like kitchen-3f9a1c
    room TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT '',
    public_key TEXT NOT NULL,        -- hex: the public half of its Ed25519 key; the private half is the body's alone
    created REAL NOT NULL,
    last_seen REAL,                  -- when it last connected
    revoked REAL                     -- when --body-remove took it away; NULL: paired
)"""
    ],
    ["ALTER TABLE conversations ADD COLUMN room TEXT", "ALTER TABLE events ADD COLUMN room TEXT"],
    [
        """CREATE TABLE talk_tickets (
    token TEXT PRIMARY KEY,          -- sha256 of a one-time ticket the Talk page's body link shows (bodykeys.py)
    person TEXT,                     -- who's signed in on the page; NULL: sign-in is off, and nobody is known
    expires REAL NOT NULL,
    used REAL                        -- when a body link came with it; NULL: not yet
)"""
    ],
    [  # preferences become memories (likes), and memories hold every kind of knowing
        """CREATE TABLE memories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    person TEXT NOT NULL,            -- as person_key has them; '' for the household's (memory.py)
    kind TEXT NOT NULL,              -- fact | like | style | thread | person
    about TEXT NOT NULL DEFAULT '',  -- its topic: "the car", "Ari", "answers"
    text TEXT NOT NULL,              -- in plain words, with dates written out
    said INTEGER NOT NULL DEFAULT 1, -- they said it; 0: TARS noticed it (a guess)
    private INTEGER NOT NULL DEFAULT 0, -- only ever in their own chat
    due REAL,                        -- a thread: when it happens
    until REAL,                      -- when it stops mattering; NULL: it lasts
    asked REAL,                      -- a thread: when TARS asked how it went
    source TEXT NOT NULL,            -- voice | chat | web | look back | moved
    turn_id INTEGER,                 -- the turn it came from, if one did
    created REAL NOT NULL,
    changed REAL NOT NULL,
    replaced REAL,                   -- when a correction replaced it, kept as history; NULL: as it is now
    replaced_by INTEGER              -- the memory that replaced it
)""",
        "CREATE INDEX memories_person ON memories(person)",
        (
            "INSERT INTO memories (person, kind, about, text, said, source, created, changed) "
            "SELECT person, 'like', about, text, 1 - guessed, 'moved', at, at FROM preferences ORDER BY id"
        ),
        "DROP TABLE preferences",
        LOOKED_BACK,
    ],
    [NEVER_LEARN],  # what the Memory page was told never to learn again
    [  # what TARS learned a skill needn't ask (habits.py)
        "ALTER TABLE skills ADD COLUMN before TEXT",
        "ALTER TABLE skills ADD COLUMN keep_asking INTEGER NOT NULL DEFAULT 0",
    ],
    [MISTAKES_V1, REPAIR_CHECKED],  # self-repair: what went wrong, found by going back over conversations (repair.py)
    [  # self-repair asks about each cause once, with the change it would make, and the fixer builds it (fixer.py)
        "ALTER TABLE mistakes ADD COLUMN severity TEXT",
        "ALTER TABLE mistakes ADD COLUMN proposal TEXT",
        CAUSES,
        FIXES,
    ],
    [DEVICES, DEVICES_LOG],  # the house's devices, from [[home.devices]] (devices.py)
]


class NewerDatabaseError(ConfigError):
    """The database was made by a newer TARS: this code can't read it, and mustn't change it."""


class Store:
    def __init__(self, folder: Path):
        self.folder = folder
        folder.mkdir(parents=True, exist_ok=True)
        with self.transaction() as db:
            _migrate(db)

    def connect(self) -> sqlite3.Connection:
        # Autocommit: a single statement is atomic on its own, and transaction() opens the multi-step ones.
        db = sqlite3.connect(self.folder / DB_FILE, timeout=10, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA journal_mode=WAL")
        return db

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """IMMEDIATE takes the write lock up front, so a read-then-write (ticking a list) can't lose a race."""
        with closing(self.connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                yield db
            except BaseException:
                if db.in_transaction:  # SQLite has already rolled back after some errors (a full disk)
                    db.execute("ROLLBACK")
                raise
            db.execute("COMMIT")

    def write(self, sql: str, args: tuple = ()) -> int:
        with closing(self.connect()) as db:
            return db.execute(sql, args).lastrowid

    def rows(self, sql: str, args: tuple | list = ()) -> list[dict]:
        with closing(self.connect()) as db:
            return [dict(r) for r in db.execute(sql, args)]

    def row(self, sql: str, args: tuple | list = ()) -> dict | None:
        rows = self.rows(sql, args)
        return rows[0] if rows else None

    def save_audio(self, pcm: np.ndarray | bytes, name: str) -> str:
        rel = f"audio/{time.strftime('%Y%m%d')}/{name}.wav"
        save_wav(self.folder / rel, pcm)
        return rel

    def save_file(self, data: bytes, name: str) -> str:
        """Stored under a unique name (two files can share a name, even within a millisecond)."""
        safe = "".join(c if c.isalnum() or c in "-_." else "_" for c in name)[:80] or "file"
        rel = f"files/{time.strftime('%Y%m%d')}/{int(time.time() * 1000)}_{secrets.token_hex(3)}_{safe}"
        path = self.folder / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return rel

    @contextmanager
    def removed_on_failure(self, rel: str | None) -> Iterator[None]:
        """A file just stored is deleted again if the row meant to point at it can't be written."""
        try:
            yield
        except BaseException:
            self.remove([rel])
            raise

    def remove(self, rels: list[str | None]) -> None:
        """Call only after the rows that pointed at these files are gone."""
        for rel in rels:
            if rel:
                (self.folder / rel).unlink(missing_ok=True)


def _migrate(db: sqlite3.Connection) -> None:
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if version > len(MIGRATIONS):
        raise NewerDatabaseError(
            f"The event log's database is at version {version}, made by a newer TARS than this one (which knows "
            f"{len(MIGRATIONS)}): update the code to run it."
        )
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='events'").fetchone():
        for statement in [*TABLES.values(), *INDEXES]:
            db.execute(statement)
    else:
        for steps in MIGRATIONS[version:]:
            for statement in steps:
                db.execute(statement)
    db.execute(f"PRAGMA user_version={len(MIGRATIONS)}")
