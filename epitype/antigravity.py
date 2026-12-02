"""Install and run Epitype's native Antigravity App and CLI integration."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import time

# A hook must use the package that installed it, independent of its workspace
# or whether the user's Python installation came from a venv or pip --user.
if __name__ == "__main__" and not __package__:
    import importlib.util
    package = Path(__file__).resolve().parent
    spec = importlib.util.spec_from_file_location("epitype", package / "__init__.py",
                                                  submodule_search_locations=[str(package)])
    bound = importlib.util.module_from_spec(spec)
    sys.modules["epitype"] = bound
    spec.loader.exec_module(bound)
    sys.path.append(str(package.parent))

from epitype import __version__, memspec
from epitype.host_sync import atomic_write


def _locations():
    home = Path.home()
    return (home / ".gemini/config/plugins/epitype",
            home / ".epitype/antigravity-install.json")


def _encode(value):
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _native_rule(core):
    guide = ("Use the epitype-memory skill when a task needs an earlier decision "
             "or the current source in this workspace.")
    return (guide + ("\n\n" + core.strip() if core.strip() else "") + "\n").encode("utf-8")


def _files(core=""):
    runner = [Path(sys.executable).as_posix(), "-I", "-B", "-X", "utf8", Path(__file__).resolve().as_posix()]
    if os.name == "nt":
        hook = subprocess.list2cmdline([*runner, "hook"])
        search = "& " + " ".join("'" + arg.replace("'", "''") + "'" for arg in runner) + " search --"
    else:
        hook = shlex.join([*runner, "hook"])
        search = shlex.join([*runner, "search", "--"])
    skill = f"""---
name: epitype-memory
description: Find current rules, prior decisions, and their source cards for the current workspace when earlier context is needed.
---

Run the following command from the relevant mounted workspace. Pass the search
text as one safely quoted literal argument. Use the returned source card to
verify a decision before acting. A missing result means it has not been found.

    {search} 'search words'

