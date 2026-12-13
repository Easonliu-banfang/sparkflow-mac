"""执行进度：把发送日志与运行报告翻译成「当前走到哪一步、每个目标结果如何」。

数据源全部是现成的，不新增状态文件：
  * logs/task.run.lock        —— 是否在跑、pid、已运行时长
  * logs/app.log              —— 好友续火花的阶段日志
  * logs/group-ping.log       —— 群聊保活的阶段日志
  * logs/run_reports/*.jsonl  —— 每次运行结束后逐目标的结果快照
"""

import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

FRIEND_STEPS = [
    ("open_page", "打开聊天页", "载入私信管理页并校验登录态"),
    ("select", "定位目标", "在好友索引中匹配目标名称"),
    ("open_chat", "打开会话", "点开会话并等待消息列表就绪"),
    ("compose", "生成内容", "按模板与变体生成本次文案"),
    ("send", "提交消息", "写入输入框并触发发送"),
    ("confirm", "确认回执", "采集页面回显与服务端回执"),
]

GROUP_STEPS = [
    ("start", "启动任务", "占用运行锁并加载群保活配置"),
    ("scan", "读取群列表", "切换到「群消息」并解析可见群"),
    ("send", "提交消息", "逐个打开群会话并发送"),
    ("confirm", "确认送达", "核对页面回显确认送达"),
]

_FRIEND_PATTERNS = (
    ("open_page", re.compile(r"Account (?P<account>.+?) started the message flow")),
    ("select", re.compile(r"Account (?P<account>.+?) selected target friend (?P<target>.+)$")),
    ("open_chat", re.compile(r"Using chat input selector .* for (?P<account>[^/]+)/(?P<target>.+)$")),
    ("compose", re.compile(r"Prepared message for (?P<account>[^/]+)/(?P<target>.+?) length=")),
    ("send", re.compile(r"Pressing Enter to send message for (?P<account>[^/]+)/(?P<target>.+)$")),
    ("confirm", re.compile(r"(?:Recovered send outcome|IM send observer summary) for (?P<account>[^/]+)/(?P<target>[^:]+)")),
    ("skipped", re.compile(r"Skipping browser send for (?P<account>[^/]+)/(?P<target>.+?) because")),
)

_GROUP_PATTERNS = (
    ("start", re.compile(r"^start: 群聊保活任务启动")),
    # 2026-12 改成按账号分桶后，这几行前面多了「[账号名]」，正则要能吃掉它。
    ("scan", re.compile(r"待发送群(?:\[[^\]]*\])?（(?P<count>\d+)）: (?P<names>.+)")),
    ("send", re.compile(r"^sent: (?:\[(?P<account>[^\]]*)\] )?(?P<target>.+?) -> (?P<message>.+?)（")),
    ("failed", re.compile(r"^failed: (?:\[[^\]]*\] )?(?P<target>.+?) -> (?P<reason>.+)$")),
    ("done", re.compile(r"^done(?:\[[^\]]*\])?: 成功 (?P<ok>\d+)，失败 (?P<fail>\d+)")),
)

_GROUP_SEND_LINE = re.compile(r"^send: (?:\[[^\]]*\] )?打开群会话 (?P<name>.+)$")
_GROUP_SENT_LINE = re.compile(
    r"^sent: (?:\[(?P<account>[^\]]*)\] )?(?P<name>.+?) -> (?P<message>.+?)（(?P<detail>.*)）$"
)
_GROUP_FAILED_LINE = re.compile(
    r"^failed: (?:\[(?P<account>[^\]]*)\] )?(?P<name>.+?) -> (?P<reason>.*)$"
)
_GROUP_PLAN_LINE = re.compile(r"^待发送群(?:\[(?P<account>[^\]]*)\])?（(?P<count>\d+)）: (?P<names>.+)$")
_GROUP_DONE_LINE = re.compile(r"^done(?:\[[^\]]*\])?: 成功 (?P<ok>\d+)，失败 (?P<fail>\d+)")

_TIME_PREFIX = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})(?:,\d{3})?")
_TIME_FORMAT = "%Y-%m-%d %H:%M:%S"

# 原始状态 → (展示名, 色调)。色调对应模板里的 status-chip 变体。
# 结果列只保留两档：成功 / 失败。重试次数、失败分类这些细节放在「原因」列，
# 不占结果列的宽度。
STATUS_META = {
    # 运行级状态：这些记录没有具体目标，但也不能把英文原样丢给用户
    "completed": ("完成", "ok"),
    "failed": ("异常结束", "bad"),
    "skipped_task_in_progress": ("跳过：已有任务在运行", "muted"),
    "skipped_no_enabled_accounts": ("跳过：无启用账号", "muted"),
    "skipped_no_runnable_accounts": ("跳过：无可用账号", "muted"),
    "streak_verified": ("成功", "ok"),
    "send_confirmed": ("成功", "ok"),
    "sent_unverified": ("成功", "ok"),
    "failed_retryable": ("失败", "bad"),
    "failed_terminal": ("失败", "bad"),
    "account_preflight_failed": ("失败", "bad"),
    "not_sent_today": ("未发送", "muted"),
    "pending": ("待发送", "muted"),
    "in_flight": ("进行中", "run"),
}

