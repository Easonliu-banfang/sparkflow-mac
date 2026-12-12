"""同一个好友可能有两套键：昵称和 sec:uid。

老版本的发送记录用 `sec:<secUid>` 当键，现在写的是昵称。读取一直靠
``streak_state.target_aliases`` 全都认，但清理只 pop 昵称，于是：

    第一个人：失败记录是昵称键 → 发送成功 → 清掉 → 界面显示成功
    第二个人：失败记录是 sec:uid 键 → 发送成功 → 没清 → 界面永远显示失败

用户看到的就是「第一个人能成功发出消息，第二个人就不行了」。
"""
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from core import streak_state, tasks

SEC_A = "sec:MS4wLjABAAAAi72ILn35dk3RqnczxXBPXXaPmpxGsc3CyHbpxgEKxvQ"
SEC_B = "sec:MS4wLjABAAAA4np4l5fTMl2nULGbvQU7pcAeRC_xYxjGTNQ7lI8o8js"


def account_with_two_targets():
    return {
        "unique_id": "1001",
        "username": "主号A",
        "enabled": True,
        "targets": ["甲", "乙"],
        # 两个好友都已经绑定到 sec:uid
        "target_uid_bindings": {
            "甲": {"secUid": SEC_A[len("sec:"):], "uid": "111"},
            "乙": {"secUid": SEC_B[len("sec:"):], "uid": "222"},
        },
        "target_refs": {"甲": SEC_A, "乙": SEC_B},
        "failure_queue": {
            "甲": {"category": "send_unconfirmed", "reason": "旧的", "attemptCount": 10},
            SEC_B: {"category": "unknown", "reason": "旧的", "attemptCount": 8},
        },
        "message_history": {},
    }


class AliasCleanupTests(unittest.TestCase):
    def test_aliases_cover_both_keys(self):
        account = account_with_two_targets()
        self.assertIn("乙", streak_state.target_aliases(account, "乙"))
        self.assertIn(SEC_B, streak_state.target_aliases(account, "乙"))

    def test_clearing_a_target_removes_every_key_it_is_known_by(self):
        account = account_with_two_targets()
        cleaned = streak_state.without_failure(account, "乙")
        self.assertNotIn(SEC_B, cleaned)
        self.assertNotIn("乙", cleaned)
        # 别人的记录不能被顺手清掉
        self.assertIn("甲", cleaned)

    def test_clearing_does_not_mutate_the_original_bucket(self):
        account = account_with_two_targets()
        streak_state.without_failure(account, "乙")
        self.assertIn(SEC_B, account["failure_queue"])


class SuccessClearsLegacyFailureTests(unittest.TestCase):
    """发送成功后，旧键那条失败记录必须一起消失。"""

    def _run_success(self, target_name):
        account = account_with_two_targets()
        stored = {}

        def fake_update(mutate, force_reload=False):
            accounts = [account]
            result = mutate(accounts)
            stored["account"] = accounts[0]
            # update_user_data 返回的是更新后的账号（失败时是 None）
            if isinstance(result, tuple):
                return result[0]
            return result

        sent_at = datetime(2026, 12, 5, 12, 41, tzinfo=timezone.utc).isoformat()
        with patch.object(tasks, "update_user_data", side_effect=fake_update):
            tasks._persist_browser_send_success(
                dict(account),
                target_name,
                "续火花(自动）",
                sent_at,
                detail="last own message matches sent text",
                dom_bubble_seen=True,
            )
        return stored.get("account") or {}

    def test_a_legacy_uid_keyed_failure_is_cleared_too(self):
        after = self._run_success("乙")
        queue = after.get("failure_queue") or {}
        self.assertNotIn(SEC_B, queue, "sec:uid 键的失败记录没被清掉")
        self.assertNotIn("乙", queue)
        # 另一个好友的失败记录原样保留（它自己的键是哪一个无所谓）
        self.assertTrue(
            queue.get("甲") or queue.get(SEC_A),
            f"甲 的失败记录被误删了：{queue}",
        )
        self.assertFalse(streak_state.failure_entry(after, "乙"))

    def test_history_is_written_for_the_target(self):
        after = self._run_success("乙")
        entry = streak_state.history_entry(after, "乙")
        self.assertEqual("续火花(自动）", entry.get("message"))
        self.assertEqual("confirmed", entry.get("status"))


if __name__ == "__main__":
    unittest.main()
