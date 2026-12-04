"""Browser-extension workers (wire v1): auth, one job per worker, paid-credit holds, upload door."""
import base64
import struct
import json
import os
import threading
import time
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from tests._isolation import sandbox_env
sandbox_env("gateway-extension-workers-")
os.environ.setdefault("GATEWAY_HOST", "127.0.0.1")

from gateway import api, extension_workers as ew, runtime, video_capabilities
from gateway.adapters import BackendError, BackendRequest, adapter_for, serves
from gateway.adapters.chrome_extension import ChromeExtensionBackend
from gateway.config import APP_SUPPORT, ARTIFACT_DIR
from gateway.providers.definitions import IMPLEMENTED_KINDS, KIND_CHROME_EXTENSION
from gateway.store import RECOVERY_UNKNOWN

MP4 = struct.pack(">I4s", 16, b"ftyp") + b"isom\0\0\0\0" + struct.pack(">I4s", 8, b"moov")
_FLOW = [r for r in video_capabilities.VIDEO_CAPABILITIES if r.provider_id == "story-studio-video"]
TEXT = next(r for r in _FLOW if "text-to-video" in r.modes)
IMAGE = next(r for r in _FLOW if "reference-to-video" in r.modes)
ON = {ew.SWITCH: "1", "GATEWAY_EXTENSION_WORKER_LEASE_SECONDS": "2",
      "GATEWAY_EXTENSION_WORKER_CLAIM_WAIT_SECONDS": "2"}


class _Base(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, ON)
        env.start()
        self.addCleanup(env.stop)
        ew.reset_for_tests()
        self.addCleanup(ew.reset_for_tests)
        from tests.extension_account_fixture import fixture_offers
        fixture_offers(self)
        self.client = TestClient(api.app, client=("100.64.0.9", 40000))  # not loopback
        self.token = ew.mint("chrome-a", "video")

    def auth(self, token=None):
        return {"Authorization": f"Bearer {token or self.token}"}

    def claim(self, token=None, worker="chrome-a", **extra):
        from tests.extension_account_fixture import claim_with_observed_account
        return claim_with_observed_account(self.client, token or self.token, worker, "video", extra)

    def request(self, record=TEXT, **params):
        captured = []
        req = BackendRequest(provider_id="story-studio-video", model_id=record.model_id, modality="video",
                             params={"prompt": "a cat", "duration_seconds": record.duration_min,
                                     "aspect_ratio": "16:9", **params},
                             values={}, base_url="", checkpoint=captured.append)
        return req, captured

    def run_adapter(self, req):
        box = {}

        def go():
            try:
                box["result"] = ChromeExtensionBackend().generate(req)
            except BackendError as exc:
                box["error"] = exc
        thread = threading.Thread(target=go, daemon=True)
        thread.start()
        return thread, box

    def wait_offered(self):
        for _ in range(100):
            if ew.broker.depth("video"):
                return
            time.sleep(0.02)
        self.fail("the adapter never offered a job")


class RegistrationTests(unittest.TestCase):
    def test_kind_serves_video_and_image_but_audio_discovery_is_not_admission(self):
        self.assertIn(KIND_CHROME_EXTENSION, IMPLEMENTED_KINDS)
        definition = type("D", (), {"kind": KIND_CHROME_EXTENSION})()
        self.assertIsInstance(adapter_for(definition), ChromeExtensionBackend)
        self.assertTrue(serves(definition, "video"))
        self.assertTrue(serves(definition, "image"))
        self.assertFalse(serves(definition, "tts"))


class SwitchAndAuthTests(_Base):
    def test_routes_are_404_when_switched_off(self):
        with patch.dict(os.environ, {ew.SWITCH: "0"}):
            for method, path in (("get", "/api/workers/health"), ("post", "/api/workers/claim"),
                                 ("post", "/api/workers/jobs/x/progress"),
                                 ("post", "/api/workers/jobs/x/fail")):
                answer = getattr(self.client, method)(path, headers=self.auth())
                self.assertEqual(answer.status_code, 404, path)
            # Off is a state the console can explain, not a missing route: a 404 here also put a
            # failed request in the browser's network log on a normal disabled page.
            local = TestClient(api.app, client=("127.0.0.1", 40001))
            off = local.get("/admin/api/extension-workers")
            self.assertEqual(off.status_code, 200)
            self.assertIs(off.json()["enabled"], False)
            self.assertEqual(off.json()["workers"], [])

    def test_wrong_token_and_gateway_key_are_refused(self):
        self.assertEqual(self.client.get("/api/workers/health", headers=self.auth("ekw_wrong")).status_code, 401)
        with patch.dict(os.environ, {"GATEWAY_API_KEY": "gw-key"}):
            self.assertEqual(self.client.get("/api/workers/health",
                                             headers=self.auth("gw-key")).status_code, 401)
        self.assertEqual(self.client.get("/api/workers/health", headers=self.auth()).status_code, 200)

    def test_token_is_kept_owner_only_and_readable_again_on_this_mac(self):
        """Owner, 2026-12-03: "no need to make it not show again … it's on my own computer"."""
        path = APP_SUPPORT / "extension-workers.json"
        self.assertIn(self.token, path.read_text(), "the token is kept so it can be shown again")
        self.assertEqual(oct(path.stat().st_mode & 0o777), "0o600")
        local = TestClient(api.app, client=("127.0.0.1", 40001))
        row = local.get("/admin/api/extension-workers").json()["workers"][0]
        self.assertEqual(row["token"], self.token, "the app on this Mac can show it")
        # Never to a caller off this Mac, and never on the worker wire itself.
        remote = self.client.get("/admin/api/extension-workers")
        self.assertIn(remote.status_code, (401, 403))
        self.assertNotIn(self.token, remote.text)
        self.assertNotIn(self.token, json.dumps(self.client.get("/api/workers/health",
                                                                 headers=self.auth()).json()))

    def test_revoke_is_immediate_and_remint_replaces(self):
        second = ew.mint("chrome-a", "video")
        self.assertIsNone(ew.worker_for(self.token))
        self.assertEqual(ew.revoke("chrome-a"), 1)
        self.assertEqual(self.client.get("/api/workers/health", headers=self.auth(second)).status_code, 401)

    def test_mint_is_this_macs_app_only(self):
        remote = self.client.post("/admin/api/extension-workers", json={"worker_id": "x", "kind": "video"})
        self.assertIn(remote.status_code, (401, 403))

    def test_token_bound_to_its_worker_and_kind(self):
        self.assertEqual(self.claim(worker="chrome-b").status_code, 403)