RUN_STATUS_LABELS = {
    "completed": "完成",
    "failed": "异常结束",
    "skipped_task_in_progress": "跳过：已有任务在运行",
    "skipped_no_enabled_accounts": "跳过：无启用账号",
    "skipped_no_runnable_accounts": "跳过：无可用账号",
}

STEP_STATE_LABELS = {
    "done": "已完成",
    "active": "进行中",
    "pending": "等待",
    "failed": "失败",
}


_LOG_HEAD = re.compile(
    r"^[A-Za-z_]+ - (?:INFO|WARNING|ERROR|DEBUG|CRITICAL) - [A-Za-z0-9_.]+:\d+ - "
)


def _clean_event(body):
    """把一行日志压成可读事件：去掉时间、级别、模块与行号。"""
    text = _LOG_HEAD.sub("", body.lstrip("- ").strip()).strip()
    return text or body.strip()


def _event(raw):
    """一条事件：时间 + 去掉日志头后的正文。"""
    match = _TIME_PREFIX.match(raw)
    stamp = match.group(1)[11:] if match else ""
    body = _TIME_PREFIX.sub("", raw.rstrip("\n")).strip()
    return {"time": stamp, "text": _clean_event(body)[:160]}


def _log_path(base: Path, name: str) -> Path:
    """app/logs 在安装目录里是指向 logs 的软链，两种布局都要能读。"""
    for candidate in (base / "logs" / name, base / "app" / "logs" / name):
        if candidate.exists():
            return candidate
    return base / "logs" / name


def _tail(path: Path, lines=400):
    try:
        with path.open("r", encoding="utf-8", errors="ignore") as handle:
            return handle.readlines()[-lines:]
    except OSError:
        return []


def _read_lock(base: Path):
    for candidate in (base / "logs" / "task.run.lock", base / "app" / "logs" / "task.run.lock"):
        try:
            raw = candidate.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        age = 0
        try:
            age = max(0, int(datetime.now(timezone.utc).timestamp() - candidate.stat().st_mtime))
        except OSError:
            pass
        pid = None
        match = re.search(r'"pid"\s*:\s*(\d+)', raw)
        if match:
            pid = int(match.group(1))
        return {"pid": pid, "ageSeconds": age}
    return None


def _steps(stage_defs, reached, active):
    rows = []
    for index, (key, label, hint) in enumerate(stage_defs):
        if key == active:
            state = "active"
        elif key in reached:
            state = "done"
        else:
            state = "pending"
        if active in {"skipped", "failed"} and key == active:
            state = "failed"
        rows.append(
            {
                "key": key,
                "label": label,
                "hint": hint,
                "state": state,
                "stateLabel": STEP_STATE_LABELS.get(state, state),
                "index": index,
            }
        )
    return rows


def _since(lines, lock):
    """只保留本次任务开始之后的日志行，避免把上一轮的阶段当成当前进度。"""
    age = int((lock or {}).get("ageSeconds") or 0)
    cutoff = (
        datetime.now(timezone.utc) - timedelta(seconds=age + 5)
    ).astimezone().strftime(_TIME_FORMAT)
    kept = []
    for raw in lines:
        match = _TIME_PREFIX.match(raw)
        if match and raw[:19] >= cutoff:
            kept.append(raw)
    return kept


_SEGMENT_START = (
    re.compile(r"Account (?P<account>.+?) started the message flow"),
    re.compile(r"Account (?P<account>.+?) selected target friend (?P<target>.+)$"),
)


def _current_segment(lines):
    """只保留「当前这个目标」的日志段。

    一个账号跑多个目标时，上一条目标的阶段日志还留在文件里；如果整段扫描，
    第二个目标一开始就会带着前一个目标的绿色进度。这里从后往前找到最近一次
    「选择目标 / 开始流程」，之前的一律丢掉。
    """
    for index in range(len(lines) - 1, -1, -1):
        body = _TIME_PREFIX.sub("", lines[index].rstrip("\n")).strip()
        if any(pattern.search(body) for pattern in _SEGMENT_START):
            return lines[index:]
    return lines


def _friend_progress(base: Path, lock):
    since_start = _since(_tail(_log_path(base, "app.log")), lock)
    lines = _current_segment(since_start)
    stage, account, target, reached, timeline = None, "", "", [], []
    if lines:
        head = _TIME_PREFIX.sub("", lines[0].rstrip("\n")).strip()
        if _SEGMENT_START[1].search(head):
            # 段首就是「选中目标」：说明聊天页早已打开，第一步不算回退
            reached.append("open_page")
    # 本轮第几个目标（用于说明文案，不影响判定）
    ordinal = sum(
        1
        for raw in since_start
        if _SEGMENT_START[1].search(_TIME_PREFIX.sub("", raw.rstrip("\n")).strip())
    )
    for raw in reversed(lines):
        text = raw.rstrip("\n")
        body = _TIME_PREFIX.sub("", text).strip()
        matched = False
        for key, pattern in _FRIEND_PATTERNS:
            found = pattern.search(body)
            if not found:
                continue
            matched = True
            if stage is None:
                stage = key
            if not account:
                account = (found.groupdict().get("account") or "").strip()
            if not target:
                target = (found.groupdict().get("target") or "").strip()
            if key not in reached:
                reached.append(key)
            break
        if matched and len(timeline) < 12:
            timeline.append(_event(raw))
        if len(timeline) >= 12 and stage and account and target:
            break

    # 后面的阶段出现，说明前面的都过了：按最远的阶段补齐
    order = [key for key, _label, _hint in FRIEND_STEPS]
    furthest = max([order.index(key) for key in reached if key in order], default=-1)
    if furthest >= 0:
        reached = list({*reached, *order[: furthest + 1]})
    active = stage if stage in order else None
    note = ""
    if stage == "skipped":
        note = "该目标今日已确认，本轮跳过"
    elif stage == "confirm":
        note = "已取得发送回执，正在写入结果"
    if ordinal > 1:
        note = f"本轮第 {ordinal} 个目标" + (f" · {note}" if note else "")
    return {
        "channel": "friends",
        "channelLabel": "好友续火花",
        "account": account,
        "target": target,
        "stage": active,
        "steps": _steps(FRIEND_STEPS, set(reached), active),
        "timeline": list(reversed(timeline)),
        "note": note,
    }


