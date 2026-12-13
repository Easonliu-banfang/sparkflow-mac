#!/usr/bin/env python3
"""群聊保活：给「群消息」里的群定期发一句话，避免 30 天不发言被踢。

独立旁路实现，不碰上游的好友续火花主链路：
  * 自己的状态文件 state/group-ping.json（每个群上次发送时间）
  * 自己的配置节 config.json -> groupPing
  * 复用上游的浏览器 profile 与账号锁，所以不会和好友任务抢浏览器

用法：
  group_ping.py                 # 按配置执行（默认每 7 天一次）
  group_ping.py --dry-run       # 只列出哪些群该发了，不发
  group_ping.py --list          # 只读扫描群列表
  group_ping.py --force         # 忽略间隔，立刻发
  group_ping.py --only "群名"    # 只处理指定群（可重复）
"""

import argparse
import asyncio
import traceback
import json
import os
import random
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

BASE = Path.home() / "Library" / "Application Support" / "DouYinSparkFlow"
APP = BASE / "app"
sys.path.insert(0, str(APP))

from core.browser import (  # noqa: E402
    CHAT_TAB_SELECTORS,
    CONVERSATION_ROW_SELECTORS,
    CONVERSATION_SCROLL_SELECTORS,
    GROUP_TAB_LABELS,
    account_profile_name,
    acquire_browser_account_lock,
    click_chat_tab,
    conversation_row_name,
    conversation_scroll_info,
    get_persistent_browser_context,
    release_browser_account_lock,
    scroll_conversation_list,
)
from core.tasks import (  # noqa: E402
    TaskRunAlreadyInProgress,
    clear_chat_input,
    confirm_message_sent,
    deliver_emoji_message,
    emoji_token_name,
    locate_chat_input,
    task_run_lock,
    type_into_chat,
)
from core import group_ping_state as gp_state  # noqa: E402
from core.account_settings import group_settings, in_window  # noqa: E402
from utils.config import get_app_settings, get_config, get_userData  # noqa: E402

STATE = BASE / "state" / "group-ping.json"
LOG = BASE / "logs" / "group-ping.log"
CHAT_URL = "https://creator.douyin.com/creator-micro/data/following/chat"
# 旧版 tab 叫「群消息」，新版筛选标签叫「群聊」；两种会话行都要认。
TAB_TEXT = GROUP_TAB_LABELS[0]
ROW_SELECTORS = CONVERSATION_ROW_SELECTORS
ROW_SELECTOR = "#sub-app [data-e2e='conversation-item'], " + ROW_SELECTORS[1]

DEFAULTS = {
    "enabled": False,
    "intervalDays": 7,
    "messageTemplate": "冒个泡～",
    "messageVariants": [],
    "groups": [],
    "windowStartHour": 10,
    "windowEndHour": 18,
    # 发送失败（含"发出去了但没确认到"）后多久才允许重试。调度器每 5 分钟
    # 唤醒一次，没有这个冷却期的话一条误判的失败会被无限重发同一句话。
    "retryCooldownMinutes": 30,
}


def log(msg):
    line = f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')} {msg}"
    if sys.stdout.isatty():
        print(line, flush=True)
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with LOG.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except OSError:
        pass


def settings():
    """全局默认值（retryCooldownMinutes 只在这里出现，不按账号配）。

    注意：这里只读 ``config["groupPing"]`` 的全局项，不读 ``accounts`` 段。
    每组账号自己的值由 ``group_settings()`` 再盖一层。
    """
    config = get_config(force_reload=True) or {}
    merged = dict(DEFAULTS)
    stored = config.get("groupPing") or {}
    for key in (
        "intervalDays",
        "messageTemplate",
        "messageVariants",
        "windowStartHour",
        "windowEndHour",
        "retryCooldownMinutes",
    ):
        if stored.get(key) is not None:
            merged[key] = stored[key]
    return merged


def account_cfg(base_cfg, group_cfg):
    """把账号自己的周期/内容盖到全局默认上，交给 due_groups / pick_message 用。"""
    merged = dict(base_cfg)
    for key in ("intervalDays", "messageVariants", "messageTemplate"):
        if group_cfg.get(key) is not None:
            merged[key] = group_cfg[key]
    return merged


