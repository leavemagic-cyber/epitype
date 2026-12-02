"""A small reminder backed by the rules the host is actually loading."""

from collections import Counter
import json
from pathlib import Path
import re

from . import core_gen, host_sync, memspec, rule_pipeline, rule_provenance


MAX_REMINDER_BYTES = 1200
_MAX_CONTRACT_BYTES = 64 * 1024
_MAX_CARD_BYTES = 24 * 1024
_MAX_CARD_READS = 32
_MAX_ENTRY_BYTES = 144
_CORE_ID = re.compile(r"^(CORE-([0-9]{1,4}))\.(?:\s|$)")
_ENTRY = re.compile(r"^(?:- |[0-9]+\. )(\S.*)$")
_HEADINGS = (memspec.CORE_GEN_FLOOR_HEADING, memspec.CORE_GEN_RESIDENT_HEADING,
             memspec.CORE_GEN_HOST_HEADING)
_HAN = re.compile(r"[\u3400-\u9fff\U00020000-\U0003134f]")
_ANNOTATIONS = ("AI 整理：", "Owner 原話", "卡片記載作者：", "Recorded author: ",
                "適用：", "Applies: ", "現行內容已審 REVIEWED", "UNVERIFIED：",
                memspec.CORE_GEN_LEGACY_SOURCE, memspec.CORE_GEN_VERIFIED_SOURCE)


def _read_utf8(path, cap):
    try:
        with path.open("rb") as stream:
            data = stream.read(cap + 1)
        if len(data) <= cap:
            return data.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
    except (OSError, UnicodeError):
        return None
    return None


def _entries(block):
    """Separate generated list entries from headings and free-standing notes."""
    visible = False
    entry = []
    for line in block.splitlines():
        item = _ENTRY.match(line) if visible else None
        if item or line.startswith(("#", "<!--")):
            if entry:
                yield tuple(entry)
                entry = []
        if line.startswith("## "):
            visible = line in _HEADINGS
        if item:
            entry = [item[1]]
        elif entry and line.strip():
            entry.append(line)
    if entry:
        yield tuple(entry)


def _description(path, entry, host):
    if path.is_symlink():
        return None
    raw = _read_utf8(path, _MAX_CARD_BYTES)
    if raw is None:
        return None
    fields, problem = memspec.frontmatter_text(raw)
    if (problem or fields.get(memspec.NAME_FIELD) != path.stem
            or fields.get(memspec.DECISION_STATUS_FIELD) != memspec.ACTIVE_DECISION_STATUS
            or fields.get(memspec.SUPERSEDED_BY_FIELD)
            or fields.get(memspec.RULE_LAYER_FIELD) not in memspec.RULE_GENERATED_LAYERS
            or not memspec.card_is_current(fields)):
        return None
    front_lines, _closing = memspec.split_frontmatter(raw)
    hosts = memspec.sequence_items(front_lines or (), memspec.RULE_HOSTS_FIELD)
    if hosts and host not in hosts:
        return None
    rule_lines = tuple(fields.get(memspec.RULE_TEXT_FIELD, "").splitlines())
    if not rule_lines or entry[:len(rule_lines)] != rule_lines:
        return None
    # Accept renderer annotations as trailing lines, but reject a different
    # source path or any extra unrecognized wording under the same CORE number.
    if any(not line.startswith(_ANNOTATIONS) for line in entry[len(rule_lines):]):
        return None
    try:
        document = json.loads(fields.get(rule_provenance.FIELD, ""))
        binding = document.get("payload_binding", {})
        # The renderer's whole-rule hash excludes the description. The review's
        # field hashes detect an edit to it even when the generated text matches.
        if (document.get("text") != "\n".join(rule_lines) or rule_pipeline.expired(document)
                or binding.get("version") != 2 or binding.get("parts_version") != rule_pipeline.PARTS_VERSION
                or rule_pipeline.payload_issues(document, raw)
                or binding.get("parts") != rule_pipeline.payload_parts(raw, document)):
            return None
    except (AttributeError, TypeError, ValueError):
        return None
    description = fields.get(memspec.DESCRIPTION_FIELD, "").strip()
    if description and description.isprintable() and len(description.encode("utf-8")) <= _MAX_ENTRY_BYTES:
        return description
    return None


