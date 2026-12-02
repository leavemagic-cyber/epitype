import sys; sys.dont_write_bytecode = True; [getattr(stream, "reconfigure", lambda **_: None)(encoding="utf-8", errors="replace") for stream in (sys.stdout, sys.stderr)]  # cp950 主控台先轉 UTF-8，避免繁中輸出中斷。
"""依序執行 Epitype 核心工具與轉接器的內建合成測試。"""

import os
from pathlib import Path
import subprocess
import tempfile


SELFTESTS = (
    Path("tests") / "antigravity_install_regression.py",
    Path("tests") / "antigravity_context_regression.py",
    Path("tests") / "antigravity_compaction_regression.py",
    Path("tests") / "compact_boundary_regression.py",
    Path("tests") / "compact_cadence_regression.py",
    Path("tests") / "compact_core_text_regression.py",
    Path("tests") / "compact_late_adapters_regression.py",
    Path("tests") / "session_scope_regression.py",
    Path("tests") / "action_advice_precision_regression.py",
    Path("tests") / "capture_events_regression.py",
    Path("tests") / "chain_receipt_regression.py",
    Path("tests") / "compact_receipt_recovery_regression.py",
    Path("tests") / "compact_resume_regression.py",
    Path("tests") / "context_delivery_regression.py",
    Path("tests") / "core_qualification_regression.py",
    Path("tests") / "core_scope_compaction_regression.py",
    Path("tests") / "current_content_review_regression.py",
    Path("tests") / "delivery_unit_regression.py",
    Path("tests") / "delivery_validity_regression.py",
    Path("tests") / "native_context_regression.py",
    Path("tests") / "project_identity_scope_regression.py",
    Path("tests") / "project_observation_cost_regression.py",
    Path("tests") / "provenance_zstd_regression.py",
    Path("tests") / "verification_deadline_regression.py",
    Path("tests") / "collaboration_runtime_regression.py",
    Path("tests") / "reliability_sequence_regression.py",
    Path("tests") / "shim_dispatch_regression.py",
    Path("tests") / "fixed_load_regression.py",
    Path("tests") / "fixed_load_hook_regression.py",
    Path("tests") / "memory_index_regression.py",
    Path("tests") / "rule_binding_regression.py",
    Path("tests") / "rule_sync_dedup_regression.py",
    Path("tests") / "core_compact_metadata_regression.py",
    Path("tests") / "dupes_regression.py",
    Path("epitype") / "memspec.py",
    Path("epitype") / "memsearch.py",
    Path("epitype") / "card_lint.py",
    Path("epitype") / "rule_examples.py",
    Path("epitype") / "draft_ttl.py",
    Path("epitype") / "views.py",
    Path("epitype") / "core_gen.py",
    Path("epitype") / "host_sync.py",
    Path("epitype") / "decision_lint.py",
    Path("epitype") / "ledger_gate.py",
    Path("epitype") / "compact_map.py",
    Path("epitype") / "scar_census.py",
    Path("epitype") / "token_meter.py",
    Path("epitype") / "context_meter.py",
    Path("epitype") / "meter_trace.py",
    Path("epitype") / "gates_report.py",
    Path("epitype") / "pending_lint.py",
    Path("epitype") / "harvest.py",
    Path("epitype") / "capture_route.py",
    Path("epitype") / "alias_batch.py",
    Path("epitype") / "dream.py",
    Path("epitype") / "compliance.py",
    Path("epitype") / "recall_quiet.py",
    Path("tests") / "recall_quiet_regression.py",
    Path("epitype") / "patch_envelope.py",
    Path("adapters") / "claude" / "recall_hook.py",
    Path("adapters") / "claude" / "sessionstart_hook.py",
    Path("adapters") / "claude" / "precompact_hook.py",
    Path("adapters") / "claude" / "pretooluse_gate.py",
    Path("adapters") / "claude" / "stop_gate.py",
    Path("adapters") / "codex" / "config_guard.py",
    Path("adapters") / "codex" / "hook_trust.py",
    Path("install") / "graft.py",
    Path("install") / "scar_scan.py",
    Path("exam") / "exam_runner.py",
    Path("tests") / "capture_precision.py",
    Path("tests") / "privacy_lint.py",
    Path("tests") / "package_smoke.py",
    Path("tests") / "frontmatter_consistency.py",
    Path("tests") / "rule_provenance_regression.py",
    Path("tests") / "rule_pipeline_regression.py",
    Path("tests") / "rule_self_repair_regression.py",
    Path("tests") / "card_lint_provenance_fields_regression.py",
    Path("tests") / "card_lint_body_noise_regression.py",
    Path("tests") / "card_lint_superseded_chain_regression.py",
    Path("tests") / "card_lint_owner_quote_time_limit_regression.py",
    Path("tests") / "card_lint_unenforceable_examples_regression.py",
    Path("tests") / "card_lint_status_values_regression.py",
    Path("tests") / "dream_vault_snapshot_regression.py",
    Path("tests") / "rule_text_advisory_regression.py",
    Path("tests") / "rule_source_consumers_regression.py",
    Path("tests") / "rule_source_entrypoints_regression.py",
    Path("tests") / "rule_final_caller_regression.py",
    Path("tests") / "rule_audit_literals_regression.py",
    Path("tests") / "rule_legacy_regression.py",
    Path("tests") / "rule_legacy_consumers_regression.py",
    Path("tests") / "source_framework_closure_regression.py",
    Path("tests") / "rule_guard_sources_regression.py",
    Path("tests") / "rule_native_sources_regression.py",
    Path("tests") / "rule_native_membership_regression.py",
    Path("tests") / "rule_writer_sources_regression.py",
    Path("tests") / "selftest_environment_regression.py",
    Path("tests") / "shared_index_scope_regression.py",
    Path("tests") / "cap_consolidation_regression.py",
    Path("tests") / "recall_regression.py",
    Path("tests") / "recall_rank_regression.py",
    Path("tests") / "same_class_card_regression.py",
    Path("tests") / "handoff_cap_regression.py",
    Path("tests") / "governance_regression.py",
    Path("tests") / "recall_selection_regression.py",
    Path("tests") / "no_semantic_gate_regression.py",
    Path("tests") / "card_io_regression.py",
    Path("tests") / "views_regression.py",
    Path("tests") / "harvest_safety_regression.py",
    Path("tests") / "alias_safety_regression.py",
    Path("tests") / "route_safety_regression.py",
    Path("tests") / "capture_integration_regression.py",
    Path("tests") / "capture_admission_regression.py",
    Path("tests") / "capture_recall_regression.py",
    Path("tests") / "dream_status_regression.py",
    Path("tests") / "dream_review_regression.py",
    Path("tests") / "dream_memory_index_slim_regression.py",
    Path("tests") / "dream_lock_regression.py",
    Path("tests") / "dream_defer_regression.py",
    Path("tests") / "dream_index_resync_regression.py",
    Path("tests") / "core_baseline_regression.py",
    Path("tests") / "crontab_regression.py",
    Path("tests") / "scheduler_regression.py",
    Path("tests") / "stop_freshness_regression.py",
    Path("tests") / "transcript_provenance_regression.py",
    Path("tests") / "source_lookup_regression.py",
    Path("tests") / "owner_index_regression.py",
    Path("tests") / "compact_map_destination_regression.py",
    Path("tests") / "hook_input_bom_regression.py",
    Path("tests") / "action_guard_regression.py",
    Path("tests") / "shell_text_exec_regression.py",
    Path("tests") / "background_check_regression.py",
    Path("tests") / "ramguard_notice_regression.py",
    Path("tests") / "sessionstart_segment_budget_regression.py",
    Path("tests") / "startup_cache_regression.py",
    Path("tests") / "handoff_regression.py",
    Path("tests") / "pending_lint_regression.py",
    Path("tests") / "quote_exemption_count_regression.py",
    Path("tests") / "nightly_replacement_notice_regression.py",
    Path("tests") / "core_drift_contract_vault_regression.py",
    Path("tests") / "review_scope_regression.py",
    Path("tests") / "turn_check_regression.py",
    Path("tests") / "midturn_language_regression.py",
    Path("tests") / "patch_envelope_gate_regression.py",
    Path("tests") / "write_check_regression.py",
    Path("tests") / "control_lifecycle_regression.py",
    Path("tests") / "control_block_regression.py",
    Path("tests") / "finished_agents_regression.py",
    Path("tests") / "prefilter_regression.py",
    Path("tests") / "budget_and_quiet_rules_regression.py",
    Path("tests") / "stranger_install_regression.py",
    Path("tests") / "hook_ownership_regression.py",
    Path("tests") / "both_hosts_regression.py",
    Path("tests") / "blocked_echo_regression.py",
    Path("tests") / "note_disposition_regression.py",
    Path("tests") / "rule_samples_regression.py",
    Path("tests") / "stale_state_recall_regression.py",
    Path("tests") / "starter_pack_regression.py",
    Path("tests") / "language_regression.py",
    Path("tests") / "managed_vaults_regression.py",
    Path("tests") / "project_sync_regression.py",
    Path("tests") / "host_layer_regression.py",
    Path("tests") / "batch2_sync_regression.py",
    Path("tests") / "token_economy_regression.py",
    Path("tests") / "recall_history_regression.py",
    Path("tests") / "native_migration_regression.py",
    Path("tests") / "tool_advice_regression.py",
    Path("tests") / "midturn_advice_regression.py",
    Path("tests") / "rule_context_regression.py",
    Path("tests") / "tool_sequence_regression.py",
    Path("tests") / "lead_transfer_regression.py",
    Path("tests") / "owner_rules_regression.py",
    Path("tests") / "owner_attribution_regression.py",
    Path("tests") / "harvest_owner_regression.py",
    Path("tests") / "context_rotation_regression.py",
    Path("tests") / "context_meter_notice_regression.py",
    Path("tests") / "rewrite_cost_regression.py",
    Path("tests") / "wrapped_commands_regression.py",
    Path("tests") / "tool_evidence_regression.py",
    Path("tests") / "action_targets_regression.py",
    Path("tests") / "action_receipts_regression.py",
    Path("tests") / "native_completion_regression.py",
    Path("tests") / "action_sequence_regression.py",
    Path("tests") / "action_receipts_integration_regression.py",
    Path("tests") / "sequence_replay_regression.py",
    Path("tests") / "compliance_coverage_regression.py",
    Path("tests") / "metadata_nested_regression.py",
    Path("tests") / "pretool_advisory_regression.py",
    Path("tests") / "core_budget_advisory_regression.py",
    Path("tests") / "lifecycle_fail_open_regression.py",
    Path("tests") / "recall_advisory_regression.py",
    Path("tests") / "stop_advisory_regression.py",
    Path("tests") / "core_only_binding_regression.py",
    Path("tests") / "stop_claim_precision_regression.py",
    Path("tests") / "recall_successor_regression.py",
    Path("tests") / "prompt_block_regression.py",
    Path("tests") / "owner_annotation_spans_regression.py",
    Path("tests") / "owner_reply_placeholder_regression.py",
    Path("tests") / "turn_cited_path_regex_regression.py",
    # 2026-09-09 U-J：git_gate_regression.py 只驗傷疤卡 trigger 的命令比對，那條路徑
    # 整條移除後一併退役（不可逆 git 動作改由宿主原生規則負責）。
)


