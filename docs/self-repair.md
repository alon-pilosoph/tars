# Self-repair

> **Status:** phase 1 (noticing) is built: `[repair] notice`. Phases 2 and 3 (the fixer) are planned.

Today a maintainer finds out something went wrong by living through it, then describes it to a coding agent, which
reads the log, finds the cause and writes the fix. TARS already has everything that agent reads: the service log,
the event database, the audio of every request. Self-repair lets TARS do the first two steps itself, every day: go
back over each conversation once it's over, say what went wrong and why, and (phase 2), when a maintainer taps
**Worth fixing**, have a coding agent on the machine TARS runs on write the fix and open a pull request. Nothing
merges by itself.

## The problem

- **Most mistakes are never reported.** A wrong reply someone shrugs off, a request asked twice, a "done" for
  something that wasn't done: each one is cheap to live with and expensive to describe, so most go unfixed.
- **The evidence is at home.** What was heard, what the log says, which tool failed: none of it may leave the house,
  and none of it may end up in the repository, which is public.
- **Judging every conversation with a model costs money, and near-misses come in thousands a day.** Most of the
  judging has to come free, from what happened next.
- **A coding agent next to the house's secrets is a risk.** What it reads (a transcript, a wish) can come from anyone
  TARS heard: a guest, a caller, the TV.

## Phase 1: noticing

Once a conversation has been quiet for 10 minutes it is checked for signs that something went wrong. These need no
model:

| Sign | From |
|---|---|
| pushed back: a turn starting "no", "stop", "wrong", "that's not", "I said", "you didn't"... | turns |
| asked again: much the same words as an earlier turn in it, within 5 minutes | turns |
| an answer failed, or was rated bad in the web UI | turns |
| slow: more than 4 s from the end of the request to TARS's first sound | turns |
| trouble in the log while it went on: an error, a traceback, "couldn't", "failed", a timeout | the log |

A conversation with no sign is done, at no cost: most are. One with a sign gets one request to `[llm] model`
(structured output) with the conversation, the signs, TARS's log from 15 s before it to 45 s after, and what the
maintainers said was not a problem before. It says whether something really went wrong for the person, what they
wanted, what TARS did instead, the likely cause, a short key for the cause (`cause_key`, like
`home-assistant-timeout`), and whether it's not the code's to fix (`not_code`: a device off, an outage). The model
also sees the causes found in the last two weeks that are still open, with their keys, and reuses a key when the cause
is the same. What went wrong is kept in the `mistakes` table, a cause at most once per conversation (a conversation
checked again after it went on doesn't add the same thing twice).

Each morning, in the four hours after `[repair] morning_hour`, the maintainers get the morning report on Telegram.
Before it goes, the model tidies it, in one request: it sees the mistakes since the last report and the changes merged
since the oldest of them (`git log` of the checkout TARS runs from), and

- groups the mistakes that are one problem, however each was worded or keyed, from one conversation or several; a
  group is then kept under one key, so a tap marks it all;
- says which group a change merged after it happened has fixed: those aren't asked about again (verdict `fixed`, the
  commit kept).

Without that request (it failed, or no OpenAI key) the mistakes are grouped by key alone. Then, a message a problem
the code could fix (the same problem twice is one message, "2 times"), the first saying how many there are. Each gives
the conversation's number for the web UI and when it went wrong (not when it was noticed). The last adds, a line each
and with no buttons, what isn't the code's to fix, what was already fixed since (and by which change), and how many
"hey TARS" were probably missed (a near-miss a real wake followed within 10 s, already labelled real by
[self-learning](self-learning.md)). A morning where everything was fixed since sends nothing. Each problem's message
has its own two buttons:

- **Worth fixing**: kept, for phase 2 to build.
- **Not a problem**: kept, and shown to the model from then on, so it stops finding that kind of thing.

A tap marks every mistake with that cause so far, and takes that message's buttons away. A day with nothing wrong sends
no report.

