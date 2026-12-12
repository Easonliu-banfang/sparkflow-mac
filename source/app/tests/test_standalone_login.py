"""独立浏览器登录 + 群聊保活 tab 修复的回归测试。"""

import asyncio
import json
import os
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from webui import app as app_module
from webui import login_lock

BASE = Path(__file__).resolve().parents[2]
if str(BASE / "bin") not in sys.path:
    sys.path.insert(0, str(BASE / "bin"))

import group_ping  # noqa: E402

ADMIN = {"username": "admin", "role": "admin", "account_refs": [], "session_id": "s-admin"}


class EnsureLoginDesktopTests(unittest.TestCase):
    """服务被 /close 关掉后，用户主动发起登录要能自动拉起。"""

    def test_non_native_mode_does_not_spawn(self):
        with patch.object(app_module, "login_desktop_display_mode", return_value="novnc"), \
             patch.object(app_module.subprocess, "Popen") as popen:
            self.assertFalse(app_module.ensure_login_desktop_running())
            popen.assert_not_called()

    def test_running_service_is_left_alone(self):
        with patch.object(app_module, "login_desktop_display_mode", return_value="native"), \
             patch.object(app_module, "_login_desktop_port_open", return_value=True), \
             patch.object(app_module.subprocess, "Popen") as popen:
            self.assertTrue(app_module.ensure_login_desktop_running())
            popen.assert_not_called()

    def test_spawns_with_native_env_when_service_is_down(self):
        captured = {}

        def fake_popen(argv, **kwargs):
            captured["argv"] = argv
            captured["kwargs"] = kwargs

        with patch.object(app_module, "login_desktop_display_mode", return_value="native"), \
             patch.object(app_module, "login_desktop_api_url", return_value="http://127.0.0.1:18090"), \
             patch.object(app_module, "_login_desktop_port_open", side_effect=[False, True]), \
             patch.object(app_module.time, "sleep"), \
             patch.object(app_module.subprocess, "Popen", side_effect=fake_popen):
            self.assertTrue(app_module.ensure_login_desktop_running())

        env = captured["kwargs"]["env"]
        self.assertEqual("native", env["LOGIN_DESKTOP_MODE"])
        self.assertEqual("18090", env["LOGIN_DESKTOP_API_PORT"])
        self.assertTrue(env["LOGIN_PROFILE_DIR"].endswith("state/login-profile"))
        self.assertTrue(captured["argv"][1].endswith("login_desktop_server.py"))


class StandaloneLoginPageTests(unittest.TestCase):
    """native 模式下 App 里不能再出现内嵌二维码。"""

    def setUp(self):
        self.client = TestClient(app_module.app, raise_server_exceptions=True)
        patches = [
            patch.object(app_module, "get_userData", return_value=[]),
            patch.object(app_module, "get_visible_accounts", return_value=[]),
            patch.object(app_module, "get_ops_snapshot", return_value={}),
            patch.object(app_module, "get_config", return_value={}),
            patch.object(app_module, "get_app_settings", return_value={"login_desktop_mode": "native"}),
            patch.object(app_module, "get_web_users", return_value=[]),
            patch.object(app_module, "current_user", return_value=ADMIN["username"]),
            patch.object(app_module, "current_principal", return_value=ADMIN),
        ]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)

    def test_native_page_has_no_embedded_qr(self):
        response = self.client.get("/login-workspace")
        self.assertEqual(200, response.status_code)
        body = response.text
        self.assertIn('data-display-mode="native"', body)
        self.assertNotIn("login-qr-image", body)
        self.assertNotIn('href="/login-desktop/qr"', body)
        self.assertIn("data-standalone-login-card", body)
        self.assertIn("data-focus-native-browser", body)
        self.assertIn("短信验证码", body)
        self.assertIn("打开独立浏览器", body)

    def test_native_page_has_one_button_group_and_no_duplicate_panels(self):
        body = self.client.get("/login-workspace").text
        # 页头不再重复一组按钮，右侧 iframe / native-panel 整块也不再渲染
        self.assertEqual(1, body.count('class="button button-primary login-desktop-open"'))
        self.assertEqual(1, body.count("login-desktop-save"))
        self.assertEqual(1, body.count("data-standalone-status"))
        self.assertNotIn("data-login-frame", body)
        self.assertNotIn("data-native-login", body)
        self.assertIn("standalone-layout", body)
        self.assertIn("data-cookie-login", body)

    def test_novnc_page_keeps_qr_and_interactive_frame(self):
        with patch.object(app_module, "get_app_settings", return_value={"login_desktop_mode": "novnc"}):
            body = self.client.get("/login-workspace").text
        self.assertIn("login-qr-image", body)
        self.assertIn("data-login-frame", body)
        self.assertIn("data-native-login", body)
        self.assertNotIn("data-standalone-status", body)


