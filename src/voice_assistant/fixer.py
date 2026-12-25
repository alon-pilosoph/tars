"""The fixer (docs/self-repair.md#the-fixer): Claude Code, on the machine TARS runs on, building what a maintainer
said to build: the fix for a cause the morning report asked about (repair.py), or a wish ([wishes] builder = "home").

1. A maintainer's tap (Do it, or Build it) queues a fix, with its brief and its evidence written to a folder of its
   own: for a cause, its newest conversations with the log while they went on.
2. One at a time, a fresh checkout of [repair] repo's main is made, and Claude Code (`claude -p`, as installed on
   this machine) runs on it in a Docker container ([repair] image, a bare base built from deploy/fixer). The
   container sees that checkout, the evidence (read only), this machine's programs and TARS's own Python environment
   (read only, to run the tests) and a folder for what it says back; not .env, not config.local.toml, not the
   database, not the house's network. Its only way out is a proxy that lets through
   Anthropic's API alone. It holds the Claude token, never the GitHub one: it can commit, not push.
3. What it committed is brought into a clone it never touched, and checked there: nothing fenced off changed
   (.github/wish.md, as CI's wish fence), no binary file, and none of the household's own words (people's names, the
   house's host names and addresses, [repair] private_words) nor any token in the commits or the pull request's
   text. Then TARS pushes it to a claude/fix-<n>- branch and opens the pull request.
4. follow(), every few minutes: CI passes, the maintainers get the link; CI fails, the fixer runs again on that
   branch with the failing logs, [repair] tries runs at most; closed unmerged, or stuck, they hear it was dropped.
   Merged and installed (the checkout TARS runs from has it): a cause is marked fixed (should it happen again, the
   morning report asks again), a wish is granted (wishes.py).

Held in code: only a maintainer's tap queues a fix, at most [repair] monthly runs start in 30 days, one at a time;
the checkout is deleted after each run and the evidence once it's merged or dropped; git never runs here on a
repository the agent could write; nothing here merges.
"""

import base64
import os
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
import traceback
from collections.abc import Callable, Iterable
from pathlib import Path

from .wishes import GitHub, GitHubError

QUEUED, RUNNING, WAITING, READY, MERGED, INSTALLED, FAILED = (
    "queued", "running", "waiting", "ready", "merged", "installed", "failed",
)  # fmt: skip
REPAIR, WISH = "repair", "wish"
FOLLOW_EVERY_S = 5 * 60.0
STALLED_AFTER_S = 3 * 3600.0  # CI not finishing on its latest commit
RUN_TIMEOUT_S = 90 * 60.0
MONTH_S = 30 * 86400.0
MOST_TURNS = 200
NOTE_CHARS = 600
PACK_TIMEOUT_S = 5 * 60.0
MOST_SAID = 20_000  # characters read of a file the agent wrote
ADDED = "\x01"  # marks an added line in a patch, which no header or context line starts with
BUNDLE = "fix.bundle"
NETWORK = "tars-fixer-inside"  # an internal Docker network: no way out but the proxy
PROXY = "tars-fixer-proxy"
PROXY_PORT = 3128
ALLOWED_HOSTS = "api.anthropic.com"
# What the fixer must not change, as CI's wish fence (.github/workflows/ci.yml) and .github/wish.md have it.
FENCED = re.compile(
    r"^(\.github/|deploy/|src/voice_assistant/(updater|wishes|ideas|draft|homenet|fixer)\.py$|"
    r"src/voice_assistant/browser/(gate|money|vault)\.py$)"
)
TOOLS = (
    "Read,Edit,Write,Glob,Grep,Bash(python -m pytest:*),Bash(ruff check:*),Bash(ruff format:*),Bash(git status:*),"
    "Bash(git diff:*),Bash(git log:*),Bash(git show:*),Bash(git add:*),Bash(git commit:*),Bash(git rm:*),"
    "Bash(git mv:*),Bash(ls:*)"
)
NOT_TOOLS = "WebFetch,WebSearch"
CONTAINER_TMP = "/tmp:exec"  # nosec B108 - the container's own /tmp, in memory, gone with it
# This machine's own programs (git, Python) and certificates, read-only: the image is a bare base (deploy/fixer).
HOST_MOUNTS = ["-v", "/usr:/usr:ro", "-v", "/etc/ssl/certs:/etc/ssl/certs:ro"]
AUTHOR = ("TARS fixer", "tars-fixer@users.noreply.github.com")