Held in code:

- What was only overheard is never read, and a conversation about music is left out whole: Spotify's terms forbid
  feeding what it gives TARS to a model. Chat messages written into the log are never read either.
- Only conversations since it was turned on are checked: it never goes back over months at once.
- It only tells: nothing in phase 1 changes TARS.

### Turning it on

Needs `[household] maintainers` on Telegram and an OpenAI key (as the look back does). In `config.local.toml`:

```toml
[repair]
notice = true
morning_hour = 8   # local time
```

It runs in the process that looks back on conversations (the voice assistant, or Telegram in a chat-only home); the
Telegram service takes the taps. Its log lines start with `(repair:`.

## Phase 2: the fixer, on the machine TARS runs on

**Worth fixing** starts Claude Code (`claude -p`, headless) on the same machine, with the finding and its evidence. It
works the way the `what-just-happened` skill does, then writes the fix and a test that replays the incident, on a
`claude/fix-N-...` branch, and opens a pull request. From there `wishes.follow()` takes over unchanged: CI green, the
maintainers get the link; CI red, an `@claude` comment sends it back (on GitHub, since that needs only the code);
stuck or closed, the maintainers hear it's dropped.

It runs behind walls, because what it reads can come from anyone:

- **Its own user** (`tars-fixer`), which can't read `.env`, `config.local.toml`, `~/.cache` or the live database.
- **Evidence handed over, not looked up.** TARS writes one folder per finding: the log lines, the conversation's rows,
  transcripts of its audio. The fixer sees that folder and a fresh checkout, nothing else.
- **The same tools as `.github/workflows/wish.yml`**, and a GitHub token for this repository only, which can push
  `claude/` branches and open pull requests (main's ruleset refuses anything else).
- **Nothing personal leaves.** Before the push, TARS checks the commits, the diff and the pull request's text against
  the words it knows are the household's (people, rooms, device and network names, addresses) and refuses the push,
  telling the maintainers, if any appear. The fixer is told to write generic examples; the check is what holds.
- **Held in code, as with wishes:** only a maintainer's tap starts a run, at most `[repair] monthly` runs in 30 days,
  one at a time; the checkout is deleted after each run (the disk is small).

## Phase 3: wishes built by the same fixer

The wish granter's first build moves to the fixer too (`[wishes] builder = "home"`, `"github"` stays the default for
households without it): a wish is built better knowing what's actually in the house, like the names of the devices
in Home Assistant. The `@claude` rounds stay on GitHub.

## Config planned for phase 2

```toml
[repair]
fix = false            # a tap runs the fixer; Worth fixing becomes Fix it
monthly = 12           # fixer runs in 30 days, at most
```

## Cost

- **Noticing:** free for a conversation with no sign; one request to `[llm] model` for one with a sign, a few
  thousand tokens. For a household with ten or twenty conversations a day, cents a day.
- **Fixing:** one Claude Code run per tap, capped by `[repair] monthly`. It can run on a maintainer's Claude
  subscription: `claude setup-token`, run once on a machine with a browser, prints a one-year token, kept as
  `CLAUDE_CODE_OAUTH_TOKEN` readable only by `tars-fixer`. Runs then count against that plan's usage limits instead
  of being billed per token (about $1-5 a run on an API key, the other option). TARS reminds the maintainers a few
  weeks before the token ends. The fixer must not run with `--bare`, which ignores the token.

## Limitations

- The judge is a model judging a model: it will miss mistakes and flag non-mistakes. The free signals and the
  **Not a problem** button keep it honest, and phase 1 runs alone for a week to measure that before phase 2 exists.
- It only sees what the signs catch: a wrong answer nobody pushed back on, with nothing in the log, goes unnoticed.
- A fix written from one incident can overfit it, a prompt tweak especially. Each fix must come with a test that
  replays the incident, and a maintainer still reviews and merges.
- The fixer runs on a Pi: slower than on GitHub, and only one at a time.
