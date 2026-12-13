import asyncio
import hashlib
import json
import logging
import os
import re
import secrets
import signal
import socket
import traceback
import subprocess
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
import urllib.error
import urllib.request
from urllib.parse import quote, urlsplit, urlunsplit, parse_qsl, urlencode
from contextlib import asynccontextmanager

import httpx
import uvicorn
import websockets
from websockets.exceptions import ConnectionClosed
from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

from core import identity as account_identity
from core import group_ping_state as gp_state
from core import account_settings as account_cfg
from core import streak_state
from core.cookies import (
    CookieParseError,
    cookie_summary,
    parse_cookie_input,
    require_auth_cookies,
)
from core.friends import (
    CATEGORY_EMPTY_RESULT,
    CATEGORY_INCOMPLETE_SCAN,
    CATEGORY_LABELS,
    CATEGORY_LOGIN_REQUIRED,
    CATEGORY_NETWORK_UNAVAILABLE,
    CATEGORY_STRUCTURE_CHANGED,
    FriendRefreshError,
    fetch_account_friends,
    verify_account_session,
)
from core import friend_identity
from core import patrol as account_patrol
from core.send_state import history_entry_is_strong_confirmed_today, parse_sent_at
from core.protocol_dispatch import run_protocol_tasks
from core.tasks import (
    _append_streak_run_report,
    CHAT_EMOJI_NAMES,
    record_friend_scan,
    run_browser_tasks,
    task_run_lock,
)
from utils.config import (
    get_app_settings,
    get_config,
    get_userData,
    normalize_unique_id,
    save_app_settings,
    update_config,
    merge_user_account_into,
    update_user_data,
)
from utils import notify
from utils.logger import setup_logger
from webui.auth import (
    clear_session,
    csrf_token,
    current_user,
    current_principal,
    is_https_request,
    issue_session,
    local_username,
    update_local_username,
    validate_csrf,
)
from webui.users import (
    UserStoreError,
    account_by_ref,
    account_by_unique_id,
    account_owner_username,
    can_access_account,
    create_web_user,
    delete_web_user,
    ensure_account_refs,
    get_visible_accounts,
    get_web_users,
    remove_account_refs_from_users,
    update_web_user,
)
from webui.task_progress import (
    build_auto_reply_overview,
    build_progress_snapshot,
    build_task_progress,
)
from webui.login_lock import (
    begin_expiration as begin_login_expiration,
    begin_force_reset as begin_login_force_reset,
    begin_release as begin_login_release,
    cancel_request as cancel_login_request,
    finish_transition as finish_login_transition,
    get_lock as get_login_lock,
    get_workspace_state,
    heartbeat as heartbeat_login,
    owns as owns_login_lock,
    request_workspace,
    workspace_status,
)
from webui.ops import (
    get_send_console_snapshot,
    TASK_ALREADY_RUNNING,
    account_login_view,
    get_overview_snapshot,
    get_ops_snapshot,
    cache_age_label,
    dt_label,
    duplicate_display_names,
    identity_view,
    log_file_path,
    read_log_tail,
    summarize_log_tail,
    refresh_proxy,
    restart_proxy,
    run_failed_retry_now,
    run_task_now,
    run_unsent_retry_now,
    task_run_lock_status,
    preview_daily_schedule,
    schedule_window_state,
    sync_daily_schedule_from_config,
    update_daily_schedule,
)

# Route web-side warnings into the same logs/app.log the task runner writes, at
# the level it already uses, so a failed refresh is no longer silent.
logger = setup_logger(level=logging.DEBUG)


BASE_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = BASE_DIR / "templates"
STATIC_DIR = BASE_DIR / "static"
DEBUG_ARTIFACTS_DIR = BASE_DIR.parent / "logs" / "debug_artifacts"
# 账号页「打开浏览器」：独立进程 + 它写出来的状态文件（谁开着、哪个账号）。
PROJECT_ROOT = BASE_DIR.parent.parent
ACCOUNT_BROWSER_STATE_PATH = PROJECT_ROOT / "state" / "account-browser.json"
# 好友/群头像的本地缓存。页面上的 <img> 都走 /media/avatar，第一次请求时
# 从抖音 CDN 取回来落盘，之后直接读磁盘 —— 抖音改签名参数也不会突然裂图。
AVATAR_CACHE_DIR = PROJECT_ROOT / "state" / "avatars"
AVATAR_HOST_SUFFIXES = (".douyinpic.com", ".douyin.com", ".byteimg.com", ".ixigua.com")
AVATAR_MAX_BYTES = 2 * 1024 * 1024


def avatar_url_allowed(url):
    """只代理抖音自己的图片域名，别把这里变成任意 URL 的代理。"""
    try:
        parsed = urlsplit(str(url or "").strip())
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    host = (parsed.hostname or "").lower()
    if not host:
        return False
    return any(
        host == suffix.lstrip(".") or host.endswith(suffix)
        for suffix in AVATAR_HOST_SUFFIXES
    )


def avatar_cache_path(url):
    digest = hashlib.sha256(str(url or "").encode("utf-8")).hexdigest()[:32]
    return AVATAR_CACHE_DIR / digest


def avatar_cache_media_type(path):
    """缓存文件没有扩展名，按文件头猜类型。

    不猜的话 ``FileResponse`` 会发 ``application/octet-stream``，个别浏览器
    就不解码这张图，头像位会直接空掉。
    """
    try:
        with open(path, "rb") as handle:
            head = handle.read(12)
    except OSError:
        return "image/jpeg"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    if head.startswith(b"GIF8"):
        return "image/gif"
    return "image/jpeg"


def avatar_proxy_url(url):
    url = str(url or "").strip()
    if not url:
        return ""
    return "/media/avatar?u=" + quote(url, safe="")
ACCOUNT_BROWSER_SCRIPT = PROJECT_ROOT / "bin" / "account_browser.py"
ACCOUNT_BROWSER_LOG = PROJECT_ROOT / "logs" / "account-browser.log"
# Seconds one /login-desktop/qr request waits upstream for a QR code; the upstream
# adds at most ~3s on top, well inside the 20s proxy timeout.
LOGIN_QR_WAIT_SECONDS = 10
def name_hue(name):
    """Deterministic avatar hue for a display name.

    Same algorithm as ``hue()`` in templates/auto_reply.html and app.js, so one
    friend keeps the same avatar colour on every page. The dashboard used to
    derive it from the name's *length*, which gave every 2-character name the
    same colour and disagreed with the auto-reply page.
    """
    value = 0
    for char in str(name or ""):
        value = (value * 31 + ord(char)) % 360
    return value


templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
templates.env.globals["cache_age_label"] = cache_age_label
templates.env.globals["avatar_proxy_url"] = avatar_proxy_url
templates.env.globals["dt_label"] = dt_label
templates.env.globals["name_hue"] = name_hue
templates.env.globals["duplicate_display_names"] = duplicate_display_names
templates.env.globals["schedule_window_state"] = schedule_window_state
templates.env.globals["identity_view"] = identity_view
templates.env.globals["patrol_view"] = account_patrol.patrol_view
templates.env.globals["account_login_view"] = account_login_view


def _dedupe_targets(values):
    seen = set()
    result = []
    for value in values:
        normalized = str(value).strip()
        if not normalized or normalized in seen:
            continue
        seen.add(normalized)
        result.append(normalized)
    return result


def _split_target_entries(values):
    expanded = []
    for value in values:
        raw = str(value).replace(",", "\n")
        expanded.extend(raw.splitlines())
    return _dedupe_targets(expanded)


def extract_targets_from_form(form):
    if hasattr(form, "getlist"):
        checkbox_targets = _split_target_entries(form.getlist("targets"))
        if checkbox_targets:
            return checkbox_targets
    raw_targets = str(form.get("targets", ""))
    return _split_target_entries([raw_targets])


def find_account(accounts, unique_id):
    normalized = normalize_unique_id(unique_id)
    for account in accounts:
        if normalize_unique_id(account.get("unique_id")) == normalized:
            return account
    return None


def is_account_enabled(account):
    return bool(account.get("enabled", True))


def coerce_int(value, default, minimum=0, maximum=None):
    try:
        parsed = int(str(value).strip())
    except (TypeError, ValueError):
        try:
            parsed = int(default)
        except (TypeError, ValueError):
            parsed = minimum
    parsed = max(minimum, parsed)
    if maximum is not None:
        parsed = min(maximum, parsed)
    return parsed


def _schedule_timezone():
    return timezone(timedelta(hours=8), name="Asia/Shanghai")


def _parse_sent_at(raw_value):
    return parse_sent_at(raw_value, _schedule_timezone())


def _history_entry_strong_confirmed_today(entry):
    return history_entry_is_strong_confirmed_today(
        entry,
        datetime.now(_schedule_timezone()),
    )


def _target_sent_today(account, target_name):
    if streak_state.is_send_confirmed(account, target_name):
        return True
    entry = streak_state.history_entry(
        account,
        target_name,
        _schedule_timezone(),
    )
    return _history_entry_strong_confirmed_today(entry)


def _target_unconfirmed_today(account, target_name):
    now = datetime.now(_schedule_timezone())
    entry = streak_state.history_entry(account, target_name, now.tzinfo)
    sent_at = _parse_sent_at(entry.get("sentAt"))
    if (
        sent_at
        and sent_at.date() == now.date()
        and not _history_entry_strong_confirmed_today(entry)
        and not streak_state.is_send_confirmed(account, target_name, now)
    ):
        return True
    failure_entry = streak_state.failure_entry(account, target_name, now.tzinfo)
    last_attempt_at = _parse_sent_at(failure_entry.get("lastAttemptAt"))
    return bool(
        last_attempt_at
        and last_attempt_at.date() == now.date()
        and str(failure_entry.get("category") or "") == "send_unconfirmed"
    )


def mark_target_unconfirmed(
    account,
    target_name,
    *,
    reason="manual_reset_possible_false_positive",
    force=False,
    now=None,
):
    now_dt = (now or datetime.now(_schedule_timezone())).replace(
        microsecond=0,
    )
    now = now_dt.astimezone(timezone.utc).isoformat(timespec="seconds")
    history = dict(account.get("message_history") or {})
    existing = streak_state.history_entry(account, target_name, now_dt.tzinfo)
    sent_at = _parse_sent_at(existing.get("sentAt"))
    today = now_dt.date()
    if existing and sent_at and sent_at.date() != today and not force:
        return False

    previous_status = existing.get("status") or ("legacy_sentAt_only" if existing else "missing_history")
    message = str(existing.get("message") or "")
    history_entry = {
        **existing,
        "message": message,
        "sentAt": existing.get("sentAt") or now,
        "status": "unconfirmed",
        "confirmationLevel": existing.get("confirmationLevel") or "legacy",
        "confirmationSource": existing.get("confirmationSource") or "manual_reset",
        "confirmationDetail": existing.get("confirmationDetail") or "已手动标记为待核验/待补发。",
        "needsVerification": True,
        "resetAt": now,
        "resetReason": reason,
        "previousStatus": previous_status,
    }

    queue = dict(account.get("failure_queue") or {})
    existing_failure = streak_state.failure_entry(
        account,
        target_name,
        now_dt.tzinfo,
    )
    queue_entry = {
        "category": "send_unconfirmed",
        "reason": reason,
        "message": message,
        "firstAttemptAt": existing_failure.get("firstAttemptAt") or now,
        "lastAttemptAt": now,
        "attemptCount": int(existing_failure.get("attemptCount") or 0) + 1,
        "lastRunMode": "manual_reset",
        "confirmationLevel": history_entry.get("confirmationLevel"),
        "confirmationSource": history_entry.get("confirmationSource"),
    }
    state = streak_state.mark_unconfirmed(
        account,
        target_name,
        reason=reason,
        now=now_dt,
        detail=history_entry.get("confirmationDetail") or "",
    )
    if (
        str(state.get("status") or "")
        != streak_state.STATE_FAILED_RETRYABLE
        or str(state.get("lastErrorCategory") or "") != "send_unconfirmed"
        or streak_state._parse_time(state.get("resetAt")) != now_dt
    ):
        return False
    history[target_name] = history_entry
    queue[target_name] = queue_entry
    account["message_history"] = history
    account["failure_queue"] = queue
    return True


def manual_retry_config(config):
    """Config for a single-target manual retry: one task, no anti-burst delay."""
    retry_config = dict(config)
    retry_config["taskCount"] = 1
    strategy = dict(retry_config.get("sendStrategy") or {})
    strategy["accountStartDelaySecondsMin"] = 0
    strategy["accountStartDelaySecondsMax"] = 0
    retry_config["sendStrategy"] = strategy
    return retry_config


def manual_retry_channel(config):
    """Sender a manual retry must use, mirroring ``_split_sender_modes``.

    A retry that always drove the browser would contradict a protocol-primary
    deployment and record evidence the operator cannot trust, so the channel is
    derived from the same switch the scheduled run uses.
    """
    return "protocol" if config.get("useProtocolSender", True) else "browser"


def login_desktop_api_url():
    settings = get_app_settings(force_reload=True)
    configured = os.getenv("SPARKFLOW_LOGIN_DESKTOP_API_URL") or settings.get("login_desktop_api_url")
    return str(configured or "http://127.0.0.1:18090").rstrip("/")


def _login_desktop_port_open(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=1):
            return True
    except OSError:
        return False


def ensure_login_desktop_running() -> bool:
    """native 模式：登录桌面服务没在跑就本机拉起来。

    Swift 外壳只在 App 启动时拉一次；用户点过「关闭登录界面」、进程崩掉、
    或只单独启动了 Web 服务时，18090 会一直空着 —— 此时点「添加新账号」
    只会得到 503，看起来就像「独立浏览器弹不出来」。这里在用户**主动**
    发起登录时兜底重启（状态轮询不会触发，避免平白弹出浏览器）。
    """
    if login_desktop_display_mode() != "native":
        return False
    parsed = urlsplit(login_desktop_api_url())
    host = parsed.hostname or "127.0.0.1"
    port = int(parsed.port or 18090)
    if _login_desktop_port_open(host, port):
        return True

    base = Path(__file__).resolve().parents[2]
    script = base / "app" / "login_desktop_server.py"
    python = base / "venv" / "bin" / "python"
    if not script.is_file() or not python.is_file():
        logger.warning("login-desktop script/python missing: %s %s", script, python)
        return False

    env = os.environ.copy()
    env.update(
        {
            "LOGIN_DESKTOP_MODE": "native",
            "LOGIN_DESKTOP_API_PORT": str(port),
            "LOGIN_PROFILE_DIR": str(base / "state" / "login-profile"),
            "LOGIN_DESKTOP_PROXY_MODE": "direct",
            "LOGIN_DESKTOP_IDLE_TIMEOUT_SECONDS": "7200",
            "PLAYWRIGHT_BROWSERS_PATH": str(base / "ms-playwright"),
            "PYTHONUNBUFFERED": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "LANG": "en_US.UTF-8",
        }
    )
    log_path = base / "logs" / "login-desktop.log"
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8") as handle:
            subprocess.Popen(
                [str(python), str(script)],
                cwd=str(base / "app"),
                env=env,
                stdout=handle,
                stderr=handle,
                start_new_session=True,
            )
    except OSError as exc:
        logger.warning("failed to start login-desktop: %s", exc)
        return False

    for _ in range(40):
        time.sleep(0.3)
        if _login_desktop_port_open(host, port):
            logger.info("login-desktop started on %s:%s", host, port)
            return True
    logger.warning("login-desktop did not come up on %s:%s", host, port)
    return False


def login_desktop_display_mode() -> str:
    settings = get_app_settings(force_reload=True)
    configured = os.getenv("SPARKFLOW_LOGIN_DESKTOP_MODE") or settings.get("login_desktop_mode")
    # macOS 桌面封装版：本机就有图形会话，登录用真实 Chromium 窗口（native），
    # 不需要 Docker 里的 noVNC。注意 macOS 的 os.name 是 "posix"，要认 sys.platform。
    native_hosts = os.name == "nt" or sys.platform == "darwin"
    mode = str(configured or ("native" if native_hosts else "novnc")).strip().lower()
    if mode == "native" and not native_hosts:
        return "novnc"
    return mode if mode in {"native", "novnc"} else "novnc"


def login_desktop_public_url(request: Request) -> str:
    settings = get_app_settings(force_reload=True)
    configured_url = str(
        os.getenv("SPARKFLOW_LOGIN_DESKTOP_PUBLIC_URL")
        or settings.get("login_desktop_public_url")
        or ""
    ).strip()
    if configured_url:
        return configured_url
    if login_desktop_display_mode() == "native":
        return ""

    return (
        "/login-desktop/proxy/vnc.html"
        "?autoconnect=1&resize=scale&view_only=0"
        "&path=login-desktop/proxy/websockify"
    )


def login_desktop_novnc_http_url() -> str:
    return str(os.getenv("SPARKFLOW_LOGIN_DESKTOP_NOVNC_URL") or "http://login-desktop:6080").rstrip("/")


def login_desktop_novnc_ws_url() -> str:
    return str(os.getenv("SPARKFLOW_LOGIN_DESKTOP_NOVNC_WS_URL") or "ws://login-desktop:6080/websockify")


# --- 群聊保活（本地旁路功能，配置存在 config.json -> groupPing）--------------
GROUP_PING_DEFAULTS = {
    **gp_state.GLOBAL_DEFAULTS,
    # 下面两个是旧版全局字段，只为兼容老配置的读取，新代码不再写
    "enabled": False,
    "groups": [],
}


def group_ping_state_path() -> Path:
    return gp_state.STATE_PATH


def group_ping_settings() -> dict:
    """共用项：发送周期、时段、发送内容。

    三个账号发一样的话、一样的频率，改一次全都改；每个账号只管自己的
    「是否启用」和「保活哪几个群」，见 ``group_ping_account_block``。
    """
    settings = dict(GROUP_PING_DEFAULTS)
    settings.update(gp_state.global_settings(get_config(force_reload=True) or {}))
    return settings


def group_ping_state(accounts=None) -> dict:
    if accounts is None:
        accounts = get_userData(force_reload=True) or []
    return gp_state.load_state(list(accounts or []))


def _visible_group_accounts(accounts) -> list:
    return [row for row in (accounts or []) if row.get("enabled", True) and gp_state.account_key(row)]


def account_send_blocks(accounts, state=None) -> list:
    """「发送设置」页的主结构：每个账号一整块。

    一个账号里同时装着它的好友续火花设置和群聊保活设置，页面上按账号顺序
    往下排；侧边栏也用这份数据渲染成账号名。
    """
    accounts = list(accounts or [])
    visible = _visible_group_accounts(accounts)
    config = get_config(force_reload=True) or {}
    state = group_ping_state(accounts) if state is None else state
    blocks = []
    for index, account in enumerate(visible):
        key = gp_state.account_key(account)
        send = account_cfg.send_settings(config, account)
        group = account_cfg.group_settings(config, account, index=index)
        bucket = gp_state.bucket(state, account, create=False)
        group_names = gp_state.group_names(bucket)
        allow = set(group["groups"])
        records = sorted(
            gp_state.records(bucket),
            key=lambda item: str(item[1].get("lastSent") or ""),
            reverse=True,
        )
        blocks.append(
            {
                "key": key,
                "unique_id": str(account.get("unique_id") or ""),
                "username": str(account.get("username") or account.get("unique_id") or "未命名账号"),
                "enabled": bool(account.get("enabled", True)),
                "streak_enabled": bool(account_cfg.streak_enabled(config, account)),
                "avatar": avatar_proxy_url(account.get("account_avatar")),
                # None = 还没探测过（老账号），保持显示；False = 旧版界面没有表情面板
                "chat_emoji_supported": account.get("chat_emoji_supported"),
                "friends_cache": list(account.get("friends_cache") or []),
                "friends_updated_at": account.get("friends_cache_updated_at") or "",
                "targets": list(account.get("targets") or []),
                "avatars": {
                    name: avatar_proxy_url(url)
                    for name, url in (account.get("friend_avatars") or {}).items()
                    if avatar_proxy_url(url)
                },
                "send": send,
                "send_window": str(send.get("window") or ""),
                # 「发送时间」= 当天几点开始发。老配置只有 window（10-18 这种），
                # 这里换算成 HH:MM 给时间选择器用，避免输入框是空的。
                "send_window_start": _window_start_time(send),
                "group": group,
                "group_window_start": _window_start_time(group),
                "group_names": group_names,
                "group_avatars": {
                    name: avatar_proxy_url(url)
                    for name, url in gp_state.group_avatars(bucket).items()
                    if avatar_proxy_url(url)
                },
                "group_records": [
                    {
                        "name": name,
                        "lastSent": str(info.get("lastSent") or ""),
                        "message": str(info.get("message") or ""),
                        "lastError": str(info.get("lastError") or ""),
                    }
                    for name, info in records
                ],
                "group_scope_count": len([n for n in group_names if n in allow]),
                "group_scanned": bool(group_names),
            }
        )
    return blocks


def group_ping_account_block(account, index, config, state) -> dict:
    """一个账号在群保活页上要显示的全部内容（群列表、头像、勾选、发送记录）。"""
    settings = gp_state.account_settings(config, account, index=index)
    bucket = gp_state.bucket(state, account, create=False)
    names = gp_state.group_names(bucket)
    allow = set(settings["groups"])
    records = sorted(
        gp_state.records(bucket),
        key=lambda item: str(item[1].get("lastSent") or ""),
        reverse=True,
    )
    return {
        "key": gp_state.account_key(account),
        "unique_id": str(account.get("unique_id") or ""),
        "username": str(account.get("username") or account.get("unique_id") or "未命名账号"),
        "enabled": settings["enabled"],
        "groups": settings["groups"],
        "names": names,
        "avatars": {
            name: avatar_proxy_url(url)
            for name, url in gp_state.group_avatars(bucket).items()
            if avatar_proxy_url(url)
        },
        "records": [
            {
                "name": name,
                "lastSent": str(info.get("lastSent") or ""),
                "message": str(info.get("message") or ""),
                "lastError": str(info.get("lastError") or ""),
            }
            for name, info in records
        ],
        # 勾了哪些就是保活范围；一个都没勾就是不发任何群
        "scopeCount": len([n for n in names if n in allow]),
        "scanned": bool(names),
    }


def group_ping_blocks(accounts=None, state=None) -> list:
    """按账号排好的群保活数据，模板直接 for 一遍就是每个账号一张卡。"""
    accounts = list(accounts if accounts is not None else (get_userData(force_reload=True) or []))
    visible = _visible_group_accounts(accounts)
    config = get_config(force_reload=True) or {}
    state = group_ping_state(accounts) if state is None else state
    return [
        group_ping_account_block(account, index, config, state)
        for index, account in enumerate(visible)
    ]


def group_ping_summary(accounts=None, state=None, config=None, settings=None) -> dict:
    """群聊保活的汇总（今日页右侧卡片用），跨所有账号统计。"""
    settings = group_ping_settings() if settings is None else settings
    accounts = list(accounts if accounts is not None else (get_userData(force_reload=True) or []))
    visible = _visible_group_accounts(accounts)
    config = (get_config(force_reload=True) or {}) if config is None else config
    state = group_ping_state(accounts) if state is None else state
    interval = max(1, int(settings.get("intervalDays") or 7))
    now = datetime.now(timezone.utc)
    today = datetime.now().date()

    rows = []
    sent_today = 0
    sent_total = 0
    last_sent_at = None
    group_total = 0
    enabled_any = False

    for index, account in enumerate(visible):
        acfg = gp_state.account_settings(config, account, index=index)
        if not acfg["enabled"]:
            # 这个账号的群保活没开：它的群不该算进「今日要保活」的总数里，
            # 否则会出现「只开了 9 个群，页面显示 11 个」。
            continue
        enabled_any = True
        # 每个账号可以有自己的保活周期，due 必须按账号算，不能全用全局那份。
        account_interval = max(1, int(acfg.get("intervalDays") or interval))
        bucket = gp_state.bucket(state, account, create=False)
        names = gp_state.group_names(bucket)
        allow = set(acfg["groups"])
        # 勾了哪些就统计哪些；一个都没勾就是 0 个。
        scope = [name for name in names if name in allow]
        group_total += len(scope)
        for name in scope:
            info = bucket.get(name) or {}
            raw = str(info.get("lastSent") or "")
            last = None
            if raw:
                try:
                    last = datetime.fromisoformat(raw.replace("Z", "+00:00"))
                    if last.tzinfo is None:
                        last = last.replace(tzinfo=timezone.utc)
                except ValueError:
                    last = None
            if last is None:
                rows.append(
                    {
                        "name": name,
                        "account": str(account.get("username") or ""),
                        "lastSent": "",
                        "nextDue": "待发送",
                        "daysLeft": 0,
                        "due": True,
                    }
                )
                continue
            due_at = last + timedelta(days=account_interval)
            days_left = max(0, (due_at - now).days)
            sent_total += 1
            local_last = last.astimezone()
            if local_last.date() == today:
                sent_today += 1
            if last_sent_at is None or local_last > last_sent_at:
                last_sent_at = local_last
            rows.append(
                {
                    "name": name,
                    "account": str(account.get("username") or ""),
                    "lastSent": local_last.strftime("%m-%d %H:%M"),
                    "nextDue": due_at.astimezone().strftime("%m-%d"),
                    "daysLeft": days_left,
                    "due": due_at <= now,
                }
            )

    rows.sort(key=lambda item: (item["daysLeft"], item["name"]))
    return {
        "enabled": enabled_any,
        "intervalDays": interval,
        "window": f"{settings.get('windowStartHour')}-{settings.get('windowEndHour')}",
        "message": " / ".join(settings.get("messageVariants") or [])
        or str(settings.get("messageTemplate") or ""),
        "rows": rows,
        "dueCount": sum(1 for row in rows if row["due"]),
        "groupCount": group_total,
        "accountCount": len(visible),
        # 今日页右侧卡片用的三个数字：今天保活了几个群、累计覆盖几个群、最近一次时间
        "todaySentCount": sent_today,
        "sentCount": sent_total,
        # 还需要保活的群数：总群数减去本轮内已经发过的。只统计有记录的群会漏掉
        # 「从没保活过」的群，那批恰恰是最该发的一批。
        "pendingCount": max(0, group_total - sum(1 for row in rows if not row["due"])),
        "lastSentDisplay": last_sent_at.strftime("%m-%d %H:%M") if last_sent_at else "",
    }


def group_ping_context(accounts=None) -> dict:
    accounts = list(accounts if accounts is not None else (get_userData(force_reload=True) or []))
    state = group_ping_state(accounts)
    return {
        "group_ping": group_ping_settings(),
        "group_ping_state": state,
        "group_accounts": group_ping_blocks(accounts, state),
        "group_names": [
            name
            for block in group_ping_blocks(accounts, state)
            for name in block["names"]
        ],
        "group_ping_summary": group_ping_summary(accounts, state),
    }


AUTO_REPLY_DEFAULTS = {
    "enabled": False,
    "scope": "friends",
    "targets": [],
    "systemPrompt": (
        "你在替机主回复抖音私信。要求：中文，口语，一到两句，不超过 {maxChars} 字；"
        "不暴露自己是 AI 或自动程序，不提「自动」「机器人」；不承诺具体时间、金额、见面；"
        "遇到借钱、转账、验证码、隐私、约见这类事，只回一句「我看看，晚点回你」；"
        "不发表情包、不加链接、不重复对方原话。"
    ),
    "maxChars": 60,
    "maxTokens": 400,
    "signature": "",
    "historyMessages": 50,
    "baseUrl": "https://token.sensenova.cn/v1",
    "model": "deepseek-v4-flash",
    "apiKey": "",
    "pollSeconds": 5,
    "ignoreKeywords": ["转账", "借钱", "借我", "验证码", "银行卡", "密码", "身份证", "支付宝", "微信支付"],
}


def auto_reply_settings() -> dict:
    settings = dict(AUTO_REPLY_DEFAULTS)
    stored = (get_config(force_reload=True) or {}).get("autoReply") or {}
    settings.update({k: v for k, v in stored.items() if v is not None})
    return settings


def auto_reply_account_key(account) -> str:
    row = account or {}
    return str(row.get("account_ref") or row.get("unique_id") or "").strip()


def auto_reply_account_bucket(config, account) -> dict:
    """config.autoReply.accounts[key] 里这个账号的覆盖项。"""
    stored = (config or {}).get("autoReply") or {}
    accounts = stored.get("accounts")
    key = auto_reply_account_key(account)
    if not key or not isinstance(accounts, dict):
        return {}
    entry = accounts.get(key)
    return dict(entry) if isinstance(entry, dict) else {}


def auto_reply_state_path() -> Path:
    return Path(__file__).resolve().parents[2] / "state" / "auto-reply.json"