RULES = """This repository is TARS, a household voice assistant. Keep to .github/wish.md, the repository's rules for \
a change an agent builds: read it first, then README.md and the docs for the part you change. The evidence comes from \
a real home: never copy its people's names, rooms, devices, host names or addresses into code, tests, commits or the \
pull request's text; use the example household (Alon and Stacey) and generic names, as the tests do. Commit on the \
branch that's checked out (git add, git commit), one clean commit, its message saying in plain words what's better \
now, and ending with the line "Co-Authored-By: Claude <noreply@anthropic.com>". Run the tests that cover what you \
changed with `python -m pytest -q tests/<file>`, and `ruff check` and `ruff format` on what you changed. You can't \
push, and there's no network: TARS pushes what you commit, after checking it, and opens the pull request. Where \
.github/wish.md says to open a pull request, commit and write /out/pr.md: its first line the pull request's title \
(what's better, in plain words), a blank line, then what was wrong and what changed, briefly, in plain words. Where \
it says to stop, or to open one with an empty commit, commit nothing and write /out/no-fix.md saying why."""

FIX_PROMPT = (
    """You're fixing a problem TARS found in its own conversations; a maintainer asked for the fix. Read \
/evidence/brief.md, then each conversation in /evidence: the turns, and TARS's log while it went on. Find the real \
cause in the code, the way .claude/skills/what-just-happened/SKILL.md traces one, and fix that, not the symptom: a \
change to a prompt only when that really is the cause. Add a test that replays what happened, with made-up names. If \
it isn't the code's to fix, or you can't find the cause for sure, change nothing and write /out/no-fix.md instead, \
saying why in two or three sentences.

"""
    + RULES
)

WISH_PROMPT = (
    """You're building something TARS was asked for and couldn't do; a maintainer asked for it to be \
built. /evidence/brief.md says what was asked for and what stopped TARS. If it can't be done well (it needs an \
account, hardware, or a decision only the household can make), build none of it, and write /out/no-fix.md saying \
what's needed, in two or three sentences.

"""
    + RULES
)

AGAIN_PROMPT = (
    """You built a change on this branch, and CI fails on it: /evidence/ci-failure.txt has the end of each \
failing check's log, and /evidence/brief.md what the change is for. Find why it fails and fix that, with a new \
commit on this branch. Rewrite /out/pr.md only if what the change does is no longer what it says.

"""
    + RULES
)


