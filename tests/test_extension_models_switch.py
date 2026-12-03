"""Switching a browser-extension provider on serves its curated models with it.

Row 20261203-4: with the provider switches on, `/v1/models` answered `models: []` because a
curated model with no explicit decision fell back to `auto_enable_discovered`, which is False for
every extension provider. The provider switch is the switch for a catalogue that is the
extension's own; an explicit per-model decision still wins either way.
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from tests._isolation import sandbox_env

sandbox_env("gateway-extension-models-")

from gateway.providers.credentials import CredentialStore  # noqa: E402
from gateway.providers.models import ModelInventory  # noqa: E402


class ExtensionCatalogueSwitch(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gw-extswitch-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        self.inventory = ModelInventory(
            CredentialStore(path=self.tmp / "credentials.json"),
            path=self.tmp / "models-cache.json",
        )

    def served(self, provider_id, modality):
        """The ids the catalogue itself would publish for this provider."""
        return [m["model_id"] for d, m in self.inventory.enabled_models(modality)
                if d.id == provider_id]

    def test_the_provider_switch_serves_the_curated_catalogue(self):
        for provider_id, modality in (("story-studio-image", "image"),
                                      ("story-studio-video", "video")):
            with self.subTest(provider=provider_id):
                self.assertEqual(self.served(provider_id, modality), [],
                                 "off: nothing is served before the switch")
                self.inventory.credentials.set_enabled(provider_id, True)
                self.assertTrue(self.served(provider_id, modality),
                                "on: the curated models are served")
                self.inventory.credentials.set_enabled(provider_id, False)

    def test_an_explicit_model_decision_still_wins(self):
        provider_id = "story-studio-image"
        self.inventory.credentials.set_enabled(provider_id, True)
        first = self.served(provider_id, "image")[0]
        self.inventory.set_model_enabled(provider_id, first, False)
        self.assertNotIn(first, self.served(provider_id, "image"),
                         "a model switched off by hand stays off")
        self.inventory.set_model_enabled(provider_id, first, True)
        self.assertIn(first, self.served(provider_id, "image"))


if __name__ == "__main__":
    unittest.main()
