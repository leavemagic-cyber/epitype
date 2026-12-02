"""Count native main-session completions and acknowledge reminders after output."""

import json
import os
from pathlib import Path
import time

from . import hook_context, memspec


def _strip_extended_prefix(transcript):
    # Windows hosts can spell the same open file with or without the extended prefix.
    if transcript.startswith("\\\\?\\UNC\\"):
        transcript = "\\\\" + transcript[8:]
    elif transcript.startswith("\\\\?\\"):
        transcript = transcript[4:]
    return transcript


def _state_context(event):
    session = event.get("session_id") or event.get("sessionId")
    transcript = event.get("transcript_path")
    if not session or not isinstance(transcript, str) or not os.path.isabs(transcript):
        return None, event
    transcript = _strip_extended_prefix(os.path.normpath(transcript))
    lexical_event = {**event, "transcript_path": transcript}
    resolved_event = lexical_event
    # Match the recovery map, which records the resolved path while the file exists.
    if os.name == "nt" and "~" in transcript:
        try:
            resolved = _strip_extended_prefix(os.fspath(Path(transcript).resolve()))
            if resolved != transcript:
                resolved_event = {**event, "transcript_path": resolved}
        except (OSError, RuntimeError):
            pass
    if hook_context.event_host(resolved_event) not in memspec.HOST_SYNC_FILES:
        return None, event
    directory = Path.home() / ".epitype" / "compact-cadence"
    state = directory / (hook_context.identity(resolved_event) + ".json")
    if (resolved_event is not lexical_event and not state.is_file()
            and hook_context.event_host(lexical_event) == hook_context.event_host(resolved_event)):
        legacy = directory / (hook_context.identity(lexical_event) + ".json")
        if legacy.is_file():
            return legacy, resolved_event
    return state, resolved_event


def _state(event):
    return _state_context(event)[0]


def _read(path):
    if not path.exists():
        return {"count": 0}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or type(data.get("count")) is not int or data["count"] < 0:
        raise ValueError("invalid compact cadence state")
    return data


def _save(path, data):
    from .host_sync import atomic_write
    atomic_write(path, json.dumps(data, separators=(",", ":")).encode("utf-8"))
    pending = path.with_suffix(".pending")
    if data.get("waiting") is not None or data.get("due"):
        pending.touch()
    else:
        pending.unlink(missing_ok=True)


def _confirm(event, data):
    offset = data.get("waiting")
    if offset is None:
        return
    transcript = Path(event["transcript_path"])
    end = transcript.stat().st_size
    if data.get("checked_size") == end:
        return
    data["checked_size"] = end
    from .compact_boundary import recent_boundary
    diagnostics = {}
    native = recent_boundary(transcript, hook_context.event_host(event), since=offset,
                             session_id=event.get("session_id") or event.get("sessionId"),
                             diagnostics=diagnostics)
    if diagnostics.get("native_format_unrecognized"):
        # The complete row is already on disk. Retrying this format cannot establish an ID.
        data.update(waiting=None, unrecognized_native_offset=offset, unconfirmed_offset=None)
        return
    if native is None:
        # Allow late persistence, but never keep searching an ordinary conversation
        # for an unrecognised or discarded event.
        data["probes"] = data.get("probes", 0) + 1
        if data["probes"] >= 4:
            data.update(waiting=None, unconfirmed_offset=offset)
        return
    boundary_id, native_window = native
    if boundary_id != data.get("boundary_id"):
        data["count"] += 1
        if data["count"] % 2 == 0:
            data["due"] = data["count"]
            data["due_boundary"] = boundary_id
            data.pop("required_space", None)
        data.update(boundary_id=boundary_id, native_window=native_window)
    data.update(completed_offset=offset, waiting=None)


