#!/usr/bin/env python3
"""Claude Usage Tracker Daemon (BLE) — macOS port of claude-usage-daemon.sh.

Polls Claude API rate-limit headers and writes a JSON payload to the
ESP32 "Claude Controller" peripheral over a custom GATT service. Uses
bleak (CoreBluetooth backend on macOS).
"""

import asyncio
import getpass
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx
from bleak import BleakClient, BleakScanner
from bleak.exc import BleakError

DEVICE_NAME = "Claude Controller"
SERVICE_UUID = "4c41555a-4465-7669-6365-000000000001"
RX_CHAR_UUID = "4c41555a-4465-7669-6365-000000000002"
REQ_CHAR_UUID = "4c41555a-4465-7669-6365-000000000004"

# Shared with daemon/hook.py — hook writes session-id timestamps here,
# we count entries less than ACTIVE_STALE_S old as currently responding.
# Keep in sync with hook.py STALE_AFTER_S: hook heartbeats keep live turns
# fresh, so this window only needs to cover the largest gap between events.
ACTIVE_PATH = Path("/tmp/clawdmeter-active.json")
ACTIVE_STALE_S = 300

POLL_INTERVAL = 60
TICK = 5
SCAN_TIMEOUT = 8.0

# macOS: token lives in Keychain (service "Claude Code-credentials").
# Linux: token lives in ~/.claude/.credentials.json.
KEYCHAIN_SERVICE = "Claude Code-credentials"
CREDENTIALS_PATH = Path.home() / ".claude" / ".credentials.json"
SAVED_ADDR_FILE = Path.home() / ".config" / "claude-usage-monitor" / "ble-address"

API_URL = "https://api.anthropic.com/v1/messages"
API_HEADERS_TEMPLATE = {
    "anthropic-version": "2023-06-01",
    "anthropic-beta": "oauth-2025-04-20",
    "Content-Type": "application/json",
    "User-Agent": "claude-code/2.1.5",
}
API_BODY = {
    "model": "claude-haiku-4-5-20251001",
    "max_tokens": 1,
    "messages": [{"role": "user", "content": "hi"}],
}

# OAuth token refresh. Claude Code's accessToken lives ~8h; once it expires
# every poll 401s. We mint a fresh one from the refreshToken via Claude Code's
# public OAuth client (client_id verified present in the claude CLI bundle).
# We refresh ONLY when the stored token is within EXPIRY_MARGIN_S of expiry —
# so when Claude Code is actively refreshing the file we just read its fresh
# token and never refresh ourselves, avoiding a refresh-token rotation race.
OAUTH_TOKEN_URL = "https://platform.claude.com/v1/oauth/token"
OAUTH_CLIENT_ID = "9d1c250a-e61b-44d9-88ed-5944d1962f5e"
EXPIRY_MARGIN_S = 120


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def _extract_access_token(blob: str) -> str | None:
    """Pull the accessToken out of a credentials blob.

    Claude Code stores credentials as a JSON object; the blob may also be
    nested ({"claudeAiOauth": {"accessToken": "..."}}). Fall back to a
    regex match so unexpected shapes still work, and finally treat the
    blob as a raw token if nothing else matches.
    """
    blob = blob.strip()
    if not blob:
        return None
    try:
        data = json.loads(blob)
    except json.JSONDecodeError:
        data = None
    if isinstance(data, dict):
        # direct: {"accessToken": "..."}
        if isinstance(data.get("accessToken"), str):
            return data["accessToken"]
        # nested: {"claudeAiOauth": {"accessToken": "..."}}
        for v in data.values():
            if isinstance(v, dict) and isinstance(v.get("accessToken"), str):
                return v["accessToken"]
    m = re.search(r'"accessToken"\s*:\s*"([^"]+)"', blob)
    if m:
        return m.group(1)
    # Raw token (no JSON wrapper) — must look plausible (sk-ant-... etc.)
    if re.fullmatch(r"[A-Za-z0-9_\-.~+/=]{20,}", blob):
        return blob
    return None


