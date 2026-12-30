# Self-repair

> **Status:** built. Noticing and the morning report: `[repair] notice`. The fixer: `[repair] fix`, off by default.

Before this, a maintainer found out something went wrong by living through it, then described it to a coding agent,
which read the log, found the cause and wrote the fix. TARS already has everything that agent reads: the service log,
the event database, the audio of every request. Self-repair has TARS do all of it but the review: go back over each
conversation once it's over, say what went wrong and what it would change, ask the maintainers once, and when one
taps **Do it**, have Claude Code build the fix on the machine TARS runs on and open a pull request. Nothing merges by
itself.

## The problem

- **Most mistakes are never reported.** A wrong reply someone shrugs off, a request asked twice, a "done" for
  something that wasn't done: each one is cheap to live with and expensive to describe, so most go unfixed.
- **The evidence is at home.** What was heard, what the log says, which tool failed: none of it may leave the house,
  and none of it may end up in the repository, which is public.
- **Judging every conversation with a model costs money, and near-misses come in thousands a day.** Most of the
  judging has to come free, from what happened next.
- **A coding agent next to the house's secrets is a risk.** What it reads (a transcript, a wish) can come from anyone
  TARS heard: a guest, a caller, the TV.

## Noticing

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
(structured output) with the conversation, the signs and TARS's log from 15 s before it to 45 s after. It says whether
something really went wrong for the person, what they wanted, what TARS did instead, the likely cause, a short key for
the cause (`cause_key`, like `home-assistant-timeout`), whether it's not the code's to fix (`not_code`: a device off,
an outage), how much it mattered (`severity`, the worst first: `state`, the house left other than wanted or TARS
saying something about it that wasn't so; `wrong`, the wrong thing done or nothing; `repeat`, they had to say it
again; `slow`; `other`), and the change TARS would make (`proposal`), in plain words. The model also sees the causes
found in the last two weeks, with their keys, and reuses a key when the cause is the same. What went wrong is kept in
the `mistakes` table, a cause at most once per conversation.

## The morning report

A report that lists everything, a line a finding, reads like a log, and nobody acts on it. Most findings are causes
already known (false wakes, misheard words, slow answers) that would be asked about again each day, or outages nobody
could fix, and a finding that doesn't say what TARS would change gives nothing to say yes to. So the report asks about
less, and says more:

- **Each cause is asked about once.** Causes are kept in the `causes` table. Once a cause has been asked about, it's
  only counted, whatever the answer and even with none, unless its fix was installed and it happened again since:
  then it's asked about again, as having come back.
- **The worst first, two at most** (`[repair] most_a_morning`). The rest wait for the next morning.
- **What isn't the code's to fix** is only asked about once it has happened twice in a week, so the maintainers
  hear about a device that keeps dropping, not about one blip. TARS then says what it could still do about it
  ("tell you as soon as the boiler drops off").
- **In TARS's own words, ending with the change it would make.** Before the report goes, the model looks over what
  was found since the last one, in one request. It sees the mistakes (each with when, where, who, what they wanted,
  what happened, the cause, the proposal and the severity), the causes already known with what was said about them,
  and the changes merged since the oldest mistake (`git log` of the checkout TARS runs from). It groups the mistakes
  that are one problem however they were worded or keyed (a group is then kept under one key, so a tap answers it
  all), maps a group to a known cause when it's one, says which group a change merged since has fixed (those aren't
  asked about: verdict `fixed`, the commit kept), and writes each group's title and message: what happened from the
  person's side ("last night you asked me..."), why in a clause, and "I'd..." with the change, in at most 400
  characters and no log words. It's told who it's writing to (`[household] maintainers`), so it says "you" to them.
  Without that request (it failed, or no OpenAI key) the mistakes are grouped by key and each message is built from
  the mistakes' own words.

Each message has two buttons:

- **Do it**: with the fixer on, it's queued and the maintainer is told so; without it, the answer is kept.
- **Leave it**: kept; the cause isn't asked about again, and is still counted.

A tap answers the whole cause and takes that message's buttons away. A morning with nothing new to ask sends nothing.

