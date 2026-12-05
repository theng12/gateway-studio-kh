#!/usr/bin/env python3
"""The image-reference capability gate must only allow kinds that actually send staged bytes.

`IMAGE_REFERENCE_CAPABLE_KINDS` is shared by the publication gate (`can_publish` / `withhold_reason`)
so a reference-only model is only offered when its kind's image adapter can put the staged reference
bytes on the wire. `kie` was falsely included in that set, although the Kie image adapter never reads
or forwards `_reference_paths` — while Studio Hub's adapter does. This test pins the gate so Kie's
reference-only rows stay withheld, Kie's plain text-to-image rows keep publishing, and Studio Hub's
reference rows remain available.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _isolation import sandbox_env  # noqa: E402

_SANDBOX = sandbox_env("gateway-image-ref-cap-gate-")

from gateway.catalog import catalog  # noqa: E402
from gateway.providers.credentials import CredentialStore  # noqa: E402
from gateway.providers.definitions import (  # noqa: E402
    PROVIDERS_BY_ID, image_reference_limits, image_reference_state,
)
from gateway.adapters import BackendRequest  # noqa: E402
from gateway.adapters.chrome_extension import _image_payload  # noqa: E402
from gateway import api  # noqa: E402
from gateway.providers.models import ModelInventory  # noqa: E402


class ImageReferenceCapabilityGateTests(unittest.TestCase):
    """Kie must not be falsely included in `IMAGE_REFERENCE_CAPABLE_KINDS`."""

    def setUp(self) -> None:
        self.inventory = ModelInventory(
            CredentialStore(path=Path(_SANDBOX.name) / "credentials.json")
        )

    def test_kie_reference_only_row_is_withheld(self) -> None:
        definition = PROVIDERS_BY_ID["kie-ai-images"]
        model = {"model_id": "kie/edit-model", "modality": "image",
                 "raw": {"category": "image-to-image", "capabilities": ["img2img"]}}
        reason = self.inventory.withhold_reason(definition, model)
        self.assertIsNotNone(reason, "reference-only Kie model should be withheld")
        self.assertIn("reference image", reason)

    def test_kie_normal_text_image_stays_published(self) -> None:
        definition = PROVIDERS_BY_ID["kie-ai-images"]
        model = {"model_id": "kie/text-model", "modality": "image",
                 "raw": {"category": "text-to-image", "capabilities": ["txt2img"]}}
        self.assertTrue(self.inventory.can_publish(definition, model))

    def test_hub_reference_support_never_comes_from_a_model_name(self) -> None:
        self.assertIsNone(image_reference_state("studio_hub", "maker/klein-edit-img2img", {}))
        self.assertFalse(image_reference_state("studio_hub", "maker/edit", {"capabilities": ["txt2img"]}))
        self.assertTrue(image_reference_state("studio_hub", "maker/plain", {"capabilities": ["reference-to-image"]}))

    def test_studio_hub_reference_row_remains_published(self) -> None:
        definition = PROVIDERS_BY_ID["studio-hub-local"]
        model = {"model_id": "studio-hub/image-ref-model", "modality": "image",
                 "raw": {"capabilities": ["txt2img", "edit"], "lane_contract": {
                     "references": {"min": 1, "max": 4}}}}
        self.assertTrue(self.inventory.can_publish(definition, model))

    def test_chrome_extension_flow_image_reference_capabilities_and_validation(self) -> None:
        definition = PROVIDERS_BY_ID["story-studio-image"]
        model = {"model_id": "BELUGA", "display_name": "Nano Banana 2.1", "modality": "image",
                 "raw": {"aspect_ratios": ["16:9", "9:16"], "max_reference_images": 16}}
        self.assertTrue(self.inventory.can_publish(definition, model))
        self.assertTrue(image_reference_state("chrome_extension", "BELUGA", model["raw"]))
        self.assertEqual(image_reference_limits(model["raw"]), {"min": 1, "max": 16, "max_dimension": None})

        row = catalog._story_row("image", definition, model)
        self.assertIs(row["supports_reference_images"], True)
        self.assertEqual(row["min_reference_images"], 1)
        self.assertEqual(row["max_reference_images"], 16)
        self.assertEqual(row["operations"], ["text-to-image", "image-to-image"])

        api._refuse_references_this_lane_cannot_take(
            definition, model, {"_reference_digests": [f"r{i}" for i in range(16)]}
        )
        with self.assertRaises(api.GatewayError) as over:
            api._refuse_references_this_lane_cannot_take(
                definition, model, {"_reference_digests": [f"r{i}" for i in range(17)]}
            )
        self.assertEqual((over.exception.status, over.exception.code), (400, "INVALID_PARAMS"))

        png_header = b"\x89PNG\r\n\x1a\n"
        refs = [
            {"mediaType": "image/png", "dataBase64": __import__("base64").b64encode(png_header + b"1").decode("ascii")},
            {"mediaType": "image/png", "dataBase64": __import__("base64").b64encode(png_header + b"2").decode("ascii")},
        ]
        job = _image_payload(
            BackendRequest(
                provider_id="story-studio-image", model_id="BELUGA", modality="image",
                params={"prompt": "hero wet and muddy", "aspect_ratio": "9:16"},
                values={}, base_url="", checkpoint=lambda _ref: None,
            ),
            refs,
        )
        self.assertEqual(job["aspectRatio"], "9:16")
        self.assertEqual(job["referenceImages"], refs)


if __name__ == "__main__":
    unittest.main(verbosity=2)