# tests/*_regression.py files that are deliberately not suites, each with its reason. A
# file in neither SELFTESTS nor here is a test that silently never runs (nine such files
# went unrun from 2026-09-27 to 2026-10-10), so the run fails and names it.
NOT_SUITES = {
}


def _unregistered_regressions(repo_root):
    registered = {path.as_posix() for path in SELFTESTS} | set(NOT_SUITES)
    return [path.relative_to(repo_root).as_posix()
            for path in sorted((repo_root / "tests").glob("*_regression.py"))
            if path.relative_to(repo_root).as_posix() not in registered]


def _emit(text, stream):
    if text:
        print(text, end="" if text.endswith("\n") else "\n", file=stream)


def _unresolved_fixture_roots(repo_root):
    """Selftest fixtures must be resolved: GitHub's Windows runner hands out an 8.3
    temp path (C:\\Users\\RUNNER~1\\...) while the product resolves every vault, so an
    unresolved fixture string never equals the product's output there (CI 2026-09-02)."""
    offenders = []
    for path in sorted(repo_root.rglob("*.py")):
        if any(part.startswith(".") or part == "__pycache__" for part in path.relative_to(repo_root).parts):
            continue
        for number, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            if "Path(temp_dir)" in line and "Path(temp_dir).resolve()" not in line:
                offenders.append(f"{path.relative_to(repo_root).as_posix()}:{number}")
    return offenders


