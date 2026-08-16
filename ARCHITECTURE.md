# Clawdmeter — Setup & Software Architecture

> This documents **this machine's** Clawdmeter deployment, including the local
> customizations (active-session counter, daemon OAuth self-refresh) layered on
> top of upstream [HermannBjorgvin/Clawdmeter](https://github.com/HermannBjorgvin/Clawdmeter).
> Sections marked **★ LOCAL** are additions not in upstream.

## 1 · Physical setup

```
┌─────────────────────────────────── MAC (host) ─────────────────────────────────┐
│                                                                                 │
│   Claude Code (CLI)          claude_usage_daemon.py         ~/.claude/           │
│   ├─ hooks ──┐               (LaunchAgent, runs as user)    .credentials.json    │
│              │                      │      ▲                  (OAuth tokens)     │
│              ▼                      │      │                                     │
│   /tmp/clawdmeter-active.json ──────┘      └── reads / refreshes ───────────────│
│                                                                                 │
└────────────┬──────────────────────────────────┬───────────────────────────────┘
       USB-C │ (power + serial console)     BLE  │ (GATT data + HID keyboard)
             │                                   │
             ▼                                   ▼
┌─────────────────────────────────────────────────────────────────────────────┐
│       Waveshare ESP32-S3-Touch-AMOLED-2.16   (serial / BLE id AA:BB:CC:DD:EE:FF)│
│  ┌──────────────┬───────────────┬──────────────┬────────────────────────┐    │
│  │ CO5300 AMOLED│ CST9220 touch │ AXP2101 PMU  │ QMI8658 IMU │ 3 buttons │    │
│  │ 480×480 QSPI │ I²C 0x5A      │ I²C 0x34      │ I²C 0x6B    │ L/PWR/R   │    │
│  └──────────────┴───────────────┴──────────────┴────────────────────────┘    │
└───────────────────────────────────────────────────────────────────────────────┘
```

- **USB-C** carries power + a serial console (used only for flashing and the
  `screenshot` framebuffer dump). ESP32-S3 native USB-CDC re-enumerates on every
  reset, so the `/dev/cu.usbmodem*` port **number is topology-derived and not
  stable** — the stable identity is the serial/BLE MAC `AA:BB:CC:DD:EE:FF`.
- **BLE** carries two services at once: a custom GATT data service *and* a
  standard HID keyboard.

## 2 · Three data planes

```
PLANE A — telemetry (pull):  Anthropic ──response headers──▶ daemon ──JSON──▶ display
PLANE B — activity (push):   Claude Code hook ──▶ state file ──▶ daemon ──▶ display   ★ LOCAL
PLANE C — control (HID):     physical button ──▶ BLE HID ──▶ Mac keystroke
```

### Plane A — usage telemetry

```
api.anthropic.com/v1/messages  ◀── POST {claude-haiku-4-5, max_tokens:1, "hi"}
        │                           Authorization: Bearer <oauth access token>
        └─▶ response HEADERS:  anthropic-ratelimit-unified-5h-utilization → s  (session %)
                               anthropic-ratelimit-unified-5h-reset       → sr (minutes)
                               anthropic-ratelimit-unified-7d-utilization → w  (weekly %)
                               anthropic-ratelimit-unified-7d-reset       → wr (minutes)
                               anthropic-ratelimit-unified-5h-status      → st
                      │
                      ▼  BLE write_gatt_char(RX)
        {"s":..,"sr":..,"w":..,"wr":..,"st":..,"a":..,"ok":true}
                      │
                      ▼
        firmware parse_json() → UsageData → ui_update() → LVGL bars
```

Usage data lives in **HTTP response headers**, not the body — one ~free
1-token Haiku call returns the full rate-limit picture. The daemon keeps **no
local accounting**; Anthropic is the single source of truth.

### Plane B — active-session counter ★ LOCAL

```
Claude Code event ──▶ hook.py ──▶ /tmp/clawdmeter-active.json ──▶ daemon ──▶ payload "a"
  REFRESH (heartbeat):                        count entries        bottom line of
    UserPromptSubmit/PreToolUse/PostToolUse   younger than 300 s   Usage screen:
      → stamp {session_id: now}                                    "✻ N active" / "idle"
  RETIRE: Stop / SessionEnd → remove session_id
```

- **Heartbeat model:** "active" is a *liveness probe*, not a single-Stop assumption.
  Every tool event refreshes the timestamp, so long tool-heavy turns stay counted;
  if a session crashes (Stop lost), heartbeats stop and it ages out in ≤ `STALE_AFTER_S`.
- `hook.py` writes the state file atomically (temp + `os.replace`); event policy
  (`REFRESH_EVENTS` / `RETIRE_EVENTS`) is the single editable knob for "what is active".
- `daemon.count_active_sessions()` counts entries younger than `ACTIVE_STALE_S`
  (300 s, kept in sync with hook's `STALE_AFTER_S`).
- `Notification` is deliberately **not** a heartbeat — a session blocked waiting on
  the user isn't "brewing", so it ages out. Add it to `REFRESH_EVENTS` to change that.
- Firmware `ui.cpp::s_active`: `-1` = no data (blank), `0` = idle, `>0` = spinner + count.

### Plane C — HID keyboard

```
Left button  (GPIO 0)      → hold → BLE HID "Space"        (Claude Code voice PTT)
Right button (GPIO 18)     → press → BLE HID "Shift+Tab"   (mode toggle)
PWR button   (AXP2101 PKEY)→ cycle screens / splash anims
```

Keystrokes are triggered **only by physical buttons** — there is no BLE→keystroke
path, so a rogue BLE peer cannot inject keys into the Mac.

## 3 · Software component map

```
HOST                                              FIRMWARE (firmware/src/)
──────────────────────────────────────────       ────────────────────────────────────
daemon/claude_usage_daemon.py                     main.cpp     loop, parse_json, serial cmd
  get_valid_token()              ★ LOCAL          ble.cpp      NimBLE: HID + custom GATT
  _refresh_access_token()        ★ LOCAL          ui.cpp       LVGL 3 screens, s_active ★
  count_active_sessions()        ★ LOCAL          idle.cpp     sleep/wake (VBUS-aware)
  poll_api() → (payload, status)                  data.h       UsageData{…, active ★}
  connect_and_run()  geometric backoff ★          ┌─ hal/ ─────────────────────────────┐
                                                  │ display / touch / input / power/imu│
daemon/hook.py                   ★ LOCAL          └─ boards/waveshare_amoled_216/ ──────┘
~/.claude/settings.json: 3 hooks ★ LOCAL              board drivers + caps
```

GATT service `4c41555a-…0001`: RX `…0002` (daemon writes JSON), TX `…0003`
(firmware ACK notify), REQ `…0004` (firmware asks daemon to refresh on connect).

## 4 · Token lifecycle ★ LOCAL

Claude Code's OAuth access token lives ~8 h. Upstream only *reads* it; if it
expired, every poll 401'd forever. The local daemon self-refreshes:

```
poll needs token ──▶ get_valid_token():
    expiresAt > now + 120 s ?
      yes → use it          (Claude Code keeps the file fresh → we never refresh → no race)
      no  → _refresh_access_token():
              POST refresh_token grant to platform.claude.com/v1/oauth/token
                ├ 200    → atomic writeback (0600, preserve mcpOAuth + scopes), use new token
                └ 429/err→ DO NOTHING (leave creds intact), back off
on 401 despite valid-looking token → force one refresh, retry once
```

**Backoff:** `connect_and_run` advances the poll clock on every *attempt* (not
just success) and backs off geometrically `60s → 120 → … → 1800s` on consecutive
failures, resetting to 60 s on success. This is the guard against the failure
cascade below.

### Failure cascade that this fixes (postmortem 2026-05-28)

```
expired token → 401 → [old bug: last_poll only advanced on success] → 5 s hammer
   → 10 k requests/hours → Anthropic abuse rate-limit (429 on refresh endpoint)
   → refresh blocked → device stuck on "---%"
```

Broken at three points: self-refresh removes the expiry; force-refresh-on-401
self-heals; geometric backoff makes a failing auth path incapable of storming.

## 5 · Operations

```bash
# Build + flash (board env required; port auto-detected)
./flash-mac.sh waveshare_amoled_216 /dev/cu.usbmodemXXXX

# Daemon control
launchctl load -w  ~/Library/LaunchAgents/com.user.claude-usage-daemon.plist   # start
launchctl unload   ~/Library/LaunchAgents/com.user.claude-usage-daemon.plist   # stop
tail -F ~/Library/Logs/claude-usage-daemon.out.log                             # logs

# Screenshot the live framebuffer (renders LVGL → PNG; blind to physical backlight)
./screenshot.sh out.png /dev/cu.usbmodemXXXX
```

**Security notes** (see audit): BLE GATT chars lack `WRITE_ENC` (a nearby peer
can spoof the *display*, not read the token); hook paths in `settings.json` point
at the repo (repo write = RCE — consider relocating hooks to `~/.claude/hooks/`).
The OAuth token never traverses BLE and is never logged.
