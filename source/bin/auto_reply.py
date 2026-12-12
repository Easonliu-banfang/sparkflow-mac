#!/usr/bin/env python3
"""自动回复：检查未读会话 → 让 AI 生成回复 → 用现有发送链路发出去。

设计约束：
  * 复用上游的持久化浏览器 profile、账号锁与发送确认逻辑，不另写一套发送。
  * 与好友续火花/群保活共用 task_run_lock，避免抢同一个浏览器。
  * 只处理「最后一条是对方发的」会话；已经回过的不重复回。
  * 默认关闭，必须显式在面板里开启；支持 --dry-run 只生成不发送。

用法：
  auto_reply.py                # 按配置执行一轮
  auto_reply.py --dry-run      # 只生成回复，不发送
  auto_reply.py --list         # 只读：列出未读会话与最后一条对方消息
  auto_reply.py --force        # 忽略时间间隔与静默时段（面板「立即回复一轮」用）
  auto_reply.py --only "昵称"   # 只处理指定会话
"""

import argparse
import asyncio
import hashlib
import json
import os
import re
import sys
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path

BASE = Path.home() / "Library" / "Application Support" / "DouYinSparkFlow"
APP = BASE / "app"
sys.path.insert(0, str(APP))

import httpx  # noqa: E402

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
    confirm_message_sent,
    locate_chat_input,
    task_run_lock,
)
from utils.config import get_app_settings, get_config, get_userData  # noqa: E402

STATE = BASE / "state" / "auto-reply.json"
LOG = BASE / "logs" / "auto-reply.log"
CHAT_URL = "https://creator.douyin.com/creator-micro/data/following/chat"
# 群聊在抖音聊天页独立的标签/筛选下，好友列表里看不到，必须切过去才读得到。
# 旧版叫「群消息」，新版筛选标签叫「群聊」。
GROUP_TAB_TEXT = GROUP_TAB_LABELS[0]

DEFAULTS = {
    "enabled": False,
    "scope": "friends",  # friends | groups | both
    "targets": [],
    "systemPrompt": (
        "你在替机主回复抖音私信。要求：中文，口语，一到两句，不超过 {maxChars} 字；"
        "不暴露自己是 AI 或自动程序，不提「自动」「机器人」；不承诺具体时间、金额、见面；"
        "遇到借钱、转账、验证码、隐私、约见这类事，只回一句「我看看，晚点回你」；"
        "不发表情包、不加链接、不重复对方原话。"
    ),
    "maxChars": 60,
    "signature": "",
    "historyMessages": 50,
    "baseUrl": "https://token.sensenova.cn/v1",
    "model": "deepseek-v4-flash",
    "maxTokens": 400,
    "apiKey": "",
    "pollSeconds": 3,
    "ignoreKeywords": ["转账", "借钱", "借我", "验证码", "银行卡", "密码", "身份证", "支付宝", "微信支付"],
    "maxConversationsPerRun": 6,
    # 多条回复：让模型基于完整上下文自行决定发几条、每条回谁（或统一回）
    "multiReply": True,
    "maxReplies": 4,
    # 群里只在被 @ 时回复（识别「@你的昵称」）
    "replyOnlyWhenMentioned": False,
    # 群聊语境策略：smart=只回"对你说的/接着你说的"，all=所有新消息都回
    "groupReplyPolicy": "smart",
}

# 非文本消息在列表里的占位，遇到就跳过
PLACEHOLDER_PATTERNS = (
    re.compile(r"^\[[^\]]+\]$"),
    re.compile(r"^你收到一条新类型消息"),
    re.compile(r"^\[图片\]|^\[表情\]|^\[语音\]|^\[视频\]|^\[分享"),
)

_ROW_JS = r"""() => {
    const rowSelectors = ["[data-e2e='conversation-item']", "#sub-app [class*='conversationConversationItemwrapper']", "#sub-app li[role='listitem']:has([class*='item-header-name-'])", "#sub-app li.semi-list-item:has([class*='item-header-name-'])"];
    const seen = new Set();
    const rows = [];
    for (const selector of rowSelectors) {
        for (const el of document.querySelectorAll(selector)) {
            if (seen.has(el)) continue;
            const r = el.getBoundingClientRect();
            if (r.width <= 0 || r.height <= 0) continue;
            seen.add(el);
            rows.push(el);
        }
    }
    const out = [];
    for (const el of rows) {
        let name = "";
        const exact = el.querySelector('[class="conversationConversationItemtitle"]')
            || el.querySelector("[class*='item-header-name-']")
            || el.querySelector("[class*='conversationConversationItemtitle']");
        if (exact) name = String(exact.innerText || "").trim().split('\n')[0].trim();
        if (!name) continue;
        // 未读：semi-badge 里有数字
        let unread = 0;
        for (const badge of el.querySelectorAll(".semi-badge, [class*='badge']")) {
            const text = String(badge.innerText || "").trim();
            const r = badge.getBoundingClientRect();
            if (r.width > 0 && /^\d+$/.test(text)) unread = Math.max(unread, parseInt(text, 10));
        }
        // 预览必须按结构取：新版行内最后一行是「未读数角标」或系统提示，
        // 直接 slice(-1) 会拿到「11」「你收到一条新类型消息…」，被当成新消息反复入队。
        let previewText = "";
        const descLeft = el.querySelector("[class*='ConversationItemDescleft']");
        if (descLeft) previewText = String(descLeft.innerText || "");
        if (!previewText.trim()) {
            const desc = el.querySelector("[class*='ConversationItemDescwrapper']");
            if (desc) {
                const clone = desc.cloneNode(true);
                clone.querySelectorAll(
                    "[class*='unreadCountBadge'], [class*='ConversationItemHintHint'], .semi-badge"
                ).forEach((node) => node.remove());
                previewText = String(clone.innerText || "");
            }
        }
        let preview = previewText.replace(/\s+/g, " ").trim().slice(0, 60);
        // 纯表情/系统提示被清掉后会变空：给个稳定占位，否则空串会让「预览变了」
        // 的判断永远成立，反复入队。
        if (!preview) preview = "（无文本预览）";
        // 头像：优先取行内 <img>，其次取背景图。取不到就留空，前端用首字母头像兜底。
        let avatar = "";
        const img = el.querySelector("img");
        if (img) avatar = String(img.currentSrc || img.src || img.getAttribute("src") || "").trim();
        if (!avatar) {
            for (const node of el.querySelectorAll("[style*='background-image'], [style*='backgroundImage']")) {
                const bg = String(node.style.backgroundImage || "");
                const m = bg.match(/url\(["']?(.*?)["']?\)/);
                if (m && m[1]) { avatar = m[1].trim(); break; }
            }
        }
        // 诊断用：把整行的「子节点类名 + 文本」也带上，供适配时看真实结构
        const parts = [];
        for (const child of el.querySelectorAll("div, span, p")) {
            const cls = String(child.className || "");
            if (!cls) continue;
            const text = String(child.innerText || "").trim().replace(/\s+/g, " ").slice(0, 40);
            if (!text) continue;
            parts.push(cls + " => " + text);
        }
        out.push({
            name,
            unread,
            preview: preview.slice(0, 60),
            avatar: avatar.slice(0, 500),
            parts: parts.slice(0, 12),
        });
    }
    return out;
}"""

