"""Fleet claim pool — the Gateway as the one place a fleet job can be claimed from.

Owner's model (2026-12-01): **one job, one lease, always.** A controller claims work on
behalf of its fleet while it is alive and dispatches to its nodes exactly as today; a
controller's nodes claim directly only once the controller's lease has lapsed. Additive to
push dispatch — with the switch off, nothing in this module runs and every wire route below
answers 503, so a bug here cannot break dispatch.

The wire contract the Hub implements against is `claim-pool-contract-20261201.md` (kept in
the developer's side-session notes for the fleet lead).

**Why a lease table of its own rather than columns on `jobs`:** the grant must be atomic with
"this job is no longer dispatched", and that already exists — `JobStore.mark_running` is a
conditional UPDATE that only succeeds from `accepted` and nothing ever sent. The lease row is
inserted first (its partial unique index on a live `job_id` is what makes two claimers
impossible), then `mark_running` takes the job. If `mark_running` refuses (cancelled, or the
push dispatcher won the race) the lease row is withdrawn and the next candidate is tried.
Expiry is the mirror image: the row lapses and `JobStore.unclaim` puts the job straight back
in the queue with no attempt spent — the same pair the worker uses for a drain.

Liveness is a moment, never a latch: `heard` is refreshed by every authenticated controller
claim and beat, and a controller is live while the last one is inside the lease window. A
process restart forgets it, which is exactly what "the controller is down" means.
"""

from __future__ import annotations

import hmac
import json
import logging
import math
import os
import re
import secrets
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Body, File, Form, Header, Query, Request, UploadFile
from fastapi.responses import JSONResponse

from .config import DATA_DIR

log = logging.getLogger("gateway.claim_pool")

router = APIRouter()

#: The one switch. A JSON file beside the other `*.local.json` owner settings; absent or
#: `{"enabled": false}` is off. `lease_seconds` is how long a lease (and a controller's
#: liveness) survives without a beat.
SETTINGS_PATH = Path(
    os.environ.get("GATEWAY_CLAIM_POOL") or (DATA_DIR / "fleet-claims.local.json")
)
DEFAULT_LEASE_SECONDS = 120.0
_LEASE_MIN, _LEASE_MAX = 15.0, 3600.0
DEFAULT_RESIDENT_STARVATION_SECONDS = 300.0
_STARVATION_MIN, _STARVATION_MAX = 30.0, 3600.0

_settings_cache: dict[str, Any] = {"stamp": None, "value": {}}
_SETTINGS_LOCK = threading.Lock()


def _settings() -> dict[str, Any]:
    try:
        stat = SETTINGS_PATH.stat()
        stamp = (stat.st_mtime_ns, stat.st_size)
    except OSError:
        stamp = None
    if stamp == _settings_cache["stamp"]:
        return dict(_settings_cache["value"])
    value: dict[str, Any] = {}
    try:
        parsed = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        parsed = None
    if isinstance(parsed, dict):
        value = parsed
    _settings_cache["stamp"] = stamp
    _settings_cache["value"] = value
    return dict(value)


def enabled() -> bool:
    """True only for an explicit `true`. A typo or a missing file means off."""
    return _settings().get("enabled") is True


def direct_worker_claims_enabled() -> bool:
    """True when the pool is enabled and direct worker claiming is not explicitly disabled."""
    settings = _settings()
    return settings.get("enabled") is True and settings.get("direct_worker_claims") is not False


def lease_seconds() -> float:
    raw = _settings().get("lease_seconds")
    if isinstance(raw, bool):
        return DEFAULT_LEASE_SECONDS
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_LEASE_SECONDS
    if not math.isfinite(value):
        return DEFAULT_LEASE_SECONDS
    return min(max(value, _LEASE_MIN), _LEASE_MAX)


def resident_starvation_seconds() -> float:
    """How long a cold-model job may wait before overriding resident-model preference."""
    raw = _settings().get("resident_starvation_seconds")
    if isinstance(raw, bool):
        return DEFAULT_RESIDENT_STARVATION_SECONDS
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_RESIDENT_STARVATION_SECONDS
    if not math.isfinite(value):
        return DEFAULT_RESIDENT_STARVATION_SECONDS
    return min(max(value, _STARVATION_MIN), _STARVATION_MAX)


def public_settings() -> dict[str, Any]:
    """Effective claim-pool settings safe for admin reads and enroll responses."""
    return {
        "enabled": enabled(),
        "lease_seconds": lease_seconds(),
        "resident_starvation_seconds": resident_starvation_seconds(),
    }


def _write_settings_locked(data: dict[str, Any]) -> None:
    SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = SETTINGS_PATH.with_name(SETTINGS_PATH.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(data, indent=2) + "\n")
    os.replace(tmp, SETTINGS_PATH)
    _settings_cache["stamp"] = None
    _settings_cache["value"] = {}


def write_settings(patch_data: dict[str, Any]) -> dict[str, Any]:
    """Validate and persist updates to `fleet-claims.local.json`."""
    if not isinstance(patch_data, dict):
        raise ValueError("Request body must be a JSON object.")
    with _SETTINGS_LOCK:
        current = _settings()
        updated = dict(current)
        if "enabled" in patch_data:
            if not isinstance(patch_data["enabled"], bool):
                raise ValueError("'enabled' must be an explicit boolean.")
            updated["enabled"] = patch_data["enabled"]
        if "lease_seconds" in patch_data:
            raw_lease = patch_data["lease_seconds"]
            if isinstance(raw_lease, bool):
                raise ValueError("'lease_seconds' must be a number.")
            try:
                lease_val = float(raw_lease)
            except (TypeError, ValueError):
                raise ValueError("'lease_seconds' must be a number.") from None
            if not math.isfinite(lease_val):
                raise ValueError("'lease_seconds' must be a finite number.")
            updated["lease_seconds"] = min(max(lease_val, _LEASE_MIN), _LEASE_MAX)
        if "resident_starvation_seconds" in patch_data:
            raw_starv = patch_data["resident_starvation_seconds"]
            if isinstance(raw_starv, bool):
                raise ValueError("'resident_starvation_seconds' must be a number.")
            try:
                starv_val = float(raw_starv)
            except (TypeError, ValueError):
                raise ValueError("'resident_starvation_seconds' must be a number.") from None
            if not math.isfinite(starv_val):
                raise ValueError("'resident_starvation_seconds' must be a finite number.")
            updated["resident_starvation_seconds"] = min(max(starv_val, _STARVATION_MIN), _STARVATION_MAX)
        _write_settings_locked(updated)
    return public_settings()


