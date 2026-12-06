"""Unit tests for Hub <-> Gateway Upgrades #1–#5."""
from __future__ import annotations

import base64
import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient

from tests._isolation import sandbox_env

sandbox_env("gateway-hub-upgrades-")
os.environ.setdefault("GATEWAY_HOST", "127.0.0.1")

from gateway import (  # noqa: E402
    admin_session,
    api,
    claim_pool,
    config,
    extension_workers as ew,
    fleet,
    fleet_alerts,
    operator_key,
    pairing,
    runtime,
)
from gateway.providers import registry  # noqa: E402
from gateway.store import JobStore  # noqa: E402
from tests.extension_account_fixture import observed_account  # noqa: E402

LOOPBACK = ("127.0.0.1", 42001)
REMOTE = ("100.64.0.22", 42002)


def _encode_bundle(payload: dict) -> str:
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


class HubGatewayUpgradesTests(unittest.TestCase):
    def setUp(self) -> None:
        env = patch.dict(os.environ, {ew.SWITCH: "1", "GATEWAY_HOST": "127.0.0.1"})
        env.start()
        self.addCleanup(env.stop)
        self._cleanup_files()
        self.addCleanup(self._cleanup_files)
        ew.reset_for_tests()
        fleet_alerts.reset_for_tests()
        fleet.reset_hub_alerts_for_tests()
        fleet.reset_catalog_revisions_for_tests()
        fleet.invalidate()
        self.addCleanup(ew.reset_for_tests)
        self.addCleanup(fleet_alerts.reset_for_tests)
        self.addCleanup(fleet.reset_hub_alerts_for_tests)
        self.addCleanup(fleet.reset_catalog_revisions_for_tests)
        self.addCleanup(fleet.invalidate)
        self.local = TestClient(api.app, client=LOOPBACK)
        self.remote = TestClient(api.app, client=REMOTE)

    def _cleanup_files(self) -> None:
        for path in (
            fleet.FLEET_PATH,
            pairing.state_path(),
            pairing.endpoint_path(),
            claim_pool.SETTINGS_PATH,
            claim_pool.NODES_PATH,
            config.APP_SUPPORT / "extension-workers.json",
            admin_session._guests_path(),
            admin_session._sessions_path(),
            operator_key.path(),
        ):
            path.unlink(missing_ok=True)
        claim_pool.reset_pool_for_tests()
        for row in list(fleet.roster()):
            cid = str(row.get("id") or "")
            if cid:
                fleet.remove_controller(cid)

    # -- Upgrade #1: Connect Bundle & Controller Join Code -----------------

    def test_add_controller_accepts_base64url_and_json_connect_bundles(self):
        bundle_b64 = _encode_bundle({
            "label": "Studio Room",
            "url": "http://100.64.0.55:47873",
            "token": "hub-tok-b64",
            "site_id": "site-studio-room",
        })
        fake_refresh = SimpleNamespace(models=[], error=None)
        with patch.object(fleet, "_probe", return_value={"site_id": "site-studio-room", "controller_id": "hub-1"}), \
             patch.object(fleet, "credential_scope_for", return_value={"detail": "OK"}), \
             patch.object(registry, "refresh", return_value=fake_refresh), \
             patch.object(fleet, "seed_enabled_installed", return_value={"enabled": 0}):
            resp1 = self.local.post("/admin/api/fleet/controllers", json={"bundle": bundle_b64})
            self.assertEqual(resp1.status_code, 200, resp1.text)
            ctrl1 = resp1.json()["controller"]
            self.assertEqual(ctrl1["label"], "Studio Room")
            self.assertEqual(ctrl1["url"], "http://100.64.0.55:47873")
            self.assertEqual(fleet.fleet_token_for(ctrl1["id"]), "hub-tok-b64")

            bundle_json = json.dumps({
                "label": "Render Closet",
                "url": "http://100.64.0.56:47873",
                "token": "hub-tok-json",
                "site_id": "site-render-closet",
            })
            resp2 = self.local.post("/admin/api/fleet/controllers", json={"bundle": bundle_json, "label": "Custom Name"})
            self.assertEqual(resp2.status_code, 200, resp2.text)
            ctrl2 = resp2.json()["controller"]
            self.assertEqual(ctrl2["label"], "Custom Name")
            self.assertEqual(ctrl2["url"], "http://100.64.0.56:47873")
            self.assertEqual(fleet.fleet_token_for(ctrl2["id"]), "hub-tok-json")

        bad = self.local.post("/admin/api/fleet/controllers", json={"bundle": "not-valid-base64!!!"})
        self.assertEqual(bad.status_code, 400)

    def test_controller_join_mint_status_revoke_and_refuse_gwc_on_admin(self):
        # Empty status before minting
        st0 = self.local.get("/admin/api/fleet/controller-join")
        self.assertEqual(st0.status_code, 200)
        self.assertIs(st0.json()["active"], False)

        # Remote without admin key is refused
        self.assertIn(self.remote.post("/admin/api/fleet/controller-join").status_code, (401, 403))

        # Empty body mints with default 24h TTL
        empty_mint = self.local.post("/admin/api/fleet/controller-join")
        self.assertEqual(empty_mint.status_code, 200, empty_mint.text)
        self.assertTrue(empty_mint.json()["token"].startswith("gwc_"))

        minted = self.local.post(
            "/admin/api/fleet/controller-join",
            json={"ttl_hours": 24, "url": "http://100.64.0.9:8787"},
        )
        self.assertEqual(minted.status_code, 200, minted.text)
        body = minted.json()
        self.assertTrue(body["ok"])
        self.assertTrue(body["token"].startswith("gwc_"))
        self.assertEqual(body["url"], "http://100.64.0.9:8787")
        self.assertGreater(body["expires_at"], time.time() + 23 * 3600)

        decoded = json.loads(
            base64.urlsafe_b64decode(body["join_code"] + "=" * (-len(body["join_code"]) % 4)).decode("utf-8")
        )
        self.assertEqual(decoded, {"url": "http://100.64.0.9:8787", "token": body["token"]})

        # Stored hashed (never plaintext) in APP_SUPPORT/pairing.json
        raw_state = pairing.state_path().read_text(encoding="utf-8")
        self.assertNotIn(body["token"], raw_state)
        state_json = json.loads(raw_state)
        self.assertEqual(state_json["controllerJoin"]["uses"], 0)
        self.assertTrue(state_json["controllerJoin"]["digest"])

        # _refuse_worker_key blocks gwc_ on admin routes even from loopback!
        refusal = self.local.get("/admin/api/fleet/controllers", headers={"Authorization": f"Bearer {body['token']}"})
        self.assertEqual(refusal.status_code, 403)
        self.assertEqual(refusal.json()["code"], "WORKER_SCOPE_REFUSED")

        st1 = self.local.get("/admin/api/fleet/controller-join").json()
        self.assertIs(st1["active"], True)
        self.assertEqual(st1["uses"], 0)

        rev = self.local.delete("/admin/api/fleet/controller-join")
        self.assertEqual(rev.status_code, 200)
        self.assertIs(rev.json()["revoked"], True)
        self.assertIs(self.local.get("/admin/api/fleet/controller-join").json()["active"], False)

    def test_controller_enroll_adds_updates_by_site_id_and_refuses_guests_or_expired(self):
        minted = self.local.post("/admin/api/fleet/controller-join", json={"url": "http://100.64.0.9:8787"}).json()
        token = minted["token"]

        # Guest API key is refused 403 GUEST_NOT_ALLOWED even if carrying gwc_? (guest cookie/key refused first)
        guest_row = admin_session.add_guest("guest-u", "pw-12345")
        guest_key = guest_row["api_key"] if "api_key" in guest_row else None
        if not guest_key:
            cookie_tok = admin_session.create_session(role="guest", guest_id=guest_row["id"], name="guest-u")
            g_resp = self.remote.post(
                "/admin/api/fleet/controllers/enroll",
                cookies={admin_session.COOKIE: cookie_tok},
                headers={"Authorization": f"Bearer {token}"},
                json={"label": "Hub A", "url": "http://100.64.0.60:47873", "token": "t", "site_id": "s1"},
            )
            self.assertEqual(g_resp.status_code, 403)
            self.assertEqual(g_resp.json()["code"], "GUEST_NOT_ALLOWED")

        # Invalid/missing token -> 401 CONTROLLER_JOIN_REFUSED
        bad = self.remote.post(
            "/admin/api/fleet/controllers/enroll",
            headers={"Authorization": "Bearer gwc_invalid"},
            json={"label": "Hub A", "url": "http://100.64.0.60:47873", "token": "t", "site_id": "s1"},
        )
        self.assertEqual(bad.status_code, 401)
        self.assertEqual(bad.json()["code"], "CONTROLLER_JOIN_REFUSED")

        # Valid enroll over remote address adds controller, refreshes + seeds, increments uses
        fake_refresh = SimpleNamespace(models=[{"model_id": "m1"}, {"model_id": "m2"}], error=None)
        with patch.object(fleet, "_probe", side_effect=RuntimeError("offline during enroll")), \
             patch.object(registry, "refresh", return_value=fake_refresh) as mock_refresh, \
             patch.object(fleet, "seed_enabled_installed", return_value={"enabled": 2}) as mock_seed:
            r1 = self.remote.post(
                "/admin/api/fleet/controllers/enroll",
                headers={"Authorization": f"Bearer {token}"},
                json={
                    "label": "Hub A",
                    "url": "http://100.64.0.60:47873",
                    "token": "hub-secret-1",
                    "site_id": "site-alpha",
                },
            )
            self.assertEqual(r1.status_code, 200, r1.text)
            d1 = r1.json()
            self.assertTrue(d1["ok"])
            cid = d1["controller_id"]
            self.assertEqual(d1["discovered"], 2)
            self.assertEqual(d1["controller"]["url"], "http://100.64.0.60:47873")
            self.assertEqual(d1["controller"]["site_id"], "site-alpha")
            mock_refresh.assert_called_once_with(fleet.provider_id_for(cid))
            mock_seed.assert_called_once_with(fleet.provider_id_for(cid))

            # Second enroll with same site_id + new port updates via replace_address without duplicating!
            r2 = self.remote.post(
                "/admin/api/fleet/controllers/enroll",
                headers={"Authorization": f"Bearer {token}"},
                json={
                    "label": "Hub A Renamed",
                    "url": "http://100.64.0.60:51234",
                    "token": "hub-secret-2",
                    "site_id": "site-alpha",
                },
            )
            self.assertEqual(r2.status_code, 200, r2.text)
            d2 = r2.json()
            self.assertEqual(d2["controller_id"], cid)
            self.assertEqual(d2["controller"]["url"], "http://100.64.0.60:51234")
            self.assertEqual(len(fleet.controllers()), 1)
            self.assertEqual(fleet.fleet_token_for(cid), "hub-secret-2")

        st = self.local.get("/admin/api/fleet/controller-join").json()
        self.assertEqual(st["uses"], 2)

        # Expired token is rejected
        with patch("gateway.pairing.time.time", return_value=time.time() + 25 * 3600):
            exp = self.remote.post(
                "/admin/api/fleet/controllers/enroll",
                headers={"Authorization": f"Bearer {token}"},
                json={"label": "Hub A", "url": "http://100.64.0.60:47873", "token": "t", "site_id": "site-alpha"},
            )
            self.assertEqual(exp.status_code, 401)
            self.assertEqual(exp.json()["code"], "CONTROLLER_JOIN_REFUSED")

    # -- Upgrade #2: Ephemeral Port / IP Rebind ----------------------------

    def test_controller_rebind_auth_validation_and_async_refresh(self):
        with patch.object(fleet, "_probe", return_value={"site_id": "site-reb", "controller_id": "hub-reb"}):
            row = fleet.add_controller("Rebind Hub", "http://100.64.0.70:47873", "hub-fleet-secret")
        cid = row["id"]
        pid = fleet.provider_id_for(cid)

        # Preserves owner-disabled decision across rebind
        registry.models.set_model_enabled(pid, "flux", False)

        # Wrong token -> 401
        bad_auth = self.remote.post(
            f"/admin/api/fleet/controllers/{cid}/rebind",
            headers={"Authorization": "Bearer wrong-token"},
            json={"url": "http://100.64.0.70:50001"},
        )
        self.assertEqual(bad_auth.status_code, 401)

        # Guest refused -> 403 GUEST_NOT_ALLOWED
        guest_row = admin_session.add_guest("guest-reb", "pw-12345")
        cookie_tok = admin_session.create_session(role="guest", guest_id=guest_row["id"], name="guest-reb")
        g_resp = self.remote.post(
            f"/admin/api/fleet/controllers/{cid}/rebind",
            cookies={admin_session.COOKIE: cookie_tok},
            headers={"Authorization": "Bearer hub-fleet-secret"},
            json={"url": "http://100.64.0.70:50001"},
        )
        self.assertEqual(g_resp.status_code, 403)
        self.assertEqual(g_resp.json()["code"], "GUEST_NOT_ALLOWED")

        # Public IP refused -> 400
        pub = self.remote.post(
            f"/admin/api/fleet/controllers/{cid}/rebind",
            headers={"Authorization": "Bearer hub-fleet-secret"},
            json={"url": "http://8.8.8.8:47873"},
        )
        self.assertEqual(pub.status_code, 400)

        # Valid URL change updates URL, preserves ID/token/decisions, triggers async registry.refresh
        refreshed = threading.Event()
        seen_pids: list[str] = []

        def fake_refresh(arg_pid: str):
            seen_pids.append(arg_pid)
            refreshed.set()
            return SimpleNamespace(models=[], error=None)

        with patch.object(registry, "refresh", side_effect=fake_refresh):
            ok = self.remote.post(
                f"/admin/api/fleet/controllers/{cid}/rebind",
                headers={"Authorization": "Bearer hub-fleet-secret"},
                json={"url": "http://100.64.0.70:54321", "site_id": "site-reb"},
            )
            self.assertEqual(ok.status_code, 200, ok.text)
            self.assertTrue(ok.json()["changed"])
            self.assertEqual(ok.json()["url"], "http://100.64.0.70:54321")
            self.assertTrue(refreshed.wait(timeout=2.0), "async registry.refresh should run on URL change")
            self.assertEqual(seen_pids, [pid])

        # Same URL -> changed=False and no refresh
        with patch.object(registry, "refresh") as no_refresh:
            same = self.remote.post(
                f"/admin/api/fleet/controllers/{cid}/rebind",
                headers={"Authorization": "Bearer hub-fleet-secret"},
                json={"url": "http://100.64.0.70:54321"},
            )
            self.assertEqual(same.status_code, 200)
            self.assertFalse(same.json()["changed"])
            no_refresh.assert_not_called()

        self.assertEqual(fleet.fleet_token_for(cid), "hub-fleet-secret")
        self.assertIs(registry.models._data["enabled"][pid]["flux"], False)

    # -- Upgrade #3: Hub Transition Alerts via fleet_alerts ----------------

    def test_hub_transition_alerts_initial_observation_transitions_and_cooldown(self):
        runtime.store.set_extension_fleet_alert_settings(
            enabled=True,
            webhook_url="https://hooks.example.com/hub-alerts",
            cooldown_sec=1800,
        )
        captured: list[tuple[str, str, dict]] = []

        def fake_post(url: str, payload: dict, *, timeout: float = 5.0) -> int:
            captured.append((url, payload["event"], payload))
            return 200

        def _row(*, reachable: bool, node_online: bool = True, studio_ready: bool = True,
                 att_code: str | None = None, att_msg: str | None = None):
            row = {
                "id": "ctrl-1",
                "label": "Office Hub",
                "url": "http://100.64.0.80:47873",
                "reachable": reachable,
                "error": None if reachable else "connection refused",
                "workers": [
                    {
                        "id": "mac-1:image",
                        "studio": "image",
                        "modality": "image",
                        "machine": "mac-1",
                        "online": node_online,
                        "ready": studio_ready if node_online else False,
                        "busy": False,
                        "drained": False,
                        "maintenance": False,
                    }
                ],
            }
            machines = [
                {
                    "location_id": "ctrl-1",
                    "location": "Office Hub",
                    "location_reachable": reachable,
                    "machine": "mac-1",
                    "label": "Mac Mini 1",
                    "reachable": node_online if reachable else False,
                    "state": ("needs_attention" if att_code else ("ready" if node_online else "offline")),
                    "attention_code": att_code,
                    "attention": att_msg,
                    "lite_off": False,
                    "last_known": False,
                }
            ]
            return [row], machines

        with patch("gateway.fleet_alerts._post_json", side_effect=fake_post):
            # Initial observation: records baseline, fires NO alerts
            r0, m0 = _row(reachable=True, node_online=True, studio_ready=True)
            self.assertEqual(fleet.observe_hub_alerts(r0, m0), [])

            # Studio stuck transition -> hub_studio_stuck
            r1, m1 = _row(reachable=True, node_online=True, studio_ready=False,
                          att_code="studio_not_ready", att_msg="Image studio not ready")
            emitted1 = fleet.observe_hub_alerts(r1, m1)
            self.assertEqual(emitted1, [("hub_studio_stuck", "ctrl-1:mac-1")])

            # Node offline transition -> hub_node_offline
            r2, m2 = _row(reachable=True, node_online=False, studio_ready=False)
            emitted2 = fleet.observe_hub_alerts(r2, m2)
            self.assertEqual(emitted2, [("hub_node_offline", "ctrl-1:mac-1")])

            # Controller offline transition -> hub_controller_offline
            r3, m3 = _row(reachable=False, node_online=False, studio_ready=False)
            emitted3 = fleet.observe_hub_alerts(r3, m3)
            self.assertEqual(emitted3, [("hub_controller_offline", "ctrl-1")])

            # Controller recovered -> hub_controller_recovered
            r4, m4 = _row(reachable=True, node_online=True, studio_ready=True)
            emitted4 = fleet.observe_hub_alerts(r4, m4)
            self.assertEqual(emitted4, [("hub_controller_recovered", "ctrl-1")])

            # Rapid repeat of controller offline is deduplicated by cooldown!
            emitted5 = fleet.observe_hub_alerts(r3, m3)
            self.assertEqual(emitted5, [])

        # Allow daemon alert threads to deliver
        deadline = time.time() + 2.0
        while len(captured) < 4 and time.time() < deadline:
            time.sleep(0.02)
        self.assertEqual(
            [evt for _, evt, _ in captured],
            ["hub_studio_stuck", "hub_node_offline", "hub_controller_offline", "hub_controller_recovered"],
        )

    # -- Upgrade #4: Automatic Model Catalog Sync on Revision Change -------

    def test_catalog_revision_change_triggers_background_refresh_preserving_disabled(self):
        with patch.object(fleet, "_probe", return_value={"site_id": "site-cat", "controller_id": "hub-cat"}):
            row = fleet.add_controller("Cat Hub", "http://100.64.0.90:47873", "tok-cat")
        cid = row["id"]
        pid = fleet.provider_id_for(cid)

        # Owner explicitly disabled model-a
        registry.models.set_model_enabled(pid, "model-a", False)

        # First poll with rev-1 -> recorded only, no sync
        with patch.object(registry, "refresh") as mock_refresh:
            triggered0 = fleet.check_catalog_revisions([
                {"id": cid, "provider_id": pid, "reachable": True, "catalog_revision": "rev-1"}
            ])
            self.assertEqual(triggered0, [])
            mock_refresh.assert_not_called()

        # Same revision -> no sync
        with patch.object(registry, "refresh") as mock_refresh:
            triggered1 = fleet.check_catalog_revisions([
                {"id": cid, "provider_id": pid, "reachable": True, "catalog_revision": "rev-1"}
            ])
            self.assertEqual(triggered1, [])
            mock_refresh.assert_not_called()

        # Changed revision -> background refresh + seed_enabled_installed, preserving disabled model-a
        done = threading.Event()
        calls: list[str] = []

        def fake_refresh(arg_pid: str):
            calls.append(f"refresh:{arg_pid}")
            return SimpleNamespace(models=[{"model_id": "model-a"}, {"model_id": "model-b"}], error=None)

        def fake_seed(arg_pid: str):
            calls.append(f"seed:{arg_pid}")
            registry.models.enable_undecided(arg_pid, ["model-a", "model-b"])
            done.set()
            return {"provider_id": arg_pid, "enabled": 1}

        with patch.object(registry, "refresh", side_effect=fake_refresh), \
             patch.object(fleet, "seed_enabled_installed", side_effect=fake_seed):
            triggered2 = fleet.check_catalog_revisions([
                {"id": cid, "provider_id": pid, "reachable": True, "catalog_revision": "rev-2"}
            ])
            self.assertEqual(triggered2, [pid])
            self.assertTrue(done.wait(timeout=2.0), "background catalog sync should complete")

        self.assertEqual(calls, [f"refresh:{pid}", f"seed:{pid}"])
        self.assertIs(registry.models._data["enabled"][pid]["model-a"], False)
        self.assertIs(registry.models._data["enabled"][pid]["model-b"], True)

    def test_probe_extracts_catalog_revision_from_overview(self):
        def fake_fetch(client, base, token, path):
            return {"machines": [], "summary": {}, "catalog_revision": "abc123def456"}

        with patch.object(fleet, "_fetch", side_effect=fake_fetch), \
             patch.object(fleet, "_fetch_optional", return_value=({
                 "/api/hub/fleet/nodes": {"nodes": [], "summary": {}},
                 "/api/hub/jobs": {"batches": []},
                 "/api/hub/capabilities": {"controller": {"role": "controller", "studiohub_version": "0.6.250"}},
                 "/api/hub/stats": {"fleet_activity": {}},
                 "/api/hub/models": {},
                 "/api/hub/workers": {},
                 "/api/hub/model-packages": {},
                 "/api/hub/model-health": {},
                 "/api/hub/fleet/nodes/local/work-policy": {},
             }, set())):
            probed = fleet._probe("http://100.64.0.91:47873", "tok")
            self.assertTrue(probed["reachable"])
            self.assertEqual(probed["catalog_revision"], "abc123def456")

    # -- Upgrade #5: Unified Mac Health ------------------------------------

    def test_mac_health_joins_by_machine_id_and_hostname_stem_with_scope_auth(self):
        # Set up 2 extension workers:
        # 1) mac-studio-1 (matches Hub machine id "mac-studio-1", healthy)
        # 2) mac-mini-2 (matches Hub label "Mac Mini 2" via hostname stem "mac-mini-2", attention)
        # 3) ext-only-mac (no Hub machine, offline)
        t1 = ew.mint("w-studio", "all", dispatch_enabled=True, machine_id="mac-studio-1", machine_name="Mac Studio 1")
        t2 = ew.mint("w-mini", "all", dispatch_enabled=True, machine_id="relay-uuid-2", machine_name="mac-mini-2.local")
        t3 = ew.mint("w-ext", "all", dispatch_enabled=True, machine_id="ext-only-mac", machine_name="Ext Only Mac")

        for tok, wid, aid, sign_in in (
            (t1, "w-studio", "acct-1", "signed_in"),
            (t2, "w-mini", "acct-2", "signed_out"),
        ):
            acct = observed_account(account_id=aid, sign_in=sign_in, attention=(sign_in != "signed_in"))
            resp = self.remote.post(
                "/api/workers/telemetry",
                headers={"Authorization": f"Bearer {tok}"},
                json={
                    "workerId": wid,
                    "kind": "all",
                    "account": acct,
                    "telemetry": {"state": acct, "facts": {"extensionVersion": "0.50.39"}},
                },
            )
            self.assertEqual(resp.status_code, 200, resp.text)
        self.assertTrue(t3.startswith("ekw_"))

        fake_snap = {
            "locations": [
                {
                    "id": "ctrl-office",
                    "label": "Office",
                    "workers": [
                        {"machine": "mac-studio-1", "online": True, "ready": True, "maintenance": False, "quarantined": False},
                        {"machine": "hub-node-2", "online": True, "ready": False, "maintenance": False, "quarantined": False},
                    ],
                }
            ],
            "machines": [
                {
                    "location_id": "ctrl-office",
                    "location": "Office",
                    "location_local": False,
                    "machine": "mac-studio-1",
                    "label": "Mac Studio 1",
                    "reachable": True,
                    "state": "ready",
                    "app_version": "0.6.250",
                    "available_gb": 48.5,
                },
                {
                    "location_id": "ctrl-office",
                    "location": "Office",
                    "location_local": False,
                    "machine": "hub-node-2",
                    "label": "Mac Mini 2",
                    "reachable": True,
                    "state": "needs_attention",
                    "app_version": "0.6.250",
                    "available_gb": 12.0,
                },
            ],
        }

        with patch.object(fleet, "snapshot", return_value=fake_snap):
            # Read-scoped operator key is allowed; create-only operator key is refused 403
            read_key, _ = operator_key.mint("reader", ["read"])
            create_key, _ = operator_key.mint("creator", ["create"])
            self.assertEqual(
                self.remote.get("/admin/api/fleet/mac-health", headers={"Authorization": f"Bearer {create_key}"}).status_code,
                403,
            )
            res = self.remote.get("/admin/api/fleet/mac-health", headers={"Authorization": f"Bearer {read_key}"})
            self.assertEqual(res.status_code, 200, res.text)

        data = res.json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["summary"], {"total": 3, "healthy": 1, "attention": 1, "offline": 1})
        by_name = {row["name"]: row for row in data["machines"]}

        studio = by_name["Mac Studio 1"]
        self.assertEqual(studio["status"], "healthy")
        self.assertTrue(studio["hub"]["present"])
        self.assertEqual(studio["hub"]["studios_ready"], 1)
        self.assertEqual(studio["hub"]["studios_total"], 1)
        self.assertEqual(studio["hub"]["free_ram_gb"], 48.5)
        self.assertTrue(studio["workers"]["present"])
        self.assertEqual(studio["workers"]["online"], 1)

        mini = by_name["Mac Mini 2"]
        self.assertEqual(mini["status"], "attention")
        self.assertEqual(mini["machine_id"], "relay-uuid-2")
        self.assertTrue(mini["hub"]["present"])
        self.assertEqual(mini["hub"]["studios_ready"], 0)
        self.assertEqual(mini["hub"]["studios_total"], 1)
        self.assertTrue(mini["workers"]["present"])
        self.assertEqual(mini["workers"]["sign_in_needed"], 1)

        ext_only = by_name["Ext Only Mac"]
        self.assertEqual(ext_only["status"], "offline")
        self.assertFalse(ext_only["hub"]["present"])
        self.assertTrue(ext_only["workers"]["present"])
        self.assertEqual(ext_only["workers"]["online"], 0)

    # -- Wave 4: Direct Pull Claim Pool ------------------------------------

    def test_claim_pool_resident_starvation_age_override(self):
        with tempfile.TemporaryDirectory(prefix="gw-claim-starv-") as tmp:
            tmp_dir = Path(tmp)
            settings_file = tmp_dir / "fleet-claims.local.json"
            settings_file.write_text(json.dumps({
                "enabled": True,
                "resident_starvation_seconds": 120.0,
            }), encoding="utf-8")
            with patch.object(claim_pool, "SETTINGS_PATH", settings_file):
                claim_pool.reset_for_tests()
                self.assertEqual(claim_pool.DEFAULT_RESIDENT_STARVATION_SECONDS, 300.0)
                self.assertEqual(claim_pool.resident_starvation_seconds(), 120.0)

                store = JobStore(tmp_dir / "jobs.sqlite3")
                pool = claim_pool.Pool(store, tmp_dir / "leases.sqlite3")
                self.addCleanup(pool.close)
                self.addCleanup(store.close)

                cold_old, _ = store.submit(
                    modality="image", model_id="cold-model",
                    params={"prompt": "old"}, idempotency_key="starv-cold-1", provider_id=None,
                )
                warm_new, _ = store.submit(
                    modality="image", model_id="warm-model",
                    params={"prompt": "warm"}, idempotency_key="starv-warm-1", provider_id=None,
                )
                # Force deterministic created_at ordering: cold job arrived at t=1000, warm job at t=1050.
                with store._lock:  # noqa: SLF001
                    store._conn.execute("UPDATE jobs SET created_at = ? WHERE id = ?", (1000.0, cold_old["id"]))
                    store._conn.execute("UPDATE jobs SET created_at = ? WHERE id = ?", (1050.0, warm_new["id"]))
                    store._conn.commit()
                cold_job = store.get(cold_old["id"])
                warm_job = store.get(warm_new["id"])

                # Before starvation threshold (age = 110s < 120s): resident warm-model wins.
                picked1 = pool.claim(
                    [cold_job, warm_job],
                    {"kind": "worker", "controller_id": "ctr-1"},
                    resident_models=["warm-model"],
                    now=1110.0,
                )
                self.assertIsNotNone(picked1)
                self.assertEqual(picked1["job"]["id"], warm_new["id"])
                pool.release(picked1["claim_id"], picked1["fencing"], owner="ctr-1", now=1111.0)

                # Once cold job waits >= 120s (age = 125s at now=1125): cold-old overrides warm-new.
                picked2 = pool.claim(
                    [cold_job, warm_job],
                    {"kind": "worker", "controller_id": "ctr-1"},
                    resident_models=["warm-model"],
                    now=1125.0,
                )
                self.assertIsNotNone(picked2)
                self.assertEqual(picked2["job"]["id"], cold_old["id"])

    def test_admin_claim_pool_get_and_put_updates_settings_and_enforces_admin(self):
        with tempfile.TemporaryDirectory(prefix="gw-claim-admin-") as tmp:
            tmp_dir = Path(tmp)
            settings_file = tmp_dir / "fleet-claims.local.json"
            store = JobStore(tmp_dir / "jobs.sqlite3")
            pool = claim_pool.Pool(store, tmp_dir / "leases.sqlite3")
            self.addCleanup(pool.close)
            self.addCleanup(store.close)

            with patch.object(claim_pool, "SETTINGS_PATH", settings_file), \
                 patch.object(claim_pool, "pool", return_value=pool):
                claim_pool.reset_for_tests()

                # Remote without admin key is refused.
                self.assertIn(self.remote.get("/admin/api/fleet/claim-pool").status_code, (401, 403))
                self.assertIn(
                    self.remote.put("/admin/api/fleet/claim-pool", json={"enabled": True}).status_code,
                    (401, 403),
                )

                # Default off without creating fleet-claims.local.json.
                g0 = self.local.get("/admin/api/fleet/claim-pool")
                self.assertEqual(g0.status_code, 200, g0.text)
                self.assertEqual(g0.json(), {
                    "ok": True,
                    "enabled": False,
                    "lease_seconds": 120.0,
                    "resident_starvation_seconds": 300.0,
                    "active_leases": 0,
                })
                self.assertFalse(settings_file.exists())

                # Invalid payload -> 422.
                bad = self.local.put("/admin/api/fleet/claim-pool", json={"enabled": "yes"})
                self.assertEqual(bad.status_code, 422)

                # Valid PUT writes fleet-claims.local.json and clamps starvation / lease.
                p1 = self.local.put("/admin/api/fleet/claim-pool", json={
                    "enabled": True,
                    "lease_seconds": 90,
                    "resident_starvation_seconds": 180,
                })
                self.assertEqual(p1.status_code, 200, p1.text)
                self.assertEqual(p1.json(), {
                    "ok": True,
                    "enabled": True,
                    "lease_seconds": 90.0,
                    "resident_starvation_seconds": 180.0,
                    "active_leases": 0,
                })
                saved = json.loads(settings_file.read_text(encoding="utf-8"))
                self.assertTrue(saved["enabled"])
                self.assertEqual(saved["lease_seconds"], 90.0)
                self.assertEqual(saved["resident_starvation_seconds"], 180.0)

    def test_controller_enroll_auto_enables_claim_pool_unless_explicitly_false(self):
        minted = self.local.post("/admin/api/fleet/controller-join", json={"url": "http://100.64.0.9:8787"}).json()
        token = minted["token"]
        fake_refresh = SimpleNamespace(models=[], error=None)

        with tempfile.TemporaryDirectory(prefix="gw-claim-enroll-") as tmp:
            settings_file = Path(tmp) / "fleet-claims.local.json"
            with patch.object(claim_pool, "SETTINGS_PATH", settings_file), \
                 patch.object(fleet, "_probe", side_effect=RuntimeError("offline")), \
                 patch.object(registry, "refresh", return_value=fake_refresh), \
                 patch.object(fleet, "seed_enabled_installed", return_value={"enabled": 0}):
                claim_pool.reset_for_tests()
                self.assertFalse(settings_file.exists())

                # Case 1: absent file -> auto-creates {"enabled": true}
                r1 = self.remote.post(
                    "/admin/api/fleet/controllers/enroll",
                    headers={"Authorization": f"Bearer {token}"},
                    json={"label": "Hub Auto", "url": "http://100.64.0.61:47873", "token": "t-auto", "site_id": "site-auto-1"},
                )
                self.assertEqual(r1.status_code, 200, r1.text)
                d1 = r1.json()
                self.assertEqual(d1["claim_pool"]["enabled"], True)
                self.assertTrue(settings_file.exists())
                self.assertIs(json.loads(settings_file.read_text(encoding="utf-8"))["enabled"], True)

                # Case 2: explicit {"enabled": false} -> respected, never overwritten
                settings_file.write_text(json.dumps({"enabled": False, "resident_starvation_seconds": 240}), encoding="utf-8")
                claim_pool.reset_for_tests()
                r2 = self.remote.post(
                    "/admin/api/fleet/controllers/enroll",
                    headers={"Authorization": f"Bearer {token}"},
                    json={"label": "Hub Off", "url": "http://100.64.0.62:47873", "token": "t-off", "site_id": "site-auto-2"},
                )
                self.assertEqual(r2.status_code, 200, r2.text)
                d2 = r2.json()
                self.assertEqual(d2["claim_pool"]["enabled"], False)
                self.assertEqual(d2["claim_pool"]["resident_starvation_seconds"], 240.0)
                self.assertIs(json.loads(settings_file.read_text(encoding="utf-8"))["enabled"], False)

    def test_direct_worker_claim_via_fleet_token_and_gcn_preserves_legacy_node_409(self):
        with tempfile.TemporaryDirectory(prefix="gw-claim-direct-") as tmp:
            tmp_dir = Path(tmp)
            settings_file = tmp_dir / "fleet-claims.local.json"
            nodes_file = tmp_dir / "fleet-nodes.json"
            settings_file.write_text(json.dumps({"enabled": True}), encoding="utf-8")
            store = JobStore(tmp_dir / "jobs.sqlite3")
            pool = claim_pool.Pool(store, tmp_dir / "leases.sqlite3")
            self.addCleanup(pool.close)
            self.addCleanup(store.close)

            with patch.object(fleet, "_probe", return_value={"site_id": "site-dir", "controller_id": "hub-dir"}):
                ctrl = fleet.add_controller("Direct Hub", "http://100.64.0.75:47873", "fleet-tok-direct")
            cid = ctrl["id"]

            j1, _ = store.submit(
                modality="image", model_id="m-direct-1",
                params={"prompt": "one"}, idempotency_key="dir-1", provider_id=None,
            )
            j2, _ = store.submit(
                modality="image", model_id="m-direct-2",
                params={"prompt": "two"}, idempotency_key="dir-2", provider_id=None,
            )
            j3, _ = store.submit(
                modality="image", model_id="m-direct-3",
                params={"prompt": "three"}, idempotency_key="dir-3", provider_id=None,
            )

            with patch.object(claim_pool, "SETTINGS_PATH", settings_file), \
                 patch.object(claim_pool, "NODES_PATH", nodes_file), \
                 patch.object(claim_pool, "pool", return_value=pool), \
                 patch.object(claim_pool, "offers", return_value=True), \
                 patch.object(runtime, "store", store), \
                 patch.object(store, "due", return_value=[j1, j2, j3]):
                claim_pool.reset_for_tests()
                node_tok = claim_pool.mint_node_token(cid, "mac-direct")["node_token"]

                # 1) Controller claim (marks controller live)
                c_ctrl = self.remote.post(
                    "/v1/fleet/claim",
                    headers={"Authorization": "Bearer fleet-tok-direct"},
                    json={"resident_models": []},
                )
                self.assertEqual(c_ctrl.status_code, 200, c_ctrl.text)
                self.assertEqual(c_ctrl.json()["job"]["job_id"], j1["id"])

                # 2) Legacy kind == "node" with gcn_ while controller is live -> still 409 CONTROLLER_LEASING
                c_node = self.remote.post(
                    "/v1/fleet/claim",
                    headers={"Authorization": f"Bearer {node_tok}"},
                    json={"claimant": {"kind": "node", "node_id": "mac-direct"}},
                )
                self.assertEqual(c_node.status_code, 409, c_node.text)
                self.assertEqual(c_node.json()["code"], "CONTROLLER_LEASING")

                # 3) Direct worker claim with fleet_token and kind == "worker" -> 200, can beat & answer!
                c_worker_ft = self.remote.post(
                    "/v1/fleet/claim",
                    headers={"Authorization": "Bearer fleet-tok-direct"},
                    json={"claimant": {"kind": "worker", "node_id": "hub-site-mac"}},
                )
                self.assertEqual(c_worker_ft.status_code, 200, c_worker_ft.text)
                b_ft = c_worker_ft.json()
                self.assertEqual(b_ft["owner_kind"], "worker")
                self.assertEqual(b_ft["job"]["job_id"], j2["id"])

                beat_ft = self.remote.post(
                    "/v1/fleet/beat",
                    headers={"Authorization": "Bearer fleet-tok-direct"},
                    json={"claim_id": b_ft["claim_id"], "fencing": b_ft["fencing"]},
                )
                self.assertEqual(beat_ft.status_code, 200, beat_ft.text)

                ans_ft = self.remote.post(
                    "/v1/fleet/answer",
                    headers={"Authorization": "Bearer fleet-tok-direct"},
                    json={"claim_id": b_ft["claim_id"], "fencing": b_ft["fencing"], "answer": {"state": "succeeded", "result": {"ok": True}}},
                )
                self.assertEqual(ans_ft.status_code, 200, ans_ft.text)
                self.assertEqual(store.get(j2["id"])["state"], "succeeded")

                # 4) Direct worker claim with gcn_ token and kind == "worker" -> 200 even while controller live
                c_worker_gcn = self.remote.post(
                    "/v1/fleet/claim",
                    headers={"Authorization": f"Bearer {node_tok}"},
                    json={"claimant": {"kind": "worker", "node_id": "mac-direct"}},
                )
                self.assertEqual(c_worker_gcn.status_code, 200, c_worker_gcn.text)
                b_gcn = c_worker_gcn.json()
                self.assertEqual(b_gcn["owner_kind"], "worker")
                self.assertEqual(b_gcn["job"]["job_id"], j3["id"])


if __name__ == "__main__":
    unittest.main()