def load_state(accounts=None):
    return gp_state.load_state(accounts)


def save_state(state):
    gp_state.save_state(state)


def pick_message(cfg):
    """多条内容随机选一条；没有变体时回落到固定模板。"""
    variants = [item for item in (cfg.get("messageVariants") or []) if isinstance(item, str) and item.strip()]
    if variants:
        return random.choice(variants)
    return str(cfg.get("messageTemplate") or "冒个泡～")


def message_gap_seconds():
    """同一目标连续补发之间的间隔：直接用设置里的「消息最短/最长间隔」。"""
    try:
        config = get_config(force_reload=False) or {}
        strategy = config.get("sendStrategy") or {}
        low = max(0, int(strategy.get("messageIntervalSecondsMin") or 25))
        high = max(low, int(strategy.get("messageIntervalSecondsMax") or 90))
        return random.randint(low, high)
    except Exception:  # noqa: BLE001
        return 30


def plan_messages(cfg):
    """按「发送方式」给出这次要发的消息列表。

    random：随机一条（老行为）；all：随机一条开场，其余按配置顺序全部发出。
    """
    variants = [item for item in (cfg.get("messageVariants") or []) if isinstance(item, str) and item.strip()]
    if not variants:
        return [str(cfg.get("messageTemplate") or "冒个泡～")]
    first = random.choice(variants)
    if str(cfg.get("messageMode") or "random").strip().lower() != "all":
        return [first]
    return [first] + [item for item in variants if item != first]


def in_window(cfg, now):
    """接受两种写法：dict（windowStartHour/windowEndHour）或 "10-18" 字符串。

    ``now`` 既可能是 datetime，也可能被调用方直接传成小时整数（0-23）。

    调用方传的是 ``gs.get("window")``，是字符串；老实现按 dict 取值，
    于是每轮都 TypeError，群保活从 12-08 起一直没跑。
    """
    hour = now.hour if hasattr(now, "hour") else int(now)
    if isinstance(cfg, str):
        raw = cfg.strip()
        if not raw:
            return True
        parts = [item for item in raw.replace("~", "-").replace("到", "-").split("-") if item.strip()]
        try:
            start_hour = int(parts[0].split(":")[0])
            end_hour = int(parts[1].split(":")[0]) if len(parts) > 1 else start_hour
        except (ValueError, IndexError):
            return True
        if start_hour == end_hour:
            return True
        if start_hour < end_hour:
            return start_hour <= hour < end_hour
        return hour >= start_hour or hour < end_hour
    start, end = int(cfg["windowStartHour"]), int(cfg["windowEndHour"])
    if start == end:
        return True
    if start < end:
        return start <= hour < end
    return hour >= start or hour < end


def due_groups(state, names, cfg, force):
    if force:
        return list(names)
    interval = timedelta(days=max(1, int(cfg["intervalDays"])))
    try:
        cooldown = timedelta(minutes=max(0, int(cfg.get("retryCooldownMinutes", 30))))
    except (TypeError, ValueError):
        cooldown = timedelta(minutes=30)
    now = datetime.now(timezone.utc)
    due = []
    for name in names:
        record = state.get(name) or {}
        raw = str(record.get("lastSent") or "")
        if not raw:
            # 从没成功发过：还要看上次失败的时间，避免同一条失败被每 5 分钟重发。
            if _within_cooldown(record, cooldown, now):
                continue
            due.append(name)
            continue
        try:
            last = datetime.fromisoformat(raw)
        except ValueError:
            due.append(name)
            continue
        if last.tzinfo is None:
            last = last.replace(tzinfo=timezone.utc)
        if int(cfg["intervalDays"]) <= 1:
            # 「1 天一次」按自然日算：昨天发过、今天还没发，就算到期。
            # 用 24 小时精确间隔会出现「昨天 10:37 发过，今天 10:00 还不算到期」，
            # 用户看到的就是"设了一天一次却没动"。
            last_local = last.astimezone().date()
            due_today = last_local != datetime.now().astimezone().date()
            if due_today and not _within_cooldown(record, cooldown, now):
                due.append(name)
            continue
        if now - last >= interval and not _within_cooldown(record, cooldown, now):
            due.append(name)
    return due


