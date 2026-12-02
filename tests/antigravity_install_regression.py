"""Exercise the native Antigravity plugin lifecycle without touching a real host."""

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from epitype import antigravity as adapter


class AntigravityInstallTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, HOME=str(self.home), USERPROFILE=str(self.home)))
        self.root, self.receipt = adapter._locations()

    def test_native_files_install_update_and_remove_without_changing_other_files(self):
        self.assertFalse(adapter._status()["installed"])
        adapter._manage(True)
        adapter._manage(True)
        self.assertTrue(adapter._status()["current_runtime"])
        hooks = json.loads((self.root / "hooks.json").read_text("utf8"))["epitype"]
        self.assertEqual(set(hooks), {"SessionStart"})
        self.assertIn("hook", hooks["SessionStart"][0]["command"])
        extra = self.root / "local.txt"
        extra.write_text("user content", encoding="utf8")
        adapter._manage(False)
        self.assertFalse(adapter._status()["installed"])
        self.assertEqual(extra.read_text(encoding="utf8"), "user content")
        adapter._manage(True)
        self.assertTrue(adapter._status()["installed"])

    def test_preserve_edited_or_unmanaged_files(self):
        adapter._manage(True)
        path = self.root / "rules/AGENTS.md"
        path.write_text("local changes", encoding="utf8")
        for install in (True, False):
            with self.assertRaises(ValueError):
                adapter._manage(install)
        self.assertEqual(path.read_text(encoding="utf8"), "local changes")

    def test_identical_files_survive_a_missing_receipt(self):
        adapter._manage(True)
        self.receipt.unlink()
        adapter._manage(True)
        self.assertTrue(adapter._status()["installed"])

    def test_failed_install_can_be_retried(self):
        writer = adapter.atomic_write
        def fail_manifest(path, content):
            if path.name == "plugin.json":
                raise OSError("incomplete install")
            writer(path, content)
        with patch.object(adapter, "atomic_write", side_effect=fail_manifest):
            with self.assertRaises(OSError):
                adapter._manage(True)
        self.assertFalse(self.receipt.exists())
        self.assertFalse((self.root / "hooks.json").exists())
        adapter._manage(True)
        self.assertTrue(adapter._status()["installed"])

    def test_only_native_session_start_injects_system_context(self):
        one = self.home / "first"
        two = self.home / "second"
        source = {"workspacePaths": [str(one), str(two)], "cwd": str(two / "src")}
        with patch("epitype.antigravity_context.startup", return_value="verified rules") as startup:
            self.assertEqual(adapter.hook_output({**source, "hookEventName": "PreInvocation"}), {})
            startup.assert_not_called()
            value = adapter.hook_output({**source, "hookEventName": "SessionStart"})
            startup.assert_called_once_with([str(two)], core="")
        context = value["injectSteps"][0]["systemMessage"]
        self.assertEqual(context["systemMessage"], "verified rules")
        self.assertEqual(adapter._workspaces({**source, "cwd": str(self.home)}), [])

    def test_native_core_and_event_do_not_repeat_matching_text(self):
        event = {"hookEventName": "SessionStart", "workspacePaths": []}
        adapter._manage(True, "first approved text")
        with patch("epitype.antigravity_context.shared_core_text", return_value="first approved text"):
            self.assertEqual(adapter.hook_output(event), {})
        with patch("epitype.antigravity_context.shared_core_text", return_value="current text"):
            self.assertIn("current text", adapter.hook_output(event)["injectSteps"][0]["systemMessage"]["systemMessage"])
            self.assertTrue(adapter.refresh_if_installed())
            self.assertEqual(adapter.hook_output(event), {})
        self.assertTrue(adapter._status()["installed"])


if __name__ == "__main__":
    unittest.main(argv=[arg for arg in sys.argv if arg != "--selftest"])
