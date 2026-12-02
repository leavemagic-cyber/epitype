"""Regression checks for workspace-scoped Antigravity context."""

import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from epitype import (antigravity, antigravity_context, capture_route, core_gen, host_sync,
                     memsearch, memspec, rule_pipeline, rule_provenance)


class AntigravityContextTests(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name).resolve()
        self.governance = self.root / "shared"
        self.one = self.root / "workspace-one"
        self.two = self.root / "workspace-two"
        self.one_vault = self.root / "memory-one"
        self.two_vault = self.root / "memory-two"
        for folder in (self.governance, self.one, self.two, self.one_vault, self.two_vault):
            folder.mkdir()
        self.config = self.root / "config.json"
        env = patch.dict(os.environ, {memspec.EPITYPE_CONFIG_ENV: str(self.config)})
        env.start()
        self.addCleanup(env.stop)

    def configure(self):
        self.config.write_text(json.dumps({"global_vault": str(self.governance),
            "vaults": [str(self.governance), str(self.one_vault), str(self.two_vault)],
            "project_roots": {str(self.one_vault): [str(self.one)], str(self.two_vault): [str(self.two)]}}),
            encoding="utf-8")

    def card(self, vault, name, status="active"):
        path = vault / (name + ".md")
        path.write_text(f"---\nname: {name}\ndescription: current {name}\nstatus: {status}\n"
                        "aliases: [needle]\nmetadata:\n  type: feedback\n---\n", encoding="utf-8")
        return path

    def reviewed_rule(self, name, text, *, status="active", approved=True):
        raw = core_gen._card_text(name, "resident", "Shared", 1, text, status, None,
                                  approved_by="fixture-reviewer" if approved else None)
        document = {"version": 1, "key": name, "kind": "ai-derived", "author": "fixture",
                    "text": text, "scope": core_gen.GLOBAL_SCOPE, "supersedes": []}
        document = rule_pipeline.bind_payload(document, raw, reviewer="fixture")
        encoded = json.dumps(rule_provenance.serialize(document), ensure_ascii=False)
        head, body = raw.split("\n---\n", 1)
        path = self.governance / f"{name}.md"
        path.write_text(f"{head}\nrule_provenance: {encoded}\n---\n{body}", encoding="utf-8")
        return path

    def test_new_install_needs_no_vault(self):
        self.assertEqual(antigravity_context.prepare_core(), {"status": "unconfigured", "rules": 0})
        self.assertEqual(antigravity_context.startup([]), "")
        self.assertEqual(antigravity_context.lookup(str(self.one), "needle")["results"], [])

    def test_lookup_aliases_in_known_workspace_and_governance_only(self):
        self.configure()
        local = self.card(self.one_vault, "local")
        shared = self.card(self.governance, "global")
        self.card(self.two_vault, "foreign")
        self.card(self.one_vault, "old", status="superseded")
        (self.governance / "reference-scoped.md").write_text(
            "---\nname: scoped\ndescription: scoped project reference\naliases: [needle]\n"
            f"metadata:\n  type: reference\n---\n**Applies to project**: `{self.two}`.\n", encoding="utf-8")
        scoped = antigravity_context.lookup(str(self.one), "needle")
        self.assertEqual(scoped["project"], str(self.one))
        self.assertEqual([(item["path"], item["excerpt"]) for item in scoped["results"]],
                         [(str(local), "current local"), (str(shared), "current global")])
        for workspace in (self.two_vault, self.one / "missing"):
            unknown = antigravity_context.lookup(str(workspace), "needle")
            self.assertIsNone(unknown["project"])
            self.assertEqual([item["path"] for item in unknown["results"]], [str(shared)])

    def test_lookup_updates_recent_index_and_rejects_unapproved_rules(self):
        self.configure()
        self.assertEqual(antigravity_context.lookup(str(self.one), "latest")["results"], [])
        approved = self.reviewed_rule("latest-accepted", "Use the approved instruction.")
        self.reviewed_rule("latest-draft", "Draft instruction.", status="draft")
        self.reviewed_rule("latest-unapproved", "Unapproved instruction.", approved=False)
        self.reviewed_rule("latest-status", "Approval did not take effect.", status="unapproved")
        found = antigravity_context.lookup(str(self.one), "latest")
        self.assertEqual([hit["path"] for hit in found["results"]], [str(approved)])
        self.assertNotIn("incomplete", found)
        with memspec.file_lock(memsearch._db_path(self.governance), 0.0) as acquired:
            self.assertTrue(acquired)
            self.assertTrue(antigravity_context.lookup(str(self.one), "latest")["incomplete"])

    def test_native_project_lookup_uses_nearest_git_root(self):
        self.config.write_text(json.dumps({"vaults": [str(self.governance)]}), encoding="utf-8")
        shared = self.card(self.governance, "global")
        child = self.one / "src" / "module"
        nested = child / "nested"
        nested.mkdir(parents=True)
        outside = self.two / "unmapped-child"
        outside.mkdir()
        for repository in (self.one, nested):
            subprocess.run(["git", "-C", str(repository), "init", "-q"], check=True)

        home = self.root / "home"
        projects = home.joinpath(*capture_route.NATIVE_PROJECTS_SUBPATH)
        def native_card(root, name):
            vault = projects / capture_route.project_slug(root) / capture_route.NATIVE_MEMORY_DIRNAME
            vault.mkdir(parents=True)
            return self.card(vault, name)

        outer = native_card(self.one, "outer")
        native_card(self.two, "outside-parent")
        with patch.object(Path, "home", return_value=home):
            def lookup_at(cwd):
                result = antigravity_context.lookup(str(cwd), "needle")
                return result["project"], {hit["path"] for hit in result["results"]}

            self.assertEqual(lookup_at(child), (str(self.one), {str(outer), str(shared)}))
            self.assertEqual(lookup_at(nested), (None, {str(shared)}))
            self.assertEqual(lookup_at(outside), (None, {str(shared)}))
            inner = native_card(nested, "inner")
            self.assertEqual(lookup_at(nested), (str(nested), {str(inner), str(shared)}))

    def test_prepare_first_install_refresh_and_safe_previous_view(self):
        self.configure()
        self.reviewed_rule("stable", "Stable reviewed rule.")
        self.reviewed_rule("edited", "Previous reviewed wording.")
        self.reviewed_rule("revoked", "Revoked rule must disappear.")
        with patch.object(host_sync, "host_path", return_value=self.root / "absent-host"):
            self.assertNotIn("Stable reviewed rule.", antigravity_context.startup([]))
            self.assertEqual(antigravity_context.prepare_core(), {"status": "prepared", "rules": 3})
            self.assertIn("Stable reviewed rule.", antigravity_context.startup([]))
            with patch.object(core_gen, "collect_rules", side_effect=AssertionError("Unexpected scan")):
                self.assertEqual(antigravity_context.prepare_core(), {"status": "reused", "rules": 3})
            self.reviewed_rule("edited", "Replacement reviewed wording.")
            self.reviewed_rule("revoked", "Revoked rule must disappear.", status="draft")
            self.reviewed_rule("added", "New reviewed rule.")
            stale = antigravity_context.startup([])
            for excluded in ("Previous reviewed wording.", "Revoked rule must disappear.", "New reviewed rule."):
                self.assertNotIn(excluded, stale)
            self.assertEqual(antigravity_context.prepare_core(refresh=True), {"status": "prepared", "rules": 3})
            fresh = antigravity_context.startup([])
            self.assertIn("New reviewed rule.", fresh)
            self.assertIn("Replacement reviewed wording.", fresh)
            self.assertNotIn("Revoked rule must disappear.", fresh)
            self.assertFalse(core_gen.pack_path(self.governance).exists())
            path = antigravity_context._owned_path(self.governance)
            path.write_text("broken", encoding="utf-8")
            recovered = antigravity_context.startup([])
            self.assertIn("Stable reviewed rule.", recovered)
            self.assertNotIn("Previous reviewed wording.", recovered)

    def test_global_apply_with_only_antigravity_installed(self):
        self.configure()
        self.reviewed_rule("shared", "Use the current shared rule.")
        home = self.root / "home"
        home.mkdir()
        with patch.object(Path, "home", return_value=home):
            output = io.StringIO()
            self.assertEqual(host_sync.apply([self.governance], output=output), host_sync.EXIT_OK)
            self.assertNotIn("Antigravity", output.getvalue())
            self.assertEqual(antigravity_context.prepare_core()["rules"], 1)
            antigravity._manage(True)
            root, _ = antigravity._locations()
            rule = root / "rules/AGENTS.md"
            original = rule.read_bytes()
            with patch.object(antigravity, "refresh_if_installed", wraps=antigravity.refresh_if_installed) as refresh:
                host_sync.check([self.governance], output=io.StringIO())
                host_sync.apply([self.one_vault], output=io.StringIO())
                host_sync.apply([self.governance], home=self.root / "alternate", output=io.StringIO())
                host_sync.apply([self.governance], actor=memspec.HOST_SYNC_ACTOR_NIGHTLY, output=io.StringIO())
                refresh.assert_not_called()
                self.assertEqual(rule.read_bytes(), original)
                output = io.StringIO()
                with patch.object(core_gen, "collect_rules", side_effect=AssertionError("Unexpected scan")):
                    self.assertEqual(host_sync.apply([self.governance], home=home, output=output), host_sync.EXIT_OK)
                refresh.assert_called_once_with()
            self.assertIn("Antigravity: native rules synchronized", output.getvalue())
            self.assertIn(b"Use the current shared rule.", rule.read_bytes())

    def test_global_rules_apply_precedes_antigravity_refresh_and_reports_refusal(self):
        self.configure()
        self.reviewed_rule("shared", "Use the previously shared rule.")
        home = self.root / "home"
        (home / ".codex").mkdir(parents=True)
        with patch.object(Path, "home", return_value=home):
            self.assertEqual(antigravity_context.prepare_core()["rules"], 1)
            antigravity._manage(True, antigravity_context.shared_core_text())
            root, receipt = antigravity._locations()
            rule = root / "rules/AGENTS.md"
            original = rule.read_bytes()
            self.reviewed_rule("extra", "Use the newly approved shared rule.")
            self.assertEqual(host_sync.apply([self.governance], hosts=["codex"], output=io.StringIO()), host_sync.EXIT_OK)
            self.assertEqual(rule.read_bytes(), original)
            self.assertIn("Use the newly approved shared rule.", antigravity_context.shared_core_text(prefer_published=True))
            self.assertNotIn("Use the newly approved shared rule.", antigravity_context.shared_core_text())
            self.reviewed_rule("second", "Use the second newly approved rule.")
            output = io.StringIO()
            self.assertEqual(host_sync.apply([self.governance], output=output), host_sync.EXIT_OK)
            self.assertIn("Antigravity: native rules synchronized", output.getvalue())
            self.assertIn(b"Use the second newly approved rule.", rule.read_bytes())

            current = host_sync.plan_for("codex", [self.governance])
            digest = next(iter(current.recovery))
            recovery = host_sync._recovery_path(digest)
            recovery.unlink()
            with patch.object(antigravity, "refresh_if_installed") as refresh:
                self.assertEqual(host_sync.apply([self.governance], output=io.StringIO()), host_sync.EXIT_OK)
                self.assertTrue(recovery.is_file())
                refresh.assert_not_called()

            receipt_bytes = receipt.read_bytes()
            manual = b"Locally edited rule.\n"
            rule.write_bytes(manual)
            self.reviewed_rule("third", "Use the third newly approved rule.")
            output = io.StringIO()
            self.assertEqual(host_sync.apply([self.governance], output=output), host_sync.EXIT_REFUSED)
            self.assertIn("REFUSE Antigravity: native rules not synchronized", output.getvalue())
            self.assertIn(b"Use the third newly approved rule.", host_sync.host_path("codex").read_bytes())
            self.assertEqual(rule.read_bytes(), manual)
            self.assertEqual(receipt.read_bytes(), receipt_bytes)

    def test_startup_filters_rules_and_foreign_index_links(self):
        self.configure()
        local = self.card(self.one_vault, "local")
        old = self.card(self.one_vault, "old", status="superseded")
        foreign = self.card(self.two_vault, "foreign")
        (self.one_vault / "MEMORY.md").write_text(
            f"# Project source index\n- [Local]({local.name})\n- [Old]({old.name})\n"
            f"- [Foreign](<{foreign.as_posix()}>)\n", encoding="utf-8")

        def rule(name, *, hosts=(), approved=True, scope=None):
            return {"vault": str(self.governance), "path": name + ".md", "layer": "resident", "order": 1,
                    "section": "Shared", "text": name, "hosts": hosts, "scope": scope or core_gen.GLOBAL_SCOPE,
                    "approved_by": "reviewer" if approved else None, "approved_at": "2026-01-01",
                    "projection": {"document": {"kind": "ai-derived", "author": "reviewer",
                                                 "scope": scope or core_gen.GLOBAL_SCOPE}},
                    "provenance": {"status": "REVIEWED"}}

        rules = [rule("shared-rule"), rule("host-rule", hosts=("codex",)), rule("unapproved", approved=False),
                 rule("other-project", scope={**core_gen.GLOBAL_SCOPE, "level": "project", "project": str(self.two)})]
        for entry in rules:
            (self.governance / entry["path"]).write_text(core_gen._card_text(
                entry["text"], entry["layer"], entry["section"], entry["order"], entry["text"], "active", None,
                approved_by=entry["approved_by"], hosts=entry["hosts"]), encoding="utf-8")
        recovery = {}
        output = self.root / "generated-core.md"
        generated = core_gen.assemble(rules, recovery=recovery)
        output.write_bytes(generated.encode("utf-8"))
        pack = core_gen.pack_path(self.governance)
        pack.parent.mkdir()
        pack.write_text(json.dumps({"out": str(output), "out_sha256": hashlib.sha256(output.read_bytes()).hexdigest(),
                                    "recovery": recovery}), encoding="utf-8")
        def project_card(fields, path, **_kwargs):
            entry = next(entry for entry in rules if entry["path"] == path.name)
            return {"document": entry["projection"]["document"], "expired": False,
                    "provenance": entry["provenance"], "text": fields["text"]}

        with (patch.object(host_sync, "host_path", return_value=self.root / "absent-host"),
              patch.object(rule_pipeline, "projection", side_effect=project_card),
              patch.object(core_gen, "collect_rules", side_effect=AssertionError("No vault sweep on startup"))):
            result = antigravity_context.startup([str(self.one)])
            output.write_bytes(b"Edited without a new generated snapshot.")
            self.assertNotIn("shared-rule", antigravity_context.startup([str(self.one)]))
        self.assertIn("shared-rule", result)
        self.assertIn(local.as_posix(), result)
        for excluded in ("host-rule", "unapproved", "other-project", old.as_posix(), foreign.as_posix()):
            self.assertNotIn(excluded, result)


if __name__ == "__main__":
    unittest.main(argv=[arg for arg in sys.argv if arg != "--selftest"])