_MESSAGES_JS = r"""() => {
    // 虚拟列表会为每条消息额外渲染一个 box-item-message-* 的镜像节点，
    // 它不带 is-me，直接参与判断会把「自己发的」误判成对方发的。
    const rows = Array.from(document.querySelectorAll("[class*='box-item-']")).filter(el => {
        const cls = String(el.className || "");
        const r = el.getBoundingClientRect();
        return r.width > 0 && r.height > 0 && !cls.includes("box-item-message-");
    });
    const out = [];
    // 群聊里昵称是**独立一行**（box-item-nickname-*），不在消息行内部，
    // 所以要按顺序记住最近一个昵称，挂到后面的消息上。
    let lastNick = "";
    for (const el of rows.slice(-80)) {
        const cls = String(el.className || "");
        if (cls.includes("nickname-")) {
            const nickText = String(el.innerText || "").trim();
            if (nickText) lastNick = nickText;
            continue;
        }
        if (cls.includes("time-")) {
            out.push({ kind: "time", text: String(el.innerText || "").trim() });
            continue;
        }
        const pre = el.querySelector("pre, [class*='text-']");
        const text = String(pre?.innerText || el.innerText || "").trim();
        const nick = el.querySelector("[class*='item-nickname-'], [class*='nickname']");
        const sender = String(nick?.innerText || "").trim() || lastNick;
        out.push({ kind: cls.includes("is-me") ? "me" : "peer", text, sender });
    }
    return out.filter(item => item.kind === "time" || item.text);
}"""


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
    config = get_config(force_reload=True) or {}
    merged = dict(DEFAULTS)
    merged.update({k: v for k, v in (config.get("autoReply") or {}).items() if v is not None})
    return merged


def account_key(account) -> str:
    """账号的稳定键：account_ref 优先，退回 unique_id。和别处保持一致。"""
    row = account or {}
    return str(row.get("account_ref") or row.get("unique_id") or "").strip()


def account_bucket(config, account) -> dict:
    """config.autoReply.accounts[key] 里这个账号的覆盖项（可能是空字典）。"""
    stored = (config or {}).get("autoReply") or {}
    accounts = stored.get("accounts")
    key = account_key(account)
    if not key or not isinstance(accounts, dict):
        return {}
    entry = accounts.get(key)
    return dict(entry) if isinstance(entry, dict) else {}


def settings_for(account):
    """这个账号实际生效的自动回复配置：全局默认 + 账号覆盖（含会话配置）。

    账号没配过任何东西时直接继承全局——老配置零迁移，新增账号也立刻能用。
    """
    config = get_config(force_reload=True) or {}
    merged = dict(DEFAULTS)
    merged.update(
        {
            k: v
            for k, v in (config.get("autoReply") or {}).items()
            if v is not None and k != "accounts"
        }
    )
    bucket = account_bucket(config, account)
    for key, value in bucket.items():
        if value is not None:
            merged[key] = value
    # 账号级开关同样「只有显式 True 才算开」：没配过的账号不参与轮询，
    # 否则一个登录已失效的账号会被拉起来每轮报错。
    merged["enabled"] = bucket.get("enabled") is True
    return merged