def auto_reply_conversation_names() -> dict:
    """daemon 最近一次全量扫描看到的会话名：{"friends": [...], "groups": [...]}。

    设置页「按会话定制」用它列出会话，避免让用户手填会话名——手填容易拼错，
    和列表对不上就会静默回退到默认提示词，等于没配。daemon 没跑过则返回空。
    """
    paths = auto_reply_daemon_paths()
    try:
        data = json.loads(paths["state"].read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(data, dict):
        return {}
    names = data.get("conversationNames")
    if not isinstance(names, dict):
        return {}
    friends = [str(item) for item in (names.get("friends") or []) if str(item).strip()]
    groups = [str(item) for item in (names.get("groups") or []) if str(item).strip()]
    raw_avatars = data.get("conversationAvatars")
    avatars = {}
    if isinstance(raw_avatars, dict):
        avatars = {
            str(key): str(value)
            for key, value in raw_avatars.items()
            if str(key).strip() and str(value).strip()
        }
    return {"friends": friends, "groups": groups, "avatars": avatars}


def auto_reply_view() -> dict:
    settings = auto_reply_settings()
    try:
        state = json.loads(auto_reply_state_path().read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        state = {}
    if not isinstance(state, dict):
        state = {}

    today = datetime.now().strftime("%Y-%m-%d")
    daily = state.get("_daily") or {}
    daily_count = int(daily.get("count") or 0) if str(daily.get("date") or "") == today else 0

    records = []
    for name, item in state.items():
        if name.startswith("_") or not isinstance(item, dict):
            continue
        raw = str(item.get("at") or "")
        if not raw:
            continue
        try:
            moment = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=timezone.utc)
            display = moment.astimezone().strftime("%m-%d %H:%M")
        except ValueError:
            display = raw[:16]
        records.append(
            {
                "name": name,
                "at": raw,
                "atDisplay": display,
                "lastPeer": str(item.get("lastPeer") or ""),
                "lastReply": str(item.get("lastReply") or ""),
                "count": int(item.get("count") or 0),
            }
        )
    records.sort(key=lambda item: item["at"], reverse=True)

    last_check = str(state.get("_lastCheck") or "")
    last_check_display = ""
    if last_check:
        try:
            moment = datetime.fromisoformat(last_check.replace("Z", "+00:00"))
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=timezone.utc)
            last_check_display = moment.astimezone().strftime("%m-%d %H:%M")
        except ValueError:
            last_check_display = last_check[:16]

    key = str(settings.get("apiKey") or "")
    if len(key) > 8:
        mask = f"{key[:3]}…{key[-4:]}"
    else:
        mask = "已配置" if key else ""

    # 可靠的「正在监听」判定：alive 为真、且状态不是 stopped、且没有被手动停止标记。
    # 用 status 兜底，避免僵尸进程导致 alive 误判为 True 时按钮卡在「停止监听」。
    _ds = auto_reply_daemon_state()
    # 只要没有任何账号开着自动回复，就不该显示「监听中」——进程可能还活着在待命。
    _any_account_on = False
    try:
        for _row in get_userData(force_reload=False) or []:
            if not _row.get("enabled", True):
                continue
            if auto_reply_account_bucket(
                get_config(force_reload=False) or {}, _row
            ).get("enabled") is True:
                _any_account_on = True
                break
    except Exception:  # noqa: BLE001
        _any_account_on = False
    _listening = (
        bool(_ds.get("alive"))
        and str(_ds.get("status") or "") != "stopped"
        and not _ds.get("manuallyStopped")
        and _any_account_on
    )
    # 「按会话定制」要列的会话 = 检测到的 ∪ 已配过提示词的（后者可能暂时不在线，
    # 但配置得保留，不能因为没扫到就消失）
    _gp = settings.get("groupPrompts") if isinstance(settings.get("groupPrompts"), dict) else {}
    _fp = settings.get("friendPrompts") if isinstance(settings.get("friendPrompts"), dict) else {}
    _names = auto_reply_conversation_names()
    _conv = {
        "groups": list(dict.fromkeys(list(_names.get("groups") or []) + list(_gp.keys()))),
        "friends": list(dict.fromkeys(list(_names.get("friends") or []) + list(_fp.keys()))),
    }

    # 按账号分开的视图：每个启用账号一块，各自有会话列表和自己的会话配置。
    _config = get_config(force_reload=True) or {}
    _global_conv_cfg = (
        ((_config.get("autoReply") or {}).get("conversationConfigs")) or {}
    )
    _per_convs = state.get("accountConversations") or {}
    _global_cfg_enabled = bool(settings.get("enabled"))
    accounts = []
    for _row in get_userData(force_reload=False) or []:
        if not _row.get("enabled", True):
            continue
        _key = auto_reply_account_key(_row)
        if not _key:
            continue
        _bucket = auto_reply_account_bucket(_config, _row)
        _cfg_map = _bucket.get("conversationConfigs")
        if _cfg_map is None:
            _cfg_map = _global_conv_cfg
        _conv_state = _per_convs.get(_key)
        if not isinstance(_conv_state, dict):
            # 老版本 daemon 只发布了全局会话列表：第一个账号先用它兜底
            _conv_state = (
                {
                    "groups": list(_names.get("groups") or []),
                    "friends": list(_names.get("friends") or []),
                    "avatars": dict(_names.get("avatars") or {}),
                }
                if not _per_convs and not accounts
                else {"groups": [], "friends": [], "avatars": {}}
            )
        accounts.append(
            {
                "key": _key,
                "unique_id": str(_row.get("unique_id") or ""),
                "name": str(_row.get("username") or _row.get("unique_id") or ""),
                "avatar": avatar_proxy_url(_row.get("account_avatar")),
                "enabled": _bucket.get("enabled") is True,
                "model": str(_bucket.get("model") or settings.get("model") or ""),
                "systemPrompt": str(_bucket.get("systemPrompt") or ""),
                "ignoreKeywords": [
                    str(x) for x in (_bucket.get("ignoreKeywords") or []) if str(x).strip()
                ],
                "groupReplyPolicy": str(
                    _bucket.get("groupReplyPolicy")
                    or settings.get("groupReplyPolicy")
                    or "smart"
                ),
                "configs": {
                    str(name): dict(entry)
                    for name, entry in (_cfg_map or {}).items()
                    if isinstance(entry, dict)
                },
                "groups": [str(n) for n in (_conv_state.get("groups") or [])],
                "friends": [str(n) for n in (_conv_state.get("friends") or [])],
                "avatars": {
                    str(name): avatar_proxy_url(url)
                    for name, url in (_conv_state.get("avatars") or {}).items()
                    if avatar_proxy_url(url)
                },
                "hasBucket": bool(_bucket),
            }
        )
    # 监听的浏览器只跑「第一个启用账号」（同 bin/auto_reply_daemon.py 的
    # session_account_name），页面上必须写清楚是谁，否则多账号时分不清回复来源。
    _account = {}
    try:
        for _row in get_userData(force_reload=False) or []:
            if _row.get("enabled", True):
                _account = {
                    "name": str(_row.get("username") or _row.get("unique_id") or ""),
                    "avatar": avatar_proxy_url(_row.get("account_avatar")),
                }
                break
    except Exception:  # noqa: BLE001 - 读不到账号不该让整页失败
        _account = {}
    return {
        "lastCheckDisplay": last_check_display,
        "dailyCount": daily_count,
        "records": records[:10],
        "apiKeyMask": mask,
        "daemon": _ds,
        "listening": _listening,
        "account": _account,
        "accounts": accounts,
        "conversationNames": _conv,
        # 头像统一走 /media/avatar 代理 + 本地缓存，和续火花那边一致：
        # 直接引抖音 CDN 会在签名过期或断网时裂图。
        "conversationAvatars": {
            str(name): avatar_proxy_url(url)
            for name, url in (_names.get("avatars") or {}).items()
            if avatar_proxy_url(url)
        },
        "conversationConfigs": (
            settings.get("conversationConfigs")
            if isinstance(settings.get("conversationConfigs"), dict)
            else {}
        ),
        "groupPrompts": _gp,
        "friendPrompts": _fp,
    }


def auto_reply_daemon_script() -> Path:
    return Path(__file__).resolve().parents[2] / "bin" / "auto_reply_daemon.py"


def auto_reply_daemon_paths():
    base = Path(__file__).resolve().parents[2]
    return {
        "state": base / "state" / "auto-reply-daemon.json",
        "stop": base / "state" / "auto-reply-daemon.stop",
        "request": base / "state" / "auto-reply.request.json",
        "err": base / "logs" / "auto-reply.err.log",
    }


def auto_reply_daemon_state() -> dict:
    paths = auto_reply_daemon_paths()
    try:
        data = json.loads(paths["state"].read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            data = {}
    except (OSError, json.JSONDecodeError):
        data = {}
    pid = data.get("pid")
    age = None
    updated = str(data.get("updatedAt") or "")
    if updated:
        try:
            moment = datetime.fromisoformat(updated.replace("Z", "+00:00"))
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=timezone.utc)
            age = max(0, int((datetime.now(timezone.utc) - moment).total_seconds()))
        except ValueError:
            age = None

    alive = False
    if isinstance(pid, int) and pid > 0:
        try:
            os.kill(pid, 0)
            alive = True
        except PermissionError:
            alive = True
        except OSError:
            alive = False
    # 退出后的进程可能变成僵尸，os.kill 仍然成功；用状态和心跳兜底
    if alive and (str(data.get("status") or "") == "stopped" or (age is not None and age > 90)):
        alive = False
    manually_stopped = bool(paths["stop"].exists())
    return {**data, "alive": alive, "heartbeatAge": age, "manuallyStopped": manually_stopped}


