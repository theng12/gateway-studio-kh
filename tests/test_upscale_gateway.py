#!/usr/bin/env python3
"""Neural Upscaler in Gateway: Hub discovery, /v1/models, /v1/upscale API, and fleet routing."""
from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests._isolation import sandbox_env  # noqa: E402

_SANDBOX = sandbox_env("gateway-upscale-")
os.environ.setdefault("GATEWAY_HOST", "127.0.0.1")

from gateway import api, catalog, concurrency, fleet  # noqa: E402
from gateway.adapters import adapter_for, serves  # noqa: E402
from gateway.adapters.base import BackendRequest  # noqa: E402
from gateway.adapters.studio_hub import StudioHubBackend  # noqa: E402
from gateway.providers.definitions import ProviderDefinition  # noqa: E402
from gateway.providers.discovery import _HUB_ENGINE_MODALITY, _HUB_STATED_MODALITY  # noqa: E402


_PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGNgYGAAAAAEAAH2FzhVAAAAAElFTkSuQmCC"
)


def _png_bytes(w: int = 16, h: int = 12) -> bytes:
    return _PNG_1X1


class UpscaleGatewayTests(unittest.TestCase):
    def setUp(self) -> None:
        concurrency.reset_for_tests()
        self.addCleanup(concurrency.reset_for_tests)
        env = patch.dict(os.environ, {"GATEWAY_API_KEY": "test-upscale-key"})
        env.start()
        self.addCleanup(env.stop)
        self.headers = {"Authorization": "Bearer test-upscale-key"}
        self.client = TestClient(api.app, client=("127.0.0.1", 40999))

    def test_hub_upscale_vocabulary_and_adapter_contract(self) -> None:
        self.assertEqual(_HUB_ENGINE_MODALITY["upscale-torch"], "upscale")
        self.assertEqual(_HUB_STATED_MODALITY["upscale"], "upscale")
        self.assertEqual(fleet.HUB_OPERATION_BY_MODALITY["upscale"], "image.upscale")
        self.assertEqual(concurrency.FLEET_LANES["upscale"], "image.upscale")
        defn = ProviderDefinition(
            id="studio-hub-m2",
            kind="studio_hub",
            display_name="M2 Max Hub",
            category="local",
            discovery="hub",
            base_url="http://127.0.0.1:47873",
            modalities=("chat", "image", "upscale"),
        )
        self.assertTrue(serves(defn, "upscale"))
        self.assertIsInstance(adapter_for(defn), StudioHubBackend)

    def test_catalog_publishes_upscale_models_and_fleet_concurrency(self) -> None:
        defn = ProviderDefinition(
            id="studio-hub-m2",
            kind="studio_hub",
            display_name="M2 Max Hub",
            category="local",
            discovery="hub",
            base_url="http://127.0.0.1:47873",
            modalities=("image", "upscale"),
        )
        raw_model = {
            "model_id": "ximso/RealESRGAN_x4plus_anime_6B",
            "display_name": "RealESRGAN x4plus Anime 6B",
            "presets": ["1080p", "1440p", "4k"],
            "media_types": ["image", "video"],
            "default": True,
        }
        entry = {
            "model_id": "ximso/RealESRGAN_x4plus_anime_6B",
            "display_name": "RealESRGAN x4plus Anime 6B",
            "raw": raw_model,
            "enabled": True,
        }
        loc_rows = [
            {
                "provider_id": "studio-hub-m2",
                "reachable": True,
                "capacity": {
                    "available_physical_machine_slots": 1,
                    "eligible_physical_machine_slots_total": 1,
                    "by_operation": {
                        "image.upscale": {
                            "available_physical_machine_slots": 1,
                            "eligible_physical_machine_slots_total": 1,
                        }
                    },
                },
            },
            {
                "provider_id": "studio-hub-m4",
                "reachable": True,
                "capacity": {
                    "available_physical_machine_slots": 2,
                    "eligible_physical_machine_slots_total": 2,
                    "by_operation": {
                        "image.upscale": {
                            "available_physical_machine_slots": 2,
                            "eligible_physical_machine_slots_total": 2,
                        }
                    },
                },
            },
        ]
        with patch("gateway.fleet.snapshot", lambda **_: {"locations": loc_rows}), \
             patch.object(api.registry.models, "enabled_models", return_value=[(defn, entry)]):
            self.assertEqual(concurrency.fleet_capacity("upscale"), 3)
            self.assertEqual(concurrency.lane_budget("upscale").limit, 3)

            row = catalog._upscale_row("ximso/RealESRGAN_x4plus_anime_6B", defn, entry)
            self.assertEqual(row["kind"], "upscale")
            self.assertEqual(row["capabilities"], ["image-upscale", "video-upscale"])
            self.assertEqual(row["presets"], ["1080p", "1440p", "4k"])
            self.assertTrue(row["default"])

            # Public /v1/upscale/models lists it cleanly
            with patch.object(api.catalog, "envelope", return_value={
                "object": "list",
                "data": [{
                    "id": "studio-hub::ximso/RealESRGAN_x4plus_anime_6B",
                    "object": "model",
                    "kind": "upscale",
                    "modality": "image",
                    "operation": "image.upscale",
                    "provider_submit_concurrency": 3,
                }],
                "freshness": {"stale": False},
            }):
                r = self.client.get("/v1/upscale/models", headers=self.headers)
                self.assertEqual(r.status_code, 200, r.text)
                self.assertEqual(r.json()["data"][0]["operation"], "image.upscale")

    def test_post_upscale_multipart_and_json_and_adapter_execution(self) -> None:
        defn = ProviderDefinition(
            id="studio-hub-local",
            kind="studio_hub",
            display_name="Local Hub",
            category="local",
            discovery="hub",
            base_url="http://127.0.0.1:47873",
            modalities=("upscale",),
        )
        model_info = {
            "model_id": "ximso/RealESRGAN_x4plus_anime_6B",
            "display_name": "RealESRGAN x4plus Anime 6B",
            "raw": {"default": True, "presets": ["1080p", "1440p", "4k"]},
        }
        src_png = _png_bytes(16, 12)
        out_png = _png_bytes(64, 48)

        with patch.object(api.registry.models, "enabled_models", return_value=[(defn, model_info)]), \
             patch.object(api.catalog, "resolve", return_value=(defn, model_info)), \
             patch.object(api.fleet, "required_capability", return_value=None):
            # 1) Multipart file upload + preset=1080p + fp16=true
            r1 = self.client.post(
                "/v1/upscale",
                headers=self.headers,
                data={"preset": "1080p", "fp16": "true", "output_format": "png"},
                files={"file": ("frame.png", src_png, "image/png")},
            )
            self.assertEqual(r1.status_code, 202, r1.text)
            job1 = r1.json()
            stored1 = api.store.get(job1["id"])
            self.assertEqual(stored1["modality"], "upscale")
            self.assertEqual(job1["model_id"], "studio-hub::ximso/RealESRGAN_x4plus_anime_6B")
            params1 = json.loads(stored1["params"]) if isinstance(stored1["params"], str) else stored1["params"]
            self.assertTrue(Path(params1["_upscale_input_path"]).is_file())
            self.assertEqual(params1["preset"], "1080p")

            # Verify StudioHubBackend sends multipart bytes to /studio/upscale/v1/upscale
            captured = {}

            def fake_post(url, *, data=None, files=None, headers=None, timeout=None, **kw):
                captured["url"] = url
                captured["data"] = data
                captured["files"] = files

                class Resp:
                    status_code = 200
                    content = out_png
                    headers = {
                        "content-type": "image/png",
                        "x-upscale-meta": json.dumps({"width": 64, "height": 48}),
                    }
                    text = ""

                return Resp()

            with patch("gateway.adapters.studio_hub.httpx.post", side_effect=fake_post):
                res = StudioHubBackend().generate(BackendRequest(
                    provider_id=defn.id,
                    model_id="ximso/RealESRGAN_x4plus_anime_6B",
                    modality="upscale",
                    params=params1,
                    values={},
                    base_url=defn.base_url,
                ))
            self.assertEqual(captured["url"], "http://127.0.0.1:47873/studio/upscale/v1/upscale")
            self.assertEqual(captured["data"]["preset"], "1080p")
            self.assertEqual(res.content, out_png)
            self.assertEqual(res.media_type, "image/png")
            self.assertEqual(res.payload["width"], 64)

            # Settle job and download via GET /v1/upscale/{id}/file
            out_file = api.ARTIFACT_DIR / f"{job1['id']}.png"
            out_file.parent.mkdir(parents=True, exist_ok=True)
            out_file.write_bytes(out_png)
            api.store.succeed(
                job1["id"],
                asset_path=str(out_file),
                media_type="image/png",
                artifacts=[{"asset_id": "0", "path": str(out_file), "media_type": "image/png", "bytes": len(out_png)}],
                result={"text": None, "payload": {"width": 64, "height": 48}},
            )
            dl = self.client.get(f"/v1/upscale/{job1['id']}/file", headers=self.headers)
            self.assertEqual(dl.status_code, 200)
            self.assertEqual(dl.headers["content-type"], "image/png")
            self.assertEqual(dl.content, out_png)

            # 2) JSON video_base64 submission
            r2 = self.client.post(
                "/v1/upscale",
                headers=self.headers,
                json={
                    "model": "RealESRGAN_x4plus_anime_6B",
                    "video_base64": base64.b64encode(b"\x00\x00\x00\x18ftypmp42").decode("ascii"),
                    "preset": "4k",
                },
            )
            self.assertEqual(r2.status_code, 202, r2.text)


if __name__ == "__main__":
    unittest.main()
