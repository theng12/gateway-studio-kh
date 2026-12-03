"""The workers' own live model listing (row 20261203-3): accepted, stored, served, and dropped.

The copied snapshots (`extension_video_models.json`, `extension_image_models.json`) are only the
no-worker fallback; once an online worker reports a live capture, that report is the catalogue.
"""
import json
import os
import shutil
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from tests._isolation import sandbox_env

sandbox_env("gateway-extension-model-inventory-")
os.environ.setdefault("GATEWAY_HOST", "127.0.0.1")

from gateway import api, extension_workers as ew, video_capabilities  # noqa: E402
from gateway.adapters import BackendError, BackendRequest  # noqa: E402
from gateway.adapters.chrome_extension import _image_payload  # noqa: E402
from gateway.providers.credentials import CredentialStore  # noqa: E402
from gateway.providers.models import ModelInventory  # noqa: E402

_COPIED_VIDEO = [m["key"] for m in json.loads(
    (Path(__file__).parent.parent / "gateway" / "extension_video_models.json").read_text())["models"]]
_COPIED_IMAGE = [m["key"] for m in json.loads(
    (Path(__file__).parent.parent / "gateway" / "extension_image_models.json").read_text())["models"]]


def _iso(seconds_ago: float = 0) -> str:
    return datetime.fromtimestamp(time.time() - seconds_ago, timezone.utc).isoformat().replace("+00:00", "Z")


class _Base(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {ew.SWITCH: "1",
                                      "GATEWAY_EXTENSION_WORKER_ONLINE_SECONDS": "90"})
        env.start()
        self.addCleanup(env.stop)
        ew.reset_for_tests()
        self.addCleanup(ew.reset_for_tests)
        from tests.extension_account_fixture import fixture_offers
        fixture_offers(self)
        self.client = TestClient(api.app, client=("100.64.0.9", 40000))  # not loopback
        self.tmp = Path(tempfile.mkdtemp(prefix="gw-extinv-"))
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))

    def send(self, token, worker, kind, inventory):
        body = {"workerId": worker, "kind": kind}
        if inventory is not None:
            body["telemetry"] = {"inventory": inventory}
        return self.client.post("/api/workers/telemetry",
                                headers={"Authorization": f"Bearer {token}"}, json=body)

    def video_inventory(self, **changes):
        data = {"source": "live", "observedAt": _iso(),
                "models": [{"id": "flow-video-b", "label": "Flow Video B", "modality": "video",
                            "mode": "image", "durationsSec": [3], "aspectRatios": ["16:9"]},
                           {"id": "flow-video-c", "label": "Flow Video C", "modality": "video",
                            "mode": "text", "durationsSec": [4], "aspectRatios": ["16:9"]}]}
        data.update(changes)
        return data

    def image_inventory(self, model_id="BELUGA", **changes):
        data = {"source": "live", "observedAt": _iso(),
                "models": [{"id": model_id, "label": "Nano Banana 2 Pro", "modality": "image",
                            "aspectRatios": ["16:9", "9:16"], "maxReferenceImages": 4}]}
        data.update(changes)
        return data

    def catalogue(self):
        return ModelInventory(CredentialStore(path=self.tmp / "credentials.json"),
                              path=self.tmp / "models-cache.json")


class AcceptAndServeTests(_Base):
    def test_reported_listing_is_accepted_and_the_catalogue_follows_it(self):
        token = ew.mint("video-a", "video")
        self.assertEqual(self.send(token, "video-a", "video", self.video_inventory()).status_code, 200)

        self.assertEqual({m["id"] for m in ew.reported_models("story-studio-video")},
                         {"flow-video-b", "flow-video-c"})
        # The record is built from the reported facts: mode, duration and aspect ratio.
        record = video_capabilities.for_model("story-studio-video", "flow-video-b")
        self.assertEqual(record.modes, ("reference-to-video",))
        self.assertEqual(record.durations(), (3,))
        self.assertEqual(record.aspect_ratios, ("16:9",))
        self.assertEqual(record.source, video_capabilities.PROVIDER)
        # A copied-snapshot key the worker did not report is not offered at all.
        self.assertIsNone(video_capabilities.for_model("story-studio-video", _COPIED_VIDEO[0]))
        # And the catalogue rows follow the report rather than the file.
        served = self.catalogue()
        served.credentials.set_enabled("story-studio-video", True)
        ids = [m["model_id"] for d, m in served.enabled_models("video") if d.id == "story-studio-video"]
        self.assertEqual(sorted(ids), ["flow-video-b", "flow-video-c"])
        self.assertNotIn(_COPIED_VIDEO[0], ids)

    def test_the_admin_view_shows_the_listing_for_the_console(self):
        token = ew.mint("video-a", "video")
        self.send(token, "video-a", "video", self.video_inventory())
        local = TestClient(api.app, client=("127.0.0.1", 40001))
        row = next(w for w in local.get("/admin/api/extension-workers").json()["workers"]
                   if w["worker_id"] == "video-a")
        self.assertEqual(row["inventory"]["model_count"], 2)
        self.assertIs(row["inventory"]["fresh"], True)

    def test_the_catalogue_returns_to_the_copied_list_when_the_worker_goes_offline(self):
        token = ew.mint("video-a", "video")
        self.send(token, "video-a", "video", self.video_inventory())
        self.assertIsNotNone(ew.reported_models("story-studio-video"))
        with patch.dict(os.environ, {"GATEWAY_EXTENSION_WORKER_ONLINE_SECONDS": "0.01"}):
            time.sleep(0.05)
            self.assertIsNone(ew.reported_models("story-studio-video"))
            self.assertEqual(video_capabilities.for_model("story-studio-video", _COPIED_VIDEO[0]).model_id,
                             _COPIED_VIDEO[0], "no live report: the copied record is the fallback again")

    def test_one_workers_rows_are_unioned_and_an_explicit_model_decision_still_wins(self):
        first, second = ew.mint("video-a", "video"), ew.mint("video-b", "video")
        self.send(first, "video-a", "video", self.video_inventory())
        self.send(second, "video-b", "video", self.video_inventory(models=[
            {"id": "flow-video-d", "label": "Flow Video D", "modality": "video",
             "mode": "text", "durationsSec": [8], "aspectRatios": ["16:9"]}]))
        self.assertEqual({m["id"] for m in ew.reported_models("story-studio-video")},
                         {"flow-video-b", "flow-video-c", "flow-video-d"})
        served = self.catalogue()
        served.credentials.set_enabled("story-studio-video", True)
        served.set_model_enabled("story-studio-video", "flow-video-d", False)
        ids = [m["model_id"] for d, m in served.enabled_models("video") if d.id == "story-studio-video"]
        self.assertNotIn("flow-video-d", ids, "a model switched off by hand stays off")


