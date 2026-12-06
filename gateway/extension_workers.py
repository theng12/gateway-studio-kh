"""Browser-extension workers: the `/api/workers/*` wire (v1) and the hand-off to the adapter.

A Chrome extension (Relay Studio KH, "gateway" mode) drives a signed provider web session, so it
is a **worker, not a server**: it polls this Gateway for a job, runs it, and uploads the result.
Wire v1 is `chrome-extensions/_handoffs/2026-11-09-gateway-extension-provider-handoff.md` §4,
kept exactly; every addition is an optional field.

**One authoritative record per thing, no new store:**

- the job is the ordinary `JobStore` row. The adapter checkpoints `ext:<jobId>` as its
  `upstream_job_id` the moment a worker claims it, so the worker's own unknown-outcome rule
  (a checkpointed id + no settled answer = a durable hold, never replayed) applies unchanged;
- worker tokens live in `APP_SUPPORT/extension-workers.json` through `admin_session`'s own
  `0600` reader/writer, **sha256 only** (`admin_session._digest`), the way sessions are kept;
- the hand-off between the adapter thread and the worker's requests is in memory (`_Broker`).
  ponytail: the broker forgets on restart. A claimed job then has its checkpoint and becomes a
  hold (paid credits may be spent; never re-sent), and an unclaimed one was never sent and simply
  runs again. Upgrade to rows in `JobStore` only if a worker job must survive a restart unheld.

**Off by default** (`GATEWAY_EXTENSION_WORKERS`, read live): with it off every route here answers
404, so a live Gateway exposes nothing new until the owner turns it on.
"""
from __future__ import annotations

import json
import logging
import math
import re
import secrets
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, File, Form, Header, Request, UploadFile
from fastapi.responses import JSONResponse, Response

from . import admin_session, extension_accounts
from .config import APP_SUPPORT, get as config_get, request_is_loopback

SWITCH = "GATEWAY_EXTENSION_WORKERS"
log = logging.getLogger("gateway.extension_workers")
#: The kinds a worker may serve. `all` serves image, video, and audio from one unified extension.
KINDS = frozenset({"video", "image", "audio", "all"})
#: Credit-priority tiers for routing: `free` workers claim before `paid` overflow workers.
BILLING_TIERS = ("free", "paid")


def _worker_allows_kind(worker_kind: str | None, job_kind: str | None) -> bool:
    if not worker_kind or not job_kind:
        return False
    return worker_kind == "all" or worker_kind == job_kind
#: Default cadence for background quota re-probe when an account is exhausted (`12 hours`).
QUOTA_EXHAUSTED_PROBE_SECONDS = 12 * 3600
_QUOTA_ERROR_RE = re.compile(
    r"quota_exceeded|insufficient|out of credits|credit limit|rate.?limit|429", re.IGNORECASE
)
_FLOW_ERROR_7_RE = re.compile(r"ogiZ0b|error\s*7|\bcode\s*[:=]\s*7\b", re.IGNORECASE)
_CANCELLED_ERROR_RE = re.compile(r"\b(cancel+ed|cancel+ing|aborted)\b", re.IGNORECASE)
#: Consecutive-failure circuit breaker defaults (5 failures -> 15m -> 30m -> 60m cap).
BREAKER_FAILURE_THRESHOLD = 5
BREAKER_BASE_SECONDS = 900.0
BREAKER_MAX_SECONDS = 3600.0
MACHINE_FLOW_STAGGER_SECONDS = 4.0
#: The largest finished file a worker may upload (Flow clips run to 256 MB, handoff §8).
MAX_RESULT_BYTES = 256 * 1024 * 1024
TOKEN_PREFIX = "ekw_"
MANAGER_TOKEN_PREFIX = "ewm_"
_ON = {"1", "true", "yes", "on"}

_state_lock = threading.Lock()
_sign_in_alert_state: dict[str, bool] = {}
_machine_online_state: dict[str, bool] = {}
_free_tier_exhausted_state: dict[str, bool] = {}


def enabled() -> bool:
    return config_get(SWITCH, "").strip().lower() in _ON


def _seconds(key: str, default: float) -> float:
    try:
        value = float(config_get(key, "") or default)
        return value if math.isfinite(value) and value > 0 else default
    except ValueError:
        return default


def lease_seconds() -> float:
    """A claimed job silent this long is a hold: the credits may be spent, so it is never re-queued."""
    return _seconds("GATEWAY_EXTENSION_WORKER_LEASE_SECONDS", 600)


def online_seconds() -> float:
    """A worker is online while it called within this window (it claims every 30 s)."""
    return _seconds("GATEWAY_EXTENSION_WORKER_ONLINE_SECONDS", 90)


def claim_wait_seconds() -> float:
    """How long a job may wait to be claimed before it is withdrawn, unsent, and refused."""
    return _seconds("GATEWAY_EXTENSION_WORKER_CLAIM_WAIT_SECONDS", 180)


def machine_flow_stagger_seconds() -> float:
    """Minimum interval between Flow claims from workers sharing a machine/IP."""
    raw = config_get("GATEWAY_MACHINE_FLOW_STAGGER_SECONDS", "")
    if not str(raw).strip():
        return MACHINE_FLOW_STAGGER_SECONDS
    try:
        value = float(raw)
        return max(0.0, value) if math.isfinite(value) else MACHINE_FLOW_STAGGER_SECONDS
    except ValueError:
        return MACHINE_FLOW_STAGGER_SECONDS


def audio_inventory_max_bytes() -> int:
    """Bound the entire audio claim body, including its authenticated discovery snapshot."""
    try:
        value = int(config_get("GATEWAY_EXTENSION_WORKER_INVENTORY_MAX_BYTES", "") or 1048576)
        return value if 0 < value <= 2**53 - 1 else 1048576
    except ValueError:
        return 1048576


def audio_inventory(value: Any, now: float) -> dict:
    """Schema 1 states current membership; limits come from the copied catalogue, not from here."""
    if not isinstance(value, dict) or type(value.get("schema")) is not int or value["schema"] != 1:
        raise ValueError("audioInventory must use schema 1")
    providers = value.get("providers")
    if not isinstance(providers, dict) or set(providers) - {"fish", "elevenlabs_web"}:
        raise ValueError("audioInventory needs known providers")
    clean = {}
    for provider, data in providers.items():
        if not isinstance(data, dict) or data.get("source") != "live" or data.get("complete") is not True:
            raise ValueError("audio inventory must be a complete live observation")
        fetched = data.get("fetchedAt")
        if type(fetched) is not int or not 0 < fetched <= 2**53 - 1:
            raise ValueError("inventory fetchedAt must be a positive safe integer in milliseconds")
        if fetched > now * 1000 or now * 1000 - fetched >= online_seconds() * 1000:
            raise ValueError(f"inventory must be within the {online_seconds():g} second age limit, without a future timestamp")
        ids = {}
        for field_name in ("models", "voices"):
            rows = data.get(field_name)
            if not isinstance(rows, list) or not rows or any(
                not isinstance(row, dict) or not isinstance(row.get("id"), str) or not row["id"].strip()
                for row in rows
            ):
                raise ValueError(f"inventory {field_name} must contain exact nonempty IDs")
            ids[field_name] = frozenset(row["id"] for row in rows)
        clean[provider] = {**ids, "fetched_at": fetched / 1000}
    return clean


#: The extension providers whose model catalogue is the workers' own live listing (row 20261203-3).
INVENTORY_PROVIDERS = {"story-studio-video": "video", "story-studio-image": "image"}
_INVENTORY_KINDS = frozenset(INVENTORY_PROVIDERS.values())

_INVENTORY_FUTURE_SKEW = 60.0   # seconds of clock skew tolerated on `observedAt`


