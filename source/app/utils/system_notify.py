"""macOS 系统通知：自动回复、续火花、群聊保活的结果推到通知中心。

优先用 terminal-notifier（能带标题/副标题/分组），没有就退回 osascript。
所有失败只写日志，绝不影响主流程。
"""

import json
import shutil
import subprocess
from datetime import datetime
from pathlib import Path

from utils.config import get_config

TERMINAL_NOTIFIER = "/opt/homebrew/bin/terminal-notifier"
LOG = Path.home() / "Library" / "Application Support" / "DouYinSparkFlow" / "logs" / "system-notify.log"

DEFAULTS = {
    "enabled": True,
    "autoReply": True,
    "streak": True,
    "groupPing": True,
    "perTarget": True,
    "sound": True,
}


def log(message):
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with LOG.open("a", encoding="utf-8") as handle:
            handle.write(f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')} {message}\n")
    except OSError:
        pass


def settings():
    config = get_config(force_reload=True) or {}
    stored = (config.get("notifications") or {}).get("system") or {}
    merged = dict(DEFAULTS)
    merged.update({k: v for k, v in stored.items() if v is not None})
    return merged


def _escape(text):
    return str(text or "").replace("\\", "\\\\").replace('"', '\\"')


def send(category, title, subtitle="", body="", group=None):
    cfg = settings()
    if not cfg.get("enabled"):
        return False
    if category and not cfg.get(category, True):
        return False

    title = str(title or "")[:120]
    subtitle = str(subtitle or "")[:160]
    body = str(body or "")[:400]
    group = group or f"sparkflow-{category or 'general'}"
    sound = "default" if cfg.get("sound", True) else "none"

    binary = TERMINAL_NOTIFIER if Path(TERMINAL_NOTIFIER).exists() else shutil.which("terminal-notifier")
    if binary:
        args = [binary, "-title", title, "-message", body, "-group", group]
        if subtitle:
            args += ["-subtitle", subtitle]
        args += ["-sound", sound]
        try:
            subprocess.run(args, check=False, timeout=8, capture_output=True)
            return True
        except Exception as exc:  # noqa: BLE001
            log(f"terminal-notifier 失败：{exc}")

    script = (
        f'display notification "{_escape(body)}" with title "{_escape(title)}"'
        + (f' subtitle "{_escape(subtitle)}"' if subtitle else "")
        + (f' sound name "{sound}"' if sound != "none" else "")
    )
    try:
        subprocess.run(["osascript", "-e", script], check=False, timeout=8, capture_output=True)
        return True
    except Exception as exc:  # noqa: BLE001
        log(f"osascript 失败：{exc}")
        return False


def notify_auto_reply(name, peer, reply):
    title = f"自动回复 · {name}"
    body = f"{reply}" + (f"\n对方：{peer}" if peer else "")
    return send("autoReply", title, subtitle="已发送", body=body, group=f"sparkflow-reply-{name}")


def notify_group_result(name, ok, message="", detail=""):
    """每个群发送完立刻提示一条（受「逐条通知」开关控制）。"""
    if not settings().get("perTarget", True):
        return False
    title = "群聊保活 · 成功" if ok else "群聊保活 · 失败"
    body = str(name)
    if ok and message:
        body += f"\n内容：{message}"
    if not ok and detail:
        body += f"\n原因：{detail}"[:120]
    return send("groupPing", title, subtitle=str(name), body=body, group=f"sparkflow-group-{name}")


def notify_group_ping(sent, failed):
    title = "群聊保活完成"
    body = f"成功 {len(sent)} 个，失败 {len(failed)} 个"
    if sent:
        body += "\n" + "、".join(sent[:4])
    if failed:
        body += "\n失败：" + "、".join(failed[:4])
    return send("groupPing", title, subtitle="群聊保活", body=body, group="sparkflow-group")


def notify_streak_target(name, ok, evidence="", reason=""):
    """每个目标一条：成功发什么依据、失败给原因。"""
    if not settings().get("perTarget", True):
        return False
    title = "续火花 · 成功" if ok else "续火花 · 失败"
    body = str(name)
    if ok and evidence:
        body += f"\n依据：{evidence}"
    if not ok and reason:
        body += f"\n原因：{str(reason)[:120]}"
    return send("streak", title, subtitle=str(name), body=body, group=f"sparkflow-streak-{name}")


def notify_streak(users, run_status="completed"):
    """续火花跑完：默认每个目标一条，关掉「逐条通知」则只发一条汇总。"""
    results = []
    for user in users or []:
        if not user.get("enabled", True):
            continue
        history = user.get("message_history") or {}
        queue = user.get("failure_queue") or {}
        for target in user.get("targets") or []:
            entry = history.get(target) or {}
            raw = str(entry.get("sentAt") or "")
            sent_today = False
            if raw:
                try:
                    moment = datetime.fromisoformat(raw.replace("Z", "+00:00"))
                    sent_today = moment.astimezone().date() == datetime.now().date()
                except ValueError:
                    sent_today = False
            queued = queue.get(target) or {}
            ok = sent_today and not queued
            results.append(
                {
                    "name": target,
                    "ok": ok,
                    "evidence": str(entry.get("confirmationSource") or ""),
                    "reason": str(queued.get("reason") or entry.get("lastErrorReason") or ""),
                }
            )

    if settings().get("perTarget", True):
        for item in results:
            notify_streak_target(item["name"], item["ok"], item["evidence"], item["reason"])
        total = len(results)
        ok_count = sum(1 for item in results if item["ok"])
        title = "续火花完成" if run_status == "completed" else f"续火花结束（{run_status}）"
        return send(
            "streak",
            title,
            subtitle="汇总",
            body=f"目标 {total} 个 · 成功 {ok_count} · 失败 {total - ok_count}",
            group="sparkflow-streak-summary",
        )

    total = len(results)
    ok_count = sum(1 for item in results if item["ok"])
    failed_names = [item["name"] for item in results if not item["ok"]][:4]
    title = "续火花完成" if run_status == "completed" else f"续火花结束（{run_status}）"
    body = f"目标 {total} 个 · 成功 {ok_count} · 失败 {total - ok_count}"
    if failed_names:
        body += "\n失败：" + "、".join(failed_names)
    return send("streak", title, subtitle="好友续火花", body=body, group="sparkflow-streak")


def test():
    return send("", "抖音火花助手", subtitle="系统通知", body="通知已开启，之后的自动回复与续火花结果会推到这里。", group="sparkflow-test")
