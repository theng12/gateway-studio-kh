#!/usr/bin/env python3
"""The fleet claim pool: one job, one lease; controllers before their nodes; fencing.

    .venv/bin/python tests/test_claim_pool.py

Owner's model (2026-12-01): the Gateway is the one place a job can be claimed from. A
controller claims on behalf of its fleet while it is alive; its nodes claim directly only
after the controller's lease has lapsed; a lapsed lease's late answer is refused.

The pool is exercised directly against a real `JobStore`, because the lease's atomicity is
the store's own `mark_running`/`unclaim` pair — a fake store would test nothing.
"""
from __future__ import annotations

import asyncio
import atexit
import json
import os
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

_TMP = Path(tempfile.mkdtemp(prefix="gateway-claim-pool-"))
atexit.register(lambda: __import__("shutil").rmtree(_TMP, ignore_errors=True))
os.environ.update({
    "GATEWAY_APP_SUPPORT": str(_TMP),
    "GATEWAY_DATA": str(_TMP / "data"),
    "GATEWAY_ARTIFACTS": str(_TMP / "data" / "artifacts"),
    "GATEWAY_DB": str(_TMP / "data" / "jobs.sqlite3"),
    "GATEWAY_CREDENTIALS": str(_TMP / "data" / "credentials.json"),
    "GATEWAY_MODEL_CACHE": str(_TMP / "data" / "models_cache.json"),
    "GATEWAY_ENV_FILE": str(_TMP / ".env"),
    "GATEWAY_CLAIM_POOL": str(_TMP / "fleet-claims.local.json"),
    "GATEWAY_FLEET_NODES": str(_TMP / "fleet-nodes.json"),
    "STUDIOHUB_READY_FILE": str(_TMP / "no-hub.json"),
    "GATEWAY_NO_MIGRATE": "1",
    "GATEWAY_API_KEY": "ceiling-key",
})

from unittest.mock import patch  # noqa: E402

from gateway import claim_pool  # noqa: E402
from gateway.claim_pool import Pool, PoolRefused  # noqa: E402
from gateway.store import JobStore  # noqa: E402

CONTROLLER = "ctr-1"
NODE = {"kind": "node", "controller_id": CONTROLLER, "node_id": "office-imac",
        "owner": f"{CONTROLLER}/office-imac"}
CTRL = {"kind": "controller", "controller_id": CONTROLLER, "owner": CONTROLLER}
LEASE = 60.0


def _submit(store: JobStore, label: str) -> dict:
    row, created = store.submit(
        modality="image", model_id=label, params={"prompt": label},
        idempotency_key=f"pool-{label}", provider_id=None,
    )
    assert created
    return row


def _settings(*, enabled: bool = True, ceiling: float = 900.0,
              max_seconds: float = 3600.0) -> None:
    claim_pool.SETTINGS_PATH.write_text(
        json.dumps({"enabled": enabled, "lease_seconds": LEASE,
                    "wait_ceiling_seconds": ceiling,
                    "wait_max_seconds": max_seconds}), encoding="utf-8")
    claim_pool.reset_for_tests()


PNG = (b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\x0d" + b"IHDR"
       + (1).to_bytes(4, "big") + (1).to_bytes(4, "big") + b"\x08\x06\x00\x00\x00"
       + b"\x00" * 16)


class _FakeUpload:
    """An UploadFile's one useful verb."""

    def __init__(self, data: bytes) -> None:
        self._data = data

    async def read(self, limit: int = -1) -> bytes:
        return self._data if limit < 0 else self._data[:limit]


