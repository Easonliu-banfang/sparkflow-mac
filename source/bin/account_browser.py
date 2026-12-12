#!/usr/bin/env python3
"""给单个账号打开一个**看得见**的浏览器，用于调试。

账号页的「打开浏览器」按钮点下去就是跑这个脚本。它做三件事：

1. 拿这个账号自己的浏览器档案（``state/browser-profiles/uid-xxx``）和保存
   的 cookies，起一个非 headless 的 Chromium —— 就是发送/巡查用的那一个，
   不是另开一个空浏览器。
2. 打开抖音创作者中心的私信页，把窗口提到最前。
3. 一直等到用户自己关掉窗口，然后释放账号锁并退出。

为什么要独立进程：Web 控制台是 uvicorn，浏览器要活到用户关掉为止，不能
挂在某个 HTTP 请求上；同时账号锁（``logs/browser-account-locks``）必须由
真正驱动浏览器的那个进程持有，否则发送任务会以为这个账号空闲。

用法：
    venv/bin/python bin/account_browser.py --unique-id 123456
    venv/bin/python bin/account_browser.py --account-ref acc-xxxx
"""
import argparse
import asyncio
import json
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path

BASE = Path.home() / "Library" / "Application Support" / "DouYinSparkFlow"
APP = BASE / "app"
STATE = BASE / "state"
sys.path.insert(0, str(APP))

from core.browser import (  # noqa: E402
    account_profile_name,
    acquire_browser_account_lock,
    get_persistent_browser_context,
    normalize_persistent_profile_config,
    release_browser_account_lock,
)
from core.friends import CHAT_PAGE_URL  # noqa: E402
from utils.config import get_config, get_userData  # noqa: E402

STATE_FILE = STATE / "account-browser.json"
# 用户点了按钮到浏览器起来，中间要抢账号锁、起 Chromium、加载页面。等太久
# 会让人以为「点了没反应」，所以这里只给很短的时间，抢不到就直接报错。
LOCK_WAIT_SECONDS = 15
PAGE_LOAD_TIMEOUT_MS = 90000


def log(message):
    # 只写 stdout：Web 控制台启动这个脚本时已经把 stdout 重定向到
    # logs/account-browser.log，再自己写一遍文件会出现两条一模一样的行。
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"{stamp} account-browser: {message}", flush=True)


def _state_key(account):
    """状态文件的键：优先 account_ref，其次 unique_id。

    多账号时每个账号一条，不能整份文件只存一个人 —— 否则 A 还开着浏览器，
    B 的启动进程写状态时会被「别的进程正开着」挡掉，B 永远显示没打开。
    """
    return str((account or {}).get("account_ref") or (account or {}).get("unique_id") or "").strip()


def _read_all_states():
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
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


def _read_state(key):
    return dict(_read_all_states().get(key) or {})


def _pid_alive(pid):
    try:
        os.kill(int(pid), 0)
    except (TypeError, ValueError, ProcessLookupError):
        return False
    except PermissionError:
        return True
    except OSError:
        return True
    return True


def _state_owned_by_other(key, states=None):
    """同一个账号的浏览器正被另一个进程开着时，本进程不许覆盖它的状态。

    用户连点两下、或者页面自动重试时会出现第二个进程：它抢不到账号锁，
    如果照样把状态写成 starting/busy，就会把「已经打开」这件事擦掉，
    页面上又变成「没打开」。
    """
    states = _read_all_states() if states is None else states
    state = states.get(key) or {}
    if state.get("state") != "open":
        return False
    pid = state.get("pid")
    return bool(pid) and int(pid) != os.getpid() and _pid_alive(pid)