class LoginLeaseTtlTests(unittest.TestCase):
    """切到独立浏览器做短信验证时，后台心跳会被节流，租约不能还是 60 秒。"""

    def test_native_lease_is_longer_than_novnc(self):
        with patch.dict(os.environ, {"SPARKFLOW_LOGIN_DESKTOP_MODE": "native"}):
            native = login_lock.lease_ttl_seconds()
        with patch.dict(os.environ, {"SPARKFLOW_LOGIN_DESKTOP_MODE": "novnc"}):
            novnc = login_lock.lease_ttl_seconds()
        self.assertEqual(60, novnc)
        self.assertGreaterEqual(native, 300)

    def test_expired_respects_mode_aware_ttl(self):
        active = {"last_heartbeat_at": time.time() - 120}  # 2 分钟没心跳
        with patch.dict(os.environ, {"SPARKFLOW_LOGIN_DESKTOP_MODE": "native"}):
            self.assertFalse(login_lock._expired(active), "独立浏览器模式下切窗 2 分钟不该被回收")
        with patch.dict(os.environ, {"SPARKFLOW_LOGIN_DESKTOP_MODE": "novnc"}):
            self.assertTrue(login_lock._expired(active), "noVNC 仍按 60 秒回收队列")


class _FakeTab:
    def __init__(self, text, visible):
        self.text, self.visible, self.clicked = text, visible, False

    async def is_visible(self, **kwargs):
        return self.visible

    async def inner_text(self, **kwargs):
        return self.text

    async def click(self, **kwargs):
        self.clicked = True


class _FakeLocator:
    def __init__(self, tabs):
        self.tabs = tabs

    async def count(self):
        return len(self.tabs)

    def nth(self, index):
        return self.tabs[index]


class GroupPingTabTests(unittest.TestCase):
    """群保活必须切到「群消息」tab，且只点可见的 tab 副本。"""

    def test_click_visible_tab_skips_hidden_copy(self):
        hidden = _FakeTab("群消息", False)
        shown = _FakeTab("群消息", True)
        other = _FakeTab("朋友私信", True)

        class Page:
            def locator(self, selector):
                return _FakeLocator([hidden, shown] if "sub-tab-item" in selector else [other])

            async def evaluate(self, *args, **kwargs):
                return False

        page = Page()
        ok = asyncio.run(group_ping.click_visible_tab(page, text="群消息"))
        self.assertTrue(ok)
        self.assertFalse(hidden.clicked)
        self.assertTrue(shown.clicked)
        self.assertFalse(other.clicked)

    def test_open_group_always_enters_group_tab_first(self):
        """发送时浏览器是新开的，不先切 tab 就永远找不到群。"""
        calls = []

        async def fake_enter(page):
            calls.append("enter")
            return True

        async def fake_wait(page):
            calls.append("wait")
            return False  # 列表没就绪就短路，不碰真实 locator

        with patch.object(group_ping, "enter_group_tab", side_effect=fake_enter), \
             patch.object(group_ping, "wait_group_list", side_effect=fake_wait):
            result = asyncio.run(group_ping.open_group(object(), "某群"))

        self.assertFalse(result)
        self.assertEqual(["enter", "wait"], calls)


if __name__ == "__main__":
    unittest.main()
