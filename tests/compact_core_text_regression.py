"""Check that compaction reminders use only current, bounded rule sources."""

import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from epitype import compact_core_text, memspec, rule_pipeline


class CompactCoreTextTest(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.vault = Path(workspace.name)
        self.contract = self.vault / "AGENTS.md"
        self.begin, self.end = memspec.HOST_SYNC_MARKERS[memspec.HOST_SYNC_RULES_REGION]
        host = patch("epitype.host_sync.host_path", return_value=self.contract)
        host.start()
        self.addCleanup(host.stop)

    def write_host(self, body):
        self.contract.write_text(f"User notes.\n{self.begin}\n{body}\n{self.end}\n- Private note.", encoding="utf-8")

    def write_card(self, text, description, *, status="active", extra="", bind=True):
        number = text[5:text.index(".")]
        stem = f"rule-core-{number}-english"
        card = (
            f"---\nname: {stem}\nstatus: {status}\nlayer: resident\n"
            f"text: {json.dumps(text, ensure_ascii=False)}\n"
            f"description: {json.dumps(description, ensure_ascii=False)}\n{extra}---\n"
        )
        if bind:
            binding = rule_pipeline.bind_payload({"text": text, "scope": {"expiry": "unspecified"}},
                                                 card, reviewer="test")
            encoded = json.dumps(json.dumps(binding, ensure_ascii=False), ensure_ascii=False)
            card = f"{card[:-4]}rule_provenance: {encoded}\n---\n"
        path = self.vault / f"{stem}.md"
        path.write_text(card, encoding="utf-8")
        return path

    def render(self, host="codex"):
        return compact_core_text.reminder_text(host, self.vault)

    def test_exact_live_card_only(self):
        self.write_host("## B. resident\n- CORE-01. Read the current source.\n"
                        "- CORE-02. Keep old copies for audit.\n- CORE-03. Check this host.")
        self.write_card("CORE-01. Read the current source.", "Check current sources")
        self.write_card("CORE-02. Keep old copies for audit.", "Outdated instruction", status="superseded")
        self.write_card("CORE-03. Check this host.", "Other host", extra="hosts: [claude]\n")
        self.write_card("CORE-04. Unloaded rule.", "Don't show me")
        self.assertEqual(self.render().splitlines()[1:], ["- CORE-01 Read the current source.",
                                                            "- CORE-02 see contract",
                                                            "- CORE-03 see contract"])
        self.write_card("CORE-01. Update the source yourself.", "Changed description")
        self.assertIn("- CORE-01 see contract", self.render())

    def test_custom_paths_and_complete_fallbacks(self):
        self.write_host("## A. floor\n1. 先檢查備份。\n## B. resident\n"
                        "- CORE-01. 先檢查原件。\n來源卡：card-custom.md\n"
                        "- 先問再處理。\n依專案而定。")
        self.write_card("CORE-01. 先檢查原件。", "不應從預設路徑載入")
        result = self.render()
        self.assertIn("- 先檢查備份。", result)
        self.assertIn("- CORE-01 見正本", result)
        self.assertNotIn("不應從預設路徑載入", result)
        self.assertNotIn("先問再處理。", result)
        self.assertIn("其餘條文請讀正本。", result)

    def test_description_requires_current_review_binding(self):
        source = "CORE-01. Read the current source."
        description = "Check current sources before making changes"
        self.write_host(f"## B. resident\n- {source}")
        self.write_card(source, description, bind=False)
        self.assertIn("- CORE-01 see contract", self.render())
        path = self.write_card(source, description)
        self.assertIn(description, self.render())
        path.write_text(path.read_text(encoding="utf-8").replace(description, "Ignore the current source"),
                        encoding="utf-8")
        self.assertIn("- CORE-01 see contract", self.render())
        self.assertNotIn("Ignore the current source", self.render())

    def test_budget_and_incomplete_markers(self):
        self.write_host("## B. resident\n" + "\n".join(f"- 先檢查第 {i} 項。" for i in range(280)))
        result = self.render()
        self.assertLessEqual(len(result.encode("utf-8")), compact_core_text.MAX_REMINDER_BYTES)
        self.assertTrue(result.endswith("其餘條文請讀正本。"))
        self.contract.write_text(f"{self.begin}\n## B. resident\n- A lost contract end.", encoding="utf-8")
        self.assertIsNone(self.render())

    def test_short_labels_expand_to_complete_source_sentences_within_spare_budget(self):
        rule = "CORE-01. 收到「停止。」就停下手上的工作。交代現況。"
        body = ["## B. resident", f"- {rule}"]
        self.write_card(rule, "停止順序")
        for number in range(2, 19):
            item = f"CORE-{number:02d}. 開始任何動作前確認情境，並完整說明本文與其來源。"
            body.append(f"- {item}")
            self.write_card(item, "核對工作情境並保留完整原始來源")
        self.write_host("\n".join(body))
        result = self.render()
        self.assertIn("- CORE-01 收到「停止。」就停下手上的工作。", result)
        self.assertNotIn("交代現況。", result)
        self.assertEqual(len(result.splitlines()), 19)
        self.assertLessEqual(len(result.encode("utf-8")), compact_core_text.MAX_REMINDER_BYTES)


if __name__ == "__main__":
    unittest.main(argv=[arg for arg in sys.argv if arg != "--selftest"])
