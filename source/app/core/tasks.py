import asyncio
import base64
import errno
import hashlib
import json
import logging
import os
import random
import re
import sys
import time
import unicodedata
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from filelock import FileLock, Timeout as FileLockTimeout

from core.browser import (
    apply_stealth,
    CHAT_TAB_SELECTORS,
    CONVERSATION_ROW_SELECTORS,
    CONVERSATION_SCROLL_SELECTORS,
    FRIEND_TAB_LABELS,
    NON_FRIEND_TAB_LABELS,
    account_profile_name,
    acquire_browser_account_lock,
    active_chat_tab_labels,
    click_chat_tab,
    conversation_row_name,
    first_scrollable_element,
    get_browser,
    get_persistent_browser_context,
    normalize_persistent_profile_config,
    release_browser_account_lock,
    scroll_conversation_list,
    select_douyin_network_mode,
)
from core.account_settings import effective_config as account_effective_config
from core.account_settings import in_window
from core.account_settings import send_settings as account_send_settings
from core.account_settings import streak_enabled as account_streak_enabled
from core.msg_builder import build_message, build_message_candidates, planned_messages
from core.protocol_dispatch import run_protocol_tasks
from core import account_avatar, friend_identity, notifications, streak_state
from core.send_state import parse_sent_at, target_is_strong_confirmed_today
from utils.config import (
    get_config,
    get_userData,
    normalize_unique_id,
    update_user_data,
)
from utils.logger import setup_logger


logger = setup_logger(level=logging.DEBUG)
_ACTIVE_RUN_ID = ""
debug_artifacts_dir = Path("logs/debug_artifacts")
debug_artifacts_dir.mkdir(parents=True, exist_ok=True)
CREATOR_HOME_URL = "https://creator.douyin.com/"
CREATOR_CHAT_URL = "https://creator.douyin.com/creator-micro/data/following/chat"


async def retry_operation(name, operation, retries=3, delay=2, *args, **kwargs):
    for attempt in range(retries):
        try:
            return await operation(*args, **kwargs)
        except Exception as exc:
            if attempt < retries - 1:
                logger.warning("%s failed, retry %s/%s: %s", name, attempt + 1, retries, exc)
                await asyncio.sleep(delay)
            else:
                logger.error("%s failed after %s attempts: %s", name, retries, exc)
                raise


def _safe_name(value):
    return "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in value)[:80]


def _normalize_target_name(value):
    raw = unicodedata.normalize("NFKC", str(value or ""))
    for token in ("\u200b", "\u200c", "\u200d", "\ufeff"):
        raw = raw.replace(token, "")
    raw = raw.replace("\xa0", " ")
    return " ".join(raw.split()).strip().casefold()


def _current_run_mode():
    if _manual_run_unsent_only():
        return "manual_unsent_only"
    if _manual_run_failed_only():
        return "manual_failed_only"
    return "manual" if _is_manual_run() else "scheduled"


def _coerce_non_negative_int(value, default):
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return max(0, int(default))


# Upper bound on the pause between two friends. Beyond this a normal run
# cannot finish inside its daily window, so the value is clamped at runtime.
MAX_MESSAGE_INTERVAL_SECONDS = 180


def _coerce_positive_int(value, default):
    try:
        return max(1, int(value))
    except (TypeError, ValueError):
        return max(1, int(default))


def _coerce_positive_float(value, default):
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        parsed = float(default)
    if parsed <= 0:
        parsed = float(default)
    return parsed


def _normalize_friend_list_scan_config(active_config):
    raw = active_config.get("friendListScan", {}) or {}
    return {
        "maxScanSeconds": _coerce_positive_int(raw.get("maxScanSeconds", 300), 300),
        "idleScanSeconds": _coerce_positive_int(raw.get("idleScanSeconds", 120), 120),
        "scrollStepPx": _coerce_positive_int(raw.get("scrollStepPx", 400), 400),
        "scrollDelaySeconds": _coerce_positive_float(raw.get("scrollDelaySeconds", 1.5), 1.5),
    }


def _normalize_send_strategy(active_config):
    """Normalize the pacing knobs, clamping values that would stall a run."""
    raw = active_config.get("sendStrategy", {}) or {}
    start_min = _coerce_non_negative_int(raw.get("accountStartDelaySecondsMin", 0), 0)
    start_max = _coerce_non_negative_int(raw.get("accountStartDelaySecondsMax", start_min), start_min)
    if start_max < start_min:
        start_max = start_min

    message_min = _coerce_non_negative_int(raw.get("messageIntervalSecondsMin", 0), 0)
    message_max = _coerce_non_negative_int(raw.get("messageIntervalSecondsMax", message_min), message_min)
    if message_max < message_min:
        message_max = message_min
    if message_max > MAX_MESSAGE_INTERVAL_SECONDS:
        # A multi-minute pause per friend pushes a normal run past the daily
        # window, so it is clamped at runtime instead of silently stalling.
        logger.warning(
            "messageIntervalSecondsMax=%s is above the %ss ceiling; clamping",
            message_max,
            MAX_MESSAGE_INTERVAL_SECONDS,
        )
        message_max = MAX_MESSAGE_INTERVAL_SECONDS
        message_min = min(message_min, message_max)

    return {
        "shuffleTargets": bool(raw.get("shuffleTargets", True)),
        "accountStartDelaySecondsMin": start_min,
        "accountStartDelaySecondsMax": start_max,
        "messageIntervalSecondsMin": message_min,
        "messageIntervalSecondsMax": message_max,
        # 账号自己的发送时段（"10:00-18:00"）；空串 = 不限制，跟随全局调度
        "window": str(raw.get("window") or "").strip(),
    }


def _user_send_strategy(active_config, user, fallback=None):
    """该账号生效的节奏参数：账号自己配过就用它的，否则沿用全局那份。

    以前 send_strategy 在整轮开始处算一次给所有账号共用，于是「每个账号
    单独配间隔」做不到。这里改成按账号解析，异常时退回全局那份，绝不让
    一个账号的配置问题拖垮整轮发送。
    """
    try:
        merged = dict(active_config or {})
        merged["sendStrategy"] = account_send_settings(active_config, user)
        return _normalize_send_strategy(merged)
    except Exception:
        logger.warning(
            "Per-account send strategy failed for %s; using the global one",
            (user or {}).get("username", "unknown"),
            exc_info=True,
        )
        return fallback if fallback is not None else _normalize_send_strategy(active_config or {})


def _ordered_targets_for_run(targets, send_strategy):
    ordered = list(targets or [])
    if send_strategy.get("shuffleTargets", True):
        random.shuffle(ordered)
    return ordered


# The sender and the friend refresher must resolve the same profile directory for
# an account, so both helpers live in core.browser and keep their old names here.
_normalize_persistent_profile_config = normalize_persistent_profile_config
_account_profile_name = account_profile_name


def _elapsed_ms(started_monotonic):
    """该目标从「选中会话」到「记完账」实际花了多久。"""
    return max(0, int((time.monotonic() - started_monotonic) * 1000))


def _random_delay_seconds(send_strategy, min_key, max_key):
    return random.randint(send_strategy[min_key], send_strategy[max_key])


# A failed send is almost always transient (the composer was still settling),
# so the wait before the next friend is capped instead of inheriting the
# user's inter-message interval, which may legitimately be much longer.
FAILURE_BACKOFF_SECONDS = (30, 120)


def _failure_backoff_seconds(send_strategy):
    low, high = FAILURE_BACKOFF_SECONDS
    try:
        ceiling = int(send_strategy.get("messageIntervalSecondsMax") or high)
    except (TypeError, ValueError):
        ceiling = high
    high = max(low, min(high, ceiling))
    return random.randint(low, high)


async def _sleep_with_log(seconds, reason, account_name):
    if seconds <= 0:
        return
    logger.info("%s for %s by %ss", reason, account_name, seconds)
    await asyncio.sleep(seconds)


LOGIN_REQUIRED_TEXTS = (
    "扫码登录",
    "验证码登录",
    "密码登录",
    "登录/注册",
    "登录后免费",
    "请登录",
    "身份验证",
    "安全验证",
    "风险提示",
    "环境异常",
)
LOGIN_REQUIRED_SELECTORS = (
    ".login-mask",
    ".login-guide-container",
    ".login-img-code-wrapper",
    ".pc-login-verification-modal",
)
LOGIN_REQUIRED_DIALOG_SELECTORS = (
    ".semi-modal-content",
    'div[role="dialog"]',
)
NON_LOGIN_DIALOG_DISMISS_TEXTS = (
    "我知道了",
    "知道了",
    "好的",
    "确定",
    "确认",
    "稍后再说",
    "关闭",
)
NON_LOGIN_DIALOG_CLOSE_SELECTORS = (
    ".semi-modal-close",
    'button[aria-label="Close"]',
    'button[aria-label="关闭"]',
    '[aria-label="Close"]',
    '[aria-label="关闭"]',
)
AUTH_COOKIE_NAMES = {
    "sessionid",
    "sessionid_ss",
    "sid_guard",
    "sid_tt",
    "uid_tt",
    "uid_tt_ss",
}


async def _body_text_sample(page, limit=1200):
    try:
        return (await page.locator("body").inner_text(timeout=3000)).replace("\n", " ")[:limit]
    except Exception as exc:
        return f"BODY_TEXT_ERROR={exc!r}"


def _find_login_required_text(text):
    sample = text or ""
    for marker in LOGIN_REQUIRED_TEXTS:
        if marker in sample:
            return marker
    return None


async def _page_has_login_required_prompt(page):
    for selector in LOGIN_REQUIRED_SELECTORS:
        locator = page.locator(selector).first
        try:
            if await locator.count() > 0 and await locator.is_visible(timeout=500):
                return True, f"visible selector {selector}"
        except Exception:
            continue

    for selector in LOGIN_REQUIRED_DIALOG_SELECTORS:
        locator = page.locator(selector)
        try:
            count = min(await locator.count(), 5)
        except Exception:
            continue

        for index in range(count):
            item = locator.nth(index)
            try:
                if not await item.is_visible(timeout=500):
                    continue
                dialog_text = (await item.inner_text(timeout=1000)).replace("\n", " ")
            except Exception:
                continue

            matched_text = _find_login_required_text(dialog_text)
            if matched_text:
                return True, (
                    f"visible dialog {selector} contains {matched_text!r}: "
                    f"{dialog_text[:300]}"
                )
            logger.debug(
                "Ignoring visible non-login dialog for selector %s: %s",
                selector,
                dialog_text[:160],
            )

    sample = await _body_text_sample(page)
    matched_text = _find_login_required_text(sample)
    if matched_text:
        return True, f"body contains {matched_text!r}: {sample[:300]}"
    return False, ""


async def ensure_not_login_required(page, account_name, stage):
    is_required, detail = await _page_has_login_required_prompt(page)
    if is_required:
        raise RuntimeError(f"login_required at {stage} for {account_name}: {detail}")


async def _dismiss_non_login_dialogs(page, account_name, stage):
    dismissed = 0
    for selector in LOGIN_REQUIRED_DIALOG_SELECTORS:
        locator = page.locator(selector)
        try:
            count = min(await locator.count(), 5)
        except Exception:
            continue

        for index in range(count):
            item = locator.nth(index)
            try:
                if not await item.is_visible(timeout=500):
                    continue
                dialog_text = (await item.inner_text(timeout=1000)).replace("\n", " ")
            except Exception:
                continue

            if _find_login_required_text(dialog_text):
                continue

            clicked = False
            for text in NON_LOGIN_DIALOG_DISMISS_TEXTS:
                button = item.get_by_text(text, exact=True).first
                try:
                    if await button.count() > 0 and await button.is_visible(timeout=500):
                        await button.click(timeout=2000)
                        clicked = True
                        break
                except Exception:
                    continue

            if not clicked:
                for close_selector in NON_LOGIN_DIALOG_CLOSE_SELECTORS:
                    close_button = item.locator(close_selector).first
                    try:
                        if await close_button.count() > 0 and await close_button.is_visible(timeout=500):
                            await close_button.click(timeout=2000)
                            clicked = True
                            break
                    except Exception:
                        continue

            if clicked:
                dismissed += 1
                logger.info(
                    "Dismissed non-login dialog for %s at %s: %s",
                    account_name,
                    stage,
                    dialog_text[:160],
                )
                await asyncio.sleep(0.5)
            else:
                logger.debug(
                    "Visible non-login dialog for %s at %s was not dismissed: %s",
                    account_name,
                    stage,
                    dialog_text[:160],
                )
    return dismissed


async def apply_stored_cookies_to_profile(context, cookies, account_name, only_when_empty=False):
    if not cookies:
        return
    if only_when_empty:
        try:
            current_cookies = await context.cookies(
                ["https://creator.douyin.com/", "https://www.douyin.com/"]
            )
        except Exception:
            current_cookies = []

        if any(cookie.get("name") in AUTH_COOKIE_NAMES for cookie in current_cookies):
            logger.info(
                "Persistent profile for %s already has auth cookies; not seeding stored cookies",
                account_name,
            )
            return

    await context.add_cookies(cookies)
    logger.info("Applied %s stored cookies to persistent profile for %s", len(cookies), account_name)


async def refresh_stored_cookies_from_profile(context, user, account_name):
    try:
        cookies = await context.cookies()
    except Exception as exc:
        logger.warning("Could not read persistent profile cookies for %s: %s", account_name, exc)
        return

    if not cookies:
        return

    def mutate(accounts):
        matched = _find_matching_account(accounts, user)
        if matched is None:
            return None, False
        matched["cookies"] = list(cookies)
        return matched, True

    matched_account = update_user_data(mutate, force_reload=True)
    if matched_account is None:
        logger.warning("Could not find account to refresh cookies for user=%s", account_name)
        return

    user["cookies"] = list(cookies)
    logger.info("Refreshed stored cookies for %s from persistent profile count=%s", account_name, len(cookies))


def _is_stop_account_category(category):
    return _is_account_level_failure_category(category)


async def save_debug_artifacts(page, account_name, target_name, stage):
    if not get_config(force_reload=True).get("saveDebugArtifacts", False):
        return

    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    stem = f"{timestamp}-{_safe_name(account_name)}-{_safe_name(target_name)}-{stage}"
    screenshot_path = debug_artifacts_dir / f"{stem}.png"
    html_path = debug_artifacts_dir / f"{stem}.html"

    await page.screenshot(path=str(screenshot_path), full_page=True)
    html_path.write_text(await page.content(), encoding="utf-8")
    logger.info("Saved debug artifacts at stage=%s for %s/%s", stage, account_name, target_name)


async def locate_chat_input(page, *, per_selector_timeout_ms=3500):
    """Find the chat composer, cheaply.

    The composer's class hash rotates, so a literal ``chat-input-dccKiL`` stops
    matching after a site deploy and each stale selector then burns its full
    wait. Two of the three used to always miss, costing a flat 20s per friend
    before the generic fallback finally matched. The prefix match below hits on
    the first try, and every attempt is bounded.
    """
    selectors = [
        "css=div[class*='chat-input'][contenteditable='true']",
        "css=div[class*='chat-input'] div[contenteditable='true']",
        "css=div[class*='chat-input'] [contenteditable='true']",
        "css=textarea[class*='chat-input']",
        "xpath=//div[@contenteditable='true' and @role='textbox']",
        "xpath=(//div[@contenteditable='true'])[last()]",
        # 旧版界面偶尔把输入区整个换掉，最后兜一层通用的可编辑元素
        "css=[contenteditable='true'][role='textbox']",
        "xpath=(//*[@contenteditable='true'])[last()]",
    ]

    last_error = None
    deadline = asyncio.get_running_loop().time() + 25
    while True:
        for index, selector in enumerate(selectors):
            locator = page.locator(selector).first
            timeout = per_selector_timeout_ms * 3 if index == len(selectors) - 1 else per_selector_timeout_ms
            try:
                await locator.wait_for(state="visible", timeout=timeout)
                await locator.click(timeout=5000)
                return locator, selector
            except Exception as exc:
                last_error = exc
        if asyncio.get_running_loop().time() > deadline:
            break
        # 旧版界面点开会话后，输入区要等好几个请求返回才渲染出来；
        # 每轮固定 10 秒就放弃太早了，这里放宽到 25 秒并持续重试。
        await asyncio.sleep(1)

    # 旧版界面：输入区渲染出来了，但高度/可见性判定经常判它"不可见"，
    # 于是 wait_for(visible) 永远超时。这里改成 attached + 真实鼠标点击 + 聚焦。
    for selector in ("div[class*='chat-input'][contenteditable='true']", "[contenteditable='true']"):
        try:
            locator = page.locator(selector).last
            if await locator.count() == 0:
                continue
            await locator.wait_for(state="attached", timeout=5000)
            box = await locator.bounding_box()
            if box and box["width"] > 0:
                await page.mouse.click(box["x"] + box["width"] / 2, box["y"] + max(box["height"], 12) / 2)
            await locator.evaluate("(el) => { el.focus(); }")
            logger.info("Chat input located via attached+focus fallback (%s)", selector)
            return locator, selector
        except Exception as exc:
            last_error = exc

    raise RuntimeError(f"Unable to locate chat input, last error: {last_error}")


async def read_chat_input_text(chat_input):
    try:
        return await chat_input.evaluate(
            """(node) => {
                const raw = node.innerText ?? node.textContent ?? "";
                return raw.trim();
            }"""
        )
    except Exception:
        return ""


_CLEAR_CHAT_INPUT_JS = """(node) => {
    while (node.firstChild) node.removeChild(node.firstChild);
    node.dispatchEvent(new Event("input", { bubbles: true }));
}"""

# 抖音的编辑器是 React 受控组件：它自己往每段文本后面塞一个零宽空格
# （U+200B）来撑住空行。直接删 DOM 子节点只是删了视图，模型里还有旧内容，
# 下一次渲染就把它填回来 —— 于是「清空」无效，新文本被接在后面，输入框里
# 变成两行同样的内容，发送前的校验永远对不上。
_SELECT_ALL_KEYS = "Meta+a" if sys.platform == "darwin" else "Control+a"


async def clear_chat_input(chat_input):
    """Empty the composer so the box holds exactly what we are about to type.

    Keyboard select-all + Backspace first: those are real events, so the
    editor's model drops the text too. The DOM wipe stays as a fallback for the
    case where focus or key handling is broken.
    """
    try:
        await chat_input.click(timeout=2000)
        await chat_input.press(_SELECT_ALL_KEYS)
        await chat_input.press("Backspace")
        if not _normalize_message_text(await read_chat_input_text(chat_input)):
            return True
    except Exception:
        pass
    try:
        await chat_input.evaluate(_CLEAR_CHAT_INPUT_JS)
    except Exception:
        pass
    return not _normalize_message_text(await read_chat_input_text(chat_input))


async def click_send_button(page):
    """点「发送」按钮（旧版界面是 semi-button，新版也常有同名按钮）。

    Enter 在新旧两版通常都能发；这一层是兜底：万一某个版本吞了 Enter，
    还能靠按钮把消息发出去，而不是记一次「没发出去」。
    """
    selectors = (
        'css=button[class*="chat-bt"]:has-text("发送")',
        'css=button:has-text("发送")',
        'xpath=//button[.//span[normalize-space()="发送"]]',
    )
    for selector in selectors:
        try:
            locator = page.locator(selector).last
            if await locator.count() == 0:
                continue
            if not await locator.is_visible():
                continue
            disabled = await locator.is_disabled()
            if disabled:
                continue
            await locator.click(timeout=4000)
            return selector
        except Exception:
            continue
    return ""


async def type_into_chat(
    page, chat_input, text, *, timeout_ms=20000, append=False, expect=None
):
    """Write ``text`` into the chat box without risking a two-minute stall.

    The chat box is a ``contenteditable`` div. ``locator.type()`` dispatches a
    real key event per character and each one is a round-trip; when the chat
    re-renders right after a send, that call can sit on Playwright's default
    120s timeout and stall the whole account run for two minutes per friend.
    Typing stays the first choice because it fires the keystrokes the composer
    listens for, but every attempt now carries an explicit budget, and an
    instant ``Input.insertText`` is available as a recovery path.

    ``expect`` is what the box should contain afterwards. Multi-line messages
    are typed one line at a time (a literal "\\n" would be pressed as Enter and
    send the message early), so the caller must pass the whole accumulated text
    here — verifying only the new line always fails because the box still holds
    the previous ones.
    """
    expected = _normalize_message_text(text if expect is None else expect)
    if not expected:
        return

    def _matches(current):
        return _normalize_message_text(current).replace("\n", "") == expected.replace("\n", "")

    # 先清空再输入。原来只在 insertText 那条兜底路径里清，于是只要输入框里
    # 有残留（上一次失败留下的草稿、或抖音自己恢复的草稿），第一次逐字输入
    # 就必然是「旧内容 + 新内容」，校验失败后清不干净又会再叠一层。
    if not append:
        await clear_chat_input(chat_input)

    # 1) Real keystrokes, the historically reliable path, but bounded.
    try:
        await chat_input.press_sequentially(text, delay=50, timeout=timeout_ms)
        if _matches(await read_chat_input_text(chat_input)):
            return
        logger.warning("Keystroke typing left unexpected input text; retrying with insertText")
    except Exception as exc:
        logger.warning("Keystroke typing failed (%s); retrying with insertText", exc)

    # 2) A single Input.insertText round-trip. Fast, and React still receives
    #    the beforeinput/input pair it needs to enable the send button.
    if not append:
        await clear_chat_input(chat_input)
    try:
        await chat_input.click(timeout=3000)
    except Exception:
        pass
    try:
        await page.keyboard.insert_text(text)
        if _matches(await read_chat_input_text(chat_input)):
            return
    except Exception as exc:
        logger.warning("insertText failed: %s", exc)

    current = await read_chat_input_text(chat_input)
    raise RuntimeError(
        "chat input still contains unexpected text "
        f"(expected {expected!r}, found {current!r})"
    )


