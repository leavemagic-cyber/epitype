"""Engineering regression for counting, acknowledgement and delayed persistence."""
import json
import os
from contextlib import ExitStack
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from epitype import compact_cadence as cadence, memspec


class CadenceTests(unittest.TestCase):
    def setUp(self):
        stack = self.enterContext(ExitStack())
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        stack.enter_context(patch.dict(os.environ, HOME=str(self.root), USERPROFILE=str(self.root)))
        self.trace = self.root / ".claude" / "projects" / "case" / "session.jsonl"
        self.trace.parent.mkdir(parents=True)
        self.trace.touch()
        self.event = {"source": "compact", "session_id": "session", "transcript_path": str(self.trace)}
        self.config = {memspec.CONFIG_BUDGET_BYTES_FIELD: 2048}
        stack.enter_context(patch("epitype.compact_core_text.reminder_text", return_value="Current core"))

    def boundary(self, key):
        row = {"type": "system", "subtype": "compact_boundary", "uuid": key,
               "isSidechain": False, "sessionId": "session"}
        with self.trace.open("ab") as f:
            f.write(json.dumps(row).encode() + b"\n")

    def observe(self, source="compact", emit=False):
        with ExitStack() as stack:
            receipt = cadence.due(self.root, {**self.event, "source": source}, stack, {})
            if receipt and emit:
                cadence.emitted(*receipt)
            return bool(receipt)

    def test_evens_only_despite_duplicate_or_cancelled_callbacks(self):
        for n in range(1, 5):
            cadence.prepare(self.root, self.event)
            cadence.prepare(self.root, self.event)
            self.assertFalse(self.observe("startup"))
            self.boundary(str(n))
            self.assertEqual(self.observe(emit=True), n % 2 == 0)
            self.assertFalse(self.observe(emit=True))
        self.assertEqual(cadence._read(cadence._state(self.event))["count"], 4)

    def test_credit_only_matching_current_native_instructions(self):
        from epitype import host_sync
        path = host_sync.host_path("claude")
        begin, end = memspec.HOST_SYNC_MARKERS[memspec.HOST_SYNC_RULES_REGION]
        plain = "## B. resident\n- CORE-01. Current rule."
        path.write_text(f"{begin}\n{plain}\n{end}\n", encoding="utf-8")
        for key in ("1", "2"):
            cadence.prepare(self.root, self.event)
            self.boundary(key)
            if key == "1":
                self.assertFalse(self.observe())
        source = {"type": "User", "path": str(path), "content": plain}
        def append(row):
            with self.trace.open("ab") as f:
                f.write(json.dumps(row).encode() + b"\n")
        def attachment(file, **changes):
            return {"type": "attachment", "uuid": "attachment-2", "parentUuid": "2",
                    "isSidechain": False, "sessionId": "session", **changes,
                    "attachment": {"type": "instructions", "files": [file]}}
        for row in (attachment(source, parentUuid="1"), attachment(source, isSidechain=True),
                    attachment(source, sessionId="foreign"), attachment(source, type="user"),
                    attachment({**source, "path": str(self.root / "CLAUDE.md")}),
                    attachment({**source, "content": plain.replace("Current", "Old")})):
            append(row)
            self.assertTrue(self.observe())  # Supplement is still owed; stdout hasn't flushed.
        append(attachment(source))
        with ExitStack() as locks:
            value, receipt = cadence.late_output(self.event, "PreToolUse", None, self.config, locks)
        self.assertEqual((value, receipt), (None, None))
        data = cadence._read(cadence._state(self.event))
        self.assertEqual((data["native_count"], data["native_boundary"], data["native_attachment"]),
                         (2, "2", "attachment-2"))
        self.assertNotIn("emitted_count", data)
        self.assertFalse(self.observe())

    def test_late_writes_and_failed_emission_retain_debt(self):
        for n in (1, 2):
            cadence.prepare(self.root, self.event)
            self.assertFalse(self.observe())
            self.boundary(str(n))
            with ExitStack() as stack:
                value, receipt = cadence.late_output(self.event, "PreToolUse", None, self.config, stack)
                self.assertEqual(bool(value), n == 2)
                self.assertEqual(bool(receipt), n == 2)
        deny = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny"}}
        with ExitStack() as stack:
            self.assertEqual(cadence.late_output(self.event, "PreToolUse", deny, self.config, stack), (deny, None))
        limited = {memspec.CONFIG_BUDGET_BYTES_FIELD: 2}
        with ExitStack() as stack:
            self.assertEqual(cadence.late_output(self.event, "UserPromptSubmit", None, limited, stack), (None, None))
        with ExitStack() as stack:
            value, receipt = cadence.late_output(self.event, "UserPromptSubmit", None, self.config, stack)
            self.assertEqual(value["hookSpecificOutput"]["additionalContext"], "Current core")
            cadence.emitted(*receipt)
        self.assertFalse(cadence._state(self.event).with_suffix(".pending").exists())

    def test_no_cross_session_or_child_count(self):
        cadence.prepare(self.root, self.event)
        self.boundary("a")
        for other in ({"session_id": "other"}, {"agent_id": "child"}):
            with ExitStack() as stack:
                self.assertIsNone(cadence.due(self.root, {**self.event, **other}, stack, {}))
        self.assertEqual(cadence._read(cadence._state(self.event))["count"], 0)

    def switch_project_path(self, keep_original=False, same_history=True, project="second"):
        from epitype import compact_map
        destination = compact_map.map_destination(self.root, "session", self.trace)
        destination.parent.mkdir(exist_ok=True)
        compact_map.build_map(self.trace, destination, 4096)
        old = self.trace
        self.trace = old.parent.with_name(project) / old.name
        self.trace.parent.mkdir()
        self.trace.write_bytes(old.read_bytes() if same_history else b"")
        if not keep_original:
            old.unlink()
        self.event["transcript_path"] = str(self.trace)

    def test_next_even_follows_verified_moved_history(self):
        cadence.prepare(self.root, self.event)
        self.boundary("one")
        self.assertFalse(self.observe())
        self.switch_project_path()
        self.boundary("one")  # A duplicated persisted row is still one completion.
        cadence.prepare(self.root, self.event)
        self.boundary("two")
        self.assertTrue(self.observe(emit=True))
        self.assertFalse(self.observe(emit=True))
        data = cadence._read(cadence._state(self.event))
        self.assertEqual((data["count"], data["continued_from"], data["emitted_boundary"]),
                         (2, "one", "two"))

    @unittest.skipUnless(os.name == "nt", "Windows 8.3 path aliases")
    def test_relocation_matches_short_path_state_to_resolved_map(self):
        import ctypes

        old_project = self.trace.parent
        renamed = old_project.with_name("long-project-directory")
        old_project.rename(renamed)
        self.trace = renamed / self.trace.name
        short = ctypes.create_unicode_buffer(32768)
        if not ctypes.windll.kernel32.GetShortPathNameW(str(renamed), short, len(short)):
            self.skipTest("No 8.3 path available")
        if Path(short.value) == renamed.resolve():
            self.skipTest("8.3 names are disabled on this volume")

        alias = Path(short.value) / self.trace.name
        self.assertTrue(alias.samefile(self.trace))
        self.event["transcript_path"] = str(alias)
        cadence.prepare(self.root, self.event)
        self.boundary("one")
        self.assertFalse(self.observe())
        self.switch_project_path()
        cadence.prepare(self.root, self.event)
        self.boundary("two")
        self.assertTrue(self.observe(emit=True))
        data = cadence._read(cadence._state(self.event))
        self.assertEqual((data["count"], data["continued_from"]), (2, "one"))

    @unittest.skipUnless(os.name == "nt", "Windows 8.3 path aliases")
    def test_precompact_promotes_legacy_short_path_state(self):
        import ctypes

        project = self.trace.parent.with_name("legacy-project-directory")
        self.trace.parent.rename(project)
        self.trace = (project / self.trace.name).resolve()
        self.event["transcript_path"] = str(self.trace)
        short = ctypes.create_unicode_buffer(32768)
        if not ctypes.windll.kernel32.GetShortPathNameW(str(project), short, len(short)):
            self.skipTest("No 8.3 path available")
        alias = self.trace.parent.with_name(Path(short.value).name) / self.trace.name
        if alias == self.trace:
            self.skipTest("8.3 names are disabled on this volume")
        self.assertTrue(alias.samefile(self.trace))

        for number in range(1, 5):
            cadence.prepare(self.root, self.event)
            self.boundary(str(number))
            self.assertEqual(self.observe(emit=number == 2), number % 2 == 0)
        canonical = cadence._state(self.event)
        old_event = {**self.event, "transcript_path": str(alias)}
        legacy = canonical.with_name(cadence.hook_context.identity(old_event) + ".json")
        data = cadence._read(canonical)
        cadence._save(legacy, {**data, "transcript": str(alias)})
        canonical.unlink()
        canonical.with_suffix(".pending").unlink()

        cadence.prepare(self.root, old_event)
        migrated = cadence._read(canonical)
        self.assertFalse(legacy.exists())
        self.assertEqual((migrated["count"], migrated["due"], migrated["emitted_boundary"]),
                         (4, 4, "2"))
        self.assertTrue(self.observe(emit=True))
        self.assertEqual(cadence._read(canonical)["emitted_boundary"], "4")
        self.boundary("5")
        self.assertFalse(self.observe())
        self.assertEqual(cadence._read(canonical)["count"], 5)

        self.switch_project_path()
        cadence.prepare(self.root, self.event)
        self.boundary("6")
        self.assertTrue(self.observe(emit=True))
        self.assertEqual(cadence._read(cadence._state(self.event))["count"], 6)

    def test_reconcile_existing_split_without_rewriting_receipts(self):
        cadence.prepare(self.root, self.event)
        self.boundary("one")
        self.observe()
        self.switch_project_path()
        with patch.object(cadence, "_continue_claude"):
            for key in ("two", "three"):
                cadence.prepare(self.root, self.event)
                self.boundary(key)
                self.observe(emit=True)
        cadence.prepare(self.root, self.event)
        data = cadence._read(cadence._state(self.event))
        self.assertEqual((data["count"], data["emitted_count"], data["emitted_boundary"]),
                         (3, 2, "three"))
        # The old receipt at true #3 stays in history. #4 must be on time and #5 quiet.
        self.boundary("four")
        self.assertTrue(self.observe(emit=True))
        cadence.prepare(self.root, self.event)
        self.boundary("five")
        self.assertFalse(self.observe())

    def test_active_copy_cannot_inherit(self):
        cadence.prepare(self.root, self.event)
        self.boundary("one")
        self.observe()
        original = self.trace
        self.switch_project_path(keep_original=True)
        cadence.prepare(self.root, self.event)
        self.boundary("separate")
        self.assertFalse(self.observe())
        original.unlink()
        cadence.prepare(self.root, self.event)
        self.assertEqual(cadence._read(cadence._state(self.event))["count"], 2)

    def test_partial_tail_retries_on_the_next_compaction(self):
        cadence.prepare(self.root, self.event)
        self.boundary("one")
        self.observe()
        self.switch_project_path()
        with self.trace.open("ab") as stream:
            stream.write(b'{"type":"user"')
        cadence.prepare(self.root, self.event)
        self.assertFalse(cadence._read(cadence._state(self.event))["lineage_checked"])
        from epitype import compact_map
        new_map = compact_map.map_destination(self.root, "session", self.trace)
        compact_map.build_map(self.trace, new_map, 4096)
        with self.trace.open("ab") as stream:
            stream.write(b'}\n')
        self.boundary("two")
        self.observe()
        cadence.prepare(self.root, self.event)
        data = cadence._read(cadence._state(self.event))
        self.assertEqual((data["count"], data["continued_from"]), (2, "one"))

    def test_relocation_outside_read_budget_is_unconfirmed(self):
        from epitype.compact_boundary import claude_continuation
        self.assertIsNone(claude_continuation(self.root / "absent", 0, 32 * 1024 * 1024 + 1,
                                              "session", "absent"))

    def test_disagreeing_retired_checkpoints_preserve_local_count_and_receipts(self):
        cadence.prepare(self.root, self.event)
        self.boundary("one")
        self.observe()
        self.switch_project_path()
        with patch.object(cadence, "_continue_claude"):
            cadence.prepare(self.root, self.event)
            self.boundary("two")
            self.observe()
            middle = cadence._state(self.event)
            self.switch_project_path(project="third")
            for key in ("three", "four"):
                cadence.prepare(self.root, self.event)
                self.boundary(key)
                self.observe(emit=True)
        path = cadence._state(self.event)
        before = cadence._read(path)
        cadence.prepare(self.root, self.event)
        after = cadence._read(path)
        self.assertEqual(after["count"], 2)
        self.assertNotIn("continued_from", after)
        self.assertEqual(after["emitted_boundary"], "four")
        self.assertEqual(after["emitted_at"], before["emitted_at"])
        # Same files and destination state. Change only the middle checkpoint's
        # count so both verified histories now lead to the true fourth completion.
        cadence._save(path, before)
        cadence._save(middle, {**cadence._read(middle), "count": 2})
        cadence.prepare(self.root, self.event)
        agreed = cadence._read(path)
        self.assertEqual(agreed["count"], 4)
        self.assertIn(agreed["continued_from"], ("one", "two"))
        self.assertEqual(agreed["emitted_at"], before["emitted_at"])

    def test_same_session_without_anchor_cannot_inherit(self):
        cadence.prepare(self.root, self.event)
        self.boundary("one")
        self.observe()
        self.switch_project_path(same_history=False)
        self.boundary("unrelated")
        cadence.prepare(self.root, self.event)
        self.boundary("second-path")
        self.assertFalse(self.observe())

    def test_native_rows_survive_missing_recovery_callbacks(self):
        for n in (1, 2):
            cadence.prepare(self.root, self.event)
            self.boundary(str(n))
            with ExitStack() as locks:
                value, receipt = cadence.late_output(self.event, "PreToolUse", None, self.config, locks)
                self.assertEqual(bool(value), n == 2)
                if receipt:
                    cadence.emitted(*receipt)
        self.assertEqual(cadence._read(cadence._state(self.event))["count"], 2)


if __name__ == "__main__":
    unittest.main(argv=[sys.argv[0]])
