"""统一日志轮转。

背景：以前只有 ``scheduler.log`` 会轮转，``auto-reply.log``、``group-ping.log``
这些由常驻进程一直追加的文件会无限长大（实测 4.7MB / 3.1MB），出问题时既难翻页
也占磁盘。

这里用「**先复制备份，再原地清空**」而不是 ``rename``：
常驻进程（守护进程、调度器）持有的是追加模式的句柄，rename 之后它们会继续写进
被改名的旧文件，新文件永远是空的；而 ``mode='a'`` 的写入走 ``O_APPEND``，
原地清空后会自动从新的文件末尾继续写，不会留下空洞。
"""

from __future__ import annotations

import shutil
from pathlib import Path

DEFAULT_MAX_BYTES = 2 * 1024 * 1024
DEFAULT_BACKUPS = 2


def rotate_log_file(
    path: Path,
    max_bytes: int = DEFAULT_MAX_BYTES,
    backups: int = DEFAULT_BACKUPS,
) -> bool:
    """超过阈值就把当前日志滚成 .1 / .2，并清空原文件。返回是否真的滚了。"""
    try:
        path = Path(path)
        if not path.is_file() or path.stat().st_size <= max_bytes:
            return False
        # 备份链后移：.1 -> .2，越界的那份直接丢掉
        for index in range(backups - 1, 0, -1):
            older = path.with_suffix(path.suffix + f".{index}")
            newer = path.with_suffix(path.suffix + f".{index + 1}")
            if older.exists():
                if newer.exists():
                    newer.unlink()
                older.rename(newer)
        first = path.with_suffix(path.suffix + ".1")
        if first.exists():
            first.unlink()
        shutil.copyfile(path, first)
        with path.open("w", encoding="utf-8"):
            pass
        return True
    except OSError:
        return False


def rotate_all(log_dir: Path, max_bytes: int = DEFAULT_MAX_BYTES, backups: int = DEFAULT_BACKUPS) -> list[str]:
    """把目录下所有 *.log 都过一遍，返回实际轮转了的文件名。"""
    rotated: list[str] = []
    try:
        # *.log 是运行日志；*-history.jsonl 这类逐条记录也会长，一起管
        targets = sorted(Path(log_dir).glob("*.log")) + sorted(Path(log_dir).glob("*.jsonl"))
        for item in targets:
            if rotate_log_file(item, max_bytes=max_bytes, backups=backups):
                rotated.append(item.name)
    except OSError:
        pass
    return rotated