def _within_cooldown(record, cooldown, now):
    """True when this group failed too recently to be retried yet."""
    if not cooldown:
        return False
    raw = str((record or {}).get("lastAttempt") or "")
    if not raw:
        return False
    try:
        last_attempt = datetime.fromisoformat(raw)
    except ValueError:
        return False
    if last_attempt.tzinfo is None:
        last_attempt = last_attempt.replace(tzinfo=timezone.utc)
    return now - last_attempt < cooldown


# 标签/行/滚动容器的选择器统一来自 core.browser：抖音聊天页同时存在
# 新旧两套 DOM（旧 .semi-tabs-tab + li.semi-list-item；新筛选标签 +
# div[data-e2e="conversation-item"]），任何一套单独写死都会间歇性失效。
TAB_SELECTORS = CHAT_TAB_SELECTORS

# 新版 title 有两层，外层还含时间与续火花天数；只取纯昵称那层。
# 顺带把这一行的头像地址一起取回来（新版是 <img>，老版是背景图），
# 界面上的头像全靠它，取不到就退回首字占位。
_VISIBLE_NAMES_JS = """(args) => {
  const avatarOf = (el) => {
    const img = el.querySelector('img');
    if (img && img.src) return String(img.src);
    const box = el.querySelector("[class*='avatar'], [class*='Avatar']");
    if (box) {
      const bg = getComputedStyle(box).backgroundImage || '';
      const m = bg.match(/url\\(["']?(.*?)["']?\\)/);
      if (m && m[1]) return m[1];
    }
    return '';
  };
  const out = [];
  const seen = new Set();
  for (const selector of args.rowSelectors) {
    for (const el of document.querySelectorAll(selector)) {
      const r = el.getBoundingClientRect();
      const cs = getComputedStyle(el);
      if (!(r.width > 0 && r.height > 0) || cs.display === 'none' || cs.visibility === 'hidden') continue;
      const exact = el.querySelector('[class="conversationConversationItemtitle"]')
        || el.querySelector('[class*="item-header-name-"]')
        || el.querySelector('[class*="conversationConversationItemtitle"]');
      const label = exact ? String(exact.innerText || '').trim().split('\\n')[0].trim() : '';
      if (label && !seen.has(label)) {
        seen.add(label);
        out.push({name: label, avatar: avatarOf(el)});
      }
    }
  }
  return out;
}"""


async def click_visible_tab(page, text=None):
    """点一个可见的标签/筛选；新旧组件都试，最后用 JS 直接派发点击兜底。"""
    labels = (text,) if text else GROUP_TAB_LABELS
    return await click_chat_tab(page, labels)


async def enter_group_tab(page):
    """切到群列表。发送路径每次都要调：新开的浏览器默认停在私信 tab。"""
    # 必须传整套标签文案：旧版叫「群消息」，新版叫「群聊」。
    # 只认「群消息」会把好友会话也扫进群列表。
    # 新版标签比 #sub-app 挂载更晚，最多再等 30 秒，不能一上来就判定失败。
    for attempt in range(30):
        if await click_chat_tab(page, GROUP_TAB_LABELS):
            await page.wait_for_timeout(1800)
            return True
        if attempt == 29:
            break
        await page.wait_for_timeout(1000)
    raise RuntimeError("没找到可见的群标签/筛选（群消息或群聊），拒绝按当前列表继续")


async def visible_group_entries(page):
    """当前可见的群行：[{name, avatar}]。"""
    try:
        raw = await page.evaluate(
            _VISIBLE_NAMES_JS, {"rowSelectors": list(ROW_SELECTORS)}
        )
    except Exception:
        return []
    entries = []
    for row in raw or []:
        if not isinstance(row, dict):
            continue
        name = str(row.get("name") or "").strip()
        if not name:
            continue
        entries.append({"name": name, "avatar": str(row.get("avatar") or "").strip()})
    return entries


async def visible_group_names(page):
    return [row["name"] for row in await visible_group_entries(page)]


async def wait_group_list(page, tries=60, interval=500):
    """等会话列表把第一批行渲染出来；改版后挂载更慢，给足 30 秒。"""
    for _ in range(tries):
        if await visible_group_names(page):
            return True
        await page.wait_for_timeout(interval)
    return False