def load_state():
    try:
        data = json.loads(STATE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def save_state(state):
    STATE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(STATE)


def today():
    return datetime.now().strftime("%Y-%m-%d")


def digest(text):
    return hashlib.sha1(str(text or "").strip().encode("utf-8")).hexdigest()[:16]


def is_placeholder(text):
    value = str(text or "").strip()
    if not value:
        return True
    return any(pattern.search(value) for pattern in PLACEHOLDER_PATTERNS)


def scope_allows(cfg, name, groups):
    scope = str(cfg.get("scope") or "friends")
    if name in groups:
        return scope in {"groups", "both"}
    return scope in {"friends", "both"}


def scope_includes_groups(cfg):
    """scope 是否包含群聊（groups / both）。检测时据此决定是否去读「群消息」tab。"""
    return str(cfg.get("scope") or "friends") in {"groups", "both"}


def targets_allow(cfg, name):
    targets = [item for item in (cfg.get("targets") or []) if isinstance(item, str) and item.strip()]
    return not targets or name in targets


def resolve_system_prompt(cfg, name, is_group=False):
    """按「全局 → 类型默认 → 单会话覆盖」三级级联，取这次会话该用的系统提示词。

    每个人、每个群都可以有自己的一套话术，优先级从高到低：
      1. groupPrompts / friendPrompts 里的**单会话专属**提示词；
      2. 「群聊默认 / 私信默认」提示词；
      3. 全局 systemPrompt 兜底。

    单会话提示词里可以写 {{base}}，表示把父级提示词（类型默认，没有则全局）
    原样嵌进来——这样既能整段替换，也能在全局人设上加一句针对这个人的要求。
    """
    bucket = cfg.get("groupPrompts" if is_group else "friendPrompts") or {}
    entry = bucket.get(name) if isinstance(bucket, dict) else None
    own = str((entry or {}).get("systemPrompt") or "").strip() if isinstance(entry, dict) else ""
    typed = str(cfg.get("groupSystemPrompt" if is_group else "friendSystemPrompt") or "").strip()
    parent = typed or str(cfg.get("systemPrompt") or DEFAULTS["systemPrompt"] or "")
    if own:
        return own.replace("{{base}}", parent) if "{{base}}" in own else own
    return parent


def conversation_settings(cfg, name, is_group=False):
    """把「单会话配置」叠加到全局配置上，得到这次会话实际生效的配置。

    设计原则：全局配置是**默认值**，单会话只覆盖它自己显式设置过的字段，没设的
    继续沿用全局。这样既能给某个群/某个人单独换模型、换话术、换安全关键词、
    单独开关，又不会因为漏填而把全局默认丢掉。

    提示词复用 resolve_system_prompt 的三级级联：把单会话提示词塞进对应的
    groupPrompts / friendPrompts 桶里，于是 {{base}} 展开、默认提示词回退这些
    现成逻辑全部照旧，不用另写一套。
    """
    base = dict(cfg)
    configs = cfg.get("conversationConfigs")
    entry = configs.get(name) if isinstance(configs, dict) else None
    if not isinstance(entry, dict):
        # 默认全不勾选：没单独打开过的会话一律不自动回复
        base["enabled"] = False
        return base

    # 开关：只有显式 enabled=True 才算开。老配置里只有模型/提示词、没有 enabled
    # 字段的那些，默认按「关」处理，否则会出现「开关是关的却还在回复」。
    base["enabled"] = entry.get("enabled") is True
    # 模型
    model = str(entry.get("model") or "").strip()
    if model:
        base["model"] = model
    # 安全规则：只有填了关键词才覆盖；留空 = 沿用默认关键词（与提示词一致）
    kw = entry.get("ignoreKeywords")
    if isinstance(kw, list):
        cleaned = [str(x) for x in kw if str(x).strip()]
        if cleaned:
            base["ignoreKeywords"] = cleaned
    # 语境判断：只有群聊有意义
    policy = str(entry.get("groupReplyPolicy") or "").strip()
    if is_group and policy in {"smart", "all"}:
        base["groupReplyPolicy"] = policy
    # 提示词：塞进桶里，交给 resolve_system_prompt 处理 {{base}} 与回退
    own = str(entry.get("systemPrompt") or "").strip()
    if own:
        bucket_key = "groupPrompts" if is_group else "friendPrompts"
        bucket = dict(base.get(bucket_key) or {})
        bucket[name] = {"systemPrompt": own}
        base[bucket_key] = bucket
    return base


def daily_count(state):
    record = state.get("_daily") or {}
    if str(record.get("date") or "") != today():
        return 0
    try:
        return int(record.get("count") or 0)
    except (TypeError, ValueError):
        return 0


def bump_daily(state):
    record = state.get("_daily") or {}
    count = daily_count(state)
    state["_daily"] = {"date": today(), "count": count + 1}


def conversation_record(state, name):
    record = state.get(name)
    return record if isinstance(record, dict) else {}


def self_names():
    """机主自己的昵称（可能多个账号），用来识别别人 @ 我。"""
    names = []
    try:
        for row in get_userData(force_reload=True) or []:
            if not row.get("enabled", True):
                continue
            for key in ("username", "unique_id"):
                value = str(row.get(key) or "").strip()
                if value and value not in names:
                    names.append(value)
    except Exception:  # noqa: BLE001 - 读不到账号就当没有昵称
        pass
    return names


def find_self_mention(text, names):
    """在文本里找「@昵称」，返回命中的那段原文（含 @ 和可选空格），没有则返回空串。"""
    raw = str(text or "")
    if "@" not in raw:
        return ""
    for name in names:
        if not name:
            continue
        match = re.search(r"@\s*" + re.escape(name), raw)
        if match:
            return match.group(0)
    return ""


def strip_self_mention(text, token):
    """只在开头剥掉 @昵称；出现在句子中间的不动（否则会把语义改坏）。"""
    raw = str(text or "")
    if not token:
        return raw.strip()
    body = raw.lstrip()
    if body.startswith(token):
        cleaned = body[len(token):].strip()
        return cleaned or raw.strip()
    return raw.strip()


def annotate_mentions(messages, names=None):
    """给消息打上 mentioned 标记，并把 @昵称 从正文里剥掉（原文留在 raw）。

    抖音网页版没有真正的 @ 提及交互，别人在 App 里 @ 你，到了网页端就是
    纯文本「@昵称 内容」，所以这里用昵称精确匹配，不依赖 DOM 结构。
    """
    names = self_names() if names is None else names
    if not names:
        return messages
    for item in messages:
        if item.get("kind") != "peer":
            continue
        token = find_self_mention(item.get("text"), names)
        if not token:
            continue
        item["mentioned"] = True
        item["raw"] = str(item.get("text") or "")
        item["text"] = strip_self_mention(item.get("text"), token)
    return messages


def decide(cfg, state, name, messages, groups, now=None):
    """返回 (是否回复, 原因, 待回复的对方文本)。

    判定基准不是「最后一条消息」，而是：
      * 找到「我发的最后一条消息」；
      * 从它往后，取第一条（最新的）对方文本消息作为待回复对象。
    这样最后一条是表情/图片（没有文本）时，会往前找真正有文字的那条来回，
    而不是直接放弃。
    """
    now = now or datetime.now()
    if not scope_allows(cfg, name, groups):
        return False, "不在回复范围", ""
    if not targets_allow(cfg, name):
        return False, "不在监控名单", ""

    dialog = [item for item in messages if item["kind"] in {"peer", "me"}]
    if not dialog:
        return False, "没有可回复的消息", ""

    last_me_index = -1
    for index, item in enumerate(dialog):
        if item["kind"] == "me":
            last_me_index = index
    after = dialog[last_me_index + 1:] if last_me_index >= 0 else dialog
    if not after:
        return False, "我发的之后没有新消息", ""

    # 我发言之后所有有文字的对方消息（跳过表情/图片和占位消息）
    peers = [
        item for item in after
        if item["kind"] == "peer" and not is_placeholder(item["text"])
    ]
    if not peers:
        return False, "我发的之后没有文本消息", ""
    # 优先回「@我」的那条：它可能在中间，后面还跟着别人的闲聊
    mentioned_peer = next((item for item in reversed(peers) if item.get("mentioned")), None)
    pending = mentioned_peer or peers[-1]

    text = str(pending["text"] or "").strip()
    in_group = name in (groups or set())
    if cfg.get("replyOnlyWhenMentioned") and in_group and not pending.get("mentioned"):
        return False, "群里没被 @ 到", text
    # 语境判断：群里只接「@我」或「我上一条之后的第一句话」，
    # 其余都是别人之间的闲聊，不插话。
    if in_group and str(cfg.get("groupReplyPolicy") or "smart") != "all":
        # 只有「@我」或「我之后的第一句」才值得接；其余是群友之间的闲聊
        if not pending.get("mentioned") and pending is not peers[0]:
            return False, "群里在闲聊，不是在跟你说", text
    record = conversation_record(state, name)
    if str(record.get("toMessage") or "") == digest(text):
        return False, "这条已经回过了", text

    keywords = [str(word) for word in (cfg.get("ignoreKeywords") or []) if str(word).strip()]
    if any(word in text for word in keywords):
        return False, "命中忽略关键词", text

    return True, "ok", text


def build_messages(cfg, name, messages, is_group=False):
    """取最近 N 条「双方合计」的对话，逐条标明是谁说的。"""
    profile = model_profile(cfg.get("model"))
    limit = max(2, int(profile.get("context") or cfg.get("historyMessages") or 50))
    tail = [item for item in messages if item["kind"] in {"peer", "me"}][-limit:]
    # 我最后一次发言的位置：用来判断哪条是"接着我说的"
    last_me = max((i for i, it in enumerate(tail) if it["kind"] == "me"), default=-1)
    first_peer_after_me = next(
        (i for i, it in enumerate(tail) if i > last_me and it["kind"] == "peer" and not is_placeholder(it["text"])),
        None,
    )
    lines = []
    for index, item in enumerate(tail):
        if item["kind"] == "me":
            lines.append(f"我（机主）：{item['text']}")
            continue
        # 抖音的占位消息（"你收到一条新类型消息，请打开抖音app查看"）不是人说的话
        if is_placeholder(item["text"]):
            continue
        sender = str(item.get("sender") or "").strip()
        if is_group:
            # 只有「我最后一次发言之后」的消息才需要判断语境；
            # 更早的都是历史上下文，不加标签，避免模型误以为跟自己无关。
            if index <= last_me:
                tag = ""
            elif item.get("mentioned"):
                tag = "（对你说的）"
            elif index == first_peer_after_me:
                tag = "（接着你说的）"
            else:
                tag = "（群内闲聊）"
            lines.append(f"群成员{sender}{tag}：{item['text']}" if sender else f"群成员{tag}：{item['text']}")
        else:
            mark = "（@了你）" if item.get("mentioned") else ""
            lines.append(f"对方{mark}：{item['text']}")
    # 提示词按会话级联解析：每个人/每个群可以用自己的一套话术
    system = str(resolve_system_prompt(cfg, name, is_group) or "").replace(
        "{maxChars}", str(cfg.get("maxChars") or 60)
    )
    if profile:
        system = compact_system_prompt(system)
    scene = "群聊" if is_group else "一对一私聊"
    multi = bool(cfg.get("multiReply", True))
    if multi:
        rule = (
            "群聊里可能有多人发言，可按需分别回复不同成员；能合并成一条就合并。"
            if is_group
            else "可综合对方最近几条消息回复，需要时分多条。"
        )
        tail_instruction = "按后续给出的 JSON 格式返回回复计划，不要加引号、不要解释。"
    else:
        rule = (
            "群聊里可能有多个人说话，只针对最后一条对方消息回复，不要喊错人。"
            if is_group
            else "只针对对方最后一条消息回复。"
        )
        tail_instruction = "只输出你要回复的那一句话，不要加引号、不要解释。"
    user = (
        f"会话：{name}（{scene}）\n"
        f"以下是最近 {len(tail)} 条对话，按时间顺序排列。"
        "「我（机主）」是本人发言，「对方」是聊天对象：\n"
        + "\n".join(lines)
        + f"\n\n{rule}{tail_instruction}"
    )
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]


