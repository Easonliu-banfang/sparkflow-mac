#!/usr/bin/env python3
"""抖音火花助手的定时调度器（launchd 版）。

macOS 上 cron 不可靠：crontab 写进去了也不一定执行，而且睡眠期间错过的
时间点不会补跑。这里改成由 launchd 每 5 分钟唤醒一次，本脚本负责：

1. 读 config.json 的 dailySendWindow（起止小时、间隔分钟）
2. 判断当前是否在窗口内、距离上次执行是否够间隔
3. 满足条件才真正跑 main.py --doTask（一次只发一次，重复跑不会重复发）

调试用环境变量：
  SPARKFLOW_SCHEDULER_DRY=1        只打印判断结果，不执行
  SPARKFLOW_SCHEDULER_NOW="2026-10-25 10:00"   模拟时间
  SPARKFLOW_SCHEDULER_MODE=patrol  只跑只读巡检，不发消息
"""

import json
import os
import signal
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

BASE = Path.home() / "Library" / "Application Support" / "DouYinSparkFlow"
APP = BASE / "app"
PY = BASE / "venv" / "bin" / "python"
LAST_RUN = BASE / "state" / "scheduler.last"
PATROL_LAST = BASE / "state" / "patrol.last"
LOG = BASE / "logs" / "scheduler.log"
CONFIG = APP / "config.json"
USERS = APP / "usersData.json"

TASK_TIMEOUT = 45 * 60
MAX_LOG_BYTES = 2 * 1024 * 1024
# 每天一次的登录态巡检：默认在发送窗口开始前 30 分钟，没有发送窗口时固定在
# 这个整点。只跑一次/天，日期记在 state/patrol.last。
PATROL_LEAD_MINUTES = 30
PATROL_FALLBACK_HOUR = 9


def rotate_log():
    """所有日志统一轮转（原来只管自己那一份，auto-reply/group-ping 会无限长大）。"""
    try:
        sys.path.insert(0, str(APP))
        from core.log_rotate import rotate_all

        rotated = rotate_all(LOG.parent, max_bytes=MAX_LOG_BYTES, backups=2)
        if rotated:
            log(f"rotate: 已轮转 {', '.join(rotated)}")
    except Exception as exc:  # noqa: BLE001 - 轮转失败不能影响调度
        log(f"rotate: 失败 {exc}")


def log(msg):
    line = f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')} {msg}"
    # 手动在终端里跑时直接看到；launchd 跑时只落文件（避免和重定向重复）
    if sys.stdout.isatty():
        print(line, flush=True)
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with LOG.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except OSError:
        pass


def load_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


def now_dt():
    raw = os.getenv("SPARKFLOW_SCHEDULER_NOW", "").strip()
    if raw:
        for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S"):
            try:
                return datetime.strptime(raw, fmt)
            except ValueError:
                continue
    # Use the same timezone the sender resolves, otherwise the window opens and
    # closes at a different wall-clock time than the send side believes.
    return datetime.now(_schedule_timezone())


def _schedule_timezone():
    name = (
        os.getenv("SPARKFLOW_TIMEZONE", "").strip()
        or os.getenv("TZ", "").strip()
        or "Asia/Shanghai"
    )
    try:
        return ZoneInfo(name)
    except Exception:  # noqa: BLE001
        try:
            return ZoneInfo("Asia/Shanghai")
        except Exception:  # noqa: BLE001
            return datetime.now().astimezone().tzinfo


def _kill_process_tree(proc):
    """Kill the child *and* everything it spawned.

    subprocess.run(timeout=...) only signals the direct child. The task starts
    Playwright / node helpers that keep the persistent browser profile locked,
    so a timed-out run left those alive and every later 5-minute tick stalled
    waiting for a lock nobody would release.
    """
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    except (OSError, ProcessLookupError):
        try:
            proc.terminate()
        except OSError:
            return
    try:
        proc.wait(timeout=20)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except (OSError, ProcessLookupError):
        try:
            proc.kill()
        except OSError:
            pass