async def scroll_group_list_next(page, position):
    """往下滚一屏；返回新的滚动位置，滚到底且高度不再增长时返回 None。"""
    info = await conversation_scroll_info(page)
    if not info or not info.get("ch"):
        return None
    total, view = info["sh"], info["ch"]
    if position >= total:
        await scroll_conversation_list(page, total)
        await page.wait_for_timeout(500)
        grown = await conversation_scroll_info(page)
        if not grown or grown["sh"] <= total + 2:
            return None  # 真到底了
        return total
    position += max(1, int(view * 0.85))
    await scroll_conversation_list(page, position)
    await page.wait_for_timeout(220)
    return position


async def scan_group_entries(page):
    """扫一遍群列表，返回 ``(names, avatars)``。

    avatars 是 ``{群名: 头像地址}``；地址可能是 blob:/data: 这类不能跨进程
    复用的值，调用方写进 state 前会自己过滤，这里不做判断。
    """
    await enter_group_tab(page)
    if not await wait_group_list(page):
        raise RuntimeError("群消息列表没有加载出来（登录态失效或页面结构变了）")
    names = []
    avatars = {}
    position = 0
    for _ in range(30):
        for row in await visible_group_entries(page):
            label = row["name"]
            if label not in names:
                names.append(label)
            if row["avatar"]:
                avatars.setdefault(label, row["avatar"])
        nxt = await scroll_group_list_next(page, position)
        if nxt is None:
            break
        position = nxt
    await scroll_conversation_list(page, 0)
    await page.wait_for_timeout(250)
    return names, avatars


async def scan_group_names(page):
    names, _ = await scan_group_entries(page)
    return names


def merge_group_avatars(bucket, avatars):
    """把这次扫到的群头像并进这个账号状态桶的 ``_avatars``。

    blob:/data: 是页面内的临时地址，换个进程就打不开，写进去等于污染缓存；
    只留 http(s)。已存在的好地址不会被这次的空值覆盖（有的行头像懒加载
    还没画出来），下次扫到更好的再换。
    """
    merged = dict(bucket.get("_avatars") or {})
    for name, url in (avatars or {}).items():
        name = str(name or "").strip()
        url = str(url or "").strip()
        if not name or not url.lower().startswith(("http://", "https://")):
            continue
        merged[name] = url
    bucket["_avatars"] = merged
    return merged


async def open_group(page, name):
    # 关键：每次都先切群 tab。旧代码只在 scan_group_names 里切过一次，
    # 但发送时浏览器是重开的（tab 已回到私信），所以永远找不到群。
    await enter_group_tab(page)
    if not await wait_group_list(page):
        return False
    position = 0
    for _ in range(30):
        for selector in ROW_SELECTORS:
            rows = await page.locator(selector).all()
            for row in rows:
                try:
                    if not await row.is_visible():
                        continue
                    label = await conversation_row_name(row)
                except Exception:
                    continue
                if label == name:
                    await row.click(timeout=8000)
                    await page.wait_for_timeout(2500)
                    return True
        nxt = await scroll_group_list_next(page, position)
        if nxt is None:
            break
        position = nxt
    return False


async def send_one(page, name, message):
    if not await open_group(page, name):
        seen = await visible_group_names(page)
        hint = f"（当前列表：{'、'.join(seen[:5]) or '空'}）"
        return False, f"群列表里没找到这个群{hint}"
    try:
        chat_input, selector = await locate_chat_input(page)
    except Exception as exc:
        return False, f"找不到输入框: {exc}"

    # 整条就是 [表情名] 时走表情：抖音的表情是「点一下立刻发出去」的贴纸，
    # 不进输入框，所以不能按文字去敲。和好友续火花用的是同一套实现。
    emoji_name = emoji_token_name(message)
    if emoji_name:
        try:
            return await deliver_emoji_message(
                page,
                chat_input,
                emoji_name,
                account_name="",
                target_name=name,
            )
        except Exception as exc:
            return False, f"发送表情异常: {exc}"

    try:
        # 先清空：输入框里可能留着上一次失败时的草稿，直接叠加会发错内容。
        await clear_chat_input(chat_input)
        lines = message.split("\n")
        accumulated = ""
        for index, line in enumerate(lines):
            accumulated = line if index == 0 else accumulated + "\n" + line
            await type_into_chat(
                page, chat_input, line, append=index > 0, expect=accumulated
            )
            if index < len(lines) - 1:
                await chat_input.press("Shift+Enter")
        await chat_input.press("Enter")
        ok, detail = await confirm_message_sent(page, chat_input, message)
        return bool(ok), detail
    except Exception as exc:
        return False, f"发送异常: {exc}"


