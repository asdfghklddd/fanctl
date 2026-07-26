#!/bin/bash
# Double-click launcher: starts the fanctl server and opens the web dashboard.
cd "$(dirname "$0")" || exit 1

URL="http://127.0.0.1:8737"

if curl -s --max-time 1 "$URL/api/status" >/dev/null 2>&1; then
  echo "fanctl is already running, opening dashboard..."
  open "$URL"
  exit 0
fi

if [ ! -x ./smc_fan ]; then
  echo "First run: compiling the SMC helper..."
  make smc_fan || { echo "Build failed (Xcode Command Line Tools required)"; read -r; exit 1; }
fi

echo "════════════════════════════════════════════"
echo "  fanctl — fan control for Apple Silicon"
echo "  Admin password required (SMC writes need root)."
echo "  Closing this window restores automatic fan control."
echo "════════════════════════════════════════════"
sudo /usr/bin/python3 fan_server.py
