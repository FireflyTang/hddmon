# hddmon

[![CI](https://github.com/FireflyTang/hddmon/actions/workflows/ci.yml/badge.svg)](https://github.com/FireflyTang/hddmon/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

[中文](README.md) · **English**

A **disk temperature & health dashboard** for home NAS / servers, designed for a **small touchscreen** attached to the machine (e.g. a 1024×600 HDMI panel) — and equally usable from any browser on your LAN/VPN.

The backend uses **only the Python 3 standard library** (no dependencies); the frontend is a **single HTML file** (no build step, no framework). Three source files total.

![Dashboard](docs/dashboard.png)

*Live panel grouped by ZFS pool. Both pools here are resilvering, so the scrub button is automatically disabled. The disk on the left has 2096 reallocated sectors, but they've been stable — so it's annotated in muted text rather than raised as an alert.*

## Features

- **Temperature** via the kernel `drivetemp` (hwmon) interface — **no sudo per read, and it never spins up a sleeping disk**.
- **Health** from `smartctl` (attributes + self-test log) combined with `zpool status` → `ok` / `warn` / `crit`.
- **Grouped by pool**: ZFS pools are discovered dynamically; the UI is a two-level pool → disk layout, with unpooled disks in their own group.
- **Loud, glanceable alerts**: whole-card colour (green/amber/red), a looping Web Audio alarm (configurable interval), and a full-width red banner for a dropped disk or degraded pool.
- **Dropped-disk detection** with debounce, so a spun-down disk is never mistaken for a failure.
- **Per-disk detail page**: model, capacity, **serial**, firmware, by-id, plus the full SMART attribute table with unit conversions.
- **Trends**: 48h temperature chart and bad-sector history, with a crosshair tooltip.
- **Scrub** per pool: one-click start/stop, live progress, and "days since last scrub" with an overdue hint.
- **Built-in help page** spelling out exactly what is checked how often, what turns yellow, what turns red, how to clear an alert and how it re-triggers — thresholds are filled in from the live config so the page can't drift from behaviour.
- **Everything configurable in the browser**; **touch-friendly** sizing; auto-fullscreen with a "minimize" button so you can still use the desktop.

## Safety by design

This tool runs as root and touches your disks, so the constraints are explicit:

- **Read-only / non-destructive commands only**: `smartctl -i -H -A -l selftest -l scttempsts`, `smartctl -t short`, `zpool status/list/scrub`.
- **Never**: `smartctl -t long`, `badblocks`, any write or destructive `zpool` subcommand.
- Every external command is invoked as an **argument list (never a shell) with a timeout**; disk by-ids and pool names are **whitelist-validated**, so injection isn't possible.
- `scrub` is a read-only verification and is confirmed before it starts.
- Any collection failure or timeout degrades to "no data (grey)" rather than crashing; the service uses `Restart=always`.

> ⚠️ **Network exposure**: the default bind is `0.0.0.0`, so anyone on your network can open the panel, trigger a scrub, or change settings. If you don't need remote access set `host` to `127.0.0.1`, or restrict it with a firewall / bind only to a VPN address.

## Requirements

| | |
|---|---|
| OS | Linux with systemd (developed on Ubuntu 26.04) |
| Python | 3.8+ (standard library only) |
| `smartmontools` | provides `smartctl`; without it you get temperature but no health |
| `drivetemp` module | sudo-free disk temperatures; `install.sh` loads it |
| ZFS (optional) | `zpool` enables pool grouping, scrub and pool error detection |
| Browser (optional) | Firefox for the local screen; any browser for remote access |

## Install

```bash
git clone https://github.com/FireflyTang/hddmon.git
cd hddmon
sudo ./install.sh            # --no-kiosk to skip the desktop autostart
```

This loads and persists `drivetemp`, installs and enables the `hddmon` systemd service (running as root), and sets up autostart of the dashboard for the current desktop user.

Then open `http://<host-ip>:8765/`. **On first run it auto-discovers the machine's mechanical disks**; pick the ones you actually want in ⚙ Settings.

### Manual

```bash
sudo modprobe drivetemp && echo drivetemp | sudo tee /etc/modules-load.d/drivetemp.conf
sudo python3 server.py     # run in the foreground first
./kiosk.sh                 # open the panel on the local screen (creates its own Firefox profile)
```

Keep a kiosk screen awake (GNOME):

```bash
gsettings set org.gnome.desktop.session idle-delay 0
gsettings set org.gnome.desktop.screensaver idle-activation-enabled false
```

## Configuration

Stored in `config.json` (auto-created; see `config.example.json`). **Editing it in the web UI is recommended** — changes take effect immediately.

| Key | Default | Meaning |
|---|---|---|
| `host` / `port` | `0.0.0.0` / `8765` | Bind address and port |
| `poll_interval` | `5` | Frontend refresh interval (s) |
| `warn_c` / `crit_c` | `50` / `55` | Temperature warn (amber) / critical (red + sound), °C |
| `sound_enabled` | `true` | Sound on temperature critical |
| `health_alarm` | `true` | Sound on health critical |
| `alarm_interval_s` | `10` | While any critical persists, repeat the alarm this often |
| `alarm_beeps` | `3` | Beeps per round |
| `boot_selftest` | `true` | Run one SMART **short** self-test per disk at each boot (~1–2 min) |
| `scrub_reminder_days` | `35` | Suggest a scrub after this many days |
| `disks` | auto | Which disks to monitor, by stable by-id |

## Alert rules

Cadence: temperature every `poll_interval`s; **SMART every 30 minutes** (the only operation that touches a disk); `zpool` every 30s (5s during a scan); temperature history downsampled to 60s and kept for 48h.

**Red (crit) — immediate danger, unconditional, with sound**

- Temperature ≥ `crit_c`
- Current pending sectors (197) > 0, or offline uncorrectable (198) > 0
- The **most recent** SMART self-test ended in a read failure (only the latest is considered, so an old historical failure doesn't flag the disk forever)
- SMART overall FAILED, or any attribute's normalized value ≤ its vendor threshold
- The containing ZFS pool reports read/write/checksum errors, or is not ONLINE
- A monitored disk **disappears** (was present, now gone — requires two consecutive misses so a spun-down disk isn't mistaken for a failure)

**Amber (warn) — based on growth, not on being non-zero**

- A wear counter (reallocated 5 / reported uncorrectable 187 / CRC 199) **increased** relative to its baseline
- Last scrub older than `scrub_reminder_days` (hint only, no sound)
- A **non-zero but stable** reallocated count (say 2096 on an old disk that hasn't moved in months) is shown in muted text and **does not** turn the card amber — this avoids permanent-yellow alert fatigue

**Clearing / re-triggering**

- Temperature clears itself; pools clear when ONLINE and error-free
- Health: press **Acknowledge** on the card → baseline reset + muted (the colour stays, the sound stops)
- Dropped disk: **Remove** it from monitoring, or mute it
- After acknowledging, **any further growth** (e.g. pending 48 → 60) raises the alert again

> Note: a green SMART status does **not** mean a disk is healthy — a well-known industry finding is that a large share of drive failures show no prior SMART warning. Real whole-surface certainty comes from `zpool scrub`, which reads and verifies every block and **resumes across reboots**, making it practical even on machines that are rarely powered on.

## HTTP API

| Method | Path | Purpose |
|---|---|---|
| GET | `/` | Dashboard (first paint is server-injected, so there's no loading flash) |
| GET | `/api/temps` | Main payload: per-disk temperature/health/throughput + per-pool usage & scan state |
| GET | `/api/disks` | Enumerate the machine's mechanical disks |
| GET | `/api/history` | Temperature series (48h) + health trend series |
| GET/POST | `/api/config` | Read / write configuration |
| POST | `/api/ack` | `{id}` acknowledge a disk: reset baseline + mute |
| POST | `/api/scrub` | `{pool, action:"start"\|"stop"}` |

## Layout

```
server.py              backend: collector thread + HTTP API (stdlib only)
static/index.html      frontend: dashboard + settings/help/trends/detail (single file)
kiosk.sh               open the panel on the local screen
install.sh             one-shot installer
packaging/             systemd service & desktop autostart templates
config.example.json    example configuration
```

Runtime files are gitignored and **contain your disk serials — don't commit them**:
`config.json`, `state.json`, `temp_history.jsonl`, `smart_history.jsonl`.

## Development

The frontend is a single file with no build step — edit and refresh. Handy entry points:

- `?mock` — render sample data for styling
- `#help` / `#trend` / `#set` / `#info` — open a specific dialog directly (useful for screenshots)

```bash
firefox --headless --new-instance -profile ./ff-profile-shot \
        --window-size=1024,600 --screenshot ./shot.png 'http://127.0.0.1:8765/#help'
```

## License

MIT — see [LICENSE](LICENSE).
