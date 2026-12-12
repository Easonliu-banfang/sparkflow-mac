import json
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from webui import app as app_module


ADMIN = {"username": "admin", "role": "admin", "account_refs": [], "session_id": "s-admin"}
FRIEND = {"username": "zxb", "role": "user", "account_refs": ["ref-1"], "session_id": "s-user"}

ACCOUNTS = [
    {
        "unique_id": "1001",
        "account_ref": "ref-1",
        "username": "主号",
        "enabled": True,
        "targets": ["阿杰"],
        "friends_cache": ["阿杰", "晓晓"],
    },
    {
        "unique_id": "1002",
        "account_ref": "ref-2",
        "username": "小号",
        "enabled": False,
        "targets": [],
        "friends_cache": [],
    },
]


def _snapshot():
    summary = {
        "total_targets": 4,
        "enabled_accounts": 1,
        "today_confirmed_targets": 1,
        "today_page_echo_targets": 1,
        "today_receipt_only_targets": 0,
        "today_unconfirmed_targets": 1,
        "today_failed_targets": 0,
        "today_account_blocked_targets": 0,
        "today_attention_targets": 1,
        "today_pending_targets": 1,
        "today_unprocessed_targets": 0,
        "last_confirmed_display": "10-03 14:02",
    }
    row = {
        "unique_id": "1001",
        "username": "主号",
        "state": "attention",
        "total_targets": 4,
        "confirmed_targets": [{"target": "阿杰", "confirmationLabel": "服务端回执", "message": "hi"}],
        "page_echo_targets": [],
        "page_echo_count": 1,
        "receipt_only_targets": [],
        "receipt_only_count": 0,
        "unconfirmed_targets": [{"target": "晓晓", "categoryLabel": "待核验", "attemptCount": 1}],
        "failed_targets": [],
        "pending_targets": [],
        "unprocessed_targets": [],
        "account_blocked_targets": [],
        "attention_count": 1,
        "pending_count": 1,
        "warnings": [],
        "account_failure": {},
        "friend_index_meta": {},
        "friend_index_count": 0,
    }
    return {
        "send_console": {"summary": summary, "accounts": [row], "nowDisplay": "10-03 14:20"},
        "task_lock": {"running": False, "stale": False, "ageSeconds": 0},
        "schedule": {"label": "10:00-18:00/20m", "nextTriggerDisplay": "10-03 14:40"},
        "daily_schedule": "10:00-18:00/20m",
        "containers": [],
    }


def _visible(principal, accounts=None):
    del accounts
    if principal and principal.get("role") == "admin":
        return [dict(item) for item in ACCOUNTS]
    refs = set((principal or {}).get("account_refs", []))
    return [dict(item) for item in ACCOUNTS if item["account_ref"] in refs]


class RedesignedPagesTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app_module.app, raise_server_exceptions=True)
        patches = [
            # Never touch the real account store from these rendering tests.
            patch.object(app_module, "get_userData", return_value=[dict(item) for item in ACCOUNTS]),
            patch.object(app_module, "get_visible_accounts", side_effect=_visible),
            patch.object(app_module, "get_ops_snapshot", side_effect=lambda **_: _snapshot()),
            patch.object(app_module, "get_config", return_value={
                "messageTemplate": "续火花",
                "sendStrategy": {"messageVariants": [], "shuffleTargets": True,
                                 "messageIntervalSecondsMin": 45, "messageIntervalSecondsMax": 150},
            }),
            patch.object(app_module, "get_web_users", return_value=[]),
        ]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)

    def _as(self, principal):
        user = patch.object(app_module, "current_user", return_value=principal["username"])
        who = patch.object(app_module, "current_principal", return_value=principal)
        user.start()
        who.start()
        self.addCleanup(user.stop)
        self.addCleanup(who.stop)

    def _get(self, path):
        return self.client.get(path, follow_redirects=False)

    def test_every_page_renders_for_an_admin(self):
        self._as(ADMIN)
        for path, marker in (
            ("/", "今天还差 2 个火花"),
            ("/progress", "运行历史"),
            ("/accounts", 'data-page="accounts"'),
            ("/login-workspace", 'id="login-desktop-controls"'),
            ("/settings", 'id="local"'),
            ("/ops/logs", 'data-page="logs"'),
        ):
            with self.subTest(path=path):
                response = self._get(path)
                self.assertEqual(200, response.status_code)
                self.assertEqual("no-store", response.headers["cache-control"])
                self.assertIn(marker, response.text)
                self.assertIn('href="/ops/logs"', response.text)

    def test_the_console_is_a_single_local_owner(self):
        """There is no second role any more: one machine, one owner."""
        self._as(ADMIN)
        settings_page = self._get("/settings").text
        self.assertIn('action="/account/username"', settings_page)
        self.assertIn('id="local"', settings_page)
        # The password gate and the multi-user console are gone.
        self.assertNotIn('action="/account/password"', settings_page)
        self.assertNotIn('action="/admin/users/create"', settings_page)
        self.assertNotIn('type="password" name="new_password"', settings_page)

        # The owner sees every account and the logs link.
        accounts_page = self._get("/accounts").text
        self.assertIn("主号", accounts_page)
        self.assertIn("小号", accounts_page)
        self.assertEqual(200, self._get("/ops/logs").status_code)

    def test_anonymous_visitors_are_adopted_as_the_local_owner(self):
        """No session means no login form — the request becomes the owner."""
        for path in ("/", "/accounts", "/login-workspace", "/settings"):
            with self.subTest(path=path):
                response = self._get(path)
                self.assertEqual(200, response.status_code)
        legacy = self._get("/login")
        self.assertEqual(303, legacy.status_code)
        self.assertEqual("/", legacy.headers["location"])

    def test_relogin_preselects_only_a_visible_account(self):
        self._as(FRIEND)
        page = self._get("/login-workspace?relogin=1001").text
        # 按钮的 class/属性顺序随页面重设计变化，断言绑定在数据契约上
        self.assertIn("login-desktop-open", page)
        self.assertIn("login-desktop-save", page)
        self.assertIn('data-relogin-unique-id="1001"', page)

        hidden = self._get("/login-workspace?relogin=1002").text
        self.assertIn('data-login-mode="add"', hidden)
        self.assertNotIn('data-relogin-unique-id="1002"', hidden)

    def test_accounts_page_links_relogin_to_the_login_page(self):
        self._as(ADMIN)
        page = self._get("/accounts").text
        self.assertIn('href="/login-workspace?relogin=1001"', page)
        # Only the login page hosts the workspace controls.
        self.assertNotIn("login-desktop-controls", page)
        self.assertNotIn("login-desktop-controls", self._get("/").text)

    def test_old_single_page_anchors_redirect_to_the_new_pages(self):
        base = (Path(app_module.TEMPLATES_DIR) / "base.html").read_text(encoding="utf-8")
        for anchor, target in (
            ("#account-management", "/accounts"),
            ("#interactive-login-section", "/login-workspace"),
            ("#config-panel", "/send-settings#messages"),
            ("#ops-panel", "/settings#ops"),
            ("#settings-panel", "/settings#system"),
            ("#user-management", "/settings#local"),
            ("#password-panel", "/settings#local"),
        ):
            with self.subTest(anchor=anchor):
                self.assertIn(f'"{anchor}": "{target}"', base)

    def test_legacy_encoded_fragment_paths_redirect_to_safe_query_anchors(self):
        self._as(ADMIN)
        for path, location in (
            ("/settings%23notify", "/settings?_anchor=notify"),
            ("/accounts%23account-1001", "/accounts?_anchor=account-1001"),
        ):
            response = self._get(path + "?next=https%3A%2F%2Fevil.test")
            self.assertEqual(303, response.status_code)
            self.assertEqual(location, response.headers["location"])
        self.assertEqual(404, self._get("/accounts%23account-invalid").status_code)

    def test_send_content_editor_exposes_text_and_emoji_rows(self):
        """发送内容不再是一个 textarea：文字和表情混排，表情写成 [续火花]。"""
        self._as(ADMIN)
        page = self._get("/send-settings").text
        self.assertIn("data-variant-editor", page)
        # 表情名单要真的传到前端，否则抽屉是空的
        self.assertIn('data-emoji-names="', page)
        self.assertIn("续火花", page)
        self.assertIn("data-variant-tray", page)
        self.assertIn("data-add-emoji", page)
        # 真正提交的仍是这个多行文本字段
        self.assertIn('name="messageVariants"', page)
        self.assertIn("data-variant-value", page)

    def test_form_posts_return_to_the_page_they_came_from(self):
        self._as(ADMIN)
        with (
            patch.object(app_module, "validate_csrf", return_value=True),
            patch.object(app_module, "update_config"),
            patch.object(app_module, "refresh_proxy"),
            patch.object(app_module, "create_web_user"),
        ):
            self.assertEqual("/send-settings?_anchor=messages", self.client.post("/config", data={"csrf_token": "t"}, follow_redirects=False).headers["location"])
            self.assertEqual("/settings?_anchor=ops", self.client.post("/ops/proxy/refresh", data={"csrf_token": "t"}, follow_redirects=False).headers["location"])
            self.assertEqual("/settings?_anchor=users", self.client.post("/admin/users/create", data={"csrf_token": "t", "username": "a", "password": "b"}, follow_redirects=False).headers["location"])

    def test_theme_follows_the_system_until_the_user_picks_one(self):
        base = (Path(app_module.TEMPLATES_DIR) / "base.html").read_text(encoding="utf-8")
        self.assertFalse((Path(app_module.TEMPLATES_DIR) / "login.html").exists())
        for page in (base,):
            head = page[: page.index("</head>")]
            self.assertIn('localStorage.getItem("sparkflow-theme")', head)
            self.assertIn("prefers-color-scheme: dark", head)
            self.assertNotIn('data-theme="dark"', page[: page.index("<head>")])
        script = (Path(app_module.STATIC_DIR) / "app.js").read_text(encoding="utf-8")
        self.assertIn('localStorage.setItem(storageKey, next)', script)

    def test_unused_stylesheet_is_gone(self):
        self.assertFalse((Path(app_module.STATIC_DIR) / "styles.css").exists())

    def test_resend_all_stays_disabled_with_nothing_to_send(self):
        # The overview poll re-enables plain "disable while running" buttons; tie this one to the total.
        for name in ("dashboard.html", "settings.html"):
            page = (Path(app_module.TEMPLATES_DIR) / name).read_text(encoding="utf-8")
            form = page[page.index('action="/ops/run-now"'):]
            button = form[form.index("<button"): form.index(">", form.index("<button"))]
            with self.subTest(page=name):
                self.assertIn('data-action-count-source="total"', button)

    def test_wide_screens_center_the_page(self):
        css = (Path(app_module.STATIC_DIR) / "app.css").read_text(encoding="utf-8")
        rule = css[css.index(".page {"):]
        rule = rule[: rule.index("}")]
        self.assertIn("max-width: 1520px", rule)
        self.assertIn("margin-inline: auto", rule)

    def test_dashboard_no_longer_renders_the_window_timeline(self):
        # 今日页的「今日发送窗口」卡片与时间轴已移除，发送时间统一到发送设置页。
        self._as(ADMIN)
        with patch.dict(app_module.templates.env.globals,
                        {"schedule_window_state": lambda: {"enabled": True, "startHour": 10, "endHour": 18}}):
            page = self._get("/").text
        self.assertNotIn("今日发送窗口", page)
        self.assertNotIn('<span class="now" title="14:00">', page)

    def test_focus_ring_is_not_hidden_by_component_shadows(self):
        css = (Path(app_module.STATIC_DIR) / "app.css").read_text(encoding="utf-8")
        rule = css[css.index(":focus-visible {"):]
        rule = rule[: rule.index("}")]
        self.assertIn("outline: 2px solid var(--flame)", rule)
        self.assertNotIn("box-shadow", rule)
        self.assertIn(".fold > summary:focus-visible", css)

    def test_focused_controls_scroll_clear_of_the_phone_tab_bar(self):
        css = (Path(app_module.STATIC_DIR) / "app.css").read_text(encoding="utf-8")
        mobile = css[css.index("@media (max-width: 900px)"):]
        mobile = mobile[: mobile.index(".tabbar {")]
        self.assertIn("html { scroll-padding-top: 68px; scroll-padding-bottom: calc(92px + env(safe-area-inset-bottom)); }", mobile)
        # The section's own margin adds to the padding; together they keep the old 80px landing.
        self.assertIn(".settings-section { scroll-margin-top: 12px; }", mobile)
        narrow = css[css.index("@media (max-width: 1100px)"):]
        self.assertIn(".segment-button { min-height: 40px; }", narrow[: narrow.index("\n}") + 2])
        self.assertIn("html { scroll-padding: 8px; }", css)

    def test_focus_scrolls_strip_items_and_textareas_fully_into_view(self):
        script = (Path(app_module.STATIC_DIR) / "app.js").read_text(encoding="utf-8")
        handler = script[script.index('document.addEventListener("focusin"'):]
        handler = handler[: handler.index("\n  });")]
        self.assertIn('.settings-nav, .segmented-control', handler)
        self.assertIn('matches("textarea")', handler)
        self.assertIn('scrollIntoView({ block: "nearest", inline: "nearest" })', handler)
        # Only keyboard focus scrolls; clicks, taps and window refocus leave the page alone.
        self.assertIn("if (!focusFromTab", handler)
        self.assertIn('focusFromTab = event.key === "Tab"', script)
        self.assertIn('addEventListener("pointerdown", () => { focusFromTab = false; }', script)

    def test_global_scroll_padding_comes_before_the_phone_override(self):
        css = (Path(app_module.STATIC_DIR) / "app.css").read_text(encoding="utf-8")
        self.assertLess(css.index("html { scroll-padding: 8px; }"), css.index("@media (max-width: 900px)"))
        self.assertIn(".segmented-control, .settings-nav { scroll-padding-inline: 8px; }", css)
        # 8px padding + 16px margin keeps desktop anchors 24px from the top.
        self.assertIn(".settings-section { scroll-margin-top: 16px; }", css)


