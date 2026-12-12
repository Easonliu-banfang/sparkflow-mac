"""按抖音账号独立的发送设置。

以前「续火花」的内容、间隔、顺序和「群聊保活」的内容、周期、时段都是全局一份，
三个账号只能共用。现在每个账号可以单独配：

    config.json
    {
      "sendStrategy": {...},          # 全局默认值，没单独配的账号用它
      "groupPing": {...},             # 同上（群聊保活的全局默认）
      "accountSettings": {            # 按账号覆盖（键 = account_ref / unique_id）
        "<key>": {
          "messageVariants": ["..."],           # 续火花发送内容
          "messageIntervalSecondsMin": 5,
          "messageIntervalSecondsMax": 15,
          "shuffleTargets": true,
          "window": "10:00-18:00",              # 续火花发送时段，空 = 不限
          "groupPing": {                        # 群聊保活（覆盖 groupPing.accounts 里的同名项）
            "enabled": true,
            "groups": ["群A"],
            "messageVariants": ["..."],
            "intervalDays": 7,
            "window": "10-18"
          }
        }
      }
    }

设计原则：
  * **只存覆盖值**。账号没配过的项一律回落到全局默认，所以老配置不用迁移，
    新增账号也立刻能用（直接继承默认）。
  * **空列表算「显式清空」**，不算「没配」。用户把内容全删了就是想让这个账号
    用默认模板，这时 `messageVariants: []` 必须能覆盖掉全局的那几条。
    区分方式：键存在即为覆盖。
"""

from __future__ import annotations

import re

from core.group_ping_state import account_key

# 续火花里允许按账号覆盖的键
SEND_KEYS = (
    "messageVariants",
    "messageTemplate",
    "messageIntervalSecondsMin",
    "messageIntervalSecondsMax",
    "shuffleTargets",
    "window",
    "messageMode",
    "sendAt",
    "retryAfterMinutes",
)

GROUP_KEYS = (
    "enabled",
    "groups",
    "messageVariants",
    "messageTemplate",
    "intervalDays",
    "window",
    "windowStartHour",
    "windowEndHour",
    "sendAt",
    "messageMode",
    "retryAfterMinutes",
)

_WINDOW_RE = re.compile(
    r"^\s*(\d{1,2})(?::\d{1,2})?\s*[-–~到]\s*(\d{1,2})(?::\d{1,2})?\s*$"
)


def normalize_window(value) -> str:
    """把用户写的时段统一成 ``"10-18"``；写不通就返回空串（= 不限时段）。"""
    text = str(value or "").strip()
    if not text:
        return ""
    start, end = parse_window_hours(text, default=(-1, -1))
    if start < 0 or end < 0:
        return ""
    return f"{start}-{end}"


def account_settings_raw(config, account) -> dict:
    """这个账号自己存的覆盖项（可能是空字典）。"""
    key = account_key(account)
    if not key:
        return {}
    stored = (config or {}).get("accountSettings")
    if not isinstance(stored, dict):
        return {}
    entry = stored.get(key)
    return dict(entry) if isinstance(entry, dict) else {}


def send_settings(config, account) -> dict:
    """该账号生效的续火花设置：全局默认 + 账号覆盖。"""
    base = dict((config or {}).get("sendStrategy") or {})
    override = account_settings_raw(config, account)
    for name in SEND_KEYS:
        if name in override:
            base[name] = override[name]
    if "messageVariants" not in base:
        base["messageVariants"] = []
    return base


def streak_enabled(config, account) -> bool:
    """这个账号的「好友续火花」通道开关。

    和 ``usersData.json`` 里的 ``enabled``（账号总开关）是两件事：
    总开关停了整个账号都不跑；这里只停续火花，群聊保活照旧。
    没有显式开启就是关：全局配置已经取消，每个账号都必须自己开、自己配。
    """
    value = account_settings_raw(config, account).get("streakEnabled")
    return bool(value) is True


def group_settings(config, account, *, index=0) -> dict:
    """该账号生效的群聊保活设置。

    优先级：accountSettings[key].groupPing > groupPing.accounts[key] > 全局 groupPing。
    前两者是历史演进的产物（群保活先做成了 per-account），这里统一解析，
    调用方不需要关心它存在哪。
    """
    stored = dict((config or {}).get("groupPing") or {})
    merged = {
        "enabled": False,
        "groups": [],
        "intervalDays": stored.get("intervalDays", 7),
        "messageTemplate": stored.get("messageTemplate", "冒个泡～"),
        "messageVariants": list(stored.get("messageVariants") or []),
        "window": f"{stored.get('windowStartHour', 10)}-{stored.get('windowEndHour', 18)}",
    }

    legacy = (stored.get("accounts") or {})
    key = account_key(account)
    entry = legacy.get(key) if isinstance(legacy, dict) else None
    if not isinstance(entry, dict):
        # 老配置没有 accounts 段时，第一个账号继承全局那份
        if not legacy and index == 0:
            entry = {"enabled": stored.get("enabled", False), "groups": stored.get("groups") or []}
        else:
            entry = {}

    for name in ("enabled", "groups", "intervalDays", "messageVariants", "messageTemplate"):
        if name in entry and entry[name] is not None:
            merged[name] = entry[name]

    if entry.get("window"):
        merged["window"] = entry["window"]

    override = (account_settings_raw(config, account).get("groupPing") or {})
    if isinstance(override, dict):
        for name in GROUP_KEYS:
            if name in override and override[name] is not None:
                merged[name] = override[name]

    merged["groups"] = [str(g).strip() for g in (merged.get("groups") or []) if str(g).strip()]
    merged["messageVariants"] = [
        str(v).strip() for v in (merged.get("messageVariants") or []) if str(v).strip()
    ]
    return merged


def parse_window_hours(value, default=(10, 18)):
    """把 ``"10-18"`` 解析成 (10, 18)；解析不了就用默认值。"""
    match = _WINDOW_RE.match(str(value or ""))
    if not match:
        return default
    start, end = int(match.group(1)), int(match.group(2))
    if not (0 <= start <= 23 and 0 <= end <= 23):
        return default
    return start, end


def in_window(value, hour, default=(10, 18)) -> bool:
    """当前小时是否在 ``"10-18"`` 这样的时段里；空值表示不限时段。"""
    text = str(value or "").strip()
    if not text:
        return True
    start, end = parse_window_hours(text, default)
    if start == end:
        return True
    if start < end:
        return start <= hour < end
    return hour >= start or hour < end


def effective_config(config, account) -> dict:
    """把该账号的设置套进 config 的浅拷贝，交给 build_message 用。

    ``build_message(config=...)`` 只认 ``sendStrategy.messageVariants`` 和
    ``messageTemplate``，所以这里把两者换成本账号的取值，其余键原样保留。
    """
    merged = dict(config or {})
    settings = send_settings(config, account)
    merged["sendStrategy"] = settings
    template = settings.get("messageTemplate")
    if template:
        merged["messageTemplate"] = template
    return merged
