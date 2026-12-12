"""「全部重发」要把群聊保活也串上，而「补发异常」不该带它。

群保活是独立脚本，自己判断窗口和到期；按钮只是省掉等下一轮调度。
"""

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from webui import ops


class GroupPingCommandTests(unittest.TestCase):
    def test_disabled_group_ping_adds_nothing(self):
        with (
            patch.object(ops, "running_in_container", return_value=False),
            patch.object(ops, "get_config", return_value={"groupPing": {"enabled": False}}),
        ):
            self.assertIsNone(ops._group_ping_command())

    def test_enabled_group_ping_points_at_the_script(self):
        with (
            patch.object(ops, "running_in_container", return_value=False),
            patch.object(ops, "get_config", return_value={"groupPing": {"enabled": True}}),
        ):
            command = ops._group_ping_command()
        self.assertIsNotNone(command)
        self.assertTrue(command[-1].endswith("bin/group_ping.py"))
        self.assertTrue(Path(command[-1]).exists())

    def test_inside_a_container_it_is_skipped(self):
        with (
            patch.object(ops, "running_in_container", return_value=True),
            patch.object(ops, "get_config", return_value={"groupPing": {"enabled": True}}),
        ):
            self.assertIsNone(ops._group_ping_command())


class RunTaskChainingTests(unittest.TestCase):
    def _run(self, **kwargs):
        captured = {}

        def fake_start(args, log_path, cwd=None, env=None):
            captured["args"] = args
            captured["cwd"] = cwd
            captured["env"] = env
            return 4321

        with (
            patch.object(ops, "task_run_lock_status", return_value={"running": False}),
            patch.object(ops, "log_file_path", return_value=Path("/tmp/sparkflow-test.log")),
            patch.object(ops, "build_task_run_spec", return_value=(["/venv/bin/python", "main.py", "--doTask"], "/app")),
            patch.object(ops, "running_in_container", return_value=False),
            patch.object(ops, "get_config", return_value={"groupPing": {"enabled": True}}),
            patch.object(ops, "run_background_command", side_effect=fake_start),
        ):
            pid = ops.run_task_now(**kwargs)
        return pid, captured

    def test_full_resend_runs_group_ping_afterwards(self):
        pid, captured = self._run(force_all=True, include_group_ping=True)
        self.assertEqual(4321, pid)
        self.assertEqual("/bin/sh", captured["args"][0])
        script = captured["args"][2]
        self.assertIn("--doTask", script)
        self.assertIn("group_ping.py", script)
        # 好友任务失败时也要跑群保活，所以用 ; 而不是 &&
        self.assertIn("; ", script)
        self.assertNotIn("&&", script)

    def test_failed_retry_does_not_chain_group_ping(self):
        pid, captured = self._run(failed_only=True)
        self.assertEqual(4321, pid)
        self.assertEqual(["/venv/bin/python", "main.py", "--doTask"], captured["args"])


if __name__ == "__main__":
    unittest.main()
