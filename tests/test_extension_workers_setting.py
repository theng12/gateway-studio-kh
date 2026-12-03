"""The browser-workers switch is a setting in the app, not a hand edit in `.env`.

Owner, 2026-12-03 (relayed by Main Orchestrator): "the whole process must show hint in all apps."
Pairing the first Chrome worker began with an hour lost to a switch that had no control anywhere.
Off stays the default (a feature nobody asked to expose stays off), and the gateway reads the line
live, so the control takes effect at once — no restart step for a person to forget.
"""

import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MAIN = (ROOT / "menubar" / "main.swift").read_text()
SETTINGS = (ROOT / "menubar" / "SettingsSection.swift").read_text()
CONSOLE = (ROOT / "gateway" / "admin_ui.html").read_text()


class EnvSwitch(unittest.TestCase):
    def test_the_switch_is_the_line_the_gateway_reads(self):
        self.assertIn('static let extensionWorkersSwitch = "GATEWAY_EXTENSION_WORKERS"', MAIN)
        self.assertIn('writeEnv([extensionWorkersSwitch: on ? "1" : "0"])', MAIN)

    def test_the_same_spellings_the_gateway_accepts_are_on(self):
        """`gateway/extension_workers.py` turns on for 1/true/yes/on; the app must not disagree."""
        self.assertIn('["1", "true", "yes", "on"].contains(', MAIN)


class SettingsControl(unittest.TestCase):
    def test_settings_has_the_control_and_says_where_it_lives(self):
        self.assertIn('section("Browser workers"', SETTINGS)
        self.assertIn('checkboxWithTitle: "Allow browser workers (Chrome extension)"', SETTINGS)
        self.assertIn("@objc private func toggleExtensionWorkers", SETTINGS)
        self.assertIn("EnvFile.setExtensionWorkersEnabled(wanted)", SETTINGS)
        self.assertIn("takes effect at once", SETTINGS, "the no-restart fact is what a person needs")

    def test_an_environment_value_is_shown_not_overwritten(self):
        """The gateway reads the process environment first; a write here would look like it worked."""
        self.assertIn("ProcessInfo.processInfo.environment[EnvFile.extensionWorkersSwitch]", SETTINGS)
        self.assertIn("change it where that environment sets it", SETTINGS)

    def test_the_box_shows_the_file_each_time_the_page_opens(self):
        self.assertIn("loadExtensionWorkersSetting()", SETTINGS)


class ConsoleHints(unittest.TestCase):
    def test_the_off_state_names_the_switch_and_the_place(self):
        self.assertIn("(the GATEWAY_EXTENSION_WORKERS switch)", CONSOLE)
        self.assertIn("Settings → Browser workers", CONSOLE)

    def test_pairing_hints_say_once_the_address_and_what_working_looks_like(self):
        self.assertIn('id="ew-base"', CONSOLE)
        self.assertIn("paste the token and this address", CONSOLE)
        self.assertIn("the extension fills it in by itself on its first", CONSOLE)
        self.assertIn("Pair shows a token <b>once</b>", CONSOLE)
        self.assertIn("reads <b>online</b> with the", CONSOLE)
        self.assertIn("time it last checked in", CONSOLE)

    def test_test_connection_distinguishes_the_five_answers(self):
        """Connected, token refused, unknown id, unreachable and switched off must not collapse."""
        self.assertIn("async function ewTest(", CONSOLE)
        self.assertIn("and is claiming work now", CONSOLE)
        self.assertIn("Token refused", CONSOLE)
        self.assertIn("Unknown worker id", CONSOLE)
        self.assertIn("Gateway unreachable", CONSOLE)
        self.assertIn("Settings → Browser workers", CONSOLE)   # the off answer
        self.assertIn("paired but silent", CONSOLE)
        self.assertIn("never contacted this Gateway", CONSOLE)
        self.assertIn("data-ew-test", CONSOLE, "the card carries the action")

    def test_a_stranded_token_is_its_own_state_with_the_way_out_visible(self):
        """Owner, 2026-12-03: readable again any time; a stale row must not read as broken."""
        self.assertIn("needs the token", CONSOLE)
        self.assertIn("Paired, but the extension has not used this token yet", CONSOLE)
        self.assertIn("Unpaired — its token no longer works. Pair it again, or Remove takes it off this list.", CONSOLE)
        self.assertIn(">New token<", CONSOLE)
        self.assertIn("private worker-token file", CONSOLE)
        self.assertIn("Show or Copy it again", CONSOLE)
        self.assertIn("The old token stops working now, and the extension must be updated", CONSOLE)
        self.assertIn("if (!ok) return;", CONSOLE, "declining the confirm posts nothing")

    def test_remove_says_what_is_deleted_and_what_stays(self):
        self.assertIn("async function ewRemove(", CONSOLE)
        self.assertIn("/remove`", CONSOLE)
        self.assertIn("Its unpaired token record is deleted; jobs it finished stay in Jobs", CONSOLE)

    def test_test_connection_is_a_read(self):
        """It must never claim a job or spend credits: the only call it makes is the status GET."""
        block = CONSOLE[CONSOLE.index("async function ewTest("):]
        block = block[:block.index("\n}\n")]
        self.assertIn("api('/extension-workers')", block)
        self.assertNotIn("POST", block)
        self.assertNotIn("method:", block)


if __name__ == "__main__":
    unittest.main()