**On Sundays** a summary follows: each cause seen in the week, how often, against the week before, and what's being
done about it (fix on its way, with its pull request; you said leave it; waiting for your answer; came back after its
fix; not the code), how many "hey TARS" were probably missed (a near-miss a real wake followed within 10 s), and the
fixes installed that week. Eight causes at most, the most frequent first.

Held in code:

- What was only overheard is never read, and a conversation about music is left out whole: Spotify's terms forbid
  feeding what it gives TARS to a model. Chat messages written into the log are never read either.
- Only conversations since it was turned on are checked: it never goes back over months at once.
- Nothing but a maintainer's tap starts a fix.

### Turning it on

Needs `[household] maintainers` on Telegram and an OpenAI key (as the look back does). In `config.local.toml`:

```toml
[repair]
notice = true
morning_hour = 8     # local time
most_a_morning = 2
```

It runs in the process that looks back on conversations (the voice assistant, or Telegram in a chat-only home); the
Telegram service takes the taps. Its log lines start with `(repair:`.

## The fixer

**Do it** queues a fix in the `fixes` table, with its evidence written to a folder of its own: a brief (the cause, and
for each of its newest three conversations what was wanted, what happened, the cause and the proposed change) and
each of those conversations whole, with TARS's log while it went on. Fixes run one at a time, in the Telegram service:

1. A fresh checkout of `[repair] repo`'s `main` (a public repository: cloned with no token), on a new branch,
   `claude/fix-<n>-<title>`.
2. Claude Code (`claude -p`, headless, with no `--bare`) runs in a Docker container. It's told to read the evidence,
   find the real cause in the code the way the `what-just-happened` skill traces one, fix that and not the symptom,
   add a test that replays what happened with made-up names, run the tests and ruff, commit, and write the pull
   request's title and text to `/out/pr.md`. When it isn't the code's to fix or the cause isn't certain, it changes
   nothing and says why in `/out/no-fix.md`.
3. TARS brings the commits into a clone of its own and checks them (below). If they pass, TARS pushes the branch with
   its GitHub token and opens the pull request.
4. Every five minutes TARS looks at the pull request. CI passes: the maintainers get the link. CI fails: the fixer
   runs again on that branch, with the end of each failing check's log, `[repair] tries` runs at most. Closed
   unmerged, or CI never finishing for three hours: dropped, and the maintainers hear why.
5. Merged, then installed by the updater ([updates](deployment.md#updates)): the cause is marked fixed, and the
   maintainers hear it. Should it happen again, the morning report asks about it again.

### The walls around it

What the fixer reads came from conversations, which anyone TARS heard could have shaped: a guest, a caller, the TV.
So it runs behind walls, held in code:

- **A container with almost nothing in it.** The image (`deploy/fixer`) is a bare Debian base. Each run mounts the
  checkout and an output folder (read and write), the evidence (read-only), this machine's own programs (`/usr`,
  read-only), Claude Code as installed here, and TARS's Python environment (read-only, so tests run without a second
  copy on a small disk). Not `.env`, `config.local.toml`, `~/.cache` or the database. It runs as TARS's own user with
  no capabilities, a read-only root and no new privileges.
- **Only Anthropic.** The container is on an internal Docker network with no route out. Its only way out is a small
  proxy (`deploy/fixer/proxy.py`, its own container) that opens tunnels to `api.anthropic.com` on port 443 and refuses
  everything else, GitHub and package indexes included. Claude Code's own web tools are off.
- **It can commit, not push.** It holds the Claude token (handed in a file, never on a command line), never the
  GitHub one. Its tools are reading and editing files, the tests, ruff, and `git` add/commit/diff/log.
- **Nothing it left is run, or followed.** A repository's own `.git` can make git run any command, so TARS never runs
  git on the checkout the fixer could write: a container with no network packs the new commits into one file
  (`git bundle`), and TARS reads that into a clone the fixer never saw. What the fixer wrote to `/out` is read only if
  it's a plain file, never through a link.
