"""The fixer (fixer.py): a maintainer's tap queues a fix; Claude Code builds it in a container; what it committed is
checked for what's fenced off, the household's own words and tokens before TARS pushes it and opens the pull request;
CI failing runs it again; merged and installed, the cause is marked fixed. Here git is real (a local repository
stands in for GitHub) and `docker` is played by a fake that edits and commits as Claude Code would."""

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from voice_assistant.fixer import (
    FAILED,
    INSTALLED,
    MERGED,
    QUEUED,
    READY,
    REPAIR,
    WAITING,
    WISH,
    Fixer,
    private_words,
)
from voice_assistant.wishes import AT_HOME, GRANTED, Told, Wishes

GITHUB_TOKEN, CLAUDE_TOKEN = "ghp-not-real-1234567890", "sk-ant-oat-not-real-0987654321"


def git(*args, cwd=None):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


@pytest.fixture
def origin(tmp_path):
    """A repository standing in for GitHub's, with main."""
    seed = tmp_path / "seed"
    seed.mkdir()
    git("init", "-q", "-b", "main", cwd=seed)
    (seed / "src").mkdir()
    (seed / "src" / "lights.py").write_text("def off():\n    return 'done'\n")
    git("add", "-A", cwd=seed)
    git("-c", "user.name=T", "-c", "user.email=t@example.com", "commit", "-q", "-m", "Start", cwd=seed)
    bare = tmp_path / "origin.git"
    git("clone", "-q", "--bare", str(seed), str(bare))
    return bare


class Claude:
    """Plays docker: the fixer's run edits the checkout and commits, as `change` says; the rest just succeeds."""

    def __init__(self, change=None, pr="Lights: check they went off\n\nIt said done without checking."):
        self.change, self.pr, self.runs = change, pr, []

    def __call__(self, args, **kw):
        if args[0] != "docker":
            return subprocess.run(args, **kw)  # noqa: PLW1510 - git, as the fixer calls it
        if args[1] == "run" and "claude" in args:
            mounts = dict(a.split(":")[1:3] if a.count(":") > 1 else (a.split(":")[1], "rw") for a in _volumes(args))
            work = next(Path(a.split(":")[0]) for a in _volumes(args) if a.split(":")[1] == "/work")
            out = next(Path(a.split(":")[0]) for a in _volumes(args) if a.split(":")[1] == "/out")
            evidence = next(Path(a.split(":")[0]) for a in _volumes(args) if a.split(":")[1] == "/evidence")
            self.runs.append(
                {"prompt": args[args.index("-p") + 1], "mounts": mounts, "evidence": evidence, "args": args}
            )
            if self.change:
                path, text = self.change(len(self.runs))
                (work / path).parent.mkdir(parents=True, exist_ok=True)
                (work / path).write_text(text)
                git("add", "-A", cwd=work)
                git("-c", "user.name=TARS fixer", "-c", "user.email=f@example.com", "commit", "-q", "-m",
                    f"Lights: check (run {len(self.runs)})", cwd=work)  # fmt: skip
                if self.pr:
                    (out / "pr.md").write_text(self.pr)
            else:
                (out / "no-fix.md").write_text("The lights were unplugged: not the code's to fix.")
        return SimpleNamespace(returncode=1 if args[1:3] == ["network", "inspect"] else 0, stdout="", stderr="")


def _volumes(args):
    return [args[i + 1] for i, a in enumerate(args) if a == "-v"]


class GitHub:
    def __init__(self, repo="alon-pilosoph/tars"):
        self.repo, self.opened, self.state, self.merged, self.logs_for = repo, [], "pending", None, []
        self.closed = False

    def open_pull(self, branch, title, body):
        self.opened.append((branch, title, body))
        return 41, "https://github.com/alon-pilosoph/tars/pull/41"

    def pull(self, number):
        branch = self.opened[-1][0]
        sha = git("rev-parse", branch, cwd=self.origin).strip()
        return {
            "number": number,
            "title": self.opened[-1][1],
            "html_url": f"https://github.com/{self.repo}/pull/{number}",
            "state": "closed" if self.closed or self.merged else "open",
            "merged_at": "2026-12-21T10:00:00Z" if self.merged else None,
            "merge_commit_sha": self.merged,
            "head": {"sha": sha, "ref": branch, "repo": {"full_name": self.repo}},
        }

    def checks(self, sha):
        return (self.state, ["tests"] if self.state == "failed" else [])

    def failed_logs(self, sha):
        self.logs_for.append(sha)
        return "## tests: failure\nFAILED tests/test_lights.py::test_off"

    def close(self):
        pass