def auto_enable_on_enroll() -> dict[str, Any]:
    """Enable claim-pool on remote Hub enrollment unless explicitly set to `false`."""
    with _SETTINGS_LOCK:
        if not SETTINGS_PATH.exists():
            _write_settings_locked({"enabled": True})
        else:
            try:
                parsed = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                parsed = None
            if not isinstance(parsed, dict):
                _write_settings_locked({"enabled": True})
            elif parsed.get("enabled") is False:
                pass
            elif parsed.get("enabled") is not True:
                updated = dict(parsed)
                updated["enabled"] = True
                _write_settings_locked(updated)
    return public_settings()


#: How long a job may wait in the pool for a claimant. **Its own number, not the placement
#: bound's**: a pool job is waiting for a *claim*, not for a placement, so the 45-minute
#: placement rule does not describe it. The owner's standing default for a free wait is 15
#: minutes; `fleet-claims.local.json` `{"wait_ceiling_seconds": 900}` overrides it live.
DEFAULT_WAIT_CEILING_SECONDS = 900.0
#: The **total** wait one job may serve in the pool, whatever the fleet reports. The rolling
#: deadline below is bounded by it, so "every Mac is busy" can never extend a job for ever:
#: at the cap it ends `POOL_FLEET_BUSY`. Default one hour, adjustable beside the ceiling.
DEFAULT_WAIT_MAX_SECONDS = 3600.0
_WAIT_MIN, _WAIT_MAX = 60.0, 6 * 3600.0
#: Never fail an empty-candidate job on an unread fleet: a location this Gateway has not read
#: yet may well be up. The reason is rewritten on the row every minute so the wait is visible.
_REPORT_AFTER_SECONDS = 60.0

_wait_deadlines: dict[str, float] = {}
_wait_lock = threading.Lock()


def wait_ceiling_seconds() -> float:
    try:
        value = float(_settings().get("wait_ceiling_seconds"))
    except (TypeError, ValueError):
        return DEFAULT_WAIT_CEILING_SECONDS
    return min(max(value, _WAIT_MIN), _WAIT_MAX)


def wait_max_seconds() -> float:
    """The total a job may wait, never below the rolling ceiling and never above six hours."""
    ceiling = wait_ceiling_seconds()
    try:
        value = float(_settings().get("wait_max_seconds"))
    except (TypeError, ValueError):
        value = DEFAULT_WAIT_MAX_SECONDS
    return min(max(value, ceiling), _WAIT_MAX)


def _clock(moment: float) -> str:
    """An absolute local time for a row: the owner reads these on his own Mac."""
    return time.strftime("%H:%M", time.localtime(moment))


def reset_for_tests() -> None:
    _settings_cache["stamp"] = None
    _settings_cache["value"] = {}
    with _wait_lock:
        _wait_deadlines.clear()
    _offer_cache.clear()