def clean_reply(text, max_chars):
    value = str(text or "").strip()
    value = re.sub(r"^[\"'“”‘’]+|[\"'“”‘’]+$", "", value).strip()
    value = value.replace("\n", " ").strip()
    value = re.sub(r"https?://\S+", "", value).strip()
    if len(value) > max_chars:
        value = value[:max_chars].rstrip()
    return value


def finalize_reply(cfg, reply):
    """在回复末尾追加自定义声明（同一条消息的下一行）。"""
    text = str(reply or "").strip()
    signature = str(cfg.get("signature") or "").strip()
    if not text or not signature:
        return text
    if signature in text:
        return text
    return f"{text}\n{signature}"


def _extract_json_array(text):
    """从模型输出里抠出 JSON 数组文本：优先去 ```json 围栏，其次取第一个 [ 到最后一个 ]。"""
    fence = re.search(r"```(?:json)?\s*(.*?)\s*```", text, re.DOTALL)
    if fence:
        return fence.group(1).strip()
    start = text.find("[")
    end = text.rfind("]")
    if start != -1 and end != -1 and end > start:
        return text[start:end + 1]
    return text


def parse_reply_plan(raw, cfg, is_group=False):
    """把模型返回的纯文本解析成回复计划 list[dict{"to","text"}]。

    模型被要求只返回 JSON 数组；为鲁棒，解析失败时把整段当一条统一回复。
    每个元素：
      to    : 群聊里可填成员昵称表示单独回复某人；空串=统一回复所有人（私聊也留空）
      text  : 回复正文
    """
    max_replies = int(cfg.get("maxReplies") or DEFAULTS["maxReplies"])
    multi = bool(cfg.get("multiReply", True))
    text = str(raw or "").strip()
    if not text:
        return []

    items = []
    explicit_empty = False
    try:
        data = json.loads(_extract_json_array(text))
    except (ValueError, TypeError):
        data = None
    if isinstance(data, list) and not data:
        # 模型明确返回空数组：表示"这条不需要回"，不能兜底成一条回复
        explicit_empty = True
    if isinstance(data, dict):
        data = [data]
    if isinstance(data, list):
        for item in data:
            if not isinstance(item, dict):
                continue
            t = str(item.get("text") or "").strip()
            if not t:
                continue
            items.append(
                {
                    "to": str(item.get("to") or "").strip(),
                    "text": t,
                }
            )

    if explicit_empty:
        return []

    if not items:
        # 兜底：把整段当一条统一回复
        cleaned = clean_reply(text, int(cfg.get("maxChars") or 60))
        if cleaned:
            items = [{"to": "", "text": cleaned}]

    # 清洗正文 + 追加签名 + 去重
    out = []
    seen = set()
    for item in items:
        body = finalize_reply(cfg, clean_reply(item["text"], int(cfg.get("maxChars") or 60)))
        if not body or body in seen:
            continue
        seen.add(body)
        out.append({"to": item["to"], "text": body})

    if not multi:
        return out[:1]
    return out[:max_replies]