def _continue_claude(vault, event, data, end):
    """Only the cadence follows proven history. Receipts stay with their path."""
    if hook_context.event_host(event) != "claude" or data.get("waiting") is not None or data.get("due"):
        return
    from .compact_boundary import claude_continuation
    from .compact_map import previous_claude_transcripts
    session = event.get("session_id") or event.get("sessionId")
    transcript = event["transcript_path"]
    agreed = {}
    retry = False
    try:
        for old in previous_claude_transcripts(vault, session, transcript, not data.get("lineage_checked")):
            try:
                old.stat()
            except FileNotFoundError:
                pass
            else:
                # An active copy stays independent. A move can finish between compactions.
                retry = True
                continue
            state = _state({**event, "transcript_path": os.fspath(old)})
            prior = _read(state)
            since = prior.get("completed_offset")
            if (prior.get("host") != "claude" or prior.get("session") != session
                    or _state({**event, "transcript_path": prior.get("transcript")}) != state
                    or not prior.get("boundary_id")):
                continue
            if prior.get("waiting") is not None or prior.get("due"):
                retry = True
                continue
            proof = claude_continuation(transcript, since, end, session, prior["boundary_id"])
            if proof is None:
                continue
            seen, last, at = proof
            current_offset = data.get("completed_offset")
            if type(current_offset) is int and current_offset >= since and data.get("boundary_id") not in seen:
                continue
            agreed[prior["count"] + len(seen) - 1, last, at] = prior["boundary_id"]
    except (OSError, ValueError, RecursionError):
        data["lineage_checked"] = False
        return
    data["lineage_checked"] = not retry
    if not retry and len(agreed) == 1:
        (count, last, at), source = next(iter(agreed.items()))
        if count > data["count"]:
            # Resume at the next true even ordinal, even if the split produced a
            # receipt one event earlier. Past receipts must describe the actual output.
            if last != data.get("boundary_id"):
                data.update(boundary_id=last, completed_offset=at, native_window=None)
            data.update(count=count, continued_from=source)


def _promote_legacy(path, event):
    canonical = _state(event)
    if canonical is None or canonical == path:
        return path
    with memspec.file_lock(canonical, 0.2) as locked:
        if not locked:
            return None
        with memspec.file_lock(path, 0.2) as locked:
            if not locked:
                return None
            if canonical.is_file():
                return canonical
            data = _read(path)
            prior = data.get("transcript")
            session = event.get("session_id") or event.get("sessionId")
            if (data.get("host") != hook_context.event_host(event) or data.get("session") != session
                    or not isinstance(prior, str) or not os.path.isabs(prior)):
                return canonical
            prior_event = {**event, "transcript_path": _strip_extended_prefix(os.path.normpath(prior))}
            if (path.stem != hook_context.identity(prior_event)
                    or not Path(prior).samefile(event["transcript_path"])):
                return canonical
            data["transcript"] = event["transcript_path"]
            _save(canonical, data)
            path.with_suffix(".pending").unlink(missing_ok=True)
            path.unlink(missing_ok=True)
    return canonical


def prepare(vault, event):
    """Keep a watermark. An attempted, cancelled or child compaction never counts."""
    path, resolved_event = _state_context(event)
    if path is None or hook_context.is_subagent(event) or hook_context.is_subagent(resolved_event):
        return
    if "~" in event["transcript_path"] and resolved_event["transcript_path"] != event["transcript_path"]:
        path = _promote_legacy(path, resolved_event)
        if path is None:
            return
    event = resolved_event
    path.parent.mkdir(parents=True, exist_ok=True)
    with memspec.file_lock(path, 0.2) as held:
        if held:
            data = _read(path)
            missed = data.get("unconfirmed_offset")
            if missed is not None and missed == data.get("offset") and data.get("waiting") is None:
                # One last read at the original watermark before starting the next
                # cycle. The completion may have been persisted after all late probes.
                data.update(waiting=missed, checked_size=None, probes=0)
            _confirm(event, data)
            offset = Path(event["transcript_path"]).stat().st_size
            _continue_claude(vault, event, data, offset)
            if offset != data.get("offset"):
                data.update(waiting=offset, checked_size=None, probes=0)
            data.update(offset=offset, vault=os.fspath(vault), transcript=event["transcript_path"],
                        host=hook_context.event_host(event), session=event.get("session_id") or event.get("sessionId"))
            _save(path, data)


