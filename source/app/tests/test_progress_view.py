import json
import os
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from webui import task_progress


def _write_lock(base, pid=4242, age_seconds=30):
    lock = Path(base) / "logs" / "task.run.lock"
    lock.write_text(json.dumps({"pid": pid}), encoding="utf-8")
    stamp = time.time() - age_seconds
    os.utime(lock, (stamp, stamp))
    return lock


def _stamp(offset_seconds=0):
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S") if not offset_seconds else time.strftime(
        "%Y-%m-%d %H:%M:%S", time.localtime(time.time() - offset_seconds)
    )


class FriendStageTests(unittest.TestCase):
    def test_current_stage_is_active_and_earlier_stages_are_done(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "logs").mkdir()
            _write_lock(base)
            stamp = _stamp(20)
            (base / "logs" / "app.log").write_text(
                "\n".join(
                    [
                        f"{stamp},100 - app - INFO - browser.py:1 - Account 主号 started the message flow",
                        f"{stamp},200 - app - INFO - tasks.py:2 - Account 主号 selected target friend 好友A",
                        f"{stamp},300 - app - INFO - tasks.py:3 - Prepared message for 主号/好友A length=9",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )

            live = task_progress.build_task_progress(base)

        states = {step["key"]: step["state"] for step in live["steps"]}
        self.assertTrue(live["running"])
        self.assertEqual("friends", live["channel"])
        self.assertEqual("好友A", live["target"])
        self.assertEqual("compose", live["stage"])
        self.assertEqual("active", states["compose"])
        self.assertEqual("done", states["open_page"])
        self.assertEqual("pending", states["send"])
        self.assertEqual(4, live["stepCurrent"])
        # 事件流是结构化数据：时间与正文分开，正文不带日志头
        self.assertTrue(live["timeline"])
        self.assertRegex(live["timeline"][-1]["time"], r"^\d{2}:\d{2}:\d{2}$")
        self.assertIn("Prepared message", live["timeline"][-1]["text"])
        self.assertNotIn(" - app - INFO - ", live["timeline"][-1]["text"])


class ChannelDetectionTests(unittest.TestCase):
    def test_group_activity_after_lock_start_selects_group_channel(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "logs").mkdir()
            _write_lock(base, pid=777, age_seconds=40)
            stamp = _stamp(30)
            (base / "logs" / "app.log").write_text(
                f"{stamp},100 - app - INFO - tasks.py:1 - Account 主号 started the message flow\n",
                encoding="utf-8",
            )
            (base / "logs" / "group-ping.log").write_text(
                f"{stamp} 待发送群（2）: 测试群B、测试群A\n"
                f"{stamp} sent: 测试群B -> 冒个泡～（页面回显）\n",
                encoding="utf-8",
            )

            live = task_progress.build_task_progress(base)

        self.assertEqual("groups", live["channel"])
        self.assertEqual("测试群B", live["target"])
        self.assertEqual("confirm", live["stage"])
        states = {step["key"]: step["state"] for step in live["steps"]}
        self.assertEqual("done", states["scan"])
        self.assertEqual("active", states["confirm"])


class RunHistoryTests(unittest.TestCase):
    def _report(self, base, records):
        path = base / "logs" / "run_reports" / "2026-10-25.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(json.dumps(item, ensure_ascii=False) for item in records) + "\n", encoding="utf-8")

    def test_history_keeps_order_and_drops_empty_skipped_runs(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "logs").mkdir()
            self._report(
                base,
                [
                    {
                        "runId": "old",
                        "accountRef": "acc",
                        "displayName": "好友A",
                        "status": "send_confirmed",
                        "confirmationSource": "cdp_message_send_receipt",
                        "confirmationLevel": "strong",
                        "attemptCount": 1,
                        "durationMs": 60000,
                        "runStatus": "completed",
                        "startedAt": "2026-10-25T10:00:00+00:00",
                        "finishedAt": "2026-10-25T10:01:00+00:00",
                    },
                    {
                        "runId": "empty",
                        "accountRef": "demo",
                        "displayName": "friend",
                        "status": "not_sent_today",
                        "durationMs": 0,
                        "runStatus": "skipped_task_in_progress",
                    },
                    {
                        "runId": "new",
                        "accountRef": "acc",
                        "displayName": "好友B",
                        "status": "sent_unverified",
                        "confirmationSource": "browser_visible_count_increased",
                        "confirmationLevel": "weak",
                        "attemptCount": 2,
                        "durationMs": 120000,
                        "runStatus": "completed",
                        "startedAt": "2026-10-25T12:00:00+00:00",
                        "finishedAt": "2026-10-25T12:02:00+00:00",
                    },
                ],
            )

            snapshot = task_progress.build_progress_snapshot(base)

        self.assertFalse(snapshot["running"])
        self.assertEqual(2, len(snapshot["history"]))
        # 新的在前，且互斥空跑不进历史
        self.assertEqual("new", snapshot["history"][0]["runId"])
        self.assertEqual("old", snapshot["history"][1]["runId"])
        # 页面回显类记录现在算成功（本机看到消息发出去就算发出去了）
        self.assertEqual(1, snapshot["history"][0]["counts"]["ok"])
        self.assertEqual(2, snapshot["history"][0]["rows"][0]["attempts"])
        self.assertEqual("new", snapshot["lastRun"]["runId"])


class PerTargetDurationTests(unittest.TestCase):
    """运行历史的耗时列要按会话分开算，不能把整轮时长复制给每一行。"""

    def test_friend_runs_use_each_target_own_duration(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "logs").mkdir()
            path = base / "logs" / "run_reports" / "2026-11-14.jsonl"
            path.parent.mkdir(parents=True, exist_ok=True)
            records = [
                {
                    "runId": "run-1",
                    "accountRef": "acc",
                    "displayName": "Alice",
                    "status": "send_confirmed",
                    "confirmationSource": "browser_page_confirmed",
                    "durationMs": 43000,
                    "runStatus": "completed",
                    "startedAt": "2026-11-14T02:00:00+00:00",
                    "finishedAt": "2026-11-14T02:05:00+00:00",
                },
                {
                    "runId": "run-1",
                    "accountRef": "acc",
                    "displayName": "Bob",
                    "status": "send_confirmed",
                    "confirmationSource": "browser_page_confirmed",
                    "durationMs": 9000,
                    "runStatus": "completed",
                    "startedAt": "2026-11-14T02:00:00+00:00",
                    "finishedAt": "2026-11-14T02:05:00+00:00",
                },
            ]
            path.write_text(
                "\n".join(json.dumps(item, ensure_ascii=False) for item in records) + "\n",
                encoding="utf-8",
            )

            snapshot = task_progress.build_progress_snapshot(base)

        run = snapshot["history"][0]
        by_name = {row["name"]: row for row in run["rows"]}
        self.assertEqual(43, by_name["Alice"]["durationSeconds"])
        self.assertEqual(9, by_name["Bob"]["durationSeconds"])
        # 结果列只保留两档
        self.assertEqual("成功", by_name["Alice"]["label"])

    def test_group_runs_time_each_group_from_its_own_send_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "logs").mkdir()
            (base / "logs" / "group-ping.log").write_text(
                "2026-11-14 10:00:00 待发送群（2）: 群A、群B\n"
                "2026-11-14 10:00:02 send: 打开群会话 群A\n"
                "2026-11-14 10:00:12 sent: 群A -> 冒个泡～（页面回显）\n"
                "2026-11-14 10:00:14 send: 打开群会话 群B\n"
                "2026-11-14 10:00:41 sent: 群B -> 冒个泡～（页面回显）\n"
                "2026-11-14 10:00:42 done: 成功 2，失败 0\n",
                encoding="utf-8",
            )

            snapshot = task_progress.build_progress_snapshot(base)

        run = next(item for item in snapshot["history"] if item["channel"] == "groups")
        by_name = {row["name"]: row for row in run["rows"]}
        self.assertEqual(10, by_name["群A"]["durationSeconds"])
        self.assertEqual(27, by_name["群B"]["durationSeconds"])
        # 整轮是 42 秒，两个群各自独立
        self.assertEqual(42, run["durationSeconds"])
        self.assertEqual("成功", by_name["群A"]["label"])


class TargetResetTests(unittest.TestCase):
    def test_switching_target_resets_completed_steps(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "logs").mkdir()
            _write_lock(base, age_seconds=120)
            stamp = _stamp(60)
            lines = [
                f"{stamp},100 - app - INFO - browser.py:1 - Account 主号 started the message flow",
                f"{stamp},200 - app - INFO - tasks.py:2 - Account 主号 selected target friend 甲",
                f"{stamp},300 - app - INFO - tasks.py:3 - Using chat input selector div for 主号/甲",
                f"{stamp},400 - app - INFO - tasks.py:4 - Prepared message for 主号/甲. length=9",
                f"{stamp},500 - app - INFO - tasks.py:5 - Pressing Enter to send message for 主号/甲",
                f"{stamp},600 - app - INFO - tasks.py:6 - IM send observer summary for 主号/甲: request=True",
                f"{stamp},700 - app - INFO - tasks.py:7 - Account 主号 selected target friend 乙",
            ]
            (base / "logs" / "app.log").write_text("\n".join(lines) + "\n", encoding="utf-8")

            live = task_progress.build_task_progress(base)

        states = {step["key"]: step["state"] for step in live["steps"]}
        self.assertEqual("乙", live["target"])
        self.assertEqual("select", live["stage"])
        # 聊天页是共用的，仍算完成；上一个目标的后续步骤必须归零
        self.assertEqual("done", states["open_page"])
        self.assertEqual("active", states["select"])
        self.assertEqual("pending", states["open_chat"])
        self.assertEqual("pending", states["compose"])
        self.assertEqual("pending", states["send"])
        self.assertEqual("pending", states["confirm"])
        self.assertIn("第 2 个目标", live["note"])


class AutoReplyHistoryTests(unittest.TestCase):
    def _write_history(self, base, records):
        path = base / "logs" / "auto-reply-history.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "\n".join(json.dumps(item, ensure_ascii=False) for item in records) + "\n",
            encoding="utf-8",
        )

    def test_sent_record_appears_in_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "logs").mkdir()
            self._write_history(
                base,
                [
                    {
                        "name": "好友A",
                        "isGroup": False,
                        "startedAt": "2026-10-26T10:00:00+00:00",
                        "finishedAt": "2026-10-26T10:00:08+00:00",
                        "peerMessage": "哈哈哈",
                        "reply": "那可不",
                        "status": "sent",
                        "detail": "页面回显",
                        "attempts": 1,
                    }
                ],
            )

            snapshot = task_progress.build_progress_snapshot(base)

        self.assertFalse(snapshot["running"])
        self.assertEqual(1, len(snapshot["history"]))
        run = snapshot["history"][0]
        self.assertEqual("auto_reply", run["channel"])
        self.assertEqual("自动发送", run["channelLabel"])
        self.assertEqual("已回复", run["statusLabel"])
        self.assertEqual("好友A", run["rows"][0]["name"])
        self.assertEqual("那可不", run["rows"][0]["content"])
        self.assertEqual(8, run["durationSeconds"])

    def test_skipped_record_shown_in_history_and_stored(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "logs").mkdir()
            self._write_history(
                base,
                [
                    {
                        "name": "好友A",
                        "isGroup": False,
                        "startedAt": "2026-10-26T10:00:00+00:00",
                        "finishedAt": "2026-10-26T10:00:08+00:00",
                        "peerMessage": "哈哈哈",
                        "reply": "那可不",
                        "status": "sent",
                        "detail": "页面回显",
                        "attempts": 1,
                    },
                    {
                        "name": "好友B",
                        "isGroup": False,
                        "startedAt": "2026-10-26T10:00:10+00:00",
                        "finishedAt": "2026-10-26T10:00:11+00:00",
                        "peerMessage": "",
                        "reply": "",
                        "status": "skipped",
                        "detail": "我发的之后没有新消息",
                        "attempts": 0,
                    },
                ],
            )

            snapshot = task_progress.build_progress_snapshot(base)

            # 运行历史里「已回复」和「跳过」都出现（含智能语境判断的跳过）
            self.assertEqual(2, len(snapshot["history"]))
            skipped_run = next(
                run for run in snapshot["history"]
                if run["rows"][0]["name"] == "好友B"
            )
            self.assertEqual("跳过", skipped_run["statusLabel"])
            self.assertEqual("我发的之后没有新消息", skipped_run["rows"][0]["reason"])
            # 文件里两行都还在，确保永久保存
            raw_lines = [
                line for line in (base / "logs" / "auto-reply-history.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()
            ]
            self.assertEqual(2, len(raw_lines))
            stored = [json.loads(line) for line in raw_lines]
            self.assertTrue(any(r.get("status") == "skipped" for r in stored))

    def test_failed_record_is_marked_failed(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "logs").mkdir()
            self._write_history(
                base,
                [
                    {
                        "name": "好友B",
                        "isGroup": False,
                        "startedAt": "2026-10-26T10:00:00+00:00",
                        "finishedAt": "2026-10-26T10:00:05+00:00",
                        "peerMessage": "你好",
                        "reply": "",
                        "status": "failed",
                        "detail": "生成失败",
                        "attempts": 1,
                    }
                ],
            )

            snapshot = task_progress.build_progress_snapshot(base)

        self.assertEqual(1, len(snapshot["history"]))
        row = snapshot["history"][0]["rows"][0]
        self.assertEqual("失败", row["label"])
        self.assertEqual("bad", row["tone"])


class AutoReplyQueueTests(unittest.TestCase):
    def _write_queue(self, base, items):
        path = base / "state" / "auto-reply-queue.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(items, ensure_ascii=False), encoding="utf-8")

    def test_queue_reports_in_progress_fifo(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            self._write_queue(
                base,
                [
                    {
                        "name": "乙",
                        "isGroup": False,
                        "startedAt": "2026-10-26T10:00:10+00:00",
                        "status": "queued",
                        "attempts": 0,
                        "error": "",
                    },
                    {
                        "name": "甲",
                        "isGroup": True,
                        "startedAt": "2026-10-26T10:00:00+00:00",
                        "status": "retrying",
                        "attempts": 2,
                        "error": "模型限流（429）",
                    },
                ],
            )

            snapshot = task_progress.build_progress_snapshot(base)

        items = snapshot["inProgress"]
        self.assertTrue(snapshot["hasInProgress"])
        self.assertEqual(2, len(items))
        # FIFO：甲先入队，排前面
        self.assertEqual("甲", items[0]["name"])
        self.assertEqual("等待重试", items[0]["label"])
        self.assertEqual("danger", items[0]["chipClass"])
        self.assertEqual(2, items[0]["attempts"])
        self.assertEqual("乙", items[1]["name"])
        self.assertEqual("排队中", items[1]["label"])
        self.assertEqual("", items[1]["chipClass"])

    def test_empty_queue_reports_no_in_progress(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            snapshot = task_progress.build_progress_snapshot(base)
        self.assertFalse(snapshot["hasInProgress"])
        self.assertEqual([], snapshot["inProgress"])


class AutoReplyOverviewTests(unittest.TestCase):
    """今日页「智能回复」区块的聚合逻辑。"""

    def _iso(self, **delta):
        return (datetime.now(timezone.utc) - timedelta(**delta)).isoformat()

    def test_today_counts_recent_order_and_dedupe(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "logs").mkdir()
            (base / "state").mkdir()
            history = [
                # 同一会话连续「跳过」两条一模一样的：今日页只应保留最新一条
                {"name": "群A", "isGroup": True, "startedAt": self._iso(seconds=80),
                 "finishedAt": self._iso(seconds=80), "peerMessage": "你好", "reply": "",
                 "status": "skipped", "detail": "群里在闲聊"},
                {"name": "群A", "isGroup": True, "startedAt": self._iso(seconds=70),
                 "finishedAt": self._iso(seconds=70), "peerMessage": "你好", "reply": "",
                 "status": "skipped", "detail": "群里在闲聊"},
                {"name": "群A", "isGroup": True, "startedAt": self._iso(seconds=60),
                 "finishedAt": self._iso(seconds=60), "peerMessage": "@我 吗", "reply": "在的",
                 "status": "sent"},
                {"name": "朋友B", "isGroup": False, "startedAt": self._iso(seconds=30),
                 "finishedAt": self._iso(seconds=30), "peerMessage": "在吗", "reply": "嗯",
                 "status": "sent"},
                # 两天前，不该算进今天
                {"name": "故人C", "isGroup": False, "startedAt": self._iso(days=2),
                 "finishedAt": self._iso(days=2), "peerMessage": "昨天的话", "reply": "哦",
                 "status": "sent"},
            ]
            (base / "logs" / "auto-reply-history.jsonl").write_text(
                "\n".join(json.dumps(row, ensure_ascii=False) for row in history),
                encoding="utf-8",
            )
            (base / "state" / "auto-reply-daemon.json").write_text(
                json.dumps(
                    {"status": "watching", "conversationCount": 30, "unreadTotal": 4,
                     "conversationAvatars": {"群A": "https://example.test/a.webp"}},
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            overview = task_progress.build_auto_reply_overview(
                base, daemon={"alive": True, "status": "watching", "manuallyStopped": False}
            )

        # 计数是「原始评估次数」（同一会话被反复评估也算多次），
        # 去重只作用于下方展示列表，不要把两者混为一谈。
        today = overview["today"]
        self.assertEqual(2, today["sent"])
        self.assertEqual(2, today["skipped"])
        self.assertEqual(4, today["evaluated"])
        self.assertEqual(2, today["conversations"])  # 群A + 朋友B
        self.assertEqual(30, overview["scan"]["conversationCount"])
        self.assertEqual(4, overview["scan"]["unreadTotal"])
        self.assertTrue(overview["listening"])

        # 最新的排最前；内容完全相同的重复记录只留一条，但不同判定要各自保留
        self.assertEqual("朋友B", overview["recent"][0]["name"])
        self.assertEqual(3, len(overview["recent"]))
        idle = [row for row in overview["recent"] if row["detail"] == "群里在闲聊"]
        self.assertEqual(1, len(idle))
        # 头像从守护进程扫到的 avatars 里取
        self.assertEqual("https://example.test/a.webp", overview["recent"][1]["avatar"])

        # 最后一次真实发送（不能被最近几分钟的「跳过」挤掉）
        self.assertEqual("朋友B", overview["lastReply"]["to"])
        self.assertEqual("嗯", overview["lastReply"]["text"])

    def test_not_listening_when_manually_stopped(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "logs").mkdir()
            (base / "state").mkdir()
            overview = task_progress.build_auto_reply_overview(
                base, daemon={"alive": True, "status": "stopped", "manuallyStopped": True}
            )
        self.assertFalse(overview["listening"])
        self.assertFalse(overview["hasRecent"])
        self.assertIsNone(overview["lastReply"])
        self.assertEqual(0, overview["today"]["evaluated"])


if __name__ == "__main__":
    unittest.main()
