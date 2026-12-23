#!/usr/bin/env python3
# -_- coding: utf-8 -_

"""测试 modules.zip_compress 模块"""

import logging
import os
import tempfile
from modules.native_zip import zipfile
from modules.archive_metadata import INDEX_NAME, META_NAME

from modules import zip_compress as compress
from modules.zip_decompress import decompress_archive

import pytest

from modules.zip_compress import format_size, compress_file, create_archive, read_file_fully


class TestFormatSize:
    """format_size 函数测试"""

    def test_bytes(self):
        assert format_size(500) == "500.00 B"

    def test_kb(self):
        assert format_size(2048) == "2.00 KB"

    def test_mb(self):
        assert format_size(3 * 1024 * 1024) == "3.00 MB"

    def test_gb(self):
        assert format_size(2 * 1024 * 1024 * 1024) == "2.00 GB"

    def test_zero(self):
        assert format_size(0).startswith("0.00")


class TestReadFileChunked:
    """read_file_fully 函数测试"""

    def test_small_file(self):
        """读取小于块大小的文件"""
        with tempfile.NamedTemporaryFile(mode="wb", delete=False, suffix=".txt") as f:
            f.write(b"Hello World!")
            tmp_path = f.name

        try:
            result = read_file_fully(tmp_path, 8192)
            assert result == b"Hello World!"
        finally:
            os.unlink(tmp_path)

    def test_chunked_read(self):
        """分块读取大于块大小的文件"""
        data = b"A" * 5000
        with tempfile.NamedTemporaryFile(mode="wb", delete=False, suffix=".txt") as f:
            f.write(data)
            tmp_path = f.name

        try:
            result = read_file_fully(tmp_path, 1024)
            assert result == data
            assert len(result) == 5000
        finally:
            os.unlink(tmp_path)


class TestCompressFile:
    """compress_file 函数测试"""

    def test_compress_bzip2(self):
        """测试 bzip2 压缩"""
        data = b"Hello World! " * 100
        with tempfile.NamedTemporaryFile(mode="wb", delete=False, suffix=".txt") as f:
            f.write(data)
            tmp_path = f.name

        try:
            name, compressed, orig_size, _ = compress_file(tmp_path, "bzip2", 9, 8192)
            assert name.endswith(".txt")
            assert orig_size == len(data)
            assert len(compressed) < len(data)  # 压缩后应更小
            # 验证可以正确解压
            import bz2
            decompressed = bz2.decompress(compressed)
            assert decompressed == data
        finally:
            os.unlink(tmp_path)

    def test_compress_lzma(self):
        """测试 lzma 压缩"""
        data = b"Hello World! " * 100
        with tempfile.NamedTemporaryFile(mode="wb", delete=False, suffix=".txt") as f:
            f.write(data)
            tmp_path = f.name

        try:
            name, compressed, orig_size, _ = compress_file(tmp_path, "lzma", 9, 8192)
            assert name.endswith(".txt")
            assert orig_size == len(data)
            # 验证可以正确解压
            decompressed = zipfile.LZMADecompressor().decompress(compressed)
            assert decompressed == data
        finally:
            os.unlink(tmp_path)

    @pytest.mark.parametrize("level", [10, 15, 19])
    def test_compress_lzma_extreme(self, level):
        """测试 lzma PRESET_EXTREME (10-19) 压缩并验证可解压"""
        data = b"PRESET_EXTREME test data\n" * 200
        with tempfile.NamedTemporaryFile(mode="wb", delete=False, suffix=".txt") as f:
            f.write(data)
            tmp_path = f.name

        try:
            name, compressed, orig_size, _ = compress_file(tmp_path, "lzma", level, 8192)
            assert name.endswith(".txt")
            assert orig_size == len(data)
            assert len(compressed) < len(data)
            # 验证可以正确解压
            decompressed = zipfile.LZMADecompressor().decompress(compressed)
            assert decompressed == data
        finally:
            os.unlink(tmp_path)

    def test_compress_zstd(self):
        """测试 zstd 压缩"""
        data = b"Hello World! " * 100
        with tempfile.NamedTemporaryFile(mode="wb", delete=False, suffix=".txt") as f:
            f.write(data)
            tmp_path = f.name

        try:
            name, compressed, orig_size, _ = compress_file(tmp_path, "zstd", 9, 8192)
            assert name.endswith(".txt")
            assert orig_size == len(data)
            assert len(compressed) < len(data)
            # 验证可以正确解压
            import zstandard as zstd
            decompressed = zstd.decompress(compressed)
            assert decompressed == data
        finally:
            os.unlink(tmp_path)

    def test_compress_invalid_algorithm(self):
        """测试不支持的压缩算法抛出异常"""
        data = b"test"
        with tempfile.NamedTemporaryFile(mode="wb", delete=False, suffix=".txt") as f:
            f.write(data)
            tmp_path = f.name

        try:
            with pytest.raises(ValueError, match="不支持的压缩算法"):
                compress_file(tmp_path, "gzip", 1, 8192)
        finally:
            os.unlink(tmp_path)

    def test_compress_returns_filename(self):
        """验证返回的文件名是 basename"""
        data = b"test"
        with tempfile.NamedTemporaryFile(mode="wb", delete=False, suffix=".txt") as f:
            f.write(data)
            tmp_path = f.name

        try:
            name, compressed, orig_size, _ = compress_file(tmp_path, "bzip2", 9, 8192)
            assert name == os.path.basename(tmp_path)
        finally:
            os.unlink(tmp_path)


