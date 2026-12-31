#!/bin/bash
# Run the Thought Band server at login and keep it running (user LaunchAgent).
# Remove with: launchctl bootout gui/$(id -u)/com.thoughtband.server && rm ~/Library/LaunchAgents/com.thoughtband.server.plist
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
LABEL=com.thoughtband.server
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
DATA="${TB_DATA_DIR:-$HOME/ThoughtBand}"
mkdir -p "$HOME/Library/LaunchAgents" "$DATA/logs"
/usr/bin/python3 "$ROOT/server/tb.py" init >/dev/null 2>&1 || true
cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key><array>
    <string>/usr/bin/python3</string><string>$ROOT/server/tb.py</string><string>serve</string>
  </array>
  <key>EnvironmentVariables</key><dict><key>TB_DATA_DIR</key><string>$DATA</string></dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>10</integer>
  <key>StandardOutPath</key><string>$DATA/logs/launchd.out.log</string>
  <key>StandardErrorPath</key><string>$DATA/logs/launchd.err.log</string>
</dict></plist>
EOF
launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
# bootout returns before the old server has stopped, and bootstrap fails until it has
for _ in $(seq 30); do launchctl print "gui/$(id -u)/$LABEL" >/dev/null 2>&1 || break; sleep 1; done
launchctl bootstrap "gui/$(id -u)" "$PLIST"
sleep 3
curl -fsS "http://127.0.0.1:$(/usr/bin/python3 -c "import json;print(json.load(open('$DATA/config.json')).get('port',8787))")/health" && echo