- **Checked before anything leaves.** TARS refuses to push, and tells the maintainers, when
  - it changed anything fenced off: `.github/`, `deploy/`, or `updater.py`, `wishes.py`, `fixer.py`, `ideas.py`,
    `draft.py`, `homenet.py`, `browser/gate.py`, `browser/money.py`, `browser/vault.py` (CI's `wish fence` check
    holds the same for every `claude/fix-` branch, [.github/wish.md](../.github/wish.md) says why);
  - it changed a binary file, which can't be checked;
  - a token (the GitHub one or the Claude one) is in any of the commits or the pull request's text;
  - any of the household's own words is. `[repair] private_words` (a child's name, a street, a network's name) never
    pass. The names of the people TARS knows (chats, presence, voiceprints, maintainers), and every host name, address
    and email in `config.local.toml` that isn't in `config.toml`, are added by themselves, and pass only where the
    repository already has them (the example household may share a name with the real one). Whole words, any case, in
    every commit and not only what they come to. The message to the maintainers says how many were found, never
    which; the log at home says which.
- **Held in code, as with wishes:** only a maintainer's tap queues a fix, at most `[repair] monthly` runs start in 30
  days (CI's reruns count), one at a time; the checkout is deleted after each run, the evidence once the pull request
  is merged or dropped. A dropped pull request gets a comment saying so, but not why: the reason goes to the
  maintainers' chats alone.

### Turning it on

1. Docker, and Claude Code on the machine (as TARS's user: `curl -fsSL https://claude.ai/install.sh | bash`). TARS's
   user must be able to run Docker, and being in the `docker` group is as good as root on the machine: whatever could
   run code as TARS could then do anything there. Rootless Docker avoids that, but hasn't been tried here.
2. The image: `docker build -t tars-fixer deploy/fixer`.
3. Two tokens in `.env`:
   - `CLAUDE_CODE_OAUTH_TOKEN`: run `claude setup-token` once on a machine with a browser; it prints a one-year
     token for a Claude subscription. Runs then count against that plan's usage limits (an API key works too, billed
     per run, roughly $1-5).
   - `GITHUB_TOKEN`: a fine-grained token for the repository alone, with Contents and Pull requests read and write,
     Actions read-only, Metadata read-only. The wish granter's token can be the same one, with Issues read and write
     added.
4. In `config.local.toml`:

```toml
[repair]
notice = true
fix = true
repo = "owner/name"
private_words = ["Robin", "Elm Street"]
```

`main` must be protected by a ruleset (as for wishes: [setting it up](wishes.md#setting-it-up)), so that a pushed
branch can only become a pull request someone reviews. Its log lines start with `(fixer:`.

## Wishes built by the same fixer

With `[wishes] builder = "home"` (and `[repair] fix` on), **Build it** on a wish queues it on the fixer instead of
opening an issue for `.github/workflows/wish.yml`: the same container, the same checks, and no issue posted. The
offer shows exactly the brief the fixer gets, except for [TARS's own ideas](wishes.md#tarss-own-ideas), which are
asked about as the morning report's causes are: a short message, **Do it** and **Leave it**. Once its pull request is merged and installed, whoever asked is told,
as with a wish built on GitHub; if the fixer drops it, so is the wish. `"github"` stays the default for homes without
the fixer.

## Cost

- **Noticing:** free for a conversation with no sign; one request to `[llm] model` for one with a sign, a few
  thousand tokens; one more each morning there's something new. For a household with ten or twenty conversations a
  day, cents a day.
- **Fixing:** one Claude Code run per tap, and one per CI failure, capped by `[repair] monthly`. On a subscription
  token they count against its usage limits; on an API key, roughly $1-5 a run.
- **Disk:** the image is a bare base (about 0.1 GB); Claude Code installed on the machine about 0.35 GB; each run's
  checkout is shallow and deleted after.

## Limitations

- The judge is a model judging a model: it will miss mistakes and flag non-mistakes. Asking about each cause once
  limits the cost of a wrong finding to one message.
- It only sees what the signs catch: a wrong answer nobody pushed back on, with nothing in the log, goes unnoticed.
- A fix written from one incident can overfit it, a prompt tweak especially. Each fix must come with a test that
  replays the incident, and a maintainer still reviews and merges.
- The household's words check knows only the words it's given: a name nobody listed (a child who never chats with
  TARS) gets through unless it's in `[repair] private_words`.
- The fixer can't add a dependency: TARS's Python environment is read-only to it. It says so in the pull request,
  and CI shows it.
- It runs on the machine TARS runs on: slower than on GitHub, and one at a time.
