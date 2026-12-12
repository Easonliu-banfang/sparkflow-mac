import re
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from webui import app as app_module


def _account_row(**overrides):
    row = {
        "unique_id": "1001",
        "username": "demo",
        "state": "healthy",
        "total_targets": 8,
        "confirmed_targets": [],
        "page_echo_targets": [],
        "page_echo_count": 0,
        "receipt_only_targets": [],
        "receipt_only_count": 0,
        "unconfirmed_targets": [],
        "legacy_unverified_targets": [],
        "failed_targets": [],
        "pending_targets": [],
        "unprocessed_targets": [],
        "account_blocked_targets": [],
        "attention_count": 0,
        "pending_count": 0,
        "last_confirmed_at": "",
        "last_confirmed_display": "",
        "account_failure": {},
        "account_failure_pause_after": 2,
        "account_paused": False,
        "account_health": {},
        "warnings": [],
        "failure_queue": {},
        "friend_index_meta": {},
        "friend_index_count": 0,
        "orphan_history_records": [],
        "orphan_failure_records": [],
        "last_failure_reason": "",
        "last_unconfirmed_reason": "",
    }
    row.update(overrides)
    return row


def _summary(**overrides):
    summary = {
        "total_targets": 0,
        "enabled_accounts": 1,
        "today_confirmed_targets": 0,
        "today_page_echo_targets": 0,
        "today_receipt_only_targets": 0,
        "today_unconfirmed_targets": 0,
        "today_failed_targets": 0,
        "today_account_blocked_targets": 0,
        "today_account_paused": 0,
        "today_attention_targets": 0,
        "today_warning_count": 0,
        "today_pending_targets": 0,
        "today_unprocessed_targets": 0,
        "today_remaining_targets": 0,
        "today_legacy_unverified_targets": 0,
        "today_page_echo_targets": 0,
        "last_confirmed_at": "",
        "last_confirmed_display": "",
        "all_confirmed": False,
    }
    summary.update(overrides)
    return summary


