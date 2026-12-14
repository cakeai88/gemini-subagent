"""跨平台建议性文件锁封装（POSIX `fcntl.flock` + Windows `msvcrt.locking` 零依赖兼容）。"""

from __future__ import annotations

import os
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

try:
    import fcntl as _fcntl
except ImportError:
    _fcntl = None  # type: ignore[assignment]

try:
    import msvcrt as _msvcrt
except ImportError:
    _msvcrt = None  # type: ignore[assignment]


def lock_fd(fd: int, *, non_blocking: bool = False) -> bool:
    """对打开的文件描述符加排他锁；非阻塞竞争失败返回 False，阻塞模式始终返回 True。"""
    if _fcntl is not None:
        flags = _fcntl.LOCK_EX | (_fcntl.LOCK_NB if non_blocking else 0)
        try:
            _fcntl.flock(fd, flags)
            return True
        except BlockingIOError:
            return False
    if _msvcrt is not None:
        mode = _msvcrt.LK_NBLCK if non_blocking else _msvcrt.LK_LOCK
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            _msvcrt.locking(fd, mode, 1)
            return True
        except OSError:
            if non_blocking:
                return False
            return True
    return True


def unlock_fd(fd: int) -> None:
    """释放排他锁（静默忽略已关闭或未加锁描述符错误）。"""
    if _fcntl is not None:
        try:
            _fcntl.flock(fd, _fcntl.LOCK_UN)
        except OSError:
            pass
        return
    if _msvcrt is not None:
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            _msvcrt.locking(fd, _msvcrt.LK_UNLCK, 1)
        except OSError:
            pass


@contextmanager
def advisory_file_lock(lock_path: Path, *, mode: int = 0o600) -> Iterator[None]:
    """跨进程上下文文件锁，POSIX 与 Windows 均可安全调用。"""
    lock_path = Path(lock_path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, mode)
    try:
        try:
            os.chmod(lock_path, mode)
        except OSError:
            pass
        lock_fd(fd, non_blocking=False)
        yield
    finally:
        try:
            unlock_fd(fd)
        finally:
            os.close(fd)
