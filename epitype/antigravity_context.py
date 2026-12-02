"""Antigravity context from Epitype's configured, current memory sources."""

from collections import Counter
import hashlib
import json
from pathlib import Path
import sqlite3

from . import (capture_route, card_lint, core_baseline, core_gen, core_qualification, host_sync,
               memsearch, memspec, rule_context, rule_pipeline, rule_provenance, session_scope)


_MAX_WORKSPACES = 8
_MAX_INDEX_BYTES = 1536
_MAX_INDEX_LINKS = 24
_MAX_TERM_CHARS = 256
_MAX_EXCERPT_CHARS = 240
_MAX_RULE_PACK_BYTES = 2 * 1024 * 1024
_MAX_CORE_RULES = 128


def _snapshot(path, maximum=memspec.RECALL_SOURCE_SCAN_BYTES):
    try:
        if not path.is_file():
            return None
        with path.open("rb") as stream:
            raw = stream.read(maximum + 1)
        if len(raw) <= maximum:
            return raw.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
    except (OSError, UnicodeError):
        return None
    return None


def _render_rule(text, scope):
    summary = core_gen.scope_summary(scope, text)
    return f"- {text}" + (f"\n  {summary}" if summary else "")


def _approved(fields, document):
    approval = document.get("approval") or {}
    status = fields.get(memspec.DECISION_STATUS_FIELD, "").strip().casefold()
    return (status in ("", memspec.ACTIVE_DECISION_STATUS)
            and not fields.get(memspec.SUPERSEDED_BY_FIELD)
            and (fields.get(memspec.RULE_APPROVED_BY_FIELD) or approval.get("by"))
            and (fields.get(memspec.RULE_APPROVED_AT_FIELD) or approval.get("at")))


def _shared_rules(body, host, governance, recovery):
    digest = core_gen.recovery_key(body)
    manifest = recovery.get(digest)
    if manifest is None:
        return []
    entries = manifest["views"][host]["entries"]
    if len(entries) > _MAX_CORE_RULES or any(not (governance / entry["path"]).resolve().is_relative_to(governance)
                                 or Path(entry["vault"]).resolve() != governance for entry in entries):
        return []
    active = []
    for entry in host_sync._compact_previous(body, host, digest, recovery, None):
        if entry["hosts"] or entry["layer"] not in memspec.RULE_GENERATED_LAYERS:
            continue
        path = governance / entry["path"]
        raw = _snapshot(path)
        if raw is None:
            continue
        fields, problem = memspec.frontmatter_text(raw)
        front, _ = memspec.split_frontmatter(raw)
        if (problem or not memspec.card_is_current(fields) or fields.get(memspec.SUPERSEDED_BY_FIELD)
                or fields.get(memspec.RULE_LAYER_FIELD) != entry["layer"]
                or memspec.sequence_items(front or (), memspec.RULE_HOSTS_FIELD)):
            continue
        try:
            projected = rule_pipeline.projection(fields, path, card_text=raw, allow_unavailable_sources=True)
            document = projected.get("document") or {}
            scope = document.get("scope") or {}
            text = projected["text"]
            installed = entry["previous_rendering"].splitlines()[:entry["body_lines"]]
            if (not projected["expired"] and rule_provenance.usable(projected["provenance"].get("status"))
                    and scope.get("level") == "global" and not (scope.get("project") or scope.get("case"))
                    and _approved(fields, document)
                    and text.splitlines() == installed):
                active.append(_render_rule(text, scope))
        except (OSError, ValueError):
            continue
    return active


def _pack_rules(pack, text, governance):
    if text is None or hashlib.sha256(text.encode("utf-8")).hexdigest() != pack["out_sha256"]:
        return []
    host = next(iter(memspec.HOST_SYNC_FILES))
    return _shared_rules(core_gen.host_view(text, host), host, governance, pack["recovery"])


def _native_core(governance):
    markers = memspec.HOST_SYNC_MARKERS[memspec.HOST_SYNC_RULES_REGION]
    for host in memspec.HOST_SYNC_FILES:
        try:
            contract = _snapshot(host_sync.host_path(host))
            region = host_sync.split_region(contract, *markers) if contract is not None else None
            if region is None or not (digest := core_gen.recovery_key(region[1])):
                continue
            raw = _snapshot(host_sync._recovery_path(digest), _MAX_RULE_PACK_BYTES)
            if raw is not None and (rules := _shared_rules(region[1], host, governance, {digest: json.loads(raw)})):
                return rules
        except (OSError, ValueError, KeyError, TypeError, RuntimeError):
            continue
    return []