def _run_selftest(repo_root, relative_path, environment):
    """跑一支自測。每支拿到自己的暫存目錄——`--jobs` 的說明從一開始就這樣寫，但在
    2026-09-22 之前並沒有實作：所有子行程共用同一份環境，於是標記檔全落在使用者真正的
    `%TEMP%`，併行時互相踩到同一份清掃時間戳而假敗（實測 8 次跑紅 3 次），跑完還留下
    數十個合成 session 的目錄（當天累積 2,302 項）。"""
    tool = repo_root / relative_path
    if not tool.is_file():
        return None, "missing tool"
    try:
        with tempfile.TemporaryDirectory(prefix="epitype-suite-") as scratch:
            child = dict(environment)
            child["TMPDIR"] = child["TEMP"] = child["TMP"] = scratch
            child["PYTHONIOENCODING"] = "utf-8"
            # Synthetic cards must never consume a user's live pinned baseline
            # or route themselves into native vaults discovered in the real home.
            fixture_home = Path(scratch) / "home"
            fixture_config = fixture_home / ".epitype" / "config.json"
            fixture_config.parent.mkdir(parents=True)
            fixture_config.write_text("{}\n", encoding="utf-8")
            child["HOME"] = child["USERPROFILE"] = str(fixture_home)
            child["CODEX_HOME"] = str(fixture_home / ".codex")
            child["EPITYPE_CONFIG"] = str(fixture_config)
            return subprocess.run(
                [sys.executable, str(tool), "--selftest"],
                cwd=repo_root,
                env=child,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            ), None
    except OSError as exc:
        return None, f"{type(exc).__name__}: {exc}"


