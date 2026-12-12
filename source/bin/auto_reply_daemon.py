#!/usr/bin/env python3
"""自动回复常驻监听，拆成两个系统：

  系统一（检测）：每 3 秒读一次会话列表，只看「未读徽章 / 预览变了」这两个列表信号
                 就把会话入队（state/auto-reply-queue.json），不打开会话、不生成、不发送，
                 所以能稳定跑在 3 秒一次；有没有会话在回复中都不影响它继续识别新消息。
  系统二（回复）：按入队时间 FIFO 逐个处理——轮到谁才现场打开会话、读最新消息与上下文，
                 并用 decide() 判定「最后一条是不是自己发的 / 是否已回过」→ 申请模型回复 →
                 限流则等 3 秒重试直到成功 → 发送 → 写入永久历史
                 （logs/auto-reply-history.jsonl）并移出队列。

和续火花/群保活共用同一个浏览器 profile，所以引入了「让路」：
  * 定时任务会先占 logs/task.run.lock，再等账号锁；
  * 本进程每次循环先看这个锁，存在就关浏览器、释放账号锁，等它跑完再重开。

单实例：state/auto-reply-daemon.lock 上 flock，抢不到直接退出。
停止：SIGTERM，或 state/auto-reply-daemon.stop 标记文件。
试运行：state/auto-reply.request.json 写 {"action": "dry-run"}，只生成不发送。
手动执行：{"action": "run"}，扫描全部会话并入队。
"""

import asyncio
import fcntl
import json
import os
import re
import signal
import sys
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path

BASE = Path.home() / "Library" / "Application Support" / "DouYinSparkFlow"
APP = BASE / "app"
sys.path.insert(0, str(APP))
sys.path.insert(0, str(BASE / "bin"))

import auto_reply as ar  # noqa: E402
from core.browser import (  # noqa: E402
    account_profile_name,
    acquire_browser_account_lock,
    get_persistent_browser_context,
    release_browser_account_lock,
)
from utils.config import get_app_settings, get_config, get_userData  # noqa: E402

STATE = BASE / "state" / "auto-reply-daemon.json"
LOCK = BASE / "state" / "auto-reply-daemon.lock"
STOP_FLAG = BASE / "state" / "auto-reply-daemon.stop"
REQUEST = BASE / "state" / "auto-reply.request.json"
RUN_LOCK = BASE / "logs" / "task.run.lock"
SEEN = BASE / "state" / "auto-reply-seen.json"
QUEUE = BASE / "state" / "auto-reply-queue.json"
HISTORY = BASE / "logs" / "auto-reply-history.jsonl"
RETRY_DELAY_SECONDS = 3
STALE_LOCK_SECONDS = 2 * 60 * 60

_should_stop = False


def log(message):
    ar.log(message)


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def write_state(**fields):
    payload = {"pid": os.getpid(), "updatedAt": now_iso()}
    try:
        existing = json.loads(STATE.read_text(encoding="utf-8"))
        if isinstance(existing, dict):
            payload = {**existing, **payload}
    except (OSError, json.JSONDecodeError):
        pass
    payload.update(fields)
    # 状态恢复正常时清掉上一次的异常提示，否则面板会一直挂着旧的报错文案
    if str(payload.get("status") or "") in {"watching", "starting", "yield", "stopped"}:
        payload["error"] = ""
    STATE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(STATE)


def run_task_active():
    """续火花/群保活是否正要使用浏览器。"""
    try:
        age = time.time() - RUN_LOCK.stat().st_mtime
    except OSError:
        return False
    return age <= STALE_LOCK_SECONDS