def _published_core(governance, *, include_native=True):
    if include_native and (rules := _native_core(governance)):
        return rules
    try:
        raw = _snapshot(core_gen.pack_path(governance), _MAX_RULE_PACK_BYTES)
        if raw is None:
            return []
        pack = json.loads(raw)
        output = Path(pack["out"])
        text = _snapshot(output) if output.is_absolute() else None
        return _pack_rules(pack, text, governance)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError):
        return []


def _owned_path(governance):
    # A separate cache directory leaves memsearch's legacy index migration intact.
    return governance / "_antigravity" / "core.json"


def _owned_rules(path, governance):
    try:
        if path.is_symlink() or not path.resolve().is_relative_to(governance):
            return []
        raw = _snapshot(path, _MAX_RULE_PACK_BYTES)
        if raw is None:
            return []
        pack = json.loads(raw)
        if pack.get("version") == 1:
            return _pack_rules(pack, pack["text"], governance)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError):
        pass
    return []


def _eligible_rule(rule, governance):
    scope = rule.get("scope") or {}
    if (rule["layer"] not in memspec.RULE_GENERATED_LAYERS or rule["hosts"] or core_gen.unapproved([rule])
            or not rule_provenance.usable(rule["provenance"].get("status"))
            or scope.get("level") != "global" or any(scope.get(key) for key in ("project", "case"))):
        return False
    path = (governance / rule["path"]).resolve()
    raw = _snapshot(path) if path.is_relative_to(governance) else None
    if raw is None:
        return False
    fields, problem = memspec.frontmatter_text(raw)
    return not problem and _approved(fields, rule["projection"].get("document") or {})


def prepare_core(refresh=False) -> dict:
    """Explicitly review available sources and prepare Antigravity's generated view."""
    options = memspec.config_options()
    governance = core_baseline.governance_vault(options)
    if governance is None or not governance.is_dir():
        return {"status": "unconfigured", "rules": 0}
    path = _owned_path(governance)
    previous = path.with_suffix(".previous.json")
    try:
        if path.is_symlink() or previous.is_symlink() or not path.parent.resolve().is_relative_to(governance):
            return {"status": "unavailable", "rules": 0}
        if not refresh and (existing := _owned_rules(path, governance) or _published_core(governance)):
            return {"status": "reused", "rules": len(existing)}
        path.parent.mkdir(parents=True, exist_ok=True)
        with memspec.file_lock(path, 0.0) as acquired:
            if not acquired:
                return {"status": "unavailable", "rules": 0}
            rules, errors = core_gen.collect_rules([governance], minimum_projects=core_qualification.minimum(options))
            shared = [rule for rule in rules if _eligible_rule(rule, governance)]
            status = {"status": "unavailable", "rules": len(shared)}
            if errors:
                status["skipped"] = len(errors)
            expected = Counter(_render_rule(rule["text"], rule["scope"]) for rule in shared)
            if not expected or len(shared) > _MAX_CORE_RULES:
                return status
            owned = _owned_rules(path, governance)
            if Counter(owned) == expected:
                return {**status, "status": "reused"}
            if Counter(_published_core(governance)) == expected:
                # Retire only our own stale generated copy, keeping it recoverable.
                if owned:
                    path.replace(previous)
                return {**status, "status": "reused"}
            recovery = {}
            text = core_gen.assemble(shared, recovery=recovery)
            pack = {"version": 1, "text": text, "out_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
                    "recovery": recovery}
            payload = json.dumps(pack, ensure_ascii=False).encode("utf-8")
            if (len(payload) > _MAX_RULE_PACK_BYTES or len(text.encode("utf-8")) > memspec.HOST_SYNC_REGION_CAP_BYTES
                    or Counter(_pack_rules(pack, text, governance)) != expected):
                return status
            if owned and (raw := _snapshot(path, _MAX_RULE_PACK_BYTES)) is not None:
                host_sync.atomic_write(previous, raw.encode("utf-8"))
            host_sync.atomic_write(path, payload)
            return {**status, "status": "prepared"}
    except (OSError, ValueError, KeyError, TypeError, RuntimeError):
        return {"status": "unavailable", "rules": 0}