def _action_sentence(body, description):
    """Spend extra space on brief labels, preserving whole source sentences."""
    if _HAN.search(description):
        if len(description) > 9:
            return None
        for match in re.finditer(r"[。！？]", body):
            sentence = body[:match.end()]
            if all(sentence.count(left) == sentence.count(right)
                   for left, right in ("「」", "『』", "（）", "()", "【】", "“”")):
                return sentence
    elif len(description.split()) <= 4 and body.endswith((".", "!", "?")):
        # A short full line avoids treating an abbreviation as a sentence end.
        return body
    return None


def matches_claude_user_contract(content):
    """Claude removes HTML comments when it attaches its user instruction file."""
    if not isinstance(content, str) or not content.strip():
        return False
    current = _read_utf8(host_sync.host_path("claude"), _MAX_CONTRACT_BYTES)
    if not current:
        return False
    try:
        region = host_sync.split_region(current, *memspec.HOST_SYNC_MARKERS[memspec.HOST_SYNC_RULES_REGION])
    except ValueError:
        return False
    if not region or not region[1].strip():
        return False
    visible = re.sub(r"<!--.*?-->", "", current, flags=re.DOTALL)
    return ([line for line in visible.splitlines() if line.strip()]
            == [line for line in content.splitlines() if line.strip()])


def reminder_text(host, governance_vault):
    """Return a UTF-8-bounded prompt from the current host contract, or None."""
    if host not in memspec.HOST_SYNC_FILES:
        return None
    contract = _read_utf8(host_sync.host_path(host), _MAX_CONTRACT_BYTES)
    if contract is None:
        return None
    region = memspec.HOST_SYNC_RULES_REGION
    try:
        parts = host_sync.split_region(contract, *memspec.HOST_SYNC_MARKERS[region])
        if parts is None:
            parts = host_sync.split_region(contract, *memspec.HOST_SYNC_LEGACY_MARKERS[region])
        if parts is None or not parts[1].strip():
            return None
        entries = [(entry, _CORE_ID.match(entry[0]))
                   for entry in _entries(core_gen.host_view(parts[1], host))]
    except ValueError:
        return None

    source = "~/" + "/".join(memspec.HOST_SYNC_FILES[host])
    chinese = any(_HAN.search(entry[0]) for entry, _ in entries) or not entries and bool(_HAN.search(parts[1]))
    if chinese:
        heading = f"壓縮後核心通則（完整條文與適用條件見 {source}）"
        pointer = "見正本"
        omitted = "其餘條文請讀正本。"
    else:
        heading = f"Core rules after compaction (full text and scope in {source})"
        pointer = "see contract"
        omitted = "Read the contract for other rules."

    counts = Counter(match[1] for _, match in entries if match)
    vault = Path(governance_vault) if governance_vault is not None else None
    lines = [heading]
    expansions = []
    remaining = MAX_REMINDER_BYTES - len(f"{heading}\n{omitted}".encode("utf-8"))
    reads = 0
    incomplete = not entries
    for entry, match in entries:
        label = None
        if match and counts[match[1]] == 1:
            if vault is not None and reads < _MAX_CARD_READS:
                reads += 1
                label = _description(vault / f"rule-core-{match[2]}-english.md", entry, host)
            line = f"- {match[1]} {label or pointer}"
        elif not match and len(entry) == 1 and len(entry[0].encode("utf-8")) <= _MAX_ENTRY_BYTES:
            line = f"- {entry[0]}"
        else:
            incomplete = True
            continue
        size = len(f"\n{line}".encode("utf-8"))
        if size <= remaining:
            lines.append(line)
            remaining -= size
            sentence = _action_sentence(entry[0][match.end():], label) if label else None
            if sentence and len(sentence.encode("utf-8")) <= _MAX_ENTRY_BYTES:
                expanded = f"- {match[1]} {sentence}"
                extra = len(expanded.encode("utf-8")) - (size - 1)
                if extra > 0:
                    expansions.append((len(lines) - 1, expanded, extra))
        else:
            incomplete = True
    if incomplete:
        lines.append(omitted)
    else:
        remaining += len(f"\n{omitted}".encode("utf-8"))
    for index, expanded, extra in expansions:
        if extra <= remaining:
            lines[index] = expanded
            remaining -= extra
    return "\n".join(lines)