def current_time():
    raw = os.getenv("SPARKFLOW_GROUP_NOW", "").strip()
    if raw:
        for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S"):
            try:
                return datetime.strptime(raw, fmt)
            except ValueError:
                continue
    return datetime.now()


def _account_label(account):
    return str(account.get("username") or account.get("unique_id") or "未命名账号")


def _select_accounts(args, all_accounts):
    """本次要处理的账号：默认全部启用的账号，--account 可以只挑其中几个。"""
    accounts = [
        row for row in (all_accounts or []) if row.get("enabled", True) and gp_state.account_key(row)
    ]
    if args.account:
        wanted = {str(item).strip() for item in args.account if str(item).strip()}
        accounts = [
            row
            for row in accounts
            if gp_state.account_key(row) in wanted or _account_label(row) in wanted
        ]
    return accounts


async def _scan_account(account, args, state):
    """只读扫描一个账号的群列表，写进它自己的状态桶。"""

    async def scan(page):
        return await scan_group_entries(page)

    names, avatars = await with_browser(account, scan, args.lock_wait)
    log(f"群列表[{_account_label(account)}]（{len(names)}）: " + "、".join(names))
    if names:
        # 扫描结果要写回 state，否则「重新扫描群聊」点完界面上还是旧列表
        target = gp_state.bucket(state, account)
        target["_names"] = names
        merge_group_avatars(target, avatars)
        save_state(state)
    return names


_LOGIN_DEAD_CATEGORIES = {
    "login_required",
    "protocol_login_required",
    "browser_login_required",
    "expired_cookies",
    "missing_cookies",
    "login_verification_pending",
    "friend_list_unavailable",
    "page_crashed",
}


def _login_blocked(account):
    if not isinstance(account, dict):
        return False
    if account.get("patrol_login_failure"):
        return True
    verification = dict(account.get("login_verification") or {})
    if str(verification.get("state") or "") == "login_required":
        return True
    failure = dict(account.get("account_failure") or {})
    if str(failure.get("category") or "") in _LOGIN_DEAD_CATEGORIES:
        return True
    health = dict(account.get("account_health") or {})
    if health.get("healthy") is False and str(health.get("category") or "") in _LOGIN_DEAD_CATEGORIES:
        return True
    return False


