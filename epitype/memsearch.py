import sys; [getattr(stream, "reconfigure", lambda **_: None)(encoding="utf-8", errors="replace") for stream in (sys.stdout, sys.stderr)]  # cp950 主控台先轉 UTF-8，避免繁中輸出在程式進入點就中斷。
"""Epitype 記憶卡的本機 FTS5 全文與別名搜尋器。"""

import json
from difflib import SequenceMatcher
from functools import lru_cache
import os
from pathlib import Path
import posixpath
import re
import sqlite3
import stat
import time
import unicodedata

try:
    from . import cardscan, memspec
except ImportError:  # Direct script execution keeps the U1 CLI contract.
    import cardscan
    import memspec


# 2026-09-01 實測事故：雙語卡別名未進索引，導致同義詞檢索三連空手；規則：
# name/description/aliases/scope 必須和本文一起成為可搜尋欄，且別名欄名只認
# memspec 正本。
_SEARCH_FRONT_FIELDS = ("name", "description", memspec.ALIASES_FIELD, memspec.SCOPE_FIELD)
_FRONT_FIELDS = _SEARCH_FRONT_FIELDS + (
    memspec.DECISION_STATUS_FIELD,
    memspec.SUPERSEDED_BY_FIELD,
    "current_decision_at", "last_verified_at",
    memspec.OWNER_QUOTE_FIELD,
)
_ALL_FIELDS = _SEARCH_FRONT_FIELDS + ("body",)
# 卡的身分欄：一個切詞碰到這裡，講的是這張卡是什麼；碰到描述或本文只是提到。
_IDENTITY_FIELDS = ("name", memspec.ALIASES_FIELD)
_DB_FIELDS = {
    "name": "name",
    "description": "description",
    memspec.ALIASES_FIELD: "fm_aliases",
    memspec.SCOPE_FIELD: "fm_scope",
    memspec.DECISION_STATUS_FIELD: memspec.DECISION_STATUS_FIELD,
    memspec.SUPERSEDED_BY_FIELD: memspec.SUPERSEDED_BY_FIELD,
    "body": "body",
}
_CJK_RANGE = "\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U0002fa1f"
_CJK_RUN = re.compile(f"[{_CJK_RANGE}]+")
# CJK punctuation separates prose from identifiers; ASCII punctuation may belong
# to technical names such as node:fs, C++, --dry-run, or a path.
_RECALL_PART = re.compile(f"[{_CJK_RANGE}]+|[^\\s{_CJK_RANGE}，。！？：；、「」『』（）【】]+")
# Trigram FTS cannot match two-codepoint terms. A private-use prefix makes CJK
# bigrams indexable while the cards table and returned hit fields stay raw.
_CJK_BIGRAM_PREFIX = "\ue000"
# One Latin letter written against a CJK word names one thing: C槽, D 槽, A股.
# Split into parts, the lone letter was dropped and the CJK side often fell to
# the particle filter, so 「為什麼c槽又被你塞滿」 searched only 緊急/處理
# (2026-11-12: the C-drive lessons were never recalled). Indexed and searched
# as one lowercase token, with or without a space.
_MIXED_PAIR = re.compile(f"(?<![0-9A-Za-z])([A-Za-z]) ?([{_CJK_RANGE}])")
_MIXED_TERM = re.compile(f"[a-z][{_CJK_RANGE}]")
_FTS_FORMAT_KEY = "fts_format"
_FTS_FORMAT_VERSION = "11"
_CURRENT_DECISION_GUIDANCE = "此題現行決定="


def _db_path(vault):
    return vault / memspec.FTS_DB_PATH


def _legacy_db_path(vault):
    return vault / memspec.FTS_LEGACY_DB_PATH


def _resolve_vault(vault):
    resolved = Path(vault).resolve()
    if not resolved.exists():
        raise FileNotFoundError(f"vault path does not exist: {resolved}")
    if not resolved.is_dir():
        raise NotADirectoryError(f"vault path is not a directory: {resolved}")
    return resolved


def _read_connection(db_path):
    return sqlite3.connect(
        db_path.resolve().as_uri() + "?mode=ro",
        uri=True,
        timeout=5.0,
    )


def _index_warnings(vault):
    current_directory = _db_path(vault).parent
    legacy_directory = _legacy_db_path(vault).parent
    if current_directory.exists() and legacy_directory.exists():
        return [
            f"Epitype used {current_directory}; legacy index directory "
            f"{legacy_directory} can be deleted after verification."
        ]
    return []


def _migrate_legacy_index(vault):
    current_directory = _db_path(vault).parent
    legacy_directory = _legacy_db_path(vault).parent
    migrated_from = None
    if legacy_directory.is_dir() and not current_directory.exists():
        try:
            os.replace(legacy_directory, current_directory)
            migrated_from = str(legacy_directory)
        except FileNotFoundError:
            # Another builder may have completed the same atomic directory move.
            pass
    return migrated_from


def _read_db_path(vault):
    current_db = _db_path(vault)
    current_directory = current_db.parent
    legacy_db = _legacy_db_path(vault)
    legacy_directory = legacy_db.parent
    if current_db.is_file():
        return current_db, False
    if current_directory.exists() or not legacy_db.is_file():
        return current_db, False
    try:
        os.replace(legacy_directory, current_directory)
    except OSError:
        # A locked or permission-blocked directory move must not turn a valid
        # legacy snapshot into silent no-index. Read it in place for this call.
        if current_db.is_file():
            return current_db, False
        if legacy_db.is_file():
            return legacy_db, True
    return current_db, False


def _no_index_result(vault):
    guidance = (
        "This directory has no Epitype index. Run "
        "`python epitype/memsearch.py build <vault>` first."
    )
    if _legacy_db_path(vault).is_file() and not _db_path(vault).exists():
        guidance += " Build will migrate and reuse the detected legacy index."
    payload = {
        "error": "no-index",
        "message": "This directory has no Epitype index.",
        "vault": str(vault),
        "guidance": guidance,
    }
    warnings = _index_warnings(vault)
    if warnings:
        payload["warnings"] = warnings
    return payload


def _scalar(raw):
    return memspec.parse_scalar(raw)[0]


def _alias_values(raw):
    value = raw.strip()
    if value.startswith("[") and "]" in value:
        value = value[1:value.rfind("]")]
        try:
            return [_scalar(item) for item in _alias_items(value) if item.strip()]
        except ValueError:
            pass
    scalar = _scalar(value)
    return [scalar] if scalar else []


def _alias_items(value):
    """Split flow aliases without stripping quotes before the scalar parser."""
    items, current = [], []
    quote, escaped = None, False
    for character in value:
        if quote is not None:
            current.append(character)
            if escaped:
                escaped = False
            elif character == "\\" and quote == '"':
                escaped = True
            elif character == quote:
                quote = None
        elif character in ('"', "'") and not "".join(current).strip():
            quote = character
            current.append(character)
        elif character == ",":
            items.append("".join(current).strip())
            current = []
        else:
            current.append(character)
    if quote is not None:
        raise ValueError("unterminated quoted alias")
    return items + ["".join(current).strip()]


def _parse_frontmatter(text, closed=True):
    fields = {field: "" for field in _FRONT_FIELDS}
    aliases = []
    list_key = None
    block_key = None
    block_style = None
    block_lines = []

    seen = set()

    def flush_block():
        nonlocal block_key, block_style, block_lines
        if block_key:
            fields[block_key] = memspec.join_block_scalar(block_style, block_lines)
        block_key = None
        block_style = None
        block_lines = []

    # 這裡自己切行（索引只讀檔頭），所以宿主包進 `metadata:` 的欄位要自己攤回頂層；
    # 不攤的話 status／superseded_by 在索引裡是空的，被取代的卡照樣被喚回。
    # 沒收尾的檔頭不攤（跟 memspec.frontmatter_layout 同一條）：那份「檔頭」一路吃到
    # 檔尾，內文裡長得像 `metadata:` 區塊的文字不該因此變成欄位。
    lines = text.splitlines()
    if closed:
        lines = memspec.hoist_metadata_fields(lines)[0]
    for line in lines:
        stripped = line.strip()
        is_top_level = line == line.lstrip() and ":" in line
        if is_top_level:
            flush_block()
            key, raw = line.split(":", 1)
            key = key.strip()
            list_key = None
            if key not in _FRONT_FIELDS:
                continue
            if key == memspec.ALIASES_FIELD:
                aliases.extend(_alias_values(raw))
                if not raw.strip():
                    list_key = key
                continue
            # A duplicated key keeps its first value, as the lints do; the
            # index must not call a card superseded that the lint calls active.
            if key in seen:
                continue
            seen.add(key)
            if raw.strip() in memspec.BLOCK_SCALAR_STYLES:
                block_key, block_style = key, raw.strip()
            else:
                fields[key] = _scalar(raw)
            continue
        if block_key and (line.startswith(" ") or line.startswith("\t")):
            block_lines.append(stripped)
            continue
        if ":" in stripped and not stripped.startswith("-"):
            # 縮排的鍵。同義詞清單放在哪一層，意思都一樣。只認頂層的後果不是「這次搜不到」，
            # 是**下一次索引重建時那張卡的別名整組消失**：卡還在、內容還在、用別名就是找
            # 不到，而且沒有任何訊號。`metadata:` 底下的已經在上面攤回頂層；這裡接的是掛在
            # 別的鍵底下、以及頂層另有一份時被留在 `metadata:` 裡的那一份。
            # 武裝欄位不比照放寬：`forbidden` 掛在 `metadata` 以外的鍵底下就真的不是同一
            # 件事，體檢判它 FAIL 是刻意的。這裡放寬的只有這一個純檢索用的鍵。
            # 沒收尾的檔頭裡，縮排的鍵一律不算：那可能已經是內文。
            nested_key = stripped.split(":", 1)[0].strip()
            if closed and nested_key == memspec.ALIASES_FIELD:
                raw = stripped.split(":", 1)[1]
                try:
                    aliases.extend(_alias_values(raw))
                except ValueError:
                    # 寫壞的行列式別名照舊整行忽略——這條路徑以前根本不讀它，
                    # 現在讀了卻讓整張卡解析失敗的話，這個修法會比原本的缺陷更糟。
                    pass
                list_key = memspec.ALIASES_FIELD if not raw.strip() else None
            else:
                # 另一個鍵開始了，前一組別名就此結束——不然它底下的 `- 項目` 會被收成別名。
                list_key = None
            continue
        if list_key == memspec.ALIASES_FIELD and stripped.startswith("-"):
            item = _scalar(stripped[1:])
            if item:
                aliases.append(item)

    flush_block()
    fields[memspec.ALIASES_FIELD] = "\n".join(dict.fromkeys(aliases))
    return fields


def _read_card(path):
    with path.open("rb") as stream:
        first = stream.readline()
        if first.startswith(b"\xef\xbb\xbf"):
            first = first[3:]
        frontmatter = b""
        closed = False
        has_frontmatter = first.strip() == b"---"
        if has_frontmatter:
            chunks = []
            for line in stream:
                if line.strip() in (b"---", b"..."):
                    closed = True
                    break
                chunks.append(line)
            frontmatter = b"".join(chunks)
            body = stream.read(memspec.FTS_BODY_SCAN_BYTES)
        else:
            body = (first + stream.read(max(0, memspec.FTS_BODY_SCAN_BYTES - len(first))))[
                :memspec.FTS_BODY_SCAN_BYTES
            ]
    fields = _parse_frontmatter(frontmatter.decode("utf-8", errors="replace"), closed=closed)
    fields["body"] = body.decode("utf-8", errors="replace")
    fields["frontmatter_closed"] = closed
    fields["is_card"] = has_frontmatter and bool(
        fields["name"].strip() or fields["description"].strip()
    )
    return fields


def card_files(vault):
    """Public view of the card scan so other lints share one privacy filter."""
    return cardscan.card_files(vault)


_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)


def _is_link(entry, info):
    # A Windows junction is not a symlink to os.DirEntry; the reparse attribute
    # from the directory listing catches both without resolving anything.
    return entry.is_symlink() or bool(getattr(info, "st_file_attributes", 0) & _REPARSE_POINT)