def build_reply_plan_instruction(cfg, is_group):
    """追加给模型的「输出格式」指令：用 JSON 数组返回回复计划。"""
    max_replies = int(cfg.get("maxReplies") or DEFAULTS["maxReplies"])
    who_hint = (
        "这是群聊，可能有多人发言。你可以分别回复不同成员（to 填该成员昵称），"
        "也可以合并成一条统一回复（to 留空）。按需决定，不要为了多发而硬拆。"
        if is_group
        else "这是一对一私聊，通常一条统一回复即可；若对方连发几个不同话题，也可分多条。"
    )
    return (
        "请按以下 JSON 格式返回你的回复计划，不要返回任何其他文字、不要加解释：\n"
        "[\n"
        '  {"to": "", "text": "回复正文"}\n'
        "]\n"
        "规则：\n"
        f"- 最多返回 {max_replies} 条；能合并就合并成一条。\n"
        f"- to：群聊里单独回复某人时填其昵称，统一回复所有人时留空；私聊留空。\n"
        "- 群聊里标了「（群内闲聊）」的是别人之间的对话，**不要回**；"
        "只有标了「（对你说的）」或「（接着你说的）」才回。\n"
        "- 如果最新消息没有在跟你说、或者你插不上话，就返回空数组 []，不要硬回。\n"
        f"- text：中文、口语、一到两句、不超过 {cfg.get('maxChars', 60)} 字；不暴露自己是 AI、不发表情包、不加链接。\n"
        ""
        f"{who_hint}\n"
        "只输出 JSON 数组本身。"
    )


# 推理型模型在长提示词下会把 token 全花在思考上（实测 1600 token 仍无正文）。
# 给这类模型一个「紧凑模式」：少上下文 + 只留系统提示词第一句。
MODEL_PROFILES = {
    "sensenova": {"context": 10},
}


def model_profile(model):
    name = str(model or "").lower()
    for prefix, profile in MODEL_PROFILES.items():
        if name.startswith(prefix):
            return profile
    return {}


def compact_system_prompt(text):
    """只保留第一句：约束太多会让推理型模型反复权衡，导致正文为空。"""
    head = str(text or "").split("。")[0].strip()
    return (head + "。") if head else str(text or "")[:80]


def apply_model_flags(model, payload):
    """sensenova 的 Lite 是推理型，接口支持 enable_thinking=false 关掉思考过程。"""
    if str(model or "").lower().startswith("sensenova"):
        payload["enable_thinking"] = False
    return payload


async def _call_model(cfg, payload):
    api_key = str(cfg.get("apiKey") or "").strip()
    if not api_key:
        raise RuntimeError("未配置 API Key")
    base_url = str(cfg.get("baseUrl") or DEFAULTS["baseUrl"]).rstrip("/")
    async with httpx.AsyncClient(timeout=60) as client:
        response = await client.post(
            f"{base_url}/chat/completions",
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json=payload,
        )
    if response.status_code == 429:
        raise RuntimeError("模型限流（429），稍后再试或降低回复频率")
    if response.status_code >= 400:
        raise RuntimeError(f"模型返回 {response.status_code}: {response.text[:160]}")
    try:
        return response.json()
    except ValueError as exc:
        raise RuntimeError(f"模型响应不是 JSON: {response.text[:160]}") from exc


async def generate_reply(cfg, name, messages, is_group=False):
    """调用 OpenAI 兼容接口，返回回复计划 list[dict{"to","text"}]。

    让模型基于完整上下文（含群里每个人的发言与昵称）自行决定：是否发多条、
    每条回复谁（或统一回复）。纯文本模型返回单元素数组即可。解析与兜底见
    parse_reply_plan。
    """
    model = str(cfg.get("model") or DEFAULTS["model"])
    base_messages = build_messages(cfg, name, messages, is_group=is_group)
    base_messages = base_messages + [
        {"role": "user", "content": build_reply_plan_instruction(cfg, is_group)}
    ]
    max_tokens = int(cfg.get("maxTokens") or DEFAULTS["maxTokens"])
    last_error = "模型没有返回正文"
    for attempt in range(2):
        payload = apply_model_flags(
            model,
            {
                "model": model,
                "messages": base_messages,
                "temperature": 0.7,
                "max_tokens": max_tokens,
            },
        )
        data = await _call_model(cfg, payload)
        try:
            message = data["choices"][0]["message"]
        except (KeyError, IndexError, TypeError) as exc:
            raise RuntimeError(f"模型响应格式异常: {str(data)[:160]}") from exc
        content = str(message.get("content") or "").strip()
        if content:
            return parse_reply_plan(content, cfg, is_group=is_group)
        # 推理型模型（如 sensenova-6.8-flash-lite）会先把 token 花在 reasoning 上，
        # 预算不够时 content 为空；放宽预算并明确要求只给结论。
        reasoning = str(message.get("reasoning") or message.get("reasoning_content") or "")
        last_error = f"模型只返回了 {len(reasoning)} 字推理、没有正文"
        max_tokens = min(1600, max_tokens * 3)
        base_messages = base_messages + [
            {
                "role": "user",
                "content": "直接以 JSON 数组形式给出可以发给对方的最终回复（参考前面的格式），不要输出任何推理或解释。",
            }
        ]
    raise RuntimeError(last_error)


async def read_conversations(page, full=False, include_groups=False):
    """读会话列表。full=True 时滚动虚拟列表，把所有会话都读出来。

    include_groups=True 时额外切到「群消息」标签页读群会话——抖音的群聊不住在
    好友列表里，而在独立 tab，不切过去就永远扫不到（这正是之前「选了好友和群聊
    却检测不到群」的根因）。读完后切回第一个 tab，避免影响后续好友列表读取。
    """
    rows = await _read_tab(page, full)
    try:
        dump_conversation_rows(rows)
    except Exception:  # noqa: BLE001
        pass
    # 先默认都是私信；群消息 tab 里读到的才是群。按「来源 tab」判定比按名字猜准得多。
    for r in rows:
        r["isGroup"] = False
    if include_groups:
        try:
            if await _enter_group_tab(page):
                try:
                    group_rows = await _read_tab(page, full)
                    log(f"read_conversations: 好友 {len(rows)} / 群消息 tab {len(group_rows)}")
                    by_name = {r.get("name"): r for r in rows if r.get("name")}
                    for r in group_rows:
                        name = r.get("name")
                        if not name:
                            continue
                        r["isGroup"] = True
                        if name in by_name:
                            # 同名已在好友列表：以群 tab 为准，标成群
                            by_name[name]["isGroup"] = True
                        else:
                            rows.append(r)
                            by_name[name] = r
                finally:
                    await _exit_group_tab(page)
        except Exception as exc:  # noqa: BLE001
            log(f"read_conversations: 读群聊 tab 失败 · {exc}")
    return rows