def _write_state(key, payload):
    if not key:
        return False
    states = _read_all_states()
    if _state_owned_by_other(key, states):
        return False
    states[key] = payload
    try:
        STATE.mkdir(parents=True, exist_ok=True)
        STATE_FILE.write_text(
            json.dumps({"accounts": states}, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        return True
    except OSError:
        return False


def _clear_state(key):
    """只清自己那条；别的账号（或同账号的另一个进程）开着就留着。"""
    states = _read_all_states()
    entry = states.get(key) or {}
    pid = entry.get("pid")
    if pid and int(pid) != os.getpid():
        return
    states.pop(key, None)
    try:
        if states:
            STATE_FILE.write_text(
                json.dumps({"accounts": states}, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
        else:
            STATE_FILE.unlink()
    except OSError:
        pass


def _find_account(unique_id="", account_ref=""):
    wanted_id = str(unique_id or "").strip()
    wanted_ref = str(account_ref or "").strip()
    for account in get_userData(force_reload=True) or []:
        if wanted_ref and str(account.get("account_ref") or "") == wanted_ref:
            return account
        if wanted_id and str(account.get("unique_id") or "") == wanted_id:
            return account
    return None


def _activate_window():
    """把 Playwright 起的 Chromium 提到最前（bring_to_front 只管标签页）。"""
    if sys.platform != "darwin":
        return False
    roots = []
    configured = str(os.getenv("PLAYWRIGHT_BROWSERS_PATH") or "").strip()
    if configured:
        roots.append(Path(configured).expanduser())
    roots.append(BASE / "ms-playwright")
    for root in roots:
        try:
            candidates = sorted(root.glob("chromium-*/chrome-mac/Chromium.app"))
        except OSError:
            candidates = []
        for bundle in candidates:
            try:
                subprocess.run(
                    ["/usr/bin/open", "-a", str(bundle)],
                    timeout=5,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                )
                return True
            except (OSError, subprocess.SubprocessError):
                continue
    return False


async def run(unique_id="", account_ref=""):
    account = _find_account(unique_id=unique_id, account_ref=account_ref)
    if account is None:
        log("account not found")
        _write_state(
            str(unique_id or account_ref or ""),
            {"state": "error", "reason": "账号不存在", "pid": os.getpid()},
        )
        return 2

    state_key = _state_key(account)

    name = str(account.get("username") or account.get("unique_id") or "unknown")
    profile_name = account_profile_name(account)
    lock = None
    playwright = context = None
    try:
        try:
            lock = await acquire_browser_account_lock(
                account, name, wait_seconds=LOCK_WAIT_SECONDS, poll_seconds=1
            )
        except Exception as exc:  # noqa: BLE001
            log(f"account lock unavailable: {exc}")
            _write_state(
                state_key,
                {
                    "state": "busy",
                    "account": name,
                    "pid": os.getpid(),
                    "reason": "这个账号的浏览器正被发送或巡查任务占用，请稍后再试",
                },
            )
            return 3

        # 拿到锁才写状态：没抢到锁的进程不该声称「正在启动」。
        _write_state(
            state_key,
            {
                "state": "starting",
                "account": name,
                "uniqueId": str(account.get("unique_id") or ""),
                "accountRef": str(account.get("account_ref") or ""),
                "profile": profile_name,
                "pid": os.getpid(),
                "startedAt": datetime.now().isoformat(timespec="seconds"),
            }
        )

        config = get_config(force_reload=True) or {}
        profile_config = normalize_persistent_profile_config(config)
        cookies = list(account.get("cookies") or [])

        # GUI=True 才是非 headless：这个浏览器的意义就是给人看。
        playwright, context, profile_dir = await get_persistent_browser_context(
            profile_name,
            GUI=True,
            root=profile_config["root"],
        )
        context.set_default_navigation_timeout(PAGE_LOAD_TIMEOUT_MS)
        context.set_default_timeout(PAGE_LOAD_TIMEOUT_MS)
        if cookies:
            try:
                await context.add_cookies(cookies)
            except Exception as exc:  # noqa: BLE001 - 档案里可能已经有登录态
                log(f"add_cookies failed: {exc}")

        page = context.pages[0] if context.pages else await context.new_page()

        closed = asyncio.Event()

        def _on_close(*_args):
            closed.set()

        # 只监听「浏览器/上下文」的关闭，**不监听 page**：
        # 扫码时抖音的登录页会换页/开新标签，旧 page 被关掉是正常现象，
        # 之前把它当成「用户关窗」，于是刚扫上就整个窗口被销毁，来不及点保存。
        for target in (context,):
            for method_name in ("on", "add_listener"):
                register = getattr(target, method_name, None)
                if callable(register):
                    try:
                        register("close", _on_close)
                        break
                    except Exception:  # noqa: BLE001
                        continue

        try:
            await page.goto(CHAT_PAGE_URL, wait_until="domcontentloaded")
        except Exception as exc:  # noqa: BLE001 - 打开窗口本身就是目的
            log(f"goto chat page failed: {exc}")

        _write_state(
            state_key,
            {
                "state": "open",
                "account": name,
                "uniqueId": str(account.get("unique_id") or ""),
                "accountRef": str(account.get("account_ref") or ""),
                "profile": profile_name,
                "profileDir": str(profile_dir),
                "pid": os.getpid(),
                "startedAt": datetime.now().isoformat(timespec="seconds"),
            }
        )
        log(f"opened profile={profile_name} for {name}")
        _activate_window()

        # 一直等，直到用户自己把窗口关掉（保存登录状态是抖音自己的弹窗，
        # 必须由用户在页面里点，我们绝不替他点、也绝不提前关窗）。
        await closed.wait()
        log("browser window closed by user")
        return 0
    finally:
        for closer in (getattr(context, "close", None), getattr(playwright, "stop", None)):
            if closer is None:
                continue
            try:
                await closer()
            except Exception:  # noqa: BLE001
                pass
        if lock is not None:
            try:
                release_browser_account_lock(*lock, name)
            except Exception:  # noqa: BLE001
                pass
        _clear_state(state_key)


def main():
    parser = argparse.ArgumentParser(description="Open one account's browser for debugging")
    parser.add_argument("--unique-id", default="")
    parser.add_argument("--account-ref", default="")
    args = parser.parse_args()
    if not args.unique_id and not args.account_ref:
        parser.error("either --unique-id or --account-ref is required")
    try:
        return asyncio.run(run(args.unique_id, args.account_ref))
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