class RefusalTests(_Base):
    def assert_refused(self, inventory, kind="video", worker="video-a"):
        token = ew.mint(worker, kind)
        answer = self.send(token, worker, kind, inventory)
        self.assertEqual(answer.status_code, 422, answer.text)
        self.assertIsNone(ew.reported_models(
            "story-studio-video" if kind == "video" else "story-studio-image"))
        ew.revoke(worker)

    def test_guessed_or_malformed_listings_are_refused(self):
        model = {"id": "flow-video-b", "label": "Flow Video B", "modality": "video",
                 "mode": "image", "durationsSec": [3], "aspectRatios": ["16:9"]}
        cases = {
            "a fallback list is a guess": {"source": "fallback", "observedAt": _iso(), "models": [model]},
            "a future capture": {"source": "live", "observedAt": _iso(-3600), "models": [model]},
            "a timestamp with no zone": {"source": "live", "observedAt": "2026-12-03T09:00:00", "models": [model]},
            "no models": {"source": "live", "observedAt": _iso(), "models": []},
            "a missing label": {"source": "live", "observedAt": _iso(),
                                "models": [{**model, "label": ""}]},
            "the wrong modality": {"source": "live", "observedAt": _iso(),
                                   "models": [{**model, "modality": "image"}]},
            "a duplicate id": {"source": "live", "observedAt": _iso(), "models": [model, model]},
            "a zero duration": {"source": "live", "observedAt": _iso(),
                                "models": [{**model, "durationsSec": [0]}]},
            "an unknown mode": {"source": "live", "observedAt": _iso(),
                                "models": [{**model, "mode": "audio"}]},
            "fractional durations": {"source": "live", "observedAt": _iso(),
                                     "models": [{**model, "durationsSec": [3.5]}]},
        }
        for name, inventory in cases.items():
            with self.subTest(name):
                self.assert_refused(inventory)

    def test_an_audio_worker_cannot_report_a_model_listing(self):
        token = ew.mint("audio-a", "audio")
        answer = self.send(token, "audio-a", "audio", self.video_inventory(
            models=[{"id": "s2.1-pro", "label": "Fish", "modality": "audio"}]))
        self.assertEqual(answer.status_code, 422)

    def test_a_stale_capture_is_kept_and_only_a_newer_one_replaces_it(self):
        token = ew.mint("video-a", "video")
        newer = _iso(10)
        older = self.video_inventory(observedAt=_iso(120), models=[
            {"id": "flow-old", "label": "Older", "modality": "video", "mode": "text",
             "durationsSec": [4], "aspectRatios": ["16:9"]}])
        self.assertEqual(self.send(token, "video-a", "video",
                                   self.video_inventory(observedAt=newer)).status_code, 200)
        self.assertEqual(self.send(token, "video-a", "video", older).status_code, 200)
        self.assertEqual({m["id"] for m in ew.reported_models("story-studio-video")},
                         {"flow-video-b", "flow-video-c"}, "an older capture never undoes a newer one")


class ImagePayloadTests(_Base):
    def payload(self, model_id):
        request = BackendRequest(provider_id="story-studio-image", model_id=model_id, modality="image",
                                 params={"prompt": "a cat"}, values={}, base_url="",
                                 checkpoint=lambda _ref: None)
        return _image_payload(request, [])

    def test_a_reported_image_model_is_accepted_and_an_unreported_one_refused(self):
        token = ew.mint("image-a", "image")
        self.assertEqual(self.send(token, "image-a", "image", self.image_inventory()).status_code, 200)
        self.assertEqual(self.payload("BELUGA")["modelKey"], "BELUGA")
        refused = next(key for key in _COPIED_IMAGE if key != "BELUGA")
        with self.assertRaises(BackendError) as caught:
            self.payload(refused)
        self.assertIn("capability record", str(caught.exception))

    def test_with_no_report_the_copied_image_list_still_serves(self):
        self.assertEqual(self.payload(_COPIED_IMAGE[0])["modelKey"], _COPIED_IMAGE[0])


if __name__ == "__main__":
    unittest.main()