async def run(args):
    cfg = settings()
    config = get_config(force_reload=True) or {}
    all_accounts = list(get_userData(force_reload=True) or [])
    accounts = _select_accounts(args, all_accounts)
    # 登录明显失效的账号直接跳过：每 5 分钟开一次浏览器去登录页毫无意义，
    # 还容易加重风控。重新扫码后这些记录会被清掉，自动恢复。
    alive = []
    for account in accounts:
        if _login_blocked(account):
            # 掉登录时绝不开浏览器：直接记一条失败，等重新扫码后自动恢复。
            label = _account_label(account)
            log(f"failed: {label} 登录态已失效，未打开浏览器（等重新扫码）")
            try:
                from utils import system_notify

                system_notify.notify_group_result(
                    label, False, message="", detail="登录态已失效，未执行群保活"
                )
            except Exception:  # noqa: BLE001 - 通知失败不影响结论
                pass
            continue
        alive.append(account)
    accounts = alive
    if not accounts:
        log("skip: 没有可执行的账号")
        return 0

    # 旧版扁平状态整份归给第一个启用账号，所以这里必须带账号列表去读。
    state = load_state(all_accounts)
    now = current_time()

    # 只读扫描模式：每个账号各扫各的
    if args.list_only:
        for account in accounts:
            try:
                await _scan_account(account, args, state)
            except Exception as exc:  # noqa: BLE001 - 一个账号失败不该拖垮其他账号
                log(f"error: 扫描 {_account_label(account)} 的群列表失败：{exc}")
        return 0

    # 先按上次扫描结果判断哪些账号真的该发：都没到期就直接退出，
    # 不占运行锁（调度器每 5 分钟调用一次，不能每次都闪一下「任务运行中」）。
    plan = []
    for index, account in enumerate(accounts):
        label = _account_label(account)
        gs = group_settings(config, account, index=index)
        if not gs["enabled"] and not args.force:
            log(f"skip: {label} 未启用群保活")
            continue
        if not args.force and not in_window(gs.get("window"), now.hour):
            log(f"skip: {label} 不在它的群保活时段 {gs.get('window')}")
            continue
        acfg = account_cfg(cfg, gs)
        bucket = gp_state.bucket(state, account, create=False)
        # 勾了哪些就发哪些；一个没勾就是一个都不发（不再回落到「全部」）。
        allow = set(gs["groups"])
        cached = [name for name in gp_state.group_names(bucket) if name in allow]
        if cached and not args.force and not args.only:
            if not due_groups(bucket, cached, acfg, args.force):
                log(f"skip: {label} 的 {len(cached)} 个群都还没到 {acfg['intervalDays']} 天")
                continue
        plan.append((account, gs, acfg, bucket))

    if not plan:
        log("skip: 没有需要保活的账号")
        return 0

    # 先占运行锁再扫描：「执行进度」靠这把锁判断任务是否在跑，
    # 而打开浏览器读群列表要十几秒，不能等扫完才亮起来。
    lock = task_run_lock()
    try:
        lock.__enter__()
    except TaskRunAlreadyInProgress:
        log("skip: 已有发送任务正在运行，本次群保活跳过")
        return 0
    log(
        f"start: 群聊保活任务启动{'（强制发送）' if args.force else ''}，"
        f"待处理账号 {len(plan)} 个：" + "、".join(_account_label(a) for a, _, _, _ in plan)
    )
    try:
        for account, gs, acfg, bucket in plan:
            try:
                await _run_locked(args, account, gs, acfg, state, bucket)
            except Exception as exc:  # noqa: BLE001 - 单个账号失败继续下一个
                log(f"error: {_account_label(account)} 的群保活失败：{exc}")
        return 0
    finally:
        try:
            lock.__exit__(None, None, None)
        except Exception:
            pass


async def _run_locked(args, account, gs, cfg, state, bucket):
    """单个账号的流程：一次浏览器会话里扫描 + 逐群发送。

    旧实现扫描用一次 with_browser()，每个群发送又各开一次。新开的浏览器
    一律停在默认「私信」tab，open_group 自然找不到群 —— 这就是日志里
    「群列表里没找到这个群」时好时坏的根因（偶尔抖音记住了上次 tab 才成功）。
    现在整轮共用一个 page，tab 状态连续，也省掉每群 5~6 秒的冷启动。
    """
    label = _account_label(account)

    async def action(page):
        names, avatars = await scan_group_entries(page)
        if names:
            bucket["_names"] = names
            merge_group_avatars(bucket, avatars)
            save_state(state)
        if args.only:
            wanted = set(args.only)
            names = [n for n in names if n in wanted]
        # 没勾选任何群 = 这个账号不发（空列表不再等于「全部群」）
        allow = set(gs["groups"])
        names = [n for n in names if n in allow]
        if not names:
            log(f"skip: {label} 没有勾选要保活的群")
            return
        targets = due_groups(bucket, names, cfg, args.force)
        if not targets:
            log(f"skip: {label} 的 {len(names)} 个群都还没到 {cfg['intervalDays']} 天")
            return

        plan = plan_messages(cfg)
        message = plan[0]
        log(f"待发送群[{label}]（{len(targets)}）: " + "、".join(targets))
        if args.dry_run:
            log(f"dry-run: 会给上面这些群发送「{message}」")
            return

        sent, failed = [], []
        for name in targets:
            log(f"send: [{label}] 打开群会话 {name}")
            ok, detail = await send_one(page, name, message)
            if ok:
                sent.append(name)
                bucket[name] = {
                    "lastSent": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    "message": message,
                    "detail": str(detail)[:200],
                }
                save_state(state)
                log(f"sent: [{label}] {name} -> {message}（{str(detail)[:80]}）")
                try:
                    from utils import system_notify

                    system_notify.notify_group_result(name, True, message=message, detail=str(detail))
                except Exception:
                    pass
                # 「全部发送」：第一条成功后，按设置里的消息间隔把剩下的补发到同一个群
                for extra in plan[1:]:
                    gap = message_gap_seconds()
                    log(f"wait: [{label}] {name} 下一条消息等 {gap}s")
                    await asyncio.sleep(gap)
                    log(f"send: [{label}] {name} 补发「{extra}」")
                    ok_extra, detail_extra = await send_one(page, name, extra)
                    log(
                        f"{'sent' if ok_extra else 'failed'}: [{label}] {name} -> {extra}"
                        f"（{str(detail_extra)[:80]}）"
                    )
            else:
                failed.append(name)
                # 记下这次尝试：没有它，一条"其实发出去了但没确认到"的失败会被
                # 调度器每 5 分钟重发同一句话，直到有一天确认成功为止。
                record = dict(bucket.get(name) or {})
                record["lastAttempt"] = datetime.now(timezone.utc).isoformat(
                    timespec="seconds"
                )
                record["lastError"] = str(detail)[:200]
                record["attemptCount"] = int(record.get("attemptCount") or 0) + 1
                bucket[name] = record
                save_state(state)
                log(f"failed: [{label}] {name} -> {detail}")
                try:
                    from utils import system_notify

                    system_notify.notify_group_result(name, False, detail=str(detail))
                except Exception:
                    pass
        log(f"done[{label}]: 成功 {len(sent)}，失败 {len(failed)}")
        try:
            from utils import system_notify

            system_notify.notify_group_ping(sent, failed)
        except Exception:
            pass

    await with_browser(account, action, args.lock_wait)
    return 0


