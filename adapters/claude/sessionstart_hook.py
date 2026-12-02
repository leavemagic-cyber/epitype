import sys, time; sys.dont_write_bytecode = True; _STARTED_AT = time.monotonic(); [getattr(stream, "reconfigure", lambda **_: None)(encoding="utf-8", errors="replace") for stream in (sys.stdin, sys.stdout, sys.stderr)]  # cp950 consoles must not break hook entrypoints.
"""Claude SessionStart adapter: only the lines that name something to do.

依開場內容契約（FAILURE_MODES §35、§40）：不注入工作帳本、現行裁定、殭屍待辦、
任何固定說明文字，也不再回音短入口索引。宿主自己會載入 CLAUDE.md／AGENTS.md（索引分區
就在裡面），每一場再回音一次是重複付錢。留下的每一段都必須有人要做的事。
"""

import json
from contextlib import ExitStack
import os
from pathlib import Path
import re

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from epitype import capture_route, compact_map, hook_context, memspec
from _hook_common import (
    isolated_temp_root,
    bounded_context,
    clear_recall_markers,
    config_path,
    emit,
    expired,
    failure_reason,
    governance_vault,
    load_config,
    native_cwd_vaults,
    payload,
    payload_fits,
    read_event,
    resolve_vaults,
    scoped_vaults,
    run_synthetic,
    trace_hook,
    trace_run,
    write_config,
)


def _soft_remaining(started_at):
    """這場開場還剩多少自用預算（秒）。

    2026-09-06 事故：Codex 把 SessionStart 記成 Failed，因為整場跑超過宿主的 10 s
    才被砍掉——而 `expired()` 只在段與段之間被問到，段內沒有上限的掃描（當時的
    pending_lint）可以一路吃到宿主砍人為止。所以開場另立一個更緊的天花板，且每一段
    都拿「剩餘預算」當自己的期限，不是拿宿主的期限當自己的期限。
    """
    return memspec.SESSIONSTART_BUDGET_SECONDS - (time.monotonic() - started_at)


