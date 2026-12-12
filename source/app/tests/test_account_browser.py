"""账号页的两个新契约：登录态只有两档，以及「打开浏览器」。

账号页重设计后只剩两个状态（已登录/未登录）和四个动作，其中「打开浏览器」
需要起一个独立进程。这里锁住三件容易回归的事：

1. 判定只认应用真正记录过的证据，不从计时器猜。
2. 打开浏览器必须走 CSRF + 账号归属校验，不能变成任意起进程的入口。
3. 同一账号已经有浏览器开着时不能再起第二个（浏览器档案只能被一个进程驱动）。
"""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from utils import config as config_module
from webui import app as app_module
from webui import ops as ops_module

ACCOUNT_ID = "1234567890"
ADMIN = {"username": "admin", "role": "admin", "account_refs": [], "session_id": "s"}
OTHER = {"username": "other", "role": "user", "account_refs": ["acc-9"], "session_id": "o"}
OWNER = {"username": "owner", "role": "user", "account_refs": ["acc-1"], "session_id": "w"}


def _account(**extra):
    account = {
        "account_ref": "acc-1",
        "unique_id": ACCOUNT_ID,
        "username": "主号",
        "enabled": True,
        "cookies": [{"name": "sessionid", "value": "v", "domain": ".douyin.com"}],
        "targets": ["阿杰"],
    }
    account.update(extra)
    return account


def isolate(test_case, accounts):
    temp_dir = tempfile.TemporaryDirectory()
    test_case.addCleanup(temp_dir.cleanup)
    path = Path(temp_dir.name) / "usersData.json"
    path.write_text(json.dumps(accounts, ensure_ascii=False), encoding="utf-8")
    patches = [
        patch.object(config_module, "get_environment", return_value=config_module.Environment.LOCAL),
        patch.object(config_module, "users_data_path", return_value=path),
    ]
    for item in patches:
        item.start()
        test_case.addCleanup(item.stop)
    cached = config_module.userData
    config_module.userData = None
    test_case.addCleanup(lambda: setattr(config_module, "userData", cached))
    return path


class AccountLoginViewTests(unittest.TestCase):
    def test_no_stored_cookies_means_logged_out(self):
        view = ops_module.account_login_view({"username": "主号"})
        self.assertEqual("logged_out", view["state"])
        self.assertEqual("未登录", view["label"])
        self.assertTrue(view["needs_relogin"])

    def test_a_passing_patrol_means_logged_in(self):
        view = ops_module.account_login_view(
            _account(patrol={"checkedAt": "2026-12-05T10:21:00+00:00", "login": {"ok": True}})
        )
        self.assertEqual("logged_in", view["state"])
        self.assertEqual("已登录", view["label"])
        self.assertFalse(view["needs_relogin"])
        self.assertEqual("12-05 18:21", view["checked_label"])

    def test_a_failed_patrol_shows_its_reason(self):
        view = ops_module.account_login_view(
            _account(
                patrol={
                    "checkedAt": "2026-12-05T10:21:00+00:00",
                    "login": {"ok": False, "reason": "页面出现登录提示"},
                }
            )
        )
        self.assertEqual("logged_out", view["state"])
        self.assertEqual("页面出现登录提示", view["reason"])

    def test_the_post_login_check_can_also_mark_it_lost(self):
        view = ops_module.account_login_view(
            _account(login_verification={"state": "login_required", "reason": "扫码已过期"})
        )
        self.assertEqual("logged_out", view["state"])
        self.assertEqual("扫码已过期", view["reason"])

    def test_a_send_failure_is_not_a_logout(self):
        """发送失败/限流也写 account_health，但那不是登录掉了。"""
        view = ops_module.account_login_view(
            _account(
                account_health={
                    "healthy": False,
                    "category": "send_unconfirmed",
                    "reason": "发送结果缺少强确认",
                }
            )
        )
        self.assertEqual("logged_in", view["state"])

    def test_a_login_health_record_is_a_logout(self):
        view = ops_module.account_login_view(
            _account(
                account_health={
                    "healthy": False,
                    "category": "login_required",
                    "reason": "登录已失效",
                }
            )
        )
        self.assertEqual("logged_out", view["state"])
        self.assertEqual("登录已失效", view["reason"])

    def test_an_unverified_check_stays_logged_in(self):
        """verifying/unverified 只是「还没核实」，不该被显示成掉线。"""
        view = ops_module.account_login_view(
            _account(login_verification={"state": "unverified", "reason": "暂时无法核实"})
        )
        self.assertEqual("logged_in", view["state"])