def _group_progress(base: Path, lock):
    lines = _since(_tail(_log_path(base, "group-ping.log"), lines=200), lock)
    stage, target, reached, timeline, counts = None, "", [], [], {}

    for raw in reversed(lines):
        body = _TIME_PREFIX.sub("", raw.rstrip("\n")).strip()
        matched = False
        for key, pattern in _GROUP_PATTERNS:
            found = pattern.search(body)
            if not found:
                continue
            matched = True
            if stage is None:
                stage = key
            groups = found.groupdict()
            if not target and groups.get("target"):
                target = groups["target"].strip()
            if groups.get("ok") is not None:
                counts = {"ok": groups.get("ok"), "fail": groups.get("fail")}
            if groups.get("count") is not None:
                counts["planned"] = groups.get("count")
            if key not in reached:
                reached.append(key)
            break
        if matched and len(timeline) < 12:
            timeline.append(_event(raw))
        if len(timeline) >= 12 and stage:
            break

    # 群保活的日志语义：
    #   待发送群  → 已读完群列表，开始逐个发送
    #   sent      → 该群已送达并确认
    #   done      → 全部结束
    order = [key for key, _label, _hint in GROUP_STEPS]
    active = None
    if stage == "scan":
        reached = ["start", "scan"]
        active = "send"
    elif stage == "send":
        reached = ["start", "scan", "send"]
        active = "confirm"
    elif stage == "done":
        reached = list(order)
    elif stage == "failed":
        reached = ["start", "scan", "send"]
        active = "confirm"
    elif stage == "start":
        reached = ["start"]
        active = "scan"

    return {
        "channel": "groups",
        "channelLabel": "群聊保活",
        "account": "",
        "target": target,
        "stage": active,
        "steps": _steps(GROUP_STEPS, set(reached), active),
        "timeline": list(reversed(timeline)),
        "counts": counts,
        "note": f"计划发送 {counts.get('planned')} 个群" if counts.get("planned") else "",
    }


def _empty_live():
    return {
        "running": False,
        "channel": None,
        "channelLabel": "",
        "account": "",
        "target": "",
        "stage": None,
        "steps": [],
        "timeline": [],
        "ageSeconds": 0,
        "pid": None,
        "startedAt": "",
        "note": "",
        "stepCurrent": 0,
        "stepTotal": 0,
    }


def build_task_progress(base: Path):
    """返回当前任务的实时进度；没有任务在跑时 running=False。"""
    lock = _read_lock(base)
    if not lock:
        return _empty_live()

    # 判断当前跑的是哪条通道：看本次任务开始（锁的创建时间）之后，
    # 群保活日志有没有新的动作。不能比文件 mtime —— 群日志每 5 分钟写一行
    # skip，永远比好友日志新；也不能比字符串大小，两种日志格式不同。
    start_stamp = (
        datetime.now(timezone.utc) - timedelta(seconds=int(lock.get("ageSeconds") or 0))
    ).astimezone().strftime(_TIME_FORMAT)
    def latest_marker(path, markers):
        """锁开始之后，这条日志最近一次活动的时间戳。"""
        latest = ""
        for raw in _tail(path, 300):
            if not _TIME_PREFIX.match(raw) or raw[:19] < start_stamp:
                continue
            if any(marker in raw for marker in markers):
                latest = max(latest, raw[:19])
        return latest

    marks = {
        "friends": latest_marker(
            _log_path(base, "app.log"), ("started the message flow", "selected target friend")
        ),
        "groups": latest_marker(
            _log_path(base, "group-ping.log"),
            ("start: 群聊保活任务启动", "待发送群", "sent: ", "failed: "),
        ),
    }
    # 时间相同时按「越具体越优先」：群保活 > 好友。
    priority = {"friends": 1, "groups": 2}
    channel = max(marks, key=lambda key: (marks[key] or "", priority[key]))
    if not marks[channel]:
        channel = "friends"
    payload = {
        "friends": _friend_progress,
        "groups": _group_progress,
    }[channel](base, lock)
    started = datetime.now(timezone.utc) - timedelta(seconds=int(lock.get("ageSeconds") or 0))
    steps = payload.get("steps") or []
    current = next((step["index"] + 1 for step in steps if step["state"] == "active"), 0)
    if not current:
        done = [step["index"] for step in steps if step["state"] == "done"]
        current = max(done) + 1 if done else (1 if steps else 0)
    payload.update(
        {
            "running": True,
            "ageSeconds": lock["ageSeconds"],
            "pid": lock["pid"],
            "startedAt": started.astimezone().strftime("%H:%M:%S"),
            "stepCurrent": current,
            "stepTotal": len(steps),
            "runKey": f"{payload.get('channel')}:{lock['pid']}:{payload.get('startedAt', '')}",
        }
    )
    return payload