class PoolRefused(ValueError):
    """A claimant was refused, with the stable wire code the Hub branches on."""

    def __init__(self, status: int, code: str, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.code = code
        self.detail = detail


class Pool:
    """The durable leases and the questions asked of them. One process, one lock."""

    def __init__(self, store: Any, path: str | Path | None = None) -> None:
        self.store = store
        self.path = Path(path or (DATA_DIR / "fleet-claims.sqlite3"))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._conn:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS leases (
                    claim_id TEXT PRIMARY KEY,
                    job_id TEXT NOT NULL,
                    owner TEXT NOT NULL,
                    owner_kind TEXT NOT NULL,
                    controller_id TEXT NOT NULL,
                    node_id TEXT,
                    fencing INTEGER NOT NULL,
                    lease_seconds REAL NOT NULL,
                    granted_at REAL NOT NULL,
                    expires_at REAL NOT NULL,
                    state TEXT NOT NULL
                )
                """
            )
            # One *live* lease per job. Lapsed and answered rows stay as history, so a late
            # answer can still be found by its claim id and refused by name.
            self._conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS leases_active_job"
                " ON leases(job_id) WHERE state = 'active'"
            )
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS heard ("
                " controller_id TEXT PRIMARY KEY, last_heard REAL NOT NULL)"
            )

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # -- the lease questions ------------------------------------------------
    def claim(self, jobs: list[dict[str, Any]], claimant: dict[str, Any], *,
              resident_models: tuple[str, ...] | list[str] = (),
              lease_seconds_for: float | None = None,
              now: float | None = None) -> dict[str, Any] | None:
        """Lease one job to `claimant`, or `None` when nothing was available.

        `jobs` is the claimable set the caller assembled (`_claimable` on the wire path);
        the pool decides order and exclusion. A node is refused while its controller is
        live — that is the whole controller-before-nodes rule.
        """
        now = time.time() if now is None else now
        span = lease_seconds_for or lease_seconds()
        kind = str(claimant.get("kind") or "controller")
        controller_id = str(claimant["controller_id"])
        node_id = claimant.get("node_id") if kind in ("node", "worker") else None
        owner = str(claimant.get("owner") or (f"{controller_id}/{node_id}" if node_id else controller_id))
        with self._lock:
            self._sweep_locked(now)
            if kind == "node" and self._live_locked(controller_id, now):
                raise PoolRefused(
                    409, "CONTROLLER_LEASING",
                    "this controller is live and claims on behalf of its fleet;"
                    " a node claims only after the controller's lease has lapsed",
                )
            if kind != "worker":
                self._hear_locked(controller_id, now)
            residents = set(resident_models or ())
            starvation_sec = resident_starvation_seconds()

            def _rank_key(job: dict[str, Any]) -> tuple[bool, float, str]:
                created_at = float(job.get("created_at") or 0.0)
                starving = (now - float(job.get("created_at") or now)) >= starvation_sec
                cold = str(job.get("model_id") or "") not in residents
                return (not starving and cold, created_at, str(job.get("id") or ""))

            ranked = sorted(jobs, key=_rank_key)
            for job in ranked:
                job_id = str(job.get("id") or "")
                if not job_id:
                    continue
                lease = self._grant_locked(job_id, kind, controller_id, node_id, span, now, owner=owner)
                if lease is None:
                    continue  # another lease is live on this job: the partial index said so
                take = getattr(self.store, "mark_running", None)
                if take is not None and not take(job_id):
                    # Cancelled since the caller read `due()`, or the push dispatcher won.
                    # The lease row is withdrawn so it is not history of a grant that never ran.
                    self._withdraw_locked(lease["claim_id"])
                    continue
                return {**lease, "job": job}
            return None

    def beat(self, claim_id: str | None, fencing: int | None, *,
             owner: str, controller_id: str, now: float | None = None) -> dict[str, Any]:
        """Renew one lease and the controller's liveness, or liveness alone (`claim_id` None)."""
        now = time.time() if now is None else now
        with self._lock:
            self._sweep_locked(now)
            self._hear_locked(controller_id, now)
            if claim_id is None:
                return {"heard_at": now}
            row = self._row_locked(claim_id)
            if row is None or row["state"] != "active" or row["fencing"] != fencing:
                raise PoolRefused(409, "LEASE_LAPSED", "this lease is no longer the live one")
            if row["owner"] != owner:
                raise PoolRefused(403, "LEASE_NOT_YOURS", "this lease belongs to another claimant")
            expires_at = now + float(row["lease_seconds"])
            with self._conn:
                self._conn.execute("UPDATE leases SET expires_at = ? WHERE claim_id = ?",
                                   (expires_at, claim_id))
            return {"claim_id": claim_id, "fencing": row["fencing"], "expires_at": expires_at,
                    "lease_seconds": row["lease_seconds"]}

    def release(self, claim_id: str, fencing: int, *, owner: str,
                now: float | None = None) -> dict[str, Any]:
        """Give a leased job back to the pool, unchanged."""
        now = time.time() if now is None else now
        with self._lock:
            self._sweep_locked(now)
            row = self._row_locked(claim_id)
            if row is None or row["state"] != "active" or row["fencing"] != fencing:
                raise PoolRefused(409, "LEASE_LAPSED", "this lease is no longer the live one")
            if row["owner"] != owner:
                raise PoolRefused(403, "LEASE_NOT_YOURS", "this lease belongs to another claimant")
            self._end_locked(claim_id, "released", row["job_id"])
            return {"claim_id": claim_id, "released": True}

    def check_lease(self, claim_id: str, fencing: int, *, owner: str,
                    now: float | None = None) -> dict[str, Any]:
        """The job this live lease covers, or a refusal. Does **not** end the lease.

        The artefact door asks this before a byte is kept and before the answer arrives; only
        `answer` retires a lease, so an upload that is refused leaves the claim exactly as it
        was and the claimant can try again inside the same window.
        """
        now = time.time() if now is None else now
        with self._lock:
            self._sweep_locked(now)
            row = self._row_locked(claim_id)
            if row is None or row["state"] != "active" or row["fencing"] != fencing:
                raise PoolRefused(
                    409, "LEASE_LAPSED",
                    "this lease lapsed or was replaced; nothing was recorded and the upload is"
                    " refused, exactly as a late answer is",
                )
            if row["owner"] != owner:
                raise PoolRefused(403, "LEASE_NOT_YOURS", "this lease belongs to another claimant")
            return {"claim_id": claim_id, "job_id": row["job_id"], "fencing": row["fencing"]}

    def answer(self, claim_id: str, fencing: int, *, owner: str,
               now: float | None = None) -> dict[str, Any]:
        """Retire the lease for an answer the fence accepts; the caller settles the job.

        A lapsed lease's answer is **refused here, before anything reaches the job** — that
        is the whole point of the fence. `answered` is written before settlement so a crash
        between the two can never let the same work be leased again.
        """
        now = time.time() if now is None else now
        with self._lock:
            self._sweep_locked(now)
            row = self._row_locked(claim_id)
            if row is None or row["state"] != "active" or row["fencing"] != fencing:
                raise PoolRefused(
                    409, "LEASE_LAPSED",
                    "this lease lapsed or was replaced; its answer is refused and nothing"
                    " was recorded against the job",
                )
            if row["owner"] != owner:
                raise PoolRefused(403, "LEASE_NOT_YOURS", "this lease belongs to another claimant")
            self._end_locked(claim_id, "answered", row["job_id"])
            return {"claim_id": claim_id, "job_id": row["job_id"], "fencing": row["fencing"]}

    def status(self, *, now: float | None = None) -> dict[str, Any]:
        now = time.time() if now is None else now
        with self._lock:
            self._sweep_locked(now)
            rows = self._conn.execute(
                "SELECT * FROM leases WHERE state = 'active' ORDER BY granted_at"
            ).fetchall()
        return {
            "enabled": enabled(),
            "lease_seconds": lease_seconds(),
            "resident_starvation_seconds": resident_starvation_seconds(),
            "nodes": node_tokens(),
            "leases": [
                {
                    "claim_id": row["claim_id"],
                    "job_id": row["job_id"],
                    "owner": row["owner"],
                    "owner_kind": row["owner_kind"],
                    "expires_at": row["expires_at"],
                    "fencing": row["fencing"],
                    "state": row["state"],
                }
                for row in rows
            ],
        }

    def live(self, controller_id: str, *, now: float | None = None) -> bool:
        """Whether this controller has been heard inside the lease window."""
        now = time.time() if now is None else now
        with self._lock:
            return self._live_locked(controller_id, now)

    # -- locked internals ---------------------------------------------------
    def _row_locked(self, claim_id: str) -> sqlite3.Row | None:
        return self._conn.execute(
            "SELECT * FROM leases WHERE claim_id = ?", (claim_id,)
        ).fetchone()

    def _live_locked(self, controller_id: str, now: float) -> bool:
        row = self._conn.execute(
            "SELECT last_heard FROM heard WHERE controller_id = ?", (controller_id,)
        ).fetchone()
        return row is not None and 0 <= now - float(row["last_heard"]) < lease_seconds()

    def _hear_locked(self, controller_id: str, now: float) -> None:
        with self._conn:
            self._conn.execute(
                "INSERT INTO heard (controller_id, last_heard) VALUES (?, ?)"
                " ON CONFLICT(controller_id) DO UPDATE SET last_heard = excluded.last_heard",
                (controller_id, now),
            )

    def _grant_locked(self, job_id: str, kind: str, controller_id: str, node_id: str | None,
                      span: float, now: float, *, owner: str | None = None) -> dict[str, Any] | None:
        claim_id = "c_" + secrets.token_urlsafe(9)
        resolved_owner = owner or (controller_id if kind == "controller" else f"{controller_id}/{node_id}")
        fencing_row = self._conn.execute(
            "SELECT COALESCE(MAX(fencing), 0) + 1 AS next FROM leases").fetchone()
        fencing = int(fencing_row["next"])
        try:
            with self._conn:
                self._conn.execute(
                    "INSERT INTO leases (claim_id, job_id, owner, owner_kind, controller_id,"
                    " node_id, fencing, lease_seconds, granted_at, expires_at, state)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active')",
                    (claim_id, job_id, resolved_owner, kind, controller_id, node_id, fencing, span,
                     now, now + span),
                )
        except sqlite3.IntegrityError:
            return None
        return {"claim_id": claim_id, "fencing": fencing, "owner": resolved_owner,
                "owner_kind": kind, "expires_at": now + span, "lease_seconds": span}

    def _withdraw_locked(self, claim_id: str) -> None:
        with self._conn:
            self._conn.execute("DELETE FROM leases WHERE claim_id = ?", (claim_id,))

    def _end_locked(self, claim_id: str, state: str, job_id: str) -> None:
        with self._conn:
            self._conn.execute("UPDATE leases SET state = ? WHERE claim_id = ?",
                               (state, claim_id))
        if state == "answered":
            # **An answered lease must not hand its job back.** The caller settles it from the
            # answer; returning it to `accepted` here would put it straight back in the push
            # dispatcher's `due()` and it could run a second time before the settle lands.
            return
        unclaim = getattr(self.store, "unclaim", None)
        if unclaim is not None and not unclaim(job_id):
            # The job was settled or already sent from under the lease (the supervisor's
            # restart recovery can do both). Nothing to return; say so rather than raise.
            log.warning("lease %s ended but job %s was not returned to the pool",
                        claim_id, job_id)

    def _sweep_locked(self, now: float) -> None:
        rows = self._conn.execute(
            "SELECT claim_id, job_id FROM leases WHERE state = 'active' AND expires_at <= ?",
            (now,),
        ).fetchall()
        for row in rows:
            self._end_locked(row["claim_id"], "lapsed", row["job_id"])
            log.info("lease %s on job %s lapsed", row["claim_id"], row["job_id"])


# -- the wire ---------------------------------------------------------------
_pool: Pool | None = None
_pool_lock = threading.Lock()


def pool() -> Pool:
    global _pool
    with _pool_lock:
        if _pool is None:
            from .runtime import store
            _pool = Pool(store)
        return _pool


def reset_pool_for_tests() -> None:
    global _pool
    with _pool_lock:
        if _pool is not None:
            _pool.close()
        _pool = None
    reset_for_tests()


def _bearer(authorization: str | None) -> str:
    value = (authorization or "").strip()
    return value[7:].strip() if value.lower().startswith("bearer ") else ""


def _controllers() -> dict[str, str]:
    """`controller_id -> stored fleet token`, the credential a controller claims with."""
    from . import fleet

    out: dict[str, str] = {}
    for row in fleet.roster():
        controller_id = str(row.get("id") or "")
        token = fleet.fleet_token_for(controller_id) if controller_id else ""
        if controller_id and token:
            out[controller_id] = token
    return out


#: The largest artefact a claimant may upload — the same ceiling a browser worker's result
#: gets, because it is the same kind of file arriving by the same kind of door. The HTTP body
#: ceiling in `api.py` is this plus room for the multipart envelope.
MAX_ARTIFACT_BYTES = 256 * 1024 * 1024

#: One token per node, stored only as its sha256 digest and revocable on its own — the same
#: shape the browser workers use (`extension_workers`). The node's *controller* mints it through
#: this Gateway with its Fleet credential, so the controller still vouches for the Mac, and the
#: operator can revoke one Mac without touching the rest of the fleet.
NODE_TOKEN_PREFIX = "gcn_"
NODES_PATH = Path(os.environ.get("GATEWAY_FLEET_NODES") or (DATA_DIR / "fleet-nodes.json"))
_NODES_LOCK = threading.Lock()
#: How stale `last_used_at` may be before another write. A claim is infrequent, but a beat every
#: couple of minutes should not rewrite the file each time.
_NODE_TOUCH_SECONDS = 300.0


def _node_rows() -> dict[str, dict]:
    from . import admin_session

    raw = admin_session._read(NODES_PATH).get("nodes")
    return raw if isinstance(raw, dict) else {}


def mint_node_token(controller_id: str, node_id: str) -> dict[str, Any]:
    """A node's own claim token, **returned once** and stored only as its digest.

    Minting again for the same node revokes the earlier token, so one node has one key.
    """
    from . import admin_session

    controller_id = str(controller_id or "").strip()
    node_id = str(node_id or "").strip()
    if not controller_id:
        raise PoolRefused(401, "BAD_CREDENTIAL", "a controller is required")
    if not node_id or len(node_id) > 120:
        raise PoolRefused(422, "NODE_ID_INVALID", "node_id must be 1 to 120 characters")
    token = NODE_TOKEN_PREFIX + secrets.token_urlsafe(32)
    now = time.time()
    with _NODES_LOCK:
        rows = _node_rows()
        for row in rows.values():
            if (row.get("controller_id") == controller_id and row.get("node_id") == node_id
                    and not row.get("revoked_at")):
                row["revoked_at"] = now
        rows[admin_session._digest(token)] = {
            "controller_id": controller_id, "node_id": node_id,
            "created_at": now, "revoked_at": None, "last_used_at": None,
        }
        admin_session._write(NODES_PATH, {"nodes": rows})
    return {"controller_id": controller_id, "node_id": node_id, "node_token": token}


def revoke_node_token(controller_id: str, node_id: str | None = None) -> int:
    """Revoke one node's token (or every live token of the controller when `node_id` is None)."""
    from . import admin_session

    count = 0
    with _NODES_LOCK:
        rows = _node_rows()
        for row in rows.values():
            if row.get("revoked_at") or row.get("controller_id") != controller_id:
                continue
            if node_id is not None and row.get("node_id") != node_id:
                continue
            row["revoked_at"] = time.time()
            count += 1
        if count:
            admin_session._write(NODES_PATH, {"nodes": rows})
    return count


def node_tokens(controller_id: str | None = None) -> list[dict[str, Any]]:
    """Every node token, never the token itself; filtered to one controller when asked."""
    return [
        {"token_id": digest, "controller_id": row.get("controller_id"),
         "node_id": row.get("node_id"), "created_at": row.get("created_at"),
         "last_used_at": row.get("last_used_at"), "revoked_at": row.get("revoked_at")}
        for digest, row in _node_rows().items()
        if controller_id is None or row.get("controller_id") == controller_id
    ]


def node_for(token: str) -> dict[str, Any] | None:
    """The live node token this bearer is, or `None`. Read per call, so a revoke is immediate."""
    from . import admin_session

    token = str(token or "").strip()
    if not token.startswith(NODE_TOKEN_PREFIX):
        return None
    row = _node_rows().get(admin_session._digest(token))
    return dict(row) if row and not row.get("revoked_at") else None


def _touch_node(token: str) -> None:
    from . import admin_session

    with _NODES_LOCK:
        rows = _node_rows()
        digest = admin_session._digest(str(token or "").strip())
        row = rows.get(digest)
        if row is None or row.get("revoked_at"):
            return
        now = time.time()
        if now - float(row.get("last_used_at") or 0) < _NODE_TOUCH_SECONDS:
            return
        row["last_used_at"] = now
        admin_session._write(NODES_PATH, {"nodes": rows})


def _claimant(authorization: str | None) -> dict[str, Any]:
    """Who is calling: the controller whose stored token this is, or a node it vetted."""
    bearer = _bearer(authorization)
    if not bearer:
        raise PoolRefused(401, "BAD_CREDENTIAL", "a fleet credential is required")
    if bearer.startswith(NODE_TOKEN_PREFIX):
        row = node_for(bearer)
        if row is None:
            raise PoolRefused(401, "NODE_TOKEN_REFUSED",
                              "this node token is not recognised or has been revoked")
        _touch_node(bearer)
        return {"kind": "node", "controller_id": str(row["controller_id"]),
                "node_id": str(row["node_id"]),
                "owner": f"{row['controller_id']}/{row['node_id']}"}
    for controller_id, token in _controllers().items():
        if hmac.compare_digest(token, bearer):
            return {"kind": "controller", "controller_id": controller_id,
                    "owner": controller_id}
    raise PoolRefused(401, "BAD_CREDENTIAL",
                      "this is not the fleet credential of any configured controller")


def recognizes(authorization: str | None) -> bool:
    """True for a credential this pool would accept — the API's pre-body check asks this.

    The upload middleware refuses an unauthenticated body before it is spooled, and it only knows
    the gateway key, a guest key and a browser worker's token. A claimant's own credential is none
    of those, so the door would 401 before the route could check the fence.
    """
    try:
        _claimant(authorization)
        return True
    except PoolRefused:
        return False


def _off() -> JSONResponse:
    return JSONResponse(status_code=503, content={
        "code": "CLAIM_POOL_OFF",
        "detail": "the claim pool is off; set fleet-claims.local.json to {\"enabled\": true}",
    })


def _refusal(exc: PoolRefused) -> JSONResponse:
    return JSONResponse(status_code=exc.status, content={"code": exc.code, "detail": exc.detail})


def _claimable(now: float) -> list[dict[str, Any]]:
    """Pending jobs a remote fleet location offers — the pool's share of the queue."""
    from .runtime import store

    due = store.due(now) if hasattr(store, "due") else []
    return [job for job in due if offers(job)]


#: `offers()` walks the fleet snapshot, so it is asked again for every waiting job on every
#: worker pass. Five seconds is the same window `_no_eligible_machine` gives eligibility: a
#: location that went offline stays visible for one more pass, which is a moment, not a wait.
_offer_cache: dict[tuple[str, str], tuple[float, bool]] = {}
_OFFER_CACHE_SECONDS = 5.0


def offers(job: dict[str, Any]) -> bool:
    """True when a *remote* location offers this job's model and modality.

    Fail-open: anything unreadable means "not the pool's", so the push dispatcher keeps the
    job. A pool that cannot answer must never strand work.
    """
    key = (str(job.get("model_id") or ""), str(job.get("modality") or ""))
    cached = _offer_cache.get(key)
    if cached is not None and time.monotonic() - cached[0] < _OFFER_CACHE_SECONDS:
        return cached[1]
    try:
        from . import fleet

        definition, _note = fleet.route(*key)
        if definition is None:
            answer = False
        else:
            provider_id = str(getattr(definition, "id", "") or "")
            answer = (fleet.is_location_provider(provider_id)
                      and provider_id != fleet.provider_id_for(fleet.LOCAL_ID))
    except Exception:  # noqa: BLE001 - see the docstring
        answer = False
    _offer_cache[key] = (time.monotonic(), answer)
    return answer


def leave_to_pool(jobs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The jobs the push dispatcher must not take while the pool owns this lane.

    Returned unchanged when the switch is off, so the worker's only cost is one stat.
    Called from `Worker._loop`; nothing else in dispatch changes.
    """
    if not enabled():
        return jobs
    return [job for job in jobs if not offers(job)]


def _eligibility(job: dict[str, Any]) -> dict[str, Any]:
    """What the fleet could do with this job right now, in `dispatch_eligibility`'s own shape."""
    from . import fleet

    return fleet.dispatch_eligibility(str(job.get("model_id") or ""),
                                      str(job.get("modality") or ""))


def _candidate_names(reading: dict[str, Any]) -> str:
    names = [str(c.get("label") or c.get("location_id") or "a Mac")
             for c in (reading.get("candidates") or [])[:4]]
    return ", ".join(names)


def _busy_names(reading: dict[str, Any]) -> str:
    """The locations that had the model and no room, for the busy ending's sentence."""
    names = [str(item.get("label") or item.get("location_id") or "a Mac")
             for item in (reading.get("rejections") or [])[:4]]
    return ", ".join(names) or "the Macs that can run it"


def settle_waiting(store: Any, *, now: float | None = None,
                   eligibility: Any = None) -> dict[str, int]:
    """Give every waiting pool job either a deadline it can see or a terminal answer.

    **A pool job waits for a claimant, not for a placement**, so the placement bound does not
    apply to it (`worker._sweep_placement_bound` skips the jobs this module owns). Its own
    ceiling is `wait_ceiling_seconds()` and it is on the row. At the deadline:

      * a Mac that could take the job right now and never claimed it → ``POOL_NEVER_CLAIMED``,
        naming it: waiting for a claim that never came is not progress;
      * only busy Macs → **progress beats the clock**: the deadline moves out one ceiling and
        the row says so, because a fleet that is working can still run this job;
      * nothing that could ever take it → ``POOL_NO_CLAIMANT``, naming what was looked for.

    Between deadlines the row's reason says what it is waiting for and how long is left. Every
    way out is terminal and different: a claim makes the job ``running`` (the lease's own expiry
    bounds it, and a late answer after that lapse is refused by the fence), and the two failures
    above each say why nothing was sent. Nothing here ever writes a job that is not in the pool.

    `eligibility` is injectable for tests; the default asks the live fleet.
    """
    out = {"checked": 0, "waiting": 0, "failed": 0}
    if not enabled():
        return out
    moment = time.time() if now is None else now
    read = getattr(store, "waiting_past", None)
    if read is None:
        return out
    ceiling = wait_ceiling_seconds()
    cap = wait_max_seconds()
    read_eligibility = eligibility or _eligibility
    defer = getattr(store, "defer", None)
    fail = getattr(store, "fail", None)
    for job in read(moment - _REPORT_AFTER_SECONDS):
        if not offers(job):
            continue
        job_id = str(job.get("id") or "")
        if not job_id:
            continue
        out["checked"] += 1
        created = float(job.get("created_at") or moment)
        with _wait_lock:
            deadline = min(_wait_deadlines.get(job_id, created + ceiling), created + cap)
        minutes = max(1, int((ceiling + 59) // 60))
        if moment < deadline:
            reason = (f"Waiting for a Mac to claim it — {int((deadline - moment) // 60) + 1}"
                      f" of {minutes} min allowed; ends by {_clock(deadline)} at the latest")
            if defer is not None and reason[:300] != str(job.get("defer_reason") or ""):
                defer(job_id, delay_s=0, reason=reason)
            out["waiting"] += 1
            continue
        reading = read_eligibility(job) or {}
        model_id = str(job.get("model_id") or "")
        if reading.get("available") and fail is not None:
            names = _candidate_names(reading) or "a Mac"
            fail(job_id, code="POOL_NEVER_CLAIMED", retryable=True, detail=(
                f"A Mac that can run '{model_id}' was free for {minutes} min and nothing"
                f" claimed this job: {names}. The pool takes work only when a controller or"
                f" one of its Macs asks for it; nothing was sent to any provider, so retrying"
                f" is safe."))
            out["failed"] += 1
            with _wait_lock:
                _wait_deadlines.pop(job_id, None)
            continue
        if reading.get("busy_only"):
            names = _busy_names(reading)
            if moment - created >= cap:
                # **Progress beats the clock, but the total cap beats progress.** The fleet
                # stayed busy for the whole allowance; this is a terminal answer, not another
                # renewal, or the wait would have no end at all.
                if fail is not None:
                    fail(job_id, code="POOL_FLEET_BUSY", retryable=True, detail=(
                        f"Every Mac that can run '{model_id}' stayed busy for"
                        f" {int((moment - created) // 60)} min, so the job was withdrawn from"
                        f" the pool: {names}. Nothing was sent to any provider, so retrying is"
                        f" safe."))
                    out["failed"] += 1
                with _wait_lock:
                    _wait_deadlines.pop(job_id, None)
                continue
            # The fleet can run this job, it is just working: one more window, never past the cap.
            with _wait_lock:
                _wait_deadlines[job_id] = min(moment + ceiling, created + cap)
            if defer is not None:
                defer(job_id, delay_s=0, reason=(
                    f"Waiting for a claimant — every Mac that can run '{model_id}' is busy"
                    f" ({names}); checked again in {minutes} min, ends by"
                    f" {_clock(min(moment + ceiling, created + cap))} at the latest"))
            out["waiting"] += 1
            continue
        if fail is not None:
            from . import fleet

            summary = (fleet.dispatch_reason_summary(reading) if reading.get("rejections")
                       else "no location's state could be read for this model")
            fail(job_id, code="POOL_NO_CLAIMANT", retryable=True, detail=(
                f"No Mac could take '{model_id}' in {minutes} min of waiting for a claimant —"
                f" {summary}. Nothing was sent to any provider, so retrying is safe."))
            out["failed"] += 1
            with _wait_lock:
                _wait_deadlines.pop(job_id, None)
    return out


@router.post("/v1/fleet/claim")
def claim(payload: dict[str, Any] = Body(default_factory=dict),
          authorization: str | None = Header(default=None)) -> Any:
    if not enabled():
        return _off()
    try:
        claimant = _claimant(authorization)
        stated = payload.get("claimant") if isinstance(payload.get("claimant"), dict) else {}
        stated_kind = str(stated.get("kind") or "")
        if claimant["kind"] == "node":
            if stated_kind == "worker" and direct_worker_claims_enabled():
                if str(stated.get("node_id") or "") not in ("", claimant["node_id"]):
                    raise PoolRefused(403, "CLAIMANT_MISMATCH", "this token is for another node")
                claimant = {**claimant, "kind": "worker"}
            else:
                if stated_kind not in ("", "node"):
                    raise PoolRefused(403, "CLAIMANT_MISMATCH",
                                      "the credential and the stated claimant kind disagree")
                if str(stated.get("node_id") or "") not in ("", claimant["node_id"]):
                    raise PoolRefused(403, "CLAIMANT_MISMATCH", "this token is for another node")
        else:
            if stated_kind == "worker":
                stated_node_id = str(stated.get("node_id") or "").strip() or None
                claimant = {**claimant, "kind": "worker", "node_id": stated_node_id}
            elif stated_kind not in ("", "controller"):
                raise PoolRefused(403, "CLAIMANT_MISMATCH",
                                  "the credential and the stated claimant kind disagree")
        now = time.time()
        span = payload.get("lease_seconds")
        try:
            span = float(span) if span is not None else None
        except (TypeError, ValueError):
            span = None
        if span is not None:
            span = min(max(span, _LEASE_MIN), _LEASE_MAX)
        found = pool().claim(_claimable(now), claimant,
                             resident_models=payload.get("resident_models") or (),
                             lease_seconds_for=span, now=now)
    except PoolRefused as exc:
        return _refusal(exc)
    if found is None:
        return JSONResponse(status_code=204, content=None)
    job = found.pop("job")
    params = job.get("params")
    if isinstance(params, str):
        try:
            params = json.loads(params)
        except ValueError:
            params = {}
    params = params or {}
    return {**found, "job": {
        "job_id": job["id"],
        "modality": job.get("modality"),
        "model_id": job.get("model_id"),
        "params": params,
        "priority": job.get("priority") or "normal",
        "caller": job.get("caller"),
        "created_at": job.get("created_at"),
    }}


@router.post("/v1/fleet/beat")
def beat(payload: dict[str, Any], authorization: str | None = Header(default=None)) -> Any:
    if not enabled():
        return _off()
    try:
        claimant = _claimant(authorization)
        return pool().beat(payload.get("claim_id"), payload.get("fencing"),
                           owner=claimant["owner"],
                           controller_id=claimant["controller_id"])
    except PoolRefused as exc:
        return _refusal(exc)


@router.post("/v1/fleet/release")
def release(payload: dict[str, Any], authorization: str | None = Header(default=None)) -> Any:
    if not enabled():
        return _off()
    try:
        claimant = _claimant(authorization)
        return pool().release(str(payload.get("claim_id") or ""), payload.get("fencing"),
                              owner=claimant["owner"])
    except PoolRefused as exc:
        return _refusal(exc)


@router.post("/v1/fleet/answer")
def answer(payload: dict[str, Any], authorization: str | None = Header(default=None)) -> Any:
    if not enabled():
        return _off()
    try:
        claimant = _claimant(authorization)
        verdict = payload.get("answer") if isinstance(payload.get("answer"), dict) else {}
        if verdict.get("state") not in ("succeeded", "failed"):
            raise PoolRefused(422, "ANSWER_INVALID",
                              "answer.state must be 'succeeded' or 'failed'")
        claim_id = str(payload.get("claim_id") or "")
        lease = pool().check_lease(claim_id, payload.get("fencing"), owner=claimant["owner"])
        declared = verdict.get("artifacts") if isinstance(verdict.get("artifacts"), list) else []
        if verdict["state"] == "succeeded" and declared:
            # **An answer may not declare files that never arrived.** Settling `succeeded` on
            # the Hub's word alone published asset URLs that 404 — a success nobody can open is
            # worse than a refusal. The files are counted on the job, not taken from the answer.
            row = pool().store.get(lease["job_id"]) or {}
            recorded = row.get("artifacts_json")
            try:
                recorded = json.loads(recorded) if isinstance(recorded, str) else (recorded or [])
            except ValueError:
                recorded = []
            present = [a for a in recorded if isinstance(a, dict) and a.get("path")
                       and os.path.isfile(str(a["path"]))]
            if len(present) < len(declared):
                raise PoolRefused(
                    409, "ARTIFACTS_MISSING",
                    f"this answer declares {len(declared)} artefact(s), but {len(present)}"
                    f" arrived with a file on disk. Upload each one with"
                    f" POST /v1/fleet/claim/{claim_id}/artifact before answering; nothing was"
                    f" settled and the lease is unchanged.",
                )
        settled = pool().answer(claim_id, payload.get("fencing"), owner=claimant["owner"])
    except PoolRefused as exc:
        return _refusal(exc)
    store = pool().store

    job_id = settled["job_id"]
    if verdict["state"] == "succeeded":
        store.succeed(
            job_id,
            artifacts=verdict.get("artifacts") or None,
            result=verdict.get("result") or None,
            media_type=verdict.get("media_type") or None,
        )
    else:
        error = verdict.get("error") if isinstance(verdict.get("error"), dict) else {}
        store.fail(job_id, code=str(error.get("code") or "REMOTE_FAILED"),
                   detail=str(error.get("detail") or "the claiming node reported a failure"),
                   retryable=bool(error.get("retryable")))
    return {"settled": True, "state": verdict["state"], "job_id": job_id}


@router.post("/v1/fleet/claim/{claim_id}/artifact")
async def upload_artifact(claim_id: str, file: UploadFile = File(...),
                          mediaType: str = Form(default=""),
                          fencing: str = Form(default=""),
                          authorization: str | None = Header(default=None)) -> Any:
    """A claimant uploads one finished file for the job its lease holds.

    The same door a browser worker uses for its result (`/api/workers/jobs/{id}/result`), and
    the same settlement: `worker.settle_result` checks the artefact, reserves disk room, writes
    it under `ARTIFACT_DIR` and settles the job, so every existing Story route serves it. The
    fence is checked before a byte is kept — a lapsed or replaced lease records nothing.
    """
    if not enabled():
        return _off()
    try:
        claimant = _claimant(authorization)
        try:
            fence = int(str(fencing))
        except ValueError:
            raise PoolRefused(422, "FENCE_INVALID",
                              "fencing must be the integer the claim returned") from None
        lease = pool().check_lease(claim_id, fence, owner=claimant["owner"])
        media = (mediaType or "").split(";")[0].strip().lower()
        if not media or "/" not in media:
            raise PoolRefused(422, "ARTIFACT_INVALID",
                              "mediaType must be stated, for example image/png")
        content = await file.read(MAX_ARTIFACT_BYTES + 1)
        if len(content) > MAX_ARTIFACT_BYTES:
            raise PoolRefused(413, "ARTIFACT_TOO_LARGE",
                              f"an artefact may be at most {MAX_ARTIFACT_BYTES} bytes")
        if not content:
            raise PoolRefused(422, "ARTIFACT_INVALID", "the uploaded file is empty")
    except PoolRefused as exc:
        return _refusal(exc)
    from . import worker as worker_module
    from .adapters.base import BackendError, BackendResult

    store = pool().store
    try:
        settled = worker_module.settle_result(
            lease["job_id"], BackendResult(content=content, media_type=media), store)
    except BackendError as exc:
        return JSONResponse(status_code=422,
                            content={"code": "ARTIFACT_INVALID", "detail": str(exc)})
    return {"uploaded": True, "job_id": lease["job_id"], "bytes": len(content),
            "media_type": media, "settled": settled}


@router.post("/v1/fleet/nodes")
def mint_node(payload: dict[str, Any], authorization: str | None = Header(default=None)) -> Any:
    """A controller mints one node's claim token. The token is returned once, never shown again."""
    if not enabled():
        return _off()
    try:
        claimant = _claimant(authorization)
        if claimant["kind"] != "controller":
            raise PoolRefused(403, "CONTROLLER_ONLY",
                              "a node token may claim and answer; only a controller pairs nodes")
        return mint_node_token(claimant["controller_id"], str(payload.get("node_id") or ""))
    except PoolRefused as exc:
        return _refusal(exc)


@router.get("/v1/fleet/nodes")
def list_nodes(request: Request, authorization: str | None = Header(default=None)) -> Any:
    """A controller lists its own nodes' tokens; an operator lists every controller's."""
    if not enabled():
        return _off()
    try:
        claimant = _claimant(authorization)
        if claimant["kind"] != "controller":
            raise PoolRefused(403, "CONTROLLER_ONLY", "a node token may not list node tokens")
        return {"nodes": node_tokens(claimant["controller_id"])}
    except PoolRefused as exc:
        if exc.code != "BAD_CREDENTIAL":
            return _refusal(exc)
        from .admin import require_admin

        require_admin(request, authorization)
        return {"nodes": node_tokens()}


@router.delete("/v1/fleet/nodes/{node_id}")
def revoke_node(node_id: str, request: Request, controller_id: str | None = Query(default=None),
                authorization: str | None = Header(default=None)) -> Any:
    """Revoke one node's token. A controller may revoke its own; an operator must name the owner."""
    if not enabled():
        return _off()
    try:
        claimant = _claimant(authorization)
        if claimant["kind"] != "controller":
            raise PoolRefused(403, "CONTROLLER_ONLY", "a node token may not revoke tokens")
        return {"revoked": revoke_node_token(claimant["controller_id"], node_id)}
    except PoolRefused as exc:
        if exc.code != "BAD_CREDENTIAL":
            return _refusal(exc)
        from .admin import require_admin

        require_admin(request, authorization)
        if not controller_id:
            return JSONResponse(status_code=422, content={
                "code": "CONTROLLER_REQUIRED",
                "detail": "an operator revoke must name controller_id: a node id alone can"
                          " exist on more than one controller",
            })
        return {"revoked": revoke_node_token(controller_id, node_id)}


@router.get("/v1/fleet/pool")
def pool_status(request: Request, authorization: str | None = Header(default=None)) -> Any:
    """Operator view. Scoped by the same dependency every other admin route uses."""
    from .admin import require_admin

    require_admin(request, authorization)
    return pool().status()