class TestCreateArchive:
    """create_archive 端到端测试"""

    def test_scroll_mode_creates_archive(self):
        """测试滚动模式创建归档并删除源文件"""
        logger = logging.getLogger("test")
        logger.setLevel(logging.WARNING)

        with tempfile.TemporaryDirectory() as tmpdir:
            # 创建测试文件
            src_dir = os.path.join(tmpdir, "src")
            archive_dir = os.path.join(tmpdir, "archive")
            os.makedirs(src_dir)

            file1 = os.path.join(src_dir, "2025-01-01.log")
            file2 = os.path.join(src_dir, "2025-01-02.log")
            with open(file1, "w", encoding="utf-8") as f:
                f.write("log content 1\n" * 50)
            with open(file2, "w", encoding="utf-8") as f:
                f.write("log content 2\n" * 50)

            files = [file1, file2]
            create_archive(files, archive_dir, "测试归档.zip", "bzip2", 9, "scroll", 1, 8192, logger)

            # 验证归档文件存在
            assert INDEX_NAME in os.listdir(archive_dir)
            archives = [n for n in os.listdir(archive_dir) if n.endswith(".zip")]
            assert len(archives) == 1
            assert archives[0].startswith("20")  # 日期前缀
            assert archives[0].endswith(".zip")

            # 验证源文件已被删除
            assert not os.path.exists(file1)
            assert not os.path.exists(file2)

    def test_empty_files_no_archive(self):
        """空文件列表不创建归档"""
        logger = logging.getLogger("test")
        logger.setLevel(logging.WARNING)

        with tempfile.TemporaryDirectory() as tmpdir:
            archive_dir = os.path.join(tmpdir, "archive")
            create_archive([], archive_dir, "empty.zip", "bzip2", 9, "scroll", 1, 8192, logger)
            assert not os.path.exists(os.path.join(archive_dir, "empty.zip"))


def archive_batch(files, archive, algo="zstd", workers=1):
    """执行实际的增量归档。"""
    compress.create_archive_generic([str(f) for f in files], str(archive), algo, 1,
                                    workers, 8192, True, logging.getLogger("test"))