# ---------- 运行结果（run_reports / group-ping.log） ----------


EXTRA_CATEGORY_LABELS = {
    "send_rejected": "服务端拒绝发送",
    "account_preflight_failed": "账号预检失败",
}


def _labels():
    """复用面板里已有的中文映射，避免两套译名。"""
    try:
        from webui.ops import CONFIRMATION_LABELS, FAILURE_CATEGORY_LABELS

        return CONFIRMATION_LABELS, {**FAILURE_CATEGORY_LABELS, **EXTRA_CATEGORY_LABELS}
    except Exception:  # pragma: no cover - 面板模块缺失时退化为原始值
        return {}, dict(EXTRA_CATEGORY_LABELS)


def _sanitize(text, limit=120):
    """报告里的 reason 偶尔夹着服务端二进制，展示前先洗掉控制字符。"""
    cleaned = "".join(ch for ch in str(text or "") if ch.isprintable() or ch in " \t")
    cleaned = " ".join(cleaned.split())
    return cleaned[:limit]


def _seconds_between(start_raw, end_raw):
    """两条日志行之间的秒数；群保活的日志是本地 naive 时间。"""
    try:
        start = datetime.strptime(str(start_raw or "").strip(), _TIME_FORMAT)
        end = datetime.strptime(str(end_raw or "").strip(), _TIME_FORMAT)
    except (TypeError, ValueError):
        return 0
    return max(0, int((end - start).total_seconds()))


def _status_meta(status):
    return STATUS_META.get(str(status or ""), (str(status or "未知"), "muted"))


def _format_local(value):
    """把 ISO 时间转成本地「MM-DD HH:MM:SS」，非法值返回空串。"""
    raw = str(value or "").strip()
    if not raw:
        return ""
    try:
        moment = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return raw[:16]
    if moment.tzinfo is None:
        # 群保活/自动回复的日志是本地时间，naive.astimezone() 会按本地解释；
        # 不能当成 UTC，否则会整体 +8 小时。
        return moment.strftime("%m-%d %H:%M:%S")
    return moment.astimezone().strftime("%m-%d %H:%M:%S")


def _local_sort_key(value):
    raw = str(value or "").strip()
    if not raw:
        return ""
    try:
        moment = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return raw[:19]
    if moment.tzinfo is None:
        return moment.strftime("%Y-%m-%d %H:%M:%S")
    return moment.astimezone().strftime("%Y-%m-%d %H:%M:%S")


def _report_records(base: Path, file_limit=3):
    root = base / "logs" / "run_reports"
    files = sorted(root.glob("*.jsonl"))[-file_limit:]
    records = []
    for path in files:
        for raw in _tail(path, 4000):
            raw = raw.strip()
            if not raw:
                continue
            try:
                item = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if isinstance(item, dict):
                records.append(item)
    return records


def _bucket(rows):
    counts = {"ok": 0, "weak": 0, "failed": 0, "skipped": 0, "running": 0, "total": len(rows)}
    for row in rows:
        tone = row.get("tone") or "muted"
        if tone == "ok":
            counts["ok"] += 1
        elif tone == "weak":
            counts["weak"] += 1
        elif tone == "bad":
            counts["failed"] += 1
        elif tone == "run":
            counts["running"] += 1
        else:
            counts["skipped"] += 1
    return counts


def _run_tone(counts, run_status):
    if counts["failed"]:
        return "bad"
    if str(run_status or "") == "failed":
        return "bad"
    if counts["ok"] == 0 and counts["weak"]:
        return "weak"
    if counts["total"] and counts["skipped"] == counts["total"]:
        return "muted"
    return "ok"


def _account_labels():
    """account_ref → 抖音账号昵称，用来在运行历史里标出「是谁发的」。

    读不到用户数据时返回空表，历史里那一列就显示「—」，不影响其它内容。
    """
    try:
        from utils.config import get_userData

        rows = get_userData(force_reload=False) or []
    except Exception:  # noqa: BLE001 - 历史展示不能因为读配置失败而整页挂掉
        return {}
    labels = {}
    for row in rows:
        ref = str(row.get("account_ref") or "").strip()
        name = str(row.get("username") or row.get("unique_id") or "").strip()
        if ref and name:
            labels[ref] = name
    return labels


def _account_message_index():
    """account_ref → {目标名: 最近一条已发消息}。

    旧版运行报告里没存消息正文，只能拿这个当兜底；新版报告会直接带 message。
    目标名用 ``target_states`` 里的 displayName 对齐（message_history 的键可能是
    ``sec:<uid>``，不一定等于昵称）。
    """
    try:
        from utils.config import get_userData

        rows = get_userData(force_reload=False) or []
    except Exception:  # noqa: BLE001
        return {}
    index = {}
    for row in rows:
        ref = str(row.get("account_ref") or "").strip()
        if not ref:
            continue
        history = row.get("message_history") or {}
        states = row.get("target_states") or {}
        by_name = {}
        for key, entry in history.items():
            message = str((entry or {}).get("message") or "")
            if not message:
                continue
            name = str(((states.get(key) or {}).get("displayName")) or "").strip()
            if name:
                by_name[name] = message
        index[ref] = by_name
    return index