class DashboardProgressRenderingTests(unittest.TestCase):
    """The dashboard must show weak-evidence sends as progress, in yellow."""

    def setUp(self):
        self._original_window_state = app_module.templates.env.globals.get(
            "schedule_window_state"
        )

        def restore():
            app_module.templates.env.globals["schedule_window_state"] = (
                self._original_window_state
            )

        self.addCleanup(restore)

    def _render(self, summary, accounts, template="dashboard.html", **ops_overrides):
        ops = {
            "send_console": {
                "summary": summary,
                "accounts": accounts,
                "nowDisplay": "2026-09-19 12:00",
            },
            "task_lock": {"running": False, "stale": False, "ageSeconds": 0},
            "schedule": {"nextTriggerDisplay": "18:00", "label": "10:00-18:00/20m"},
            "schedule_alignment": {
                "windowEnabled": True,
                "configLabel": "10:00-18:00",
                "fixedLabel": "",
                "detail": "cron 与配置一致",
                "aligned": True,
                "missingTriggers": False,
                "lines": ["*/20 10-17 * * *"],
            },
            "recent_triggers": ["[AUTO_TRIGGER] 2026-09-19T12:40:09+08:00 scheduled send start"],
            "daily_schedule": "10:00-18:00/20m",
        }
        ops.update(ops_overrides)
        context = {
            "flash": None,
            "accounts": [],
            "runtime_config": {
                "messageTemplate": "🤩今日火花+1",
                "sendStrategy": {
                    "messageVariants": ["今天也来冒个泡"],
                    "shuffleTargets": True,
                    "messageIntervalSecondsMin": 45,
                    "messageIntervalSecondsMax": 150,
                },
            },
            "ops": ops,
            "principal": {"role": "admin", "username": "admin"},
            "is_admin": True,
            "web_users": [],
            "all_accounts": [],
            "app_settings": {
                "compose_root": "/opt/douyin-sparkflow",
                "ops_log_file": "/app/logs/douyin-sparkflow.log",
                "proxy_refresh_script": "./refresh_proxy.sh",
                "login_desktop_api_url": "http://login-desktop:18090",
                "douyin_network_mode": "direct",
                "douyin_proxy_url": "http://proxy:7890",
                "ui_port": 8787,
            },
            "auto_reply": {
                "enabled": False,
                "scope": "friends",
                "baseUrl": "https://token.sensenova.cn/v1",
                "model": "deepseek-v4-flash",
                "signature": "",
                "maxChars": 60,
                "maxTokens": 400,
                "historyMessages": 50,
                "pollSeconds": 5,
                "replyOnlyWhenMentioned": False,
                "apiKey": "",
            },
            "auto_reply_mask": "",
            "sys_notify": {
                "enabled": False,
                "sound": True,
                "autoReply": True,
                "streak": True,
                "groupPing": True,
            },
            "csrf_token": "test",
            # 发送设置页（/send-settings）新增的上下文
            "group_ping": {
                "enabled": False,
                "intervalDays": 7,
                "messageTemplate": "冒个泡～",
                "groups": [],
                "windowStartHour": 10,
                "windowEndHour": 18,
            },
            "group_ping_state": {},
            "group_names": [],
            "group_ping_summary": {
                "enabled": False,
                "intervalDays": 7,
                "window": "10-18",
                "message": "",
                "rows": [],
                "dueCount": 0,
                "groupCount": 0,
            },
        }
        return app_module.templates.env.get_template(template).render(context)

    def test_all_page_echo_sends_still_drive_the_progress(self):
        summary = _summary(
            total_targets=11,
            enabled_accounts=3,
            today_confirmed_targets=0,
            today_page_echo_targets=11,
        )
        account = _account_row(
            total_targets=8,
            page_echo_count=8,
            page_echo_targets=[{"status": "sent_page_echo"}] * 8,
        )

        html = self._render(summary, [account])

        self.assertIn("--strong-pct: 0%", html)
        self.assertIn("--weak-pct: 100%", html)
        self.assertIn("今日发送进度", html)
        self.assertIn('<small>已发送</small>', html)
        self.assertIn('data-overview-value="progress">11/11<', html)
        self.assertIn('成功 <b data-overview-value="confirmed">0</b>', html)
        self.assertIn('待发送 <b data-overview-value="pending">0</b>', html)
        # 弱证据这一档已经并入「成功」，页面上不应再出现
        self.assertNotIn("弱证据", html)

    def test_mixed_evidence_splits_the_bar_and_the_percentage(self):
        summary = _summary(
            total_targets=10,
            today_confirmed_targets=2,
            today_page_echo_targets=3,
            today_receipt_only_targets=1,
        )
        account = _account_row(
            total_targets=10,
            confirmed_targets=[{"status": "sent"}] * 2,
            page_echo_count=3,
            page_echo_targets=[{"status": "sent_page_echo"}] * 3,
            receipt_only_count=1,
            receipt_only_targets=[{"status": "sent_receipt_only"}],
        )

        html = self._render(summary, [account])

        self.assertIn("--strong-pct: 20%", html)
        self.assertIn("--weak-pct: 40%", html)
        self.assertIn('data-overview-value="progress">6/10<', html)
        self.assertIn('成功 <b data-overview-value="confirmed">2</b>', html)

    def test_strong_only_keeps_the_original_single_segment(self):
        summary = _summary(
            total_targets=8,
            today_confirmed_targets=8,
        )
        account = _account_row(
            total_targets=8,
            confirmed_targets=[{"status": "sent"}] * 8,
        )

        html = self._render(summary, [account])

        self.assertIn("--strong-pct: 100%", html)
        self.assertIn("--weak-pct: 0%", html)
        self.assertIn('成功 <b data-overview-value="confirmed">8</b>', html)

    def test_half_up_rounding_matches_the_live_refresh(self):
        # 1/8 = 12.5% must render 13%, the same way app.js Math.round does,
        # otherwise the server-rendered ring and the polled refresh disagree.
        summary = _summary(total_targets=8, today_confirmed_targets=1)
        account = _account_row(
            total_targets=8,
            confirmed_targets=[{"status": "sent"}],
        )

        html = self._render(summary, [account])

        self.assertIn("--strong-pct: 13%", html)
        self.assertIn("--weak-pct: 0%", html)
        self.assertIn('data-overview-value="progress">1/8<', html)

    def test_weak_segment_absorbs_the_rounding_remainder(self):
        # 1/8 and 7/8 both land on .5; rounding each on its own used to print
        # 13% + 88% = 101% in the badge.
        summary = _summary(
            total_targets=8,
            today_confirmed_targets=1,
            today_page_echo_targets=7,
        )
        account = _account_row(
            total_targets=8,
            confirmed_targets=[{"status": "sent"}],
            page_echo_count=7,
            page_echo_targets=[{"status": "sent_page_echo"}] * 7,
        )

        html = self._render(summary, [account])

        self.assertIn("--strong-pct: 13%", html)
        self.assertIn("--weak-pct: 87%", html)
        self.assertIn('data-overview-value="progressPercent">100%<', html)
        self.assertIn('data-overview-value="progress">8/8<', html)

    def test_segment_widths_never_exceed_one_hundred_percent(self):
        width_pattern = re.compile(r"--strong-pct: (\d+)%; --weak-pct: (\d+)%")
        badge_pattern = re.compile(r'data-overview-value="progressPercent">(\d+)%<')

        for total in range(1, 21):
            for strong in range(total + 1):
                weak = total - strong
                summary = _summary(
                    total_targets=total,
                    today_confirmed_targets=strong,
                    today_page_echo_targets=weak,
                )
                account = _account_row(
                    total_targets=total,
                    confirmed_targets=[{"status": "sent"}] * strong,
                    page_echo_count=weak,
                )

                html = self._render(summary, [account])
                strong_pct, weak_pct = (
                    int(value) for value in width_pattern.search(html).groups()
                )
                badge_pct = int(badge_pattern.search(html).group(1))

                with self.subTest(total=total, strong=strong):
                    self.assertLessEqual(strong_pct + weak_pct, 100)
                    self.assertEqual(strong_pct + weak_pct, badge_pct)

    def test_ops_panel_no_longer_renders_the_schedule_diagnostics(self):
        # The whole 调度核对 block was removed: the alignment checker flagged the
        # intentional 18:00 fallback line and the trigger reader always reported
        # zero, so every line in it was noise.
        summary = _summary(total_targets=1, today_confirmed_targets=1)
        account = _account_row(
            total_targets=1,
            confirmed_targets=[{"status": "sent"}],
        )

        html = self._render(
            summary,
            [account],
            template="settings.html",
            schedule_alignment={
                "windowEnabled": True,
                "configLabel": "10:00-18:00",
                "fixedLabel": "",
                "detail": "配置已启用发送窗口，但 spool 中的任务行形态不一致",
                "aligned": False,
                "missingTriggers": True,
                "lines": ["*/20 10-17 * * *", "0 18 * * *"],
            },
            recent_triggers=["[AUTO_TRIGGER] 2026-09-19T18:00:11+08:00 unsent fallback start"],
        )

        for gone in (
            "调度核对",
            "需要核对",
            "形态不一致",
            "没有任何触发记录",
            "最近没有可读的定时触发记录",
            "最近触发记录",
            "alignment-row",
            "*/20 10-17",
            "0 18 * * *",
        ):
            with self.subTest(removed=gone):
                self.assertNotIn(gone, html)

        self.assertNotIn("⚠", html)
        self.assertNotIn("——", html)
        # The controls that stay behind must still be there.
        self.assertIn("补发异常", html)
        self.assertIn("全部重发", html)
        # 发送窗口的控件已经移到「发送设置」页
        send_html = self._render(summary, [account], template="send_settings.html")
        # 全局调度已下线，改由每个账号自己的「发送时间」触发
        self.assertNotIn("自动发送窗口", send_html)
        self.assertNotIn("预览效果", send_html)
        # 设置改成改动即保存，不再有「保存发送时间」按钮
        # 页面没有账号时不渲染表单；改断言模板本身仍是自动保存
        template = (
            Path(app_module.__file__).resolve().parents[0] / "templates" / "send_settings.html"
        ).read_text(encoding="utf-8")
        self.assertIn("data-autosave", template)
        self.assertNotIn("保存发送时间", send_html)

    def test_window_notice_uses_the_icon_notice(self):
        app_module.templates.env.globals["schedule_window_state"] = lambda: {
            "inside": True,
            "label": "10:00-18:00",
            "endHour": 18,
        }
        summary = _summary(total_targets=1, today_confirmed_targets=1)
        account = _account_row(
            total_targets=1,
            confirmed_targets=[{"status": "sent"}],
        )

        html = self._render(summary, [account], template="send_settings.html")

        self.assertNotIn("⚠", html)
        # 全局发送窗口已取消，页面上不再出现这条提示
        self.assertNotIn("当前处于发送窗口", html)
        self.assertNotIn("窗口配置在此期间不可修改", html)


    def test_static_assets_no_longer_ship_the_warning_glyph(self):
        root = Path(app_module.TEMPLATES_DIR).parents[0]
        for name in (
            "templates/dashboard.html",
            "templates/settings.html",
            "static/app.js",
            "static/app.css",
        ):
            with self.subTest(asset=name):
                text = (root / name).read_text(encoding="utf-8")
                self.assertNotIn("⚠", text)