class Fixer:
    """`github()`: the GitHub client ([repair] repo, its token). `told(text)`: to the maintainers' chats.
    `secrets()`: the GitHub token and the Claude one, read from .env each run. `private()`: the household's own
    words, never to leave in a pull request: those TARS knows by itself, fine where the repository already has them,
    and those listed in [repair] private_words, never fine. `running(sha)`: whether the checkout TARS runs from has
    a commit. `done(fix)`: a fix installed or dropped (its state says which), for its kind to take further (a wish
    granted). `workspace`: where checkouts and evidence go, one folder a fix. `run`: subprocess.run, for the
    tests."""

    def __init__(
        self,
        store,
        cfg,
        github: Callable[[], GitHub],
        told: Callable[[str], object],
        secrets: Callable[[], tuple[str, str]],
        private: Callable[[], tuple[list[str], list[str]]],
        running: Callable[[str], bool],
        workspace: Path,
        done: Callable[[dict], None] | None = None,
        run=subprocess.run,
        clock: Callable[[], float] = time.time,
    ):
        self.store, self.cfg, self._github, self._told = store, cfg, github, told
        self._secrets, self._private, self._running = secrets, private, running
        self.workspace, self._done, self._run, self._clock = workspace, done, run, clock
        self.remote = f"https://github.com/{cfg.repo}.git"  # cloned without a token: the repository is public
        self._client: GitHub | None = None
        self._lock = threading.Lock()
        self._queue = threading.Lock()  # a fix is picked up only once its evidence is written
        self._wake = threading.Event()
        self._closing = threading.Event()

    def ask(self, kind: str, ref: str, title: str, brief: str, files: dict[str, str]) -> tuple[bool, str]:
        """A maintainer said to build it: whether it's queued, with its evidence, and what to tell them."""
        with self._queue:
            if active := self.store.row(
                "SELECT * FROM fixes WHERE kind=? AND ref=? AND state NOT IN (?, ?)", (kind, ref, FAILED, INSTALLED)
            ):
                return False, f"That one's already on its way{f' (#{active["pr"]})' if active['pr'] else ''}."
            runs = self._runs_this_month()
            if runs >= self.cfg.monthly:
                return False, (
                    f"I've run the fixer {runs} times in the last 30 days, the most I'm set to ([repair] monthly). "
                    "Ask me later."
                )
            fix_id = self.store.write(
                "INSERT INTO fixes (at, kind, ref, title, state, moved) VALUES (?, ?, ?, ?, ?, ?)",
                (self._clock(), kind, ref, title, QUEUED, self._clock()),
            )
            evidence = self._folder(fix_id) / "evidence"
            _remove(evidence)
            evidence.mkdir(parents=True)
            (evidence / "brief.md").write_text(brief)
            for name, text in files.items():
                (evidence / _safe_name(name)).write_text(text)
            ahead = self.store.row(
                "SELECT COUNT(*) AS n FROM fixes WHERE state IN (?, ?) AND id < ?", (QUEUED, RUNNING, fix_id)
            )["n"]
        self._wake.set()
        return True, f"On it{f', after {ahead} more' if ahead else ''}. I'll send you the pull request once CI passes."

    def start(self) -> None:
        threading.Thread(target=self._build_loop, daemon=True, name="fixer").start()
        threading.Thread(target=self._follow_loop, daemon=True, name="fixer-follow").start()

    def close(self) -> None:
        self._closing.set()
        self._wake.set()
        with self._lock:
            if self._client is not None:
                self._client.close()
                self._client = None

    def _build_loop(self) -> None:
        self.store.write("UPDATE fixes SET state=? WHERE state=?", (QUEUED, RUNNING))  # a run cut off by a restart
        while not self._closing.is_set():
            try:
                self.build_next()
            except Exception:  # noqa: BLE001 - the next one still runs
                traceback.print_exc()
            self._wake.wait(60)
            self._wake.clear()

    def _follow_loop(self) -> None:
        while not self._closing.is_set():
            try:
                self.follow()
            except Exception as e:  # noqa: BLE001 - the next pass tries again
                print(f"(fixer: a pass failed: {e!r})")
            self._closing.wait(FOLLOW_EVERY_S)

    def build_next(self) -> dict | None:
        """The oldest queued fix, run; None when there's none."""
        with self._queue:
            fix = self.store.row("SELECT * FROM fixes WHERE state=? ORDER BY id LIMIT 1", (QUEUED,))
            if fix is None:
                return None
            self.store.write(
                "UPDATE fixes SET state=?, tries=tries+1, moved=? WHERE id=?", (RUNNING, self._clock(), fix["id"])
            )
        fix = self._fix(fix["id"])
        try:
            self._build(fix)
        except Exception as e:  # noqa: BLE001 - told, and the next one runs
            traceback.print_exc()
            self._fail(fix, f"the run broke: {e}")
        finally:
            self._clean(fix["id"])
        return self._fix(fix["id"])

    def _build(self, fix: dict) -> None:
        folder = self._folder(fix["id"])
        ours, work, out, evidence = (folder / name for name in ("ours", "repo", "out", "evidence"))
        for path in (ours, work, out):
            _remove(path)
        out.mkdir(parents=True)
        again = fix["branch"] is not None
        branch = fix["branch"] or self._branch(fix)
        self._git(
            ["clone", "--quiet", "--depth", "50", "--branch", branch if again else "main", self.remote, str(ours)]
        )
        base = self._git(["rev-parse", "HEAD"], ours).strip()
        # The agent works on a copy. Its .git could make any git run on it here run a command of its own, so none is.
        shutil.copytree(ours, work, symlinks=True)
        prompt = AGAIN_PROMPT if again else (WISH_PROMPT if fix["kind"] == WISH else FIX_PROMPT)
        github_token, claude_token = self._secrets()
        said = self._claude(fix["id"], work, evidence, out, prompt, claude_token)
        head = self._collect(fix["id"], ours, work, evidence, out, base)
        if head is None:
            why = _read(out / "no-fix.md") or said[-NOTE_CHARS:] or "it made no change"
            self._fail(fix, f"no change: {why}")
            return
        title, _, body = _read(out / "pr.md").partition("\n")
        title = title.strip().lstrip("# ").strip() or fix["title"]
        problems = self.check(ours, base, head, f"{branch}\n{title}\n{body}", (github_token, claude_token))
        if problems:
            self._fail(fix, "nothing was pushed: " + "; ".join(problems))
            return
        self._git(["push", "--quiet", "origin", f"{head}:refs/heads/{branch}"], ours, token=github_token)
        if again:
            self.store.write(
                "UPDATE fixes SET state=?, head=?, moved=? WHERE id=?", (WAITING, head, self._clock(), fix["id"])
            )
            print(f"(fixer: fix {fix['id']} pushed again to {branch})")
            return
        what = "a problem TARS found in its own conversations" if fix["kind"] == REPAIR else "a wish"
        body = f"{body.strip()}\n\n---\nBuilt by TARS's fixer (fix {fix['id']}), for {what}, at a maintainer's tap."
        try:
            number, link = self._gh().open_pull(branch, title[:120], body)
        except GitHubError:
            self._git(["push", "--quiet", "origin", f":refs/heads/{branch}"], ours, token=github_token)
            raise
        self.store.write(
            "UPDATE fixes SET state=?, branch=?, pr=?, head=?, moved=? WHERE id=?",
            (WAITING, branch, number, head, self._clock(), fix["id"]),
        )
        print(f"(fixer: fix {fix['id']} opened {link}; waiting for CI)")

    def _branch(self, fix: dict) -> str:
        named, listed = self._private()
        private = any(_mentions(fix["title"], word) for word in [*named, *listed])
        return f"claude/fix-{fix['id']}-{'fix' if private else _slug(fix['title'])}"

    def _collect(self, fix_id: int, ours: Path, work: Path, evidence: Path, out: Path, base: str) -> str | None:
        """The agent's commits, brought into `ours`, the clone it never touched: packed into one file by git inside
        a container, and only read as data here. The newest commit, or None when it made none."""
        args = self.container(
            f"tars-fixer-pack-{fix_id}", work, evidence, out,
            ["git", "bundle", "create", f"/out/{BUNDLE}", f"{base}..HEAD"], network="none",
        )  # fmt: skip
        (out / BUNDLE).unlink(missing_ok=True)
        done = self._run(args, capture_output=True, text=True, timeout=PACK_TIMEOUT_S, check=False)
        if done.returncode:
            if "empty bundle" in (done.stderr or ""):
                return None
            raise RuntimeError(f"its commits couldn't be packed: {(done.stderr or '')[-300:]}")
        if not _plain_file(out / BUNDLE):
            raise RuntimeError("its packed commits aren't a plain file")
        self._git(["fetch", "--quiet", "--no-tags", "--no-recurse-submodules", str(out / BUNDLE), "HEAD"], ours)
        head = self._git(["rev-parse", "FETCH_HEAD"], ours).strip()
        if self._git(["merge-base", base, head], ours, fine=(0, 1)).strip() != base:
            raise RuntimeError("its commits aren't on top of the branch it was given")
        return head

    def check(self, repo: Path, base: str, head: str, text: str, secrets: Iterable[str]) -> list[str]:
        """What's wrong with what the fixer committed, before anything's pushed: [] when nothing is. Something
        fenced off or binary changed; the household's own words, or a token, in any of the commits (each is pushed,
        not only what they come to) or in the pull request's text (`text`)."""
        problems = []
        changed = self._git(["diff", "--name-only", "--no-renames", "-z", base, head], repo).split("\0")
        if fenced := [path for path in changed if FENCED.search(path)]:
            problems.append(f"it changed what it mustn't ({', '.join(fenced)})")
        each = ["log", "-m", "--no-renames", "--no-ext-diff", "--no-textconv"]
        span = f"{base}..{head}"
        if re.search(r"^-\t-\t", self._git([*each, "--numstat", "--format=", span], repo), re.MULTILINE):
            problems.append("it changed a binary file, which can't be checked")
        messages = self._git(["log", "--format=%an %ae %cn %ce%n%B", span], repo)
        paths = self._git([*each, "--name-only", "--format=", "-z", span], repo).replace("\0", "\n")
        patches = self._git([*each, "-p", "--format=", f"--output-indicator-new={ADDED}", span], repo)
        added = "\n".join(line[1:] for line in patches.split("\n") if line.startswith(ADDED))
        everything = f"{messages}\n{paths}\n{added}\n{text}"
        if any(secret and secret in everything for secret in secrets):
            problems.append("a token is in it")
        named, listed = self._private()
        found = {w for w in listed if _mentions(everything, w)}
        found |= {w for w in named if _mentions(everything, w) and not self._public(repo, base, w)}
        if found:
            problems.append(f"it has {len(found)} of the household's own words in it")
            print(f"(fixer: the household's own words in it: {', '.join(sorted(found, key=str.lower))})")
        return problems

    def _public(self, repo: Path, base: str, word: str) -> bool:
        """Whether the repository already has `word`: the example household's names may be the real one's too."""
        return _mentions(self._git(["grep", "-h", "-i", "-I", "-F", "-e", word, base], repo, fine=(0, 1)), word)

    def follow(self) -> None:
        """One pass over the fixes with a pull request: CI, merged, closed, installed."""
        for fix in self.store.rows("SELECT * FROM fixes WHERE state IN (?, ?, ?)", (WAITING, READY, MERGED)):
            try:
                if fix["state"] == MERGED:
                    self._installed(fix)
                else:
                    self._watch(fix)
            except GitHubError as e:
                print(f"(fixer: couldn't follow fix {fix['id']}: {e})")
            except (KeyError, TypeError, ValueError) as e:
                print(f"(fixer: couldn't follow fix {fix['id']}: GitHub's answer wasn't as expected: {e!r})")

    def _watch(self, fix: dict) -> None:
        github, now = self._gh(), self._clock()
        pull = github.pull(fix["pr"])
        head_of = pull.get("head") or {}
        if (head_of.get("repo") or {}).get("full_name") != self.cfg.repo or head_of.get("ref") != fix["branch"]:
            self._fail(fix, f"pull request {fix['pr']} isn't from its branch any more")
            return
        if pull.get("merged_at"):
            self.store.write(
                "UPDATE fixes SET state=?, sha=?, moved=? WHERE id=?",
                (MERGED, pull["merge_commit_sha"], now, fix["id"]),
            )
            _remove(self._folder(fix["id"]))
            return
        if pull["state"] == "closed":
            self._fail(fix, "it was closed without merging", still_open=False)
            return
        head, moved = head_of["sha"], fix["moved"] or fix["at"]
        if head != fix["head"]:
            moved = now
            self.store.write("UPDATE fixes SET head=?, moved=? WHERE id=?", (head, moved, fix["id"]))
        state, failed = github.checks(head)
        if state == "passed" and fix["state"] == WAITING:
            self.store.write("UPDATE fixes SET state=? WHERE id=?", (READY, fix["id"]))
            self._told(f"Fix ready for “{fix['title']}”, and CI passes: {pull['title']}. {pull['html_url']}")
        elif state == "failed" and fix["checked"] != head:
            if fix["tries"] >= self.cfg.tries:
                self._fail(fix, f"CI still fails ({', '.join(failed)}) after {fix['tries']} runs")
                return
            if (runs := self._runs_this_month()) >= self.cfg.monthly:
                self._fail(fix, f"CI fails, and I've run the fixer {runs} times in 30 days, the most I'm set to")
                return
            evidence = self._folder(fix["id"]) / "evidence"
            evidence.mkdir(parents=True, exist_ok=True)
            (evidence / "ci-failure.txt").write_text(github.failed_logs(head) or "CI failed: " + ", ".join(failed))
            if not (evidence / "brief.md").exists():
                (evidence / "brief.md").write_text(f"{pull['title']}\n\n{pull.get('body') or ''}")
            self.store.write("UPDATE fixes SET state=?, checked=?, moved=? WHERE id=?", (QUEUED, head, now, fix["id"]))
            self._wake.set()
        elif state == "pending" and fix["state"] == WAITING and now - moved > STALLED_AFTER_S:
            self._fail(fix, "CI never finished on it in 3 hours")

    def _installed(self, fix: dict) -> None:
        if not (fix["sha"] and self._running(fix["sha"])):
            return
        now = self._clock()
        self.store.write("UPDATE fixes SET state=?, moved=? WHERE id=?", (INSTALLED, now, fix["id"]))
        if fix["kind"] == REPAIR:
            self.store.write("UPDATE causes SET fixed_at=? WHERE key=?", (now, fix["ref"]))
            self._told(f"The fix for “{fix['title']}” is installed. If it happens again, I'll tell you.")
        if self._done:
            self._done(self._fix(fix["id"]))

    def _fail(self, fix: dict, why: str, still_open: bool = True) -> None:
        self.store.write(
            "UPDATE fixes SET state=?, note=?, moved=? WHERE id=?", (FAILED, why[:NOTE_CHARS], self._clock(), fix["id"])
        )
        _remove(self._folder(fix["id"]))
        if fix["pr"] and still_open:
            try:  # not why: that's the agent's own words, unchecked, and this is public
                self._gh().comment(fix["pr"], "TARS's fixer has stopped working on this pull request.")
            except GitHubError as e:
                print(f"(fixer: couldn't comment on pull request {fix['pr']}: {e})")
        link = f" https://github.com/{self.cfg.repo}/pull/{fix['pr']}" if fix["pr"] else ""
        self._told(f"I dropped the fix for “{fix['title']}”: {why[:NOTE_CHARS]}{link}")
        if self._done:
            self._done(self._fix(fix["id"]))

    def _claude(self, fix_id: int, work: Path, evidence: Path, out: Path, prompt: str, token: str) -> str:
        """Claude Code in its container, on `work`, until it's done or RUN_TIMEOUT_S: what it said, last."""
        self.ensure_proxy()
        env_file = self._folder(fix_id) / "claude.env"
        env_file.unlink(missing_ok=True)
        with open(os.open(env_file, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as f:
            f.write(f"CLAUDE_CODE_OAUTH_TOKEN={token}\n")
        name = f"tars-fixer-run-{fix_id}"
        command = ["claude", "-p", prompt, "--allowedTools", TOOLS, "--disallowedTools", NOT_TOOLS,
                   "--max-turns", str(MOST_TURNS)]  # fmt: skip
        print(f"(fixer: fix {fix_id}: Claude Code started)")
        try:
            args = self.container(name, work, evidence, out, command, env_file=env_file)
            done = self._run(args, capture_output=True, text=True, timeout=RUN_TIMEOUT_S, check=False)
        except subprocess.TimeoutExpired:
            self._run(["docker", "rm", "-f", name], capture_output=True, check=False)
            return "it ran out of time"
        finally:
            env_file.unlink(missing_ok=True)
            self._run(["docker", "rm", "-f", PROXY], capture_output=True, check=False)
        print(f"(fixer: fix {fix_id}: Claude Code done, exit {done.returncode})")
        return (done.stdout or "") + (done.stderr or "")[-NOTE_CHARS:]

    def container(
        self, name: str, work: Path, evidence: Path, out: Path, command: list[str], network: str = NETWORK,
        env_file: Path | None = None,
    ) -> list[str]:  # fmt: skip
        """The `docker run` that runs `command` as the fixer: read-only but for the checkout and /out, with no
        capabilities, as this machine's user."""
        venv, proxy = Path(sys.prefix), f"http://{PROXY}:{PROXY_PORT}"
        return [
            "docker", "run", "--rm", "--name", name, "--network", network,
            "--user", f"{os.getuid()}:{os.getgid()}", "--read-only", "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges", "--pids-limit", "512",
            "--tmpfs", CONTAINER_TMP, "--tmpfs", f"/home/fixer:uid={os.getuid()}",
            "-v", f"{work}:/work", "-v", f"{evidence}:/evidence:ro", "-v", f"{out}:/out",
            "-v", f"{venv}:{venv}:ro", *python_mount(Path(sys.base_prefix)), *HOST_MOUNTS,
            "-v", f"{claude_binary()}:/opt/claude/claude:ro",
            *(["--env-file", str(env_file)] if env_file else []),
            "-e", "HOME=/home/fixer", "-e", f"HTTPS_PROXY={proxy}", "-e", f"HTTP_PROXY={proxy}",
            "-e", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1", "-e", "DISABLE_AUTOUPDATER=1",
            "-e", f"PATH={venv}/bin:/opt/claude:/usr/bin:/bin", "-e", "PYTHONPATH=/work/src",
            "-e", f"GIT_AUTHOR_NAME={AUTHOR[0]}", "-e", f"GIT_AUTHOR_EMAIL={AUTHOR[1]}",
            "-e", f"GIT_COMMITTER_NAME={AUTHOR[0]}", "-e", f"GIT_COMMITTER_EMAIL={AUTHOR[1]}",
            "-w", "/work", self.cfg.image, *command,
        ]  # fmt: skip

    def ensure_proxy(self) -> None:
        """The internal network the fixer runs on, and the proxy that's its only way out (to ALLOWED_HOSTS)."""
        if self._run(["docker", "network", "inspect", NETWORK], capture_output=True, check=False).returncode:
            self._run(["docker", "network", "create", "--internal", NETWORK], capture_output=True, check=True)
        running = self._run(
            ["docker", "inspect", "-f", "{{.State.Running}}", PROXY], capture_output=True, text=True, check=False
        )
        if (running.stdout or "").strip() == "true":
            return
        self._run(["docker", "rm", "-f", PROXY], capture_output=True, check=False)
        self._run(
            ["docker", "run", "-d", "--rm", "--name", PROXY, "--network", "bridge", "--read-only",
             "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--user", "65534:65534", *HOST_MOUNTS,
             "-e", f"ALLOWED_HOSTS={ALLOWED_HOSTS}", "-e", f"PORT={PROXY_PORT}",
             self.cfg.image, "python3", "/opt/fixer/proxy.py"],
            capture_output=True, check=True,
        )  # fmt: skip
        self._run(["docker", "network", "connect", NETWORK, PROXY], capture_output=True, check=True)

    def _git(self, args: list[str], repo: Path | None = None, token: str | None = None, fine=(0,)) -> str:
        """git, in `repo`: only ever a clone the agent never touched. `fine`: the exit codes that aren't failures."""
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env["GIT_TERMINAL_PROMPT"] = "0"
        if token:  # by environment, never on the command line
            basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
            env |= {
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "http.https://github.com/.extraheader",
                "GIT_CONFIG_VALUE_0": f"AUTHORIZATION: basic {basic}",
            }
        where = ["-C", str(repo)] if repo else []
        # No housekeeping left running behind it: it writes to the checkout while that's being deleted.
        quiet = ["-c", "maintenance.auto=false", "-c", "gc.auto=0"]
        command = ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.quotePath=false", *quiet, *where, *args]
        # Bytes: text mode would turn a \r into a line of its own, which check() wouldn't know was added.
        done = self._run(command, capture_output=True, timeout=300, check=False, env=env)
        if done.returncode not in fine:
            raise RuntimeError(f"git {args[0]} failed: {done.stderr.decode(errors='replace')[-300:]}")
        return done.stdout.decode(errors="replace")

    def _runs_this_month(self) -> int:
        return self.store.row(
            "SELECT COALESCE(SUM(tries), 0) AS n FROM fixes WHERE at > ?", (self._clock() - MONTH_S,)
        )["n"]

    def _gh(self) -> GitHub:
        with self._lock:
            if self._closing.is_set():
                raise GitHubError("TARS is stopping")
            if self._client is None:
                self._client = self._github()
            return self._client

    def _fix(self, fix_id: int) -> dict:
        return self.store.row("SELECT * FROM fixes WHERE id=?", (fix_id,))

    def _folder(self, fix_id: int) -> Path:
        return self.workspace / f"fix-{fix_id}"

    def _clean(self, fix_id: int) -> None:
        """The checkout and what it said go after each run; the evidence stays while CI may send it back."""
        folder = self._folder(fix_id)
        for name in ("ours", "repo", "out"):
            _remove(folder / name)


def _remove(folder: Path) -> None:
    """Deletes a folder and all that's in it, if it's there: the household's evidence may be. Something still writing to
    it as it's deleted would leave part of it behind, so it's looked at again; said when it won't go."""
    for wait in (0.1, 0.5, 2, None):
        shutil.rmtree(folder, ignore_errors=True)
        if not folder.exists():
            return
        if wait:
            time.sleep(wait)
    print(f"(fixer: couldn't delete all of {folder})")


def python_mount(base: Path) -> list[str]:
    """The Python TARS's environment is made from, read-only: its parent, as uv links versions side by side there.
    Nothing for the system's own, which HOST_MOUNTS has."""
    if base.is_relative_to("/usr"):
        return []
    root = base if base.parent == Path("/") else base.parent
    return ["-v", f"{root}:{root}:ro"]


def claude_binary() -> Path:
    """Claude Code as installed on this machine (its native build), resolved past the launcher's link."""
    found = shutil.which("claude") or str(Path.home() / ".local" / "bin" / "claude")
    path = Path(found).resolve()
    if not path.is_file():
        raise RuntimeError("Claude Code isn't installed here: curl -fsSL https://claude.ai/install.sh | bash")
    return path


def private_words(names: Iterable[str], local: str, shared: str) -> list[str]:
    """The household's own words that TARS knows by itself: people's names, and what in the machine's own config
    (`local`: config.local.toml) looks like a host name, an address or an email and isn't in the repository's own
    (`shared`: config.toml)."""
    words = {n.strip() for n in names if len(n.strip()) >= 2}
    pattern = r"(?:[a-z0-9-]+\.)+[a-z]{2,}\b|\b\d{1,3}(?:\.\d{1,3}){3}\b|[\w.+-]+@[\w-]+\.[\w.]+"
    public = {w.lower() for w in re.findall(pattern, _values(shared), re.IGNORECASE)}
    for found in re.findall(pattern, _values(local), re.IGNORECASE):
        if found.lower() not in public and not re.fullmatch(r"[\w-]+\.(toml|py|md|json|txt|yaml|yml|db|onnx)", found):
            words.add(found)
    return sorted(words, key=str.lower)


def _values(toml_text: str) -> str:
    """A config's quoted values, a line each: not its keys or section names ([home.devices])."""
    return "\n".join(a or b for a, b in re.findall(r'"([^"\n]*)"|\'([^\'\n]*)\'', toml_text))


def _mentions(text: str, word: str) -> bool:
    return re.search(rf"(?<![A-Za-z0-9]){re.escape(word)}(?![A-Za-z0-9])", text, re.IGNORECASE) is not None


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:40] or "fix"


def _safe_name(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip(".-") or "evidence.txt"


def _plain_file(path: Path) -> bool:
    """Whether the agent left a file there, and not a link, which could point at anything on this machine."""
    try:
        return stat.S_ISREG(path.lstat().st_mode)
    except OSError:
        return False


def _read(path: Path) -> str:
    if not _plain_file(path):
        return ""
    return path.read_bytes()[:MOST_SAID].decode(errors="replace").strip()
