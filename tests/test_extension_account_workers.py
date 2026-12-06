"""Account-bound HTTP/claim/recovery fixtures; no browser, provider or paid calls."""
import json
import os
import time
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from tests._isolation import sandbox_env
sandbox_env("gateway-extension-accounts-")
os.environ.setdefault("GATEWAY_HOST", "127.0.0.1")
from fastapi.testclient import TestClient
from gateway import api, extension_workers as ew, extension_accounts as ea, runtime
from tests.extension_account_fixture import fixture_offers, observed_account, iso


class AccountWorkersTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {ew.SWITCH: "1"})
        env.start()
        self.addCleanup(env.stop)
        ew.reset_for_tests()
        self.addCleanup(ew.reset_for_tests)
        fixture_offers(self)
        self.client = TestClient(api.app, client=("100.64.0.9", 40100))
        self.local = TestClient(api.app, client=("127.0.0.1", 40101))
        self.token = ew.mint("account-video", "video")
        self.manager = ew.mint("manager-fixture", "manager", worker_ids=["account-video"])

    def auth(self, token=None):
        return {"Authorization": "Bearer " + (token or self.token)}

    def control(self, **changes):
        return self.client.post("/api/workers/manager/control", headers=self.auth(self.manager),
                                json={"worker_ids": ["account-video"], "dispatchEnabled": True, **changes})

    def status(self):
        return self.client.get("/api/workers/manager", headers=self.auth(self.manager)).json()

    def report(self, account=None, **changes):
        observation = account or observed_account()
        response = self.client.post("/api/workers/telemetry", headers=self.auth(),
                                    json={"workerId": "account-video", "kind": "video",
                                          "account": observation, **changes})
        if response.status_code == 200:
            self.last_account = observation
        return response

    def ready(self, account=None):
        self.assertEqual(self.report(account).status_code, 200)
        self.assertTrue(runtime.store.extension_account_set_enabled("flow", (account or {}).get("accountId", "fixture-account"), True))
        control = self.control()
        self.assertEqual(control.status_code, 200)
        revision = control.json()["workers"][0]["control"]["revision"]
        self.assertEqual(self.report({**(account or observed_account()), "observedAt": iso(), "controlRevision": revision}).status_code, 200)

    def claim(self, quote=None, **changes):
        body = {"workerId": "account-video", "kind": "video", **changes}
        if quote is not None:
            body["quote"] = quote
            if hasattr(self, "last_account"):
                body["account"] = self.last_account
        return self.client.post("/api/workers/claim", headers=self.auth(), json=body)

    def quote(self, job, **changes):
        value = {"provider": "flow", "accountId": "fixture-account",
                 "payloadSha256": ea.payload_sha256(job.payload), "value": 10,
                 "unit": "credits", "source": "fixture.quote", "observedAt": iso()}
        value.update(changes)
        return value

    def test_default_off_cannot_be_overridden_by_local_enabled_or_quote(self):
        runtime.store.set_extension_auto_enable_spending(False)
        self.report()
        job = ew.broker.offer("video", {"kind": "video", "prompt": "scene"})
        self.assertEqual(self.claim(self.quote(job)).status_code, 204)
        revision = self.control().json()["workers"][0]["control"]["revision"]
        self.report(observed_account(controlRevision=revision))
        refused = self.claim(self.quote(job))
        self.assertEqual(refused.status_code, 409)
        self.assertEqual(job.state, "pending")
        self.assertIsNone(runtime.store.get(job.gateway_job_id)["upstream_job_id"])

    def test_preview_is_unclaimed_and_executable_claim_is_durably_checkpointed(self):
        self.ready()
        job = ew.broker.offer("video", {"kind": "video", "prompt": "scene", "durationSec": 4, "outputCount": 1})
        preview = self.claim().json()
        self.assertIsNone(preview["job"])
        self.assertIs(preview["quoteRequired"]["executionAuthorized"], False)
        self.assertEqual(job.state, "pending")
        answer = self.claim(self.quote(job))
        self.assertEqual(answer.status_code, 200, answer.text)
        self.assertEqual(answer.json()["job"], job.payload)
        self.assertEqual(answer.json()["accountBinding"], {"provider": "flow", "accountId": "fixture-account"})
        self.assertEqual(runtime.store.get(job.gateway_job_id)["upstream_job_id"], ew.upstream_id("account-video", job.job_id))
        repeated = self.claim(self.quote(job))
        self.assertEqual(repeated.status_code, 409)
        self.assertNotIn("job", repeated.json())

    def test_a_zero_priced_job_claims_end_to_end(self):
        """A free image is a literal 0 quote: it must claim, and 0 must never read as "no price"."""
        self.assertEqual(ea.credits({"value": 0, "unit": "credits", "source": "flow.nzlxg",
                                     "observedAt": iso()}, now=time.time())["value"], 0)
        self.ready(observed_account(balance={"value": 0, "unit": "credits",
                                             "source": "fixture.balance", "observedAt": iso()}))
        job = ew.broker.offer("video", {"prompt": "scene"})
        answer = self.claim(self.quote(job, value=0))
        self.assertEqual(answer.status_code, 200, answer.text)
        self.assertEqual(answer.json()["reservation"]["value"], 0)
        self.assertEqual(answer.json()["reservation"]["unit"], "credits")
        self.assertEqual(answer.json()["job"], job.payload)

    def test_unknown_balance_and_reset_never_become_free_daily_allowance(self):
        """A null balance stays unknown: the claim may proceed on a stated price, never on a zero."""
        self.ready(observed_account(balance=None, resetAt=None))
        job = ew.broker.offer("video", {"prompt": "scene"})
        answer = self.claim(self.quote(job))
        self.assertEqual(answer.status_code, 200, answer.text)
        # The price is still what authorizes the spend; only the balance is unknown.
        self.assertGreater(answer.json()["reservation"]["value"], 0)
        account = self.status()["accounts"][0]
        self.assertIsNone(account["balance"])
        self.assertIsNone(account["available"])
        self.assertIsNone(account["reset_at"])
        self.assertIsNone(account["credit_buckets"])

    def test_quote_matches_every_payload_field_and_the_observed_account(self):
        self.ready()
        job = ew.broker.offer("video", {"durationSec": 4, "outputCount": 1, "referenceImages": []})
        for changes in ({"accountId": "other"}, {"provider": "fish"}, {"payloadSha256": "0" * 64}):
            response = self.claim(self.quote(job, **changes))
            self.assertNotIn("job", response.json() if response.content else {})
            self.assertEqual(job.state, "pending")
        for changes in ({"unit": "dollars"}, {"observedAt": iso(time.time() - 1000)}, {"value": True}):
            self.assertEqual(self.claim(self.quote(job, **changes)).status_code, 409)
            self.assertEqual(job.state, "pending")

    def test_pause_close_waits_for_matching_fresh_ack_and_survives_broker_restart(self):
        response = self.control(dispatchEnabled=False, closeRequested=True, pacing={"minSeconds": 0, "maxSeconds": 0})
        revision = response.json()["workers"][0]["control"]["revision"]
        self.assertFalse(response.json()["workers"][0]["safeToClose"])
        state = observed_account(paused=True, enabled=False, controlRevision=revision, pacing={"minSeconds": 0, "maxSeconds": 0})
        self.report(state)
        row = self.status()["workers"][0]
        self.assertTrue(row["safeToClose"])
        self.assertEqual(row["state"]["pacing"], {"minSeconds": 0, "maxSeconds": 0})
        with patch.object(ew.time, "time", return_value=time.time() + 1000):
            self.assertFalse(self.status()["workers"][0]["safeToClose"])
        ew.broker.reset()
        row = self.status()["workers"][0]
        self.assertFalse(row["control"]["dispatchEnabled"])
        self.assertFalse(row["safeToClose"])

    def test_unknown_account_can_ack_pause_without_inventing_a_binding(self):
        response = self.control(dispatchEnabled=False, closeRequested=True)
        revision = response.json()["workers"][0]["control"]["revision"]
        state = {k: v for k, v in observed_account(paused=True, controlRevision=revision).items()
                 if k in ("source", "observedAt", "paused", "controlRevision", "enabled", "activity")}
        response = self.client.post("/api/workers/telemetry", headers=self.auth(), json={
            "workerId": "account-video", "kind": "video", "telemetry": {"state": state}})
        self.assertEqual(response.status_code, 200)
        row = self.status()["workers"][0]
        self.assertTrue(row["safeToClose"])
        self.assertIsNone(row["accountBinding"])

    def test_close_requires_an_explicit_pause_observation(self):
        for path in ("account", "state"):
            for paused in (None, False, True):
                with self.subTest(path=path, paused=paused):
                    revision = self.control(dispatchEnabled=False, closeRequested=True).json()["workers"][0]["control"]["revision"]
                    observation = observed_account(paused=paused, enabled=False, controlRevision=revision)
                    if paused is None:
                        observation.pop("paused")
                        observation["paused_observed"] = True  # Untrusted input cannot invent presence.
                    if path == "account":
                        response = self.report(observation)
                    else:
                        state = {k: v for k, v in observation.items() if k in (
                            "source", "observedAt", "paused", "paused_observed", "enabled", "activity", "controlRevision")}
                        response = self.client.post("/api/workers/telemetry", headers=self.auth(), json={
                            "workerId": "account-video", "kind": "video", "telemetry": {"state": state}})
                    self.assertEqual(response.status_code, 200)
                    row = self.status()["workers"][0]
                    self.assertTrue(row["fresh"])
                    self.assertEqual(row["safeToClose"], paused is True)
                    self.assertEqual(row["state"]["paused"], True if paused is None else paused)

    def test_omitted_pause_still_blocks_paid_claims(self):
        observation = observed_account()
        observation.pop("paused")
        self.ready(observation)
        job = ew.broker.offer("video", {"prompt": "scene"})
        self.assertEqual(self.claim(self.quote(job)).status_code, 204)
        self.assertEqual(job.state, "pending")
        self.assertIsNone(runtime.store.get(job.gateway_job_id)["upstream_job_id"])

    def test_held_paid_job_prevents_account_rebind_and_safe_close_even_after_memory_reset(self):
        self.ready()
        job = ew.broker.offer("video", {"prompt": "scene"})
        self.assertEqual(self.claim(self.quote(job)).status_code, 200)
        self.assertTrue(ew.broker.hold(job))
        self.assertEqual(self.report(observed_account("another-account")).status_code, 422)
        control = self.control(dispatchEnabled=False, closeRequested=True).json()["workers"][0]["control"]
        self.report(observed_account(paused=True, controlRevision=control["revision"]))
        ew.broker.reset()
        row = self.status()["workers"][0]
        self.assertTrue(row["durableBusy"])
        self.assertFalse(row["safeToClose"])
        reservation = runtime.store.extension_account_reservation("account-video", ew.worker_for(self.token)["_token_id"], job.job_id)
        self.assertEqual(reservation["state"], "held")

    def test_scope_revocation_and_app_only_minting_never_leak_tokens(self):
        self.assertEqual(self.client.get("/api/workers/health", headers=self.auth(self.manager)).status_code, 401)
        self.assertEqual(self.client.get("/api/workers/manager", headers=self.auth()).status_code, 401)
        self.assertEqual(self.control(worker_ids=["unpaired"]).status_code, 403)
        self.assertEqual(self.client.post("/admin/api/extension-workers/manager", headers=self.auth(self.manager),
                                         json={"manager_id": "evil", "worker_ids": ["unpaired"]}).status_code, 403)
        status = json.dumps(self.status())
        self.assertNotIn(self.token, status)
        self.assertNotIn(self.manager, status)
        self.assertNotIn(ew.admin_session._digest(self.token), status)
        ew.revoke("manager-fixture")
        self.assertEqual(self.client.get("/api/workers/manager", headers=self.auth(self.manager)).status_code, 401)

    def test_scoped_credentials_never_inherit_loopback_admin_trust(self):
        for token in (self.token, self.manager):
            for prefix in ("Bearer ", "Bearer   ", "bearer ", "Token ", "Token\t", " \tToken\t  ", "Bearer\t", "", " \t"):
                headers = {"Authorization": prefix + token}
                with self.subTest(prefix=prefix, manager=token == self.manager):
                    read = self.local.get("/admin/api/status", headers=headers)
                    mint = self.local.post("/admin/api/extension-workers/manager", headers=headers,
                                           json={"manager_id": "forbidden", "worker_ids": ["account-video"]})
                    enable = self.local.put("/admin/api/extension-workers/accounts/enabled", headers=headers,
                                            json={"provider": "flow", "account_id": "fixture-account", "enabled": True})
                    for response in (read, mint, enable):
                        self.assertEqual(response.status_code, 403)
                        self.assertEqual(response.json()["code"], "WORKER_SCOPE_REFUSED")

    def test_new_control_revision_requires_ack_before_execution(self):
        self.ready()
        job = ew.broker.offer("video", {"prompt": "scene"})
        previous = self.last_account["controlRevision"]
        revision = self.control(pacing={"minSeconds": 0, "maxSeconds": 0}).json()["workers"][0]["control"]["revision"]
        self.assertNotEqual(previous, revision)
        self.assertEqual(self.claim(self.quote(job)).status_code, 204)
        self.assertIsNone(runtime.store.get(job.gateway_job_id)["upstream_job_id"])
        self.assertEqual(self.report(observed_account(controlRevision=revision)).status_code, 200)
        self.assertEqual(self.claim(self.quote(job)).status_code, 200)

    def test_older_pause_ack_cannot_replace_new_generating_state(self):
        revision = self.control(dispatchEnabled=False, closeRequested=True).json()["workers"][0]["control"]["revision"]
        paused = observed_account(paused=True, controlRevision=revision)
        self.assertEqual(self.report(paused).status_code, 200)
        self.assertTrue(self.status()["workers"][0]["safeToClose"])
        self.assertEqual(self.report(observed_account(activity="generating", paused=False, controlRevision=revision)).status_code, 200)
        self.assertEqual(self.report(paused).status_code, 200)
        worker = self.status()["workers"][0]
        self.assertEqual(worker["state"]["activity"], "generating")
        self.assertFalse(worker["safeToClose"])

    def test_image_and_video_share_one_atomic_account_budget(self):
        self.ready()
        image_token = ew.mint("account-image", "image")
        shared_manager = ew.mint("shared-manager", "manager", worker_ids=["account-video", "account-image"])
        control = self.client.post("/api/workers/manager/control", headers=self.auth(shared_manager), json={
            "worker_ids": ["account-video", "account-image"], "dispatchEnabled": True})
        revision = control.json()["workers"][0]["control"]["revision"]
        self.report(observed_account(controlRevision=revision))
        image_account = observed_account(controlRevision=revision)
        self.assertEqual(self.client.post("/api/workers/telemetry", headers=self.auth(image_token), json={
            "workerId": "account-image", "kind": "image", "account": image_account}).status_code, 200)
        video = ew.broker.offer("video", {"prompt": "video"})
        image = ew.broker.offer("image", {"prompt": "image"})
        self.assertEqual(self.claim(self.quote(video, value=60)).status_code, 200)
        response = self.client.post("/api/workers/claim", headers=self.auth(image_token), json={
            "workerId": "account-image", "kind": "image", "account": image_account,
            "quote": self.quote(image, value=60)})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(image.state, "pending")
        scoped = self.status()
        self.assertEqual(len(scoped["accounts"]), 1)
        self.assertEqual(scoped["accounts"][0]["reserved"], 60)
        self.assertEqual(scoped["accounts"][0]["available"], 40)
        self.assertEqual(scoped["accounts"][0]["workers"], ["account-video"])
        self.assertNotIn("account-image", json.dumps(scoped))
        lower = observed_account(controlRevision=revision, balance={
            "value": 10, "unit": "credits", "source": "fixture.balance", "observedAt": iso()})
        self.assertEqual(self.report(lower).status_code, 200)
        deficit = self.status()["accounts"][0]
        self.assertEqual(deficit["reserved"], 60)
        self.assertEqual(deficit["available"], -50)

    def test_pacing_only_preserves_an_intervening_dispatch_or_close_change(self):
        for cached, current in (((False, True), (True, False)), ((True, False), (False, True))):
            with self.subTest(current=current):
                stale = self.control(dispatchEnabled=cached[0], closeRequested=cached[1]).json()
                changed = self.control(dispatchEnabled=current[0], closeRequested=current[1]).json()
                self.assertNotEqual(stale["workers"][0]["control"]["revision"], changed["workers"][0]["control"]["revision"])
                response = self.client.post("/api/workers/manager/control", headers=self.auth(self.manager), json={
                    "worker_ids": ["account-video"], "pacing": {"minSeconds": 0, "maxSeconds": 0}})
                self.assertEqual(response.status_code, 200)
                control = response.json()["workers"][0]["control"]
                self.assertEqual((control["dispatchEnabled"], control["closeRequested"]), current)
                self.assertEqual(control["pacing"], {"minSeconds": 0, "maxSeconds": 0})
                self.assertNotEqual(control["revision"], changed["workers"][0]["control"]["revision"])

    def test_bulk_pacing_only_preserves_each_workers_independent_controls(self):
        ew.mint("account-image", "image")
        manager = ew.mint("pacing-manager", "manager", worker_ids=["account-video", "account-image"])
        self.control(dispatchEnabled=True)
        self.client.post("/api/workers/manager/control", headers=self.auth(manager), json={
            "worker_ids": ["account-image"], "dispatchEnabled": False, "closeRequested": True})
        response = self.client.post("/api/workers/manager/control", headers=self.auth(manager), json={
            "worker_ids": ["account-video", "account-image"], "pacing": {"minSeconds": 0, "maxSeconds": 5}})
        self.assertEqual(response.status_code, 200)
        rows = {row["worker_id"]: row["control"] for row in response.json()["workers"]}
        self.assertEqual((rows["account-video"]["dispatchEnabled"], rows["account-video"]["closeRequested"]), (True, False))
        self.assertEqual((rows["account-image"]["dispatchEnabled"], rows["account-image"]["closeRequested"]), (False, True))
        for row in rows.values():
            self.assertEqual(row["pacing"], {"minSeconds": 0, "maxSeconds": 5})
        self.assertEqual(rows["account-video"]["revision"], rows["account-image"]["revision"])

    def test_incomplete_or_mixed_pacing_only_requests_do_not_write(self):
        revision = self.control(dispatchEnabled=False, closeRequested=True).json()["workers"][0]["control"]["revision"]
        for invalid in ({}, {"pacing": None}, {"pacing": {"minSeconds": 0, "maxSeconds": 1}, "closeRequested": True},
                        {"pacing": {"minSeconds": 0, "maxSeconds": 1}, "dispatchEnabled": None}):
            response = self.client.post("/api/workers/manager/control", headers=self.auth(self.manager), json={
                "worker_ids": ["account-video"], **invalid})
            self.assertEqual(response.status_code, 422)
            self.assertEqual(self.status()["workers"][0]["control"]["revision"], revision)

    def test_credential_generation_persists_and_remint_invalidates_close_readback(self):
        response = self.control(dispatchEnabled=False, closeRequested=True)
        control = response.json()["workers"][0]["control"]
        generation = control["credentialGeneration"]
        self.assertEqual(len(generation), 32)
        self.assertEqual(self.client.get("/api/workers/health", headers=self.auth()).json()["control"]["credentialGeneration"], generation)
        self.report(observed_account(paused=True, controlRevision=control["revision"]))
        self.assertTrue(self.status()["workers"][0]["safeToClose"])
        ew.broker.reset()
        self.assertEqual(self.status()["workers"][0]["control"]["credentialGeneration"], generation)
        self.report(observed_account(paused=True, controlRevision=control["revision"]))
        self.assertTrue(self.status()["workers"][0]["safeToClose"])
        replacement = ew.mint("account-video", "video")
        row = self.status()["workers"][0]
        self.assertNotEqual(row["control"]["credentialGeneration"], generation)
        self.assertFalse(row["control"]["dispatchEnabled"])
        self.assertIsNone(row["control"]["revision"])
        self.assertFalse(row["safeToClose"])
        self.assertIsNone(row["state"])
        self.assertIsNone(row["accountBinding"])
        self.assertEqual(self.report().status_code, 401)
        health = self.client.get("/api/workers/health", headers=self.auth(replacement))
        self.assertEqual(health.json()["control"]["credentialGeneration"], row["control"]["credentialGeneration"])

    def test_missing_legacy_generation_cannot_acknowledge_safe_close(self):
        revision = self.control(dispatchEnabled=False, closeRequested=True).json()["workers"][0]["control"]["revision"]
        self.report(observed_account(paused=True, controlRevision=revision))
        with ew.admin_session._lock:
            rows = ew._rows()
            rows[ew.admin_session._digest(self.token)].pop("credential_generation")
            ew.admin_session._write(ew._tokens_path(), {"workers": rows})
        row = self.status()["workers"][0]
        self.assertIsNone(row["control"]["credentialGeneration"])
        self.assertFalse(row["safeToClose"])

    def test_bulk_pause_keeps_a_revoked_member_explicitly_unsafe(self):
        ew.mint("account-image", "image")
        manager = ew.mint("bulk-manager", "manager", worker_ids=["account-video", "account-image"])
        ew.revoke("account-image")
        response = self.client.post("/api/workers/manager/control", headers=self.auth(manager), json={
            "worker_ids": ["account-video", "account-image"], "dispatchEnabled": False, "closeRequested": True})
        self.assertEqual(response.status_code, 200)
        rows = {row["worker_id"]: row for row in response.json()["workers"]}
        self.assertTrue(rows["account-video"]["control"]["revision"])
        self.assertFalse(rows["account-image"]["has_live_token"])
        self.assertIsNone(rows["account-image"]["control"]["credentialGeneration"])
        self.assertIsNone(rows["account-image"]["control"]["revision"])
        revision = rows["account-video"]["control"]["revision"]
        self.report(observed_account(paused=True, controlRevision=revision))
        rows = self.client.get("/api/workers/manager", headers=self.auth(manager)).json()["workers"]
        self.assertTrue(next(row for row in rows if row["worker_id"] == "account-video")["safeToClose"])
        self.assertFalse(all(row["safeToClose"] for row in rows))

    def test_unavailable_failed_and_invalid_readback_never_grants_close(self):
        self.assertEqual(self.client.get("/api/workers/manager").status_code, 401)
        with patch.dict(os.environ, {ew.SWITCH: "0"}):
            self.assertEqual(self.client.get("/api/workers/manager", headers=self.auth(self.manager)).status_code, 404)
        revision = self.control(dispatchEnabled=False, closeRequested=True).json()["workers"][0]["control"]["revision"]
        invalid = self.control(dispatchEnabled=True, closeRequested=True)
        self.assertEqual(invalid.status_code, 422)
        self.assertEqual(invalid.json()["code"], "MANAGER_CONTROL_INVALID")
        self.assertEqual(self.status()["workers"][0]["control"]["revision"], revision)
        with patch.dict(os.environ, {"GATEWAY_EXTENSION_WORKER_INVENTORY_MAX_BYTES": "64"}):
            oversized = self.client.post("/api/workers/manager/control", headers=self.auth(self.manager), content=b" " * 65)
        self.assertEqual(oversized.status_code, 413)
        failed_client = TestClient(api.app, client=("100.64.0.9", 40102), raise_server_exceptions=False)
        with patch.object(runtime.store, "extension_account_worker_busy", side_effect=OSError("fixture readback failure")):
            failed = failed_client.get("/api/workers/manager", headers=self.auth(self.manager))
        self.assertEqual(failed.status_code, 500)
        self.assertNotIn("safeToClose", failed.text)

    def test_claim_wins_pause_race_and_remains_authoritatively_busy(self):
        self.ready()
        job = ew.broker.offer("video", {"prompt": "scene"})
        entered, release, pause_parsed = threading.Event(), threading.Event(), threading.Event()
        reserve, parse = runtime.store.extension_account_reserve, ew._account_body

        def blocked_reserve(*args, **kwargs):
            entered.set()
            if not release.wait(5):
                raise AssertionError("fixture reservation barrier timed out")
            return reserve(*args, **kwargs)

        async def parsed_body(request):
            body = await parse(request)
            if request.url.path == "/api/workers/manager/control":
                pause_parsed.set()
            return body

        with patch.object(runtime.store, "extension_account_reserve", blocked_reserve), patch.object(ew, "_account_body", parsed_body):
            with ThreadPoolExecutor(max_workers=2) as pool:
                claim = pool.submit(self.claim, self.quote(job))
                try:
                    self.assertTrue(entered.wait(5))
                    pause = pool.submit(self.control, dispatchEnabled=False, closeRequested=True)
                    self.assertTrue(pause_parsed.wait(5))
                finally:
                    release.set()
                self.assertEqual(claim.result(timeout=5).status_code, 200)
                response = pause.result(timeout=5)
        self.assertEqual(response.status_code, 200)
        row = response.json()["workers"][0]
        self.assertFalse(row["control"]["dispatchEnabled"])
        self.assertEqual(row["current_job"]["jobId"], job.job_id)
        self.assertTrue(row["durableBusy"])
        self.assertFalse(row["safeToClose"])

    def test_pause_wins_claim_race_without_reservation_or_execution(self):
        self.ready()
        job = ew.broker.offer("video", {"prompt": "scene"})
        entered, release = threading.Event(), threading.Event()
        claim_original = ew.broker.claim

        def blocked_claim(*args, **kwargs):
            entered.set()
            if not release.wait(5):
                raise AssertionError("fixture claim barrier timed out")
            return claim_original(*args, **kwargs)

        with patch.object(ew.broker, "claim", blocked_claim):
            with ThreadPoolExecutor(max_workers=1) as pool:
                claim = pool.submit(self.claim, self.quote(job))
                try:
                    self.assertTrue(entered.wait(5))
                    response = self.control(dispatchEnabled=False, closeRequested=True)
                    self.assertEqual(response.status_code, 200)
                finally:
                    release.set()
                self.assertEqual(claim.result(timeout=5).status_code, 204)
        self.assertEqual(job.state, "pending")
        self.assertIsNone(runtime.store.get(job.gateway_job_id)["upstream_job_id"])
        self.assertFalse(self.status()["workers"][0]["durableBusy"])
        revision = response.json()["workers"][0]["control"]["revision"]
        self.report(observed_account(paused=True, controlRevision=revision))
        self.assertTrue(self.status()["workers"][0]["safeToClose"])

    def test_future_observation_and_unbounded_bodies_fail_before_assignment(self):
        self.assertEqual(self.report(observed_account(observedAt=iso(time.time() + 1000))).status_code, 422)
        with patch.dict(os.environ, {"GATEWAY_EXTENSION_WORKER_INVENTORY_MAX_BYTES": "64"}):
            response = self.client.post("/api/workers/telemetry", headers=self.auth(), content=iter([b" " * 40, b" " * 40]))
        self.assertEqual(response.status_code, 413)
        self.assertEqual(ew.broker.depth("video"), 0)

    def test_actual_pacing_and_provider_cooldown_gate_claim(self):
        self.ready(observed_account(nextEligibleAt=iso(time.time() + 1000), pacing={"minSeconds": 0, "maxSeconds": 0}))
        job = ew.broker.offer("video", {"prompt": "scene"})
        self.assertEqual(self.claim(self.quote(job)).status_code, 204)
        self.assertEqual(job.state, "pending")
        self.report(observed_account(nextEligibleAt=None))
        self.assertEqual(self.claim(self.quote(job)).status_code, 204)

    def test_wire_length_boundaries_survive_store_and_claim(self):
        unit = "u" * 64
        account = observed_account(plan="p" * 120, balance={
            "value": 100, "unit": unit, "source": "fixture.balance", "observedAt": iso()})
        self.ready(account)
        job = ew.broker.offer("video", {"prompt": "scene"})
        self.assertEqual(self.claim(self.quote(job, unit=unit)).status_code, 200)
        self.assertEqual(self.report({**account, "plan": "p" * 121}).status_code, 422)

    def test_malformed_numeric_observations_refuse_without_coercion(self):
        for value in (True, -1, float("inf"), "50", 10**1000):
            with self.subTest(value=str(value)[:40]), self.assertRaises(ValueError):
                ea.credits({"value": value, "unit": "credits", "source": "fixture.balance", "observedAt": iso()}, now=time.time())
        self.assertEqual(ea.credits({"value": 0, "unit": "credits", "source": "fixture.balance", "observedAt": iso()}, now=time.time())["value"], 0)