class StaleRowTests(_Base):
    """An unpaired worker is a tombstone, not a broken worker: it can be removed, and it is."""

    def test_remove_refuses_a_live_token_and_says_unpair_first(self):
        local = TestClient(api.app, client=("127.0.0.1", 40001))
        answer = local.post("/admin/api/extension-workers/chrome-a/remove")
        self.assertEqual(answer.status_code, 409)
        self.assertEqual(answer.json()["code"], "WORKER_HAS_LIVE_TOKEN")

    def test_after_unpair_remove_takes_the_row_off_the_list(self):
        ew.revoke("chrome-a")
        local = TestClient(api.app, client=("127.0.0.1", 40001))
        self.assertGreaterEqual(local.post("/admin/api/extension-workers/chrome-a/remove").json()["removed"], 1)
        ids = [row["worker_id"] for row in local.get("/admin/api/extension-workers").json()["workers"]]
        self.assertNotIn("chrome-a", ids)

    def test_remove_of_an_unknown_worker_is_404(self):
        local = TestClient(api.app, client=("127.0.0.1", 40001))
        self.assertEqual(local.post("/admin/api/extension-workers/ghost/remove").status_code, 404)

    def test_remove_is_this_macs_app_only(self):
        ew.revoke("chrome-a")
        answer = self.client.post("/admin/api/extension-workers/chrome-a/remove")
        self.assertIn(answer.status_code, (401, 403))

    def test_an_unpaired_never_seen_row_older_than_a_day_is_tidied_on_read(self):
        ew.revoke("chrome-a")
        path = APP_SUPPORT / "extension-workers.json"
        data = json.loads(path.read_text())
        for row in data["workers"].values():
            if row.get("worker_id") == "chrome-a":
                row["revoked_at"] = time.time() - 25 * 3600
        path.write_text(json.dumps(data))
        local = TestClient(api.app, client=("127.0.0.1", 40001))
        with self.assertLogs("gateway.extension_workers", level="WARNING") as records:
            rows = local.get("/admin/api/extension-workers").json()["workers"]
        self.assertNotIn("chrome-a", [row["worker_id"] for row in rows])
        self.assertRegex(records.output[0], r"removed \d+ unpaired row")


class ClaimTests(_Base):
    def test_no_job_is_204_and_unknown_credits_stay_null(self):
        self.assertEqual(self.claim().status_code, 204)
        local = TestClient(api.app, client=("127.0.0.1", 40001))
        row = local.get("/admin/api/extension-workers").json()["workers"][0]
        self.assertIsNone(row["credits"])
        self.assertTrue(row["online"])
        self.claim(telemetry={"credits": {"value": 11, "source": "flow.nzlxg", "observedAt": "2026-11-09T10:00:00Z"}})
        row = local.get("/admin/api/extension-workers").json()["workers"][0]
        self.assertEqual(row["credits"]["value"], 11)
        self.claim(telemetry={"credits": {"value": None}})   # not known now: the last stated stays
        self.assertEqual(local.get("/admin/api/extension-workers").json()["workers"][0]["credits"]["value"], 11)

    def test_one_job_per_worker_and_claim_never_reauthorizes_execution(self):
        self.claim()
        ew.broker.offer("video", {"prompt": "one"})
        ew.broker.offer("video", {"prompt": "two"})
        first = self.claim().json()["job"]
        again = self.claim()
        self.assertEqual(again.status_code, 409)
        self.assertNotIn("job", again.json())
        other = ew.mint("chrome-b", "video")
        second = self.claim(token=other, worker="chrome-b").json()["job"]
        self.assertNotEqual(second["jobId"], first["jobId"])

    def test_another_workers_job_is_404(self):
        self.claim()
        job = ew.broker.offer("video", {"prompt": "x"})
        self.claim()
        other = ew.mint("chrome-b", "video")
        for verb in ("progress", "fail"):
            answer = self.client.post(f"/api/workers/jobs/{job.job_id}/{verb}", headers=self.auth(other),
                                      json={"phase": "x", "error": "x", "ambiguous": False})
            self.assertEqual(answer.status_code, 404)


