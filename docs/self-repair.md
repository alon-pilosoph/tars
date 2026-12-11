# Self-repair (plan)

> **Status: plan, nothing built yet.** This page becomes the feature's documentation as each phase lands.

Today a maintainer finds out something went wrong by living through it, then describes it to a coding agent, which
reads the log, finds the cause and writes the fix. TARS already has everything that agent reads: the service log,
the event database, the audio of every request. Self-repair lets TARS do the first two steps itself, every day: go
back over each conversation once it's over, say what went wrong and why, and, when a maintainer taps **Fix it**,
have a coding agent on the machine TARS runs on write the fix and open a pull request. Nothing merges by itself.

## The problem

- **Most mistakes are never reported.** A wrong reply someone shrugs off, a request asked twice, a "done" for
  something that wasn't done: each one is cheap to live with and expensive to describe, so most go unfixed.
- **The evidence is at home.** What was heard, what the log says, which tool failed: none of it may leave the house,
  and none of it may end up in the repository, which is public.
- **Judging every conversation with a model costs money, and near-misses come in thousands a day.** Most of the
  judging has to come free, from what happened next.
- **A coding agent next to the house's secrets is a risk.** What it reads (a transcript, a wish) can come from anyone
  TARS heard: a guest, a caller, the TV.

## Phase 1: noticing (free signals, one judge, a morning message)

Once a conversation has been quiet for `[memory] look_back_minutes`, the same moment `reflect.py` looks back on it,
it is checked for signs something went wrong. These need no model:

| Sign | From |
|---|---|
| asked again: the same request within a few minutes, or "no", "stop", "that's not what I said" | turns |
| a tool failed, or TARS said it did something a tool never did | turns, the log |
| slow: "Yes?" or the reply later than the [latency](latency.md) budget | the log |
| cut off: TARS stopped mid-reply, or the conversation ended on a question nobody answered | turns, the log |
| an exception or a warning in the log during the conversation | the log |
| missed wakes: near-misses a real wake followed within 10 s (already labeled real by [self-learning](self-learning.md)) | events |

A conversation with no sign is done. One with a sign gets one request to `[llm] model`: the conversation, the log
lines around it and the signs found, asking (structured output) whether something went wrong, what the person
wanted, what TARS did instead and the likely cause. Each finding gets a short cause key ("tool-timeout:ha",
"misheard-name"), so the same cause seen twice is one finding with two examples.

Every morning the maintainers get one Telegram message: what went wrong yesterday, a line each, newest cause first,
and how many wakes were missed. Each line has two buttons: **Fix it** (phase 2) and **Not a problem**, which is kept
and given to the judge next time so it stops flagging that kind of thing. A day with nothing wrong sends nothing.

Findings that aren't the code's to fix (a device unplugged, the network down, an outage at a provider) say so and get
no Fix it button.

## Phase 2: the fixer, on the machine TARS runs on

**Fix it** starts Claude Code (`claude -p`, headless) on the same machine, with the finding and its evidence. It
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

## Config (planned)

```toml
[repair]
enabled = false        # phase 1: look for mistakes and send the morning message
fix = false            # phase 2: a Fix it button that runs the fixer
monthly = 12           # fixer runs in 30 days, at most
morning = "08:00"      # when the morning message goes out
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
- A fix written from one incident can overfit it, a prompt tweak especially. Each fix must come with a test that
  replays the incident, and a maintainer still reviews and merges.
- The fixer runs on a Pi: slower than on GitHub, and only one at a time.