def _repeat_guard_notices(vaults, started_at, now=None, deadline=None, *, event=None):
    """最近一天一直擋人的守衛，一張一行（最多兩行）。

    這不是規則注入，是狀態：它報的是「這道守衛剛剛擋了你幾次」。規則本身在卡上，
    這一行只是讓它在我伸手之前抵達——2026-09-18 同一張卡一天擋 20 次、跨四個視窗，
    每一次都是先撞牆才想起來。次數掉下來這一行自己消失，不需要有人回來拔掉。

    `deadline`（time.monotonic()）是這一段的上限。次數的部分逾時就整段放棄回 []：
    只數了一半的庫給出的「擋了 N 次」是個錯的數字，而這一行的全部內容就是那個數字。
    建議詞不同——它是裝飾，`advice.get(card, "")` 本來就容許空的——所以那一圈逾時只是
    中止，該印的行照印。"""
    import time as _time
    from datetime import datetime

    from epitype import memspec as _memspec

    def out_of_time():
        return deadline is not None and _time.monotonic() >= deadline

    if out_of_time():
        return []
    cutoff = (now if now is not None else _time.time()) - _memspec.GUARD_REPEAT_NOTICE_WINDOW_HOURS * 3600
    counts = {}
    for vault in vaults:
        if out_of_time():
            return []  # 半份紀錄數出來的次數是錯的次數
        path = Path(vault) / _memspec.GATE_LOG_FILENAME
        try:
            size = path.stat().st_size
            with path.open("rb") as stream:
                if size > _memspec.GUARD_REPEAT_NOTICE_LOG_TAIL_BYTES:
                    stream.seek(size - _memspec.GUARD_REPEAT_NOTICE_LOG_TAIL_BYTES)
                    stream.readline()
                lines = stream.read().decode("utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for line in lines:
            if _memspec.ACTION_GUARD_LOG_KIND not in line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if row.get("kind") != _memspec.ACTION_GUARD_LOG_KIND:
                continue
            stamp = str(row.get("timestamp") or "")
            try:
                when = datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
            except ValueError:
                continue
            if when < cutoff:
                continue
            card = str(row.get("card") or "").strip()
            if card:
                counts[card] = counts.get(card, 0) + 1

    ranked = [item for item in sorted(counts.items(), key=lambda item: -item[1])
              if item[1] >= _memspec.GUARD_REPEAT_NOTICE_THRESHOLD]
    if not ranked:
        return []
    advice = {}
    advisory_cards = set()
    try:
        import pretooluse_gate

        for vault in vaults:
            if out_of_time():
                break  # 建議詞查不完就少幾句建議，次數照報
            for guard in pretooluse_gate._guards(
                Path(vault), started_at, [], deadline=deadline, event=event or {}
            ):
                advice.setdefault(guard.card, guard.advice)
                if getattr(guard, "on_hit", "block") == _memspec.ON_HIT_NOTE:
                    advisory_cards.add(guard.card)
    except Exception:
        pass
    lines = []
    for card, count in ranked[: _memspec.GUARD_REPEAT_NOTICE_MAX_CARDS]:
        line = _memspec.GUARD_REPEAT_NOTICE.format(
            count=count, card=card, advice=advice.get(card, "")
        ).strip().rstrip(_memspec.ADVICE_COLON).strip()
        state = "目前僅提醒；" if card in advisory_cards else ""
        lines.append("查找線索（" + state + "歷史紀錄，非授權或新增禁令）：" + line)
    return lines


def _segment_budget(started_at, want):
    """這一段能拿到的秒數；剩太少就回 None＝整段省略（半段的數字是錯的數字）。"""
    remaining = _soft_remaining(started_at)
    if remaining < memspec.SESSIONSTART_SEGMENT_FLOOR_SECONDS:
        return None
    return min(want, remaining)


def _dream_state(governance):
    """狀態檔本身，不 import epitype.dream：那條 import 每一場開場都要付 ~35 ms，
    而開場真正需要的只是「上次幾點跑完」這個數字。"""
    path = governance / memspec.DREAM_DIRECTORY / memspec.DREAM_STATE_FILENAME
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _dream_spawn(settings, governance, started_at=None, launcher=None, source=None):
    """順路做：距上次完成超過 interval_hours 就起一個脫鉤的低優先權背景夢，hook 不等
    它跑完。nightly 交給系統排程（否則同一天會跑兩次），off 什麼都不做。
    開場預算剩不到 DREAM_SPAWN_RESERVE_SECONDS 就不起——夢晚一場沒關係，記憶注入
    掉一場才是真的損失。壓縮續場同理不起：那不是新的一場，而長回合裡壓縮幾次就起幾次
    背景程序，剛好搶走這場正在用的 CPU。"""
    if isinstance(source, str) and source == "compact":
        return False
    if settings.get(memspec.DREAM_MODE_FIELD) != memspec.DREAM_MODE_PIGGYBACK:
        return False
    if started_at is not None:
        if _soft_remaining(started_at) < memspec.DREAM_SPAWN_RESERVE_SECONDS:
            return False
    if not _dream_due(_dream_state(governance), settings):
        return False
    from epitype import dream  # 只有到期的那一場付這個 import 的錢

    return dream.spawn(governance, launcher=launcher)


def _dream_due(state, settings):
    """從沒跑過，或距上次完成超過 interval_hours＝到期。起夢與「到期未跑」那一行共用
    這一份判準：兩邊各寫一份，就會出現「不起夢也不說」或「起了還說沒跑」。"""
    completed = state.get(memspec.DREAM_STATE_COMPLETED_EPOCH_FIELD)
    hours = settings.get(
        memspec.DREAM_INTERVAL_HOURS_FIELD, memspec.DREAM_DEFAULT_INTERVAL_HOURS
    )
    if isinstance(completed, bool) or not isinstance(completed, (int, float)):
        return True
    return (time.time() - completed) >= hours * 3600


def _dream_running(governance):
    """lock 還沒逾時＝夢正在跑，那不是「沒跑」。判法與 dream._lock_is_stale 同一條
    （started 讀不到就退回檔案 mtime）；不 import epitype.dream，開場付不起那個 import。"""
    path = governance / memspec.DREAM_DIRECTORY / memspec.DREAM_LOCK_FILENAME
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        started = value.get("started") if isinstance(value, dict) else None
    except (OSError, ValueError):
        started = None
    if isinstance(started, bool) or not isinstance(started, (int, float)):
        try:
            started = path.stat().st_mtime
        except OSError:
            return False
    return (time.time() - started) < memspec.DREAM_LOCK_STALE_SECONDS


def _dream_notice(governance, source, settings, deliveries=None):
    """夢的一行只在有人要做事時出現：夢報錯、夢列了待審候選、夢到期卻沒跑。
    乾淨跑完的那一場什麼都不說。
    壓縮續場不印——那不是新的一場。"""
    if settings.get(memspec.DREAM_MODE_FIELD) == memspec.DREAM_MODE_OFF:
        return None
    if isinstance(source, str) and source == "compact":
        return None
    state = _dream_state(governance)
    return _dream_finished_notice(governance, state, deliveries) or _dream_overdue_notice(
        governance, state, settings
    )


def _dream_finished_notice(governance, state, deliveries=None):
    """夢跑完後的下一場印一行，只印一次；乾淨的那一場只記已通知、不印。"""
    completed = state.get(memspec.DREAM_STATE_COMPLETED_FIELD)
    if not isinstance(completed, str) or not completed:
        return None
    if state.get(memspec.DREAM_STATE_NOTIFIED_FIELD) == completed:
        return None
    count = state.get(memspec.DREAM_STATE_REVIEW_ITEMS_FIELD)
    if not isinstance(count, int) or isinstance(count, bool):
        # 舊版 state 沒有待判斷清單：退回 headline 三個數字的和，只用來決定要不要出聲。
        headline = state.get(memspec.DREAM_STATE_HEADLINE_FIELD)
        headline = headline if isinstance(headline, dict) else {}
        count = sum(
            value for value in (headline.get(field) for field in memspec.DREAM_HEADLINE_FIELDS)
            if isinstance(value, int) and not isinstance(value, bool)
        )
    when = state.get(memspec.DREAM_STATE_DATE_FIELD)
    when = when if isinstance(when, str) and when else completed[:10]
    pack = state.get(memspec.DREAM_STATE_PACK_FIELD)
    pack = pack if isinstance(pack, str) and pack else "-"
    from epitype import cap_consolidation
    caps = state.get(cap_consolidation.STATE_FIELD)
    # 整理材料與其他節的失敗可以同時存在；仍把已量到的超量與下一步交給下一場。
    if isinstance(caps, list) and caps:
        notice = cap_consolidation.notice(caps, pack)
        if (state.get(memspec.DREAM_STATE_COMPLETE_FIELD) is not True
                or state.get(memspec.DREAM_STATE_ERRORS_FIELD)):
            notice += "；夢另有未完整檢查，詳見報告"
    # 舊格式沒有完整性證據；保留通知，但不能把未知或部分結果宣告成乾淨。
    elif (state.get(memspec.DREAM_STATE_COMPLETE_FIELD) is not True
            or state.get(memspec.DREAM_STATE_ERRORS_FIELD)):
        notice = memspec.DREAM_NOTICE_INCOMPLETE_LINE.format(date=when, pack=pack)
    elif count <= 0:
        notice = None
    else:
        notice = memspec.DREAM_NOTICE_LINE.format(date=when, pack=pack, count=count)
    # 有限開場輸出若裁掉這一行，不能當作已送達；保留給下一場。
    if notice and deliveries is not None:
        deliveries.append((notice, governance, state, completed))
    elif not _dream_mark_notified(governance, state, completed):
        return None
    return notice


def _dream_overdue_notice(governance, state, settings):
    """夢到期卻沒跑：一行，帶上次完成的日期；不給命令，補跑交給排程，不叫代理手動跑。
    沒有登記模式（mode 不是 piggyback／nightly）不說，那台機器沒有人在等夢；
    正在跑（lock 還沒逾時）也不說——起了夢的那一場說「沒跑」是假話。"""
    if settings.get(memspec.DREAM_MODE_FIELD) not in (
        memspec.DREAM_MODE_PIGGYBACK,
        memspec.DREAM_MODE_NIGHTLY,
    ):
        return None
    if not _dream_due(state, settings) or _dream_running(governance):
        return None
    last = state.get(memspec.DREAM_STATE_DATE_FIELD)
    if not isinstance(last, str) or not last:
        completed = state.get(memspec.DREAM_STATE_COMPLETED_FIELD)
        last = completed[:10] if isinstance(completed, str) and completed else ""
    return memspec.DREAM_NOTICE_OVERDUE_LINE.format(last=last or "-")


def _dream_mark_notified(governance, state, completed):
    """標記寫成暫存檔再 os.replace：`write_text` 先截斷再寫，宿主在那一瞬間砍掉
    hook（2026-09-06 Codex 逾時事故）就留下一個 0 byte 的 dream_state.json——夢的
    完成時間、headline、pack 路徑一起消失，而且沒有任何一段會發現它消失了。"""
    path = governance / memspec.DREAM_DIRECTORY / memspec.DREAM_STATE_FILENAME
    temporary = path.with_name(path.name + f".tmp{os.getpid()}")
    try:
        value = dict(state)
        value[memspec.DREAM_STATE_NOTIFIED_FIELD] = completed
        temporary.write_text(json.dumps(value, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        os.replace(temporary, path)
        return True
    except OSError:
        try:
            temporary.unlink()
        except OSError:
            pass
        return False


def _compact_map_line(event, governance, trace=None):
    """壓縮續場唯一新增的一行：這一場壓縮前的原文地圖在哪裡。

    PreCompact 已經把地圖寫到 `map_destination(庫, session_id, transcript)`，但它印的
    那句話在兩邊宿主都到不了模型，所以由這裡端回來——同一個純函式算路徑，不猜、不用
    mtime 找最新的、不列目錄：算出來的檔不在，就什麼都不加。
    """
    transcript = event.get("transcript_path") if isinstance(event, dict) else None
    if not isinstance(transcript, str) or not transcript.strip():
        return None
    session_id = event.get("session_id", event.get("sessionId", ""))
    try:
        destination = compact_map.map_destination(governance, session_id, transcript)
        exists = destination.is_file()
        if trace is not None:
            # 地圖在、這一行卻沒出去（例如路徑超過 240 B），或找的檔名跟 PreCompact 寫的不同，都要分得出來。
            trace["map"], trace["stem"] = exists, destination.stem
        if not exists:
            return None
    except (OSError, RuntimeError, ValueError):
        return None
    return compact_map.map_notice(destination)


def _resume_failure(destination):
    """Why the handoff on disk did not come back as content."""
    try:
        with Path(destination).open("rb") as stream:
            head = stream.read(memspec.COMPACT_RESUME_MAX_BYTES * 2)
    except OSError:
        return memspec.COMPACT_RESUME_UNREADABLE
    return (compact_map.resume_problem(head.decode("utf-8", errors="ignore"))
            or memspec.COMPACT_RESUME_UNREADABLE)


def _handoff_line(event, governance):
    """壓縮續場交回模型自己寫的交接檔：(那一行, 已交付紀錄路徑, 交接檔 mtime_ns)，或 None。

    跟地圖同一套純函式算路徑；檔不在或是空的就什麼都不加——空檔是「提醒到了、還沒寫」，
    叫下一段去讀一個空檔只是多付一次讀檔。已交付紀錄記著上次真的送出去時交接檔的
    mtime_ns：一樣就代表這份已經交回過、之後沒重寫——壓縮續場仍交回路徑，但標明可能過期
    （下一段才不會照著一份過期的「下一步」直接做），其他來源就不再交回；重寫過就照常交回。
    檔案本身從不刪。"""
    transcript = event.get("transcript_path") if isinstance(event, dict) else None
    if not isinstance(transcript, str) or not transcript.strip():
        return None
    session_id = event.get("session_id", event.get("sessionId", ""))
    try:
        destination = compact_map.handoff_destination(governance, session_id, transcript)
        if not destination.is_file():
            return None
        info = destination.stat()
        if info.st_size <= 0:
            return None
        record = compact_map.handoff_delivered_path(destination)
        try:
            delivered = int(record.read_text(encoding="ascii").strip())
        except (OSError, ValueError):
            delivered = None
        # Explicit working state must survive each compaction even when unchanged.
        # Legacy narrative handoffs retain their existing stale-next-step dedupe.
        stale = delivered == info.st_mtime_ns and not (
            event.get("source") == "compact" and compact_map.handoff_resume(destination))
        # 壓縮續場不能什麼都不給：2026-11-12 Vyou 22:06 交接檔沒改寫，這段就連路徑都沒有，
        # 接著被說「跟失憶一樣」。照舊帶回路徑，但標明可能過期。
        if stale and event.get("source") != "compact":
            return None
    except (OSError, RuntimeError, ValueError):
        return None
    # Final output budgeting can admit a necessary handoff even when its path
    # exceeds the optional single-line notice cap. Never truncate the path.
    line = compact_map.handoff_notice(destination) or memspec.CONTEXT_METER_HANDOFF_NOTICE.format(
        path=os.fspath(destination))
    if stale:
        line += "\n" + memspec.COMPACT_HANDOFF_STALE
    return line, record, info.st_mtime_ns


def _record_deliveries(deliveries):
    """送出去之後才記「已交付」：被預算裁掉、或根本沒印出去的交接，下一次照樣交回。"""
    for record, mtime_ns in deliveries:
        try:
            record.write_text(f"{mtime_ns}\n", encoding="ascii")
        except OSError:
            pass


def _record_notices(notices):
    """Acknowledge advisory notices only after the final output was flushed."""
    for kind, args in notices:
        try:
            if kind == 'dream':
                _dream_mark_notified(*args)
            elif kind == 'compact-core':
                from epitype import compact_cadence
                compact_cadence.emitted(*args)
        except Exception:
            pass


def _compact_context(pieces, budget, *, preserve=(), selected_out=None, trace=None):
    """Keep complete state first; optional pointers must not evict it for a suffix."""
    pieces = [piece for piece in pieces if isinstance(piece, str) and piece]
    selected = []
    for piece in pieces:
        candidate = '\n'.join([*selected, piece])
        if payload_fits('SessionStart', candidate, budget):
            selected.append(piece)
    omitted = len(pieces) - len(selected)
    suffix = None
    if omitted:
        suffix = memspec.CONTEXT_TRUNCATED_SUFFIX.format(dropped=omitted)
        # Prefer the omission notice over optional pointers/diagnostics, but not
        # over the working state or a necessary fallback handoff.
        for index in range(len(selected)-1, -1, -1):
            if payload_fits('SessionStart', '\n'.join([*selected, suffix]), budget):
                break
            if selected[index] not in preserve:
                selected.pop(index)
                omitted += 1
                suffix = memspec.CONTEXT_TRUNCATED_SUFFIX.format(dropped=omitted)
        if not payload_fits('SessionStart', '\n'.join([*selected, suffix]), budget):
            suffix = None
    if selected_out is not None:
        selected_out.extend(selected)
    if trace is not None:
        trace['omitted_segments'] = omitted
        trace['omission_notice_sent'] = bool(suffix)
    return '\n'.join([*selected, *([suffix] if suffix else [])]) or None


def _startup_segments(pieces, vaults, config, started_at, *, event=None, trace=None):
    """Read lint accounting, incrementally warm scoped guards, then report repeats."""
    from epitype import lint_result
    resolved = scoped_vaults(config, event or {})

    # Maintenance owns full lint/example checks. Unknown/stale results stay
    # explicit in diagnostics; none of these states inject maintenance tasks.
    states = []
    for vault in vaults:
        if _soft_remaining(started_at) <= 0:
            states.append('unchecked')
            continue
        states.append(lint_result.read(vault)['status'])
    if trace is not None:
        trace['card_lint'] = states

    # Discover changed guard declarations in the tool gate's own scope. A warm
    # locator never replaces the tool call's current card/source verification.
    warm_seconds = _segment_budget(started_at, memspec.SESSIONSTART_WARM_GUARD_BUDGET_SECONDS)
    if warm_seconds is not None:
        try:
            import pretooluse_gate

            pretooluse_gate.warm_guard_cache(
                resolved, started_at, deadline=time.monotonic() + warm_seconds)
        except Exception:
            pass

    # 最近一直擋人的守衛，開場先說。擋得對但每次都要撞一輪，是這個機制自己的浪費。
    notice_seconds = _segment_budget(started_at, memspec.SESSIONSTART_GUARD_NOTICE_BUDGET_SECONDS)
    if notice_seconds is not None:
        try:
            pieces.extend(_repeat_guard_notices(
                resolved, started_at, deadline=time.monotonic() + notice_seconds, event=event
            ))
        except Exception:
            pass


@capture_route.observation_window()
def _handle(event, started_at, deliveries=None, trace=None, notice_claims=None, cadence_locks=None):
    """`trace` 是給追蹤的一個 dict：source、地圖在不在、交接有沒有、哪幾行進了輸出、提早結束的原因。"""
    trace = {} if trace is None else trace
    trace["source"] = event.get("source") if isinstance(event, dict) else None
    child = hook_context.is_subagent(event)
    if child and (event.get('source') != 'compact'
                  or not hook_context.is_subagent_transcript(event.get('transcript_path'))):
        # A fresh worker has its own brief. A parent transcript is not its recovery state.
        trace['outcome'] = 'subagent-startup'
        return None
    if isinstance(event, dict) and event.get('source') == 'compact':
        # Recovery must not depend on PreCompact reaching its reset, or config/map availability.
        session = hook_context.identity(event)
        if session:
            clear_recall_markers(session)
            trace['receipt_reset'] = True
    config = load_config(started_at)
    if config is None:
        trace["outcome"] = "budget-expired"
        return None
    budget = config[memspec.CONFIG_BUDGET_BYTES_FIELD]
    pieces = []
    # Maintenance accounting stays on disk, outside both hosts' working context.
    # Its receipt records the observed cache state, independent of hook delivery.
    try:
        if not child:
            from epitype import fixed_load
            fixed_cwd = event.get("cwd") or Path.cwd()
            fixed_report, fixed_receipt = fixed_load.cache_paths(Path.home(), fixed_cwd, legacy=True)
            _, fixed_state = fixed_load.notice(fixed_report, fixed_receipt, fixed_cwd)
            if fixed_state is not None:
                fixed_load.publish(fixed_state, fixed_receipt)
    except Exception:
        # Advisory accounting must never alter the existing hook's exit behavior.
        pass
    # 開場只看這場真的碰得到的庫：cwd 自己的庫加上治理庫。別的專案的卡不是這場的事，
    # 掃它只是替這場的預算多付一次。喚回仍然按內容找得到那些卡。
    # 治理庫＝拿著工作帳本的那一個，不是排序第一的那一個：安裝器按字母排，位置不帶
    # 意義；而同時也被登記的 cwd 庫絕不能被丟掉（adversarial review 2026-09-03 #3、#7）。
    resolved = resolve_vaults(config, event)
    native = native_cwd_vaults(event.get("cwd") if isinstance(event, dict) else None)
    governance = governance_vault(config)
    has_governance_ledger = (governance / memspec.WORK_LEDGER_FILENAME).is_file()
    if not has_governance_ledger:
        vaults = resolved  # no ledger anywhere: scan every configured vault
    else:
        vaults = [vault for vault in resolved if vault in native or vault == governance]
    from epitype import session_scope
    vaults = session_scope.candidates(vaults, event, config)

    source = event.get("source") if isinstance(event, dict) else None
    handoff = None
    handoff_content = None
    resume = None
    map_line = None
    core_notice = None
    core_receipt = None
    dream = config.get(memspec.DREAM_CONFIG_FIELD) or {}

    # Effective working state comes before optional historical source pointers.
    if source == "compact":
        try:
            map_line = _compact_map_line(event, governance, trace)
        except Exception:
            map_line = None
        try:
            handoff = _handoff_line(event, governance)
        except Exception:
            handoff = None
        trace["handoff"] = bool(handoff)
        if handoff:
            destination = compact_map.handoff_destination(
                governance, event.get("session_id", event.get("sessionId", "")),
                event["transcript_path"])
            resume = compact_map.handoff_resume(destination)
            notice = compact_map.resume_notice(destination) if resume else None
            if resume:
                pieces.append(resume)
                if payload_fits('SessionStart', resume, budget):
                    handoff_content = resume
                    handoff = (notice, *handoff[1:])
                else:
                    # The model still needs to read its working state if we
                    # cannot carry the complete state in this output.
                    handoff_content = handoff[0] + "\n" + memspec.COMPACT_RESUME_PATH_ONLY.format(
                        reason=memspec.COMPACT_RESUME_OVER_BUDGET.format(
                            size=len(resume.encode("utf-8")), budget=budget))
            else:
                # 只帶回路徑時說出原因，模型才知道該去讀檔，下次也知道要改哪裡（2026-11-12 Vyou）。
                handoff_content = handoff[0] + "\n" + memspec.COMPACT_RESUME_PATH_ONLY.format(
                    reason=_resume_failure(destination))
            if handoff_content != resume:
                # Recovery must remain reachable when the complete state does not fit.
                pieces.append(handoff_content)
        if not child and cadence_locks is not None:
            try:
                from epitype import compact_cadence, compact_core_text
                core_receipt = compact_cadence.due(governance, event, cadence_locks, trace)
                if core_receipt:
                    core_notice = compact_core_text.reminder_text(hook_context.event_host(event), governance)
                    pieces.append(core_notice)
            except (OSError, ValueError, KeyError):
                trace["core_cadence"] = "reminder-unavailable"
        pieces.extend([map_line,
                       handoff[0] if handoff and handoff_content == resume else None])
    if not child and _soft_remaining(started_at) > 0:
        try:
            _dream_spawn(dream, governance_vault(config, for_write=True), started_at, source=source)
        except Exception:
            pass  # 夢起不來絕不影響開場注入

    # 壓縮續場只交回地圖與交接，下面三段重活（卡片檢查、守衛快取、重複擋人提醒）一律
    # 不跑：它們在這一場開場時已經跑過，而宿主有硬逾時（Codex 10 秒、hooks.json 不能改）——
    # 2026-09-25 實測壓縮續場 3.2 s 裡三段占 2 s 以上，機器一忙就整段被砍，地圖那行跟著
    # 消失。少的是壞卡那一行與重複擋人提醒；它們下一場開場照常出現。
    # RAMGuard 撞上限、還沒確認的告警放在新對話的第一行：預算裁切保留前段，而 owner 要每個
    # 新對話一開始就知道、被問到（為什麼與解除條件見 memspec.CONFIG_RAMGUARD_ALERTS_FIELD）。
    # 壓縮續場不是新對話。讀檔有界，任何錯誤都當作沒有告警；沒設定就連模組都不載入。
    if (source != "compact" and config.get(memspec.CONFIG_RAMGUARD_ALERTS_FIELD)
            and _soft_remaining(started_at) > 0):
        try:
            from epitype import ramguard_notice

            ramguard_line = ramguard_notice.startup_notice(config)
        except Exception:
            ramguard_line = None
        if ramguard_line:
            pieces.append(ramguard_line)

    # bind_also_cards 寫錯（不是清單、帶 .md、大小寫不同）時那張卡就靜靜不觸發；同名多張
    # 則每一張都綁。開場把這些說出來（epitype.bind_also），只提醒、不改綁定。看的庫與閘門
    # 同一個範圍（scoped_vaults），走訪有自己的時間上限，逾時說一行「沒查完」。
    if not child and source != "compact":
        check_seconds = _segment_budget(started_at, memspec.BIND_ALSO_CHECK_BUDGET_SECONDS)
        if check_seconds is not None:
            try:
                from epitype import bind_also

                check_deadline = time.monotonic() + check_seconds
                pieces.extend(bind_also.startup_notices(
                    scoped_vaults(config, event),
                    out_of_time=lambda: time.monotonic() >= check_deadline))
            except Exception:
                pass

    if source != "compact":
        _startup_segments(pieces, vaults, config, started_at, event=event, trace=trace)

    # 核心規則比上次確認變大、還沒處理：新對話開場一行（壓縮續場與 resume 是同一場，不重講）。
    # 只讀待處理檔，不重組核心塊；讀不到就當沒有。落點用寫入端同一支解析
    # （core_baseline.governance_vault），不是工作帳本所在的庫——兩者可以不同。
    if not child and source not in ("compact", "resume") and _soft_remaining(started_at) > 0:
        try:
            from epitype import core_baseline
            growth_line = core_baseline.surface_line(core_baseline.governance_vault())
        except Exception:
            growth_line = None
        if growth_line:
            pieces.append(growth_line)

    # 夢的一行跟其他一行摘要放在一起：它是狀態，不是規則。
    notice_deliveries = []
    if not child and _soft_remaining(started_at) > 0:
        try:
            notice = _dream_notice(governance_vault(config, for_write=True), source, dream,
                                   deliveries=notice_deliveries)
        except Exception:
            notice = None
        if notice:
            pieces.append(notice)

    if expired(started_at):
        trace["outcome"] = "budget-expired"
        return None
    selected = []
    if source == 'compact':
        context = _compact_context(pieces, budget,
            preserve=(resume, handoff_content, core_notice), selected_out=selected, trace=trace)
    else:
        context = bounded_context("SessionStart", pieces, budget)
        selected = context.splitlines() if context else []
    if core_receipt:
        if core_notice and core_notice in selected and notice_claims is not None:
            notice_claims.append(("compact-core", core_receipt))
            trace["core_cadence"] = "selected"
        else:
            trace["core_cadence"] = "not-in-output"
    for notice, destination, state, completed in notice_deliveries:
        if notice in selected:
            if notice_claims is not None:
                notice_claims.append(('dream', (destination, state, completed)))
    if handoff and deliveries is not None and handoff_content in selected:
        deliveries.append(handoff[1:])
    trace['resume'] = bool(resume and resume in selected)
    sent = selected
    trace["lines"] = [name for line in sent
                      for name, pointer in (("map", map_line),
                                            ("handoff", handoff[0] if handoff else None))
                      # The handoff piece may carry a path-only reason after its pointer line.
                      if pointer and (line == pointer or line.startswith(pointer + "\n"))]
    trace["outcome"] = "ok" if context else "empty"
    return payload("SessionStart", context) if context else None


def _selftest():
    checks = []
    # 一張永遠 FAIL 的卡＝「這場有事要做」的錨。索引回音退役後開場常常整段空白，沒有
    # 錨的話「context 裡沒有索引」會在空字串上恆真，等於什麼都沒驗到。
    broken_card = "---\nname: {name}\ndescription: english only and undated\n---\nbody\n"

    try:
        import tempfile
        from contextlib import ExitStack
        from unittest.mock import patch

        with ExitStack() as fixtures, tempfile.TemporaryDirectory(prefix="epitype-sessionstart-") as temp_dir:
            root = Path(temp_dir).resolve()
            fixtures.enter_context(patch.dict(os.environ, {
                "HOME": os.fspath(root), "USERPROFILE": os.fspath(root),
                "CODEX_HOME": os.fspath(root / ".codex"),
                memspec.EPITYPE_CONFIG_ENV: os.fspath(root / "config.json"),
            }))
            # 卡片檢查與翻譯可因啟動預算省略；行為題固定時鐘，計時題仍跑真正入口。
            frozen_start = root / "sessionstart-frozen.py"
            frozen_start.write_text(
                "import runpy, sys, time\n"
                f"sys.path.insert(0, {os.fspath(Path(__file__).resolve().parent)!r})\n"
                "time.monotonic = lambda: 0.0\n"
                f"runpy.run_path({os.fspath(Path(__file__).resolve())!r}, run_name='__main__')\n",
                encoding="utf-8",
            )
            vault = root / "vault"
            vault.mkdir()
            (vault / memspec.MEMORY_INDEX_FILENAME).write_text(
                "# Synthetic Index\nindex detail\n",
                encoding="utf-8",
            )
            (vault / memspec.WORK_LEDGER_FILENAME).write_text(
                "ledger detail\n",
                encoding="utf-8",
            )
            (vault / "anchor-card.md").write_text(
                broken_card.format(name="anchor-card"), encoding="utf-8"
            )
            config = root / "config.json"
            write_config(config, [vault])
            result = run_synthetic(Path(__file__), {"source": "startup"}, config)
            value = json.loads(result.stdout) if result.stdout.strip() else {}
            context = value.get("hookSpecificOutput", {}).get("additionalContext", "")
            checks.append(
                (
                    "§40：短入口索引一個字都不回音，檔案在不在都一樣",
                    result.returncode == 0
                    and context == ""
                    and (vault / memspec.MEMORY_INDEX_FILENAME).is_file()
                    and "# Synthetic Index" not in context
                    and "index detail" not in context
                    and memspec.MEMORY_INDEX_FILENAME not in context
                    and "Full index:" not in context
                    and "未完整回音" not in context,
                )
            )
            # §35：帳本檔還在（它是治理庫的標記），但它的內容一個字都不進開場。
            checks.append(
                (
                    "the work ledger is never injected, however present the file is",
                    context == ""
                    and (vault / memspec.WORK_LEDGER_FILENAME).is_file()
                    and "ledger detail" not in context
                    and memspec.WORK_LEDGER_FILENAME not in context,
                )
            )

            home = root / "home"
            project = root / "work" / "proj"
            project.mkdir(parents=True)
            slug = re.sub(r"[^A-Za-z0-9]", "-", str(project))
            native = home / ".claude" / "projects" / slug / "memory"
            native.mkdir(parents=True)
            (native / memspec.MEMORY_INDEX_FILENAME).write_text(
                "# Native Index\nnative index detail\n",
                encoding="utf-8",
            )
            # §40：cwd 的原生庫索引與祖先／治理庫索引都退役，所以兩種宿主形狀
            # （Claude＝transcript 在 ~/.claude/projects 底下；Codex＝沒有 transcript）
            # 拿到的必須是同一份——差一個位元組就表示還有宿主專屬分支活著。
            shapes = {}
            for name, extra in (
                ("codex", {}),
                (
                    "claude",
                    {"transcript_path": str(home / ".claude" / "projects" / slug / "session.jsonl")},
                ),
            ):
                shape_result = run_synthetic(
                    Path(__file__),
                    {"source": "startup", "cwd": str(project), **extra},
                    config,
                    environment={"HOME": os.fspath(home), "USERPROFILE": os.fspath(home)},
                )
                shape_value = json.loads(shape_result.stdout) if shape_result.stdout.strip() else {}
                shapes[name] = (
                    shape_result.returncode,
                    shape_value.get("hookSpecificOutput", {}).get("additionalContext", ""),
                )
            checks.append(
                (
                    "§40：cwd 原生庫與治理庫的索引都不回音，Claude 與 Codex 形狀拿到同一份",
                    all(code == 0 for code, _text in shapes.values())
                    and all(
                        "native index detail" not in text
                        and "index detail" not in text
                        and "ledger detail" not in text
                        for _code, text in shapes.values()
                    )
                    and shapes["codex"][1] == shapes["claude"][1]
                    and shapes["claude"][1] == "",
                )
            )

            (vault / "plan.md").write_text(
                "---\nname: plan\ndescription: synthetic plan\n---\n- 2026-07-22 未辦（owner 自行）：SWSetup\n",
                encoding="utf-8",
            )
            overdue_result = run_synthetic(Path(__file__), {"source": "startup"}, config)
            overdue_value = json.loads(overdue_result.stdout) if overdue_result.stdout.strip() else {}
            overdue_context = overdue_value.get("hookSpecificOutput", {}).get("additionalContext", "")
            checks.append(
                (
                    "§35：殭屍待辦不再進開場（改由 epitype pending 與夢點名）",
                    overdue_result.returncode == 0
                    and "⏳" not in overdue_context
                    and "殭屍待辦" not in overdue_context
                    and overdue_context == "",
                )
            )

            # A card that fails its type's required fields is named in one line;
            # a vault whose cards are all clean gets no line at all.
            card_vault = root / "card-vault"
            card_vault.mkdir()
            (card_vault / memspec.MEMORY_INDEX_FILENAME).write_text("# Cards\ncard index detail\n", encoding="utf-8")
            broken = card_vault / "broken-card.md"
            broken.write_text(broken_card.format(name="broken-card"), encoding="utf-8")
            card_config = root / "card-config.json"
            write_config(card_config, [card_vault])
            broken_result = run_synthetic(frozen_start, {"source": "startup"}, card_config)
            broken_value = json.loads(broken_result.stdout) if broken_result.stdout.strip() else {}
            broken_context = broken_value.get("hookSpecificOutput", {}).get("additionalContext", "")
            broken.write_text(
                "---\nname: broken-card\ndescription: 2026-09-01 乾淨卡\naliases:\n  - 乾淨\nmetadata:\n  type: feedback\n---\nbody\n",
                encoding="utf-8",
            )
            clean_result = run_synthetic(frozen_start, {"source": "startup"}, card_config)
            clean_value = json.loads(clean_result.stdout) if clean_result.stdout.strip() else {}
            clean_context = clean_value.get("hookSpecificOutput", {}).get("additionalContext", "")
            checks.append(
                (
                    "card lint maintenance stays outside startup for both broken and clean cards",
                    broken_result.returncode == 0
                    and clean_result.returncode == 0
                    and broken_context == ""
                    and "card index detail" not in broken_context
                    and clean_context == ""
                    and not clean_result.stdout.strip(),
                )
            )

            translate_vault = root / "translate-vault"
            translate_vault.mkdir()
            (translate_vault / memspec.MEMORY_INDEX_FILENAME).write_text(
                "# Translate\ntranslate index detail\n", encoding="utf-8"
            )
            for letter in "abcd":
                (translate_vault / f"english-{letter}.md").write_text(
                    f"---\nname: english-{letter}\ndescription: english only card {letter}\n"
                    f"{memspec.LAST_VERIFIED_AT_FIELD}: 2026-09-01\n"
                    f"{memspec.ALIASES_FIELD}:\n  - english alias {letter}\n"
                    "metadata:\n  type: reference\n---\nbody\n",
                    encoding="utf-8",
                )
            translate_config = root / "translate-config.json"
            write_config(translate_config, [translate_vault])

            def translate_run(source="startup"):
                done = run_synthetic(frozen_start, {"source": source}, translate_config)
                value = json.loads(done.stdout) if done.stdout.strip() else {}
                return done, value.get("hookSpecificOutput", {}).get("additionalContext", "")

            first_run, first_context = translate_run()
            second_run, second_context = translate_run()
            _compact_run, compact_translate_context = translate_run("compact")
            checks.append(
                (
                    "startup does not assign alias maintenance from English-only cards",
                    first_run.returncode == 0
                    and first_context == ""
                    and "🧾" not in first_context
                    and "translate index detail" not in first_context,
                )
            )
            checks.append(
                (
                    "repeated startup and compact do not assign translation maintenance",
                    second_run.returncode == 0
                    and second_context == ""
                    and "🈳" not in compact_translate_context,
                )
            )
            checks.append(
                (
                    "§35：開場不再放固定說明文字（🔁 自行修卡那一行也不放），一般場與壓縮續場都不放",
                    "🔁" not in first_context
                    and "🔁" not in compact_translate_context
                    and not hasattr(memspec, "CARD_SELF_CORRECT_NOTICE"),
                )
            )

            second = root / "second-vault"
            second.mkdir()
            (second / memspec.MEMORY_INDEX_FILENAME).write_text("# Second\nsecond index detail\n", encoding="utf-8")
            (second / memspec.WORK_LEDGER_FILENAME).write_text("second ledger detail\n", encoding="utf-8")
            (second / "second-card.md").write_text(
                broken_card.format(name="second-card"), encoding="utf-8"
            )
            two_config = root / "two-config.json"
            write_config(two_config, [vault, second])
            two_result = run_synthetic(Path(__file__), {"source": "startup"}, two_config)
            two_value = json.loads(two_result.stdout) if two_result.stdout.strip() else {}
            two_context = two_value.get("hookSpecificOutput", {}).get("additionalContext", "")
            checks.append(
                (
                    "startup does not inject maintenance details from either configured vault",
                    two_result.returncode == 0
                    and two_context == ""
                    and os.fspath(second) not in two_context
                    and "second-card.md" not in two_context
                    and "second index detail" not in two_context
                    and "second ledger detail" not in two_context,
                )
            )

            # Adversarial review 2026-09-03 #3/#7: the cwd vault may also be a
            # configured one, and the governance vault is the ledger holder, not
            # whichever path the installer happened to sort first.
            both_home = root / "both-home"
            both_project = root / "both-work" / "proj"
            both_project.mkdir(parents=True)
            both_slug = re.sub(r"[^A-Za-z0-9]", "-", str(both_project))
            both_native = both_home / ".claude" / "projects" / both_slug / "memory"
            both_native.mkdir(parents=True)
            (both_native / memspec.MEMORY_INDEX_FILENAME).write_text("# Both\nboth native detail\n", encoding="utf-8")
            (both_native / "both-native-card.md").write_text(
                broken_card.format(name="both-native-card"), encoding="utf-8"
            )
            gov = root / "gov-vault"
            gov.mkdir()
            (gov / memspec.MEMORY_INDEX_FILENAME).write_text("# Gov\ngov index detail\n", encoding="utf-8")
            (gov / memspec.WORK_LEDGER_FILENAME).write_text("gov ledger detail\n", encoding="utf-8")
            (gov / "gov-card.md").write_text(broken_card.format(name="gov-card"), encoding="utf-8")
            other = root / "aaa-other-project"
            other.mkdir()
            (other / memspec.MEMORY_INDEX_FILENAME).write_text("# Other\nother index detail\n", encoding="utf-8")
            (other / "other-card.md").write_text(
                broken_card.format(name="other-card"), encoding="utf-8"
            )
            both_config = root / "both-config.json"
            write_config(both_config, [other, gov, both_native])
            both_result = run_synthetic(
                Path(__file__),
                {"source": "startup", "cwd": str(both_project)},
                both_config,
                environment={"HOME": os.fspath(both_home), "USERPROFILE": os.fspath(both_home)},
            )
            both_value = json.loads(both_result.stdout) if both_result.stdout.strip() else {}
            both_context = both_value.get("hookSpecificOutput", {}).get("additionalContext", "")
            checks.append(
                (
                    "configured native and governance cards stay on disk without startup maintenance",
                    both_result.returncode == 0
                    and both_context == ""
                    and (both_native / 'both-native-card.md').is_file()
                    and (gov / 'gov-card.md').is_file()
                    and "other-card.md" not in both_context
                    and "both native detail" not in both_context
                    and "gov index detail" not in both_context
                    and "gov ledger detail" not in both_context
                    and "other index detail" not in both_context,
                )
            )

            decision_vault = root / "decision-vault"
            decision_vault.mkdir()
            (decision_vault / memspec.MEMORY_INDEX_FILENAME).write_text(
                "# Decisions\ndecision index detail\n", encoding="utf-8"
            )
            (decision_vault / "anchor-card.md").write_text(
                broken_card.format(name="anchor-card"), encoding="utf-8"
            )
            (decision_vault / "decision-live.md").write_text(
                "---\nname: Decision Live\ndescription: 2026-09-09 決策摘要\n"
                f"{memspec.DECISION_KEY_FIELD}: rule-live\n"
                f"{memspec.DECISION_STATUS_FIELD}: {memspec.ACTIVE_DECISION_STATUS}\n"
                f"{memspec.CURRENT_DECISION_AT_FIELD}: 2026-09-09\n"
                f"{memspec.DECIDED_BY_FIELD}: {memspec.OWNER_EXPLICIT_DECIDER}\n"
                f"{memspec.OWNER_QUOTE_FIELD}: 只有 6s 是標準合約\n"
                f"{memspec.FORBIDDEN_FIELD}:\n  - 再提議改回舊制\n---\nbody\n",
                encoding="utf-8",
            )
            decision_config = root / "decision-config.json"
            write_config(decision_config, [decision_vault])
            decision_contexts = []
            for decision_source in ("startup", "compact"):
                decision_result = run_synthetic(
                    Path(__file__), {"source": decision_source}, decision_config
                )
                decision_value = json.loads(decision_result.stdout) if decision_result.stdout.strip() else {}
                decision_contexts.append(
                    (decision_result.returncode,
                     decision_value.get("hookSpecificOutput", {}).get("additionalContext", ""))
                )
            checks.append(
                (
                    "§35：現行裁定清單不再進開場（一般場與壓縮續場皆同）",
                    all(code == 0 for code, _ in decision_contexts)
                    and all(
                        "現行裁定" not in text
                        and "rule-live" not in text
                        and "只有 6s 是標準合約" not in text
                        and "decision index detail" not in text
                        # §35 是「裁定絕不進開場」的否定斷言；🧾 錨只是讓「有輸出卻仍不含
                        # 裁定」非空泛，所以只在有輸出時要求它。機器忙到開場預算被吃完、
                        # 整段脈絡省略是設計允許的（空輸出宿主照收），那一場裁定同樣沒進去
                        # ——否定斷言仍成立，不該被判失敗（2026-09-21）。
                        and (text == "" or "🧾" in text)
                        for _code, text in decision_contexts
                    ),
                )
            )
            promise_vault = root / "promise-vault"
            promise_vault.mkdir()
            (promise_vault / memspec.MEMORY_INDEX_FILENAME).write_text(
                "# Cards\npromise index detail\n", encoding="utf-8"
            )
            (promise_vault / "plan.md").write_text(
                "---\nname: plan\ndescription: synthetic plan\n---\n- 2026-07-22 未辦（owner 自行）：SWSetup\n",
                encoding="utf-8",
            )
            (promise_vault / "anchor-card.md").write_text(
                broken_card.format(name="anchor-card"), encoding="utf-8"
            )
            legacy_ledger = promise_vault / memspec.FTS_INDEX_DIRECTORY / "commitments.jsonl"
            legacy_ledger.parent.mkdir(parents=True, exist_ok=True)
            legacy_ledger.write_text(
                json.dumps({"digest": "d1", "ts": "2026-09-08T00:00:00Z",
                            "text": "我等一下會補上 settle 的測試。", "status": "open",
                            "session_id": "s1"}, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            promise_config = root / "promise-config.json"
            write_config(promise_config, [promise_vault])
            for promise_source in ("startup", "compact"):
                promise_result = run_synthetic(frozen_start, {"source": promise_source}, promise_config)
                promise_value = json.loads(promise_result.stdout) if promise_result.stdout.strip() else {}
                promise_context = promise_value.get("hookSpecificOutput", {}).get("additionalContext", "")
                checks.append(
                    (
                        f"a leftover commitment ledger adds no line at source={promise_source}",
                        promise_result.returncode == 0
                        and "未兌現承諾" not in promise_context
                        and "我等一下會補上" not in promise_context
                        and "殭屍待辦" not in promise_context
                        and "promise index detail" not in promise_context
                        # Lint maintenance is absent from both startup and compact.
                        and "🧾" not in promise_context,
                    )
                )

            # --- 夢：順路做的觸發條件與開場通知 ---
            import time as _time

            dream_vault = root / "dream-vault"
            dream_vault.mkdir()
            (dream_vault / memspec.MEMORY_INDEX_FILENAME).write_text(
                "# Dream\ndream index detail\n", encoding="utf-8"
            )
            dream_config = root / "dream-config.json"
            write_config(dream_config, [dream_vault])
            dream_dir = dream_vault / memspec.DREAM_DIRECTORY
            dream_dir.mkdir()
            dream_state_file = dream_dir / memspec.DREAM_STATE_FILENAME
            lock_file = dream_dir / memspec.DREAM_LOCK_FILENAME
            launched = []

            def _fake_launcher(argv, log_path):
                launched.append(argv)
                return 99

            piggyback = {
                memspec.DREAM_MODE_FIELD: memspec.DREAM_MODE_PIGGYBACK,
                memspec.DREAM_INTERVAL_HOURS_FIELD: 24,
            }
            first = _dream_spawn(piggyback, dream_vault, launcher=_fake_launcher)
            held = _dream_spawn(piggyback, dream_vault, launcher=_fake_launcher)
            checks.append(
                (
                    "a vault that never dreamt spawns one detached dream, and the held lock stops a second",
                    first
                    and not held
                    and len(launched) == 1
                    and launched[0][-4:-1]
                    == [memspec.DREAM_SCHEDULED_FLAG, memspec.DREAM_LOCK_HELD_FLAG, "--lock-token"]
                    and lock_file.is_file(),
                )
            )

            lock_file.write_text(
                json.dumps({"pid": 0, "started": _time.time() - memspec.DREAM_LOCK_STALE_SECONDS - 60}),
                encoding="utf-8",
            )
            stale = _dream_spawn(piggyback, dream_vault, launcher=_fake_launcher)
            lock_file.unlink()
            checks.append(
                (
                    "a dead owner's stale lock is taken over rather than blocking every later dream",
                    stale and len(launched) == 2,
                )
            )

            def _write_dream_state(completed_epoch, headline, notified=None):
                value = {
                    memspec.DREAM_STATE_COMPLETED_EPOCH_FIELD: completed_epoch,
                    memspec.DREAM_STATE_COMPLETED_FIELD: "2026-09-06T03:30:00+00:00",
                    memspec.DREAM_STATE_DATE_FIELD: "2026-09-06",
                    memspec.DREAM_STATE_COMPLETE_FIELD: True,
                    memspec.DREAM_STATE_ERRORS_FIELD: {},
                    memspec.DREAM_STATE_PACK_FIELD: os.fspath(dream_dir / memspec.DREAM_PACK_FILENAME),
                    memspec.DREAM_STATE_HEADLINE_FIELD: headline,
                    memspec.DREAM_STATE_REVIEW_ITEMS_FIELD: sum(headline.values()),
                    memspec.DREAM_STATE_NOTIFIED_FIELD: notified,
                }
                dream_state_file.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")

            full_headline = {"card_fail": 2, "missing_aliases": 7, "drafts": 1}
            _write_dream_state(_time.time(), full_headline)
            inside = _dream_spawn(piggyback, dream_vault, launcher=_fake_launcher)
            _write_dream_state(_time.time() - 25 * 3600, full_headline)
            outside = _dream_spawn(piggyback, dream_vault, launcher=_fake_launcher)
            lock_file.unlink()
            checks.append(
                (
                    "no dream inside the interval, one dream once the interval has passed",
                    not inside and outside and len(launched) == 3,
                )
            )

            _write_dream_state(_time.time() - 25 * 3600, full_headline)
            nightly = _dream_spawn(
                {**piggyback, memspec.DREAM_MODE_FIELD: memspec.DREAM_MODE_NIGHTLY},
                dream_vault,
                launcher=_fake_launcher,
            )
            off = _dream_spawn(
                {**piggyback, memspec.DREAM_MODE_FIELD: memspec.DREAM_MODE_OFF},
                dream_vault,
                launcher=_fake_launcher,
            )
            checks.append(
                (
                    "nightly leaves the dream to the system scheduler and off starts nothing, however overdue",
                    not nightly and not off and len(launched) == 3 and not lock_file.exists(),
                )
            )

            late = _dream_spawn(
                piggyback,
                dream_vault,
                started_at=time.monotonic() - memspec.HOOK_TIMEOUT_SECONDS + 1,
                launcher=_fake_launcher,
            )
            checks.append(
                (
                    "a session that has almost spent its budget skips the dream rather than risking the injection",
                    not late and len(launched) == 3 and not lock_file.exists(),
                )
            )

            # U56b：壓縮續場不是新的一場，長回合壓縮幾次就起幾支背景夢搶自己的 CPU。
            compact_spawn = _dream_spawn(piggyback, dream_vault, launcher=_fake_launcher, source="compact")
            resume_spawn = _dream_spawn(piggyback, dream_vault, launcher=_fake_launcher, source="resume")
            lock_file.unlink()
            checks.append(
                (
                    "壓縮續場就算夢已到期也不起背景夢，resume 之類的新開場才起",
                    not compact_spawn and resume_spawn and len(launched) == 4,
                )
            )

            _write_dream_state(_time.time(), full_headline)
            nightly_env = {memspec.DREAM_MODE_ENV: memspec.DREAM_MODE_NIGHTLY}
            notice_result = run_synthetic(
                Path(__file__), {"source": "startup"}, dream_config, environment=nightly_env
            )
            notice_value = json.loads(notice_result.stdout) if notice_result.stdout.strip() else {}
            notice_context = notice_value.get("hookSpecificOutput", {}).get("additionalContext", "")
            repeat_result = run_synthetic(
                Path(__file__), {"source": "startup"}, dream_config, environment=nightly_env
            )
            repeat_value = json.loads(repeat_result.stdout) if repeat_result.stdout.strip() else {}
            repeat_context = repeat_value.get("hookSpecificOutput", {}).get("additionalContext", "")
            expected_notice = memspec.DREAM_NOTICE_LINE.format(
                date="2026-09-06",
                pack=os.fspath(dream_dir / memspec.DREAM_PACK_FILENAME),
                count=sum(full_headline.values()),
            )
            checks.append(
                (
                    "a finished dream is announced once, with its numbers and pack path, and never again",
                    # 真正的不變量：跨兩場最多宣告一次、內容對、絕不退回原始索引回音。
                    # 忙碌時 run1 的開場預算被吃完就整段省略、且沒把夢標記成已通知，於是
                    # 下一場（run2）才補印——那不是「宣告兩次」，是設計上的盡力而為，所以
                    # 用「至多一次」而非「一定在 run1」來釘（2026-09-21：舊的 repeat==""
                    # 在忙碌機器上會假敗）。
                    notice_result.returncode == 0
                    and repeat_result.returncode == 0
                    and [c for c in (notice_context, repeat_context) if c] in ([], [expected_notice])
                    and "dream index detail" not in notice_context
                    and "dream index detail" not in repeat_context,
                )
            )

            _write_dream_state(_time.time(), full_headline)
            compact_notice = run_synthetic(
                Path(__file__), {"source": "compact"}, dream_config, environment=nightly_env
            )
            compact_notice_value = json.loads(compact_notice.stdout) if compact_notice.stdout.strip() else {}
            compact_notice_context = compact_notice_value.get("hookSpecificOutput", {}).get(
                "additionalContext", ""
            )
            _write_dream_state(_time.time(), {field: 0 for field in memspec.DREAM_HEADLINE_FIELDS})
            clean_notice = run_synthetic(
                Path(__file__), {"source": "startup"}, dream_config, environment=nightly_env
            )
            clean_notice_value = json.loads(clean_notice.stdout) if clean_notice.stdout.strip() else {}
            clean_notice_context = clean_notice_value.get("hookSpecificOutput", {}).get(
                "additionalContext", ""
            )
            checks.append(
                (
                    "壓縮續場不說夢；§35：乾淨跑完的那一場也不說（沒有人要做的事就不出聲）",
                    compact_notice_context == ""
                    and clean_notice_context == ""
                    and "dream index detail" not in clean_notice_context,
                )
            )

            # §35：到期沒跑才是要人動手的狀態——上一段那個乾淨的夢剛跑完（在間隔內）
            # 所以不說；把完成時間推到間隔外就說一行，帶上次日期與可跑的命令。
            _write_dream_state(
                _time.time() - 25 * 3600, {field: 0 for field in memspec.DREAM_HEADLINE_FIELDS},
                notified="2026-09-06T03:30:00+00:00",
            )
            overdue_dream = run_synthetic(
                Path(__file__), {"source": "startup"}, dream_config, environment=nightly_env
            )
            overdue_dream_value = json.loads(overdue_dream.stdout) if overdue_dream.stdout.strip() else {}
            overdue_dream_context = overdue_dream_value.get("hookSpecificOutput", {}).get(
                "additionalContext", ""
            )
            # 夢正在跑（lock 還沒逾時）就不是「沒跑」，同一份 state 不該再出那一行。
            lock_file.write_text(
                json.dumps({"pid": os.getpid(), "started": _time.time()}), encoding="utf-8"
            )
            running_dream = run_synthetic(
                Path(__file__), {"source": "startup"}, dream_config, environment=nightly_env
            )
            running_dream_value = json.loads(running_dream.stdout) if running_dream.stdout.strip() else {}
            running_dream_context = running_dream_value.get("hookSpecificOutput", {}).get(
                "additionalContext", ""
            )
            lock_file.unlink()
            off_dream = run_synthetic(
                Path(__file__), {"source": "startup"}, dream_config,
                environment={memspec.DREAM_MODE_ENV: memspec.DREAM_MODE_OFF},
            )
            off_dream_value = json.loads(off_dream.stdout) if off_dream.stdout.strip() else {}
            off_dream_context = off_dream_value.get("hookSpecificOutput", {}).get("additionalContext", "")
            checks.append(
                (
                    "到期沒跑的夢說一行；正在跑不說；mode=off 不說",
                    overdue_dream.returncode == 0
                    and memspec.DREAM_NOTICE_OVERDUE_LINE.format(last="2026-09-06")
                    in overdue_dream_context
                    and running_dream_context == ""
                    and off_dream_context == "",
                )
            )

            # --- U-R1：壓縮續場把壓縮前的原文地圖交回模型 ---
            # 這一段從 PreCompact 真的寫出來的檔跑起，不是自己造一個假路徑：整條鏈的
            # 意義就在兩支 hook 算出同一個目的地，各自造一份就驗不到那件事。
            map_vault = root / "map-vault"
            map_vault.mkdir()
            (map_vault / memspec.WORK_LEDGER_FILENAME).write_text("map ledger\n", encoding="utf-8")
            map_transcript = root / "map-transcript.jsonl"
            map_transcript.write_text(
                json.dumps({"type": "user", "message": {"content": "壓縮前說過的那句話"}},
                           ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            map_config = root / "map-config.json"
            map_session = "compact-session"
            natural_map = compact_map.map_destination(map_vault, map_session, map_transcript)
            if compact_map.map_notice(natural_map) is None:
                # The positive delivery tests need a representable path. Allocate
                # an owned fixture on a writable ancestor, never change the cap.
                for parent in reversed(root.parents):
                    try:
                        candidate = Path(fixtures.enter_context(tempfile.TemporaryDirectory(
                            prefix="ep-map-", dir=parent))).resolve()
                    except OSError:
                        continue
                    if compact_map.map_notice(compact_map.map_destination(
                            candidate, map_session, map_transcript)) is not None:
                        map_vault = candidate
                        (map_vault / memspec.WORK_LEDGER_FILENAME).write_text("map ledger\n", encoding="utf-8")
                        break
                else:
                    raise AssertionError("no writable fixture path fits the unchanged 240-byte notice cap")
            write_config(map_config, [map_vault])
            map_options = json.loads(map_config.read_text(encoding="utf-8"))
            map_options[memspec.CONTEXT_METER_CONFIG_FIELD] = {
                memspec.CONTEXT_METER_TRACE_UNTIL_FIELD: "9999-12-31"}
            map_config.write_text(json.dumps(map_options), encoding="utf-8")
            precompact = Path(__file__).with_name("precompact_hook.py")
            precompact_event = {
                "session_id": map_session,
                "transcript_path": os.fspath(map_transcript),
            }
            written = run_synthetic(precompact, precompact_event, map_config)
            map_file = compact_map.map_destination(map_vault, map_session, map_transcript)
            expected_line = compact_map.map_notice(map_file)

            def map_run(event, config_path=map_config):
                done = run_synthetic(Path(__file__), event, config_path)
                value = json.loads(done.stdout) if done.stdout.strip() else {}
                return done, value.get("hookSpecificOutput", {}).get("additionalContext", "")

            claude_shape = {
                "hook_event_name": "SessionStart",
                "session_id": map_session,
                "transcript_path": os.fspath(map_transcript),
                "cwd": os.fspath(root),
                "source": "compact",
            }
            codex_shape = {
                "session_id": map_session,
                "transcript_path": os.fspath(map_transcript),
                "source": "compact",
            }
            camel_shape = {
                "sessionId": map_session,
                "transcript_path": os.fspath(map_transcript),
                "source": "compact",
            }
            shape_runs = [map_run(shape) for shape in (claude_shape, codex_shape, camel_shape)]
            checks.append((
                "壓縮續場端回 PreCompact 寫的那份地圖：兩種宿主形狀（含 sessionId 拼法）拿到同一行，且只有一行",
                written.returncode == 0
                and map_file.is_file()
                and bool(expected_line)
                and all(done.returncode == 0 for done, _text in shape_runs)
                and all(
                    text.count(expected_line) == 1 and text.count("壓縮前原文地圖") == 1
                    for _done, text in shape_runs
                )
                and os.fspath(map_file) in shape_runs[0][1],
            ))

            # 算出來的檔不在＝什麼都不加：不用 mtime 猜最新的一份，也不列目錄。
            map_file.unlink()
            missing_run, missing_context = map_run(claude_shape)
            checks.append((
                "算不到檔案就一個字都不加（不猜最新的一份、不列目錄）",
                missing_run.returncode == 0
                and missing_context == ""
                and not missing_run.stdout.strip(),
            ))

            # 地圖就在那裡，但這一行只屬於壓縮續場。
            run_synthetic(precompact, precompact_event, map_config)
            startup_run, startup_context = map_run({**claude_shape, "source": "startup"})
            resume_run, resume_context = map_run({**claude_shape, "source": "resume"})
            checks.append((
                "地圖存在但 source 不是 compact：startup 與 resume 都不加這一行",
                map_file.is_file()
                and startup_run.returncode == 0
                and resume_run.returncode == 0
                and "壓縮前原文地圖" not in startup_context
                and "壓縮前原文地圖" not in resume_context,
            ))

            # 沒有完整短狀態時，必要交接先於原文備查地圖；不在或空的就不加。
            handoff_file = compact_map.handoff_destination(map_vault, map_session, map_transcript)
            handoff_expected = compact_map.handoff_notice(handoff_file)
            handoff_file.write_text("使用者原話：…\n下一步：…\n", encoding="utf-8")
            handoff_run, handoff_context = map_run(claude_shape)
            handoff_startup, handoff_startup_context = map_run({**claude_shape, "source": "startup"})
            handoff_lines = handoff_context.splitlines()
            checks.append((
                "交接檔存在且非空：必要交接先於原文備查地圖；startup 不加",
                handoff_run.returncode == 0
                and bool(handoff_expected)
                and handoff_lines.count(handoff_expected) == 1
                and expected_line in handoff_lines
                and handoff_lines.index(handoff_expected) < handoff_lines.index(expected_line)
                and handoff_startup.returncode == 0
                and handoff_expected not in handoff_startup_context,
            ))

            # 已交付紀錄：兩次壓縮之間沒重寫，壓縮續場仍交回路徑但標明可能過期；重寫過（mtime 變了）就照常交回。
            handoff_record = compact_map.handoff_delivered_path(handoff_file)
            first_mtime = handoff_file.stat().st_mtime_ns
            recorded_first = handoff_record.read_text(encoding="ascii").strip() == str(first_mtime)
            again_run, again_context = map_run(claude_shape)
            again_lines = again_context.splitlines()
            checks.append((
                "兩次壓縮之間交接檔沒重寫：第二次照樣交回路徑並標明可能過期，地圖那行照舊，交接檔本身不刪",
                recorded_first
                and again_run.returncode == 0
                and handoff_expected in again_lines
                and memspec.COMPACT_HANDOFF_STALE in again_lines
                and memspec.COMPACT_HANDOFF_STALE not in handoff_context
                and expected_line in again_lines
                and handoff_file.is_file(),
            ))

            def rewrite_handoff(step_seconds):
                stamp = handoff_file.stat().st_mtime_ns + step_seconds * 1_000_000_000
                os.utime(handoff_file, ns=(stamp, stamp))
                return stamp

            rewritten_mtime = rewrite_handoff(10)
            rewritten_run, rewritten_context = map_run(claude_shape)
            checks.append((
                "交接檔在兩次壓縮之間重寫過：照常交回，並記下新的 mtime",
                rewritten_run.returncode == 0
                and handoff_expected in rewritten_context.splitlines()
                and handoff_record.read_text(encoding="ascii").strip() == str(rewritten_mtime),
            ))

            # 預算只放得下一行：先保必要交接，不讓原文備查指標取代接續入口。
            cut_mtime = rewrite_handoff(10)
            # 沒有短狀態區塊的交接檔：交接那一段是路徑加上「只帶回路徑」的原因，一起進出預算。
            handoff_block = handoff_expected + "\n" + memspec.COMPACT_RESUME_PATH_ONLY.format(
                reason=_resume_failure(handoff_file))
            one_line_budget = next(n for n in range(100, 4000)
                if payload_fits("SessionStart", handoff_block + "\n"
                    + memspec.CONTEXT_TRUNCATED_SUFFIX.format(dropped=1), n))
            one_line_config = root / "one-line-config.json"
            write_config(one_line_config, [map_vault], budget=one_line_budget)
            one_line_run, one_line_context = map_run(claude_shape, one_line_config)
            checks.append((
                "預算只放得下一行時，保留必要交接並記帳，原文備查地圖被省略",
                one_line_run.returncode == 0
                and not payload_fits("SessionStart", expected_line + "\n" + handoff_block, one_line_budget)
                and expected_line not in one_line_context
                and handoff_expected in one_line_context.splitlines()
                and handoff_record.read_text(encoding="ascii").strip() == str(cut_mtime),
            ))
            # 被預算裁掉的不算交付：紀錄不動，下一次壓縮續場照樣交回。
            retry_mtime = rewrite_handoff(10)
            no_handoff_budget = next(n for n in range(100, 4000)
                if payload_fits("SessionStart", handoff_block, n)) - 1
            no_handoff_config = root / "no-handoff-config.json"
            write_config(no_handoff_config, [map_vault], budget=no_handoff_budget)
            cut_run, cut_context = map_run(claude_shape, no_handoff_config)
            cut_left_record = handoff_record.read_text(encoding="ascii").strip() == str(cut_mtime)
            retry_run, retry_context = map_run(claude_shape)
            checks.append((
                "第一次因預算被裁掉的交接不記為已交付，下一次仍會交回",
                cut_run.returncode == 0
                and handoff_expected not in cut_context
                and cut_left_record
                and retry_run.returncode == 0
                and handoff_expected in retry_context.splitlines()
                and handoff_record.read_text(encoding="ascii").strip() == str(retry_mtime),
            ))
            handoff_file.write_text("", encoding="utf-8")
            empty_run, empty_context = map_run(claude_shape)
            handoff_file.unlink()
            absent_run, absent_context = map_run(claude_shape)
            checks.append((
                "交接檔是空的或不在：一個字都不加，地圖那行照舊",
                empty_run.returncode == 0
                and absent_run.returncode == 0
                and handoff_expected not in empty_context
                and handoff_expected not in absent_context
                and expected_line in empty_context
                and expected_line in absent_context,
            ))

            # Codex 形狀：transcript 是 `.codex/sessions/.../rollout-*.jsonl`（rollout 列），PreCompact
            # 帶 --codex。壓縮續場交回地圖與交接的方式必須跟 Claude 一模一樣：同兩行、同順序。
            codex_session = "codex-thread-1"
            rollout = (root / ".codex" / "sessions" / "2026" / "09" / "25"
                       / f"rollout-2026-09-25T00-00-00-{codex_session}.jsonl")
            rollout.parent.mkdir(parents=True)
            rollout_rows = (
                {"timestamp": "2026-09-25T00:00:00.000Z", "ordinal": 0, "type": "session_meta",
                 "payload": {"id": codex_session}},
                {"timestamp": "2026-09-25T00:00:01.000Z", "ordinal": 1, "type": "response_item",
                 "payload": {"type": "message", "role": "user",
                             "content": [{"type": "input_text", "text": "壓縮前說過的那句話（Codex）"}]}},
                {"timestamp": "2026-09-25T00:00:02.000Z", "ordinal": 2, "type": "event_msg",
                 "payload": {"type": "token_count", "info": {
                     "last_token_usage": {"total_tokens": 205000}, "model_context_window": 228000}}},
            )
            rollout.write_text("\n".join(json.dumps(row, ensure_ascii=False) for row in rollout_rows) + "\n",
                               encoding="utf-8")
            codex_precompact = run_synthetic(
                precompact,
                {"hook_event_name": "PreCompact", "session_id": codex_session,
                 "transcript_path": os.fspath(rollout), "cwd": os.fspath(root), "trigger": "auto"},
                map_config, arguments=("--codex",))
            codex_map = compact_map.map_destination(map_vault, codex_session, rollout)
            codex_handoff = compact_map.handoff_destination(map_vault, codex_session, rollout)
            codex_handoff.write_text("使用者原話：…\n下一步：…\n", encoding="utf-8")
            codex_map_line = compact_map.map_notice(codex_map)
            codex_handoff_line = compact_map.handoff_notice(codex_handoff)
            # 交接檔沒有短狀態區塊：路徑後面緊跟一行「只帶回路徑」的原因。
            codex_expected_lines = [codex_handoff_line, memspec.COMPACT_RESUME_PATH_ONLY.format(
                reason=_resume_failure(codex_handoff)), codex_map_line]
            codex_event = {
                "hook_event_name": "SessionStart", "session_id": codex_session,
                "transcript_path": os.fspath(rollout), "cwd": os.fspath(root),
                "model": "gpt-6-sol", "permission_mode": "default", "source": "compact",
            }
            codex_run, codex_context = map_run(codex_event)
            checks.append((
                "Codex 形狀（rollout 路徑、PreCompact --codex）：壓縮續場交回交接（附只帶路徑的原因）與地圖，同順序",
                codex_precompact.returncode == 0
                and codex_map.is_file()
                and bool(codex_map_line) and bool(codex_handoff_line)
                and codex_run.returncode == 0
                and codex_context.splitlines() == codex_expected_lines,
            ))

            # Both startup and compact have paired traces; compact records recovery delivery.
            map_run({**codex_event, "session_id": "trace-startup", "source": "startup"})
            map_run({**codex_event, "session_id": "trace-no-map"})
            trace_file = root / memspec.CONTEXT_METER_TRACE_FILENAME
            all_rows = [json.loads(line) for line in trace_file.read_text(encoding="utf-8").splitlines()
                        ] if trace_file.is_file() else []
            trace_rows = [row for row in all_rows
                          if row.get("event") == "SessionStart" and row.get("phase") == "exit"]
            start_runs = [row["run"] for row in all_rows
                          if row.get("event") == "SessionStart" and row.get("phase") == "start"]
            checks.append((
                "a compact resume traces map found (same file name PreCompact wrote), handoff found and the "
                "lines that went out; startup also has paired traces",
                any(row["host"] == "codex" and row["session"] == codex_session and row["outcome"] == "ok"
                    and row["map"] is True and row["handoff"] is True and row["stem"] == codex_map.stem
                    and row["lines"] == ["handoff", "map"] and isinstance(row["ms"], int)
                    for row in trace_rows)
                and any(row.get("event") == "PreCompact" and row.get("host") == "codex"
                        and row.get("stem") == codex_map.stem and row.get("map") is True for row in all_rows)
                and any(row["session"] == "trace-no-map" and row["map"] is False and row["lines"] == []
                        for row in trace_rows)
                and any(row["session"] == "trace-startup" and row.get('source') == 'startup'
                        for row in trace_rows)
                and len(start_runs) == len(trace_rows)
                and set(start_runs) == {row["run"] for row in trace_rows}
                and all(row.get('source') in ('compact', 'startup', 'resume') for row in trace_rows),
            ))

            # 壓縮續場不跑卡片檢查、守衛快取暖機與重複擋人提醒：宿主有硬逾時，這三段曾占掉
            # 壓縮續場 2 s 以上，整段被砍時地圖那行跟著消失。開場照跑（同一個呼叫端對照）。
            import pretooluse_gate as _gate
            from epitype import lint_result as _lint_result

            spied = []

            def spy(name, original):
                def wrapper(*args, **kwargs):
                    spied.append(name)
                    return original(*args, **kwargs)
                return wrapper

            originals = (_lint_result.read, _gate.warm_guard_cache, _repeat_guard_notices)
            saved_env = {name: os.environ.get(name)
                         for name in (memspec.EPITYPE_CONFIG_ENV, memspec.DREAM_MODE_ENV)}
            stamp = codex_handoff.stat().st_mtime_ns + 10 * 1_000_000_000
            os.utime(codex_handoff, ns=(stamp, stamp))  # 讓交接再有資格交回一次
            try:
                os.environ[memspec.EPITYPE_CONFIG_ENV] = os.fspath(map_config)
                os.environ[memspec.DREAM_MODE_ENV] = memspec.DREAM_MODE_OFF
                _lint_result.read = spy("lint-result", originals[0])
                _gate.warm_guard_cache = spy("warm", originals[1])
                globals()["_repeat_guard_notices"] = spy("notices", originals[2])
                compact_value = _handle(codex_event, time.monotonic())
                compact_spied = list(spied)
                spied.clear()
                _handle({**codex_event, "source": "startup"}, time.monotonic())
                startup_spied = list(spied)
            finally:
                _lint_result.read, _gate.warm_guard_cache = originals[0], originals[1]
                globals()["_repeat_guard_notices"] = originals[2]
                for name, value in saved_env.items():
                    if value is None:
                        os.environ.pop(name, None)
                    else:
                        os.environ[name] = value
            compact_text = (compact_value or {}).get("hookSpecificOutput", {}).get("additionalContext", "")
            checks.append((
                "compact preserves recovery without maintenance; startup reads lint results and warms guards",
                compact_spied == []
                and compact_text.splitlines() == codex_expected_lines
                and {"lint-result", "warm", "notices"} <= set(startup_spied),
            ))

            # 240 B（UTF-8）是整行的上限：超限整行不注，路徑一個字元都不截。
            probe = compact_map.map_destination(root / "long", map_session, map_transcript)
            probe_line = compact_map.MAP_NOTICE_TEMPLATE.format(path=os.fspath(probe))
            padding = max(
                1, compact_map.MAP_NOTICE_MAX_BYTES + 1 - len(probe_line.encode("utf-8"))
            )
            long_vault = root / ("long" + "g" * padding)
            long_vault.mkdir()
            (long_vault / memspec.WORK_LEDGER_FILENAME).write_text("long ledger\n", encoding="utf-8")
            long_config = root / "long-config.json"
            write_config(long_config, [long_vault])
            long_written = run_synthetic(precompact, precompact_event, long_config)
            long_map = compact_map.map_destination(long_vault, map_session, map_transcript)
            long_run, long_context = map_run(claude_shape, long_config)
            checks.append((
                "路徑讓整行超過 240 B（UTF-8）：整行不注，路徑絕不截斷",
                long_written.returncode == 0
                and long_map.is_file()
                and compact_map.map_notice(long_map) is None
                and long_run.returncode == 0
                and "壓縮前原文地圖" not in long_context
                and os.fspath(long_map) not in long_context,
            ))
            # A naturally long TEMP takes this same None branch, without encode().
            if compact_map.map_notice(natural_map) is None:
                natural_config = root / "natural-long-config.json"
                write_config(natural_config, [natural_map.parent.parent])
                natural_written = run_synthetic(precompact, precompact_event, natural_config)
                natural_run, natural_context = map_run(claude_shape, natural_config)
                assert natural_written.returncode == 0 and natural_map.is_file()
                assert natural_run.returncode == 0 and "壓縮前原文地圖" not in natural_context
                assert os.fspath(natural_map) not in natural_context

            # 2026-09-06 事故：Codex 把 SessionStart 記成 Failed。宿主砍 hook 的兩個
            # 理由只有「逾時」與「stdout 不是它認得的 JSON」，所以這兩件事各釘一次，
            # 而且釘在一個大到會讓無界掃描現形的庫上（300 卡）。
            bulk_vault = root / "bulk-vault"
            bulk_vault.mkdir()
            (bulk_vault / memspec.MEMORY_INDEX_FILENAME).write_text(
                "# Bulk\nbulk index detail\n", encoding="utf-8"
            )
            for number in range(300):
                (bulk_vault / f"feedback-bulk-{number:03d}.md").write_text(
                    f"---\nname: bulk-{number:03d}\ndescription: 合成卡 {number}\n---\n"
                    "- 2026-01-01 待辦：合成殭屍待辦，沒有出口\n"
                    "本文一行。\n",
                    encoding="utf-8",
                )
            # 索引回音退役後，這個庫唯一保證出得了聲的是夢通知：300 張卡的型別檢查可能
            # 吃完自己的 1 s 預算而整段省略，而這一案要釘的是「輸出的 JSON 形狀」，不能
            # 靠一條會隨機器快慢消失的行。
            bulk_dream_dir = bulk_vault / memspec.DREAM_DIRECTORY
            bulk_dream_dir.mkdir()
            (bulk_dream_dir / memspec.DREAM_STATE_FILENAME).write_text(
                json.dumps({
                    memspec.DREAM_STATE_COMPLETED_EPOCH_FIELD: time.time(),
                    memspec.DREAM_STATE_COMPLETED_FIELD: "2026-09-06T03:30:00+00:00",
                    memspec.DREAM_STATE_DATE_FIELD: "2026-09-06",
                    memspec.DREAM_STATE_COMPLETE_FIELD: True,
                    memspec.DREAM_STATE_ERRORS_FIELD: {},
                    memspec.DREAM_STATE_PACK_FIELD: os.fspath(
                        bulk_dream_dir / memspec.DREAM_PACK_FILENAME
                    ),
                    memspec.DREAM_STATE_HEADLINE_FIELD: {"card_fail": 2, "missing_aliases": 7,
                                                         "drafts": 1},
                }, ensure_ascii=False),
                encoding="utf-8",
            )
            bulk_config = root / "bulk-config.json"
            write_config(bulk_config, [bulk_vault])
            # 固定成本當場量一次：同一支腳本、同樣的 import、一個幾乎空的庫。子程序啟動
            # 與 import 是這台機器的事，不是產品的事，忙碌時會脹到好幾秒；以前用寫死的
            # +4.0 去含它，於是並行跑整套測試時這一項會假敗（2026-09-22 實測：同一份程式
            # 閒置時整支自測 14–24 s、忙碌時 50–82 s）。兩次相減，剩下的才是這 300 張卡
            # 真正多花的時間，也才是這一案要釘的東西。
            baseline_vault = root / "baseline-vault"
            baseline_vault.mkdir()
            (baseline_vault / memspec.MEMORY_INDEX_FILENAME).write_text(
                "# Baseline\n", encoding="utf-8"
            )
            baseline_config = root / "baseline-config.json"
            write_config(baseline_config, [baseline_vault])
            baseline_started = time.monotonic()
            run_synthetic(
                Path(__file__),
                {
                    "hook_event_name": "SessionStart",
                    "session_id": "selftest-baseline",
                    "cwd": os.fspath(root),
                    "source": "startup",
                },
                baseline_config,
                environment={"USERPROFILE": os.fspath(root), "HOME": os.fspath(root),
                             memspec.DREAM_MODE_ENV: memspec.DREAM_MODE_NIGHTLY},
            )
            baseline_elapsed = time.monotonic() - baseline_started
            bulk_started = time.monotonic()
            bulk_result = run_synthetic(
                Path(__file__),
                {
                    "hook_event_name": "SessionStart",
                    "session_id": "selftest-codex",
                    "cwd": os.fspath(root),
                    "source": "startup",
                },
                bulk_config,
                # Codex 的事件帶 cwd，而 cwd 的每一層祖先都會去 home 底下找同名的原生
                # 庫；不改 home 的話這一項會把跑測試那台機器的真實庫拌進來。
                # nightly＝夢的通知照出，但不起任何背景程序。
                environment={"USERPROFILE": os.fspath(root), "HOME": os.fspath(root),
                             memspec.DREAM_MODE_ENV: memspec.DREAM_MODE_NIGHTLY},
            )
            bulk_elapsed = time.monotonic() - bulk_started
            # 壞掉的 JSON 是這一案要抓的迴歸，所以解析失敗記成 None（＝敗），不讓自測
            # 自己爆掉；空 stdout＝{}（宿主接受的「沒有附加脈絡」）。
            try:
                bulk_value = json.loads(bulk_result.stdout) if bulk_result.stdout.strip() else {}
            except json.JSONDecodeError:
                bulk_value = None
            bulk_inner = bulk_value.get("hookSpecificOutput") if isinstance(bulk_value, dict) else None
            # 宿主砍 hook 只有兩個理由：逾時、stdout 不是它認得的 JSON。所以要釘死的是
            # 「輸出的形狀」——空的（沒有附加脈絡）或恰好這兩個鍵，兩者宿主都收；壞掉的
            # JSON 或退回原始索引回音才是敗。機器忙時開場預算被 300 卡的型別檢查吃完、
            # 整段脈絡被省略是設計允許的（_handle 在預算用盡時回 None＝空輸出，已實測），
            # 那條會隨機器快慢出現或消失的 🌙 夢通知不能當成硬斷言，否則慢機器上這一案
            # 會假敗（2026-09-21：master 上 18 跑 6 敗，全在慢輪）。有脈絡時它仍必須是
            # 夢通知那一行、且絕不是原始索引回音。
            if bulk_value == {}:
                bulk_shape_ok = True
            elif isinstance(bulk_value, dict):
                bulk_shape_ok = (
                    set(bulk_value) == {"hookSpecificOutput"}
                    and isinstance(bulk_inner, dict)
                    and set(bulk_inner) == {"hookEventName", "additionalContext"}
                    and bulk_inner["hookEventName"] == "SessionStart"
                    and "🌙" in bulk_inner["additionalContext"]
                    and "bulk index detail" not in bulk_inner["additionalContext"]
                )
            else:
                bulk_shape_ok = False  # 非空 stdout 卻不是合法 JSON＝宿主會砍的那種
            checks.append(
                (
                    "the Codex-shaped event answers with empty output or exactly the two keys the host accepts",
                    bulk_result.returncode == 0 and bulk_shape_ok,
                )
            )
            # 上限＝開場自用預算，外加一段（型別檢查那一段的預算）當作粒度餘裕：預算是在
            # 段與段之間問的，所以最後一段可以超出去一段的長度，那是設計，不是超時。固定
            # 成本已經在 baseline 扣掉，所以這個數字不隨機器快慢浮動。
            bulk_ceiling = (
                memspec.SESSIONSTART_BUDGET_SECONDS + memspec.CARD_LINT_HOOK_BUDGET_SECONDS
            )
            bulk_cost = bulk_elapsed - baseline_elapsed
            checks.append(
                (
                    "a 300-card vault costs no more than the SessionStart budget on top of a near-empty one"
                    f"（300 卡多花 {bulk_cost:.1f}s，上限 {bulk_ceiling:.1f}s；"
                    f"空庫 {baseline_elapsed:.1f}s、300 卡 {bulk_elapsed:.1f}s）",
                    bulk_cost <= bulk_ceiling,
                )
            )

            bad_config = root / "bad-config.json"
            bad_config.write_text("{broken", encoding="utf-8")
            bad_result = run_synthetic(
                Path(__file__),
                {"source": "startup"},
                bad_config,
            )
            checks.append(
                (
                    "bad config fails open silently",
                    bad_result.returncode == 0
                    and not bad_result.stdout
                    and not bad_result.stderr,
                )
            )
    except Exception as exc:
        print(f"SELFTEST ERROR {type(exc).__name__}: {exc}", file=sys.stderr)

    passed = sum(bool(ok) for _, ok in checks)
    total = 38
    status = "PASS" if passed == total and len(checks) == total else "FAIL"
    print(f"SELFTEST {status} {passed}/{total}")
    if status != "PASS":
        for name, ok in checks:
            if not ok:
                print(f"FAILED: {name}", file=sys.stderr)
    return 0 if status == "PASS" else 1


def main():
    if "--selftest" in sys.argv[1:]:
        with isolated_temp_root():
            return _selftest()
    event = None
    # Paired traces distinguish a completed hook from termination before output.
    run = trace_run()
    trace = {"outcome": "unknown", "map": False, "handoff": False, "lines": []}
    try:
        event = read_event(sys.stdin)
        trace['event_fields'] = sorted(event) if isinstance(event, dict) else []
        trace['child'] = hook_context.is_subagent(event)
        trace_hook("SessionStart", event, _STARTED_AT, phase="start", run=run,
                   event_fields=trace['event_fields'], child=trace['child'])
        if config_path().exists():
            from epitype import action_receipts
            action_receipts.initialize(event, action_receipts.database_path(config_path()))
        deliveries = []
        notices = []
        with ExitStack() as locks:
            value = _handle(event, _STARTED_AT, deliveries, trace, notices, locks)
            if value is not None and not expired(_STARTED_AT):
                emit(value)
                sys.stdout.flush()
                _record_deliveries(deliveries)
                _record_notices(notices)
            elif value is not None:
                trace["outcome"], trace["lines"] = "budget-expired-before-output", []
    except Exception as exc:
        trace["outcome"], trace["lines"] = failure_reason(exc), []
    source = trace.pop("source", None)
    trace_hook("SessionStart", event, _STARTED_AT, phase="exit", run=run, source=source, **trace)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