@pytest.fixture
def world(log, origin, tmp_path):
    told, done, installed = [], [], set()
    github = GitHub()
    github.origin = origin
    cfg = SimpleNamespace(repo="alon-pilosoph/tars", image="tars-fixer", tries=2, monthly=3)
    now = [1_800_000_000.0]

    def make(claude, private=("Robin", "kitchen-blaster.lan")):
        fixer = Fixer(
            log.store, cfg, lambda: github, told.append, lambda: (GITHUB_TOKEN, CLAUDE_TOKEN), lambda: list(private),
            lambda sha: sha in installed, tmp_path / "ws", done.append, run=claude, clock=lambda: now[0],
        )  # fmt: skip
        fixer.remote = f"file://{origin}"
        return fixer

    return SimpleNamespace(make=make, told=told, done=done, installed=installed, github=github, origin=origin,
                           now=now, cfg=cfg, store=log.store, ws=tmp_path / "ws")  # fmt: skip


@pytest.fixture(autouse=True)
def claude_here(monkeypatch, tmp_path):
    binary = tmp_path / "claude-bin"
    binary.write_text("")
    monkeypatch.setattr("voice_assistant.fixer.claude_binary", lambda: binary)


def light_fix(run):
    return "src/lights.py", f"def off():\n    return 'checked'  # {run}\n"


def branches(origin):
    return git("branch", "--format=%(refname:short)", cwd=origin).split()


def test_a_tap_queues_it_with_its_evidence_once_and_within_the_month(world):
    fixer = world.make(Claude(light_fix))
    said = fixer.ask(REPAIR, "lights-unchecked", "Lights said off", "The problem: lights.", {"conversation-3.txt": "x"})
    assert said.startswith("On it")
    [fix] = world.store.rows("SELECT * FROM fixes")
    assert (fix["state"], fix["kind"], fix["ref"]) == (QUEUED, REPAIR, "lights-unchecked")
    evidence = world.ws / f"fix-{fix['id']}" / "evidence"
    assert (evidence / "brief.md").read_text() == "The problem: lights." and (evidence / "conversation-3.txt").exists()
    assert "already on its way" in fixer.ask(REPAIR, "lights-unchecked", "Again", "", {})
    world.store.write("UPDATE fixes SET tries=3")
    assert "the most I'm set to" in fixer.ask(REPAIR, "other-cause", "Other", "", {})


def test_a_fix_is_built_checked_pushed_and_its_pull_request_opened(world):
    claude = Claude(light_fix)
    fixer = world.make(claude)
    fixer.ask(REPAIR, "lights-unchecked", "Lights said off", "The problem: lights.", {"conversation-3.txt": "turns"})
    fix = fixer.build_next()
    assert fix["state"] == WAITING and fix["pr"] == 41 and fix["tries"] == 1
    assert fix["branch"] == "claude/fix-1-lights-said-off" and fix["branch"] in branches(world.origin)
    [(_, title, body)] = world.github.opened
    assert title == "Lights: check they went off" and "said done without checking" in body and "fix 1" in body
    [run] = claude.runs
    assert "/evidence/brief.md" in run["prompt"] and "never copy its people's names" in run["prompt"]
    assert run["mounts"]["/evidence"] == "ro" and run["mounts"]["/work"] == "rw"
    args = run["args"]
    assert args[args.index("--network") + 1] == "tars-fixer-inside" and "--read-only" in args
    assert "--env-file" in args and not any(CLAUDE_TOKEN in a or GITHUB_TOKEN in a for a in args)  # not in argv
    assert not (world.ws / "fix-1" / "repo").exists() and not (world.ws / "fix-1" / "claude.env").exists()
    assert (world.ws / "fix-1" / "evidence" / "brief.md").exists()  # kept while CI may send it back
    assert fixer.build_next() is None