def _ms_between(start_raw, end_raw):
    if not start_raw or not end_raw:
        return 0
    try:
        start = datetime.fromisoformat(str(start_raw).replace("Z", "+00:00"))
        end = datetime.fromisoformat(str(end_raw).replace("Z", "+00:00"))
    except ValueError:
        return 0
    return max(0, int((end - start).total_seconds() * 1000))


def _row_seconds(record):
    """单条目标自己的耗时。

    旧报告里 durationMs 有时是 0、有时是整轮总耗时，直接四舍五入就变成
    「0 秒」。这里先用本条的开始/结束时间戳算，算不出来才退回 durationMs；
    不到 10 秒的保留一位小数，避免 0.4 秒被显示成 0。
    """
    # 优先用报告里这一条自己的 durationMs（它是发送器实测的单目标耗时）；
    # 只有缺这个值（老报告 / 未执行的目标）才用时间戳兜底。
    ms = int(record.get("durationMs") or 0)
    if ms <= 0:
        ms = _ms_between(
            record.get("startedAt"),
            record.get("sentAt") or record.get("finishedAt"),
        )
    if ms <= 0:
        return 0
    if ms < 10000:
        return round(ms / 1000, 1)
    return int(round(ms / 1000))


def _friend_runs(base: Path, limit=8, labels=None, messages=None):
    confirmation_labels, category_labels = _labels()
    labels = _account_labels() if labels is None else labels
    messages = _account_message_index() if messages is None else messages
    records = _report_records(base)
    groups, order = {}, []
    for record in records:
        run_id = str(record.get("runId") or "")
        if run_id not in groups:
            groups[run_id] = []
            order.append(run_id)
        groups[run_id].append(record)

    runs = []
    for run_id in order:
        items = groups[run_id]
        rows = []
        for record in sorted(items, key=lambda item: str(item.get("displayName") or "")):
            label, tone = _status_meta(record.get("status"))
            source = str(record.get("confirmationSource") or "")
            evidence = confirmation_labels.get(source, source or "—")
            # 证据等级不再区分强弱：页面看到发出去了就是成功，来源标签足够说明
            # 这条记录是靠什么确认的（页面回显 / 服务端回执 / 续火花核验）。
            category = str(record.get("category") or "")
            raw_reason = str(record.get("reason") or "")
            if category == "send_rejected":
                label, tone = "失败", "bad"
                code_match = re.search(r"status_code=(\d+)", raw_reason)
                code = code_match.group(1) if code_match else ""
                evidence = f"服务端返回 {code}" if code else "服务端拒绝"
                reason = "页面已出现气泡，但服务端拒绝接收，判定为未送达"
                if code:
                    reason += f"（错误码 {code}）"
            else:
                reason = _sanitize(raw_reason)
                if reason:
                    prefix = category_labels.get(category, category) or "失败"
                    reason = f"{prefix}：{reason}" if category else reason
            ref = str(record.get("accountRef") or "")
            display_name = str(record.get("displayName") or "")
            content = str(record.get("message") or record.get("messageText") or "")
            if not content and tone == "ok":
                # 老报告没有正文，就用这个账号最近一次发给他的内容兜底。
                content = messages.get(ref, {}).get(display_name, "")
            # 没发成功就不该显示内容：失败/未发/跳过时那一列必须是空的
            if tone != "ok":
                content = ""
            display_name_raw = str(record.get("displayName") or record.get("targetRef") or "").strip()
            if not display_name_raw:
                # 运行级记录（整轮结果）：标签说明是整轮，别写成"未命名目标"
                display_name_raw = "（整轮）"
            rows.append(
                {
                    "account": labels.get(ref, "—" if not ref else ref),
                    "name": display_name_raw,
                    "label": label,
                    "tone": tone,
                    "evidence": evidence,
                    "attempts": int(record.get("attemptCount") or 0),
                    "reason": reason,
                    "content": content,
                    "durationSeconds": _row_seconds(record),
                    "finishedDisplay": _format_local(record.get("sentAt") or record.get("finishedAt")),
                }
            )
        if not rows:
            rows.append(
                {
                    "account": labels.get(str(items[0].get("accountRef") or ""), "—"),
                    "name": "（本次没有目标）",
                    "label": str(RUN_STATUS_LABELS.get(str(items[0].get("status") or ""), "无记录")),
                    "tone": "muted",
                    "evidence": "—",
                    "attempts": 0,
                    "reason": "",
                    "content": "",
                }
            )
        counts = _bucket(rows)
        run_status = str(items[0].get("runStatus") or "")
        # 任务互斥导致的空跑（一个目标都没处理）不进历史，避免把测试或抢锁记录
        # 混进执行记录里。
        if run_status.startswith("skipped") and not (
            counts["ok"] or counts["weak"] or counts["failed"]
        ):
            continue
        finished_raw = next(
            (str(item.get("finishedAt")) for item in items if item.get("finishedAt")),
            next((str(item.get("sentAt")) for item in items if item.get("sentAt")), ""),
        )
        started_raw = next((str(item.get("startedAt")) for item in items if item.get("startedAt")), "")
        duration_ms = max([int(item.get("durationMs") or 0) for item in items] or [0])
        run_label = RUN_STATUS_LABELS.get(run_status, run_status or "完成")
        if run_status == "completed" and counts["failed"]:
            run_label = f"完成（{counts['failed']} 个失败）"
        runs.append(
            {
                "seq": len(runs),
                "runId": run_id,
                "channel": "friends",
                "channelLabel": "好友续火花",
                "account": labels.get(
                    str(items[0].get("accountRef") or ""),
                    str(items[0].get("accountRef") or ""),
                ),
                "startedAt": started_raw,
                "finishedAt": finished_raw,
                "finishedDisplay": _format_local(finished_raw) or "—",
                "sortKey": _local_sort_key(finished_raw or started_raw),
                "durationSeconds": int(round(duration_ms / 1000)),
                "counts": counts,
                "rows": rows,
                "runStatus": run_status,
                "statusLabel": run_label,
                "tone": _run_tone(counts, run_status),
            }
        )
    runs.sort(key=lambda run: run["sortKey"], reverse=True)
    return runs[:limit]