def _message_probe_text(message):
    for line in str(message or "").splitlines():
        probe = line.strip()
        if probe:
            return probe
    return str(message or "").strip()


# 编辑器会插入零宽字符（U+200B 撑空行、U+FEFF 粘在粘贴内容前面）。它们肉眼
# 不可见，却会让「输入框内容 == 要发的消息」这个判断永远不成立 —— 之前每一次
# 发送都卡在这里。比较文本前统一去掉。
_INVISIBLE_CHARS = ("\u200b", "\u200c", "\u200d", "\u2060", "\ufeff")


def _normalize_message_text(value):
    text = str(value or "").replace("\r\n", "\n").replace("\r", "\n")
    for char in _INVISIBLE_CHARS:
        text = text.replace(char, "")
    return "\n".join(
        line.strip() for line in text.split("\n") if line.strip()
    ).strip()


# 整条消息写成 [续火花] 就走表情发送（点一下直接发，不进输入框）。
# 和已有的 [API] / [data] 占位符是同一套语法。
_EMOJI_TOKEN_RE = re.compile(r"^\[([^\[\]\r\n]{1,16})\]$")


async def _detect_send_failure_indicator(page):
    """Return a short string describing a visible send-failure UI element, or ""."""
    try:
        return await page.evaluate(
            """() => {
                // Red exclamation icon commonly used by chat UIs for failed sends.
                const failIcons = document.querySelectorAll(
                    "svg[class*='fail'], svg[class*='Fail'], svg[class*='error'], svg[class*='Error'],"
                    + " [class*='exclamation'], [class*='Exclamation'],"
                    + " [class*='retry'], [class*='Retry'], [class*='resend'], [class*='Resend']"
                );
                for (const el of failIcons) {
                    const r = el.getBoundingClientRect();
                    if (r.width > 0 && r.height > 0) {
                        // Climb up to find the associated message row text.
                        let row = el.closest("li, [role='listitem'], [class*='message'], [class*='Message'], [class*='item']");
                        let snippet = String(row?.innerText || "").slice(0, 40);
                        return "fail_icon(" + (el.className || "").slice(0, 60) + ") near=" + snippet;
                    }
                }
                // Explicit failure / retry text.
                const bodyText = String(document.body?.innerText || "");
                const failKeywords = ["发送失败", "重试", "重新发送", "send failed", "retry", "resend"];
                for (const kw of failKeywords) {
                    if (bodyText.includes(kw)) {
                        return "fail_text=" + kw;
                    }
                }
                return "";
            }"""
        )
    except Exception:
        return ""



async def start_im_send_observer(page, account_name, target_name):
    """Observe creator IM service calls for one browser send attempt."""
    state = {
        "enabled": False,
        "send_request_seen": False,
        "send_response_seen": False,
        "send_receipt": {},
        "mark_read_calls": [],
        "identity_security_token_calls": [],
        "events": [],
        "error": "",
    }
    pending = {}
    session = None

    try:
        session = await page.context.new_cdp_session(page)
        await session.send("Network.enable")
        state["enabled"] = True
    except Exception as exc:
        state["error"] = f"cdp_unavailable: {exc}"
        logger.warning("IM observer unavailable for %s/%s: %s", account_name, target_name, exc)

        async def disabled_summary(extra_wait_seconds=0):
            if extra_wait_seconds:
                await asyncio.sleep(extra_wait_seconds)
            return dict(state)

        return disabled_summary

    def _trim(value, limit=220):
        return str(value or "")[:limit]

    def _call_kind(url):
        value = str(url or "")
        if "/v1/message/send" in value:
            return "message_send"
        if "mark_read" in value:
            return "mark_read"
        if "identity_security_token" in value:
            return "identity_security_token"
        if "imapi.douyin.com" in value:
            return "imapi_other"
        return ""

    def _safe_url(url):
        return str(url or "").split("?", 1)[0]

    def _header_value(headers, name):
        target = name.lower()
        for key, value in (headers or {}).items():
            if str(key).lower() == target:
                return str(value)
        return ""

    def _decode_body(body):
        raw = body.get("body") or ""
        if body.get("base64Encoded"):
            try:
                return base64.b64decode(raw).decode("utf-8", errors="replace")
            except Exception:
                return ""
        return raw

    def _parse_json_body(text):
        try:
            return json.loads(text)
        except Exception:
            return None

    def _extract_error_text(data, body_text):
        if isinstance(data, dict):
            for key in ("status_msg", "message", "msg", "err_msg", "error", "reason"):
                value = data.get(key)
                if value:
                    return _trim(value, 300)
            nested = data.get("data")
            if isinstance(nested, dict):
                for key in ("status_msg", "message", "msg", "err_msg", "error", "reason"):
                    value = nested.get(key)
                    if value:
                        return _trim(value, 300)
        return _trim(body_text, 300)

    def _receipt_body_meta(data, body_text):
        meta = {"bodyLen": len(body_text or "")}
        if body_text:
            meta["bodySha256"] = hashlib.sha256(body_text.encode("utf-8", errors="replace")).hexdigest()
        if isinstance(data, dict):
            meta["jsonKeys"] = sorted(str(key) for key in data.keys())[:20]
            nested = data.get("data")
            if isinstance(nested, dict):
                meta["dataKeys"] = sorted(str(key) for key in nested.keys())[:20]
                for source_key, dest_key in (
                    ("server_message_id", "serverMessageId"),
                    ("message_id", "messageId"),
                    ("msg_id", "messageId"),
                    ("conversation_id", "conversationId"),
                    ("conversation_short_id", "conversationShortId"),
                ):
                    value = nested.get(source_key)
                    if value:
                        meta[dest_key] = _trim(value, 120)
            for source_key, dest_key in (
                ("server_message_id", "serverMessageId"),
                ("message_id", "messageId"),
                ("msg_id", "messageId"),
                ("conversation_id", "conversationId"),
                ("conversation_short_id", "conversationShortId"),
            ):
                value = data.get(source_key)
                if value:
                    meta[dest_key] = _trim(value, 120)
        return meta

    def _record(event):
        state["events"].append(event)
        if len(state["events"]) > 50:
            del state["events"][:-50]

    def on_request(params):
        request = params.get("request") or {}
        url = request.get("url") or ""
        kind = _call_kind(url)
        if not kind:
            return
        request_id = params.get("requestId")
        post_data = request.get("postData") or ""
        method = request.get("method") or ""
        is_send_post = kind == "message_send" and method.upper() == "POST"
        pending[request_id] = {"url": url, "kind": kind, "request": request, "is_send_post": is_send_post}
        _record({"kind": "request", "call": kind, "url": _safe_url(url), "method": method, "postLen": len(post_data)})
        if is_send_post:
            state["send_request_seen"] = True
            logger.info("IM observer saw message send request for %s/%s url=%s postLen=%s", account_name, target_name, _trim(_safe_url(url), 160), len(post_data))

    def on_response(params):
        request_id = params.get("requestId")
        item = pending.get(request_id)
        if not item:
            return
        response = params.get("response") or {}
        item["response"] = response
        kind = item.get("kind")
        headers = response.get("headers") or {}
        status = response.get("status")
        logid = _header_value(headers, "x-tt-logid") or _header_value(headers, "x-tt-trace-log") or _header_value(headers, "x-tt-trace-id")
        event = {"kind": "response", "call": kind, "url": _safe_url(item.get("url")), "status": status}
        if logid:
            event["logid"] = _trim(logid, 120)
        _record(event)
        if item.get("is_send_post"):
            state["send_response_seen"] = True
            state["send_receipt"] = {"call": kind, "httpStatus": status, "ok": False, "pendingBody": True, "logid": _trim(logid, 120), "url": _safe_url(item.get("url"))}
            logger.info("IM observer saw message send response for %s/%s status=%s logid=%s", account_name, target_name, status, _trim(logid, 80))

    async def fetch_body(request_id):
        item = pending.get(request_id) or {}
        kind = item.get("kind") or ""
        url = item.get("url") or ""
        response = item.get("response") or {}
        status = response.get("status")
        headers = response.get("headers") or {}
        logid = _header_value(headers, "x-tt-logid") or _header_value(headers, "x-tt-trace-log") or _header_value(headers, "x-tt-trace-id")
        try:
            body = await session.send("Network.getResponseBody", {"requestId": request_id})
            body_text = _decode_body(body)
            data = _parse_json_body(body_text)
            http_ok = isinstance(status, (int, float)) and 200 <= status < 300
            json_ok = _json_body_success(data)
            # Douyin answers /v1/message/send with a protobuf envelope, so a
            # *successful* send is routinely not valid JSON. Reading "we could
            # not parse this" as "the server refused" made those sends raise
            # and burn a long backoff even though the bubble had already
            # appeared in the conversation. An unparseable 2xx is now recorded
            # as unverified rather than rejected: it never counts as a refusal
            # unless a refusal code is actually present in the body.
            receipt_ok = bool(http_ok and json_ok is not False)
            receipt = {"call": kind, "httpStatus": status, "ok": receipt_ok, "jsonParsed": isinstance(data, dict), "logid": _trim(logid, 120), "url": _safe_url(url)}
            if json_ok is None:
                receipt["unverified"] = True
            receipt.update(_receipt_body_meta(data, body_text))
            if json_ok is not None:
                receipt["jsonOk"] = bool(json_ok)
            if item.get("is_send_post"):
                # A refusal code is the server's answer even when the envelope
                # is not JSON, so it has to reach the sender as a refusal
                # instead of an unreadable receipt.
                rejection = _extract_send_rejection(data, body_text)
                if rejection:
                    receipt["rejection"] = rejection
                    receipt["ok"] = False
            if not receipt["ok"]:
                reason_text = _extract_error_text(data, body_text)
                rejection = _receipt_rejection(receipt)
                if rejection:
                    code_text = f'{rejection["key"]}={rejection["value"]}'
                    reason_text = (
                        f"{code_text}; {reason_text}" if reason_text else code_text
                    )
                receipt["reason"] = _trim(reason_text, 300)
            if item.get("is_send_post"):
                state["send_receipt"] = receipt
                _record({"kind": "body", "call": kind, "status": status, "ok": receipt["ok"], "jsonParsed": receipt["jsonParsed"], "logid": receipt.get("logid", ""), "reason": receipt.get("reason", "")})
            elif kind == "mark_read":
                state["mark_read_calls"].append(receipt)
                _record({"kind": "body", "call": kind, "status": status, "ok": receipt["ok"]})
            elif kind == "identity_security_token":
                has_token = isinstance(data, dict) and bool((data.get("data") or {}).get("identity_security_token"))
                receipt["hasToken"] = has_token
                receipt.pop("reason", None)
                state["identity_security_token_calls"].append(receipt)
                _record({"kind": "body", "call": kind, "status": status, "ok": receipt["ok"], "hasToken": has_token})
            else:
                _record({"kind": "body", "call": kind, "status": status, "ok": receipt["ok"]})
        except Exception as exc:
            error = _trim(exc, 160)
            _record({"kind": "body_error", "call": kind, "url": _safe_url(url), "error": error})
            if item.get("is_send_post"):
                state["send_receipt"] = {"call": kind, "httpStatus": status, "ok": False, "logid": _trim(logid, 120), "url": _safe_url(url), "reason": f"response_body_unavailable: {error}"}
        finally:
            pending.pop(request_id, None)

    def on_loading_finished(params):
        request_id = params.get("requestId")
        if request_id in pending:
            asyncio.create_task(fetch_body(request_id))

    session.on("Network.requestWillBeSent", on_request)
    session.on("Network.responseReceived", on_response)
    session.on("Network.loadingFinished", on_loading_finished)

    async def summary(extra_wait_seconds=3):
        if extra_wait_seconds:
            await asyncio.sleep(extra_wait_seconds)
        try:
            await session.detach()
        except Exception:
            pass
        return dict(state)

    return summary

# 私信气泡的 DOM 在 2026-12 改版：旧版每行是 ``div[class*="box-item-"]``，
# 自己的消息带 ``is-me-``，文字在 ``<pre>`` 里；新版每行是
# ``messageMessageBox``，自己的消息内容节点带 ``MessageBoxContentisFromMe``，
# 文字在 ``TextMessageTextpureText``。两套都可能出现（灰度 / 缓存），所以这里
# 一次性把「自己发的消息」和「今天的分界」都认出来，两个调用方共用。
#
# 这段 JS 返回 {lastOwn, todayOwnTexts}：lastOwn 是最后一条有文字的自己消息
# （含位置，用来判断「是不是新出现的」），todayOwnTexts 是今天自己发过的文字。
_MESSAGE_DOM_JS = r"""() => {
    const visibleRect = (el) => {
        const r = el.getBoundingClientRect();
        return r.width > 0 && r.height > 0 ? r : null;
    };
    const textOf = (el) => String(el.innerText || "")
        .replace(/[\u200b\u200c\u200d\u2060\ufeff]/g, "")
        .trim();
    // 气泡容器里除了正文还有「已读 / 未读 / 送达」这行状态，它不是消息内容。
    const stripStatus = (text) => text
        .split("\n")
        .map((line) => line.trim())
        .filter((line) => line && !/^(已读|未读|送达|发送中)$/.test(line))
        .join("\n");
    const bubbleText = (el) => {
        // 新版纯文本节点最干净；找不到再退回容器并去掉状态行。
        const pure = el.querySelector(
            "[class*='TextMessageTextpureText'], [class*='bubbleTextContent']"
        );
        return stripStatus(textOf(pure || el));
    };

    // 表情消息（贴纸）没有文字，只有一个 img。会话列表预览里叫「[续火花]」，
    // 气泡里拿不到名字时统一记成「[表情]」，够用来区分「这是一条表情」。
    const emojiLabel = (el) => {
        const img = el.querySelector(
            "[class*='MessageItemEmoji'] img, img[class*='Emojiimage']"
        );
        if (!img) return "[表情]";
        const label = String(img.getAttribute("title") || img.getAttribute("alt") || "").trim();
        if (!label) return "[表情]";
        // 抖音自己的会话预览就是「[续火花]」这种写法，这里对齐它，好让
        // 「按文字找今天发过几条」的兜底逻辑对表情也成立。
        return label.startsWith("[") ? label : `[${label}]`;
    };
    const kindOf = (el) =>
        el.querySelector("[class*='MessageItemEmoji'], img[class*='Emojiimage']")
            ? "emoji"
            : "text";
    // 每条消息外层带 data-message-server-id，比「文字相同 + 位置变化」更硬：
    // 发第二条一模一样的表情时，文字和位置都可能撞上。
    const serverIdOf = (el) => {
        const holder = el.closest("[data-message-server-id]");
        return holder ? String(holder.getAttribute("data-message-server-id") || "") : "";
    };

    // ---- 自己发的消息 ----
    const own = [];
    for (const el of document.querySelectorAll("[class*='MessageBoxContentisFromMe']")) {
        const r = visibleRect(el);
        if (!r) continue;
        const kind = kindOf(el);
        own.push({
            el,
            r,
            kind,
            id: serverIdOf(el),
            text: kind === "emoji" ? emojiLabel(el) : bubbleText(el),
        });
    }
    if (!own.length) {
        for (const el of document.querySelectorAll("[class*='box-item-']")) {
            const cls = String(el.className || "");
            if (!cls.includes("is-me") || cls.includes("time-")) continue;
            const r = visibleRect(el);
            if (!r) continue;
            const pre = el.querySelector("pre, [class*='text-']");
            const kind = kindOf(el);
            own.push({
                el,
                r,
                kind,
                id: serverIdOf(el),
                text: kind === "emoji" ? emojiLabel(el) : textOf(pre || el),
            });
        }
    }

    // ---- 时间分隔 ----
    const times = [];
    for (const el of document.querySelectorAll("[class*='MessageBoxTime']")) {
        const r = visibleRect(el);
        if (r) times.push({ r, text: textOf(el) });
    }
    for (const el of document.querySelectorAll("[class*='box-item-']")) {
        if (!String(el.className || "").includes("time-")) continue;
        const r = visibleRect(el);
        if (r) times.push({ r, text: textOf(el) });
    }

    // 会话列表是 column-reverse（新消息在 DOM 最前、视觉最下），所以一律按
    // 视觉位置判断，不按 DOM 顺序：DOM 顺序在这里正好是反的。
    const bottomOf = (r) => r.top;
    const isNotToday = (label) =>
        /^(昨天|前天|星期|周[一二三四五六日]|20\d{2}-|\d{1,2}-\d{1,2})/.test(label);

    let boundaryTop = -Infinity;
    for (const item of times) {
        if (!item.text || !isNotToday(item.text)) continue;
        boundaryTop = Math.max(boundaryTop, bottomOf(item.r));
    }

    const todayOwnTexts = own
        .filter((item) => item.kind === "text" && item.text && bottomOf(item.r) > boundaryTop)
        .map((item) => item.text);

    const describe = (item) => ({
        text: item.text,
        kind: item.kind,
        id: item.id,
        centerX: item.r.left + item.r.width / 2,
        centerY: item.r.top + item.r.height / 2,
        top: item.r.top,
        bottom: item.r.bottom,
        right: item.r.right,
        className: String(item.el.className || "").slice(0, 240),
    });

    let lastOwn = null;
    let bestTop = -Infinity;
    for (const item of own) {
        if (item.kind !== "text" || !item.text) continue;
        if (bottomOf(item.r) <= bestTop) continue;
        bestTop = bottomOf(item.r);
        lastOwn = describe(item);
    }

    // 表情消息没有文字，进不了 lastOwn；确认表情发送只能靠它。
    let lastOwnAny = null;
    let bestAny = -Infinity;
    for (const item of own) {
        if (!item.id && !item.text) continue;
        if (bottomOf(item.r) <= bestAny) continue;
        bestAny = bottomOf(item.r);
        lastOwnAny = describe(item);
    }
    return { lastOwn, lastOwnAny, todayOwnTexts };
}"""


async def snapshot_last_own_message(page, chat_input=None):
    """最后一条「自己发的、有文字」的消息，带位置用于判断是否新出现。"""
    try:
        payload = await page.evaluate(_MESSAGE_DOM_JS) or {}
        return payload.get("lastOwn")
    except Exception as exc:
        logger.debug("Unable to snapshot last own message: %s", exc)
        return None


async def snapshot_last_own_message_any(page):
    """最后一条自己发的消息，表情消息也算。

    表情气泡没有文字，进不了 snapshot_last_own_message；确认表情是否发出去
    只能看这个，靠 data-message-server-id 判断是不是新的一条。
    """
    try:
        payload = await page.evaluate(_MESSAGE_DOM_JS) or {}
        return payload.get("lastOwnAny")
    except Exception as exc:
        logger.debug("Unable to snapshot last own message (any kind): %s", exc)
        return None


# ---- 表情 ----
# 新版私信的表情是「点一下就发出去」，不进输入框，也不经过 Enter。
# 面板结构（2026-12）：svg.messageMsgInputiconAction 打开
# .componentsemojiemojiPanel，里面每个表情是 .emojiEmojiItememojiItem，
# 名字在 .emojiEmojiItememojiItemDesc 里（续火花 / 比心 / 在干嘛 …）。
_EMOJI_TRIGGER_SELECTOR = "svg.messageMsgInputiconAction"
_EMOJI_PANEL_SELECTOR = ".componentsemojiemojiPanel"
_EMOJI_ITEM_SELECTOR = ".emojiEmojiItememojiItem"
_EMOJI_DESC_SELECTOR = ".emojiEmojiItememojiItemDesc"

