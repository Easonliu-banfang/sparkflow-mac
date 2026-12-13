import asyncio
import json
import logging
import os
import re
import subprocess
import sys
import time
import traceback
import uuid
from datetime import datetime, timezone
from pathlib import Path

from filelock import FileLock, Timeout as FileLockTimeout
from playwright.async_api import async_playwright
from rich.console import Console

from utils.config import (
    DEBUG,
    Environment,
    douyin_proxy_url,
    get_app_settings,
    get_environment,
    normalize_unique_id,
)


console = Console()
# Attach to the logger the app configures (core.tasks / core.friends call
# setup_logger). Looking it up by name keeps this module free of import-time
# side effects such as creating logs/.
logger = logging.getLogger("app")
PLAYWRIGHT_BROWSERS_PATH = "../chrome"
DEFAULT_PROFILE_ROOT = "/opt/douyin-sparkflow/state/browser-profiles"
BROWSER_ACCOUNT_LOCK_DIR = "logs/browser-account-locks"

# Chromium normally starts in a couple of seconds; anything near this ceiling
# means the profile is held by another process rather than merely slow.
PROFILE_LAUNCH_TIMEOUT_SECONDS = 120


def _profile_lock_owner_pid(lock_path):
    """Chromium stores ``<hostname>-<pid>`` in the SingletonLock symlink."""
    try:
        target = os.readlink(lock_path)
    except OSError:
        return None
    host, _, pid = str(target).rpartition("-")
    if host and pid.isdigit():
        return int(pid)
    return None


def _pid_is_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return True
    return True


def clear_stale_profile_locks(profile_dir):
    """Drop Chromium singleton files whose owning process no longer exists.

    A killed run leaves ``SingletonLock`` behind; the next ``launch_persistent
    _context`` then waits on it for many minutes and logs nothing at all, which
    is what makes a normal run look like it is crawling.
    """
    removed = []
    for name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
        path = Path(profile_dir) / name
        if not path.exists() and not path.is_symlink():
            continue
        pid = _profile_lock_owner_pid(path) if name == "SingletonLock" else None
        if pid and _pid_is_alive(pid):
            continue
        try:
            path.unlink()
            removed.append(name)
        except OSError:
            pass
    if removed:
        logger.info(
            "Cleared stale Chromium profile lock(s) %s in %s", ", ".join(removed), profile_dir
        )
    return removed


def _local_browser_bundle_path():
    return Path(__file__).resolve().parent / PLAYWRIGHT_BROWSERS_PATH


def configure_playwright_environment():
    if os.getenv("PLAYWRIGHT_BROWSERS_PATH"):
        return

    env = get_environment()
    if env == Environment.PACKED:
        bundle_path = Path(sys.executable).resolve().parent / PLAYWRIGHT_BROWSERS_PATH
    else:
        bundle_path = _local_browser_bundle_path()

    if bundle_path.exists():
        os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(bundle_path.resolve())
        return

    # macOS 桌面封装：crontab / 命令行直接调用 main.py 时没有外壳注入的环境变量，
    # 回落到 App 自带的浏览器目录；否则 Playwright 会去默认缓存路径找，
    # 报 "Executable doesn't exist"，定时任务全部失败。
    if sys.platform == "darwin":
        bundled = Path.home() / "Library" / "Application Support" / "DouYinSparkFlow" / "ms-playwright"
        if bundled.exists():
            os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(bundled)


def _headless_for(GUI=False):
    headful_env = str(os.getenv("SPARKFLOW_BROWSER_HEADFUL") or "").strip().lower()
    if headful_env in {"1", "true", "yes", "on"}:
        return False

    headless = not GUI
    if get_environment() == Environment.LOCAL and DEBUG:
        headless = False
    return headless


# Chromium 141 对应的 macOS Chrome UA。Playwright 升级内核时把版本号同步一下即可，
# UA 版本滞后本身不是异常特征，但 "HeadlessChrome" 这个字符串是硬标记。
_DESKTOP_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/141.0.0.0 Safari/537.36"
)


