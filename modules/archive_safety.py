"""归档目录互斥和源文件清理。"""

import hashlib
import os
from contextlib import ExitStack, contextmanager
from pathlib import Path

if os.name == "nt":
    import _winapi
    import ctypes
    import msvcrt
    from functools import partial

    def _open_shared_read(path, flags, *, delete=False):
        """只允许其他进程共享读取，仅为待清理的源文件申请删除权限。"""
        access = _winapi.GENERIC_READ | (0x10000 if delete else 0)
        share_read = 1
        handle = _winapi.CreateFile(
            path, access, share_read,
            0, _winapi.OPEN_EXISTING, 0x00200000, 0,  # 打开重解析点本身
        )
        try:
            return msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
        except OSError:
            _winapi.CloseHandle(handle)
            raise

    _open_source = partial(_open_shared_read, delete=True)

    def _mark_deleted(fd):
        """通过 FileDispositionInfo 将已校验的文件标记为关闭时删除。"""
        handle = ctypes.c_void_p(msvcrt.get_osfhandle(fd))
        delete = ctypes.c_ubyte(1)
        if not ctypes.windll.kernel32.SetFileInformationByHandle(
            handle, 4, ctypes.byref(delete), ctypes.sizeof(delete)
        ):
            raise ctypes.WinError()
else:
    import fcntl

    def _open_source(path, flags):
        """拒绝跟随链接或等待管道写入。"""
        return os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK)


def snapshot(path) -> tuple:
    """记录路径或文件描述符对应的文件身份、大小和时间。"""
    stat = os.stat(path)
    # Windows 上从 Python 3.12 起路径和描述符的 ctime 语义不同，统一取创建时间。
    if os.name == "nt" and hasattr(stat, "st_birthtime_ns"):
        created_or_changed = stat.st_birthtime_ns
    else:
        created_or_changed = stat.st_ctime_ns
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, created_or_changed


def safe_remove(path, before: tuple, sha256: str | None = None, *, published=None) -> None:
    """锁定源文件，核对摘要后再确认已发布主包仍在原位。"""
    with ExitStack() as guard, open(path, "rb", opener=_open_source) as source:
        fd = source.fileno()
        if os.name != "nt":
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if snapshot(fd) != before:
            raise ValueError(f"归档期间源文件已变化，保留原始文件: {path}")
        if sha256 is not None and hashlib.file_digest(source, "sha256").hexdigest() != sha256.lower():
            raise ValueError(f"源文件摘要不符: {path}")
        if published is not None:
            main, state = published
            current = main
            if os.name == "nt":
                # 主包句柄最后关闭，覆盖源文件标记删除及关闭的整个过程。
                current = guard.enter_context(open(main, "rb", opener=_open_shared_read)).fileno()
            if snapshot(current) != state:
                raise OSError(f"正式主包已被替换，停止清理: {main}")
        if os.name == "nt":
            _mark_deleted(fd)
        else:
            # POSIX 文件锁仅约束协作写入者，删除前再核对路径。
            if snapshot(path) != before:
                raise ValueError(f"清理期间源文件已变化: {path}")
            os.unlink(path)


@contextmanager
def directory_lock(folder):
    """非阻塞独占归档目录，退出时由系统释放锁。"""
    if os.name == "nt":
        fd = os.open(Path(folder) / ".archive.lock", os.O_CREAT | os.O_EXCL | os.O_TEMPORARY)
    else:
        fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    try:
        if os.name != "nt":
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)