class OpenAccountBrowserTests(unittest.TestCase):
    def setUp(self):
        self.path = isolate(self, [_account()])
        self.client = TestClient(app_module.app)
        self.spawned = []
        self.next_state = {
            "state": "open",
            "accountRef": "acc-1",
            "uniqueId": ACCOUNT_ID,
            "pid": os.getpid(),
        }
        temp_dir = Path(tempfile.mkdtemp())
        self.state_file = temp_dir / "account-browser.json"
        self.addCleanup(lambda: self.state_file.exists() and self.state_file.unlink())
        patches = [
            patch.object(app_module, "ACCOUNT_BROWSER_STATE_PATH", self.state_file),
            patch.object(app_module, "ACCOUNT_BROWSER_LOG", temp_dir / "account-browser.log"),
            patch.object(app_module.subprocess, "Popen", side_effect=self._fake_popen),
        ]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)

    def _fake_popen(self, args, **kwargs):
        self.spawned.append((args, kwargs))
        # 模拟脚本起来后把状态写出来（默认成功打开）。状态文件按账号分开存，
        # 多账号同时开着浏览器时互不覆盖。
        self.state_file.write_text(
            json.dumps({"accounts": {"acc-1": self.next_state}}, ensure_ascii=False),
            encoding="utf-8",
        )
        return unittest.mock.MagicMock()

    def _as(self, principal, csrf=True):
        for item in (
            patch.object(app_module, "current_user", return_value=(principal or {}).get("username")),
            patch.object(app_module, "current_principal", return_value=principal),
            patch.object(app_module, "validate_csrf", return_value=csrf),
        ):
            item.start()
            self.addCleanup(item.stop)

    def _post(self):
        return self.client.post(f"/accounts/{ACCOUNT_ID}/browser", data={"csrf_token": "t"})

    def test_requires_login(self):
        self._as(None)
        self.assertEqual(401, self._post().status_code)
        self.assertEqual([], self.spawned)

    def test_rejects_bad_csrf(self):
        self._as(ADMIN, csrf=False)
        self.assertEqual(403, self._post().status_code)
        self.assertEqual([], self.spawned)

    def test_other_users_account_is_forbidden(self):
        self._as(OTHER)
        self.assertEqual(403, self._post().status_code)
        self.assertEqual([], self.spawned)

    def test_owner_opens_the_accounts_own_browser(self):
        self._as(OWNER)
        response = self._post()
        self.assertEqual(200, response.status_code, response.text)
        self.assertEqual("open", response.json()["state"])
        self.assertEqual(1, len(self.spawned))
        args = self.spawned[0][0]
        self.assertIn("--account-ref", args)
        self.assertIn("acc-1", args)
        # 独立进程：不能挂在 uvicorn 的会话上，否则控制台退出会带走浏览器。
        self.assertTrue(self.spawned[0][1]["start_new_session"])

    def test_busy_helper_reports_a_conflict(self):
        """账号锁抢不到时，脚本会把状态写成 busy，页面要给出人话而不是 500。"""
        self._as(OWNER)
        self.next_state = {"state": "busy", "reason": "浏览器正被占用"}
        response = self._post()
        self.assertEqual(409, response.status_code)
        self.assertIn("占用", response.json()["error"])

    def test_an_already_open_browser_is_not_opened_twice(self):
        self._as(OWNER)
        self.state_file.write_text(
            json.dumps(
                {
                    "state": "open",
                    "accountRef": "acc-1",
                    "uniqueId": ACCOUNT_ID,
                    "pid": os.getpid(),
                }
            ),
            encoding="utf-8",
        )
        response = self._post()
        self.assertEqual(200, response.status_code)
        self.assertIn("已经打开", response.json()["message"])
        self.assertEqual([], self.spawned)

    def test_two_accounts_can_have_a_browser_open_at_the_same_time(self):
        """多账号：两个人各自开着浏览器，状态互不覆盖。"""
        self._as(ADMIN)
        isolate(
            self,
            [
                _account(),
                _account(account_ref="acc-2", unique_id="9876543210", username="小号"),
            ],
        )
        self.state_file.write_text(
            json.dumps(
                {
                    "accounts": {
                        "acc-1": {
                            "state": "open",
                            "accountRef": "acc-1",
                            "uniqueId": ACCOUNT_ID,
                            "pid": os.getpid(),
                        },
                        "acc-2": {
                            "state": "open",
                            "accountRef": "acc-2",
                            "uniqueId": "9876543210",
                            "pid": os.getpid(),
                        },
                    }
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        first = self.client.get(f"/accounts/{ACCOUNT_ID}/browser/status")
        second = self.client.get("/accounts/9876543210/browser/status")
        self.assertTrue(first.json()["open"], first.text)
        self.assertTrue(second.json()["open"], second.text)

    def test_another_accounts_browser_does_not_mark_this_one_open(self):
        self._as(ADMIN)
        self.state_file.write_text(
            json.dumps(
                {
                    "accounts": {
                        "acc-2": {
                            "state": "open",
                            "accountRef": "acc-2",
                            "uniqueId": "9876543210",
                            "pid": os.getpid(),
                        }
                    }
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        status = self.client.get(f"/accounts/{ACCOUNT_ID}/browser/status")
        self.assertFalse(status.json()["open"], status.text)

    def test_a_dead_helper_does_not_block_a_new_browser(self):
        """脚本被强杀会留下 open 状态，pid 已经没了就不该继续挡着。"""
        self._as(OWNER)
        self.state_file.write_text(
            json.dumps(
                {
                    "state": "open",
                    "accountRef": "acc-1",
                    "uniqueId": ACCOUNT_ID,
                    "pid": 999999,
                }
            ),
            encoding="utf-8",
        )
        response = self._post()
        self.assertEqual(200, response.status_code)
        self.assertEqual(1, len(self.spawned))


if __name__ == "__main__":
    unittest.main()


class AccountBrowserScriptStateTests(unittest.TestCase):
    """bin/account_browser.py 的状态文件按账号分开存。

    旧格式是「整份文件一条记录」，多账号时开第二个会写不进去（被「别的进程
    正开着」挡掉），于是第二个账号永远显示没打开。
    """

    def setUp(self):
        import importlib.util

        script = Path(app_module.PROJECT_ROOT) / "bin" / "account_browser.py"
        spec = importlib.util.spec_from_file_location("account_browser_script", script)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        temp_dir = Path(tempfile.mkdtemp())
        module.STATE = temp_dir
        module.STATE_FILE = temp_dir / "account-browser.json"
        self.module = module

    def test_writing_one_account_keeps_the_other(self):
        module = self.module
        module._write_state("acc-1", {"state": "open", "pid": os.getpid()})
        module._write_state("acc-2", {"state": "open", "pid": os.getpid()})
        states = module._read_all_states()
        self.assertIn("acc-1", states)
        self.assertIn("acc-2", states)

    def test_clearing_one_account_leaves_the_other_open(self):
        module = self.module
        module._write_state("acc-1", {"state": "open", "pid": os.getpid()})
        module._write_state("acc-2", {"state": "open", "pid": os.getpid()})
        module._clear_state("acc-2")
        states = module._read_all_states()
        self.assertIn("acc-1", states)
        self.assertNotIn("acc-2", states)

    def test_legacy_single_record_file_is_still_readable(self):
        module = self.module
        module.STATE_FILE.write_text(
            json.dumps({"state": "open", "accountRef": "acc-1", "pid": os.getpid()}),
            encoding="utf-8",
        )
        self.assertIn("acc-1", module._read_all_states())