def _group_runs(base: Path, limit=6):
    """群保活不写 run_reports，只能从自己的日志里还原每次发送。"""
    lines = _tail(_log_path(base, "group-ping.log"), lines=1200)
    blocks, current = [], None
    for raw in lines:
        match = _TIME_PREFIX.match(raw)
        stamp = match.group(1) if match else ""
        body = _TIME_PREFIX.sub("", raw.rstrip("\n")).strip()

        plan = _GROUP_PLAN_LINE.match(body)
        if plan:
            current = {
                "startedAt": stamp,
                "finishedAt": "",
                "account": (plan.groupdict().get("account") or "").strip(),
                "planned": int(plan.group("count")),
                "rows": [],
                "pending": None,
            }
            blocks.append(current)
            continue
        if current is None:
            continue
        opening = _GROUP_SEND_LINE.match(body)
        if opening:
            # 记住「开始打开这个群」的时刻，结束时相减就是这个群自己的耗时。
            current["pending"] = (opening.group("name").strip(), stamp)
            continue
        sent = _GROUP_SENT_LINE.match(body)
        if sent:
            current["rows"].append(
                {
                    "account": current.get("account") or "—",
                    "name": sent.group("name").strip(),
                    "label": "成功",
                    "tone": "ok",
                    "evidence": "页面回显",
                    "attempts": 1,
                    "reason": sent.group("detail").strip(),
                    "content": sent.group("message").strip(),
                    "durationSeconds": _seconds_between(
                        (current.get("pending") or ("", ""))[1], stamp
                    ),
                    "finishedDisplay": stamp[5:16],
                }
            )
            current["pending"] = None
            continue
        failed = _GROUP_FAILED_LINE.match(body)
        if failed:
            current["rows"].append(
                {
                    "account": current.get("account") or "—",
                    "name": failed.group("name").strip(),
                    "label": "失败",
                    "tone": "bad",
                    "evidence": "—",
                    "attempts": 1,
                    "reason": failed.group("reason").strip(),
                    "content": "",
                    "durationSeconds": _seconds_between(
                        (current.get("pending") or ("", ""))[1], stamp
                    ),
                    "finishedDisplay": stamp[5:16],
                }
            )
            current["pending"] = None
            continue
        done = _GROUP_DONE_LINE.match(body)
        if done:
            current["finishedAt"] = stamp

    runs = []
    for block in blocks:
        rows = block["rows"]
        if not rows and not block["finishedAt"]:
            continue
        counts = _bucket(rows)
        if block["planned"] > counts["total"]:
            counts["skipped"] = block["planned"] - counts["total"]
            counts["total"] = block["planned"]
        finished_raw = block["finishedAt"]
        try:
            started = datetime.strptime(block["startedAt"], _TIME_FORMAT)
            finished = datetime.strptime(finished_raw, _TIME_FORMAT) if finished_raw else None
            duration = int((finished - started).total_seconds()) if finished else 0
        except ValueError:
            duration = 0
        tone = "bad" if counts["failed"] else ("ok" if block["finishedAt"] else "run")
        group_label = "完成" if block["finishedAt"] else "进行中"
        if counts["failed"]:
            group_label += f"（{counts['failed']} 个失败）"
        runs.append(
            {
                "seq": len(runs),
                "runId": f"group:{block['startedAt']}",
                "channel": "groups",
                "channelLabel": "群聊保活",
                "account": block.get("account") or "—",
                "startedAt": block["startedAt"],
                "finishedAt": finished_raw,
                "finishedDisplay": _format_local(finished_raw) or "进行中",
                "sortKey": _local_sort_key(finished_raw or block["startedAt"]),
                "durationSeconds": duration,
                "counts": counts,
                "rows": rows,
                "runStatus": "completed" if block["finishedAt"] else "running",
                "statusLabel": group_label,
                "tone": tone,
            }
        )
    runs.sort(key=lambda run: run["sortKey"], reverse=True)
    return runs[:limit]


AUTO_REPLY_HISTORY_STATUS = {
    "sent": ("已回复", "ok"),
    "failed": ("失败", "bad"),
    "skipped": ("跳过", "muted"),
}

AUTO_REPLY_QUEUE_STATUS = {
    "queued": ("排队中", ""),
    "reading": ("读取消息中", "info"),
    "generating": ("生成回复中", "flame"),
    "sending": ("发送中", "warning"),
    "retrying": ("等待重试", "danger"),
}


