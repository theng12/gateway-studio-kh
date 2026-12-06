"""Automatic pairing for apps on this Mac.

`~/.kh/gateway-endpoint.json` (mode 0600, rewritten on every launch) carries the URL, a machine id
and a **pairing token**. That token can do exactly one thing: mint a worker token for a worker id
over loopback (`POST /admin/api/extension-workers/pair`). It is not the Gateway API key — it cannot
read providers, change settings, publish, or act as admin.

The switch **Allow local apps to pair automatically** (on by default) writes the file and mints the
token. Turning it off removes the file and revokes the token. The plaintext token lives only in that
0600 file; this module keeps its sha256 digest beside the switch, the way worker and guest tokens
are kept.
"""
from __future__ import annotations

import base64
import ipaddress
import json
import os
import re
import secrets
import socket
import subprocess
import threading
import time
import urllib.parse
import uuid
from pathlib import Path

from . import admin_session
from .config import APP_SUPPORT, bind_host, bind_port, get as config_get, write_secret

SCHEMA = 1
#: Distinct from the worker prefix (`ekw_`) and from any gateway key.
TOKEN_PREFIX = "gwp_"
#: Reusable, time-limited remote fleet join token (`gwe_...`).
FLEET_JOIN_PREFIX = "gwe_"
#: Reusable, time-limited Hub controller join token (`gwc_...`).
CONTROLLER_JOIN_PREFIX = "gwc_"
#: Default TTL for a join code (24 hours) and maximum allowed TTL (30 days).
DEFAULT_FLEET_JOIN_TTL_HOURS = 24.0
MAX_FLEET_JOIN_TTL_HOURS = 24.0 * 30.0
DEFAULT_CONTROLLER_JOIN_TTL_HOURS = 24.0
MAX_CONTROLLER_JOIN_TTL_HOURS = 24.0 * 30.0
#: Tailscale CGNAT range.
_TAILSCALE_V4 = ipaddress.ip_network("100.64.0.0/10")
#: A bind that still answers on 127.0.0.1 — the pairing endpoint is loopback-only.
_LOOPBACK_BINDS = {"127.0.0.1", "localhost", "::1", "0.0.0.0", "::"}

_lock = threading.Lock()


def endpoint_path() -> Path:
    """The file apps on this Mac read. Tests point `GATEWAY_ENDPOINT_FILE` at a temp path."""
    return Path(os.environ.get("GATEWAY_ENDPOINT_FILE")
                or (Path.home() / ".kh" / "gateway-endpoint.json"))


def state_path() -> Path:
    return APP_SUPPORT / "pairing.json"


def _state() -> dict:
    return admin_session._read(state_path())


def _save(state: dict) -> None:
    admin_session._write(state_path(), state)


def enabled() -> bool:
    """On by default: the file appears on the first launch after this feature ships."""
    return _state().get("enabled", True) is not False


def _url() -> str | None:
    """The URL a local app should call, or None when this gateway does not listen on loopback."""
    if bind_host() not in _LOOPBACK_BINDS:
        return None
    return f"http://127.0.0.1:{bind_port()}"


def _token(state: dict) -> dict | None:
    token = state.get("token")
    return token if isinstance(token, dict) and token.get("digest") else None