def _inventory_timestamp(observed: Any, now: float) -> float:
    if not isinstance(observed, str) or len(observed) > 40:
        raise ValueError("inventory observedAt must be an ISO-8601 timestamp with a zone")
    try:
        stamp = datetime.fromisoformat(observed.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError("inventory observedAt must be an ISO-8601 timestamp with a zone") from None
    if stamp.tzinfo is None:
        raise ValueError("inventory observedAt must carry a zone")
    # The heartbeat's seen time is the liveness; this is when the capture was taken, so an old
    # capture stays honest (the console shows its age) and only a future one is refused.
    if stamp.timestamp() > now + _INVENTORY_FUTURE_SKEW:
        raise ValueError("inventory observedAt is in the future")
    return stamp.timestamp()


def _inventory_id(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 200 \
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ValueError(f"inventory {field_name} must be a nonempty exact id")
    return value.strip()


def model_inventory(value: Any, kind: str, now: float) -> dict:
    """One worker's live Flow model listing: the models it can actually run, observed by itself.

    Only a real capture is accepted (`source: "live"`). A fallback list is a guess, so it is never
    sent (the extensions drop it) and is refused here: it would replace the catalogue with fiction.
    """
    allowed_modalities = _INVENTORY_KINDS if kind == "all" else ({kind} if kind in _INVENTORY_KINDS else set())
    if not allowed_modalities:
        raise ValueError("a model inventory belongs to a video, image, or unified worker")
    if not isinstance(value, dict) or value.get("source") != "live":
        raise ValueError("inventory must be a live observation (source: live)")
    observed_at = _inventory_timestamp(value.get("observedAt"), now)
    rows = value.get("models")
    if not isinstance(rows, list) or not rows or len(rows) > 200:
        raise ValueError("inventory models must be a list of 1 to 200 models")
    models, seen = [], set()
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("each inventory model must be an object")
        model_id = _inventory_id(row.get("id"), "id")
        if model_id in seen:
            raise ValueError(f"inventory lists {model_id} twice")
        seen.add(model_id)
        label = row.get("label")
        if not isinstance(label, str) or not label.strip() or len(label) > 200:
            raise ValueError(f"inventory model {model_id} needs a label")
        modality = row.get("modality")
        if modality not in allowed_modalities:
            expected = "image or video" if kind == "all" else kind
            raise ValueError(f"inventory model {model_id} must be a {expected} model on this worker")
        clean = {"id": model_id, "label": label.strip(), "modality": modality}
        mode = row.get("mode")
        if mode is not None:
            if mode not in ("text", "image"):
                raise ValueError(f"inventory model {model_id} mode must be text or image")
            clean["mode"] = mode
        durations = row.get("durationsSec")
        if durations is not None:
            if not isinstance(durations, list) or not durations or len(durations) > 32 \
                    or any(type(seconds) is not int or not 0 < seconds <= 3600 for seconds in durations):
                raise ValueError(f"inventory model {model_id} durationsSec must be whole seconds 1-3600")
            clean["durations"] = tuple(sorted(set(durations)))
        ratios = row.get("aspectRatios")
        if ratios is not None:
            if not isinstance(ratios, list) or not ratios or len(ratios) > 32 or any(
                    not isinstance(ratio, str) or not ratio.strip() or len(ratio) > 20 for ratio in ratios):
                raise ValueError(f"inventory model {model_id} aspectRatios must be nonempty strings")
            clean["aspect_ratios"] = tuple(dict.fromkeys(ratio.strip() for ratio in ratios))
        max_refs = row.get("maxReferenceImages")
        if max_refs is not None:
            if type(max_refs) is not int or not 0 <= max_refs <= 1024:
                raise ValueError(f"inventory model {model_id} maxReferenceImages must be 0-1024")
            clean["max_reference_images"] = max_refs
        resolutions = row.get("resolutions")
        if resolutions is not None:
            if not isinstance(resolutions, list) or not resolutions or len(resolutions) > 16 or any(
                    not isinstance(res, str) or not res.strip() or len(res) > 20 for res in resolutions):
                raise ValueError(f"inventory model {model_id} resolutions must be nonempty strings")
            clean["resolutions"] = tuple(dict.fromkeys(res.strip() for res in resolutions))
        counts = row.get("outputCounts")
        if counts is not None:
            if not isinstance(counts, list) or not counts or len(counts) > 16 \
                    or any(type(count) is not int or not 1 <= count <= 16 for count in counts):
                raise ValueError(f"inventory model {model_id} outputCounts must be integers 1-16")
            clean["output_counts"] = tuple(sorted(set(counts)))
        models.append(clean)
    return {"observed_at": observed_at, "received_at": now, "models": tuple(models)}


# ---------------------------------------------------------------------------
# Tokens: one per worker, bound to its id and kind, stored hashed, revocable
# ---------------------------------------------------------------------------
def _tokens_path():
    return APP_SUPPORT / "extension-workers.json"


def _rows() -> dict[str, dict]:
    raw = admin_session._read(_tokens_path()).get("workers")
    return raw if isinstance(raw, dict) else {}


def mint(worker_id: str, kind: str, *, worker_ids: list[str] | None = None,
         dispatch_enabled: bool = False, replace_existing: bool = False,
         machine_id: str | None = None, machine_name: str | None = None) -> str:
    """A new token for this worker, **returned once** and stored only as its digest.

    Minting again for the same worker revokes its earlier token, so one worker has one key.
    """
    worker_id = str(worker_id or "").strip()
    if not worker_id or len(worker_id) > 120 or kind not in KINDS | {"manager"}:
        raise ValueError("a worker needs an id (at most 120 characters) and a known kind")
    if kind == "manager" and (not isinstance(worker_ids, list) or not worker_ids
            or len(worker_ids) > 128 or any(not isinstance(w, str) or not w.strip() or len(w) > 120 for w in worker_ids)):
        raise ValueError("a manager needs its explicit worker_ids scope (at most 128)")
    if type(dispatch_enabled) is not bool:
        raise ValueError("dispatch_enabled must be an explicit boolean")
    clean_mid = _clean_machine_field(machine_id)
    clean_mname = _clean_machine_field(machine_name)
    prefix = MANAGER_TOKEN_PREFIX if kind == "manager" else TOKEN_PREFIX
    token = prefix + secrets.token_urlsafe(32)
    now = time.time()
    with admin_session._lock:
        rows = _rows()
        if any(row.get("worker_id") == worker_id and ((row.get("kind") == "manager") != (kind == "manager"))
               for row in rows.values()):
            raise ValueError("manager and execution-worker identities must be distinct")
        if kind == "manager":
            paired = {row["worker_id"] for row in rows.values()
                      if row.get("kind") in KINDS and not row.get("revoked_at")}
            if not set(worker_ids).issubset(paired):
                raise ValueError("manager scope must name already paired workers")
            if replace_existing:
                for key in [k for k, r in rows.items()
                            if r.get("worker_id") == worker_id and r.get("kind") == "manager"]:
                    del rows[key]
        prev_tier = next(
            (r.get("billing_tier") for r in reversed(list(rows.values()))
             if r.get("worker_id") == worker_id and r.get("billing_tier") in BILLING_TIERS),
            "free",
        )
        prev_mid = next(
            (r.get("machine_id") for r in reversed(list(rows.values()))
             if r.get("worker_id") == worker_id and isinstance(r.get("machine_id"), str) and r.get("machine_id")),
            None,
        )
        prev_mname = next(
            (r.get("machine_name") for r in reversed(list(rows.values()))
             if r.get("worker_id") == worker_id and isinstance(r.get("machine_name"), str) and r.get("machine_name")),
            None,
        )
        eff_mid = clean_mid if clean_mid is not None else prev_mid
        eff_mname = clean_mname if clean_mname is not None else prev_mname
        for row in rows.values():
            if row.get("worker_id") == worker_id and not row.get("revoked_at"):
                row["revoked_at"] = now
        rows[admin_session._digest(token)] = {"worker_id": worker_id, "kind": kind,
                                              "created_at": now, "revoked_at": None,
                                              "dispatch_enabled": dispatch_enabled if kind != "manager" else False,
                                              **({"billing_tier": prev_tier} if kind != "manager" else {}),
                                              **({"machine_id": eff_mid} if kind != "manager" and eff_mid else {}),
                                              **({"machine_name": eff_mname} if kind != "manager" and eff_mname else {}),
                                              "credential_generation": uuid.uuid4().hex,
                                              # Owner, 2026-12-03: the token must be readable again any
                                              # time ("it's on my own computer"). Kept beside the digest
                                              # in this file's 0600 door, the same way provider keys are;
                                              # served only to a loopback (this Mac's app) caller.
                                              **({"token": token} if kind != "manager" else {}),
                                              **({"worker_ids": sorted(set(worker_ids))} if kind == "manager" else {})}
        admin_session._write(_tokens_path(), {"workers": rows})
        broker.clear_inventory(worker_id)
    if kind != "manager" and (eff_mid or eff_mname):
        _persist_worker_machine(worker_id, eff_mid, eff_mname, now=now)
    return token


def set_dispatch(worker_id: str, enabled: bool) -> bool:
    """Enable or pause job dispatch for a paired execution worker. Returns `False` if not paired."""
    if type(enabled) is not bool:
        raise ValueError("enabled must be an explicit boolean")
    worker_id = str(worker_id or "").strip()
    if not worker_id:
        raise ValueError("worker_id is required")
    with admin_session._lock:
        rows = _rows()
        matched = [row for row in rows.values()
                   if row.get("worker_id") == worker_id and row.get("kind") in KINDS and not row.get("revoked_at")]
        if not matched:
            return False
        for row in matched:
            row["dispatch_enabled"] = enabled
        admin_session._write(_tokens_path(), {"workers": rows})
    return True


def set_billing_tier(worker_id: str, tier: str) -> bool:
    """Set the credit-priority tier (`free` or `paid`) for a paired execution worker."""
    if tier not in BILLING_TIERS:
        raise ValueError("tier must be 'free' or 'paid'")
    worker_id = str(worker_id or "").strip()
    if not worker_id:
        raise ValueError("worker_id is required")
    with admin_session._lock:
        rows = _rows()
        matched = [row for row in rows.values()
                   if row.get("worker_id") == worker_id and row.get("kind") in KINDS and not row.get("revoked_at")]
        if not matched:
            return False
        for row in matched:
            row["billing_tier"] = tier
        admin_session._write(_tokens_path(), {"workers": rows})
    return True


def revoke(worker_id: str) -> int:
    """Revoke every live token of this worker; the records stay, so the history does."""
    count = 0
    with admin_session._lock:
        rows = _rows()
        for row in rows.values():
            if row.get("worker_id") == worker_id and not row.get("revoked_at"):
                row["revoked_at"] = time.time()
                count += 1
        if count:
            admin_session._write(_tokens_path(), {"workers": rows})
        broker.clear_inventory(worker_id)
    return count


def forget(worker_id: str) -> int:
    """Delete an unpaired worker's token records, taking its row off the list.

    A live token must be unpaired first: removing what still works would be a silent revoke.
    Finished jobs live in the job store, not here, so its history is kept.
    """
    with admin_session._lock:
        rows = _rows()
        if any(row.get("worker_id") == worker_id and not row.get("revoked_at") for row in rows.values()):
            raise ValueError("this worker still has a live token — unpair it first")
        doomed = [key for key, row in rows.items() if row.get("worker_id") == worker_id]
        for key in doomed:
            del rows[key]
        if doomed:
            admin_session._write(_tokens_path(), {"workers": rows})
            broker.workers.pop(worker_id, None)
            broker.clear_inventory(worker_id)
            try:
                from . import runtime
                runtime.store.extension_worker_delete_breaker(worker_id)
                runtime.store.extension_worker_delete_metadata(worker_id)
            except Exception:  # noqa: BLE001 - runtime store absent in isolated tests
                pass
        return len(doomed)


def _purge_stranded(rows: dict[str, dict]) -> int:
    """Unpaired and never seen for a day is a tombstone nobody will pair again: take the row.

    Called from the status read, so there is no timer and nothing runs when nobody looks.
    """
    cutoff = time.time() - 24 * 3600
    seen = set(broker.workers)
    doomed = [key for key, row in rows.items()
              if row.get("revoked_at") and row["revoked_at"] < cutoff
              and row.get("worker_id") not in seen]
    for key in doomed:
        del rows[key]
    if doomed:
        admin_session._write(_tokens_path(), {"workers": rows})
        log.warning("browser-workers: removed %d unpaired row(s) never seen for 24 h", len(doomed))
    return len(doomed)


def worker_for(token: str) -> dict | None:
    """The live worker this token belongs to, or `None`. Read per call, so a revoke is immediate."""
    token = str(token or "").strip()
    if not token.startswith((TOKEN_PREFIX, MANAGER_TOKEN_PREFIX)):
        return None
    token_id = admin_session._digest(token)
    row = _rows().get(token_id)
    if not row or row.get("revoked_at"):
        return None
    if token.startswith(MANAGER_TOKEN_PREFIX) and row.get("kind") != "manager":
        return None
    return {**row, "_token_id": token_id}


def _current_worker(worker: dict, rows: dict) -> bool:
    row = rows.get(worker.get("_token_id"))
    return bool(row and not row.get("revoked_at") and row.get("worker_id") == worker.get("worker_id")
                and row.get("kind") == worker.get("kind"))


def bearer_worker(authorization: str | bytes | None) -> dict | None:
    if isinstance(authorization, bytes):
        authorization = authorization.decode("latin-1")
    text = (authorization or "").strip()
    return worker_for(text[7:]) if text.lower().startswith("bearer ") else None


# ---------------------------------------------------------------------------
# The hand-off between the adapter and the worker's requests
# ---------------------------------------------------------------------------
@dataclass
class WorkerJob:
    job_id: str
    kind: str
    payload: dict[str, Any]
    state: str = "pending"            # pending | claimed | succeeded | failed | held | withdrawn
    owner: str | None = None
    owner_token_id: str | None = None
    gateway_job_id: str = ""
    account_binding: dict | None = None
    reservation: dict | None = None
    created_at: float = field(default_factory=time.time)
    claimed_at: float | None = None
    last_heard: float = 0.0
    phase: str = ""
    message: str = ""
    content: bytes | None = None
    media_type: str | None = None
    error: str = ""
    ambiguous: bool = False
    known_quote_value: float | None = None
    known_quote_unit: str | None = None
    insufficient_workers: set[str] = field(default_factory=set)
    changed: threading.Event = field(default_factory=threading.Event)


_SOURCE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")


def valid_credits(credits: Any) -> dict | None:
    """`{value, source, observedAt}` when the worker stated all three well, else `None` (unknown).

    A finite, non-negative number; a short dotted source name (`flow.nzlxg`); an ISO-8601 time with
    a zone. Anything else — NaN/Infinity (which JSON-encode to nothing a browser can parse), a bool,
    a missing source or time — is not a statement, so it changes nothing.
    """
    if not isinstance(credits, dict):
        return None
    value, source, observed = credits.get("value"), credits.get("source"), credits.get("observedAt")
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) \
            or value < 0:
        return None
    if not isinstance(source, str) or not _SOURCE.match(source):
        return None
    if not isinstance(observed, str) or len(observed) > 40:
        return None
    try:
        stamp = datetime.fromisoformat(observed.replace("Z", "+00:00"))
    except ValueError:
        return None
    if stamp.tzinfo is None:
        return None
    return {"value": value, "source": source, "observedAt": observed}


def _clean_extension_version(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned or len(cleaned) > 40:
        return None
    return cleaned


def _extract_extension_version(body: Any, telemetry: Any = None) -> str | None:
    """Read `extensionVersion` from telemetry facts, telemetry root, or top-level payload."""
    candidates: list[Any] = []
    if isinstance(telemetry, dict):
        facts = telemetry.get("facts")
        if isinstance(facts, dict):
            candidates.append(facts.get("extensionVersion"))
        candidates.append(telemetry.get("extensionVersion"))
    if isinstance(body, dict):
        facts = body.get("facts")
        if isinstance(facts, dict):
            candidates.append(facts.get("extensionVersion"))
        candidates.append(body.get("extensionVersion"))
    for candidate in candidates:
        cleaned = _clean_extension_version(candidate)
        if cleaned is not None:
            return cleaned
    return None


def _version_key(version: Any) -> tuple[int, ...] | None:
    cleaned = _clean_extension_version(version)
    if cleaned is None:
        return None
    cleaned = cleaned.lstrip("vV")
    if not cleaned:
        return None
    parts: list[int] = []
    for part in cleaned.split("."):
        match = re.match(r"^(\d+)", part)
        if not match:
            return None
        parts.append(int(match.group(1)))
    return tuple(parts) if parts else None


def _clean_machine_field(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned or len(cleaned) > 120 or any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        return None
    return cleaned


def _extract_machine_info(body: Any, telemetry: Any = None) -> tuple[str | None, str | None]:
    """Read `(machine_id, machine_name)` from telemetry facts/root or top-level payload."""
    id_candidates: list[Any] = []
    name_candidates: list[Any] = []
    for source in (telemetry, body):
        if not isinstance(source, dict):
            continue
        facts = source.get("facts")
        if isinstance(facts, dict):
            id_candidates.extend((facts.get("machineId"), facts.get("machine_id")))
            name_candidates.extend((facts.get("machineName"), facts.get("machine_name")))
        id_candidates.extend((source.get("machineId"), source.get("machine_id")))
        name_candidates.extend((source.get("machineName"), source.get("machine_name")))
    machine_id = next((c for raw in id_candidates if (c := _clean_machine_field(raw)) is not None), None)
    machine_name = next((c for raw in name_candidates if (c := _clean_machine_field(raw)) is not None), None)
    return machine_id, machine_name


def _persist_worker_machine(worker_id: str, machine_id: str | None, machine_name: str | None,
                            *, now: float | None = None) -> None:
    if not machine_id and not machine_name:
        return
    try:
        from . import runtime
        runtime.store.extension_worker_set_machine(worker_id, machine_id, machine_name, now=now)
    except Exception:  # noqa: BLE001 - runtime store absent in isolated tests
        pass


def _default_breaker() -> dict[str, Any]:
    return {"open": False, "consecutive_failures": 0, "open_until": None, "last_error": None}


def _breaker_status(worker_id: str, *, now: float | None = None) -> dict[str, Any]:
    try:
        from . import runtime
        return runtime.store.extension_worker_breaker_get(worker_id, now=now)
    except Exception:  # noqa: BLE001
        return _default_breaker()


def _all_breakers(*, now: float | None = None) -> dict[str, dict[str, Any]]:
    try:
        from . import runtime
        return runtime.store.extension_worker_breakers_all(now=now)
    except Exception:  # noqa: BLE001
        return {}


def _breaker_is_open(worker_id: str, *, now: float | None = None) -> bool:
    return bool(_breaker_status(worker_id, now=now).get("open"))


def _record_worker_job_outcome(
    worker_id: str,
    *,
    succeeded: bool,
    error: str = "",
    quota_limit: bool = False,
    cancelled: bool = False,
) -> None:
    if not worker_id:
        return
    try:
        from . import fleet_alerts, runtime

        if succeeded:
            runtime.store.extension_worker_record_success(worker_id)
            return
        if quota_limit or cancelled:
            return
        cb, just_opened = runtime.store.extension_worker_record_failure(
            worker_id,
            error,
            threshold=BREAKER_FAILURE_THRESHOLD,
            base_cooldown=BREAKER_BASE_SECONDS,
            max_cooldown=BREAKER_MAX_SECONDS,
        )
        if just_opened:
            fleet_alerts.notify_transition(
                "circuit_breaker_open",
                worker_id,
                f"Circuit breaker opened: {worker_id}",
                f"Worker {worker_id} hit {cb['consecutive_failures']} consecutive failures and is paused. Last error: {cb.get('last_error') or 'unknown'}",
                details={"worker_id": worker_id, **cb},
            )
    except Exception:  # noqa: BLE001 - isolated unit tests without runtime store
        pass


def _is_cancelled_failure(body: Any, error: str, worker_id: str, job_id: str) -> bool:
    if isinstance(body, dict) and (
        body.get("cancelled") is True or str(body.get("code") or "").strip().upper() == "CANCELLED"
    ):
        return True
    if _CANCELLED_ERROR_RE.search(error or ""):
        return True
    try:
        from . import runtime

        wanted = upstream_id(worker_id, job_id)
        rows = runtime.store.jobs_for_upstream_batches([wanted])
        for row in rows:
            if row.get("upstream_job_id") == wanted and (
                row.get("status") == "cancelled" or row.get("cancel_requested_at") is not None
            ):
                return True
    except Exception:  # noqa: BLE001
        pass
    return False


def _maybe_alert_sign_in(
    subject: str,
    *,
    worker_id: str,
    provider: str | None,
    account_id: str | None,
    sign_in: str | None,
    attention: bool,
) -> None:
    needs = (sign_in is not None and sign_in != "signed_in") or bool(attention)
    with _state_lock:
        prev = _sign_in_alert_state.get(subject)
        if needs:
            if prev is True:
                return
            _sign_in_alert_state[subject] = True
        elif sign_in == "signed_in" and not attention:
            _sign_in_alert_state[subject] = False
            return
        else:
            return
    from . import fleet_alerts

    who = f"{worker_id} ({provider} · {account_id})" if provider and account_id else worker_id
    reason = sign_in if sign_in and sign_in != "signed_in" else "attention"
    fleet_alerts.notify_transition(
        "needs_sign_in",
        subject,
        f"Sign-in needed: {worker_id}",
        f"Worker {who} requires Google sign-in ({reason}).",
        details={
            "worker_id": worker_id,
            "provider": provider,
            "account_id": account_id,
            "sign_in": sign_in,
            "attention": bool(attention),
        },
    )


def _check_free_tier_exhausted(provider: str | None = None) -> None:
    """Emit `free_tier_exhausted` when all paired free-tier workers for `provider` are exhausted."""
    try:
        from . import fleet_alerts, runtime

        now = time.time()
        with admin_session._lock, broker._lock:
            rows = _rows()
            free_workers: list[tuple[str, str, str]] = []
            for row in rows.values():
                if row.get("kind") not in KINDS or row.get("revoked_at"):
                    continue
                if (row.get("billing_tier") or "free") != "free":
                    continue
                wid = str(row.get("worker_id") or "")
                entry = broker.workers.get(wid) or {}
                acct = entry.get("account") if _current_worker(entry, rows) else None
                if not isinstance(acct, dict) or not acct.get("provider") or not acct.get("account_id"):
                    continue
                prov = str(acct["provider"])
                if provider and prov != provider:
                    continue
                free_workers.append((wid, prov, str(acct["account_id"])))
        if not free_workers:
            return
        by_provider: dict[str, list[tuple[str, str]]] = {}
        for wid, prov, acct_id in free_workers:
            by_provider.setdefault(prov, []).append((wid, acct_id))
        for prov, pairs in by_provider.items():
            any_ready = False
            for _wid, acct_id in pairs:
                q = runtime.store.extension_account_quota_status(prov, acct_id, now=now)
                if not q.get("is_exhausted"):
                    any_ready = True
                    break
            with _state_lock:
                prev = _free_tier_exhausted_state.get(prov)
                if not any_ready:
                    if prev is True:
                        continue
                    _free_tier_exhausted_state[prov] = True
                else:
                    _free_tier_exhausted_state[prov] = False
                    continue
            fleet_alerts.notify_transition(
                "free_tier_exhausted",
                prov,
                f"Free-tier quota exhausted ({prov})",
                f"All {len(pairs)} free-tier {prov} worker account(s) are exhausted.",
                details={"provider": prov, "workers": [wid for wid, _ in pairs]},
                now=now,
            )
    except Exception:  # noqa: BLE001
        pass


class _Broker:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._jobs: dict[str, WorkerJob] = {}
        #: worker id -> what it last told us (seen time, kind, telemetry). In memory: telemetry.
        self.workers: dict[str, dict[str, Any]] = {}
        self._machine_last_claim_at: dict[str, float] = {}

    def reset(self) -> None:
        with self._lock:
            self._jobs.clear()
            self.workers.clear()
            self._machine_last_claim_at.clear()

    def _entry(self, worker: dict) -> dict:
        entry = self.workers.get(worker["worker_id"])
        if entry is None or entry.get("_token_id") != worker["_token_id"]:
            entry = {"worker_id": worker["worker_id"], "kind": worker["kind"],
                     "_token_id": worker["_token_id"], "credits": None}
            self.workers[worker["worker_id"]] = entry
        return entry

    def seen(self, worker: dict, telemetry: Any = None, *, extension_version: str | None = None,
             machine_id: str | None = None, machine_name: str | None = None) -> None:
        extracted_mid, extracted_mname = _extract_machine_info(None, telemetry)
        eff_mid = machine_id or extracted_mid
        eff_mname = machine_name or extracted_mname
        persist_mid = None
        persist_mname = None
        with admin_session._lock, self._lock:
            rows = _rows()
            if not _current_worker(worker, rows):
                return
            entry = self._entry(worker)
            entry["seen_at"] = time.time()
            if isinstance(telemetry, dict):
                credits = valid_credits(telemetry.get("credits"))
                # **Unknown is `None`, never 0**: only a well-formed statement replaces the last one.
                if credits is not None:
                    entry["credits"] = credits
            version = extension_version or _extract_extension_version(None, telemetry)
            row = rows.get(worker["_token_id"])
            dirty = False
            if version is not None:
                entry["extension_version"] = version
                if row is not None and not row.get("revoked_at") and row.get("extension_version") != version:
                    row["extension_version"] = version
                    dirty = True
            if eff_mid is not None:
                entry["machine_id"] = eff_mid
                if row is not None and not row.get("revoked_at") and row.get("machine_id") != eff_mid:
                    row["machine_id"] = eff_mid
                    dirty = True
                persist_mid = eff_mid
            elif row is not None and isinstance(row.get("machine_id"), str) and row.get("machine_id"):
                entry.setdefault("machine_id", row["machine_id"])
            if eff_mname is not None:
                entry["machine_name"] = eff_mname
                if row is not None and not row.get("revoked_at") and row.get("machine_name") != eff_mname:
                    row["machine_name"] = eff_mname
                    dirty = True
                persist_mname = eff_mname
            elif row is not None and isinstance(row.get("machine_name"), str) and row.get("machine_name"):
                entry.setdefault("machine_name", row["machine_name"])
            if dirty:
                admin_session._write(_tokens_path(), {"workers": rows})
            live_mid = entry.get("machine_id") or (row.get("machine_id") if row else None)
            if isinstance(live_mid, str) and live_mid:
                with _state_lock:
                    _machine_online_state[live_mid] = True
        if persist_mid or persist_mname:
            _persist_worker_machine(worker["worker_id"], persist_mid, persist_mname)

    def clear_audio_inventory(self, worker_id: str, token_id: str | None = None) -> None:
        self.clear_inventory(worker_id, token_id, audio_only=True)

    def clear_inventory(self, worker_id: str, token_id: str | None = None,
                        *, audio_only: bool = False) -> None:
        with self._lock:
            entry = self.workers.get(worker_id)
            if entry is not None and (token_id is None or entry.get("_token_id") == token_id):
                entry.pop("audio_inventory", None)
                if not audio_only:
                    entry.pop("model_inventory", None)
                    entry.pop("model_inventories", None)

    def reported_models(self, kind: str) -> list[dict] | None:
        """The union of online workers' reported models for one kind; `None` when none reported.

        One worker's row replaces another's for the same id only when its capture is newer. A
        worker that has gone silent drops out, so the list follows who is actually online.
        """
        with admin_session._lock, self._lock:
            rows, now = _rows(), time.time()
            found: dict[str, tuple[float, dict]] = {}
            for entry in self.workers.values():
                worker_kind = entry.get("kind")
                if not _worker_allows_kind(worker_kind, kind) or not _current_worker(entry, rows):
                    continue
                if now - entry.get("seen_at", 0) >= online_seconds():
                    continue
                data = (entry.get("model_inventories") or {}).get(kind) if worker_kind == "all" else entry.get("model_inventory")
                if not data:
                    continue
                for model in data["models"]:
                    previous = found.get(model["id"])
                    if previous is None or data["observed_at"] >= previous[0]:
                        found[model["id"]] = (data["observed_at"], {**model, "observed_at": data["observed_at"]})
            return [model for _at, model in sorted(
                found.values(), key=lambda pair: (pair[1]["label"].lower(), pair[1]["id"]))] or None

    def model_inventory_status(self, worker_id: str) -> dict:
        with admin_session._lock, self._lock:
            entry = self.workers.get(worker_id, {})
            if not _current_worker(entry, _rows()):
                return {}
            data = entry.get("model_inventory")
            if entry.get("kind") == "all" and isinstance(entry.get("model_inventories"), dict):
                grouped = list(entry["model_inventories"].values())
                if not grouped:
                    return {}
                return {
                    "observed_at": max(d["observed_at"] for d in grouped),
                    "fresh": time.time() - entry.get("seen_at", 0) < online_seconds(),
                    "model_count": sum(len(d["models"]) for d in grouped),
                }
            if not data:
                return {}
            return {"observed_at": data["observed_at"],
                    "fresh": time.time() - entry.get("seen_at", 0) < online_seconds(),
                    "model_count": len(data["models"])}

    def online(self, kind: str) -> bool:
        cutoff = time.time() - online_seconds()
        with admin_session._lock, self._lock:
            rows = _rows()
            return any(_worker_allows_kind(w.get("kind"), kind) and w.get("seen_at", 0) >= cutoff
                       and _current_worker(w, rows) for w in self.workers.values())

    def ready_worker_count(self, kind: str | None = None) -> int:
        """Count online, signed-in, ready, dispatch-enabled extension workers for `kind`."""
        if not enabled():
            return 0
        now = time.time()
        age = online_seconds()
        candidates: list[tuple[str, str | None, str | None]] = []
        with admin_session._lock, self._lock:
            rows = _rows()
            for entry in self.workers.values():
                if not _current_worker(entry, rows):
                    continue
                if kind is not None and not _worker_allows_kind(entry.get("kind"), kind):
                    continue
                row = rows.get(entry.get("_token_id")) or {}
                if row.get("dispatch_enabled") is not True:
                    continue
                if not (0 <= now - float(entry.get("seen_at") or 0) < age):
                    continue
                account = entry.get("account")
                state = entry.get("state", account)
                if not isinstance(state, dict):
                    continue
                if (state.get("connection") != "connected"
                        or state.get("sign_in") != "signed_in"
                        or state.get("readiness") != "ready"
                        or state.get("enabled") is not True
                        or state.get("paused") is True
                        or not (0 <= now - float(state.get("observed_at") or 0) < age)):
                    continue
                rev = row.get("control_revision")
                if rev is not None and state.get("control_revision") != rev:
                    continue
                if _breaker_is_open(str(entry["worker_id"]), now=now):
                    continue
                candidates.append((
                    str(entry["worker_id"]),
                    str(account["provider"]) if isinstance(account, dict) and account.get("provider") else None,
                    str(account["account_id"]) if isinstance(account, dict) and account.get("account_id") else None,
                ))
        if kind not in ("video", "audio") or not candidates:
            return len(candidates)
        try:
            from . import runtime

            held_accounts = {
                (str(a["provider"]), str(a["account_id"]))
                for a in runtime.store.extension_account_status(now=now, max_age=age)
                if a.get("needs_reconciliation")
            }
            ready = 0
            for _wid, prov, acct_id in candidates:
                if prov and acct_id:
                    if (prov, acct_id) in held_accounts:
                        continue
                    q = runtime.store.extension_account_quota_status(prov, acct_id, now=now)
                    if q.get("is_exhausted"):
                        continue
                ready += 1
            return ready
        except Exception:  # noqa: BLE001 - store may be absent in isolated unit tests
            return len(candidates)

    @staticmethod
    def _audio_member(entry: dict, payload: dict, now: float) -> bool:
        data = entry.get("audio_inventory", {}).get(payload.get("provider"), {})
        observed = data.get("fetched_at", 0)
        return (0 <= now - observed < online_seconds()
                and payload.get("model") in data.get("models", ())
                and payload.get("voice") in data.get("voices", ()))

    def audio_member(self, payload: dict) -> bool:
        """Whether a live worker's inventory lists both ids for the provider: the pair evidence there is.

        Neither provider publishes per-pair compatibility, so membership in one fresh complete
        observation is what the Gateway can state; the copied catalogue supplies the limits.
        """
        with admin_session._lock, self._lock:
            rows, now = _rows(), time.time()
            return any(_current_worker(entry, rows)
                       and _worker_allows_kind(entry.get("kind"), "audio")
                       and now - entry.get("seen_at", 0) < online_seconds()
                       and self._audio_member(entry, payload, now)
                       for entry in self.workers.values())

    def inventory_status(self, worker_id: str) -> dict:
        with admin_session._lock, self._lock:
            entry = self.workers.get(worker_id, {})
            if not _current_worker(entry, _rows()):
                return {}
            now = time.time()
            return {provider: {"observed_at": data["fetched_at"],
                               "fresh": 0 <= now - data["fetched_at"] < online_seconds(),
                               "model_count": len(data["models"]), "voice_count": len(data["voices"])}
                    for provider, data in entry.get("audio_inventory", {}).items()}

    def offer(self, kind: str, payload: dict[str, Any], *, gateway_job_id: str = "") -> WorkerJob:
        job = WorkerJob(job_id=f"job_{uuid.uuid4().hex}", kind=kind, payload=payload,
                        gateway_job_id=gateway_job_id)
        job.payload["jobId"] = job.job_id
        with self._lock:
            self._jobs[job.job_id] = job
        return job

    def get(self, job_id: str) -> WorkerJob | None:
        with self._lock:
            return self._jobs.get(job_id)

    def withdraw(self, job: WorkerJob) -> bool:
        """Take back a job nobody claimed. `False` when a worker claimed it in the meantime."""
        with self._lock:
            if job.state != "pending":
                return False
            job.state = "withdrawn"
            self._jobs.pop(job.job_id, None)
            return True

    def hold(self, job: WorkerJob) -> bool:
        """Claimed → held, **only if no answer landed first**. `False`: re-read the job's state."""
        with self._lock:
            if job.state != "claimed":
                return False
            _settle_account(job.owner, job.owner_token_id, job.job_id, "held")
            job.state = "held"
            return True

    def take_failure(self, job: WorkerJob) -> str | None:
        """The adapter takes a failure, atomically: `held` (ambiguous; later answers go to the
        checkpointed row), `failed` (definite), or `None` when another answer replaced it first."""
        with self._lock:
            if job.state != "failed":
                return None
            if job.ambiguous:
                _settle_account(job.owner, job.owner_token_id, job.job_id, "held")
                job.state = "held"
                return "held"
            return "failed"

    def touch(self, worker: dict, job_id: str, phase: Any, message: Any) -> bool:
        """Progress from the job's owner renews its lease; `False` for anyone else's job."""
        with self._lock:
            job = self._jobs.get(job_id)
            if (job is None or job.owner != worker["worker_id"]
                    or not _worker_allows_kind(worker.get("kind"), job.kind)
                    or job.owner_token_id != worker["_token_id"]):
                return False
            if job.state == "claimed":
                job.last_heard = time.time()
                job.phase = str(phase or "")[:80]
                job.message = str(message or "")[:300]
                job.changed.set()
            return True

    def answer(self, worker: dict, job_id: str, *, state: str, content: bytes | None = None,
               media_type: str | None = None, error: str = "", ambiguous: bool = False,
               quota_limit: bool = False, cancelled: bool = False) -> str:
        """Give a claimed job its one answer. **The first answer wins**, under the lock.

        `live`: the adapter is waiting and takes it. `taken`: a definite answer already landed,
        this one is ignored. An **ambiguous** failure is not definite: until the adapter has taken
        it (`take_failure`), a result or a definite failure that follows replaces it, so finished
        paid work is never dropped behind "could not tell". `late`: the Gateway is no longer waiting here (held, or forgotten by a restart);
        the caller settles the durable row. `missing`: another worker's job.
        """
        with self._lock:
            job = self._jobs.get(job_id)
            if job is not None and (job.owner != worker["worker_id"]
                                    or not _worker_allows_kind(worker.get("kind"), job.kind)
                                    or job.owner_token_id != worker["_token_id"]):
                return "missing"
            if job is None or job.state == "held":
                return "late"
            if job.state != "claimed" and not (job.state == "failed" and job.ambiguous):
                return "taken"
            _settle_account(worker["worker_id"], worker["_token_id"], job_id,
                            "held" if ambiguous else state)
            job.content, job.media_type = content, media_type
            job.error, job.ambiguous, job.state = error, ambiguous, state
            job.changed.set()
        if state == "succeeded":
            _record_worker_job_outcome(worker["worker_id"], succeeded=True)
        elif state == "failed":
            _record_worker_job_outcome(
                worker["worker_id"],
                succeeded=False,
                error=error,
                quota_limit=quota_limit,
                cancelled=cancelled,
            )
        return "live"

    def _has_ready_alternative_locked(
        self,
        rows: dict[str, dict],
        *,
        job_kind: str,
        job_provider: str | None,
        excluded: set[str],
        now: float,
        age: float,
    ) -> list[tuple[str, str | None, str | None]]:
        alternatives: list[tuple[str, str | None, str | None]] = []
        for wid, cand in self.workers.items():
            if wid in excluded or not _current_worker(cand, rows):
                continue
            if not _worker_allows_kind(cand.get("kind"), job_kind):
                continue
            row = rows.get(cand.get("_token_id")) or {}
            if row.get("dispatch_enabled") is not True:
                continue
            if not (0 <= now - float(cand.get("seen_at") or 0) < age):
                continue
            if _breaker_is_open(wid, now=now):
                continue
            cand_acct = cand.get("account")
            if job_provider and isinstance(cand_acct, dict) and cand_acct.get("provider") != job_provider:
                continue
            cand_state = cand.get("state", cand_acct)
            if not isinstance(cand_state, dict) or (
                cand_state.get("connection") != "connected"
                or cand_state.get("sign_in") != "signed_in"
                or cand_state.get("readiness") != "ready"
                or cand_state.get("enabled") is not True
                or cand_state.get("paused") is True
                or not (0 <= now - float(cand_state.get("observed_at") or 0) < age)
            ):
                continue
            alternatives.append((
                wid,
                str(cand_acct["provider"]) if isinstance(cand_acct, dict) and cand_acct.get("provider") else None,
                str(cand_acct["account_id"]) if isinstance(cand_acct, dict) and cand_acct.get("account_id") else None,
            ))
        return alternatives

    def _requeue_if_alternative_ready(
        self,
        worker: dict,
        job_id: str,
        error: str,
        *,
        quota_limit: bool,
    ) -> str:
        from . import runtime

        now = time.time()
        age = online_seconds()
        worker_id = worker["worker_id"]
        token_id = worker["_token_id"]
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.owner != worker_id or job.owner_token_id != token_id or job.state != "claimed":
                return self.answer(worker, job_id, state="failed", error=error, ambiguous=False, quota_limit=quota_limit)
            job_kind = job.kind
            job_provider = job.payload.get("provider", "flow" if job_kind in ("video", "image") else None)
            known_quote_value = job.known_quote_value
            excluded = set(job.insufficient_workers) | {worker_id}
            entry = self.workers.get(worker_id) or {}
            acct = entry.get("account") if _current_worker(entry, _rows()) else None
        if quota_limit and isinstance(acct, dict) and acct.get("provider") and acct.get("account_id"):
            runtime.store.extension_account_mark_exhausted(
                acct["provider"],
                acct["account_id"],
                reason=error[:200] or "quota_exceeded",
                now=now,
            )
            _check_free_tier_exhausted(str(acct["provider"]))
        with admin_session._lock, self._lock:
            rows = _rows()
            alternatives = self._has_ready_alternative_locked(
                rows,
                job_kind=job_kind,
                job_provider=job_provider,
                excluded=excluded,
                now=now,
                age=age,
            )
        is_free_flow_image = (
            job_kind == "image"
            and job_provider == "flow"
            and known_quote_value in (None, 0, 0.0)
        )
        has_other = False
        for _wid, prov, acct_id in alternatives:
            if prov and acct_id:
                q = runtime.store.extension_account_quota_status(prov, acct_id, now=now)
                if q.get("is_exhausted") and not is_free_flow_image:
                    continue
            has_other = True
            break
        if has_other:
            released = runtime.store.extension_account_release_unspent(worker_id, token_id, job_id)
            if released:
                if not quota_limit:
                    _record_worker_job_outcome(
                        worker_id,
                        succeeded=False,
                        error=error,
                        quota_limit=False,
                        cancelled=False,
                    )
                with self._lock:
                    job = self._jobs.get(job_id)
                    if job is not None and job.state == "claimed" and job.owner == worker_id and job.owner_token_id == token_id:
                        job.insufficient_workers.add(worker_id)
                        job.state = "pending"
                        job.owner = None
                        job.owner_token_id = None
                        job.reservation = None
                        job.account_binding = None
                        job.phase = ""
                        job.message = ""
                        job.changed.set()
                        return "requeued"
        return self.answer(worker, job_id, state="failed", error=error, ambiguous=False, quota_limit=quota_limit)

    def fail_and_requeue_on_limit(self, worker: dict, job_id: str, error: str) -> str:
        """Mark bound account exhausted on quota error and re-offer job if another worker can take it."""
        return self._requeue_if_alternative_ready(worker, job_id, error, quota_limit=True)

    def fail_and_requeue_on_rejection(self, worker: dict, job_id: str, error: str) -> str:
        """Record breaker failure on synchronous Flow rejection and re-offer if another worker is ready."""
        return self._requeue_if_alternative_ready(worker, job_id, error, quota_limit=False)

    def forget(self, job: WorkerJob) -> None:
        with self._lock:
            self._jobs.pop(job.job_id, None)

    def report(self, worker: dict, body: dict) -> None:
        telemetry = body.get("telemetry")
        state = telemetry.get("state") if isinstance(telemetry, dict) else None
        # The workers' own live model listing (row 20261203-3): what the catalogue is served from.
        inventory = telemetry.get("inventory") if isinstance(telemetry, dict) else None
        if inventory is not None:
            inventory = model_inventory(inventory, worker["kind"], time.time())
        normalized = extension_accounts.worker_state(state, now=time.time()) if state is not None else None
        if "account" in body:
            observation = extension_accounts.account(body["account"], now=time.time())
            if normalized is not None and any(observation.get(key) != value for key, value in normalized.items()):
                raise ValueError("account and telemetry.state must report the same worker state")
            self.observe_account(worker, body["account"])
        mid, mname = _extract_machine_info(body, telemetry)
        self.seen(
            worker,
            telemetry,
            extension_version=_extract_extension_version(body, telemetry),
            machine_id=mid,
            machine_name=mname,
        )
        if normalized is not None:
            with admin_session._lock, self._lock:
                if not _current_worker(worker, _rows()):
                    raise PermissionError("worker token revoked")
                entry = self._entry(worker)
                previous = entry.get("state")
                if previous is None or normalized["observed_at"] > previous["observed_at"]:
                    entry["state"], entry["state_received_at"] = normalized, time.time()
            if "account" not in body:
                _maybe_alert_sign_in(
                    worker["worker_id"],
                    worker_id=worker["worker_id"],
                    provider=None,
                    account_id=None,
                    sign_in=normalized.get("sign_in"),
                    attention=bool(normalized.get("attention")),
                )
        if inventory is not None:
            with admin_session._lock, self._lock:
                if not _current_worker(worker, _rows()):
                    raise PermissionError("worker token revoked")
                entry = self._entry(worker)
                if worker["kind"] == "all":
                    buckets = entry.setdefault("model_inventories", {})
                    for mod in _INVENTORY_KINDS:
                        subset = tuple(m for m in inventory["models"] if m.get("modality") == mod)
                        if subset:
                            prev = buckets.get(mod)
                            if prev is None or inventory["observed_at"] >= prev["observed_at"]:
                                buckets[mod] = {
                                    "observed_at": inventory["observed_at"],
                                    "received_at": inventory["received_at"],
                                    "models": subset,
                                }
                else:
                    previous = entry.get("model_inventory")
                    if previous is None or inventory["observed_at"] >= previous["observed_at"]:
                        entry["model_inventory"] = inventory

    def observe_account(self, worker: dict, value: Any) -> None:
        from . import runtime

        now = time.time()
        observation = extension_accounts.account(value, now=now)
        with admin_session._lock, self._lock:
            if not _current_worker(worker, _rows()):
                raise PermissionError("this worker token was revoked before observation")
            runtime.store.extension_account_observe(worker["worker_id"], worker["_token_id"],
                                                    observation, now=now)
            entry = self._entry(worker)
            previous_account, previous_state = entry.get("account"), entry.get("state")
            if previous_account is None or observation["observed_at"] > previous_account["observed_at"]:
                entry["account"] = observation
            if previous_state is None or observation["observed_at"] > previous_state["observed_at"]:
                entry["state"], entry["state_received_at"] = observation, now
        _maybe_alert_sign_in(
            f"{observation['provider']}:{observation['account_id']}",
            worker_id=worker["worker_id"],
            provider=observation.get("provider"),
            account_id=observation.get("account_id"),
            sign_in=observation.get("sign_in"),
            attention=bool(observation.get("attention")),
        )
        if observation.get("provider"):
            _check_free_tier_exhausted(str(observation["provider"]))

    def _free_worker_ready(self, rows: dict[str, dict], *, job: WorkerJob, provider: str,
                           now: float, exclude_worker_id: str,
                           required_credits: float | None = None,
                           quote_unit: str | None = None) -> bool:
        """True when an online, dispatch-enabled free worker can still pay for `job`."""
        from . import runtime

        for other_id, other_entry in list(self.workers.items()):
            if other_id == exclude_worker_id or other_id in job.insufficient_workers:
                continue
            if not _current_worker(other_entry, rows):
                continue
            other_row = rows.get(other_entry.get("_token_id")) or {}
            if (other_row.get("billing_tier") or "free") != "free":
                continue
            if other_row.get("dispatch_enabled") is not True:
                continue
            if not _worker_allows_kind(other_entry.get("kind"), job.kind):
                continue
            if job.kind == "audio" and not self._audio_member(other_entry, job.payload, now):
                continue
            other_account = other_entry.get("account")
            if not other_account or other_account.get("provider") != provider:
                continue
            other_state = other_entry.get("state", other_account)
            other_rev = other_row.get("control_revision")
            if other_rev is not None and other_state.get("control_revision") != other_rev:
                continue
            if _breaker_is_open(other_id, now=now):
                continue
            if (other_state.get("connection") != "connected"
                    or other_state.get("sign_in") != "signed_in"
                    or other_state.get("readiness") != "ready"
                    or not other_state.get("enabled")
                    or other_state.get("paused")
                    or not 0 <= now - float(other_state.get("observed_at") or 0) < online_seconds()):
                continue
            blocked, available = runtime.store.extension_account_available(
                other_id, provider, other_account["account_id"],
                quote_unit=quote_unit, now=now, max_age=online_seconds(),
            )
            if blocked:
                continue
            if available is not None:
                if required_credits is not None:
                    if available + 1e-9 < required_credits:
                        continue
                elif available <= 0:
                    continue
            return True
        return False

    def claim(self, worker: dict, inventory: dict | None = None, quote: dict | None = None) -> WorkerJob | None:
        """A paid handoff is durable and account-reserved before the worker can execute it."""
        from . import runtime
        from .store import ExtensionAccountRefused

        # A 0-credit hold (free Flow image rejected with error 7) never blocks a worker.
        try:
            runtime.store.extension_account_settle_zero_holds()
        except Exception:  # pragma: no cover - never let housekeeping fail a poll
            pass
        with admin_session._lock, self._lock:
            rows = _rows()
            if not _current_worker(worker, rows):
                raise PermissionError("this worker token was revoked before assignment")
            entry = self._entry(worker)
            entry.pop("quote_required", None)
            if worker["kind"] == "audio":
                entry["audio_inventory"] = inventory or {}
            elif worker["kind"] == "all" and inventory is not None:
                entry["audio_inventory"] = inventory
            for job in self._jobs.values():
                if job.owner == worker["worker_id"] and job.state == "claimed":
                    if not _worker_allows_kind(worker["kind"], job.kind):
                        return None
                    # Polling never re-authorizes execution, even on the same token.
                    raise ValueError("WORKER_BUSY: this worker already has an active job; report progress or its result")
            if rows[worker["_token_id"]].get("dispatch_enabled") is not True:
                return None
            now = time.time()
            if _breaker_is_open(worker["worker_id"], now=now):
                return None
            worker_tier = rows[worker["_token_id"]].get("billing_tier") or "free"
            machine_id = entry.get("machine_id") or rows[worker["_token_id"]].get("machine_id")
            stagger = machine_flow_stagger_seconds()
            account = entry.get("account")
            if not account:
                return None
            state = entry.get("state", account)
            revision = rows[worker["_token_id"]].get("control_revision")
            if revision is not None and state.get("control_revision") != revision:
                return None
            # nextEligibleAt is the provider's **paid-work** cooldown; a zero-priced job spends
            # nothing and must not be held back by it (owner rule: "if it's free, just run").
            # pacing_cooldown_until is the post-job human-pacing / error-7 backoff and applies
            # uniformly to free images as well as paid videos.
            free = bool(quote) and float(quote.get("value") or 0) == 0
            pacing_cooldown = state.get("pacing_cooldown_until")
            if (state["connection"] != "connected" or state["sign_in"] != "signed_in"
                    or state["readiness"] != "ready" or not state["enabled"] or state["paused"]
                    or state["activity"] not in ("idle", "waiting")
                    or not 0 <= now - state["observed_at"] < online_seconds()
                    or (pacing_cooldown is not None and pacing_cooldown > now)
                    or (not free and (state["next_eligible_at"] is None or state["next_eligible_at"] > now))):
                return None
            for job in sorted(self._jobs.values(), key=lambda j: j.created_at):
                if job.state != "pending" or not _worker_allows_kind(worker["kind"], job.kind):
                    continue
                if worker["worker_id"] in job.insufficient_workers:
                    continue
                if job.kind == "audio" and not self._audio_member(entry, job.payload, now):
                    continue
                provider = job.payload.get("provider", "flow" if job.kind in ("video", "image") else None)
                if account["provider"] != provider or not job.gateway_job_id:
                    continue
                if provider == "flow" and machine_id and stagger > 0:
                    last_at = self._machine_last_claim_at.get(machine_id)
                    if last_at is not None and 0 <= now - last_at < stagger:
                        continue
                quota = runtime.store.extension_account_quota_status(
                    account["provider"], account["account_id"], now=now,
                )
                is_free_quote = quote is not None and float(quote.get("value") or 0) == 0
                if quota.get("is_exhausted") and not is_free_quote:
                    # Exhausted accounts stay unavailable for paid work until reset/upgrade,
                    # while zero-priced models (e.g. BELUGA Flow images) can still quote/run.
                    if not (quote is None and job.kind == "image" and provider == "flow"):
                        continue
                digest = extension_accounts.payload_sha256(job.payload)
                matched_quote = (
                    quote is not None
                    and quote["payload_sha256"] == digest
                    and quote["provider"] == account["provider"]
                    and quote["account_id"] == account["account_id"]
                )
                if quote is not None and quote["payload_sha256"] == digest:
                    job.known_quote_value = float(quote["value"])
                    job.known_quote_unit = quote.get("unit")
                req_credits = float(quote["value"]) if matched_quote else job.known_quote_value
                req_unit = quote.get("unit") if matched_quote else job.known_quote_unit
                defer_unquoted = req_credits is None and not (job.kind == "image" and provider == "flow")
                if (worker_tier == "paid"
                        and (defer_unquoted or (req_credits is not None and req_credits > 0))
                        and self._free_worker_ready(
                            rows, job=job, provider=provider, now=now,
                            exclude_worker_id=worker["worker_id"],
                            required_credits=req_credits, quote_unit=req_unit)):
                    continue
                if quote is None:
                    entry["quote_required"] = {"job": job.payload, "payloadSha256": digest,
                                               "executionAuthorized": False}
                    return None
                if not matched_quote:
                    continue
                try:
                    reservation = runtime.store.extension_account_reserve(
                        worker["worker_id"], worker["_token_id"], job_id=job.gateway_job_id,
                        worker_job_id=job.job_id, payload_sha256=digest, quote=quote,
                        now=now, max_age=online_seconds())
                except ExtensionAccountRefused as exc:
                    if exc.code == "ACCOUNT_CREDITS":
                        job.insufficient_workers.add(worker["worker_id"])
                        job.known_quote_value = float(quote["value"])
                        job.known_quote_unit = quote.get("unit")
                    raise
                if reservation is None:
                    return None
                job.account_binding = {"provider": account["provider"], "accountId": account["account_id"]}
                job.reservation = {"payloadSha256": digest, "value": quote["value"], "unit": quote["unit"]}
                job.state, job.owner = "claimed", worker["worker_id"]
                job.owner_token_id = worker["_token_id"]
                job.last_heard = job.claimed_at = now
                if provider == "flow" and machine_id:
                    self._machine_last_claim_at[machine_id] = now
                job.changed.set()
                return job
        return None

    def owned(self, worker: dict, job_id: str) -> WorkerJob | None:
        with self._lock:
            job = self._jobs.get(job_id)
            return job if (job is not None and job.owner == worker["worker_id"]
                           and _worker_allows_kind(worker.get("kind"), job.kind)
                           and job.owner_token_id == worker["_token_id"]) else None

    def jobs_of(self, worker_id: str) -> tuple[dict | None, list[str]]:
        """`(current_job, held_job_ids)` for the status page; what the Gateway still holds in memory."""
        with self._lock:
            mine = [j for j in self._jobs.values() if j.owner == worker_id]
            current = next(({"jobId": j.job_id, "phase": j.phase or None, "message": j.message or None,
                             "claimed_at": j.claimed_at, "last_heard_at": j.last_heard}
                            for j in mine if j.state == "claimed"), None)
            return current, sorted(j.job_id for j in mine if _job_counts_as_held(j))

    def depth(self, kind: str) -> int:
        with self._lock:
            return sum(1 for j in self._jobs.values()
                       if _worker_allows_kind(kind, j.kind) and j.state == "pending")


broker = _Broker()


def reset_for_tests() -> None:
    from . import fleet_alerts

    broker.reset()
    with _state_lock:
        _sign_in_alert_state.clear()
        _machine_online_state.clear()
        _free_tier_exhausted_state.clear()
    fleet_alerts.reset_for_tests()


def reported_models(provider_id: str) -> list[dict] | None:
    """The union of online workers' reported models for one extension provider, or `None`.

    `None` means no online worker has reported a live inventory, and only then do the copied
    snapshot files (`extension_video_models.json`, `extension_image_models.json`) keep their
    role as the no-worker fallback. Once a report exists it is the whole truth for that provider:
    a model the report does not list is not offered, whatever the file says (row 20261203-3).
    """
    kind = INVENTORY_PROVIDERS.get(str(provider_id or ""))
    return broker.reported_models(kind) if kind else None


def reported_model(provider_id: str, model_id: str) -> dict | None:
    model_id = str(model_id or "").strip("/")
    return next((m for m in reported_models(provider_id) or () if m["id"] == model_id), None)


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------
router = APIRouter()
_NOT_FOUND = JSONResponse({"detail": "Not Found"}, status_code=404)


def _refusal(status: int, code: str, detail: str) -> JSONResponse:
    return JSONResponse({"ok": False, "code": code, "detail": detail}, status_code=status)


def _worker(authorization: str | None) -> dict | JSONResponse:
    if not enabled():
        return _NOT_FOUND
    worker = bearer_worker(authorization)
    if worker is None or worker.get("kind") not in KINDS:
        return _refusal(401, "WORKER_TOKEN_REFUSED", "this worker token is not recognised")
    return worker


async def _json(request: Request) -> dict:
    try:
        body = await request.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _settle_account(worker_id: str | None, token_id: str | None, job_id: str, outcome: str) -> None:
    from . import runtime

    if worker_id and token_id:
        runtime.store.extension_account_settle(worker_id, token_id, job_id,
                                               outcome=outcome, now=time.time())


def _gateway_version() -> str | None:
    try:
        from . import __version__
        return str(__version__)
    except Exception:  # pragma: no cover
        return None


def worker_control(worker: dict) -> dict:
    row = _rows().get(worker["_token_id"], {})
    ctrl = {"credentialGeneration": row.get("credential_generation"),
            "dispatchEnabled": row.get("dispatch_enabled") is True,
            "closeRequested": row.get("close_requested") is True,
            "revision": row.get("control_revision"), "requestedAt": row.get("control_requested_at"),
            "pacing": row.get("pacing", {"minSeconds": 5, "maxSeconds": 15}),
            # So the extension panel can show which Gateway build it is paired with.
            "gatewayVersion": _gateway_version()}
    entry = broker.workers.get(worker.get("worker_id") or "")
    acct = entry.get("account") if isinstance(entry, dict) else None
    if isinstance(acct, dict) and acct.get("provider") and acct.get("account_id"):
        try:
            from . import runtime

            q = runtime.store.extension_account_quota_status(acct["provider"], acct["account_id"])
            ctrl["quota"] = {
                "state": q["quota_state"],
                "cadence": q["quota_cadence"],
                "resetAt": q["reset_at"],
                "exhaustedAt": q["exhausted_at"],
                "exhaustedReason": q["exhausted_reason"],
                "probeIntervalSeconds": QUOTA_EXHAUSTED_PROBE_SECONDS,
                "recheckRequestedAt": q["recheck_requested_at"],
            }
        except Exception:  # noqa: BLE001 - runtime store absent in isolated tests
            pass
    return ctrl


async def _account_body(request: Request) -> dict:
    limit, raw = audio_inventory_max_bytes(), bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > limit:
            raise OverflowError(f"the complete worker claim/telemetry exceeds the {limit} byte limit")
        raw.extend(chunk)
    try:
        body = json.loads(raw)
    except (ValueError, RecursionError):
        raise ValueError("invalid worker JSON") from None
    if not isinstance(body, dict):
        raise ValueError("worker body must be an object")
    return body


def _manager(authorization: str | None) -> dict | JSONResponse:
    if not enabled():
        return _NOT_FOUND
    identity = bearer_worker(authorization)
    if identity is None or identity.get("kind") != "manager":
        return _refusal(401, "MANAGER_TOKEN_REFUSED", "a paired scoped manager token is required")
    return identity


def _connection_state(*, has_live_token: bool, state: dict | None, received_at: float | None,
                      control: dict | None, active: object, held: object, durable_busy: object,
                      now: float) -> str:
    """The one shared connection state (owner/G1): first match wins, in this order.

    The Relay row and the extension panel display this word; neither re-derives it. `state` is the
    last account observation; `tab`/`project` are optional facts a newer Relay sends (an older one
    leaves them None and the state falls through to the remaining checks).
    """
    if not has_live_token:
        return "not_paired"
    if state is None or received_at is None:
        return "not_connected"
    age = online_seconds()
    if not (0 <= now - float(state.get("observed_at") or 0) < age
            and 0 <= now - float(received_at) < age):
        return "offline"
    tab = state.get("tab")
    if state.get("connection") != "connected":
        return "no_flow_tab"
    if tab == "home" and not state.get("project"):
        return "no_project"
    if ((control or {}).get("dispatchEnabled") is not True
            or (control or {}).get("closeRequested") is True
            or state.get("paused") is True):
        return "paused"
    if held or durable_busy or state.get("attention") is True:
        return "needs_review"
    eligible = state.get("next_eligible_at")
    if eligible is not None and float(eligible) > now:
        return "waiting_turn"
    if active:
        return "working"
    return "connected"


def connection_state_for(worker: dict, *, now: float | None = None) -> str:
    """The state for one worker token, used by the health and telemetry replies."""
    from . import runtime

    now = time.time() if now is None else now
    with admin_session._lock, broker._lock:
        rows = _rows()
        entry = broker.workers.get(worker["worker_id"], {})
        current = _current_worker(worker, rows)
        state = entry.get("state") if current else None
        received = entry.get("state_received_at") if current else None
        control = worker_control(worker)
        mine = [j for j in broker._jobs.values() if j.owner == worker["worker_id"]]
        active = next((j.job_id for j in mine if j.state == "claimed"), None)
        held = any(_job_counts_as_held(j) for j in mine)
        durable_busy = runtime.store.extension_account_worker_busy(worker["worker_id"])
    return _connection_state(has_live_token=True, state=state, received_at=received, control=control,
                             active=active, held=held, durable_busy=durable_busy, now=now)


def manager_view(worker_ids: list[str]) -> dict:
    from . import runtime

    now, scope = time.time(), set(worker_ids)
    accounts = []
    for observed in runtime.store.extension_account_status(now=now, max_age=online_seconds()):
        if not scope.intersection(observed["workers"]):
            continue
        accounts.append({**{key: value for key, value in observed.items() if key != "bindings"},
                         "workers": sorted(scope.intersection(observed["workers"]))})
    workers = []
    breakers = _all_breakers(now=now)
    try:
        stored_machines = runtime.store.extension_worker_machines_all()
    except Exception:  # noqa: BLE001
        stored_machines = {}
    with admin_session._lock, broker._lock:
        rows = _rows()
        for worker_id in sorted(scope):
            row = next((r for r in reversed(list(rows.values())) if r["worker_id"] == worker_id
                        and r["kind"] in KINDS and not r.get("revoked_at")), None)
            entry = broker.workers.get(worker_id, {})
            current_entry = row is not None and _current_worker(entry, rows)
            state = entry.get("state") if current_entry else None
            received = entry.get("state_received_at") if current_entry else None
            fresh = bool(state and received is not None
                         and 0 <= now - state["observed_at"] < online_seconds()
                         and 0 <= now - received < online_seconds())
            control = {"credentialGeneration": row.get("credential_generation") if row else None,
                       "dispatchEnabled": bool(row and row.get("dispatch_enabled") is True),
                       "billingTier": (row.get("billing_tier") or "free") if row else "free",
                       "closeRequested": bool(row and row.get("close_requested") is True),
                       "revision": row.get("control_revision") if row else None,
                       "requestedAt": row.get("control_requested_at") if row else None,
                       "pacing": row.get("pacing", {"minSeconds": 5, "maxSeconds": 15}) if row else None}
            mine = [j for j in broker._jobs.values() if j.owner == worker_id]
            active = next(({"jobId": j.job_id, "phase": j.phase or None,
                            "claimed_at": j.claimed_at, "last_heard_at": j.last_heard}
                           for j in mine if j.state == "claimed"), None)
            held = sorted(j.job_id for j in mine if _job_counts_as_held(j))
            durable_busy = runtime.store.extension_account_worker_busy(worker_id)
            observed_account = entry.get("account") if current_entry else None
            meta = stored_machines.get(worker_id) or {}
            machine_id = (entry.get("machine_id") if current_entry else None) or (row.get("machine_id") if row else None) or meta.get("machine_id")
            machine_name = (entry.get("machine_name") if current_entry else None) or (row.get("machine_name") if row else None) or meta.get("machine_name")
            workers.append({"worker_id": worker_id, "kind": row.get("kind") if row else None,
                            "has_live_token": row is not None, "control": control,
                            "machine_id": machine_id,
                            "machine_name": machine_name,
                            "circuit_breaker": breakers.get(worker_id, _default_breaker()),
                            "connectionState": _connection_state(
                                has_live_token=row is not None, state=state, received_at=received,
                                control=control, active=active, held=bool(held),
                                durable_busy=durable_busy, now=now),
                            "state": state, "receivedAt": received, "fresh": fresh,
                            "current_job": active, "held_jobs": held, "durableBusy": durable_busy,
                            "safeToClose": bool(fresh and control["credentialGeneration"]
                                and not control["dispatchEnabled"]
                                and control["revision"] and state["paused"] and state.get("paused_observed") is True
                                and state["activity"] in ("idle", "cooling", "resting", "waiting")
                                and state["control_revision"] == control["revision"]
                                and active is None and not held and not durable_busy),
                            "accountBinding": {"provider": observed_account["provider"],
                                               "accountId": observed_account["account_id"]} if observed_account else None})
    return {"schema": 1, "receivedAt": now, "maxAgeSeconds": online_seconds(),
            "workers": workers, "accounts": accounts}


@router.get("/api/workers/manager")
def workers_manager(authorization: str | None = Header(default=None)):
    manager = _manager(authorization)
    if isinstance(manager, JSONResponse):
        return manager
    return manager_view(manager["worker_ids"])


@router.post("/api/workers/manager/control")
async def workers_manager_control(request: Request, authorization: str | None = Header(default=None)):
    manager = _manager(authorization)
    if isinstance(manager, JSONResponse):
        return manager
    try:
        body = await _account_body(request)
        worker_ids = body.get("worker_ids")
        if (not isinstance(worker_ids, list) or not worker_ids or len(worker_ids) > 128
                or any(not isinstance(w, str) or w not in manager["worker_ids"] for w in worker_ids)):
            return _refusal(403, "MANAGER_SCOPE_REFUSED", "control only the exact paired worker scope")
        dispatch, close = body.get("dispatchEnabled"), body.get("closeRequested", False)
        pacing_only = "pacing" in body and "dispatchEnabled" not in body and "closeRequested" not in body
        if not pacing_only and (type(dispatch) is not bool or type(close) is not bool or (close and dispatch)):
            raise ValueError("control needs dispatchEnabled boolean or pacing only; close requires dispatch disabled")
        selected_pacing = extension_accounts.pacing(body["pacing"]) if "pacing" in body else None
        with admin_session._lock:
            rows = _rows()
            if not _current_worker(manager, rows):
                return _refusal(401, "MANAGER_TOKEN_REFUSED", "this manager token was revoked")
            revision, requested = uuid.uuid4().hex, time.time()
            for row in rows.values():
                if row["worker_id"] in worker_ids and row["kind"] in KINDS and not row.get("revoked_at"):
                    if not pacing_only:
                        row.update(dispatch_enabled=dispatch, close_requested=close)
                    row.update(control_revision=revision, control_requested_at=requested)
                    if selected_pacing is not None:
                        row["pacing"] = selected_pacing
            admin_session._write(_tokens_path(), {"workers": rows})
    except ValueError as exc:
        return _refusal(422, "MANAGER_CONTROL_INVALID", str(exc))
    except OverflowError as exc:
        return _refusal(413, "MANAGER_CONTROL_INVALID", str(exc))
    return manager_view(manager["worker_ids"])


@router.post("/api/workers/telemetry")
async def workers_telemetry(request: Request, authorization: str | None = Header(default=None)):
    worker = _worker(authorization)
    if isinstance(worker, JSONResponse):
        return worker
    try:
        body = await _account_body(request)
        if body.get("workerId") != worker["worker_id"] or not _worker_allows_kind(worker["kind"], body.get("kind")):
            return _refusal(403, "WORKER_MISMATCH", "this token belongs to another worker or kind")
        broker.report(worker, body)
    except ValueError as exc:
        return _refusal(422, "ACCOUNT_OBSERVATION_INVALID", str(exc))
    except OverflowError as exc:
        return _refusal(413, "ACCOUNT_OBSERVATION_INVALID", str(exc))
    except PermissionError:
        return _refusal(401, "WORKER_TOKEN_REFUSED", "this worker token was revoked")
    return {"ok": True, "receivedAt": time.time(), "control": worker_control(worker),
            "connectionState": connection_state_for(worker)}


@router.get("/api/workers/health")
def workers_health(authorization: str | None = Header(default=None)):
    worker = _worker(authorization)
    if isinstance(worker, JSONResponse):
        return worker
    broker.seen(worker)
    age = online_seconds()
    return {"ok": True, "workerId": worker["worker_id"], "kind": worker["kind"],
            "maxResultBytes": MAX_RESULT_BYTES, "leaseSeconds": lease_seconds(),
            "onlineSeconds": age, "audioInventoryMaxAgeSeconds": age,
            "audioInventoryMaxBytes": audio_inventory_max_bytes(),
            "accountSchema": 1, "accountMaxAgeSeconds": age,
            "claimMaxBytes": audio_inventory_max_bytes(), "control": worker_control(worker),
            "connectionState": connection_state_for(worker)}


@router.post("/api/workers/claim")
async def workers_claim(request: Request, authorization: str | None = Header(default=None)):
    worker = _worker(authorization)
    if isinstance(worker, JSONResponse):
        return worker
    inventory = None
    if worker["kind"] == "audio":
        broker.clear_inventory(worker["worker_id"], worker["_token_id"])
    try:
        body = await _account_body(request)
        if worker["kind"] == "audio":
            inventory = audio_inventory(body.get("audioInventory", {"schema": 1, "providers": {}}), time.time())
        elif worker["kind"] == "all" and "audioInventory" in body:
            inventory = audio_inventory(body["audioInventory"], time.time())
        elif "audioInventory" in body:
            raise ValueError("audioInventory requires an audio token")
    except ValueError as exc:
        return _refusal(422, "WORKER_INVENTORY_INVALID", str(exc))
    except OverflowError as exc:
        return _refusal(413, "WORKER_INVENTORY_INVALID", str(exc))
    if str(body.get("workerId") or "") != worker["worker_id"] or not _worker_allows_kind(worker["kind"], body.get("kind")):
        return _refusal(403, "WORKER_MISMATCH", "this token belongs to another worker or kind")
    try:
        broker.report(worker, body)
        selected_quote = extension_accounts.quote(body.get("quote"), now=time.time())
        if selected_quote is not None and "account" not in body:
            raise ValueError("an executable claim needs its actual account observation in the same request")
        job = broker.claim(worker, inventory, selected_quote)
    except PermissionError:
        return _refusal(401, "WORKER_TOKEN_REFUSED", "this worker token was revoked before assignment")
    except ValueError as exc:
        return _refusal(409, "ACCOUNT_CLAIM_REFUSED", str(exc))
    if job is None:
        preview = broker.workers.get(worker["worker_id"], {}).get("quote_required")
        if preview:
            return {"job": None, "quoteRequired": preview, "control": worker_control(worker)}
        return Response(status_code=204)
    return {"job": job.payload, "accountBinding": job.account_binding,
            "reservation": job.reservation, "control": worker_control(worker)}


@router.post("/api/workers/jobs/{job_id}/progress")
async def workers_progress(job_id: str, request: Request,
                           authorization: str | None = Header(default=None)):
    worker = _worker(authorization)
    if isinstance(worker, JSONResponse):
        return worker
    try:
        body = await _account_body(request)
        broker.report(worker, body)
    except ValueError as exc:
        return _refusal(422, "ACCOUNT_OBSERVATION_INVALID", str(exc))
    except OverflowError as exc:
        return _refusal(413, "ACCOUNT_OBSERVATION_INVALID", str(exc))
    except PermissionError:
        return _refusal(401, "WORKER_TOKEN_REFUSED", "this worker token was revoked")
    if not broker.touch(worker, job_id, body.get("phase"), body.get("message")):
        return _refusal(404, "JOB_NOT_FOUND", "no job of this worker has that id")
    return {"ok": True}


def _held_row(worker: dict, job_id: str) -> dict | None:
    """The durable row whose **current** attempt is this worker's job, or `None`.

    Exact `upstream_job_id` only: an id that merely appears in an older attempt's log is not the
    job's answer any more, so a newer winner is never overwritten from here.
    """
    from . import runtime

    if (runtime.store.extension_account_has_reservation(worker["worker_id"], job_id)
            and runtime.store.extension_account_reservation(worker["worker_id"], worker["_token_id"], job_id) is None):
        return None
    wanted = upstream_id(worker["worker_id"], job_id)
    rows = runtime.store.jobs_for_upstream_batches([wanted])
    if worker["kind"] == "all":
        return next((row for row in rows if row.get("upstream_job_id") == wanted
                     and row.get("modality") in ("image", "video", "tts")), None)
    modality = "tts" if worker["kind"] == "audio" else worker["kind"]
    return next((row for row in rows if row.get("upstream_job_id") == wanted
                 and row.get("modality") == modality), None)


@router.post("/api/workers/jobs/{job_id}/fail")
async def workers_fail(job_id: str, request: Request,
                       authorization: str | None = Header(default=None)):
    worker = _worker(authorization)
    if isinstance(worker, JSONResponse):
        return worker
    try:
        body = await _account_body(request)
        broker.report(worker, body)
    except ValueError as exc:
        return _refusal(422, "ACCOUNT_OBSERVATION_INVALID", str(exc))
    except OverflowError as exc:
        return _refusal(413, "ACCOUNT_OBSERVATION_INVALID", str(exc))
    except PermissionError:
        return _refusal(401, "WORKER_TOKEN_REFUSED", "this worker token was revoked")
    # Only `false` exactly is a definite failure: anything else may have spent credits.
    ambiguous = body.get("ambiguous") is not False
    error = str(body.get("error") or "the worker reported a failure")[:500]
    quota_limit = body.get("limit") is True or bool(_QUOTA_ERROR_RE.search(error))
    flow_rejection = bool(_FLOW_ERROR_7_RE.search(error))
    cancelled = _is_cancelled_failure(body, error, worker["worker_id"], job_id)
    if not ambiguous and quota_limit:
        outcome = broker.fail_and_requeue_on_limit(worker, job_id, error)
        if outcome == "requeued":
            return {"ok": True, "requeued": True}
    elif not ambiguous and flow_rejection:
        outcome = broker.fail_and_requeue_on_rejection(worker, job_id, error)
        if outcome == "requeued":
            return {"ok": True, "requeued": True}
    else:
        outcome = broker.answer(
            worker,
            job_id,
            state="failed",
            error=error,
            ambiguous=ambiguous,
            quota_limit=quota_limit,
            cancelled=cancelled,
        )
    if outcome == "missing":
        return _refusal(404, "JOB_NOT_FOUND", "no job of this worker has that id")
    if outcome == "taken":
        return {"ok": True, "ignored": True}   # a definite answer already settled this job
    if outcome != "late":
        return {"ok": True}
    row = _held_row(worker, job_id)
    if row is None:
        return _refusal(404, "JOB_NOT_FOUND", "no job of this worker has that id")
    if ambiguous:
        _record_worker_job_outcome(
            worker["worker_id"],
            succeeded=False,
            error=error,
            quota_limit=quota_limit,
            cancelled=cancelled,
        )
        return {"ok": True, "held": True}   # still unknown: the hold stays, never replayed
    # The answer the hold was waiting for: nothing was charged. `JobStore.fail` settles a hold
    # and leaves any other verdict (a success, a cancel, a closed hold) as it was.
    from . import runtime

    runtime.store.fail(row["id"], code="PROVIDER_FAILED", detail=error, retryable=False)
    _settle_account(worker["worker_id"], worker["_token_id"], job_id, "failed")
    _record_worker_job_outcome(
        worker["worker_id"],
        succeeded=False,
        error=error,
        quota_limit=quota_limit,
        cancelled=cancelled,
    )
    held = broker.get(job_id)
    if held is not None:
        broker.forget(held)
    return {"ok": True, "settled": True}


@router.post("/api/workers/jobs/{job_id}/result")
async def workers_result(job_id: str, mediaType: str = Form(default=""),
                         creditsAfter: str = Form(default=""),
                         file: UploadFile | None = File(default=None),
                         authorization: str | None = Header(default=None)):
    worker = _worker(authorization)
    if isinstance(worker, JSONResponse):
        return worker
    # Optional, the telemetry `credits` shape ({value, source, observedAt}) as a JSON form field.
    try:
        credits_after = json.loads(creditsAfter) if creditsAfter else None
    except ValueError:
        credits_after = None
    broker.seen(worker, {"credits": credits_after})
    media_type = mediaType.split(";")[0].strip().lower()
    expected_kind = worker["kind"]
    if expected_kind == "all":
        live_job = broker.owned(worker, job_id)
        if live_job is not None:
            expected_kind = live_job.kind
        else:
            held_row = _held_row(worker, job_id)
            if held_row is not None:
                mod = held_row.get("modality")
                expected_kind = "audio" if mod == "tts" else mod
            else:
                expected_kind = None
    allowed_prefixes = (f"{expected_kind}/",) if expected_kind in ("image", "video", "audio") else ("image/", "video/", "audio/")
    if file is None or not any(media_type.startswith(p) for p in allowed_prefixes):
        label = expected_kind or "image/video/audio"
        return _refusal(422, "RESULT_INVALID",
                        f"a result needs `file` and a stated {label}/* `mediaType`")
    content = await file.read(MAX_RESULT_BYTES + 1)
    if len(content) > MAX_RESULT_BYTES:
        return _refusal(413, "RESULT_TOO_LARGE", f"a result may be at most {MAX_RESULT_BYTES} bytes")
    if not content:
        return _refusal(422, "RESULT_INVALID", "the uploaded file is empty")
    outcome = broker.answer(worker, job_id, state="succeeded", content=content, media_type=media_type)
    if outcome == "missing":
        return _refusal(404, "JOB_NOT_FOUND", "no job of this worker has that id")
    if outcome == "taken":
        return {"ok": True, "ignored": True}   # a definite answer already settled this job
    if outcome != "late":
        return {"ok": True}
    # A late answer for a job the Gateway is holding: adopt it into the held row (first result
    # wins, `worker.settle_result`), so finished paid work is never thrown away.
    from . import runtime, worker as worker_module
    from .adapters.base import BackendError, BackendResult

    row = _held_row(worker, job_id)
    if row is None:
        return _refusal(404, "JOB_NOT_FOUND", "no job of this worker has that id")
    try:
        worker_module.settle_result(row["id"], BackendResult(content=content, media_type=media_type),
                                    runtime.store)
    except BackendError as exc:   # the same artifact check a live result meets
        return _refusal(422, "RESULT_INVALID", str(exc))
    _settle_account(worker["worker_id"], worker["_token_id"], job_id, "succeeded")
    _record_worker_job_outcome(worker["worker_id"], succeeded=True)
    held = broker.get(job_id)
    if held is not None:
        broker.forget(held)
    return {"ok": True, "adopted": True}


def upstream_id(worker_id: str, job_id: str) -> str:
    """The checkpoint a claimed job carries: who has it and under which id. No secret in it."""
    return f"ext:{worker_id}:{job_id}"


def _job_counts_as_held(job: "WorkerJob") -> bool:
    """A held or ambiguous-failed job blocks its worker only if it could have spent credits.

    A job reserved at 0 credits (free Flow image) cannot double-spend, so an error-7 reject on it
    must not flip the worker to Needs review.
    """
    if not (job.state == "held" or (job.state == "failed" and job.ambiguous)):
        return False
    reserved = (job.reservation or {}).get("value")
    if reserved is not None:
        try:
            return float(reserved) > 0
        except (TypeError, ValueError):
            return True
    if job.known_quote_value is not None:
        return float(job.known_quote_value) > 0
    return True


def _worker_preflight(entry: dict) -> str:
    """Single concise readiness phrase for admin/Relay surfaces."""
    if not entry.get("has_live_token"):
        return "Unpaired"
    if (entry.get("circuit_breaker") or {}).get("open"):
        return "Circuit breaker open"
    if entry.get("last_seen_at") is None:
        return "Needs token"
    if not entry.get("online"):
        return "Offline"
    if entry.get("current_job"):
        return f"Working on {entry['current_job'].get('jobId', 'job')}"
    state = entry.get("state") or {}
    if state.get("sign_in") == "signed_out":
        return "Sign in to Flow"
    if entry.get("connectionState") == "offline":
        return "Offline — no open Flow tab is reporting"
    if entry.get("connectionState") == "no_flow_tab":
        return "No Flow tab — the extension is opening one"
    if entry.get("connectionState") == "no_project":
        return "No Flow project — the extension is opening one"
    control = entry.get("control") or {}
    if control.get("dispatchEnabled") is not True:
        return "Dispatch paused"
    if entry.get("held_jobs") or entry.get("connectionState") == "needs_review":
        return "Needs review"
    return "Ready"


def _fleet_audit(workers: list[dict[str, Any]], accounts: list[dict[str, Any]]) -> tuple[str | None, dict[str, Any]]:
    candidates = [
        (key, str(w["extension_version"]))
        for w in workers
        if w.get("has_live_token") and (key := _version_key(w.get("extension_version"))) is not None
    ]
    if not candidates:
        candidates = [
            (key, str(w["extension_version"]))
            for w in workers
            if (key := _version_key(w.get("extension_version"))) is not None
        ]
    latest_key, latest_version = max(candidates, key=lambda item: item[0]) if candidates else (None, None)
    for w in workers:
        w_key = _version_key(w.get("extension_version"))
        w["outdated_extension"] = bool(
            latest_key is not None and w_key is not None and w_key < latest_key and w.get("has_live_token")
        )
    seen_accounts: set[tuple[Any, Any]] = set()
    sign_in_attention: list[dict[str, Any]] = []
    for acct in accounts:
        key = (acct.get("provider"), acct.get("account_id"))
        if key in seen_accounts:
            continue
        seen_accounts.add(key)
        if acct.get("sign_in") != "signed_in" or acct.get("attention") is True:
            sign_in_attention.append({
                "provider": acct.get("provider"),
                "account_id": acct.get("account_id"),
                "sign_in": acct.get("sign_in"),
                "attention": bool(acct.get("attention")),
                "workers": list(acct.get("workers") or []),
            })
    outdated_workers = [str(w["worker_id"]) for w in workers if w.get("outdated_extension")]
    offline_or_no_tab_workers = [
        str(w["worker_id"])
        for w in workers
        if w.get("has_live_token") and (
            not w.get("online")
            or w.get("connectionState") in ("offline", "not_connected", "no_flow_tab", "no_project")
            or (w.get("state") or {}).get("connection") in ("disconnected", "offline")
        )
    ]
    open_breakers = [
        {
            "worker_id": str(w["worker_id"]),
            "consecutive_failures": int((w.get("circuit_breaker") or {}).get("consecutive_failures") or 0),
            "open_until": (w.get("circuit_breaker") or {}).get("open_until"),
            "last_error": (w.get("circuit_breaker") or {}).get("last_error"),
        }
        for w in workers
        if (w.get("circuit_breaker") or {}).get("open")
    ]
    return latest_version, {
        "latest_extension_version": latest_version,
        "sign_in_attention": sign_in_attention,
        "outdated_workers": outdated_workers,
        "offline_or_no_tab_workers": offline_or_no_tab_workers,
        "open_breakers": open_breakers,
    }


def _machines_summary(workers: list[dict[str, Any]], accounts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    sign_in_workers: set[str] = set()
    for acct in accounts:
        if acct.get("sign_in") != "signed_in" or acct.get("attention") is True:
            for wid in acct.get("workers") or []:
                sign_in_workers.add(str(wid))
    grouped: dict[str, dict[str, Any]] = {}
    for w in workers:
        mid = _clean_machine_field(w.get("machine_id"))
        if mid is None:
            continue
        mname = _clean_machine_field(w.get("machine_name"))
        bucket = grouped.setdefault(mid, {
            "machine_id": mid,
            "machine_name": mname or mid,
            "online": 0,
            "total": 0,
            "busy": 0,
            "sign_in_needed": 0,
            "outdated": 0,
            "breaker_open": 0,
        })
        if mname and bucket["machine_name"] == mid:
            bucket["machine_name"] = mname
        bucket["total"] += 1
        if w.get("online"):
            bucket["online"] += 1
        if w.get("current_job") or w.get("connectionState") == "working":
            bucket["busy"] += 1
        state = w.get("state") or {}
        if (
            str(w.get("worker_id")) in sign_in_workers
            or (state.get("sign_in") not in (None, "signed_in"))
            or state.get("attention") is True
        ):
            bucket["sign_in_needed"] += 1
        if w.get("outdated_extension"):
            bucket["outdated"] += 1
        if (w.get("circuit_breaker") or {}).get("open"):
            bucket["breaker_open"] += 1
    return sorted(grouped.values(), key=lambda m: (str(m["machine_name"]).lower(), str(m["machine_id"])))


def check_machine_offline_transitions(machines: list[dict[str, Any]]) -> None:
    """Emit `machine_offline` alert when a machine transitions from online to all-offline."""
    from . import fleet_alerts

    for m in machines:
        mid = m.get("machine_id")
        if not mid or int(m.get("total") or 0) <= 0:
            continue
        is_online = int(m.get("online") or 0) > 0
        with _state_lock:
            prev = _machine_online_state.get(mid)
            if is_online:
                _machine_online_state[mid] = True
                continue
            if prev is not True:
                continue
            _machine_online_state[mid] = False
        mname = m.get("machine_name") or mid
        fleet_alerts.notify_transition(
            "machine_offline",
            str(mid),
            f"Machine offline: {mname}",
            f"All {m['total']} worker(s) on {mname} ({mid}) stopped checking in.",
            details=m,
        )


def check_fleet_transitions() -> None:
    """Periodic hook (called by notifier tick) to detect machine offline transitions."""
    if not enabled():
        return
    try:
        from . import runtime

        cutoff = time.time() - online_seconds()
        stored_machines = runtime.store.extension_worker_machines_all()
        with admin_session._lock, broker._lock:
            rows = _rows()
            workers: list[dict[str, Any]] = []
            seen_ids: set[str] = set()
            for row in sorted(rows.values(), key=lambda r: r.get("created_at") or 0):
                if row.get("kind") == "manager" or row.get("revoked_at"):
                    continue
                wid = str(row.get("worker_id") or "")
                if not wid or wid in seen_ids:
                    continue
                seen_ids.add(wid)
                entry = broker.workers.get(wid) or {}
                meta = stored_machines.get(wid) or {}
                mid = entry.get("machine_id") or row.get("machine_id") or meta.get("machine_id")
                mname = entry.get("machine_name") or row.get("machine_name") or meta.get("machine_name")
                last_seen = entry.get("seen_at") if _current_worker(entry, rows) else None
                workers.append({
                    "worker_id": wid,
                    "machine_id": mid,
                    "machine_name": mname,
                    "online": (last_seen or 0) >= cutoff,
                    "current_job": None,
                    "state": entry.get("state"),
                    "outdated_extension": False,
                    "circuit_breaker": _default_breaker(),
                })
        machines = _machines_summary(workers, [])
        check_machine_offline_transitions(machines)
    except Exception:  # noqa: BLE001
        pass


def _verify_pairing_request(request: Request, authorization: str | None) -> JSONResponse | None:
    if not enabled():
        return _NOT_FOUND
    from . import pairing
    from .admin import guest_identity

    if guest_identity(request) is not None:
        return _refusal(403, "GUEST_NOT_ALLOWED", "A guest account may only use the Create page.")
    if not request_is_loopback(request):
        return _refusal(403, "PAIRING_LOOPBACK_ONLY", "Pairing works only on this Mac.")
    if not pairing.verify(authorization):
        return _refusal(401, "PAIRING_REFUSED",
                        "The pairing token is not valid. Read " + str(pairing.endpoint_path())
                        + " again; the Gateway rewrites it on launch.")
    return None


def _collect_workers_snapshot(*, include_local_tokens: bool = False) -> dict[str, Any]:
    """Build current worker rows, accounts, fleet audit, and grouped machine summaries."""
    from . import runtime

    now = time.time()
    cutoff = now - online_seconds()
    rows = _rows()
    _purge_stranded(rows)
    breakers = _all_breakers(now=now)
    try:
        stored_machines = runtime.store.extension_worker_machines_all()
    except Exception:  # noqa: BLE001
        stored_machines = {}
    known: dict[str, dict[str, Any]] = {}
    for row in sorted(rows.values(), key=lambda r: r.get("created_at") or 0):
        if row.get("kind") == "manager":
            continue
        entry = known.setdefault(row.get("worker_id"), {"worker_id": row.get("worker_id"),
                                                        "kind": row.get("kind"),
                                                        "has_live_token": False})
        entry["has_live_token"] = entry["has_live_token"] or not row.get("revoked_at")
        entry["created_at"], entry["revoked_at"] = row.get("created_at"), row.get("revoked_at")
        entry["kind"] = row.get("kind")
        entry["billing_tier"] = row.get("billing_tier") or "free"
        entry["extension_version"] = row.get("extension_version")
        if row.get("machine_id") is not None:
            entry["machine_id"] = row.get("machine_id")
        if row.get("machine_name") is not None:
            entry["machine_name"] = row.get("machine_name")
        if include_local_tokens and row.get("token"):
            entry["token"] = row.get("token")
    for worker_id, seen in list(broker.workers.items()):
        entry = known.setdefault(worker_id, {"worker_id": worker_id, "kind": seen.get("kind"),
                                             "has_live_token": False})
        entry.update(last_seen_at=seen.get("seen_at"), credits=seen.get("credits"))
        if seen.get("extension_version") is not None:
            entry["extension_version"] = seen.get("extension_version")
        if seen.get("machine_id") is not None:
            entry["machine_id"] = seen.get("machine_id")
        if seen.get("machine_name") is not None:
            entry["machine_name"] = seen.get("machine_name")
    for entry in known.values():
        wid = str(entry["worker_id"])
        meta = stored_machines.get(wid) or {}
        entry.setdefault("last_seen_at", None)
        entry.setdefault("credits", None)
        entry.setdefault("extension_version", None)
        entry.setdefault("billing_tier", "free")
        if not entry.get("machine_id") and meta.get("machine_id"):
            entry["machine_id"] = meta.get("machine_id")
        if not entry.get("machine_name") and meta.get("machine_name"):
            entry["machine_name"] = meta.get("machine_name")
        entry.setdefault("machine_id", None)
        entry.setdefault("machine_name", None)
        entry["circuit_breaker"] = breakers.get(wid, _default_breaker())
        entry["online"] = (entry["last_seen_at"] or 0) >= cutoff
        entry["queue_depth"] = broker.depth(entry.get("kind") or "")
        entry.setdefault("created_at", None)
        entry.setdefault("revoked_at", None)
        entry["current_job"], entry["held_jobs"] = broker.jobs_of(wid)
        if entry["kind"] in ("audio", "all"):
            entry["audio_inventory"] = broker.inventory_status(wid)
            if entry["kind"] == "audio":
                entry["audio_admission_ready"] = False
                entry["audio_admission_reason"] = "Discovery does not establish compatible model/voice pairs or required provider limits"
        if entry["kind"] in _INVENTORY_KINDS | {"all"}:
            entry["inventory"] = broker.model_inventory_status(wid)
    view = manager_view(list(known))
    controls = {entry["worker_id"]: entry for entry in view["workers"]}
    merged_workers = []
    for entry in sorted(known.values(), key=lambda e: str(e["worker_id"])):
        merged = {**entry, **controls.get(entry["worker_id"], {})}
        if not merged.get("machine_id") and entry.get("machine_id"):
            merged["machine_id"] = entry["machine_id"]
        if not merged.get("machine_name") and entry.get("machine_name"):
            merged["machine_name"] = entry["machine_name"]
        merged["preflight"] = _worker_preflight(merged)
        merged_workers.append(merged)
    latest_version, fleet_audit = _fleet_audit(merged_workers, view["accounts"])
    machines = _machines_summary(merged_workers, view["accounts"])
    return {
        "latest_extension_version": latest_version,
        "fleet_audit": fleet_audit,
        "machines": machines,
        "accounts": view["accounts"],
        "workers": merged_workers,
    }


def machines_health_snapshot() -> dict[str, Any]:
    """Return grouped extension worker machines and latest extension version for unified Mac health."""
    if not enabled():
        return {"enabled": False, "latest_extension_version": None, "machines": []}
    snap = _collect_workers_snapshot(include_local_tokens=False)
    return {
        "enabled": True,
        "latest_extension_version": snap["latest_extension_version"],
        "machines": snap["machines"],
    }


# --- the owner's controls -----------------------------------------------------
def _admin_routes() -> None:
    from .admin import require_admin, require_local_app

    @router.get("/admin/api/extension-workers", dependencies=[Depends(require_admin)])
    def extension_workers_status(request: Request):
        if not enabled():
            # Switched off is a state, not a missing route: the console shows the same explanation
            # without a failed request in its network log.
            return {"enabled": False, "workers": [], "accounts": [], "machines": []}
        from . import pairing, runtime

        local = request_is_loopback(request)
        snap = _collect_workers_snapshot(include_local_tokens=local)
        check_machine_offline_transitions(snap["machines"])
        return {"enabled": True, "lease_seconds": lease_seconds(),
                "online_seconds": online_seconds(), "max_result_bytes": MAX_RESULT_BYTES,
                "settings": {"auto_enable_spending": runtime.store.extension_auto_enable_spending()},
                "alerts": runtime.store.extension_fleet_alert_settings(),
                "fleet_join": pairing.fleet_join_status() if local else None,
                "latest_extension_version": snap["latest_extension_version"],
                "fleet_audit": snap["fleet_audit"],
                "machines": snap["machines"],
                "accounts": snap["accounts"],
                "workers": snap["workers"]}

    @router.put("/admin/api/extension-workers/settings", dependencies=[Depends(require_local_app)])
    async def extension_workers_settings_update(request: Request):
        if not enabled():
            return _NOT_FOUND
        from . import runtime

        body = await _json(request)
        auto_enable = body.get("auto_enable_spending")
        if type(auto_enable) is not bool:
            return _refusal(422, "SETTINGS_INVALID", "auto_enable_spending must be an explicit boolean")
        runtime.store.set_extension_auto_enable_spending(auto_enable)
        return {"ok": True, "settings": {"auto_enable_spending": auto_enable}}

    @router.post("/admin/api/extension-workers/manager", dependencies=[Depends(require_local_app)])
    async def extension_manager_mint(request: Request):
        if not enabled():
            return _NOT_FOUND
        body = await _json(request)
        try:
            manager_id = str(body.get("manager_id") or "")
            token = mint(manager_id, "manager", worker_ids=body.get("worker_ids"))
        except ValueError as exc:
            return _refusal(422, "MANAGER_INVALID", str(exc))
        return {"ok": True, "manager_id": manager_id, "token": token}

    @router.put("/admin/api/extension-workers/accounts/enabled", dependencies=[Depends(require_local_app)])
    async def extension_account_enabled(request: Request):
        if not enabled():
            return _NOT_FOUND
        from . import runtime

        body = await _json(request)
        if type(body.get("enabled")) is not bool:
            return _refusal(422, "ACCOUNT_CONTROL_INVALID", "enabled must be an explicit boolean")
        try:
            changed = runtime.store.extension_account_set_enabled(body.get("provider"), body.get("account_id"), body["enabled"])
        except ValueError as exc:
            return _refusal(422, "ACCOUNT_CONTROL_INVALID", str(exc))
        if not changed:
            return _refusal(404, "ACCOUNT_NOT_FOUND", "observe the actual account before enabling it")
        return {"ok": True, "enabled": body["enabled"]}

    @router.post("/admin/api/extension-workers/accounts/recheck", dependencies=[Depends(require_local_app)])
    async def extension_account_recheck(request: Request):
        if not enabled():
            return _NOT_FOUND
        from . import runtime

        body = await _json(request)
        try:
            updated = runtime.store.extension_account_request_recheck(body.get("provider"), body.get("account_id"))
        except ValueError as exc:
            return _refusal(422, "ACCOUNT_CONTROL_INVALID", str(exc))
        if updated is None:
            return _refusal(404, "ACCOUNT_NOT_FOUND", "observe the account before requesting a recheck")
        return {"ok": True, "account": updated}

    @router.put("/admin/api/extension-workers/accounts/cadence", dependencies=[Depends(require_local_app)])
    async def extension_account_cadence(request: Request):
        if not enabled():
            return _NOT_FOUND
        from . import runtime

        body = await _json(request)
        try:
            updated = runtime.store.extension_account_set_cadence(
                body.get("provider"), body.get("account_id"), body.get("cadence")
            )
        except ValueError as exc:
            return _refusal(422, "ACCOUNT_CONTROL_INVALID", str(exc))
        if updated is None:
            return _refusal(404, "ACCOUNT_NOT_FOUND", "observe the account before setting its cadence")
        return {"ok": True, "account": updated}

    @router.get("/admin/api/extension-workers/accounts/history", dependencies=[Depends(require_admin)])
    def extension_account_history(provider: str, account_id: str):
        if not enabled():
            return _NOT_FOUND
        from . import runtime

        return {"history": runtime.store.extension_account_history(provider, account_id),
                "jobs": runtime.store.extension_account_reservations(provider=provider, account_id=account_id)}

    @router.post("/admin/api/extension-workers/accounts/reconcile", dependencies=[Depends(require_local_app)])
    async def extension_account_reconcile(request: Request):
        if not enabled():
            return _NOT_FOUND
        from . import runtime

        body = await _json(request)
        outcome = str(body.get("outcome") or "failed").strip()
        try:
            settled = runtime.store.extension_account_reconcile(
                body.get("provider"),
                body.get("account_id"),
                outcome=outcome,
            )
        except ValueError as exc:
            return _refusal(422, "ACCOUNT_CONTROL_INVALID", str(exc))
        for item in settled:
            held = broker.get(item["worker_job_id"])
            if held is not None:
                broker.forget(held)
        return {"ok": True, "reconciled": len(settled), "jobs": settled}

    @router.post("/admin/api/extension-workers", dependencies=[Depends(require_local_app)])
    async def extension_workers_mint(request: Request):
        if not enabled():
            return _NOT_FOUND
        body = await _json(request)
        try:
            token = mint(str(body.get("worker_id") or ""), str(body.get("kind") or ""))
        except ValueError as exc:
            return _refusal(400, "WORKER_INVALID", str(exc))
        # Shown once, to the app on this Mac only; never stored, logged or shown again.
        return {"ok": True, "worker_id": body.get("worker_id"), "token": token}

    @router.post("/admin/api/extension-workers/pair")
    async def extension_workers_pair(request: Request, authorization: str | None = Header(default=None)):
        """The narrow door for apps on this Mac: a pairing token mints one worker token.

        Deliberately no `require_admin`/`require_local_app`: those accept the gateway key, and this
        door is the one place a **pairing token** is valid. Loopback-only, and it can do nothing but
        the mint below — see `pairing.py` for the file and the switch.
        """
        refusal = _verify_pairing_request(request, authorization)
        if refusal is not None:
            return refusal
        body = await _json(request)
        if "dispatch_enabled" in body and body["dispatch_enabled"] is not None:
            if type(body["dispatch_enabled"]) is not bool:
                return _refusal(422, "WORKER_INVALID", "dispatch_enabled must be an explicit boolean")
            dispatch_enabled = body["dispatch_enabled"]
        else:
            dispatch_enabled = True
        try:
            token = mint(str(body.get("worker_id") or ""), str(body.get("kind") or ""),
                         dispatch_enabled=dispatch_enabled)
        except ValueError as exc:
            return _refusal(422, "WORKER_INVALID", str(exc))
        return {"ok": True, "worker_id": body.get("worker_id"), "kind": body.get("kind"),
                "dispatch_enabled": dispatch_enabled, "token": token}

    @router.post("/admin/api/extension-workers/pair-manager")
    async def extension_workers_pair_manager(request: Request, authorization: str | None = Header(default=None)):
        """Loopback-only manager auto-pair door: replaces any prior auto-paired manager for `name`."""
        refusal = _verify_pairing_request(request, authorization)
        if refusal is not None:
            return refusal
        body = await _json(request)
        name = str(body.get("name") or "").strip()
        worker_ids = body.get("worker_ids")
        try:
            token = mint(name, "manager", worker_ids=worker_ids, replace_existing=True)
        except ValueError as exc:
            return _refusal(422, "MANAGER_INVALID", str(exc))
        return {"ok": True, "name": name, "worker_ids": sorted(set(worker_ids)), "token": token}

    @router.get("/admin/api/extension-workers/fleet-join", dependencies=[Depends(require_local_app)])
    def extension_workers_fleet_join_status():
        if not enabled():
            return _NOT_FOUND
        from . import pairing

        return pairing.fleet_join_status()

    @router.post("/admin/api/extension-workers/fleet-join", dependencies=[Depends(require_local_app)])
    async def extension_workers_fleet_join_mint(request: Request):
        if not enabled():
            return _NOT_FOUND
        from . import pairing

        body = await _json(request)
        ttl_hours = body.get("ttl_hours", pairing.DEFAULT_FLEET_JOIN_TTL_HOURS)
        url_override = body.get("url")
        if url_override is not None and not isinstance(url_override, str):
            return _refusal(422, "FLEET_JOIN_INVALID", "url must be a string")
        try:
            return pairing.mint_fleet_join(ttl_hours=ttl_hours, url=url_override)
        except ValueError as exc:
            return _refusal(422, "FLEET_JOIN_INVALID", str(exc))

    @router.delete("/admin/api/extension-workers/fleet-join", dependencies=[Depends(require_local_app)])
    def extension_workers_fleet_join_revoke():
        if not enabled():
            return _NOT_FOUND
        from . import pairing

        return {"ok": True, "revoked": pairing.revoke_fleet_join()}

    @router.post("/admin/api/extension-workers/fleet-enroll")
    async def extension_workers_fleet_enroll(
        request: Request,
        authorization: str | None = Header(default=None),
    ):
        """Remote-accessible multi-Mac fleet enrollment authenticated by a `gwe_...` join token."""
        if not enabled():
            return _NOT_FOUND
        from . import pairing
        from .admin import guest_identity

        if guest_identity(request) is not None:
            return _refusal(403, "GUEST_NOT_ALLOWED", "A guest account may only use the Create page.")
        if not pairing.verify_fleet_join(authorization):
            return _refusal(401, "FLEET_JOIN_REFUSED", "The fleet join code is missing, invalid, expired, or revoked.")
        body = await _json(request)
        machine_id = _clean_machine_field(body.get("machine_id"))
        if not machine_id:
            return _refusal(422, "FLEET_ENROLL_INVALID", "machine_id is required")
        machine_name = _clean_machine_field(body.get("machine_name")) or machine_id
        workers_req = body.get("workers")
        if not isinstance(workers_req, list) or not workers_req or len(workers_req) > 128:
            return _refusal(422, "FLEET_ENROLL_INVALID", "workers must be a non-empty list (at most 128)")
        if "dispatch_enabled" in body and body["dispatch_enabled"] is not None:
            if type(body["dispatch_enabled"]) is not bool:
                return _refusal(422, "FLEET_ENROLL_INVALID", "dispatch_enabled must be an explicit boolean")
            dispatch_enabled = body["dispatch_enabled"]
        else:
            dispatch_enabled = True

        parsed_workers: list[tuple[str, str]] = []
        seen_ids: set[str] = set()
        for item in workers_req:
            if not isinstance(item, dict):
                return _refusal(422, "FLEET_ENROLL_INVALID", "each worker entry must be an object")
            wid = str(item.get("worker_id") or "").strip()
            kind = str(item.get("kind") or "all").strip()
            if not wid or len(wid) > 120 or kind not in KINDS:
                return _refusal(422, "FLEET_ENROLL_INVALID", "each worker needs a valid worker_id and kind")
            if wid in seen_ids:
                return _refusal(422, "FLEET_ENROLL_INVALID", f"duplicate worker_id: {wid}")
            seen_ids.add(wid)
            parsed_workers.append((wid, kind))

        manager_name = f"relay-{machine_id}"
        if len(manager_name) > 120:
            manager_name = manager_name[:120]
        if manager_name in seen_ids:
            return _refusal(422, "FLEET_ENROLL_INVALID", "worker_id cannot collide with manager identity")
        existing_rows = _rows()
        for row in existing_rows.values():
            if row.get("worker_id") in seen_ids and row.get("kind") == "manager":
                return _refusal(422, "FLEET_ENROLL_INVALID", "manager and execution-worker identities must be distinct")

        if not pairing.record_fleet_join_use(authorization):
            return _refusal(401, "FLEET_JOIN_REFUSED", "The fleet join code is missing, invalid, expired, or revoked.")

        enrolled: list[dict[str, str]] = []
        worker_ids: list[str] = []
        try:
            for wid, kind in parsed_workers:
                tok = mint(
                    wid,
                    kind,
                    dispatch_enabled=dispatch_enabled,
                    machine_id=machine_id,
                    machine_name=machine_name,
                )
                enrolled.append({"worker_id": wid, "kind": kind, "token": tok})
                worker_ids.append(wid)
            manager_token = mint(manager_name, "manager", worker_ids=worker_ids, replace_existing=True)
        except ValueError as exc:
            return _refusal(422, "FLEET_ENROLL_INVALID", str(exc))

        return {
            "ok": True,
            "machine_id": machine_id,
            "machine_name": machine_name,
            "manager_token": manager_token,
            "workers": enrolled,
        }

    @router.put("/admin/api/extension-workers/alerts", dependencies=[Depends(require_local_app)])
    async def extension_workers_alerts_update(request: Request):
        if not enabled():
            return _NOT_FOUND
        from . import runtime
        from .store import ExtensionAccountRefused

        body = await _json(request)
        kwargs: dict[str, Any] = {}
        if "enabled" in body:
            kwargs["enabled"] = body["enabled"]
        if "webhook_url" in body:
            kwargs["webhook_url"] = body["webhook_url"]
        if "cooldown_sec" in body:
            kwargs["cooldown_sec"] = body["cooldown_sec"]
        try:
            updated = runtime.store.set_extension_fleet_alert_settings(**kwargs)
        except ExtensionAccountRefused as exc:
            return _refusal(422, exc.code, str(exc))
        return {"ok": True, "alerts": updated}

    @router.post("/admin/api/extension-workers/alerts/test", dependencies=[Depends(require_local_app)])
    async def extension_workers_alerts_test(request: Request):
        if not enabled():
            return _NOT_FOUND
        from . import fleet_alerts

        body = await _json(request)
        url_arg = body.get("webhook_url")
        if url_arg is not None and not isinstance(url_arg, str):
            return _refusal(422, "ALERTS_INVALID", "webhook_url must be a string")
        cleaned = url_arg.strip() if isinstance(url_arg, str) and url_arg.strip() else None
        try:
            result = fleet_alerts.send_test(cleaned)
        except ValueError as exc:
            return _refusal(422, "ALERTS_INVALID", str(exc))
        except Exception as exc:  # noqa: BLE001 - external webhook error
            return _refusal(502, "ALERTS_TEST_FAILED", f"Webhook delivery failed: {exc}")
        return result

    @router.post("/admin/api/extension-workers/{worker_id}/reset-breaker",
                 dependencies=[Depends(require_local_app)])
    def extension_workers_reset_breaker(worker_id: str):
        if not enabled():
            return _NOT_FOUND
        from . import runtime

        known_ids = {r.get("worker_id") for r in _rows().values() if r.get("kind") in KINDS}
        known_ids.update(broker.workers.keys())
        known_ids.update(_all_breakers().keys())
        if worker_id not in known_ids:
            return _refusal(404, "WORKER_NOT_FOUND", "unknown worker id")
        cb = runtime.store.extension_worker_reset_breaker(worker_id)
        return {"ok": True, "worker_id": worker_id, "circuit_breaker": cb}

    @router.put("/admin/api/extension-workers/{worker_id}/dispatch",
                dependencies=[Depends(require_local_app)])
    async def extension_workers_dispatch(worker_id: str, request: Request):
        if not enabled():
            return _NOT_FOUND
        body = await _json(request)
        if type(body.get("enabled")) is not bool:
            return _refusal(422, "WORKER_CONTROL_INVALID", "enabled must be an explicit boolean")
        try:
            changed = set_dispatch(worker_id, body["enabled"])
        except ValueError as exc:
            return _refusal(422, "WORKER_CONTROL_INVALID", str(exc))
        if not changed:
            return _refusal(404, "WORKER_NOT_FOUND", "this worker has no live paired token")
        return {"ok": True, "worker_id": worker_id, "dispatch_enabled": body["enabled"]}

    @router.put("/admin/api/extension-workers/{worker_id}/tier",
                dependencies=[Depends(require_local_app)])
    async def extension_workers_tier(worker_id: str, request: Request):
        if not enabled():
            return _NOT_FOUND
        body = await _json(request)
        tier = body.get("tier")
        if tier not in BILLING_TIERS:
            return _refusal(422, "WORKER_CONTROL_INVALID", "tier must be 'free' or 'paid'")
        try:
            changed = set_billing_tier(worker_id, tier)
        except ValueError as exc:
            return _refusal(422, "WORKER_CONTROL_INVALID", str(exc))
        if not changed:
            return _refusal(404, "WORKER_NOT_FOUND", "this worker has no live paired token")
        return {"ok": True, "worker_id": worker_id, "billing_tier": tier}

    @router.delete("/admin/api/extension-workers/{worker_id}",
                   dependencies=[Depends(require_local_app)])
    def extension_workers_revoke(worker_id: str):
        if not enabled():
            return _NOT_FOUND
        return {"ok": True, "revoked": revoke(worker_id)}

    @router.post("/admin/api/extension-workers/{worker_id}/remove",
                 dependencies=[Depends(require_local_app)])
    def extension_workers_remove(worker_id: str):
        """Take an unpaired worker off the list. A live token is unpaired first, never silently."""
        if not enabled():
            return _NOT_FOUND
        try:
            removed = forget(worker_id)
        except ValueError as exc:
            return _refusal(409, "WORKER_HAS_LIVE_TOKEN", str(exc))
        if not removed:
            return _refusal(404, "WORKER_NOT_FOUND", "no token records for that worker")
        return {"ok": True, "removed": removed}



def install(app) -> None:
    """Mount the wire and the owner's controls. Called by `api` (admin is imported late: no cycle)."""
    _admin_routes()
    app.include_router(router)
