#!/usr/bin/env python3
"""Voice descriptions, sorting, and filtering across Gateway admin & /v1/voices."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tests._isolation import sandbox_env  # noqa: E402

_TMP = sandbox_env("gateway-voice-metadata-")

from fastapi.testclient import TestClient  # noqa: E402

from gateway import api, voice_import  # noqa: E402
from gateway import voices as voice_mod  # noqa: E402
from gateway.providers import registry as provider_registry  # noqa: E402

CATALOG = Path(os.environ["GATEWAY_VOICES_OUT"])


class VoiceLibraryMetadataSortFilterTests(unittest.TestCase):
    def setUp(self) -> None:
        CATALOG.parent.mkdir(parents=True, exist_ok=True)
        clip = CATALOG.parent / "clip.wav"
        clip.write_bytes(b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 32)
        CATALOG.write_text(
            json.dumps({
                "voices": [
                    {
                        "id": "voice-b",
                        "display_name": "Bravo",
                        "language": "km",
                        "gender": "f",
                        "description": "Warm Khmer narrator",
                        "tags": ["Narration", "Khmer"],
                        "reference_path": str(clip),
                        "duration_seconds": 12.0,
                        "imported_at": 100.0,
                        "audio_sha256": "b" * 64,
                        "permission_acknowledged": True,
                        "license": "self-owned",
                    },
                    {
                        "id": "voice-a",
                        "display_name": "Alpha",
                        "language": "en",
                        "gender": "m",
                        "tags": ["Fast"],
                        "reference_path": str(clip),
                        "duration_seconds": 4.0,
                        "imported_at": 300.0,
                        "audio_sha256": "a" * 64,
                        "permission_acknowledged": False,
                    },
                    {
                        "id": "voice-c",
                        "display_name": "Charlie",
                        "language": "",
                        "reference_path": str(clip),
                        "duration_seconds": 8.0,
                        "imported_at": 200.0,
                        "audio_sha256": "c" * 64,
                        "permission_acknowledged": False,
                    },
                ]
            }),
            encoding="utf-8",
        )
        state = voice_mod.voice_registry()
        state._data["tags"] = {}
        state._data["descriptions"] = {}
        state._data["enabled"] = {"studio-hub-local": {"voice-c": False}}
        state._data["discovered"] = {
            "elevenlabs-direct": {
                "voices": [
                    {
                        "id": "elevenlabs-direct::prov-1",
                        "provider_id": "elevenlabs-direct",
                        "provider_voice_id": "prov-1",
                        "display_name": "Delta Cloud",
                        "source": "account",
                        "language": "en",
                        "gender": "female",
                        "description": "Original cloud bio",
                    }
                ]
            }
        }
        self.env = patch.dict(
            os.environ,
            {"GATEWAY_API_KEY": "voice-meta-test-key", "GATEWAY_HOST": "127.0.0.1"},
        )
        self.env.start()
        self.addCleanup(self.env.stop)
        self.client = TestClient(
            api.app,
            client=("127.0.0.1", 41002),
            headers={"Authorization": "Bearer voice-meta-test-key"},
        )

    def tearDown(self) -> None:
        self.client.close()

    def test_local_description_persists_in_catalog_metadata_reference_v1_and_share(self) -> None:
        res = self.client.post(
            "/admin/api/voices/settings",
            json={"voice_id": "studio-hub-local::voice-a", "description": "  Crisp   studio host  "},
        )
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(res.json()["description"], "Crisp studio host")

        entry = next(v for v in voice_import.voices() if v["id"] == "voice-a")
        self.assertEqual(entry["description"], "Crisp studio host")
        metadata = json.loads((voice_import.voice_dir("voice-a") / "metadata.json").read_text(encoding="utf-8"))
        self.assertEqual(metadata["description"], "Crisp studio host")
        self.assertEqual(voice_import.push_fields(entry)["notes"], "Crisp studio host")

        ref = self.client.get("/admin/api/voices/studio-hub-local::voice-a/reference")
        self.assertEqual(ref.status_code, 200, ref.text)
        self.assertEqual(ref.json()["description"], "Crisp studio host")
        self.assertEqual(ref.json()["gender"], "m")

        v1_rows = self.client.get("/v1/voices").json()["voices"]
        row_a = next(r for r in v1_rows if r["id"] == "studio-hub-local::voice-a")
        self.assertEqual(row_a["description"], "Crisp studio host")

        cleared = self.client.post(
            "/admin/api/voices/settings",
            json={"voice_id": "studio-hub-local::voice-a", "description": "   "},
        )
        self.assertEqual(cleared.status_code, 200)
        self.assertEqual(cleared.json()["description"], "")
        entry_after = next(v for v in voice_import.voices() if v["id"] == "voice-a")
        self.assertNotIn("description", entry_after)

    def test_description_validation_refuses_bad_types_control_chars_and_overlong(self) -> None:
        for bad in (123, "bad\x00char", "x" * 501):
            res = self.client.post(
                "/admin/api/voices/settings",
                json={"voice_id": "studio-hub-local::voice-a", "description": bad},
            )
            self.assertEqual(res.status_code, 422, res.text)

    def test_provider_voice_description_override_and_clear(self) -> None:
        voice_id = "elevenlabs-direct::prov-1"
        with patch.object(provider_registry.credentials, "is_configured", lambda pid: pid == "elevenlabs-direct"):
            ok = self.client.post(
                "/admin/api/voices/settings",
                json={"voice_id": voice_id, "description": "Custom studio pitch"},
            )
            self.assertEqual(ok.status_code, 200, ok.text)
            self.assertEqual(ok.json()["description"], "Custom studio pitch")

            reloaded = voice_mod.VoiceRegistry(voice_mod.voice_registry().path)
            self.assertEqual(
                reloaded._description_for("elevenlabs-direct", "prov-1", "Original cloud bio"),
                "Custom studio pitch",
            )

            # Provider voices still refuse local-only fields.
            refused = self.client.post(
                "/admin/api/voices/settings",
                json={"voice_id": voice_id, "language": "km", "description": "nope"},
            )
            self.assertEqual(refused.status_code, 422)

            cleared = self.client.post(
                "/admin/api/voices/settings",
                json={"voice_id": voice_id, "description": ""},
            )
            self.assertEqual(cleared.status_code, 200)
            self.assertEqual(cleared.json()["description"], "Original cloud bio")

    def test_admin_voices_filtering_and_v1_search_include_tags_and_metadata(self) -> None:
        with patch.object(provider_registry.credentials, "is_configured", lambda pid: pid == "elevenlabs-direct"):
            payload = self.client.get("/admin/api/voices").json()
            self.assertEqual(payload["description_max_length"], 500)
            self.assertEqual(payload["languages"], ["en", "km"])

            self.assertEqual(
                [r["id"] for r in self.client.get("/admin/api/voices", params={"tag": "narration"}).json()["voices"]],
                ["studio-hub-local::voice-b"],
            )
            self.assertEqual(
                [r["id"] for r in self.client.get("/admin/api/voices", params={"language": "km"}).json()["voices"]],
                ["studio-hub-local::voice-b"],
            )
            self.assertEqual(
                [r["id"] for r in self.client.get("/admin/api/voices", params={"language": "unset"}).json()["voices"]],
                ["studio-hub-local::voice-c"],
            )
            self.assertEqual(
                [r["id"] for r in self.client.get("/admin/api/voices", params={"gender": "m"}).json()["voices"]],
                ["studio-hub-local::voice-a"],
            )
            self.assertEqual(
                [r["id"] for r in self.client.get("/admin/api/voices", params={"shared": "shared"}).json()["voices"]],
                ["studio-hub-local::voice-b"],
            )
            self.assertEqual(
                {r["id"] for r in self.client.get("/admin/api/voices", params={"shared": "private"}).json()["voices"]},
                {"studio-hub-local::voice-a", "studio-hub-local::voice-c"},
            )
            self.assertEqual(
                [r["id"] for r in self.client.get("/admin/api/voices", params={"enabled": "false"}).json()["voices"]],
                ["elevenlabs-direct::prov-1", "studio-hub-local::voice-c"],
            )
            self.assertEqual(
                [r["id"] for r in self.client.get("/admin/api/voices", params={"q": "narration"}).json()["voices"]],
                ["studio-hub-local::voice-b"],
            )

            # /v1/voices?search= matches tags on enabled voices too.
            v1_tag_hit = self.client.get("/v1/voices", params={"search": "fast"}).json()["voices"]
            self.assertEqual([r["id"] for r in v1_tag_hit], ["studio-hub-local::voice-a"])

    def test_admin_voices_sorting_orders(self) -> None:
        self.assertEqual(
            [r["display_name"] for r in self.client.get("/admin/api/voices", params={"sort": "name", "order": "asc"}).json()["voices"]],
            ["Alpha", "Bravo", "Charlie"],
        )
        self.assertEqual(
            [r["display_name"] for r in self.client.get("/admin/api/voices", params={"sort": "name", "order": "desc"}).json()["voices"]],
            ["Charlie", "Bravo", "Alpha"],
        )
        self.assertEqual(
            [r["display_name"] for r in self.client.get("/admin/api/voices", params={"sort": "imported_at", "order": "desc"}).json()["voices"]],
            ["Alpha", "Charlie", "Bravo"],
        )
        self.assertEqual(
            [r["display_name"] for r in self.client.get("/admin/api/voices", params={"sort": "duration", "order": "desc"}).json()["voices"]],
            ["Bravo", "Charlie", "Alpha"],
        )
        self.assertEqual(
            [r["display_name"] for r in self.client.get("/admin/api/voices", params={"sort": "language", "order": "asc"}).json()["voices"]],
            ["Alpha", "Bravo", "Charlie"],
        )
        self.assertEqual(
            [r["display_name"] for r in self.client.get("/admin/api/voices", params={"sort": "enabled", "order": "desc"}).json()["voices"]],
            ["Alpha", "Bravo", "Charlie"],
        )


if __name__ == "__main__":
    unittest.main()