Limit lookup to the task at hand. Ordinary conversation does not require a search.
"""
    return {
        "skills/epitype-memory/SKILL.md": skill.encode("utf-8"),
        "rules/AGENTS.md": _native_rule(core),
        "hooks.json": _encode({"epitype": {"SessionStart": [{"type": "command", "command": hook}]}}),
        "plugin.json": _encode({
            "name": "epitype", "displayName": "Epitype", "version": __version__,
            "description": "Current shared rules and on-demand project memory from Epitype.",
            "repository": "https://github.com/leavemagic-cyber/epitype",
        }),
    }


def _digest(content):
    return hashlib.sha256(content).hexdigest()


def _receipt(path):
    if not path.is_file():
        return {}
    result = json.loads(path.read_text(encoding="utf-8"))
    hashes = result.get("files") if isinstance(result, dict) else None
    if not isinstance(hashes, dict):
        raise ValueError(f"Invalid Epitype installation receipt: {path}")
    return hashes


def _contents(path, root):
    if path.resolve() != root.parent.resolve() / root.name / path.relative_to(root):
        raise ValueError(f"Linked plugin path requires manual inspection: {path}")
    return path.read_bytes() if path.exists() else None


def _manage(install, core="", *, only_rules=False):
    root, receipt = _locations()
    if only_rules and not receipt.is_file():
        return
    receipt.parent.mkdir(parents=True, exist_ok=True)
    with memspec.file_lock(receipt, 2) as held:
        if not held:
            raise OSError("Another Antigravity plugin installation is in progress.")
        old = _receipt(receipt)
        desired = {"rules/AGENTS.md": _native_rule(core)} if only_rules else _files(core)
        if not install and not old:
            return
        previous = {name: _contents(root / name, root) for name in desired}
        for name, content in previous.items():
            if content is not None and old.get(name) != _digest(content) and not (install and content == desired[name]):
                raise ValueError(f"An unmanaged or locally edited file occupies {root / name}")
        changed = []
        try:
            # Register plugin.json last on install and remove it first on uninstall.
            for name in (desired if install else reversed(desired)):
                path = root / name
                if install and previous[name] != desired[name]:
                    atomic_write(path, desired[name])
                    changed.append(name)
                elif not install and previous[name] is not None:
                    path.unlink()
                    changed.append(name)
            if install:
                hashes = dict(old) if only_rules else {}
                hashes.update({k: _digest(v) for k, v in desired.items()})
                atomic_write(receipt, _encode({"files": hashes}))
            else:
                receipt.unlink()
        except OSError:
            for name in reversed(changed):
                if previous[name] is None:
                    (root / name).unlink(missing_ok=True)
                else:
                    atomic_write(root / name, previous[name])
            raise
        if not install:
            receipt.with_name("antigravity-last-start.json").unlink(missing_ok=True)
            for folder in (root / "skills/epitype-memory", root / "skills", root / "rules", root):
                if folder.is_dir() and not any(folder.iterdir()):
                    folder.rmdir()


def _status():
    root, receipt = _locations()
    hashes = _receipt(receipt)
    desired = _files()
    managed = {}
    if hashes:
        for name in desired:
            content = _contents(root / name, root)
            if content is not None:
                managed[name] = _digest(content)
    ready = set(managed) == set(desired) and managed == hashes
    return {"installed": ready, "plugin": str(root),
            "installed_version": json.loads((root / "plugin.json").read_bytes()).get("version") if ready else None,
            "current_runtime": ready and all(hashes.get(k) == _digest(v) for k, v in desired.items()
                                              if k != "rules/AGENTS.md"),
            "version": __version__}


def _workspaces(event):
    paths = event.get("workspacePaths")
    if not isinstance(paths, list):
        paths = [event.get("cwd")]
    roots = [Path(p) for p in paths if isinstance(p, str) and Path(p).is_absolute()]
    if len(roots) <= 1:
        return [str(p) for p in roots]
    cwd = event.get("cwd")
    if isinstance(cwd, str) and Path(cwd).is_absolute():
        matches = [root for root in roots if Path(cwd).is_relative_to(root)]
        if matches:
            return [str(max(matches, key=lambda p: len(p.parts)))]
    return []


def hook_output(event):
    if not isinstance(event, dict) or event.get("hookEventName") != "SessionStart":
        return {}
    from epitype.antigravity_context import shared_core_text, startup
    core = shared_core_text()
    root, _ = _locations()
    native = _contents(root / "rules/AGENTS.md", root)
    text = startup(_workspaces(event), core="" if native == _native_rule(core) else core)
    if not text:
        return {}
    return {"injectSteps": [{"systemMessage": {
        "systemMessage": text, "metadata": {"source": "epitype"},
    }}]}


def _note_output(event, result, wire):
    if not isinstance(event, dict) or event.get("hookEventName") != "SessionStart":
        return
    session = event.get("conversationId")
    if not isinstance(session, str) or not session:
        return
    _, receipt = _locations()
    if receipt.is_file():
        atomic_write(receipt.with_name("antigravity-last-start.json"), _encode({
            "event": "SessionStart", "stage": "stdout-flushed", "at": time.time(),
            "conversation_sha256": _digest(session.encode("utf-8")), "output_sha256": _digest(wire),
            "injected_steps": len(result.get("injectSteps", [])),
        }))


def refresh_if_installed():
    """Update only the native rule snapshot of an explicitly installed plugin."""
    _, receipt = _locations()
    if not receipt.is_file():
        return False
    from epitype.antigravity_context import shared_core_text
    _manage(True, shared_core_text(prefer_published=True), only_rules=True)
    return True


def main(argv=None):
    parser = argparse.ArgumentParser(prog="epitype antigravity", description=__doc__)
    subs = parser.add_subparsers(dest="command", required=True)
    for cmd in ("install", "status", "uninstall", "refresh", "hook"):
        subs.add_parser(cmd)
    inspect = subs.add_parser("inspect-compaction", help="Inspect a bounded transcript tail for candidate events.")
    inspect.add_argument("transcript", type=Path)
    search = subs.add_parser("search", help="Look up current cards for this working directory.")
    search.add_argument("term")
    args = parser.parse_args(argv)
    if args.command == "hook":
        event = None
        try:
            limit = 1024 * 1024
            raw = sys.stdin.buffer.read(limit + 1)
            event = json.loads(raw) if len(raw) <= limit else None
            result = hook_output(event)
        except (ValueError, OSError, KeyError, TypeError, RuntimeError):
            result = {}
        wire = (json.dumps(result, ensure_ascii=True) + "\n").encode("ascii")
        sys.stdout.buffer.write(wire)
        sys.stdout.buffer.flush()
        try:
            _note_output(event, result, wire)
        except (OSError, ValueError):
            pass
        return 0
    try:
        if args.command == "search":
            from epitype.antigravity_context import lookup
            result = lookup(os.getcwd(), args.term)
        elif args.command == "inspect-compaction":
            from epitype.antigravity_compaction import diagnose
            result = diagnose(args.transcript)
        else:
            if args.command in ("install", "refresh"):
                from epitype.antigravity_context import prepare_core, shared_core_text
                prepared = prepare_core(refresh=args.command == "refresh")
                _manage(True, shared_core_text(), only_rules=args.command == "refresh")
                result = {**_status(), "core": prepared}
            else:
                if args.command == "uninstall":
                    _manage(False)
                result = _status()
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except (OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