class AdapterTests(_Base):
    def test_no_worker_online_is_an_unsent_refusal(self):
        req, captured = self.request()
        with self.assertRaises(BackendError) as caught:
            ChromeExtensionBackend().generate(req)
        self.assertEqual(caught.exception.code, "WORKER_OFFLINE")
        self.assertIs(caught.exception.upstream_accepted, False)
        self.assertEqual(captured, [])

    def test_text_to_video_round_trip_checkpoints_before_the_answer(self):
        self.claim()
        req, captured = self.request()
        thread, box = self.run_adapter(req)
        self.wait_offered()
        job = self.claim().json()["job"]
        self.assertEqual((job["videoMode"], job["prompt"], job["durationSec"], job["referenceImages"]),
                         ("text", "a cat", TEXT.duration_min, []))
        self.client.post(f"/api/workers/jobs/{job['jobId']}/progress", headers=self.auth(),
                         json={"phase": "generating", "message": "…"})
        local = TestClient(api.app, client=("127.0.0.1", 40001))
        current = local.get("/admin/api/extension-workers").json()["workers"][0]["current_job"]
        self.assertEqual((current["jobId"], current["phase"]), (job["jobId"], "generating"))
        answer = self.client.post(f"/api/workers/jobs/{job['jobId']}/result", headers=self.auth(),
                                  data={"mediaType": "video/mp4"}, files={"file": ("c.mp4", b"MP4BYTES")})
        self.assertEqual(answer.status_code, 200)
        thread.join(5)
        self.assertEqual(box["result"].content, b"MP4BYTES")
        self.assertIsNone(ew.broker.workers["chrome-a"]["credits"])   # no creditsAfter: still unknown
        self.assertEqual(box["result"].media_type, "video/mp4")
        self.assertEqual(captured, [ew.upstream_id("chrome-a", job["jobId"])])

    def test_reference_images_are_staged_in_order(self):
        ARTIFACT_DIR.mkdir(parents=True, exist_ok=True)
        path = ARTIFACT_DIR / "ref-a.jpg"
        path.write_bytes(b"JPEG")
        self.claim()
        req, _ = self.request(IMAGE, _reference_paths=[str(path)], _reference_types=["image/jpeg"])
        thread, box = self.run_adapter(req)
        self.wait_offered()
        job = self.claim().json()["job"]
        self.assertEqual(job["videoMode"], "image")
        self.assertEqual(job["referenceImages"],
                         [{"mediaType": "image/jpeg", "dataBase64": base64.b64encode(b"JPEG").decode()}])
        self.client.post(f"/api/workers/jobs/{job['jobId']}/fail", headers=self.auth(),
                         json={"error": "flow refused the prompt", "ambiguous": False})
        thread.join(5)
        self.assertTrue(box["error"].upstream_settled)

    def test_a_missing_reference_refuses_before_offering(self):
        self.claim()
        req, _ = self.request(IMAGE, _reference_paths=[str(ARTIFACT_DIR / "gone.jpg")])
        with self.assertRaises(BackendError) as caught:
            ChromeExtensionBackend().generate(req)
        self.assertEqual(caught.exception.code, "INVALID_PARAMS")
        self.assertEqual(ew.broker.depth("video"), 0)

    def test_ambiguous_fail_is_a_hold(self):
        self.claim()
        req, captured = self.request()
        thread, box = self.run_adapter(req)
        self.wait_offered()
        job = self.claim().json()["job"]
        self.client.post(f"/api/workers/jobs/{job['jobId']}/fail", headers=self.auth(),
                         json={"error": "submit timed out", "ambiguous": True})
        thread.join(5)
        self.assertEqual(box["error"].code, "PROVIDER_SUBMISSION_UNCERTAIN")
        self.assertEqual(len(captured), 1)

    def test_a_fail_without_ambiguous_false_is_a_hold(self):
        self.claim()
        req, _ = self.request()
        thread, box = self.run_adapter(req)
        self.wait_offered()
        job = self.claim().json()["job"]
        self.client.post(f"/api/workers/jobs/{job['jobId']}/fail", headers=self.auth(), json={"error": "?"})
        thread.join(5)
        self.assertEqual(box["error"].code, "PROVIDER_SUBMISSION_UNCERTAIN")

    def test_silent_lease_is_a_hold_never_reoffered(self):
        self.claim()
        req, _ = self.request()
        thread, box = self.run_adapter(req)
        self.wait_offered()
        job = self.claim().json()["job"]
        thread.join(6)
        self.assertEqual(box["error"].code, "PROVIDER_SUBMISSION_UNCERTAIN")
        other = ew.mint("chrome-b", "video")
        self.assertEqual(self.claim(token=other, worker="chrome-b").status_code, 204)
        self.assertEqual(ew.broker.get(job["jobId"]).state, "held")
        local = TestClient(api.app, client=("127.0.0.1", 40001))
        rows = {r["worker_id"]: r for r in local.get("/admin/api/extension-workers").json()["workers"]}
        self.assertEqual((rows["chrome-a"]["current_job"], rows["chrome-a"]["held_jobs"]), (None, [job["jobId"]]))
        self.assertIsNotNone(rows["chrome-a"]["created_at"])
        self.assertIsNone(rows["chrome-a"]["revoked_at"])

    def test_unclaimed_job_is_withdrawn_unsent(self):
        self.claim()
        req, captured = self.request()
        with self.assertRaises(BackendError) as caught:
            ChromeExtensionBackend().generate(req)
        self.assertEqual(caught.exception.code, "WORKER_OFFLINE")
        self.assertIs(caught.exception.upstream_accepted, False)
        self.assertEqual((captured, ew.broker.depth("video")), ([], 0))

    def test_resume_after_restart_with_a_claim_is_a_hold(self):
        req, _ = self.request()
        req.upstream_job_id = ew.upstream_id("chrome-a", "job_x")
        with self.assertRaises(BackendError) as caught:
            ChromeExtensionBackend().generate(req)
        self.assertEqual(caught.exception.code, "PROVIDER_SUBMISSION_UNCERTAIN")


