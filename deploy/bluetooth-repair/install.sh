#!/usr/bin/env bash
# Puts the Bluetooth repair in place (docs/presence.md#bluetooth-that-repairs-itself), on the machine whose Home Assistant
# reads a door's sensor over Bluetooth. Run by a person, once: sudo asks for the password, and an update never runs it.
#
#   deploy/bluetooth-repair/install.sh            # again after a change to these files
#   deploy/bluetooth-repair/install.sh --remove
set -euo pipefail
cd "$(dirname "$0")"

if [ "${1:-}" = "--remove" ]; then
  sudo systemctl disable --now tars-bluetooth.timer
  sudo rm -f /usr/local/sbin/tars-bluetooth /etc/systemd/system/tars-bluetooth.{service,timer}
  sudo systemctl daemon-reload
  echo "Removed."
  exit 0
fi

sudo install -m 755 -o root -g root tars-bluetooth /usr/local/sbin/tars-bluetooth
sudo install -m 644 -o root -g root tars-bluetooth.service tars-bluetooth.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now tars-bluetooth.timer
sudo systemctl start tars-bluetooth.service  # a pass now: one that's jammed is repaired at once
echo "Done: Bluetooth is checked every five minutes. What it did: sudo journalctl -u tars-bluetooth"