@pytest.mark.parametrize(
    "change, why",
    [
        (lambda run: ("tests/test_lights.py", "def test_off():\n    assert 'Robin' != 'x'\n"), "own words"),
        (lambda run: ("src/lights.py", "HOST = 'KITCHEN-BLASTER.lan'\n"), "own words"),
        (lambda run: ("src/lights.py", f"KEY = '{CLAUDE_TOKEN}'\n"), "a token is in it"),
        (lambda run: (".github/workflows/ci.yml", "on: push\n"), "mustn't (.github/workflows/ci.yml)"),
        (lambda run: ("src/voice_assistant/fixer.py", "x = 1\n"), "mustn't (src/voice_assistant/fixer.py)"),
    ],
)
def test_nothing_is_pushed_with_the_household_s_words_a_token_or_a_fenced_file(world, change, why):
    fixer = world.make(Claude(change))
    fixer.ask(REPAIR, "lights-unchecked", "Lights said off", "brief", {})
    fix = fixer.build_next()
    assert fix["state"] == FAILED and why in fix["note"] and not world.github.opened
    assert branches(world.origin) == ["main"]
    assert "I dropped the fix for “Lights said off”: nothing was pushed" in world.told[-1]
    assert "Robin" not in world.told[-1] and "KITCHEN" not in world.told[-1]  # nor in what's said about it
    assert not (world.ws / "fix-1").exists()


def test_the_household_s_words_in_the_pull_request_s_text_stop_it_too(world):
    fixer = world.make(Claude(light_fix, pr="Lights: Robin's lamp\n\nIt said done."))
    fixer.ask(REPAIR, "lights-unchecked", "Lights said off", "brief", {})
    assert fixer.build_next()["state"] == FAILED and branches(world.origin) == ["main"]


def test_no_change_says_why_and_drops_it(world):
    fixer = world.make(Claude(None))
    fixer.ask(REPAIR, "lights-unchecked", "Lights said off", "brief", {})
    fix = fixer.build_next()
    assert fix["state"] == FAILED and "unplugged" in fix["note"] and "unplugged" in world.told[-1]
    assert [f["state"] for f in world.done] == [FAILED]


def test_ci_failing_runs_it_again_on_its_branch_then_passing_merged_and_installed(world):
    claude = Claude(light_fix)
    fixer = world.make(claude)
    fixer.ask(REPAIR, "lights-unchecked", "Lights said off", "brief", {})
    world.store.write("INSERT INTO causes (key, title, verdict) VALUES ('lights-unchecked', 'Lights said off', 'fix')")
    fixer.build_next()
    world.github.state = "pending"
    fixer.follow()
    assert world.store.row("SELECT state FROM fixes")["state"] == WAITING and not world.told
    world.github.state = "failed"
    fixer.follow()
    fix = world.store.row("SELECT * FROM fixes")
    assert fix["state"] == QUEUED and fix["checked"]
    assert "FAILED tests/test_lights.py" in (world.ws / "fix-1" / "evidence" / "ci-failure.txt").read_text()
    fixer.follow()  # the same failing commit isn't sent back twice
    assert world.store.row("SELECT state FROM fixes")["state"] == QUEUED
    fix = fixer.build_next()
    assert fix["state"] == WAITING and fix["tries"] == 2 and len(world.github.opened) == 1  # the same pull request
    assert "CI fails on it" in claude.runs[-1]["prompt"]
    assert "run 2" in git("log", "-1", "--format=%s", fix["branch"], cwd=world.origin)
    world.github.state = "passed"
    fixer.follow()
    assert world.store.row("SELECT state FROM fixes")["state"] == READY
    assert world.told[-1].startswith("Fix ready for “Lights said off”, and CI passes") and "/pull/41" in world.told[-1]
    world.github.merged = "abc123"
    fixer.follow()
    assert world.store.row("SELECT state, sha FROM fixes") == {"state": MERGED, "sha": "abc123"}
    fixer.follow()
    assert world.store.row("SELECT state FROM fixes")["state"] == MERGED  # not installed yet
    world.installed.add("abc123")
    fixer.follow()
    assert world.store.row("SELECT state FROM fixes")["state"] == INSTALLED
    assert world.store.row("SELECT fixed_at FROM causes")["fixed_at"] == world.now[0]
    assert "is installed" in world.told[-1] and [f["state"] for f in world.done] == [INSTALLED]
    assert fixer.ask(REPAIR, "lights-unchecked", "Lights said off", "", {}).startswith("On it")  # it came back