def test_incremental_preserves_versions_and_deduplicates(tmp_path):
    """同名同长度不同内容时保存两份，重复归档相同内容无需新增条目。"""
    archive = tmp_path / "logs.zip"
    log = tmp_path / "a.log"
    log.write_bytes(b"old")
    archive_batch([log], archive)
    before = archive.read_bytes()
    log.write_bytes(b"old")
    archive_batch([log], archive)
    assert not log.exists() and archive.read_bytes() == before
    log.write_bytes(b"new")
    other = tmp_path / "a_1.log"
    other.write_bytes(b"other")
    archive_batch([log, other], archive, "bzip2")
    assert not log.exists() and not other.exists()
    decompress_archive(archive, tmp_path, logging.getLogger("test"))
    assert log.read_bytes() == b"old"
    assert other.read_bytes() == b"other"
    assert (tmp_path / "a_2.log").read_bytes() == b"new"


def test_archive_rejects_its_own_input(tmp_path):
    """增量归档绝不能成为自己的源文件。"""
    archive = tmp_path / "inc.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("before", b"before")
    saved = archive.read_bytes()
    with pytest.raises(ValueError):
        archive_batch([archive], archive)
    assert archive.read_bytes() == saved


def test_changed_after_compression(tmp_path, monkeypatch):
    """压缩后仍在写入的源文件不能删除。"""
    path = tmp_path / "live.log"
    path.write_bytes(b"old")
    real_compress = compress.compress_file

    def append_later(*args):
        """模拟日志程序在归档期间写入。"""
        result = real_compress(*args)
        with path.open("ab") as stream:
            stream.write(b"new")
        return result

    monkeypatch.setattr(compress, "compress_file", append_later)
    with pytest.raises(ValueError):
        archive_batch([path], tmp_path / "test.zip")
    assert path.read_bytes() == b"oldnew"


def test_queued_log_growth_stays_within_input_budget(tmp_path, monkeypatch):
    """排队后增长的日志不能绕过并发读取预算，也不能被清理。"""
    import tracemalloc

    source, archive = tmp_path / "live.log", tmp_path / "batch.zip"
    source.write_bytes(b"old")
    compress_file_now = compress.compress_file
    monkeypatch.setattr(compress, "LARGE_FILE_THRESHOLD", 1024)

    def grow_before_read(*args):
        """模拟文件已按小文件分配给线程后被追加。"""
        with source.open("ab") as stream:
            stream.truncate(16 * 1024 * 1024)
        return compress_file_now(*args)

    monkeypatch.setattr(compress, "compress_file", grow_before_read)
    tracemalloc.start()
    try:
        with pytest.raises(ValueError):
            archive_batch([source], archive)
        assert tracemalloc.get_traced_memory()[1] < 4 * 1024 * 1024
    finally:
        tracemalloc.stop()
    assert source.stat().st_size == 16 * 1024 * 1024 and not archive.exists()


def test_corrupt_duplicate_tail(tmp_path):
    """完整比对重复条目，发现超过首块的损坏时保留源文件。"""
    archive = tmp_path / "a.zip"
    source = tmp_path / "old.log"
    data = os.urandom(300000)
    source.write_bytes(data)
    archive_batch([source], archive)
    source.write_bytes(data)
    with zipfile.ZipFile(archive) as z:
        last = z.start_dir - 1
    content = bytearray(archive.read_bytes())
    content[last] ^= 1
    archive.write_bytes(content)
    with pytest.raises(zipfile.BadZipFile):
        archive_batch([source], archive)
    assert source.read_bytes() == data and archive.read_bytes() == content