def _purge_auto_reply_queue(names=None, account=None):
    """把已经关掉自动回复的会话/账号从待回复队列里清走。

    队列是磁盘上的持久文件，关掉开关不会自动出队，否则「执行进度 → 进行中」
    还挂着一堆不该再回复的会话。
    """
    path = Path(__file__).resolve().parents[2] / "state" / "auto-reply-queue.json"
    try:
        rows = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return 0
    if not isinstance(rows, list):
        return 0
    names = set(names or [])
    kept = [
        row
        for row in rows
        if not (
            isinstance(row, dict)
            and (
                (names and row.get("name") in names)
                or (account and row.get("account") == account)
            )
        )
    ]
    removed = len(rows) - len(kept)
    if removed:
        try:
            path.write_text(json.dumps(kept, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            return 0
    return removed


def _normalize_hhmm(value) -> str:
    """把 9:5 / 09:05 / 09:05:00 统一成 HH:MM，非法就返回空串。"""
    raw = str(value or "").strip()
    if not raw:
        return ""
    match = re.match(r"^(\d{1,2}):(\d{2})", raw)
    if not match:
        return ""
    hour, minute = int(match.group(1)), int(match.group(2))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return ""
    return f"{hour:02d}:{minute:02d}"


def next_run_label(snapshot, friend_pending, group_due):
    """新调度下的「下一轮」：按账号 sendAt，而不是旧的 20 分钟窗口。"""
    if friend_pending or group_due:
        now = datetime.now()
        # 有失败目标在等重试时，「下一轮」应该是 上次失败 + 重试间隔，
        # 而不是按 sendAt 推到明天。
        try:
            earliest = None
            config = get_config(force_reload=False) or {}
            for account in get_userData(force_reload=False) or []:
                if not account.get("enabled", True):
                    continue
                gap = int(account_cfg.send_settings(config, account).get("retryAfterMinutes") or 0)
                if gap <= 0:
                    continue
                for entry in (account.get("failure_queue") or {}).values():
                    raw = str((entry or {}).get("lastAttemptAt") or "")
                    if not raw:
                        continue
                    try:
                        when = datetime.fromisoformat(raw.replace("Z", "+00:00")).astimezone().replace(tzinfo=None)
                    except ValueError:
                        continue
                    if when.date() != now.date():
                        continue
                    candidate = when + timedelta(minutes=gap)
                    if earliest is None or candidate < earliest:
                        earliest = candidate
            if earliest is not None:
                if earliest <= now:
                    return "立即重试"
                return earliest.strftime("%H:%M") + " 重试"
            # 没有失败记录、但今天还有没发出去的目标：说明已经过点还没轮到，
            # 下一轮调度（5 分钟一次）就会发，不该显示成明天。
            enabled_refs = set()
            for account in get_userData(force_reload=False) or []:
                if not account.get("enabled", True):
                    continue
                if not account_cfg.streak_enabled(config, account):
                    continue
                send = account_cfg.send_settings(config, account)
                raw_at = str(send.get("sendAt") or "").strip()
                try:
                    hour, minute = [int(part) for part in raw_at.split(":")[:2]]
                except (ValueError, IndexError):
                    continue
                if now.hour * 60 + now.minute >= hour * 60 + minute:
                    enabled_refs.add(str(account.get("account_ref") or ""))
            if enabled_refs:
                for row in (snapshot or {}).get("accounts") or []:
                    if row.get("group_rows"):
                        continue
                    if str(row.get("account_ref") or "") not in enabled_refs:
                        continue
                    if int(row.get("total_targets") or 0) > len(row.get("confirmed_targets") or []):
                        return "下一轮调度（5 分钟内）"
        except Exception:  # noqa: BLE001 - 展示降级
            pass
        best = None
        for account in get_userData(force_reload=False) or []:
            if not account.get("enabled", True):
                continue
            send = account_cfg.send_settings(get_config(force_reload=False) or {}, account)
            raw = str(send.get("sendAt") or send.get("windowStart") or "").strip()
            if not raw:
                continue
            try:
                hour, minute = [int(part) for part in raw.split(":")[:2]]
            except (ValueError, IndexError):
                continue
            candidate = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if candidate <= now:
                candidate = candidate + timedelta(days=1)
            if best is None or candidate < best:
                best = candidate
        if best is None:
            return "等待触发"
        return best.strftime("%m-%d %H:%M")
    return "今天已完成"


def build_detail_payload(snapshot):
    """今日页弹窗用的精简明细：每个账号下各状态的好友（带头像），以及群保活行。"""
    payload = {"streak": [], "group": []}
    accounts_raw = {str(a.get("account_ref") or ""): a for a in (get_userData(force_reload=False) or [])}
    _all_accounts = list(get_userData(force_reload=False) or [])
    all_group_avatars = {}
    try:
        _state = gp_state.load_state(_all_accounts)
        for _acc in _all_accounts:
            all_group_avatars.update(
                gp_state.group_avatars(
                    gp_state.bucket(_state, _acc, create=False)
                )
            )
    except Exception:  # noqa: BLE001 - 头像缺失不影响明细
        all_group_avatars = {}

    def person(label, avatars):
        name = str(label or "").strip()
        if not name:
            return None
        url = str(avatars.get(name) or "")
        return {"name": name, "avatar": avatar_proxy_url(url) if url else ""}

    for row in (snapshot or {}).get("accounts") or []:
        if row.get("group_rows") or str(row.get("account_ref") or "").startswith("group::"):
            # 群头像在 gp_state 的 _avatars 里（全局合并，群名可能带账号前缀）
            def _group_avatar(name):
                if not all_group_avatars:
                    return ""
                raw = all_group_avatars.get(name) or all_group_avatars.get(name.split(" · ")[-1])
                return avatar_proxy_url(raw) if raw else ""

            groups = [
                {
                    "name": str(item.get("name") or ""),
                    "due": bool(item.get("due")),
                    "lastSent": str(item.get("lastSent") or ""),
                    "nextDue": str(item.get("nextDue") or ""),
                    "avatar": _group_avatar(str(item.get("name") or "")),
                }
                for item in row.get("group_rows") or []
            ]
            payload["group"].append({"account": str(row.get("username") or ""), "groups": groups})
            continue

        avatars = dict((accounts_raw.get(str(row.get("account_ref") or "")) or {}).get("friend_avatars") or {})

        def people(rows):
            out = []
            for item in rows or []:
                label = item.get("name") or item.get("target") or item.get("targetRef") if isinstance(item, dict) else item
                entry = person(label, avatars)
                if entry:
                    out.append(entry)
            return out

        payload["streak"].append(
            {
                "account": str(row.get("username") or ""),
                "confirmed": people(row.get("confirmed_targets")),
                "pending": people(row.get("pending_targets")),
                "failed": people(row.get("failed_targets")),
                "unconfirmed": people(row.get("unconfirmed_targets")),
            }
        )
    return payload


def _window_start_time(send) -> str:
    raw = str((send or {}).get("sendAt") or "").strip()
    if raw:
        return raw
    window = str((send or {}).get("window") or "").strip()
    if not window:
        return ""
    start = window.split("-")[0].strip()
    if not start:
        return ""
    if ":" in start:
        return start
    try:
        return f"{int(start):02d}:00"
    except ValueError:
        return ""


def _auto_reply_listening_state() -> dict:
    """守护进程状态 + 「有没有账号真的开着」。

    进程在待命（所有账号都关了自动回复）时不能显示「实时监听中」——
    用户看到的是"我没开它怎么还在跑"。
    """
    state = dict(auto_reply_daemon_state() or {})
    any_on = False
    try:
        config = get_config(force_reload=False) or {}
        for row in get_userData(force_reload=False) or []:
            if not row.get("enabled", True):
                continue
            if auto_reply_account_bucket(config, row).get("enabled") is True:
                any_on = True
                break
    except Exception:  # noqa: BLE001
        any_on = False
    state["alive"] = bool(state.get("alive")) and any_on
    state["accountsEnabled"] = any_on
    raw = str(state.get("lastScanAt") or "")
    if raw:
        try:
            moment = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=timezone.utc)
            state["lastScanDisplay"] = moment.astimezone().strftime("%H:%M:%S")
        except ValueError:
            state["lastScanDisplay"] = raw[11:19]
    else:
        state["lastScanDisplay"] = ""
    return state


def start_auto_reply_daemon() -> tuple[bool, str]:
    script = auto_reply_daemon_script()
    if not script.is_file():
        return False, "监听脚本缺失（bin/auto_reply_daemon.py）"
    state = auto_reply_daemon_state()
    if state.get("alive"):
        return True, "监听已在运行"
    paths = auto_reply_daemon_paths()
    env = dict(os.environ)
    env["PLAYWRIGHT_BROWSERS_PATH"] = str(Path(__file__).resolve().parents[2] / "ms-playwright")
    env["PYTHONUNBUFFERED"] = "1"
    try:
        err_handle = open(paths["err"], "ab")
    except OSError:
        err_handle = subprocess.DEVNULL
    try:
        # 注意：此处不再删除 stop 标记。stop 标记是用户「停止监听」留下的持久意图，
        # 只有显式的「启动监听」/「立即执行」路由才会清掉它。否则常驻/自动拉起路径
        # 启动的 daemon 会在循环首行看到标记并立刻退出，不会变成后台回复。
        # 刚停掉的实例可能还在关浏览器、没释放 flock，重试一次避免「点了没反应」
        for _attempt in range(2):
            subprocess.Popen(
                [sys.executable, str(script)],
                cwd=str(Path(__file__).resolve().parents[2] / "app"),
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=err_handle,
                start_new_session=True,
            )
            for _ in range(20):
                time.sleep(0.2)
                if auto_reply_daemon_state().get("alive"):
                    return True, "已启动实时监听"
    except OSError as exc:
        return False, f"启动失败：{exc}"
    finally:
        if hasattr(err_handle, "close"):
            err_handle.close()
    return False, "启动失败：进程没有持续运行，详情见 logs/auto-reply.err.log"


def stop_auto_reply_daemon() -> tuple[bool, str]:
    paths = auto_reply_daemon_paths()
    state = auto_reply_daemon_state()
    try:
        paths["stop"].write_text("stop", encoding="utf-8")
    except OSError:
        pass
    pid = state.get("pid")
    if isinstance(pid, int) and state.get("alive"):
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError as exc:
            return False, f"发送停止信号失败：{exc}"
        return True, "已通知监听停止"
    return True, "监听未在运行"


def auto_reply_script() -> Path:
    return Path(__file__).resolve().parents[2] / "bin" / "auto_reply.py"


def parse_group_window(raw: str):
    text = str(raw or "").strip().replace("：", ":").replace("~", "-").replace("～", "-")
    parts = [p.strip() for p in text.split("-") if p.strip()]
    if len(parts) != 2:
        raise ValueError("时段格式应为 10-18")
    hours = []
    for part in parts:
        hours.append(int(part.split(":")[0]))
    start, end = hours
    if not (0 <= start <= 23 and 0 <= end <= 24) or start == end:
        raise ValueError("时段不合法")
    return start, end


def login_desktop_api_headers():
    token = str(os.getenv("SPARKFLOW_LOGIN_DESKTOP_API_TOKEN") or "").strip()
    if not token:
        token_file = str(
            os.getenv("SPARKFLOW_LOGIN_DESKTOP_API_TOKEN_FILE") or ""
        ).strip()
        if token_file:
            try:
                token = Path(token_file).read_text(encoding="utf-8").strip()
            except OSError:
                token = ""
    return {"Authorization": f"Bearer {token}"} if token else {}


def fetch_login_desktop_asset(asset_path: str, query: str = ""):
    safe_path = quote(str(asset_path or "vnc.html").lstrip("/"), safe="/._-")
    url = f"{login_desktop_novnc_http_url()}/{safe_path}"
    if query:
        url = f"{url}?{query}"
    upstream_request = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(upstream_request, timeout=20) as upstream:
            headers = {
                key: value
                for key, value in upstream.headers.items()
                if key.lower() in {"content-type", "content-encoding", "cache-control", "etag", "last-modified"}
            }
            return upstream.status, headers, upstream.read()
    except (urllib.error.URLError, TimeoutError) as exc:
        raise RuntimeError(f"login-desktop noVNC proxy failed: {exc}") from exc


def call_login_desktop_json(path: str, *, method: str = "GET", payload: dict | None = None, timeout: int = 20):
    """Call the login-desktop API and keep the upstream status and body."""
    url = f"{login_desktop_api_url()}{path}"
    data = None
    headers = login_desktop_api_headers()
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    request = urllib.request.Request(url, method=method, data=data, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read().decode("utf-8", errors="replace")
            status = int(getattr(response, "status", 200))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        status = int(exc.code)
    except (urllib.error.URLError, TimeoutError) as exc:
        reason = getattr(exc, "reason", exc)
        raise RuntimeError(f"login-desktop unavailable: {reason}") from exc
    try:
        parsed = json.loads(body) if body.strip() else {}
    except ValueError:
        parsed = {}
    if not isinstance(parsed, dict):
        parsed = {}
    return status, parsed


def call_login_desktop(path: str, *, method: str = "GET", payload: dict | None = None, timeout: int = 20) -> dict:
    url = f"{login_desktop_api_url()}{path}"
    data = None
    headers = login_desktop_api_headers()
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    request = urllib.request.Request(url, method=method, data=data, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read().decode("utf-8", errors="replace")
            return json.loads(body) if body.strip() else {}
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        message = body
        try:
            payload = json.loads(body)
            detail = payload.get("detail") if isinstance(payload, dict) else None
            if isinstance(detail, dict):
                message = str(detail.get("message") or detail.get("code") or body)
            elif detail:
                message = str(detail)
        except (TypeError, ValueError):
            pass
        raise RuntimeError(f"login-desktop API error {exc.code}: {message}") from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        reason = getattr(exc, "reason", exc)
        raise RuntimeError(f"login-desktop unavailable: {reason}") from exc


async def _run_websocket_relays(*coroutines):
    tasks = {asyncio.create_task(coroutine) for coroutine in coroutines}
    try:
        _, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in pending:
            task.cancel()
        results = await asyncio.gather(*tasks, return_exceptions=True)
        for result in results:
            if isinstance(result, (ConnectionClosed, WebSocketDisconnect, asyncio.CancelledError)):
                continue
            if isinstance(result, BaseException):
                raise result
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


_FRIEND_REFRESH_TIMEOUT_SECONDS = 300
# Background login verification (D12): poll for a free browser, give up
# waiting after two hours, bound one check, and wait a little after a restart.
LOGIN_VERIFICATION_IDLE_POLL_SECONDS = 15
LOGIN_VERIFICATION_MAX_WAIT_SECONDS = 2 * 3600
LOGIN_VERIFICATION_TIMEOUT_SECONDS = 300
LOGIN_VERIFICATION_RESTART_DELAY_SECONDS = 30
_friend_refresh_active = set()
# Accounts with a Web-triggered patrol in flight (one uvicorn process).
_patrol_active = set()
_background_tasks = set()


def _start_background(coro):
    """Run a Web-triggered job in the background of the serving event loop."""
    task = asyncio.create_task(coro)
    # Keep a reference so the loop does not drop the task before it finishes.
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    return task


def friend_refresh_conflict(unique_id):
    """Return a conflict reason when this account already has a refresh running."""
    if normalize_unique_id(unique_id) in _friend_refresh_active:
        return "该账号已有好友刷新正在进行，请稍后重试"
    if normalize_unique_id(unique_id) in _patrol_active:
        return "该账号正在巡查，请稍后重试"
    active = get_login_lock()
    if active:
        return "登录工作区正在被使用，请等扫码登录结束后再刷新好友"
    return ""


def _incomplete_scan_message(reason):
    """Explain a read that stopped before the end of the friend list."""
    detail = f"（{reason}）" if reason else ""
    return f"本次读取不完整，已保留上一次的好友数据；请稍后重试。{detail}"


def _incomplete_scan_fields(reason):
    """Shared result fields for any read that stopped before the list ended.

    Both the synchronous route and the background job must classify a stalled
    scan and a read that ran past its budget the same way.
    """
    return {
        "error": _incomplete_scan_message(reason),
        "category": CATEGORY_INCOMPLETE_SCAN,
        "categoryLabel": CATEGORY_LABELS[CATEGORY_INCOMPLETE_SCAN],
        "retryable": True,
    }


# A save never removes or merges other account rows (issue #41 A3/A4): only an
# explicit user delete or merge may do that. Health clearing is shared with the
# CLI save through core.identity so both paths lift exactly the same flags.
HEALTH_CLEARING_KEYS = account_identity.LOGIN_HEALTH_FLAG_KEYS
LOGIN_RELATED_FAILURE_CATEGORIES = account_identity.LOGIN_RELATED_FAILURE_CATEGORIES


def _clear_login_health(account):
    account_identity.clear_login_health(account)


def write_login_verification(
    account_ref,
    token,
    outcome,
    *,
    category="",
    reason="",
    expected_uid="",
    actual_uid="",
    generation="",
):
    """Record a background login check on the account it was started for.

    outcome is "verified", "login_required", "identity_conflict" or
    "unverified". The token (and, for a new save, the login generation) ties the
    result to the save that queued it, so a stale check never touches a newer
    login. Records written before generations existed only carry the token and
    are still accepted on the token alone.
    """
    def mutate(accounts):
        target = account_by_ref(accounts, account_ref)
        current = dict((target or {}).get("login_verification") or {})
        if not target or not token or current.get("token") != token:
            # Deleted meanwhile, or a newer login replaced this one.
            return None, False
        if generation:
            # A CLI save (or any newer login) that kept the same token but moved
            # to a new generation must not be judged by this stale result.
            if account_identity.account_login_generation(target) != generation:
                return None, False
        finished_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        if outcome == "verified":
            # Only lift this check's own marker. The save already cleared the old
            # health flags; anything written since (an identity mismatch, a real
            # send failure today) is newer and must stay.
            target.pop("login_verification", None)
        elif outcome == "identity_conflict":
            if expected_uid and account_identity.account_uid(target) != expected_uid:
                # The binding changed since this check started; not ours to judge.
                return None, False
            target["identity_mismatch"] = {
                "kind": "platform_uid",
                "expected": expected_uid,
                "actual": actual_uid,
                "detectedAt": finished_at,
                "reason": "saved login belongs to a different platform UID",
            }
            target["login_verification"] = {
                "state": "identity_conflict",
                "token": token,
                "finishedAt": finished_at,
                "category": account_identity.CATEGORY_IDENTITY_CONFLICT,
                "reason": reason,
            }
        elif outcome == "login_required":
            target["login_required"] = True
            health = dict(target.get("account_health") or {})
            health.update(
                {
                    "healthy": False,
                    "category": category or CATEGORY_LOGIN_REQUIRED,
                    "reason": reason or "登录态已失效，需要重新登录",
                }
            )
            target["account_health"] = health
            target["login_verification"] = {
                "state": "login_required",
                "token": token,
                "finishedAt": finished_at,
                "reason": reason,
            }
        else:
            # Not confirmed either way (network, page or identity endpoint):
            # shown on the account, but sending is not paused for it.
            target["login_verification"] = {
                "state": "unverified",
                "token": token,
                "finishedAt": finished_at,
                "category": category,
                "reason": reason,
            }
        return dict(target), True

    return update_user_data(mutate, force_reload=True)



async def check_saved_login_identity(account):
    """After a usable login, check it still belongs to the record's bound UID.

    Returns ``(outcome, category, reason, expected_uid, actual_uid)``. A usable
    login is not proof of the right account; an unreadable identity is shown
    but does not pause sending; a legacy record (no bound UID) is not judged.
    """
    expected_uid = account_identity.account_uid(account)
    if not expected_uid:
        return "verified", "", "", "", ""
    try:
        trusted = await asyncio.to_thread(
            account_identity.fetch_trusted_identity,
            list(account.get("cookies") or []),
        )
    except account_identity.IdentityUnavailable as exc:
        return "unverified", account_identity.CATEGORY_IDENTITY_UNVERIFIED, str(exc), expected_uid, ""
    if trusted["uid"] != expected_uid:
        return (
            "identity_conflict",
            account_identity.CATEGORY_IDENTITY_CONFLICT,
            "保存的登录属于另一个平台 UID",
            expected_uid,
            trusted["uid"],
        )
    return "verified", "", "", expected_uid, trusted["uid"]

def find_same_name_account(accounts, username):
    """Accounts sharing a nickname, used to ask before adding a duplicate.

    Douyin nicknames are not unique, so this only narrows the candidates down;
    the operator still decides whether to update the existing row or create a
    separate account.
    """
    wanted = str(username or "").strip()
    if not wanted:
        return []
    return [
        item
        for item in accounts or []
        if str((item or {}).get("username") or "").strip() == wanted
    ]


def unique_id_owned_by_other(accounts, unique_id, current):
    """True when another Web user owns any row for this stored key.

    Duplicate rows for one ``unique_id`` are legacy data. The save path updates
    one row and then dedupes the rest, so the permission check has to look at
    the whole set: claiming an unassigned duplicate while another row for the
    same Douyin account belongs to someone else would strip their ownership.
    """
    normalized = normalize_unique_id(unique_id)
    for row in accounts or []:
        if normalize_unique_id(row.get("unique_id")) != normalized:
            continue
        if can_access_account(current, row):
            continue
        if account_owner_username(row.get("account_ref", "")):
            return True
    return False


def preferred_account_for_unique_id(accounts, unique_id, current):
    """Pick the row a save should update for one stored key.

    Duplicate rows for a single ``unique_id`` are legacy data. Prefer a row the
    caller may access so a save updates the user's own row instead of an
    unassigned duplicate that happens to sort first and would otherwise be
    deduped into the user's row.
    """
    normalized = normalize_unique_id(unique_id)
    fallback = None
    for row in accounts or []:
        if normalize_unique_id(row.get("unique_id")) != normalized:
            continue
        if can_access_account(current, row):
            return row
        if fallback is None:
            fallback = row
    return fallback


def rows_for_identity(accounts, uid, display_id=""):
    """Rows a login with this trusted UID may belong to.

    Rows bound to the UID are the answer when they exist. Otherwise legacy
    rows (no bound UID) whose stored key equals the UID or the ID the page
    displayed are candidates; they still need proof or a confirmation before
    the login is written to them.
    """
    bound = account_identity.accounts_bound_to(accounts, uid)
    if bound:
        return bound, "bound"
    # Old saves stored the digits-only form of whatever the page showed, so a
    # handle with letters ("abc123") lives under "123"; match both forms.
    shown = str(display_id or "").strip()
    keys = {str(uid or "").strip(), shown, normalize_unique_id(shown)} - {""}
    legacy = []
    for row in accounts or []:
        if account_identity.account_uid(row):
            continue
        stored = str(row.get("unique_id") or "").strip()
        if stored in keys or (stored and normalize_unique_id(stored) == uid and stored.isdigit()):
            legacy.append(row)
    return legacy, "legacy"


def identity_owned_by_other(accounts, uid, current, display_id=""):
    """True when a row this login maps to belongs to another Web user."""
    rows, _kind = rows_for_identity(accounts, uid, display_id)
    for row in rows:
        if can_access_account(current, row):
            continue
        if account_owner_username(row.get("account_ref", "")):
            return True
    return False


def may_claim_account(current, account):
    """The caller's own row, or an unassigned row a proven login may adopt."""
    if can_access_account(current, account):
        return True
    return not account_owner_username(account.get("account_ref", ""))


def preferred_row(rows, current):
    fallback = None
    for row in rows or []:
        if can_access_account(current, row):
            return row
        if fallback is None:
            fallback = row
    return fallback


class IdentityConflict(RuntimeError):
    """The login's trusted UID differs from the account it would update."""

    def __init__(self, message, *, account_ref="", expected_uid="", actual_uid=""):
        super().__init__(message)
        self.account_ref = account_ref
        self.expected_uid = expected_uid
        self.actual_uid = actual_uid


class NeedsIdentityConfirmation(RuntimeError):
    """A legacy record cannot be checked automatically; ask the operator once."""

    def __init__(self, message, *, account, fingerprint, uid, candidate_fingerprint=""):
        super().__init__(message)
        self.account_ref = str(account.get("account_ref", ""))
        self.username = str(account.get("username", ""))
        self.history_id = str(account.get("unique_id", ""))
        self.fingerprint = fingerprint
        self.uid = uid
        # Digest of the whole login candidate (UID + display/nickname + every
        # cookie with its metadata). Server-side only; never sent to the client.
        self.candidate_fingerprint = candidate_fingerprint


class LoginSavePermissionDenied(RuntimeError):
    """The live session or account assignment changed before saving."""


# Raised by the shared identity helpers too, so there is exactly one class.
AccountChangedConcurrently = account_identity.AccountChangedConcurrently


IDENTITY_SAVE_ERRORS = (
    IdentityConflict,
    NeedsIdentityConfirmation,
    AccountChangedConcurrently,
    account_identity.IdentityUnavailable,
)
IDENTITY_CONFIRMATION_TTL_SECONDS = 600


def identity_category_label(category):
    if category == account_identity.CATEGORY_IDENTITY_UNVERIFIED:
        return account_identity.IDENTITY_STATE_LABELS["unverified"]
    return CATEGORY_LABELS.get(category, CATEGORY_LABELS[CATEGORY_STRUCTURE_CHANGED])


# One-time migration confirmations live only in this process: they carry the
# record fingerprint and the candidate UID, never cookies or tokens, and the
# client only ever sees an opaque random key.
_identity_confirmations: dict[str, dict] = {}


def _issue_identity_confirmation(current, exc, route):
    now = time.monotonic()
    for key in [key for key, item in _identity_confirmations.items() if item["expires"] <= now]:
        _identity_confirmations.pop(key, None)
    token = secrets.token_urlsafe(24)
    _identity_confirmations[token] = {
        "username": str(current.get("username", "")),
        "session_id": str(current.get("session_id", "")),
        "route": route,
        "account_ref": exc.account_ref,
        "fingerprint": exc.fingerprint,
        "uid": exc.uid,
        "candidate_fingerprint": exc.candidate_fingerprint,
        "expires": now + IDENTITY_CONFIRMATION_TTL_SECONDS,
    }
    return token


def _take_identity_confirmation(token, current, route):
    """Consume a confirmation once; returns (record, problem)."""
    record = _identity_confirmations.pop(str(token or ""), None)
    if not record:
        return None, "确认已失效或已使用，请重新保存登录"
    if record["expires"] <= time.monotonic():
        return None, "确认已过期，请重新保存登录"
    if (
        record["username"] != str(current.get("username", ""))
        or record["session_id"] != str(current.get("session_id", ""))
        or record["route"] != route
    ):
        return None, "确认不属于当前会话，请重新保存登录"
    return record, ""


def _identity_error_response(exc, current, route, *, display_id=""):
    if isinstance(exc, NeedsIdentityConfirmation):
        token = _issue_identity_confirmation(current, exc, route)
        return JSONResponse(
            {
                "ok": False,
                "error": str(exc),
                "category": "identity_confirmation_required",
                "identityState": "pending_confirmation",
                "identityLabel": account_identity.IDENTITY_STATE_LABELS["pending_confirmation"],
                "identity_confirmation": {
                    "token": token,
                    "account_ref": exc.account_ref,
                    "username": exc.username,
                    "history_id": exc.history_id,
                    "history_id_type": "类型未知（可能是抖音号，也可能是平台 UID）",
                    "platform_uid": exc.uid,
                    "display_id": display_id,
                    "expires_in": IDENTITY_CONFIRMATION_TTL_SECONDS,
                },
            },
            status_code=409,
        )
    if isinstance(exc, IdentityConflict):
        return JSONResponse(
            {
                "ok": False,
                "error": str(exc),
                "category": account_identity.CATEGORY_IDENTITY_CONFLICT,
                "identityState": "conflict",
                "identityLabel": account_identity.IDENTITY_STATE_LABELS["conflict"],
                "hint": account_identity.IDENTITY_STATE_HINTS["conflict"],
                "retryable": False,
            },
            status_code=409,
        )
    if isinstance(exc, AccountChangedConcurrently):
        return JSONResponse(
            {"ok": False, "error": str(exc), "category": "account_changed", "retryable": True},
            status_code=409,
        )
    return JSONResponse(
        {
            "ok": False,
            "error": str(exc),
            "category": account_identity.CATEGORY_IDENTITY_UNVERIFIED,
            "categoryLabel": account_identity.IDENTITY_STATE_LABELS["unverified"],
            "identityState": "unverified",
            "retryable": True,
        },
        status_code=503,
    )


def legacy_identity_check(account) -> dict:
    """Read the UID a legacy record's own saved cookies log in as.

    Runs outside the data lock (it is a network call); the fingerprint lets the
    save refuse to use the answer if the record changed meanwhile.
    """
    check = {
        "account_ref": str(account.get("account_ref", "")),
        "fingerprint": account_identity.record_fingerprint(account),
        "uid": "",
        "reason": "",
    }
    if account_identity.account_uid(account):
        return check
    try:
        check["uid"] = account_identity.fetch_trusted_identity(list(account.get("cookies") or []))["uid"]
    except account_identity.IdentityUnavailable as exc:
        check["reason"] = str(exc)
    return check


def save_exported_login_result(
    login_result: dict,
    *,
    relogin_unique_id: str = "",
    relogin_account_ref: str = "",
    display_name: str = "",
    is_healthy: bool | None = True,
    verification_reason: str = "",
    verification_category: str = "",
    verification_token: str = "",
    identity: dict | None = None,
    legacy_check: dict | None = None,
    confirmation: dict | None = None,
    auto_matched: bool = False,
    expected_records: dict | None = None,
    principal_resolver=None,
    expected_principal: dict | None = None,
) -> tuple[dict, str]:
    """Write a login to the account its trusted platform UID belongs to.

    The match is decided before anything is written: the same bound UID
    updates the row in place (keeping its key, targets, history, owner and
    profile); a different bound UID is refused; a legacy row is bound only on
    proof from its own saved cookies or a confirmed one-time migration. Any
    refusal raises before the data file is written.
    """
    identity = dict(identity or login_result.get("identity") or {})
    uid = str(identity.get("uid") or "")
    if not account_identity.is_valid_uid(uid):
        raise account_identity.IdentityUnavailable("暂时无法核实账号身份，未保存本次登录，请稍后重试")
    username = str(display_name or login_result.get("username") or "").strip()
    cookies = list(login_result.get("cookies") or [])
    display_id = account_identity.display_id_from_text(
        login_result.get("display_id") or ""
    )
    if not cookies:
        raise RuntimeError("Exported login result is incomplete")
    if not username:
        username = display_id or uid
    # The whole candidate this save belongs to: the UID plus every parameter
    # that would change what gets written (nickname, displayed ID and the full
    # cookie list). A one-time confirmation is bound to this digest, so a
    # different candidate cannot reuse an older confirmation. Server-side only.
    candidate = account_identity.candidate_fingerprint(
        uid=uid,
        username=str(login_result.get("username") or ""),
        display_id=display_id,
        display_name=str(display_name or ""),
        cookies=cookies,
    )
    # Every saved login gets a new generation; a background check started for an
    # older generation must not touch this one (issue #41 A7).
    login_generation = account_identity.new_login_generation()

    def verify_snapshot(target, accounts):
        """Refuse when the chosen record changed since the pre-check snapshot.

        The snapshot is read before any network identity check; verifying inside
        the data lock keeps the compare-then-write atomic (issue #41 A8).
        """
        authorize_save(target, accounts)
        if expected_records is None:
            return
        ref = str((target or {}).get("account_ref") or "")
        if ref not in expected_records:
            raise AccountChangedConcurrently("目标账号在核实期间被新建或已删除，请重新保存")
        if account_identity.record_fingerprint(target) != expected_records[ref]:
            raise AccountChangedConcurrently("账号记录在核实期间被修改，请重新保存")

    def apply_health(account):
        """Record what is known about this login's usability on the account."""
        if is_healthy is None:
            # Saved before the login state was re-checked in a second browser:
            # the background verifier decides. Until then the account is not
            # paused, and the token lets a newer login supersede the check.
            _clear_login_health(account)
            account["login_verification"] = {
                "state": "verifying",
                "token": verification_token,
                "generation": login_generation,
                "startedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            }
            return
        account.pop("login_verification", None)
        if is_healthy:
            _clear_login_health(account)
            return
        # A verification that failed for a page or transport reason must not
        # masquerade as a logged-out account: only a real login failure sets
        # login_required, and the recorded category is the one the verifier found.
        # The identity itself is proven, so old identity markers go either way.
        account_identity.clear_identity_markers(account)
        category = str(verification_category or CATEGORY_LOGIN_REQUIRED)
        account["pending_login_verification"] = True
        if category in streak_state.LOGIN_FAILURE_CATEGORIES:
            account["login_required"] = True
        else:
            account.pop("login_required", None)
        existing_health = dict(account.get("account_health") or {})
        existing_health.update(
            {
                "healthy": False,
                "category": category,
                "reason": verification_reason or "login state could not be verified after login",
            }
        )
        account["account_health"] = existing_health

    def resolve_legacy(target, accounts):
        """Return the binding method for an unbound target, or raise."""
        others = [
            row
            for row in account_identity.accounts_bound_to(accounts, uid)
            if row is not target
        ]
        if others:
            raise IdentityConflict(
                "这个平台 UID 已绑定到另一条账号记录，不能再写入这条记录",
                account_ref=str(target.get("account_ref", "")),
                actual_uid=uid,
            )
        fingerprint = account_identity.record_fingerprint(target)
        ref = str(target.get("account_ref", ""))
        for evidence in (legacy_check, confirmation):
            if evidence and evidence.get("account_ref") == ref and evidence.get("fingerprint") != fingerprint:
                raise AccountChangedConcurrently("账号记录在核实期间被修改，请重新保存")
        if legacy_check and legacy_check.get("account_ref") == ref and legacy_check.get("uid"):
            if legacy_check["uid"] != uid:
                raise IdentityConflict(
                    "本次登录的平台 UID 与这条账号原来的登录不一致，未覆盖原账号",
                    account_ref=ref,
                    expected_uid=legacy_check["uid"],
                    actual_uid=uid,
                )
            return account_identity.BINDING_LEGACY_COOKIE, ""
        if confirmation:
            if confirmation.get("account_ref") != ref or confirmation.get("uid") != uid:
                raise AccountChangedConcurrently("确认已失效：本次登录或目标账号已变化，请重新保存")
            # The confirmation is bound to the exact candidate that was shown
            # (UID, nickname/display and every cookie); a different candidate
            # that happens to yield the same UID must not reuse it (issue #41 A5).
            if str(confirmation.get("candidate_fingerprint") or "") != candidate:
                raise AccountChangedConcurrently("本次登录的账号凭据与发起确认时不同，请重新保存")
            return account_identity.BINDING_CONFIRMED, str(confirmation.get("confirmed_by") or "")
        raise NeedsIdentityConfirmation(
            "这条旧账号记录无法自动核实身份，请确认本次登录的是原账号",
            account=target,
            fingerprint=fingerprint,
            uid=uid,
            candidate_fingerprint=candidate,
        )

    def authorize_save(target, accounts):
        # Resolve again inside the account-data lock, not from the principal
        # captured before the network await. Check live ownership even when a
        # caller still has an old account_refs list.
        if principal_resolver is None:
            return
        live = principal_resolver()
        previous = expected_principal or {}
        if not live or any(
            live.get(key) != previous.get(key)
            for key in ("username", "role", "session_id")
        ):
            raise LoginSavePermissionDenied("登录会话在核实期间已变化，请重新登录")
        if live.get("role") == "admin":
            return
        candidates = account_identity.accounts_bound_to(accounts, uid)
        if target is not None:
            candidates = candidates + [target]
        for row in candidates:
            owner = account_owner_username(row.get("account_ref", ""))
            if owner and owner != live.get("username"):
                raise LoginSavePermissionDenied("账号归属在核实期间已变化，无权保存该账号")

    def update_row(target, accounts, method, confirmed_by=""):
        authorize_save(target, accounts)
        target["username"] = username
        target["cookies"] = cookies
        if display_id:
            target[account_identity.FIELD_DISPLAY_ID] = display_id
        target.setdefault("enabled", True)
        target[account_identity.FIELD_LOGIN_GENERATION] = login_generation
        if method:
            account_identity.bind_identity(target, identity, method, confirmed_by=confirmed_by)
        # The identity is proven (same UID, own-cookie match or confirmation),
        # so markers from the old mixed-ID comparison no longer apply.
        account_identity.clear_identity_markers(target)
        apply_health(target)
        # The save never removes, merges or re-keys any other row: only an
        # explicit user delete or merge does that (issue #41 A3/A4).
        return dict(target)

    def create_row(accounts):
        account_identity.check_expected_records(accounts, expected_records)
        authorize_save(None, accounts)
        for row in accounts:
            # A new record may not reuse a stored key or a platform UID that
            # another record already occupies, even one bound to a different
            # UID: that would be a cross-identity key collision (issue #41 A4).
            if str(row.get("unique_id") or "").strip() == uid:
                raise IdentityConflict(
                    "已有一条以该 ID 保存的旧记录，请从那条账号重新登录以完成核实",
                    actual_uid=uid,
                )
            if account_identity.account_uid(row) == uid:
                raise IdentityConflict(
                    "这个平台 UID 已绑定到另一条账号记录，请先在账号管理里处理",
                    actual_uid=uid,
                )
        account = {
            "account_ref": f"acc-{uuid.uuid4().hex}",
            "unique_id": uid,
            "username": username,
            "cookies": cookies,
            "targets": [],
            "enabled": True,
        }
        if display_id:
            account[account_identity.FIELD_DISPLAY_ID] = display_id
        account_identity.bind_identity(account, identity, account_identity.BINDING_NEW)
        account[account_identity.FIELD_LOGIN_GENERATION] = login_generation
        apply_health(account)
        accounts.append(account)
        return dict(account)

    def mutate(accounts):
        for item in accounts:
            if not str(item.get("account_ref", "")).strip():
                item["account_ref"] = f"acc-{uuid.uuid4().hex}"

        if relogin_account_ref or relogin_unique_id:
            target = (
                account_by_ref(accounts, relogin_account_ref)
                if relogin_account_ref
                else find_account(accounts, relogin_unique_id)
            )
            if not target:
                if expected_records is not None:
                    raise AccountChangedConcurrently("目标账号在核实期间被删除，请重新保存")
                raise RuntimeError("Target account not found for relogin")
            # The operator-chosen record must be the one the pre-check saw.
            verify_snapshot(target, accounts)
            bound_uid = account_identity.account_uid(target)
            if bound_uid:
                if bound_uid != uid:
                    raise IdentityConflict(
                        "本次登录的是另一个抖音账号（平台 UID 不同），未覆盖原账号",
                        account_ref=str(target.get("account_ref", "")),
                        expected_uid=bound_uid,
                        actual_uid=uid,
                    )
                return update_row(target, accounts, ""), "updated", True
            try:
                method, confirmed_by = resolve_legacy(target, accounts)
            except IdentityConflict:
                if not auto_matched or not legacy_check or not legacy_check.get("uid"):
                    raise
                # The row was only guessed from a matching ID, and its own
                # cookies prove it is someone else: this is a new account.
                return create_row(accounts), "created", True
            return update_row(target, accounts, method, confirmed_by), "updated", True

        bound = account_identity.accounts_bound_to(accounts, uid)
        if len(bound) > 1:
            raise IdentityConflict("有多条账号记录绑定了同一个平台 UID，请先在账号管理里处理", actual_uid=uid)
        if bound:
            # An auto-matched record is subject to the same snapshot constraint.
            verify_snapshot(bound[0], accounts)
            return update_row(bound[0], accounts, ""), "updated", True
        return create_row(accounts), "created", True

    account, action, _ = update_user_data(mutate, force_reload=True)
    return account, action


async def verify_login_result(login_result, *, relogin_account_ref="", relogin_unique_id=""):
    """Verify a pasted login result: usable login state, then trusted identity.

    Returns ``(verified, reason, identity, category)`` and never raises for a
    plain login-state failure. ``identity`` carries the trusted UID under
    ``identity["trusted"]``; the page-read ID is kept only as ``display_id``.
    """
    cookies = list(login_result.get("cookies") or [])
    identity = {
        "unique_id": "",
        "display_id": "",
        "username": str(login_result.get("username") or "").strip(),
        "trusted": {},
    }
    try:
        require_auth_cookies(cookies)
    except CookieParseError as exc:
        return False, str(exc), identity, getattr(exc, "category", "cookie_format_invalid")

    account = {
        "cookies": cookies,
        "unique_id": "",
        "username": identity["username"],
        "account_ref": relogin_account_ref,
    }
    try:
        result = await verify_account_session(account, auth_only=True)
    except FriendRefreshError as exc:
        return False, str(exc), identity, exc.category or CATEGORY_LOGIN_REQUIRED
    except Exception as exc:  # noqa: BLE001 - report any verification failure
        logger.warning("Login verification failed unexpectedly: %s", exc)
        return False, f"登录态验证失败：{exc}", identity, CATEGORY_LOGIN_REQUIRED

    resolved = dict(result.get("identity") or {})
    identity["display_id"] = account_identity.display_id_from_text(
        resolved.get("display_id") or resolved.get("unique_id") or ""
    )
    identity["username"] = str(resolved.get("username") or identity["username"]).strip()
    try:
        trusted = await asyncio.to_thread(account_identity.fetch_trusted_identity, cookies)
    except account_identity.IdentityUnavailable as exc:
        # The login works but who it belongs to is unknown: retry later, do not
        # create or overwrite an account and do not call it a logout.
        return False, str(exc), identity, account_identity.CATEGORY_IDENTITY_UNVERIFIED
    identity["trusted"] = trusted
    identity["unique_id"] = trusted["uid"]
    return True, "", identity, ""


def public_app_settings():
    settings = get_app_settings(force_reload=True)
    allowed_keys = (
        "compose_root",
        "ui_host",
        "ui_port",
        "ops_log_file",
        "proxy_refresh_script",
        "login_desktop_api_url",
        "login_desktop_public_url",
        "login_desktop_public_scheme",
        "login_desktop_public_port",
    )
    return {key: settings.get(key) for key in allowed_keys}


def apply_runtime_config_form(config, form):
    if "messageTemplate" in form:
        config["messageTemplate"] = str(
            form.get("messageTemplate", config.get("messageTemplate", ""))
        )
    if "multiTask" in form:
        config["multiTask"] = str(form.get("multiTask", "")) == "on"
    if "taskCount" in form:
        config["taskCount"] = coerce_int(
            form.get("taskCount", config.get("taskCount", 1)),
            config.get("taskCount", 1),
            1,
        )
    if "hitokotoTypes" in form:
        raw_types = str(form.get("hitokotoTypes", ""))
        config["hitokotoTypes"] = [
            item.strip()
            for item in raw_types.replace(",", "\n").splitlines()
            if item.strip()
        ]

    send_strategy = config.get("sendStrategy", {}) or {}
    if "shuffleTargets" in form:
        send_strategy["shuffleTargets"] = str(form.get("shuffleTargets", "")) == "on"
    if "accountStartDelaySecondsMin" in form:
        send_strategy["accountStartDelaySecondsMin"] = coerce_int(
            form.get(
                "accountStartDelaySecondsMin",
                send_strategy.get("accountStartDelaySecondsMin", 0),
            ),
            send_strategy.get("accountStartDelaySecondsMin", 0),
            0,
        )
    if "accountStartDelaySecondsMax" in form:
        send_strategy["accountStartDelaySecondsMax"] = coerce_int(
            form.get(
                "accountStartDelaySecondsMax",
                send_strategy.get("accountStartDelaySecondsMax", 0),
            ),
            send_strategy.get("accountStartDelaySecondsMax", 0),
            send_strategy.get("accountStartDelaySecondsMin", 0),
        )
    if "messageIntervalSecondsMin" in form:
        send_strategy["messageIntervalSecondsMin"] = coerce_int(
            form.get(
                "messageIntervalSecondsMin",
                send_strategy.get("messageIntervalSecondsMin", 0),
            ),
            send_strategy.get("messageIntervalSecondsMin", 0),
            0,
        )
    if "messageIntervalSecondsMax" in form:
        send_strategy["messageIntervalSecondsMax"] = coerce_int(
            form.get(
                "messageIntervalSecondsMax",
                send_strategy.get("messageIntervalSecondsMax", 0),
            ),
            send_strategy.get("messageIntervalSecondsMax", 0),
            send_strategy.get("messageIntervalSecondsMin", 0),
        )
    if "messageVariants" in form:
        raw_variants = str(form.get("messageVariants", ""))
        send_strategy["messageVariants"] = [
            item.strip()
            for item in raw_variants.replace("\r", "\n").split("\n")
            if item.strip()
        ]
    config["sendStrategy"] = send_strategy

    happy_new_year = config.get("happyNewYear", {})
    if "happyNewYearEnabled" in form:
        happy_new_year["enabled"] = str(form.get("happyNewYearEnabled", "")) == "on"
    if "happyNewYearTemplate" in form:
        happy_new_year["messageTemplate"] = str(
            form.get(
                "happyNewYearTemplate",
                happy_new_year.get("messageTemplate", ""),
            )
        )
    config["happyNewYear"] = happy_new_year
    return config


def wants_json(request) -> bool:
    """自动保存的表单会带这个头，用来区分「静默保存」和普通提交。"""
    return request.headers.get("x-requested-with") == "XMLHttpRequest"


def json_saved(request, message, level="success"):
    request.session.pop("flash", None)
    return JSONResponse(
        {"message": message, "level": level},
        headers={"Cache-Control": "no-store"},
    )


def _write_web_error(request, exc) -> None:
    """把未捕获异常单独写一份到 logs/web-errors.log。

    以前 500 只在 uvicorn 的 web.log 里留一段堆栈，页面只显示「HTTP 500」，
    要排查得先猜是哪个文件。这里带时间、方法、路径和完整 traceback，
    并且自己轮转，不会无限增长。
    """
    try:
        from core.log_rotate import rotate_log_file

        path = PROJECT_ROOT / "logs" / "web-errors.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        rotate_log_file(path, max_bytes=2 * 1024 * 1024, backups=2)
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        query = f"?{request.url.query}" if request.url.query else ""
        with path.open("a", encoding="utf-8") as handle:
            handle.write(f"[{stamp}] {request.method} {request.url.path}{query}\n")
            handle.write("".join(traceback.format_exception(type(exc), exc, exc.__traceback__)))
            handle.write("\n")
    except Exception:  # noqa: BLE001 - 记日志失败不能再抛出
        pass


def create_app():
    settings = get_app_settings()

    @asynccontextmanager
    async def lifespan(_app):
        # 启动时统一轮转一次日志：常驻日志（auto-reply/group-ping）以前没人管，
        # 会一路涨到几 MB。
        try:
            from core.log_rotate import rotate_all

            rotate_all(PROJECT_ROOT / "logs", max_bytes=2 * 1024 * 1024, backups=2)
        except Exception:  # noqa: BLE001 - 轮转失败不影响启动
            pass
        # Add stable ownership identifiers without changing existing account data.
        ensure_account_refs()
        # 旧 cron 调度已废弃（现在由 bin/scheduler.py 驱动），不再写 crontab，
        # 避免 macOS 上每轮都刷 "Operation not permitted" 的噪声。

        # 自动回复是常驻监听，Web 服务起来时顺手把它拉起（已运行则跳过）。
        # 但若用户手动「停止监听」留下了持久标记，则不自动复活。
        try:
            if auto_reply_settings().get("enabled"):
                stop_path = Path(__file__).resolve().parents[2] / "state" / "auto-reply-daemon.stop"
                if not stop_path.exists():
                    start_auto_reply_daemon()
        except Exception:
            logger.warning("Could not start auto-reply listener", exc_info=True)
        watchdog = asyncio.create_task(login_workspace_watchdog())
        try:
            _requeue_pending_login_verifications()
        except Exception:
            logger.warning("Could not requeue pending login verifications", exc_info=True)
        try:
            yield
        finally:
            watchdog.cancel()
            pending = [watchdog, *login_verification_tasks]
            for task in pending[1:]:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
    secure_cookie = str(os.getenv("SPARKFLOW_SESSION_COOKIE_SECURE") or "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    app = FastAPI(title="DouYin Spark Flow Admin", lifespan=lifespan)
    app.add_middleware(
        SessionMiddleware,
        secret_key=settings["session_secret"],
        max_age=settings["session_max_age_seconds"],
        same_site="lax",
        https_only=secure_cookie,
    )
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
    DEBUG_ARTIFACTS_DIR.mkdir(parents=True, exist_ok=True)

    @app.get("/media/avatar")
    async def avatar_image(request: Request, u: str = ""):
        """头像代理 + 磁盘缓存。

        页面不直接引用抖音 CDN：一是链接里的签名参数会变，二是断网/离线看
        控制台时不该全是裂图。第一次取回来存到 ``state/avatars/<hash>``，
        之后同一个 URL 永远读本地。
        """
        maybe_redirect = require_user(request)
        if maybe_redirect:
            return PlainTextResponse("Unauthorized", status_code=401)
        url = str(u or "").strip()
        if not avatar_url_allowed(url):
            return PlainTextResponse("Unsupported avatar url", status_code=400)

        path = avatar_cache_path(url)
        headers = {"Cache-Control": "public, max-age=604800"}
        if path.exists():
            return FileResponse(
                path,
                headers=headers,
                media_type=avatar_cache_media_type(path),
            )

        try:
            async with httpx.AsyncClient(timeout=8, follow_redirects=True) as client:
                response = await client.get(
                    url,
                    headers={
                        "Referer": "https://creator.douyin.com/",
                        "User-Agent": "Mozilla/5.0",
                    },
                )
            response.raise_for_status()
            data = response.content
            content_type = response.headers.get("content-type") or "image/webp"
        except Exception as exc:  # noqa: BLE001 - 取不到就交给前端占位
            logger.debug("Avatar fetch failed for %s: %s", url, exc)
            return PlainTextResponse("Avatar unavailable", status_code=404)

        if not data or len(data) > AVATAR_MAX_BYTES:
            return PlainTextResponse("Avatar unavailable", status_code=404)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        except OSError:
            logger.debug("Could not cache avatar %s", path, exc_info=True)
        return Response(content=data, media_type=content_type, headers=headers)

    @app.exception_handler(Exception)
    async def global_exception_handler(request: Request, exc: Exception):
        logger.exception("Unhandled exception on %s %s", request.method, request.url.path)
        _write_web_error(request, exc)
        return PlainTextResponse(
            "Internal Server Error",
            status_code=500,
            headers={"Cache-Control": "no-store"},
        )


    def render_template(request, template_name, context=None, status_code=200):
        base_context = dict(context or {})
        # Resolve the principal first: for a request that arrives without a
        # session it issues one, and the CSRF token has to be read *after*
        # that, otherwise the first render ships an empty token and every
        # subsequent form POST is rejected with 403.
        request_principal = current_principal(request)
        base_context.update(
            {
                "request": request,
                "current_user": current_user(request),
                "csrf_token": csrf_token(request) if current_user(request) else "",
                "is_https": is_https_request(request),
                "principal": request_principal,
                "is_admin": bool(request_principal and request_principal.get("role") == "admin"),
                "app_settings": public_app_settings(),
                "login_desktop_public_url": login_desktop_public_url(request),
                "login_desktop_display_mode": login_desktop_display_mode(),
            }
        )
        return templates.TemplateResponse(
            request,
            template_name,
            base_context,
            status_code=status_code,
            headers={"Cache-Control": "no-store"},
        )

    def redirect(path="/", status_code=303):
        # Some mobile clients encode a Location fragment into the request path.
        # Keep in-page positioning in a query parameter instead of a fragment.
        parts = urlsplit(str(path))
        if parts.fragment and not parts.scheme and not parts.netloc and parts.path.startswith("/"):
            query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != "_anchor"]
            query.append(("_anchor", parts.fragment))
            path = urlunsplit(("", "", parts.path, urlencode(query), ""))
        return RedirectResponse(url=path, status_code=status_code)

    @app.get("/settings#notify", include_in_schema=False)
    async def legacy_notify_fragment(request: Request):
        if not principal(request):
            return redirect("/")
        return redirect("/settings?_anchor=notify")

    @app.get("/accounts#account-{unique_id}", include_in_schema=False)
    async def legacy_account_fragment(request: Request, unique_id: str):
        if not (unique_id.isascii() and unique_id.isdigit() and len(unique_id) <= 32):
            return Response(status_code=404)
        if not principal(request):
            return redirect("/")
        return redirect(f"/accounts?_anchor=account-{unique_id}")

    def principal(request):
        return current_principal(request)

    def require_user(request):
        if not principal(request):
            return redirect("/")
        return None

    def require_admin(request):
        maybe_redirect = require_user(request)
        if maybe_redirect:
            return maybe_redirect
        if principal(request).get("role") != "admin":
            return PlainTextResponse("Forbidden", status_code=403)
        return None

    def account_for_request(request, unique_id):
        accounts, _ = ensure_account_refs(get_userData(force_reload=True))
        account = account_by_unique_id(accounts, unique_id)
        if not account:
            return accounts, None, PlainTextResponse("Account not found", status_code=404)
        if not can_access_account(principal(request), account):
            return accounts, None, PlainTextResponse("Forbidden", status_code=403)
        return accounts, account, None

    def mutate_account_for_request(request, unique_id, mutator):
        current = principal(request)

        def mutate(accounts):
            account = account_by_unique_id(accounts, unique_id)
            if not account:
                return (None, None, 404), False
            if not can_access_account(current, account):
                return (None, None, 403), False
            return (account, mutator(account, accounts), None), True

        account, result, error = update_user_data(mutate, force_reload=True)
        return account, result, error

    def principal_account_refs(request):
        current = principal(request)
        if not current:
            return set()
        if current.get("role") == "admin":
            return None
        return list(current.get("account_refs", []))

    def scoped_ops_snapshot(request):
        refs = principal_account_refs(request)
        snapshot = get_ops_snapshot(account_refs=refs)
        if refs is not None:
            # Do not place host/container state or global log tails into a
            # normal user's rendered context.
            snapshot["containers"] = []
            snapshot["task_containers"] = []
            snapshot["crontab"] = ""
            snapshot["log_tail"] = []
            snapshot["compose_root"] = ""
            snapshot["compose_file"] = ""
            snapshot["image_present"] = False
        return snapshot

    def scoped_overview_snapshot(request):
        payload = get_overview_snapshot(account_refs=principal_account_refs(request))
        # 今日页要展示智能回复的今日战绩；单独兜底，进度数据出问题时不能牵连整页
        try:
            payload["autoReply"] = build_auto_reply_overview(
                Path(__file__).resolve().parents[2], daemon=_auto_reply_listening_state()
            )
        except Exception:  # noqa: BLE001
            logger.exception("build_auto_reply_overview failed")
            payload["autoReply"] = {}
        return payload

    def flash(request, message, level="info"):
        request.session["flash"] = {"message": message, "level": level}

    def pop_flash(request):
        return request.session.pop("flash", None)

    @app.get("/debug-artifacts/{artifact_path:path}")
    async def debug_artifact(request: Request, artifact_path: str):
        maybe_redirect = require_admin(request)
        if maybe_redirect:
            return maybe_redirect
        root = DEBUG_ARTIFACTS_DIR.resolve()
        candidate = (root / artifact_path).resolve()
        if root not in candidate.parents or not candidate.is_file():
            return PlainTextResponse("Not found", status_code=404)
        return FileResponse(candidate, headers={"Cache-Control": "no-store"})

    @app.get("/login", include_in_schema=False)
    async def legacy_login(request: Request):
        """The password login page is gone; old bookmarks land on the console."""
        return redirect("/")

    @app.post("/login", include_in_schema=False)
    async def legacy_login_post(request: Request):
        return redirect("/")

    @app.post("/bootstrap", include_in_schema=False)
    async def legacy_bootstrap(request: Request):
        return redirect("/")

    @app.post("/logout", include_in_schema=False)
    async def logout_action(request: Request):
        # No password to sign out of; this only re-issues the local session.
        clear_session(request)
        flash(request, "已重置本机会话，无需登录。", "info")
        return redirect("/")

    @app.get("/api/ops/overview")
    async def ops_overview(request: Request):
        if not principal(request):
            return JSONResponse(
                {"error": "Unauthorized"},
                status_code=401,
                headers={"Cache-Control": "no-store"},
            )
        return JSONResponse(
            scoped_overview_snapshot(request),
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/api/task-progress")
    async def task_progress(request: Request):
        if not principal(request):
            return JSONResponse(
                {"error": "Unauthorized"},
                status_code=401,
                headers={"Cache-Control": "no-store"},
            )
        base = Path(__file__).resolve().parents[2]
        try:
            payload = build_progress_snapshot(base)
        except Exception:  # noqa: BLE001 - 进度页故障不该拖垮整站
            logger.exception("build_progress_snapshot failed")
            payload = build_task_progress(base)
        try:
            payload["daemon"] = _auto_reply_listening_state()
        except Exception:  # noqa: BLE001
            payload["daemon"] = {"alive": False}
        return JSONResponse(payload, headers={"Cache-Control": "no-store"})

    @app.post("/account/password", include_in_schema=False)
    async def legacy_change_password(request: Request):
        """Password login was removed; this keeps old forms from 404ing."""
        flash(request, "已改为本机模式，不再需要密码。用户名可在「设置 › 本机」修改。", "info")
        return redirect("/settings#local")

    @app.post("/account/username")
    async def change_local_username(request: Request):
        maybe_redirect = require_user(request)
        if maybe_redirect:
            return maybe_redirect
        form = await request.form()
        if not validate_csrf(request, str(form.get("csrf_token", ""))):
            return Response("Invalid CSRF token", status_code=403)
        name = str(form.get("username", "")).strip()
        if not name:
            if wants_json(request):
                return json_saved(request, "用户名不能为空。", "error")
            flash(request, "用户名不能为空。", "error")
            return redirect("/settings#local")
        update_local_username(name)
        message = f"本机用户名已改为「{name}」，不需要密码。"
        if wants_json(request):
            return json_saved(request, message)
        flash(request, message, "success")
        return redirect("/settings#local")

    @app.post("/admin/users/create")
    async def create_admin_user(request: Request):
        maybe_redirect = require_admin(request)
        if maybe_redirect:
            return maybe_redirect
        form = await request.form()
        if not validate_csrf(request, str(form.get("csrf_token", ""))):
            return Response("Invalid CSRF token", status_code=403)
        refs = [value for value in form.getlist("account_refs")] if hasattr(form, "getlist") else []
        try:
            create_web_user(
                str(form.get("username", "")),
                str(form.get("password", "")),
                enabled=str(form.get("enabled", "")) == "on",
                account_refs=refs,
            )
            flash(request, "普通用户已创建。", "success")
        except UserStoreError as exc:
            flash(request, str(exc), "error")
        return redirect("/settings#users")

    @app.post("/admin/users/{username}/update")
    async def update_admin_user(request: Request, username: str):
        maybe_redirect = require_admin(request)
        if maybe_redirect:
            return maybe_redirect
        form = await request.form()
        if not validate_csrf(request, str(form.get("csrf_token", ""))):
            return Response("Invalid CSRF token", status_code=403)
        refs = [value for value in form.getlist("account_refs")] if hasattr(form, "getlist") else []
        try:
            update_web_user(
                username,
                new_username=str(form.get("new_username", "")).strip() or None,
                password=str(form.get("password", "")) or None,
                enabled=str(form.get("enabled", "")) == "on",
                account_refs=refs,
            )
            flash(request, "普通用户已更新。", "success")
        except UserStoreError as exc:
            flash(request, str(exc), "error")
        return redirect("/settings#users")

    @app.post("/admin/users/{username}/delete")
    async def delete_admin_user(request: Request, username: str):
        maybe_redirect = require_admin(request)
        if maybe_redirect:
            return maybe_redirect
        form = await request.form()
        if not validate_csrf(request, str(form.get("csrf_token", ""))):
            return Response("Invalid CSRF token", status_code=403)
        try:
            if delete_web_user(username):
                flash(request, "普通用户已删除，抖音账号数据未删除。", "success")
            else:
                flash(request, "普通用户不存在。", "error")
        except UserStoreError as exc:
            flash(request, str(exc), "error")
        return redirect("/settings#users")

    def patrol_status_snapshot():
        """登录检测的进度视图：每个账号最近一次巡查的时间、结论、当前登录判定。"""
        rows = []
        today = datetime.now().strftime("%Y-%m-%d")
        checked_today = 0
        for account in get_userData(force_reload=True) or []:
            patrol = dict(account.get("patrol") or {})
            checked_at = str(patrol.get("checkedAt") or "")
            if checked_at[:10] == today and checked_at:
                checked_today += 1
            login = dict(patrol.get("login") or {})
            conclusion = str(patrol.get("conclusion") or "")
            rows.append(
                {
                    "name": str(account.get("username") or account.get("unique_id") or ""),
                    "checkedDisplay": (
                        datetime.fromisoformat(checked_at.replace("Z", "+00:00"))
                        .astimezone()
                        .strftime("%m-%d %H:%M")
                        if checked_at
                        else "从未检测"
                    ),
                    "conclusionLabel": {
                        "ok": "正常",
                        "incomplete": "数据不完整",
                        "login_required": "未登录",
                        "failed": "检测失败",
                    }.get(conclusion, "未检测" if not conclusion else conclusion),
                    "loginOk": login.get("ok"),
                    "identity": str(login.get("identity") or ""),
                    "label": account_login_view(account)["label"],
                }
            )
        return {
            "running": bool(task_run_lock_status().get("running")),
            "total": len(rows),
            "checkedToday": checked_today,
            "accounts": rows,
            "generatedAt": datetime.now().strftime("%H:%M:%S"),
        }


    def build_login_alerts(accounts):
        """Accounts whose Douyin login is no longer usable.

        Nothing here is inferred from a timer: each alert maps to a state the
        app actually recorded — either the post-login verification or the last
        patrol, which drives a real page load with the saved cookies.
        """
        alerts = []
        for account in accounts or []:
            # 停用的账号本来就不参与发送，登录态异常也不该在顶部报警——
            # 那只会天天挂着一条「请重新登录」的红条。
            if not account.get("enabled", True):
                continue
            # 必须以「最终登录判定」为准：只要判定还是已登录，就不许挂红条。
            # 这样不会再出现「明明已登录却提示请重新登录」的误报。
            login_view = account_login_view(account)
            if login_view.get("state") != "logged_out":
                continue
            verification = dict(account.get("login_verification") or {})
            state = str(verification.get("state") or "")
            name = str(account.get("username") or "账号")
            if state == "login_required":
                alerts.append(
                    {
                        "name": name,
                        "unique_id": account.get("unique_id"),
                        "level": "danger",
                        "message": "抖音登录态已失效，续火花和群保活都会失败，请重新扫码",
                        "reason": str(verification.get("reason") or ""),
                    }
                )
                continue
            patrol = account_patrol.patrol_view(account)
            if patrol.get("has") and patrol.get("conclusion") == account_patrol.CONCLUSION_LOGIN_FAILED:
                alerts.append(
                    {
                        "name": name,
                        "unique_id": account.get("unique_id"),
                        "level": "danger",
                        "message": f"最近一次巡查（{patrol.get('checkedDisplay') or '时间未知'}）登录态异常，请重新登录",
                        "reason": str(patrol.get("reason") or ""),
                    }
                )
            # state == "unverified" 不再提示：那是「还没核实成功」，不是「掉了」。
            # 「账号与登录」页读的是同一份记录，那边已经显示「已登录」，这里再挂一条
            # 带「去重新登录」按钮的黄条，只会让人以为登录失效了。

        # 补一条：发送预检/巡查已经"读不到私信页"的账号，其实就是掉登录了。
        # 这类记录写在 account_failure / account_health 里，之前没被这条提示读取，
        # 结果账号发不出去、页面却一片安静。
        seen = {alert.get("unique_id") for alert in alerts}
        for account in accounts or []:
            uid = account.get("unique_id")
            if uid in seen:
                continue
            if not account.get("enabled", True):
                # 停用的账号不发消息，掉登录也不该占用顶部位置
                continue
            if account_login_view(account).get("state") != "logged_out":
                continue
            failure = dict(account.get("account_failure") or {})
            health = dict(account.get("account_health") or {})
            category = str(failure.get("category") or health.get("category") or "")
            if category not in {"friend_list_unavailable", "login_required", "page_crashed"}:
                continue
            patrol = account_patrol.patrol_view(account)
            if patrol.get("conclusion") == account_patrol.CONCLUSION_OK:
                # 巡查刚证明是好的，以它为准确信
                continue
            alerts.append(
                {
                    "name": str(account.get("username") or "账号"),
                    "unique_id": uid,
                    "level": "danger",
                    "message": "登录态不可用，续火花和群保活都发不出去",
                    "reason": str(
                        failure.get("reason")
                        or health.get("reason")
                        or "私信页读不到，通常是扫码登录已过期"
                    ),
                }
            )
        return alerts

    def console_context(request, *, with_admin_data=False, with_login_alerts=True):
        current = principal(request)
        is_admin_user = current.get("role") == "admin"
        visible_accounts = get_visible_accounts(current, get_userData(force_reload=True))
        login_alerts = []
        # 账号页自己就把「未登录 + 原因 + 重新登录」摆在每一行上，顶部再来一条
        # 同样的横条只是重复；其它页面仍然需要这条提醒。
        if with_login_alerts:
            try:
                login_alerts = build_login_alerts(visible_accounts)
            except Exception:  # noqa: BLE001 - 提示条故障不该拖垮整页
                logger.exception("build_login_alerts failed")
                login_alerts = []
        context = {
            "flash": pop_flash(request),
            "accounts": visible_accounts,
            "ops": scoped_ops_snapshot(request),
            "principal": current,
            "is_admin": is_admin_user,
            "runtime_config": {},
            "web_users": [],
            "all_accounts": [],
            "login_alerts": login_alerts,
        }
        if with_admin_data and is_admin_user:
            context["runtime_config"] = get_config(force_reload=True)
            context["web_users"] = get_web_users()
            context["all_accounts"] = get_userData(force_reload=True)
        return context

    @app.get("/", response_class=HTMLResponse)
    async def dashboard(request: Request):
        maybe_redirect = require_user(request)
        if maybe_redirect:
            return maybe_redirect
        context = console_context(request)
        context.update(group_ping_context())
        context["auto_daemon"] = _auto_reply_listening_state()
        # 服务端先把智能回复区块渲染出来，避免首屏空白等第一次轮询；
        # 之后由 /api/ops/overview 带着 autoReply 做 10 秒一次的增量更新。
        # 今日页的「点开看明细」弹窗：直接复用发送台的快照，里面已经有
        # 每个账号的 confirmed/failed/pending 目标清单和群保活行。
        try:
            context["detail_snapshot"] = get_send_console_snapshot(
                account_refs=principal_account_refs(request)
            )
        except Exception:  # noqa: BLE001 - 明细弹窗出问题不该拖垮今日页
            logger.exception("dashboard detail snapshot failed")
            context["detail_snapshot"] = {"accounts": [], "summary": {}}
        context["detail_payload"] = build_detail_payload(context.get("detail_snapshot"))
        # 「补发异常」的确认文案要给出两个数字：好友几个、群几个
        try:
            _summary = (context.get("detail_snapshot") or {}).get("summary") or {}
            _gp = context.get("group_ping_summary") or {}
            # 好友待补数 = 每个账号（不含群通道）的 目标数 − 今日已确认
            _friends = 0
            for _row in (context.get("detail_snapshot") or {}).get("accounts") or []:
                if _row.get("group_rows"):
                    continue
                _total = int(_row.get("total_targets") or 0)
                _done = len(_row.get("confirmed_targets") or [])
                _friends += max(0, _total - _done)
            _groups = int(_gp.get("dueCount") or 0)
            context["retry_friend_count"] = _friends
            context["retry_group_count"] = _groups
        except Exception:  # noqa: BLE001
            context["retry_friend_count"] = 0
            context["retry_group_count"] = 0
        # 「下一轮」不再读旧的 cron/20 分钟窗口，改成按每个账号自己的发送时间算
        try:
            context["next_run_display"] = next_run_label(
                context.get("detail_snapshot") or {},
                context.get("retry_friend_count") or 0,
                context.get("retry_group_count") or 0,
            )
        except Exception:  # noqa: BLE001
            context["next_run_display"] = "今天已完成"
        context["auto_overview"] = build_auto_reply_overview(
            Path(__file__).resolve().parents[2], daemon=context["auto_daemon"]
        )
        return render_template(request, "dashboard.html", context)

    @app.get("/progress", response_class=HTMLResponse)
    async def progress_page(request: Request):
        maybe_redirect = require_user(request)
        if maybe_redirect:
            return maybe_redirect
        context = console_context(request)
        base = Path(__file__).resolve().parents[2]
        try:
            context["progress"] = build_progress_snapshot(base)
        except Exception:  # noqa: BLE001 - 读取日志失败时退化为实时视图
            logger.exception("build_progress_snapshot failed on /progress")
            context["progress"] = build_task_progress(base)
        context["auto_daemon"] = _auto_reply_listening_state()
        return render_template(request, "progress.html", context)

    @app.get("/accounts", response_class=HTMLResponse)
    async def accounts_page(request: Request):
        maybe_redirect = require_user(request)
        if maybe_redirect:
            return maybe_redirect
        return render_template(
            request, "accounts.html", console_context(request, with_login_alerts=False)
        )

    @app.get("/login-workspace", response_class=HTMLResponse)
    async def login_workspace_page(request: Request):
        maybe_redirect = require_user(request)
        if maybe_redirect:
            return maybe_redirect
        context = console_context(request)
        # "Re-login" on the accounts page lands here with the account preselected;
        # only accounts the current user can see are matched.
        relogin = str(request.query_params.get("relogin", "")).strip()
        context["relogin_account"] = next(
            (
                account
                for account in context["accounts"]
                if relogin and str(account.get("unique_id") or "") == relogin
            ),
            None,
        )
        return render_template(request, "login_workspace.html", context)

    @app.get("/send-settings", response_class=HTMLResponse)
    async def send_settings_page(request: Request):
        maybe_redirect = require_user(request)
        if maybe_redirect:
            return maybe_redirect
        context = console_context(request, with_admin_data=True)
        # 「发送设置」以账号为单位排版：一个账号一块，块里既有续火花也有群保活。
        ping_state = group_ping_state(context.get("accounts") or [])
        context["account_blocks"] = account_send_blocks(context.get("accounts") or [], ping_state)
        context["group_ping"] = group_ping_settings()
        context["group_ping_state"] = ping_state
        context["chat_emoji_names"] = list(CHAT_EMOJI_NAMES)
        return render_template(request, "send_settings.html", context)

    # 这里原本重复注册了 /auto-reply、/settings 和 /ops/send-console：
    # FastAPI 只认最后一次注册的处理函数，前面那份是死代码，已删除。
    @app.get("/auto-reply", response_class=HTMLResponse)
    async def auto_reply_page(request: Request):
        maybe_redirect = require_user(request)
        if maybe_redirect:
            return maybe_redirect
        context = console_context(request, with_admin_data=True)
        context["auto_reply"] = auto_reply_settings()
        context["auto_state"] = auto_reply_view()
        return render_template(request, "auto_reply.html", context)

    @app.get("/settings", response_class=HTMLResponse)
    async def settings_page(request: Request):
        maybe_redirect = require_user(request)
        if maybe_redirect:
            return maybe_redirect
        context = console_context(request, with_admin_data=True)
        context["auto_reply"] = auto_reply_settings()
        _key = str(context["auto_reply"].get("apiKey") or "")
        context["auto_reply_mask"] = (
            f"{_key[:3]}…{_key[-4:]}" if len(_key) > 8 else ("已配置" if _key else "")
        )
        if principal(request).get("role") == "admin":
            from utils import system_notify

            context["notify_system"] = system_notify.settings()
        return render_template(
            request,
            "settings.html",
            context,
        )

    @app.get("/ops/send-console", response_class=HTMLResponse)
    async def send_console_page(request: Request):
        maybe_redirect = require_user(request)
        if maybe_redirect:
            return maybe_redirect

        return render_template(
            request,
            "send_console.html",
            {
                "flash": pop_flash(request),
                "ops": scoped_ops_snapshot(request),
                **group_ping_context(),
            },
        )

    @app.post("/accounts/{unique_id}/update")
    async def update_account(request: Request, unique_id: str):
        maybe_redirect = require_user(request)
        if maybe_redirect:
            return maybe_redirect

        form = await request.form()
        if not validate_csrf(request, str(form.get("csrf_token", ""))):
            return Response("Invalid CSRF token", status_code=403)

        username = str(form.get("username", "")).strip()
        # 目标好友搬到了「发送设置」页。账号页的表单会带 targets_absent=1 声明
        # 「这次不改目标」，其余调用方（含空列表）照旧处理，避免误清空。
        has_targets = str(form.get("targets_absent", "")).strip() != "1"
        targets = extract_targets_from_form(form) if has_targets else None

        def mutate(account, accounts):
            del accounts
            previous_targets = list(account.get("targets") or [])
            account["username"] = username or account.get("username", "")
            if targets is not None:
                account["targets"] = targets
            account["enabled"] = str(form.get("enabled", "")) == "on"
            # Selecting a friend as a target binds it to that friend's uid; a
            # target that stays selected keeps its existing binding.
            if targets is not None:
                friend_identity.apply_web_target_selection(account, previous_targets)
            return None

        account, _, access_error = mutate_account_for_request(
            request,
            unique_id,
            mutate,
        )
        if access_error:
            return PlainTextResponse(
                "Forbidden" if access_error == 403 else "Account not found",
                status_code=access_error,
            )
        message = f"账号 {account['username']} 已保存。" if account else "账号不存在。"
        if wants_json(request):
            return json_saved(request, message, "success" if account else "error")
        flash(request, message, "success" if account else "error")
        return redirect(f"/accounts#account-{quote(str(unique_id), safe='')}")

    @app.post("/accounts/{unique_id}/toggle-enabled")
    async def toggle_account_enabled(request: Request, unique_id: str):
        maybe_redirect = require_user(request)
        if maybe_redirect:
            return maybe_redirect

        form = await request.form()
        if not validate_csrf(request, str(form.get("csrf_token", ""))):
            return Response("Invalid CSRF token", status_code=403)

        def mutate(account, accounts):
            del accounts
            account["enabled"] = not is_account_enabled(account)
            return None

        account, _, access_error = mutate_account_for_request(
            request,
            unique_id,
            mutate,
        )
        if access_error:
            return PlainTextResponse(
                "Forbidden" if access_error == 403 else "Account not found",
                status_code=access_error,
            )
        state = "启用" if account["enabled"] else "停用"
        flash(
            request,
            f"{account.get('username', 'Account')} 账号已{state}。"
            + ("续火花与群聊保活恢复执行。" if account["enabled"] else "该账号的续火花和群聊保活都不会执行。"),
            "success",
        )
        return redirect(f"/accounts#account-{quote(str(unique_id), safe='')}")

    # Async friend refresh. The web app is a single uvicorn process, so a plain
    # dict is enough: one entry per account, overwritten by the next refresh.
    friend_refresh_jobs: dict[str, dict] = {}

    def _write_friend_cache(normalized_id, friends, updated_at):
        avatars = dict(getattr(friends, "avatars", None) or {})

        def mutate(accounts):
            target = account_by_unique_id(accounts, normalized_id)
            if not target:
                return None, False
            target["friends_cache"] = list(friends)
            target["friends_cache_updated_at"] = updated_at
            if avatars:
                # 合并而不是覆盖：这次没滚到的好友，上次的头像继续用。
                merged = dict(target.get("friend_avatars") or {})
                merged.update(avatars)
                target["friend_avatars"] = merged
            return None, True

        return update_user_data(mutate, force_reload=True)

    def _record_friend_identity(account, friends):
        """Save the uids a complete refresh read and reconcile the targets."""
        try:
            result = friend_identity.persist_identity_scan(
                account,
                getattr(friends, "uid_entries", None) or [],
                scan_complete=True,
                scanned_names=list(friends),
                sync_user=False,
            )
        except Exception:
            logger.warning(
                "Friend uid update after refresh failed for %s",
                account.get("username", "unknown"),
                exc_info=True,
            )
            return {}
        if not result:
            return {}
        return {
            "uidCount": result["uidCount"],
            "uidDataTrusted": result["uidDataTrusted"],
            "renamed": [
                {"oldName": item["oldName"], "newName": item["newName"]}
                for item in result["renamed"]
            ],
            "missing": [
                item["target"]
                for item in result["targets"]
                if item["status"] == friend_identity.STATUS_MISSING
            ],
        }

    def _finish_friend_job(normalized_id, **fields):
        job = friend_refresh_jobs.get(normalized_id)
        if job is not None:
            job.update(fields)
            job["finishedAt"] = datetime.now().isoformat(timespec="seconds")
        _friend_refresh_active.discard(normalized_id)

    async def _run_friend_refresh_job(normalized_id, account, username):
        def on_progress(collected):
            job = friend_refresh_jobs.get(normalized_id)
            if job is not None:
                job["stage"] = "collecting"
                job["collected"] = int(collected)

        try:
            friends = await asyncio.wait_for(
                fetch_account_friends(account, on_progress=on_progress),
                timeout=_FRIEND_REFRESH_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            logger.warning(
                "Async friend refresh timed out for %s after %ss",
                account.get("username", normalized_id),
                _FRIEND_REFRESH_TIMEOUT_SECONDS,
            )
            # Exceeding the read budget is an incomplete read, not a transport
            # failure, so the console reports it the same way as a stalled scan.
            _finish_friend_job(
                normalized_id,
                state="failed",
                stage="incomplete",
                **_incomplete_scan_fields(
                    f"读取超时，超过 {_FRIEND_REFRESH_TIMEOUT_SECONDS} 秒"
                ),
                scanComplete=False,
            )
            return
        except FriendRefreshError as exc:
            category = exc.category or CATEGORY_STRUCTURE_CHANGED
            logger.warning(
                "Async friend refresh failed for %s category=%s: %s",
                account.get("username", normalized_id),
                category,
                exc,
            )
            _finish_friend_job(
                normalized_id,
                state="failed",
                stage="failed",
                error=str(exc),
                category=category,
                categoryLabel=CATEGORY_LABELS.get(
                    category, CATEGORY_LABELS[CATEGORY_STRUCTURE_CHANGED]
                ),
                retryable=category != CATEGORY_LOGIN_REQUIRED,
            )
            return
        except Exception as exc:
            logger.warning(
                "Async friend refresh errored for %s: %s",
                account.get("username", normalized_id),
                exc,
                exc_info=True,
            )
            _finish_friend_job(
                normalized_id,
                state="failed",
                stage="failed",
                error=str(exc),
                category=CATEGORY_STRUCTURE_CHANGED,
                categoryLabel=CATEGORY_LABELS[CATEGORY_STRUCTURE_CHANGED],
                retryable=True,
            )
            return

        previous_cache = list(account.get("friends_cache") or [])
        scan_complete = bool(getattr(friends, "complete", False))
        scan_reason = str(getattr(friends, "reason", "") or "")
        if not scan_complete:
            # A read that stopped early is not proof the list shrank, so it must
            # never replace the last good cache or rebuild the send index.
            logger.warning(
                "Async friend refresh incomplete for %s: count=%s reason=%s",
                account.get("username", normalized_id),
                len(friends),
                scan_reason or "-",
            )
            _finish_friend_job(
                normalized_id,
                state="failed",
                stage="incomplete",
                **_incomplete_scan_fields(scan_reason),
                scanComplete=False,
            )
            return
        if not friends:
            logger.warning(
                "Async friend refresh returned no names for %s (complete=%s); keeping %s cached friends",
                account.get("username", normalized_id),
                scan_complete,
                len(previous_cache),
            )
            _finish_friend_job(
                normalized_id,
                state="failed",
                stage="empty",
                error="本次没有读到任何好友，已保留上一次的好友数据；请稍后重试，或先确认该账号登录态。",
                category=CATEGORY_EMPTY_RESULT,
                categoryLabel=CATEGORY_LABELS[CATEGORY_EMPTY_RESULT],
                retryable=True,
            )
            return

        updated_at = datetime.now().isoformat(timespec="seconds")
        _write_friend_cache(normalized_id, friends, updated_at)

        index_updated = False
        if scan_complete and friends:
            try:
                record_friend_scan(
                    account,
                    friends,
                    scan_complete=True,
                    targets=account.get("targets") or [],
                )
                index_updated = True
            except Exception:
                logger.warning(
                    "Friend index update after async refresh failed for %s",
                    account.get("username", normalized_id),
                    exc_info=True,
                )
        identity = _record_friend_identity(account, friends) if index_updated else {}

        _finish_friend_job(
            normalized_id,
            state="done",
            stage="done",
            friends=list(friends),
            # 刷新完直接把头像带回前端，省得用户还要手动刷新整页才能看到。
            avatars={
                name: avatar_proxy_url(url)
                for name, url in (getattr(friends, "avatars", None) or {}).items()
                if avatar_proxy_url(url)
            },
            updatedAt=updated_at,
            scanComplete=scan_complete,
            indexUpdated=index_updated,
            identity=identity,
            message=f"已刷新 {len(friends)} 个好友"
            + ("，并已重建发送索引" if index_updated else ""),
        )

    def _start_friend_refresh_if_free(normalized_id, account, username):
        """Start the background friend refresh when nothing blocks it.

        Returns what the caller should report: started, running (already
        refreshing), busy (a send run holds the lock, because the send flow
        drives its own browser per account) or skipped.
        """
        if not normalized_id:
            return "skipped"
        if task_run_lock_status().get("running"):
            return "busy"
        if normalized_id in _friend_refresh_active or friend_refresh_conflict(normalized_id):
            return "running"
        _friend_refresh_active.add(normalized_id)
        friend_refresh_jobs[normalized_id] = {
            "state": "running",
            "stage": "starting",
            "collected": 0,
            "startedAt": datetime.now().isoformat(timespec="seconds"),
            "previousUpdatedAt": account.get("friends_cache_updated_at", ""),
        }
        asyncio.create_task(
            _run_friend_refresh_job(normalized_id, dict(account), str(username or ""))
        )
        return "started"

    # A saved login is verified here, one account at a time: each check drives
    # a browser, and the two-core host shares it with the login browser and the
    # send runs. The check waits until neither of those is running.
    login_verification_lock = asyncio.Lock()
    login_verification_tasks = set()

    async def _wait_until_browser_is_free(deadline):
        loop = asyncio.get_running_loop()
        while loop.time() < deadline:
            if not task_run_lock_status().get("running") and not get_login_lock():
                return True
            await asyncio.sleep(LOGIN_VERIFICATION_IDLE_POLL_SECONDS)
        return False

    async def _verify_saved_login(account_ref, token, generation="", *, delay=0):
        loop = asyncio.get_running_loop()
        if delay:
            await asyncio.sleep(delay)
        async with login_verification_lock:
            # Counted from this account's turn, not from when it was queued.
            deadline = loop.time() + LOGIN_VERIFICATION_MAX_WAIT_SECONDS
            if not await _wait_until_browser_is_free(deadline):
                await asyncio.to_thread(
                    write_login_verification,
                    account_ref,
                    token,
                    "unverified",
                    category="busy",
                    reason="长时间没有空闲的浏览器可用于验证",
                    generation=generation,
                )
                return
            account = account_by_ref(get_userData(force_reload=True), account_ref)
            if not account or (account.get("login_verification") or {}).get("token") != token:
                return
            if generation and account_identity.account_login_generation(account) != generation:
                # A newer login superseded this check while it waited (A7).
                return
            # Only a page that shows the login is gone pauses the account; a
            # timeout, a browser error or an unreadable identity is "unverified"
            # and leaves sending alone (D12/Q4).
            reason, category = "", ""
            expected_uid = actual_uid = ""
            try:
                await asyncio.wait_for(
                    verify_account_session(account, auth_only=True),
                    timeout=LOGIN_VERIFICATION_TIMEOUT_SECONDS,
                )
                outcome = "verified"
            except FriendRefreshError as exc:
                category = exc.category or CATEGORY_STRUCTURE_CHANGED
                reason = str(exc)
                outcome = (
                    "login_required"
                    if category in streak_state.LOGIN_FAILURE_CATEGORIES
                    else "unverified"
                )
            except asyncio.TimeoutError:
                category, reason, outcome = CATEGORY_NETWORK_UNAVAILABLE, "验证登录态超时", "unverified"
            except Exception as exc:  # noqa: BLE001 - any other failure is not a verdict
                logger.warning("Background login verification errored: %s", exc)
                category, reason, outcome = "verification_error", f"验证时出错：{exc}", "unverified"
            if outcome == "verified":
                outcome, category, reason, expected_uid, actual_uid = await check_saved_login_identity(account)
            logger.info(
                "Background login verification: ref=%s outcome=%s category=%s",
                account_ref,
                outcome,
                category or "",
            )
            saved = await asyncio.to_thread(
                write_login_verification,
                account_ref,
                token,
                outcome,
                category=category or "",
                reason=reason or "",
                expected_uid=expected_uid,
                actual_uid=actual_uid,
                generation=generation,
            )
            if outcome != "verified" or not saved:
                return
            # The save used to start this refresh while the saver still held the
            # login workspace, so it never ran; here the browser is free.
            normalized_id = normalize_unique_id(saved.get("unique_id"))
            if task_run_lock_status().get("running") or get_login_lock():
                # The browser got busy during the check; the next manual or
                # post-send refresh will pick the friend list up.
                return
            if normalized_id and normalized_id not in _friend_refresh_active:
                _friend_refresh_active.add(normalized_id)
                friend_refresh_jobs[normalized_id] = {
                    "state": "running",
                    "stage": "starting",
                    "collected": 0,
                    "startedAt": datetime.now().isoformat(timespec="seconds"),
                    "previousUpdatedAt": saved.get("friends_cache_updated_at", ""),
                }
                await _run_friend_refresh_job(normalized_id, saved, "")

    def _queue_login_verification(account_ref, token, generation="", *, delay=0):
        task = asyncio.create_task(
            _verify_saved_login(account_ref, token, generation, delay=delay)
        )
        login_verification_tasks.add(task)

        def finished(done):
            login_verification_tasks.discard(done)
            if not done.cancelled() and done.exception():
                logger.error("Background login verification failed", exc_info=done.exception())

        task.add_done_callback(finished)

    def _requeue_pending_login_verifications():
        """After a restart, verify again whatever was still being verified."""
        for account in get_userData(force_reload=True):
            check = dict(account.get("login_verification") or {})
            ref = str(account.get("account_ref") or "")
            if check.get("state") == "verifying" and check.get("token") and ref:
                _queue_login_verification(
                    ref,
                    check["token"],
                    str(check.get("generation") or ""),
                    delay=LOGIN_VERIFICATION_RESTART_DELAY_SECONDS,
                )

    @app.post("/accounts/{unique_id}/friends/refresh/async")
    async def refresh_account_friend_list_async(request: Request, unique_id: str):
        maybe_redirect = require_user(request)
        if maybe_redirect:
            return JSONResponse({"error": "Unauthorized"}, status_code=401)

        form = await request.form()
        if not validate_csrf(request, str(form.get("csrf_token", ""))):
            return JSONResponse({"error": "Invalid CSRF token"}, status_code=403)

        _, account, access_error = account_for_request(request, unique_id)
        if access_error:
            return JSONResponse(
                {"error": "Forbidden" if access_error.status_code == 403 else "Account not found."},
                status_code=access_error.status_code,
            )

        normalized_id = normalize_unique_id(unique_id)
        if task_run_lock_status().get("running"):
            # A send run drives its own browser per account; starting a refresh
            # at the same time would fight over the same profile.
            return JSONResponse(
                {
                    "error": "发送任务正在运行，为避免与发送流程同时驱动同一账号的浏览器，请稍后再刷新。",
                    "category": "busy",
                    "retryable": True,
                },
                status_code=409,
                headers={"Retry-After": "30"},
            )
        conflict = friend_refresh_conflict(normalized_id)
        if conflict:
            return JSONResponse(
                {"error": conflict, "category": "busy", "retryable": True},
                status_code=429,
                headers={"Retry-After": "5"},
            )

        _friend_refresh_active.add(normalized_id)
        friend_refresh_jobs[normalized_id] = {
            "state": "running",
            "stage": "starting",
            "collected": 0,
            "startedAt": datetime.now().isoformat(timespec="seconds"),
            "previousUpdatedAt": account.get("friends_cache_updated_at", ""),
        }
        asyncio.create_task(
            _run_friend_refresh_job(normalized_id, dict(account), principal(request).get("username", ""))
        )
        return JSONResponse(
            {"ok": True, "state": "running", "job": dict(friend_refresh_jobs[normalized_id])},
            status_code=202,
        )

    @app.get("/accounts/{unique_id}/friends/refresh/status")
    async def refresh_account_friend_list_status(request: Request, unique_id: str):
        maybe_redirect = require_user(request)
        if maybe_redirect:
            return JSONResponse({"error": "Unauthorized"}, status_code=401)

        _, account, access_error = account_for_request(request, unique_id)
        if access_error:
            return JSONResponse(
                {"error": "Forbidden" if access_error.status_code == 403 else "Account not found."},
                status_code=access_error.status_code,
            )

        normalized_id = normalize_unique_id(unique_id)
        job = friend_refresh_jobs.get(normalized_id)
        if job is None:
            return JSONResponse(
                {
                    "state": "idle",
                    "stage": "idle",
                    "previousUpdatedAt": account.get("friends_cache_updated_at", ""),
                }
            )
        return JSONResponse(dict(job))

    # "Immediate patrol" for one account. Same permission and CSRF checks as
    # the friend refresh; the patrol itself runs in the background and shares
    # the per-account browser lock with the sender and the refresher.
    patrol_jobs: dict[str, dict] = {}

    async def _run_patrol_job(normalized_id, account_ref):
        try:
            outcome = await account_patrol.run_patrol(
                [account_ref],
                trigger="manual",
            )
            results = list((outcome or {}).get("accounts") or [])
            result = results[0] if results else {}
            job = patrol_jobs.get(normalized_id)
            if job is not None:
                job.update(
                    {
                        "state": "done" if result else "failed",
                        "conclusion": str(result.get("conclusion") or ""),
                        "conclusionLabel": account_patrol.CONCLUSION_LABELS.get(
                            str(result.get("conclusion") or ""), ""
                        ),
                        "reason": str(result.get("reason") or ("" if result else "账号未启用或已不存在")),
                    }
                )
        except Exception as exc:  # noqa: BLE001 - reported on the job only
            logger.warning("Manual patrol failed for %s: %s", normalized_id, type(exc).__name__, exc_info=True)
            job = patrol_jobs.get(normalized_id)
            if job is not None:
                job.update({"state": "failed", "reason": f"巡查出错：{type(exc).__name__}"})
        finally:
            job = patrol_jobs.get(normalized_id)
            if job is not None:
                job["finishedAt"] = datetime.now().isoformat(timespec="seconds")
            _patrol_active.discard(normalized_id)

    @app.get("/api/patrol/progress")
    async def patrol_progress(request: Request):
        maybe_redirect = require_user(request)
        if maybe_redirect:
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        path = Path(__file__).resolve().parents[2] / "state" / "patrol-progress.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            age = time.time() - path.stat().st_mtime
        except (OSError, json.JSONDecodeError):
            data, age = {"running": False}, 0
        # 进程被强杀时来不及写 finished，文件会一直停在 running=true。
        # 5 分钟没有更新就当成已结束（单账号正常不会超过 5 分钟），
        # 前端据此收起进度条并刷新页面。
        if data.get("running") and age > 300:
            data = {
                **data,
                "running": False,
                "stage": "finished",
                "detail": "检测已结束（或中断）",
            }
        return JSONResponse(data)

    @app.get("/api/patrol/status")
    async def patrol_status(request: Request):
        maybe_redirect = require_user(request)
        if maybe_redirect:
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        return JSONResponse(patrol_status_snapshot())

    @app.post("/ops/patrol")
    async def patrol_all_now(request: Request):
        """「登录检测」：后台跑一次全账号只读巡查（和每日 09:30 那次同一套逻辑）。

        只读：不发送任何消息，不改 cookies；每个账号用自己独立的浏览器档案。
        有发送任务在跑时不启动——那时候账号锁都被占着，巡查只会一个个 skip。
        """
        maybe_redirect = require_user(request)
        if maybe_redirect:
            return maybe_redirect
        form = await request.form()
        if not validate_csrf(request, str(form.get("csrf_token", ""))):
            return Response("Invalid CSRF token", status_code=403)

        if task_run_lock_status().get("running"):
            flash(request, "有发送任务正在运行，登录检测已取消，等这一轮结束再试。", "warning")
            return redirect("/accounts")

        base = Path(__file__).resolve().parents[2]
        script = base / "app" / "main.py"
        if not script.is_file():
            flash(request, "找不到 main.py，无法启动登录检测。", "error")
            return redirect("/accounts")

        env = dict(os.environ)
        env["PLAYWRIGHT_BROWSERS_PATH"] = str(base / "ms-playwright")
        env["PYTHONUNBUFFERED"] = "1"
        try:
            err_handle = open(base / "logs" / "patrol.err.log", "ab")
        except OSError:
            err_handle = subprocess.DEVNULL
        try:
            subprocess.Popen(
                [sys.executable, str(script), "--patrol"],
                cwd=str(base / "app"),
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=err_handle,
                start_new_session=True,
            )
        except OSError as exc:
            flash(request, f"登录检测启动失败：{exc}", "error")
            return redirect("/accounts")
        finally:
            if hasattr(err_handle, "close"):
                err_handle.close()

        flash(
            request,
            "已开始登录检测（只读，不发消息）。约 20~60 秒，稍后刷新本页看结果。",
            "info",
        )
        return redirect("/accounts")

    @app.post("/accounts/{unique_id}/patrol")
    async def patrol_account_now(request: Request, unique_id: str):
        maybe_redirect = require_user(request)
        if maybe_redirect:
            return JSONResponse({"error": "Unauthorized"}, status_code=401)

        form = await request.form()
        if not validate_csrf(request, str(form.get("csrf_token", ""))):
            return JSONResponse({"error": "Invalid CSRF token"}, status_code=403)

        _, account, access_error = account_for_request(request, unique_id)
        if access_error:
            return JSONResponse(
                {"error": "Forbidden" if access_error.status_code == 403 else "Account not found."},
                status_code=access_error.status_code,
            )
        if not account.get("enabled", True):
            return JSONResponse(
                {"error": "账号已停用，巡查只检查启用的账号。", "category": "disabled"},
                status_code=409,
            )

        normalized_id = normalize_unique_id(unique_id)
        if task_run_lock_status().get("running"):
            # A send run drives its own browser per account; same rule as the
            # friend refresh.
            return JSONResponse(
                {
                    "error": "发送任务正在运行，为避免与发送流程同时驱动同一账号的浏览器，请稍后再巡查。",
                    "category": "busy",
                    "retryable": True,
                },
                status_code=409,
                headers={"Retry-After": "30"},
            )
        if normalized_id in _patrol_active:
            return JSONResponse(
                {"error": "该账号已有巡查正在进行，请稍后再试", "category": "busy", "retryable": True},
                status_code=429,
                headers={"Retry-After": "10"},
            )
        conflict = friend_refresh_conflict(normalized_id)
        if conflict:
            return JSONResponse(
                {"error": conflict, "category": "busy", "retryable": True},
                status_code=429,
                headers={"Retry-After": "5"},
            )

        _patrol_active.add(normalized_id)
        patrol_jobs[normalized_id] = {
            "state": "running",
            "startedAt": datetime.now().isoformat(timespec="seconds"),
        }
        _start_background(
            _run_patrol_job(normalized_id, str(account.get("account_ref") or normalized_id))
        )
        return JSONResponse(
            {"ok": True, "state": "running", "job": dict(patrol_jobs[normalized_id])},
            status_code=202,
        )

    @app.get("/accounts/{unique_id}/patrol/status")
    async def patrol_account_status(request: Request, unique_id: str):
        maybe_redirect = require_user(request)
        if maybe_redirect:
            return JSONResponse({"error": "Unauthorized"}, status_code=401)

        _, account, access_error = account_for_request(request, unique_id)
        if access_error:
            return JSONResponse(
                {"error": "Forbidden" if access_error.status_code == 403 else "Account not found."},
                status_code=access_error.status_code,
            )
        normalized_id = normalize_unique_id(unique_id)
        job = dict(patrol_jobs.get(normalized_id) or {"state": "idle"})
        job["latest"] = account_patrol.patrol_view(account)
        return JSONResponse(job)

    # 「打开浏览器」：给用户看一眼这个账号自己的浏览器（调试用）。
    # 浏览器必须活到用户手动关掉，所以由独立进程 bin/account_browser.py 持有，
    # 它同时拿着这个账号的浏览器锁，发送/巡查会正确地等它。

    def account_browser_states():
        """所有账号的「浏览器已打开」状态，按账号键分开存。

        多账号下不能只留一条：A 的浏览器还开着时，B 写自己的状态会被
        「别的进程正开着」挡掉，B 就永远显示「没打开」。
        """
        try:
            data = json.loads(ACCOUNT_BROWSER_STATE_PATH.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        if not isinstance(data, dict):
            return {}
        accounts = data.get("accounts")
        if isinstance(accounts, dict):
            return accounts
        # 旧格式：整个文件就是一条记录
        if data.get("state"):
            key = str(data.get("accountRef") or data.get("uniqueId") or "").strip()
            if key:
                return {key: data}
        return {}

    def account_browser_state(account=None):
        if not account:
            return {}
        states = account_browser_states()
        for key in (account.get("account_ref"), account.get("unique_id")):
            key = str(key or "").strip()
            if key and isinstance(states.get(key), dict):
                return states[key]
        return {}

    def _browser_helper_alive(pid):
        try:
            os.kill(int(pid), 0)
        except (TypeError, ValueError, ProcessLookupError):
            return False
        except PermissionError:
            return True
        except OSError:
            return True
        return True

    def account_browser_is_open_for(account):
        state = account_browser_state(account)
        if state.get("state") != "open":
            return False
        # 脚本被强杀时会留下「open」但进程已经没了；不查 pid 就会永远显示
        # 「已经打开了」，用户再点也不会有反应。
        if not _browser_helper_alive(state.get("pid")):
            return False
        ref = str(account.get("account_ref") or "")
        unique = str(account.get("unique_id") or "")
        if ref and str(state.get("accountRef") or "") == ref:
            return True
        return bool(unique) and str(state.get("uniqueId") or "") == unique

    @app.post("/accounts/{unique_id}/browser")
    async def open_account_browser(request: Request, unique_id: str):
        maybe_redirect = require_user(request)
        if maybe_redirect:
            return JSONResponse({"error": "Unauthorized"}, status_code=401)

        form = await request.form()
        if not validate_csrf(request, str(form.get("csrf_token", ""))):
            return JSONResponse({"error": "Invalid CSRF token"}, status_code=403)

        _, account, access_error = account_for_request(request, unique_id)
        if access_error:
            return JSONResponse(
                {"error": "Forbidden" if access_error.status_code == 403 else "Account not found."},
                status_code=access_error.status_code,
            )
        if account_browser_is_open_for(account):
            return JSONResponse(
                {"ok": True, "state": "open", "message": "这个账号的浏览器已经打开了"},
            )
        if not ACCOUNT_BROWSER_SCRIPT.is_file():
            return JSONResponse(
                {"error": "打开浏览器的脚本缺失（bin/account_browser.py）"}, status_code=500
            )

        env = os.environ.copy()
        env.update(
            {
                "PLAYWRIGHT_BROWSERS_PATH": str(PROJECT_ROOT / "ms-playwright"),
                "PYTHONUNBUFFERED": "1",
                "PYTHONDONTWRITEBYTECODE": "1",
                "LANG": env.get("LANG") or "en_US.UTF-8",
            }
        )
        args = [sys.executable, str(ACCOUNT_BROWSER_SCRIPT)]
        ref = str(account.get("account_ref") or "")
        if ref:
            args += ["--account-ref", ref]
        else:
            args += ["--unique-id", normalize_unique_id(unique_id)]
        try:
            ACCOUNT_BROWSER_LOG.parent.mkdir(parents=True, exist_ok=True)
            with ACCOUNT_BROWSER_LOG.open("a", encoding="utf-8") as handle:
                subprocess.Popen(
                    args,
                    cwd=str(BASE_DIR.parent),
                    env=env,
                    stdout=handle,
                    stderr=handle,
                    start_new_session=True,
                )
        except OSError as exc:
            logger.warning("failed to open account browser: %s", exc)
            return JSONResponse({"error": f"启动浏览器失败：{exc}"}, status_code=500)

        # 等脚本把状态写出来，用户点一下就能看到结果，不用自己再刷新。
        state = {}
        for _ in range(45):
            await asyncio.sleep(0.2)
            state = account_browser_state(account)
            if state.get("state") in {"open", "busy", "error"}:
                break
        if state.get("state") == "open":
            return JSONResponse(
                {"ok": True, "state": "open", "message": "浏览器已打开，关闭窗口即可结束"}
            )
        if state.get("state") == "busy":
            return JSONResponse(
                {
                    "error": str(state.get("reason") or "这个账号的浏览器正被其他任务占用"),
                    "state": "busy",
                },
                status_code=409,
            )
        if state.get("state") == "error":
            return JSONResponse(
                {"error": str(state.get("reason") or "浏览器打开失败")}, status_code=500
            )
        return JSONResponse(
            {
                "ok": True,
                "state": "starting",
                "message": "正在启动浏览器，几秒后窗口会出现",
            },
            status_code=202,
        )

    @app.get("/accounts/{unique_id}/browser/status")
    async def account_browser_status(request: Request, unique_id: str):
        maybe_redirect = require_user(request)
        if maybe_redirect:
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        _, account, access_error = account_for_request(request, unique_id)
        if access_error:
            return JSONResponse(
                {"error": "Forbidden" if access_error.status_code == 403 else "Account not found."},
                status_code=access_error.status_code,
            )
        state = account_browser_state(account)
        open_for_account = account_browser_is_open_for(account)
        return JSONResponse(
            {
                "open": open_for_account,
                "state": str(state.get("state") or ""),
                # 失败原因要回传给前端，否则「打开浏览器」点了只会静默卡住
                "reason": str(state.get("reason") or ""),
            }
        )

    @app.post("/accounts/{unique_id}/friends/refresh")
    async def refresh_account_friend_list(request: Request, unique_id: str):
        maybe_redirect = require_user(request)
        if maybe_redirect:
            return JSONResponse({"error": "Unauthorized"}, status_code=401)

        form = await request.form()
        if not validate_csrf(request, str(form.get("csrf_token", ""))):
            return JSONResponse({"error": "Invalid CSRF token"}, status_code=403)

        _, account, access_error = account_for_request(request, unique_id)
        if access_error:
            return JSONResponse({"error": "Forbidden" if access_error.status_code == 403 else "Account not found."}, status_code=access_error.status_code)

        normalized_id = normalize_unique_id(unique_id)
        if task_run_lock_status().get("running"):
            return JSONResponse(
                {
                    "error": "发送任务正在运行，为避免与发送流程同时驱动同一账号的浏览器，请稍后再刷新。",
                    "category": "busy",
                    "retryable": True,
                },
                status_code=409,
                headers={"Retry-After": "30"},
            )
        conflict = friend_refresh_conflict(normalized_id)
        if conflict:
            # 429 keeps the caller's account data untouched and tells the caller
            # to retry later; no second browser is started.
            return JSONResponse(
                {"error": conflict, "category": "busy", "retryable": True},
                status_code=429,
                headers={"Retry-After": "5"},
            )

        _friend_refresh_active.add(normalized_id)
        try:
            friends = await asyncio.wait_for(
                fetch_account_friends(account),
                timeout=_FRIEND_REFRESH_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            logger.warning(
                "Friend refresh timed out for %s after %ss",
                account.get("username", normalized_id),
                _FRIEND_REFRESH_TIMEOUT_SECONDS,
            )
            return JSONResponse(
                {
                    # Exceeding the read budget is an incomplete read, not a
                    # transport failure, so the console reports it as such.
                    **_incomplete_scan_fields(
                        f"读取超时，超过 {_FRIEND_REFRESH_TIMEOUT_SECONDS} 秒"
                    ),
                    "scan_complete": False,
                    "previousUpdatedAt": account.get("friends_cache_updated_at", ""),
                },
                status_code=504,
            )
        except FriendRefreshError as exc:
            category = exc.category or CATEGORY_STRUCTURE_CHANGED
            logger.warning(
                "Friend refresh failed for %s category=%s: %s",
                account.get("username", normalized_id),
                category,
                exc,
            )
            status_code = 401 if category == CATEGORY_LOGIN_REQUIRED else 502
            return JSONResponse(
                {
                    "error": str(exc),
                    "category": category,
                    "categoryLabel": CATEGORY_LABELS.get(category, CATEGORY_LABELS[CATEGORY_STRUCTURE_CHANGED]),
                    "retryable": category != CATEGORY_LOGIN_REQUIRED,
                    "previousUpdatedAt": account.get("friends_cache_updated_at", ""),
                },
                status_code=status_code,
            )
        except RuntimeError as exc:
            return JSONResponse(
                {
                    "error": str(exc),
                    "category": CATEGORY_STRUCTURE_CHANGED,
                    "categoryLabel": CATEGORY_LABELS[CATEGORY_STRUCTURE_CHANGED],
                    "retryable": True,
                    "previousUpdatedAt": account.get("friends_cache_updated_at", ""),
                },
                status_code=502,
            )
        finally:
            _friend_refresh_active.discard(normalized_id)

        previous_updated_at = account.get("friends_cache_updated_at", "")
        previous_cache = list(account.get("friends_cache") or [])
        scan_complete = bool(getattr(friends, "complete", False))
        scan_reason = str(getattr(friends, "reason", "") or "")
        if not scan_complete:
            # A read that stopped early is not proof the list shrank, so it must
            # never replace the last good cache or rebuild the send index.
            logger.warning(
                "Friend refresh incomplete for %s: count=%s reason=%s",
                account.get("username", normalized_id),
                len(friends),
                scan_reason or "-",
            )
            return JSONResponse(
                {
                    **_incomplete_scan_fields(scan_reason),
                    "scan_complete": False,
                    "previousUpdatedAt": previous_updated_at,
                },
                status_code=502,
            )
        if not friends:
            # An empty read is not proof that the friend list is empty, so keep
            # whatever we had and let the operator retry instead of wiping the
            # friend picker with a single flaky read.
            logger.warning(
                "Friend refresh returned no names for %s (complete=%s); keeping %s cached friends",
                account.get("username", normalized_id),
                scan_complete,
                len(previous_cache),
            )
            return JSONResponse(
                {
                    "error": "本次没有读到任何好友，已保留上一次的好友数据；请稍后重试，或先确认该账号登录态。",
                    "category": CATEGORY_EMPTY_RESULT,
                    "categoryLabel": CATEGORY_LABELS[CATEGORY_EMPTY_RESULT],
                    "retryable": True,
                    "previousUpdatedAt": previous_updated_at,
                },
                status_code=502,
            )

        updated_at = datetime.now().isoformat(timespec="seconds")

        def mutate(updated_account, accounts):
            del accounts
            updated_account["friends_cache"] = friends
            updated_account["friends_cache_updated_at"] = updated_at
            return None

        _, _, access_error = mutate_account_for_request(
            request,
            unique_id,
            mutate,
        )
        if access_error:
            return JSONResponse(
                {"error": "Forbidden" if access_error == 403 else "Account not found."},
                status_code=access_error,
            )

        index_updated = False
        if scan_complete and friends:
            try:
                record_friend_scan(
                    account,
                    friends,
                    scan_complete=True,
                    targets=account.get("targets") or [],
                )
                index_updated = True
            except Exception:
                logger.warning(
                    "Friend index update after refresh failed for %s",
                    account.get("username", normalized_id),
                    exc_info=True,
                )
        identity = _record_friend_identity(account, friends) if index_updated else {}

        logger.info(
            "Friend refresh stored for %s: count=%s complete=%s index_updated=%s",
            account.get("username", normalized_id),
            len(friends),
            scan_complete,
            index_updated,
        )
        return JSONResponse(
            {
                "friends": friends,
                "updated_at": updated_at,
                "previous_updated_at": previous_updated_at,
                "scan_complete": scan_complete,
                "index_updated": index_updated,
                "identity": identity,
                "message": f"已刷新 {len(friends)} 个好友"
                + ("，并已重建发送索引" if index_updated else ""),
            }
        )

    @app.post("/accounts/{unique_id}/merge-into")
    async def merge_duplicate_account(request: Request, unique_id: str):
        """Move the targets and ledgers of a duplicate row into the row to keep."""
        maybe_redirect = require_user(request)
        if maybe_redirect:
            return JSONResponse({"redirect": "/"}, status_code=401)
        form = await request.form()
        if not validate_csrf(request, str(form.get("csrf_token", ""))):
            flash(request, "合并失败：页面已过期，请刷新后重试。", "error")
            return redirect("/accounts")

        _, source, access_error = account_for_request(request, unique_id)
        if access_error:
            flash(request, "合并失败：找不到这条账号或没有权限。", "error")
            return redirect("/accounts")

        target_ref = str(form.get("target_account_ref", "")).strip()
        accounts, _ = ensure_account_refs(get_userData(force_reload=True))
        target = account_by_ref(accounts, target_ref)
        if not target or not can_access_account(principal(request), target):
            flash(request, "合并失败：要保留的账号不存在或无权访问。", "error")
            return redirect("/accounts")

        source_name = str(source.get("username") or "").strip()
        target_name = str(target.get("username") or "").strip()
        if not source_name or source_name != target_name:
            # Same nickname is the whole point: it is what makes two rows look
            # like one account, and merging different people would be data loss.
            flash(request, "合并失败：只能合并昵称相同的账号，请确认这两条确实是同一个账号。", "error")
            return redirect("/accounts")
        if normalize_unique_id(source.get("unique_id")) == normalize_unique_id(target.get("unique_id")):
            flash(request, "合并失败：两条记录指向同一个账号，无需合并。", "error")
            return redirect("/accounts")

        merged, changed = merge_user_account_into(
            source.get("unique_id"), target.get("unique_id")
        )
        if not changed:
            flash(request, "合并失败：账号可能已被其他操作改动，请刷新后重试。", "error")
            return redirect("/accounts")
        logger.info(
            "Merged duplicate account: kept_uid=%s removed_uid=%s targets=%s",
            normalize_unique_id(target.get("unique_id")),
            normalize_unique_id(source.get("unique_id")),
            len(merged.get("targets") or []) if merged else 0,
        )
        flash(
            request,
            f"已合并重复账号：目标已并入保留账号，现有 {len((merged or {}).get('targets') or [])} 个目标。",
            "success",
        )
        return redirect("/accounts")

    @app.post("/accounts/{unique_id}/delete")
    async def delete_account(request: Request, unique_id: str):
        # Any user may delete an account they own; mutate_account_for_request
        # rejects the rest with 403. Admin still deletes anything.
        maybe_redirect = require_user(request)
        if maybe_redirect:
            return maybe_redirect

        form = await request.form()
        if not validate_csrf(request, str(form.get("csrf_token", ""))):
            return Response("Invalid CSRF token", status_code=403)

        current = principal(request)

        def mutate(account, accounts):
            del account
            normalized = normalize_unique_id(unique_id)
            removed_refs = set()
            remaining = []
            for item in accounts:
                # Duplicate rows for one unique_id are legacy data; only remove
                # the ones this user may actually access so a delete can never
                # take another user's row with it.
                if (
                    normalize_unique_id(item.get("unique_id")) == normalized
                    and can_access_account(current, item)
                ):
                    ref = str(item.get("account_ref", "")).strip()
                    if ref:
                        removed_refs.add(ref)
                    continue
                remaining.append(item)
            accounts[:] = remaining
            if removed_refs:
                # Drop the dangling ownership so no user keeps a ref pointing at
                # a row that no longer exists.
                remove_account_refs_from_users(removed_refs)
            return None

        account, _, access_error = mutate_account_for_request(
            request,
            unique_id,
            mutate,
        )
        if access_error:
            return PlainTextResponse(
                "Forbidden" if access_error == 403 else "Account not found",
                status_code=access_error,
            )
        if account:
            flash(request, "Account deleted.", "success")
        else:
            flash(request, "Account not found.", "error")
        return redirect("/accounts")

    @app.post("/accounts/{unique_id}/retry-target")
    async def retry_account_target(request: Request, unique_id: str):
        maybe_redirect = require_user(request)
        if maybe_redirect:
            return maybe_redirect

        form = await request.form()
        if not validate_csrf(request, str(form.get("csrf_token", ""))):
            return Response("Invalid CSRF token", status_code=403)

        target_name = str(form.get("target", "")).strip()
        if not target_name:
            flash(request, "Target is required for retry.", "error")
            return redirect("/progress")

        accounts, account, access_error = account_for_request(request, unique_id)
        if access_error:
            return access_error

        lock_status = task_run_lock_status()
        if lock_status.get("running"):
            flash(request, "已有发送任务正在运行，本次单目标重试没有启动。请等当前任务结束后再试。", "warning")
            return redirect("/progress")

        account_copy = dict(account)
        account_copy["targets"] = [target_name]
        config = manual_retry_config(get_config(force_reload=True))
        channel = manual_retry_channel(config)
        run_id = uuid.uuid4().hex
        started_at = datetime.now(timezone.utc)
        run_status = "completed"

        try:
            try:
                with task_run_lock():
                    # The retry has to use the same channel as the scheduled run;
                    # a browser-only retry would contradict a protocol-primary
                    # deployment and record evidence the operator cannot trust.
                    if channel == "protocol":
                        await run_protocol_tasks(
                            config,
                            [account_copy],
                            None,
                            run_id=run_id,
                            allow_retry=True,
                        )
                    else:
                        await run_browser_tasks(
                            config,
                            [account_copy],
                            run_id=run_id,
                            allow_retry=True,
                        )
            except Exception as exc:
                run_status = "failed"
                flash(request, f"Retry failed for {account.get('username', 'Account')} / {target_name}: {exc}", "error")
                return redirect("/progress")
        finally:
            try:
                _append_streak_run_report(
                    run_id,
                    started_at,
                    config,
                    get_userData(force_reload=True),
                    run_status=run_status,
                )
            except Exception:
                logger.exception(
                    "Failed to append manual streak retry report for %s / %s",
                    account.get("username", "Account"),
                    target_name,
                )

        updated_account = find_account(get_userData(force_reload=True), unique_id) or {}
        if _target_sent_today(updated_account, target_name):
            flash(request, f"已重试 {account.get('username', 'Account')} / {target_name}，并获得强证据确认。", "success")
        elif _target_unconfirmed_today(updated_account, target_name):
            failure_entry = streak_state.failure_entry(updated_account, target_name)
            reason = str(failure_entry.get("reason") or "Retry ran but did not get strong confirmation.")
            flash(request, f"已执行 {account.get('username', 'Account')} / {target_name}，但未强确认，已进入待核验/待补发：{reason}", "warning")
        else:
            account_failure = dict(updated_account.get("account_failure") or {})
            affected_targets = list(account_failure.get("affectedTargets") or [])
            failure_entry = streak_state.failure_entry(updated_account, target_name)
            if any(
                streak_state.target_keys_match(
                    updated_account,
                    target_name,
                    affected_target,
                )
                for affected_target in affected_targets
            ):
                reason = str(account_failure.get("reason") or "Account-level browser failure.")
            else:
                reason = str(failure_entry.get("reason") or "Retry did not confirm a successful send.")
            flash(request, f"Retry did not succeed for {account.get('username', 'Account')} / {target_name}: {reason}", "error")
        return redirect("/progress")

    @app.post("/accounts/{unique_id}/mark-target-unconfirmed")
    async def mark_account_target_unconfirmed(request: Request, unique_id: str):
        maybe_redirect = require_user(request)
        if maybe_redirect:
            return maybe_redirect

        form = await request.form()
        if not validate_csrf(request, str(form.get("csrf_token", ""))):
            return Response("Invalid CSRF token", status_code=403)

        target_name = str(form.get("target", "")).strip()
        if not target_name:
            flash(request, "Target is required.", "error")
            return redirect("/progress")

        def mutate(account, accounts):
            del accounts
            # The button is only offered for confirmed records, and it must always
            # take effect: without force, a record from an earlier day was silently
            # refused, so the click looked successful but changed nothing.
            return mark_target_unconfirmed(account, target_name, force=True)

        account, changed, access_error = mutate_account_for_request(
            request,
            unique_id,
            mutate,
        )
        if access_error:
            return PlainTextResponse(
                "Forbidden" if access_error == 403 else "Account not found",
                status_code=access_error,
            )

        if changed:
            flash(request, f"已将 {account.get('username', 'Account')} / {target_name} 标记为待核验/待补发。", "warning")
        else:
            flash(request, f"{target_name} 没有可重置或不是今日记录，未自动重置。", "info")
        return redirect("/progress")

    @app.post("/config")
    async def save_runtime_config(request: Request):
        maybe_redirect = require_admin(request)
        if maybe_redirect:
            return maybe_redirect

        form = await request.form()
        if not validate_csrf(request, str(form.get("csrf_token", ""))):
            return Response("Invalid CSRF token", status_code=403)

        def mutate(config):
            apply_runtime_config_form(config, form)
            return None, True

        update_config(mutate, force_reload=True)

        if wants_json(request):
            return json_saved(request, "发送内容已保存")
        flash(request, "Runtime config saved.", "success")
        return redirect("/send-settings#messages")

    @app.post("/settings")
    async def save_panel_settings(request: Request):
        maybe_redirect = require_admin(request)
        if maybe_redirect:
            return maybe_redirect

        form = await request.form()
        if not validate_csrf(request, str(form.get("csrf_token", ""))):
            return Response("Invalid CSRF token", status_code=403)

        settings = get_app_settings(force_reload=True)
        settings["compose_root"] = str(form.get("compose_root", settings.get("compose_root", ""))).strip()
        settings["ops_log_file"] = str(form.get("ops_log_file", settings.get("ops_log_file", ""))).strip()
        settings["proxy_refresh_script"] = str(form.get("proxy_refresh_script", settings.get("proxy_refresh_script", ""))).strip()
        settings["login_desktop_api_url"] = str(
            form.get("login_desktop_api_url", settings.get("login_desktop_api_url", "http://127.0.0.1:18090"))
        ).strip()
        network_mode = str(form.get("douyin_network_mode", settings.get("douyin_network_mode", "direct"))).strip().lower()
        settings["douyin_network_mode"] = network_mode if network_mode in {"direct", "mihomo"} else "direct"
        settings["douyin_proxy_url"] = str(form.get("douyin_proxy_url", settings.get("douyin_proxy_url", "http://proxy:7890"))).strip()
        # A blank / non-numeric ui_port used to raise ValueError out of the
        # form handler and turn the save into a 500 with nothing persisted.
        settings["ui_port"] = coerce_int(
            form.get("ui_port", settings.get("ui_port", 8787)),
            settings.get("ui_port", 8787),
            1,
            65535,
        )
        save_app_settings(settings)

        new_password = str(form.get("new_password", ""))
        confirm_password = str(form.get("confirm_password", ""))
        if new_password:
            # Kept only so an old bookmarked form does not silently do nothing.
            message = "已改为本机模式，密码不再参与登录；用户名在「设置 › 本机」里改。"
            if wants_json(request):
                return json_saved(request, message, "info")
            flash(request, message, "info")
            return redirect("/settings#local")

        if wants_json(request):
            return json_saved(request, "设置已保存")
        flash(request, "Panel settings saved.", "success")
        return redirect("/settings#system")

    @app.post("/settings/notifications")
    async def save_notifications(request: Request):
        maybe_redirect = require_admin(request)
        if maybe_redirect:
            return maybe_redirect

        form = await request.form()
        if not validate_csrf(request, str(form.get("csrf_token", ""))):
            return Response("Invalid CSRF token", status_code=403)

        def mutate(config):
            if "system_enabled" in form:
                # 系统通知：只保留这一个渠道，旧的第三方机器人配置直接丢弃
                config["notifications"] = {
                    "system": {
                        "enabled": str(form.get("system_enabled", "")).strip() == "on",
                        "sound": str(form.get("system_sound", "")).strip() == "on",
                        "autoReply": str(form.get("system_autoReply", "")).strip() == "on",
                        "streak": str(form.get("system_streak", "")).strip() == "on",
                        "groupPing": str(form.get("system_groupPing", "")).strip() == "on",
                    }
                }
                return [], True
            normalized, errors = notify.apply_form(config.get("notifications"), form)
            if errors:
                return errors, False
            config["notifications"] = normalized
            return errors, True

        errors = update_config(mutate, force_reload=True)
        if errors:
            message = "通知设置未保存：" + "；".join(errors)
            flash(request, message, "error")
        else:
            message = "通知设置已保存。" if "system_enabled" not in form else "系统通知设置已保存。"
            flash(request, message, "success")
        if request.headers.get("x-requested-with") == "XMLHttpRequest":
            request.session.pop("flash", None)
            return JSONResponse({"message": message, "level": "error" if errors else "success"})
        return redirect("/settings#notify")

    @app.post("/settings/notifications/test")
    async def test_notification_channel(request: Request):
        maybe_redirect = require_admin(request)
        if maybe_redirect:
            return maybe_redirect

        form = await request.form()
        if not validate_csrf(request, str(form.get("csrf_token", ""))):
            return Response("Invalid CSRF token", status_code=403)

        channel = str(form.get("channel", "")).strip()
        if channel == "system":
            from utils import system_notify

            ok = await asyncio.to_thread(system_notify.test)
            message = "测试通知已发送，请查看右上角通知中心。" if ok else "通知发送失败，请检查是否允许通知。"
            flash(request, message, "success" if ok else "error")
            return redirect("/settings#notify")
        if channel not in notify.CHANNEL_NAMES:
            flash(request, "未知推送渠道，测试没有发送。", "error")
            return redirect("/settings#notify")

        # Test uses the saved config, so unsaved edits are not sent.
        saved = get_config(force_reload=True).get("notifications")
        ok, message = await asyncio.to_thread(notify.send_test, channel, saved)
        level = "success" if ok else "error"
        flash(request, message, level)
        if request.headers.get("x-requested-with") == "XMLHttpRequest":
            request.session.pop("flash", None)
            return JSONResponse({"message": message, "level": level})
        return redirect("/settings#notify")

    @app.post("/ops/run-now")
    async def run_now(request: Request):
        maybe_redirect = require_user(request)
        if maybe_redirect:
            return maybe_redirect

        form = await request.form()
        if not validate_csrf(request, str(form.get("csrf_token", ""))):
            return Response("Invalid CSRF token", status_code=403)

        refs = principal_account_refs(request)
        pid = run_task_now(
            force_all=refs is None,
            account_refs=refs,
            # 「补发异常」= 好友只补没发出去的 + 群聊保活只补到期没保活的。
            # 原来的 --force 会把已经保活过的群也再发一遍，属于过度发送。
            include_group_ping=True,
            group_ping_force=False,
        )
        if pid == TASK_ALREADY_RUNNING:
            flash(request, "已有发送任务正在运行，本次补发全部对象没有启动。请等当前任务结束后再试。", "warning")
        elif pid == -1:
            flash(request, "Failed to start the full resend run. Check server logs for details.", "error")
        else:
            flash(
                request,
                f"已启动补发全部对象后台任务（pid {pid}）。好友发完后会接着把群聊保活也全发一遍。执行详情见「执行进度」。",
                "info",
            )
        return redirect("/progress")

    @app.post("/ops/run-failed")
    async def run_failed_retry(request: Request):
        maybe_redirect = require_user(request)
        if maybe_redirect:
            return maybe_redirect

        form = await request.form()
        if not validate_csrf(request, str(form.get("csrf_token", ""))):
            return Response("Invalid CSRF token", status_code=403)

        refs = principal_account_refs(request)
        pid = run_failed_retry_now(account_refs=refs)
        if pid == TASK_ALREADY_RUNNING:
            flash(request, "已有发送任务正在运行，本次补发未成功目标没有启动。请等当前任务结束后再试。", "warning")
        elif pid == -1:
            flash(request, "Failed to start the failed-target retry run. Check server logs for details.", "error")
        else:
            flash(request, f"已启动补发未成功目标后台任务（pid {pid}）。好友和上次失败的群都会补一遍。执行详情见「执行进度」。", "info")
        return redirect("/progress")

    @app.post("/ops/run-unsent")
    async def run_unsent_retry(request: Request):
        maybe_redirect = require_user(request)
        if maybe_redirect:
            return maybe_redirect

        form = await request.form()
        if not validate_csrf(request, str(form.get("csrf_token", ""))):
            return Response("Invalid CSRF token", status_code=403)

        refs = principal_account_refs(request)
        pid = run_unsent_retry_now(account_refs=refs)
        if pid == TASK_ALREADY_RUNNING:
            flash(request, "A send task is already running; unsent retry was not started.", "warning")
        elif pid == -1:
            flash(request, "Failed to start the unsent-target retry run. Check server logs for details.", "error")
        else:
            flash(request, f"已启动待发送目标补发任务（pid {pid}）。执行详情见「执行进度」。", "info")
        return redirect("/progress")

    @app.post("/ops/proxy/refresh")
    async def proxy_refresh(request: Request):
        maybe_redirect = require_admin(request)
        if maybe_redirect:
            return maybe_redirect

        form = await request.form()
        if not validate_csrf(request, str(form.get("csrf_token", ""))):
            return Response("Invalid CSRF token", status_code=403)

        refresh_proxy()
        flash(request, "Proxy subscription refreshed.", "success")
        return redirect("/settings#ops")

    @app.post("/ops/proxy/restart")
    async def proxy_restart(request: Request):
        maybe_redirect = require_admin(request)
        if maybe_redirect:
            return maybe_redirect

        form = await request.form()
        if not validate_csrf(request, str(form.get("csrf_token", ""))):
            return Response("Invalid CSRF token", status_code=403)

        restart_proxy()
        flash(request, "Proxy container restarted.", "success")
        return redirect("/settings#ops")

    @app.post("/ops/schedule")
    async def save_schedule(request: Request):
        maybe_redirect = require_admin(request)
        if maybe_redirect:
            return maybe_redirect

        form = await request.form()
        if not validate_csrf(request, str(form.get("csrf_token", ""))):
            return Response("Invalid CSRF token", status_code=403)

        time_string = str(form.get("daily_schedule", "")).strip()
        window_state = schedule_window_state()
        if window_state.get("inside"):
            # Freeze the window while today's window is running: changing it
            # mid-window would silently retime the rest of the day.
            message = (
                f"现在是发送窗口 {window_state.get('label')} 内，"
                f"窗口配置在窗口结束（{int(window_state.get('endHour') or 0):02d}:00）之前不可修改。"
            )
            if wants_json(request):
                return json_saved(request, message, "error")
            flash(request, message, "error")
            return redirect("/send-settings#schedule")
        try:
            result = update_daily_schedule(time_string)
        except ValueError as exc:
            # 自动保存会在输入过程中反复提交，格式没写完是常态，不能抛 500。
            message = f"发送时间格式不正确：{exc}"
            if wants_json(request):
                return json_saved(request, message, "error")
            flash(request, message, "error")
            return redirect("/send-settings#schedule")
        ok = getattr(result, "returncode", 1) == 0
        # update_daily_schedule 先写 config.json（launchd 调度的依据），再同步旧的
        # crontab。crontab 失败不影响实际调度，别让面板显示成「保存失败」。
        message = f"发送时间已保存：{time_string}"
        if not ok:
            detail = str(getattr(result, "stderr", "") or "").strip()[:80]
            message += f"（旧 crontab 未同步：{detail}）"
        if wants_json(request):
            return json_saved(request, message, "success")
        flash(request, message, "success")
        return redirect("/send-settings#schedule")

    @app.post("/ops/group-ping")
    async def save_group_ping(request: Request):
        """保存共用项：周期、时段、发送内容。

        每个账号的「启用 / 保活哪几个群」在 ``/ops/group-ping/accounts/{id}``，
        两个表单各自自动保存，互不覆盖。
        """
        maybe_redirect = require_admin(request)
        if maybe_redirect:
            return maybe_redirect
        form = await request.form()
        if not validate_csrf(request, str(form.get("csrf_token", ""))):
            return Response("Invalid CSRF token", status_code=403)

        try:
            start_hour, end_hour = parse_group_window(str(form.get("window", "")))
        except ValueError as exc:
            if wants_json(request):
                return json_saved(request, f"群保活没保存：{exc}", "error")
            flash(request, f"群保活没保存：{exc}", "error")
            return redirect("/send-settings#groups")

        try:
            interval = int(str(form.get("intervalDays") or "7"))
        except ValueError:
            interval = GROUP_PING_DEFAULTS["intervalDays"]
        interval = max(1, min(29, interval))
        # 和续火花的「发送内容」保持同一套解析：只按换行拆，不按逗号拆，
        # 否则一句带逗号的正常话会被切成两条；表情写作 [续火花] 原样保留。
        raw_variants = str(form.get("groupMessageVariants") or "").replace("\r", "\n")
        variants = [line.strip()[:200] for line in raw_variants.split("\n") if line.strip()]
        if not variants:
            variants = [GROUP_PING_DEFAULTS["messageTemplate"]]
        message = variants[0]

        def mutate(config):
            section = dict(config.get("groupPing") or {})
            section.update(
                {
                    "intervalDays": interval,
                    "messageTemplate": message,
                    "messageVariants": variants,
                    "windowStartHour": start_hour,
                    "windowEndHour": end_hour,
                }
            )
            config["groupPing"] = section

        update_config(mutate, force_reload=True)
        message_text = (
            f"群保活共用设置已保存：每 {interval} 天一次，"
            f"{start_hour}–{end_hour} 点之间发「{message}」。"
        )
        if wants_json(request):
            return json_saved(request, message_text)
        flash(request, message_text, "success")
        return redirect("/send-settings#groups")

    @app.post("/accounts/{unique_id}/send-strategy")
    async def save_account_send_strategy(request: Request, unique_id: str):
        """保存这个账号的续火花设置：发送内容、间隔、顺序、发送时段。"""
        maybe_redirect = require_user(request)
        if maybe_redirect:
            return maybe_redirect
        _, account, access_error = account_for_request(request, unique_id)
        if access_error:
            return JSONResponse(
                {"error": "Forbidden" if access_error.status_code == 403 else "Account not found."},
                status_code=access_error.status_code,
            )
        form = await request.form()
        if not validate_csrf(request, str(form.get("csrf_token", ""))):
            return Response("Invalid CSRF token", status_code=403)

        key = gp_state.account_key(account)
        if not key:
            if wants_json(request):
                return json_saved(request, "这个账号还没有稳定的标识，无法保存", "error")
            flash(request, "这个账号还没有稳定的标识，无法保存", "error")
            return redirect(f"/send-settings#account-{unique_id}")

        # 和群聊保活同一套解析：只按换行拆，表情写成 [续火花] 原样保留。
        raw_variants = str(form.get("messageVariants") or "").replace("\r", "\n")
        variants = [line.strip()[:200] for line in raw_variants.split("\n") if line.strip()]

        def as_int(name, default, low, high):
            try:
                value = int(str(form.get(name) or default).strip())
            except (TypeError, ValueError):
                value = default
            return max(low, min(high, value))

        low = as_int("messageIntervalSecondsMin", 25, 0, 600)
        high = as_int("messageIntervalSecondsMax", max(90, low), 0, 600)
        if high < low:
            high = low
        raw_window = str(form.get("window") or "").strip()
        send_at_value = _normalize_hhmm(form.get("sendAt"))
        # 新界面用「发送时间」代替「时段」：没提交 window 时由 sendAt 推导出
        # 「几点到当天结束」，否则会被写成空串 = 不限时段，等于把限制弄丢了。
        if raw_window:
            window = account_cfg.normalize_window(raw_window)
        elif send_at_value:
            window = f"{send_at_value}-23:59"
        else:
            window = ""
        if raw_window and not window:
            message = "发送时段格式不对，请写成 10-18 或 10:00-18:00（整点）"
            if wants_json(request):
                return json_saved(request, message, "error")
            flash(request, message, "error")
            return redirect(f"/send-settings#account-{unique_id}")

        def mutate(config):
            stored = dict(config.get("accountSettings") or {})
            entry = dict(stored.get(key) or {})
            entry.update(
                {
                    "messageVariants": variants,
                    "messageIntervalSecondsMin": low,
                    "messageIntervalSecondsMax": high,
                    "shuffleTargets": str(form.get("shuffleTargets", "")).strip() == "on",
                    "window": window,
                    "messageMode": (
                        "all" if str(form.get("messageMode") or "").strip() == "all" else "random"
                    ),
                    "sendAt": _normalize_hhmm(form.get("sendAt")),
                    "retryAfterMinutes": max(
                        0, min(180, int(str(form.get("retryAfterMinutes") or 0).strip() or 0))
                    ),
                }
            )
            stored[key] = entry
            config["accountSettings"] = stored

        update_config(mutate, force_reload=True)
        label = str(account.get("username") or unique_id)
        message = f"{label}：续火花设置已保存（{len(variants)} 条内容，间隔 {low}-{high} 秒）。"
        if wants_json(request):
            return json_saved(request, message)
        flash(request, message, "success")
        return redirect(f"/send-settings#account-{unique_id}")

    @app.post("/accounts/{unique_id}/group-ping")
    async def save_account_group_ping(request: Request, unique_id: str):
        """保存这个账号的群聊保活设置：是否启用、保活哪几个群、内容、周期、时段。"""
        maybe_redirect = require_user(request)
        if maybe_redirect:
            return maybe_redirect
        _, account, access_error = account_for_request(request, unique_id)
        if access_error:
            return JSONResponse(
                {"error": "Forbidden" if access_error.status_code == 403 else "Account not found."},
                status_code=access_error.status_code,
            )
        form = await request.form()
        if not validate_csrf(request, str(form.get("csrf_token", ""))):
            return Response("Invalid CSRF token", status_code=403)

        key = gp_state.account_key(account)
        if not key:
            if wants_json(request):
                return json_saved(request, "这个账号还没有稳定的标识，无法保存", "error")
            flash(request, "这个账号还没有稳定的标识，无法保存", "error")
            return redirect(f"/send-settings#account-{unique_id}")

        # 页面把群保活拆成两张表单（「保活群聊」只改群名单，「发送内容与周期」只改
        # 内容/周期/时段），各自带 groupScope 标出自己负责的字段。没有 groupScope
        # 的旧调用方按整表单处理，保持兼容。
        form_scope = str(form.get("groupScope") or "").strip().lower()
        touches_selection = form_scope in ("", "selection")
        touches_content = form_scope in ("", "content")

        raw_variants = str(form.get("groupMessageVariants") or "").replace("\r", "\n")
        variants = [line.strip()[:200] for line in raw_variants.split("\n") if line.strip()]
        try:
            interval = int(str(form.get("groupIntervalDays") or "7"))
        except ValueError:
            interval = 7
        interval = max(1, min(29, interval))
        raw_group_window = str(form.get("groupWindow") or "").strip()
        group_send_at = _normalize_hhmm(form.get("groupSendAt"))
        if raw_group_window:
            window = account_cfg.normalize_window(raw_group_window)
        elif group_send_at:
            window = f"{group_send_at}-23:59"
        else:
            window = ""
        if touches_content and raw_group_window and not window:
            message = "群保活时段格式不对，请写成 10-18"
            if wants_json(request):
                return json_saved(request, message, "error")
            flash(request, message, "error")
            return redirect(f"/send-settings#account-{unique_id}")

        # 「启用群聊保活」现在由通道标题右边的开关单独提交（/group-ping/toggle）。
        # 这个表单不再带 groupPingEnabled，所以字段不在时必须保持原值，
        # 否则用户只改发送内容也会把群保活悄悄关掉。
        enabled_present = "groupPingEnabled" in form
        enabled = str(form.get("groupPingEnabled", "")).strip() == "on"
        groups = [str(name).strip() for name in form.getlist("groups") if str(name).strip()]
        # 只有页面真的渲染出群列表（带 groupsReady 标记）或确实提交了群名时，
        # 才允许写「群名单」。否则「没读到群」的一次保存会把用户已勾选的群清空。
        groups_ready = "groupsReady" in form or bool(groups)

        def mutate(config):
            stored = dict(config.get("accountSettings") or {})
            entry = dict(stored.get(key) or {})
            section = dict(entry.get("groupPing") or {})
            if touches_content:
                section.update(
                    {
                        "messageVariants": variants,
                        "messageTemplate": variants[0] if variants else GROUP_PING_DEFAULTS["messageTemplate"],
                        "intervalDays": interval,
                        "window": window or "10-18",
                        "sendAt": group_send_at,
                        "messageMode": (
                            "all"
                            if str(form.get("groupMessageMode") or "").strip() == "all"
                            else "random"
                        ),
                        "retryAfterMinutes": max(
                            0,
                            min(180, int(str(form.get("groupRetryAfterMinutes") or 0).strip() or 0)),
                        ),
                    }
                )
            if touches_selection and groups_ready:
                section["groups"] = groups
            if enabled_present:
                section["enabled"] = enabled
            entry["groupPing"] = section
            stored[key] = entry
            config["accountSettings"] = stored
            # 旧位置（groupPing.accounts）里的同名项已经失效，清掉避免两份真相
            legacy = dict(config.get("groupPing") or {})
            legacy_accounts = dict(legacy.get("accounts") or {})
            if key in legacy_accounts:
                legacy_accounts.pop(key, None)
                legacy["accounts"] = legacy_accounts
                config["groupPing"] = legacy

        update_config(mutate, force_reload=True)
        label = str(account.get("username") or unique_id)
        if form_scope == "selection":
            if not groups_ready:
                message = f"{label}：还没有读到群列表，群名单未改动。"
            else:
                scope_text = f"已勾选 {len(groups)} 个群" if groups else "全部群都纳入"
                message = f"{label}：{scope_text}。"
        elif form_scope == "content":
            message = f"{label}：群保活内容已保存（{len(variants)} 条），每 {interval} 天一次。"
        else:
            scope_text = f"{len(groups)} 个指定群" if groups else "全部群"
            state_text = f"群保活已{'启用' if enabled else '关闭'}，" if enabled_present else ""
            message = f"{label}：{state_text}{scope_text}，每 {interval} 天一次。"
        if wants_json(request):
            return json_saved(request, message)
        flash(request, message, "success")
        return redirect(f"/send-settings#account-{unique_id}")

    @app.post("/accounts/{unique_id}/streak-toggle")
    async def toggle_account_streak(request: Request, unique_id: str):
        """通道标题右边的「好友续火花」开关。

        只改 accountSettings[key].streakEnabled，不动内容/间隔/时段；
        账号总开关仍是 /toggle-enabled（usersData.json 的 enabled）。
        """
        maybe_redirect = require_user(request)
        if maybe_redirect:
            return maybe_redirect
        _, account, access_error = account_for_request(request, unique_id)
        if access_error:
            return JSONResponse(
                {"error": "Forbidden" if access_error.status_code == 403 else "Account not found."},
                status_code=access_error.status_code,
            )
        form = await request.form()
        if not validate_csrf(request, str(form.get("csrf_token", ""))):
            return Response("Invalid CSRF token", status_code=403)

        key = gp_state.account_key(account)
        if not key:
            message = "这个账号还没有稳定的标识，无法保存"
            if wants_json(request):
                return json_saved(request, message, "error")
            flash(request, message, "error")
            return redirect(f"/send-settings#account-{unique_id}")

        enabled = str(form.get("enabled", "")).strip().lower() in ("on", "true", "1")

        def mutate(config):
            stored = dict(config.get("accountSettings") or {})
            entry = dict(stored.get(key) or {})
            entry["streakEnabled"] = enabled
            stored[key] = entry
            config["accountSettings"] = stored

        update_config(mutate, force_reload=True)
        label = str(account.get("username") or unique_id)
        message = f"{label}：好友续火花已{'开启' if enabled else '关闭'}。"
        if wants_json(request):
            return json_saved(request, message)
        flash(request, message, "success")
        return redirect(f"/send-settings#account-{unique_id}")

    @app.post("/accounts/{unique_id}/group-ping/toggle")
    async def toggle_account_group_ping(request: Request, unique_id: str):
        """通道标题右边的「群聊保活」开关，只翻 enabled，不碰群名单和内容。"""
        maybe_redirect = require_user(request)
        if maybe_redirect:
            return maybe_redirect
        _, account, access_error = account_for_request(request, unique_id)
        if access_error:
            return JSONResponse(
                {"error": "Forbidden" if access_error.status_code == 403 else "Account not found."},
                status_code=access_error.status_code,
            )
        form = await request.form()
        if not validate_csrf(request, str(form.get("csrf_token", ""))):
            return Response("Invalid CSRF token", status_code=403)

        key = gp_state.account_key(account)
        if not key:
            message = "这个账号还没有稳定的标识，无法保存"
            if wants_json(request):
                return json_saved(request, message, "error")
            flash(request, message, "error")
            return redirect(f"/send-settings#account-{unique_id}")

        enabled = str(form.get("enabled", "")).strip().lower() in ("on", "true", "1")

        def mutate(config):
            stored = dict(config.get("accountSettings") or {})
            entry = dict(stored.get(key) or {})
            section = dict(entry.get("groupPing") or {})
            section["enabled"] = enabled
            entry["groupPing"] = section
            stored[key] = entry
            config["accountSettings"] = stored
            # 旧位置（groupPing.accounts）里的同名项已经失效，清掉避免两份真相
            legacy = dict(config.get("groupPing") or {})
            legacy_accounts = dict(legacy.get("accounts") or {})
            if key in legacy_accounts:
                legacy_accounts.pop(key, None)
                legacy["accounts"] = legacy_accounts
                config["groupPing"] = legacy

        update_config(mutate, force_reload=True)
        label = str(account.get("username") or unique_id)
        message = f"{label}：群聊保活已{'开启' if enabled else '关闭'}。"
        if wants_json(request):
            return json_saved(request, message)
        flash(request, message, "success")
        return redirect(f"/send-settings#account-{unique_id}")

    @app.post("/accounts/{unique_id}/group-ping/test")
    async def test_account_group_ping(request: Request, unique_id: str):
        """只给这一个账号真实跑一次群聊保活（忽略周期，也忽略通道开关）。"""
        maybe_redirect = require_user(request)
        if maybe_redirect:
            return maybe_redirect
        _, account, access_error = account_for_request(request, unique_id)
        if access_error:
            return JSONResponse(
                {"error": "Forbidden" if access_error.status_code == 403 else "Account not found."},
                status_code=access_error.status_code,
            )
        form = await request.form()
        if not validate_csrf(request, str(form.get("csrf_token", ""))):
            return Response("Invalid CSRF token", status_code=403)

        key = gp_state.account_key(account)
        if not key:
            flash(request, "这个账号还没有稳定标识，无法单独测试群保活。", "error")
            return redirect(f"/send-settings#account-{unique_id}")

        base = Path(__file__).resolve().parents[2]
        script = base / "bin" / "group_ping.py"
        if not script.is_file():
            flash(request, "群保活脚本缺失（bin/group_ping.py）", "error")
            return redirect(f"/send-settings#account-{unique_id}")

        env = dict(os.environ)
        env["PLAYWRIGHT_BROWSERS_PATH"] = str(base / "ms-playwright")
        env["PYTHONUNBUFFERED"] = "1"
        # 后台启动：要开浏览器、逐个群发送，可能持续数分钟，同步等会把请求挂住。
        err_path = base / "logs" / "group-ping.err.log"
        try:
            err_handle = open(err_path, "ab")
        except OSError:
            err_handle = subprocess.DEVNULL
        try:
            subprocess.Popen(
                [sys.executable, str(script), "--force", "--account", str(key), "--lock-wait", "60"],
                cwd=str(base / "app"),
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=err_handle,
                start_new_session=True,
            )
        except OSError as exc:
            flash(request, f"群聊保活测试启动失败：{exc}", "error")
            return redirect(f"/send-settings#account-{unique_id}")
        finally:
            if hasattr(err_handle, "close"):
                err_handle.close()

        label = str(account.get("username") or unique_id)
        flash(request, f"已启动「{label}」的群聊保活测试发送（忽略周期）。", "info")
        return redirect("/progress")

    @app.post("/ops/group-ping/scan")
    async def scan_group_ping(request: Request):
        """扫描全部启用账号的群列表（只读）。"""
        maybe_redirect = require_admin(request)
        if maybe_redirect:
            return maybe_redirect
        form = await request.form()
        if not validate_csrf(request, str(form.get("csrf_token", ""))):
            return Response("Invalid CSRF token", status_code=403)
        return await _run_group_scan(request)

    @app.post("/ops/group-ping/accounts/{unique_id}/scan")
    async def scan_group_ping_account(request: Request, unique_id: str):
        """只扫描这一个账号的群列表，别的账号不动。"""
        maybe_redirect = require_admin(request)
        if maybe_redirect:
            return maybe_redirect
        _, account, access_error = account_for_request(request, unique_id)
        if access_error:
            return JSONResponse(
                {"error": "Forbidden" if access_error.status_code == 403 else "Account not found."},
                status_code=access_error.status_code,
            )
        form = await request.form()
        if not validate_csrf(request, str(form.get("csrf_token", ""))):
            return Response("Invalid CSRF token", status_code=403)
        key = gp_state.account_key(account)
        return await _run_group_scan(
            request,
            [key] if key else [],
            label=str(account.get("username") or unique_id),
        )

    @app.post("/accounts/{unique_id}/friends/test")
    async def test_account_friend_send(request: Request, unique_id: str):
        """只给这一个账号发一次（真实发送，忽略今天已发记录）。"""
        maybe_redirect = require_user(request)
        if maybe_redirect:
            return maybe_redirect
        _, account, access_error = account_for_request(request, unique_id)
        if access_error:
            return JSONResponse(
                {"error": "Forbidden" if access_error.status_code == 403 else "Account not found."},
                status_code=access_error.status_code,
            )
        form = await request.form()
        if not validate_csrf(request, str(form.get("csrf_token", ""))):
            return Response("Invalid CSRF token", status_code=403)

        ref = str(account.get("account_ref") or "").strip()
        if not ref:
            flash(request, "这个账号还没有稳定标识，无法单独测试。", "error")
            return redirect(f"/send-settings#account-{unique_id}")
        pid = run_task_now(force_all=False, account_refs=[ref], force_resend=True)
        label = str(account.get("username") or unique_id)
        if pid == TASK_ALREADY_RUNNING:
            flash(request, "已有发送任务正在运行，测试发送没有启动。", "warning")
        elif pid == -1:
            flash(request, f"{label} 的测试发送启动失败，请查看运行日志。", "error")
        else:
            flash(request, f"已启动 {label} 的测试发送（pid {pid}），会真实发送给它的全部目标。", "success")
        return redirect("/progress")

    @app.post("/ops/friends/test")
    async def test_friend_send(request: Request):
        """好友续火花：立即执行一次（真实发送，忽略今天已发记录）。"""
        maybe_redirect = require_user(request)
        if maybe_redirect:
            return maybe_redirect
        form = await request.form()
        if not validate_csrf(request, str(form.get("csrf_token", ""))):
            return Response("Invalid CSRF token", status_code=403)

        refs = principal_account_refs(request)
        pid = run_task_now(force_all=refs is None, account_refs=refs, force_resend=True)
        if pid == TASK_ALREADY_RUNNING:
            flash(request, "已有发送任务正在运行，测试发送没有启动。", "warning")
        elif pid == -1:
            flash(request, "测试发送启动失败，请查看运行日志。", "error")
        else:
            flash(request, f"已启动一次好友续火花测试发送（pid {pid}），会真实发送给全部目标。执行详情见下方进度。", "success")
        return redirect("/progress")

    @app.post("/ops/group-ping/test")
    async def test_group_ping(request: Request):
        """群聊保活：立即执行一次（忽略间隔，真实发送）。"""
        maybe_redirect = require_admin(request)
        if maybe_redirect:
            return maybe_redirect
        form = await request.form()
        if not validate_csrf(request, str(form.get("csrf_token", ""))):
            return Response("Invalid CSRF token", status_code=403)

        script = Path(__file__).resolve().parents[2] / "bin" / "group_ping.py"
        if not script.is_file():
            flash(request, "群保活脚本缺失（bin/group_ping.py）", "error")
            return redirect("/send-settings#groups")

        env = dict(os.environ)
        env["PLAYWRIGHT_BROWSERS_PATH"] = str(Path(__file__).resolve().parents[2] / "ms-playwright")
        env["PYTHONUNBUFFERED"] = "1"
        # 后台启动：群保活要开浏览器、逐个群发送，可能持续数分钟。
        # 同步等待会把 HTTP 请求挂住，面板上也没有实时过程可看。
        err_path = Path(__file__).resolve().parents[2] / "logs" / "group-ping.err.log"
        try:
            err_handle = open(err_path, "ab")
        except OSError:
            err_handle = subprocess.DEVNULL
        try:
            subprocess.Popen(
                [sys.executable, str(script), "--force", "--lock-wait", "60"],
                cwd=str(Path(__file__).resolve().parents[1]),
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=err_handle,
                start_new_session=True,
            )
        except OSError as exc:
            flash(request, f"群聊保活测试启动失败：{exc}", "error")
            return redirect("/send-settings#groups")
        finally:
            if hasattr(err_handle, "close"):
                err_handle.close()

        flash(request, "已启动群聊保活测试发送（忽略发送间隔）。执行详情见下方。", "info")
        return redirect("/progress")

    @app.post("/ops/auto-reply")
    async def save_auto_reply(request: Request):
        maybe_redirect = require_admin(request)
        if maybe_redirect:
            return maybe_redirect
        form = await request.form()
        if not validate_csrf(request, str(form.get("csrf_token", ""))):
            return Response("Invalid CSRF token", status_code=403)

        def as_int(key, default, low, high):
            try:
                value = int(str(form.get(key) or default).strip())
            except (TypeError, ValueError):
                value = default
            return max(low, min(high, value))

        scope = str(form.get("scope") or "friends").strip()
        if scope not in {"friends", "groups", "both"}:
            scope = "friends"
        # 回复范围按「全部好友私信/全部群聊」管理，不再维护逐会话名单
        targets = []
        keywords = [line.strip() for line in str(form.get("ignoreKeywords") or "").splitlines() if line.strip()]
        new_key = str(form.get("apiKey") or "").strip()

        def mutate(config):
            current = dict(config.get("autoReply") or {})
            updated = {**current}
            # 只更新表单里真正出现的字段，避免精简后的全局表单把没显示的字段清空
            if "enabled" in form:
                updated["enabled"] = str(form.get("enabled") or "").strip() == "on"
            if "scope" in form:
                updated["scope"] = scope
            if "targets" in form:
                updated["targets"] = targets
            if "replyOnlyWhenMentioned" in form:
                updated["replyOnlyWhenMentioned"] = (
                    str(form.get("replyOnlyWhenMentioned") or "").strip() == "on"
                )
            if "groupReplyPolicy" in form:
                gp = str(form.get("groupReplyPolicy") or "smart").strip()
                updated["groupReplyPolicy"] = gp if gp in {"smart", "all"} else "smart"
            if "systemPrompt" in form:
                updated["systemPrompt"] = str(form.get("systemPrompt") or "").strip()
            if "maxChars" in form:
                updated["maxChars"] = as_int("maxChars", int(current.get("maxChars") or 60), 10, 200)
            if "signature" in form:
                updated["signature"] = str(form.get("signature") or "").strip()[:200]
            if "maxTokens" in form:
                updated["maxTokens"] = as_int("maxTokens", int(current.get("maxTokens") or 400), 100, 2000)
            if "historyMessages" in form:
                updated["historyMessages"] = as_int(
                    "historyMessages", int(current.get("historyMessages") or 50), 2, 100
                )
            if "pollSeconds" in form:
                updated["pollSeconds"] = as_int("pollSeconds", int(current.get("pollSeconds") or 5), 2, 60)
            if "baseUrl" in form:
                updated["baseUrl"] = str(form.get("baseUrl") or "").strip()
            if "model" in form:
                updated["model"] = str(form.get("model") or "").strip()
            if "apiKey" in form:
                # 留空表示保持原 Key，避免面板回显明文
                updated["apiKey"] = new_key or str(current.get("apiKey") or "")
            if "ignoreKeywords" in form:
                updated["ignoreKeywords"] = keywords
            config["autoReply"] = updated

        update_config(mutate, force_reload=True)
        saved = auto_reply_settings()
        if request.headers.get("x-requested-with") == "XMLHttpRequest":
            request.session.pop("flash", None)
            scope_label = {"friends": "全部好友", "groups": "全部群聊", "both": "好友与群聊"}[saved["scope"]]
            return JSONResponse(
                {
                    "message": f"已保存 · {scope_label} · {saved['model']}",
                    "level": "success",
                    "enabled": saved["enabled"],
                },
                headers={"Cache-Control": "no-store"},
            )
        flash(
            request,
            f"自动回复已{'启用' if saved['enabled'] else '关闭'}：范围 "
            f"{ {'friends': '全部好友私信', 'groups': '全部群聊', 'both': '好友与群聊'}[saved['scope']] }，"
            f"模型 {saved['model']}，每 {saved['pollSeconds']} 秒扫描，上下文 {saved['historyMessages']} 条。",
            "success",
        )
        return redirect("/auto-reply#switch")

    @app.post("/ops/auto-reply/conversations")
    async def save_auto_reply_conversations(request: Request):
        """保存「按会话定制」：群聊/私信的默认提示词 + 每个群/每个人的专属提示词。

        与 /ops/auto-reply 分开存：那边是扁平表单（每次整体重写 autoReply），
        这边是「会话名 → 提示词」的动态映射，单独一个接口才不会互相覆盖。
        """
        maybe_redirect = require_admin(request)
        if maybe_redirect:
            return maybe_redirect
        form = await request.form()
        if not validate_csrf(request, str(form.get("csrf_token", ""))):
            return Response("Invalid CSRF token", status_code=403)

        def _text(key):
            # 字段存在就用它（允许清空），不存在才保持原值
            if key in form:
                return str(form.get(key) or "").strip()
            return None

        def _prompt_map(raw):
            out = {}
            try:
                data = json.loads(str(raw or "{}"))
            except (ValueError, TypeError):
                return {}
            if not isinstance(data, dict):
                return {}
            for key, value in data.items():
                name = str(key or "").strip()
                if not name:
                    continue
                if isinstance(value, dict):
                    text = str(value.get("systemPrompt") or "").strip()
                else:
                    text = str(value or "").strip()
                if text:
                    out[name] = {"systemPrompt": text}
            return out

        friend_prompts = _prompt_map(form.get("friendPrompts"))
        group_prompts = _prompt_map(form.get("groupPrompts"))
        group_default = _text("groupSystemPrompt")
        friend_default = _text("friendSystemPrompt")

        def mutate(config):
            current = dict(config.get("autoReply") or {})
            updated = {**current}
            if group_default is not None:
                updated["groupSystemPrompt"] = group_default
            if friend_default is not None:
                updated["friendSystemPrompt"] = friend_default
            updated["friendPrompts"] = friend_prompts
            updated["groupPrompts"] = group_prompts
            config["autoReply"] = updated

        update_config(mutate, force_reload=True)

        if request.headers.get("x-requested-with") == "XMLHttpRequest":
            return JSONResponse(
                {
                    "message": f"已保存 · 群 {len(group_prompts)} 个 / 私信 {len(friend_prompts)} 个专属提示词",
                    "level": "success",
                },
                headers={"Cache-Control": "no-store"},
            )
        flash(request, "已保存按会话定制的提示词", "success")
        return redirect("/auto-reply#per-conversation")

    @app.post("/ops/auto-reply/account")
    async def save_auto_reply_account(request: Request):
        """保存某个抖音账号的自动回复默认设置：模型、提示词、语境、安全关键词。

        只写 ``autoReply.accounts[key]``，不碰续火花，也不动会话级别的那份配置。
        """
        maybe_redirect = require_user(request)
        if maybe_redirect:
            return maybe_redirect
        form = await request.form()
        if not validate_csrf(request, str(form.get("csrf_token", ""))):
            return Response("Invalid CSRF token", status_code=403)

        account_ref = str(form.get("account") or "").strip()
        row = next(
            (
                item
                for item in (get_userData(force_reload=True) or [])
                if account_ref
                and account_ref
                in {
                    str(item.get("unique_id") or ""),
                    str(item.get("account_ref") or ""),
                    str(item.get("username") or ""),
                }
            ),
            None,
        )
        key = auto_reply_account_key(row) if row else ""
        if not key:
            message = "找不到这个账号，无法保存"
            if wants_json(request):
                return json_saved(request, message, "error")
            flash(request, message, "error")
            return redirect("/auto-reply")

        model = str(form.get("model") or "").strip()
        prompt = str(form.get("systemPrompt") or "").strip()
        keywords = [
            line.strip()
            for line in str(form.get("ignoreKeywords") or "").splitlines()
            if line.strip()
        ]
        policy = str(form.get("groupReplyPolicy") or "").strip()
        if policy not in {"smart", "all"}:
            policy = ""

        def mutate(config):
            current = dict(config.get("autoReply") or {})
            buckets = dict(current.get("accounts") or {})
            bucket = dict(buckets.get(key) or {})
            bucket.update(
                {
                    "model": model,
                    "systemPrompt": prompt,
                    "ignoreKeywords": keywords,
                    "groupReplyPolicy": policy,
                }
            )
            buckets[key] = bucket
            current["accounts"] = buckets
            config["autoReply"] = current

        update_config(mutate, force_reload=True)
        label = str((row or {}).get("username") or account_ref)
        message = f"{label}：自动回复设置已保存。"
        if wants_json(request):
            return json_saved(request, message)
        flash(request, message, "success")
        return redirect(f"/auto-reply#account-{(row or {}).get('unique_id') or ''}")

    @app.post("/ops/auto-reply/conversation")
    async def save_auto_reply_conversation(request: Request):
        """保存单个会话（群/好友）的专属配置：开关、模型、提示词、安全关键词、语境判断。

        action=reset 时删除该会话的专属配置、恢复沿用全局默认。
        """
        maybe_redirect = require_admin(request)
        if maybe_redirect:
            return maybe_redirect
        form = await request.form()
        if not validate_csrf(request, str(form.get("csrf_token", ""))):
            return Response("Invalid CSRF token", status_code=403)

        name = str(form.get("name") or "").strip()
        if not name:
            return JSONResponse({"message": "会话名不能为空", "level": "error"}, status_code=400)
        is_group = str(form.get("isGroup") or "") in {"1", "true", "on"}
        action = str(form.get("action") or "save").strip()
        enabled = str(form.get("enabled") or "").strip() == "on"
        model = str(form.get("model") or "").strip()
        prompt = str(form.get("systemPrompt") or "").strip()
        keywords = [
            line.strip()
            for line in str(form.get("ignoreKeywords") or "").splitlines()
            if line.strip()
        ]
        policy = str(form.get("groupReplyPolicy") or "").strip()
        if policy not in {"smart", "all"}:
            policy = ""

        account_ref = str(form.get("account") or "").strip()

        def _target_key():
            if not account_ref:
                return ""
            for row in get_userData(force_reload=False) or []:
                if account_ref in {
                    str(row.get("unique_id") or ""),
                    str(row.get("account_ref") or ""),
                    str(row.get("username") or ""),
                }:
                    return auto_reply_account_key(row)
            return ""

        def mutate(config):
            current = dict(config.get("autoReply") or {})
            target_key = _target_key()
            if target_key:
                buckets = dict(current.get("accounts") or {})
                bucket = dict(buckets.get(target_key) or {})
                configs = dict(bucket.get("conversationConfigs") or {})
            else:
                buckets = None
                bucket = None
                configs = dict(current.get("conversationConfigs") or {})
            if action == "reset":
                configs.pop(name, None)
            elif action == "toggle":
                # 会话列表行上直接开关：只翻 enabled，其它字段原样保留，
                # 否则列表里一点就把模型/提示词/关键词清空了。
                entry = dict(configs.get(name) or {})
                entry["enabled"] = enabled
                configs[name] = entry
            else:
                # 表单里不再带 enabled（开关有自己的 action=toggle），
                # 所以保存内容时绝不能把开关状态覆盖掉。
                entry = dict(configs.get(name) or {})
                entry.update(
                    {
                        "model": model,
                        "systemPrompt": prompt,
                        "ignoreKeywords": keywords,
                        "groupReplyPolicy": policy if is_group else "",
                    }
                )
                if "enabled" in form:
                    entry["enabled"] = enabled
                configs[name] = entry
            if target_key:
                bucket["conversationConfigs"] = configs
                buckets[target_key] = bucket
                current["accounts"] = buckets
            else:
                current["conversationConfigs"] = configs
            config["autoReply"] = current

        update_config(mutate, force_reload=True)
        if action == "toggle" and not enabled:
            _purge_auto_reply_queue(names=[name])
        if action == "reset":
            message = f"已恢复「{name}」为沿用全局默认"
        elif action == "toggle":
            message = f"「{name}」已{'启用' if enabled else '关闭'}自动回复"
        else:
            message = f"已保存「{name}」的专属配置"
        if request.headers.get("x-requested-with") == "XMLHttpRequest":
            return JSONResponse(
                {"message": message, "level": "success"},
                headers={"Cache-Control": "no-store"},
            )
        flash(request, message, "success")
        return redirect("/auto-reply#conversations")

    @app.post("/ops/auto-reply/account/toggle")
    async def toggle_auto_reply_account(request: Request):
        """某个抖音账号的自动回复总开关（不影响续火花，也不动它的会话配置）。"""
        maybe_redirect = require_user(request)
        if maybe_redirect:
            return maybe_redirect
        form = await request.form()
        if not validate_csrf(request, str(form.get("csrf_token", ""))):
            return Response("Invalid CSRF token", status_code=403)

        account_ref = str(form.get("account") or "").strip()
        enabled = str(form.get("enabled") or "").strip().lower() in ("on", "1", "true")
        row = next(
            (
                item
                for item in (get_userData(force_reload=True) or [])
                if account_ref
                and account_ref
                in {
                    str(item.get("unique_id") or ""),
                    str(item.get("account_ref") or ""),
                    str(item.get("username") or ""),
                }
            ),
            None,
        )
        key = auto_reply_account_key(row) if row else ""
        if not key:
            message = "找不到这个账号，无法保存"
            if wants_json(request):
                return json_saved(request, message, "error")
            flash(request, message, "error")
            return redirect("/auto-reply")

        def mutate(config):
            current = dict(config.get("autoReply") or {})
            buckets = dict(current.get("accounts") or {})
            bucket = dict(buckets.get(key) or {})
            bucket["enabled"] = enabled
            buckets[key] = bucket
            current["accounts"] = buckets
            config["autoReply"] = current

        update_config(mutate, force_reload=True)
        # 没有全局开关了：任何一个账号打开自动回复，就确保守护进程在跑。
        if enabled:
            try:
                # 用户主动打开这个账号的开关 = 明确的启动意图，先清掉上次「停止监听」
                # 留下的标记，否则守护进程一起来就自杀（表现为「点了没反应」）。
                try:
                    auto_reply_daemon_paths()["stop"].unlink()
                except OSError:
                    pass
                if not auto_reply_daemon_state().get("alive"):
                    start_auto_reply_daemon()
            except Exception:  # noqa: BLE001 - 起不来不影响配置已保存
                logger.warning("auto-reply daemon start failed", exc_info=True)
        if not enabled:
            _purge_auto_reply_queue(account=key)
        label = str((row or {}).get("username") or account_ref)
        message = f"{label}：自动回复已{'开启' if enabled else '关闭'}。"
        if wants_json(request):
            return json_saved(request, message)
        flash(request, message, "success")
        return redirect("/auto-reply")

    @app.post("/ops/auto-reply/conversation/test")
    async def test_auto_reply_conversation(request: Request):
        """只对这一个会话真实跑一轮智能回复（忽略间隔与静默时段）。"""
        maybe_redirect = require_user(request)
        if maybe_redirect:
            return maybe_redirect
        form = await request.form()
        if not validate_csrf(request, str(form.get("csrf_token", ""))):
            return Response("Invalid CSRF token", status_code=403)

        name = str(form.get("name") or "").strip()
        account_ref = str(form.get("account") or "").strip()
        if not name:
            flash(request, "没有选中会话，无法测试。", "error")
            return redirect("/auto-reply#conversations")

        if task_run_lock_status().get("running"):
            flash(request, "有发送任务正在运行，测试已取消，等这一轮结束再试。", "warning")
            return redirect("/auto-reply#conversations")

        base = Path(__file__).resolve().parents[2]
        script = base / "bin" / "auto_reply.py"
        if not script.is_file():
            flash(request, "找不到 bin/auto_reply.py，无法测试。", "error")
            return redirect("/auto-reply#conversations")

        env = dict(os.environ)
        env["PLAYWRIGHT_BROWSERS_PATH"] = str(base / "ms-playwright")
        env["PYTHONUNBUFFERED"] = "1"
        try:
            err_handle = open(base / "logs" / "auto-reply.err.log", "ab")
        except OSError:
            err_handle = subprocess.DEVNULL
        try:
            subprocess.Popen(
                [
                    sys.executable,
                    str(script),
                    "--only",
                    name,
                    "--force",
                    "--lock-wait",
                    "60",
                    *(["--account", account_ref] if account_ref else []),
                ],
                cwd=str(base / "app"),
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=err_handle,
                start_new_session=True,
            )
        except OSError as exc:
            flash(request, f"测试启动失败：{exc}", "error")
            return redirect("/auto-reply#conversations")
        finally:
            if hasattr(err_handle, "close"):
                err_handle.close()

        flash(request, f"已启动「{name}」的单会话测试（真实发送）。", "info")
        return redirect("/auto-reply#conversations")

    @app.post("/ops/auto-reply/models")
    async def auto_reply_models(request: Request):
        """列出这个 Key 真正能用的模型（GET {baseUrl}/models），顺便验证接口是否通。"""
        maybe_redirect = require_user(request)
        if maybe_redirect:
            return JSONResponse({"ok": False, "error": "未登录"}, status_code=401)
        form = await request.form()
        if not validate_csrf(request, str(form.get("csrf_token", ""))):
            return JSONResponse({"ok": False, "error": "CSRF"}, status_code=403)

        settings = auto_reply_settings()
        key = str(form.get("apiKey") or "").strip() or str(settings.get("apiKey") or "").strip()
        base = str(form.get("baseUrl") or "").strip() or str(settings.get("baseUrl") or "").strip()
        if not key:
            return JSONResponse({"ok": False, "error": "还没有 API Key"})
        if not base:
            return JSONResponse({"ok": False, "error": "还没有接口地址"})
        url = base.rstrip("/") + "/models"
        try:
            async with httpx.AsyncClient(timeout=15, follow_redirects=True) as client:
                resp = await client.get(url, headers={"Authorization": f"Bearer {key}"})
            if resp.status_code != 200:
                return JSONResponse({"ok": False, "error": f"接口返回 {resp.status_code}"})
            payload = resp.json()
            rows = payload.get("data") if isinstance(payload, dict) else None
            models = sorted(
                {str(item.get("id")).strip() for item in (rows or []) if isinstance(item, dict) and item.get("id")}
            )
            return JSONResponse({"ok": True, "models": models, "count": len(models)})
        except Exception as exc:  # noqa: BLE001
            return JSONResponse({"ok": False, "error": str(exc)[:160]})

    @app.post("/ops/auto-reply/test")
    async def test_auto_reply_model(request: Request):
        maybe_redirect = require_admin(request)
        if maybe_redirect:
            return maybe_redirect
        form = await request.form()
        if not validate_csrf(request, str(form.get("csrf_token", ""))):
            return Response("Invalid CSRF token", status_code=403)

        settings = auto_reply_settings()
        key = str(settings.get("apiKey") or "").strip()
        if not key:
            flash(request, "还没配置 API Key，先保存一次再测试。", "error")
            return redirect("/auto-reply#model")
        model = str(settings.get("model") or "")
        payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": "你是抖音私信回复助手。只输出一句中文口语回复。"},
                {"role": "user", "content": "对方说：在吗？"},
            ],
            "temperature": 0.7,
            "max_tokens": int(settings.get("maxTokens") or 400),
        }
        if model.lower().startswith("sensenova"):
            payload["enable_thinking"] = False
        try:
            async with httpx.AsyncClient(timeout=40) as client:
                response = await client.post(
                    str(settings.get("baseUrl") or "").rstrip("/") + "/chat/completions",
                    headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                    json=payload,
                )
            if response.status_code == 429:
                raise RuntimeError("限流（429），稍后再试")
            if response.status_code >= 400:
                raise RuntimeError(f"HTTP {response.status_code}: {response.text[:120]}")
            data = response.json()
            content = str(data["choices"][0]["message"].get("content") or "").strip()
            if not content:
                raise RuntimeError("模型只返回了推理过程，没有正文；建议把模型换成 deepseek-v4-flash")
            flash(request, f"模型可用：{settings.get('model')} → 「{content[:60]}」", "success")
        except Exception as exc:  # noqa: BLE001 - 只用于提示
            flash(request, f"模型连接失败：{exc}", "error")
        return redirect("/auto-reply#model")

    @app.post("/ops/auto-reply/check")
    async def check_auto_reply(request: Request):
        maybe_redirect = require_admin(request)
        if maybe_redirect:
            return maybe_redirect
        form = await request.form()
        if not validate_csrf(request, str(form.get("csrf_token", ""))):
            return Response("Invalid CSRF token", status_code=403)

        script = auto_reply_script()
        if not script.is_file():
            flash(request, "自动回复脚本缺失（bin/auto_reply.py）", "error")
            return redirect("/auto-reply")

        env = dict(os.environ)
        env["PLAYWRIGHT_BROWSERS_PATH"] = str(Path(__file__).resolve().parents[2] / "ms-playwright")
        try:
            proc = await asyncio.to_thread(
                subprocess.run,
                [sys.executable, str(script), "--list", "--lock-wait", "20"],
                cwd=str(Path(__file__).resolve().parents[1]),
                env=env,
                capture_output=True,
                text=True,
                timeout=180,
            )
        except subprocess.TimeoutExpired:
            flash(request, "检查未读超时（180 秒），可能正在跑发送任务", "error")
            return redirect("/auto-reply")
        except Exception as exc:  # noqa: BLE001
            flash(request, f"检查未读失败：{exc}", "error")
            return redirect("/auto-reply")

        lines = [line for line in (proc.stdout or "").splitlines() if "未读" in line]
        if proc.returncode != 0:
            detail = (proc.stderr or "").strip().splitlines()[-1:] or ["未知错误"]
            flash(request, f"检查未读失败：{detail[0]}", "error")
        elif lines:
            flash(request, "当前未读：" + "；".join(line.strip()[-60:] for line in lines[-6:]), "info")
        else:
            flash(request, "当前没有未读会话。", "success")
        return redirect("/auto-reply")

    @app.post("/ops/auto-reply/daemon/start")
    async def start_auto_reply_listener(request: Request):
        maybe_redirect = require_admin(request)
        if maybe_redirect:
            return maybe_redirect
        form = await request.form()
        if not validate_csrf(request, str(form.get("csrf_token", ""))):
            return Response("Invalid CSRF token", status_code=403)
        # 显式「启动监听」= 用户明确要恢复：清掉持久停止标记并打开总开关
        try:
            auto_reply_daemon_paths()["stop"].unlink()
        except OSError:
            pass
        def _enable(config):
            config.setdefault("autoReply", {})["enabled"] = True
            return config
        try:
            update_config(_enable, force_reload=True)
        except Exception:
            logger.warning("start listener: 无法持久化 enabled=True", exc_info=True)
        ok, message = start_auto_reply_daemon()
        flash(request, message, "success" if ok else "error")
        return redirect("/auto-reply#listener")

    @app.post("/ops/auto-reply/daemon/stop")
    async def stop_auto_reply_listener(request: Request):
        maybe_redirect = require_admin(request)
        if maybe_redirect:
            return maybe_redirect
        form = await request.form()
        if not validate_csrf(request, str(form.get("csrf_token", ""))):
            return Response("Invalid CSRF token", status_code=403)
        ok, message = stop_auto_reply_daemon()
        # 关键：把 autoReply.enabled 持久写成 False。daemon 每轮实时读配置，
        # 正在运行的旧进程下一轮就会自行退出；scheduler / lifespan 也都会因
        # enabled=False 而不再拉起。这样「停止监听」对所有代码版本都生效，
        # 不依赖先重启 Web 服务。
        def _disable(config):
            config.setdefault("autoReply", {})["enabled"] = False
            return config
        try:
            update_config(_disable, force_reload=True)
        except Exception:
            logger.warning("stop listener: 无法持久化 enabled=False", exc_info=True)
        flash(request, message, "success" if ok else "error")
        return redirect("/auto-reply#listener")

    @app.post("/ops/auto-reply/run-now")
    async def auto_reply_run_now(request: Request):
        maybe_redirect = require_admin(request)
        if maybe_redirect:
            return maybe_redirect
        form = await request.form()
        if not validate_csrf(request, str(form.get("csrf_token", ""))):
            return Response("Invalid CSRF token", status_code=403)

        paths = auto_reply_daemon_paths()
        state = auto_reply_daemon_state()
        if not state.get("alive"):
            # 「立即执行一轮」是显式操作，清掉持久停止标记并打开总开关再启动
            try:
                paths["stop"].unlink()
            except OSError:
                pass
            def _enable(config):
                config.setdefault("autoReply", {})["enabled"] = True
                return config
            try:
                update_config(_enable, force_reload=True)
            except Exception:
                logger.warning("run-now: 无法持久化 enabled=True", exc_info=True)
            ok, message = start_auto_reply_daemon()
            if not ok:
                flash(request, message, "error")
                return redirect("/auto-reply#listener")
            await asyncio.sleep(1.5)
        token = uuid.uuid4().hex
        paths["request"].parent.mkdir(parents=True, exist_ok=True)
        paths["request"].write_text(
            json.dumps({"action": "run", "token": token, "at": datetime.now(timezone.utc).isoformat()}, ensure_ascii=False),
            encoding="utf-8",
        )
        flash(request, "已开始立即执行：正在扫描全部会话，未回复的旧消息也会补回。执行详情见「执行进度」。", "info")
        return redirect("/progress")

    @app.post("/ops/schedule/preview")
    async def preview_schedule(request: Request):
        maybe_redirect = require_admin(request)
        if maybe_redirect:
            return JSONResponse({"ok": False, "error": "Forbidden"}, status_code=403)

        form = await request.form()
        if not validate_csrf(request, str(form.get("csrf_token", ""))):
            return JSONResponse({"ok": False, "error": "Invalid CSRF token"}, status_code=403)

        time_string = str(form.get("daily_schedule", "")).strip()
        try:
            preview = preview_daily_schedule(time_string)
        except Exception as exc:
            logger.warning("Schedule preview failed", exc_info=True)
            return JSONResponse(
                {"ok": False, "error": f"预览失败：{exc}"},
                status_code=500,
            )
        return JSONResponse(preview)

    @app.get("/ops/logs", response_class=HTMLResponse)
    async def logs_page(request: Request):
        maybe_redirect = require_admin(request)
        if maybe_redirect:
            return maybe_redirect
        return render_template(
            request,
            "logs.html",
            {
                "flash": pop_flash(request),
                "log_tail": read_log_tail(400),
                "log_summary": summarize_log_tail(400),
            },
        )

    @app.get("/ops/logs/download")
    async def logs_download(request: Request):
        maybe_redirect = require_admin(request)
        if maybe_redirect:
            return maybe_redirect
        path = log_file_path()
        if not path.is_file():
            return PlainTextResponse(
                "日志文件不存在或尚未产生（定时触发写入任务日志后会生成）。",
                status_code=404,
            )
        return FileResponse(
            str(path),
            media_type="text/plain; charset=utf-8",
            filename=path.name,
            headers={"Cache-Control": "no-store"},
        )

    login_transition_lock = asyncio.Lock()

    def _workspace_payload(request):
        current = principal(request)
        state = get_workspace_state()
        mine = workspace_status(
            username=current.get("username", "") if current else "",
            session_id=current.get("session_id", "") if current else "",
        )
        active = state.get("active") or {}
        is_owner = bool(current and owns_login_lock(
            active,
            username=current.get("username", ""),
            session_id=current.get("session_id", ""),
        ))
        return {
            "state": mine.get("state", "closed"),
            "position": mine.get("position", 0),
            "ticket": mine.get("ticket", ""),
            "remaining_seconds": mine.get("remaining_seconds", 0),
            "queue_length": len(state.get("queue") or []),
            "active": is_owner,
            "active_username": active.get("username", "") if current and current.get("role") == "admin" else (current.get("username", "") if is_owner and current else ""),
        }

    async def _reset_and_promote(*, force=False, clear_queue=False):
        """Reset the shared browser profile, then activate the next queue item."""
        async with login_transition_lock:
            if force:
                transition = begin_login_force_reset(clear_queue=clear_queue)
            else:
                transition = begin_login_expiration()
            state_after = get_workspace_state()
            needs_reset = bool(transition or state_after.get("phase") == "resetting")
            if not needs_reset:
                return True, None
            try:
                try:
                    await asyncio.to_thread(call_login_desktop, "/close", method="POST", payload={}, timeout=60)
                except RuntimeError:
                    # Older login-desktop images do not have /close; reset is
                    # still safe because it clears the temporary login profile.
                    await asyncio.to_thread(call_login_desktop, "/reset", method="POST", payload={}, timeout=120)
            except RuntimeError as exc:
                logger.error("Failed to reset login workspace: %s", exc)
                return False, None
            promoted = finish_login_transition()
            if promoted:
                try:
                    await asyncio.to_thread(call_login_desktop, "/open-login", method="POST", payload={}, timeout=90)
                except RuntimeError as exc:
                    logger.error("Failed to open login workspace for queued user: %s", exc)
                    return False, promoted
            return True, promoted

    async def _expire_login_workspace():
        return await _reset_and_promote()

    release_tasks = set()

    def _reset_and_promote_later():
        """Release the workspace without making the leaving operator wait.

        Resetting the login browser and opening it for the next queued person
        takes seconds to tens of seconds; the save or close that triggered it
        has already finished and must answer now. The watchdog retries a reset
        that fails here.
        """
        task = asyncio.create_task(_reset_and_promote())
        release_tasks.add(task)

        def finished(done):
            release_tasks.discard(done)
            if not done.cancelled() and done.exception():
                logger.error("Background login workspace release failed", exc_info=done.exception())

        task.add_done_callback(finished)

    async def login_workspace_watchdog():
        """Reap abandoned leases even when no browser request arrives."""
        while True:
            await asyncio.sleep(5)
            try:
                await _expire_login_workspace()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("login workspace watchdog failed")

    def login_lock_owner(request):
        current = principal(request)
        active = get_login_lock()
        if not current or not active:
            return current, active, False
        return current, active, owns_login_lock(
            active,
            username=current["username"],
            session_id=current.get("session_id", ""),
        )

    def login_lock_required(request, *, api=False):
        current, active, allowed = login_lock_owner(request)
        if allowed:
            return None
        if api:
            return JSONResponse({"ok": False, "error": "登录工作区当前未由本会话占用", "workspace": _workspace_payload(request)}, status_code=423)
        return HTMLResponse(
            """<!doctype html><html lang='zh-CN'><meta charset='utf-8'><title>等待登录工作区</title>
            <body style='font-family:sans-serif;padding:32px'><h2>登录工作区尚未分配</h2>
            <p>请返回账号管理，点击对应抖音账号的“重新登录”。如果前面有其他用户，页面会自动排队等待。</p></body></html>""",
            status_code=423,
        )

    @app.get("/login-desktop/proxy")
    async def login_desktop_proxy_root(request: Request):
        maybe_redirect = require_user(request)
        if maybe_redirect:
            return maybe_redirect
        lock_error = login_lock_required(request)
        if lock_error:
            return lock_error
        return RedirectResponse(login_desktop_public_url(request), status_code=307)

    @app.get("/login-desktop/proxy/{asset_path:path}")
    async def login_desktop_proxy_asset(request: Request, asset_path: str):
        maybe_redirect = require_user(request)
        if maybe_redirect:
            return maybe_redirect
        lock_error = login_lock_required(request)
        if lock_error:
            return lock_error
        try:
            status, headers, content = await asyncio.to_thread(
                fetch_login_desktop_asset,
                asset_path,
                request.url.query,
            )
            return Response(content=content, status_code=status, headers=headers)
        except RuntimeError as exc:
            return PlainTextResponse(str(exc), status_code=502)

    @app.websocket("/login-desktop/proxy/websockify")
    async def login_desktop_proxy_websocket(websocket: WebSocket):
        current = current_principal(websocket)
        active = get_login_lock()
        if not current:
            await websocket.close(code=4401)
            return
        if not owns_login_lock(
            active,
            username=current.get("username", ""),
            session_id=current.get("session_id", ""),
        ):
            await websocket.close(code=4423)
            return

        requested_protocols = [
            item.strip()
            for item in websocket.headers.get("sec-websocket-protocol", "").split(",")
            if item.strip()
        ]
        accepted = False
        try:
            async with websockets.connect(
                login_desktop_novnc_ws_url(),
                subprotocols=requested_protocols or None,
                open_timeout=10,
                close_timeout=5,
            ) as upstream:
                await websocket.accept(subprotocol=upstream.subprotocol)
                accepted = True

                async def client_to_upstream():
                    while True:
                        message = await websocket.receive()
                        if message["type"] == "websocket.disconnect":
                            return
                        if message.get("bytes") is not None:
                            await upstream.send(message["bytes"])
                        elif message.get("text") is not None:
                            await upstream.send(message["text"])

                async def upstream_to_client():
                    async for message in upstream:
                        if isinstance(message, bytes):
                            await websocket.send_bytes(message)
                        else:
                            await websocket.send_text(message)

                await _run_websocket_relays(client_to_upstream(), upstream_to_client())
        except (ConnectionClosed, WebSocketDisconnect):
            pass
        except Exception as exc:
            logger.warning("login desktop WebSocket proxy failed: %s", exc)
            if not accepted:
                await websocket.close(code=1011)

    @app.get("/login-desktop/qr")
    async def login_desktop_qr(request: Request):
        maybe_redirect = require_user(request)
        if maybe_redirect:
            return maybe_redirect
        lock_error = login_lock_required(request)
        if lock_error:
            return lock_error
        # The login service holds the request until a QR code shows up (bounded),
        # so the page does not have to poll in a tight loop.
        url = f"{login_desktop_api_url()}/qr?wait={LOGIN_QR_WAIT_SECONDS}"
        try:
            upstream_request = urllib.request.Request(
                url,
                method="GET",
                headers=login_desktop_api_headers(),
            )
            def read_qr_response():
                upstream = urllib.request.urlopen(upstream_request, timeout=20)
                try:
                    raw_headers = getattr(upstream, "headers", {})
                    try:
                        headers = dict(raw_headers)
                    except (TypeError, ValueError):
                        headers = {}
                    return getattr(upstream, "status", 200), headers, upstream.read()
                finally:
                    close = getattr(upstream, "close", None)
                    if close:
                        close()
            upstream_status, upstream_headers, content = await asyncio.to_thread(read_qr_response)
            upstream_content_type = _header_value(upstream_headers, "Content-Type")
            if upstream_status == 202 or "application/json" in upstream_content_type:
                # JSON bodies carry a machine-readable QR state (not-generated,
                # page busy, existing session). Forwarding them as image/png
                # would show the browser a broken image instead of the reason.
                retry_after = _header_value(upstream_headers, "Retry-After") or "2"
                return _qr_state_response(
                    content,
                    state="starting",
                    status_code=upstream_status,
                    retry_after=retry_after,
                )
            if upstream_status in {409, 503}:
                # Upstream already classified the reason; forward it instead of
                # collapsing every failure into "service unavailable".
                return _qr_state_response(content, state="retrying", status_code=upstream_status)
            return Response(content=content, media_type="image/png", headers={"Cache-Control": "no-store, max-age=0"})
        except urllib.error.HTTPError as exc:
            if exc.code in {202, 409, 503}:
                return _qr_state_response(
                    _safe_json_bytes(exc),
                    state="retrying",
                    status_code=exc.code,
                    retry_after=_header_value(exc.headers, "Retry-After") or "2",
                )
            # login-desktop answered but could not produce a page: that is the
            # upstream (Douyin / network) side, not the login service itself.
            return JSONResponse(
                {
                    "ok": False,
                    "category": "douyin_unreachable",
                    "message": "无法访问抖音（网络或代理异常），请检查服务器网络后点击“刷新二维码”重试。",
                },
                status_code=502,
                headers={"Cache-Control": "no-store"},
            )
        except (urllib.error.URLError, TimeoutError) as exc:
            reason = getattr(exc, "reason", exc)
            if isinstance(exc, TimeoutError) or isinstance(reason, TimeoutError):
                # login-desktop is reachable but its single page lock is held
                # (status checks, page load); that is "busy", worth retrying,
                # not "the service is down".
                return JSONResponse(
                    {
                        "ok": False,
                        "state": "busy",
                        "category": "page_busy",
                        "message": "登录页正在加载或处理其他请求",
                        "retry_after": 3,
                    },
                    status_code=503,
                    headers={"Cache-Control": "no-store", "Retry-After": "3"},
                )
            return JSONResponse(
                {
                    "ok": False,
                    "category": "service_unavailable",
                    "message": "登录桌面服务暂时不可用，请稍后点击“刷新二维码”重试。",
                },
                status_code=502,
                headers={"Cache-Control": "no-store"},
            )

    def _header_value(headers, name):
        """Read a response header case-insensitively (HTTP header names are)."""
        if not headers:
            return ""
        target = str(name).lower()
        try:
            for key, value in headers.items():
                if str(key).lower() == target:
                    return str(value)
        except (AttributeError, TypeError):
            return ""
        try:
            return str(headers.get(name) or "")
        except (AttributeError, TypeError):
            return ""

    def _safe_json_bytes(exc):
        try:
            return exc.read()
        except Exception:
            return b"{}"

    def _qr_state_response(content, *, state, status_code, retry_after=None):
        payload = {}
        try:
            decoded = json.loads(content.decode("utf-8"))
            if isinstance(decoded, dict):
                payload = decoded
        except (ValueError, UnicodeDecodeError, AttributeError):
            payload = {}
        payload.setdefault("ok", False)
        payload.setdefault("state", state)
        # Upstream already classifies which QR states are retryable; an expired
        # QR code is not, because only an explicit refresh regenerates it.
        retryable = bool(payload.get("retryable", status_code in {202, 503}))
        payload["retryable"] = retryable
        delay = int(retry_after or payload.get("retry_after") or 2)
        payload["retry_after"] = delay
        return JSONResponse(
            payload,
            status_code=status_code,
            headers={"Retry-After": str(delay), "Cache-Control": "no-store"},
        )

    @app.post("/login-desktop/qr/refresh")
    async def login_desktop_qr_refresh(request: Request):
        maybe_redirect = require_user(request)
        if maybe_redirect:
            return JSONResponse({"redirect": "/"}, status_code=401)
        lock_error = login_lock_required(request, api=True)
        if lock_error:
            return lock_error
        form = await request.form()
        if not validate_csrf(request, str(form.get("csrf_token", ""))):
            return JSONResponse({"ok": False, "error": "Invalid CSRF token"}, status_code=403)
        heartbeat_login(
            username=principal(request)["username"],
            session_id=principal(request).get("session_id", ""),
            ticket=str(form.get("ticket", "")),
        )
        try:
            status, payload = await asyncio.to_thread(
                call_login_desktop_json,
                "/refresh-qr",
                method="POST",
                payload={},
                timeout=90,
            )
        except RuntimeError as exc:
            return JSONResponse(
                {
                    "ok": False,
                    "state": "qr_service_unavailable",
                    "error": str(exc),
                    "message": "登录桌面服务暂时不可用，请稍后重试",
                    "retryable": True,
                    "retry_after": 3,
                },
                status_code=503,
                headers={"Retry-After": "3", "Cache-Control": "no-store"},
            )
        if status >= 400 or not payload.get("ok", False):
            # 202-qr_not_ready and any ok:false payload are real failures; the UI
            # must not report a successful refresh when no QR code was produced.
            message = str(payload.get("message") or payload.get("error") or "二维码尚未生成，请稍后重试")
            delay = int(payload.get("retry_after") or 2)
            return JSONResponse(
                {
                    **payload,
                    "ok": False,
                    "state": payload.get("state") or payload.get("code") or "qr_not_ready",
                    "error": message,
                    "message": message,
                    "retryable": bool(payload.get("retryable", status == 503)),
                    "retry_after": delay,
                },
                status_code=status if status >= 400 else 202,
                headers={"Retry-After": str(delay), "Cache-Control": "no-store"},
            )
        return JSONResponse({"ok": True, "result": payload, "workspace": _workspace_payload(request)})

    @app.post("/login-desktop/focus")
    async def login_desktop_focus(request: Request):
        maybe_redirect = require_user(request)
        if maybe_redirect:
            return JSONResponse({"redirect": "/"}, status_code=401)
        lock_error = login_lock_required(request, api=True)
        if lock_error:
            return lock_error
        form = await request.form()
        if not validate_csrf(request, str(form.get("csrf_token", ""))):
            return JSONResponse({"ok": False, "error": "Invalid CSRF token"}, status_code=403)
        heartbeat_login(
            username=principal(request)["username"],
            session_id=principal(request).get("session_id", ""),
            ticket=str(form.get("ticket", "")),
        )
        await asyncio.to_thread(ensure_login_desktop_running)
        try:
            payload = call_login_desktop("/focus", method="POST", payload={}, timeout=20)
            return JSONResponse({"ok": True, "result": payload, "workspace": _workspace_payload(request)})
        except RuntimeError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=503)

    @app.get("/login-desktop/status")
    async def login_desktop_status(request: Request):
        maybe_redirect = require_user(request)
        if maybe_redirect:
            return JSONResponse({"redirect": "/"}, status_code=401)
        current = principal(request)
        if current.get("role") != "admin":
            lock_error = login_lock_required(request, api=True)
            if lock_error:
                return lock_error
        await _expire_login_workspace()
        try:
            payload = call_login_desktop("/status")
            payload["public_url"] = login_desktop_public_url(request)
            payload["workspace"] = _workspace_payload(request)
            return JSONResponse(payload)
        except RuntimeError as exc:
            return JSONResponse({"ok": False, "error": str(exc), "public_url": login_desktop_public_url(request), "workspace": _workspace_payload(request)}, status_code=503)

    @app.get("/login-desktop/workspace-status")
    async def login_desktop_workspace_status(request: Request):
        maybe_redirect = require_user(request)
        if maybe_redirect:
            return JSONResponse({"redirect": "/"}, status_code=401)
        await _expire_login_workspace()
        return JSONResponse({"ok": True, "workspace": _workspace_payload(request)}, headers={"Cache-Control": "no-store"})

    @app.post("/login-desktop/heartbeat")
    async def login_desktop_heartbeat(request: Request):
        maybe_redirect = require_user(request)
        if maybe_redirect:
            return JSONResponse({"redirect": "/"}, status_code=401)
        form = await request.form()
        if not validate_csrf(request, str(form.get("csrf_token", ""))):
            return JSONResponse({"ok": False, "error": "Invalid CSRF token"}, status_code=403)
        await _expire_login_workspace()
        current = principal(request)
        ok = heartbeat_login(
            username=current["username"],
            session_id=current.get("session_id", ""),
            ticket=str(form.get("ticket", "")),
        )
        if not ok:
            return JSONResponse({"ok": False, "error": "登录工作区已释放，请重新申请"}, status_code=423)
        return JSONResponse({"ok": True, "workspace": _workspace_payload(request)})

    @app.post("/login-desktop/open")
    async def login_desktop_open(request: Request):
        maybe_redirect = require_user(request)
        if maybe_redirect:
            return JSONResponse({"redirect": "/"}, status_code=401)
        form = await request.form()
        if not validate_csrf(request, str(form.get("csrf_token", ""))):
            return JSONResponse({"ok": False, "error": "Invalid CSRF token"}, status_code=403)
        # 独立浏览器登录：用户主动点「添加新账号」时才确保登录桌面服务在跑。
        # 服务被 /close 关掉或进程崩掉后，这里会重新拉起，避免点了没反应。
        if not await asyncio.to_thread(ensure_login_desktop_running):
            return JSONResponse(
                {"ok": False, "error": "登录浏览器服务没能启动，请退出重开 App 后重试"},
                status_code=503,
            )
        await _expire_login_workspace()
        current = principal(request)
        relogin_unique_id = str(form.get("relogin_unique_id", "")).strip()
        requested_mode = str(form.get("mode", "")).strip().lower()
        mode = requested_mode if requested_mode in {"add", "relogin"} else ("relogin" if relogin_unique_id else "add")
        account_ref = ""
        if relogin_unique_id:
            _, account, access_error = account_for_request(request, relogin_unique_id)
            if access_error:
                return JSONResponse({"ok": False, "error": "无权操作该账号"}, status_code=access_error.status_code)
            account_ref = account.get("account_ref", "")
            mode = "relogin"
        elif mode != "add":
            return JSONResponse({"ok": False, "error": "重新登录已有账号时必须选择账号"}, status_code=400)

        result = request_workspace(
            username=current["username"],
            session_id=current.get("session_id", ""),
            account_ref=account_ref,
            mode=mode,
        )
        if result["state"] == "full":
            return JSONResponse({"ok": False, "error": "登录排队人数已满，请稍后重试"}, status_code=429)
        if result["state"] == "queued":
            return JSONResponse({"ok": True, "state": "queued", "workspace": _workspace_payload(request)}, status_code=202)
        try:
            # Off the event loop: opening takes seconds and must not stall other requests.
            await asyncio.to_thread(call_login_desktop, "/open-login", method="POST", payload={}, timeout=90)
            return JSONResponse({"ok": True, "state": "active", "public_url": login_desktop_public_url(request), "workspace": _workspace_payload(request)})
        except RuntimeError as exc:
            begin_login_release(username=current["username"], session_id=current.get("session_id", ""), ticket=result["request"].get("ticket", ""), account_ref=account_ref)
            await _reset_and_promote()
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=503)

    @app.post("/login-desktop/close")
    async def login_desktop_close(request: Request):
        maybe_redirect = require_user(request)
        if maybe_redirect:
            return JSONResponse({"redirect": "/"}, status_code=401)
        form = await request.form()
        if not validate_csrf(request, str(form.get("csrf_token", ""))):
            return JSONResponse({"ok": False, "error": "Invalid CSRF token"}, status_code=403)
        current = principal(request)
        if current.get("role") == "admin":
            await _reset_and_promote(force=True)
            return JSONResponse({"ok": True, "workspace": _workspace_payload(request)})
        active = get_login_lock()
        if owns_login_lock(active, username=current["username"], session_id=current.get("session_id", "")):
            begin_login_release(
                username=current["username"],
                session_id=current.get("session_id", ""),
                ticket=active.get("ticket", ""),
                account_ref=active.get("account_ref", ""),
            )
            _reset_and_promote_later()
        else:
            cancel_login_request(username=current["username"], session_id=current.get("session_id", ""))
        return JSONResponse({"ok": True, "workspace": _workspace_payload(request)})

    @app.post("/login-desktop/release")
    async def login_desktop_release(request: Request):
        """Owner-only, non-forcing release used when the page goes away.

        Unlike /close this must never force-reset the shared workspace: an admin
        tab closing is not an admin asking to reset everyone's session.
        """
        maybe_redirect = require_user(request)
        if maybe_redirect:
            return JSONResponse({"ok": False, "error": "Unauthorized"}, status_code=401)
        form = await request.form()
        if not validate_csrf(request, str(form.get("csrf_token", ""))):
            return JSONResponse({"ok": False, "error": "Invalid CSRF token"}, status_code=403)
        current = principal(request)
        active = get_login_lock()
        if not owns_login_lock(
            active,
            username=current.get("username", ""),
            session_id=current.get("session_id", ""),
        ):
            return JSONResponse({"ok": True, "released": False})
        ticket = str(form.get("ticket", "")).strip()
        if ticket and str(active.get("ticket", "")) != ticket:
            return JSONResponse({"ok": True, "released": False})
        begin_login_release(
            username=current["username"],
            session_id=current.get("session_id", ""),
            ticket=active.get("ticket", ""),
            account_ref=active.get("account_ref", ""),
        )
        await _reset_and_promote()
        return JSONResponse({"ok": True, "released": True})

    @app.post("/login-desktop/reset")
    async def login_desktop_reset(request: Request):
        maybe_redirect = require_user(request)
        if maybe_redirect:
            return JSONResponse({"redirect": "/"}, status_code=401)
        form = await request.form()
        if not validate_csrf(request, str(form.get("csrf_token", ""))):
            return JSONResponse({"ok": False, "error": "Invalid CSRF token"}, status_code=403)
        current = principal(request)
        if current.get("role") == "admin":
            await _reset_and_promote(force=True, clear_queue=str(form.get("clear_queue", "")) == "1")
            return JSONResponse({"ok": True, "workspace": _workspace_payload(request)})
        active = get_login_lock()
        if not owns_login_lock(active, username=current["username"], session_id=current.get("session_id", "")):
            kind, _ = cancel_login_request(username=current["username"], session_id=current.get("session_id", ""))
            return JSONResponse({"ok": kind == "queued", "workspace": _workspace_payload(request)})
        begin_login_release(username=current["username"], session_id=current.get("session_id", ""), ticket=active.get("ticket", ""), account_ref=active.get("account_ref", ""))
        await _reset_and_promote()
        return JSONResponse({"ok": True, "workspace": _workspace_payload(request)})

    @app.post("/login-desktop/clear-state")
    async def login_desktop_clear_state(request: Request):
        """Drop the shared persistent-profile login state (used after cookie login)."""
        maybe_redirect = require_user(request)
        if maybe_redirect:
            return JSONResponse({"redirect": "/"}, status_code=401)
        form = await request.form()
        if not validate_csrf(request, str(form.get("csrf_token", ""))):
            return JSONResponse({"ok": False, "error": "Invalid CSRF token"}, status_code=403)
        # Clearing the shared profile while another session owns (or is about to
        # take) the login workspace would fight that session for the same browser.
        current = principal(request)
        if current.get("role") != "admin":
            active = get_login_lock()
            if not active or not owns_login_lock(
                active,
                username=current["username"],
                session_id=current.get("session_id", ""),
            ):
                return JSONResponse(
                    {"ok": False, "error": "登录工作区当前未由本会话占用"},
                    status_code=423,
                )
        try:
            payload = call_login_desktop("/clear-login-state", method="POST", payload={}, timeout=60)
            return JSONResponse({"ok": True, "result": payload})
        except RuntimeError as exc:
            logger.warning("Clearing the shared login state failed: %s", exc)
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=503)

    @app.post("/accounts/cookies")
    async def login_with_cookies(request: Request):
        """Sign in by pasting an existing Cookie instead of scanning a QR code."""
        maybe_redirect = require_user(request)
        if maybe_redirect:
            return JSONResponse({"ok": False, "error": "Unauthorized"}, status_code=401)
        form = await request.form()
        if not validate_csrf(request, str(form.get("csrf_token", ""))):
            return JSONResponse({"ok": False, "error": "Invalid CSRF token"}, status_code=403)

        current = principal(request)
        raw_cookies = str(form.get("cookie_input", ""))
        display_name = str(form.get("display_name", "")).strip()
        relogin_unique_id = str(form.get("relogin_unique_id", "")).strip()
        relogin_account_ref = ""

        if relogin_unique_id:
            _, account, access_error = account_for_request(request, relogin_unique_id)
            if access_error:
                return JSONResponse(
                    {"ok": False, "error": "无权操作该账号"},
                    status_code=access_error.status_code,
                )
            relogin_account_ref = str(account.get("account_ref", ""))
            relogin_unique_id = str(account.get("unique_id", ""))
        # The operator-chosen target (from the form), kept apart from a target a
        # one-time confirmation would introduce: a confirmation may never switch
        # the explicit target to another account (issue #41 A5).
        explicit_relogin_ref = relogin_account_ref

        try:
            cookies = parse_cookie_input(raw_cookies)
            require_auth_cookies(cookies)
        except CookieParseError as exc:
            return JSONResponse(
                {
                    "ok": False,
                    "error": str(exc),
                    "category": getattr(exc, "category", "cookie_format_invalid"),
                    "retryable": False,
                },
                status_code=400,
            )

        # Snapshot the store before the network identity check; the save refuses
        # to write when the chosen record changed meanwhile (issue #41 A8).
        expected_records = {
            str(row.get("account_ref") or ""): account_identity.record_fingerprint(row)
            for row in get_userData(force_reload=True)
            if str(row.get("account_ref") or "").strip()
        }

        verified, verification_reason, identity, verification_category = await verify_login_result(
            {"cookies": cookies},
            relogin_account_ref=relogin_account_ref,
        )
        if not verified:
            # Reject without touching any account: the pasted state was not
            # usable, or whose account it is could not be confirmed yet.
            category = verification_category or CATEGORY_LOGIN_REQUIRED
            logger.warning(
                "Cookie login rejected for user=%s category=%s reason=%s",
                current.get("username", ""),
                category,
                verification_reason,
            )
            return JSONResponse(
                {
                    "ok": False,
                    "error": verification_reason or "Cookie 验证失败",
                    "category": category,
                    "categoryLabel": identity_category_label(category),
                    # A transport, page or identity-endpoint problem is worth
                    # retrying; a rejected Cookie is not.
                    "retryable": category != CATEGORY_LOGIN_REQUIRED,
                },
                status_code=400,
            )

        trusted = dict(identity.get("trusted") or {})
        uid = trusted.get("uid", "")
        display_id = identity.get("display_id", "")
        confirmation = None
        confirm_token = str(form.get("confirm_identity", "")).strip()
        if confirm_token:
            record, problem = _take_identity_confirmation(confirm_token, current, "cookies")
            if not record:
                return JSONResponse({"ok": False, "error": problem, "category": "identity_confirmation_invalid"}, status_code=409)
            confirmed_account = account_by_ref(get_userData(force_reload=True), record["account_ref"])
            if not confirmed_account or not may_claim_account(current, confirmed_account):
                return JSONResponse({"ok": False, "error": "无权操作该账号"}, status_code=403)
            if explicit_relogin_ref and explicit_relogin_ref != record["account_ref"]:
                # The confirmation is for a different account than the one the
                # operator explicitly chose; never repoint the target silently.
                return JSONResponse(
                    {"ok": False, "error": "确认的账号与本次重新登录的账号不一致"},
                    status_code=409,
                )
            relogin_account_ref = record["account_ref"]
            confirmation = {
                "account_ref": record["account_ref"],
                "fingerprint": record["fingerprint"],
                "uid": record["uid"],
                "candidate_fingerprint": record.get("candidate_fingerprint", ""),
                "confirmed_by": current.get("username", ""),
            }

        auto_matched = False
        if not relogin_account_ref and uid:
            saved_accounts = get_userData(force_reload=True)
            if identity_owned_by_other(saved_accounts, uid, current, display_id):
                return JSONResponse(
                    {"ok": False, "error": "这个抖音账号已经绑定给其他用户，不能覆盖"},
                    status_code=403,
                )
            rows, kind = rows_for_identity(saved_accounts, uid, display_id)
            existing = preferred_row(rows, current)
            if existing:
                if not can_access_account(current, existing):
                    # No other row for this Douyin account is owned, so the user
                    # who just proved control may claim this one in place.
                    logger.info(
                        "Cookie login adopts an unassigned account: platform_uid=%s account_ref=%s user=%s",
                        uid,
                        existing.get("account_ref", ""),
                        current.get("username", ""),
                    )
                relogin_account_ref = str(existing.get("account_ref", ""))
                auto_matched = kind == "legacy"

        legacy_check = None
        if relogin_account_ref:
            saved_accounts = get_userData(force_reload=True)
            target_row = account_by_ref(saved_accounts, relogin_account_ref)
            if target_row and unique_id_owned_by_other(saved_accounts, target_row.get("unique_id"), current):
                # Another user's row shares this record's key; the save's dedupe
                # must never take it (or its ownership) away.
                return JSONResponse(
                    {"ok": False, "error": "这个抖音账号已经绑定给其他用户，不能覆盖"},
                    status_code=403,
                )
            if target_row and not confirmation and not account_identity.account_uid(target_row):
                legacy_check = await asyncio.to_thread(legacy_identity_check, target_row)

        login_result = {
            "username": identity.get("username", ""),
            "display_id": display_id,
            "cookies": cookies,
            "cookie_source": "pasted",
        }
        try:
            account, action = save_exported_login_result(
                login_result,
                relogin_account_ref=relogin_account_ref,
                display_name=display_name,
                is_healthy=True,
                identity=trusted,
                legacy_check=legacy_check,
                confirmation=confirmation,
                auto_matched=auto_matched,
                expected_records=expected_records,
                principal_resolver=lambda: principal(request),
                expected_principal=current,
            )
        except LoginSavePermissionDenied as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=403)
        except IDENTITY_SAVE_ERRORS as exc:
            return _identity_error_response(exc, current, "cookies", display_id=display_id)
        except RuntimeError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

        if current.get("role") == "user":
            update_web_user(current["username"], append_account_ref=account.get("account_ref", ""))

        # Clearing the shared profile while another session is mid-QR-login
        # would fight that session for the same browser. Only clear when nobody
        # holds the workspace or this caller is the one holding it; the login
        # itself already succeeded, so a skip is not an error.
        active = get_login_lock()
        holds_workspace = bool(
            active
            and owns_login_lock(
                active,
                username=current.get("username", ""),
                session_id=current.get("session_id", ""),
            )
        )
        if active and not holds_workspace:
            logger.info(
                "Skipping shared login-state clear after cookie login: "
                "the login workspace is held by another session"
            )
        else:
            try:
                call_login_desktop("/clear-login-state", method="POST", payload={}, timeout=60)
            except RuntimeError as exc:
                logger.warning("Cookie login saved but clearing the shared login state failed: %s", exc)

        summary = cookie_summary(cookies)
        logger.info(
            "Cookie login saved by user=%s action=%s cookies=%s auth=%s",
            current.get("username", ""),
            action,
            summary["count"],
            ",".join(summary["auth_names"]),
        )
        return JSONResponse(
            {
                "ok": True,
                "action": action,
                "message": f"Cookie 登录成功，已{'更新' if action == 'updated' else '添加'}账号 {account.get('username', '')}（{account_identity.IDENTITY_STATE_LABELS['verified']}）",
                "identityState": "verified",
                "account": {
                    "account_ref": account.get("account_ref"),
                    "unique_id": account.get("unique_id"),
                    "username": account.get("username"),
                    "platform_uid": account.get(account_identity.FIELD_UID, ""),
                    "display_id": account.get(account_identity.FIELD_DISPLAY_ID, ""),
                    "enabled": account.get("enabled", True),
                    "healthy": True,
                },
            }
        )

    @app.post("/login-desktop/save")
    async def login_desktop_save(request: Request):
        maybe_redirect = require_user(request)
        if maybe_redirect:
            return JSONResponse({"redirect": "/"}, status_code=401)
        form = await request.form()
        if not validate_csrf(request, str(form.get("csrf_token", ""))):
            return JSONResponse({"ok": False, "error": "Invalid CSRF token"}, status_code=403)

        current = principal(request)
        active = get_login_lock()
        if not owns_login_lock(active, username=current["username"], session_id=current.get("session_id", "")):
            return JSONResponse({"ok": False, "error": "登录工作区已释放，请重新申请"}, status_code=423)
        relogin_unique_id = str(form.get("relogin_unique_id", "")).strip()
        display_name = str(form.get("display_name", "")).strip()
        operation = str(active.get("mode", "relogin"))
        relogin_account_ref = str(active.get("account_ref", ""))
        if relogin_account_ref:
            account = account_by_ref(get_userData(force_reload=True), relogin_account_ref)
            if not account or not can_access_account(current, account):
                return JSONResponse({"ok": False, "error": "无权操作该账号"}, status_code=403)
            relogin_unique_id = account.get("unique_id", "")
            operation = "relogin"
        elif operation != "add" and current.get("role") != "admin":
            return JSONResponse({"ok": False, "error": "普通用户必须选择自己的抖音账号"}, status_code=400)
        # Snapshot the store before the export and the identity check: the save
        # refuses to write when the chosen record changed meanwhile (A8).
        expected_records = {
            str(row.get("account_ref") or ""): account_identity.record_fingerprint(row)
            for row in get_userData(force_reload=True)
            if str(row.get("account_ref") or "").strip()
        }
        try:
            # Off the event loop: exporting reads the live login page and must not
            # freeze every other request (noVNC, heartbeats) while it runs.
            payload = await asyncio.to_thread(call_login_desktop, "/export", method="POST", payload={}, timeout=30)
            if not payload.get("ok"):
                raise RuntimeError("login-desktop export did not return ok")
            exported = payload.get("result", {}) or {}
            display_id = account_identity.display_id_from_text(
                exported.get("display_id") or ""
            )
            # The page-read ID may be the public handle or the platform UID;
            # only the authenticated self-identity response decides who this is.
            try:
                trusted = await asyncio.to_thread(
                    account_identity.fetch_trusted_identity,
                    list(exported.get("cookies") or []),
                )
            except account_identity.IdentityUnavailable as exc:
                # Keep the workspace: the operator can retry the save.
                return _identity_error_response(exc, current, "login-desktop", display_id=display_id)
            uid = trusted["uid"]
            rows, match_kind = rows_for_identity(
                get_userData(force_reload=True), uid, display_id
            )
            existing = preferred_row(rows, current)
            confirmation = None
            confirm_adopts = False
            confirm_token = str(form.get("confirm_identity", "")).strip()
            if confirm_token:
                record, problem = _take_identity_confirmation(confirm_token, current, "login-desktop")
                if not record:
                    return JSONResponse({"ok": False, "error": problem, "category": "identity_confirmation_invalid"}, status_code=409)
                candidate = account_by_ref(get_userData(force_reload=True), record["account_ref"])
                if not candidate or not may_claim_account(current, candidate):
                    return JSONResponse({"ok": False, "error": "无权操作该账号"}, status_code=403)
                confirm_adopts = not can_access_account(current, candidate)
                if relogin_account_ref and relogin_account_ref != record["account_ref"]:
                    return JSONResponse({"ok": False, "error": "确认的账号与本次重新登录的账号不一致"}, status_code=409)
                existing = candidate
                relogin_account_ref = record["account_ref"]
                relogin_unique_id = candidate.get("unique_id", "")
                operation = "relogin"
                confirmation = {
                    "account_ref": record["account_ref"],
                    "fingerprint": record["fingerprint"],
                    "uid": record["uid"],
                    "candidate_fingerprint": record.get("candidate_fingerprint", ""),
                    "confirmed_by": current.get("username", ""),
                }
            merge_with = str(form.get("merge_with", "")).strip()
            if merge_with and not confirmation:
                # The operator confirmed that a same-name account is the one they
                # are re-logging into, so update it instead of adding a duplicate.
                candidate = account_by_ref(get_userData(force_reload=True), merge_with)
                if candidate and can_access_account(current, candidate):
                    existing = candidate
                    relogin_account_ref = candidate.get("account_ref", "")
                    relogin_unique_id = candidate.get("unique_id", "")
                    operation = "relogin"
            # Read once, before the guard below: the audit line has to stay
            # reachable, and inside the guard `allow_duplicate == "1"` is always
            # false, which made the first version of this log dead code.
            allow_duplicate_requested = (
                str(form.get("allow_duplicate", "")).strip() == "1"
            )
            if allow_duplicate_requested and not existing:
                logger.info(
                    "Login save creates a separate account past a same-name match: platform_uid=%s",
                    uid,
                )
            # A chosen re-login target means the operator already picked which
            # account this login belongs to; it is still only written when the
            # identity check agrees.
            relogin_target_given = bool(
                str(form.get("relogin_unique_id", "")).strip() or merge_with or confirmation
            )
            if (
                not existing
                and not allow_duplicate_requested
                and not relogin_target_given
            ):
                # No account matched this login, so creating a row is the only
                # remaining outcome. Ask first if the nickname already exists:
                # the operator may be re-logging into a legacy record.
                # Fall back to the displayed ID when the export carries no
                # nickname, otherwise an empty name silently skips the check.
                exported_name = str(
                    exported.get("username") or display_id or ""
                ).strip()
                same_name = [
                    item
                    for item in find_same_name_account(
                        get_userData(force_reload=True), exported_name
                    )
                    if can_access_account(current, item)
                ]
                if same_name:
                    duplicate = same_name[0]
                    logger.info(
                        "Login save paused for confirmation: platform_uid=%s candidates=%s",
                        uid,
                        len(same_name),
                    )
                    return JSONResponse(
                        {
                            "ok": False,
                            "error": "已有同名账号，请确认是更新它还是新建",
                            "duplicate_candidate": {
                                "account_ref": duplicate.get("account_ref", ""),
                                "username": duplicate.get("username", ""),
                                "unique_id": duplicate.get("unique_id", ""),
                            },
                            # More than one candidate means the console cannot
                            # guess which row the operator means; the frontend
                            # refuses instead of merging into the wrong account.
                            "duplicate_candidates": [
                                {
                                    "account_ref": item.get("account_ref", ""),
                                    "username": item.get("username", ""),
                                    "unique_id": item.get("unique_id", ""),
                                }
                                for item in same_name
                            ],
                        },
                        status_code=409,
                    )
            # Confirming an unassigned legacy row claims it, like adopting it.
            adopt_unassigned = confirm_adopts
            if not relogin_account_ref and identity_owned_by_other(
                get_userData(force_reload=True), uid, current, display_id
            ):
                raise RuntimeError("这个抖音账号已经绑定给其他用户，不能覆盖")
            if existing and str(existing.get("account_ref", "")) != relogin_account_ref and not can_access_account(current, existing):
                # No other row for this Douyin account is owned, so the operator
                # who just proved control may claim this unassigned row in place.
                adopt_unassigned = True
                logger.info(
                    "Login save adopts an unassigned account: platform_uid=%s account_ref=%s user=%s",
                    uid,
                    existing.get("account_ref", ""),
                    current.get("username", ""),
                )
            if operation == "add" and current.get("role") == "user" and existing:
                relogin_account_ref = existing.get("account_ref", "")
                relogin_unique_id = existing.get("unique_id", "")
                operation = "relogin"
            # A row found only by a matching ID (not chosen by the operator) is
            # written only once a legacy row is proven or confirmed; if its own
            # cookies prove it is someone else, the login becomes a new account.
            auto_matched = bool(existing) and not relogin_target_given and match_kind == "legacy"
            if existing and not relogin_account_ref:
                relogin_account_ref = existing.get("account_ref", "")
            legacy_check = None
            if relogin_account_ref:
                saved_accounts = get_userData(force_reload=True)
                target_row = account_by_ref(saved_accounts, relogin_account_ref)
                if target_row and unique_id_owned_by_other(saved_accounts, target_row.get("unique_id"), current):
                    raise RuntimeError("这个抖音账号已经绑定给其他用户，不能覆盖")
                if target_row and not confirmation and not account_identity.account_uid(target_row):
                    legacy_check = await asyncio.to_thread(legacy_identity_check, target_row)
            # Only the instant checks run here. Re-reading the login state in a
            # second browser took minutes on this host, so it runs after the
            # save, in the background (D12); the account shows "verifying".
            verification_reason, verification_category = "", ""
            try:
                require_auth_cookies(list(exported.get("cookies") or []))
                verified = None
            except CookieParseError as exc:
                verified = False
                verification_reason = str(exc)
                verification_category = getattr(exc, "category", "cookie_format_invalid")
            verification_token = uuid.uuid4().hex if verified is None else ""
            try:
                account, action = save_exported_login_result(
                    exported,
                    relogin_unique_id=relogin_unique_id,
                    relogin_account_ref=relogin_account_ref,
                    display_name=display_name,
                    is_healthy=verified,
                    verification_reason=verification_reason,
                    verification_category=verification_category,
                    verification_token=verification_token,
                    identity=trusted,
                    legacy_check=legacy_check,
                    confirmation=confirmation,
                    auto_matched=auto_matched,
                    expected_records=expected_records,
                    principal_resolver=lambda: principal(request),
                    expected_principal=current,
                )
            except LoginSavePermissionDenied as exc:
                return JSONResponse({"ok": False, "error": str(exc)}, status_code=403)
            except IDENTITY_SAVE_ERRORS as exc:
                # Nothing was written and the workspace is kept for a retry.
                return _identity_error_response(exc, current, "login-desktop", display_id=display_id)
            normalized_saved = normalize_unique_id(account.get("unique_id"))
            friend_refresh_state = "queued" if verified is None else "skipped"
            # Without this trail a wrong match is invisible: a duplicate account
            # only shows up later as two same-name rows in the list.
            logger.info(
                "Login save: platform_uid=%s name_len=%s requested_uid=%s operation=%s action=%s verified=%s matched_before=%s",
                uid,
                len(str(exported.get("username") or "")),
                normalize_unique_id(relogin_unique_id) or "",
                operation,
                action,
                verified,
                bool(existing),
            )
            if (operation == "add" or adopt_unassigned) and current.get("role") == "user":
                update_web_user(current["username"], append_account_ref=account.get("account_ref", ""))
            begin_login_release(username=current["username"], session_id=current.get("session_id", ""), ticket=active.get("ticket", ""), account_ref=active.get("account_ref", ""))
            # The account is saved; do not hold the answer until the login
            # browser is reset and reopened for whoever is queued next.
            _reset_and_promote_later()
            if verification_token:
                _queue_login_verification(
                    account.get("account_ref", ""),
                    verification_token,
                    account_identity.account_login_generation(account),
                )
            return JSONResponse({
                "ok": True,
                "action": action,
                "verified": verified,
                "verification": "pending" if verified is None else ("passed" if verified else "failed"),
                "verification_error": verification_reason,
                "verification_category": verification_category,
                "friend_refresh": friend_refresh_state,
                "identityState": "verified",
                "identityLabel": account_identity.IDENTITY_STATE_LABELS["verified"],
                "account": {
                    "account_ref": account.get("account_ref"),
                    "unique_id": account.get("unique_id"),
                    "username": account.get("username"),
                    "platform_uid": account.get(account_identity.FIELD_UID, ""),
                    "display_id": account.get(account_identity.FIELD_DISPLAY_ID, ""),
                    "enabled": account.get("enabled", True),
                    "healthy": bool(verified),
                },
                "workspace": _workspace_payload(request),
            })
        except RuntimeError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

    return app


app = create_app()


def run_web_app(host=None, port=None):
    settings = get_app_settings(force_reload=True)
    uvicorn.run(
        "webui.app:app",
        host=host or settings["ui_host"],
        port=port or settings["ui_port"],
        reload=False,
    )