class PerConversationPromptPageTests(unittest.TestCase):
    """「按会话定制」：每个人/每个群独立提示词的设置页与接口。"""

    def setUp(self):
        self.client = TestClient(app_module.app, raise_server_exceptions=True)
        patches = [
            patch.object(app_module, "get_userData", return_value=[dict(item) for item in ACCOUNTS]),
            patch.object(app_module, "get_visible_accounts", side_effect=_visible),
            patch.object(app_module, "get_ops_snapshot", side_effect=lambda **_: _snapshot()),
            patch.object(
                app_module,
                "get_config",
                return_value={
                    "autoReply": {
                        "enabled": True,
                        "scope": "both",
                        "systemPrompt": "全局话术",
                        "groupPrompts": {"电竞群": {"systemPrompt": "群里专用"}},
                        "conversationConfigs": {"电竞群": {"enabled": True}},
                    }
                },
            ),
            patch.object(app_module, "get_web_users", return_value=[]),
        ]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)

    def _as(self, principal):
        user = patch.object(app_module, "current_user", return_value=principal["username"])
        who = patch.object(app_module, "current_principal", return_value=principal)
        user.start()
        who.start()
        self.addCleanup(user.stop)
        self.addCleanup(who.stop)

    def test_auto_reply_page_renders_per_account_sections(self):
        self._as(ADMIN)
        response = self.client.get("/auto-reply", follow_redirects=False)
        self.assertEqual(200, response.status_code)
        # 现在的页面是「按账号分块」：侧栏账号 + 每账号一块 + 目标会话开关
        self.assertIn('id="account-', response.text)
        self.assertIn("目标会话", response.text)
        self.assertIn("/ops/auto-reply/account/toggle", response.text)
        self.assertIn("/ops/auto-reply/conversation", response.text)
        self.assertIn("语境与安全规则", response.text)
        # 会话级配置通过 JSON 交给弹窗（tojson 会把中文转成 \uXXXX）
        self.assertIn('id="convModal"', response.text)
        self.assertIn('id="convData"', response.text)
        escaped = json.dumps("电竞群", ensure_ascii=True)[1:-1]
        self.assertIn(escaped, response.text)

    def test_saving_conversation_prompts_writes_config(self):
        self._as(ADMIN)
        captured = {}

        def fake_update(mutate, **kwargs):
            config = {}
            mutate(config)
            captured.update(config)
            return None

        with patch.object(app_module, "update_config", side_effect=fake_update):
            with patch.object(app_module, "validate_csrf", return_value=True):
                response = self.client.post(
                    "/ops/auto-reply/conversations",
                    data={
                        "csrf_token": "t",
                        "groupSystemPrompt": "群默认",
                        "friendSystemPrompt": "私信默认",
                        "groupPrompts": json.dumps({"电竞群": {"systemPrompt": "群里专用"}}),
                        "friendPrompts": json.dumps({"张三": {"systemPrompt": "张三专用"}}),
                    },
                    headers={"X-Requested-With": "XMLHttpRequest"},
                )
        self.assertEqual(200, response.status_code)
        auto = captured.get("autoReply") or {}
        self.assertEqual("群默认", auto.get("groupSystemPrompt"))
        self.assertEqual("私信默认", auto.get("friendSystemPrompt"))
        self.assertEqual("群里专用", (auto.get("groupPrompts") or {}).get("电竞群", {}).get("systemPrompt"))
        self.assertEqual("张三专用", (auto.get("friendPrompts") or {}).get("张三", {}).get("systemPrompt"))

    def test_blank_conversation_prompt_is_dropped(self):
        """清空某个会话的提示词 = 取消它的专属配置，回退到上一级。"""
        self._as(ADMIN)
        captured = {}

        def fake_update(mutate, **kwargs):
            config = {}
            mutate(config)
            captured.update(config)
            return None

        with patch.object(app_module, "update_config", side_effect=fake_update):
            with patch.object(app_module, "validate_csrf", return_value=True):
                response = self.client.post(
                    "/ops/auto-reply/conversations",
                    data={
                        "csrf_token": "t",
                        "groupPrompts": json.dumps({"电竞群": {"systemPrompt": "  "}}),
                        "friendPrompts": "{}",
                    },
                    headers={"X-Requested-With": "XMLHttpRequest"},
                )
        self.assertEqual(200, response.status_code)
        auto = captured.get("autoReply") or {}
        self.assertEqual({}, auto.get("groupPrompts"))
        self.assertEqual({}, auto.get("friendPrompts"))

    def test_normal_user_cannot_save_conversation_prompts(self):
        self._as(FRIEND)
        with patch.object(app_module, "validate_csrf", return_value=True):
            response = self.client.post(
                "/ops/auto-reply/conversations",
                data={"csrf_token": "t", "groupPrompts": "{}"},
                headers={"X-Requested-With": "XMLHttpRequest"},
            )
        self.assertIn(response.status_code, (302, 303, 403))