def anti_detection_args():
    """给任何要启动 Chromium 的地方共用反自动化参数（登录窗口也用它）。"""
    args = ["--disable-blink-features=AutomationControlled", f"--user-agent={_DESKTOP_UA}"]
    if sys.platform.startswith("linux"):
        args.extend(["--no-sandbox", "--disable-dev-shm-usage"])
    else:
        # Playwright 默认会给 Chromium 补 --no-sandbox；这在本机开真沙箱会失败
        # （sandbox initialization failed），只能留着它，再用 --test-type 把
        # 「不受支持的命令行标记」那条黄条压掉。
        args.append("--test-type")
    return args


def _browser_args():
    """启动参数。

    ``--no-sandbox`` / ``--disable-dev-shm-usage`` 是 Linux 容器里的老问题用的，
    在 macOS 上传了反而会触发 Chrome 的「不受支持的命令行标记」黄条——
    等于又给自己贴了个身份标签，所以只在 Linux 下加。
    """
    args = [
        # 去掉「Chrome 正受到自动测试软件的控制」这条自报身份的提示。
        # 只影响启动参数，不改无头模式，也不影响页面自动化行为。
        "--disable-blink-features=AutomationControlled",
        # 无头 Chromium 的 UA 里带 HeadlessChrome，这是最直白的自动化标记。
        # 换成同版本号的正常 Chrome UA；无头模式不变（依然不弹窗、不抢焦点）。
        f"--user-agent={_DESKTOP_UA}",
    ]
    if sys.platform.startswith("linux"):
        args.extend(["--no-sandbox", "--disable-dev-shm-usage"])
    else:
        # Playwright 会自己补 --no-sandbox（本机开真沙箱会失败），
        # 这条黄条靠 --test-type 才能压掉。
        args.append("--test-type")
    return args


# 页面里的 navigator.webdriver 是自动化最明显的指纹之一。
# 用 init script 把它隐藏掉；写法保持简单，避免留下 getter 覆盖痕迹。
_STEALTH_SCRIPT = """
Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
"""


async def apply_stealth(context):
    """给新建的 context 挂上最小化的反自动化指纹修正。"""
    try:
        await context.add_init_script(_STEALTH_SCRIPT)
    except Exception:  # noqa: BLE001 - 加不上也不能影响主流程
        pass
    return context


def _douyin_network_mode():
    settings = get_app_settings(force_reload=True)
    return str(
        os.getenv("SPARKFLOW_DOUYIN_NETWORK_MODE")
        or settings.get("douyin_network_mode", "direct")
    ).strip().lower()


def douyin_network_modes():
    # Direct is the default; Mihomo is the fallback unless explicitly selected.
    mode = _douyin_network_mode()
    if mode == "mihomo":
        return ("mihomo",)
    return ("direct", "mihomo")


def _douyin_browser_proxy(network_mode=None):
    # Return an explicit proxy URL for Douyin traffic, or None for direct.
    settings = get_app_settings(force_reload=True)
    mode = str(network_mode or _douyin_network_mode()).strip().lower()
    if mode != "mihomo":
        return None
    return douyin_proxy_url(settings) or None


def _browser_launch_options(GUI=False, network_mode=None):
    args = _browser_args()
    proxy = _douyin_browser_proxy(network_mode=network_mode)
    if proxy:
        return {
            "headless": _headless_for(GUI),
            "args": args,
            "proxy": {"server": proxy},
            "ignore_default_args": ["--enable-automation"],
        }
    args.append("--no-proxy-server")
    return {
        "headless": _headless_for(GUI),
        "args": args,
        "ignore_default_args": ["--enable-automation"],
    }


async def select_douyin_network_mode(target_url):
    # Select the first route that can load the target before a task starts.
    failures = []
    for network_mode in douyin_network_modes():
        playwright = browser = page = None
        try:
            playwright, browser = await get_browser(network_mode=network_mode)
            page = await browser.new_page()
            response = await page.goto(target_url, wait_until="commit", timeout=30000)
            status = response.status if response is not None else None
            if status is not None and status < 500:
                return network_mode
            failures.append(f"{network_mode}: HTTP {status}")
        except Exception as exc:
            failures.append(f"{network_mode}: {exc}")
        finally:
            if page:
                try:
                    await page.close()
                except Exception:
                    pass
            if browser:
                try:
                    await browser.close()
                except Exception:
                    pass
            if playwright:
                try:
                    await playwright.stop()
                except Exception:
                    pass
    raise RuntimeError(f"Douyin network preflight failed: {'; '.join(failures)}")