def _read_token_keychain() -> str | None:
    try:
        out = subprocess.run(
            [
                "security",
                "find-generic-password",
                "-s",
                KEYCHAIN_SERVICE,
                "-a",
                getpass.getuser(),
                "-w",
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except subprocess.CalledProcessError as e:
        log(f"Keychain read failed (rc={e.returncode}): {e.stderr.strip()}")
        return None
    except (FileNotFoundError, subprocess.TimeoutExpired) as e:
        log(f"Keychain access error: {e}")
        return None
    return _extract_access_token(out.stdout)


def _read_token_file() -> str | None:
    try:
        raw = CREDENTIALS_PATH.read_text()
    except OSError as e:
        log(f"Error reading credentials: {e}")
        return None
    return _extract_access_token(raw)


def count_active_sessions() -> int:
    """Number of Claude Code sessions currently mid-response.

    Reads the state file maintained by hook.py. Missing file = 0 (no hook
    has fired yet, or no Claude Code session ever ran). Malformed file = 0
    (don't crash the poll loop over a corrupt status file). Entries older
    than ACTIVE_STALE_S are ignored — a Stop hook can be lost (process kill,
    network glitch) and we don't want a stuck phantom count forever.
    """
    try:
        state = json.loads(ACTIVE_PATH.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return 0
    sessions = state.get("sessions", {})
    if not isinstance(sessions, dict):
        return 0
    now = time.time()
    return sum(
        1 for ts in sessions.values()
        if isinstance(ts, (int, float)) and now - ts < ACTIVE_STALE_S
    )


def read_token() -> str | None:
    # Claude Code refreshes ~/.claude/.credentials.json but not the macOS
    # Keychain entry, so the Keychain copy goes stale after the first refresh
    # cycle. Read the file first when present; fall back to the Keychain only
    # for older Claude Code installs that never wrote the file.
    if CREDENTIALS_PATH.exists():
        token = _read_token_file()
        if token:
            return token
    if sys.platform == "darwin":
        return _read_token_keychain()
    return None


def _write_credentials(full: dict) -> bool:
    """Atomically write the whole credentials dict back, preserving 0600 mode.

    We write the ENTIRE dict (mcpOAuth + any other top-level keys intact) and
    only ever mutate full['claudeAiOauth'][{accessToken,refreshToken,expiresAt}].
    """
    try:
        mode = CREDENTIALS_PATH.stat().st_mode & 0o777
    except OSError:
        mode = 0o600
    try:
        fd, tmp = tempfile.mkstemp(dir=str(CREDENTIALS_PATH.parent), prefix=".cred.")
        with os.fdopen(fd, "w") as f:
            json.dump(full, f, indent=2)
        os.chmod(tmp, mode)
        os.replace(tmp, CREDENTIALS_PATH)
        return True
    except OSError as e:
        log(f"Credential writeback failed: {e}")
        return False


def _refresh_access_token() -> str | None:
    """Mint a fresh accessToken from the stored refreshToken and persist it.

    Returns the new access token, or None on any failure — in which case the
    credentials file is left UNTOUCHED (a 429/5xx must never clobber good
    state; the only recovery from a half-write would be the backup).

    Rotation note: Anthropic rotates the refresh_token on each use, so we write
    the new one back immediately to keep credentials.json valid for Claude Code
    too. We only call this when the file token is actually stale (see
    get_valid_token), so in practice only one refresher is ever active at a time.
    """
    try:
        full = json.loads(CREDENTIALS_PATH.read_text())
        rt = full["claudeAiOauth"]["refreshToken"]
    except (OSError, json.JSONDecodeError, KeyError) as e:
        log(f"Cannot read refresh token: {e}")
        return None

    body = {"grant_type": "refresh_token", "refresh_token": rt,
            "client_id": OAUTH_CLIENT_ID}
    try:
        with httpx.Client(timeout=30.0) as http:
            resp = http.post(OAUTH_TOKEN_URL, json=body,
                             headers={"User-Agent": "claude-code/2.1.5"})
    except httpx.HTTPError as e:
        log(f"Token refresh request failed: {e}")
        return None
    if resp.status_code != 200:
        log(f"Token refresh HTTP {resp.status_code}: {resp.text[:150]}")
        return None

    data = resp.json()
    acc = data.get("access_token")
    new_rt = data.get("refresh_token")
    exp_in = data.get("expires_in")
    if not (acc and new_rt and exp_in):
        log(f"Token refresh: unexpected response keys {list(data.keys())}")
        return None

    o = full["claudeAiOauth"]
    o["accessToken"] = acc
    o["refreshToken"] = new_rt
    o["expiresAt"] = int(time.time() * 1000) + int(exp_in) * 1000
    if _write_credentials(full):
        log("OAuth token refreshed and persisted")
        return acc
    return None


def _token_expiry_ms() -> int | None:
    try:
        full = json.loads(CREDENTIALS_PATH.read_text())
        return int(full["claudeAiOauth"]["expiresAt"])
    except (OSError, json.JSONDecodeError, KeyError, ValueError, TypeError):
        return None


def get_valid_token(force_refresh: bool = False) -> str | None:
    """Return a usable access token, refreshing only when necessary.

    - Token still valid (> EXPIRY_MARGIN_S left) and not forced: use it. While
      Claude Code is active it keeps the file fresh and we never refresh.
    - Otherwise refresh via the OAuth endpoint and persist.
    - Refresh failed: fall back to read_token() (may be stale -> 401, which the
      caller backs off on rather than hammering).
    """
    if not force_refresh:
        exp = _token_expiry_ms()
        if exp is not None and exp > (time.time() + EXPIRY_MARGIN_S) * 1000:
            return read_token()
    refreshed = _refresh_access_token()
    if refreshed:
        return refreshed
    return read_token()


def load_cached_address() -> str | None:
    if not SAVED_ADDR_FILE.exists():
        return None
    addr = SAVED_ADDR_FILE.read_text().strip()
    # Accept both Linux MAC (AA:BB:CC:DD:EE:FF) and macOS CoreBluetooth UUID
    # (E621E1F8-C36C-495A-93FC-0C247A3E6E5F).
    if re.fullmatch(r"(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}", addr) or re.fullmatch(
        r"[0-9A-Fa-f]{8}-(?:[0-9A-Fa-f]{4}-){3}[0-9A-Fa-f]{12}", addr
    ):
        return addr
    log("Cached address malformed, discarding")
    SAVED_ADDR_FILE.unlink(missing_ok=True)
    return None


def save_address(addr: str) -> None:
    SAVED_ADDR_FILE.parent.mkdir(parents=True, exist_ok=True)
    SAVED_ADDR_FILE.write_text(addr)


async def scan_for_device() -> str | None:
    log(f"Scanning for '{DEVICE_NAME}' ({SCAN_TIMEOUT}s)...")
    devices = await BleakScanner.discover(timeout=SCAN_TIMEOUT)
    for d in devices:
        if d.name == DEVICE_NAME:
            log(f"Found: {d.address}")
            return d.address
    return None


async def poll_api(token: str) -> tuple[dict | None, int]:
    headers = dict(API_HEADERS_TEMPLATE)
    headers["Authorization"] = f"Bearer {token}"
    try:
        async with httpx.AsyncClient(timeout=20.0) as http:
            resp = await http.post(API_URL, headers=headers, json=API_BODY)
    except httpx.HTTPError as e:
        log(f"API call failed: {e}")
        return None, 0
    if resp.status_code >= 400:
        log(f"API HTTP {resp.status_code}: {resp.text[:200]}")
        return None, resp.status_code

    def hdr(name: str, default: str = "0") -> str:
        return resp.headers.get(name, default)

    now = time.time()

    def reset_minutes(reset_ts: str) -> int:
        try:
            r = float(reset_ts)
        except ValueError:
            return 0
        mins = (r - now) / 60.0
        return int(round(mins)) if mins > 0 else 0

    def pct(util: str) -> int:
        try:
            return int(round(float(util) * 100))
        except ValueError:
            return 0

    payload = {
        "s": pct(hdr("anthropic-ratelimit-unified-5h-utilization")),
        "sr": reset_minutes(hdr("anthropic-ratelimit-unified-5h-reset")),
        "w": pct(hdr("anthropic-ratelimit-unified-7d-utilization")),
        "wr": reset_minutes(hdr("anthropic-ratelimit-unified-7d-reset")),
        "st": hdr("anthropic-ratelimit-unified-5h-status", "unknown"),
        "a": count_active_sessions(),
        "ok": True,
    }
    return payload, 200


class Session:
    def __init__(self, client: BleakClient) -> None:
        self.client = client
        self.refresh_requested = asyncio.Event()

    def _on_refresh(self, _char, _data: bytearray) -> None:
        log("Refresh requested by device")
        self.refresh_requested.set()

    async def setup_refresh_subscription(self) -> None:
        try:
            await self.client.start_notify(REQ_CHAR_UUID, self._on_refresh)
        except (BleakError, ValueError) as e:
            log(f"Refresh subscription unavailable: {e}")

    async def write_payload(self, payload: dict) -> bool:
        data = json.dumps(payload, separators=(",", ":")).encode()
        log(f"Sending: {data.decode()}")
        try:
            await self.client.write_gatt_char(RX_CHAR_UUID, data, response=False)
            return True
        except BleakError as e:
            log(f"Write failed: {e}")
            return False


async def connect_and_run(address: str, stop_event: asyncio.Event) -> bool:
    """Connect to a known address and poll until disconnected or stopped.

    Returns True if the connection was used successfully (so the caller
    keeps the cached address), False if the connection failed and the
    cache should be invalidated.
    """
    log(f"Connecting to {address}...")
    client = BleakClient(address)
    try:
        await client.connect()
    except (BleakError, asyncio.TimeoutError) as e:
        log(f"Connection failed: {e}")
        return False

    if not client.is_connected:
        log("Connection failed (no error but not connected)")
        return False

    log("Connected")
    session = Session(client)
    await session.setup_refresh_subscription()

    last_poll = 0.0
    fail_count = 0
    used_successfully = False
    try:
        while client.is_connected and not stop_event.is_set():
            now = time.time()
            # Geometric backoff on consecutive failures: 60s → … → 30min cap,
            # reset to 60s on the first success. A stuck token (refresh endpoint
            # rate-limited) must NOT be polled every minute — steady pressure on
            # a failing auth path is exactly what tripped the abuse limit before.
            interval = min(POLL_INTERVAL * (2 ** min(fail_count, 5)), 1800)
            if session.refresh_requested.is_set() or (now - last_poll) >= interval:
                session.refresh_requested.clear()
                # Advance the clock on every ATTEMPT, not just success.
                last_poll = time.time()
                sent = False
                token = get_valid_token()
                if not token:
                    log("No token; skipping poll")
                else:
                    payload, status = await poll_api(token)
                    if status == 401:
                        log("401 — forcing token refresh")
                        new_token = get_valid_token(force_refresh=True)
                        if new_token and new_token != token:
                            payload, status = await poll_api(new_token)
                    if payload is not None and await session.write_payload(payload):
                        sent = True
                        used_successfully = True
                if sent:
                    fail_count = 0
                else:
                    fail_count += 1
                    nxt = min(POLL_INTERVAL * (2 ** min(fail_count, 5)), 1800)
                    log(f"poll failed (x{fail_count}); next attempt in ~{nxt}s")

            try:
                await asyncio.wait_for(session.refresh_requested.wait(), timeout=TICK)
            except asyncio.TimeoutError:
                pass
    finally:
        try:
            await client.disconnect()
        except BleakError:
            pass

    log("Device disconnected" if not stop_event.is_set() else "Stopping")
    return used_successfully


async def main() -> None:
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()

    def _stop(*_args: object) -> None:
        log("Daemon stopping")
        stop_event.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _stop)
        except NotImplementedError:
            signal.signal(sig, _stop)

    log("=== Claude Usage Tracker Daemon (BLE, macOS) ===")
    log(f"Poll interval: {POLL_INTERVAL}s")

    backoff = 1
    while not stop_event.is_set():
        address = load_cached_address()
        if not address:
            address = await scan_for_device()
            if address:
                save_address(address)
            else:
                log(f"Device not found, retrying in {backoff}s...")
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=backoff)
                except asyncio.TimeoutError:
                    pass
                backoff = min(backoff * 2, 60)
                continue

        ok = await connect_and_run(address, stop_event)
        if not ok:
            log("Invalidating cached address")
            SAVED_ADDR_FILE.unlink(missing_ok=True)
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=backoff)
            except asyncio.TimeoutError:
                pass
            backoff = min(backoff * 2, 60)
        else:
            backoff = 1


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        sys.exit(0)