def load_seen():
    """返回 {账号键: {会话名: 标记}}。

    老文件是扁平的 {会话名: 标记}（单账号时代），读到就整份归给第一个启用账号，
    不丢已读记录。
    """
    try:
        data = json.loads(SEEN.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(data, dict) or not data:
        return {}
    if all(not isinstance(value, dict) for value in data.values()):
        return {(session_account_name() or "default"): dict(data)}
    return {
        str(key): (value if isinstance(value, dict) else {})
        for key, value in data.items()
    }


def save_seen(seen):
    SEEN.parent.mkdir(parents=True, exist_ok=True)
    tmp = SEEN.with_suffix(".tmp")
    tmp.write_text(json.dumps(seen, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(SEEN)


def load_queue():
    """队列条目带 account 字段；老文件没有这个字段的归给第一个启用账号。"""
    try:
        data = json.loads(QUEUE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    if not isinstance(data, list):
        return []
    default_key = ""
    for _row in get_userData(force_reload=True) or []:
        if _row.get("enabled", True):
            default_key = str(_row.get("account_ref") or _row.get("unique_id") or "")
            break
    default_key = default_key or "default"
    rows = []
    for item in data:
        if not isinstance(item, dict):
            continue
        row = dict(item)
        if not row.get("account"):
            row["account"] = default_key
        rows.append(row)
    return rows


def save_queue(queue):
    seen_names = set()
    deduped = []
    for item in queue or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "")
        if name and name in seen_names:
            continue
        seen_names.add(name)
        deduped.append(item)
    queue = deduped
    QUEUE.parent.mkdir(parents=True, exist_ok=True)
    tmp = QUEUE.with_suffix(".tmp")
    tmp.write_text(json.dumps(queue, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(QUEUE)


_last_enqueue = {}


def _cooling(name, seconds=120):
    """同一个会话 2 分钟内只入队一次：页面抖动/预览翻转不该反复触发。"""
    now = time.time()
    last = _last_enqueue.get(name) or 0
    if now - last < seconds:
        return True
    _last_enqueue[name] = now
    return False


def enqueue(queue, name, is_group, peer="", account_key=""):
    # 同一账号同一会话只排一次：之前按 (name, account) 去重，但老条目 account
    # 是空串、新条目是账号名，两边对不上就排出好几条重复。
    for item in queue:
        if item.get("name") == name:
            return False
    queue.append(
        {
            "name": name,
            "isGroup": bool(is_group),
            "peer": str(peer or "")[:200],
            "startedAt": now_iso(),
            "status": "queued",
            "attempts": 0,
            "updatedAt": now_iso(),
            "error": "",
        }
    )
    save_queue(queue)
    return True


def queue_set_status(queue, item, status, error=""):
    item["status"] = status
    item["updatedAt"] = now_iso()
    if error:
        item["error"] = str(error)[:200]
    save_queue(queue)


def append_history(record):
    HISTORY.parent.mkdir(parents=True, exist_ok=True)
    with HISTORY.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False) + "\n")


SWEEP_LIMIT = 12


def recent_enough(preview):
    """列表里的时间片段：HH:MM=今天、昨天、星期X=本周、MM-DD=更早。

    手动全量扫只补最近的会话，避免把几个月前的陌生人对话也翻出来回。
    """
    text = str(preview or "")
    if re.search(r"\d{2}-\d{2}", text):
        return False
    return True


def session_account_name():
    rows = get_userData(force_reload=True) or []
    for row in rows:
        if row.get("enabled", True):
            return str(row.get("username") or row.get("unique_id") or "")
    return ""


class BrowserSession:
    """长期持有的浏览器会话；可以被随时关掉以把 profile 让给定时任务。"""

    def __init__(self):
        self.playwright = None
        self.context = None
        self.scan_page = None  # 系统一专用：只读会话列表，永不打开会话
        self.reply_page = None  # 系统二专用：打开会话/读消息/发送，互不打架
        self.guard = None
        self.lock_path = None
        self.token = None
        self.account_name = ""

    @property
    def open(self):
        return self.context is not None and self.scan_page is not None and not self.scan_page.is_closed()

    async def ensure(self, account):
        if self.open:
            return self.scan_page, self.reply_page
        await self.release()
        self.account_name = str(account.get("username") or account.get("unique_id") or "")
        self.guard, self.lock_path, self.token = await acquire_browser_account_lock(
            account, self.account_name, wait_seconds=20
        )
        # 拿到锁之后再确认一次：定时任务可能刚好在这一刻启动
        if run_task_active():
            await self.release()
            raise RuntimeError("定时任务已启动，让出浏览器")
        config = get_config(force_reload=True) or {}
        profile_root = (config.get("persistentBrowserProfiles") or {}).get("root")
        network_mode = str((get_app_settings(force_reload=True) or {}).get("douyin_network_mode") or "direct")
        self.playwright, self.context, _ = await get_persistent_browser_context(
            account_profile_name(account), root=profile_root, network_mode=network_mode
        )
        cookies = list(account.get("cookies") or [])
        if cookies:
            await self.context.add_cookies(cookies)
        self.scan_page = self.context.pages[0] if self.context.pages else await self.context.new_page()
        await self.scan_page.goto(ar.CHAT_URL, wait_until="domcontentloaded", timeout=60000)
        await self.scan_page.wait_for_timeout(3000)
        if await self.scan_page.locator("#sub-app").count() == 0:
            raise RuntimeError("聊天页没有加载出来（可能登录态失效）")
        # 会话列表是懒加载的，刚进来高度只有一屏；等它撑开再开始扫
        await ar.wait_conversation_list(self.scan_page, tries=20, interval=400, need_expanded=True)

        # 系统二单独占一个 page：打开会话/读消息/发送都在这页进行，
        # 不再挤掉系统一的扫描视图（这正是之前「回复导航挤掉扫描」的根因）。
        # 同一 context 下的新 page 自动继承 cookie 与登录态，无需重新登录。
        self.reply_page = await self.context.new_page()
        await self.reply_page.goto(ar.CHAT_URL, wait_until="domcontentloaded", timeout=60000)
        await self.reply_page.wait_for_timeout(3000)
        if await self.reply_page.locator("#sub-app").count() == 0:
            raise RuntimeError("回复页没有加载出来（可能登录态失效）")
        # 关键：回复页的好友列表同样必须等就绪。群聊还有「切群消息 tab」的兜底，
        # 私聊没有退路——列表没渲染出来就会表现为「群能回、私聊全打不开」。
        await ar.wait_conversation_list(self.reply_page, tries=20, interval=400, need_expanded=True)
        return self.scan_page, self.reply_page

    async def release(self):
        for page in (self.scan_page, self.reply_page):
            try:
                if page is not None and not page.is_closed():
                    await page.close()
            except Exception:
                pass
        try:
            if self.context:
                await self.context.close()
        except Exception:
            pass
        try:
            if self.playwright:
                await self.playwright.stop()
        except Exception:
            pass
        self.playwright = self.context = self.scan_page = self.reply_page = None
        if self.guard is not None:
            try:
                release_browser_account_lock(self.guard, self.lock_path, self.token, self.account_name)
            except Exception:
                pass
            self.guard = self.lock_path = self.token = None


def read_request():
    try:
        data = json.loads(REQUEST.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def clear_request():
    try:
        REQUEST.unlink()
    except FileNotFoundError:
        pass


async def dry_run_once(scan_page, reply_page, cfg, state, groups, token):
    """按当前配置生成一轮，但不发送；结果写进 daemon 状态给面板看。

    scan_page 用来读会话列表（系统一视角），reply_page 用来打开会话/读消息
    （系统二视角），两条用互不相干的页，避免导航互相挤。
    """
    rows = await ar.read_conversations(scan_page, include_groups=ar.scope_includes_groups(cfg))
    results = []
    for row in rows:
        if row["unread"] <= 0:
            continue
        if not ar.scope_allows(cfg, row["name"], groups) or not ar.targets_allow(cfg, row["name"]):
            continue
        if not await ar.open_conversation(reply_page, row["name"], is_group=row["name"] in groups):
            results.append({"name": row["name"], "ok": False, "reason": "打不开会话"})
            continue
        messages = await ar.read_messages(reply_page)
        dialog = [item for item in messages if item["kind"] in {"peer", "me"}]
        context_count = len(dialog)
        should, reason, peer = ar.decide(cfg, state, row["name"], messages, groups)
        if not should:
            results.append({"name": row["name"], "ok": False, "reason": reason, "peer": peer, "context": context_count})
            continue
        try:
            replies = await ar.generate_reply(cfg, row["name"], messages, is_group=row["name"] in groups)
        except Exception as exc:  # noqa: BLE001
            results.append({"name": row["name"], "ok": False, "reason": f"生成失败：{exc}", "peer": peer})
            continue
        reply_text = "\n".join(r["text"] for r in replies) if replies else ""
        results.append({"name": row["name"], "ok": True, "peer": peer, "reply": reply_text, "replies": replies, "reason": "试运行"})
        log(f"dry-run: {row['name']} 对方「{(peer or '')[:40]}」→ 回复「{reply_text}」")
    write_state(
        dryRun={"at": now_iso(), "token": token, "rows": results},
        status="watching",
    )
    log(f"dry-run 完成：检查 {len(results)} 个会话")
    return results


def _in_queue(queue, name):
    return any(item.get("name") == name for item in queue)


# 打不开的会话记一笔：检测时先跳过，避免「入队 → 打不开 → 移出 → 又入队」空转
_OPEN_FAIL_AT = {}
# 冷却别太长：打不开多半是页面级问题（列表没就绪等），锁 5 分钟会让整个账号
# 的私聊都停摆很久。60 秒足够挡住空转，又能快速恢复。
OPEN_FAIL_COOLDOWN = 60


def _mark_open_failed(name):
    _OPEN_FAIL_AT[name] = time.time()


def _mark_open_ok(name):
    _OPEN_FAIL_AT.pop(name, None)


def _open_blocked(name):
    stamp = _OPEN_FAIL_AT.get(name)
    return stamp is not None and (time.time() - stamp) < OPEN_FAIL_COOLDOWN


# decide() 返回「不回复」但「没有真实新消息可评估」的理由：这些不入运行历史，
# 避免「我刚发的回声 / 空会话 / 已经回过」被误记成「判定不回复」。
_SKIP_NO_MESSAGE_REASONS = {
    "我发的之后没有新消息",
    "我发的之后没有文本消息",
    "没有可回复的消息",
    "不在回复范围",
    "不在监控名单",
    "这条已经回过了",
}


def _should_record_skip(reason):
    """只有「评估了一条真实新消息但判定不回复」才记运行历史。"""
    return str(reason or "") not in _SKIP_NO_MESSAGE_REASONS


def looks_like_real_chat(row):
    """互关但没聊过的好友，预览是空的或只有「关注了你」这类系统提示。

    这种人点开会话也发不出有意义的回复，列表里留着只会干扰选择。
    """
    preview = str(row.get("preview") or "").strip()
    if not preview:
        return False
    if ar.is_placeholder(preview):
        return False
    if re.search(r"(关注了你|已关注|开始聊天|打个招呼|新的朋友|暂无消息|互相关注)", preview):
        return False
    return True


async def detect_and_enqueue(
    scan_page,
    cfg,
    groups,
    seen,
    queue,
    full=False,
    sweep=False,
    account_key="",
    friend_whitelist=None,
):
    """系统一：每 3 秒读一次会话列表，把「有新的对方消息」的会话入队。

    只看列表信号（未读徽章 / 最后一条预览变了），**不打开会话**——打开会话、
    读最新上下文、判定「最后一条是不是自己发的」都是系统二的事。这样检测才能
    稳定做到 3 秒一次；靠打开会话来判断会让一轮检测跑几分钟，队列也就跟着卡住。
    """
    rows = await ar.read_conversations(scan_page, full=full, include_groups=ar.scope_includes_groups(cfg))
    # 群消息 tab 读到的就是群；把它们并入 groups 集合，后续 scope_allows / decide 才认得这些群
    detected_groups = {row["name"] for row in rows if row.get("isGroup") and row.get("name")}
    if detected_groups:
        groups.update(detected_groups)
    unread_total = sum(row["unread"] for row in rows)
    allowed = [
        row
        for row in rows
        if ar.scope_allows(cfg, row["name"], groups) and ar.targets_allow(cfg, row["name"])
    ]

    candidates = []
    if sweep:
        # 手动「立即执行」：不看未读，逐个检查最近的会话
        candidates = [row for row in allowed if recent_enough(row.get("preview"))][:SWEEP_LIMIT]
    else:
        for row in allowed:
            name = row["name"]
            previous = seen.get(name)
            unread = int(row.get("unread") or 0) > 0
            # 未读徽章在免打扰会话里可能不出现，用「最后一条预览变了」兜底
            changed = previous is not None and previous != row.get("preview")
            if unread or changed:
                candidates.append(row)

    enqueued = 0
    for row in candidates:
        if run_task_active():
            log("yield: 定时任务已启动，结束本轮检测")
            break
        name = row["name"]
        # 单会话被单独关闭：不入队（基线仍由末尾统一更新）
        if not ar.conversation_settings(cfg, name, name in groups).get("enabled", True):
            seen[name] = row["preview"]
            continue
        if _in_queue(queue, name):
            seen[name] = row["preview"]
            continue
        if _cooling(name):
            seen[name] = row["preview"]
            continue
        if _open_blocked(name):
            # 刚打不开过，先别反复入队
            seen[name] = row["preview"]
            continue
        if enqueue(
            queue,
            name,
            bool(row.get("isGroup")),
            row.get("preview") or "",
            account_key=account_key,
        ):
            enqueued += 1
            log(f"enqueue: {name} · 预览「{(row.get('preview') or '')[:40]}」")
        seen[name] = row["preview"]

    # 每轮都更新基线为「当前预览」：下次扫描只用「这期间最后一条消息有没有变」
    # 来判断有没有新消息（即用户要的「记录上次、不一样=新消息」）。用赋值而非
    # setdefault——否则基线永远是第一次见到的值，自己回复后预览变了会一直被当成
    # 「变了」反复入队。
    for row in allowed:
        seen[row["name"]] = row["preview"]
    save_seen(seen)

    if full:
        prev_names = {}
        prev_avatars = {}
        prev_account_convs = {}
        try:
            prev_state = json.loads(STATE.read_text(encoding="utf-8"))
            if isinstance(prev_state, dict):
                prev_names = prev_state.get("conversationNames") or {}
                prev_avatars = prev_state.get("conversationAvatars") or {}
                prev_account_convs = prev_state.get("accountConversations") or {}
        except (OSError, json.JSONDecodeError):
            pass
        cur_groups = [row["name"] for row in rows if row.get("isGroup")]
        whitelist = {str(n) for n in (friend_whitelist or set()) if str(n).strip()}
        cur_friends = [
            row["name"]
            for row in rows
            if not row.get("isGroup")
            and looks_like_real_chat(row)
            # 只保留「同时是好友（互关）」的：私信列表里还有陌生人、服务号，
            # 那些不该自动回复。没拿到好友名单时退回只看聊天记录。
            and (not whitelist or row["name"] in whitelist)
        ]
        # 群名跨扫描合并（只增不减）：某次群 tab 少读几个也不至于从列表里消失
        merged_groups = list(dict.fromkeys(list(prev_names.get("groups") or []) + cur_groups))
        merged_friends = [n for n in dict.fromkeys(cur_friends) if n not in merged_groups]
        merged_avatars = {**prev_avatars}
        for row in rows:
            if row.get("name") and row.get("avatar"):
                merged_avatars[row["name"]] = row["avatar"]
        # 按账号分开存一份：多账号时各自有自己的会话列表和头像
        bucket_key = account_key or "default"
        prev_bucket = dict(prev_account_convs.get(bucket_key) or {})
        bucket_groups = list(
            dict.fromkeys(list(prev_bucket.get("groups") or []) + merged_groups)
        )
        bucket_friends = [
            n
            for n in dict.fromkeys(list(prev_bucket.get("friends") or []) + merged_friends)
            if n not in bucket_groups
        ]
        bucket_avatars = dict(prev_bucket.get("avatars") or {})
        for row in rows:
            if row.get("name") and row.get("avatar"):
                bucket_avatars[row["name"]] = row["avatar"]
        prev_account_convs[bucket_key] = {
            "groups": bucket_groups,
            "friends": bucket_friends,
            "avatars": bucket_avatars,
        }
        write_state(
            status="watching",
            lastScanAt=now_iso(),
            conversationCount=len(rows),
            unreadTotal=unread_total,
            fullScan=True,
            fullScanAt=now_iso(),
            pendingCount=len(queue),
            accountKey=bucket_key,
            accountConversations=prev_account_convs,
            conversationNames={"friends": merged_friends, "groups": merged_groups},
            detectedGroups=sorted(set(merged_groups)),
            conversationAvatars=merged_avatars,
        )
    return enqueued


async def process_queue_item(reply_page, queue, cfg, state, groups):
    """系统二：按入队时间从早到晚逐个处理。

    轮到谁才现场读最新消息与上下文（不是入队时读好的），再申请模型回复；
    模型被限流就等 3 秒重试，直到成功。发送成功后写入永久历史并移出队列。
    全程在专用 reply_page 上进行，不与系统一的扫描页互相挤占。
    """
    if not queue:
        return False
    item = queue[0]
    name = item.get("name") or ""
    is_group = bool(item.get("isGroup"))
    started_at = str(item.get("startedAt") or now_iso())

    queue_set_status(queue, item, "reading")
    write_state(status="watching", current=name, pendingCount=len(queue))
    log(f"queue: 读取消息中 · {name}")

    # 列表是虚拟列表，「打不开」常常只是这一瞬间没渲染出来；重试几次再判定失败
    opened = False
    for attempt in range(3):
        if _should_stop or STOP_FLAG.exists():
            queue_set_status(queue, item, "queued")
            return True
        if await ar.open_conversation(reply_page, name, is_group=is_group):
            opened = True
            break
        log(f"retry-open: {name} 第 {attempt + 1} 次没打开会话，1 秒后重试")
        await asyncio.sleep(1)

    if opened:
        _mark_open_ok(name)
    else:
        _mark_open_failed(name)
        log(f"skip: 打不开会话 {name}")
        append_history(
            {
                "name": name,
                "isGroup": is_group,
                "startedAt": started_at,
                "finishedAt": now_iso(),
                "peerMessage": "",
                "reply": "",
                "status": "skipped",
                "detail": "打不开会话",
                "attempts": int(item.get("attempts") or 0),
            }
        )
        queue.pop(0)
        save_queue(queue)
        write_state(status="watching", current="", pendingCount=len(queue))
        return True

    # 关键：轮到它了才读最新消息与上下文
    messages = await ar.read_messages(reply_page)
    # 单会话配置叠加到全局之上（模型/提示词/关键词/语境判断/开关）
    eff = ar.conversation_settings(cfg, name, is_group)
    should, reason, peer = ar.decide(eff, state, name, messages, groups)
    if not should:
        log(f"skip: {name} · {reason}")
        # 只有「确实评估了一条真实新消息、但判定不回复」才写运行历史；
        # 没有新消息（我刚发的回声、空会话、已经回过等）不写，避免污染历史。
        if _should_record_skip(reason):
            append_history(
                {
                    "name": name,
                    "isGroup": is_group,
                    "startedAt": started_at,
                    "finishedAt": now_iso(),
                    "peerMessage": (peer or "")[:200],
                    "reply": "",
                    "status": "skipped",
                    "detail": reason,
                    "attempts": int(item.get("attempts") or 0),
                }
            )
        queue.pop(0)
        save_queue(queue)
        write_state(status="watching", current="", pendingCount=len(queue))
        return True

    queue_set_status(queue, item, "generating")
    log(f"queue: 生成回复中 · {name}")
    replies = []
    attempts = int(item.get("attempts") or 0)
    while True:
        if _should_stop or STOP_FLAG.exists():
            queue_set_status(queue, item, "queued")
            return True
        attempts += 1
        item["attempts"] = attempts
        try:
            replies = await ar.generate_reply(eff, name, messages, is_group=is_group)
            break
        except Exception as exc:  # noqa: BLE001
            if "429" in str(exc) or "限流" in str(exc):
                queue_set_status(queue, item, "retrying", str(exc))
                log(f"retry: {name} 模型限流，{RETRY_DELAY_SECONDS} 秒后重试（第 {attempts} 次）")
                await asyncio.sleep(RETRY_DELAY_SECONDS)
                continue
            log(f"error: {name} 生成失败 · {exc}")
            append_history(
                {
                    "name": name,
                    "isGroup": is_group,
                    "startedAt": started_at,
                    "finishedAt": now_iso(),
                    "peerMessage": (peer or "")[:200],
                    "reply": "",
                    "status": "failed",
                    "detail": str(exc),
                    "attempts": attempts,
                }
            )
            queue.pop(0)
            save_queue(queue)
            write_state(status="watching", current="", pendingCount=len(queue))
            return True
    if not replies:
        log(f"skip: {name} · 模型判断不需要回复")
        append_history(
            {
                "name": name,
                "isGroup": is_group,
                "startedAt": started_at,
                "finishedAt": now_iso(),
                "peerMessage": (peer or "")[:200],
                "reply": "",
                "status": "skipped",
                "detail": "模型判断不需要回复",
                "attempts": attempts,
            }
        )
        queue.pop(0)
        save_queue(queue)
        write_state(status="watching", current="", pendingCount=len(queue))
        return True

    reply = "\n".join(r["text"] for r in replies)

    queue_set_status(queue, item, "sending")
    log(f"queue: 发送中 · {name}（{len(replies)} 条）")
    sent_ok = True
    sent_details = []
    for r in replies:
        try:
            ok, detail = await ar.send_reply(reply_page, r["text"])
        except Exception as exc:  # noqa: BLE001
            ok, detail = False, str(exc)
        sent_details.append(str(detail)[:120])
        if not ok:
            sent_ok = False
        log(f"{'replied' if ok else 'failed'}: {name} · {detail}")
        await asyncio.sleep(1.2)

    finished_at = now_iso()
    ok = sent_ok
    detail = "；".join(sent_details)
    if ok:
        record = ar.conversation_record(state, name)
        count = int(record.get("count") or 0) if str(record.get("date") or "") == ar.today() else 0
        state[name] = {
            "toMessage": ar.digest(peer),
            "lastPeer": (peer or "")[:200],
            "lastReply": reply,
            "at": finished_at,
            "date": ar.today(),
            "count": count + 1,
            "detail": str(detail)[:200],
        }
        ar.bump_daily(state)
        ar.save_state(state)
        log(f"replied: {name} · 对方「{(peer or '')[:40]}」→「{reply}」")
        write_state(
            status="watching",
            current="",
            lastReplyAt=finished_at,
            lastReplyTo=name,
            repliesToday=ar.daily_count(state),
            pendingCount=len(queue) - 1,
        )
        try:
            from utils import system_notify

            system_notify.notify_auto_reply(name, peer or "", reply)
        except Exception:
            pass
    else:
        log(f"failed: {name} 未确认送达 · {detail}")

    append_history(
        {
            "name": name,
            "isGroup": is_group,
            "startedAt": started_at,
            "finishedAt": finished_at,
            "peerMessage": (peer or "")[:500],
            "reply": reply,
            "status": "sent" if ok else "failed",
            "detail": str(detail)[:200],
            "attempts": attempts,
        }
    )
    queue.pop(0)
    save_queue(queue)
    write_state(status="watching", current="", pendingCount=len(queue))
    return True


async def main():
    LOCK.parent.mkdir(parents=True, exist_ok=True)
    lock_handle = LOCK.open("w")
    try:
        fcntl.flock(lock_handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        log("daemon: 已有实例在运行，退出")
        return 0

    def on_signal(signum, _frame):
        global _should_stop
        _should_stop = True

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)

    log(f"daemon: 启动 pid={os.getpid()}")
    write_state(status="starting", startedAt=now_iso())

    # 轮询式多账号：每轮按账号顺序各跑一次，跑完就释放浏览器，
    # 任何时刻最多只占一个 profile（8GB 机器上这是唯一稳的做法）。
    sessions = {}
    seen_all = load_seen()
    last_full = {}
    last_detect = {}
    state = ar.load_state()
    groups = ar.group_names()
    last_groups_refresh = time.time()

    async def release_all():
        for session in list(sessions.values()):
            try:
                await session.release()
            except Exception:  # noqa: BLE001
                pass

    try:
        while not _should_stop:
            # 不再看全局 enabled：开关下放到每个账号（下面按账号判断）。
            if STOP_FLAG.exists():
                log("daemon: 收到停止标记，退出")
                write_state(status="stopped", reason="stopped")
                break
            if run_task_active():
                if any(getattr(s, "open", False) for s in sessions.values()):
                    log("daemon: 定时任务要跑，让出浏览器")
                await release_all()
                write_state(status="yield")
                await asyncio.sleep(3)
                continue

            accounts = [
                row
                for row in (get_userData(force_reload=True) or [])
                if row.get("enabled", True)
            ]
            active = [row for row in accounts if ar.settings_for(row).get("enabled")]
            if not active:
                # 所有账号的开关都关着：进程留着待命（省电、不占浏览器），
                # 任何一个账号重新打开就直接继续，不用重启守护进程。
                write_state(status="idle", current="")
                await asyncio.sleep(5)
                continue
            accounts = active
            if not accounts:
                write_state(status="error", error="没有启用的账号")
                await asyncio.sleep(10)
                continue

            if time.time() - last_groups_refresh > 300:
                groups = ar.group_names()
                last_groups_refresh = time.time()

            request = read_request()
            # 先删请求再执行：手动触发只跑一次，不能因为清了半天又读到旧文件而重复发送
            if request:
                clear_request()
            action = str(request.get("action") or "") if request else ""

            queue = load_queue()
            worked = False

            for account in accounts:
                if _should_stop or STOP_FLAG.exists() or run_task_active():
                    break
                cfg = ar.settings_for(account)
                if not cfg.get("enabled"):
                    continue
                account_name = str(
                    account.get("username") or account.get("unique_id") or ""
                )
                key = ar.account_key(account) or account_name or "default"
                session = sessions.get(key)
                if session is None:
                    session = sessions[key] = BrowserSession()
                try:
                    scan_page, reply_page = await session.ensure(account)
                except Exception as exc:  # noqa: BLE001
                    log(f"daemon: {account_name} 浏览器启动失败 · {exc}")
                    write_state(status="error", error=f"{account_name}: {exc}")
                    await session.release()
                    await asyncio.sleep(10)
                    continue

                acc_seen = seen_all.setdefault(key, {})
                pending = [item for item in queue if item.get("account") == key]

                if action == "dry-run":
                    await dry_run_once(
                        scan_page, reply_page, cfg, state, groups, str(request.get("token") or "")
                    )
                    write_state(
                        status="watching",
                        current="",
                        lastManualRunAt=now_iso(),
                        account=account_name,
                    )

                poll = max(2, int(cfg.get("pollSeconds") or 3))
                now_ts = time.time()
                if action == "run" or (now_ts - last_detect.get(key, 0)) >= poll:
                    try:
                        if action == "run":
                            log(f"manual: {account_name} 立即执行一轮，扫描全部会话并入队")
                        full = (action == "run") or (now_ts - last_full.get(key, 0)) > 20
                        if full:
                            last_full[key] = now_ts
                        await detect_and_enqueue(
                            scan_page,
                            cfg,
                            groups,
                            acc_seen,
                            pending,
                            full=full,
                            sweep=(action == "run"),
                            account_key=key,
                            friend_whitelist=set(account.get("friends_cache") or []),
                        )
                        last_detect[key] = now_ts
                        queue = [i for i in queue if i.get("account") != key] + pending
                        save_queue(queue)
                        save_seen(seen_all)
                        write_state(
                            status="watching",
                            current="",
                            pendingCount=len(queue),
                            lastScanAt=now_iso(),
                            account=account_name,
                        )
                        if action == "run":
                            write_state(lastManualRunAt=now_iso())
                    except Exception:  # noqa: BLE001
                        log(f"detect: {account_name} 检测异常\n" + traceback.format_exc())
                        write_state(status="error", error=f"{account_name}: 检测异常，已重建浏览器")
                        await session.release()
                        await asyncio.sleep(5)
                        continue

                pending = [item for item in queue if item.get("account") == key]
                if pending:
                    try:
                        await process_queue_item(reply_page, pending, cfg, state, groups)
                        worked = True
                    except Exception:  # noqa: BLE001
                        log(f"worker: {account_name} 队列处理异常\n" + traceback.format_exc())
                        write_state(status="error", error=f"{account_name}: 队列处理异常，已重建浏览器")
                        await session.release()
                        await asyncio.sleep(5)
                        continue
                    queue = [i for i in queue if i.get("account") != key] + pending
                    save_queue(queue)

                # 轮询式：这个账号这一轮做完就把浏览器让出去，下一个账号上位
                await session.release()

            if not worked:
                await asyncio.sleep(1)
    finally:
        await release_all()
        # 注意：此处不再删除 STOP_FLAG。停止标记是用户在 Web 端「停止监听」留下的
        # 持久意图，只有显式「启动监听」(start_auto_reply_daemon) 才清掉它；否则
        # 退出时删掉标记会导致 5 分钟后的调度器又把它拉起来。
        write_state(status="stopped", stoppedAt=now_iso())
        log("daemon: 已停止")


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main()))
    except Exception:
        log("daemon: 异常退出\n" + traceback.format_exc())
        raise
