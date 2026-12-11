"""deploy/bluetooth-repair/tars-bluetooth, run as the system's timer runs it, with docker and systemctl played by
scripts of the test's own."""

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / "deploy" / "bluetooth-repair" / "tars-bluetooth"
JAMMED = (
    "habluetooth.scanner_bleak.ScannerStartError: hci0 (00:00:00:00:00:00): Failed to start Bluetooth: "
    "[org.bluez.Error.InProgress] Operation already in progress; Try power cycling the Bluetooth hardware."
)

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="a shell script")


@pytest.fixture
def repair(tmp_path):
    log, done, stamp = tmp_path / "log", tmp_path / "done", tmp_path / "stamp"
    tools = tmp_path / "bin"
    tools.mkdir()
    for name, does in {"docker": f'cat "{log}" >&2', "systemctl": f'echo "$@" >> "{done}"'}.items():
        (tools / name).write_text(f"#!/bin/sh\n{does}\n")
        (tools / name).chmod(0o755)

    def run(lines: list[str] | None) -> list[str]:
        """A pass over Home Assistant's last five minutes (None: it isn't running): what systemctl was told so far."""
        log.unlink(missing_ok=True)
        if lines is not None:
            log.write_text("\n".join(lines) + "\n")
        env = os.environ | {"PATH": f"{tools}:{os.environ['PATH']}", "TARS_BLUETOOTH_STAMP": str(stamp)}
        subprocess.run(["bash", str(SCRIPT)], env=env, check=True)
        return done.read_text().splitlines() if done.exists() else []

    run.stamp = stamp
    return run


def test_a_jam_is_cleared_by_restarting_bluetooth(repair):
    assert repair([JAMMED] * 5) == ["restart bluetooth"]


@pytest.mark.parametrize(
    "lines",
    [
        ["Everything's fine"],
        [JAMMED] * 2,  # a scan that started the next time
        ["Failed to start Bluetooth: [org.bluez.Error.NotReady] Resource Not Ready"] * 5,  # switched off, not jammed
        None,
    ],
)
def test_anything_else_is_left_alone(repair, lines):
    assert repair(lines) == []


def test_one_that_didnt_help_isnt_tried_again_for_half_an_hour(repair):
    repair([JAMMED] * 5)
    assert repair([JAMMED] * 5) == ["restart bluetooth"]
    repair.stamp.write_text(str(int(time.time()) - 1801))
    assert repair([JAMMED] * 5) == ["restart bluetooth"] * 2