def run_task(args, env, timeout=TASK_TIMEOUT):
    """Run a task in its own session; returns (returncode, stdout, stderr, timed_out)."""
    proc = subprocess.Popen(
        args,
        cwd=str(APP),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        out, err = proc.communicate(timeout=timeout)
        return proc.returncode, out, err, False
    except subprocess.TimeoutExpired:
        _kill_process_tree(proc)
        try:
            out, err = proc.communicate(timeout=30)
        except subprocess.TimeoutExpired:
            out, err = "", ""
        return proc.returncode, out, err, True


def in_window(window, moment):
    if not window.get("enabled"):
        return False
    try:
        start = int(window.get("startHour", 0))
        end = int(window.get("endHour", 0))
    except (TypeError, ValueError):
        return False
    if start == end:
        return False
    hour = moment.hour
    if start < end:
        return start <= hour < end
    # 跨午夜，例如 22 点到次日 2 点
    return hour >= start or hour < end


LOGIN_DEAD_CATEGORIES = {
    "login_required",
    "protocol_login_required",
    "browser_login_required",
    "expired_cookies",
    "missing_cookies",
    "login_verification_pending",
    # 私信页读不到 = 发不出去，重试多少次都一样，等重新扫码
    "friend_list_unavailable",
    "page_crashed",
}


def account_login_blocked(row):
    """这个账号是不是「明显掉登录了」。掉了就别每 5 分钟开一次浏览器。"""
    if not isinstance(row, dict):
        return False
    if row.get("patrol_login_failure"):
        return True
    verification = dict(row.get("login_verification") or {})
    if str(verification.get("state") or "") == "login_required":
        return True
    failure = dict(row.get("account_failure") or {})
    if str(failure.get("category") or "") in LOGIN_DEAD_CATEGORIES:
        return True
    health = dict(row.get("account_health") or {})
    if health.get("healthy") is False and str(health.get("category") or "") in LOGIN_DEAD_CATEGORIES:
        return True
    return False


def enabled_accounts():
    rows = load_json(USERS, [])
    if not isinstance(rows, list):
        return []
    return [row for row in rows if isinstance(row, dict) and row.get("enabled", True)]


def runnable_accounts():
    """启用账号里，登录态看起来还活着的那些。"""
    accounts = enabled_accounts()
    runnable = [row for row in accounts if not account_login_blocked(row)]
    blocked = [str(row.get("username") or row.get("unique_id") or "?") for row in accounts if account_login_blocked(row)]
    return runnable, blocked


def last_run_ts():
    try:
        return float(LAST_RUN.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return 0.0


def mark_run(stamp):
    try:
        LAST_RUN.parent.mkdir(parents=True, exist_ok=True)
        LAST_RUN.write_text(str(stamp), encoding="utf-8")
    except OSError:
        pass


def patrol_due_minutes(config):
    """一天里该做登录态巡检的时刻（距 0 点多少分钟）。

    跟发送窗口对齐：窗口第一小时的前 30 分钟。没有开窗口（或窗口无效）时
    退回到 PATROL_FALLBACK_HOUR，因为「每天查一次登录还在不在」与发不发消息
    无关——不发送的账号也需要知道自己掉没掉。
    """
    window = dict((config or {}).get("dailySendWindow") or {})
    if window.get("enabled"):
        try:
            start = int(window.get("startHour", 0))
        except (TypeError, ValueError):
            start = None
        if start is not None:
            return (start * 60 - PATROL_LEAD_MINUTES) % (24 * 60)
    return PATROL_FALLBACK_HOUR * 60


def patrol_last_date():
    try:
        return PATROL_LAST.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def mark_patrol(moment):
    try:
        PATROL_LAST.parent.mkdir(parents=True, exist_ok=True)
        PATROL_LAST.write_text(moment.strftime("%Y-%m-%d"), encoding="utf-8")
    except OSError:
        pass


def _local_date_of(raw):
    """ISO 时间 → 本地日期字符串；解析不了返回空。"""
    try:
        moment = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return ""
    if moment.tzinfo is not None:
        moment = moment.astimezone()
    return moment.strftime("%Y-%m-%d")


def needs_task_run(config, moment):
    """这一轮到底有没有活要干。

    按新调度：只有「到点该发」或「失败后已过重试间隔」才需要启动任务。
    其余时间（比如全天都发完了、或者离 sendAt 还有几小时）直接返回，不再每
    5 分钟起一次进程、更不会去连浏览器做登录预检。
    """
    users = load_json(USERS, []) or []
    settings = dict((config or {}).get("accountSettings") or {})
    today = moment.strftime("%Y-%m-%d")
    for account in users:
        if not account.get("enabled", True):
            continue
        ref = str(account.get("account_ref") or "")
        cfg = dict(settings.get(ref) or {})
        if cfg.get("streakEnabled") is False:
            continue
        raw_at = str(cfg.get("sendAt") or "").strip()
        if not raw_at:
            continue
        try:
            hour, minute = [int(part) for part in raw_at.split(":")[:2]]
        except (ValueError, IndexError):
            continue
        started_today = moment.hour * 60 + moment.minute >= hour * 60 + minute

        history = dict(account.get("message_history") or {})
        unsent = []
        for target in account.get("targets") or []:
            refs = dict(account.get("target_refs") or {})
            entry = dict(history.get(target) or history.get(refs.get(target) or "") or {})
            if _local_date_of(entry.get("sentAt")) != today:
                unsent.append(target)
        if started_today and unsent:
            return True

        # 账号级失败（好友列表读不出来之类）也会让账号暂停，
        # 这类只写 account_failure，不进 failure_queue，必须单独判断，
        # 否则调度会以为"没活"，账号永远等不到重试。
        gap = int(cfg.get("retryAfterMinutes") or 0)
        account_failure = dict(account.get("account_failure") or {})
        if gap > 0 and account_failure:
            raw = str(account_failure.get("lastAttemptAt") or "")
            try:
                when = datetime.fromisoformat(raw.replace("Z", "+00:00"))
                if when.tzinfo is None:
                    when = when.replace(tzinfo=moment.tzinfo)
                if _local_date_of(raw) == today and moment >= when.astimezone(moment.tzinfo) + timedelta(minutes=gap):
                    return True
            except (ValueError, TypeError):
                pass

        # 失败后按每个账号自己的重试间隔判断
        if gap > 0:
            for entry in (account.get("failure_queue") or {}).values():
                raw = str((entry or {}).get("lastAttemptAt") or "")
                try:
                    when = datetime.fromisoformat(raw.replace("Z", "+00:00"))
                except (ValueError, TypeError):
                    continue
                if when.tzinfo is None:
                    when = when.replace(tzinfo=moment.tzinfo)
                if _local_date_of(raw) != today:
                    continue
                if moment >= when.astimezone(moment.tzinfo) + timedelta(minutes=gap):
                    return True
    return False


def maybe_patrol(moment, config):
    """每天一次、自动的登录态巡检。

    以前只有发送窗口内的 ``--doTask`` 会顺带发现登录掉了，停用的账号或者当天
    没进窗口就完全不会检查。这里改成独立的每日一次，并且写日期标记，所以
    launchd 每 5 分钟唤醒一次也不会重复跑。
    """
    due = patrol_due_minutes(config)
    today = moment.strftime("%Y-%m-%d")
    if patrol_last_date() == today:
        return
    if moment.hour * 60 + moment.minute < due:
        return
    if not enabled_accounts():
        log("patrol: skip，没有启用的账号")
        mark_patrol(moment)
        return

    dry = os.getenv("SPARKFLOW_SCHEDULER_DRY", "").strip() == "1"
    args = [str(PY), "main.py", "--patrol"]
    if dry:
        log(f"patrol dry-run: 会执行 {' '.join(args[1:])}")
        return

    env["PLAYWRIGHT_BROWSERS_PATH"] = str(BASE / "ms-playwright")
    env["PYTHONUNBUFFERED"] = "1"
    env.setdefault("LANG", "en_US.UTF-8")

    log(f"patrol: {moment:%H:%M} 开始每日登录态巡检")
    # 先记日期再跑：launchd 每 5 分钟起一个进程，巡检本身要跑好几分钟，
    # 不先占位的话下一跳会再起一个，两个浏览器抢同一个账号档案。
    mark_patrol(moment)
    started = time.time()
    try:
        returncode, stdout, stderr, timed_out = run_task(args, env)
    except OSError as exc:
        log(f"patrol: 启动失败 {exc}")
        return
    if timed_out:
        log(f"patrol: 超时（>{TASK_TIMEOUT // 60} 分钟）已终止")
        return
    tail = (stdout or "")[-400:].replace("\n", " | ")
    log(f"patrol: 结束 exit={returncode} 用时 {int(time.time() - started)}s {tail}")
    if returncode != 0 and stderr:
        log(f"patrol: stderr {stderr[-300:].replace(chr(10), ' | ')}")



def group_ping_enabled_any(config):
    """有没有任何一个账号的群保活是开着的。"""
    accounts = load_json(BASE / "app" / "usersData.json", []) or []
    group_cfg = dict(config.get("groupPing") or {})
    per_account = dict(group_cfg.get("accounts") or {})
    settings = dict(config.get("accountSettings") or {})
    for row in accounts:
        if not isinstance(row, dict) or not row.get("enabled", True):
            continue
        key = str(row.get("account_ref") or row.get("unique_id") or "")
        if not key:
            continue
        own = ((settings.get(key) or {}).get("groupPing") or {})
        if own.get("enabled") is True:
            return True
        legacy = per_account.get(key) or {}
        if legacy.get("enabled") is True:
            return True
    return False


def maybe_group_ping(moment):
    """群保活：脚本自己判断窗口/间隔，未到期时不开浏览器，开销很小。"""
    config = load_json(CONFIG, {})
    # 群保活早就改成「按账号开关」了，只看全局 groupPing.enabled 会永远跳过：
    # 全局那份没人再改，账号里开的那些就永远不跑（表现就是「开了但没发送」）。
    if not group_ping_enabled_any(config):
        return
    script = BASE / "bin" / "group_ping.py"
    if not script.exists():
        return
    env = os.environ.copy()
    env["PLAYWRIGHT_BROWSERS_PATH"] = str(BASE / "ms-playwright")
    env["PYTHONUNBUFFERED"] = "1"
    env.setdefault("LANG", "en_US.UTF-8")
    try:
        returncode, _, stderr, timed_out = run_task([str(PY), str(script)], env)
    except OSError as exc:
        log(f"group: 启动失败 {exc}")
        return
    if timed_out:
        log("group: 超时已终止")
        return
    if returncode != 0:
        log(f"group: exit={returncode} {(stderr or '')[-200:]}")


def maybe_auto_reply(moment):
    """自动回复是常驻监听：这里只负责「没在跑就拉起来」，不负责轮询。"""
    config = load_json(CONFIG, {})
    auto_cfg = dict(config.get("autoReply") or {})
    if not auto_cfg.get("enabled"):
        return
    # 用户手动「停止监听」留下的持久标记：不自动复活，直到显式启动。
    stop_flag = BASE / "state" / "auto-reply-daemon.stop"
    if stop_flag.exists():
        return
    script = BASE / "bin" / "auto_reply_daemon.py"
    if not script.exists():
        return

    state_path = BASE / "state" / "auto-reply-daemon.json"
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        state = {}
    pid = state.get("pid") if isinstance(state, dict) else None
    if isinstance(pid, int) and pid > 0 and str(state.get("status") or "") != "stopped":
        try:
            os.kill(pid, 0)
            # 僵尸进程 os.kill 也会成功，用心跳兜底
            updated = str(state.get("updatedAt") or "")
            if updated:
                from datetime import datetime as _dt
                moment = _dt.fromisoformat(updated.replace("Z", "+00:00"))
                if (datetime.now(moment.tzinfo) - moment).total_seconds() < 90:
                    return  # 真的在跑
        except (PermissionError, ValueError):
            return
        except OSError:
            pass

    env = os.environ.copy()
    env["PLAYWRIGHT_BROWSERS_PATH"] = str(BASE / "ms-playwright")
    env["PYTHONUNBUFFERED"] = "1"
    env.setdefault("LANG", "en_US.UTF-8")
    try:
        err = open(BASE / "logs" / "auto-reply.err.log", "ab")
    except OSError:
        err = subprocess.DEVNULL
    try:
        subprocess.Popen(
            [str(PY), str(script)],
            cwd=str(APP),
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=err,
            start_new_session=True,
        )
        log("auto-reply: 监听未运行，已拉起")
    except OSError as exc:
        log(f"auto-reply: 拉起监听失败 {exc}")
    finally:
        if hasattr(err, "close"):
            err.close()


def main():
    rotate_log()
    moment = now_dt()
    config = load_json(CONFIG, {})
    window = dict(config.get("dailySendWindow") or {})

    maybe_group_ping(moment)
    maybe_auto_reply(moment)
    # 每日登录态巡检必须排在发送窗口判断之前：窗口关掉的日子也要检查。
    maybe_patrol(moment, config)

    # 全局发送窗口已取消（改成每个账号自己的「发送时间」）。
    # 这里不再做统一拦截：到没到点由 tasks.py 按账号的 sendAt 判断，
    # 调度只负责「每 5 分钟来敲一次门」。

    if not needs_task_run(config, moment):
        log("skip: 没到发送时间、也没有待重试的目标，本轮不做任何登录检测")
        return 0

    accounts, blocked = runnable_accounts()
    if blocked:
        log(f"skip: {len(blocked)} 个账号登录失效（{'、'.join(blocked)}），不重复尝试，等重新扫码")
    if not accounts:
        log("skip: 没有可执行的账号")
        return 0

    interval = 5 * 60

    previous = last_run_ts()
    elapsed = time.time() - previous if previous else None
    if previous and elapsed is not None and elapsed < interval:
        log(f"skip: 距上次执行 {int(elapsed // 60)} 分钟，未到 {interval // 60} 分钟间隔")
        return 0

    mode = os.getenv("SPARKFLOW_SCHEDULER_MODE", "task").strip().lower()
    dry = os.getenv("SPARKFLOW_SCHEDULER_DRY", "").strip() == "1"
    args = [str(PY), "main.py", "--patrol"] if mode == "patrol" else [str(PY), "main.py", "--doTask"]

    # 把「登录还活着的账号」显式传给任务进程：不传的话 main.py 会自己把
    # 所有启用账号都跑一遍，掉登录的号照样开浏览器做预检。
    refs = ",".join(
        str(row.get("account_ref") or row.get("unique_id") or "").strip()
        for row in accounts
        if str(row.get("account_ref") or row.get("unique_id") or "").strip()
    )
    env = os.environ.copy()
    if refs:
        env["SPARKFLOW_ACCOUNT_REFS"] = refs

    if dry:
        log(f"dry-run: 会执行 {' '.join(args[1:])}（账号 {len(accounts)} 个）")
        return 0

    env = os.environ.copy()
    env["PLAYWRIGHT_BROWSERS_PATH"] = str(BASE / "ms-playwright")
    env["PYTHONUNBUFFERED"] = "1"
    env.setdefault("LANG", "en_US.UTF-8")

    log(f"run: {moment:%H:%M} 开始执行 {' '.join(args[1:])}，账号 {len(accounts)} 个")
    started = time.time()
    try:
        returncode, stdout, stderr, timed_out = run_task(args, env)
    except OSError as exc:
        log(f"run: 启动失败 {exc}")
        return 1

    if timed_out:
        log(f"run: 超时（>{TASK_TIMEOUT // 60} 分钟）已终止")
        mark_run(started)
        return 1

    mark_run(started)
    tail = (stdout or "")[-400:].replace("\n", " | ")
    log(f"run: 结束 exit={returncode} 用时 {int(time.time() - started)}s {tail}")
    if returncode != 0 and stderr:
        log(f"run: stderr {stderr[-300:].replace(chr(10), ' | ')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
