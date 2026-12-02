import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from epitype import antigravity_compaction as compaction


class AntigravityCompactionTest(unittest.TestCase):
    def test_diagnostic_reports_candidates_without_certifying_root_completion(self):
        rows = [
            {"type": "USER_INPUT", "status": "DONE", "step_index": 0, "content": "private"},
            {"type": "CHECKPOINT", "status": "ACTIVE", "step_index": 1},
            {"type": "CHECKPOINT", "status": "DONE", "step_index": 1},
            {"type": "CHECKPOINT", "status": "DONE", "step_index": 1},
            {"event": "step_update", "step_update": {"step_type": "checkpoint", "state": "DONE"}},
            {"type": "CHECKPOINT", "status": "DONE", "step_index": 2},
        ]
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "transcript_full.jsonl"
            path.write_bytes("\n".join(map(json.dumps, rows)).encode())
            result = compaction.diagnose(path)
            self.assertEqual(result, {
                "status": "unverified",
                "tail_only": False,
                "rows": 4,
                "checkpoint_done_candidates": 1,
            })

    def test_tail_skips_first_partial_record_but_keeps_exact_boundary(self):
        row = b'{"type":"CHECKPOINT","status":"DONE","step_index":7}\n'
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "transcript.jsonl"
            path.write_bytes(row + row)
            with patch.object(compaction, "_MAX_BYTES", len(row)):
                self.assertEqual(compaction.diagnose(path)["rows"], 1)
            with patch.object(compaction, "_MAX_BYTES", len(row) - 1):
                result = compaction.diagnose(path)
                self.assertTrue(result["tail_only"])
                self.assertEqual(result["rows"], 0)


if __name__ == "__main__":
    unittest.main(argv=[arg for arg in sys.argv if arg != "--selftest"])