class ResultDoorTests(_Base):
    def _claimed(self):
        self.claim()
        job = ew.broker.offer("video", {"prompt": "x"})
        self.claim()
        return job

    def test_media_type_is_required_and_must_match_the_kind(self):
        job = self._claimed()
        for data in ({}, {"mediaType": "image/png"}):
            answer = self.client.post(f"/api/workers/jobs/{job.job_id}/result", headers=self.auth(),
                                      data=data, files={"file": ("c", b"x")})
            self.assertEqual(answer.status_code, 422)

    def test_credits_after_uses_the_telemetry_shape(self):
        job = self._claimed()
        after = {"value": 2, "source": "flow.nzlxg", "observedAt": "2026-11-09T10:00:00Z"}
        self.client.post(f"/api/workers/jobs/{job.job_id}/result", headers=self.auth(),
                         data={"mediaType": "video/mp4", "creditsAfter": json.dumps(after)},
                         files={"file": ("c", b"x")})
        self.assertEqual(ew.broker.workers["chrome-a"]["credits"], after)

    def test_over_the_cap_is_413_never_402(self):
        job = self._claimed()
        with patch.object(ew, "MAX_RESULT_BYTES", 4):
            answer = self.client.post(f"/api/workers/jobs/{job.job_id}/result", headers=self.auth(),
                                      data={"mediaType": "video/mp4"}, files={"file": ("c", b"12345")})
        self.assertEqual(answer.status_code, 413)

    def test_door_refuses_before_the_body_without_a_worker_token(self):
        declared = {"Content-Length": str(api._EXTENSION_RESULT_BODY + 1), **self.auth()}
        too_big = self.client.post("/api/workers/jobs/x/result", headers=declared, content=b"")
        self.assertEqual(too_big.status_code, 413)
        refused = self.client.post("/api/workers/jobs/x/result", headers=self.auth("ekw_nope"),
                                   data={"mediaType": "video/mp4"}, files={"file": ("c", b"x")})
        self.assertEqual(refused.status_code, 401)

    def test_late_result_settles_the_held_job(self):
        held, _ = runtime.store.submit(modality="video", model_id=TEXT.model_id, params={"prompt": "x"},
                                       idempotency_key=None, provider_id="story-studio-video")
        job_id = held["id"]
        upstream = ew.upstream_id("chrome-a", "job_late")
        runtime.store.mark_running(job_id)
        runtime.store.record_upstream_acceptance(job_id, upstream)
        runtime.store.fail(job_id, code="UNKNOWN_OUTCOME", detail="held",
                           recovery_state=RECOVERY_UNKNOWN)
        answer = self.client.post("/api/workers/jobs/job_late/result", headers=self.auth(),
                                  data={"mediaType": "video/mp4"}, files={"file": ("c", b"LATE")})
        self.assertEqual(answer.status_code, 422)   # not an MP4: refused, the hold stays
        self.assertEqual(runtime.store.get(job_id)["state"], "failed")
        answer = self.client.post("/api/workers/jobs/job_late/result", headers=self.auth(),
                                  data={"mediaType": "video/mp4"}, files={"file": ("c", MP4)})
        self.assertEqual(answer.json(), {"ok": True, "adopted": True})
        self.assertEqual(runtime.store.get(job_id)["state"], "succeeded")
        other = ew.mint("chrome-b", "video")
        stolen = self.client.post("/api/workers/jobs/job_late/result", headers=self.auth(other),
                                  data={"mediaType": "video/mp4"}, files={"file": ("c", b"X")})
        self.assertEqual(stolen.status_code, 404)


def _held_row(upstream: str) -> str:
    """A JobStore row held as an unknown outcome under `upstream`, the way the worker leaves it."""
    held, _ = runtime.store.submit(modality="video", model_id=TEXT.model_id, params={"prompt": "x"},
                                   idempotency_key=None, provider_id="story-studio-video")
    runtime.store.mark_running(held["id"])
    runtime.store.record_upstream_acceptance(held["id"], upstream)
    runtime.store.fail(held["id"], code="UNKNOWN_OUTCOME", detail="held", recovery_state=RECOVERY_UNKNOWN)
    return held["id"]


class LateFailTests(_Base):
    def fail(self, job, ambiguous):
        return self.client.post(f"/api/workers/jobs/{job}/fail", headers=self.auth(),
                                json={"error": "flow refused", "ambiguous": ambiguous})

    def test_late_ambiguous_fail_stays_held_and_definite_fail_settles(self):
        job_id = _held_row(ew.upstream_id("chrome-a", "job_f"))
        self.assertEqual(self.fail("job_f", True).json(), {"ok": True, "held": True})
        self.assertEqual(runtime.store.get(job_id)["recovery_state"], RECOVERY_UNKNOWN)
        self.assertEqual(self.fail("job_f", False).json(), {"ok": True, "settled": True})
        row = runtime.store.get(job_id)
        self.assertEqual((row["state"], row["error_code"]), ("failed", "PROVIDER_FAILED"))
        self.assertNotEqual(row["recovery_state"], RECOVERY_UNKNOWN)

    def test_late_fail_never_overturns_a_result_or_a_newer_attempt(self):
        won = _held_row(ew.upstream_id("chrome-a", "job_w"))
        self.client.post("/api/workers/jobs/job_w/result", headers=self.auth(),
                         data={"mediaType": "video/mp4"}, files={"file": ("c", MP4)})
        self.fail("job_w", False)
        self.assertEqual(runtime.store.get(won)["state"], "succeeded")
        moved = _held_row(ew.upstream_id("chrome-a", "job_old"))
        with runtime.store._lock:   # a newer attempt now owns the row
            runtime.store._conn.execute("UPDATE jobs SET upstream_job_id = ? WHERE id = ?",
                                        ("ext:chrome-b:job_new", moved))
            runtime.store._conn.commit()
        self.assertEqual(self.fail("job_old", False).status_code, 404)
        self.assertEqual(runtime.store.get(moved)["recovery_state"], RECOVERY_UNKNOWN)

    def test_a_fail_for_nobodys_job_is_404(self):
        self.assertEqual(self.fail("job_none", False).status_code, 404)