def sanitize_profile_name(value):
    raw = str(value or "").strip()
    if not raw:
        raw = "unknown"
    safe = re.sub(r"[^0-9A-Za-z._-]+", "_", raw)
    safe = safe.strip("._-") or "unknown"
    return safe[:80]


def browser_profile_root(root=None):
    configured = (
        root
        or os.getenv("SPARKFLOW_BROWSER_PROFILE_ROOT")
        or DEFAULT_PROFILE_ROOT
    )
    return Path(configured)


def account_profile_name(user):
    """Stable per-account profile directory name, shared by sender and refresher."""
    account = user or {}
    unique_id = normalize_unique_id(account.get("unique_id"))
    username = str(account.get("username") or "").strip()
    if unique_id:
        # The raw uid lands in a directory name, so it must never carry a path
        # separator. Digit-only and plain-token uids sanitize to themselves, so
        # existing profiles keep their names; only unsafe input changes.
        return f"uid-{sanitize_profile_name(unique_id)}"
    if username:
        return f"user-{sanitize_profile_name(username)}"
    return "unknown"


def normalize_persistent_profile_config(active_config):
    """Read persistent-profile settings; the sender and refresher share defaults."""
    raw = (active_config or {}).get("persistentBrowserProfiles", {}) or {}
    return {
        "enabled": bool(raw.get("enabled", False)),
        "root": str(
            os.getenv("SPARKFLOW_BROWSER_PROFILE_ROOT")
            or raw.get("root")
            or DEFAULT_PROFILE_ROOT
        ),
        "seedCookiesWhenEmpty": bool(raw.get("seedCookiesWhenEmpty", True)),
        "syncStoredCookiesBeforeRun": bool(raw.get("syncStoredCookiesBeforeRun", True)),
        "refreshStoredCookiesAfterLogin": bool(
            raw.get("refreshStoredCookiesAfterLogin", True)
        ),
    }


async def first_scrollable_element(page, selectors, *, probe_timeout_ms=2000):
    """Return ``(selector, handle)`` for the first element that can scroll.

    Douyin renders several zero-height ``[role=grid]`` nodes next to the real
    list, so a plain ``locator.first`` silently picks a hidden one and every
    scroll is a no-op. Iterate the matches, prefer one that actually has content
    below the fold, and only fall back to a rendered-but-unscrollable container
    (a list short enough to fit entirely). The short probe timeout also keeps a
    stale selector from burning the full navigation budget.
    """
    rendered = []
    for selector in selectors:
        try:
            locator = page.locator(selector)
            count = await locator.count()
        except Exception:
            continue
        for index in range(min(count, 8)):
            try:
                handle = await locator.nth(index).element_handle(
                    timeout=probe_timeout_ms
                )
            except Exception:
                continue
            if not handle:
                continue
            try:
                metrics = await page.evaluate(
                    """(element) => ({
                        clientHeight: element.clientHeight,
                        scrollHeight: element.scrollHeight,
                    })""",
                    handle,
                )
            except Exception:
                continue
            client_height = int(metrics.get("clientHeight") or 0)
            if client_height <= 0:
                continue
            if int(metrics.get("scrollHeight") or 0) > client_height:
                # A container with content below the fold is the real list.
                return selector, handle
            rendered.append((selector, handle))
    if rendered:
        # Nothing on this page can scroll: every row is already rendered.
        return rendered[0]
    return "", None


# 抖音聊天页在 2026-11/12 改版，新旧两套 DOM 可能同时存在（取决于灰度、
# 页面是否打开会话、以及是否命中缓存）。所有脚本统一用下面这组选择器，
# 不能只认其中一套：旧版行是 li.semi-list-item + item-header-name-*，
# 新版行是 div[data-e2e="conversation-item"] + conversationConversationItemtitle。
CONVERSATION_ROW_SELECTORS = (
    '[data-e2e="conversation-item"]',
    '#sub-app [class*="conversationConversationItemwrapper"]',
    '#sub-app li[role="listitem"]:has([class*="item-header-name-"])',
    '#sub-app li.semi-list-item:has([class*="item-header-name-"])',
    # 新版把 role="listitem" / semi-list-item 都去掉了，行就是普通 li；
    # 只要能找到「昵称节点」就当它是会话行，避免整列表匹配不上。
    '#sub-app li:has([class*="item-header-name-"])',
    '#sub-app [class*="semi-list-item"]:has([class*="item-header-name-"])',
    # 真实属性是 role="list-item"（带连字符），不是 listitem
    '#sub-app [role="list-item"]:has([class*="item-header-name-"])',
    '#sub-app [role="list-item"]',
)

