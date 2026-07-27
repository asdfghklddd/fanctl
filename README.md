# fanctl

[![CI](https://github.com/asdfghklddd/fanctl/actions/workflows/ci.yml/badge.svg)](https://github.com/asdfghklddd/fanctl/actions/workflows/ci.yml)

**Take back control of your Mac's fan.** A zero-dependency fan controller for Apple Silicon Macs with a local web dashboard, custom fan curves in real RPM, and performance monitoring (CPU power, cluster frequencies, thermal-pressure/throttling state).

[中文文档 / Chinese README](README.zh-CN.md)

macOS keeps Apple Silicon fans near minimum RPM until the die is nearly at its thermal limit, silently trading sustained performance for silence. On an M4 Mac mini the CPU cluster can sit at 80 °C+ with the fan still idling at 1000 rpm — and thermal pressure quietly clamps your clocks. fanctl lets you decide when the fan spins up, and how hard.

## Features

- **Web dashboard** at `http://127.0.0.1:8737` (localhost only) — live temperature, fan RPM, CPU power (W), P/E-cluster frequencies, and thermal-pressure (throttling) indicator
- **Fan curves in real RPM** — four presets (performance / aggressive / balanced / quiet) plus a visual custom-curve editor (2–8 points, temperature → RPM)
- **Base RPM floor** — keep the fan at e.g. 1800 rpm even when cool, so heat never accumulates ("I don't care about quiet, I care about performance")
- **Stress test button** — 60 s all-core load to validate your curve, with live charts
- **Overheat notifications**, **CSV export**, **all-sensor panel**, **boot autostart** (LaunchDaemon), **config persistence**
- **Bilingual UI** — English / 中文, auto-detected with a manual toggle
- **Persistent history** — samples survive restarts (CSV on disk with size rotation)
- **Engineered for stability** — sensor-key caching (~2 ms polls instead of ~190 ms full SMC enumeration), EMA temperature smoothing so transient spikes don't kick the fan, hysteresis + RPM deadband against oscillation, Host-header validation against DNS-rebinding attacks on the local API
- **Fail-safe by design** — see [Safety](#safety)

## Requirements

- Apple Silicon Mac (developed and tested on M4 Mac mini; M1–M3 should work — the SMC fan keys `F0Md`/`F0Tg` and `flt` type are common across Apple Silicon)
- Xcode Command Line Tools (`xcode-select --install`) — for the one-time compile of the 300-line C helper
- Python 3 (ships with macOS / CLT), no packages needed

Intel Macs are not supported (they use a different SMC write scheme).

## Quick start

```bash
git clone https://github.com/asdfghklddd/fanctl.git
cd fanctl
make                # builds the smc_fan helper
sudo python3 fan_server.py   # or just double-click fanctl.command in Finder
```

Your browser opens the dashboard. Root is required because SMC writes are privileged; reads (temperatures, RPM) work unprivileged.

Prefer a terminal-only workflow? `sudo ./fan_curve.sh aggressive` runs the same curve logic without the web UI.

## How it works

```
index.html  ──HTTP──▶  fan_server.py  ──subprocess──▶  smc_fan (C, setuid-free)
(dashboard)            control loop:                    IOKit AppleSMC user client:
                       curve interpolation,             F0Ac/F0Mn/F0Mx (read RPM)
                       hysteresis + deadband,           F0Md=1, F0Tg=<rpm> (force)
                       powermetrics sampling            Tp*/Tg*/Tc* (temp sensors)
```

- `smc_fan.c` talks to the `AppleSMC` IOKit service directly: it enumerates all SMC keys, reads every `T[pgc]*` float sensor (so it adapts to any chip generation's sensor naming), and writes the per-fan mode/target keys. Targets are always clamped to the hardware-reported `F0Mn`–`F0Mx` range — a bad value can never stop or over-rev the fan.
- `fan_server.py` (stdlib only) runs the control loop every 4 s: piecewise-linear interpolation over your curve, 3 °C release hysteresis and a 120 rpm deadband to prevent oscillation, `powermetrics` sampling every 10 s for power/frequency/thermal-pressure.
- The dashboard is a single static HTML file, polled JSON over localhost, light/dark theme.

## Safety

Fan control is the *safe* direction of intervention — this tool can only make your Mac run cooler than stock, but the fail-safes are still built in:

1. Targets are clamped to the hardware min/max fan range in the C helper itself.
2. Every exit path (Ctrl+C, SIGTERM, SIGHUP from closing the terminal window, the dashboard Quit button, even an unhandled crash via `atexit`) restores automatic fan control.
3. If the process is `kill -9`-ed, the fan stays at the last (cooler-than-stock) speed; SMC resets to automatic on reboot.
4. The HTTP server binds `127.0.0.1` only.

## HTTP API

All POST endpoints accept a JSON object and require `Content-Type: application/json`.

| Endpoint | Method | Body / Notes |
|---|---|---|
| `/api/status` | GET | full state + last 300 samples |
| `/api/mode` | POST | `{"mode": "performance\|aggressive\|balanced\|quiet\|custom\|manual\|auto", "rpm": 3000}` |
| `/api/curve` | POST | `{"curve": [[45,1800],[60,3000],[75,4900]]}` (temp °C → rpm, 0 = don't force) |
| `/api/base` | POST | `{"rpm": 1800}` base RPM floor, 0 = off |
| `/api/stress` | POST | `{"action": "start", "seconds": 60}` / `{"action": "stop"}` |
| `/api/notify` | POST | `{"temp": 95, "enabled": true}` |
| `/api/autostart` | POST | `{"enable": true}` installs a LaunchDaemon (takes effect next boot) |
| `/api/sensors` | GET | all temperature sensors |
| `/api/export` | GET | CSV of full history (~3 h) |
| `/api/quit` | POST | `{}` — restore auto control and exit |

## Uninstall

```bash
# if you enabled autostart:
sudo launchctl bootout system/com.fanctl.daemon 2>/dev/null
sudo rm -f /Library/LaunchDaemons/com.fanctl.daemon.plist
# restore automatic fan control (also happens on any exit):
sudo ./smc_fan auto
# then delete the folder
```

## Troubleshooting

- **Power/frequency tiles stuck on "sampling…"** — your chip's `powermetrics` output format may differ; the first raw sample is saved to `/tmp/fanctl_powermetrics_sample.txt`, open an issue with that file attached.
- **"write failed … needs sudo?"** — the server must run as root to change fan speed.
- **Port 8737 in use** — `sudo python3 fan_server.py --port 8888`.

## Disclaimer

This software writes to the System Management Controller. It is designed to only ever *increase* cooling relative to stock behavior and clamps every write to hardware-reported limits, but you use it at your own risk. MIT licensed — see [LICENSE](LICENSE).