def _duration_between(started, finished):
    def _parse(value):
        raw = str(value or "").strip()
        if not raw:
            return None
        try:
            moment = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return None
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        return moment

    start = _parse(started)
    end = _parse(finished)
    if not start or not end:
        return 0
    return max(0, int((end - start).total_seconds()))


def _auto_reply_history(base: Path, limit=100):
    """自动回复的永久历史：读 logs/auto-reply-history.jsonl，每个目标一条。"""
    path = base / "logs" / "auto-reply-history.jsonl"
    records = []
    try:
        with path.open("r", encoding="utf-8", errors="ignore") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(item, dict):
                    records.append(item)
    except OSError:
        pass

    runs = []
    # 文件是追加写入（旧→新），倒着读即最新在前
    for rec in reversed(records):
        status = str(rec.get("status") or "")
        # 「跳过」记录（含智能语境判断「不需要发送」）现在也展示在运行历史里，
        # 让用户能看到每条被评估过的会话及其判定原因；永久文件照旧保留。
        label, tone = AUTO_REPLY_HISTORY_STATUS.get(status, (status or "未知", "muted"))
        name = str(rec.get("name") or "—")
        peer = str(rec.get("peerMessage") or "")
        reply = str(rec.get("reply") or "")
        started = str(rec.get("startedAt") or "")
        finished = str(rec.get("finishedAt") or "")
        if status == "sent":
            reason = f"对方：{peer} → 回复：{reply}" if peer else reply
        elif status == "skipped":
            reason = str(rec.get("detail") or "") or "跳过"
        else:
            reason = str(rec.get("detail") or "") or "失败"
        rows = [
            {
                "name": name,
                "label": label,
                "tone": tone,
                "evidence": "",
                "attempts": int(rec.get("attempts") or 0),
                "reason": reason,
                "content": reply,
                "durationSeconds": _duration_between(started, finished),
                "finishedDisplay": _format_local(finished),
            }
        ]
        runs.append(
            {
                "seq": 0,
                "runId": f"auto:{started}:{name}",
                "channel": "auto_reply",
                "channelLabel": "自动发送",
                "account": "",
                "startedAt": started,
                "finishedAt": finished,
                "finishedDisplay": _format_local(finished) or "—",
                "sortKey": _local_sort_key(finished or started),
                "durationSeconds": _duration_between(started, finished),
                "counts": _bucket(rows),
                "rows": rows,
                "runStatus": "completed" if finished else "running",
                "statusLabel": label,
                "tone": tone,
            }
        )
    return runs[:limit]


def _auto_reply_in_progress(base: Path):
    """自动回复「进行中」队列：读 state/auto-reply-queue.json，按入队时间从早到晚。"""
    path = base / "state" / "auto-reply-queue.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    if not isinstance(data, list):
        return []
    labels = _account_labels()
    items = []
    for rec in data:
        if not isinstance(rec, dict):
            continue
        status = str(rec.get("status") or "queued")
        label, tone = AUTO_REPLY_QUEUE_STATUS.get(status, (status, "muted"))
        started = str(rec.get("startedAt") or "")
        items.append(
            {
                "name": str(rec.get("name") or "—"),
                "account": labels.get(str(rec.get("account") or ""), str(rec.get("account") or "") or "—"),
                "isGroup": bool(rec.get("isGroup")),
                "status": status,
                "label": label,
                "chipClass": tone,
                "attempts": int(rec.get("attempts") or 0),
                "error": str(rec.get("error") or ""),
                "startedAt": started,
                "startedDisplay": _format_local(started) or "—",
                "sortKey": _local_sort_key(started),
            }
        )
    items.sort(key=lambda item: item["sortKey"])
    return items


def build_progress_snapshot(base: Path):
    """执行进度页所需的完整数据：实时状态 + 自动回复进行中队列 + 运行历史。"""
    live = build_task_progress(base)
    friend_runs = _friend_runs(base)
    group_runs = _group_runs(base)
    auto_runs = _auto_reply_history(base)
    # 时间戳缺失的旧报告也能靠 seq 排出先后：先比时间，再比写入顺序。
    ordered = sorted(
        friend_runs + group_runs + auto_runs,
        key=lambda run: (run.get("sortKey") or "", run.get("seq") or 0),
        reverse=True,
    )

    last_run = dict(ordered[0]) if ordered else None
    # 历史只收有明确完成时间的记录；早期报告没有 finishedAt 字段，
    # 混进来会是一排「—」，反而看不清先后。
    history = [run for run in ordered if run.get("finishedAt")][:100]
    in_progress = _auto_reply_in_progress(base)

    return {
        **live,
        "lastRun": last_run,
        "history": history,
        "hasHistory": bool(history),
        "inProgress": in_progress,
        "hasInProgress": bool(in_progress),
    }