# 真正能滚的列表容器；旧版用虚拟网格，新版是普通 div。
CONVERSATION_SCROLL_SELECTORS = (
    '#sub-app [class*="conversationConversationListwrapper"]',
    '[class*="conversationConversationListwrapper"]',
    '#sub-app .ReactVirtualized__Grid',
    '#sub-app [role="grid"]',
)

# 新版 title 有两层：外层 titleWrapper 含「名字+续火花天数+时间」，
# 内层 class 恰为 conversationConversationItemtitle 的节点才是纯昵称。
_CONVERSATION_NAME_JS = """(element) => {
  const selectors = [
    '[class="conversationConversationItemtitle"]',
    '[class*="conversationConversationItemtitle"]:not([class*="Wrapper"])',
    '[class*="item-header-name-"]'
  ];
  for (const selector of selectors) {
    const node = element.querySelector(selector);
    if (!node) continue;
    const text = String(node.innerText || '').trim();
    if (text) return text;
  }
  return '';
}"""

_CONVERSATION_SCROLL_INFO_JS = """(args) => {
  const seen = new Set();
  let fallback = null;
  for (const selector of args.selectors) {
    for (const el of document.querySelectorAll(selector)) {
      if (seen.has(el)) continue;
      seen.add(el);
      if (!(el.clientHeight > 0)) continue;
      const info = { sh: el.scrollHeight, ch: el.clientHeight, top: el.scrollTop };
      if (info.sh > info.ch + 20) return info;  // 真正有内容在视口外
      if (!fallback) fallback = info;           // 列表短到不用滚时的兜底
    }
  }
  return fallback;
}"""

_CONVERSATION_SCROLL_TO_JS = """(args) => {
  const seen = new Set();
  let moved = false;
  // 两套容器可能同时挂在 DOM 上（一套隐藏），全部设置 scrollTop 才稳。
  for (const selector of args.selectors) {
    for (const el of document.querySelectorAll(selector)) {
      if (seen.has(el)) continue;
      seen.add(el);
      if (!(el.clientHeight > 0)) continue;
      el.scrollTop = args.pos;
      moved = true;
    }
  }
  return moved;
}"""

_CLICK_CHAT_TAB_JS = """(args) => {
  const visible = el => {
    const r = el.getBoundingClientRect();
    const cs = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && cs.display !== 'none' && cs.visibility !== 'hidden';
  };
  const all = [];
  for (const selector of args.selectors) {
    for (const el of document.querySelectorAll(selector)) {
      if (visible(el) && !all.includes(el)) all.push(el);
    }
  }
  // 按 labels 的优先级找，而不是按 DOM 顺序：新版「全部」排在「互关」前面，
  // 直接取第一个会把好友列表混进群会话。
  for (const label of args.labels) {
    const el = all.find(node => {
      const text = String(node.innerText || '').trim();
      const firstLine = text.split('\\n')[0].trim();
      return firstLine === label || text === label;
    });
    if (el) { el.click(); return true; }
  }
  return false;
}"""

# 新版顶部是「全部/粉丝/互关/群聊」筛选标签，旧版是
# 「全部/朋友私信/陌生人私信/群消息」tab；两套点击目标都列在这里。
CHAT_TAB_SELECTORS = (
    '#sub-app .semi-tabs-tab',
    '#sub-app [class*="sub-tab-item-"]',
    '#sub-app [class*="conversationFilterTagBartagItem"]',
)
# 不要包含「全部」：新版「全部」里好友和群混在一起，会把群会话写进好友索引。
FRIEND_TAB_LABELS = ("朋友私信", "好友私信", "互关", "粉丝")
GROUP_TAB_LABELS = ("群消息", "群聊")
NON_FRIEND_TAB_LABELS = ("群消息", "群聊", "陌生人私信", "全部")