def _scan_vault(vault):
    """Every card-shaped file as (vault-relative posix path, path, mtime_ns, size).

    A vault is a privacy boundary: symlinks, Windows junctions, and private paths
    are neither entered nor listed, except the named captured-event draft lane.
    This search-only exception never changes cardscan's execution inventory, so a link-shaped
    entry cannot make files outside the vault searchable. Links are recognised
    from the directory entry itself; nothing is resolved (2026-09-04 regression:
    resolving every entry cost 4 s per hook on a loaded machine)."""
    found = []
    pending = [(os.fspath(vault), "")]
    while pending:
        directory, prefix = pending.pop()
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    name = entry.name
                    relative = prefix + name
                    capture_lane = relative in ("_drafts", "_drafts/captured_pending")
                    if name.startswith(("_", ".")) and not capture_lane:
                        continue
                    if prefix == "_drafts/" and not capture_lane:
                        continue
                    try:
                        info = entry.stat(follow_symlinks=False)
                        if _is_link(entry, info):
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            pending.append((entry.path, prefix + name + "/"))
                            continue
                        if not entry.is_file(follow_symlinks=False):
                            continue
                    except OSError:
                        continue
                    if not name.lower().endswith(".md") or name == memspec.MEMORY_INDEX_FILENAME:
                        continue
                    found.append((prefix + name, Path(entry.path), info.st_mtime_ns, info.st_size))
        except OSError:
            continue
    found.sort(key=lambda item: item[0].casefold())
    return found


def _markdown_files(vault):
    return [path for _, path, _, _ in _scan_vault(vault)]


def mark_stale(vault):
    """Age the index so the next reader rebuilds it: for a writer that could not
    take the index lock but must not let the grace window hide its new card."""
    db_path = _db_path(_resolve_vault(vault))
    try:
        stamp = time.time() - memspec.FTS_STALE_SECONDS - 1
        os.utime(db_path, (stamp, stamp))
    except OSError:
        pass


def scan_cards(vault):
    """Public view of the card scan with its stats, for callers that keep their own
    manifest cache (the action gate)."""
    return cardscan.scan_cards(vault)


def indexed_card_paths(vault):
    """索引目前收錄的卡（vault 相對 posix 路徑）；沒有可讀的索引回 None。

    「被目錄列出」不等於「搜尋找得到」——lint 要能把「這個庫根本沒建索引」與
    「索引漏了某幾張卡」報成兩件事，所以查不到索引時回 None 而不是空集合。
    """
    vault = _resolve_vault(vault)
    db_path, _legacy = _read_db_path(vault)
    if not db_path.is_file():
        return None
    try:
        connection = _read_connection(db_path)
    except sqlite3.Error:
        return None
    try:
        return {row[0] for row in connection.execute("SELECT card_path FROM cards")}
    except sqlite3.Error:
        return None
    finally:
        connection.close()