def main(argv=None):
    import argparse

    parser = argparse.ArgumentParser(description="Run every component selftest.")
    parser.add_argument(
        "--jobs",
        type=int,
        default=1,
        help="selftests to run at once; each uses its own temp directory, so CI runs several (default 1)",
    )
    options = parser.parse_args(argv)
    repo_root = Path(__file__).resolve().parents[1]
    environment = os.environ.copy()
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    passed = 0

    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=max(1, options.jobs)) as pool:
        futures = [pool.submit(_run_selftest, repo_root, relative_path, environment) for relative_path in SELFTESTS]
        for relative_path, future in zip(SELFTESTS, futures):
            name = relative_path.as_posix()
            print(f"=== {name} ===")
            result, failure = future.result()
            if result is None:
                print(f"RESULT FAIL {name}: {failure}", file=sys.stderr)
                continue
            _emit(result.stdout, sys.stdout)
            _emit(result.stderr, sys.stderr)
            if result.returncode == 0:
                passed += 1
                print(f"RESULT PASS {name}")
            else:
                print(f"RESULT FAIL {name}: exit {result.returncode}", file=sys.stderr)

    offenders = _unresolved_fixture_roots(repo_root)
    if offenders:
        print("RESULT FAIL fixture roots must use Path(temp_dir).resolve(): " + ", ".join(offenders), file=sys.stderr)
    unregistered = _unregistered_regressions(repo_root)
    if unregistered:
        print("RESULT FAIL regression files never run (add to SELFTESTS, or to NOT_SUITES with a reason): "
              + ", ".join(unregistered), file=sys.stderr)
    else:
        print("RESULT PASS regression files registered")
    # CI 另跑全倉隱私掃描；本機只跑 selftest 的話，v1.4.0 那種只在 CI 紅的情況會再發生。
    scan = subprocess.run(
        [sys.executable, str(repo_root / "tests" / "privacy_lint.py")],
        cwd=repo_root, env=environment, capture_output=True, text=True,
        encoding="utf-8", errors="replace", check=False,
    )
    _emit(scan.stdout, sys.stdout)
    _emit(scan.stderr, sys.stderr)
    if scan.returncode != 0:
        print("RESULT FAIL privacy scan of tracked files", file=sys.stderr)
    else:
        print("RESULT PASS privacy scan of tracked files")
    print(f"TOTAL PASS {passed}/{len(SELFTESTS)}")
    return (0 if passed == len(SELFTESTS) and not offenders and not unregistered
            and scan.returncode == 0 else 1)


if __name__ == "__main__":
    raise SystemExit(main())