# 面板里固定提供的 22 个表情（2026-12 抓的）。界面拿它做选择器；发送时不
# 校验这个表 —— 面板加了新表情，写 [名字] 一样能发出去。
CHAT_EMOJI_NAMES = (
    "续火花",
    "比心",
    "在干嘛",
    "甄嬛传",
    "笑死",
    "麻了",
    "躺平",
    "摇骰子",
    "猜拳",
    "开心",
    "嗨",
    "吹泡泡",
    "黑人问号",
    "早上好",
    "晚上好",
    "早点睡",
    "爱心",
    "便便",
    "戳一戳",
    "绝了",
    "已阅",
    "生日祝福",
)

_EMOJI_ITEM_JS = r"""(name) => {
    for (const item of document.querySelectorAll(".emojiEmojiItememojiItem")) {
        const desc = item.querySelector(".emojiEmojiItememojiItemDesc");
        const label = desc ? String(desc.textContent || "").trim() : "";
        if (!label || label !== name) continue;
        const r = item.getBoundingClientRect();
        if (r.width < 10 || r.height < 10) continue;
        return { x: r.x + r.width / 2, y: r.y + r.height / 2, label };
    }
    return null;
}"""

_EMOJI_NAMES_JS = r"""() => {
    const names = [];
    for (const desc of document.querySelectorAll(".emojiEmojiItememojiItemDesc")) {
        const label = String(desc.textContent || "").trim();
        if (label && !names.includes(label)) names.push(label);
    }
    return names;
}"""


def emoji_token_name(message):
    """消息整条就是一个 ``[名字]`` 时返回名字，否则返回空串。

    复用已有的方括号占位符语法（``[API]`` / ``[data]`` 同款），所以「发送内容」
    里直接写一行 ``[续火花]`` 就会改发对应的表情，不用额外配置。
    """
    match = _EMOJI_TOKEN_RE.match(_normalize_message_text(message))
    return match.group(1).strip() if match else ""


async def open_chat_emoji_panel(page, *, timeout_ms=10000):
    """点开表情面板，返回面板 locator。"""
    trigger = page.locator(_EMOJI_TRIGGER_SELECTOR).last
    await trigger.click(timeout=timeout_ms)
    panel = page.locator(_EMOJI_PANEL_SELECTOR).last
    await panel.wait_for(state="visible", timeout=timeout_ms)
    return panel


async def list_chat_emoji_names(page):
    try:
        return list(await page.evaluate(_EMOJI_NAMES_JS) or [])
    except Exception as exc:
        logger.debug("Unable to list chat emoji names: %s", exc)
        return []


async def send_chat_emoji(page, name, *, timeout_ms=10000):
    """点开面板并点中名为 ``name`` 的表情；点中即发送。"""
    await open_chat_emoji_panel(page, timeout_ms=timeout_ms)
    item = await page.evaluate(_EMOJI_ITEM_JS, name)
    if not item:
        names = await list_chat_emoji_names(page)
        raise RuntimeError(f"emoji {name!r} not found in panel; available={names}")
    await page.mouse.click(item["x"], item["y"])
    return item["label"]


async def confirm_emoji_sent(
    page,
    before_snapshot=None,
    before_indicator=None,
    *,
    timeout_seconds=12,
):
    """表情没有输入框可看，只能看「自己那边多了一条表情气泡」。"""
    before = before_snapshot or {}
    before_id = str(before.get("id") or "")
    before_signature = None
    if before:
        before_signature = (
            round(float(before.get("centerY") or 0), 1),
            round(float(before.get("right") or 0), 1),
        )
    if before_indicator is None:
        before_indicator = await _detect_send_failure_indicator(page)

    last_snapshot = None
    deadline = asyncio.get_running_loop().time() + timeout_seconds
    while True:
        await asyncio.sleep(1)
        indicator = await _detect_send_failure_indicator(page)
        if indicator and indicator != before_indicator:
            return False, f"send failure indicator detected: {indicator}"
        last_snapshot = await snapshot_last_own_message_any(page)
        if last_snapshot and str(last_snapshot.get("kind") or "") == "emoji":
            after_id = str(last_snapshot.get("id") or "")
            if before_id and after_id and after_id != before_id:
                return True, "new own emoji bubble (server id changed)"
            after_signature = (
                round(float(last_snapshot.get("centerY") or 0), 1),
                round(float(last_snapshot.get("right") or 0), 1),
            )
            if before_signature is None or after_signature != before_signature:
                return True, "new own emoji bubble appeared"
        if asyncio.get_running_loop().time() >= deadline:
            break
    return False, f"no new own emoji bubble was confirmed (last={last_snapshot})"


async def deliver_emoji_message(
    page,
    chat_input,
    emoji_name,
    *,
    before_snapshot=None,
    before_indicator=None,
    account_name="",
    target_name="",
):
    """发一个表情；面板里没有这个表情时退回发同名文字，别让续火花断掉。"""
    # 表情的基线要连表情消息一起算，所以单独取一次（调用方给的是纯文字基线，
    # 那条只用于下面的文字兜底）。
    before_any = await snapshot_last_own_message_any(page)
    try:
        sent_label = await send_chat_emoji(page, emoji_name)
    except Exception as exc:
        logger.warning(
            "Emoji %r unavailable for %s/%s (%s); falling back to plain text",
            emoji_name,
            account_name,
            target_name,
            exc,
        )
        try:
            await page.keyboard.press("Escape")
        except Exception:
            pass
        await type_into_chat(page, chat_input, emoji_name, expect=emoji_name)
        await chat_input.press("Enter")
        return await confirm_message_sent(
            page,
            chat_input,
            emoji_name,
            before_snapshot=before_snapshot,
            before_indicator=before_indicator,
        )
    logger.info(
        "Clicked emoji %r for %s/%s; waiting for the own bubble", sent_label, account_name, target_name
    )
    return await confirm_emoji_sent(
        page,
        before_snapshot=before_any,
        before_indicator=before_indicator,
    )


async def count_today_own_message_matches(page, target_text):
    """今天自己发出的气泡里，文字等于 ``target_text`` 的有几条。"""
    wanted = _normalize_message_text(target_text)
    if not wanted:
        return 0
    try:
        payload = await page.evaluate(_MESSAGE_DOM_JS) or {}
    except Exception:
        return 0
    return sum(
        1
        for text in payload.get("todayOwnTexts") or []
        if _normalize_message_text(text) == wanted
    )


async def count_visible_message_matches(page, message, chat_input=None):
    probe = _message_probe_text(message)
    if not probe:
        return 0

    locator = page.locator(f"text={probe}")
    try:
        count = await locator.count()
    except Exception:
        return 0

    input_box = None
    if chat_input is not None:
        try:
            input_box = await chat_input.bounding_box(timeout=1000)
        except Exception:
            input_box = None

    visible_count = 0
    for index in range(min(count, 200)):
        try:
            item = locator.nth(index)
            if not await item.is_visible(timeout=500):
                continue
            if await item.evaluate("(node) => Boolean(node.closest('[contenteditable=\"true\"]'))"):
                continue
            if input_box:
                box = await item.bounding_box(timeout=500)
                if not box:
                    continue
                center_x = box["x"] + box["width"] / 2
                center_y = box["y"] + box["height"] / 2
                in_chat_column = (
                    input_box["x"] - 80
                    <= center_x
                    <= input_box["x"] + input_box["width"] + 80
                )
                above_input = center_y < input_box["y"] + input_box["height"] + 80
                if not (in_chat_column and above_input):
                    continue
            visible_count += 1
        except Exception:
            continue
    return visible_count


async def send_followup_message(page, chat_input, message, account_name="", target_name=""):
    """「全部发送」时，给同一个目标补发后续消息。

    和主流程一样按页面裁决：输入 → 回车（或点表情）→ 确认气泡出现且输入框清空。
    失败只记日志，不推翻这一条目标的整体结果——第一条已经发出去了，
    后面补发失败不该把它算成失败。
    """
    text = str(message or "").strip()
    if not text:
        return False
    try:
        before = await snapshot_last_own_message(page, chat_input=chat_input)
        before_indicator = await _detect_send_failure_indicator(page)
        emoji_name = emoji_token_name(text)
        if emoji_name:
            ok, detail = await deliver_emoji_message(
                page,
                chat_input,
                emoji_name,
                before_snapshot=before,
                before_indicator=before_indicator,
                account_name=account_name,
                target_name=target_name,
            )
        else:
            lines = text.split("\n")
            typed = []
            for index, line in enumerate(lines):
                typed.append(line)
                await type_into_chat(
                    page,
                    chat_input,
                    line,
                    append=index > 0,
                    expect="\n".join(typed),
                )
                if index < len(lines) - 1:
                    await chat_input.press("Shift+Enter")
            await chat_input.press("Enter")
            ok, detail = await confirm_message_sent(
                page,
                chat_input,
                text,
                before_snapshot=before,
                before_indicator=before_indicator,
            )
        if not ok:
            logger.warning(
                "Follow-up message failed for %s/%s: %s", account_name, target_name, detail
            )
        return bool(ok)
    except Exception as exc:  # noqa: BLE001 - 补发失败不影响主结果
        logger.warning("Follow-up message error for %s/%s: %s", account_name, target_name, exc)
        return False


async def confirm_message_sent(page, chat_input, message, before_snapshot=None, before_indicator=None):
    expected_message = _normalize_message_text(message)
    before_signature = None
    if before_snapshot:
        before_signature = (
            before_snapshot.get("text"),
            round(float(before_snapshot.get("centerY") or 0), 1),
            round(float(before_snapshot.get("right") or 0), 1),
        )
    # Record how many times the target text already appears today so we can
    # detect a *new* occurrence even if the last-own-message slot was taken by
    # a manual send from the user's phone.
    before_count = await count_today_own_message_matches(page, expected_message)
    # Baseline the page-wide send-failure indicator *before* judging this
    # attempt. The indicator scan covers the whole page, so a failure marker
    # left over from an earlier attempt in the same conversation (or anywhere
    # else in the DOM) would otherwise veto the bubble and count evidence of a
    # send the server actually accepted. Only an indicator that is new or
    # changed after the send is treated as evidence about *this* message.
    if before_indicator is None:
        before_indicator = await _detect_send_failure_indicator(page)

    last_input_text = ""
    last_snapshot = None
    # 12 秒而不是 8 秒：把「页面渲染慢」和「消息没发出去」区分开。误判失败会触发
    # 重发，重复消息比多等 4 秒难收拾得多。
    deadline = asyncio.get_running_loop().time() + 12
    while True:
        await asyncio.sleep(1)
        # 归一化后再判断「输入框是否空了」：编辑器发完消息仍会留一个 U+200B
        # 占位，raw 值永远非空，原来的 `not last_input_text` 会一直为 False，
        # 于是消息明明发出去了也被判成未确认。
        last_input_text = _normalize_message_text(await read_chat_input_text(chat_input))
        # Fail fast if the page shows a send-failure indicator (red exclamation,
        # retry button, or explicit failure text) before we even check the
        # bubble — but only when it is new or changed relative to the
        # pre-send baseline; an unchanged one is a leftover.
        failure_indicator = await _detect_send_failure_indicator(page)
        if failure_indicator and failure_indicator != before_indicator:
            return False, f"send failure indicator detected: {failure_indicator}"
        last_snapshot = await snapshot_last_own_message(page, chat_input=chat_input)
        last_signature = None
        if last_snapshot:
            last_signature = (
                last_snapshot.get("text"),
                round(float(last_snapshot.get("centerY") or 0), 1),
                round(float(last_snapshot.get("right") or 0), 1),
            )
        if (
            not last_input_text
            and last_snapshot
            and _normalize_message_text(last_snapshot.get("text")) == expected_message
            and last_signature != before_signature
        ):
            return (
                True,
                "last own message matches sent text; chat input cleared",
            )
        # Count fallback: even if the last own bubble is not our message (e.g.
        # the user sent something else from their phone), a new occurrence of
        # the target text today means our send went through.
        if (
            not last_input_text
            and not last_snapshot
        ):
            after_count = await count_today_own_message_matches(page, expected_message)
            if after_count > before_count:
                return (
                    True,
                    "count fallback: new own message with target text appeared today",
                )
        if asyncio.get_running_loop().time() >= deadline:
            break

    if last_input_text:
        return False, f"chat input still contains: {last_input_text!r}"
    # Final count fallback before giving up.
    after_count = await count_today_own_message_matches(page, expected_message)
    if after_count > before_count:
        return (
            True,
            "count fallback at deadline: new own message with target text appeared today",
        )
    if last_snapshot:
        return False, (
            "last own message did not match sent text: "
            f"expected={expected_message!r} actual={last_snapshot.get('text')!r}"
        )
    return (
        False,
        "chat input cleared but no new own message bubble was confirmed",
    )


async def find_visible_spark_message_candidate(page, chat_input=None, candidates=None):
    messages = []
    for candidate in candidates or build_message_candidates():
        probe = _message_probe_text(candidate)
        if probe and probe not in messages:
            messages.append(probe)

    for candidate in messages:
        try:
            if await count_visible_message_matches(page, candidate, chat_input=chat_input) > 0:
                return candidate
        except Exception:
            continue
    return ""


def _json_body_success(data):
    if not isinstance(data, dict):
        return None

    candidates = []
    pending = [data]
    while pending:
        candidate = pending.pop(0)
        if isinstance(candidate, dict):
            candidates.append(candidate)
            for value in candidate.values():
                if isinstance(value, (dict, list)):
                    pending.append(value)
        elif isinstance(candidate, list):
            pending.extend(
                value
                for value in candidate
                if isinstance(value, (dict, list))
            )

    code_seen = False
    code_success = True
    error_seen = False
    for candidate in candidates:
        for key in ("status_code", "err_no", "errno", "error_code", "code"):
            if key in candidate:
                code_seen = True
                if candidate.get(key) not in (0, "0"):
                    code_success = False
        message = str(
            candidate.get("message")
            or candidate.get("status_msg")
            or ""
        ).lower()
        if message and message not in ("success", "ok"):
            error_seen = True
        for key in ("error", "error_msg", "err_msg"):
            if candidate.get(key):
                error_seen = True

    if code_seen:
        return code_success and not error_seen
    if error_seen:
        return False
    return None


# Response keys whose non-zero value means the server refused this message.
# Deliberately narrow: generic metadata such as ``msg_type`` and free-form
# fields such as ``decision_type`` are not refusal evidence, and neither is the
# message text the operator asked us to send.
SEND_REJECTION_CODE_KEYS = (
    "status_code",
    "err_no",
    "errno",
    "error_code",
    "check_code",
    "raw_check_code",
)

_SEND_REJECTION_PATTERNS = tuple(
    (key, re.compile(rf'"{re.escape(key)}"\s*:\s*(-?\d+)'))
    for key in SEND_REJECTION_CODE_KEYS
)


