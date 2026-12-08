#!/bin/bash
# TARS's quick brain on a Mac, always on: Qwen3 4B (8-bit) on MLX's server, started at login and kept running by
# launchd, so a Pi (or TARS on this Mac) can ask it first ([llm] local_model and local_url, docs/local.md).
#
#   deploy/mac/brain.sh install      # its own Python, the model, and the login item; prints the address to use
#   deploy/mac/brain.sh status       # running? how much memory? one request, timed
#   deploy/mac/brain.sh uninstall    # the login item and its Python (the model stays in Hugging Face's cache)
#
# PORT, MODEL and HOST can be set in the environment; HOST=127.0.0.1 keeps it to this Mac.
set -euo pipefail

LABEL=dev.tars.brain
PORT=${PORT:-8090}
HOST=${HOST:-0.0.0.0}
MODEL=${MODEL:-mlx-community/Qwen3-4B-Instruct-2507-8bit}
MLX_LM=${MLX_LM:-mlx-lm==0.32.0}
HOME_DIR=${TARS_BRAIN_HOME:-$HOME/.tars-brain}
PLIST=$HOME/Library/LaunchAgents/$LABEL.plist
LOG=$HOME/Library/Logs/tars-brain.log

need_mac() {
  [[ $(uname -s) == Darwin && $(uname -m) == arm64 ]] || { echo "MLX needs a Mac with Apple silicon." >&2; exit 1; }
  command -v uv >/dev/null || { echo "uv is needed: https://docs.astral.sh/uv/" >&2; exit 1; }
}

install() {
  need_mac
  uv venv -q --allow-existing --python 3.12 "$HOME_DIR"
  uv pip install -q -p "$HOME_DIR/bin/python" "$MLX_LM"
  echo "Downloading $MODEL (about 4.3 GB, once)..."
  "$HOME_DIR/bin/python" -c "from huggingface_hub import snapshot_download as d; d('$MODEL')" >/dev/null
  mkdir -p "$(dirname "$PLIST")" "$(dirname "$LOG")"
  # --prompt-cache-size 1 --kv-bits 8: about 5 GB held and 6.5 GB at most, against 24 GB left to itself, with the
  # same answers (docs/local.md). ProcessType Interactive: launchd doesn't treat it as background work to slow down.
  cat >"$PLIST" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>$HOME_DIR/bin/mlx_lm.server</string>
    <string>--model</string><string>$MODEL</string>
    <string>--host</string><string>$HOST</string>
    <string>--port</string><string>$PORT</string>
    <string>--prompt-cache-size</string><string>1</string>
    <string>--kv-bits</string><string>8</string>
  </array>
  <key>EnvironmentVariables</key>
  <dict><key>HF_HUB_OFFLINE</key><string>1</string>${HF_HOME:+<key>HF_HOME</key><string>$HF_HOME</string>}</dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>30</integer>
  <key>ProcessType</key><string>Interactive</string>
  <key>StandardOutPath</key><string>$LOG</string>
  <key>StandardErrorPath</key><string>$LOG</string>
</dict>
</plist>
PLIST
  stop
  launchctl bootstrap "gui/$(id -u)" "$PLIST"
  wait_up
  local address
  local interface
  interface=$(route -n get default 2>/dev/null | awk '/interface:/ {print $2}')
  address=$(ipconfig getifaddr "${interface:-en0}" 2>/dev/null || echo "<this Mac's address>")
  echo
  echo "TARS's brain is running, and starts at every login. On the Pi, in config.local.toml:"
  echo
  echo "  [llm]"
  echo "  local_model = \"$MODEL\""
  echo "  local_url = \"http://$address:$PORT/v1\""
  echo
  echo "Give this Mac a fixed address on the router. While it sleeps, TARS answers with its cloud model."
}

stop() {
  launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
  for _ in $(seq 1 20); do
    launchctl print "gui/$(id -u)/$LABEL" >/dev/null 2>&1 || return 0
    sleep 0.5
  done
}

installed() {
  /usr/libexec/PlistBuddy -c "Print :ProgramArguments:$1" "$PLIST" 2>/dev/null
}

wait_up() {
  for _ in $(seq 1 90); do
    curl -fs -m 2 "http://127.0.0.1:$PORT/v1/models" >/dev/null && return 0
    sleep 2
  done
  echo "It didn't answer within three minutes: see $LOG" >&2
  exit 1
}

status() {
  if ! launchctl print "gui/$(id -u)/$LABEL" >/dev/null 2>&1; then
    echo "Not installed."
    return 1
  fi
  local pid port model start end
  port=$(installed 6 || echo "$PORT")
  model=$(installed 2 || echo "$MODEL")
  pid=$(launchctl print "gui/$(id -u)/$LABEL" | awk '/pid =/ {print $3; exit}')
  echo "Running as process ${pid:-?} on port $port."
  [[ -n ${pid:-} ]] && { footprint -p "$pid" 2>/dev/null | grep -E 'phys_footprint' | sed 's/^ */  /' || true; }
  start=$(python3 -c 'import time; print(time.time())')
  curl -fs -m 60 "http://127.0.0.1:$port/v1/chat/completions" -H 'content-type: application/json' \
    -d "{\"model\": \"$model\", \"messages\": [{\"role\": \"user\", \"content\": \"Say hi.\"}], \"max_tokens\": 5}" \
    >/dev/null || { echo "  It didn't answer: see $LOG"; return 1; }
  end=$(python3 -c 'import time; print(time.time())')
  python3 -c "print(f'  A short answer took {$end - $start:.2f} s.')"
}

uninstall() {
  stop
  rm -f "$PLIST"
  # Only the Python environment install made: never a folder TARS_BRAIN_HOME happens to point at.
  if [[ -f $HOME_DIR/pyvenv.cfg && -x $HOME_DIR/bin/mlx_lm.server ]]; then rm -rf "$HOME_DIR"; fi
  echo "Removed. The model is still in ~/.cache/huggingface; delete it there to free the space."
}

case ${1:-} in
  install) install ;;
  status) status ;;
  uninstall) uninstall ;;
  *) echo "usage: $0 install | status | uninstall" >&2; exit 2 ;;
esac