def test_ci_failing_past_its_tries_or_a_closed_pull_request_drops_it(world):
    fixer = world.make(Claude(light_fix))
    fixer.ask(REPAIR, "lights-unchecked", "Lights said off", "brief", {})
    fixer.build_next()
    world.store.write("UPDATE fixes SET tries=2")
    world.github.state = "failed"
    fixer.follow()
    fix = world.store.row("SELECT * FROM fixes")
    assert (
        fix["state"] == FAILED and "still fails (tests) after 2 runs" in world.told[-1] and "/pull/41" in world.told[-1]
    )
    fixer.ask(REPAIR, "other", "Other", "brief", {})
    fixer.build_next()
    world.github.closed = True
    fixer.follow()
    assert world.store.row("SELECT state FROM fixes WHERE ref='other'")["state"] == FAILED
    assert "closed without merging" in world.told[-1]


def test_a_run_cut_off_by_a_restart_runs_again(world):
    fixer = world.make(Claude(light_fix))
    fixer.ask(REPAIR, "lights-unchecked", "Lights said off", "brief", {})
    world.store.write("UPDATE fixes SET state='running'")
    fixer._closing.set()
    fixer._build_loop()
    assert world.store.row("SELECT state FROM fixes")["state"] == QUEUED


def test_the_household_s_own_words():
    local = """
[home]
url = "http://homeassistant.lan:8123"
[[home.devices]]
host = "kitchen-blaster.lan"
ip = "192.168.1.40"
[telegram]
email = "someone@example.org"
model = "gpt-5.4-mini"
voiceprints = "voice_data/voiceprints.json"
"""
    shared = '[home]\nurl = "http://homeassistant.lan:8123"\nmodel = "gpt-5.4-mini"\n'
    words = private_words(["Alon", "Robin", "Al", ""], local, shared, ["Elm Street"])
    assert words == ["192.168.1.40", "Alon", "Elm Street", "kitchen-blaster.lan", "Robin", "someone@example.org"]


def test_a_wish_built_at_home_is_granted_once_installed(log, world):
    from voice_assistant.reminders import Reminders  # noqa: F401 - the wishes table's neighbours

    log.store.write(
        "INSERT INTO wishes (at, person, via, asked, why, build) VALUES (1, 'Sam', 'chat', 'Read the school news', "
        "'No feed for it', 'offered')"
    )
    said_to = []
    cfg = SimpleNamespace(builder=AT_HOME, monthly=4, label="wish", tries=3)
    wishes = Wishes(log.store, cfg, lambda: None, Told(lambda t, b: [], lambda *a: said_to.append(a)), lambda s: False)
    assert "isn't running" in wishes.build(1)
    fixer = world.make(Claude(light_fix))
    asked = []
    wishes.home = lambda wish_id, title, body: (
        asked.append((wish_id, title, body)) or fixer.ask(WISH, str(wish_id), title, body, {})
    )
    assert wishes.build(1).startswith("On it")
    assert asked[0][1] == "Read the school news" and log.store.row("SELECT build FROM wishes")["build"] == AT_HOME
    wishes.follow()  # not GitHub's to follow
    wishes.built_at_home(1, installed=True)
    assert log.store.row("SELECT build FROM wishes")["build"] == GRANTED
    assert said_to == [("Sam", "chat", "Remember you asked me for this: Read the school news? I can do it now.")]
