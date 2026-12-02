"""Bounded recognition of native transcript compaction completions."""

import json
from pathlib import Path
import re

from .hook_context import is_subagent_transcript


_TAIL_BYTES = 4 * 1024 * 1024
_CODEX_SCAN_BYTES = 16 * 1024 * 1024
_CODEX_CHUNK_BYTES = 64 * 1024
_CODEX_HEADER = re.compile(
    rb'^\{"timestamp":"[0-9TZ:.+\-]+","ordinal":[0-9]+,"type":"compacted","payload":\{'
)
_CODEX_METADATA = re.compile(
    rb',"window_number":[0-9]+,"first_window_id":"[a-fA-F0-9-]+",'
    rb'"previous_window_id":(?:"[a-fA-F0-9-]+"|null),"window_id":"[a-fA-F0-9-]+",'
    rb'"compaction_response_id":(?:"[a-zA-Z0-9_\-]+"|null)(?=[,}])'
)
_MARKERS = {"claude": b'"compact_boundary"', "codex": b'"compacted"'}


def _completion(record, host, session_id):
    if not isinstance(record, dict):
        return None
    if host == "claude":
        if (record.get("type") != "system"
                or record.get("subtype") != "compact_boundary"
                or record.get("isSidechain") is not False
                or not record.get("sessionId")
                or session_id and record["sessionId"] != session_id):
            return None
        stable_id = record.get("uuid")
        sequence = None
    else:
        payload = record.get("payload")
        if record.get("type") != "compacted" or not isinstance(payload, dict):
            return None
        stable_id = payload.get("window_id") or payload.get("compaction_response_id")
        sequence = payload.get("window_number")
        if type(sequence) is not int or sequence < 1:
            sequence = None
    if not isinstance(stable_id, str) or not stable_id.strip():
        return None
    return stable_id, sequence


def claude_continuation(transcript, since, end, session, anchor):
    """Verify the retired path's last native event and count its successors."""
    if type(since) is not int or since < 0 or not 0 < end - since <= 32 * 1024 * 1024:
        return None
    seen = set()
    with Path(transcript).open("rb") as stream:
        if since:
            stream.seek(since - 1)
            if stream.read(1) != b"\n":
                return None
        while stream.tell() < end:
            at = stream.tell()
            row = stream.readline(end - at)
            if not row.endswith(b"\n"):
                raise BlockingIOError("incomplete Claude transcript row")
            if _MARKERS["claude"] not in row:
                continue
            native = _completion(json.loads(row), "claude", session)
            if native is None:
                continue
            key = native[0]
            if not seen and key != anchor:
                return None
            if key not in seen:
                seen.add(key)
                last = key, at
    return (seen, *last) if seen else None


def _codex_completion(stream, since, end, diagnostics=None):
    """Scan from the watermark, keeping only one chunk and a metadata suffix."""
    start = max(0, since - 1)
    stream.seek(start)
    remaining = min(end - start, _CODEX_SCAN_BYTES)
    if since:
        at_boundary = stream.read(1) == b"\n"
        remaining -= 1
    else:
        at_boundary = True
    first_chunk = True
    native_header = False
    suffix = b""
    long_line = False
    while remaining > 0:
        chunk = stream.readline(min(remaining, _CODEX_CHUNK_BYTES))
        if not chunk:
            return None
        remaining -= len(chunk)
        complete = chunk.endswith(b"\n")
        if first_chunk:
            native_header = at_boundary and _CODEX_HEADER.match(chunk) is not None
            long_line = not complete
            first_chunk = False
        if at_boundary and (not long_line or native_header):
            suffix = (suffix + chunk)[-_CODEX_CHUNK_BYTES:]
        if not complete:
            continue
        if at_boundary and (not long_line or native_header):
            if long_line:
                completion = _codex_long_record(suffix)
            elif b'"compacted"' in suffix:
                try:
                    completion = _completion(json.loads(suffix), "codex", None)
                except (ValueError, RecursionError):
                    completion = None
            else:
                completion = None
            if native_header and long_line and completion is None and diagnostics is not None:
                diagnostics["native_format_unrecognized"] = True
            if completion is not None or native_header:
                return completion
        at_boundary = True
        first_chunk = True
        suffix = b""
    return None


