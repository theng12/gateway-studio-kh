"""Push webhook alerts for browser-extension worker and Studio Hub fleet transitions.

Supports Discord webhooks (`discord.com/api/webhooks/...`), Telegram Bot `sendMessage` URLs
(`api.telegram.org/bot.../sendMessage?chat_id=...`), and generic JSON webhooks. All transition
deliveries are deduplicated per `(event_type, subject)` within `cooldown_sec` and dispatched on a
background daemon thread so HTTP request handlers never block.

Hub transition events:
- `hub_controller_offline`
- `hub_controller_recovered`
- `hub_node_offline`
- `hub_studio_stuck`
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

log = logging.getLogger("gateway.fleet_alerts")

DEFAULT_COOLDOWN_SEC = 1800
MAX_COOLDOWN_SEC = 86400
REQUEST_TIMEOUT_SEC = 5.0

_DISCORD_HOSTS = frozenset({
    "discord.com",
    "discordapp.com",
    "ptb.discord.com",
    "canary.discord.com",
})
_TELEGRAM_SEND_PATH_RE = re.compile(r"^(/bot[^/]+/sendMessage)(?:/([^/?#]+))?/?$")

_lock = threading.Lock()
_last_sent: dict[tuple[str, str], float] = {}


def reset_for_tests() -> None:
    """Clear in-memory deduplication state between unit tests."""
    with _lock:
        _last_sent.clear()


def _parse_url(webhook_url: str) -> urllib.parse.SplitResult:
    text = str(webhook_url or "").strip()
    if not text:
        raise ValueError("Webhook URL is empty")
    if len(text) > 2048 or any(ch.isspace() for ch in text):
        raise ValueError("Webhook URL must be a single URL up to 2048 characters")
    parsed = urllib.parse.urlsplit(text)
    if parsed.scheme not in ("http", "https") or not parsed.netloc or not parsed.hostname:
        raise ValueError("Webhook URL must start with http:// or https://")
    return parsed


def is_discord_webhook(webhook_url: str) -> bool:
    parsed = _parse_url(webhook_url)
    host = (parsed.hostname or "").lower()
    return host in _DISCORD_HOSTS and "/api/webhooks/" in parsed.path


def parse_telegram_webhook(webhook_url: str) -> tuple[str, str] | None:
    """Return `(post_url, chat_id)` for a Telegram `sendMessage` webhook URL, else `None`."""
    parsed = _parse_url(webhook_url)
    if (parsed.hostname or "").lower() != "api.telegram.org":
        return None
    match = _TELEGRAM_SEND_PATH_RE.match(parsed.path)
    if not match:
        return None
    clean_path, path_chat_id = match.group(1), match.group(2)
    query_pairs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=False)
    chat_id = ""
    kept_pairs: list[tuple[str, str]] = []
    for k, v in query_pairs:
        if k == "chat_id" and v.strip():
            chat_id = v.strip()
        else:
            kept_pairs.append((k, v))
    if not chat_id and path_chat_id:
        chat_id = urllib.parse.unquote(path_chat_id).strip()
    if not chat_id and parsed.fragment:
        frag = parsed.fragment.strip()
        if frag.startswith("chat_id="):
            chat_id = urllib.parse.unquote(frag[len("chat_id="):]).strip()
        elif frag:
            chat_id = urllib.parse.unquote(frag).strip()
    if not chat_id:
        raise ValueError("Telegram webhook URL must include chat_id (e.g. ?chat_id=-100123456)")
    clean_query = urllib.parse.urlencode(kept_pairs)
    post_url = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, clean_path, clean_query, ""))
    return post_url, chat_id


def validate_webhook_url(webhook_url: str) -> str:
    """Validate and normalize a webhook URL (empty string allowed when disabling alerts)."""
    text = str(webhook_url or "").strip()
    if not text:
        return ""
    _parse_url(text)
    parse_telegram_webhook(text)
    return text


def format_payload(
    webhook_url: str,
    event_type: str,
    title: str,
    message: str,
    details: dict[str, Any] | None = None,
) -> tuple[str, dict[str, Any]]:
    """Format `(target_url, json_payload)` for Discord, Telegram, or generic JSON webhooks."""
    parsed = _parse_url(webhook_url)
    clean_url = urllib.parse.urlunsplit(parsed)
    title_str = str(title or event_type or "Gateway Fleet Alert").strip()
    msg_str = str(message or "").strip()

    if is_discord_webhook(clean_url):
        content = f"**{title_str}**\n{msg_str}" if msg_str else f"**{title_str}**"
        return clean_url, {"content": content[:2000]}

    tg = parse_telegram_webhook(clean_url)
    if tg is not None:
        post_url, chat_id = tg
        text = f"{title_str}\n{msg_str}" if msg_str else title_str
        return post_url, {"chat_id": chat_id, "text": text[:4096]}

    return clean_url, {
        "event": str(event_type or "alert"),
        "title": title_str,
        "message": msg_str,
        "details": details if isinstance(details, dict) else {},
    }


def _post_json(url: str, payload: dict[str, Any], *, timeout: float = REQUEST_TIMEOUT_SEC) -> int:
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Content-Type": "application/json",
            "User-Agent": "Gateway-Studio-KH/1.0",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return int(getattr(resp, "status", 200) or 200)


def _deliver_safe(url: str, payload: dict[str, Any], event_type: str, subject: str) -> None:
    try:
        _post_json(url, payload, timeout=REQUEST_TIMEOUT_SEC)
    except Exception as exc:  # noqa: BLE001 - background alert must never crash caller
        log.warning("fleet alert %s (%s) delivery failed: %s", event_type, subject, exc)


def _settings() -> dict[str, Any]:
    try:
        from . import runtime
        return runtime.store.extension_fleet_alert_settings()
    except Exception:  # noqa: BLE001 - runtime store absent in isolated tests
        return {"enabled": False, "webhook_url": "", "cooldown_sec": DEFAULT_COOLDOWN_SEC}


def notify_transition(
    event_type: str,
    subject: str,
    title: str,
    message: str,
    *,
    details: dict[str, Any] | None = None,
    now: float | None = None,
) -> bool:
    """Emit a deduplicated fleet alert on a background daemon thread if alerts are enabled."""
    cfg = _settings()
    if cfg.get("enabled") is not True:
        return False
    webhook_url = str(cfg.get("webhook_url") or "").strip()
    if not webhook_url:
        return False
    cooldown = max(0, int(cfg.get("cooldown_sec") if cfg.get("cooldown_sec") is not None else DEFAULT_COOLDOWN_SEC))
    ts = time.time() if now is None else float(now)
    key = (str(event_type), str(subject))
    try:
        post_url, payload = format_payload(webhook_url, event_type, title, message, details=details)
    except ValueError as exc:
        log.warning("fleet alert %s (%s) skipped: invalid webhook URL (%s)", event_type, subject, exc)
        return False
    with _lock:
        last = _last_sent.get(key)
        if last is not None and cooldown > 0 and (ts - last) < cooldown:
            return False
        _last_sent[key] = ts
    thread = threading.Thread(
        target=_deliver_safe,
        args=(post_url, payload, event_type, subject),
        name=f"fleet-alert-{event_type}",
        daemon=True,
    )
    thread.start()
    return True


def send_test(webhook_url: str | None = None) -> dict[str, Any]:
    """Send an immediate test alert (bypasses cooldown deduplication) and return status."""
    cfg = _settings()
    target = str(webhook_url if webhook_url is not None else cfg.get("webhook_url") or "").strip()
    if not target:
        raise ValueError("Configure a webhook URL before sending a test alert")
    post_url, payload = format_payload(
        target,
        "test",
        "Gateway Fleet Alert Test",
        "Test alert from Gateway Studio KH — fleet webhook delivery is working.",
        details={"test": True},
    )
    status_code = _post_json(post_url, payload, timeout=REQUEST_TIMEOUT_SEC)
    return {"ok": True, "status": status_code}
