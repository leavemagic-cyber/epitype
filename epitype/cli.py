"""Unified command-line entry point for the Epitype toolkit."""

from importlib import import_module
import sys

from . import __version__


_COMMANDS = {
    "antigravity": ("epitype.antigravity", "main", ()),
    "roots": ("epitype.session_scope", "main", ("roots",)),
    "scope": ("epitype.session_scope", "main", ("scope",)),
    "core-baseline": ("epitype.core_baseline", "main", ()),
    "fixed-load": ("epitype.fixed_load", "main", ()),
    "search": ("epitype.memsearch", "main", ()),
    "cards": ("epitype.card_lint", "main", ()),
    "dupes": ("epitype.dupes", "main", ()),
    "views": ("epitype.views", "main", ()),
    "memory-index": ("epitype.memory_index", "main", ()),
    "core-gen": ("epitype.core_gen", "main", ()),
    "sync": ("epitype.host_sync", "main", ()),
    "decisions": ("epitype.decision_lint", "main", ()),
    "ledger": ("epitype.ledger_gate", "main", ()),
    "compact-map": ("epitype.compact_map", "main", ()),
    "source": ("epitype.source_lookup", "main", ()),
    "owner-index": ("epitype.owner_index", "main", ()),
    "rule-source": ("epitype.rule_pipeline", "main", ()),
    "scar-census": ("epitype.scar_census", "main", ()),
    "pending": ("epitype.pending_lint", "main", ()),
    "token-meter": ("epitype.token_meter", "main", ()),
    "context-meter": ("epitype.context_meter", "main", ()),
    "gates": ("epitype.gates_report", "main", ()),
    "lifecycle": ("epitype.control_lifecycle", "main", ()),
    "exam": ("exam.exam_runner", "main", ()),
    "trust": ("adapters.codex.hook_trust", "main", ("check",)),
    "harvest": ("epitype.harvest", "main", ()),
    "capture-route": ("epitype.capture_route", "main", ()),
    "dream": ("epitype.dream", "main", ()),
    "ramguard-ack": ("epitype.ramguard_notice", "main", ()),
    "aliases": ("epitype.alias_batch", "main", ()),
    "starter": ("epitype.starter", "main", ()),
    "install": ("install.graft", "main", ("install",)),
    "uninstall": ("install.graft", "main", ("uninstall",)),
    "doctor": ("install.graft", "main", ("doctor",)),
    "vaults": ("install.graft", "main", ("vaults",)),
    "relocate": ("install.graft", "main", ("relocate",)),
}


def _help():
    commands = "\n".join(f"  {name}" for name in _COMMANDS)
    return (
        "usage: epitype <command> [options]\n\n"
        "commands:\n"
        f"{commands}\n\n"
        "Run 'epitype <command> --help' for command-specific options."
    )


def main(argv=None):
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments in (["--version"], ["-V"]):
        print(f"epitype {__version__}")
        return 0
    if not arguments or arguments in (["--help"], ["-h"], ["help"]):
        print(_help())
        return 0

    command = arguments.pop(0)
    target = _COMMANDS.get(command)
    if target is None:
        print(f"epitype: unknown command: {command}", file=sys.stderr)
        print(_help(), file=sys.stderr)
        return 2
    module_name, function_name, prefix = target
    function = getattr(import_module(module_name), function_name)
    result = function([*prefix, *arguments])
    return int(result or 0)


if __name__ == "__main__":
    raise SystemExit(main())