def _coerce_rejection_code(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and re.fullmatch(r"-?\d+", value.strip()):
        return int(value.strip())
    return None


def _rejection_from_json(data):
    """First non-zero refusal code inside a parsed response body."""
    pending = [data]
    while pending:
        candidate = pending.pop(0)
        if isinstance(candidate, dict):
            for key in SEND_REJECTION_CODE_KEYS:
                if key not in candidate:
                    continue
                code = _coerce_rejection_code(candidate.get(key))
                if code:
                    return {"key": key, "value": code, "source": "json"}
            pending.extend(
                value
                for value in candidate.values()
                if isinstance(value, (dict, list))
            )
        elif isinstance(candidate, list):
            pending.extend(
                value for value in candidate if isinstance(value, (dict, list))
            )
    return None


def _rejection_from_raw_text(body_text):
    """First non-zero refusal code inside a body we could not parse as JSON.

    Douyin answers ``message_send`` with protobuf-wrapped JSON, so the refusal
    code is visible in the raw bytes long before any JSON parser sees it. Only
    the quoted JSON form counts: free text that happens to mention a code, such
    as the message we just tried to send, is not refusal evidence.
    """
    text = str(body_text or "")
    if not text:
        return None
    for key, pattern in _SEND_REJECTION_PATTERNS:
        match = pattern.search(text)
        if not match:
            continue
        code = _coerce_rejection_code(match.group(1))
        if code:
            return {"key": key, "value": code, "source": "raw"}
    return None


def _extract_send_rejection(data, body_text):
    """Refusal evidence from a ``message_send`` response, or ``None``.

    Only a non-zero value on a known code field counts. A response we cannot
    parse and that carries no such field stays unknown: it is neither evidence
    of a refusal nor evidence of acceptance.
    """
    if isinstance(data, dict):
        # A body we could parse is authoritative: read its fields, never scan
        # its text, so a string value cannot masquerade as a refusal code.
        return _rejection_from_json(data)
    return _rejection_from_raw_text(body_text)


def _receipt_rejection(receipt):
    """Refusal recorded on a send receipt, if the observer found one."""
    if not isinstance(receipt, dict):
        return None
    rejection = receipt.get("rejection")
    return dict(rejection) if isinstance(rejection, dict) else None


def _should_persist_recovered_browser_evidence(sent_ok, error):
    """Whether the page bubble may stand in for the server's answer.

    A refusal is an explicit answer, so the page must not rewrite it as sent.
    An unreadable or unknown response keeps the existing fallback: the bubble
    is the only evidence available and the attempt is recorded as unverified.
    """
    if isinstance(error, BrowserSendRejected) or _receipt_rejection(
        getattr(error, "receipt", None)
    ):
        return False
    return bool(sent_ok)


async def detect_message_already_sent(page, chat_input, message, before_snapshot=None):
    try:
        if chat_input is not None:
            sent_ok, detail = await confirm_message_sent(
                page,
                chat_input,
                message,
                before_snapshot=before_snapshot,
            )
            if sent_ok:
                return True, detail
    except Exception:
        pass

    return False, ""


def classify_browser_failure(stage, exc):
    if isinstance(exc, BrowserSendRejected):
        # The server answered with a refusal code: that is a decision about this
        # message, not a transport hiccup worth retrying within the day.
        return "send_rejected"
    detail = str(exc or "")
    lowered = detail.lower()

    if "friend_list_unavailable" in lowered:
        return "friend_list_unavailable"
    if "friend_list_incomplete" in lowered:
        return "friend_list_incomplete"
    if "login_required" in lowered:
        return "login_required"
    if any(token in detail for token in LOGIN_REQUIRED_TEXTS):
        return "login_required"
    if "page crashed" in lowered or "target page, context or browser has been closed" in lowered:
        return "page_crashed"
    if "timeout" in lowered:
        if stage in {"open_creator_home", "open_chat_page"}:
            return "navigation_timeout"
        if stage == "locate_chat_input":
            return "chat_input_timeout"
        if stage == "friend_list":
            return "friend_list_timeout"
        return "timeout"
    if "unable to locate chat input" in lowered:
        return "chat_input_not_found"
    if "could not find the friend list scroll container" in lowered:
        return "friend_list_container_missing"
    if "chat input still contains" in lowered or "visible message count did not increase" in lowered:
        return "send_unconfirmed"
    if "missing targets" in lowered:
        return "friend_not_found"
    if stage in {"open_creator_home", "open_chat_page"}:
        return "navigation_failed"
    return "unknown"


class FriendListUnavailableError(RuntimeError):
    pass


class FriendListIncompleteError(RuntimeError):
    pass


class BrowserSendRejected(RuntimeError):
    """``message_send`` answered with an explicit refusal code.

    Carries the code so the failure record and the run report show which field
    refused the message instead of a generic "receipt rejected".
    """

    def __init__(self, message, rejection=None):
        super().__init__(message)
        self.rejection = dict(rejection or {})


ACCOUNT_LEVEL_FAILURE_CATEGORIES = {
    "login_required",
    "friend_list_unavailable",
    "friend_list_timeout",
    "friend_list_incomplete",
    "friend_list_container_missing",
    "navigation_timeout",
    "navigation_failed",
    "page_crashed",
}


TEMPORARY_ACCOUNT_FAILURE_CATEGORIES = {
    "friend_list_unavailable",
    "friend_list_timeout",
    "friend_list_incomplete",
    "friend_list_container_missing",
    "navigation_timeout",
    "navigation_failed",
    "page_crashed",
    "protocol_sender_failed",
    "timeout",
}


def _is_account_level_failure_category(category):
    return category in ACCOUNT_LEVEL_FAILURE_CATEGORIES


def _target_display_name(target):
    if isinstance(target, dict):
        for key in ("name", "displayName", "nickname", "username", "unique_id", "uid"):
            value = str(target.get(key) or "").strip()
            if value:
                return value
        return ""
    return str(target or "").strip()


def _build_normalized_target_map(targets):
    normalized_targets = {}
    for target in targets or []:
        display_name = _target_display_name(target)
        normalized_name = _normalize_target_name(display_name)
        if normalized_name:
            normalized_targets[normalized_name] = display_name
    return normalized_targets


def _normalized_target_order(targets):
    ordered = []
    seen = set()
    for target in targets or []:
        normalized_name = _normalize_target_name(_target_display_name(target))
        if normalized_name and normalized_name not in seen:
            seen.add(normalized_name)
            ordered.append(normalized_name)
    return ordered


async def _locator_count_with_timeout(locator, account_name, stage, label, timeout_seconds=3):
    try:
        return await asyncio.wait_for(locator.count(), timeout=timeout_seconds)
    except asyncio.TimeoutError:
        logger.warning(
            "Account %s locator count timed out at %s label=%s after %ss",
            account_name,
            stage,
            label,
            timeout_seconds,
        )
        return None


async def _first_non_empty_locator(page, selectors):
    fallback = ("", None)
    for selector in selectors:
        locator = page.locator(selector)
        count = await _locator_count_with_timeout(
            locator,
            "unknown",
            "first_non_empty_locator",
            selector,
        )
        if not count:
            continue
        for index in range(min(count, 5)):
            item = locator.nth(index)
            try:
                if await item.is_visible(timeout=500):
                    return selector, locator
            except Exception:
                continue
        # 旧版界面的虚拟列表会把节点标成 detached，is_visible 直接抛错。
        # 只要选择器确实匹配到了元素，就认它是"有行"，别让整轮发送因此失败。
        if fallback[1] is None:
            fallback = (selector, locator)
    return fallback


async def _selector_visible(page, selectors):
    for selector in selectors:
        locator = page.locator(selector).first
        try:
            count = await _locator_count_with_timeout(
                locator,
                "unknown",
                "selector_visible",
                selector,
            )
            if count and await locator.is_visible(timeout=500):
                return selector
        except Exception:
            continue
    return ""


async def _click_first_visible_locator(candidates, account_name, stage):
    last_error = None
    for label, locator in candidates:
        try:
            count = await _locator_count_with_timeout(
                locator,
                account_name,
                stage,
                label,
            )
            count = min(count or 0, 5)
        except Exception as exc:
            last_error = exc
            continue

        for index in range(count):
            item = locator.nth(index)
            try:
                if not await item.is_visible(timeout=800):
                    continue
                await item.click(timeout=3000)
                logger.info("Account %s clicked %s at %s", account_name, label, stage)
                return True
            except Exception as exc:
                last_error = exc
                continue
    if last_error:
        logger.debug("Account %s could not click a visible locator at %s: %s", account_name, stage, last_error)
    return False


async def _open_friends_tab(page, account_name, fallback_selector, target_selectors):
    await _dismiss_non_login_dialogs(page, account_name, "before_open_friends_tab")

    # 即使列表已可见也要确认当前不是群/全部：新版「全部」把群会话混进好友行，
    # 会把群昵称写进好友索引。
    active_labels = await active_chat_tab_labels(page)
    on_friend_tab = bool(active_labels) and not any(
        label in active_labels for label in NON_FRIEND_TAB_LABELS
    )
    if on_friend_tab:
        _, existing_locator = await _first_non_empty_locator(page, target_selectors)
        if existing_locator:
            logger.info("Account %s friend list is already visible before tab click", account_name)
            return "already_visible"
        logger.info("Account %s friend filter/tab already active, waiting for rows", account_name)

    # 旧版靠「朋友私信」tab，新版（2026-11 改版）顶部是
    # 「全部/粉丝/互关/群聊」筛选标签。按 FRIEND_TAB_LABELS 的优先级点，
    # 旧逻辑把「互关」当 tab 点中后行选择器仍只认旧类名，列表就绪判定永远失败。
    clicked = await click_chat_tab(page, FRIEND_TAB_LABELS)
    if clicked:
        logger.info("Account %s clicked friend filter/tab at open_friends_tab", account_name)
        await asyncio.sleep(2)
        return "clicked"

    # 兼容尚未渲染出标签栏的慢加载：等任意会话行或标签挂载后再点一次。
    for _ in range(30):
        _, wait_locator = await _first_non_empty_locator(
            page, tuple(target_selectors) + CHAT_TAB_SELECTORS
        )
        if wait_locator:
            break
        await asyncio.sleep(1)
    if await click_chat_tab(page, FRIEND_TAB_LABELS):
        logger.info("Account %s clicked friend filter/tab after wait", account_name)
        await asyncio.sleep(2)
        return "fallback_wait_clicked"

    raise FriendListUnavailableError(
        f"friend_list_unavailable for {account_name}: no friend tab or filter matched"
    )


async def _reopen_friend_chat_page(page, account_name):
    logger.warning(
        "Account %s friend list did not become visible within 60s; reopening chat page once",
        account_name,
    )
    await _dismiss_non_login_dialogs(page, account_name, "before_reopen_chat_page")
    try:
        await page.reload(wait_until="load", timeout=120000)
        await asyncio.sleep(2)
    except Exception as exc:
        logger.warning("Account %s reload before reopen chat page failed: %s", account_name, exc)

    await retry_operation(
        "reopen chat page after friend list wait",
        page.goto,
        retries=2,
        delay=5,
        url=CREATOR_CHAT_URL,
    )
    await asyncio.sleep(3)
    await ensure_not_login_required(page, account_name, "reopen_chat_page")
    await _dismiss_non_login_dialogs(page, account_name, "after_reopen_chat_page")


async def _click_friend_row(page, element, target_name=""):
    """点开一个好友会话。优先按昵称重新定位，避免用到已经 detached 的元素。

    旧版界面（semi-* 那套）是虚拟列表，扫描时拿到的 element 往往已经失效；
    直接点它会静默失败，后面就找不到输入框。按昵称重新查一次最稳。
    """
    clicked = False
    if target_name:
        for selector in (
            f'#sub-app li.semi-list-item:has-text("{target_name}")',
            f'#sub-app li:has-text("{target_name}")',
            f'#sub-app [role="list-item"]:has-text("{target_name}")',
        ):
            try:
                row = page.locator(selector).first
                if await row.count() == 0:
                    continue
                await row.scroll_into_view_if_needed(timeout=2000)
                await row.click(timeout=6000)
                clicked = True
                break
            except Exception:
                continue

    if not clicked:
        try:
            await element.scroll_into_view_if_needed(timeout=2000)
            await element.click(timeout=6000)
            clicked = True
        except Exception:
            try:
                box = await element.bounding_box()
                if box:
                    await page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
                    clicked = True
            except Exception:
                pass

    if not clicked:
        return False

    # 确认会话真的打开了（输入框出现）
    for _ in range(16):
        try:
            if await page.locator("div[class*='chat-input'][contenteditable='true']").count() > 0:
                return True
        except Exception:
            pass
        await asyncio.sleep(0.5)
    return False


async def _first_locator_with_rows(page, selectors):
    """不要求"可见"，只要选择器能匹配到元素就认。

    旧版私信界面的虚拟列表会在渲染/滚动时把节点标记 detached，
    ``is_visible`` 直接抛错，于是"明明有 30 多个好友"也会被判成好友列表不可用。
    """
    for selector in selectors:
        try:
            locator = page.locator(selector)
            if await locator.count() > 0:
                return selector, locator
        except Exception:
            continue
    return "", None


async def _wait_for_friend_list_ready(
    page,
    account_name,
    target_selectors,
    no_more_selectors,
    loading_selectors,
    timeout_seconds=120,
    empty_grace_seconds=45,
):
    started_at = asyncio.get_running_loop().time()
    last_loading_seen_at = None
    last_dialog_dismissed_at = None
    while True:
        dismissed_count = await _dismiss_non_login_dialogs(page, account_name, "friend_list_ready")
        if dismissed_count:
            last_dialog_dismissed_at = asyncio.get_running_loop().time()

        selector, locator = await _first_non_empty_locator(page, target_selectors)
        if locator:
            logger.debug("Account %s friend list ready via selector %s", account_name, selector)
            return selector, locator

        # 旧版界面兜底：可见性判定失败但确实有行
        selector, locator = await _first_locator_with_rows(page, target_selectors)
        if locator:
            logger.info(
                "Account %s friend list ready via lenient match %s (visibility check skipped)",
                account_name,
                selector,
            )
            return selector, locator

        is_login_required, login_detail = await _page_has_login_required_prompt(page)
        if is_login_required:
            raise RuntimeError(f"login_required at friend_list for {account_name}: {login_detail}")

        no_more_selector = await _selector_visible(page, no_more_selectors)
        if no_more_selector:
            elapsed = asyncio.get_running_loop().time() - started_at
            if elapsed > empty_grace_seconds:
                raise FriendListUnavailableError(
                    f"friend_list_unavailable for {account_name}: no friend entries visible; "
                    f"empty/end selector {no_more_selector} is visible after {empty_grace_seconds}s"
                )
            logger.debug(
                "Account %s saw empty/end selector %s after %.1fs; waiting within grace window",
                account_name,
                no_more_selector,
                elapsed,
            )

        loading_selector = await _selector_visible(page, loading_selectors)
        if loading_selector:
            last_loading_seen_at = asyncio.get_running_loop().time()
            logger.debug("Account %s waiting for friend list loading selector %s", account_name, loading_selector)

        elapsed = asyncio.get_running_loop().time() - started_at
        if elapsed > timeout_seconds:
            loading_note = ""
            if last_loading_seen_at:
                loading_note = f"; loading was visible {elapsed - last_loading_seen_at:.1f}s ago"
            if last_dialog_dismissed_at:
                loading_note += f"; dialog was dismissed {elapsed - (last_dialog_dismissed_at - started_at):.1f}s ago"
            raise FriendListUnavailableError(
                f"friend_list_unavailable for {account_name}: no friend entries became visible "
                f"within {timeout_seconds}s{loading_note}"
            )

        await asyncio.sleep(1)


async def _extract_friend_display_name(element):
    # 新版行里 class 恰为 conversationConversationItemtitle 的节点才是纯昵称；
    # 外层 *titleWrapper 还含续火花天数和最后消息时间，不能当名字。
    name = await conversation_row_name(element)
    if name:
        return name

    for selector in (
        """xpath=.//span[contains(@class, "item-header-name-")]""",
        """xpath=.//*[contains(@class, "item-header-name-")]""",
    ):
        locator = element.locator(selector).first
        try:
            if await locator.count() > 0:
                text = (await locator.inner_text(timeout=1000)).strip()
                if text:
                    return text
        except Exception:
            continue

    # A chat row also renders the last message and its timestamp, so the row's
    # first text line is not the nickname. Without a nickname node this row is
    # not a friend entry, and guessing here wrote "16:23" into the send index.
    return ""


async def _extract_friend_stable_keys(element):
    stable_keys = set()
    attrs = (
        "data-e2e",
        "data-id",
        "data-user-id",
        "data-conversation-id",
        "data-sec-uid",
        "href",
        "aria-label",
        "title",
    )
    # 新版所有行共用 data-e2e="conversation-item"，对区分好友没有价值，
    # 却会让所有好友拿到同一个 stable key，必须跳过。
    generic_values = {"conversation-item"}
    for attr in attrs:
        try:
            value = await element.get_attribute(attr)
        except Exception:
            value = None
        value = str(value or "").strip()
        if value and value not in generic_values:
            stable_keys.add(f"{attr}:{value[:240]}")

    try:
        links = await element.locator("xpath=.//a[@href]").all()
    except Exception:
        links = []
    for link in links[:3]:
        try:
            href = await link.get_attribute("href")
        except Exception:
            href = None
        if href:
            stable_keys.add(f"href:{str(href).strip()[:240]}")

    # 新版行没有 a[href]，但头像 img 的 src 含平台用户标识，可作稳定键。
    try:
        avatars = await element.locator("img[src]").all()
    except Exception:
        avatars = []
    for avatar in avatars[:1]:
        try:
            src = await avatar.get_attribute("src")
        except Exception:
            src = None
        if src:
            stable_keys.add(f"avatar:{str(src).strip()[:240]}")

    return sorted(stable_keys)


async def _extract_friend_record(element):
    display_name = await _extract_friend_display_name(element)
    normalized_name = _normalize_target_name(display_name)
    if not normalized_name:
        return None
    return {
        "visibleName": display_name,
        "normalizedName": normalized_name,
        "stableKeys": await _extract_friend_stable_keys(element),
    }


async def _first_scrollable_friends_element(page, selectors):
    # Douyin renders zero-height grids next to the real list, so taking the
    # first match made every scroll a no-op; the shared probe skips those.
    return await first_scrollable_element(page, selectors)


async def scroll_and_select_user(
    page,
    user,
    account_name,
    targets,
    friend_scan_config=None,
    index_targets=None,
    uid_collector=None,
):
    friends_tab_selector = FRIEND_TAB_LABELS[0]
    # 新版会话行是 div[data-e2e="conversation-item"]，旧版才是 li.semi-list-item。
    target_selectors = CONVERSATION_ROW_SELECTORS + (
        'xpath=//*[@id="sub-app"]/div/div[1]/div[2]/div[2]'
        '//div[contains(@class, "semi-list-item-body")]',
        'xpath=//*[@id="sub-app"]//div[contains(@class, "semi-list-item-body") and .//span[contains(@class, "item-header-name-")]]',
    )
    scrollable_friends_selectors = CONVERSATION_SCROLL_SELECTORS + (
        'xpath=//*[@id="sub-app"]/div/div[1]/div[2]/div[2]/div/div/div[3]/div/div/div/ul/div',
        'xpath=//*[@id="sub-app"]//ul/div',
        'xpath=//*[@id="sub-app"]//div[contains(@class, "semi-list")]//ul/..',
    )
    no_more_selectors = (
        'xpath=//div[contains(@class, "no-more-tip-ftdJnu")]',
        'xpath=//*[@id="sub-app"]//*[contains(text(), "没有更多") or contains(text(), "暂无")]',
    )
    loading_selectors = (
        'xpath=//div[contains(@class, "semi-spin")]',
        'xpath=//*[@id="sub-app"]//*[contains(@class, "loading") or contains(@class, "Loading")]',
    )
    friend_scan_config = friend_scan_config or _normalize_friend_list_scan_config({})
    max_scan_seconds = friend_scan_config["maxScanSeconds"]
    idle_scan_seconds = friend_scan_config["idleScanSeconds"]
    scroll_step_px = friend_scan_config["scrollStepPx"]
    scroll_delay_seconds = friend_scan_config["scrollDelaySeconds"]
    ready_timeout_seconds = 60
    empty_grace_seconds = 30

    ready_errors = []
    active_target_selector = ""
    for ready_attempt in range(2):
        logger.debug("Account %s is opening the friends tab attempt=%s", account_name, ready_attempt + 1)
        await _open_friends_tab(page, account_name, friends_tab_selector, target_selectors)

        try:
            active_target_selector, _ = await _wait_for_friend_list_ready(
                page,
                account_name,
                target_selectors,
                no_more_selectors,
                loading_selectors,
                timeout_seconds=ready_timeout_seconds,
                empty_grace_seconds=empty_grace_seconds,
            )
            break
        except FriendListUnavailableError as exc:
            ready_errors.append(str(exc))
            if ready_attempt == 0:
                await _reopen_friend_chat_page(page, account_name)
                continue
            raise FriendListUnavailableError(
                f"friend_list_unavailable for {account_name}: no friend entries after "
                f"two {ready_timeout_seconds}s waits; first={ready_errors[0]}; second={ready_errors[-1]}"
            ) from exc

    await asyncio.sleep(2)

    normalized_targets = _build_normalized_target_map(targets)
    target_order = _normalized_target_order(targets)
    normalized_index_targets = _build_normalized_target_map(index_targets or targets)
    found_usernames = set()
    remaining_targets = set(normalized_targets)
    missing_delivery_targets = set()
    remaining_index_targets = set(normalized_index_targets)
    friend_index = {}
    scan_started_at = asyncio.get_running_loop().time()
    last_new_friend_at = scan_started_at
    logger.debug(
        "Account %s friend list scan config maxScanSeconds=%s idleScanSeconds=%s scrollStepPx=%s scrollDelaySeconds=%s readyTimeoutSeconds=%s emptyGraceSeconds=%s",
        account_name,
        max_scan_seconds,
        idle_scan_seconds,
        scroll_step_px,
        scroll_delay_seconds,
        ready_timeout_seconds,
        empty_grace_seconds,
    )

    def missing_target_names():
        return sorted(
            normalized_targets[item]
            for item in (remaining_targets | missing_delivery_targets)
        )

    def missing_index_target_names():
        return sorted(normalized_index_targets[item] for item in remaining_index_targets)

    def apply_target_rename(old_name, new_name):
        """Point this scan (and the caller's lists) at a followed rename."""
        old_key = _normalize_target_name(old_name)
        new_key = _normalize_target_name(new_name)
        if not old_key or not new_key or old_key == new_key:
            return
        lists = [targets]
        if index_targets is not None and index_targets is not targets:
            lists.append(index_targets)
        user_targets = user.get("targets")
        if isinstance(user_targets, list) and all(
            user_targets is not item for item in lists
        ):
            lists.append(user_targets)
        for items in lists:
            for position, item in enumerate(items):
                if isinstance(item, str) and _normalize_target_name(item) == old_key:
                    items[position] = new_name
        for mapping, remaining in (
            (normalized_targets, remaining_targets),
            (normalized_index_targets, remaining_index_targets),
        ):
            if old_key not in mapping:
                continue
            mapping.pop(old_key, None)
            mapping[new_key] = new_name
            was_pending = old_key in remaining or (
                mapping is normalized_targets and old_key in missing_delivery_targets
            )
            remaining.discard(old_key)
            if mapping is normalized_targets:
                missing_delivery_targets.discard(old_key)
            if was_pending and not (
                mapping is normalized_index_targets and new_key in found_usernames
            ):
                remaining.add(new_key)
        target_order[:] = [new_key if item == old_key else item for item in target_order]

    uid_state = {"version": -1}

    def follow_uid_renames(*, scan_complete=False, final=False):
        """Reconcile targets with the uids the page reported so far."""
        if uid_collector is None:
            return
        if not final and uid_collector.version == uid_state["version"]:
            return
        uid_state["version"] = uid_collector.version
        entries = uid_collector.entries()
        if not entries and not final:
            return
        try:
            result = friend_identity.persist_identity_scan(
                user,
                entries,
                scan_complete=scan_complete,
                scanned_names=sorted(found_usernames),
                allow_partial_rename=True,
                max_follow_per_day=1,
            )
        except Exception:
            logger.warning(
                "Account %s friend uid reconcile failed; continuing by nickname",
                account_name,
                exc_info=True,
            )
            return
        for item in (result or {}).get("renamed") or []:
            apply_target_rename(item["oldName"], item["newName"])
            logger.info(
                "Account %s follows renamed target %s -> %s for this run",
                account_name,
                item["oldName"],
                item["newName"],
            )

    async def persist_index(scan_complete, *, reached_end=False):
        _persist_friend_index(
            user,
            friend_index,
            datetime.now(timezone.utc).isoformat(timespec="seconds"),
            scan_complete=scan_complete,
            missing_targets=missing_index_target_names(),
        )
        if uid_collector is not None:
            await uid_collector.drain(timeout=3)
            # Only a scan that reached the list end may conclude "missing";
            # stopping once every target was found is not a full list read.
            follow_uid_renames(scan_complete=reached_end, final=True)

    _, initial_scroll_element = await _first_scrollable_friends_element(
        page,
        scrollable_friends_selectors,
    )
    if initial_scroll_element:
        await page.evaluate(
            "(element) => { element.scrollTop = 0; }",
            initial_scroll_element,
        )
        await asyncio.sleep(min(scroll_delay_seconds, 1))

    if uid_collector is not None:
        # The friends tab load already triggered the page's own user_detail
        # request; use it to follow renames before selecting anyone by name.
        await uid_collector.drain(timeout=3)

    while True:
        follow_uid_renames()
        now_monotonic = asyncio.get_running_loop().time()
        if now_monotonic - scan_started_at > max_scan_seconds:
            await persist_index(False)
            logger.warning(
                "Account %s friend list scan timed out after %ss. Missing delivery targets: %s; missing indexed targets=%s; scannedFriends=%s",
                account_name,
                max_scan_seconds,
                missing_target_names(),
                missing_index_target_names(),
                len(found_usernames),
            )
            raise FriendListIncompleteError(
                f"friend_list_incomplete for {account_name}: scan timed out after {max_scan_seconds}s; "
                f"missingTargets={missing_target_names()}; scannedFriends={len(found_usernames)}"
            )

        await _dismiss_non_login_dialogs(page, account_name, "friend_list_scan")
        selector, target_locator = await _first_non_empty_locator(page, (active_target_selector,) + tuple(target_selectors))
        if not target_locator:
            active_target_selector, _ = await _wait_for_friend_list_ready(
                page,
                account_name,
                target_selectors,
                no_more_selectors,
                loading_selectors,
                timeout_seconds=30,
                empty_grace_seconds=15,
            )
            continue
        target_elements = await target_locator.all()
        clicked_delivery_target = False
        next_target_key = next(
            (item for item in target_order if item in remaining_targets),
            None,
        )

        for element in target_elements:
            friend_record = await _extract_friend_record(element)
            if not friend_record:
                continue

            target_name = friend_record["visibleName"]
            normalized_target_name = friend_record["normalizedName"]
            if not normalized_target_name:
                continue

            if normalized_target_name not in found_usernames:
                found_usernames.add(normalized_target_name)
                friend_index[normalized_target_name] = friend_record
                remaining_index_targets.discard(normalized_target_name)
                last_new_friend_at = asyncio.get_running_loop().time()
                logger.debug("Account %s found friend entry %s", account_name, target_name)

            matched_target_name = normalized_targets.get(normalized_target_name)
            if matched_target_name and normalized_target_name in remaining_targets:
                if normalized_target_name != next_target_key:
                    continue
                if not await _click_friend_row(page, element, target_name):
                    logger.warning(
                        "Account %s could not click friend row %s; skipping", account_name, target_name
                    )
                    continue
                logger.info("Account %s selected target friend %s", account_name, target_name)
                if matched_target_name != target_name:
                    logger.info(
                        "Account %s normalized target %r matched visible friend %r",
                        account_name,
                        matched_target_name,
                        target_name,
                    )
                scan_paused_at = asyncio.get_running_loop().time()
                yield matched_target_name
                scan_resumed_at = asyncio.get_running_loop().time()
                scan_pause_seconds = max(0, scan_resumed_at - scan_paused_at)
                if scan_pause_seconds:
                    scan_started_at += scan_pause_seconds
                    last_new_friend_at += scan_pause_seconds
                    logger.debug(
                        "Account %s paused friend list scan timer for %.1fs while delivering %s",
                        account_name,
                        scan_pause_seconds,
                        matched_target_name,
                    )

                remaining_targets.discard(normalized_target_name)
                clicked_delivery_target = True
                if not remaining_targets and not remaining_index_targets:
                    logger.info("Account %s found all delivery and indexed target friends", account_name)
                    await persist_index(True)
                    return
                break
        if clicked_delivery_target:
            if remaining_targets:
                _, scrollable_element = await _first_scrollable_friends_element(
                    page,
                    scrollable_friends_selectors,
                )
                if scrollable_element:
                    await page.evaluate(
                        "(element) => { element.scrollTop = 0; }",
                        scrollable_element,
                    )
                    await asyncio.sleep(min(scroll_delay_seconds, 1))
            continue

        if not remaining_targets and not remaining_index_targets:
            logger.info("Account %s found all delivery and indexed target friends", account_name)
            await persist_index(True)
            return

        else:
            if await _selector_visible(page, no_more_selectors):
                if next_target_key:
                    missing_delivery_targets.add(next_target_key)
                    remaining_targets.discard(next_target_key)
                    logger.warning(
                        "Account %s could not find target %s; continuing with remaining targets",
                        account_name,
                        normalized_targets.get(next_target_key, next_target_key),
                    )
                    if remaining_targets:
                        _, scrollable_element = await _first_scrollable_friends_element(
                            page,
                            scrollable_friends_selectors,
                        )
                        if scrollable_element:
                            await page.evaluate(
                                "(element) => { element.scrollTop = 0; }",
                                scrollable_element,
                            )
                            await asyncio.sleep(min(scroll_delay_seconds, 1))
                        continue
                await persist_index(True, reached_end=True)
                if remaining_targets:
                    # A rename followed from the final uid data re-queued a
                    # target under its new nickname; go back and select it.
                    _, scrollable_element = await _first_scrollable_friends_element(
                        page,
                        scrollable_friends_selectors,
                    )
                    if scrollable_element:
                        await page.evaluate(
                            "(element) => { element.scrollTop = 0; }",
                            scrollable_element,
                        )
                        await asyncio.sleep(min(scroll_delay_seconds, 1))
                    continue
                logger.warning(
                    "Account %s reached the end of the friend list. Missing delivery targets: %s; missing indexed targets=%s",
                    account_name,
                    missing_target_names(),
                    missing_index_target_names(),
                )
                return

            now_monotonic = asyncio.get_running_loop().time()
            if found_usernames and now_monotonic - last_new_friend_at > idle_scan_seconds:
                if next_target_key:
                    missing_delivery_targets.add(next_target_key)
                    remaining_targets.discard(next_target_key)
                    logger.warning(
                        "Account %s did not find target %s before idle timeout; continuing",
                        account_name,
                        normalized_targets.get(next_target_key, next_target_key),
                    )
                    if remaining_targets:
                        last_new_friend_at = now_monotonic
                        _, scrollable_element = await _first_scrollable_friends_element(
                            page,
                            scrollable_friends_selectors,
                        )
                        if scrollable_element:
                            await page.evaluate(
                                "(element) => { element.scrollTop = 0; }",
                                scrollable_element,
                            )
                            await asyncio.sleep(min(scroll_delay_seconds, 1))
                        continue
                await persist_index(False)
                logger.warning(
                    "Account %s friend list scan made no progress for %ss. Missing delivery targets: %s; missing indexed targets=%s; scannedFriends=%s",
                    account_name,
                    idle_scan_seconds,
                    missing_target_names(),
                    missing_index_target_names(),
                    len(found_usernames),
                )
                raise FriendListIncompleteError(
                    f"friend_list_incomplete for {account_name}: no new friends for {idle_scan_seconds}s; "
                    f"missingTargets={missing_target_names()}; scannedFriends={len(found_usernames)}"
                )

            if await _selector_visible(page, loading_selectors):
                logger.debug("Account %s is waiting for more friends to load", account_name)
                await asyncio.sleep(scroll_delay_seconds)

            scrollable_selector, scrollable_element = await _first_scrollable_friends_element(page, scrollable_friends_selectors)
            if not scrollable_element:
                raise FriendListUnavailableError(
                    f"friend_list_unavailable for {account_name}: could not find the friend list scroll container"
                )

            logger.debug("Account %s scrolls friend list via selector %s", account_name, scrollable_selector)
            await page.evaluate(f"(element) => element.scrollTop += {scroll_step_px}", scrollable_element)
            await asyncio.sleep(scroll_delay_seconds)


def _is_manual_run():
    return os.getenv("SPARKFLOW_MANUAL_RUN") == "1"


def _force_resend():
    """手动"测试发送"：忽略今天已确认的记录，强制重发一次。"""
    return os.getenv("SPARKFLOW_FORCE_RESEND") == "1"


def _is_fallback_run():
    return os.getenv("SPARKFLOW_FALLBACK_PHASE") == "1"


def _schedule_timezone():
    timezone_name = (
        str(os.getenv("SPARKFLOW_TIMEZONE") or "").strip()
        or str(os.getenv("TZ") or "").strip()
        or "Asia/Shanghai"
    )
    try:
        return ZoneInfo(timezone_name)
    except Exception:
        if timezone_name == "Asia/Shanghai":
            logger.warning("Falling back to fixed UTC+8 because %r is unavailable", timezone_name)
            return timezone(timedelta(hours=8), name="Asia/Shanghai")
        logger.warning("Falling back to system timezone because %r is unavailable", timezone_name)
        return datetime.now().astimezone().tzinfo


def _safe_int(raw_value, default):
    """Coerce a settings value to int without raising.

    The settings file is user-editable and can carry nulls, "" or strings, so
    a bare int() on dailySendWindow would raise TypeError and abort the whole
    scheduled run before any account is processed.
    """
    if raw_value is None:
        return default
    if isinstance(raw_value, bool):
        return default
    try:
        return int(str(raw_value).strip())
    except (TypeError, ValueError):
        return default


def _normalize_send_window(config):
    raw = config.get("dailySendWindow", {}) or {}
    if not isinstance(raw, dict):
        raw = {}
    normalized = {
        "enabled": bool(raw.get("enabled", False)),
        "startHour": _safe_int(raw.get("startHour"), 10),
        "endHour": _safe_int(raw.get("endHour"), 18),
        "scheduleIntervalMinutes": max(
            1, _safe_int(raw.get("scheduleIntervalMinutes"), 10)
        ),
    }
    if normalized["startHour"] < 0 or normalized["startHour"] > 23:
        normalized["enabled"] = False
    if normalized["endHour"] < 1 or normalized["endHour"] > 24:
        normalized["enabled"] = False
    if normalized["endHour"] <= normalized["startHour"]:
        normalized["enabled"] = False
    if bool(raw.get("enabled", False)) and not normalized["enabled"]:
        logger.warning("Invalid dailySendWindow=%s, disabling windowed sending for this run", raw)
    return normalized


def _account_identity(user):
    return str(user.get("unique_id") or user.get("username") or "unknown").strip()


def _parse_sent_at(raw_value, local_tz):
    return parse_sent_at(raw_value, local_tz)


def _manual_run_failed_only():
    return _is_manual_run() and os.getenv("SPARKFLOW_MANUAL_FAILED_ONLY") == "1"


def _manual_run_unsent_only():
    return _is_manual_run() and os.getenv("SPARKFLOW_MANUAL_UNSENT_ONLY") == "1"


def _requested_account_refs():
    raw = os.getenv("SPARKFLOW_ACCOUNT_REFS")
    if raw is None:
        return None
    return {item.strip() for item in raw.split(",") if item.strip()}


def _unsent_retry_max_attempts():
    raw_value = str(os.getenv("SPARKFLOW_UNSENT_RETRY_MAX_ATTEMPTS") or "3").strip()
    try:
        return max(1, int(raw_value))
    except ValueError:
        logger.warning("Invalid SPARKFLOW_UNSENT_RETRY_MAX_ATTEMPTS=%r, using 3", raw_value)
        return 3


# 账本里哪些来源代表「本机已经看到这条消息发出去」。任何发送/补发路径都必须
# 把这些记录当作今天已处理，否则同一条消息会被投递两次。
SENT_CONFIRMATION_SOURCES = {
    "browser_page_confirmed",
    "browser_visible_count_increased",
    "cdp_message_send_receipt",
    "streak_verified",
}


def _history_says_sent(history, now):
    sent_at = _parse_sent_at(history.get("sentAt"), now.tzinfo)
    if not sent_at or not streak_state.same_calendar_day(sent_at, now):
        return False
    if str(history.get("status") or "") in ("confirmed", "sent_receipt_only"):
        return True
    if str(history.get("confirmationLevel") or "") == "strong":
        return True
    return str(history.get("confirmationSource") or "") in SENT_CONFIRMATION_SOURCES


def _target_sent_today(user, target_name, now):
    if target_is_strong_confirmed_today(user, target_name, now):
        return True
    history = streak_state.history_entry(user, target_name, now.tzinfo)
    return _history_says_sent(history, now)


def _target_unconfirmed_today(user, target_name, now):
    history = streak_state.history_entry(user, target_name, now.tzinfo)
    sent_at = _parse_sent_at(history.get("sentAt"), now.tzinfo)
    # A receipt-only attempt was accepted by the server but not corroborated by the
    # page. Treating it as "unconfirmed, therefore resendable" would send the
    # operator a duplicate of a message that was already delivered, so it is
    # excluded from the automatic resend queue here.
    if str(history.get("status") or "") == "sent_receipt_only":
        return False
    if (
        sent_at
        and streak_state.same_calendar_day(sent_at, now)
        and not _target_sent_today(user, target_name, now)
    ):
        return True
    failure = streak_state.failure_entry(user, target_name, now.tzinfo)
    last_attempt_at = _parse_sent_at(failure.get("lastAttemptAt"), now.tzinfo)
    return bool(
        last_attempt_at
        and last_attempt_at.date() == now.date()
        and str(failure.get("category") or "") == "send_unconfirmed"
    )


def _target_failed_today(user, target_name, now):
    entry = streak_state.failure_entry(user, target_name, now.tzinfo)
    last_attempt_at = _parse_sent_at(entry.get("lastAttemptAt"), now.tzinfo)
    return bool(last_attempt_at and last_attempt_at.date() == now.date())


def _account_failure_entry_today(user, now):
    entry = dict(user.get("account_failure") or {})
    last_attempt_at = _parse_sent_at(entry.get("lastAttemptAt"), now.tzinfo)
    category = str(entry.get("category") or "")
    cooldown_active = bool(
        last_attempt_at
        and category in TEMPORARY_ACCOUNT_FAILURE_CATEGORIES
        and now
        < last_attempt_at
        + timedelta(minutes=_temporary_account_failure_cooldown_minutes())
    )
    if last_attempt_at and (
        last_attempt_at.date() == now.date() or cooldown_active
    ):
        return entry
    return {}


def _account_failure_attempts_today(user, now):
    return _coerce_attempt_count(_account_failure_entry_today(user, now))


def _account_failure_pause_after_attempts():
    raw_value = str(os.getenv("SPARKFLOW_ACCOUNT_FAILURE_PAUSE_AFTER_ATTEMPTS") or "2").strip()
    try:
        return max(1, int(raw_value))
    except ValueError:
        logger.warning("Invalid SPARKFLOW_ACCOUNT_FAILURE_PAUSE_AFTER_ATTEMPTS=%r, using 2", raw_value)
        return 2


def _temporary_account_failure_cooldown_minutes():
    raw_value = str(os.getenv("SPARKFLOW_TEMP_ACCOUNT_FAILURE_COOLDOWN_MINUTES") or "60").strip()
    try:
        return max(1, int(raw_value))
    except ValueError:
        logger.warning("Invalid SPARKFLOW_TEMP_ACCOUNT_FAILURE_COOLDOWN_MINUTES=%r, using 60", raw_value)
        return 60


def _account_paused_by_failure_today(user, now):
    entry = _account_failure_entry_today(user, now)
    if _coerce_attempt_count(entry) < _account_failure_pause_after_attempts():
        return False

    category = str(entry.get("category") or "")
    if category not in TEMPORARY_ACCOUNT_FAILURE_CATEGORIES:
        return True

    last_attempt_at = _parse_sent_at(entry.get("lastAttemptAt"), now.tzinfo)
    if not last_attempt_at:
        return True

    # 临时失败（好友列表没出来之类）的冷却时间，优先用账号设置里的重试间隔，
    # 没设置才退回全局默认值。否则用户填了 5 分钟，实际却要等 60 分钟。
    per_account_gap = _retry_gap_minutes(user)
    cooldown_minutes = per_account_gap if per_account_gap > 0 else _temporary_account_failure_cooldown_minutes()
    cooldown_seconds = cooldown_minutes * 60
    elapsed_seconds = (now - last_attempt_at).total_seconds()
    if elapsed_seconds < cooldown_seconds:
        remaining_seconds = int(cooldown_seconds - elapsed_seconds)
        logger.info(
            "Account %s temporary account failure category=%s cooling down for %ss",
            user.get("username") or user.get("unique_id") or "unknown",
            category,
            remaining_seconds,
        )
        return True

    logger.info(
        "Account %s temporary account failure category=%s cooldown expired; allowing retry",
        user.get("username") or user.get("unique_id") or "unknown",
        category,
    )
    return False


def _friend_index_complete_today(user, now):
    meta = dict(user.get("friend_index_meta") or {})
    last_scan_at = _parse_sent_at(meta.get("lastScanAt"), now.tzinfo)
    return bool(last_scan_at and last_scan_at.date() == now.date() and meta.get("lastScanComplete"))


def _target_failure_attempts_today(user, target_name, now):
    entry = streak_state.failure_entry(user, target_name, now.tzinfo)
    last_attempt_at = _parse_sent_at(entry.get("lastAttemptAt"), now.tzinfo)
    if not last_attempt_at or last_attempt_at.date() != now.date():
        return 0
    try:
        return int(entry.get("attemptCount") or 0)
    except (TypeError, ValueError):
        return 0


def _target_failure_category_today(user, target_name, now):
    entry = streak_state.failure_entry(user, target_name, now.tzinfo)
    last_attempt_at = _parse_sent_at(entry.get("lastAttemptAt"), now.tzinfo)
    if not last_attempt_at or last_attempt_at.date() != now.date():
        return ""
    return str(entry.get("category") or "").strip()


def _target_has_non_retryable_failure_today(user, target_name, now):
    # Read the shared terminal set instead of repeating it, so a new terminal
    # category (for example a refused browser send) cannot be honoured by the
    # state machine but forgotten by the retry planners.
    return (
        _target_failure_category_today(user, target_name, now)
        in streak_state.TERMINAL_FAILURE_CATEGORIES
    )


def _retry_gap_minutes(user):
    """账号设置的「失败后重试间隔（分钟）」。0 = 不自动重试。"""
    try:
        strategy = account_send_settings(get_config(force_reload=False) or {}, user)
        return max(0, int(str(strategy.get("retryAfterMinutes") or 0)))
    except Exception:  # noqa: BLE001 - 读不到就按不重试处理
        return 0


def _retry_wait_over(user, target_name, now, gap_minutes):
    """上次失败到现在是否已经过了重试间隔。"""
    if gap_minutes <= 0:
        # 0 = 不额外等待，保持原来的「失败后下一轮就重试」行为
        return True
    failures = dict(user.get("failure_queue") or {})
    entry = dict(failures.get(target_name) or {})
    if not entry:
        for alias, value in failures.items():
            if str(alias).strip() == str(target_name).strip():
                entry = dict(value or {})
                break
    last = parse_sent_at(entry.get("lastAttemptAt"), now.tzinfo)
    if last is None:
        return True
    return now >= last + timedelta(minutes=gap_minutes)


def _pending_failed_targets(user, now):
    targets = []
    retry_gap = _retry_gap_minutes(user)
    account_failure = _account_failure_entry_today(user, now)
    account_failure_targets = list(account_failure.get("affectedTargets") or [])
    if account_failure_targets:
        for target_name in user.get("targets") or []:
            if not any(
                streak_state.target_keys_match(
                    user,
                    target_name,
                    affected_target,
                )
                for affected_target in account_failure_targets
            ):
                continue
            if (
                not _target_sent_today(user, target_name, now)
                and not streak_state.attempt_in_progress(user, target_name, now)
                and not streak_state.fallback_attempted_today(user, target_name, now)
                and not _target_has_non_retryable_failure_today(
                    user, target_name, now
                )
                and _retry_wait_over(user, target_name, now, retry_gap)
            ):
                targets.append(target_name)
        if targets:
            return targets

    for target_name in user.get("targets") or []:
        if _target_sent_today(user, target_name, now):
            continue
        if streak_state.attempt_in_progress(user, target_name, now):
            continue
        if streak_state.fallback_attempted_today(user, target_name, now):
            continue
        if _target_has_non_retryable_failure_today(user, target_name, now):
            # A terminal category (for example a message the server refused) is
            # today's decision for this target, so the failure queue must not
            # offer it for another attempt.
            continue
        if _target_unconfirmed_today(user, target_name, now):
            targets.append(target_name)
            continue
        if _target_failed_today(user, target_name, now):
            targets.append(target_name)
    return targets


def _pending_unsent_targets(user, now):
    retry_targets = []
    skipped_targets = []
    max_attempts = _unsent_retry_max_attempts()
    for target_name in user.get("targets") or []:
        if _target_sent_today(user, target_name, now):
            continue
        if streak_state.attempt_in_progress(user, target_name, now):
            skipped_targets.append(f"{target_name}(in_flight)")
            continue
        if streak_state.fallback_attempted_today(user, target_name, now):
            skipped_targets.append(f"{target_name}(fallback_attempted)")
            continue
        if _target_has_non_retryable_failure_today(user, target_name, now):
            skipped_targets.append(f"{target_name}(non_retryable)")
            continue
        attempts_today = _target_failure_attempts_today(user, target_name, now)
        if attempts_today >= max_attempts:
            skipped_targets.append(f"{target_name}({attempts_today})")
            continue
        retry_targets.append(target_name)
    return retry_targets, skipped_targets


def _scheduled_send_time(user, target_name, send_window, now):
    window_minutes = (send_window["endHour"] - send_window["startHour"]) * 60
    start_of_window = now.replace(
        hour=send_window["startHour"],
        minute=0,
        second=0,
        microsecond=0,
    )
    # 新调度：到点就发，不再把好友撒到全天各个时刻。
    # 以前用 hash 分点，导致同一个账号里「有人发了、有人要等到晚上」，
    # 用户看到的就是「下一轮 11:00」这种莫名其妙的节奏。
    return start_of_window


def _window_boundary(now, hour):
    if int(hour) == 24:
        return now.replace(
            hour=23,
            minute=59,
            second=59,
            microsecond=0,
        )
    return now.replace(
        hour=int(hour),
        minute=0,
        second=0,
        microsecond=0,
    )


def _retry_ready(user, target_name, now):
    """今天失败过的目标，现在能不能重试。

    失败记录按 targetRef 存，按昵称直接查会查不到，所以统一走
    ``streak_state.failure_entry``（它认得 ref）。
    """
    gap = _retry_gap_minutes(user)
    if gap <= 0:
        return True
    entry = dict(streak_state.failure_entry(user, target_name, now.tzinfo) or {})
    last = parse_sent_at(entry.get("lastAttemptAt"), now.tzinfo)
    if last is None:
        return True
    return now >= last + timedelta(minutes=gap)


def _select_due_targets(user, send_window, now):
    targets = list(user.get("targets") or [])
    if not send_window.get("enabled") or (
        _is_manual_run() and not _is_fallback_run()
    ):
        return targets, [], [], []

    phase = streak_state.schedule_phase(now, send_window)
    phase_now = (
        now - timedelta(days=1)
        if phase == "fallback"
        and now.hour < int(send_window["startHour"])
        and int(send_window["endHour"]) == 24
        else now
    )
    phase_check_times = (
        (phase_now, now)
        if phase_now != now
        else (now,)
    )
    if phase == "outside":
        already_sent = []
        pending_targets = []
        queued_failures = []
        for target_name in targets:
            if _target_sent_today(user, target_name, now):
                already_sent.append(target_name)
                continue
            if _target_failed_today(user, target_name, now):
                queued_failures.append(target_name)
                continue
            pending_targets.append((target_name, _scheduled_send_time(user, target_name, send_window, now)))
        return [], already_sent, pending_targets, queued_failures

    due_targets = []
    already_sent = []
    pending_targets = []
    queued_failures = []
    account_paused = _account_paused_by_failure_today(user, now)
    for target_name in targets:
        if _target_sent_today(user, target_name, now):
            already_sent.append(target_name)
            continue
        scheduled_at = _scheduled_send_time(user, target_name, send_window, now)
        if any(
            streak_state.attempt_in_progress(user, target_name, check_now)
            for check_now in phase_check_times
        ):
            pending_targets.append((target_name, scheduled_at))
            continue
        if any(
            streak_state.fallback_attempted_today(
                user,
                target_name,
                check_now,
            )
            for check_now in phase_check_times
        ):
            pending_targets.append((target_name, scheduled_at))
            continue
        if any(
            streak_state.is_sent_unverified(
                user,
                target_name,
                check_now,
            )
            for check_now in phase_check_times
        ):
            pending_targets.append((target_name, scheduled_at))
            continue
        if any(
            _target_has_non_retryable_failure_today(
                user,
                target_name,
                check_now,
            )
            for check_now in phase_check_times
        ):
            queued_failures.append(target_name)
            continue
        if phase == "fallback":
            if any(
                _target_sent_today(user, target_name, check_now)
                for check_now in phase_check_times
            ):
                pending_targets.append(
                    (
                        target_name,
                        _scheduled_send_time(user, target_name, send_window, now),
                    )
                )
                continue
            if any(
                _target_has_non_retryable_failure_today(
                    user,
                    target_name,
                    check_now,
                )
                for check_now in phase_check_times
            ):
                queued_failures.append(target_name)
                continue
            if account_paused:
                pending_targets.append(
                    (
                        target_name,
                        scheduled_at,
                    )
                )
            else:
                due_targets.append(target_name)
            continue
        if _target_failed_today(user, target_name, now):
            # 失败目标也要在到点后按「重试间隔」重新变成 due，
            # 否则它们会永远躺在队列里，定时任务一轮都发不出去。
            if not account_paused and _retry_ready(user, target_name, now):
                due_targets.append(target_name)
            else:
                queued_failures.append(target_name)
            continue
        if account_paused:
            pending_targets.append((target_name, scheduled_at))
        elif phase == "close-out" or now >= scheduled_at:
            due_targets.append(target_name)
        else:
            pending_targets.append((target_name, scheduled_at))
    if account_paused and (pending_targets or queued_failures):
        logger.info(
            "Account %s is paused by account-level failure attempts=%s threshold=%s",
            user.get("username") or user.get("unique_id") or "unknown",
            _account_failure_attempts_today(user, now),
            _account_failure_pause_after_attempts(),
        )
    return due_targets, already_sent, pending_targets, queued_failures


def _prepare_active_users_for_run(active_config, active_user_data):
    schedule_tz = _schedule_timezone()
    now = datetime.now(schedule_tz)

    if not _is_manual_run() or _is_fallback_run():
        healthy_users = []
        checked_at = now.astimezone(timezone.utc).isoformat(timespec="seconds")
        preflight_window = _normalize_send_window(active_config)
        for user in active_user_data:
            # 这一轮没有到点的目标、也没有待重试的失败，就别开浏览器做预检了：
            # 预检每轮都跑等于每 5 分钟开一次 Chromium，一天上百次。
            # 只有定时任务才做"没到点就别开浏览器"的优化；
            # 补发/兜底轮是显式要发，必须照常预检。
            if preflight_window.get("enabled") and not _is_fallback_run():
                _due, _sent, _pending, _queued = _select_due_targets(user, preflight_window, now)
                if not _due and not _queued:
                    logger.info(
                        "Skipping preflight for %s: nothing due this run",
                        user.get("username") or user.get("unique_id") or "unknown",
                    )
                    continue
            preflight = streak_state.preflight_account(user, now)
            if (
                not preflight.get("healthy")
                or user.get("account_health")
                or user.get("account_failure")
            ):
                _persist_account_preflight(user, preflight, checked_at)
            if not preflight.get("healthy"):
                logger.warning(
                    "Account %s failed preflight category=%s reason=%s",
                    user.get("username") or user.get("unique_id") or "unknown",
                    preflight.get("category") or "unknown",
                    preflight.get("reason") or "",
                )
                continue
            if _account_paused_by_failure_today(user, now):
                continue
            healthy_users.append(user)
        active_user_data = healthy_users
        if not active_user_data:
            logger.warning("No accounts passed preflight for the scheduled run")
            return []

    if _is_fallback_run():
        send_window = _normalize_send_window(active_config)
        if not send_window.get("enabled"):
            return []
        runnable_users = []
        for user in active_user_data:
            due_targets, _, _, _ = _select_due_targets(user, send_window, now)
            if due_targets:
                runnable_users.append(dict(user, targets=due_targets))
        return runnable_users

    if _manual_run_failed_only():
        logger.info("SPARKFLOW_MANUAL_RUN=1, retrying queued failures + today's unsent targets")
        runnable_users = []
        for user in active_user_data:
            retry_targets = _pending_failed_targets(user, now)
            # 「补发异常」也要带上今天压根没发出去的目标：它们不在失败队列里，
            # 但仍属于「该发没发」。手动触发的语义就是立刻补，不看排点时间。
            for target_name in _pending_unsent_targets(user, now)[0]:
                if target_name not in retry_targets:
                    retry_targets.append(target_name)
            already_sent = [target for target in user.get("targets") or [] if _target_sent_today(user, target, now)]
            logger.info(
                "manual-retry user=%s retryTargetCount=%s strongConfirmedToday=%s",
                user.get("username", "unknown"),
                len(retry_targets),
                len(already_sent),
            )
            if retry_targets:
                runnable_user = dict(user)
                runnable_user["targets"] = retry_targets
                runnable_users.append(runnable_user)
        if not runnable_users:
            logger.info("No queued failures are pending for manual retry")
        return runnable_users

    if _manual_run_unsent_only():
        logger.info(
            "SPARKFLOW_MANUAL_RUN=1 and SPARKFLOW_MANUAL_UNSENT_ONLY=1, retrying today's unsent targets only"
        )
        runnable_users = []
        for user in active_user_data:
            retry_targets, skipped_targets = _pending_unsent_targets(user, now)
            already_sent = [target for target in user.get("targets") or [] if _target_sent_today(user, target, now)]
            logger.info(
                "manual-unsent user=%s retryTargetCount=%s strongConfirmedToday=%s skippedCount=%s",
                user.get("username", "unknown"),
                len(retry_targets),
                len(already_sent),
                len(skipped_targets),
            )
            if retry_targets:
                runnable_user = dict(user)
                runnable_user["targets"] = retry_targets
                runnable_users.append(runnable_user)
        if not runnable_users:
            logger.info("No unsent targets are pending for manual retry")
        return runnable_users

    if _is_manual_run():
        logger.info("SPARKFLOW_MANUAL_RUN=1, bypassing daily send window")
        return [dict(user, targets=list(user.get("targets") or [])) for user in active_user_data]

    send_window = _normalize_send_window(active_config)
    if not send_window.get("enabled"):
        return [dict(user, targets=list(user.get("targets") or [])) for user in active_user_data]

    logger.info(
        "dailySendWindow enabled startHour=%s endHour=%s intervalMinutes=%s phase=%s timezone=%s now=%s",
        send_window["startHour"],
        send_window["endHour"],
        send_window["scheduleIntervalMinutes"],
        streak_state.schedule_phase(now, send_window),
        getattr(schedule_tz, "key", str(schedule_tz)),
        now.isoformat(timespec="seconds"),
    )

    runnable_users = []
    for user in active_user_data:
        due_targets, already_sent, pending_targets, queued_failures = _select_due_targets(user, send_window, now)
        logger.info(
            "windowed user=%s due=%s strongConfirmed=%s pending=%s queuedFailures=%s",
            user.get("username", "unknown"),
            len(due_targets),
            len(already_sent),
            len(pending_targets),
            len(queued_failures),
        )
        if due_targets:
            runnable_user = dict(user)
            runnable_user["targets"] = due_targets
            runnable_users.append(runnable_user)

    if not runnable_users:
        logger.info("No targets are due for the current windowed run")
    return runnable_users


def _account_match_tokens(user):
    tokens = set()
    username = str(user.get("username") or "").strip()
    unique_id = str(user.get("unique_id") or "").strip()
    normalized_unique_id = normalize_unique_id(unique_id)
    if username:
        tokens.add(username.lower())
    if unique_id:
        tokens.add(unique_id.lower())
    if normalized_unique_id:
        tokens.add(normalized_unique_id.lower())
    return tokens


def _find_matching_account(accounts, user):
    """找到这条记录对应的账号。

    先按 ``unique_id``（抖音 uid，唯一）找，找不到才考虑昵称；按昵称找时
    必须唯一命中 —— 抖音昵称可以重复，两个号同名时按昵称取第一个，会把 B
    的发送结果写到 A 身上（A 平白多一条成功、B 永远「待发送」）。
    """
    target_username = str(user.get("username") or "").strip()
    target_unique_id = normalize_unique_id(user.get("unique_id"))
    if not target_username and not target_unique_id:
        return None

    if target_unique_id:
        for account in accounts:
            if normalize_unique_id(account.get("unique_id")) == target_unique_id:
                return account

    if target_username:
        matches = [
            account
            for account in accounts
            if str(account.get("username") or "").strip() == target_username
        ]
        if len(matches) == 1:
            return matches[0]
    return None


def _coerce_attempt_count(entry):
    try:
        return int(dict(entry or {}).get("attemptCount") or 0)
    except (TypeError, ValueError):
        return 0


def _persist_account_send_failure(user, category, reason, attempted_at, affected_targets=None):
    affected_targets = list(affected_targets or [])

    def mutate(accounts):
        matched = _find_matching_account(accounts, user)
        if matched is None:
            return None, False
        existing_entry = dict(matched.get("account_failure") or {})
        entry = {
            "category": category,
            "reason": reason,
            "firstAttemptAt": existing_entry.get("firstAttemptAt") or attempted_at,
            "lastAttemptAt": attempted_at,
            "attemptCount": _coerce_attempt_count(existing_entry) + 1,
            "lastRunMode": _current_run_mode(),
            "affectedTargets": affected_targets,
        }
        failure_queue = dict(matched.get("failure_queue") or {})
        for target_name in affected_targets:
            # 昵称和 sec:uid 两套键都要清，否则旧键那条会一直被读出来。
            failure_queue = streak_state.without_failure(
                matched, target_name, failure_queue
            )
        if failure_queue:
            matched["failure_queue"] = failure_queue
        else:
            matched.pop("failure_queue", None)
        matched["account_failure"] = entry
        return (dict(matched), dict(entry)), True

    saved = update_user_data(mutate, force_reload=True)
    if saved is None:
        logger.warning(
            "Could not find account to persist account-level browser failure for user=%s",
            user.get("username", "unknown"),
        )
        return

    matched_account, entry = saved

    user["account_failure"] = dict(entry)
    user_queue = dict(user.get("failure_queue") or {})
    for target_name in affected_targets:
        user_queue = streak_state.without_failure(user, target_name, user_queue)
    if user_queue:
        user["failure_queue"] = user_queue
    else:
        user.pop("failure_queue", None)
    logger.warning(
        "Paused browser sends for account %s category=%s affectedTargets=%s reason=%s",
        matched_account.get("username", "unknown"),
        category,
        affected_targets,
        reason,
    )


def _clear_account_send_failure(user):
    def mutate(accounts):
        matched = _find_matching_account(accounts, user)
        if matched is None:
            return None, False
        changed = matched.pop("account_failure", None) is not None
        return matched, changed

    update_user_data(mutate, force_reload=True)
    user.pop("account_failure", None)


def _persist_friend_index(user, friend_records, scanned_at, *, scan_complete, missing_targets=None):
    def mutate(accounts):
        matched = _find_matching_account(accounts, user)
        if matched is None:
            return None, False
        existing_index = dict(matched.get("friend_index") or {})
        for normalized_name, record in (friend_records or {}).items():
            entry = dict(existing_index.get(normalized_name) or {})
            new_keys = list(record.get("stableKeys") or [])
            if new_keys and not any(
                str(key).startswith(("peer:", "sec:")) for key in new_keys
            ):
                # DOM keys never carry the friend uid; keep the uid keys learned
                # from the page's user_detail responses.
                new_keys = [
                    key
                    for key in entry.get("stableKeys") or []
                    if str(key).startswith(("peer:", "sec:"))
                ] + new_keys
            entry.update(
                {
                    "visibleName": record.get("visibleName") or "",
                    "normalizedName": normalized_name,
                    "stableKeys": list(
                        new_keys or entry.get("stableKeys") or []
                    ),
                    "lastSeenAt": scanned_at,
                }
            )
            existing_index[normalized_name] = entry

        meta = {
            "lastScanAt": scanned_at,
            "lastScanComplete": bool(scan_complete),
            "scannedCount": len(friend_records or {}),
            "missingTargets": list(missing_targets or []),
        }
        matched["friend_index"] = existing_index
        matched["friend_index_meta"] = meta
        if scan_complete and friend_records:
            matched.pop("account_failure", None)
        return (dict(existing_index), dict(meta), dict(matched)), True

    saved = update_user_data(mutate, force_reload=True)
    if saved is None:
        logger.warning(
            "Could not find account to persist friend index for user=%s",
            user.get("username", "unknown"),
        )
        return

    existing_index, meta, matched_account = saved

    user["friend_index"] = dict(existing_index)
    user["friend_index_meta"] = dict(meta)
    if scan_complete and friend_records:
        user.pop("account_failure", None)

    logger.info(
        "Persisted friend index for %s scanned=%s complete=%s missingTargets=%s",
        matched_account.get("username", "unknown"),
        len(friend_records or {}),
        bool(scan_complete),
        list(missing_targets or []),
    )


def record_friend_scan(user, names, *, scan_complete, targets=None, missing_targets=None, scanned_at=None):
    """Persist friend-index data from a name-level console refresh scan.

    The console refresh only collects display names, so it must never erase the
    stable keys gathered by the send-time scan (``_persist_friend_index`` keeps
    the previous keys when the new record has none). ``scan_complete`` must be
    passed truthfully: an incomplete scan is recorded as incomplete so the send
    flow still rescans instead of trusting a partial list.
    """

    records = {}
    for name in names or []:
        display_name = str(name or "").strip()
        if not display_name:
            continue
        normalized_name = _normalize_target_name(display_name)
        record = records.setdefault(
            normalized_name,
            {
                "visibleName": display_name,
                "normalizedName": normalized_name,
                "stableKeys": [],
            },
        )
        if not record["visibleName"]:
            record["visibleName"] = display_name
    if missing_targets is None:
        found = set(records)
        missing_targets = [
            str(target).strip()
            for target in (targets or [])
            if str(target or "").strip()
            and _normalize_target_name(str(target).strip()) not in found
        ]
    _persist_friend_index(
        user,
        records,
        scanned_at or datetime.now(timezone.utc).isoformat(timespec="seconds"),
        scan_complete=bool(scan_complete),
        missing_targets=list(missing_targets),
    )
    return records


def _log_rejected_state_transition(action, user, target_name, state, now, *, requested, detail=""):
    """Log a write the state machine refused, with the state that was kept."""
    event_at = streak_state.state_event_at(state)
    logger.warning(
        "State machine rejected %s for user=%s target=%s requested=%s "
        "existingStatus=%s existingEventAt=%s rejection=%s detail=%s",
        action,
        user.get("username", "unknown"),
        target_name,
        requested,
        str(dict(state or {}).get("status") or ""),
        event_at.isoformat(timespec="seconds") if event_at else "",
        streak_state.failure_rejection_reason(state, now)
        if action == "browser send failure"
        else "existing_state_preferred",
        detail,
    )


def _persist_browser_send_failure(
    user,
    target_name,
    message,
    category,
    reason,
    attempted_at,
    server_receipt=None,
    elapsed_ms=0,
):
    state_now = parse_sent_at(attempted_at, timezone.utc) or datetime.now(timezone.utc)
    rejected = {}

    def mutate(accounts):
        matched = _find_matching_account(accounts, user)
        if matched is None:
            return None, False
        state = streak_state.mark_failed(
            matched,
            target_name,
            category=category,
            reason=reason,
            retryable=category not in streak_state.TERMINAL_FAILURE_CATEGORIES,
            now=state_now,
            strategy="browser",
        )
        if (
            state.get("status") not in streak_state.FAILED_STATES
            or str(state.get("lastErrorCategory") or "") != str(category or "")
            or str(state.get("lastAttemptAt") or "")
            != state_now.isoformat(timespec="seconds")
        ):
            rejected["state"] = dict(state)
            return None, False
        # 先把这个好友的旧记录（昵称键 / sec:uid 键）都清掉，再写一条新的：
        # 否则同一个人会有两条失败记录，attemptCount 各算各的，界面上也分不清。
        queue = streak_state.without_failure(matched, target_name)
        existing_entry = streak_state.failure_entry(
            matched,
            target_name,
            state_now.tzinfo,
        )
        queue[target_name] = {
            "category": category,
            "reason": reason,
            "message": message,
            "firstAttemptAt": existing_entry.get("firstAttemptAt") or attempted_at,
            "lastAttemptAt": attempted_at,
            "attemptCount": _coerce_attempt_count(existing_entry) + 1,
            "lastRunMode": _current_run_mode(),
        }
        if server_receipt:
            queue[target_name]["serverReceipt"] = server_receipt
        if elapsed_ms:
            queue[target_name]["durationMs"] = int(elapsed_ms)
        matched["failure_queue"] = queue
        return (dict(queue[target_name]), dict(matched)), True

    saved = update_user_data(mutate, force_reload=True)
    if saved is None:
        if "state" in rejected:
            _log_rejected_state_transition(
                "browser send failure",
                user,
                target_name,
                rejected["state"],
                state_now,
                requested=category,
                detail=reason,
            )
            return
        logger.warning(
            "Could not find account to persist browser send failure for user=%s target=%s",
            user.get("username", "unknown"),
            target_name,
        )
        return

    queue_entry, matched_account = saved

    state = streak_state.mark_failed(
        user,
        target_name,
        category=category,
        reason=reason,
        retryable=category not in streak_state.TERMINAL_FAILURE_CATEGORIES,
        now=state_now,
        strategy="browser",
    )
    if (
        state.get("status") not in streak_state.FAILED_STATES
        or str(state.get("lastErrorCategory") or "") != str(category or "")
        or str(state.get("lastAttemptAt") or "")
        != state_now.isoformat(timespec="seconds")
    ):
        return
    user_queue = dict(user.get("failure_queue") or {})
    user_queue[target_name] = dict(queue_entry)
    user["failure_queue"] = user_queue

    logger.warning(
        "Queued failed browser send for %s/%s category=%s reason=%s",
        matched_account.get("username", "unknown"),
        target_name,
        category,
        reason,
    )


def _persist_browser_send_success(
    user,
    target_name,
    message,
    sent_at,
    server_receipt=None,
    detail="",
    dom_bubble_seen=None,
    elapsed_ms=0,
):
    state_now = parse_sent_at(sent_at, timezone.utc) or datetime.now(timezone.utc)
    # 成功只有一个定义：本机页面上看到这条消息已经发出去了（输入框已清空、
    # 会话里出现了对应的自己消息、没有新增失败标记）。调用方只有在页面确认
    # 之后才会走到这里，所以回执不再参与裁决 —— 抖音的 message_send 返回
    # protobuf，回执里的业务码本来就取不到，拿它当门槛只会让所有记录都掉进
    # 「弱证据」，反而污染「需要处理」的计数。
    receipt_summary = ""
    if isinstance(server_receipt, dict):
        receipt_summary = "message_send http={} logid={}".format(
            server_receipt.get("httpStatus"),
            server_receipt.get("logid") or "",
        )
    if dom_bubble_seen is False:
        logger.warning(
            "Persisting a page-confirmed send for %s/%s without a DOM bubble; "
            "server receipt kept for diagnostics only (http=%s)",
            user.get("username", "unknown"),
            target_name,
            (server_receipt or {}).get("httpStatus"),
        )
    strong_entry = {
        "message": message,
        "sentAt": sent_at,
        "status": "confirmed",
        "confirmationLevel": "strong",
        "confirmationSource": "browser_page_confirmed",
        "confirmationDetail": str(
            detail or receipt_summary or "页面已显示该消息发出"
        ),
        "needsVerification": False,
    }
    if elapsed_ms:
        # 每个目标各自的实际耗时，运行历史按会话逐行展示；不再把整轮时长
        # 复制给每一行。
        strong_entry["durationMs"] = int(elapsed_ms)
    if server_receipt:
        strong_entry["serverReceipt"] = server_receipt
    rejected = {}

    def mutate(accounts):
        matched = _find_matching_account(accounts, user)
        if matched is None:
            return None, False
        expected_iso = state_now.isoformat(timespec="seconds")
        state = streak_state.mark_send_confirmed(
            matched,
            target_name,
            strategy="browser",
            now=state_now,
            source="browser_page_confirmed",
            detail=strong_entry["confirmationDetail"],
        )
        state_accepted = bool(
            state.get("status") == streak_state.STATE_SEND_CONFIRMED
            and str(state.get("confirmedAt") or "") == expected_iso
        )
        if not state_accepted:
            rejected["state"] = dict(state)
            return None, False
        history = dict(matched.get("message_history") or {})
        history[target_name] = dict(strong_entry)
        matched["message_history"] = history
        # 这个好友的失败记录可能同时存在昵称键和 sec:uid 键，两个都清。
        queue = streak_state.without_failure(matched, target_name)
        if queue:
            matched["failure_queue"] = queue
        else:
            matched.pop("failure_queue", None)
        matched.pop("account_failure", None)
        return dict(matched), True

    matched_account = update_user_data(mutate, force_reload=True)
    if matched_account is None:
        if "state" in rejected:
            _log_rejected_state_transition(
                "browser send success",
                user,
                target_name,
                rejected["state"],
                state_now,
                requested=streak_state.STATE_SEND_CONFIRMED,
            )
            return
        logger.warning(
            "Could not find account to persist browser send history for user=%s target=%s",
            user.get("username", "unknown"),
            target_name,
        )
        return

    expected_iso = state_now.isoformat(timespec="seconds")
    state = streak_state.mark_send_confirmed(
        user,
        target_name,
        strategy="browser",
        now=state_now,
        source="browser_page_confirmed",
        detail=strong_entry["confirmationDetail"],
    )
    state_accepted = bool(
        state.get("status") == streak_state.STATE_SEND_CONFIRMED
        and str(state.get("confirmedAt") or "") == expected_iso
    )
    if not state_accepted:
        return
    user_history = dict(user.get("message_history") or {})
    user_history[target_name] = dict(strong_entry)
    user["message_history"] = user_history
    user_queue = streak_state.without_failure(user, target_name)
    if user_queue:
        user["failure_queue"] = user_queue
    else:
        user.pop("failure_queue", None)
    user.pop("account_failure", None)

    logger.info(
        "Persisted browser send history for %s/%s at %s",
        matched_account.get("username", "unknown"),
        target_name,
        sent_at,
    )


def _persist_browser_recovery_outcome(
    user,
    target_name,
    message,
    sent_at,
    *,
    detail="",
    server_receipt=None,
    elapsed_ms=0,
):
    _persist_browser_send_success(
        user,
        target_name,
        message,
        sent_at,
        server_receipt=server_receipt,
        detail=detail,
        elapsed_ms=elapsed_ms,
    )


def _split_sender_modes(active_config, runnable_user_data):
    if not active_config.get("useProtocolSender", True):
        return [], runnable_user_data

    browser_sender_accounts = {
        str(item).strip().lower()
        for item in (active_config.get("browserSenderAccounts") or [])
        if str(item).strip()
    }
    if not browser_sender_accounts:
        return runnable_user_data, []

    protocol_users = []
    browser_users = []
    for user in runnable_user_data:
        if _account_match_tokens(user) & browser_sender_accounts:
            browser_users.append(user)
        else:
            protocol_users.append(user)
    return protocol_users, browser_users


def _mark_browser_target_in_flight(
    user,
    target_name,
    *,
    run_id="",
    fallback=False,
    allow_retry=False,
):
    effective_run_id = str(run_id or _ACTIVE_RUN_ID or "")
    if not effective_run_id:
        return False
    now = datetime.now(timezone.utc)
    state, claimed = streak_state.claim_in_flight(
        user,
        target_name,
        run_id=effective_run_id,
        strategy="browser",
        now=now,
        allow_retry=allow_retry,
    )
    if (
        not claimed
        or
        state.get("status") != streak_state.STATE_IN_FLIGHT
        or str(state.get("runId") or "") != effective_run_id
    ):
        return False
    if fallback:
        streak_state.mark_fallback_attempted(user, target_name, now=now)

    def mutate(accounts):
        matched = streak_state.find_matching_account(accounts, user)
        if matched is None:
            return None, False
        matched_state = streak_state.mark_in_flight(
            matched,
            target_name,
            run_id=effective_run_id,
            strategy="browser",
            now=now,
            allow_retry=allow_retry,
        )
        if (
            matched_state.get("status") != streak_state.STATE_IN_FLIGHT
            or str(matched_state.get("runId") or "") != effective_run_id
        ):
            return None, False
        if fallback:
            streak_state.mark_fallback_attempted(
                matched,
                target_name,
                now=now,
            )
        return dict(matched), True

    persisted = update_user_data(mutate, force_reload=True)
    return persisted is not None


def _persist_account_preflight(user, result, checked_at):
    record = {
        "healthy": bool(result.get("healthy")),
        "category": str(result.get("category") or ""),
        "reason": str(result.get("reason") or ""),
        "checkedAt": checked_at,
    }
    recoverable_failure_categories = set(
        streak_state.LOGIN_FAILURE_CATEGORIES
    ) | {
        "expired_cookies",
        "friend_index_stale",
        "missing_cookies",
        "network_unavailable",
    }

    def mutate(accounts):
        matched = streak_state.find_matching_account(accounts, user)
        if matched is None:
            return None, False
        matched["account_health"] = dict(record)
        if record["healthy"]:
            failure = dict(matched.get("account_failure") or {})
            if str(failure.get("category") or "") in recoverable_failure_categories:
                matched.pop("account_failure", None)
            for key in (
                "account_identity_mismatch",
                "identity_mismatch",
                "login_required",
                "needs_relogin",
            ):
                matched.pop(key, None)
        return None, True

    update_user_data(mutate, force_reload=True)
    user["account_health"] = dict(record)
    if record["healthy"]:
        failure = dict(user.get("account_failure") or {})
        if str(failure.get("category") or "") in recoverable_failure_categories:
            user.pop("account_failure", None)
        for key in (
            "account_identity_mismatch",
            "identity_mismatch",
            "login_required",
            "needs_relogin",
        ):
            user.pop(key, None)


def _prepare_protocol_fallback_users(active_config, protocol_users):
    if not protocol_users or not active_config.get("browserFallbackEnabled", True):
        return []
    now = datetime.now(timezone.utc)

    def mutate(accounts):
        fallback_users = []
        for user in protocol_users:
            matched = streak_state.find_matching_account(accounts, user)
            if matched is None:
                continue
            targets = []
            for target_name in user.get("targets") or []:
                streak_state.reconcile_account(matched, now)
                if not streak_state.fallback_eligible(matched, target_name, now):
                    continue
                targets.append(target_name)
            if targets:
                fallback_users.append(dict(matched, targets=targets))
        return fallback_users, bool(fallback_users)

    return update_user_data(mutate, force_reload=True) or []


REPORT_STATUS_NOT_SENT_TODAY = "not_sent_today"


def _append_streak_run_report(
    run_id,
    started_at,
    active_config,
    users,
    *,
    run_status="completed",
):
    completed_at = datetime.now(timezone.utc)
    duration_ms = max(
        0,
        int((completed_at - started_at).total_seconds() * 1000),
    )
    network_route = (
        "direct"
        if not str(active_config.get("proxyAddress") or "").strip()
        else "proxy"
    )
    report_dir = Path("logs/run_reports")
    report_records = []
    for account in users or []:
        # Disabled accounts are not part of today's run: their old results must
        # not show up as today's failures in the report or its summaries.
        if not account.get("enabled", True):
            continue
        # 续火花开关关掉的账号今天不参与发送，也不该在「运行历史」里刷出
        # 一条 not_sent_today —— 那会让用户以为它跑过了只是没发出去。
        if not account_streak_enabled(active_config, account):
            continue
        account_ref = str(
            account.get("account_ref")
            or account.get("username")
            or ""
        )
        if account_ref.isdigit():
            account_ref = friend_identity.uid_token(account_ref, "account")
        account_health = dict(account.get("account_health") or {})
        health_checked_at = parse_sent_at(account_health.get("checkedAt"), timezone.utc)
        preflight_failed = account_health.get("healthy") is False and (
            health_checked_at is None
            or streak_state.same_calendar_day(health_checked_at, completed_at)
        )
        for target_name in account.get("targets") or []:
            state = streak_state.target_state(account, target_name, completed_at)
            # message_history 的 key 是 targetRef（sec:...），不是昵称；
            # 只按名字查会永远查不到，于是本轮所有目标都被判成"没碰过"而不写记录。
            _history = dict(account.get("message_history") or {})
            _refs = dict(account.get("target_refs") or {})
            history_entry = dict(
                _history.get(target_name)
                or _history.get(_refs.get(target_name) or "")
                or {}
            )
            report_sent_at = parse_sent_at(history_entry.get("sentAt"), timezone.utc)
            if report_sent_at and not streak_state.same_calendar_day(report_sent_at, completed_at):
                report_sent_at = None
            if streak_state.state_is_from_today(state, completed_at):
                state_category = str(state.get("lastErrorCategory") or "")
                state_reason = str(state.get("lastErrorReason") or "")
                report_status = str(state.get("status") or "")
                state_needs_verification = state.get("needsVerification")
            else:
                # The latest state is from an earlier day: today has no result
                # for this target yet, so none of the old outcome is carried over.
                state = {
                    "targetRef": friend_identity.redact_target_ref(
                    state.get("targetRef") or ""
                ),
                    "displayName": state.get("displayName") or "",
                }
                history_entry = {}
                report_sent_at = None
                state_category = ""
                state_reason = ""
                report_status = REPORT_STATUS_NOT_SENT_TODAY
                state_needs_verification = False
            if preflight_failed:
                state_category = str(account_health.get("category") or "")
                state_reason = str(account_health.get("reason") or "")
                report_status = "account_preflight_failed"

            # 这一轮到底有没有碰过这个目标？没碰过就不写行——
            # 否则每 5 分钟一轮都会把「今天早些时候成功」的记录重复写一遍，
            # 运行历史里就出现一大片「成功 / 0 秒」的假记录。
            failure_time = parse_sent_at(
                dict(
                    streak_state.failure_entry(account, target_name, completed_at.tzinfo) or {}
                ).get("lastAttemptAt"),
                timezone.utc,
            )
            touched_at = report_sent_at or failure_time
            if not preflight_failed and (
                touched_at is None or touched_at < started_at - timedelta(seconds=5)
            ):
                continue
            # 每个目标自己的耗时；老记录没有这个字段时才退回整轮时长。
            target_duration_ms = int(history_entry.get("durationMs") or 0)
            if not target_duration_ms:
                target_duration_ms = int(
                    dict(
                        streak_state.failure_entry(
                            account, target_name, completed_at.tzinfo
                        )
                        or {}
                    ).get("durationMs")
                    or 0
                )
            if not target_duration_ms:
                target_duration_ms = duration_ms
            report_record = {
                "runId": run_id,
                "accountRef": account_ref,
                "targetRef": friend_identity.redact_target_ref(
                    state.get("targetRef") or ""
                ),
                "displayName": state.get("displayName") or target_name,
                # 执行进度的「运行历史」要显示这一条到底发了什么，报告里必须留下内容。
                "message": str(history_entry.get("message") or ""),
                "status": report_status,
                "strategy": state.get("strategy") or "",
                "attemptCount": state.get("attemptCount") or 0,
                "category": state_category,
                "reason": state_reason,
                "confirmationSource": state.get("confirmationSource") or "",
                "confirmationLevel": str(
                    state.get("confirmationLevel")
                    or history_entry.get("confirmationLevel")
                    or ""
                ),
                "confirmationDetail": str(
                    state.get("confirmationDetail")
                    or history_entry.get("confirmationDetail")
                    or ""
                ),
                "needsVerification": bool(
                    history_entry.get("needsVerification")
                    if state_needs_verification is None
                    else state_needs_verification
                ),
                "sentAt": report_sent_at.isoformat(timespec="seconds") if report_sent_at else "",
                "durationMs": target_duration_ms,
                "networkRoute": network_route,
                "runStatus": str(run_status or "completed"),
                # 执行进度页要按时间排序运行记录，这里带上起止时间（UTC）。
                "startedAt": started_at.isoformat(timespec="seconds"),
                "finishedAt": completed_at.isoformat(timespec="seconds"),
            }
            report_records.append(report_record)
            streak_state.append_run_report(
                report_record,
                path=report_dir / f"{completed_at.date().isoformat()}.jsonl",
                now=completed_at,
            )
    if not report_records:
        report_record = {
            "runId": run_id,
            "accountRef": "",
            "targetRef": "",
            "displayName": "",
            "message": "",
            "status": str(run_status or "completed"),
            "strategy": "",
            "attemptCount": 0,
            "category": "",
            "reason": "",
            "confirmationSource": "",
            "durationMs": duration_ms,
            "networkRoute": network_route,
            "runStatus": str(run_status or "completed"),
            "startedAt": started_at.isoformat(timespec="seconds"),
            "finishedAt": completed_at.isoformat(timespec="seconds"),
        }
        report_records.append(report_record)
        streak_state.append_run_report(
            report_record,
            path=report_dir / f"{completed_at.date().isoformat()}.jsonl",
            now=completed_at,
        )
    if report_records:
        streak_state.update_weekly_summary(
            report_records,
            directory=report_dir,
            now=completed_at,
        )
    streak_state.prune_run_reports(report_dir, detail_days=30, now=completed_at)


def _pid_is_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError as exc:
        if exc.errno in (errno.EPERM, errno.EACCES):
            return True
        if getattr(exc, "winerror", None) is not None:
            # Windows reports an invalid or already-exited pid with a variety of
            # winerror values (87 ERROR_INVALID_PARAMETER, 11 ERROR_BAD_FORMAT,
            # 1168 ERROR_NOT_FOUND, ...). None of them mean the process is alive.
            return False
        if exc.errno == errno.ESRCH:
            return False
        raise
    return True


# The per-account browser lock is shared with the friend refresher, which now
# drives the same persistent profile; both helpers live in core.browser.
_acquire_browser_account_lock = acquire_browser_account_lock
_release_browser_account_lock = release_browser_account_lock


def _browser_account_timeout_seconds(friend_scan_config, target_count):
    raw_value = str(os.getenv("SPARKFLOW_BROWSER_ACCOUNT_TIMEOUT_SECONDS") or "").strip()
    if raw_value:
        try:
            return max(300, int(raw_value))
        except ValueError:
            logger.warning(
                "Invalid SPARKFLOW_BROWSER_ACCOUNT_TIMEOUT_SECONDS=%r, using calculated timeout",
                raw_value,
            )

    scan_seconds = int((friend_scan_config or {}).get("maxScanSeconds") or 300)
    # Bound one account run even if Playwright or the page wedges below our selector timeouts.
    return max(900, scan_seconds + 420 + max(1, target_count) * 240)


async def run_browser_tasks(
    active_config,
    browser_user_data,
    *,
    run_id="",
    fallback=False,
    allow_retry=False,
):
    if not browser_user_data:
        return

    send_strategy = _normalize_send_strategy(active_config)
    friend_scan_config = _normalize_friend_list_scan_config(active_config)
    profile_config = _normalize_persistent_profile_config(active_config)
    network_mode = await select_douyin_network_mode(CREATOR_HOME_URL)
    logger.info("Selected Douyin task network route=%s", network_mode)
    semaphore = asyncio.Semaphore(active_config["taskCount"] if active_config["multiTask"] else 1)
    tasks = []

    if profile_config["enabled"]:
        logger.info(
            "Browser sender persistent profiles enabled root=%s seedCookiesWhenEmpty=%s syncStoredCookiesBeforeRun=%s refreshStoredCookiesAfterLogin=%s",
            profile_config["root"],
            profile_config["seedCookiesWhenEmpty"],
            profile_config["syncStoredCookiesBeforeRun"],
            profile_config["refreshStoredCookiesAfterLogin"],
        )
        for user in browser_user_data:
            logger.info(
                "Using persistent browser sender for user=%s targetCount=%s",
                user.get("username", "unknown"),
                len(user["targets"]),
            )
            tasks.append(
                do_user_task(
                    None,
                    user,
                    semaphore,
                    _user_send_strategy(active_config, user, send_strategy),
                    profile_config,
                    friend_scan_config,
                    network_mode,
                    run_id=run_id,
                    fallback=fallback,
                    allow_retry=allow_retry,
                    message_config=account_effective_config(active_config, user),
                )
            )
        await asyncio.gather(*tasks)
        return

    playwright, browser = await get_browser(network_mode=network_mode)
    try:
        for user in browser_user_data:
            logger.info(
                "Using browser sender for user=%s targetCount=%s",
                user.get("username", "unknown"),
                len(user["targets"]),
            )
            tasks.append(
                do_user_task(
                    browser,
                    user,
                    semaphore,
                    _user_send_strategy(active_config, user, send_strategy),
                    profile_config,
                    friend_scan_config,
                    network_mode,
                    run_id=run_id,
                    fallback=fallback,
                    allow_retry=allow_retry,
                    message_config=account_effective_config(active_config, user),
                )
            )

        await asyncio.gather(*tasks)
    finally:
        try:
            await browser.close()
        finally:
            await playwright.stop()


async def do_user_task(
    browser,
    user,
    semaphore,
    send_strategy,
    profile_config,
    friend_scan_config,
    network_mode,
    *,
    run_id="",
    fallback=False,
    allow_retry=False,
    message_config=None,
):
    async with semaphore:
        account_name = user.get("username", "unknown")
        # 账号单独配了发送时段就只在这个时段内发；没配（空串）跟随全局调度。
        # 手动「测试发送」是强制语义，不受这里限制。
        window = str((send_strategy or {}).get("window") or "").strip()
        if window and not _force_resend() and not in_window(window, datetime.now().hour):
            logger.info(
                "Skipping account %s: outside its own send window %s", account_name, window
            )
            return
        account_lock_handle = None
        account_lock_path = None
        account_lock_token = None
        try:
            (
                account_lock_handle,
                account_lock_path,
                account_lock_token,
            ) = await _acquire_browser_account_lock(user, account_name)
            timeout_seconds = _browser_account_timeout_seconds(
                friend_scan_config,
                len(user.get("targets") or []),
            )
            logger.info(
                "Account %s browser sender timeout guard is %ss",
                account_name,
                timeout_seconds,
            )
            try:
                await asyncio.wait_for(
                    _do_user_task_locked(
                        browser,
                        user,
                        send_strategy,
                        profile_config,
                        friend_scan_config,
                        account_name,
                        network_mode,
                        run_id=run_id,
                        fallback=fallback,
                        allow_retry=allow_retry,
                        message_config=message_config,
                    ),
                timeout=timeout_seconds,
                )
            except asyncio.TimeoutError:
                attempted_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
                reason = f"browser sender exceeded {timeout_seconds}s timeout guard"
                logger.exception("Account %s browser sender timed out", account_name)
                for target_name in user.get("targets") or []:
                    _persist_browser_send_failure(
                        user,
                        target_name,
                        "",
                        "timeout",
                        reason,
                        attempted_at,
                    )
        finally:
            if account_lock_handle is not None:
                _release_browser_account_lock(
                    account_lock_handle,
                    account_lock_path,
                    account_lock_token,
                    account_name,
                )


async def _do_user_task_locked(
    browser,
    user,
    send_strategy,
    profile_config,
    friend_scan_config,
    account_name,
    network_mode,
    *,
    run_id="",
    fallback=False,
    allow_retry=False,
    message_config=None,
):
    cookies = user["cookies"]
    targets = _ordered_targets_for_run(user["targets"], send_strategy)
    start_delay = _random_delay_seconds(
        send_strategy,
        "accountStartDelaySecondsMin",
        "accountStartDelaySecondsMax",
    )
    await _sleep_with_log(start_delay, "Delaying browser sender start", account_name)

    owned_playwright = None
    profile_dir = None
    context = None
    try:
        if profile_config["enabled"]:
            owned_playwright, context, profile_dir = await get_persistent_browser_context(
                _account_profile_name(user),
                root=profile_config["root"],
                network_mode=network_mode,
            )
            logger.info("Opened persistent browser profile for %s at %s", account_name, profile_dir)
            if profile_config["syncStoredCookiesBeforeRun"]:
                await apply_stored_cookies_to_profile(context, cookies, account_name)
            elif profile_config["seedCookiesWhenEmpty"]:
                await apply_stored_cookies_to_profile(context, cookies, account_name, only_when_empty=True)
        else:
            context = await browser.new_context()
            await apply_stealth(context)

        context.set_default_navigation_timeout(120000)
        context.set_default_timeout(120000)
    except Exception:
        if context is not None:
            try:
                await context.close()
            except Exception:
                pass
        if owned_playwright is not None:
            try:
                await owned_playwright.stop()
            except Exception:
                pass
        raise
    yielded_targets = set()
    page = None
    uid_collector = None

    try:
        page = await context.new_page()
        # Passively read the friend uids the chat page requests by itself; no
        # request is built or replayed here.
        uid_collector = friend_identity.UserDetailCollector(account_name).attach(page)
        try:
            await retry_operation(
                "open creator home",
                page.goto,
                retries=3,
                delay=5,
                url=CREATOR_HOME_URL,
            )
            if not profile_config["enabled"]:
                await context.add_cookies(cookies)
            await retry_operation(
                "open chat page",
                page.goto,
                retries=3,
                delay=5,
                url=CREATOR_CHAT_URL,
            )
            await asyncio.sleep(3)
            await ensure_not_login_required(page, account_name, "open_chat_page")
            # 顺手记一下这个账号自己的头像（只读，抓不到就算了），账号页/发送设置
            # 用它替代首字母。
            try:
                avatar_url = await account_avatar.capture(page, account_name)
                if avatar_url:
                    account_avatar.persist(user, avatar_url)
            except Exception:  # noqa: BLE001 - 头像不影响发送
                logger.debug("account avatar capture failed for %s", account_name)
            if profile_config["enabled"] and profile_config["refreshStoredCookiesAfterLogin"]:
                await refresh_stored_cookies_from_profile(context, user, account_name)
        except Exception as exc:
            attempted_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
            category = classify_browser_failure("open_chat_page", exc)
            reason = str(exc)
            logger.exception("Account %s failed before target delivery", account_name)
            if _is_account_level_failure_category(category):
                _persist_account_send_failure(user, category, reason, attempted_at, targets)
            else:
                for target_name in targets:
                    _persist_browser_send_failure(user, target_name, "", category, reason, attempted_at)
            return

        logger.info("Account %s started the message flow", account_name)
        try:
            index_targets = targets
            last_message = ""
            schedule_now = datetime.now(_schedule_timezone())
            if not _friend_index_complete_today(user, schedule_now):
                index_targets = list(user.get("targets") or targets)
                logger.info(
                    "Account %s will refresh today's friend index while delivering targetCount=%s",
                    account_name,
                    len(targets),
                )
            async for target_name in scroll_and_select_user(
                page,
                user,
                account_name,
                targets,
                friend_scan_config,
                index_targets=index_targets,
                uid_collector=uid_collector,
            ):
                yielded_targets.add(target_name)
                # 每个会话单独计时：从选中这个会话开始，到这笔账记完为止。
                # 找下一个好友的滚动时间不属于任何一个会话，也就不计入任何一行。
                target_started = time.monotonic()
                message = ""
                chat_input = None
                last_own_message_before = None
                send_receipt = {}
                try:
                    await save_debug_artifacts(page, account_name, target_name, "selected-friend")
                    chat_input, selector_used = await locate_chat_input(page)
                    logger.info("Using chat input selector %s for %s/%s", selector_used, account_name, target_name)

                    previous_entry = dict(user.get("message_history") or {}).get(target_name) or {}
                    previous_message = str(previous_entry.get("message") or "")
                    plan = planned_messages(
                        previous_message=previous_message,
                        config=message_config,
                        last_message=last_message,
                    )
                    message = plan[0] if plan else ""
                    # 「全部发送」：第一条走原有流程，剩下的在这里补发（按设置的间隔）
                    extra_messages = plan[1:]
                    last_message = message
                    logger.info(
                        "Prepared message for %s/%s length=%s previousMatch=%s",
                        account_name,
                        target_name,
                        len(message),
                        bool(previous_message and previous_message == message),
                    )
                    last_own_message_before = await snapshot_last_own_message(
                        page,
                        chat_input=chat_input,
                    )
                    logger.info(
                        "Last own message before send for %s/%s length=%s",
                        account_name,
                        target_name,
                        len((last_own_message_before or {}).get("text", "")),
                    )

                    started = _mark_browser_target_in_flight(
                        user,
                        target_name,
                        run_id=run_id,
                        fallback=fallback,
                        allow_retry=allow_retry or _force_resend(),
                    )
                    if not started:
                        logger.info(
                            "Skipping browser send for %s/%s because it is already confirmed",
                            account_name,
                            target_name,
                        )
                        continue
                    emoji_name = emoji_token_name(message)
                    # 旧版界面没有表情面板（实测 [class*="emoji"] 一个都没有）。
                    # 这种情况直接跳过表情，别让它跑到点击阶段再报错。
                    if emoji_name and user.get("chat_emoji_supported") is False:
                        logger.warning(
                            "Skipping emoji %r for %s/%s: this account's Douyin UI has no emoji panel",
                            emoji_name,
                            account_name,
                            target_name,
                        )
                        emoji_name = None
                    if not emoji_name:
                        lines = message.split("\n")
                        typed_lines = []
                        for index, line in enumerate(lines):
                            typed_lines.append(line)
                            # 多行消息是逐行输入的（直接敲 "\n" 会被当成 Enter 提前发送），
                            # 所以校验目标必须是「已经输入的全部内容」，否则从第二行起
                            # 永远对不上，整条消息被判失败。
                            await type_into_chat(
                                page,
                                chat_input,
                                line,
                                append=index > 0,
                                expect="\n".join(typed_lines),
                            )
                            if index < len(lines) - 1:
                                await chat_input.press("Shift+Enter")

                        await save_debug_artifacts(page, account_name, target_name, "typed-message")
                    else:
                        logger.info(
                            "Prepared emoji %r for %s/%s (emoji is clicked, not typed)",
                            emoji_name,
                            account_name,
                            target_name,
                        )

                    im_observer_summary = await start_im_send_observer(page, account_name, target_name)
                    # Baseline the failure indicator while the message is still
                    # sitting in the input: anything on the page now predates
                    # this send and must not veto the confirmation below.
                    pre_send_indicator = await _detect_send_failure_indicator(page)
                    if emoji_name:
                        sent_ok, detail = await deliver_emoji_message(
                            page,
                            chat_input,
                            emoji_name,
                            before_snapshot=last_own_message_before,
                            before_indicator=pre_send_indicator,
                            account_name=account_name,
                            target_name=target_name,
                        )
                    else:
                        logger.info("Pressing Enter to send message for %s/%s", account_name, target_name)
                        await chat_input.press("Enter")
                        sent_ok, detail = await confirm_message_sent(
                            page,
                            chat_input,
                            message,
                            before_snapshot=last_own_message_before,
                            before_indicator=pre_send_indicator,
                        )
                        if not sent_ok:
                            # 兜底：某些版本吞 Enter，点「发送」按钮再确认一次
                            clicked = await click_send_button(page)
                            if clicked:
                                logger.info(
                                    "Enter did not confirm for %s/%s; clicked send button via %s",
                                    account_name,
                                    target_name,
                                    clicked,
                                )
                                sent_ok, detail = await confirm_message_sent(
                                    page,
                                    chat_input,
                                    message,
                                    before_snapshot=last_own_message_before,
                                    before_indicator=pre_send_indicator,
                                )
                    im_summary = await im_observer_summary()
                    logger.info(
                        "IM send observer summary for %s/%s: request=%s response=%s events=%s error=%s",
                        account_name,
                        target_name,
                        im_summary.get("send_request_seen"),
                        im_summary.get("send_response_seen"),
                        im_summary.get("events"),
                        im_summary.get("error", ""),
                    )
                    send_receipt = im_summary.get("send_receipt") or {}
                    server_ok = bool(send_receipt.get("ok"))
                    detail = (
                        f"{detail}; im_observer request={im_summary.get('send_request_seen')} "
                        f"response={im_summary.get('send_response_seen')} serverOk={server_ok} "
                        f"logid={send_receipt.get('logid', '')} reason={send_receipt.get('reason', '')}"
                    )
                    await save_debug_artifacts(page, account_name, target_name, "after-send")

                    # 裁决权在页面，不在回执。定义是「本机看到了这条消息发出去」：
                    # 输入框已清空 + 会话里出现对应的自己消息 + 没有新增失败标记，
                    # 这三件事都由 confirm_message_sent 判定并体现在 sent_ok 上。
                    # 回执只做两件事：留证据、以及在服务端明确拒绝时否决。
                    if im_summary.get("enabled"):
                        rejection = _receipt_rejection(send_receipt)
                        if rejection:
                            # 服务端明确说这条消息不行（限流 / 非好友 / 仅自己可见），
                            # 这种情况即使气泡出现了，对方也收不到。
                            raise BrowserSendRejected(
                                "server refused the message "
                                f"({rejection.get('key')}={rejection.get('value')}); {detail}",
                                rejection,
                            )
                        if not im_summary.get("send_request_seen"):
                            logger.warning(
                                "IM observer missed the send request for %s/%s; trusting the page",
                                account_name,
                                target_name,
                            )
                        if not im_summary.get("send_response_seen"):
                            logger.warning(
                                "IM observer missed the send response for %s/%s; trusting the page",
                                account_name,
                                target_name,
                            )
                        http_status = send_receipt.get("httpStatus")
                        if isinstance(http_status, int) and not 200 <= http_status < 300:
                            # A 4xx answer is the server refusing this message
                            # (rate limit / not a friend / visibility). Raise the
                            # typed refusal so the page bubble cannot rewrite it
                            # as sent: a plain RuntimeError fell into the
                            # "unknown receipt, trust the page" recovery path.
                            # 5xx stays a plain error — that outcome really is
                            # unknown, so the bubble remains the best evidence.
                            if 400 <= http_status < 500:
                                raise BrowserSendRejected(
                                    "server answered http "
                                    f"{http_status}; {detail}",
                                    {
                                        "key": "httpStatus",
                                        "value": http_status,
                                    },
                                )
                            raise RuntimeError(
                                f"server answered http {http_status}; {detail}"
                            )
                    if not sent_ok:
                        raise RuntimeError(f"page did not show the message leaving; {detail}")

                    logger.info("Message send confirmed on page for %s/%s: %s", account_name, target_name, detail)
                    _persist_browser_send_success(
                        user,
                        target_name,
                        message,
                        datetime.now(timezone.utc).isoformat(timespec="seconds"),
                        server_receipt=send_receipt,
                        # The observer proves the server accepted the message; the
                        # own-message bubble count proves the page rendered it. With
                        # the observer enabled only the former was required, so a
                        # receipt without a visible bubble used to count as success.
                        dom_bubble_seen=bool(sent_ok),
                        elapsed_ms=_elapsed_ms(target_started),
                    )
                    if sent_ok and extra_messages:
                        for extra in extra_messages:
                            await send_followup_message(
                                page, chat_input, extra, account_name, target_name
                            )
                            gap = _random_delay_seconds(
                                send_strategy,
                                "messageIntervalSecondsMin",
                                "messageIntervalSecondsMax",
                            )
                            await _sleep_with_log(
                                gap, "Delaying next message to the same target", account_name
                            )
                    interval = _random_delay_seconds(
                        send_strategy,
                        "messageIntervalSecondsMin",
                        "messageIntervalSecondsMax",
                    )
                    await _sleep_with_log(interval, "Delaying next browser message", account_name)
                except Exception as exc:
                    sent_ok = False
                    detail = ""
                    if message:
                        sent_ok, detail = await detect_message_already_sent(
                            page,
                            chat_input,
                            message,
                            before_snapshot=last_own_message_before,
                        )
                    if _should_persist_recovered_browser_evidence(
                        sent_ok,
                        exc,
                    ):
                        logger.warning(
                            "Recovered send outcome for %s/%s after failure: %s",
                            account_name,
                            target_name,
                            detail,
                        )
                        verified_at = datetime.now(timezone.utc).isoformat(
                            timespec="seconds"
                        )
                        _persist_browser_recovery_outcome(
                            user,
                            target_name,
                            message,
                            verified_at,
                            detail=detail,
                            # 回执只留作诊断，落账不再看它强弱
                            server_receipt=send_receipt,
                            elapsed_ms=_elapsed_ms(target_started),
                        )
                        continue

                    logger.exception("Send flow failed for %s/%s", account_name, target_name)
                    await save_debug_artifacts(page, account_name, target_name, "send-error")
                    category = classify_browser_failure("send_flow", exc)
                    reason = str(exc)
                    is_login_required, login_detail = await _page_has_login_required_prompt(page)
                    if is_login_required:
                        category = "login_required"
                        reason = f"{reason}\n{login_detail}"
                        logger.warning(
                            "Account %s hit login_required during send flow: %s",
                            account_name,
                            login_detail,
                        )
                    if _is_stop_account_category(category):
                        affected_targets = [
                            target_name,
                            *[target for target in targets if target not in yielded_targets],
                        ]
                        attempted_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
                        _persist_account_send_failure(
                            user,
                            category,
                            reason,
                            attempted_at,
                            affected_targets,
                        )
                        return
                    _persist_browser_send_failure(
                        user,
                        target_name,
                        message,
                        category,
                        reason,
                        datetime.now(timezone.utc).isoformat(timespec="seconds"),
                        server_receipt=send_receipt,
                        elapsed_ms=_elapsed_ms(target_started),
                    )
                    interval = _failure_backoff_seconds(send_strategy)
                    await _sleep_with_log(interval, "Delaying next browser message after failure", account_name)
        except Exception as exc:
            remaining_targets = [target for target in targets if target not in yielded_targets]
            attempted_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
            category = classify_browser_failure("friend_list", exc)
            reason = str(exc)
            is_login_required, login_detail = await _page_has_login_required_prompt(page)
            if is_login_required:
                category = "login_required"
                reason = f"{reason}\n{login_detail}"
            logger.exception("Target selection failed for %s", account_name)
            if _is_account_level_failure_category(category):
                _persist_account_send_failure(user, category, reason, attempted_at, remaining_targets)
            else:
                for target_name in remaining_targets:
                    _persist_browser_send_failure(user, target_name, "", category, reason, attempted_at)
            return

        missing_targets = [target for target in targets if target not in yielded_targets]
        if missing_targets:
            attempted_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
            for target_name in missing_targets:
                _persist_browser_send_failure(
                    user,
                    target_name,
                    "",
                    "friend_not_found",
                    "target not selected from friend list",
                    attempted_at,
                )
    finally:
        if uid_collector is not None:
            uid_collector.detach()
        if page is not None:
            try:
                await page.close()
            except Exception:
                pass
        try:
            await context.close()
        finally:
            if owned_playwright is not None:
                try:
                    await owned_playwright.stop()
                except Exception:
                    pass


async def runTasks():
    global _ACTIVE_RUN_ID
    active_config = get_config(force_reload=True)
    all_user_data = get_userData(force_reload=True)
    requested_refs = _requested_account_refs()
    if requested_refs is not None:
        all_user_data = [user for user in all_user_data if user.get("account_ref") in requested_refs]
    active_user_data = [user for user in all_user_data if user.get("enabled", True)]
    disabled_user_data = [user for user in all_user_data if not user.get("enabled", True)]

    # 「好友续火花」通道开关：accountSettings[key].streakEnabled。
    # 账号总开关是 usersData.json 的 enabled（群聊保活一起停），这里只挡续火花。
    # 「测试发送」是显式强制语义（SPARKFLOW_FORCE_RESEND=1），不挡。
    if not _force_resend():
        streak_off = [
            user for user in active_user_data if not account_streak_enabled(active_config, user)
        ]
        if streak_off:
            logger.info(
                "Skipping accounts with 续火花 switch off: %s",
                ", ".join(
                    str(user.get("username") or user.get("unique_id") or "unknown")
                    for user in streak_off
                ),
            )
            active_user_data = [
                user for user in active_user_data if account_streak_enabled(active_config, user)
            ]

    logger.info("Starting tasks with config")
    logger.info("multiTask=%s taskCount=%s", active_config["multiTask"], active_config["taskCount"])
    send_strategy = active_config.get("sendStrategy", {}) or {}
    logger.info(
        "messageConfig templateConfigured=%s variantCount=%s shuffleTargets=%s",
        bool(str(active_config.get("messageTemplate") or "").strip()),
        len(send_strategy.get("messageVariants") or []),
        bool(send_strategy.get("shuffleTargets", True)),
    )
    logger.info("hitokotoTypeCount=%s", len(active_config.get("hitokotoTypes") or []))
    logger.info("enabledUsers=%s disabledUsers=%s", len(active_user_data), len(disabled_user_data))
    for user in active_user_data:
        logger.info("user=%s targetCount=%s", user.get("username", "unknown"), len(user["targets"]))
    for user in disabled_user_data:
        logger.info("skipping disabled user=%s", user.get("username", "unknown"))

    run_id = uuid.uuid4().hex
    started_at = datetime.now(timezone.utc)
    _ACTIVE_RUN_ID = run_id
    run_status = "completed"

    try:
        if not active_user_data:
            run_status = "skipped_no_enabled_accounts"
            logger.warning("No enabled accounts are available for the task run")
            return

        runnable_user_data = _prepare_active_users_for_run(
            active_config,
            active_user_data,
        )
        if not runnable_user_data:
            run_status = "skipped_no_runnable_accounts"
            return

        for user in runnable_user_data:
            streak_state.reconcile_account(user, started_at)

        with task_run_lock():
            protocol_user_data, browser_user_data = _split_sender_modes(active_config, runnable_user_data)
            if protocol_user_data:
                try:
                    await run_protocol_tasks(
                        active_config,
                        protocol_user_data,
                        build_message,
                        run_id=run_id,
                    )
                except Exception as exc:
                    logger.error(
                        "Protocol sender run failed before fallback selection: %s",
                        exc,
                    )
                fallback_users = _prepare_protocol_fallback_users(
                    active_config,
                    protocol_user_data,
                )
                if fallback_users:
                    logger.info(
                        "Running browser fallback for %s protocol-failed targets",
                        sum(len(user.get("targets") or []) for user in fallback_users),
                    )
                    await run_browser_tasks(
                        active_config,
                        fallback_users,
                        fallback=True,
                    )
            await run_browser_tasks(active_config, browser_user_data)
    except TaskRunAlreadyInProgress:
        run_status = "skipped_task_in_progress"
        logger.warning("Skipping task run because another task run is already in progress")
    except Exception:
        run_status = "failed"
        raise
    finally:
        try:
            finished_users = get_userData(force_reload=True)
            _append_streak_run_report(
                run_id,
                started_at,
                active_config,
                finished_users,
                run_status=run_status,
            )
            try:
                notifications.notify_run_finished(
                    run_id,
                    run_status,
                    active_config,
                    finished_users,
                    schedule_tz=_schedule_timezone(),
                    send_window=_normalize_send_window(active_config),
                    manual_run=_is_manual_run(),
                    fallback_run=_is_fallback_run(),
                )
            except Exception as exc:
                logger.warning("run notification hook failed: %s", type(exc).__name__)
        finally:
            _ACTIVE_RUN_ID = ""


class TaskRunAlreadyInProgress(RuntimeError):
    """Raised when a live task process already owns the global run lock."""


@contextmanager
def task_run_lock(path=None):
    lock_path = Path(path) if path is not None else Path("logs/task.run.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    guard = FileLock(f"{lock_path}.guard", timeout=0)
    try:
        guard.acquire()
    except FileLockTimeout as exc:
        raise TaskRunAlreadyInProgress(
            "another task run is already in progress"
        ) from exc

    token = uuid.uuid4().hex
    temp_path = lock_path.with_name(f".{lock_path.name}.{token}.tmp")
    metadata = json.dumps(
        {
            "pid": os.getpid(),
            "token": token,
            "createdAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        },
        ensure_ascii=False,
    )
    try:
        temp_path.write_text(metadata + "\n", encoding="utf-8")
        os.replace(temp_path, lock_path)
        yield
    finally:
        try:
            current = json.loads(lock_path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            current = {}
        if str(current.get("token") or "") == token:
            try:
                lock_path.unlink()
            except FileNotFoundError:
                pass
        try:
            temp_path.unlink()
        except FileNotFoundError:
            pass
        guard.release()