_ACTIVE_FILTER_JS = """() => Array.from(
  document.querySelectorAll('[class*="conversationFilterTagBartagItemActive"], [class*="semi-tabs-tab-active"], [class*="is-active"]')
).map(el => String(el.innerText || '').trim().split('\\n')[0].trim()).filter(Boolean)"""


async def active_chat_tab_labels(page):
    """返回当前激活的标签文案（旧版 tab 或新版筛选）。"""
    try:
        labels = await page.evaluate(_ACTIVE_FILTER_JS)
        return [str(label) for label in (labels or [])]
    except Exception:
        return []


async def conversation_row_name(element):
    """从一条会话行里取纯昵称，兼容新旧 DOM。"""
    try:
        return str(await element.evaluate(_CONVERSATION_NAME_JS) or "").strip()
    except Exception:
        return ""


async def conversation_scroll_info(page):
    """返回当前会话列表的 {sh, ch, top}，没有可滚动容器时返回 None。"""
    try:
        return await page.evaluate(
            _CONVERSATION_SCROLL_INFO_JS,
            {"selectors": list(CONVERSATION_SCROLL_SELECTORS)},
        )
    except Exception:
        return None


async def scroll_conversation_list(page, pos):
    try:
        return bool(
            await page.evaluate(
                _CONVERSATION_SCROLL_TO_JS,
                {"selectors": list(CONVERSATION_SCROLL_SELECTORS), "pos": pos},
            )
        )
    except Exception:
        return False


async def click_chat_tab(page, labels):
    """切到给定标签（好友 / 群）；新旧两套组件都试，最后用 JS 派发兜底。

    按 labels 的优先级匹配，不能按 DOM 顺序取第一个命中：新版「全部」筛选
    排在「互关」之前，若先点它，好友列表里会混进群会话。
    """
    labels = tuple(label for label in (labels or ()) if label)
    if not labels:
        return False
    for label in labels:
        for selector in CHAT_TAB_SELECTORS:
            try:
                locator = page.locator(selector)
                count = await locator.count()
            except Exception:
                continue
            for index in range(min(count, 12)):
                try:
                    tab = locator.nth(index)
                    # is_visible() is a non-waiting check in Playwright; passing a
                    # timeout there is meaningless and breaks simple test doubles.
                    if not await tab.is_visible():
                        continue
                    text = str(await tab.inner_text(timeout=1000) or "").strip()
                    first_line = text.splitlines()[0].strip() if text else ""
                    if first_line == label or text == label:
                        await tab.click(timeout=5000)
                        return True
                except Exception:
                    continue
    try:
        return bool(
            await page.evaluate(
                _CLICK_CHAT_TAB_JS,
                {"selectors": list(CHAT_TAB_SELECTORS), "labels": list(labels)},
            )
        )
    except Exception:
        return False


def browser_account_lock_name(user):
    """Stable lock-file stem for the browser session that drives one account."""
    identity = str(
        (user or {}).get("unique_id") or (user or {}).get("username") or "unknown"
    ).strip()
    return "".join(
        ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in identity
    )[:80]


async def acquire_browser_account_lock(
    user,
    account_name,
    *,
    wait_seconds=7200,
    poll_seconds=5,
    lock_dir=None,
):
    """Take the per-account browser lock that the sender also holds.

    A persistent profile can only be driven by one browser at a time, so the
    friend refresher must share this lock instead of racing the sender.
    """
    directory = Path(lock_dir or BROWSER_ACCOUNT_LOCK_DIR)
    directory.mkdir(parents=True, exist_ok=True)
    lock_path = directory / f"{browser_account_lock_name(user)}.lock"
    guard = FileLock(f"{lock_path}.guard", timeout=0)
    started_at = asyncio.get_running_loop().time()
    last_logged_at = 0

    while True:
        try:
            guard.acquire()
            token = uuid.uuid4().hex
            lock_path.write_text(
                json.dumps(
                    {
                        "pid": os.getpid(),
                        "token": token,
                        "account": account_name,
                        "createdAt": datetime.now(timezone.utc).isoformat(
                            timespec="seconds"
                        ),
                    },
                    ensure_ascii=False,
                )
                + "\n",
                encoding="utf-8",
            )
            logger.debug(
                "Acquired browser account lock for %s at %s", account_name, lock_path
            )
            return guard, lock_path, token
        except FileLockTimeout:
            now = asyncio.get_running_loop().time()
            if now - started_at > wait_seconds:
                raise RuntimeError(
                    f"timed out waiting for browser account lock for {account_name}"
                )
            if now - last_logged_at >= 30:
                logger.info(
                    "Waiting for existing browser account lock for %s at %s",
                    account_name,
                    lock_path,
                )
                last_logged_at = now
            await asyncio.sleep(poll_seconds)
        except Exception:
            guard.release()
            raise