def _ensure_schema(connection):
    connection.execute(
        "CREATE TABLE IF NOT EXISTS search_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
    )
    row = connection.execute(
        "SELECT value FROM search_meta WHERE key = ?", (_FTS_FORMAT_KEY,)
    ).fetchone()
    cards_exists = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'cards'"
    ).fetchone()
    columns = (
        {item[1] for item in connection.execute("PRAGMA table_info(cards)")}
        if cards_exists
        else set()
    )
    expected_columns = {
        "id",
        "card_path",
        "mtime_ns",
        "size",
        "is_card",
        "name",
        "description",
        "fm_aliases",
        "fm_scope",
        memspec.DECISION_STATUS_FIELD,
        memspec.SUPERSEDED_BY_FIELD,
        "body",
        "recall_date", "recall_links", "recall_quotes",
    }
    rebuild = row is None or row[0] != _FTS_FORMAT_VERSION or not expected_columns.issubset(columns)
    if rebuild:
        # The SQLite database is a generated index. A format change rebuilds it
        # from retained Markdown cards so old rows cannot keep blank metadata.
        connection.execute("DROP TABLE IF EXISTS cards_fts")
        connection.execute("DROP TABLE IF EXISTS cards")
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS cards (
            id INTEGER PRIMARY KEY,
            card_path TEXT NOT NULL UNIQUE,
            mtime_ns INTEGER NOT NULL,
            size INTEGER NOT NULL,
            is_card INTEGER NOT NULL,
            name TEXT NOT NULL,
            description TEXT NOT NULL,
            fm_aliases TEXT NOT NULL,
            fm_scope TEXT NOT NULL,
            status TEXT NOT NULL,
            superseded_by TEXT NOT NULL,
            body TEXT NOT NULL,
            recall_date TEXT NOT NULL,
            recall_links TEXT NOT NULL,
            recall_quotes TEXT NOT NULL
        );
        CREATE VIRTUAL TABLE IF NOT EXISTS cards_fts USING fts5(
            card_path UNINDEXED, name, description, fm_aliases, fm_scope, body,
            tokenize='trigram'
        );
        """
    )
    return rebuild


def _mixed_pairs(text):
    seen = set()
    for match in _MIXED_PAIR.finditer(text or ""):
        term = (match.group(1) + match.group(2)).casefold()
        if term not in seen:
            seen.add(term)
            yield term


def _cjk_bigrams(text):
    seen = set()
    for match in _CJK_RUN.finditer(text or ""):
        run = match.group(0)
        for index in range(len(run) - 1):
            term = run[index : index + 2]
            if term not in seen:
                seen.add(term)
                yield term


def _source_quote_phrases(value):
    """Retain complete source phrases for discovery, outside the full-text index.

    Matching a quotation finds its current card; the quotation itself neither
    becomes current guidance nor supplies fragments for ordinary text search.
    """
    phrases = [value or ""]
    for pattern in (r'「([^「」]+)」', r'『([^『』]+)』', r'“([^“”]+)”', r'"([^"\n]+)"'):
        phrases.extend(re.findall(pattern, value or ""))
    normalized = []
    for phrase in phrases:
        phrase = " ".join(unicodedata.normalize("NFKC", phrase).casefold().split())
        phrase = phrase.strip(' \t\r\n「」『』“”"\'。.!?！？;；')
        if phrase and phrase not in normalized:
            normalized.append(phrase)
    return normalized


def _fts_document(text):
    value = text or ""
    encoded = " ".join(_CJK_BIGRAM_PREFIX + term
                       for term in (*_cjk_bigrams(value), *_mixed_pairs(value)))
    return value if not encoded else value + "\n" + encoded


def _replace_fts_row(connection, row_id, card_path, fields):
    connection.execute("DELETE FROM cards_fts WHERE rowid = ?", (row_id,))
    connection.execute(
        "INSERT INTO cards_fts(rowid, card_path, name, description, fm_aliases, fm_scope, body) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            row_id,
            card_path,
            _fts_document(fields["name"]),
            _fts_document(fields["description"]),
            _fts_document(fields[memspec.ALIASES_FIELD]),
            _fts_document(fields[memspec.SCOPE_FIELD]),
            _fts_document(fields["body"]),
        ),
    )


def _stable_card(path):
    for _ in range(2):
        before = path.stat()
        fields = _read_card(path)
        after = path.stat()
        if before.st_mtime_ns == after.st_mtime_ns and before.st_size == after.st_size:
            return after, fields
    return None


def build_index(vault, lock_timeout=0.0, *, prepare_sources=False):
    vault = _resolve_vault(vault)
    migrated_from = _migrate_legacy_index(vault)
    db_path = _db_path(vault)
    db_path.parent.mkdir(parents=True, exist_ok=True)

    # 2026-09-01 實測事故：多程序同時更新同一庫會撕裂資料；規則：所有 schema
    # 與卡列異動均包在 memspec 統一鎖內。
    with memspec.file_lock(db_path, lock_timeout) as acquired:
        if not acquired:
            payload = {"status": "lock-busy", "index": str(db_path)}
            if migrated_from:
                payload["index_migrated_from"] = migrated_from
            warnings = _index_warnings(vault)
            if warnings:
                payload["warnings"] = warnings
            return payload

        scan = _scan_vault(vault)
        connection = sqlite3.connect(str(db_path), timeout=5.0)
        try:
            rebuild_fts = _ensure_schema(connection)
            known = {
                row[0]: (row[1], row[2])
                for row in connection.execute("SELECT card_path, mtime_ns, size FROM cards")
            }
            current_paths = {card_path for card_path, _, _, _ in scan}
            scanned = 0
            removed = 0
            with connection:
                for card_path in sorted(set(known) - current_paths):
                    row = connection.execute(
                        "SELECT id FROM cards WHERE card_path = ?", (card_path,)
                    ).fetchone()
                    if row:
                        connection.execute("DELETE FROM cards_fts WHERE rowid = ?", (row[0],))
                        connection.execute("DELETE FROM cards WHERE id = ?", (row[0],))
                        removed += 1

                # 2026-09-01 實測事故：stale 檢查反覆重掃未變卡片會放大成本；
                # 規則：全文庫增量維護，未變新的卡不得重掃本文。
                for card_path, path, mtime_ns, size in scan:
                    if known.get(card_path) == (mtime_ns, size):
                        continue
                    try:
                        stable = _stable_card(path)
                    except OSError:
                        continue
                    if stable is None:
                        continue
                    info, fields = stable
                    connection.execute(
                        """
                        INSERT INTO cards(
                            card_path, mtime_ns, size, is_card, name, description, fm_aliases,
                            fm_scope, status, superseded_by, body, recall_date, recall_links, recall_quotes
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(card_path) DO UPDATE SET
                            mtime_ns=excluded.mtime_ns, size=excluded.size,
                            is_card=excluded.is_card, name=excluded.name,
                            description=excluded.description, fm_aliases=excluded.fm_aliases,
                            fm_scope=excluded.fm_scope, status=excluded.status,
                            superseded_by=excluded.superseded_by, body=excluded.body,
                            recall_date=excluded.recall_date, recall_links=excluded.recall_links,
                            recall_quotes=excluded.recall_quotes
                        """,
                        (
                            card_path,
                            info.st_mtime_ns,
                            info.st_size,
                            int(fields["is_card"]),
                            fields["name"],
                            fields["description"],
                            fields[memspec.ALIASES_FIELD],
                            fields[memspec.SCOPE_FIELD],
                            fields[memspec.DECISION_STATUS_FIELD],
                            fields[memspec.SUPERSEDED_BY_FIELD],
                            fields["body"],
                            _recall_date(fields, card_path),
                            json.dumps(re.findall(r"\[\[([^\]#|]+)(?:[^\]]*)\]\]", fields["body"])),
                            "\n".join(_source_quote_phrases(fields[memspec.OWNER_QUOTE_FIELD])),
                        ),
                    )
                    row_id = connection.execute(
                        "SELECT id FROM cards WHERE card_path = ?", (card_path,)
                    ).fetchone()[0]
                    if not rebuild_fts:
                        _replace_fts_row(connection, row_id, card_path, fields)
                    scanned += 1
                if rebuild_fts:
                    connection.execute("DELETE FROM cards_fts")
                    rows = connection.execute(
                        "SELECT id, card_path, name, description, fm_aliases, fm_scope, body "
                        "FROM cards ORDER BY id"
                    ).fetchall()
                    for row in rows:
                        _replace_fts_row(
                            connection,
                            row[0],
                            row[1],
                            {
                                "name": row[2],
                                "description": row[3],
                                memspec.ALIASES_FIELD: row[4],
                                memspec.SCOPE_FIELD: row[5],
                                "body": row[6],
                            },
                        )
                    connection.execute(
                        "INSERT INTO search_meta(key, value) VALUES (?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                        (_FTS_FORMAT_KEY, _FTS_FORMAT_VERSION),
                    )
            card_count = connection.execute("SELECT count(*) FROM cards").fetchone()[0]
        finally:
            connection.close()
        payload = {
            "status": "built",
            "index": str(db_path),
            "cards": card_count,
            "scanned": scanned,
            "removed": removed,
        }
        if migrated_from:
            payload["index_migrated_from"] = migrated_from
        warnings = _index_warnings(vault)
        if warnings:
            payload["warnings"] = warnings
        if prepare_sources:
            if not __package__:
                sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
            from epitype import rule_provenance
            payload['prepared_authorship'] = rule_provenance.prepare_authorship(
                vault, db_path.parent / memspec.PROVENANCE_ORIGIN_CACHE_FILENAME)
        return payload


def _is_stale(vault, db_path):
    try:
        indexed_at = db_path.stat().st_mtime
    except OSError:
        return True
    try:
        connection = _read_connection(db_path)
        try:
            row = connection.execute(
                "SELECT value FROM search_meta WHERE key = ?", (_FTS_FORMAT_KEY,)
            ).fetchone()
            if row is None or row[0] != _FTS_FORMAT_VERSION:
                return True
            # Keep the hot read path cheap: inside the grace window neither the
            # manifest nor the vault is read. Once it expires, compare the complete
            # manifest rather than only the newest mtime: deletions, renames,
            # backdated additions, and size changes with preserved mtimes must all
            # be visible after a bounded delay.
            if time.time() - indexed_at <= memspec.FTS_STALE_SECONDS:
                return False
            known = {
                item[0]: (item[1], item[2])
                for item in connection.execute(
                    "SELECT card_path, mtime_ns, size FROM cards"
                )
            }
        finally:
            connection.close()
    except sqlite3.Error:
        return True
    current = {card_path: (mtime_ns, size) for card_path, _, mtime_ns, size in _scan_vault(vault)}
    return current != known


def _hit_fields(row, term):
    needle = term.casefold()
    return [
        field
        for field in _ALL_FIELDS
        if needle in (row[_DB_FIELDS[field]] or "").casefold()
    ]


def _fts_phrase(term):
    return '"' + term.replace('"', '""') + '"'


def _rows_for_term(connection, term):
    quoted = _fts_phrase(term)
    if len(term) >= 3:
        try:
            rows = connection.execute(
                """
                SELECT c.card_path, c.is_card, c.name, c.description, c.fm_aliases, c.fm_scope,
                       c.status, c.superseded_by, c.body,
                       bm25(cards_fts, 0.0, 12.0, 8.0, 12.0, 6.0, 1.0) AS relevance
                FROM cards_fts JOIN cards AS c ON c.id = cards_fts.rowid
                WHERE cards_fts MATCH ?
                """,
                (quoted,),
            ).fetchall()
            if rows:
                return rows
        except sqlite3.OperationalError:
            pass
    # trigram 不收少於三碼的 token；短中英文仍須符合「任何詞都能搜」，故只掃已受限的索引內容。
    return connection.execute(
        "SELECT card_path, is_card, name, description, fm_aliases, fm_scope, status, "
        "superseded_by, body, 0.0 AS relevance FROM cards"
    ).fetchall()


_CJK_FUNCTION_CHARS = frozenset(
    "的了是在我你他她它們這那有會就都也要把跟不嗎呢什麼怎個很和與及或之其而但又才還於吧啊呀"
    "讓被為對從以所著過給說來去等些每另此該者哪誰何如若則即已曾將能可應得須只再太更最卻並且因沒無非別請"
    # 2026-09-06 追加：數詞「一」、結果補語「成」、比較詞「較」。三者都只當黏著成分
    # 用，跨詞界的碎片（「寫|一首」→寫一、「翻成|日文」→成日、「比較|好」→較好）幾乎
    # 全從它們生出來；兩份回歸題庫加上這三個字後分數不變。
    "一成較"
)
_ALNUM_OR_CJK = re.compile(f"[0-9A-Za-z{_CJK_RANGE}]")


def _substantive(term):
    """Punctuation fragments ('——') and bigrams built on particles ('我們', '的虛')
    match every card and rank nothing; only content characters make a term
    (2026-09-05: such fragments filled the window while the rule card that
    answered the prompt ranked below it)."""
    if not _ALNUM_OR_CJK.search(term):
        return False
    # 裸數字不是主題詞：「算一下 37 乘以 42」的 37／42 只是碰到卡片裡的日期與代號
    # （2026-09-06 實測注入 4 張卡）。帶字母的代號（U58、2026-09-06）不受影響。
    if term.isdigit():
        return False
    if len(term) == 2 and _CJK_RUN.fullmatch(term):
        return not any(character in _CJK_FUNCTION_CHARS for character in term)
    return True


def _recall_terms(prompt):
    priority_terms = list(_mixed_pairs(prompt))
    priority_seen = set(priority_terms)
    cjk_terms = []
    for match in _RECALL_PART.finditer(prompt):
        part = match.group(0)
        if _CJK_RUN.fullmatch(part):
            cjk_terms.extend(
                bigram
                for bigram in (part[index : index + 2] for index in range(len(part) - 1))
                if _substantive(bigram)
            )
            continue
        if len(part) < 2 or not _substantive(part):
            continue
        key = part.casefold()
        if key not in priority_seen:
            priority_seen.add(key)
            priority_terms.append(part)

    terms = priority_terms[: memspec.RECALL_MAX_TERMS]
    seen = {term.casefold() for term in terms}
    head = 0
    tail = len(cjk_terms) - 1
    take_head = True
    while len(terms) < memspec.RECALL_MAX_TERMS and head <= tail:
        if take_head:
            term = cjk_terms[head]
            head += 1
        else:
            term = cjk_terms[tail]
            tail -= 1
        key = term.casefold()
        if key in seen:
            continue
        seen.add(key)
        terms.append(term)
        take_head = not take_head
    return terms


def _recall_fts_term(term):
    if len(term) == 2 and (_CJK_RUN.fullmatch(term) or _MIXED_TERM.fullmatch(term.casefold())):
        return _CJK_BIGRAM_PREFIX + term
    return term


def _rows_for_recall(connection, terms):
    if not terms:
        return []
    expression = " OR ".join(_fts_phrase(_recall_fts_term(term)) for term in terms)
    try:
        return connection.execute(
            """
            SELECT c.card_path, c.is_card, c.name, c.description, c.fm_aliases, c.fm_scope,
                   c.status, c.superseded_by, c.body,
                   bm25(cards_fts, 0.0, 12.0, 8.0, 12.0, 6.0, 1.0) AS relevance
            FROM cards_fts JOIN cards AS c ON c.id = cards_fts.rowid
            WHERE cards_fts MATCH ?
            """,
            (expression,),
        ).fetchall()
    except sqlite3.OperationalError:
        return []


_LATIN_ALPHA_TERM = re.compile(r"^[a-z]+$")


def _short_latin_pattern(key):
    """≤3 字母的純英文詞只認詞尾邊界：`bug\\b` 可匹配 debug 的字尾，
    `tie\\b` 不匹配 tier／tiered／service_tier 的字首。≥4 字母與中文用子字串比對。"""
    if len(key) <= 3 and _LATIN_ALPHA_TERM.fullmatch(key):
        return re.compile(re.escape(key) + r"\b")
    return None


def _recall_pattern(key, automatic=False):
    if _MIXED_TERM.fullmatch(key):
        return re.compile(r"(?<![0-9a-z])" + re.escape(key[0]) + " ?" + re.escape(key[1]))
    if automatic and len(key) > 3 and key.isalpha() and not _CJK_RUN.fullmatch(key):
        return re.compile(r'(?<![^\W_])' + re.escape(key))
    return _short_latin_pattern(key)


def _recall_hits(row, terms, *, automatic=False):
    hit_fields = []
    matched_terms = set()
    term_fields = {}
    for field in _ALL_FIELDS:
        value = (row[_DB_FIELDS[field]] or "").casefold()
        field_hit = False
        for term in terms:
            key = term.casefold()
            pattern = _recall_pattern(key, automatic)
            found = bool(pattern.search(value)) if pattern is not None else key in value
            if found:
                field_hit = True
                matched_terms.add(key)
                term_fields.setdefault(key, set()).add(field)
        if field_hit:
            hit_fields.append(field)
    return hit_fields, matched_terms, term_fields


def _strong_terms(terms):
    """實詞排除泛詞，避免通用寒暄喚回無關正文。

    庫內高頻詞仍可代表主題；僅憑文件頻率排除會漏掉相關答案。"""
    return {
        term.casefold()
        for term in terms
        if term.casefold() not in memspec.RECALL_GENERIC_TERMS
    }


def _qualifies(strong_hit_fields, strong):
    """這張卡算不算被這句話命中。2026-09-06 實測「今天天氣如何」注入 7 張卡、24 句
    無關問句有 15 句有注入，機制是兩種弱證據：

    * 實詞一個都沒碰到（泛詞碰到什麼都不代表這句話在問那件事）。
    * 中文切詞是滑動二元組，跨詞界的碎片跟真詞一樣多（「馬拉松|前一天」切出
      「松前」「前一」）。單獨一個二元組要碰到卡的身分欄才算——碰到描述或本文
      是巧合。第二個實詞就算背書，三字以上的中文真詞不受此限。

    2026-09-06 追加：≤3 字母的英文詞（§b 詞尾邊界比對的同一批）比照辦理——單獨一個
    短詞只碰到 body 不算數，`strong_hit_fields` 只看這個實詞自己碰到哪些欄，不吃其
    他泛詞灌水的欄位。**≥4 字母的英文詞不套這道門檻**：試過套用全體英文詞後，
    memsearch --selftest「Card without status remains eligible」直接炸
    IndexError（`ordinarynostatusneedle` 這種只出現在 body 的獨特英文實詞查得到是
    既有正確行為，跟 `capital` 這種常見多義詞撞到 body 高頻流量是兩回事，光看字數
    與是否命中身分欄分不出來，實測證明用 df／長度硬分只會兩邊各打一巴掌）；規格
    §b 的「≥4 字母維持現狀」原意也包含這裡，所以維持 43/43。"""
    if not strong:
        return False
    if len(strong) >= 2:
        return True
    term = next(iter(strong))
    if len(term) == 2 and _CJK_RUN.fullmatch(term):
        return any(field in _IDENTITY_FIELDS for field in strong_hit_fields)
    if len(term) <= 3 and _LATIN_ALPHA_TERM.fullmatch(term):
        return any(field in _IDENTITY_FIELDS for field in strong_hit_fields)
    return True


# These workflow words do not provide a second topic for proactive delivery.
# They stay in manual search and alias parsing, including phrase denominators.
_AUTO_CONVERSATIONAL_TERMS = frozenset(('先看', '修改', '確定', '確認', '狀況', '方式'))
# A complete lookup request is different from mentioning one identifier in a discussion.
_EXPLICIT_TOPIC_LOOKUP = re.compile(
    r'(?:(?:find|load|recall|lookup|search(?:\s+for)?)\s+)?([a-z]{4,})[?!.]?', re.I)


def _recall_units(prompt, terms):
    """Count overlapping lexical pieces once, without inferring word meaning."""
    text = prompt.casefold()
    spans = []
    pending = {term.casefold() for term in terms}
    for key in [key for key in pending if _MIXED_TERM.fullmatch(key)]:
        found = _recall_pattern(key).search(text)
        if found:
            spans.append(found.span())
            pending.remove(key)
    for part in _RECALL_PART.finditer(text):
        value = part.group(0)
        if _CJK_RUN.fullmatch(value):
            for key in tuple(pending):
                offset = value.find(key)
                if offset >= 0:
                    spans.append((part.start() + offset, part.start() + offset + len(key)))
                    pending.remove(key)
        else:
            key = value.strip("?!.,;:()[]{}\"'")
            if key in pending:
                offset = value.index(key)
                spans.append((part.start() + offset, part.start() + offset + len(key)))
                pending.remove(key)
        if not pending:
            break
    spans.sort()
    merged = []
    for start, end in spans:
        if merged and start < merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return {text[start:end] for start, end in merged}


def _is_superseded(row):
    return (
        (row[memspec.DECISION_STATUS_FIELD] or "").strip()
        == memspec.SUPERSEDED_DECISION_STATUS
    )


def historical_only(description, scope="", status=""):
    """Audit records remain manually searchable; they are not current guidance.

    Explicit scope/status works for any vault. The legacy description is a
    self-declaration, not a filename or a host-specific path heuristic.
    """
    return (str(scope).strip().casefold() in ("historical-audit", "historical", "archive")
        or str(status).strip().casefold() in ("archived", "historical")
        or str(description).strip().casefold().startswith("historical audit copy"))


def _successor_path(vault, source_card_path, raw_target, indexed_paths):
    target = posixpath.normpath(str(raw_target or "").strip().replace("\\", "/"))
    if (
        not target
        or target in (".", "..")
        or target.startswith("../")
        or posixpath.isabs(target)
    ):
        return None

    variants = [target]
    if Path(target).suffix.casefold() != ".md":
        variants.append(target + ".md")
    parent = posixpath.dirname(source_card_path)
    relative_candidates = []
    if parent:
        relative_candidates.extend(posixpath.normpath(f"{parent}/{item}") for item in variants)
    relative_candidates.extend(variants)

    indexed = {item.casefold(): item for item in indexed_paths}
    for candidate in relative_candidates:
        matched = indexed.get(candidate.casefold())
        path = (vault / (matched or candidate)).resolve()
        try:
            relative = path.relative_to(vault)
        except ValueError:
            continue
        if any(part.startswith(("_", ".")) for part in relative.parts):
            continue
        if path.is_file():
            return str(path)

    if "/" not in target:
        loose = []
        target_names = {
            Path(item).name.casefold() for item in variants
        } | {
            Path(item).stem.casefold() for item in variants
        }
        for card_path in indexed_paths:
            if (
                Path(card_path).name.casefold() in target_names
                or Path(card_path).stem.casefold() in target_names
            ):
                loose.append(card_path)
        if len(set(loose)) == 1:
            return _successor_path(vault, "", loose[0], ())
    return None


def _current_successors(vault, excluded_links, indexed_paths):
    """Follow live replacements; a retired intermediate is never current authority."""
    successors = []
    emitted = set()
    for source_card_path, target in excluded_links:
        visited = {source_card_path.casefold()}
        while target:
            successor = _successor_path(vault, source_card_path, target, indexed_paths)
            if successor is None:
                break
            relative = Path(successor).relative_to(vault).as_posix()
            if memspec.is_pending_capture(relative):
                break
            if relative.casefold() in visited:
                break
            visited.add(relative.casefold())
            try:
                fields = _read_card(Path(successor))
            except (OSError, ValueError):
                break
            if not fields["is_card"] or not fields["frontmatter_closed"] or historical_only(
                fields["description"], fields[memspec.SCOPE_FIELD],
                fields[memspec.DECISION_STATUS_FIELD],
            ):
                break
            if _is_superseded(fields):
                source_card_path = relative
                target = fields[memspec.SUPERSEDED_BY_FIELD]
                continue
            if relative.casefold() not in emitted:
                fields["card_path"] = relative
                successors.append(_result(vault, fields, [memspec.SUPERSEDED_BY_FIELD]))
                emitted.add(relative.casefold())
            break
    return successors


def _guidance_lines(vault, excluded_links, results, indexed_paths, replacements=None):
    result_paths = {item["path"] for item in results}
    if replacements is None:
        replacements = _current_successors(vault, excluded_links, indexed_paths)
    return [_CURRENT_DECISION_GUIDANCE + item["path"] for item in replacements
            if item["path"] not in result_paths]


def _result(vault, row, hits):
    # The vault is already resolved and card_path came from its own listing, so
    # joining them is the real path; resolving every candidate row again cost
    # more than the FTS query itself.
    card_path = row["card_path"]
    result = {
        "path": str(vault / card_path),
        "card_path": card_path,
        "is_card": bool(row["is_card"]),
        "name": row["name"],
        "description": row["description"],
        memspec.DECISION_STATUS_FIELD: row[memspec.DECISION_STATUS_FIELD],
        memspec.SUPERSEDED_BY_FIELD: row[memspec.SUPERSEDED_BY_FIELD],
        "hit_fields": hits,
    }
    if memspec.is_pending_capture(card_path):
        result.update(capture_review="UNREVIEWED", authority="none",
                      evidence_notice="未審事件，僅供查證；不是授權、規則或動作提醒。")
        # The index does not store `triaged`; read it only for these rare hits so an
        # expired or already-judged draft is not shown as still waiting for review.
        fields, _problem = memspec.frontmatter_fields(vault / card_path)
        triaged = str(fields.get(memspec.DRAFT_TRIAGED_FIELD) or "").strip()
        if triaged and triaged.lower() not in memspec.DRAFT_TRIAGED_PENDING_VALUES:
            result.update(capture_review=triaged.upper(), draft_status=triaged)
    return result


def _recall_date(fields, card_path):
    dates = [fields.get(key, "")[:10] for key in ("current_decision_at", "last_verified_at")]
    dates.extend("-".join(match) for match in re.findall(r"(20\d{2})-?(\d{2})-?(\d{2})", card_path))
    return max((value for value in dates if memspec.is_iso_date(value)), default="")


@lru_cache(maxsize=4096)
def _alias_identity(name, aliases):
    # Pure indexed strings are the key: editing an alias cannot reuse old terms.
    identities = tuple(value.casefold() for value in (name, *aliases.splitlines()) if value)
    parts = tuple(frozenset(_strong_terms(_recall_terms(value))) for value in identities)
    words = tuple(set(re.findall(r"[a-z]{4,}", " ".join(identities))))
    return identities, parts, words


def _alias_rank(row, prompt, terms, *, automatic=False):
    identities, parts, words = _alias_identity(row["name"], row["fm_aliases"])
    exact = sum(bool(pattern.search(prompt.casefold())) if pattern else value in prompt.casefold()
                for value in identities for pattern in [_recall_pattern(value, automatic)])
    coverage = sum(bool(group) and len(group & terms) / len(group) >= .8 for group in parts)
    # Fuzzy Latin identifiers supplement trigram search; short CJK fragments
    # remain subject to the existing substantive-term test.
    near = 0 if exact or coverage else sum(
        any(abs(len(term) - len(word)) <= 2 and SequenceMatcher(None, term, word).ratio() >= .84 for word in words)
        for term in terms if re.fullmatch(r"[a-z]{4,}", term))
    matched = max((len(group & terms) for group in parts), default=0)
    # A CJK phrase decomposes into overlapping bigrams, not independent words.
    cjk_phrase = any(group and len(group & terms) / len(group) >= .8
                     and any(_CJK_RUN.fullmatch(term) for term in group & terms) for group in parts)
    support = min(1.0, max(1, matched, near) / max(1, len(terms)))
    return (exact, coverage, near, 1.0 if cjk_phrase else support * support)


def _fuse_recall(connection, candidates, prompt, terms, include_superseded, include_noncard,
                 excluded_links=None, *, seed_filter=None, automatic=False):
    """Fuse ordinal signals; independent vault BM25 values are never comparable."""
    candidates = [item for item in candidates
                  if not memspec.is_pending_capture(item[1]['card_path'])]
    # A busy upgrade lock leaves the old snapshot readable with its old ranking.
    columns = {row[1] for row in connection.execute('PRAGMA table_info(cards)')}
    if not {'recall_date', 'recall_links'} <= columns:
        return sorted(candidates, key=lambda item: item[0])
    quote_column = 'recall_quotes' if 'recall_quotes' in columns else "'' AS recall_quotes"
    metadata = connection.execute(
        "SELECT card_path, name, fm_aliases, recall_date, recall_links, is_card, status, "
        "superseded_by, description, fm_scope, " + quote_column + " FROM cards"
    ).fetchall()
    metadata = [row for row in metadata if not memspec.is_pending_capture(row['card_path'])]
    # Compare the entire prompt, never a quoted fragment extracted from it.
    # Two substantive terms keep short acknowledgements from discovering cards.
    prompt_phrase = next(iter(_source_quote_phrases(prompt)), '')
    quote_matches = {row['card_path'] for row in metadata
                     if len(terms) >= 2 and prompt_phrase in row['recall_quotes'].splitlines()
                     and (include_noncard or row['is_card'])
                     and not historical_only(row['description'], row['fm_scope'], row['status'])}
    if not include_superseded and excluded_links is not None:
        for row in metadata:
            if row['card_path'] in quote_matches and _is_superseded(row):
                link = (row['card_path'], row['superseded_by'])
                if link not in excluded_links:
                    excluded_links.append(link)
    eligible = {row['card_path']: row for row in metadata
                if (include_noncard or row['is_card'])
                and (include_superseded or not _is_superseded(row))
                and not historical_only(row['description'], row['fm_scope'], row['status'])}
    quote_list = sorted(quote_matches & eligible.keys())
    ordered = sorted(candidates, key=lambda item: item[0])
    base = [item[1]['card_path'] for item in ordered]
    base_keys = {item[1]['card_path']: item[0][:-1] for item in ordered}
    aliases = {path: _alias_rank(row, prompt, terms, automatic=automatic)
               for path, row in eligible.items()}
    # Proactive delivery needs a complete topic, not coincidental body words or
    # a fuzzy identifier. Explicit searches retain the broader discovery routes.
    if automatic:
        quote_list = [path for path in quote_list if any(aliases[path][:2])]
    alias_list = sorted((path for path, score in aliases.items()
                         if any(score[:2] if automatic else score[:3])),
                        key=lambda path: (tuple(-value for value in aliases[path]), path))
    # Only lexical seeds expand. Newly discovered neighbours cannot recursively
    # traverse the graph or turn a generic prompt into a vault-wide recall.
    seeds = set(base[:3])
    seed_hits = {hit['card_path']: hit for _, hit in ordered[:3]}
    seed_admission = {}

    def expandable(path):
        if path not in seeds:
            return False
        if seed_filter is None:
            return True
        if path not in seed_admission:
            seed_admission[path] = bool(seed_filter(seed_hits[path]))
        return seed_admission[path]

    names = {}
    qualified = {posixpath.splitext(path)[0].casefold(): path for path in eligible}
    for path, row in eligible.items():
        for name in (path, posixpath.splitext(path)[0], Path(path).stem, row['name']):
            names.setdefault(name.casefold(), set()).add(path)
    neighbours = set()
    for path, row in eligible.items():
        for link in json.loads(row['recall_links']):
            key = link.strip().replace('\\', '/').casefold().removesuffix('.md')
            relative = posixpath.normpath(posixpath.join(posixpath.dirname(path), key))
            target = qualified.get(relative, qualified.get(key))
            targets = {target} if target else names.get(key, set())
            if len(targets) != 1:
                continue
            target = next(iter(targets))
            if expandable(path):
                neighbours.add(target)
            if expandable(target):
                neighbours.add(path)
    discovered = (set(alias_list) | neighbours | set(quote_list)) - set(base)
    for path in sorted(discovered):
        row = connection.execute('SELECT * FROM cards WHERE card_path = ?', (path,)).fetchone()
        hits, matched, _fields = _recall_hits(row, terms)
        candidates.append(((0, 0, 0, 0, path),
                           {**_result(Path('.'), row, hits), 'matched_term_count': len(matched),
                            'hit_fields': hits or ([memspec.OWNER_QUOTE_FIELD] if path in quote_matches
                                                  else [memspec.ALIASES_FIELD] if any(aliases[path][:3])
                                                  else ['wikilink'])}))
    for _rank, hit in candidates:
        if hit['card_path'] in quote_matches:
            hit['hit_fields'] = list(dict.fromkeys(hit['hit_fields'] + [memspec.OWNER_QUOTE_FIELD]))
            hit['matched_term_count'] = len(terms)
    pool = {item[1]['card_path'] for item in candidates}
    recent = sorted((path for path in pool if eligible[path]['recall_date']),
                    key=lambda path: (eligible[path]['recall_date'], path), reverse=True)
    scores = dict.fromkeys(pool, 0.0)
    for weight, ranking, keys in ((2.0, base, base_keys), (3.0, quote_list, dict.fromkeys(quote_list, 0)),
                                  (.35, alias_list, aliases),
                                  (.15, sorted(neighbours), dict.fromkeys(neighbours, 0)),
                                  (.15, recent, {path: eligible[path]['recall_date'] for path in recent})):
        previous, rank = object(), 0
        for position, path in enumerate(ranking, 1):
            if keys[path] != previous:
                rank, previous = position, keys[path]
            # One alias term is weaker evidence when the prompt names many topics.
            support = aliases[path][3] if keys is aliases else 1.0
            scores[path] += weight * support / (60 + rank)
    return sorted(candidates, key=lambda item: (-scores[item[1]['card_path']], item[1]['card_path']))


def query_index(vault, term, include_superseded=False, include_noncard=False):
    vault = _resolve_vault(vault)
    term = str(term).strip()
    if not term:
        raise ValueError("query term must not be empty")
    db_path, migration_pending = _read_db_path(vault)
    if not db_path.is_file():
        return _no_index_result(vault)
    index_updated = False
    if not migration_pending and _is_stale(vault, db_path):
        # 2026-09-01 實測事故：重建競爭若阻斷查詢會讓喚回不可用；規則：拿不到鎖
        # 即讀既有 SQLite 快照。
        index_updated = build_index(vault, lock_timeout=0.0, prepare_sources=False)["status"] == "built"

    connection = _read_connection(db_path)
    connection.row_factory = sqlite3.Row
    try:
        candidates = []
        excluded_links = []
        for row in _rows_for_term(connection, term):
            hits = _hit_fields(row, term)
            if not hits:
                continue
            if not include_noncard and not row["is_card"]:
                continue
            if not include_superseded and _is_superseded(row):
                excluded_links.append(
                    (row["card_path"], row[memspec.SUPERSEDED_BY_FIELD])
                )
                continue
            front_hit = any(field in _SEARCH_FRONT_FIELDS for field in hits)
            field_rank = min(_ALL_FIELDS.index(field) for field in hits)
            candidates.append(
                (
                    (0 if front_hit else 1, field_rank, float(row["relevance"]), row["card_path"]),
                    _result(vault, row, hits),
                )
            )
        indexed_paths = (
            [item[0] for item in connection.execute("SELECT card_path FROM cards")]
            if excluded_links
            else []
        )
    finally:
        connection.close()
    candidates.sort(key=lambda item: item[0])
    results = [item[1] for item in candidates[:memspec.FTS_TOP_K]]
    payload = {
        "query": term,
        "count": len(results),
        "results": results,
        "guidance": _guidance_lines(vault, excluded_links, results, indexed_paths),
    }
    if index_updated:
        payload["index_updated"] = True
    if migration_pending:
        payload["index_migration_pending"] = True
    warnings = _index_warnings(vault)
    if warnings:
        payload["warnings"] = warnings
    return payload


def recall_index(vault, prompt, include_superseded=False, include_noncard=False, limit=None,
                 *, seed_filter=None, automatic=False):
    """`limit` widens the returned window; callers that pin a card class need to
    see past the default top-k or a pinned card ranked below it never surfaces
    (adversarial review 2026-09-03 #1). An optional seed_filter gates only graph
    expansion; direct matches still pass through the caller's admission checks.
    Automatic delivery discounts conversational filler as topic evidence and
    uses current-card frequency and independent lexical spans for topic evidence.
    Manual recall keeps its full-text behavior."""
    vault = _resolve_vault(vault)
    db_path, migration_pending = _read_db_path(vault)
    if not db_path.is_file():
        return _no_index_result(vault)
    prompt = str(prompt).strip()
    explicit_lookup = _EXPLICIT_TOPIC_LOOKUP.fullmatch(prompt) if automatic else None
    terms = [explicit_lookup.group(1)] if explicit_lookup else _recall_terms(prompt)
    if not terms:
        payload = {"query": prompt, "terms": [], "count": 0, "results": [], "guidance": []}
        if migration_pending:
            payload["index_migration_pending"] = True
        return payload
    index_updated = False
    if not migration_pending and _is_stale(vault, db_path):
        index_updated = build_index(vault, lock_timeout=0.0, prepare_sources=False)["status"] == "built"

    connection = _read_connection(db_path)
    connection.row_factory = sqlite3.Row
    try:
        strong_terms = _strong_terms(terms)
        topic_terms = strong_terms - _AUTO_CONVERSATIONAL_TERMS if automatic else strong_terms
        topic_units = _recall_units(prompt, topic_terms)
        lookup_term = next(iter(topic_units)) if automatic and len(topic_units) == 1 else None
        candidates = []
        excluded_links = []
        rows = [row for row in _rows_for_recall(connection, terms)
                if not memspec.is_pending_capture(row["card_path"])]
        lookup_cache = {}

        def unique_match(term, fields, *, token_match=False):
            key = (term, tuple(fields), token_match)
            if key in lookup_cache:
                return lookup_cache[key]
            indexed_paths = [item[0] for item in connection.execute("SELECT card_path FROM cards")]
            exact_word = re.compile(r"(?<![a-z0-9_])" + re.escape(term) + r"(?![a-z0-9_])", re.I)
            current_matches = set()
            for item in rows:
                if not item["is_card"] or historical_only(item["description"], item["fm_scope"], item["status"]):
                    continue
                values = [item[_DB_FIELDS[field]] or "" for field in fields]
                matched = (any(term in {part.casefold() for part in _recall_terms(value)}
                               for value in values) if token_match
                           else any(exact_word.search(value) for value in values))
                if not matched:
                    continue
                if _is_superseded(item):
                    replacements = _current_successors(vault,
                        [(item["card_path"], item[memspec.SUPERSEDED_BY_FIELD])], indexed_paths)
                    current_matches.update(hit["path"].casefold() for hit in replacements)
                else:
                    current_matches.add(str(vault / item["card_path"]).casefold())
                if len(current_matches) > 1:
                    break
            lookup_cache[key] = len(current_matches) == 1
            return lookup_cache[key]

        unique_lookup = bool(automatic and lookup_term and unique_match(lookup_term, _ALL_FIELDS))
        low_terms = topic_terms
        if automatic:
            current = lambda item: item["is_card"] and not memspec.is_pending_capture(item["card_path"]) and not _is_superseded(item) and not historical_only(
                item["description"], item["fm_scope"], item["status"])
            total = sum(current(item) for item in connection.execute(
                "SELECT card_path, is_card, status, description, fm_scope FROM cards"))
            frequency = dict.fromkeys(topic_terms, 0)
            for item in rows:
                if current(item):
                    for key in _recall_hits(item, topic_terms, automatic=True)[1]:
                        frequency[key] += 1
            low_terms = {key for key, count in frequency.items()
                         if count < max(2, total * .05)}
        for row in rows:
            if historical_only(row["description"], row["fm_scope"], row["status"]):
                continue
            hits, matched, term_fields = _recall_hits(row, terms, automatic=automatic)
            if not hits:
                continue
            if not include_noncard and not row["is_card"]:
                continue
            # 只被泛詞碰到＝沒有命中。放在被取代卡的分支之前：泛詞不該連「現行決定
            # 在這裡」那行指路都一起帶出來。
            strong = matched & topic_terms
            # 身分欄門檻只看實詞自己碰到哪些欄——泛詞（what/is/the...）巧合命中的
            # 欄位不能替實詞背書，否則 capital 這種單一實詞又會靠泛詞灌水的 hits
            # 蒙混過關（2026-09-06 實測）。
            strong_hit_fields = set()
            for term in strong:
                strong_hit_fields |= term_fields.get(term, set())
            if (not strong if automatic else not _qualifies(strong_hit_fields, strong)):
                continue
            if automatic:
                identity_match = any(_alias_rank(row, prompt, strong_terms, automatic=True)[:2])
                compound_identity = False
                for identity in (row["name"], *row["fm_aliases"].splitlines()):
                    value = identity.casefold()
                    keys = set()
                    for key in strong:
                        pattern = _recall_pattern(key, automatic=True)
                        if pattern.search(value) if pattern is not None else key in value:
                            keys.add(key)
                    if len(_recall_units(prompt, keys)) >= 2:
                        compound_identity = True
                        break
                low = strong & low_terms
                low_identity = any(key in {term.casefold() for term in _recall_terms(row[_DB_FIELDS[field]] or "")}
                                   for key in low for field in _IDENTITY_FIELDS)
                low_units = _recall_units(prompt, low)
                matched_units = _recall_units(prompt, strong)
                description_low = any("description" in term_fields.get(key, ()) for key in low)
                front_hit = any(field in (*_IDENTITY_FIELDS, "description") for field in strong_hit_fields)
                explicit_front = (lookup_term and lookup_term in matched_units
                                  and "description" in strong_hit_fields)
                all_topics = len(topic_units) >= 2 and topic_units <= matched_units and front_hit
                if not (identity_match or compound_identity or low_identity or description_low or len(low_units) >= 2
                        or explicit_front or all_topics
                        or (lookup_term and unique_lookup and lookup_term in matched_units)):
                    continue
            if not include_superseded and _is_superseded(row):
                excluded_links.append(
                    (row["card_path"], row[memspec.SUPERSEDED_BY_FIELD])
                )
                continue
            front_hit = any(field in _SEARCH_FRONT_FIELDS for field in hits)
            field_rank = min(_ALL_FIELDS.index(field) for field in hits)
            candidates.append(
                (
                    (
                        float(row["relevance"]),
                        -len(strong),
                        0 if front_hit else 1,
                        field_rank,
                        row["card_path"],
                    ),
                    {**_result(vault, row, hits), "matched_term_count": len(strong)},
                )
            )
        candidates = _fuse_recall(connection, candidates, prompt,
                                  strong_terms, include_superseded, include_noncard, excluded_links,
                                  seed_filter=seed_filter, automatic=automatic)
        for _rank, hit in candidates:
            hit['path'] = str(vault / hit['card_path'])
        indexed_paths = (
            [item[0] for item in connection.execute("SELECT card_path FROM cards")]
            if excluded_links
            else []
        )
    finally:
        connection.close()
    window = memspec.FTS_TOP_K if limit is None else max(int(limit), memspec.FTS_TOP_K)
    results = [item[1] for item in candidates[:window]]
    replacements = _current_successors(vault, excluded_links, indexed_paths)
    payload = {
        "query": prompt,
        "terms": terms,
        "count": len(results),
        "results": results,
        "replacement_results": replacements,
        "guidance": _guidance_lines(vault, excluded_links, results, indexed_paths, replacements),
    }
    if index_updated:
        payload["index_updated"] = True
    if migration_pending:
        payload["index_migration_pending"] = True
    warnings = _index_warnings(vault)
    if warnings:
        payload["warnings"] = warnings
    return payload


def _card_query_lines(text):
    """Identity line (description + aliases) then the substantive body lines of a card."""
    lines = str(text).lstrip("﻿").splitlines()
    body = lines
    identity = ""
    if lines and lines[0].strip() == "---":
        closing = next((i for i, line in enumerate(lines[1:], 1)
                        if line.strip() in ("---", "...")), None)
        if closing is not None:
            front = _parse_frontmatter("\n".join(lines[1:closing]))
            identity = " ".join(part for part in (
                front.get("description") or "", front.get(memspec.ALIASES_FIELD) or "") if part)
            body = lines[closing + 1:]
    queries = [identity] if identity.strip() else []
    queries.extend(line.strip() for line in body
                   if len(line.strip()) >= memspec.SAME_CLASS_MIN_LINE_CHARS)
    return queries[:memspec.SAME_CLASS_MAX_QUERIES]


_SAME_CLASS_FIELDS = frozenset(_IDENTITY_FIELDS) | {"description"}


def similar_cards(vault, text, *, exclude=(), limit=None, deadline=None):
    """Current cards closest to a whole card text, for "update the existing card".

    Each line is its own recall query and a card earns (window - rank) for every line
    that ranks it in the window. One query over the whole text keeps only the first
    RECALL_MAX_TERMS terms: on the real 2026-11-12 case (a new card about device test
    packages filling C, written while the worktree card about filling C already
    existed) it did not list the old card at all, and identity-text overlap scored
    that pair 0.14, below most unrelated pairs. Line voting ranked it first.
    Superseded cards, pending captures and the excluded paths never count.
    Stops early at `deadline` (time.monotonic()) and returns what it has."""
    import time
    limit = memspec.SAME_CLASS_LIMIT if limit is None else limit
    window = memspec.SAME_CLASS_WINDOW
    skipped = {str(path).replace("\\", "/") for path in exclude}
    votes = {}
    found = {}
    for query in _card_query_lines(text):
        if deadline is not None and time.monotonic() >= deadline:
            break
        result = recall_index(vault, query, limit=window * 2, automatic=True)
        # A hit only in the body is a shared word, not a shared topic: on a new card
        # about subtitle fonts, body-only hits listed three unrelated cards.
        hits = [hit for hit in result.get("results", ())
                if hit.get("is_card") and not memspec.is_pending_capture(hit["card_path"])
                and hit["card_path"] not in skipped and not _is_superseded(hit)
                and set(hit.get("hit_fields") or ()) & _SAME_CLASS_FIELDS]
        for rank, hit in enumerate(hits[:window]):
            votes[hit["card_path"]] = votes.get(hit["card_path"], 0) + window - rank
            found.setdefault(hit["card_path"], hit)
    ranked = sorted((path for path in votes if votes[path] >= memspec.SAME_CLASS_MIN_VOTES),
                    key=lambda path: (-votes[path], path))[:limit]
    return [dict(found[path], votes=votes[path]) for path in ranked]


def _write_card(path, frontmatter, body):
    path.write_text(f"---\n{frontmatter}\n---\n{body}\n", encoding="utf-8")


def _selftest():
    import shutil
    import subprocess
    import tempfile
    import threading

    checks = []

    def run_cli(*arguments):
        return subprocess.run(
            [sys.executable, str(Path(__file__).resolve()), *map(str, arguments)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )

    try:
        with tempfile.TemporaryDirectory(prefix="memsearch-") as temp_dir:
            vault = Path(temp_dir).resolve()
            no_index_vault = vault / "empty-vault"
            no_index_vault.mkdir()
            no_index_before = list(no_index_vault.rglob("*"))
            no_index_query = run_cli(
                "query", "missing-index-fixture", "--vault", no_index_vault
            )
            no_index_recall = run_cli(
                "recall", "find missing index fixture", "--vault", no_index_vault
            )
            no_index_query_payload = json.loads(no_index_query.stdout)
            no_index_recall_payload = json.loads(no_index_recall.stdout)
            checks.append(
                (
                    "No-index query and recall stay read-only and explicit",
                    no_index_query.returncode == 1
                    and no_index_recall.returncode == 1
                    and no_index_query_payload.get("error") == "no-index"
                    and no_index_recall_payload.get("error") == "no-index"
                    and "guidance" in no_index_query_payload
                    and "guidance" in no_index_recall_payload
                    and "count" not in no_index_query_payload
                    and "count" not in no_index_recall_payload
                    and list(no_index_vault.rglob("*")) == no_index_before,
                )
            )

            missing_vault = vault / "path-does-not-exist"
            missing_query = run_cli(
                "query", "missing-path-fixture", "--vault", missing_vault
            )
            missing_payload = json.loads(missing_query.stdout)
            checks.append(
                (
                    "Missing vault path is an explicit error",
                    missing_query.returncode == 1
                    and missing_payload.get("error") == "FileNotFoundError"
                    and "does not exist" in missing_payload.get("message", "")
                    and not missing_vault.exists(),
                )
            )

            bilingual = vault / "bilingual.md"
            english = vault / "english.md"
            mixed = vault / "mixed.md"
            front = vault / "front.md"
            body = vault / "body.md"
            other = vault / "other.md"
            old_decision = vault / "old-decision.md"
            current_decision = vault / "current-decision.md"
            memory_index = vault / memspec.MEMORY_INDEX_FILENAME
            private_view = vault / "_VIEW.md"
            private_directory = vault / "_compact_notes"
            private_nested = private_directory / "machine-note.md"
            nonfrontmatter = vault / "plain-note.md"
            blank_metadata = vault / "blank-metadata.md"
            closed_project = vault / "closed-project.md"
            _write_card(
                bilingual,
                "name: 雙語路由卡\ndescription: bilingual CLI routing fixture\naliases: [routealias, relayalias]\nscope: infra",
                "這張卡記錄中文無空格檢索事故與修復。",
            )
            _write_card(
                english,
                "name: Failure Ledger\ndescription: resilient gemini recovery evidence\naliases: [ledger]\nscope: infra",
                "A deterministic English memory card.",
            )
            _write_card(
                mixed,
                "name: 星橋 Memory Bridge\ndescription: 中英 mixed lookup\nscope: governance-core",
                "Cross-language bridge content.",
            )
            _write_card(
                front,
                "name: priorityneedle precedence rule\ndescription: frontmatter ranking case\nscope: data",
                "One field occurrence.",
            )
            _write_card(
                body,
                "name: Body-only Card\ndescription: ranking control\nscope: data",
                "priorityneedle priorityneedle priorityneedle in body only.",
            )
            _write_card(
                other,
                "name: Spare Card\ntags:\n  - sparetag",
                "Unrelated control content with ordinarynostatusneedle.",
            )
            _write_card(
                old_decision,
                "\n".join(
                    (
                        "name: Retired Supersession Fixture",
                        "description: supersessionfixture historical decision",
                        "decision_key: search-contract",
                        f"{memspec.DECISION_STATUS_FIELD}: {memspec.SUPERSEDED_DECISION_STATUS}",
                        f"{memspec.SUPERSEDED_BY_FIELD}: {current_decision.name}",
                    )
                ),
                "supersessionfixture legacydirectionneedle provenance remains retained.",
            )
            _write_card(
                current_decision,
                "\n".join(
                    (
                        "name: Current Supersession Fixture",
                        "description: supersessionfixture current decision",
                        "decision_key: search-contract",
                        f"{memspec.DECISION_STATUS_FIELD}: {memspec.ACTIVE_DECISION_STATUS}",
                    )
                ),
                "supersessionfixture governs the present read path.",
            )
            memory_index.write_text(
                "# Memory Index\nmemoryindexonlyneedle\n",
                encoding="utf-8",
            )
            private_view.write_text(
                "# Generated View\nprivateviewonlyneedle\n",
                encoding="utf-8",
            )
            private_directory.mkdir()
            _write_card(
                private_nested,
                "name: Hidden Machine Note\ndescription: path exclusion fixture",
                "nestedprivateonlyneedle",
            )
            nonfrontmatter.write_text(
                "# Machine note\nplainnoncardneedle\n",
                encoding="utf-8",
            )
            _write_card(
                blank_metadata,
                "scope: archaeology",
                "blankmetadataneedle",
            )
            _write_card(
                closed_project,
                "\n".join(
                    (
                        "name: Closed Project Fixture",
                        "description: closedprojectneedle finished project",
                        f"{memspec.DECISION_STATUS_FIELD}: {memspec.CLOSED_CARD_STATUS}",
                        f"{memspec.CLOSED_AT_FIELD}: 2026-09-09",
                        "metadata:",
                        f"  type: {memspec.CARD_TYPE_PROJECT}",
                    )
                ),
                "closedprojectneedle stays reachable after the project closed.",
            )

            initial = build_index(vault)
            fresh_index_before = sorted(
                (
                    path.relative_to(vault).as_posix(),
                    path.stat().st_size,
                    path.stat().st_mtime_ns,
                )
                for path in _db_path(vault).parent.rglob("*")
                if path.is_file()
            )
            zero_query = query_index(vault, "definitelyabsentqueryfixture")
            fresh_index_after = sorted(
                (
                    path.relative_to(vault).as_posix(),
                    path.stat().st_size,
                    path.stat().st_mtime_ns,
                )
                for path in _db_path(vault).parent.rglob("*")
                if path.is_file()
            )
            checks.append(
                (
                    "Indexed zero-hit query keeps the established empty-result shape",
                    zero_query
                    == {
                        "query": "definitelyabsentqueryfixture",
                        "count": 0,
                        "results": [],
                        "guidance": [],
                    }
                    and fresh_index_after == fresh_index_before,
                )
            )
            connection = sqlite3.connect(str(_db_path(vault)))
            try:
                indexed_metadata = connection.execute(
                    "SELECT status, superseded_by FROM cards WHERE card_path = ?",
                    (old_decision.name,),
                ).fetchone()
                indexed_markers = dict(
                    connection.execute("SELECT card_path, is_card FROM cards")
                )
            finally:
                connection.close()
            checks.append(
                (
                    "Underscore path segment excluded",
                    private_nested.relative_to(vault).as_posix() not in indexed_markers
                    and query_index(
                        vault, "nestedprivateonlyneedle", include_noncard=True
                    )["count"]
                    == 0
                    and recall_index(
                        vault, "find nestedprivateonlyneedle", include_noncard=True
                    )["count"]
                    == 0,
                )
            )
            cli_noncard_query = subprocess.run(
                [
                    sys.executable,
                    str(Path(__file__).resolve()),
                    "query",
                    "plainnoncardneedle",
                    "--vault",
                    str(vault),
                    "--include-noncard",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            cli_noncard_recall = subprocess.run(
                [
                    sys.executable,
                    str(Path(__file__).resolve()),
                    "recall",
                    "find blankmetadataneedle",
                    "--vault",
                    str(vault),
                    "--include-noncard",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            noncard_query_results = json.loads(cli_noncard_query.stdout)["results"]
            noncard_recall_results = json.loads(cli_noncard_recall.stdout)["results"]
            checks.append(
                (
                    "Non-card default exclusion and archaeology opt-in",
                    indexed_markers[nonfrontmatter.name] == 0
                    and indexed_markers[blank_metadata.name] == 0
                    and query_index(vault, "plainnoncardneedle")["count"] == 0
                    and recall_index(vault, "find blankmetadataneedle")["count"] == 0
                    and cli_noncard_query.returncode == 0
                    and cli_noncard_recall.returncode == 0
                    and len(noncard_query_results) == 1
                    and noncard_query_results[0]["path"] == str(nonfrontmatter.resolve())
                    and noncard_query_results[0]["is_card"] is False
                    and len(noncard_recall_results) == 1
                    and noncard_recall_results[0]["path"] == str(blank_metadata.resolve())
                    and noncard_recall_results[0]["is_card"] is False,
                )
            )
            normal_query = query_index(vault, "resilient")
            normal_recall = recall_index(vault, "recover resilient evidence")
            checks.append(
                (
                    "Normal card unaffected by non-card filter",
                    indexed_markers[english.name] == 1
                    and normal_query["results"][0]["path"] == str(english.resolve())
                    and normal_query["results"][0]["is_card"] is True
                    and normal_recall["results"][0]["path"] == str(english.resolve())
                    and normal_recall["results"][0]["is_card"] is True,
                )
            )
            default_query = query_index(vault, "supersessionfixture")
            default_recall = recall_index(vault, "load supersessionfixture decision")
            checks.append(
                (
                    "Default query and recall exclude superseded",
                    indexed_metadata
                    == (
                        memspec.SUPERSEDED_DECISION_STATUS,
                        current_decision.name,
                    )
                    and {item["path"] for item in default_query["results"]}
                    == {str(current_decision.resolve())}
                    and {item["path"] for item in default_recall["results"]}
                    == {str(current_decision.resolve())}
                    and default_query["guidance"] == []
                    and default_recall["guidance"] == [],
                )
            )
            cli_query_all = subprocess.run(
                [
                    sys.executable,
                    str(Path(__file__).resolve()),
                    "query",
                    "supersessionfixture",
                    "--vault",
                    str(vault),
                    "--include-superseded",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            cli_recall_all = subprocess.run(
                [
                    sys.executable,
                    str(Path(__file__).resolve()),
                    "recall",
                    "load supersessionfixture decision",
                    "--vault",
                    str(vault),
                    "--include-superseded",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            all_query_results = json.loads(cli_query_all.stdout)["results"]
            all_recall_results = json.loads(cli_recall_all.stdout)["results"]
            expected_decisions = {
                str(old_decision.resolve()),
                str(current_decision.resolve()),
            }
            checks.append(
                (
                    "Include-superseded archaeology returns both cards",
                    cli_query_all.returncode == 0
                    and cli_recall_all.returncode == 0
                    and {item["path"] for item in all_query_results} == expected_decisions
                    and {item["path"] for item in all_recall_results} == expected_decisions
                    and json.loads(cli_query_all.stdout)["guidance"] == []
                    and json.loads(cli_recall_all.stdout)["guidance"] == []
                    and any(
                        item["path"] == str(old_decision.resolve())
                        and item[memspec.DECISION_STATUS_FIELD]
                        == memspec.SUPERSEDED_DECISION_STATUS
                        and item[memspec.SUPERSEDED_BY_FIELD] == current_decision.name
                        for item in all_query_results
                    ),
                )
            )
            expected_guidance = [
                _CURRENT_DECISION_GUIDANCE + str(current_decision.resolve())
            ]
            guidance_query = query_index(vault, "legacydirectionneedle")
            guidance_recall = recall_index(vault, "recall legacydirectionneedle")
            checks.append(
                (
                    "Superseded result points to current decision",
                    guidance_query["count"] == 0
                    and guidance_query["guidance"] == expected_guidance
                    and guidance_recall["count"] == 0
                    and guidance_recall["guidance"] == expected_guidance,
                )
            )
            # 2026-09-09 收斂第 4 條：`closed` 只改目錄位置，喚回語意不變。這道檢查
            # 就是那句話的機器證明——把它接成排除條件，結案專案的知識會整批消失。
            closed_query = query_index(vault, "closedprojectneedle")
            closed_recall = recall_index(vault, "find closedprojectneedle")
            checks.append(
                (
                    "Closed status moves the view only; the card stays searchable",
                    {item["path"] for item in closed_query["results"]}
                    == {str(closed_project.resolve())}
                    and {item["path"] for item in closed_recall["results"]}
                    == {str(closed_project.resolve())}
                    and closed_query["results"][0][memspec.DECISION_STATUS_FIELD]
                    == memspec.CLOSED_CARD_STATUS
                    and closed_query["guidance"] == []
                    and closed_recall["guidance"] == [],
                )
            )
            ordinary_query = query_index(vault, "ordinarynostatusneedle")
            ordinary_recall = recall_index(vault, "find ordinarynostatusneedle")
            checks.append(
                (
                    "Card without status remains eligible",
                    ordinary_query["results"][0]["path"] == str(other.resolve())
                    and ordinary_recall["results"][0]["path"] == str(other.resolve()),
                )
            )
            checks.append(("English term", query_index(vault, "resilient")["results"][0]["path"] == str(english.resolve())))
            checks.append(("Chinese trigram", query_index(vault, "中文無空格")["results"][0]["path"] == str(bilingual.resolve())))
            checks.append(
                (
                    "Index and underscore views excluded",
                    query_index(vault, "memoryindexonlyneedle")["count"] == 0
                    and query_index(vault, "privateviewonlyneedle")["count"] == 0,
                )
            )
            cli_query = subprocess.run(
                [sys.executable, str(Path(__file__).resolve()), "query", "routealias", "--vault", str(vault)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            cli_payload = json.loads(cli_query.stdout)
            alias_results = cli_payload["results"]
            checks.append(
                (
                    "Alias hit",
                    cli_query.returncode == 0
                    and len(alias_results) == 1
                    and alias_results[0]["path"] == str(bilingual.resolve())
                    and memspec.ALIASES_FIELD in alias_results[0]["hit_fields"],
                )
            )
            cli_recall = subprocess.run(
                [sys.executable, str(Path(__file__).resolve()), "recall",
                 "how do I drive gemini from a terminal", "--vault", str(vault)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            recall_payload = json.loads(cli_recall.stdout)
            checks.append(
                (
                    "English natural-sentence recall",
                    cli_recall.returncode == 0
                    and recall_payload["results"][0]["path"] == str(english.resolve()),
                )
            )
            chinese_recall = recall_index(vault, "怎麼用星橋處理未知噪音")
            checks.append(
                (
                    "Chinese natural-sentence bigram recall",
                    chinese_recall["results"][0]["path"] == str(mixed.resolve())
                    and "星橋" in chinese_recall["terms"],
                )
            )
            long_chinese_noise = (
                "這是一段刻意放在前方而且完全不相關的中文噪音內容"
                "用來模擬使用者描述背景脈絡最後才說"
            )
            latin_tail_recall = recall_index(vault, long_chinese_noise + " gemini")
            checks.append(
                (
                    "Long Chinese prompt retains trailing Latin keyword",
                    latin_tail_recall["results"][0]["path"] == str(english.resolve())
                    and "gemini" in latin_tail_recall["terms"]
                    and len(latin_tail_recall["terms"]) == memspec.RECALL_MAX_TERMS,
                )
            )
            chinese_tail_recall = recall_index(vault, long_chinese_noise + "星橋")
            checks.append(
                (
                    "Long Chinese prompt samples trailing Chinese keyword",
                    chinese_tail_recall["results"][0]["path"] == str(mixed.resolve())
                    and "星橋" in chinese_tail_recall["terms"]
                    and len(chinese_tail_recall["terms"]) == memspec.RECALL_MAX_TERMS,
                )
            )
            checks.append(
                (
                    "All-noise recall is empty",
                    recall_index(vault, "quartz zebras frolic beyond nebula")["count"] == 0,
                )
            )
            # U59：泛詞不算命中。這張卡的本文含「今天」，2026-09-06 之前一句無關的
            # 「今天天氣如何」就靠這種詞注入 7 張卡。
            generic_card = vault / "genericwordfixture.md"
            generic_card.write_text(
                "---\nname: genericwordfixture\ndescription: 泛詞測試卡\n---\n"
                "今天我們把星塵處理掉了，之後不會再提。\n",
                encoding="utf-8",
            )
            identity_card = vault / "identityfixture.md"
            identity_card.write_text(
                "---\nname: 星塵政策\ndescription: 身分欄命中測試卡\n---\nbody\n",
                encoding="utf-8",
            )
            mark_stale(vault)
            generic_recall = recall_index(vault, "今天天氣如何")
            checks.append(
                (
                    "泛詞不算命中：整句話只剩泛詞就一張卡都不注入",
                    generic_recall["count"] == 0 and "今天" in generic_recall["terms"],
                )
            )
            single_bigram = recall_index(vault, "星塵在哪裡")
            checks.append(
                (
                    "單一中文二元組只認身分欄：碰到卡名算命中，只碰到本文不算",
                    single_bigram["terms"] == ["星塵"]
                    and [item["path"] for item in single_bigram["results"]]
                    == [str(identity_card.resolve())],
                )
            )
            generic_card.unlink()
            identity_card.unlink()
            # U59 追加：英文路徑的三個洞。2026-09-06 真機實測「how do I tie a bow
            # tie」注入 27 張卡，全是 tie 撞進 tier／tiered／service_tier 的字首。
            english_generic_card = vault / "englishgenericfixture.md"
            english_generic_card.write_text(
                "---\nname: englishgenericfixture\ndescription: english stopword card\n---\n"
                "How to do this the right way, of course.\n",
                encoding="utf-8",
            )
            suffix_card = vault / "suffixfixture.md"
            suffix_card.write_text(
                "---\nname: Debug this fixture\ndescription: suffix boundary card\n"
                "aliases:\n  - Debug看log不要screenshot\n---\nDebug directly, no screenshots.\n",
                encoding="utf-8",
            )
            prefix_card = vault / "prefixfixture.md"
            prefix_card.write_text(
                "---\nname: prefixfixture\ndescription: prefix collision card\n"
                "aliases:\n  - service_tier priority removed\n---\ntiered exit ladder only.\n",
                encoding="utf-8",
            )
            longword_card = vault / "longwordfixture.md"
            longword_card.write_text(
                "---\nname: longwordfixture\ndescription: long-word body card\n---\n"
                "capital allocation guardrail for this book.\n",
                encoding="utf-8",
            )
            mark_stale(vault)
            stopword_recall = recall_index(vault, "how do")
            checks.append(
                (
                    "英文泛詞不算命中：how／do 都在泛詞表，整句話不注入",
                    stopword_recall["count"] == 0 and {"how", "do"} <= set(stopword_recall["terms"]),
                )
            )
            suffix_recall = recall_index(vault, "bug")
            checks.append(
                (
                    "≤3 字母英文詞認字尾：bug 命中 debug 的字尾（真字根）",
                    [item["path"] for item in suffix_recall["results"]]
                    == [str(suffix_card.resolve())],
                )
            )
            prefix_recall = recall_index(vault, "tie")
            checks.append(
                (
                    "≤3 字母英文詞不認字首：tie 不命中 tier／tiered 的字首（純巧合）",
                    prefix_recall["count"] == 0,
                )
            )
            longword_recall = recall_index(vault, "capital")
            checks.append(
                (
                    "≥4 字母英文詞維持子字串比對：capital 命中 body 內的 capital 一樣算",
                    [item["path"] for item in longword_recall["results"]]
                    == [str(longword_card.resolve())],
                )
            )
            english_generic_card.unlink()
            suffix_card.unlink()
            prefix_card.unlink()
            longword_card.unlink()
            mark_stale(vault)
            empty_recall = recall_index(vault, "I a x \t")
            checks.append(
                ("Empty recall term set", empty_recall["count"] == 0 and empty_recall["terms"] == [])
            )
            special_recall = recall_index(vault, 'gemini (OR) "noise" + wildcard*')
            checks.append(
                (
                    "FTS-special tokens are escaped",
                    special_recall["results"][0]["path"] == str(english.resolve()),
                )
            )
            connection = sqlite3.connect(str(_db_path(vault)))
            try:
                with connection:
                    connection.executescript(
                        """
                        DROP TABLE cards_fts;
                        DROP TABLE cards;
                        CREATE TABLE cards (
                            id INTEGER PRIMARY KEY,
                            card_path TEXT NOT NULL UNIQUE,
                            mtime_ns INTEGER NOT NULL,
                            size INTEGER NOT NULL,
                            name TEXT NOT NULL,
                            description TEXT NOT NULL,
                            fm_aliases TEXT NOT NULL,
                            fm_scope TEXT NOT NULL,
                            body TEXT NOT NULL
                        );
                        CREATE VIRTUAL TABLE cards_fts USING fts5(
                            card_path UNINDEXED, name, description, fm_aliases, fm_scope, body,
                            tokenize='trigram'
                        );
                        """
                    )
                    for legacy_path in _markdown_files(vault) + [memory_index, private_view]:
                        legacy_stat = legacy_path.stat()
                        legacy_fields = _read_card(legacy_path)
                        cursor = connection.execute(
                            """
                            INSERT INTO cards(card_path, mtime_ns, size, name, description, fm_aliases, fm_scope, body)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                legacy_path.name,
                                legacy_stat.st_mtime_ns,
                                legacy_stat.st_size,
                                legacy_fields["name"],
                                legacy_fields["description"],
                                legacy_fields[memspec.ALIASES_FIELD],
                                legacy_fields[memspec.SCOPE_FIELD],
                                legacy_fields["body"],
                            ),
                        )
                        _replace_fts_row(
                            connection,
                            cursor.lastrowid,
                            legacy_path.name,
                            legacy_fields,
                        )
                    connection.execute(
                        "UPDATE search_meta SET value = ? WHERE key = ?",
                        ("4", _FTS_FORMAT_KEY),
                    )
            finally:
                connection.close()
            migrated_recall = recall_index(vault, "怎麼用星橋處理未知噪音")
            checks.append(
                (
                    "Legacy index format auto-rebuild",
                    migrated_recall["results"][0]["path"] == str(mixed.resolve())
                    and query_index(vault, "memoryindexonlyneedle")["count"] == 0
                    and query_index(vault, "privateviewonlyneedle")["count"] == 0
                    and query_index(vault, "legacydirectionneedle")["guidance"]
                    == [_CURRENT_DECISION_GUIDANCE + str(current_decision.resolve())],
                )
            )
            checks.append(("Frontmatter first", query_index(vault, "priorityneedle")["results"][0]["path"] == str(front.resolve())))

            time.sleep(0.01)
            mixed.write_text(mixed.read_text(encoding="utf-8") + "新鮮索引自動重建證據\n", encoding="utf-8")
            future = time.time() + 1.0
            os.utime(mixed, (future, future))
            old_db = time.time() - memspec.FTS_STALE_SECONDS - 2.0
            os.utime(_db_path(vault), (old_db, old_db))
            stale_payload = query_index(vault, "自動重建證據")
            stale_results = stale_payload["results"]
            checks.append(("Stale incremental rebuild", bool(stale_results) and stale_results[0]["path"] == str(mixed.resolve())))
            checks.append(
                (
                    "Stale incremental update is declared",
                    stale_payload.get("index_updated") is True,
                )
            )

            grace_vault = Path(tempfile.mkdtemp(prefix="epitype-grace-"))
            grace_old = grace_vault / "old.md"
            grace_old.write_text("---\nname: Old\ndescription: graceoldneedle\n---\n", encoding="utf-8")
            build_index(grace_vault)
            grace_db = _db_path(grace_vault)
            grace_young = grace_vault / "young.md"
            grace_young.write_text("---\nname: Young\ndescription: graceyoungneedle\n---\n", encoding="utf-8")
            grace_now = time.time()
            os.utime(grace_old, (grace_now - 2000, grace_now - 2000))
            os.utime(grace_db, (grace_now - 100, grace_now - 100))
            os.utime(grace_young, (grace_now - 90, grace_now - 90))
            inside_window = _is_stale(grace_vault, grace_db)
            os.utime(grace_db, (grace_now - 1000, grace_now - 1000))
            os.utime(grace_young, (grace_now - 990, grace_now - 990))
            checks.append((
                "Card inside grace window indexes once the index itself ages out",
                not inside_window
                and _is_stale(grace_vault, grace_db)
                and query_index(grace_vault, "graceyoungneedle")["results"][0]["path"] == str(grace_young.resolve()),
            ))
            shutil.rmtree(grace_vault, ignore_errors=True)

            manifest_vault = Path(tempfile.mkdtemp(prefix="epitype-manifest-")).resolve()
            manifest_card = manifest_vault / "mutable.md"
            _write_card(
                manifest_card,
                "name: Mutable Card\ndescription: originalmanifestneedle",
                "originalmanifestneedle",
            )
            build_index(manifest_vault)
            preserved_mtime = manifest_card.stat().st_mtime_ns
            _write_card(
                manifest_card,
                "name: Mutable Card\ndescription: replacementmanifestneedle-longer",
                "replacementmanifestneedle-longer",
            )
            os.utime(manifest_card, ns=(preserved_mtime, preserved_mtime))
            manifest_db = _db_path(manifest_vault)
            old_manifest_db = time.time() - memspec.FTS_STALE_SECONDS - 2.0
            os.utime(manifest_db, (old_manifest_db, old_manifest_db))
            changed_manifest = query_index(manifest_vault, "replacementmanifestneedle")
            checks.append((
                "Manifest notices a size change with a preserved mtime",
                changed_manifest.get("index_updated") is True
                and changed_manifest["count"] == 1
                and query_index(manifest_vault, "originalmanifestneedle")["count"] == 0,
            ))

            manifest_card.unlink()
            os.utime(manifest_db, (old_manifest_db, old_manifest_db))
            deleted_manifest = query_index(manifest_vault, "replacementmanifestneedle")
            checks.append((
                "Manifest notices a deleted card",
                deleted_manifest.get("index_updated") is True
                and deleted_manifest["count"] == 0,
            ))
            shutil.rmtree(manifest_vault, ignore_errors=True)

            yaml_end_vault = Path(tempfile.mkdtemp(prefix="epitype-yaml-end-")).resolve()
            yaml_end_card = yaml_end_vault / "yaml-end.md"
            yaml_end_card.write_text(
                "---\nname: YAML End Card\ndescription: yamlendfrontmatterneedle\n"
                "status: active\n...\nyamlendbodyneedle\n",
                encoding="utf-8",
            )
            build_index(yaml_end_vault)
            checks.append((
                "YAML document end marker closes frontmatter consistently",
                query_index(yaml_end_vault, "yamlendfrontmatterneedle")["count"] == 1
                and query_index(yaml_end_vault, "yamlendbodyneedle")["count"] == 1,
            ))
            shutil.rmtree(yaml_end_vault, ignore_errors=True)

            outside_card = vault.parent / "outside-symlink-card.md"
            outside_card.write_text(
                "---\nname: Outside\ndescription: outsidesymlinkneedle\n---\n",
                encoding="utf-8",
            )
            linked_card = vault / "linked-outside.md"
            try:
                linked_card.symlink_to(outside_card)
                link_supported = True
            except OSError:
                link_supported = False
            checks.append((
                "vault scan never follows a file symlink outside the vault",
                not link_supported or linked_card not in _markdown_files(vault),
            ))
            if linked_card.is_symlink():
                linked_card.unlink()
            outside_card.unlink(missing_ok=True)

            outside_dir = vault.parent / "outside-linked-dir"
            outside_dir.mkdir(exist_ok=True)
            (outside_dir / "leaked.md").write_text(
                "---\nname: Leaked\ndescription: leakeddirneedle\n---\n", encoding="utf-8"
            )
            linked_dir = vault / "linked-dir"
            dir_link_supported = True
            try:
                if os.name == "nt":
                    import _winapi

                    _winapi.CreateJunction(str(outside_dir), str(linked_dir))
                else:
                    linked_dir.symlink_to(outside_dir, target_is_directory=True)
            except (OSError, AttributeError, ImportError):
                dir_link_supported = False
            checks.append((
                "vault scan never enters a directory junction or symlink",
                not dir_link_supported
                or not any(str(path).startswith(str(linked_dir)) for path in _markdown_files(vault)),
            ))
            if dir_link_supported:
                try:
                    linked_dir.rmdir()
                except OSError:
                    linked_dir.unlink()
            shutil.rmtree(outside_dir, ignore_errors=True)

            hidden_dir = vault / ".tooling"
            hidden_dir.mkdir()
            (hidden_dir / "state.md").write_text(
                "---\nname: State\ndescription: hiddendirneedle\n---\n", encoding="utf-8"
            )
            checks.append((
                "vault scan skips dot-directories, which hold tooling state and never cards",
                all(".tooling" not in path.parts for path in _markdown_files(vault)),
            ))
            shutil.rmtree(hidden_dir, ignore_errors=True)

            scale_vault = Path(tempfile.mkdtemp(prefix="epitype-scale-")).resolve()
            (scale_vault / "nested").mkdir()
            for index in range(300):
                _write_card(
                    scale_vault / ("nested" if index % 2 else "") / f"card-{index:03d}.md",
                    f"name: Scale {index}\ndescription: scaleneedle{index:03d}",
                    f"scale body {index}",
                )
            resolve_calls = []
            original_resolve = Path.resolve

            def counting_resolve(self, *arguments, **keywords):
                resolve_calls.append(self)
                return original_resolve(self, *arguments, **keywords)

            Path.resolve = counting_resolve
            try:
                scan_started = time.perf_counter()
                scale_scan = _scan_vault(scale_vault)
                scan_seconds = time.perf_counter() - scan_started
            finally:
                Path.resolve = original_resolve
            checks.append((
                "vault scan lists 300 cards without resolving any path and within budget",
                len(scale_scan) == 300 and not resolve_calls and scan_seconds < 2.0,
            ))
            build_index(scale_vault)
            scale_recall = recall_index(scale_vault, "scaleneedle007")
            checks.append((
                "recall results carry the vault-relative card_path beside the absolute path",
                scale_recall["count"] == 1
                and scale_recall["results"][0]["card_path"] == "nested/card-007.md"
                and scale_recall["results"][0]["path"] == str(scale_vault / "nested" / "card-007.md"),
            ))
            shutil.rmtree(scale_vault, ignore_errors=True)

            hygiene_terms = _recall_terms("我們的虛擬單，怎麼會出現這個？——實單 R 研究")
            checks.append((
                "recall terms keep content bigrams and drop particles and punctuation fragments",
                {"虛擬", "擬單", "出現", "實單", "研究"} <= set(hygiene_terms)
                and not {"我們", "們的", "的虛", "怎麼", "麼會", "這個", "——", "？"} & set(hygiene_terms),
            ))

            other.write_text(other.read_text(encoding="utf-8") + "concurrentwriteproof\n", encoding="utf-8")
            concurrent_mtime = time.time() + 2.0
            os.utime(other, (concurrent_mtime, concurrent_mtime))
            workers = 8
            barrier = threading.Barrier(workers)
            outcomes = [None] * workers

            def concurrent_build(index):
                try:
                    barrier.wait()
                    outcomes[index] = build_index(vault)
                except (OSError, sqlite3.Error, threading.BrokenBarrierError) as exc:
                    outcomes[index] = exc

            threads = [threading.Thread(target=concurrent_build, args=(index,)) for index in range(workers)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            connection = sqlite3.connect(str(_db_path(vault)))
            try:
                integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
                card_count = connection.execute("SELECT count(*) FROM cards").fetchone()[0]
                fts_count = connection.execute("SELECT count(*) FROM cards_fts").fetchone()[0]
            finally:
                connection.close()
            concurrent_ok = (
                initial["status"] == "built"
                and all(isinstance(outcome, dict) for outcome in outcomes)
                and any(outcome["status"] == "built" for outcome in outcomes)
                and integrity == "ok"
                and card_count == 11
                and fts_count == 11
                and query_index(vault, "concurrentwriteproof")["results"][0]["path"]
                == str(other.resolve())
            )
            checks.append(("Concurrent build without tears", concurrent_ok))

        with tempfile.TemporaryDirectory(prefix="epitype-legacy-index-") as temp_dir:
            legacy_vault = Path(temp_dir).resolve()
            legacy_card = legacy_vault / "retained.md"
            _write_card(
                legacy_card,
                "name: Retained Index Card\ndescription: retainedlegacyfixture\nscope: infra",
                "Existing index rows must survive the directory migration.",
            )
            build_index(legacy_vault)
            current_directory = _db_path(legacy_vault).parent
            legacy_directory = _legacy_db_path(legacy_vault).parent
            current_directory.rename(legacy_directory)
            migration = build_index(legacy_vault)
            migrated_query = query_index(legacy_vault, "retainedlegacyfixture")
            checks.append(
                (
                    "Legacy index directory migrates through build and remains searchable",
                    migration.get("index_migrated_from") == str(legacy_directory)
                    and _db_path(legacy_vault).is_file()
                    and not legacy_directory.exists()
                    and migrated_query["results"][0]["path"]
                    == str(legacy_card.resolve()),
                )
            )

        with tempfile.TemporaryDirectory(prefix="epitype-read-migration-") as temp_dir:
            read_vault = Path(temp_dir).resolve()
            read_card = read_vault / "read.md"
            _write_card(
                read_card,
                "name: Read Migration Card\ndescription: readmigrationfixture\nscope: infra",
                "Query and recall both migrate the existing snapshot on first read.",
            )
            build_index(read_vault)
            read_current = _db_path(read_vault).parent
            read_legacy = _legacy_db_path(read_vault).parent
            os.replace(read_current, read_legacy)
            read_query = query_index(read_vault, "readmigrationfixture")
            checks.append(
                (
                    "Query migrates a legacy index on read",
                    read_query["count"] == 1
                    and read_current.is_dir()
                    and not read_legacy.exists(),
                )
            )
            os.replace(read_current, read_legacy)
            read_recall = recall_index(read_vault, "find readmigrationfixture")
            checks.append(
                (
                    "Recall migrates a legacy index on read",
                    read_recall["count"] == 1
                    and read_current.is_dir()
                    and not read_legacy.exists(),
                )
            )

        with tempfile.TemporaryDirectory(prefix="epitype-pending-migration-") as temp_dir:
            pending_vault = Path(temp_dir).resolve()
            pending_card = pending_vault / "pending.md"
            _write_card(
                pending_card,
                "name: Pending Migration Card\ndescription: pendingmigrationfixture\nscope: infra",
                "A blocked rename still reads the legacy snapshot.",
            )
            build_index(pending_vault)
            pending_current = _db_path(pending_vault).parent
            pending_legacy = _legacy_db_path(pending_vault).parent
            os.replace(pending_current, pending_legacy)
            real_replace = os.replace

            def blocked_replace(source, destination):
                if Path(source) == pending_legacy and Path(destination) == pending_current:
                    raise PermissionError("synthetic blocked index migration")
                return real_replace(source, destination)

            os.replace = blocked_replace
            try:
                pending_query = query_index(pending_vault, "pendingmigrationfixture")
                pending_recall = recall_index(
                    pending_vault, "find pendingmigrationfixture"
                )
            finally:
                os.replace = real_replace
            checks.append(
                (
                    "Blocked read migration falls back to the legacy snapshot",
                    pending_query["count"] == 1
                    and pending_recall["count"] == 1
                    and pending_query.get("index_migration_pending") is True
                    and pending_recall.get("index_migration_pending") is True
                    and pending_legacy.is_dir()
                    and not pending_current.exists(),
                )
            )

        with tempfile.TemporaryDirectory(prefix="epitype-dual-index-") as temp_dir:
            dual_vault = Path(temp_dir).resolve()
            dual_card = dual_vault / "current.md"
            _write_card(
                dual_card,
                "name: Current Index Card\ndescription: currentindexfixture\nscope: infra",
                "The current index wins when both directories exist.",
            )
            build_index(dual_vault)
            dual_legacy_directory = _legacy_db_path(dual_vault).parent
            dual_legacy_directory.mkdir()
            dual_query = query_index(dual_vault, "currentindexfixture")
            checks.append((
                "CJK punctuation cannot attach to a recalled identifier",
                all(recall_index(dual_vault, prompt)["count"] == 1 for prompt in (
                    "請查：currentindexfixture。", "「currentindexfixture」",
                    "（currentindexfixture）", "currentindexfixture，無關文字",
                )),
            ))
            checks.append((
                "Technical ASCII identifiers retain their punctuation",
                _recall_terms("node:fs C++ --dry-run A/B.py")
                == ["node:fs", "C++", "--dry-run", "A/B.py"],
            ))
            checks.append(
                (
                    "Current index wins and the legacy directory is disclosed",
                    dual_query["results"][0]["path"] == str(dual_card.resolve())
                    and any(
                        "can be deleted" in warning
                        and str(dual_legacy_directory) in warning
                        for warning in dual_query.get("warnings", ())
                    ),
                )
            )
    except Exception as exc:
        print(f"SELFTEST ERROR {type(exc).__name__}: {exc}", file=sys.stderr)

    passed = sum(bool(ok) for _, ok in checks)
    total = 50
    status = "PASS" if passed == total and len(checks) == total else "FAIL"
    print(f"SELFTEST {status} {passed}/{total}")
    if status != "PASS":
        for name, ok in checks:
            if not ok:
                print(f"FAILED: {name}", file=sys.stderr)
    return 0 if status == "PASS" else 1


def _parser():
    import argparse

    class _JsonArgumentParser(argparse.ArgumentParser):
        def error(self, message):
            print(json.dumps({"error": "usage", "message": message}, ensure_ascii=False, separators=(",", ":")))
            raise SystemExit(2)

    parser = _JsonArgumentParser(description=__doc__)
    parser.add_argument("--selftest", action="store_true")
    subparsers = parser.add_subparsers(dest="command")
    build = subparsers.add_parser("build")
    build.add_argument("vault")
    query = subparsers.add_parser("query", help="Find literal text, including captured evidence.")
    query.add_argument("term")
    query.add_argument("--vault", default=".")
    query.add_argument("--include-superseded", action="store_true")
    query.add_argument("--include-noncard", action="store_true")
    recall = subparsers.add_parser("recall", help="Find cards by topic or alias, excluding pending captures.")
    recall.add_argument("prompt")
    recall.add_argument("--vault", default=".")
    recall.add_argument("--include-superseded", action="store_true")
    recall.add_argument("--include-noncard", action="store_true")
    return parser


def main(argv=None):
    args = _parser().parse_args(argv)
    if args.selftest:
        return _selftest()
    try:
        if args.command == "build":
            payload = build_index(args.vault, prepare_sources=False)
            exit_code = 0 if payload["status"] == "built" else 3
        elif args.command == "query":
            payload = query_index(
                args.vault,
                args.term,
                include_superseded=args.include_superseded,
                include_noncard=args.include_noncard,
            )
            exit_code = 1 if payload.get("error") else 0
        elif args.command == "recall":
            payload = recall_index(
                args.vault,
                args.prompt,
                include_superseded=args.include_superseded,
                include_noncard=args.include_noncard,
            )
            exit_code = 1 if payload.get("error") else 0
        else:
            payload = {"error": "command required", "commands": ["build", "query", "recall"]}
            exit_code = 2
    except (OSError, sqlite3.Error, ValueError) as exc:
        payload = {"error": type(exc).__name__, "message": str(exc)}
        exit_code = 1
    print(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