def _endpoint_token(state: dict) -> str | None:
    """The plaintext token already in the file, when its digest is the one this gateway recorded."""
    try:
        row = json.loads(endpoint_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    token = row.get("pairingToken") if isinstance(row, dict) else None
    recorded = _token(state)
    if not isinstance(token, str) or not token or not recorded:
        return None
    return token if secrets.compare_digest(admin_session._digest(token), recorded["digest"]) else None


def _write_endpoint(state: dict, token: str) -> None:
    url = _url()
    if url is None:
        raise RuntimeError("pairing needs a gateway that listens on loopback")
    write_secret(endpoint_path(), json.dumps({
        "url": url,
        "machineId": state["machineId"],
        "pairingToken": token,
        "schema": SCHEMA,
    }) + "\n")


def _remove_endpoint() -> None:
    try:
        endpoint_path().unlink()
    except FileNotFoundError:
        pass


def verify(authorization: str | None) -> bool:
    """Is this the live pairing token? Reads the state on every call, so a revoke is immediate."""
    recorded = _token(_state()) if enabled() else None
    if recorded is None:
        return False
    bearer = authorization or ""
    if not bearer.lower().startswith("bearer "):
        return False
    return secrets.compare_digest(admin_session._digest(bearer[7:].strip()), recorded["digest"])


def _apply(state: dict) -> None:
    """Write the file and keep the token while on; remove both while off.

    Reads the switch from `state` itself: `set_enabled` changes it in memory before this runs,
    and re-reading the file here would act on the previous value.
    """
    if state.get("enabled", True) is False:
        state.pop("token", None)
        _remove_endpoint()
        return
    if _url() is None:
        # No loopback listener: a file would name an address that cannot answer.
        state.pop("token", None)
        _remove_endpoint()
        return
    token = _endpoint_token(state)
    if token is None:
        token = TOKEN_PREFIX + secrets.token_urlsafe(32)
        state["token"] = {"digest": admin_session._digest(token), "createdAt": time.time()}
    _write_endpoint(state, token)


def sync_on_startup() -> dict:
    """Called once per gateway start: rewrite the endpoint file for this launch."""
    with _lock:
        state = _state()
        if not isinstance(state.get("machineId"), str) or not state["machineId"]:
            state["machineId"] = "gw-" + uuid.uuid4().hex[:12]
        _apply(state)
        _save(state)
    return status()


def set_enabled(value: bool) -> dict:
    with _lock:
        state = _state()
        state["enabled"] = bool(value)
        if not isinstance(state.get("machineId"), str) or not state["machineId"]:
            state["machineId"] = "gw-" + uuid.uuid4().hex[:12]
        _apply(state)
        _save(state)
    return status()


def status() -> dict:
    """What the Settings page may show — never the token itself."""
    state = _state()
    return {
        "enabled": enabled(),
        "endpoint_file": str(endpoint_path()),
        "url": _url(),
        "machine_id": state.get("machineId"),
        "token_live": bool(_token(state)) and enabled() and _url() is not None,
    }


def _candidate_ipv4s() -> list[str]:
    """Collect local IPv4 addresses quickly without blocking on external network calls."""
    found: list[str] = []
    try:
        proc = subprocess.run(
            ["ifconfig"],
            capture_output=True,
            text=True,
            timeout=0.5,
            check=False,
        )
        if proc.returncode == 0:
            found.extend(re.findall(r"\binet\s+(\d+\.\d+\.\d+\.\d+)\b", proc.stdout))
    except (OSError, subprocess.SubprocessError):
        pass
    if not found:
        try:
            for info in socket.getaddrinfo(socket.gethostname(), None, family=socket.AF_INET):
                found.append(info[4][0])
        except OSError:
            pass
    return found


def _detect_remote_host() -> str | None:
    """Prefer a Tailscale CGNAT IPv4 (`100.64.0.0/10`), then a private LAN IPv4."""
    tailscale_ip: str | None = None
    lan_ip: str | None = None
    for raw in _candidate_ipv4s():
        try:
            addr = ipaddress.ip_address(raw)
        except ValueError:
            continue
        if not isinstance(addr, ipaddress.IPv4Address) or addr.is_loopback or addr.is_link_local:
            continue
        if addr in _TAILSCALE_V4:
            if tailscale_ip is None:
                tailscale_ip = str(addr)
        elif addr.is_private and lan_ip is None:
            lan_ip = str(addr)
    return tailscale_ip or lan_ip


def _clean_join_url(url: str) -> str:
    text = str(url or "").strip().rstrip("/")
    parsed = urllib.parse.urlsplit(text)
    if parsed.scheme not in ("http", "https") or not parsed.netloc or not parsed.hostname:
        raise ValueError("Gateway URL must be a valid http:// or https:// URL")
    return text


def remote_url() -> str:
    """Best-effort reachable Gateway URL for remote Macs, falling back to loopback."""
    configured = str(config_get("GATEWAY_PUBLIC_URL", "") or "").strip()
    if configured:
        try:
            return _clean_join_url(configured)
        except ValueError:
            pass
    host = bind_host()
    port = bind_port()
    if host not in {"127.0.0.1", "localhost", "::1", "0.0.0.0", "::"}:
        formatted = f"[{host}]" if ":" in host and not host.startswith("[") else host
        return f"http://{formatted}:{port}"
    detected = _detect_remote_host()
    if detected:
        return f"http://{detected}:{port}"
    return f"http://127.0.0.1:{port}"


def encode_join_code(url: str, token: str) -> str:
    """Compact base64url-encoded JSON payload containing `url` and `token`."""
    payload = json.dumps({"url": url, "token": token}, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")


def _join_row(state: dict, state_key: str) -> dict | None:
    row = state.get(state_key)
    if not isinstance(row, dict) or not isinstance(row.get("digest"), str) or not row["digest"]:
        return None
    return row


def _mint_join(
    state_key: str,
    prefix: str,
    *,
    ttl_hours: float = DEFAULT_FLEET_JOIN_TTL_HOURS,
    max_ttl_hours: float = MAX_FLEET_JOIN_TTL_HOURS,
    url: str | None = None,
    now: float | None = None,
) -> dict:
    if isinstance(ttl_hours, bool) or not isinstance(ttl_hours, (int, float)):
        raise ValueError("ttl_hours must be a positive number")
    hours = float(ttl_hours)
    if hours <= 0 or hours > max_ttl_hours or not (hours < float("inf")):
        raise ValueError(f"ttl_hours must be between 0 and {int(max_ttl_hours)}")
    chosen_url = _clean_join_url(url) if url is not None and str(url).strip() else remote_url()
    ts = time.time() if now is None else float(now)
    expires_at = ts + hours * 3600.0
    token = prefix + secrets.token_urlsafe(32)
    with _lock:
        state = _state()
        state[state_key] = {
            "digest": admin_session._digest(token),
            "created_at": ts,
            "expires_at": expires_at,
            "uses": 0,
            "last_used_at": None,
            "url": chosen_url,
        }
        _save(state)
    return {
        "ok": True,
        "token": token,
        "expires_at": expires_at,
        "url": chosen_url,
        "join_code": encode_join_code(chosen_url, token),
    }


def _join_status(state_key: str, *, now: float | None = None) -> dict:
    ts = time.time() if now is None else float(now)
    row = _join_row(_state(), state_key)
    if row is None:
        return {
            "ok": True,
            "active": False,
            "expired": False,
            "created_at": None,
            "expires_at": None,
            "uses": 0,
            "last_used_at": None,
            "url": None,
            "suggested_url": remote_url(),
        }
    expires_at = row.get("expires_at")
    expired = bool(expires_at is None or ts >= float(expires_at))
    return {
        "ok": True,
        "active": not expired,
        "expired": expired,
        "created_at": row.get("created_at"),
        "expires_at": expires_at,
        "uses": int(row.get("uses") or 0),
        "last_used_at": row.get("last_used_at"),
        "url": row.get("url"),
        "suggested_url": remote_url(),
    }


def _revoke_join(state_key: str) -> bool:
    with _lock:
        state = _state()
        existed = _join_row(state, state_key) is not None
        if state_key in state:
            state.pop(state_key, None)
            _save(state)
        return existed


def _extract_join_token(authorization: str | None, prefix: str) -> str | None:
    bearer = (authorization or "").strip()
    if not bearer.lower().startswith("bearer "):
        return None
    token = bearer[7:].strip()
    return token if token.startswith(prefix) else None


def _verify_join(state_key: str, prefix: str, authorization: str | None, *, now: float | None = None) -> bool:
    token = _extract_join_token(authorization, prefix)
    if token is None:
        return False
    ts = time.time() if now is None else float(now)
    row = _join_row(_state(), state_key)
    if row is None:
        return False
    expires_at = row.get("expires_at")
    if expires_at is None or ts >= float(expires_at):
        return False
    return secrets.compare_digest(admin_session._digest(token), row["digest"])


def _record_join_use(state_key: str, prefix: str, authorization: str | None, *, now: float | None = None) -> bool:
    token = _extract_join_token(authorization, prefix)
    if token is None:
        return False
    ts = time.time() if now is None else float(now)
    with _lock:
        state = _state()
        row = _join_row(state, state_key)
        if row is None:
            return False
        expires_at = row.get("expires_at")
        if expires_at is None or ts >= float(expires_at):
            return False
        if not secrets.compare_digest(admin_session._digest(token), row["digest"]):
            return False
        row["uses"] = int(row.get("uses") or 0) + 1
        row["last_used_at"] = ts
        _save(state)
        return True


def mint_fleet_join(*, ttl_hours: float = DEFAULT_FLEET_JOIN_TTL_HOURS,
                    url: str | None = None, now: float | None = None) -> dict:
    """Mint a reusable time-limited Fleet Join Code (`gwe_...`), stored hashed in pairing state."""
    return _mint_join("fleetJoin", FLEET_JOIN_PREFIX, ttl_hours=ttl_hours, url=url, now=now)


def fleet_join_status(*, now: float | None = None) -> dict:
    """Current Fleet Join Code metadata (never the token or its digest)."""
    return _join_status("fleetJoin", now=now)


def revoke_fleet_join() -> bool:
    """Revoke any active Fleet Join Code immediately."""
    return _revoke_join("fleetJoin")


def verify_fleet_join(authorization: str | None, *, now: float | None = None) -> bool:
    """True when `authorization` carries a live, non-expired `gwe_...` fleet join token."""
    return _verify_join("fleetJoin", FLEET_JOIN_PREFIX, authorization, now=now)


def record_fleet_join_use(authorization: str | None, *, now: float | None = None) -> bool:
    """Verify the fleet join token and atomically increment its use count."""
    return _record_join_use("fleetJoin", FLEET_JOIN_PREFIX, authorization, now=now)


def mint_controller_join(*, ttl_hours: float = DEFAULT_CONTROLLER_JOIN_TTL_HOURS,
                         url: str | None = None, now: float | None = None) -> dict:
    """Mint a reusable time-limited Hub Controller Join Code (`gwc_...`), stored hashed in pairing state."""
    return _mint_join(
        "controllerJoin",
        CONTROLLER_JOIN_PREFIX,
        ttl_hours=ttl_hours,
        max_ttl_hours=MAX_CONTROLLER_JOIN_TTL_HOURS,
        url=url,
        now=now,
    )


def controller_join_status(*, now: float | None = None) -> dict:
    """Current Hub Controller Join Code metadata (never the token or its digest)."""
    return _join_status("controllerJoin", now=now)


def revoke_controller_join() -> bool:
    """Revoke any active Hub Controller Join Code immediately."""
    return _revoke_join("controllerJoin")


def verify_controller_join(authorization: str | None, *, now: float | None = None) -> bool:
    """True when `authorization` carries a live, non-expired `gwc_...` controller join token."""
    return _verify_join("controllerJoin", CONTROLLER_JOIN_PREFIX, authorization, now=now)


def record_controller_join_use(authorization: str | None, *, now: float | None = None) -> bool:
    """Verify the controller join token and atomically increment its use count."""
    return _record_join_use("controllerJoin", CONTROLLER_JOIN_PREFIX, authorization, now=now)