def _receipt(path, data, event, trace):
    before = data.copy()
    _confirm(event, data)
    trace["core_count"] = data["count"]
    if data.get("unrecognized_native_offset") is not None and data["unrecognized_native_offset"] == data.get("offset"):
        trace["core_cadence"] = "native-format-unrecognized"
    if (data.get("due") and data.get("host") == "claude"
            and data.get("due_boundary") == data.get("boundary_id")):
        from .compact_boundary import claude_instruction_receipt
        receipt = claude_instruction_receipt(event["transcript_path"], data.get("completed_offset"),
                                             data.get("session"), data.get("due_boundary"))
        if receipt:
            data.update(native_count=data.pop("due"), native_boundary=data.pop("due_boundary"),
                        native_attachment=receipt)
            trace["core_cadence"] = "native-current-contract"
    if data != before:
        _save(path, data)
    if data.get("due"):
        return path, data
    if data.get("waiting") is not None:
        trace["core_cadence"] = "awaiting-native-boundary"
    return None


def due(vault, event, locks, trace):
    """The recovery callback is the first delivery opportunity, not a completion by itself."""
    path, resolved_event = _state_context(event)
    if event.get("source") != "compact" or path is None or not path.is_file():
        return None
    if (hook_context.is_subagent(event) or hook_context.is_subagent(resolved_event)
            or not locks.enter_context(memspec.file_lock(path, 0.2))):
        return None
    event = resolved_event
    data = _read(path)
    offset = data.get("offset")
    if offset is None or Path(event["transcript_path"]).stat().st_size < offset:
        return None
    if offset == data.get("unconfirmed_offset") and offset != data.get("completed_offset"):
        # A real post-compact callback can arrive after speculative pre-event probes.
        data.update(waiting=offset, probes=0, checked_size=None, unconfirmed_offset=None)
        _save(path, data)
    return _receipt(path, data, event, trace)


def late_output(event, hook_name, value, config, locks, trace=None):
    """Handle late transcript persistence only while this exact session has a pending marker."""
    if value is not None and not isinstance(value, dict):
        return value, None
    existing = (value or {}).get("hookSpecificOutput", {})
    if (not isinstance(existing, dict) or (value or {}).get("decision") == "block"
            or (value or {}).get("continue") is False):
        return value, None
    if existing.get("permissionDecision") in ("deny", "ask") or existing.get("hookEventName", hook_name) != hook_name:
        return value, None
    try:
        path, resolved_event = _state_context(event)
        if path is None or not path.with_suffix(".pending").is_file():
            return value, None
        if (not config or hook_context.is_subagent(event) or hook_context.is_subagent(resolved_event)
                or not locks.enter_context(memspec.file_lock(path, 0.2))):
            return value, None
        event = resolved_event
        data = _read(path)
        receipt = _receipt(path, data, event, trace if trace is not None else {})
        if receipt is None:
            return value, None
        previous = existing.get("additionalContext", "")
        if not isinstance(previous, str):
            return value, None
        budget = config[memspec.CONFIG_BUDGET_BYTES_FIELD]
        available = budget - len(previous.encode("utf-8")) - bool(previous)
        if available < data.get("required_space", 1):
            return value, None
        from .compact_core_text import reminder_text
        line = reminder_text(hook_context.event_host(event), Path(data["vault"]))
        if not line:
            data["missing_source_count"] = data.pop("due")
            _save(path, data)
            return value, None
        line_size = len(line.encode("utf-8"))
        if available < line_size:
            data["required_space"] = line_size
            _save(path, data)
            return value, None
        context = "\n".join(filter(None, (previous, line)))
        result = {**(value or {}), "hookSpecificOutput": {
            **existing, "hookEventName": hook_name, "additionalContext": context}}
        size = len(json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        if size > memspec.HOOK_MAX_OUTPUT_BYTES:
            return value, None
        return result, receipt
    except (OSError, ValueError, KeyError):
        return value, None


def emitted(path, data):
    """Local stdout was flushed. Host receipt and model compliance require separate evidence."""
    data["emitted_count"] = data.pop("due")
    data["emitted_boundary"] = data.pop("due_boundary", None)
    data["emitted_at"] = time.time()
    _save(path, data)
