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

import atexit
import json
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


def _settings(*, enabled: bool = True) -> None:
    claim_pool.SETTINGS_PATH.write_text(
        json.dumps({"enabled": enabled, "lease_seconds": LEASE}), encoding="utf-8")
    claim_pool.reset_for_tests()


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