def _codex_long_record(suffix):
    # A complete native envelope closes the payload and outer object. Parse
    # the independently bounded metadata suffix, never the replacement history.
    suffix = suffix.rstrip(b"\r\n")
    if not suffix.endswith(b"}}"):
        return None
    for match in _CODEX_METADATA.finditer(suffix):
        try:
            payload = json.loads(b"{" + suffix[match.start() + 1:-1])
        except (ValueError, RecursionError):
            continue
        return _completion({"type": "compacted", "payload": payload}, "codex", None)
    return None


def claude_instruction_receipt(transcript, since, session, boundary):
    """Only credit a native, main-session User attachment parented by this boundary."""
    from . import host_sync
    from .compact_core_text import matches_claude_user_contract
    if (type(since) is not int or since < 0 or not isinstance(session, str) or not session
            or not isinstance(boundary, str) or not boundary):
        return None
    try:
        with Path(transcript).open("rb") as stream:
            if since:
                stream.seek(since - 1)
                if stream.read(1) != b"\n":
                    return None
            chunk = stream.read(2 * 1024 * 1024)
    except OSError:
        return None
    parent = boundary.encode("utf-8")
    # A truncated final line provides no proof. Ordinary conversation content
    # may quote this record; only top-level native metadata is authoritative.
    for raw in chunk.split(b"\n")[:-1]:
        if parent not in raw or b'"instructions"' not in raw:
            continue
        try:
            row = json.loads(raw)
        except (ValueError, RecursionError):
            continue
        if not isinstance(row, dict):
            continue
        att = row.get("attachment")
        if (row.get("type") != "attachment" or row.get("isSidechain") is not False
                or row.get("sessionId") != session or row.get("parentUuid") != boundary
                or not isinstance(row.get("uuid"), str) or not row["uuid"]
                or not isinstance(att, dict) or att.get("type") != "instructions"
                or not isinstance(att.get("files"), list)):
            continue
        for item in att["files"]:
            if (isinstance(item, dict) and item.get("type") == "User"
                    and isinstance(item.get("path"), str)
                    and Path(item["path"]) == host_sync.host_path("claude")
                    and matches_claude_user_contract(item.get("content"))):
                return row["uuid"]
    return None


def recent_boundary(transcript, host, *, since=None, session_id=None, diagnostics=None):
    """Return a complete main-thread (native ID, window number or None).

    Pass the transcript's byte length captured before this compaction as
    `since`. A record must start at or beyond this watermark. Without the
    watermark return None, since a prior completion can still be at the tail
    when the current completion is not yet persisted. Callers should
    deduplicate by transcript identity and native event ID.

    The Codex window number is metadata for this window, not a count of
    verified completions. Codex pairs the first native completion with its
    watermark, independently of later tail traffic. Claude uses a bounded
    recent tail. A partial record or a completion outside the read bounds
    remains unconfirmed.
    """
    if host not in _MARKERS or type(since) is not int or since < 0:
        return None
    try:
        path = Path(transcript)
        if is_subagent_transcript(str(path)):
            return None
        with path.open("rb") as stream:
            end = stream.seek(0, 2)
            if host == "codex":
                return _codex_completion(stream, since, end, diagnostics)
            start = max(end - _TAIL_BYTES, since)
            if start >= end:
                return None
            # Read one preceding byte to tell a line boundary from a sliced row.
            offset = max(0, start - 1)
            stream.seek(offset)
            tail = stream.read(end - offset)
    except (OSError, TypeError, ValueError):
        return None

    first = start - offset
    if first and not tail.startswith(b"\n"):
        first = tail.find(b"\n") + 1
    right = tail.rfind(b"\n")
    while right >= first:
        left = tail.rfind(b"\n", first, right) + 1
        left = max(left, first)
        if tail.find(_MARKERS[host], left, right) != -1:
            try:
                record = json.loads(tail[left:right])
                completion = _completion(record, host, session_id)
            except (ValueError, RecursionError):
                completion = None
            if completion is not None:
                return completion
        right = left - 1
    return None
