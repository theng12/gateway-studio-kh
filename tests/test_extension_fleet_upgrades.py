"""Unit tests for Gateway Upgrades #3 (Circuit Breaker), #4 (Machine Grouping), and #5 (Fleet Alerts)."""
import io
import os
import threading
import time
import unittest
from unittest.mock import patch

from tests._isolation import sandbox_env

sandbox_env("gateway-extension-fleet-upgrades-")
os.environ.setdefault("GATEWAY_HOST", "127.0.0.1")

from fastapi.testclient import TestClient  # noqa: E402
from gateway import api, config, extension_accounts as ea, extension_workers as ew, fleet_alerts, pairing, runtime  # noqa: E402
from tests.extension_account_fixture import fixture_offers, iso, observed_account  # noqa: E402

MP4 = b"\x00\x00\x00\x10ftypisom\x00\x00\x00\x00\x00\x00\x00\x08moov"


class FleetUpgradesTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {ew.SWITCH: "1"})
        env.start()
        self.addCleanup(env.stop)
        for path in (config.APP_SUPPORT / "extension-workers.json", pairing.state_path(), pairing.endpoint_path()):
            path.unlink(missing_ok=True)
            self.addCleanup(path.unlink, missing_ok=True)
        ew.reset_for_tests()
        self.addCleanup(ew.reset_for_tests)
        fixture_offers(self)
        self.client = TestClient(api.app, client=("100.64.0.9", 40200))
        self.local = TestClient(api.app, client=("127.0.0.1", 40201))

    def _pair_and_ready(self, worker_id: str, account_id: str, *, kind: str = "all",
                        machine_id: str | None = None, machine_name: str | None = None,
                        extension_version: str = "0.50.39"):
        token = ew.mint(worker_id, kind, dispatch_enabled=True, machine_id=machine_id, machine_name=machine_name)
        acct = observed_account(account_id=account_id)
        facts = {"extensionVersion": extension_version}
        if machine_id:
            facts["machineId"] = machine_id
        if machine_name:
            facts["machineName"] = machine_name
        telemetry = {"state": acct, "facts": facts}
        resp = self.client.post(
            "/api/workers/telemetry",
            headers={"Authorization": f"Bearer {token}"},
            json={"workerId": worker_id, "kind": kind, "account": acct, "telemetry": telemetry},
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        return token, acct

    def _claim_job(self, token: str, worker_id: str, acct: dict, job):
        quote = {
            "provider": "flow",
            "accountId": acct["accountId"],
            "payloadSha256": ea.payload_sha256(job.payload),
            "value": 0,
            "unit": "credits",
            "source": "fixture.quote",
            "observedAt": iso(),
        }
        return self.client.post(
            "/api/workers/claim",
            headers={"Authorization": f"Bearer {token}"},
            json={"workerId": worker_id, "kind": "all", "account": acct, "quote": quote},
        )

    # -- Upgrade #3: Circuit Breaker ---------------------------------------
    def test_circuit_breaker_counts_non_quota_non_cancelled_failures_and_resets_on_success(self):
        token, acct = self._pair_and_ready("w-cb", "acct-cb")

        # 3 regular failures -> consecutive_failures = 3, breaker still closed.
        for i in range(3):
            job = ew.broker.offer("image", {"kind": "image", "prompt": f"p{i}", "provider": "flow"})
            claim = self._claim_job(token, "w-cb", acct, job)
            self.assertEqual(claim.status_code, 200, claim.text)
            fail = self.client.post(
                f"/api/workers/jobs/{job.job_id}/fail",
                headers={"Authorization": f"Bearer {token}"},
                json={"error": f"render err {i}", "ambiguous": False},
            )
            self.assertEqual(fail.status_code, 200)

        # Quota and cancelled failures do NOT increment consecutive_failures.
        for payload in (
            {"error": "quota_exceeded", "limit": True, "ambiguous": False},
            {"error": "cancelled by user", "cancelled": True, "ambiguous": False},
        ):
            job = ew.broker.offer("image", {"kind": "image", "prompt": "skip", "provider": "flow"})
            claim = self._claim_job(token, "w-cb", acct, job)
            self.assertEqual(claim.status_code, 200)
            self.client.post(
                f"/api/workers/jobs/{job.job_id}/fail",
                headers={"Authorization": f"Bearer {token}"},
                json=payload,
            )

        status = self.local.get("/admin/api/extension-workers").json()
        row = next(w for w in status["workers"] if w["worker_id"] == "w-cb")
        self.assertEqual(row["circuit_breaker"]["consecutive_failures"], 3)
        self.assertIs(row["circuit_breaker"]["open"], False)

        # Re-clear exhaustion from the quota test so worker can claim again.
        ew.broker.observe_account(ew.worker_for(token), observed_account("acct-cb"))

        # Any successful job resets consecutive_failures to 0.
        job_ok = ew.broker.offer("image", {"kind": "image", "prompt": "ok", "provider": "flow"})
        claim_ok = self._claim_job(token, "w-cb", acct, job_ok)
        self.assertEqual(claim_ok.status_code, 200)
        res = self.client.post(
            f"/api/workers/jobs/{job_ok.job_id}/result",
            headers={"Authorization": f"Bearer {token}"},
            data={"mediaType": "image/png"},
            files={"file": ("out.png", io.BytesIO(b"\x89PNG\r\n\x1a\n1234"), "image/png")},
        )
        self.assertEqual(res.status_code, 200, res.text)
        status_after = self.local.get("/admin/api/extension-workers").json()
        row_after = next(w for w in status_after["workers"] if w["worker_id"] == "w-cb")
        self.assertEqual(row_after["circuit_breaker"]["consecutive_failures"], 0)
        self.assertIs(row_after["circuit_breaker"]["open"], False)
        self.assertIsNone(row_after["circuit_breaker"]["last_error"])

    def test_circuit_breaker_opens_at_5_with_exponential_backoff_and_manual_reset(self):
        token, acct = self._pair_and_ready("w-trip", "acct-trip")
        for i in range(5):
            job = ew.broker.offer("image", {"kind": "image", "prompt": f"f{i}", "provider": "flow"})
            self.assertEqual(self._claim_job(token, "w-trip", acct, job).status_code, 200)
            self.client.post(
                f"/api/workers/jobs/{job.job_id}/fail",
                headers={"Authorization": f"Bearer {token}"},
                json={"error": f"boom-{i}", "ambiguous": False},
            )

        status = self.local.get("/admin/api/extension-workers").json()
        row = next(w for w in status["workers"] if w["worker_id"] == "w-trip")
        cb = row["circuit_breaker"]
        self.assertIs(cb["open"], True)
        self.assertEqual(cb["consecutive_failures"], 5)
        self.assertEqual(cb["last_error"], "boom-4")
        self.assertAlmostEqual(cb["open_until"] - time.time(), 900, delta=15)
        self.assertEqual(row["preflight"], "Circuit breaker open")
        self.assertEqual([b["worker_id"] for b in status["fleet_audit"]["open_breakers"]], ["w-trip"])

        # Open breaker skips worker during claim and excludes it from ready_worker_count.
        self.assertEqual(ew.broker.ready_worker_count("image"), 0)
        pending = ew.broker.offer("image", {"kind": "image", "prompt": "blocked", "provider": "flow"})
        self.assertEqual(self._claim_job(token, "w-trip", acct, pending).status_code, 204)
        self.assertEqual(pending.state, "pending")

        # Exponential backoff in store: 6th -> 30m (1800s), 7th -> 60m (3600s), 8th -> 60m cap.
        t0 = time.time() + 1000
        cb6, opened6 = runtime.store.extension_worker_record_failure("w-trip", "err-6", now=t0)
        self.assertIs(opened6, True)
        self.assertEqual(cb6["consecutive_failures"], 6)
        self.assertAlmostEqual(cb6["open_until"] - t0, 1800.0, delta=1.0)

        t1 = t0 + 1900
        cb7, opened7 = runtime.store.extension_worker_record_failure("w-trip", "err-7", now=t1)
        self.assertIs(opened7, True)
        self.assertAlmostEqual(cb7["open_until"] - t1, 3600.0, delta=1.0)

        t2 = t1 + 3700
        cb8, opened8 = runtime.store.extension_worker_record_failure("w-trip", "err-8", now=t2)
        self.assertIs(opened8, True)
        self.assertAlmostEqual(cb8["open_until"] - t2, 3600.0, delta=1.0)

        # Manual reset requires local app and re-enables claiming.
        self.assertIn(self.client.post("/admin/api/extension-workers/w-trip/reset-breaker").status_code, (401, 403))
        reset = self.local.post("/admin/api/extension-workers/w-trip/reset-breaker")
        self.assertEqual(reset.status_code, 200, reset.text)
        self.assertIs(reset.json()["circuit_breaker"]["open"], False)
        self.assertEqual(reset.json()["circuit_breaker"]["consecutive_failures"], 0)
        self.assertEqual(self._claim_job(token, "w-trip", acct, pending).status_code, 200)
        self.assertEqual(self.local.post("/admin/api/extension-workers/no-such-worker/reset-breaker").status_code, 404)

    # -- Upgrade #4: Machine Grouping & Telemetry --------------------------
    def test_machine_grouping_and_telemetry_extraction(self):
        # Telemetry with facts.machineId / facts.machineName
        t1 = ew.mint("mini1-a", "all", dispatch_enabled=True)
        a1 = observed_account("acct-m1a")
        self.client.post(
            "/api/workers/telemetry",
            headers={"Authorization": f"Bearer {t1}"},
            json={
                "workerId": "mini1-a",
                "kind": "all",
                "account": a1,
                "telemetry": {"state": a1, "facts": {"machineId": "mac-1", "machineName": "Mac Studio", "extensionVersion": "0.50.39"}},
            },
        )
        # Top-level machineId / machineName + sign-in needed + outdated + open breaker
        t2 = ew.mint("mini1-b", "all", dispatch_enabled=True)
        a2 = observed_account("acct-m1b", signIn="signed_out", attention=True)
        self.client.post(
            "/api/workers/telemetry",
            headers={"Authorization": f"Bearer {t2}"},
            json={
                "workerId": "mini1-b",
                "kind": "all",
                "machineId": "mac-1",
                "machineName": "Mac Studio",
                "extensionVersion": "0.50.30",
                "account": a2,
                "telemetry": {"state": a2},
            },
        )
        for _ in range(5):
            runtime.store.extension_worker_record_failure("mini1-b", "fail")

        # Second machine offline (enrolled with machine_id/name, never connected)
        ew.mint("mini2-a", "all", dispatch_enabled=True, machine_id="mac-2", machine_name="Mac Mini 2")

        status = self.local.get("/admin/api/extension-workers").json()
        machines = {m["machine_id"]: m for m in status["machines"]}
        self.assertEqual(set(machines), {"mac-1", "mac-2"})
        self.assertEqual(machines["mac-1"], {
            "machine_id": "mac-1",
            "machine_name": "Mac Studio",
            "online": 2,
            "total": 2,
            "busy": 0,
            "sign_in_needed": 1,
            "outdated": 1,
            "breaker_open": 1,
        })
        self.assertEqual(machines["mac-2"]["online"], 0)
        self.assertEqual(machines["mac-2"]["total"], 1)

    # -- Upgrade #5: Push Alerts Webhook -----------------------------------
    def test_fleet_alerts_payload_formatting_settings_and_test_endpoint(self):
        # Defaults
        defaults = runtime.store.extension_fleet_alert_settings()
        self.assertEqual(defaults, {"enabled": False, "webhook_url": "", "cooldown_sec": 1800})

        # Format Discord
        u, p = fleet_alerts.format_payload(
            "https://discord.com/api/webhooks/123/abc",
            "circuit_breaker_open",
            "Breaker Open",
            "w1 tripped",
        )
        self.assertEqual(u, "https://discord.com/api/webhooks/123/abc")
        self.assertEqual(p, {"content": "**Breaker Open**\nw1 tripped"})

        # Format Telegram with ?chat_id= and /sendMessage/<chat_id>
        u2, p2 = fleet_alerts.format_payload(
            "https://api.telegram.org/bot999:tok/sendMessage?chat_id=-10042",
            "needs_sign_in",
            "Sign-in",
            "re-auth",
        )
        self.assertEqual(u2, "https://api.telegram.org/bot999:tok/sendMessage")
        self.assertEqual(p2, {"chat_id": "-10042", "text": "Sign-in\nre-auth"})

        u3, p3 = fleet_alerts.format_payload(
            "https://api.telegram.org/bot999:tok/sendMessage/777",
            "needs_sign_in",
            "Sign-in",
            "re-auth",
        )
        self.assertEqual(u3, "https://api.telegram.org/bot999:tok/sendMessage")
        self.assertEqual(p3, {"chat_id": "777", "text": "Sign-in\nre-auth"})

        # Format Generic JSON
        u4, p4 = fleet_alerts.format_payload(
            "https://hooks.example.com/fleet",
            "machine_offline",
            "Machine Offline",
            "mac-2 down",
            details={"machine_id": "mac-2"},
        )
        self.assertEqual(u4, "https://hooks.example.com/fleet")
        self.assertEqual(p4, {
            "event": "machine_offline",
            "title": "Machine Offline",
            "message": "mac-2 down",
            "details": {"machine_id": "mac-2"},
        })

        # Invalid settings refused
        self.assertEqual(self.local.put("/admin/api/extension-workers/alerts", json={"enabled": True, "webhook_url": ""}).status_code, 422)
        self.assertEqual(self.local.put("/admin/api/extension-workers/alerts", json={"enabled": True, "webhook_url": "https://api.telegram.org/bot1:x/sendMessage"}).status_code, 422)

        # Save valid settings and verify GET /extension-workers returns them
        saved = self.local.put(
            "/admin/api/extension-workers/alerts",
            json={"enabled": True, "webhook_url": "https://hooks.example.com/fleet", "cooldown_sec": 600},
        )
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(saved.json()["alerts"], {"enabled": True, "webhook_url": "https://hooks.example.com/fleet", "cooldown_sec": 600})
        status = self.local.get("/admin/api/extension-workers").json()
        self.assertEqual(status["alerts"], {"enabled": True, "webhook_url": "https://hooks.example.com/fleet", "cooldown_sec": 600})

        with patch("gateway.fleet_alerts._post_json", return_value=200) as mock_post:
            tested = self.local.post("/admin/api/extension-workers/alerts/test", json={})
            self.assertEqual(tested.status_code, 200, tested.text)
            mock_post.assert_called_once()

    def test_fleet_alerts_dedupe_async_delivery_and_all_four_transitions(self):
        runtime.store.set_extension_fleet_alert_settings(
            enabled=True,
            webhook_url="https://hooks.example.com/fleet",
            cooldown_sec=1800,
        )
        sent = []
        done = threading.Event()
        gate = threading.Event()

        def slow_post(url, payload, *, timeout=5.0):
            gate.wait(timeout=1.0)
            sent.append((url, payload))
            done.set()
            return 200

        with patch("gateway.fleet_alerts._post_json", side_effect=slow_post):
            t0 = time.time()
            # Does not block even when _post_json is blocked on `gate`
            self.assertIs(fleet_alerts.notify_transition("needs_sign_in", "w1", "T1", "M1", now=t0), True)
            self.assertIs(fleet_alerts.notify_transition("needs_sign_in", "w1", "T1", "M1", now=t0 + 10), False)
            gate.set()
            self.assertTrue(done.wait(timeout=2.0))
            self.assertEqual(len(sent), 1)
            # After cooldown elapses, sends again
            done.clear()
            self.assertIs(fleet_alerts.notify_transition("needs_sign_in", "w1", "T1", "M1", now=t0 + 1801), True)
            self.assertTrue(done.wait(timeout=2.0))
            self.assertEqual(len(sent), 2)

        # Now verify real state transitions trigger all 4 event types asynchronously
        fleet_alerts.reset_for_tests()
        events = []
        ev_lock = threading.Lock()
        all_done = threading.Event()

        def capture_post(url, payload, *, timeout=5.0):
            with ev_lock:
                events.append(payload["event"])
                if {"needs_sign_in", "circuit_breaker_open", "machine_offline", "free_tier_exhausted"}.issubset(set(events)):
                    all_done.set()
            return 200

        with patch.dict(os.environ, {"GATEWAY_MACHINE_FLOW_STAGGER_SECONDS": "0"}), \
             patch("gateway.fleet_alerts._post_json", side_effect=capture_post):
            tok, acct = self._pair_and_ready("w-alerts", "acct-alerts", machine_id="mac-alerts", machine_name="Alert Mac")

            # 1. needs_sign_in transition
            bad_acct = observed_account("acct-alerts", signIn="signed_out", attention=True)
            self.client.post(
                "/api/workers/telemetry",
                headers={"Authorization": f"Bearer {tok}"},
                json={"workerId": "w-alerts", "kind": "all", "account": bad_acct, "telemetry": {"state": bad_acct}},
            )

            # Restore signed_in so worker can claim
            ew.broker.observe_account(ew.worker_for(tok), observed_account("acct-alerts"))
            self.client.post(
                "/api/workers/telemetry",
                headers={"Authorization": f"Bearer {tok}"},
                json={"workerId": "w-alerts", "kind": "all", "account": acct, "telemetry": {"state": acct}},
            )

            # 2. free_tier_exhausted transition on quota fail
            q_job = ew.broker.offer("image", {"kind": "image", "prompt": "q", "provider": "flow"})
            self.assertEqual(self._claim_job(tok, "w-alerts", acct, q_job).status_code, 200)
            self.client.post(
                f"/api/workers/jobs/{q_job.job_id}/fail",
                headers={"Authorization": f"Bearer {tok}"},
                json={"error": "quota_exceeded", "limit": True, "ambiguous": False},
            )

            # 3. circuit_breaker_open transition after 5 non-quota failures
            for i in range(5):
                f_job = ew.broker.offer("image", {"kind": "image", "prompt": f"b{i}", "provider": "flow"})
                self.assertEqual(self._claim_job(tok, "w-alerts", acct, f_job).status_code, 200)
                self.client.post(
                    f"/api/workers/jobs/{f_job.job_id}/fail",
                    headers={"Authorization": f"Bearer {tok}"},
                    json={"error": f"err-{i}", "ambiguous": False},
                )

            # 4. machine_offline transition when last_seen ages past online_seconds
            ew.broker.workers["w-alerts"]["seen_at"] = time.time() - 300
            self.local.get("/admin/api/extension-workers")

            self.assertTrue(all_done.wait(timeout=3.0), f"missing transitions, saw: {events}")

    def test_flow_error7_requeues_to_healthy_worker_without_exhausting_quota(self):
        tok1, acct1 = self._pair_and_ready("w-err7-a", "acct-err7-a")
        tok2, acct2 = self._pair_and_ready("w-err7-b", "acct-err7-b")

        job = ew.broker.offer("image", {"kind": "image", "prompt": "requeue err7", "provider": "flow"})
        claim1 = self._claim_job(tok1, "w-err7-a", acct1, job)
        self.assertEqual(claim1.status_code, 200, claim1.text)

        fail1 = self.client.post(
            f"/api/workers/jobs/{job.job_id}/fail",
            headers={"Authorization": f"Bearer {tok1}"},
            json={"error": "Flow rejected ogiZ0b (error 7).", "ambiguous": False},
        )
        self.assertEqual(fail1.status_code, 200, fail1.text)
        self.assertTrue(fail1.json().get("requeued"), fail1.text)
        self.assertEqual(job.state, "pending")
        self.assertIn("w-err7-a", job.insufficient_workers)

        # Breaker recorded 1 failure for w-err7-a, and account was NOT marked quota-exhausted.
        status = self.local.get("/admin/api/extension-workers").json()
        w1_row = next(w for w in status["workers"] if w["worker_id"] == "w-err7-a")
        self.assertEqual(w1_row["circuit_breaker"]["consecutive_failures"], 1)
        q1 = runtime.store.extension_account_quota_status("flow", "acct-err7-a")
        self.assertFalse(q1.get("is_exhausted"))

        # Failing worker cannot reclaim the same job; healthy worker claims and completes it.
        reclaim1 = self._claim_job(tok1, "w-err7-a", acct1, job)
        self.assertEqual(reclaim1.status_code, 204)
        claim2 = self._claim_job(tok2, "w-err7-b", acct2, job)
        self.assertEqual(claim2.status_code, 200, claim2.text)

    def test_flow_error7_settles_definite_failure_when_no_alternative_worker(self):
        tok1, acct1 = self._pair_and_ready("w-err7-solo", "acct-err7-solo")
        job = ew.broker.offer("image", {"kind": "image", "prompt": "solo err7", "provider": "flow"})
        claim = self._claim_job(tok1, "w-err7-solo", acct1, job)
        self.assertEqual(claim.status_code, 200, claim.text)

        fail = self.client.post(
            f"/api/workers/jobs/{job.job_id}/fail",
            headers={"Authorization": f"Bearer {tok1}"},
            json={"error": "Flow rejected ogiZ0b (error 7).", "ambiguous": False},
        )
        self.assertEqual(fail.status_code, 200, fail.text)
        self.assertFalse(fail.json().get("requeued"))
        self.assertEqual(job.state, "failed")
        self.assertFalse(job.ambiguous)
        self.assertEqual(ew.broker.take_failure(job), "failed")

    def test_same_machine_flow_claims_are_staggered_while_other_machines_proceed(self):
        tok_a1, acct_a1 = self._pair_and_ready("w-macA-1", "acct-mA-1", machine_id="mac-A", machine_name="Mac A")
        tok_a2, acct_a2 = self._pair_and_ready("w-macA-2", "acct-mA-2", machine_id="mac-A", machine_name="Mac A")
        tok_b1, acct_b1 = self._pair_and_ready("w-macB-1", "acct-mB-1", machine_id="mac-B", machine_name="Mac B")

        j1 = ew.broker.offer("image", {"kind": "image", "prompt": "p1", "provider": "flow"})
        j2 = ew.broker.offer("image", {"kind": "image", "prompt": "p2", "provider": "flow"})
        j3 = ew.broker.offer("image", {"kind": "image", "prompt": "p3", "provider": "flow"})

        with patch.dict(os.environ, {"GATEWAY_MACHINE_FLOW_STAGGER_SECONDS": "4.0"}):
            c1 = self._claim_job(tok_a1, "w-macA-1", acct_a1, j1)
            self.assertEqual(c1.status_code, 200, c1.text)

            # Second worker on the same machine is held back inside the 4s stagger window.
            c2 = self._claim_job(tok_a2, "w-macA-2", acct_a2, j2)
            self.assertEqual(c2.status_code, 204)

            # A worker on a different machine claims immediately without waiting.
            c_other = self._claim_job(tok_b1, "w-macB-1", acct_b1, j2)
            self.assertEqual(c_other.status_code, 200, c_other.text)

            # Advancing past the stagger window lets mac-A claim the next Flow job.
            ew.broker._machine_last_claim_at["mac-A"] -= 5.0
            c3 = self._claim_job(tok_a2, "w-macA-2", acct_a2, j3)
            self.assertEqual(c3.status_code, 200, c3.text)


if __name__ == "__main__":
    unittest.main()
