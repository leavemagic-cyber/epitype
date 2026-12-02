"""Focused regression tests for native completed-compaction recognition."""

import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from epitype.compact_boundary import recent_boundary


def encoded(record):
    return json.dumps(record, separators=(",", ":")).encode() + b"\n"


def codex_boundary(window, number):
    return {"timestamp": "2000-01-01T00:00:00.000Z", "ordinal": number, "type": "compacted",
            "payload": {"replacement_history": [], "window_number": number,
                        "first_window_id": "aaa-111", "previous_window_id": None,
                        "window_id": window, "compaction_response_id": "resp_test",
                        "resume_metadata": {"turn_attribution": {"turn_id": "term"}}}}


def claude_boundary(boundary, *, child=False):
    return {"type": "system", "subtype": "compact_boundary", "isSidechain": child,
            "sessionId": "session", "uuid": boundary}


class CompactBoundaryTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "transcript.jsonl"

    def test_claude_only_returns_completed_main_thread_event_after_watermark(self):
        prior = encoded(claude_boundary("prior"))
        child = encoded(claude_boundary("child", child=True))
        summary = encoded({"type": "user", "isCompactSummary": True, "uuid": "summary"})
        current = encoded(claude_boundary("current"))
        self.path.write_bytes(prior + child + summary + current[:-1])
        self.assertIsNone(recent_boundary(self.path, "claude", since=len(prior)))
        self.path.write_bytes(prior + child + summary + current)
        self.assertEqual(recent_boundary(self.path, "claude", since=len(prior)), ("current", None))

    def test_codex_uses_native_metadata_and_ignores_tool_output_copies(self):
        current = codex_boundary("a-12", 12)
        current["payload"]["replacement_history"] = ["x" * (1024 * 1024)]
        copy = encoded({"type": "response_item", "payload": current})
        self.path.write_bytes(encoded(current) + copy)
        self.assertEqual(recent_boundary(self.path, "codex", since=0), ("a-12", 12))
        self.assertIsNone(recent_boundary(self.path, "codex", since=len(encoded(current))))

    def test_out_of_window_row_cannot_be_recovered_from_embedded_json(self):
        current = encoded(codex_boundary("a-2", 2))
        giant = encoded({"type": "response_item", "payload": "x" * 500})[:-1]
        self.path.write_bytes(giant + current)
        with patch("epitype.compact_boundary._TAIL_BYTES", len(current) + 8):
            self.assertIsNone(recent_boundary(self.path, "codex", since=0))

    def test_long_native_event_survives_delayed_callback_and_later_boundary(self):
        before = encoded({"type": "event_msg"})
        first = codex_boundary("a-1", 1)
        first["payload"]["replacement_history"] = ["x" * (5 * 1024 * 1024)]
        later_work = encoded({"type": "response_item", "payload": "x" * (5 * 1024 * 1024)})
        second = encoded(codex_boundary("a-2", 2))
        self.path.write_bytes(before + encoded(first) + later_work + second)
        self.assertEqual(recent_boundary(self.path, "codex", since=len(before)), ("a-1", 1))

    def test_long_truncated_event_or_metadata_inside_history_is_not_a_completion(self):
        record = codex_boundary("a-12", 12)
        record["payload"]["replacement_history"] = ["x" * (128 * 1024)]
        self.path.write_bytes(encoded(record)[:-1])
        self.assertIsNone(recent_boundary(self.path, "codex", since=0))
        fields = record["payload"]
        history = {"padding": "x" * (128 * 1024), **{k: v for k, v in fields.items()
                                                      if k != "replacement_history"}}
        record["payload"] = {"replacement_history": [history]}
        self.path.write_bytes(encoded(record) + encoded(codex_boundary("a-2", 2)))
        self.assertIsNone(recent_boundary(self.path, "codex", since=0))

    def test_unanchored_read_cannot_reuse_a_previous_native_event(self):
        self.path.write_bytes(encoded(claude_boundary("boundary")))
        self.assertIsNone(recent_boundary(self.path, "claude"))

    def test_complete_unknown_large_codex_row_is_distinct_from_partial_output(self):
        row = codex_boundary("aa-aa", 5)
        row["payload"]["replacement_history"] = ["x" * 70000]
        row["payload"]["new_window_schema"] = row["payload"].pop("window_number")
        raw = encoded(row)
        diagnostics = {}
        self.path.write_bytes(raw[:-1])
        self.assertIsNone(recent_boundary(self.path, "codex", since=0, diagnostics=diagnostics))
        self.assertEqual(diagnostics, {})
        self.path.write_bytes(raw)
        self.assertIsNone(recent_boundary(self.path, "codex", since=0, diagnostics=diagnostics))
        self.assertEqual(diagnostics, {"native_format_unrecognized": True})


if __name__ == "__main__":
    unittest.main(argv=[arg for arg in sys.argv if arg != "--selftest"])