def _project(workspace, options, governance):
    cwd = session_scope._path(workspace)
    if cwd is None or not cwd.is_dir():
        return None, None
    pairs, _ = session_scope.mappings(options)
    mapped = max(((root, vault) for root, vault in pairs if cwd.is_relative_to(root) and vault != governance),
                 key=lambda pair: len(pair[0].parts), default=None)
    if mapped is None:
        # The nearest marker is a boundary even if Git cannot verify it. Do not
        # let an unmapped nested repo inherit the enclosing repository's vault.
        boundary = next((parent for parent in (cwd, *cwd.parents) if (parent / ".git").exists()), None)
        root = boundary or cwd
        native = Path.home().joinpath(*capture_route.NATIVE_PROJECTS_SUBPATH,
                                     capture_route.project_slug(root), capture_route.NATIVE_MEMORY_DIRNAME)
        if not native.is_dir():
            return cwd, None
        if boundary is not None:
            try:
                location = rule_context._git_location(str(root))
            except rule_context._GitLookupBudgetExpired:
                return cwd, None
            if not location or location[1] != Path("."):
                return cwd, None
        project = session_scope.session_project({"cwd": str(root)}, options)
        if project is None or root not in project.roots or native.resolve() != project.vault:
            return cwd, None
        mapped = (root, project.vault)
    root, vault = mapped
    if (vault == governance or cwd.is_relative_to(vault)
            or any((parent / ".git").exists() for parent in (cwd, *cwd.parents)
                   if parent != root and parent.is_relative_to(root))):
        return cwd, None
    return cwd, mapped


def _current_card(vault, path, cwd, *, shared):
    try:
        source = path.resolve()
        relative = source.relative_to(vault)
        if (not relative.parts or source.suffix.casefold() != ".md"
                or any(part.startswith(("_", ".")) for part in relative.parts)):
            return None
        raw = _snapshot(source)
        if raw is None:
            return None
        card_type, fields = card_lint.card_type_of(relative.as_posix(), raw, source)
        name = fields.get(memspec.NAME_FIELD)
        description = fields.get(memspec.DESCRIPTION_FIELD, "")
        status = fields.get(memspec.DECISION_STATUS_FIELD, "")
        if (not name or not memspec.card_is_current(fields) or fields.get(memspec.SUPERSEDED_BY_FIELD)
                or memsearch.historical_only(description, fields.get("scope", ""), status)):
            return None
        front, _ = memspec.split_frontmatter(raw)
        if memspec.sequence_items(front or (), memspec.RULE_HOSTS_FIELD):
            return None
        event = {"cwd": str(cwd)} if cwd is not None else {}
        is_rule = card_type == memspec.CARD_TYPE_RULE or memspec.RULE_LAYER_FIELD in fields
        if is_rule and rule_provenance.FIELD not in fields:
            return None
        if rule_provenance.FIELD in fields:
            projected = rule_pipeline.projection(fields, source, card_text=raw, allow_unavailable_sources=True)
            document = projected.get("document") or {}
            scope = document.get("scope") or {}
            if is_rule and (not _approved(fields, document)
                            or not rule_provenance.usable(projected["provenance"].get("status"))):
                return None
            if (projected["expired"] or scope.get("case")
                    or scope.get("level") != "global" and not scope.get("project")):
                return None
            if scope.get("project") and rule_context.applicability(
                    {"project": scope["project"], "actions": ["*"]}, event, card=source)[0] != "APPLICABLE":
                return None
            description = projected["text"]
        else:
            verdict, reason = rule_context.reference_applicability(fields, source, event, card_text=raw)
            declared = (fields.get("cwd") or fields.get("project") or reason == "project context is unavailable"
                        or (shared and card_type in ("project", "pending")))
            if verdict == "OUTSIDE" or declared and verdict != "APPLICABLE":
                return None
        excerpt = " ".join(description.split())
        if len(excerpt) > _MAX_EXCERPT_CHARS:
            excerpt = excerpt[:_MAX_EXCERPT_CHARS - 1].rstrip() + "…"
        return {"name": " ".join(name.split())[:120], "path": str(source), "excerpt": excerpt}
    except (OSError, ValueError, RuntimeError):
        return None