class ConcurrencyTests(_Base):
    def test_first_terminal_answer_wins_under_a_race(self):
        self.claim()
        job = ew.broker.offer("video", {"prompt": "x"})
        self.claim()
        worker = ew.worker_for(self.token)
        outcomes, gate = [], threading.Barrier(8)

        def answer(i):
            gate.wait()
            state = "succeeded" if i % 2 else "failed"
            outcomes.append((state, ew.broker.answer(worker, job.job_id, state=state, content=b"v",
                                                     media_type="video/mp4", ambiguous=False)))
        threads = [threading.Thread(target=answer, args=(i,)) for i in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(5)
        live = [state for state, outcome in outcomes if outcome == "live"]
        self.assertEqual(len(live), 1)
        self.assertEqual(job.state, live[0])
        self.assertEqual(sorted(o for _, o in outcomes).count("taken"), 7)

    def test_hold_reports_whether_it_happened(self):
        self.claim()
        job = ew.broker.offer("video", {"prompt": "x"})
        self.claim()
        ew.broker.answer(ew.worker_for(self.token), job.job_id, state="succeeded", content=b"v",
                         media_type="video/mp4")
        self.assertFalse(ew.broker.hold(job))   # the answer landed first: nothing to hold
        self.assertEqual(job.state, "succeeded")

    def test_a_result_landing_at_lease_expiry_is_returned_not_held(self):
        self.claim()
        req, captured = self.request()
        real_hold = ew.broker.hold
        worker = ew.worker_for(self.token)

        def racing_hold(job):
            # The worker's result arrives between the adapter's lease check and its hold.
            ew.broker.answer(worker, job.job_id, state="succeeded", content=MP4, media_type="video/mp4")
            return real_hold(job)
        with patch.object(ew.broker, "hold", racing_hold):
            thread, box = self.run_adapter(req)
            self.wait_offered()
            job = self.claim().json()["job"]
            thread.join(8)
        self.assertNotIn("error", box)
        self.assertEqual(box["result"].content, MP4)
        self.assertIsNone(ew.broker.get(job["jobId"]))   # handed over, then forgotten
        self.assertEqual(captured, [ew.upstream_id("chrome-a", job["jobId"])])


class CreditValidationTests(_Base):
    def status(self):
        local = TestClient(api.app, client=("127.0.0.1", 40001))
        answer = local.get("/admin/api/extension-workers")
        self.assertEqual(answer.status_code, 200)
        self.assertNotRegex(answer.text, r"NaN|Infinity")
        return json.loads(answer.text)["workers"][0]["credits"]

    def test_unusable_credits_stay_unknown(self):
        good = '"source": "flow.nzlxg", "observedAt": "2026-11-09T10:00:00Z"'
        for credits in ('{"value": NaN, %s}' % good, '{"value": Infinity, %s}' % good,
                        '{"value": -1, %s}' % good, '{"value": true, %s}' % good,
                        '{"value": 5, "source": "<b>x</b>", "observedAt": "2026-11-09T10:00:00Z"}',
                        '{"value": 5, "source": "flow", "observedAt": "yesterday"}',
                        '{"value": 5, "source": "flow", "observedAt": "2026-11-09T10:00:00"}',
                        '{"value": 5, "observedAt": "2026-11-09T10:00:00Z"}'):
            body = '{"workerId": "chrome-a", "kind": "video", "telemetry": {"credits": %s}}' % credits
            answer = self.client.post("/api/workers/claim", content=body,
                                      headers={**self.auth(), "Content-Type": "application/json"})
            self.assertEqual(answer.status_code, 204, credits)
            self.assertIsNone(self.status(), credits)

    def test_credits_after_is_validated_the_same_way(self):
        self.claim()
        job = ew.broker.offer("video", {"prompt": "x"})
        self.claim()
        self.client.post(f"/api/workers/jobs/{job.job_id}/result", headers=self.auth(),
                         data={"mediaType": "video/mp4",
                               "creditsAfter": '{"value": NaN, "source": "flow", '
                                               '"observedAt": "2026-11-09T10:00:00Z"}'},
                         files={"file": ("c", MP4)})
        self.assertIsNone(self.status())


class CapabilityTests(_Base):
    def test_every_flow_key_has_a_record_and_the_provider_is_off(self):
        from gateway.providers.definitions import PROVIDERS_BY_ID
        definition = PROVIDERS_BY_ID["story-studio-video"]
        self.assertFalse(definition.default_enabled)
        self.assertEqual({m["id"] for m in definition.static_models}, {r.model_id for r in _FLOW})
        self.assertEqual(len(_FLOW), 5)

    def test_what_the_record_does_not_publish_is_refused_before_offering(self):
        ARTIFACT_DIR.mkdir(parents=True, exist_ok=True)
        path = ARTIFACT_DIR / "ref-b.png"
        path.write_bytes(b"PNG")
        self.claim()
        for record, params in ((TEXT, {"duration_seconds": TEXT.duration_min + 1}),
                               (TEXT, {"aspect_ratio": "9:16"}),
                               (TEXT, {"_reference_paths": [str(path)]}),
                               (IMAGE, {}),   # an image key with no picture would make one, paid
                               (IMAGE, {"_reference_paths": [str(path), str(path)]})):
            req, _ = self.request(record, **params)
            with self.assertRaises(BackendError) as caught:
                ChromeExtensionBackend().generate(req)
            self.assertEqual(caught.exception.code, "INVALID_REQUEST", params)
            self.assertIs(caught.exception.upstream_accepted, False)
        self.assertEqual(ew.broker.depth("video"), 0)


class DurableHoldTests(_Base):
    """The whole path: the real worker runs the job, the browser goes silent, the JobStore row is
    held (never replayed), and the late result is adopted into that same row."""

    def test_silent_worker_holds_the_row_and_a_late_result_adopts_it(self):
        from gateway.providers import registry
        from gateway.worker import Worker

        definition = registry.definition("story-studio-video")
        model = {"model_id": TEXT.model_id, "modality": "video", "raw": {}}
        for patcher in (patch.object(registry.models, "enabled_models",
                                     lambda modality: [(definition, model)] if modality == "video" else []),
                        patch.object(registry.credentials, "is_enabled", lambda pid: True),
                        patch.object(registry.credentials, "resolved", lambda pid: {})):
            patcher.start()
            self.addCleanup(patcher.stop)
        row, _ = runtime.store.submit(modality="video", model_id=TEXT.model_id,
                                      params={"prompt": "a cat", "duration_seconds": TEXT.duration_min},
                                      idempotency_key="durable-hold-1", provider_id="story-studio-video")
        self.claim()
        thread = threading.Thread(target=Worker(runtime.store, interval_s=10.0, pool_size=0)._run,
                                  args=(runtime.store.get(row["id"]),), daemon=True)
        thread.start()
        self.wait_offered()
        job = self.claim().json()["job"]
        thread.join(15)
        self.assertFalse(thread.is_alive())
        held = runtime.store.get(row["id"])
        self.assertEqual((held["state"], held["recovery_state"]), ("failed", RECOVERY_UNKNOWN), held)
        self.assertEqual(held["upstream_job_id"], ew.upstream_id("chrome-a", job["jobId"]))
        other = ew.mint("chrome-b", "video")
        self.assertEqual(self.claim(token=other, worker="chrome-b").status_code, 204)  # never re-offered
        answer = self.client.post(f"/api/workers/jobs/{job['jobId']}/result", headers=self.auth(),
                                  data={"mediaType": "video/mp4"}, files={"file": ("c", MP4)})
        self.assertEqual(answer.json(), {"ok": True, "adopted": True})
        self.assertEqual(runtime.store.get(row["id"])["state"], "succeeded")
        self.assertIsNone(ew.broker.get(job["jobId"]))


class _Gate(threading.Event):
    """A job's wake-up event that keeps the adapter asleep until the test opens `gate`."""

    def __init__(self, gate):
        super().__init__()
        self.gate = gate

    def wait(self, timeout=None):
        self.gate.wait(10)
        return super().wait(0)


class AmbiguousThenResultTests(_Base):
    """Developer's ordering (2026-11-09): an ambiguous fail, then the worker's result. The finished
    (paid) result must reach the JobStore row whether it lands before the adapter looks, while the
    adapter is taking the failure, or just after it became a hold. Real worker, real HTTP routes."""

    def start(self, key):
        from gateway.providers import registry
        from gateway.worker import Worker

        definition = registry.definition("story-studio-video")
        model = {"model_id": TEXT.model_id, "modality": "video", "raw": {}}
        for patcher in (patch.object(registry.models, "enabled_models",
                                     lambda modality: [(definition, model)] if modality == "video" else []),
                        patch.object(registry.credentials, "is_enabled", lambda pid: True),
                        patch.object(registry.credentials, "resolved", lambda pid: {})):
            patcher.start()
            self.addCleanup(patcher.stop)
        row, _ = runtime.store.submit(modality="video", model_id=TEXT.model_id,
                                      params={"prompt": "a cat", "duration_seconds": TEXT.duration_min},
                                      idempotency_key=key, provider_id="story-studio-video")
        self.claim()
        thread = threading.Thread(target=Worker(runtime.store, interval_s=10.0, pool_size=0)._run,
                                  args=(runtime.store.get(row["id"]),), daemon=True)
        thread.start()
        self.wait_offered()
        return row["id"], thread

    def ambiguous_fail(self, job_id):
        return self.client.post(f"/api/workers/jobs/{job_id}/fail", headers=self.auth(),
                                json={"error": "timed out", "ambiguous": True})

    def result(self, job_id):
        return self.client.post(f"/api/workers/jobs/{job_id}/result", headers=self.auth(),
                                data={"mediaType": "video/mp4"}, files={"file": ("c", MP4)})

    def finish(self, row_id, thread):
        thread.join(15)
        self.assertFalse(thread.is_alive())
        row = runtime.store.get(row_id)
        self.assertEqual(row["state"], "succeeded", row)
        with open(row["asset_path"], "rb") as fh:   # the completed bytes were kept
            self.assertEqual(fh.read(), MP4)
        self.assertEqual(self.claim().status_code, 204)   # never offered again

    def test_result_right_after_an_ambiguous_fail_before_the_adapter_looks(self):
        row_id, thread = self.start("amb-result-before")
        gate = threading.Event()
        job = next(iter(ew.broker._jobs.values()))
        job.changed = _Gate(gate)
        job_id = self.claim().json()["job"]["jobId"]
        self.assertEqual(self.ambiguous_fail(job_id).json(), {"ok": True})
        self.assertEqual(self.result(job_id).json(), {"ok": True})   # taken live, not dropped
        gate.set()
        self.finish(row_id, thread)
        self.assertIsNone(ew.broker.get(job_id))

    def test_result_landing_while_the_adapter_takes_the_failure(self):
        row_id, thread = self.start("amb-result-during")
        answers, real = [], ew.broker.take_failure

        def racing(job):
            if not answers:
                answers.append(self.result(job.job_id).json())   # just before the lock
            return real(job)
        with patch.object(ew.broker, "take_failure", racing):
            job_id = self.claim().json()["job"]["jobId"]
            self.ambiguous_fail(job_id)
            self.finish(row_id, thread)
        self.assertEqual(answers, [{"ok": True}])

    def test_result_landing_just_after_the_failure_became_a_hold(self):
        row_id, thread = self.start("amb-result-after")
        answers, real = [], ew.broker.take_failure

        def racing(job):
            taken = real(job)
            if not answers:
                answers.append(self.result(job.job_id).json())   # before the worker writes the hold
            return taken
        with patch.object(ew.broker, "take_failure", racing):
            job_id = self.claim().json()["job"]["jobId"]
            self.ambiguous_fail(job_id)
            self.finish(row_id, thread)
        self.assertEqual(answers, [{"ok": True, "adopted": True}])

    def test_definite_answers_still_win_first(self):
        self.claim()
        worker = ew.worker_for(self.token)
        for first, later in (("failed", "succeeded"), ("succeeded", "failed")):
            job = ew.broker.offer("video", {"prompt": "x"})
            self.claim()
            self.assertEqual(ew.broker.answer(worker, job.job_id, state=first, content=b"1",
                                              media_type="video/mp4", ambiguous=False), "live")
            self.assertEqual(ew.broker.answer(worker, job.job_id, state=later, content=b"2",
                                              media_type="video/mp4", ambiguous=True), "taken")
            self.assertEqual((job.state, job.content), (first, b"1"))
            ew.broker.forget(job)
        # An ambiguous failure is replaced by what follows it, until the adapter has taken it.
        job = ew.broker.offer("video", {"prompt": "x"})
        self.claim()
        ew.broker.answer(worker, job.job_id, state="failed", error="?", ambiguous=True)
        self.assertEqual(ew.broker.answer(worker, job.job_id, state="failed", error="no",
                                          ambiguous=False), "live")
        self.assertEqual(ew.broker.take_failure(job), "failed")
        self.assertEqual(ew.broker.answer(worker, job.job_id, state="succeeded", content=b"3",
                                          media_type="video/mp4"), "taken")

    def test_an_ignored_answer_says_so(self):
        self.claim()
        job = ew.broker.offer("video", {"prompt": "x"})
        job_id = self.claim().json()["job"]["jobId"]
        self.assertEqual(self.result(job_id).json(), {"ok": True})
        self.assertEqual(self.result(job_id).json(), {"ok": True, "ignored": True})
        self.assertEqual(self.client.post(f"/api/workers/jobs/{job_id}/fail", headers=self.auth(),
                                          json={"error": "x", "ambiguous": False}).json(),
                         {"ok": True, "ignored": True})
        ew.broker.forget(job)


class UnifiedWorkerTests(_Base):
    def setUp(self):
        super().setUp()
        self.all_token = ew.mint("unified-a", "all")

    def test_unified_worker_reports_mixed_inventory_and_serves_image_and_video(self):
        from tests.extension_account_fixture import claim_with_observed_account
        from gateway import catalog
        from gateway.admin import registry
        from gateway.providers.definitions import PROVIDERS_BY_ID

        telemetry = {
            "state": {
                "schema": 1,
                "provider": "flow",
                "accountId": "flow_signed_in",
                "source": "unified.worker",
                "observedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "connection": "connected",
                "signIn": "signed_in",
                "readiness": "ready",
            },
            "inventory": {
                "source": "live",
                "observedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "models": [
                    {"id": "BELUGA", "label": "Nano Banana 2.1", "modality": "image",
                     "aspectRatios": ["16:9", "9:16"], "maxReferenceImages": 4},
                    {"id": "macaron_cookie_r2v_3s", "label": "Omni 1.2 Flash - 3s", "modality": "video",
                     "mode": "image", "durationsSec": list(range(3, 16)), "aspectRatios": ["16:9", "9:16"],
                     "resolutions": ["360p", "720p"], "outputCounts": [1, 2, 3, 4], "maxReferenceImages": 4},
                ],
            },
        }
        tel = self.client.post("/api/workers/telemetry", headers=self.auth(self.all_token),
                               json={"workerId": "unified-a", "kind": "all",
                                     "account": telemetry["state"], "telemetry": telemetry})
        self.assertEqual(tel.status_code, 200, tel.text)
        self.assertEqual([m["id"] for m in ew.reported_models("story-studio-image")], ["BELUGA"])
        self.assertEqual([m["id"] for m in ew.reported_models("story-studio-video")], ["macaron_cookie_r2v_3s"])

        # Catalog row for story-studio-image publishes live reported aspect_ratios (16:9, 9:16).
        img_rows = registry.models.models_for("story-studio-image")
        beluga = next(m for m in img_rows if m["model_id"] == "BELUGA")
        row = catalog._image_row("story-studio-image::BELUGA", PROVIDERS_BY_ID["story-studio-image"], beluga)
        self.assertEqual(row["aspect_ratios"], ["16:9", "9:16"])

        # Catalog row for story-studio-video publishes live duration range, resolutions, ratios, output counts.
        vid_row = catalog._video_row("story-studio-video::macaron_cookie_r2v_3s",
                                     PROVIDERS_BY_ID["story-studio-video"],
                                     {"model_id": "macaron_cookie_r2v_3s"})
        self.assertEqual(vid_row["duration_seconds"], {"min": 3, "max": 15, "step": 1, "default": 3})
        self.assertEqual(vid_row["aspect_ratios"], ["16:9", "9:16"])
        self.assertEqual(vid_row["resolutions"], ["360p", "720p"])
        self.assertEqual(vid_row["output_counts"], [1, 2, 3, 4])
        self.assertEqual(vid_row["max_reference_images"], 4)

        # Claim & deliver an image job, then a video job with the same kind="all" token.
        img_job = ew.broker.offer("image", {"provider": "flow", "prompt": "baker"})
        c1 = claim_with_observed_account(self.client, self.all_token, "unified-a", "all", {})
        # Fixture helper looks up pending by exact j.kind; pass explicit quote for kind="all" claim.
        if c1.json().get("quoteRequired"):
            q1 = c1.json()["quoteRequired"]
            c1 = claim_with_observed_account(self.client, self.all_token, "unified-a", "all", {
                "quote": {"provider": "flow", "accountId": "fixture-unified-a",
                          "payloadSha256": q1["payloadSha256"], "value": 0,
                          "unit": "credits", "source": "fixture.quote",
                          "observedAt": telemetry["state"]["observedAt"]}
            })
        self.assertEqual(c1.json()["job"]["jobId"], img_job.job_id)
        r1 = self.client.post(f"/api/workers/jobs/{img_job.job_id}/result", headers=self.auth(self.all_token),
                              data={"mediaType": "image/png"},
                              files={"file": ("out.png", b"\x89PNG\r\n\x1a\n" + b"x" * 16, "image/png")})
        self.assertEqual(r1.status_code, 200, r1.text)
        self.assertEqual(img_job.state, "succeeded")
        ew.broker.forget(img_job)

        vid_job = ew.broker.offer("video", {"provider": "flow", "prompt": "street"})
        c2 = claim_with_observed_account(self.client, self.all_token, "unified-a", "all", {})
        if c2.json().get("quoteRequired"):
            q2 = c2.json()["quoteRequired"]
            c2 = claim_with_observed_account(self.client, self.all_token, "unified-a", "all", {
                "quote": {"provider": "flow", "accountId": "fixture-unified-a",
                          "payloadSha256": q2["payloadSha256"], "value": 1,
                          "unit": "credits", "source": "fixture.quote",
                          "observedAt": telemetry["state"]["observedAt"]}
            })
        self.assertEqual(c2.json()["job"]["jobId"], vid_job.job_id)
        r2 = self.client.post(f"/api/workers/jobs/{vid_job.job_id}/result", headers=self.auth(self.all_token),
                              data={"mediaType": "video/mp4"}, files={"file": ("out.mp4", MP4, "video/mp4")})
        self.assertEqual(r2.status_code, 200, r2.text)
        self.assertEqual(vid_job.state, "succeeded")
        ew.broker.forget(vid_job)

    def test_claim_preserves_mixed_model_inventories_for_unified_worker(self):
        now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        telemetry = {
            "state": {
                "schema": 1,
                "provider": "flow",
                "accountId": "flow_signed_in",
                "source": "unified.worker",
                "observedAt": now_iso,
                "connection": "connected",
                "signIn": "signed_in",
                "readiness": "ready",
            },
            "inventory": {
                "source": "live",
                "observedAt": now_iso,
                "models": [
                    {"id": "BELUGA", "label": "Nano Banana 2.1", "modality": "image",
                     "aspectRatios": ["16:9", "9:16"], "maxReferenceImages": 4},
                    {"id": "macaron_cookie_r2v_3s", "label": "Omni 1.2 Flash - 3s", "modality": "video",
                     "mode": "image", "durationsSec": [3, 5], "aspectRatios": ["16:9"]},
                ],
            },
        }
        tel = self.client.post("/api/workers/telemetry", headers=self.auth(self.all_token),
                               json={"workerId": "unified-a", "kind": "all",
                                     "account": telemetry["state"], "telemetry": telemetry})
        self.assertEqual(tel.status_code, 200, tel.text)

        # A plain /api/workers/claim poll must not wipe video & image model_inventories.
        poll = self.client.post("/api/workers/claim", headers=self.auth(self.all_token),
                                json={"workerId": "unified-a", "kind": "all"})
        self.assertEqual(poll.status_code, 204, poll.text)
        self.assertEqual([m["id"] for m in ew.reported_models("story-studio-image")], ["BELUGA"])
        self.assertEqual([m["id"] for m in ew.reported_models("story-studio-video")], ["macaron_cookie_r2v_3s"])
        self.assertEqual(ew.broker.model_inventory_status("unified-a")["model_count"], 2)

        # A claim carrying a valid audioInventory updates audio_inventory while keeping model_inventories.
        audio_claim = self.client.post("/api/workers/claim", headers=self.auth(self.all_token), json={
            "workerId": "unified-a",
            "kind": "all",
            "audioInventory": {
                "schema": 1,
                "providers": {
                    "fish": {
                        "source": "live",
                        "complete": True,
                        "fetchedAt": int(time.time() * 1000),
                        "models": [{"id": "s2.1-pro"}],
                        "voices": [{"id": "voice-1"}],
                    }
                },
            },
        })
        self.assertEqual(audio_claim.status_code, 204, audio_claim.text)
        self.assertIn("fish", ew.broker.inventory_status("unified-a"))
        self.assertEqual([m["id"] for m in ew.reported_models("story-studio-image")], ["BELUGA"])
        self.assertEqual([m["id"] for m in ew.reported_models("story-studio-video")], ["macaron_cookie_r2v_3s"])

        # An invalid audioInventory clears stale audio_inventory at the door but leaves model_inventories intact.
        bad_claim = self.client.post("/api/workers/claim", headers=self.auth(self.all_token), json={
            "workerId": "unified-a",
            "kind": "all",
            "audioInventory": {"schema": 99},
        })
        self.assertEqual(bad_claim.status_code, 422, bad_claim.text)
        self.assertEqual(ew.broker.inventory_status("unified-a"), {})
        self.assertEqual([m["id"] for m in ew.reported_models("story-studio-image")], ["BELUGA"])
        self.assertEqual([m["id"] for m in ew.reported_models("story-studio-video")], ["macaron_cookie_r2v_3s"])


if __name__ == "__main__":
    unittest.main()
