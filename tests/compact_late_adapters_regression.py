"""Exercise the two normal callback output and acknowledgement paths."""

from contextlib import contextmanager, ExitStack, redirect_stdout
from io import StringIO
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from epitype import compact_cadence

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "adapters" / "claude"))
from _hook_common import append_context
import pretooluse_gate
import recall_hook


class CompactLateAdaptersTest(unittest.TestCase):
    def invoke(self, adapter, hook_name, normal, *, flush_failure=False, late_failure=False):
        event = {"hook_event_name": hook_name, "tool_name": "Read", "prompt": "Continue"}
        config = object()
        steps = []

        def handle(*args, cadence_configs):
            cadence_configs.append(config)
            return normal

        @contextmanager
        def claim():
            steps.append("locked")
            try:
                yield
            finally:
                steps.append("released")

        def late_output(actual_event, actual_hook, value, actual_config, locks):
            self.assertEqual(actual_event, event)
            self.assertEqual(actual_hook, hook_name)
            self.assertIs(value, normal)
            self.assertIs(actual_config, config)
            if late_failure:
                raise OSError("no cadence state")
            locks.enter_context(claim())
            return append_context(value, hook_name, "CORE reminder"), ("receipt",)

        class Stdout(StringIO):
            def flush(self):
                steps.append("flush")
                if flush_failure:
                    raise OSError("stdout closed")

        stdout = Stdout()
        with ExitStack() as patches:
            patches.enter_context(redirect_stdout(stdout))
            patches.enter_context(patch.object(sys, "argv", ["adapter"]))
            patches.enter_context(patch.object(adapter, "read_event", return_value=event))
            patches.enter_context(patch.object(adapter, "_handle", side_effect=handle))
            patches.enter_context(patch.object(adapter, "expired", return_value=False))
            if adapter is pretooluse_gate:
                patches.enter_context(patch.object(adapter, "_best_effort_record"))
                config_path = patches.enter_context(patch.object(adapter, "config_path"))
                config_path.return_value.exists.return_value = False
            late = patches.enter_context(patch.object(
                compact_cadence, "late_output", side_effect=late_output, create=True))
            patches.enter_context(patch.object(
                compact_cadence, "emitted", side_effect=lambda receipt: steps.append(receipt)))
            self.assertEqual(adapter.main(), 0)
        return stdout.getvalue(), steps, late.call_count

    def test_each_normal_callback_can_emit_a_standalone_notice(self):
        for adapter, name in ((recall_hook, "UserPromptSubmit"), (pretooluse_gate, "PreToolUse")):
            with self.subTest(hook=name):
                output, steps, called = self.invoke(adapter, name, None)
                self.assertIn("CORE reminder", output)
                self.assertIn(name, output)
                self.assertEqual(steps, ["locked", "flush", "receipt", "released"])
                self.assertEqual(called, 1)

    def test_flush_failure_does_not_acknowledge(self):
        for adapter, name in ((recall_hook, "UserPromptSubmit"), (pretooluse_gate, "PreToolUse")):
            with self.subTest(hook=name):
                _, steps, _ = self.invoke(adapter, name, None, flush_failure=True)
                self.assertEqual(steps, ["locked", "flush", "released"])

    def test_deny_bypasses_late_delivery(self):
        deny = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny"}}
        output, steps, called = self.invoke(pretooluse_gate, "PreToolUse", deny)
        self.assertIn('"permissionDecision":"deny"', output)
        self.assertEqual(steps, ["flush"])
        self.assertEqual(called, 0)

    def test_late_failure_keeps_ordinary_output(self):
        normal = append_context(None, "UserPromptSubmit", "ordinary context")
        output, steps, called = self.invoke(
            recall_hook, "UserPromptSubmit", normal, late_failure=True)
        self.assertIn("ordinary context", output)
        self.assertEqual(steps, ["flush"])
        self.assertEqual(called, 1)


if __name__ == "__main__":
    unittest.main(argv=[arg for arg in sys.argv if arg != "--selftest"])
