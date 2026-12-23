import hashlib
import os

import pytest

from modules import archive_safety
from modules.archive_safety import directory_lock, safe_remove, snapshot


def test_verified_cleanup(tmp_path):
    """匹配快照及可选摘要时允许删除。"""
    path = tmp_path / "日志"
    for digest in (None, hashlib.sha256(b"data").hexdigest()):
        path.write_bytes(b"data")
        os.utime(path, (1000000000, 1000000000))
        safe_remove(str(path), snapshot(path), digest)
        assert not path.exists()


def test_replaced_source(tmp_path):
    """保留同名同大小的替换文件。"""
    path = tmp_path / "log"
    path.write_bytes(b"old")
    before = snapshot(path)
    path.rename(tmp_path / "backup")
    path.write_bytes(b"new")
    with pytest.raises(ValueError):
        safe_remove(path, before)
    assert path.read_bytes() == b"new"


def test_digest_mismatch(tmp_path):
    """摘要不匹配时保留源文件。"""
    path = tmp_path / "log"
    path.write_bytes(b"new")
    with pytest.raises(ValueError):
        safe_remove(path, snapshot(path), hashlib.sha256(b"old").hexdigest())
    assert path.read_bytes() == b"new"


def test_busy_source(tmp_path):
    """写入者持有文件时拒绝清理。"""
    path = tmp_path / "log"
    with path.open("wb") as writer:
        if os.name != "nt":
            import fcntl
            fcntl.flock(writer, fcntl.LOCK_EX)
        with pytest.raises(OSError):
            safe_remove(path, snapshot(path))
        writer.write(b"later")
    assert path.read_bytes() == b"later"


@pytest.mark.skipif(os.name != "nt", reason="Windows 共享访问模式")
def test_hold_published_archive_until_deletion(tmp_path, monkeypatch):
    """最终核对后，标记源文件删除时仍应阻止主包被替换或写入。"""
    main = tmp_path / "main.zip"
    other = tmp_path / "other.zip"
    source = tmp_path / "source.log"
    main.write_bytes(b"published")
    other.write_bytes(b"replacement")
    source.write_bytes(b"log")
    mark = archive_safety._mark_deleted

    def try_replace(fd):
        """在最后一次文件身份检查之后尝试外部同步。"""
        with pytest.raises(PermissionError):
            other.replace(main)
        with pytest.raises(PermissionError):
            main.write_bytes(b"changed")
        mark(fd)

    monkeypatch.setattr(archive_safety, "_mark_deleted", try_replace)
    safe_remove(source, snapshot(source), published=(main, snapshot(main)))
    assert not source.exists() and main.read_bytes() == b"published"
    other.replace(main)
    assert main.read_bytes() == b"replacement"


def test_directory_lock(tmp_path):
    """空目录排他上锁并在退出后释放。"""
    folder = tmp_path / "日志"
    folder.mkdir()
    with directory_lock(str(folder)):
        with pytest.raises(OSError):
            with directory_lock(folder):
                pytest.fail("重复加锁成功")
    with directory_lock(folder):
        pass
    assert not list(folder.iterdir())
