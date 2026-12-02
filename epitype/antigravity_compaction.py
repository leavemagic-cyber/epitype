"""Inspect a bounded slice of a native Antigravity transcript on demand."""

import argparse
import json
from pathlib import Path


_MAX_BYTES = 256 * 1024
_TRANSCRIPT_NAMES = {"transcript.jsonl", "transcript_full.jsonl"}
_CHECKPOINT_TYPES = {"CHECKPOINT", "COMPACTION"}


def diagnose(path: Path) -> dict:
    """Report candidate rows, which do not establish a completed root checkpoint."""
    result = {
        "status": "unverified",
        "tail_only": False,
        "rows": 0,
        "checkpoint_done_candidates": 0,
    }
    if path.name not in _TRANSCRIPT_NAMES:
        return {**result, "status": "unsupported-file"}
    try:
        with path.open("rb") as transcript:
            end = transcript.seek(0, 2)
            start = max(0, end - _MAX_BYTES)
            transcript.seek(max(0, start - 1))
            on_boundary = not start or transcript.read(1) == b"\n"
            data = transcript.read(end - start)
    except OSError:
        return {**result, "status": "unavailable"}

    result["tail_only"] = bool(start)
    lines = data.split(b"\n")
    if not on_boundary:
        lines = lines[1:]
    # An active writer can leave an incomplete or uncommitted final row.
    indices = set()
    for line in lines[:-1]:
        try:
            row = json.loads(line)
        except (UnicodeError, ValueError, RecursionError):
            continue
        if not isinstance(row, dict):
            continue
        kind, status, index = (row.get(key) for key in ("type", "status", "step_index"))
        if not isinstance(kind, str) or not isinstance(status, str):
            continue
        if type(index) is not int or index < 0:
            continue
        result["rows"] += 1
        if kind in _CHECKPOINT_TYPES and status == "DONE":
            indices.add(index)
    result["checkpoint_done_candidates"] = len(indices)
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("transcript", type=Path)
    args = parser.parse_args()
    result = diagnose(args.transcript)
    print(json.dumps(result, sort_keys=True))
    return 0 if result["status"] == "unverified" else 1


if __name__ == "__main__":
    raise SystemExit(main())
