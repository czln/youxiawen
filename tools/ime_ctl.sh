#!/usr/bin/env zsh
set -euo pipefail

LABEL="local.inputmethod.BlueRows.ai"
REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
if [[ -n "${PYTHON_BIN:-}" ]]; then
  :
elif [[ -x "/opt/homebrew/bin/python3" ]]; then
  PYTHON_BIN="/opt/homebrew/bin/python3"
else
  PYTHON_BIN="$(command -v python3)"
fi
DAEMON_SCRIPT="$REPO_ROOT/tools/ai_daemon.py"
MODEL_PATH="${MODEL_PATH:-$REPO_ROOT/models/Qwen3-1.7B-Base.Q4_K_M.gguf}"
APP_SUPPORT="$HOME/Library/Application Support/BlueRowsIME"
LOG_FILE="$APP_SUPPORT/ai_daemon.log"
LLAMA_LOG="$APP_SUPPORT/llama_server.log"
PLIST_DIR="$HOME/Library/LaunchAgents"
PLIST_PATH="$PLIST_DIR/$LABEL.plist"
GUI_DOMAIN="gui/$(id -u)"
HEALTH_URL="http://127.0.0.1:18181/health"

write_plist() {
  umask 077
  mkdir -p "$PLIST_DIR" "$APP_SUPPORT"
  chmod 700 "$APP_SUPPORT" 2>/dev/null || true
  for lf in "$LOG_FILE" "$LLAMA_LOG"; do
    if [[ ! -f "$lf" ]]; then
      : > "$lf"
    fi
    chmod 600 "$lf" 2>/dev/null || true
  done
  cat > "$PLIST_PATH" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>$LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>$PYTHON_BIN</string>
    <string>$DAEMON_SCRIPT</string>
    <string>--host</string>
    <string>127.0.0.1</string>
    <string>--port</string>
    <string>18181</string>
    <string>--llama-port</string>
    <string>18180</string>
    <string>--model</string>
    <string>$MODEL_PATH</string>
    <string>--llama-log</string>
    <string>$LLAMA_LOG</string>
  </array>
  <key>WorkingDirectory</key>
  <string>$REPO_ROOT</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key>
    <string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
    <key>PYTHONUNBUFFERED</key>
    <string>1</string>
  </dict>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <dict>
    <key>SuccessfulExit</key>
    <false/>
  </dict>
  <key>StandardOutPath</key>
  <string>$LOG_FILE</string>
  <key>StandardErrorPath</key>
  <string>$LOG_FILE</string>
</dict>
</plist>
EOF
}

is_loaded() {
  launchctl print "$GUI_DOMAIN/$LABEL" >/dev/null 2>&1
}

wait_ready() {
  local max_tries="${1:-120}"
  local i=0
  while (( i < max_tries )); do
    local resp=""
    if resp="$(curl -sf --max-time 1 "$HEALTH_URL" 2>/dev/null)"; then
      if print -r -- "$resp" | "$PYTHON_BIN" -c 'import json,sys; sys.exit(0 if json.load(sys.stdin).get("ready") else 1)' 2>/dev/null; then
        print -r -- "$resp"
        return 0
      fi
    fi
    sleep 0.5
    (( i += 1 ))
  done
  return 1
}

cmd_start() {
  write_plist
  if is_loaded; then
    launchctl kickstart -k "$GUI_DOMAIN/$LABEL" >/dev/null 2>&1 || true
  else
    local i=0
    while (( i < 6 )); do
      if launchctl bootstrap "$GUI_DOMAIN" "$PLIST_PATH" 2>/dev/null; then
        break
      fi
      sleep 0.5
      (( i += 1 ))
    done
  fi
  echo "[ime_ctl] started LaunchAgent $LABEL, waiting for $HEALTH_URL ..."
  if wait_ready 120; then
    echo "[ime_ctl] ready."
  else
    echo "[ime_ctl] warning: daemon not ready yet; inspect logs with: $0 logs" >&2
    return 1
  fi
}

cmd_stop() {
  if is_loaded; then
    launchctl bootout "$GUI_DOMAIN/$LABEL" >/dev/null 2>&1 || true
  fi
  # Give launchd + llama-server time to finish tearing down.
  local i=0
  while (( i < 20 )); do
    if ! is_loaded && ! lsof -nP -iTCP:18180 -iTCP:18181 -sTCP:LISTEN >/dev/null 2>&1; then
      break
    fi
    sleep 0.25
    (( i += 1 ))
  done
  echo "[ime_ctl] stopped $LABEL."
}

cmd_restart() {
  write_plist
  if is_loaded; then
    launchctl kickstart -k "$GUI_DOMAIN/$LABEL" >/dev/null 2>&1 || true
    echo "[ime_ctl] restarted LaunchAgent $LABEL, waiting for $HEALTH_URL ..."
    if wait_ready 120; then
      echo "[ime_ctl] ready."
    else
      echo "[ime_ctl] warning: daemon not ready yet; inspect logs with: $0 logs" >&2
      return 1
    fi
    return 0
  fi
  cmd_start
}

cmd_status() {
  local loaded="no"
  if is_loaded; then
    loaded="yes"
  fi
  echo "launch_agent: $LABEL (loaded=$loaded)"
  echo "plist: $PLIST_PATH"
  echo "log: $LOG_FILE"
  local resp
  if resp="$(curl -sf --max-time 2 "$HEALTH_URL" 2>/dev/null)"; then
    echo "health: $resp"
  else
    echo "health: unreachable"
    return 1
  fi
}

cmd_logs() {
  umask 077
  touch "$LOG_FILE"
  chmod 600 "$LOG_FILE" 2>/dev/null || true
  if [[ "${1:-}" == "-f" ]]; then
    tail -n 60 -f "$LOG_FILE"
  else
    tail -n 60 "$LOG_FILE"
  fi
}

case "${1:-status}" in
  start) cmd_start ;;
  stop) cmd_stop ;;
  restart) cmd_restart ;;
  status) cmd_status ;;
  logs) shift; cmd_logs "${@:-}" ;;
  *)
    echo "Usage: $0 {start|stop|restart|status|logs [-f]}" >&2
    exit 2
    ;;
esac