async def with_browser(account, action, lock_wait=600):
    """拿账号锁 + 持久化 profile，跑一次 action(page)。"""
    name = account.get("username") or account.get("unique_id") or ""
    config = get_config(force_reload=True) or {}
    profile_root = (config.get("persistentBrowserProfiles") or {}).get("root")
    network_mode = str((get_app_settings(force_reload=True) or {}).get("douyin_network_mode") or "direct")
    guard, lock_path, token = await acquire_browser_account_lock(
        account, name, wait_seconds=lock_wait
    )
    playwright = context = None
    try:
        playwright, context, _ = await get_persistent_browser_context(
            account_profile_name(account), root=profile_root, network_mode=network_mode
        )
        cookies = list(account.get("cookies") or [])
        if cookies:
            await context.add_cookies(cookies)
        page = context.pages[0] if context.pages else await context.new_page()
        await page.goto(CHAT_URL, wait_until="domcontentloaded", timeout=60000)
        # 聊天页是懒加载的：固定 sleep 4 秒经常还没挂载 #sub-app，旧代码直接
        # 抛「登录态失效」，把慢加载误报成掉登录。改成轮询等待，并区分掉登录。
        ready = False
        for _ in range(20):
            if await page.locator("#sub-app").count():
                ready = True
                break
            await page.wait_for_timeout(500)
        if not ready:
            url = ""
            try:
                url = str(page.url or "")
            except Exception:
                pass
            if "login" in url.lower() or "passport" in url.lower():
                raise RuntimeError(f"抖音要求重新登录（当前跳到 {url[:120]}），请在「账号与登录」里重新扫码并做完短信验证")
            raise RuntimeError(f"聊天页 10 秒内没加载出来（当前地址 {url[:120] or '未知'}）")
        return await action(page)
    finally:
        try:
            if context:
                await context.close()
        except Exception:
            pass
        try:
            if playwright:
                await playwright.stop()
        except Exception:
            pass
        release_browser_account_lock(guard, lock_path, token, name)


def main():
    parser = argparse.ArgumentParser(description="群聊保活")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--list", dest="list_only", action="store_true")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--only", action="append", default=None)
    parser.add_argument(
        "--account",
        action="append",
        default=None,
        help="只处理指定账号（account_ref 或 unique_id 或昵称，可重复）",
    )
    parser.add_argument("--lock-wait", type=int, default=600, help="等待账号锁的秒数")
    args = parser.parse_args()
    try:
        return asyncio.run(run(args))
    except Exception:
        # 以前这里异常只打到 stderr，UI 用后台启动时会被丢掉，表现为「点了没反应」。
        log("error: 群保活执行失败\n" + traceback.format_exc())
        raise


if __name__ == "__main__":
    sys.exit(main())