if __name__ == "__main__":
    unittest.main()


class FreeAndConnectionStateTests(AccountWorkersTests):
    """G1/G2/G3: the free path, the one shared connection state, and URL-derived accounts."""

    def ready_but_spending_off(self, account=None):
        """A fresh account: dispatch on for the worker, but the Gateway spending switch still 0."""
        runtime.store.set_extension_auto_enable_spending(False)
        account = account or observed_account()
        self.assertEqual(self.report(account).status_code, 200)
        control = self.control()
        self.assertEqual(control.status_code, 200)
        revision = control.json()["workers"][0]["control"]["revision"]
        self.assertEqual(self.report({**account, "observedAt": iso(), "controlRevision": revision}).status_code, 200)

    # -- G2 ----------------------------------------------------------------
    def test_a_free_quote_skips_the_spending_switch(self):
        """A new account has gateway_enabled 0; a 0-priced quote must still claim ("if it's free, just run")."""
        self.ready_but_spending_off()
        self.assertFalse(self.status()["accounts"][0].get("gateway_enabled", True),
                         "the fixture must start with the spending switch off")
        job = ew.broker.offer("video", {"prompt": "free scene"})
        answer = self.claim(self.quote(job, value=0))
        self.assertEqual(answer.status_code, 200, answer.text)
        self.assertEqual(answer.json()["reservation"]["value"], 0)

    def test_a_priced_quote_still_needs_the_spending_switch(self):
        self.ready_but_spending_off()
        job = ew.broker.offer("video", {"prompt": "priced scene"})
        refused = self.claim(self.quote(job, value=10))
        self.assertEqual(refused.status_code, 409)

    def test_a_free_quote_skips_the_paid_eligibility_cooldown(self):
        """A free job spends nothing, so a future nextEligibleAt must not hold it back."""
        self.ready(observed_account(nextEligibleAt=iso(time.time() + 1000)))
        job = ew.broker.offer("video", {"prompt": "free while cooling down"})
        answer = self.claim(self.quote(job, value=0))
        self.assertEqual(answer.status_code, 200, answer.text)

    def test_a_free_quote_claims_without_a_stated_eligibility(self):
        self.ready(observed_account(nextEligibleAt=None))
        job = ew.broker.offer("video", {"prompt": "free without stated eligibility"})
        self.assertEqual(self.claim(self.quote(job, value=0)).status_code, 200)

    def test_a_priced_quote_still_respects_the_paid_eligibility_cooldown(self):
        """Free work passes the cooldown; priced work is still not offered during it."""
        self.ready(observed_account(nextEligibleAt=iso(time.time() + 1000)))
        job = ew.broker.offer("video", {"prompt": "priced while cooling down"})
        self.assertEqual(self.claim(self.quote(job, value=10)).status_code, 204)
        self.assertEqual(job.state, "pending")

    # -- G1 ----------------------------------------------------------------
    def state(self, **changes):
        from gateway.extension_accounts import worker_state
        now = time.time()
        return worker_state(observed_account(observedAt=iso(now - 1), **changes), now=now)

    def test_connection_state_order_first_match_wins(self):
        now = time.time()
        state = self.state(tab="flow", projectId="p1")
        control = {"dispatchEnabled": True, "closeRequested": False}
        base = dict(state=state, received_at=now - 1, control=control, active=None, held=False,
                    durable_busy=False, now=now)
        self.assertEqual(ew._connection_state(has_live_token=False, **base), "not_paired")
        self.assertEqual(ew._connection_state(has_live_token=True, **{**base, "state": None}), "not_connected")
        self.assertEqual(ew._connection_state(has_live_token=True, **{**base, "received_at": now - 91}), "offline")
        self.assertEqual(ew._connection_state(has_live_token=True, **{**base, "state": self.state(connection="disconnected")}), "no_flow_tab")
        self.assertEqual(ew._connection_state(has_live_token=True, **{**base, "state": self.state(tab="home")}), "no_project")
        self.assertEqual(ew._connection_state(has_live_token=True, **{**base, "control": {"dispatchEnabled": False}}), "paused")
        self.assertEqual(ew._connection_state(has_live_token=True, **{**base, "held": True}), "needs_review")
        self.assertEqual(ew._connection_state(has_live_token=True, **{**base, "state": self.state(nextEligibleAt=iso(now + 60))}), "waiting_turn")
        self.assertEqual(ew._connection_state(has_live_token=True, **{**base, "active": "job-1"}), "working")
        self.assertEqual(ew._connection_state(has_live_token=True, **base), "connected")

    def test_health_telemetry_and_manager_share_the_word(self):
        # Before any account report: paired, never heard.
        health = self.client.get("/api/workers/health", headers=self.auth()).json()
        self.assertEqual(health["connectionState"], "not_connected")
        self.assertEqual(self.report().json()["connectionState"], "paused")  # dispatch still off
        self.ready()
        self.assertEqual(self.client.get("/api/workers/health", headers=self.auth()).json()["connectionState"], "connected")
        self.assertEqual(self.report().json()["connectionState"], "connected")
        self.assertEqual(self.status()["workers"][0]["connectionState"], "connected")

    # -- G3 ----------------------------------------------------------------
    def test_a_url_derived_account_with_a_new_source_is_accepted(self):
        account = observed_account("flow_signed_in", source="flow.url")
        self.ready_but_spending_off(account)
        job = ew.broker.offer("video", {"prompt": "free scene"})
        answer = self.claim(self.quote(job, value=0, accountId="flow_signed_in"))
        self.assertEqual(answer.status_code, 200, answer.text)
        self.assertEqual(answer.json()["accountBinding"]["accountId"], "flow_signed_in")

    def test_operator_reconcile_clears_held_account_and_allows_claim(self):
        self.ready()
        held_job = ew.broker.offer("video", {"prompt": "uncertain scene"})
        self.assertEqual(self.claim(self.quote(held_job)).status_code, 200)
        runtime.store.fail(
            held_job.gateway_job_id,
            code="PROVIDER_SUBMISSION_UNCERTAIN",
            detail="Failed to fetch",
            retryable=False,
            recovery_state="unknown_outcome",
        )
        fail = self.client.post(
            f"/api/workers/jobs/{held_job.job_id}/fail",
            headers=self.auth(),
            json={"account": {**self.last_account, "observedAt": iso()}, "error": "Failed to fetch", "ambiguous": True},
        )
        self.assertEqual(fail.status_code, 200, fail.text)
        self.assertEqual(self.status()["workers"][0]["connectionState"], "needs_review")

        next_job = ew.broker.offer("video", {"prompt": "next scene"})
        self.assertEqual(self.claim(self.quote(next_job)).status_code, 409)

        reconcile = self.local.post(
            "/admin/api/extension-workers/accounts/reconcile",
            json={"provider": "flow", "account_id": "fixture-account", "outcome": "failed"},
        )
        self.assertEqual(reconcile.status_code, 200, reconcile.text)
        self.assertEqual(reconcile.json()["reconciled"], 1)
        self.assertEqual(self.status()["workers"][0]["held_jobs"], [])
        self.assertEqual(self.status()["workers"][0]["connectionState"], "connected")
        self.assertEqual(self.claim(self.quote(next_job)).status_code, 200)

    def test_extension_auto_enable_spending_setting_api_and_persistence(self):
        initial = self.local.get("/admin/api/extension-workers")
        self.assertEqual(initial.status_code, 200, initial.text)
        self.assertEqual(initial.json()["settings"], {"auto_enable_spending": True})

        # Default true means newly observed accounts start with gateway_enabled=True.
        self.assertEqual(self.report(observed_account("auto-on-acct")).status_code, 200)
        acct = next(a for a in self.status()["accounts"] if a["account_id"] == "auto-on-acct")
        self.assertTrue(acct["gateway_enabled"])

        # Remote callers cannot change the setting; local app can toggle it.
        remote = self.client.put("/admin/api/extension-workers/settings",
                                 json={"auto_enable_spending": False})
        self.assertIn(remote.status_code, (401, 403))

        bad = self.local.put("/admin/api/extension-workers/settings",
                             json={"auto_enable_spending": "yes"})
        self.assertEqual(bad.status_code, 422)

        off = self.local.put("/admin/api/extension-workers/settings",
                             json={"auto_enable_spending": False})
        self.assertEqual(off.status_code, 200, off.text)
        self.assertEqual(off.json(), {"ok": True, "settings": {"auto_enable_spending": False}})
        self.assertEqual(self.local.get("/admin/api/extension-workers").json()["settings"],
                         {"auto_enable_spending": False})

        # Newly observed account now starts with gateway_enabled=False.
        w2 = ew.mint("account-video-2", "video")
        self.assertEqual(
            self.client.post("/api/workers/telemetry", headers=self.auth(w2),
                             json={"workerId": "account-video-2", "kind": "video",
                                   "account": observed_account("auto-off-acct")}).status_code,
            200,
        )
        m2 = ew.mint("manager-2", "manager", worker_ids=["account-video-2"])
        accts2 = self.client.get("/api/workers/manager", headers=self.auth(m2)).json()["accounts"]
        self.assertFalse(accts2[0]["gateway_enabled"])

    def test_extension_version_telemetry_persists_and_populates_fleet_audit(self):
        # Worker 1 reports via telemetry.facts.extensionVersion; worker 2 via top-level extensionVersion.
        w2 = ew.mint("account-video-v2", "video", dispatch_enabled=True)
        resp1 = self.client.post(
            "/api/workers/telemetry",
            headers=self.auth(),
            json={
                "workerId": "account-video",
                "kind": "video",
                "account": observed_account("acct-v1", signIn="signed_out", attention=True),
                "telemetry": {"facts": {"extensionVersion": "0.9.10"}},
            },
        )
        self.assertEqual(resp1.status_code, 200, resp1.text)
        resp2 = self.client.post(
            "/api/workers/telemetry",
            headers=self.auth(w2),
            json={
                "workerId": "account-video-v2",
                "kind": "video",
                "extensionVersion": "0.50.38",
                "account": observed_account("acct-v2", connection="disconnected"),
            },
        )
        self.assertEqual(resp2.status_code, 200, resp2.text)

        # Simulate Gateway restart (in-memory broker cleared): persisted extension_version stays!
        ew.broker.reset()
        status = self.local.get("/admin/api/extension-workers")
        self.assertEqual(status.status_code, 200, status.text)
        data = status.json()
        self.assertEqual(data["latest_extension_version"], "0.50.38")
        by_id = {w["worker_id"]: w for w in data["workers"]}
        self.assertEqual(by_id["account-video"]["extension_version"], "0.9.10")
        self.assertTrue(by_id["account-video"]["outdated_extension"])
        self.assertEqual(by_id["account-video-v2"]["extension_version"], "0.50.38")
        self.assertFalse(by_id["account-video-v2"]["outdated_extension"])
        audit = data["fleet_audit"]
        self.assertEqual(audit["latest_extension_version"], "0.50.38")
        self.assertEqual(audit["outdated_workers"], ["account-video"])
        self.assertEqual([a["account_id"] for a in audit["sign_in_attention"]], ["acct-v1"])
        self.assertIn("account-video", audit["offline_or_no_tab_workers"])
        self.assertIn("account-video-v2", audit["offline_or_no_tab_workers"])

    def _pair_ready(self, worker_id: str, account_id: str, *, credits: float = 50.0,
                    tier: str | None = None, dispatch: bool = True) -> tuple[str, str]:
        token = ew.mint(worker_id, "all")
        if tier is not None:
            res = self.local.put(f"/admin/api/extension-workers/{worker_id}/tier",
                                 json={"tier": tier})
            self.assertEqual(res.status_code, 200, res.text)
        obs = observed_account(accountId=account_id, balance={"value": credits, "unit": "credits",
                                                              "source": "fixture.balance", "observedAt": iso()})
        self.assertEqual(self.client.post("/api/workers/telemetry", headers=self.auth(token),
                                          json={"workerId": worker_id, "kind": "all", "account": obs}).status_code, 200)
        self.assertTrue(runtime.store.extension_account_set_enabled("flow", account_id, True))
        if dispatch:
            self.assertEqual(self.local.put(f"/admin/api/extension-workers/{worker_id}/dispatch",
                                            json={"enabled": True}).status_code, 200)
        return token, account_id

    def test_billing_tier_endpoint_validates_exposes_and_survives_rotation(self):
        bad = self.local.put("/admin/api/extension-workers/account-video/tier", json={"tier": "gold"})
        self.assertEqual(bad.status_code, 422)
        missing = self.local.put("/admin/api/extension-workers/missing-worker/tier", json={"tier": "paid"})
        self.assertEqual(missing.status_code, 404)

        self.assertEqual(self.local.put("/admin/api/extension-workers/account-video/tier",
                                        json={"tier": "paid"}).status_code, 200)
        status = self.local.get("/admin/api/extension-workers").json()
        row = next(w for w in status["workers"] if w["worker_id"] == "account-video")
        self.assertEqual(row["billing_tier"], "paid")
        self.assertEqual(self.status()["workers"][0]["control"]["billingTier"], "paid")

        # Re-minting (rotating token) preserves the worker's Pro/Paid overflow tier.
        ew.mint("account-video", "video")
        status_after = self.local.get("/admin/api/extension-workers").json()
        row_after = next(w for w in status_after["workers"] if w["worker_id"] == "account-video")
        self.assertEqual(row_after["billing_tier"], "paid")

    def test_free_first_priority_holds_paid_until_free_exhausted_or_unavailable(self):
        free_tok, free_acc = self._pair_ready("worker-free", "free-acct", credits=50.0, tier="free")
        paid_tok, paid_acc = self._pair_ready("ly38363638", "pro-acct", credits=1000.0, tier="paid")

        def claim(worker_id: str, token: str, account_id: str, credits: float, job_obj=None, quote_val=None):
            obs = observed_account(accountId=account_id,
                                   balance={"value": credits, "unit": "credits",
                                            "source": "fixture.balance", "observedAt": iso()})
            body = {"workerId": worker_id, "kind": "video", "account": obs}
            if job_obj is not None and quote_val is not None:
                body["quote"] = self.quote(job_obj, accountId=account_id, value=quote_val)
            return self.client.post("/api/workers/claim", headers=self.auth(token), json=body)

        job1 = ew.broker.offer("video", {"kind": "video", "prompt": "clip 1"})
        # Paid worker polls first -> held back (204) because worker-free has credits.
        self.assertEqual(claim("ly38363638", paid_tok, paid_acc, 1000.0).status_code, 204)
        # Even a zero-cost job runs directly on Paid without waiting.
        zero_job = ew.broker.offer("video", {"kind": "video", "prompt": "zero cost"}, )
        self.assertEqual(claim("ly38363638", paid_tok, paid_acc, 1000.0, zero_job, 0).status_code, 200)
        self.assertEqual(self.client.post(f"/api/workers/jobs/{zero_job.job_id}/result",
                                          headers=self.auth(paid_tok),
                                          files={"file": ("clip.mp4", b"mp4data", "video/mp4")},
                                          data={"mediaType": "video/mp4"}).status_code, 200)

        # Free worker claims job1, and while busy running job1, Paid still waits on job2.
        job2 = ew.broker.offer("video", {"kind": "video", "prompt": "clip 2"})
        self.assertEqual(claim("worker-free", free_tok, free_acc, 50.0, job1, 40).status_code, 200)
        self.assertEqual(claim("ly38363638", paid_tok, paid_acc, 1000.0).status_code, 204)

        # Complete job1, now Free only has 10 credits left (enough < 20 quote on job2).
        self.assertEqual(self.client.post(f"/api/workers/jobs/{job1.job_id}/result",
                                          headers=self.auth(free_tok),
                                          files={"file": ("clip1.mp4", b"mp4data", "video/mp4")},
                                          data={"mediaType": "video/mp4"}).status_code, 200)
        # Free tries job2 (quote=20) with only 10 remaining credits -> 409 ACCOUNT_CREDITS.
        self.assertEqual(claim("worker-free", free_tok, free_acc, 10.0, job2, 20).status_code, 409)
        # Immediately afterward, Paid worker sees quoteRequired and claims job2 cleanly!
        preview = claim("ly38363638", paid_tok, paid_acc, 1000.0)
        self.assertEqual(preview.status_code, 200)
        self.assertEqual(preview.json()["quoteRequired"]["job"]["prompt"], "clip 2")
        claimed_paid = claim("ly38363638", paid_tok, paid_acc, 1000.0, job2, 20)
        self.assertEqual(claimed_paid.status_code, 200, claimed_paid.text)
        self.assertEqual(claimed_paid.json()["accountBinding"]["accountId"], "pro-acct")

        # Also if Free reports 0 balance, Paid claims job3 immediately on first poll.
        self.assertEqual(self.client.post(f"/api/workers/jobs/{job2.job_id}/result",
                                          headers=self.auth(paid_tok),
                                          files={"file": ("clip2.mp4", b"mp4data", "video/mp4")},
                                          data={"mediaType": "video/mp4"}).status_code, 200)
        self.assertEqual(self.client.post("/api/workers/telemetry", headers=self.auth(free_tok),
                                          json={"workerId": "worker-free", "kind": "all",
                                                "account": observed_account(accountId=free_acc,
                                                                            balance={"value": 0.0, "unit": "credits",
                                                                                     "source": "fixture.balance",
                                                                                     "observedAt": iso()})}).status_code, 200)
        job3 = ew.broker.offer("video", {"kind": "video", "prompt": "clip 3"})
        self.assertEqual(claim("ly38363638", paid_tok, paid_acc, 980.0, job3, 20).status_code, 200)

    def test_paid_worker_shares_free_flow_images_while_deferring_video_and_priced_images(self):
        self._pair_ready("worker-free", "free-acct", credits=50.0, tier="free")
        paid_tok, paid_acc = self._pair_ready("ly38363638", "pro-acct", credits=1000.0, tier="paid")

        def claim(body_quote=None):
            obs = observed_account(accountId=paid_acc,
                                   balance={"value": 1000.0, "unit": "credits",
                                            "source": "fixture.balance", "observedAt": iso()})
            body = {"workerId": "ly38363638", "kind": "all", "account": obs}
            if body_quote is not None:
                body["quote"] = body_quote
            return self.client.post("/api/workers/claim", headers=self.auth(paid_tok), json=body)

        # Unquoted Flow image (`BELUGA`) is offered to Paid overflow for quoting (`200 quoteRequired`)
        img_job = ew.broker.offer("image", {"kind": "image", "provider": "flow", "prompt": "beluga frame"})
        preview = claim()
        self.assertEqual(preview.status_code, 200, preview.text)
        self.assertEqual(preview.json()["quoteRequired"]["job"]["prompt"], "beluga frame")

        # When quoted at 0 credits, Paid claims immediately alongside Free!
        claimed = claim(self.quote(img_job, accountId=paid_acc, value=0))
        self.assertEqual(claimed.status_code, 200, claimed.text)
        self.assertEqual(claimed.json()["job"]["jobId"], img_job.job_id)

        # Complete free image so Paid is idle again.
        self.assertEqual(self.client.post(f"/api/workers/jobs/{img_job.job_id}/result",
                                          headers=self.auth(paid_tok),
                                          files={"file": ("frame.png", b"png", "image/png")},
                                          data={"mediaType": "image/png"}).status_code, 200)

        # Priced Flow image (>0 cr) still defers to ready Free worker.
        priced_img = ew.broker.offer("image", {"kind": "image", "provider": "flow", "prompt": "priced img"})
        preview_img = claim()
        self.assertEqual(preview_img.status_code, 200)
        self.assertEqual(claim(self.quote(priced_img, accountId=paid_acc, value=10)).status_code, 204)

        # Unquoted video still defers immediately to ready Free worker.
        ew.broker.offer("video", {"kind": "video", "provider": "flow", "prompt": "paid vid"})
        self.assertEqual(claim().status_code, 204)

    def test_pacing_cooldown_until_holds_free_images_and_paid_videos_until_expired(self):
        tok, acct = self._pair_ready("worker-paced", "paced-acct", credits=100.0)

        def report_and_claim(job_obj, quote_val: float, *, next_eligible: float, pacing_until: float):
            obs = observed_account(
                accountId=acct,
                balance={"value": 100.0, "unit": "credits", "source": "fixture.balance", "observedAt": iso()},
                nextEligibleAt=iso(next_eligible),
                pacingCooldownUntil=iso(pacing_until),
            )
            self.assertEqual(
                self.client.post("/api/workers/telemetry", headers=self.auth(tok),
                                 json={"workerId": "worker-paced", "kind": "all", "account": obs}).status_code,
                200,
            )
            return self.client.post(
                "/api/workers/claim",
                headers=self.auth(tok),
                json={
                    "workerId": "worker-paced",
                    "kind": "all",
                    "account": obs,
                    "quote": self.quote(job_obj, accountId=acct, value=quote_val),
                },
            )

        free_img = ew.broker.offer("image", {"kind": "image", "provider": "flow", "prompt": "cooled img"})
        self.assertEqual(
            report_and_claim(free_img, 0, next_eligible=time.time() + 1000, pacing_until=time.time() + 60).status_code,
            204,
        )
        self.assertEqual(free_img.state, "pending")

        paid_vid = ew.broker.offer("video", {"kind": "video", "provider": "flow", "prompt": "cooled vid"})
        self.assertEqual(
            report_and_claim(paid_vid, 10, next_eligible=time.time() + 1000, pacing_until=time.time() + 60).status_code,
            204,
        )
        self.assertEqual(paid_vid.state, "pending")

        # Once pacingCooldownUntil has elapsed, nextEligibleAt alone still lets 0-cr image run,
        # while paid video waits for nextEligibleAt.
        self.assertEqual(
            report_and_claim(paid_vid, 10, next_eligible=time.time() + 1000, pacing_until=time.time() - 1).status_code,
            204,
        )
        self.assertEqual(
            report_and_claim(free_img, 0, next_eligible=time.time() + 1000, pacing_until=time.time() - 1).status_code,
            200,
        )

