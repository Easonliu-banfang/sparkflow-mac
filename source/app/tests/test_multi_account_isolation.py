"""多账号隔离：昵称在抖音上不唯一，不能拿它当主键。

抖音昵称允许重复（「小号」「日常」这种尤其常见）。账号记录真正的唯一标识
是 ``unique_id``。如果匹配时先比昵称，两个同名账号就会串：

    A(uid=1001, 昵称=日常)  ← 写记录时永远命中它
    B(uid=1002, 昵称=日常)  ← 自己的发送结果写不进来

表现出来就是：B 明明发出去了，界面还是「待发送」，下一轮又发一遍；
或者 A 平白多出一条自己没发过的成功记录。
"""
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from core import streak_state, tasks

NOW = datetime(2026, 12, 5, 21, 0, tzinfo=timezone.utc)


def twin_accounts():
    return [
        {
            "unique_id": "1001",
            "username": "日常",
            "targets": ["甲"],
            "target_states": {},
            "message_history": {},
            "failure_queue": {},
        },
        {
            "unique_id": "1002",
            "username": "日常",
            "targets": ["乙"],
            "target_states": {},
            "message_history": {},
            "failure_queue": {},
        },
    ]


class MatchingTests(unittest.TestCase):
    def test_same_nickname_does_not_steal_the_other_account(self):
        accounts = twin_accounts()
        second = dict(accounts[1])
        matched = tasks._find_matching_account(accounts, second)
        self.assertIsNotNone(matched)
        self.assertEqual("1002", matched["unique_id"])

    def test_streak_state_matching_agrees(self):
        accounts = twin_accounts()
        matched = streak_state.find_matching_account(accounts, dict(accounts[1]))
        self.assertIsNotNone(matched)
        self.assertEqual("1002", matched["unique_id"])

    def test_nickname_still_works_when_it_is_unique(self):
        # 老记录可能没有 unique_id，这时按昵称找是安全的（只有一个人叫这个名字）
        accounts = [{"unique_id": "", "username": "独苗"}]
        self.assertEqual(
            "独苗",
            tasks._find_matching_account(accounts, {"unique_id": "999", "username": "独苗"})[
                "username"
            ],
        )

    def test_ambiguous_nickname_without_uid_is_refused(self):
        # 同名两个人、又没有 uid 可用 → 宁可不写，也不能猜一个写进去
        accounts = [{"unique_id": "", "username": "日常"}, {"unique_id": "", "username": "日常"}]
        self.assertIsNone(tasks._find_matching_account(accounts, {"username": "日常"}))
        self.assertIsNone(streak_state.find_matching_account(accounts, {"username": "日常"}))


class WriteIsolationTests(unittest.TestCase):
    """B 账号的发送结果必须落在 B 身上。"""

    def test_success_is_persisted_on_the_right_twin(self):
        accounts = twin_accounts()
        second = dict(accounts[1])
        second["targets"] = ["乙"]

        def fake_update(mutate, force_reload=False):
            mutate(accounts)
            return accounts[1]

        with patch.object(tasks, "update_user_data", side_effect=fake_update):
            tasks._persist_browser_send_success(
                dict(second),
                "乙",
                "续火花(自动）",
                NOW.isoformat(timespec="seconds"),
                detail="last own message matches sent text",
                dom_bubble_seen=True,
            )

        first, target_second = accounts[0], accounts[1]
        # B 的记录写上了
        self.assertTrue(
            streak_state.history_entry(target_second, "乙").get("sentAt"),
            "B 账号的发送记录没写进去",
        )
        # A 完全没被碰
        self.assertFalse(
            streak_state.history_entry(first, "乙").get("sentAt"),
            "B 的发送记录串到了同名的 A 账号上",
        )
        self.assertFalse(first.get("failure_queue"))


if __name__ == "__main__":
    unittest.main()