if __name__ == "__main__":
    unittest.main()


class GroupPingSummaryTests(unittest.TestCase):
    """群保活的总数只能是「设置里勾选的群」，不是扫描到的全部群。

    勾选现在是按抖音账号存的（``accountSettings[key].groupPing.groups``），
    状态也是按账号分桶的，所以这里同时喂账号、配置和状态三样东西。
    """

    ACCOUNT = {"account_ref": "acc-1", "unique_id": "1", "username": "主号", "enabled": True}

    def _summary(self, groups, names, sent, *, interval_days=7, sent_ago_days=0):
        bucket = {"_names": list(names)}
        sent_at = datetime.now(timezone.utc) - timedelta(days=sent_ago_days)
        for name in sent:
            bucket[name] = {"lastSent": sent_at.isoformat(timespec="seconds")}
        state = {"accounts": {"acc-1": bucket}}
        config = {
            "accountSettings": {
                "acc-1": {
                    "groupPing": {
                        "enabled": True,
                        "groups": list(groups),
                        "intervalDays": interval_days,
                    }
                }
            }
        }
        settings = {"enabled": True, "intervalDays": interval_days}
        with (
            patch.object(app_module, "group_ping_settings", return_value=settings),
            patch.object(app_module, "group_ping_state", return_value=state),
        ):
            return app_module.group_ping_summary(
                [dict(self.ACCOUNT)], state, config=config, settings=settings
            )

    def test_total_counts_only_the_selected_groups(self):
        summary = self._summary(
            groups=["A", "B", "C", "D"],
            names=["A", "B", "C", "D", "E", "F", "G", "H"],
            sent=["A", "B", "C", "D"],
        )
        self.assertEqual(4, summary["groupCount"])
        self.assertEqual(4, summary["todaySentCount"])
        self.assertEqual(0, summary["pendingCount"])

    def test_unselected_groups_are_not_counted_even_when_they_have_history(self):
        summary = self._summary(
            groups=["A"],
            names=["A", "B"],
            sent=["A", "B"],
        )
        self.assertEqual(1, summary["groupCount"])
        self.assertEqual(1, summary["todaySentCount"])
        self.assertEqual(["A"], [row["name"] for row in summary["rows"]])

    def test_empty_selection_means_no_group_is_in_scope(self):
        # 2026-12-06 起语义反转：一个群都没勾 = 一个群都不发，不再回落到扫描到的全部群。
        summary = self._summary(groups=[], names=["A", "B", "C"], sent=["A"])
        self.assertEqual(0, summary["groupCount"])
        self.assertEqual(0, summary["todaySentCount"])
        self.assertEqual(0, summary["pendingCount"])
        self.assertEqual([], [row["name"] for row in summary["rows"]])

    def test_each_account_uses_its_own_interval(self):
        # 两天前发过：账号自己配 1 天就该到期，跟着全局 7 天走就不该到期。
        own = self._summary(
            groups=["A"], names=["A"], sent=["A"], interval_days=1, sent_ago_days=2
        )
        self.assertTrue(own["rows"][0]["due"])
        inherited = self._summary(
            groups=["A"], names=["A"], sent=["A"], interval_days=7, sent_ago_days=2
        )
        self.assertFalse(inherited["rows"][0]["due"])
