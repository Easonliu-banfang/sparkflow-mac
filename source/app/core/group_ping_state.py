"""群聊保活的状态与配置：按账号分桶。

历史原因，``state/group-ping.json`` 原来是「群名 -> 记录」的一张扁平表，
``config.json -> groupPing`` 也只有一份全局配置。于是加第二个抖音账号之后，
扫描永远只扫到第一个账号的群，第二个账号的群名还会和第一个撞在一起。

现在统一成：

    state/group-ping.json
    {
      "accounts": {
        "<account_ref 或 unique_id>": {
          "_names": ["群A", "群B"],       # 上次扫描结果
          "_avatars": {"群A": "https://..."},
          "群A": {"lastSent": "...", "message": "...", "detail": "..."}
        }
      }
    }

``config.json -> groupPing`` 里：
  * 共用项：intervalDays / windowStartHour / windowEndHour / messageTemplate /
    messageVariants（三个账号发一样的话、一样的频率，改一次全都改）
  * 每账号项：accounts[<key>] = {"enabled": bool, "groups": [...]}

旧数据在第一次读取时迁移：扁平状态整份归给第一个启用账号（旧代码本来就只用
第一个账号），全局 groups 列表同理。迁移只做一次，之后 ``accounts`` 存在就不再碰。
"""

from __future__ import annotations

import json
from pathlib import Path

STATE_PATH = Path(__file__).resolve().parents[2] / "state" / "group-ping.json"

GLOBAL_DEFAULTS = {
    "intervalDays": 7,
    "messageTemplate": "冒个泡～",
    "messageVariants": [],
    "windowStartHour": 10,
    "windowEndHour": 18,
}

# 旧版顶层键：迁移时要和真实群名区分开
_RESERVED_KEYS = {"_names", "_avatars"}


def account_key(account) -> str:
    """一个账号在配置/状态里的稳定键。

    优先 account_ref（改名也不会变），退到 unique_id。抖音号（username）会改，
    不能拿来当键，否则改一次名就丢一次保活记录。
    """
    account = account or {}
    for field in ("account_ref", "unique_id"):
        value = str(account.get(field) or "").strip()
        if value:
            return value
    return ""


def enabled_accounts(accounts) -> list:
    return [a for a in (accounts or []) if a.get("enabled", True) and account_key(a)]


# ---------------------------------------------------------------- 状态读写


def _read_raw() -> dict:
    try:
        data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _is_legacy(raw: dict) -> bool:
    """没有 accounts 键 = 旧版扁平表（顶层直接是群名）。"""
    return bool(raw) and not isinstance(raw.get("accounts"), dict)


def load_state(accounts=None) -> dict:
    """读状态，必要时把旧扁平表迁到第一个启用账号名下。

    传 ``accounts`` 才能在迁移时确定「第一个启用账号」；不传就只做结构归一化，
    旧数据先挂在 ``_legacy`` 里等下一次带账号列表的调用接手。
    """
    raw = _read_raw()
    if not raw:
        return {"accounts": {}}

    if not _is_legacy(raw):
        accounts_map = raw.get("accounts") if isinstance(raw.get("accounts"), dict) else {}
        return {"accounts": {str(k): dict(v or {}) for k, v in accounts_map.items()}}

    legacy = {k: v for k, v in raw.items() if k != "accounts"}
    target = ""
    for account in enabled_accounts(accounts):
        target = account_key(account)
        break
    if not target and accounts:
        target = account_key((accounts or [None])[0])

    if target:
        migrated = {"accounts": {target: legacy}}
        save_state(migrated)
        return migrated
    # 拿不到账号列表（例如纯读页面时），先原样挂在 _legacy 下，别丢数据
    return {"accounts": {}, "_legacy": legacy}


def save_state(state) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    payload = {"accounts": dict((state or {}).get("accounts") or {})}
    tmp = STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(STATE_PATH)


def bucket(state, account, create=True) -> dict:
    """取这个账号自己的那一格状态（``_names`` / ``_avatars`` / 群名记录）。"""
    key = account_key(account)
    accounts = (state or {}).setdefault("accounts", {})
    if not key:
        return {}
    if create:
        return accounts.setdefault(key, {})
    return accounts.get(key) or {}


def group_names(bucket_state) -> list:
    return [n for n in (bucket_state.get("_names") or []) if isinstance(n, str)]


def group_avatars(bucket_state) -> dict:
    avatars = bucket_state.get("_avatars")
    return dict(avatars) if isinstance(avatars, dict) else {}


def records(bucket_state) -> list:
    """[(群名, 记录)]，跳过 _names / _avatars 这类内部键。"""
    rows = []
    for name, info in (bucket_state or {}).items():
        if name in _RESERVED_KEYS or name.startswith("_"):
            continue
        if isinstance(info, dict):
            rows.append((name, info))
    return rows


# ---------------------------------------------------------------- 配置解析


def global_settings(config) -> dict:
    """共用项：周期、时段、内容。"""
    settings = dict(GLOBAL_DEFAULTS)
    stored = (config or {}).get("groupPing") or {}
    for key in GLOBAL_DEFAULTS:
        value = stored.get(key)
        if value is not None:
            settings[key] = value
    return settings


def account_settings(config, account, *, index=0) -> dict:
    """这个账号的保活设置：``{"enabled": bool, "groups": [...]}``。

    实际解析在 ``core.account_settings.group_settings``（那边还管内容、周期、时段），
    这里只挑出界面和发送端最常用的两项，保持老调用方的形状不变。
    """
    from core.account_settings import group_settings

    settings = group_settings(config, account, index=index)
    return {"enabled": bool(settings.get("enabled")), "groups": list(settings.get("groups") or [])}


def any_enabled(config, accounts) -> bool:
    for index, account in enumerate(enabled_accounts(accounts)):
        if account_settings(config, account, index=index)["enabled"]:
            return True
    return False