@pytest.mark.parametrize("large", [False, True])
def test_failed_write_preserves_old_archive(tmp_path, monkeypatch, large):
    """写入一部分后失败，必须留下上一版归档和本次所有源文件。"""
    archive = tmp_path / "test.zip"
    first = tmp_path / "first.log"
    first.write_bytes(b"first")
    archive_batch([first], archive)
    old = archive.read_bytes()
    paths = [tmp_path / name for name in ("a.log", "b.log")]
    for path in paths:
        path.write_bytes(b"more data")
    if large:
        monkeypatch.setattr(compress, "LARGE_FILE_THRESHOLD", 1)
    real_write = compress.write_member

    def fail_second(z, name, *args, **kwargs):
        """模拟第二个条目发生写入故障。"""
        if name == "b.log":
            raise OSError("disk full")
        return real_write(z, name, *args, **kwargs)

    monkeypatch.setattr(compress, "write_member", fail_second)
    with pytest.raises(OSError):
        archive_batch(paths, archive)
    assert archive.read_bytes() == old
    assert set(tmp_path.iterdir()) == {archive, *paths}


@pytest.mark.parametrize("algo", ["bzip2", "lzma", "zstd"])
def test_stream_directly_to_zip64(tmp_path, monkeypatch, algo):
    """走流式路径写入未知长度的 ZIP64 条目，解压结果逐字节相同。"""
    monkeypatch.setattr(compress, "LARGE_FILE_THRESHOLD", 100)
    data = os.urandom(50000)
    path = tmp_path / "large.log"
    path.write_bytes(data)
    archive = tmp_path / "large.zip"
    archive_batch([path], archive, algo)
    with zipfile.ZipFile(archive) as z:
        assert z.getinfo(path.name).extract_version >= 45
    decompress_archive(archive, tmp_path, logging.getLogger("test"))
    assert path.read_bytes() == data


def test_single_worker_does_not_hold_whole_batch(tmp_path):
    """单线程处理不可压缩数据时，峰值必须低于整批数据大小。"""
    import tracemalloc

    paths = [tmp_path / f"{i}.log" for i in range(12)]
    for path in paths:
        path.write_bytes(os.urandom(512 * 1024))
    tracemalloc.start()
    try:
        archive_batch(paths, tmp_path / "batch.zip")
        assert tracemalloc.get_traced_memory()[1] < 6 * 1024 * 1024
    finally:
        tracemalloc.stop()


def test_parallel_input_budget(tmp_path, monkeypatch):
    """并发读取的输入总量受限，大于单线程份额的文件走流式写入。"""
    monkeypatch.setattr(compress, "LARGE_FILE_THRESHOLD", 1024)
    paths = [tmp_path / f"test_{i}.log" for i in range(2)]
    for path in paths:
        path.write_bytes(b"x" * 600)
    archive = tmp_path / "batch.zip"
    archive_batch(paths, archive, workers=2)
    with zipfile.ZipFile(archive) as z:
        assert z.namelist()[0] == META_NAME
        assert all(info.extract_version >= 45 for info in z.infolist()[1:])


@pytest.mark.parametrize("large", [False, True])
def test_incremental_retry_reuses_only_its_own_numbered_entry(tmp_path, monkeypatch, large):
    """同名冲突重试时复用自动编号，保留用户自有的同内容编号文件。"""
    if large:
        monkeypatch.setattr(compress, "LARGE_FILE_THRESHOLD", 1)
    archive = tmp_path / "data.zip"
    log = tmp_path / "日志.log"
    user_file = tmp_path / "日志_1.log"
    log.write_bytes(b"old")
    user_file.write_bytes(b"new")
    archive_batch([log, user_file], archive)
    log.write_bytes(b"new")
    archive_batch([log], archive)
    with zipfile.ZipFile(archive) as z:
        assert set(z.namelist()) == {META_NAME, "日志.log", "日志_1.log", "日志_2.log"}
    saved = archive.read_bytes()
    log.write_bytes(b"new")
    archive_batch([log], archive)
    assert archive.read_bytes() == saved
    log.write_bytes(b"new")
    extra = tmp_path / "other.txt"
    extra.write_bytes(b"additional")
    archive_batch([log, extra], archive)
    with zipfile.ZipFile(archive) as z:
        assert len(z.infolist()) == 5 and z.namelist().count(META_NAME) == 1
    assert not log.exists() and not extra.exists()