class DashboardSmartReplyPanelTests(unittest.TestCase):
    """今日页的「智能回复」区块：取代了原来的账号列表。"""

    def setUp(self):
        self.client = TestClient(app_module.app, raise_server_exceptions=True)
        patches = [
            patch.object(app_module, "get_userData", return_value=[dict(item) for item in ACCOUNTS]),
            patch.object(app_module, "get_visible_accounts", side_effect=_visible),
            patch.object(app_module, "get_ops_snapshot", side_effect=lambda **_: _snapshot()),
            patch.object(app_module, "get_config", return_value={"autoReply": {"enabled": True}}),
            patch.object(app_module, "get_web_users", return_value=[]),
            patch.object(app_module, "group_ping_context", return_value={}),
        ]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)
        admin = patch.object(app_module, "current_user", return_value=ADMIN["username"])
        who = patch.object(app_module, "current_principal", return_value=ADMIN)
        admin.start()
        who.start()
        self.addCleanup(admin.stop)
        self.addCleanup(who.stop)

    def test_dashboard_shows_smart_reply_panel_instead_of_account_list(self):
        response = self.client.get("/", follow_redirects=False)
        self.assertEqual(200, response.status_code)
        body = response.text
        # 智能回复区块在
        self.assertIn("智能回复", body)
        self.assertIn("今日已回复", body)
        self.assertIn("今日已评估", body)
        self.assertIn("队列待处理", body)
        self.assertIn("未读会话", body)
        self.assertIn('data-overview-value="arSent"', body)
        # 有没有「最近动态」取决于当天是否已有回复记录：两种分支都要能正常渲染，
        # 不能让这个测试依赖本机运行时数据。
        self.assertTrue(
            "data-ar-recent" in body or "data-ar-empty" in body,
            "智能回复面板应渲染最近动态列表或空状态",
        )
        # 账号列表已经下线
        self.assertNotIn("account-row", body)
        self.assertNotIn("还没有启用的账号", body)

    def test_overview_api_carries_auto_reply_payload(self):
        response = self.client.get("/api/ops/overview")
        self.assertEqual(200, response.status_code)
        auto = response.json().get("autoReply") or {}
        # 结构完整即可，具体数值取决于本机真实数据
        for key in ("listening", "today", "scan", "queue", "recent", "lastReply"):
            self.assertIn(key, auto)
        self.assertIn("sent", auto["today"])
        self.assertIn("conversations", auto["today"])
        self.assertIsInstance(auto["recent"], list)


if __name__ == "__main__":
    unittest.main()
