"""Automatic scaling (Hub fleet + extension workers) and persistent quota/reset tracking."""
import os
import time
import unittest
from unittest.mock import patch

from tests._isolation import sandbox_env

sandbox_env("gateway-ext-scale-quota-")
os.environ.setdefault("GATEWAY_HOST", "127.0.0.1")

from fastapi.testclient import TestClient

from gateway import api, catalog, concurrency, constants, extension_accounts as ea, extension_workers as ew, fleet, runtime
from gateway.store import JobStore
from gateway.worker import Worker
from tests.extension_account_fixture import fixture_offers, iso, observed_account


class ExtensionAndHubAutoScalingTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {ew.SWITCH: "1"})
        env.start()
        self.addCleanup(env.stop)
        ew.reset_for_tests()
        concurrency.reset_for_tests()
        self.addCleanup(ew.reset_for_tests)
        self.addCleanup(concurrency.reset_for_tests)
        fixture_offers(self)
        self.client = TestClient(api.app, client=("127.0.0.1", 40200))

    def _register_ready_worker(self, worker_id: str, account_id: str, *, kind: str = "all",
                               provider: str = "flow", balance: float | None = 500.0):
        token = ew.mint(worker_id, kind, dispatch_enabled=True)
        headers = {"Authorization": f"Bearer {token}"}
        bal = None if balance is None else {
            "value": balance,
            "unit": "characters" if provider == "elevenlabs_web" else "credits",
            "source": "test.probe",
            "observedAt": iso(),
        }
        acct = observed_account(provider=provider, accountId=account_id, balance=bal)
        resp = self.client.post("/api/workers/telemetry", headers=headers,
                                json={"workerId": worker_id, "kind": kind, "account": acct})
        self.assertEqual(resp.status_code, 200, resp.text)
        return token, acct

    def test_fleet_lanes_include_chat_and_video_and_hub_bypasses_default_global(self):
        self.assertIn("chat", concurrency.FLEET_LANES)
        self.assertIn("video", concurrency.FLEET_LANES)
        site = {
            "id": "ctrl-chat",
            "provider_id": "studio-hub-ctrl-chat",
            "label": "ctrl-chat",
            "reachable": True,
            "machines": [],
            "machine_summary": {"reachable": 10},
            "running_jobs": [],
            "model_supply": {"qwen3-next": {"eligible": 10, "available": 10}},
            "capacity": {"queue_depth": 0, "by_operation": {
                "chat.completion": {"eligible_physical_machine_slots_total": 10, "available_physical_machine_slots": 10},
                "video.generation": {"eligible_physical_machine_slots_total": 8, "available_physical_machine_slots": 8},
            }},
        }
        worker = Worker(runtime.store)
        with patch("gateway.fleet.snapshot", return_value={"generated_at": time.time(), "locations": [site]}), \
                patch.object(fleet, "is_paused_provider", return_value=False), \
                patch.object(concurrency, "global_budget",
                             return_value=concurrency.Budget(limit=4, source=concurrency.SOURCE_GATEWAY, detail="default 4")):
            admitted_chat = [
                worker._admit({"id": f"c-{i}", "provider_id": "studio-hub-ctrl-chat",
                               "modality": "chat", "model_id": "qwen3-next", "params": {}})
                for i in range(10)
            ]
        self.assertEqual(sum(1 for ok in admitted_chat if ok), 10)

    def test_extension_budget_scales_with_ready_workers_respects_cap_and_bypasses_global_4(self):
        # 5 ready workers online -> automatically admits 5 concurrent image jobs (even with global=4)
        for i in range(5):
            self._register_ready_worker(f"ext-w-{i}", f"flow.acct.{i}")

        self.assertEqual(ew.broker.ready_worker_count("image"), 5)
        budget = concurrency.extension_budget("story-studio-image")
        self.assertEqual((budget.limit, budget.source), (5, concurrency.SOURCE_EXTENSION))

        with patch("gateway.fleet.snapshot", return_value={"locations": []}), \
                patch.object(concurrency, "_settings_providers", return_value={"openai-direct": {"limit": 10}}), \
                patch.object(concurrency, "global_budget",
                             return_value=concurrency.Budget(limit=4, source=concurrency.SOURCE_GATEWAY, detail="default 4")):
            worker = Worker(runtime.store)
            admitted = [
                worker._admit({"id": f"img-{i}", "provider_id": "story-studio-image",
                               "modality": "image", "model_id": "BELUGA", "params": {}})
                for i in range(6)
            ]
            self.assertEqual(admitted, [True, True, True, True, True, False])

            # Cloud jobs still respect global=4 while 5 extension jobs are running
            admitted_cloud = [
                worker._admit({"id": f"cld-{i}", "provider_id": "openai-direct",
                               "modality": "chat", "model_id": "gpt-5", "params": {}})
                for i in range(5)
            ]
            self.assertEqual(admitted_cloud, [True, True, True, True, False])

            # admission() + catalog reflect live extension concurrency
            published = constants.admission()
            self.assertEqual(published["concurrency_by_modality"]["image"], 5)
            self.assertEqual(published["burst_concurrency_ceiling"], 5)

        # Operator explicit cap clamps automatic scaling cleanly
        with patch.object(concurrency, "_settings_providers", return_value={"story-studio-image": {"limit": 3}}):
            capped = concurrency.extension_budget("story-studio-image")
            self.assertEqual((capped.limit, capped.source), (3, concurrency.SOURCE_CURATED))

    def test_fifty_extension_workers_scale_and_exclude_exhausted_paid_workers(self):
        for i in range(50):
            self._register_ready_worker(f"mac-w-{i}", f"flow.fleet.{i}", kind="all",
                                        balance=(0.0 if i < 10 else 200.0))
        # Image includes zero-credit Flow workers (BELUGA 0-cr jobs can still run),
        # while paid-only video excludes exhausted workers.
        self.assertEqual(concurrency.extension_budget("story-studio-image").limit, 50)
        self.assertEqual(concurrency.extension_budget("story-studio-video").limit, 40)


class PersistentQuotaAndFailoverTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {ew.SWITCH: "1"})
        env.start()
        self.addCleanup(env.stop)
        ew.reset_for_tests()
        self.addCleanup(ew.reset_for_tests)
        fixture_offers(self)
        self.local = TestClient(api.app, client=("127.0.0.1", 40201))

    def _setup_worker(self, worker_id: str, kind: str, provider: str, account_id: str,
                      *, balance=None, plan=None, quota_cadence=None):
        token = ew.mint(worker_id, kind, dispatch_enabled=True)
        headers = {"Authorization": f"Bearer {token}"}
        obs = observed_account(
            provider=provider,
            accountId=account_id,
            balance=balance,
            plan=plan,
            **({"quotaCadence": quota_cadence} if quota_cadence else {}),
        )
        r = self.local.post("/api/workers/telemetry", headers=headers,
                            json={"workerId": worker_id, "kind": kind, "account": obs})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(runtime.store.extension_account_set_enabled(provider, account_id, True))
        return token, headers, obs

    def test_exhausted_flow_skips_paid_video_but_runs_zero_credit_beluga_and_persists_restart(self):
        bal_zero = {"value": 0, "unit": "credits", "source": "flow.nzlxg", "observedAt": iso()}
        _, headers, obs = self._setup_worker(
            "flow-w1", "all", "flow", "flow.empty", balance=bal_zero, quota_cadence="daily",
        )
        status = runtime.store.extension_account_quota_status("flow", "flow.empty")
        self.assertEqual(status["quota_state"], "exhausted")
        self.assertEqual(status["quota_cadence"], "daily")
        self.assertIsNotNone(status["reset_at"])

        # Survives Gateway restart (new JobStore opening same SQLite file)
        reopened = JobStore(runtime.store.path)
        self.addCleanup(reopened.close)
        persisted = reopened.extension_account_quota_status("flow", "flow.empty")
        self.assertEqual(persisted["quota_state"], "exhausted")
        self.assertTrue(persisted["is_exhausted"])

        # Paid video job is NOT handed to exhausted Flow worker
        video_job = ew.broker.offer("video", {"kind": "video", "prompt": "paid scene", "provider": "flow"})
        video_preview = self.local.post("/api/workers/claim", headers=headers,
                                        json={"workerId": "flow-w1", "kind": "all", "account": obs})
        self.assertEqual(video_preview.status_code, 204)
        self.assertEqual(video_job.state, "pending")
        ew.broker.withdraw(video_job)

        # Free 0-credit BELUGA image job IS quoted & claimed cleanly even with stale balance
        img_job = ew.broker.offer("image", {"kind": "image", "prompt": "free beluga", "modelKey": "BELUGA", "provider": "flow"})
        img_preview = self.local.post("/api/workers/claim", headers=headers,
                                      json={"workerId": "flow-w1", "kind": "all", "account": obs})
        self.assertEqual(img_preview.status_code, 200)
        self.assertIn("quoteRequired", img_preview.json())
        free_quote = {
            "provider": "flow",
            "accountId": "flow.empty",
            "payloadSha256": ea.payload_sha256(img_job.payload),
            "value": 0,
            "unit": "credits",
            "source": "flow.quote",
            "observedAt": iso(),
        }
        img_claim = self.local.post("/api/workers/claim", headers=headers,
                                    json={"workerId": "flow-w1", "kind": "all", "account": obs, "quote": free_quote})
        self.assertEqual(img_claim.status_code, 200, img_claim.text)
        self.assertEqual(img_claim.json()["job"]["jobId"], img_job.job_id)

    def test_reactive_limit_failure_marks_exhausted_and_requeues_to_next_worker(self):
        _, h1, obs1 = self._setup_worker(
            "el-w1", "all", "elevenlabs_web", "elevenlabs_web.acct1", plan="free", quota_cadence="monthly",
        )
        _, h2, obs2 = self._setup_worker(
            "el-w2", "all", "elevenlabs_web", "elevenlabs_web.acct2", plan="creator", quota_cadence="monthly",
        )
        inv = {
            "schema": 1,
            "providers": {"elevenlabs_web": {
                "source": "live", "complete": True, "fetchedAt": int(time.time() * 1000) - 50,
                "models": [{"id": "eleven_v3"}], "voices": [{"id": "v1"}],
            }},
        }
        job = ew.broker.offer(
            "audio",
            {"kind": "audio", "provider": "elevenlabs_web", "model": "eleven_v3", "voice": "v1", "text": "hello"},
        )
        q1 = {
            "provider": "elevenlabs_web", "accountId": "elevenlabs_web.acct1",
            "payloadSha256": ea.payload_sha256(job.payload), "value": 5, "unit": "characters",
            "source": "elevenlabs.quote", "observedAt": iso(),
        }
        c1 = self.local.post("/api/workers/claim", headers=h1,
                             json={"workerId": "el-w1", "kind": "all", "account": obs1, "quote": q1, "audioInventory": inv})
        self.assertEqual(c1.status_code, 200, c1.text)
        self.assertEqual(job.owner, "el-w1")

        # Worker 1 hits ElevenLabs HTTP 401 quota_exceeded (definite, limit=True)
        fail = self.local.post(f"/api/workers/jobs/{job.job_id}/fail", headers=h1,
                               json={"error": "ElevenLabs 401: quota_exceeded", "ambiguous": False, "limit": True})
        self.assertEqual(fail.status_code, 200, fail.text)
        self.assertTrue(fail.json().get("requeued"))
        self.assertEqual(job.state, "pending")
        self.assertIsNone(job.owner)
        self.assertTrue(runtime.store.extension_account_quota_status("elevenlabs_web", "elevenlabs_web.acct1")["is_exhausted"])

        # Worker 1 can no longer re-claim the paid job, Worker 2 claims it immediately
        retry_w1 = self.local.post("/api/workers/claim", headers=h1,
                                   json={"workerId": "el-w1", "kind": "all", "account": obs1, "quote": q1, "audioInventory": inv})
        self.assertEqual(retry_w1.status_code, 204)

        q2 = {
            "provider": "elevenlabs_web", "accountId": "elevenlabs_web.acct2",
            "payloadSha256": ea.payload_sha256(job.payload), "value": 5, "unit": "characters",
            "source": "elevenlabs.quote", "observedAt": iso(),
        }
        c2 = self.local.post("/api/workers/claim", headers=h2,
                             json={"workerId": "el-w2", "kind": "all", "account": obs2, "quote": q2, "audioInventory": inv})
        self.assertEqual(c2.status_code, 200, c2.text)
        self.assertEqual(c2.json()["job"]["jobId"], job.job_id)

    def test_recovery_on_plan_upgrade_balance_topup_reset_and_manual_recheck(self):
        _, _, _ = self._setup_worker(
            "el-up", "all", "elevenlabs_web", "elevenlabs_web.upgrade", plan="free", quota_cadence="monthly",
        )
        runtime.store.extension_account_mark_exhausted("elevenlabs_web", "elevenlabs_web.upgrade", reason="quota_exceeded")
        self.assertTrue(runtime.store.extension_account_quota_status("elevenlabs_web", "elevenlabs_web.upgrade")["is_exhausted"])

        # Admin Recheck & Cadence endpoints
        recheck = self.local.post("/admin/api/extension-workers/accounts/recheck",
                                  json={"provider": "elevenlabs_web", "account_id": "elevenlabs_web.upgrade"})
        self.assertEqual(recheck.status_code, 200, recheck.text)
        self.assertIsNotNone(recheck.json()["account"]["recheck_requested_at"])

        cad = self.local.put("/admin/api/extension-workers/accounts/cadence",
                             json={"provider": "elevenlabs_web", "account_id": "elevenlabs_web.upgrade", "cadence": "weekly"})
        self.assertEqual(cad.status_code, 200, cad.text)
        self.assertEqual(cad.json()["account"]["quota_cadence"], "weekly")

        # Plan upgrade recovers automatically
        now = time.time()
        upgraded = observed_account(provider="elevenlabs_web", accountId="elevenlabs_web.upgrade", plan="creator",
                                    balance=None, observedAt=iso(now))
        runtime.store.extension_account_observe("el-up", "tok-up", ea.account(upgraded, now=now + 1), now=now + 1)
        st = runtime.store.extension_account_quota_status("elevenlabs_web", "elevenlabs_web.upgrade", now=now + 1)
        self.assertEqual(st["quota_state"], "ok")
        self.assertFalse(st["is_exhausted"])

        # Reset-time passing also recovers automatically
        future_reset = now + 100
        runtime.store.extension_account_mark_exhausted(
            "elevenlabs_web", "elevenlabs_web.upgrade", reason="quota_exceeded", reset_at=future_reset, now=now + 2,
        )
        self.assertTrue(runtime.store.extension_account_quota_status(
            "elevenlabs_web", "elevenlabs_web.upgrade", now=now + 5)["is_exhausted"])
        after_reset = observed_account(provider="elevenlabs_web", accountId="elevenlabs_web.upgrade", plan="creator",
                                       balance=None, observedAt=iso(future_reset + 5))
        runtime.store.extension_account_observe(
            "el-up", "tok-up", ea.account(after_reset, now=future_reset + 6), now=future_reset + 6,
        )
        self.assertFalse(runtime.store.extension_account_quota_status(
            "elevenlabs_web", "elevenlabs_web.upgrade", now=future_reset + 6)["is_exhausted"])

        history = runtime.store.extension_account_history("elevenlabs_web", "elevenlabs_web.upgrade")
        events = [row.get("event") for row in history if row.get("event")]
        self.assertIn("recovered_plan_upgrade", events)
        self.assertIn("recovered_reset", events)


if __name__ == "__main__":
    unittest.main()
