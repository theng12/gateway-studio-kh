"""Automatic pairing: the endpoint file, its narrow token, and the switch that removes both."""
import base64
import json
import os
import time
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from tests._isolation import sandbox_env

sandbox_env("gateway-pairing-")
os.environ.setdefault("GATEWAY_HOST", "127.0.0.1")

from gateway import api, config, extension_workers as ew, pairing  # noqa: E402

ON = {"GATEWAY_EXTENSION_WORKERS": "1", "GATEWAY_HOST": "127.0.0.1"}
LOOPBACK = ("127.0.0.1", 41001)
FRIEND = ("100.64.0.9", 41002)


class PairingTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, ON)
        env.start()
        self.addCleanup(env.stop)
        ew.reset_for_tests()
        self.addCleanup(ew.reset_for_tests)
        for path in (pairing.state_path(), pairing.endpoint_path(),
                     config.APP_SUPPORT / "extension-workers.json"):
            path.unlink(missing_ok=True)
            self.addCleanup(path.unlink, missing_ok=True)
        self.local = TestClient(api.app, client=LOOPBACK)
        self.friend = TestClient(api.app, client=FRIEND)

    def endpoint(self) -> dict:
        return json.loads(pairing.endpoint_path().read_text(encoding="utf-8"))

    def token(self) -> str:
        return self.endpoint()["pairingToken"]

    def pair(self, token=None, client=None, body=None):
        headers = {"Authorization": f"Bearer {token or self.token()}"}
        return (client or self.local).post(
            "/admin/api/extension-workers/pair",
            headers=headers, json=body or {"kind": "video", "worker_id": "chrome-paired"},
        )

    # -- the file ---------------------------------------------------------
    def test_on_by_default_and_written_on_launch(self):
        self.assertTrue(pairing.enabled(), "the switch starts on")
        pairing.sync_on_startup()
        row = self.endpoint()
        self.assertEqual(sorted(row), ["machineId", "pairingToken", "schema", "url"])
        self.assertEqual(row["schema"], 1)
        self.assertEqual(row["url"], f"http://127.0.0.1:{config.bind_port()}")
        self.assertTrue(row["machineId"])
        self.assertTrue(row["pairingToken"].startswith(pairing.TOKEN_PREFIX))
        self.assertEqual(oct(pairing.endpoint_path().stat().st_mode & 0o777), "0o600")
        # The plaintext token lives only in that 0600 file; the gateway keeps its digest.
        state = pairing.state_path().read_text(encoding="utf-8")
        self.assertNotIn(row["pairingToken"], state)
        self.assertNotIn("GATEWAY_API_KEY", json.dumps(row))

    def test_off_removes_the_file_and_revokes_the_token(self):
        pairing.sync_on_startup()
        old = self.token()
        self.assertTrue(pairing.endpoint_path().exists())
        answer = self.local.put("/admin/api/settings/pairing", json={"enabled": False})
        self.assertEqual(answer.status_code, 200, answer.text)
        self.assertFalse(answer.json()["enabled"])
        self.assertFalse(pairing.endpoint_path().exists(), "off must remove the file")
        self.assertEqual(self.pair(old).status_code, 401, "a revoked token must fail")

        answer = self.local.put("/admin/api/settings/pairing", json={"enabled": True})
        self.assertEqual(answer.status_code, 200, answer.text)
        self.assertTrue(pairing.endpoint_path().exists(), "on writes the file again")
        self.assertNotEqual(self.token(), old, "a new on period mints a new token")
        self.assertEqual(self.pair(old).status_code, 401)

    def test_switch_requires_an_explicit_boolean(self):
        answer = self.local.put("/admin/api/settings/pairing", json={"enabled": "yes"})
        self.assertEqual(answer.status_code, 422, answer.text)

    # -- the narrow token --------------------------------------------------
    def test_pairing_token_mints_a_worker_token_through_the_same_mint(self):
        pairing.sync_on_startup()
        answer = self.pair()
        self.assertEqual(answer.status_code, 200, answer.text)
        body = answer.json()
        self.assertTrue(body["token"].startswith(ew.TOKEN_PREFIX))
        self.assertEqual(body["worker_id"], "chrome-paired")
        # …and the result is an ordinary worker token.
        worker = TestClient(api.app, client=FRIEND)
        self.assertEqual(worker.get("/api/workers/health",
                                    headers={"Authorization": f"Bearer {body['token']}"}).status_code, 200)

    def test_pairing_token_cannot_call_any_other_admin_route(self):
        pairing.sync_on_startup()
        token = self.token()
        headers = {"Authorization": f"Bearer {token}"}
        for method, path in (
            ("get", "/admin/api/status"),
            ("get", "/admin/api/extension-workers"),
            ("post", "/admin/api/extension-workers"),
            ("put", "/admin/api/settings/pairing"),
            ("get", "/admin/api/settings/pairing"),
            ("get", "/api/workers/health"),
        ):
            answer = getattr(self.friend, method)(path, headers=headers,
                                                  **({"json": {"kind": "video", "worker_id": "x"}}
                                                     if method in ("post", "put") else {}))
            # 503 is the gateway saying "no key configured beyond loopback" — still refused.
            self.assertIn(answer.status_code, (401, 403, 503),
                          f"{method} {path} answered {answer.status_code}")

    def test_gateway_key_is_not_a_pairing_token(self):
        pairing.sync_on_startup()
        with patch.dict(os.environ, {"GATEWAY_API_KEY": "gw-key"}):
            self.assertEqual(self.pair("gw-key").status_code, 401)
            self.assertEqual(self.pair("ekw_wrong").status_code, 401)

    def test_pairing_is_loopback_only(self):
        pairing.sync_on_startup()
        self.assertEqual(self.pair(client=self.friend).status_code, 403)

    def test_pairing_route_is_404_when_browser_workers_are_off(self):
        pairing.sync_on_startup()
        with patch.dict(os.environ, {"GATEWAY_EXTENSION_WORKERS": "0"}):
            self.assertEqual(self.pair().status_code, 404)

    def test_the_switch_needs_the_app_on_this_mac(self):
        pairing.sync_on_startup()
        answer = self.friend.put("/admin/api/settings/pairing", json={"enabled": False})
        self.assertIn(answer.status_code, (401, 403))
        self.assertTrue(pairing.endpoint_path().exists())

    def test_no_file_is_written_when_the_gateway_does_not_listen_on_loopback(self):
        with patch.dict(os.environ, {"GATEWAY_HOST": "100.64.0.9"}):
            pairing.sync_on_startup()
            self.assertFalse(pairing.endpoint_path().exists())
            self.assertFalse(pairing.status()["token_live"])

    def test_autopair_defaults_dispatch_enabled_to_true_and_honors_explicit_false(self):
        pairing.sync_on_startup()
        answer = self.pair()
        self.assertEqual(answer.status_code, 200, answer.text)
        body = answer.json()
        self.assertIs(body["dispatch_enabled"], True)
        self.assertIs(ew.worker_for(body["token"])["dispatch_enabled"], True)
        health = self.friend.get("/api/workers/health", headers={"Authorization": f"Bearer {body['token']}"})
        self.assertEqual(health.status_code, 200)
        self.assertIs(health.json()["control"]["dispatchEnabled"], True)

        paused = self.pair(body={"kind": "video", "worker_id": "chrome-paused", "dispatch_enabled": False})
        self.assertEqual(paused.status_code, 200, paused.text)
        paused_body = paused.json()
        self.assertIs(paused_body["dispatch_enabled"], False)
        self.assertIs(ew.worker_for(paused_body["token"])["dispatch_enabled"], False)
        paused_health = self.friend.get("/api/workers/health",
                                        headers={"Authorization": f"Bearer {paused_body['token']}"})
        self.assertEqual(paused_health.status_code, 200)
        self.assertIs(paused_health.json()["control"]["dispatchEnabled"], False)

        bad = self.pair(body={"kind": "video", "worker_id": "chrome-bad", "dispatch_enabled": "yes"})
        self.assertEqual(bad.status_code, 422, bad.text)

    def test_mint_defaults_dispatch_enabled_to_false_and_dispatch_route_toggles_it(self):
        token = ew.mint("chrome-manual", "video")
        self.assertIs(ew.worker_for(token)["dispatch_enabled"], False)

        on = self.local.put("/admin/api/extension-workers/chrome-manual/dispatch", json={"enabled": True})
        self.assertEqual(on.status_code, 200, on.text)
        self.assertIs(on.json()["dispatch_enabled"], True)
        self.assertIs(ew.worker_for(token)["dispatch_enabled"], True)

        off = self.local.put("/admin/api/extension-workers/chrome-manual/dispatch", json={"enabled": False})
        self.assertEqual(off.status_code, 200, off.text)
        self.assertIs(off.json()["dispatch_enabled"], False)
        self.assertIs(ew.worker_for(token)["dispatch_enabled"], False)

        self.assertEqual(
            self.local.put("/admin/api/extension-workers/chrome-manual/dispatch", json={"enabled": "yes"}).status_code,
            422,
        )
        self.assertEqual(
            self.local.put("/admin/api/extension-workers/ghost/dispatch", json={"enabled": True}).status_code,
            404,
        )
        remote = self.friend.put("/admin/api/extension-workers/chrome-manual/dispatch", json={"enabled": True})
        self.assertIn(remote.status_code, (401, 403))

    def test_admin_ui_includes_browser_worker_readiness_checklist(self):
        page = self.local.get("/admin/")
        self.assertEqual(page.status_code, 200)
        for needle in (
            "ew-readiness",
            "renderEwReadiness",
            "ewSetDispatch",
            "ewEnableProviders",
            "fleet-trash-native",
            "openNativeFleetTrash",
            "image, video, and audio",
            "isAuthPromptRequired",
        ):
            self.assertIn(needle, page.text)
        self.assertNotIn("make video in Flow", page.text)

    # -- pair-manager ------------------------------------------------------
    def pair_manager(self, token=None, client=None, body=None):
        headers = {"Authorization": f"Bearer {token or self.token()}"}
        return (client or self.local).post(
            "/admin/api/extension-workers/pair-manager",
            headers=headers,
            json=body if body is not None else {"name": "relay-mac1", "worker_ids": ["w1", "w2"]},
        )

    def test_pair_manager_mints_ewm_token_and_replaces_stale_rows_for_same_name(self):
        pairing.sync_on_startup()
        self.assertEqual(self.pair(body={"kind": "all", "worker_id": "w1"}).status_code, 200)
        self.assertEqual(self.pair(body={"kind": "all", "worker_id": "w2"}).status_code, 200)

        first = self.pair_manager()
        self.assertEqual(first.status_code, 200, first.text)
        first_body = first.json()
        self.assertIs(first_body["ok"], True)
        self.assertEqual(first_body["name"], "relay-mac1")
        self.assertEqual(first_body["worker_ids"], ["w1", "w2"])
        self.assertTrue(first_body["token"].startswith("ewm_"))

        # Works on manager route, refused on worker health & loopback admin routes.
        self.assertEqual(
            self.friend.get("/api/workers/manager",
                            headers={"Authorization": f"Bearer {first_body['token']}"}).status_code,
            200,
        )
        self.assertEqual(
            self.friend.get("/api/workers/health",
                            headers={"Authorization": f"Bearer {first_body['token']}"}).status_code,
            401,
        )
        admin_attempt = self.local.get("/admin/api/status",
                                       headers={"Authorization": f"Bearer {first_body['token']}"})
        self.assertEqual(admin_attempt.status_code, 403)
        self.assertEqual(admin_attempt.json()["code"], "WORKER_SCOPE_REFUSED")

        # Re-pairing with the same name revokes the prior token and does not accumulate rows.
        second = self.pair_manager(body={"name": "relay-mac1", "worker_ids": ["w1"]})
        self.assertEqual(second.status_code, 200, second.text)
        second_body = second.json()
        self.assertTrue(second_body["token"].startswith("ewm_"))
        self.assertNotEqual(second_body["token"], first_body["token"])
        self.assertEqual(second_body["worker_ids"], ["w1"])
        self.assertEqual(
            self.friend.get("/api/workers/manager",
                            headers={"Authorization": f"Bearer {first_body['token']}"}).status_code,
            401,
        )
        self.assertEqual(
            self.friend.get("/api/workers/manager",
                            headers={"Authorization": f"Bearer {second_body['token']}"}).status_code,
            200,
        )
        manager_rows = [row for row in ew._rows().values()
                        if row.get("kind") == "manager" and row.get("worker_id") == "relay-mac1"]
        self.assertEqual(len(manager_rows), 1)

    def test_pair_manager_enforces_loopback_non_guest_switch_and_validation(self):
        pairing.sync_on_startup()
        self.assertEqual(self.pair(body={"kind": "all", "worker_id": "w1"}).status_code, 200)

        self.assertEqual(self.pair_manager(client=self.friend, body={"name": "relay-1", "worker_ids": ["w1"]}).status_code, 403)
        self.assertEqual(self.pair_manager(token="gwp_invalid", body={"name": "relay-1", "worker_ids": ["w1"]}).status_code, 401)
        self.assertEqual(self.pair_manager(body={"name": "relay-1", "worker_ids": []}).status_code, 422)
        self.assertEqual(self.pair_manager(body={"name": "", "worker_ids": ["w1"]}).status_code, 422)
        self.assertEqual(self.pair_manager(body={"name": "relay-1", "worker_ids": ["unpaired"]}).status_code, 422)

        with patch("gateway.admin.guest_identity", return_value={"role": "guest", "guest_id": "g1", "name": "Guest"}):
            guest_resp = self.pair_manager(body={"name": "relay-1", "worker_ids": ["w1"]})
            self.assertEqual(guest_resp.status_code, 403)
            self.assertEqual(guest_resp.json()["code"], "GUEST_NOT_ALLOWED")

        with patch.dict(os.environ, {"GATEWAY_EXTENSION_WORKERS": "0"}):
            self.assertEqual(self.pair_manager(body={"name": "relay-1", "worker_ids": ["w1"]}).status_code, 404)

    # -- Upgrade #1: fleet-join & remote fleet-enroll ----------------------
    def test_fleet_join_mint_status_revoke_and_url_preference(self):
        # Prefer Tailscale (100.64.0.0/10) over LAN IP, LAN IP over loopback, fallback loopback.
        with patch("gateway.pairing._candidate_ipv4s", return_value=["127.0.0.1", "192.168.1.40", "100.88.12.9"]):
            self.assertEqual(pairing.remote_url(), "http://100.88.12.9:8787")
        with patch("gateway.pairing._candidate_ipv4s", return_value=["127.0.0.1", "192.168.1.40"]):
            self.assertEqual(pairing.remote_url(), "http://192.168.1.40:8787")
        with patch("gateway.pairing._candidate_ipv4s", return_value=["127.0.0.1"]):
            self.assertEqual(pairing.remote_url(), "http://127.0.0.1:8787")

        # Non-local callers cannot mint/read/revoke join codes.
        self.assertIn(self.friend.post("/admin/api/extension-workers/fleet-join", json={}).status_code, (401, 403))
        self.assertIn(self.friend.get("/admin/api/extension-workers/fleet-join").status_code, (401, 403))
        self.assertIn(self.friend.delete("/admin/api/extension-workers/fleet-join").status_code, (401, 403))

        with patch("gateway.pairing._candidate_ipv4s", return_value=["100.77.88.99"]):
            minted = self.local.post("/admin/api/extension-workers/fleet-join", json={"ttl_hours": 12})
        self.assertEqual(minted.status_code, 200, minted.text)
        body = minted.json()
        self.assertIs(body["ok"], True)
        self.assertTrue(body["token"].startswith("gwe_"))
        self.assertEqual(body["url"], "http://100.77.88.99:8787")
        self.assertGreater(body["expires_at"], time.time() + 11 * 3600)

        # Compact base64url join_code decodes to {url, token}.
        padded = body["join_code"] + "=" * (-len(body["join_code"]) % 4)
        decoded = json.loads(base64.urlsafe_b64decode(padded).decode("utf-8"))
        self.assertEqual(decoded, {"url": body["url"], "token": body["token"]})

        # Plaintext gwe_ token is never persisted on disk (only sha256 digest).
        disk_raw = pairing.state_path().read_text(encoding="utf-8")
        self.assertNotIn(body["token"], disk_raw)

        # gwe_ token is refused on admin routes with WORKER_SCOPE_REFUSED.
        admin_refusal = self.local.get("/admin/api/status", headers={"Authorization": f"Bearer {body['token']}"})
        self.assertEqual(admin_refusal.status_code, 403)
        self.assertEqual(admin_refusal.json()["code"], "WORKER_SCOPE_REFUSED")

        status = self.local.get("/admin/api/extension-workers/fleet-join")
        self.assertEqual(status.status_code, 200)
        self.assertIs(status.json()["active"], True)
        self.assertEqual(status.json()["uses"], 0)
        self.assertNotIn(body["token"], status.text)

        revoked = self.local.delete("/admin/api/extension-workers/fleet-join")
        self.assertEqual(revoked.status_code, 200)
        self.assertIs(revoked.json()["revoked"], True)
        status_after = self.local.get("/admin/api/extension-workers/fleet-join").json()
        self.assertIs(status_after["active"], False)

    def test_fleet_enroll_remote_mints_workers_and_replaces_manager_and_checks_expiry_and_guests(self):
        minted = self.local.post("/admin/api/extension-workers/fleet-join", json={"ttl_hours": 24}).json()
        gwe = minted["token"]

        # Remote Mac (not loopback) can enroll with Bearer gwe_...
        enroll_1 = self.friend.post(
            "/admin/api/extension-workers/fleet-enroll",
            headers={"Authorization": f"Bearer {gwe}"},
            json={
                "machine_id": "mac-mini-2",
                "machine_name": "Studio Mini 2",
                "workers": [
                    {"worker_id": "mini2-a", "kind": "all"},
                    {"worker_id": "mini2-b", "kind": "all"},
                ],
            },
        )
        self.assertEqual(enroll_1.status_code, 200, enroll_1.text)
        b1 = enroll_1.json()
        self.assertIs(b1["ok"], True)
        self.assertEqual(b1["machine_id"], "mac-mini-2")
        self.assertEqual(b1["machine_name"], "Studio Mini 2")
        self.assertTrue(b1["manager_token"].startswith("ewm_"))
        self.assertEqual(len(b1["workers"]), 2)
        self.assertTrue(all(w["token"].startswith("ekw_") for w in b1["workers"]))

        # Worker tokens work and manager token is scoped to enrolled workers.
        self.assertEqual(
            self.friend.get("/api/workers/health",
                            headers={"Authorization": f"Bearer {b1['workers'][0]['token']}"}).status_code,
            200,
        )
        mgr_view = self.friend.get("/api/workers/manager",
                                   headers={"Authorization": f"Bearer {b1['manager_token']}"})
        self.assertEqual(mgr_view.status_code, 200)
        self.assertEqual([w["worker_id"] for w in mgr_view.json()["workers"]], ["mini2-a", "mini2-b"])
        self.assertEqual(mgr_view.json()["workers"][0]["machine_id"], "mac-mini-2")
        self.assertEqual(mgr_view.json()["workers"][0]["machine_name"], "Studio Mini 2")

        # Reusable: second enroll increments uses and replaces prior relay-<machine_id> manager token.
        enroll_2 = self.friend.post(
            "/admin/api/extension-workers/fleet-enroll",
            headers={"Authorization": f"Bearer {gwe}"},
            json={
                "machine_id": "mac-mini-2",
                "machine_name": "Studio Mini 2",
                "workers": [{"worker_id": "mini2-a", "kind": "all"}],
            },
        )
        self.assertEqual(enroll_2.status_code, 200, enroll_2.text)
        b2 = enroll_2.json()
        self.assertNotEqual(b2["manager_token"], b1["manager_token"])
        self.assertEqual(
            self.friend.get("/api/workers/manager",
                            headers={"Authorization": f"Bearer {b1['manager_token']}"}).status_code,
            401,
        )
        self.assertEqual(
            self.friend.get("/api/workers/manager",
                            headers={"Authorization": f"Bearer {b2['manager_token']}"}).status_code,
            200,
        )
        mgr_rows = [r for r in ew._rows().values()
                    if r.get("kind") == "manager" and r.get("worker_id") == "relay-mac-mini-2"]
        self.assertEqual(len(mgr_rows), 1)
        self.assertEqual(self.local.get("/admin/api/extension-workers/fleet-join").json()["uses"], 2)

        # Guest is refused even with a valid gwe_ token.
        with patch("gateway.admin.guest_identity", return_value={"role": "guest", "guest_id": "g1", "name": "Guest"}):
            guest_resp = self.friend.post(
                "/admin/api/extension-workers/fleet-enroll",
                headers={"Authorization": f"Bearer {gwe}"},
                json={"machine_id": "m", "workers": [{"worker_id": "w", "kind": "all"}]},
            )
            self.assertEqual(guest_resp.status_code, 403)
            self.assertEqual(guest_resp.json()["code"], "GUEST_NOT_ALLOWED")

        # Expired join code is rejected.
        with pairing._lock:
            st = pairing._state()
            st["fleetJoin"]["expires_at"] = time.time() - 10
            pairing._save(st)
        expired_resp = self.friend.post(
            "/admin/api/extension-workers/fleet-enroll",
            headers={"Authorization": f"Bearer {gwe}"},
            json={"machine_id": "m", "workers": [{"worker_id": "w", "kind": "all"}]},
        )
        self.assertEqual(expired_resp.status_code, 401)
        self.assertEqual(expired_resp.json()["code"], "FLEET_JOIN_REFUSED")

        # Revoked join code is rejected.
        minted_2 = self.local.post("/admin/api/extension-workers/fleet-join", json={}).json()
        self.local.delete("/admin/api/extension-workers/fleet-join")
        revoked_resp = self.friend.post(
            "/admin/api/extension-workers/fleet-enroll",
            headers={"Authorization": f"Bearer {minted_2['token']}"},
            json={"machine_id": "m", "workers": [{"worker_id": "w", "kind": "all"}]},
        )
        self.assertEqual(revoked_resp.status_code, 401)
        self.assertEqual(revoked_resp.json()["code"], "FLEET_JOIN_REFUSED")


if __name__ == "__main__":
    unittest.main()