async def wait_conversation_list(page, tries=25, interval=400, need_expanded=False):
    """等会话列表真正加载就绪，返回是否就绪。

    抖音的会话列表是「虚拟列表 + 懒加载」：新开页面时 DOM 容器(#sub-app)已经
    在了，但列表行可能还没挂载、虚拟列表也没撑开。这时候去点会话会全部「找不到」
    —— 群聊还有「切到群消息 tab」的兜底路径能打开，私聊却没有任何退路，于是
    表现为「只回得了群、私聊全打不开」。所以开页后必须先等列表就绪。
    """
    for _ in range(max(1, int(tries))):
        try:
            # 只数「可见」的行：虚拟列表会为占位渲染不可见的节点，count() 会虚高
            rows = 0
            for selector in CONVERSATION_ROW_SELECTORS:
                rows += await page.evaluate(
                    """(sel) => Array.from(document.querySelectorAll(sel))
                             .filter(el => { const r = el.getBoundingClientRect();
                                             return r.width > 0 && r.height > 0; }).length""",
                    selector,
                )
            info = await conversation_scroll_info(page)
            height = int((info or {}).get("sh") or 0)
        except Exception:
            rows, height = 0, 0
        if rows > 0 and (not need_expanded or height > 2000):
            return True
        await page.wait_for_timeout(interval)
    return False


async def _click_visible_tab(page, text=None, index=0):
    """点一个可见的标签/筛选。新旧两套组件都由 core.browser 统一处理。

    index 模式（切回第一个 tab）在旧版是「全部」，新版也是「全部」，
    用共享的 CHAT_TAB_SELECTORS 取可见的第一个即可。
    """
    if text:
        return await click_chat_tab(page, (text,))
    for selector in CHAT_TAB_SELECTORS:
        try:
            locator = page.locator(selector)
            count = await locator.count()
        except Exception:
            continue
        for position in range(min(count, 12)):
            try:
                tab = locator.nth(position)
                if await tab.is_visible(timeout=500):
                    await tab.click(timeout=8000)
                    return True
            except Exception:
                continue
    return False


async def _enter_group_tab(page):
    """切到「群消息」标签页；不存在或点击失败都返回 False（布局变了也不至于崩）。"""
    try:
        if not await _click_visible_tab(page, text=GROUP_TAB_TEXT):
            return False
    except Exception as exc:  # noqa: BLE001
        # tab 栏重绘时点击会抛错；这里只当「没切成功」，绝不让整个队列 worker 崩掉
        log(f"_enter_group_tab: 点击群消息 tab 失败 · {exc}")
        return False
    await page.wait_for_timeout(2500)
    return True


async def _exit_group_tab(page):
    """切回第一个标签页（通常是好友/消息），恢复检测前的列表视图。"""
    try:
        await _click_visible_tab(page, index=0)
        await page.wait_for_timeout(1500)
    except Exception as exc:  # noqa: BLE001
        log(f"_exit_group_tab: 切回首个 tab 失败 · {exc}")