class _WaitStore:
    """Only what the waiting rule asks of a store."""

    def __init__(self, jobs: list[dict]) -> None:
        self.jobs = jobs
        self.deferred: dict[str, str] = {}
        self.failed: dict[str, tuple[str, str]] = {}

    def waiting_past(self, cutoff: float) -> list[dict]:
        return [job for job in self.jobs if job["created_at"] <= cutoff]

    def defer(self, job_id: str, *, delay_s: float, reason: str) -> bool:
        self.deferred[job_id] = reason
        return True

    def fail(self, job_id: str, *, code: str, detail: str, retryable: bool = False) -> bool:
        self.failed[job_id] = (code, detail)
        return True


def _pool_job(job_id: str, created: float) -> dict:
    return {"id": job_id, "model_id": "flow::image", "modality": "image",
            "created_at": created, "params": "{}"}


class ClaimPoolTests(unittest.TestCase):
    def setUp(self) -> None:
        _settings()
        self.store = JobStore(_TMP / f"{self._testMethodName}.sqlite3")
        self.pool = Pool(self.store, _TMP / f"{self._testMethodName}-leases.sqlite3")
        self.addCleanup(self.pool.close)
        self.addCleanup(self.store.close)

    def test_one_job_is_never_leased_twice(self) -> None:
        job = _submit(self.store, "only-one")
        second_writer = Pool(self.store, self.pool.path)  # its own connection, same table
        self.addCleanup(second_writer.close)
        got: list[dict] = []

        def take(pool: Pool) -> None:
            found = pool.claim([job], CTRL)
            if found is not None:
                got.append(found)

        threads = [threading.Thread(target=take, args=(pool,))
                   for pool in (self.pool, second_writer)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertEqual(len(got), 1, "exactly one claimer may hold the job")
        self.assertIsNone(self.pool.claim([job], CTRL), "a taken job is not claimable again")
        self.assertEqual(self.store.get(job["id"])["state"], "running")

    def test_a_live_controller_lease_blocks_its_nodes(self) -> None:
        first = _submit(self.store, "controller-work")
        more = _submit(self.store, "node-work")
        lease = self.pool.claim([first], CTRL)
        self.assertIsNotNone(lease)
        self.assertTrue(self.pool.live(CONTROLLER))

        with self.assertRaises(PoolRefused) as refused:
            self.pool.claim([more], NODE)
        self.assertEqual(refused.exception.code, "CONTROLLER_LEASING")

        # An idle controller stays live by beating without a claim, and its nodes stay out.
        self.pool.beat(None, None, owner=CONTROLLER, controller_id=CONTROLLER)
        with self.assertRaises(PoolRefused):
            self.pool.claim([more], NODE)

    def test_the_lease_expires_and_a_node_may_claim(self) -> None:
        job = _submit(self.store, "expiring")
        lease = self.pool.claim([job], CTRL, lease_seconds_for=LEASE, now=1000.0)
        self.assertIsNotNone(lease)
        later = 1000.0 + LEASE + 1.0

        with self.assertRaises(PoolRefused):
            self.pool.claim([job], NODE, now=1000.0 + LEASE - 1.0)  # still inside the lease

        found = self.pool.claim([job], NODE, now=later)
        self.assertIsNotNone(found, "the lapsed lease released the job to the node")
        self.assertGreater(found["fencing"], lease["fencing"], "a new grant gets a new fence")
        self.assertEqual(self.store.get(job["id"])["state"], "running")
        self.assertEqual(self.store.get(job["id"])["attempt_count"], 1,
                         "the lapse returned the job with no attempt spent")

    def test_a_lapsed_leases_answer_is_refused(self) -> None:
        job = _submit(self.store, "late-answer")
        old = self.pool.claim([job], CTRL, lease_seconds_for=LEASE, now=2000.0)
        self.assertIsNotNone(old)
        fresh = self.pool.claim([job], NODE, now=2000.0 + LEASE + 1.0)
        self.assertIsNotNone(fresh)

        with self.assertRaises(PoolRefused) as refused:
            self.pool.answer(old["claim_id"], old["fencing"], owner=CONTROLLER,
                             now=2000.0 + LEASE + 2.0)
        self.assertEqual(refused.exception.code, "LEASE_LAPSED")
        self.assertEqual(self.store.get(job["id"])["state"], "running",
                         "a refused answer recorded nothing against the job")

        settled = self.pool.answer(fresh["claim_id"], fresh["fencing"], owner=NODE["owner"],
                                   now=2000.0 + LEASE + 3.0)
        self.assertEqual(settled["job_id"], job["id"])
        # An answered lease is settled by its answer, never handed back to the queue: a job
        # that reappeared in `due()` here could be dispatched while the answer was settling.
        self.assertEqual(self.store.get(job["id"])["state"], "running")
        self.assertNotIn(job["id"], [row["id"] for row in self.store.due(time.time() + 3600)])
        with self.assertRaises(PoolRefused):
            self.pool.answer(fresh["claim_id"], fresh["fencing"], owner=NODE["owner"])

    def test_a_pool_job_no_mac_could_take_ends_at_its_ceiling(self) -> None:
        _settings(ceiling=900)
        job = _pool_job("j-nothing", 1000.0)
        store = _WaitStore([job])
        reading = {"available": False, "busy_only": False, "candidates": [],
                   "rejections": [{"label": "office-imac", "reason": "offline"}]}
        with patch.object(claim_pool, "offers", return_value=True):
            out = claim_pool.settle_waiting(store, now=1901.0,
                                            eligibility=lambda _: reading)
        self.assertEqual(out["failed"], 1)
        code, detail = store.failed["j-nothing"]
        self.assertEqual(code, "POOL_NO_CLAIMANT")
        self.assertIn("No Mac could take 'flow::image'", detail)
        self.assertIn("office-imac", detail)
        self.assertIn("retrying is safe", detail)

    def test_a_pool_job_an_idle_mac_never_claimed_ends_with_that_reason(self) -> None:
        _settings(ceiling=900)
        job = _pool_job("j-idle", 1000.0)
        store = _WaitStore([job])
        reading = {"available": True, "busy_only": False,
                   "candidates": [{"label": "office-imac-green"}], "rejections": []}
        with patch.object(claim_pool, "offers", return_value=True):
            claim_pool.settle_waiting(store, now=1901.0, eligibility=lambda _: reading)
        code, detail = store.failed["j-idle"]
        self.assertEqual(code, "POOL_NEVER_CLAIMED")
        self.assertIn("office-imac-green", detail)
        self.assertIn("was free for 15 min", detail)

    def test_progress_beats_the_clock_for_a_busy_fleet(self) -> None:
        _settings(ceiling=900)
        job = _pool_job("j-busy", 1000.0)
        store = _WaitStore([job])
        busy = {"available": False, "busy_only": True, "candidates": [],
                "rejections": [{"label": "office-imac", "reason": "no_slot"}]}
        with patch.object(claim_pool, "offers", return_value=True):
            first = claim_pool.settle_waiting(store, now=1901.0, eligibility=lambda _: busy)
            # The deadline moved out one ceiling; the same job at the old deadline is not failed.
            second = claim_pool.settle_waiting(store, now=1901.0 + 899.0,
                                               eligibility=lambda _: busy)
            third = claim_pool.settle_waiting(store, now=1901.0 + 901.0,
                                              eligibility=lambda _: busy)
        self.assertEqual((first["failed"], second["failed"], third["failed"]), (0, 0, 0))
        self.assertIn("busy", store.deferred["j-busy"])
        self.assertEqual(third["waiting"], 1)

    def test_a_busy_fleet_ends_at_the_total_cap(self) -> None:
        """Progress beats the clock, the cap beats progress: a busy fleet is not endless.

        Every extension stays under `wait_max_seconds` (one hour here); at the cap the job ends
        `POOL_FLEET_BUSY` naming the Macs that stayed busy, rather than renewing for ever.
        """
        _settings(ceiling=900, max_seconds=3600)
        job = _pool_job("j-endless", 1000.0)
        store = _WaitStore([job])
        busy = {"available": False, "busy_only": True, "candidates": [],
                "rejections": [{"label": "office-imac", "reason": "no_slot"},
                               {"label": "shops-imac", "reason": "spent"}]}
        results = []
        with patch.object(claim_pool, "offers", return_value=True):
            # 15, 30 and 45 minutes: each one renews the wait.
            for offset in (901.0, 1801.0, 2701.0):
                out = claim_pool.settle_waiting(store, now=1000.0 + offset,
                                                eligibility=lambda _: busy)
                results.append(out["failed"])
            final = claim_pool.settle_waiting(store, now=1000.0 + 3601.0,
                                              eligibility=lambda _: busy)
        self.assertEqual(results, [0, 0, 0], "below the cap the busy fleet keeps the job waiting")
        self.assertEqual(final["failed"], 1)
        code, detail = store.failed["j-endless"]
        self.assertEqual(code, "POOL_FLEET_BUSY")
        self.assertIn("office-imac", detail)
        self.assertIn("shops-imac", detail)
        self.assertIn("stayed busy for 60 min", detail)
        self.assertIn("retrying is safe", detail)

    def test_a_busy_wait_shows_its_absolute_end(self) -> None:
        _settings(ceiling=900, max_seconds=3600)
        job = _pool_job("j-clock", 1000.0)
        store = _WaitStore([job])
        busy = {"available": False, "busy_only": True, "candidates": [],
                "rejections": [{"label": "office-imac", "reason": "no_slot"}]}
        with patch.object(claim_pool, "offers", return_value=True):
            first = claim_pool.settle_waiting(store, now=2000.0,
                                              eligibility=lambda _: busy)
            reading_reason = store.deferred["j-clock"]
        self.assertEqual(first["failed"], 0, "the ordinary busy extension still works")
        self.assertIn("busy", reading_reason)
        self.assertRegex(reading_reason, r"ends by \d{1,2}:\d{2} at the latest",
                         "the row names the time after which it ends either way")
        # And a job inside its first window carries the same absolute end.
        store.jobs[0]["defer_reason"] = "Waiting for a Mac to claim it"
        with patch.object(claim_pool, "offers", return_value=True):
            claim_pool.settle_waiting(store, now=1100.0,
                                      eligibility=lambda _: busy)
        self.assertRegex(store.deferred["j-clock"], r"ends by \d{1,2}:\d{2}")

    def test_a_claim_inside_the_ceiling_still_runs(self) -> None:
        _settings(ceiling=900)
        job = _submit(self.store, "claimed-in-time")
        busy = {"available": False, "busy_only": True, "candidates": [],
                "rejections": [{"label": "office-imac", "reason": "no_slot"}]}
        created = float(self.store.get(job["id"])["created_at"])
        with patch.object(claim_pool, "offers", return_value=True):
            early = claim_pool.settle_waiting(self.store, now=created + 840.0,
                                              eligibility=lambda _: busy)
            self.assertEqual(early["failed"], 0)
            found = self.pool.claim([job], CTRL)
            self.assertIsNotNone(found, "a claim at 14 minutes is not refused")
            late = claim_pool.settle_waiting(self.store, now=created + 960.0,
                                             eligibility=lambda _: busy)
        self.assertEqual(late["failed"], 0, "a claimed job is not in the waiting set")
        self.assertEqual(self.store.get(job["id"])["state"], "running")

    def _leased_job(self, label: str) -> tuple[dict, dict, str]:
        """A submitted job leased to a node token; returns (job, lease, token)."""
        job = _submit(self.store, label)
        token = claim_pool.mint_node_token(CONTROLLER, NODE["node_id"])["node_token"]
        lease = self.pool.claim([job], NODE)
        self.assertIsNotNone(lease)
        return job, lease, token

    def _upload(self, lease: dict, token: str, data: bytes = PNG,
                media: str = "image/png") -> object:
        with patch.object(claim_pool, "pool", lambda: self.pool):
            return asyncio.run(claim_pool.upload_artifact(
                claim_id=lease["claim_id"], file=_FakeUpload(data), mediaType=media,
                fencing=str(lease["fencing"]), authorization="Bearer " + token))

    def test_an_uploaded_artifact_settles_the_job_and_is_served(self) -> None:
        job, lease, token = self._leased_job("upload-settles")
        with patch.object(claim_pool, "offers", return_value=True):
            answer = self._upload(lease, token)
        self.assertIsInstance(answer, dict)
        self.assertTrue(answer["settled"])
        row = self.store.get(job["id"])
        self.assertEqual(row["state"], "succeeded")
        artifacts = json.loads(row["artifacts_json"])
        path = artifacts[0]["path"]
        self.assertTrue(os.path.isfile(path))
        self.assertEqual(open(path, "rb").read(), PNG)
        self.assertEqual(row["asset_path"], path)

        # The bytes are served by the existing route, not a new one. `api` binds the store at
        # import, so the route is pointed at this test's store.
        from fastapi.testclient import TestClient
        from gateway import api as api_module

        with patch.object(api_module, "store", self.store):
            response = TestClient(api_module.app).get(
                f"/v1/images/{job['id']}/file",
                headers={"Authorization": f"Bearer {os.environ['GATEWAY_API_KEY']}"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, PNG)

    def test_a_lapsed_lease_refuses_the_upload_and_records_nothing(self) -> None:
        job = _submit(self.store, "upload-late")
        token = claim_pool.mint_node_token(CONTROLLER, NODE["node_id"])["node_token"]
        early = self.pool.claim([job], NODE, lease_seconds_for=0.01)
        self.assertIsNotNone(early)
        time.sleep(0.05)  # the lease lapses on its own clock
        refused = self._upload(early, token)
        self.assertEqual(refused.status_code, 409)
        self.assertEqual(json.loads(refused.body)["code"], "LEASE_LAPSED")
        row = self.store.get(job["id"])
        self.assertNotEqual(row["state"], "succeeded")
        self.assertFalse(row.get("artifacts_json") and json.loads(row["artifacts_json"]))

    def test_a_node_cannot_upload_for_a_job_it_does_not_hold(self) -> None:
        job = _submit(self.store, "upload-not-yours")
        held = self.pool.claim([job], CTRL)  # the controller holds it
        self.assertIsNotNone(held)
        other = claim_pool.mint_node_token(CONTROLLER, "another-mac")["node_token"]
        refused = self._upload(held, other)
        self.assertEqual(refused.status_code, 403)
        self.assertEqual(json.loads(refused.body)["code"], "LEASE_NOT_YOURS")
        self.assertNotEqual(self.store.get(job["id"])["state"], "succeeded")

    def test_an_oversize_upload_names_its_ceiling(self) -> None:
        job, lease, token = self._leased_job("upload-oversize")
        with patch.object(claim_pool, "MAX_ARTIFACT_BYTES", 1024):
            refused = self._upload(lease, token, data=b"x" * 1025)
        self.assertEqual(refused.status_code, 413)
        body = json.loads(refused.body)
        self.assertEqual(body["code"], "ARTIFACT_TOO_LARGE")
        self.assertIn("1024 bytes", body["detail"])
        self.assertNotEqual(self.store.get(job["id"])["state"], "succeeded")

    def test_the_artefact_door_opens_only_for_a_claimant_credential(self) -> None:
        """The upload middleware refuses the body before it is spooled — so the door must open
        for a `gcn_` token, and only while the pool is on."""
        from fastapi.testclient import TestClient
        from gateway import api as api_module

        client = TestClient(api_module.app)
        body = {"file": ("a.png", PNG, "image/png")}
        form = {"mediaType": "image/png", "fencing": "1"}
        with patch.object(claim_pool, "pool", lambda: self.pool), \
             patch.object(api_module, "store", self.store):
            anonymous = client.post("/v1/fleet/claim/c_x/artifact", files=body, data=form)
            self.assertEqual(anonymous.status_code, 401,
                             "no credential: refused before the bytes are read")
            token = claim_pool.mint_node_token(CONTROLLER, NODE["node_id"])["node_token"]
            named = client.post("/v1/fleet/claim/c_x/artifact", files=body, data=form,
                                headers={"Authorization": "Bearer " + token})
        self.assertEqual(named.status_code, 409, "the credential passes; the fence refuses")
        self.assertEqual(named.json()["code"], "LEASE_LAPSED")

    def test_an_answer_declaring_files_that_never_arrived_does_not_succeed(self) -> None:
        job, lease, token = self._leased_job("answer-without-file")
        auth = "Bearer " + token
        declared = {"claim_id": lease["claim_id"], "fencing": lease["fencing"],
                    "answer": {"state": "succeeded",
                               "artifacts": [{"media_type": "image/png", "bytes": len(PNG)}]}}
        with patch.object(claim_pool, "pool", lambda: self.pool):
            refused = claim_pool.answer(declared, authorization=auth)
        self.assertEqual(refused.status_code, 409)
        self.assertEqual(json.loads(refused.body)["code"], "ARTIFACTS_MISSING")
        row = self.store.get(job["id"])
        self.assertEqual(row["state"], "running", "nothing was settled on the Hub's word")

        with patch.object(claim_pool, "offers", return_value=True):
            self._upload(lease, token)
            with patch.object(claim_pool, "pool", lambda: self.pool):
                settled = claim_pool.answer(declared, authorization=auth)
        self.assertEqual(settled["state"], "succeeded")
        self.assertEqual(self.store.get(job["id"])["state"], "succeeded")

    def test_the_switch_is_off_until_it_is_written(self) -> None:
        claim_pool.SETTINGS_PATH.unlink()
        claim_pool.reset_for_tests()
        jobs = [_submit(self.store, "off-by-default")]
        self.assertFalse(claim_pool.enabled())
        self.assertIs(claim_pool.leave_to_pool(jobs), jobs, "off leaves dispatch exactly as it was")

    def test_a_node_proves_itself_with_its_own_token(self) -> None:
        minted = claim_pool.mint_node_token(CONTROLLER, NODE["node_id"])
        token = minted["node_token"]
        self.assertTrue(token.startswith("gcn_"))
        # Only the digest is kept: the token itself must never be readable on disk.
        self.assertNotIn(token, claim_pool.NODES_PATH.read_text())

        who = claim_pool._claimant("Bearer " + token)
        self.assertEqual((who["kind"], who["owner"]), ("node", NODE["owner"]))

        # Minting again rotates: the old token stops working in the same call.
        rotated = claim_pool.mint_node_token(CONTROLLER, NODE["node_id"])
        with self.assertRaises(PoolRefused) as refused:
            claim_pool._claimant("Bearer " + token)
        self.assertEqual(refused.exception.code, "NODE_TOKEN_REFUSED")
        self.assertEqual(claim_pool._claimant("Bearer " + rotated["node_token"])["owner"],
                         NODE["owner"])

        # Revoking one node revokes exactly that node.
        self.assertEqual(claim_pool.revoke_node_token(CONTROLLER, NODE["node_id"]), 1)
        with self.assertRaises(PoolRefused):
            claim_pool._claimant("Bearer " + rotated["node_token"])
        self.assertEqual(claim_pool.revoke_node_token(CONTROLLER, NODE["node_id"]), 0)

        with self.assertRaises(PoolRefused):
            claim_pool._claimant("Bearer not-a-token")

if __name__ == "__main__":
    unittest.main(verbosity=2)
