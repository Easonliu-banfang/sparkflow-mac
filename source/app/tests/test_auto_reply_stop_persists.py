"""「停止监听」必须是持久的用户意图，不能被调度器每 5 分钟复活。

覆盖：
1. 用户在 Web 端「停止监听」后写入 state/auto-reply-daemon.stop 标记。
2. scheduler.maybe_auto_reply 在标记存在时（即便 enabled=True）不拉起 daemon。
3. scheduler.maybe_auto_reply 在标记不存在时正常拉起。
4. daemon 退出时不再删除该标记（避免退出即清除、5 分钟后被复活）。
"""
import os
import sys
import json
import shutil
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "bin"))

import scheduler  # noqa: E402


def _state_path(base):
    return base / "state" / "auto-reply-daemon.json"


class MaybeAutoReplyStopFlagTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(__file__).resolve().parent / "tmp_scheduler_stop"
        if self.base.exists():
            shutil.rmtree(self.base)
        self.base.mkdir(parents=True)
        (self.base / "state").mkdir()
        (self.base / "logs").mkdir()
        (self.base / "bin").mkdir()
        # maybe_auto_reply 会先确认监听脚本存在，给个占位文件
        (self.base / "bin" / "auto_reply_daemon.py").write_text("# placeholder\n", encoding="utf-8")
        self.stop_flag = self.base / "state" / "auto-reply-daemon.stop"
        self.config = {"autoReply": {"enabled": True}}
        self._patcher = mock.patch.object(scheduler, "BASE", self.base)
        self._patcher.start()

    def tearDown(self):
        self._patcher.stop()
        if self.base.exists():
            shutil.rmtree(self.base)

    def _patch_load(self, state_content=None):
        state_content = state_content if state_content is not None else {}
        def fake_load(path, default):
            p = Path(path)
            if p.name == "config.json":
                return self.config
            if p.name == "auto-reply-daemon.json":
                return state_content
            return default
        return mock.patch.object(scheduler, "load_json", side_effect=fake_load)

    def test_does_not_revive_when_stop_flag_present(self):
        self.stop_flag.write_text("stop", encoding="utf-8")
        with self._patch_load(), \
                mock.patch.object(scheduler.subprocess, "Popen") as popen, \
                mock.patch.object(scheduler, "log"):
            scheduler.maybe_auto_reply(None)
        popen.assert_not_called()

    def test_starts_when_stop_flag_absent_and_not_running(self):
        self.assertFalse(self.stop_flag.exists())
        with self._patch_load(state_content={}), \
                mock.patch.object(scheduler.subprocess, "Popen") as popen, \
                mock.patch.object(scheduler, "log"):
            scheduler.maybe_auto_reply(None)
        popen.assert_called_once()

    def test_does_not_start_when_disabled(self):
        self.config = {"autoReply": {"enabled": False}}
        self.assertFalse(self.stop_flag.exists())
        with self._patch_load(), \
                mock.patch.object(scheduler.subprocess, "Popen") as popen, \
                mock.patch.object(scheduler, "log"):
            scheduler.maybe_auto_reply(None)
        popen.assert_not_called()


class StopFlagPersistenceTests(unittest.TestCase):
    """守护进程退出时不应删除 stop 标记。"""

    def test_stop_auto_reply_daemon_writes_durable_flag(self):
        # 直接验证 web 层 stop 入口会留下持久标记（用临时 state 目录隔离）。
        import importlib  # noqa: F401
        from webui import app as app_module  # noqa: F401  (确保模块可导入)
        base = Path(__file__).resolve().parent / "tmp_stop_flag"
        if base.exists():
            shutil.rmtree(base)
        base.mkdir(parents=True)
        (base / "state").mkdir()
        state = base / "state" / "auto-reply-daemon.json"
        state.write_text(json.dumps({"pid": 0, "status": "stopped", "updatedAt": "2026-01-01T00:00:00+00:00"}), encoding="utf-8")
        stop = base / "state" / "auto-reply-daemon.stop"

        real_paths = app_module.auto_reply_daemon_paths
        try:
            app_module.auto_reply_daemon_paths = lambda: {
                "state": state,
                "stop": stop,
                "request": base / "state" / "auto-reply.request.json",
                "err": base / "logs" / "auto-reply.err.log",
            }
            ok, message = app_module.stop_auto_reply_daemon()
            self.assertTrue(ok)
            self.assertTrue(stop.exists(), "stop 标记必须被写出，才能阻止调度器复活")
        finally:
            app_module.auto_reply_daemon_paths = real_paths
            if base.exists():
                shutil.rmtree(base)

    def test_daemon_finally_does_not_remove_stop_flag(self):
        # 直接检查源码：daemon 的 finally 块不再 unlink STOP_FLAG。
        src = (Path(__file__).resolve().parents[2] / "bin" / "auto_reply_daemon.py").read_text(encoding="utf-8")
        finally_idx = src.index("    finally:")
        snippet = src[finally_idx:finally_idx + 400]
        self.assertNotIn("STOP_FLAG.unlink()", snippet, "daemon 退出时不应删除 stop 标记")
        # 启动处也不应清标记
        self.assertNotIn('if STOP_FLAG.exists():\n        STOP_FLAG.unlink()', src)

    def test_start_auto_reply_daemon_does_not_clear_stop_flag(self):
        # 关键回归：自动拉起入口绝不能删 stop 标记，否则又会被复活。
        from webui import app as app_module
        base = Path(__file__).resolve().parent / "tmp_start_no_flag"
        if base.exists():
            shutil.rmtree(base)
        base.mkdir(parents=True)
        (base / "state").mkdir()
        (base / "logs").mkdir()
        state = base / "state" / "auto-reply-daemon.json"
        state.write_text(json.dumps({"pid": 0, "status": "stopped", "updatedAt": "2026-01-01T00:00:00+00:00"}), encoding="utf-8")
        stop = base / "state" / "auto-reply-daemon.stop"
        stop.write_text("stop", encoding="utf-8")
        real_paths = app_module.auto_reply_daemon_paths
        real_sleep = app_module.time.sleep
        try:
            app_module.auto_reply_daemon_paths = lambda: {
                "state": state, "stop": stop,
                "request": base / "state" / "auto-reply.request.json",
                "err": base / "logs" / "auto-reply.err.log",
            }
            app_module.time.sleep = lambda *a, **k: None  # 跳过启动等待
            with mock.patch.object(app_module.subprocess, "Popen") as popen:
                popen.return_value = None
                app_module.start_auto_reply_daemon()
            self.assertTrue(stop.exists(), "start_auto_reply_daemon 不应删除 stop 标记")
        finally:
            app_module.auto_reply_daemon_paths = real_paths
            app_module.time.sleep = real_sleep
            if base.exists():
                shutil.rmtree(base)


if __name__ == "__main__":
    unittest.main()