def _project_index(root, vault, cwd):
    source = vault / memspec.HOST_SYNC_INDEX_FILENAME
    if source.is_symlink() or not source.resolve().is_relative_to(vault) or not source.is_file():
        return ""
    lines = [f"### Project memory — {root.as_posix()}", f"- Index: `{source.as_posix()}`"]
    raw = _snapshot(source)
    if raw is None:
        return "\n".join(lines)
    seen = set()
    remaining = _MAX_INDEX_BYTES - len("\n".join(lines).encode("utf-8"))
    for line, protected in host_sync._index_lines(raw):
        if protected:
            continue
        for match in host_sync._index_link_matches(line):
            try:
                path = host_sync._local_index_path(vault, match.group("target"))
            except (OSError, ValueError, RuntimeError):
                continue
            if path is None or path in seen:
                continue
            if len(seen) == _MAX_INDEX_LINKS:
                return "\n".join(lines)
            seen.add(path)
            card = _current_card(vault, path, cwd, shared=False)
            if card:
                # Startup presents source paths only. Project card content is
                # retrieved on demand as a lookup result, not startup rules.
                item = f"- Card: `{Path(card['path']).as_posix()}`"
                size = len(f"\n{item}".encode("utf-8"))
                if size <= remaining:
                    remaining -= size
                    lines.append(item)
                if len(lines) >= 7:
                    return "\n".join(lines)
    return "\n".join(lines)


def shared_core_text(*, prefer_published: bool = False) -> str:
    """Render current approved shared rules, or the existing source pointer."""
    governance = core_baseline.governance_vault()
    if governance is None or not governance.is_dir():
        return ""
    path = _owned_path(governance)
    native = _native_core(governance) if prefer_published else []
    rules = (native or _owned_rules(path, governance)
             or _published_core(governance, include_native=not prefer_published)
             or _owned_rules(path.with_suffix(".previous.json"), governance))
    text = "\n".join(["## Epitype shared core", *rules])
    return (text if rules and len(text.encode("utf-8")) <= memspec.HOST_SYNC_REGION_CAP_BYTES
            else f"Shared core sources: `{governance.as_posix()}`")


def startup(workspaces: list[str], *, core: str | None = None) -> str:
    """Render the workspace index with optional already resolved shared context."""
    if core is None:
        core = shared_core_text()
    if not workspaces:
        return core
    options = memspec.config_options()
    governance = core_baseline.governance_vault(options)
    sections = [core] if core else []
    seen = set()
    for workspace in workspaces[:_MAX_WORKSPACES]:
        cwd, project = _project(workspace, options, governance)
        if project is None or project[1] in seen:
            continue
        root, vault = project
        seen.add(vault)
        index = _project_index(root, vault, cwd)
        if index:
            sections.append(index)
    return "\n\n".join(sections)


def lookup(workspace: str, term: str) -> dict:
    """Search the workspace and governance indexes. No vault is caller-selectable."""
    options = memspec.config_options()
    governance = core_baseline.governance_vault(options)
    cwd, project = _project(workspace, options, governance)
    results = []
    payload = {"workspace": str(cwd) if cwd is not None else None,
               "project": str(project[0]) if project else None, "results": results}
    if not isinstance(term, str) or not 0 < len(term.strip()) <= _MAX_TERM_CHARS:
        return payload
    vaults = [project[1]] if project else []
    if governance is not None and governance.is_dir():
        vaults.append(governance)
    for vault in vaults:
        try:
            # Direct lookups should see newly added cards inside the general
            # search grace window. The existing index writer only reopens changed cards.
            index = memsearch.build_index(vault, lock_timeout=0.0)
            if index.get("status") != "built":
                payload["incomplete"] = True
            matches = memsearch.query_index(vault, term)
            if matches.get("error"):
                payload["incomplete"] = True
            for hit in matches.get("results", ()):
                card = _current_card(vault, Path(hit["path"]), cwd if project else None,
                                     shared=vault == governance)
                if card:
                    results.append(card)
                    if len(results) == memspec.FTS_TOP_K:
                        return payload
        except (OSError, ValueError, sqlite3.Error):
            payload["incomplete"] = True
    return payload