def dump_conversation_rows(rows):
    """把会话行结构写到 state/conv-dump.json，用于适配抖音改版后的选择器。"""
    path = BASE / "state" / "conv-dump.json"
    try:
        existing = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(existing, dict):
            existing = {}
    except (OSError, json.JSONDecodeError):
        existing = {}
    for row in rows or []:
        name = str(row.get("name") or "")
        if not name:
            continue
        existing[name] = {
            "preview": row.get("preview"),
            "parts": row.get("parts"),
        }
    if len(existing) > 60:
        existing = dict(list(existing.items())[-60:])
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(existing, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass


async def _read_tab(page, full):
    """读当前激活 tab 的会话列表（不切 tab）。"""
    if not full:
        return await page.evaluate(_ROW_JS)

    meta = await conversation_scroll_info(page)
    if not meta or not meta.get("ch"):
        return await page.evaluate(_ROW_JS)

    async def scroll_to(pos):
        await scroll_conversation_list(page, pos)

    async def scroll_bottom():
        info = await conversation_scroll_info(page)
        if info:
            await scroll_to(info["sh"])

    async def sweep_once():
        collected = {}
        position = 0
        for _ in range(24):
            meta_now = await conversation_scroll_info(page)
            if not meta_now or not meta_now.get("ch"):
                break
            total_height, view_height = meta_now["sh"], meta_now["ch"]
            for row in await page.evaluate(_ROW_JS):
                collected.setdefault(row["name"], row)

            position += int(view_height * 0.9)
            if position >= total_height:
                # 到底了：虚拟列表会继续加载，高度不涨才算真到底
                await scroll_bottom()
                await page.wait_for_timeout(450)
                grown = await conversation_scroll_info(page)
                grown_height = int((grown or {}).get("sh") or 0)
                if grown_height <= total_height + 2:
                    # 懒加载有时第二次滚到底才继续吐数据
                    await page.wait_for_timeout(800)
                    await scroll_bottom()
                    await page.wait_for_timeout(400)
                    grown = await conversation_scroll_info(page)
                    grown_height = int((grown or {}).get("sh") or 0)
                    if grown_height <= total_height + 2:
                        break
                position = total_height
                continue

            await scroll_to(position)
            await page.wait_for_timeout(240)
        return collected

    collected = await sweep_once()
    # 刚发完消息时列表可能正在重绘，一屏只有几个；等一拍再扫一次
    if len(collected) < 10:
        await page.wait_for_timeout(1200)
        for name, row in (await sweep_once()).items():
            collected.setdefault(name, row)
    await scroll_to(0)
    await page.wait_for_timeout(250)
    return list(collected.values())


async def _click_row(page, name):
    for selector in CONVERSATION_ROW_SELECTORS:
        rows = await page.locator(selector).all()
        for row in rows:
            try:
                if not await row.is_visible():
                    continue
                label = await conversation_row_name(row)
            except Exception:
                continue
            if label == name:
                await row.click()
                return True
    return False


async def _reset_list_scroll(page):
    await scroll_conversation_list(page, 0)
    await page.wait_for_timeout(200)


async def open_conversation(page, name, is_group=False):
    """打开会话。列表是虚拟列表，当前屏没有就滚动查找。

    会话列表常常有几十屏，之前最多只翻 14 屏就放弃，靠后的会话（尤其是群）
    会一直「打不开」。这里按 0.9 屏为步长翻完整列表（留重叠避免漏行），
    并在到底后补一轮懒加载再找一次。

    群聊在「群消息」独立 tab：当前 tab 找不到且 is_group=True 时，自动切到群
    tab 再找一遍，找完切回，避免影响后续好友会话的打开。

    私聊没有群 tab 那种退路：当前 tab 的列表万一没挂载/没撑开，就只能干等。
    所以这里额外做两级自愈——先等列表就绪再找，还不行就重载页面再找一次。
    """
    if await _search_and_click(page, name):
        await page.wait_for_timeout(2200)
        return True
    if is_group:
        if await _enter_group_tab(page):
            try:
                if await _search_and_click(page, name):
                    await page.wait_for_timeout(2200)
                    await _reset_list_scroll(page)
                    return True
            finally:
                await _exit_group_tab(page)
        return False

    # 私聊：当前 tab 的列表可能还没渲染好 → 等它就绪再找
    if await wait_conversation_list(page, tries=8, interval=500):
        if await _search_and_click(page, name):
            await page.wait_for_timeout(2200)
            return True
    # 还是不行：重载一次页面再找（列表彻底没渲染出来时的兜底自愈）
    try:
        log(f"open_conversation: {name} 列表未就绪，重载页面再试")
        await page.reload(wait_until="domcontentloaded", timeout=60000)
        await page.wait_for_timeout(3000)
        await wait_conversation_list(page, tries=12, interval=500)
        if await _search_and_click(page, name):
            await page.wait_for_timeout(2200)
            return True
    except Exception as exc:  # noqa: BLE001
        log(f"open_conversation: 重载后仍打不开 {name} · {exc}")
    return False


async def _search_and_click(page, name):
    """在当前 tab 的全列表里找并点击 name；找到返回 True。"""
    if await _click_row(page, name):
        return True
    meta = await conversation_scroll_info(page)
    if not meta or not meta.get("ch"):
        return False
    view = max(1, int(meta["ch"]))
    total = int(meta["sh"] or 0)
    # 0.9 屏一步：相邻两步有重叠，跨屏的行不会被跳过
    step_px = max(1, int(view * 0.9))
    steps = max(1, min(60, int(total / step_px) + 2))
    for index in range(steps):
        await scroll_conversation_list(page, index * step_px)
        await page.wait_for_timeout(220)
        if await _click_row(page, name):
            await _reset_list_scroll(page)
            return True
    # 懒加载：滚到底再等一拍，可能补出更多会话
    await scroll_conversation_list(page, total)
    await page.wait_for_timeout(700)
    if await _click_row(page, name):
        await _reset_list_scroll(page)
        return True
    await _reset_list_scroll(page)
    # 兜底：回到顶部再找一次，虚拟列表重绘后可能刚好渲染出来
    if await _click_row(page, name):
        return True
    return False


def _msg_key(item):
    return (item.get("kind"), item.get("text"), item.get("sender") or "")


def _merge_windows(older, newer):
    """把「上面一屏」和「下面一屏」按重叠部分拼起来。"""
    limit = min(len(older), len(newer))
    for size in range(limit, 0, -1):
        if [_msg_key(item) for item in older[-size:]] == [_msg_key(item) for item in newer[:size]]:
            return older + newer[size:]
    return older + newer


async def _scroll_chat(page, delta):
    return await page.evaluate(
        """(delta) => {
            const el = document.querySelector("[class*='box-content-']");
            if (!el) return false;
            const before = el.scrollTop;
            el.scrollTop = Math.max(0, Math.min(el.scrollHeight - el.clientHeight, before + delta));
            return Math.abs(el.scrollTop - before) > 1;
        }""",
        delta,
    )


async def read_messages(page, want=None):
    """读消息，必要时向上滚动补齐到 want 条（抖音是虚拟列表，一屏只有约 20 条）。"""
    want = int(want or settings().get("historyMessages") or 50)
    await _scroll_chat(page, 10 ** 6)
    await page.wait_for_timeout(200)
    merged = await page.evaluate(_MESSAGES_JS)
    counted = len([item for item in merged if item["kind"] in {"peer", "me"}])
    for _ in range(10):
        if counted >= want:
            break
        moved = await _scroll_chat(page, -420)
        if not moved:
            break
        await page.wait_for_timeout(420)
        window = await page.evaluate(_MESSAGES_JS)
        merged = _merge_windows(window, merged)
        counted = len([item for item in merged if item["kind"] in {"peer", "me"}])
    await _scroll_chat(page, 10 ** 6)
    await page.wait_for_timeout(150)
    return annotate_mentions(merged)


async def send_reply(page, text):
    """发送一条文本。"""
    chat_input, _selector = await locate_chat_input(page)
    lines = text.split("\n")
    for index, line in enumerate(lines):
        await chat_input.type(line, delay=40)
        if index < len(lines) - 1:
            await chat_input.press("Shift+Enter")
    await chat_input.press("Enter")
    ok, detail = await confirm_message_sent(page, chat_input, text)
    return bool(ok), str(detail)


async def with_browser(account, action, lock_wait=600):
    name = account.get("username") or account.get("unique_id") or ""
    config = get_config(force_reload=True) or {}
    profile_root = (config.get("persistentBrowserProfiles") or {}).get("root")
    network_mode = str((get_app_settings(force_reload=True) or {}).get("douyin_network_mode") or "direct")
    guard, lock_path, token = await acquire_browser_account_lock(account, name, wait_seconds=lock_wait)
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
        await page.wait_for_timeout(3500)
        if await page.locator("#sub-app").count() == 0:
            raise RuntimeError("聊天页没有加载出来（可能登录态失效）")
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


def group_names():
    config = get_config(force_reload=True) or {}
    ping = dict(config.get("groupPing") or {})
    names = set(item for item in (ping.get("groups") or []) if isinstance(item, str))
    # 群保活改成按账号存之后，勾选的群散在 accounts 各条目里
    for entry in (ping.get("accounts") or {}).values():
        if isinstance(entry, dict):
            names.update(item for item in (entry.get("groups") or []) if isinstance(item, str))
    try:
        state = json.loads((BASE / "state" / "group-ping.json").read_text(encoding="utf-8"))
        # 新格式：{"accounts": {<账号>: {"_names": [...]}}}
        for bucket in (state.get("accounts") or {}).values():
            if isinstance(bucket, dict):
                names.update(item for item in (bucket.get("_names") or []) if isinstance(item, str))
        # 旧格式：顶层直接是 _names（还没迁移过的机器）
        names.update(item for item in (state.get("_names") or []) if isinstance(item, str))
    except (OSError, json.JSONDecodeError):
        pass
    # 守护进程全量扫描时按「群消息 tab」识别出的群也并入——比群保活配置更全，
    # 避免大量真群因为不在群保活名单里被误判成私信。
    try:
        daemon_state = json.loads(
            (BASE / "state" / "auto-reply-daemon.json").read_text(encoding="utf-8")
        )
        names.update(
            item for item in (daemon_state.get("detectedGroups") or []) if isinstance(item, str)
        )
    except (OSError, json.JSONDecodeError):
        pass
    return names


def select_account(args):
    """--account 可以填昵称 / unique_id / account_ref；不填就用第一个启用账号。"""
    wanted = str(getattr(args, "account", "") or "").strip()
    rows = [
        row for row in (get_userData(force_reload=True) or []) if row.get("enabled", True)
    ]
    if wanted:
        for row in rows:
            if wanted in {
                str(row.get("username") or ""),
                str(row.get("unique_id") or ""),
                str(row.get("account_ref") or ""),
            }:
                return row
        return None
    return rows[0] if rows else None


async def run(args):
    account = select_account(args)
    cfg = settings_for(account) if account else settings()
    state = load_state()
    now = datetime.now()

    if not account:
        log("skip: 没有启用的账号")
        return 0

    if not args.list_only and not args.force:
        if not cfg["enabled"]:
            log("skip: 自动回复未启用（config.json -> autoReply.enabled）")
            return 0

    # 只读模式不需要运行锁，避免挡住正常的发送任务
    lock = None
    if not args.list_only:
        lock = task_run_lock()
        try:
            lock.__enter__()
        except TaskRunAlreadyInProgress:
            log("skip: 已有发送任务正在运行，本次自动回复跳过")
            return 0
        flags = []
        if args.dry_run:
            flags.append("试运行")
        if args.force:
            flags.append("强制")
        account_name = str(account.get("username") or account.get("unique_id") or "")
        log(
            f"start: 自动回复任务启动{'（' + '·'.join(flags) + '）' if flags else ''}"
            f"· 账号 {account_name}"
        )

    groups = group_names()
    try:
        result = await with_browser(
            account,
            lambda page: _run_round(page, cfg, state, groups, args),
            args.lock_wait,
        )
    finally:
        if lock is not None:
            try:
                lock.__exit__(None, None, None)
            except Exception:
                pass
        if not args.list_only:
            state["_lastCheck"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
            save_state(state)
    return result


async def _run_round(page, cfg, state, groups, args):
    # 会话列表是虚拟列表 + 懒加载：页面刚打开时 DOM 在、行还没挂上，
    # 不等就绪直接读会得到「会话 0 个」然后空跑一轮（手动重试就是这样失败的）。
    try:
        await wait_conversation_list(page, need_expanded=True)
    except Exception:  # noqa: BLE001
        pass
    rows = await read_conversations(page)
    unread_total = sum(row["unread"] for row in rows)
    log(f"scan: 会话 {len(rows)} 个，未读消息 {unread_total} 条")
    if args.list_only:
        pending = [row for row in rows if row["unread"] > 0]
        log(f"会话 {len(rows)} 个，未读 {len(pending)} 个")
        for row in pending:
            log(f"  未读 {row['unread']:>2} · {row['name']} · {row['preview']}")
        return 0

    # 打开会话会清掉未读标记，所以范围过滤必须在打开之前做完，
    # 否则不该回复的群被点开一次，下次就再也发现不了。
    candidates = [
        row
        for row in rows
        if row["unread"] > 0
        and scope_allows(cfg, row["name"], groups)
        and targets_allow(cfg, row["name"])
    ]
    if cfg.get("targets"):
        known = {row["name"] for row in candidates}
        candidates += [
            row
            for row in rows
            if row["name"] in cfg["targets"]
            and row["name"] not in known
            and scope_allows(cfg, row["name"], groups)
        ]
    if args.only:
        wanted = set(args.only)
        candidates = [row for row in candidates if row["name"] in wanted]
    if not candidates:
        log("没有需要处理的会话")
        log("done: 回复 0 个会话")
        return 0

    replied = 0
    for row in candidates:
        name = row["name"]
        if not await open_conversation(page, name):
            log(f"skip: 打不开会话 {name}")
            continue
        messages = await read_messages(page)
        should, reason, peer_text = decide(cfg, state, name, messages, groups)
        if not should:
            log(f"skip: {name} · {reason}")
            continue
        log(f"pick: {name} · 对方「{(peer_text or '')[:40]}」")
        try:
            replies = await generate_reply(cfg, name, messages, is_group=name in groups)
        except Exception as exc:
            log(f"error: {name} 生成回复失败 · {exc}")
            continue
        if not replies:
            log(f"skip: {name} · 生成了空回复")
            continue
        reply_text = "\n".join(r["text"] for r in replies)
        if args.dry_run:
            log(f"dry-run: {name} 对方「{peer_text[:40]}」→ 回复「{reply_text}」")
            continue
        ok_all = True
        sent_details = []
        for r in replies:
            try:
                ok, detail = await send_reply(page, r["text"])
            except Exception as exc:  # noqa: BLE001
                ok, detail = False, str(exc)
            if not ok:
                ok_all = False
            sent_details.append(str(detail)[:120])
            log(f"{'replied' if ok else 'failed'}: {name} · {detail}")
            await asyncio.sleep(1.2)
        ok = ok_all
        reply = reply_text
        detail = "；".join(sent_details) if sent_details else ""
        if not ok:
            log(f"failed: {name} 未确认送达 · {detail}")
            continue
        record = conversation_record(state, name)
        count = int(record.get("count") or 0) if str(record.get("date") or "") == today() else 0
        state[name] = {
            "toMessage": digest(peer_text),
            "lastPeer": peer_text[:200],
            "lastReply": reply,
            "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "date": today(),
            "count": count + 1,
            "detail": detail[:200],
        }
        bump_daily(state)
        save_state(state)
        replied += 1
        log(f"replied: {name} · 对方「{peer_text[:40]}」→「{reply}」")
    log(f"done: 回复 {replied} 个会话")
    return 0


def main():
    parser = argparse.ArgumentParser(description="抖音私信自动回复")
    parser.add_argument("--dry-run", action="store_true", help="只生成回复，不发送")
    parser.add_argument("--list", dest="list_only", action="store_true", help="只读列出未读会话")
    parser.add_argument("--force", action="store_true", help="忽略间隔与静默时段")
    parser.add_argument("--only", action="append", default=None, help="只处理指定会话（可重复）")
    parser.add_argument("--account", default="", help="只处理这个账号（昵称 / unique_id / ref）")
    parser.add_argument("--lock-wait", type=int, default=600, help="等待账号锁的秒数")
    args = parser.parse_args()
    try:
        return asyncio.run(run(args))
    except Exception:
        log("error: 自动回复执行失败\n" + traceback.format_exc())
        raise


if __name__ == "__main__":
    sys.exit(main())
