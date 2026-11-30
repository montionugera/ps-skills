#!/bin/sh
# Install the nightly vault-distill job (23:40) as a launchd agent; crontab writes hang on a macOS permission prompt.
# Safe to re-run. Remove: launchctl bootout gui/$(id -u)/local.vault-distill; rm ~/Library/LaunchAgents/local.vault-distill.plist
set -eu

BIN_DIR="${BIN_HOME:-$HOME/.local/bin}"
CLAUDE_DIR="${CLAUDE_HOME:-$HOME/.claude}"
LOG_DIR="$CLAUDE_DIR/logs"
LAUNCH_AGENTS_DIR="$HOME/Library/LaunchAgents"
PLIST="$LAUNCH_AGENTS_DIR/local.vault-distill.plist"
DOMAIN="gui/$(id -u)"
LABEL="local.vault-distill"

mkdir -p "$LOG_DIR" "$LAUNCH_AGENTS_DIR"

TMP_PLIST="$(mktemp "$LAUNCH_AGENTS_DIR/.local.vault-distill.plist.XXXXXX")"
BACKUP_PLIST=""
cleanup() {
  if [ -n "$TMP_PLIST" ]; then
    rm -f "$TMP_PLIST"
  fi
  if [ -n "$BACKUP_PLIST" ]; then
    rm -f "$BACKUP_PLIST"
  fi
}
trap cleanup EXIT INT TERM

if command -v python3 >/dev/null 2>&1; then
  python3 - "$TMP_PLIST" "$BIN_DIR" "$LOG_DIR" <<'PY'
import os, plistlib, sys

out_path, bin_dir, log_dir = sys.argv[1], sys.argv[2], sys.argv[3]
log_file = os.path.join(log_dir, "vault-distill.log")
data = {
    "Label": "local.vault-distill",
    "ProgramArguments": [os.path.join(bin_dir, "vault-distill")],
    "EnvironmentVariables": {
        "PATH": f"{bin_dir}:/opt/homebrew/bin:/usr/bin:/bin",
        "VAULT_DISTILL_SKIP_REPOS": "",
    },
    "StartCalendarInterval": {"Hour": 23, "Minute": 40},
    "StandardOutPath": log_file,
    "StandardErrorPath": log_file,
}
with open(out_path, "wb") as f:
    plistlib.dump(data, f, fmt=plistlib.FMT_XML, sort_keys=False)
PY
else
  xml_escape() {
    printf '%s' "$1" | sed 's/&/\&amp;/g; s/</\&lt;/g; s/>/\&gt;/g'
  }
  ESC_BIN="$(xml_escape "$BIN_DIR")"
  ESC_LOG="$(xml_escape "$LOG_DIR")"
  cat > "$TMP_PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>local.vault-distill</string>
  <key>ProgramArguments</key><array><string>${ESC_BIN}/vault-distill</string></array>
  <key>EnvironmentVariables</key><dict>
    <key>PATH</key><string>${ESC_BIN}:/opt/homebrew/bin:/usr/bin:/bin</string>
    <key>VAULT_DISTILL_SKIP_REPOS</key><string></string>
  </dict>
  <key>StartCalendarInterval</key><dict><key>Hour</key><integer>23</integer><key>Minute</key><integer>40</integer></dict>
  <key>StandardOutPath</key><string>${ESC_LOG}/vault-distill.log</string>
  <key>StandardErrorPath</key><string>${ESC_LOG}/vault-distill.log</string>
</dict></plist>
EOF
fi

if ! plutil -lint "$TMP_PLIST"; then
  echo "install-schedule.sh: generated plist failed plutil -lint; keeping existing $PLIST" >&2
  exit 1
fi

if [ -f "$PLIST" ] && plutil -lint "$PLIST" >/dev/null 2>&1; then
  BACKUP_PLIST="$(mktemp "$LAUNCH_AGENTS_DIR/.local.vault-distill.plist.bak.XXXXXX")"
  cp -p "$PLIST" "$BACKUP_PLIST"
fi

mv -f "$TMP_PLIST" "$PLIST"
TMP_PLIST=""

launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
if ! launchctl bootstrap "$DOMAIN" "$PLIST"; then
  echo "install-schedule.sh: launchctl bootstrap failed for $PLIST" >&2
  if [ -n "$BACKUP_PLIST" ] && [ -f "$BACKUP_PLIST" ]; then
    mv -f "$BACKUP_PLIST" "$PLIST"
    BACKUP_PLIST=""
    if launchctl bootstrap "$DOMAIN" "$PLIST" >/dev/null 2>&1; then
      echo "install-schedule.sh: restored and re-bootstrapped previous $PLIST" >&2
    else
      echo "install-schedule.sh: restored previous $PLIST, but re-bootstrap failed" >&2
    fi
  fi
  exit 1
fi

launchctl print "$DOMAIN/$LABEL" | grep -E 'state|Hour|Minute' | head -4 || true