def _read_json_object(path: Path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _local_date(value):
    """取 ISO 时间的**本地**日期（YYYY-MM-DD）；用于「今天」筛选。"""
    raw = str(value or "").strip()
    if not raw:
        return ""
    try:
        moment = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return raw[:10]
    if moment.tzinfo is None:
        return moment.strftime("%Y-%m-%d")
    return moment.astimezone().strftime("%Y-%m-%d")


def _format_hm(value):
    """本地「HH:MM」，用于今日页这种空间紧凑的位置。"""
    raw = str(value or "").strip()
    if not raw:
        return ""
    try:
        moment = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return raw[:5]
    if moment.tzinfo is None:
        return moment.strftime("%H:%M")
    return moment.astimezone().strftime("%H:%M")


def build_auto_reply_overview(base: Path, daemon=None, recent_limit=6):
    """今日页「智能回复」区块的聚合数据。

    数据源全部复用现成文件，不新增落地状态：
      * state/auto-reply-daemon.json —— 监听状态、扫描计数、最近一次回复
      * logs/auto-reply-history.jsonl —— 逐条的评估/回复永久记录
      * state/auto-reply-queue.json  —— 进行中的队列

    daemon 由调用方传进来（webui 层的 auto_reply_daemon_state() 已经算好了
    alive / heartbeatAge / manuallyStopped），这里不重复判断进程是否存活。
    """
    daemon = daemon or {}
    state = _read_json_object(base / "state" / "auto-reply-daemon.json")
    avatars = state.get("conversationAvatars")
    avatars = avatars if isinstance(avatars, dict) else {}

    today = datetime.now().strftime("%Y-%m-%d")
    sent = skipped = failed = 0
    conversations = set()
    records = []
    path = base / "logs" / "auto-reply-history.jsonl"
    try:
        with path.open("r", encoding="utf-8", errors="ignore") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(item, dict):
                    continue
                # 这是「今日」页，只收今天的记录：列表里时间只显示 HH:MM，
                # 混进昨天的会让人误判刚发生过。
                stamp = item.get("finishedAt") or item.get("startedAt") or ""
                if _local_date(stamp) != today:
                    continue
                records.append(item)
    except OSError:
        records = []

    sent = skipped = failed = 0
    conversations = set()
    for rec in records:
        name = str(rec.get("name") or "")
        if name:
            conversations.add(name)
        status = str(rec.get("status") or "")
        if status == "sent":
            sent += 1
        elif status == "skipped":
            skipped += 1
        else:
            failed += 1

    # 倒序即「最新在前」
    records.sort(key=lambda item: _local_sort_key(item.get("finishedAt") or item.get("startedAt") or ""))
    records.reverse()

    recent = []
    seen_keys = set()
    last_reply = None
    for rec in records:
        status = str(rec.get("status") or "")
        name = str(rec.get("name") or "—")
        finished = str(rec.get("finishedAt") or rec.get("startedAt") or "")
        # 最近一次真实发送：整份记录里倒着遇到的第一条 sent 就是最新的那条。
        # （不能只看 recent 窗口——最近几分钟可能全是「跳过」。）
        if last_reply is None and status == "sent":
            last_reply = {
                "to": name,
                "text": str(rec.get("reply") or "")[:200],
                "display": _format_hm(finished),
                "isGroup": bool(rec.get("isGroup")),
            }
        if len(recent) >= max(1, int(recent_limit)):
            # 两个目标都拿到了就可以收工，没必要把整份历史都扫一遍
            if last_reply is not None:
                break
            continue
        label, tone = AUTO_REPLY_HISTORY_STATUS.get(status, (status or "未知", "muted"))
        peer = str(rec.get("peerMessage") or "")
        reply = str(rec.get("reply") or "")
        detail = str(rec.get("detail") or "")
        # 同一会话连续被判「跳过」会产生几十条一模一样的记录；按内容去重，
        # 只留最新一条，避免今日页被刷屏。
        finger = (name, status, peer, reply, detail)
        if finger in seen_keys:
            continue
        seen_keys.add(finger)
        recent.append(
            {
                "name": name,
                "isGroup": bool(rec.get("isGroup")),
                "avatar": str(avatars.get(name) or "")[:500],
                "status": status,
                "label": label,
                "tone": tone,
                "peer": peer,
                "reply": reply,
                "detail": detail,
                "finishedDisplay": _format_hm(finished),
            }
        )

    if last_reply is None and daemon.get("lastReplyAt"):
        last_reply = {
            "to": str(daemon.get("lastReplyTo") or ""),
            "text": "",
            "display": _format_hm(daemon.get("lastReplyAt")),
            "isGroup": False,
        }

    queue_items = _auto_reply_in_progress(base)
    for item in queue_items:
        item["avatar"] = str(avatars.get(item.get("name") or "") or "")[:500]

    # 监听判定与 /auto-reply 页保持一致：进程活着 + 没有被手动停止
    listening = (
        bool(daemon.get("alive"))
        and str(daemon.get("status") or "") != "stopped"
        and not daemon.get("manuallyStopped")
    )

    return {
        "alive": bool(daemon.get("alive")),
        "listening": bool(listening),
        "status": str(state.get("status") or daemon.get("status") or ""),
        "current": str(state.get("current") or daemon.get("current") or ""),
        "account": str(state.get("account") or daemon.get("account") or ""),
        "lastScanDisplay": _format_hm(state.get("lastScanAt") or daemon.get("lastScanAt") or ""),
        "today": {
            "sent": sent,
            "skipped": skipped,
            "failed": failed,
            "evaluated": sent + skipped + failed,
            "conversations": len(conversations),
        },
        "scan": {
            "conversationCount": int(state.get("conversationCount") or 0),
            "unreadTotal": int(state.get("unreadTotal") or 0),
        },
        "queue": {
            "count": len(queue_items),
            "items": queue_items[:8],
        },
        "recent": recent,
        "hasRecent": bool(recent),
        "lastReply": last_reply,
    }