def release_browser_account_lock(handle, lock_path, token, account_name):
    try:
        try:
            current = json.loads(lock_path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            current = {}
        if str(current.get("token") or "") == token:
            try:
                lock_path.unlink()
            except FileNotFoundError:
                pass
    finally:
        try:
            handle.release()
            logger.debug(
                "Released browser account lock for %s at %s", account_name, lock_path
            )
        except Exception:
            pass


async def install_browser():
    try:
        subprocess.run([sys.executable, "-m", "playwright", "install", "chromium"], check=True)
        console.print("[bold green]Browser install completed. Please run the command again.[/bold green]")
    except subprocess.CalledProcessError as exc:
        console.print(f"[bold red]Browser install failed: {exc}[/bold red]")


async def get_browser(GUI=False, network_mode=None):
    configure_playwright_environment()
    playwright = None

    try:
        playwright = await async_playwright().start()
        browser = await playwright.chromium.launch(**_browser_launch_options(GUI, network_mode=network_mode))
        return playwright, browser
    except Exception as exc:
        if playwright is not None:
            try:
                await playwright.stop()
            except Exception:
                pass
        if "Executable doesn't exist" in str(exc) and get_environment() != Environment.GITHUBACTION:
            console.print("[bold red]Playwright browser is missing.[/bold red]")
            await install_browser()
            raise RuntimeError(
                "Playwright browser is missing; install Chromium before retrying"
            ) from exc
        traceback.print_exc()
        raise


async def get_persistent_browser_context(profile_name, GUI=False, root=None, network_mode=None):
    configure_playwright_environment()

    profile_dir = browser_profile_root(root) / sanitize_profile_name(profile_name)
    profile_dir.mkdir(parents=True, exist_ok=True)

    playwright = None
    try:
        playwright = await async_playwright().start()
        launch_options = _browser_launch_options(GUI, network_mode=network_mode)
        launch_options["viewport"] = {"width": 1600, "height": 1000}
        # A run killed mid-flight leaves Chromium's singleton files behind and
        # the next launch then blocks on them for minutes without logging a
        # single line. Clear only the ones whose owning process is gone.
        clear_stale_profile_locks(profile_dir)
        started = time.monotonic()
        logger.info(
            "Launching persistent browser profile for %s at %s", profile_name, profile_dir
        )
        try:
            context = await asyncio.wait_for(
                playwright.chromium.launch_persistent_context(
                    str(profile_dir),
                    **launch_options,
                ),
                timeout=PROFILE_LAUNCH_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError as exc:
            raise RuntimeError(
                "浏览器配置目录被占用或启动卡住："
                f"{profile_dir} 在 {PROFILE_LAUNCH_TIMEOUT_SECONDS}s 内没起来。"
                "请退出 App 后重新打开；如果还有 Chromium 进程残留，重启电脑最省事。"
            ) from exc
        logger.info(
            "Launched persistent browser profile for %s in %.1fs",
            profile_name,
            time.monotonic() - started,
        )
        return playwright, context, profile_dir
    except Exception as exc:
        if playwright is not None:
            try:
                await playwright.stop()
            except Exception:
                pass
        if "Executable doesn't exist" in str(exc) and get_environment() != Environment.GITHUBACTION:
            console.print("[bold red]Playwright browser is missing.[/bold red]")
            await install_browser()
            raise RuntimeError(
                "Playwright browser is missing; install Chromium before retrying"
            ) from exc
        traceback.print_exc()
        raise
