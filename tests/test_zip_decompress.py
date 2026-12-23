#!/usr/bin/env python3
# -_- coding: utf-8 -_

"""测试 modules.zip_decompress 模块"""

import bz2
import logging
import lzma

import pytest
import zstandard as zstd
import os
import tempfile
from modules.native_zip import zipfile

from modules.zip_decompress import decompress_archive
from modules.zip_compress import compress_file


def _create_test_zip(archive_path: str, files: dict) -> None:
    """创建测试用ZIP归档（模拟本工具的归档方式：先压缩再ZIP_STORED）

    Args:
        archive_path: ZIP文件路径
        files: {文件名: 原始字节数据} 字典
    """
    with zipfile.ZipFile(archive_path, "w", zipfile.ZIP_STORED) as zipf:
        for filename, data in files.items():
            compressed = bz2.compress(data, compresslevel=9)
            zinfo = zipfile.ZipInfo(filename)
            zinfo.file_size = len(data)
            zinfo.compress_size = len(compressed)
            zinfo.compress_type = zipfile.ZIP_STORED
            zipf.writestr(zinfo, compressed)


class TestDecompressArchive:
    """decompress_archive 函数测试"""

    def test_decompress_bzip2(self):
        """测试解压含bzip2压缩文件的ZIP"""
        logger = logging.getLogger("test")
        logger.setLevel(logging.WARNING)

        with tempfile.TemporaryDirectory() as tmpdir:
            archive_path = os.path.join(tmpdir, "test.zip")
            output_dir = os.path.join(tmpdir, "output")

            original_content = b"Hello World! Decompress test.\n" * 100
            _create_test_zip(archive_path, {"test_file.txt": original_content})

            decompress_archive(archive_path, output_dir, logger)

            output_file = os.path.join(output_dir, "test_file.txt")
            assert os.path.exists(output_file)
            with open(output_file, "rb") as f:
                result = f.read()
            assert result == original_content

    def test_decompress_multiple_files(self):
        """测试解压多文件ZIP"""
        logger = logging.getLogger("test")
        logger.setLevel(logging.WARNING)

        with tempfile.TemporaryDirectory() as tmpdir:
            archive_path = os.path.join(tmpdir, "test.zip")
            output_dir = os.path.join(tmpdir, "output")

            original_files = {
                "file1.txt": b"Content 1\n" * 50,
                "file2.txt": b"Content 2\n" * 50,
                "file3.txt": b"Content 3\n" * 50,
            }
            _create_test_zip(archive_path, original_files)

            decompress_archive(archive_path, output_dir, logger)

            for filename, expected in original_files.items():
                output_file = os.path.join(output_dir, filename)
                assert os.path.exists(output_file)
                with open(output_file, "rb") as f:
                    assert f.read() == expected

    def test_decompress_creates_output_dir(self):
        """解压时自动创建输出目录"""
        logger = logging.getLogger("test")
        logger.setLevel(logging.WARNING)

        with tempfile.TemporaryDirectory() as tmpdir:
            archive_path = os.path.join(tmpdir, "test.zip")
            output_dir = os.path.join(tmpdir, "nested", "output")

            _create_test_zip(archive_path, {"hello.txt": b"world"})

            assert not os.path.exists(output_dir)
            decompress_archive(archive_path, output_dir, logger)
            assert os.path.exists(output_dir)

    def test_decompress_lzma(self):
        """测试解压含lzma压缩文件的ZIP"""
        import lzma
        logger = logging.getLogger("test")
        logger.setLevel(logging.WARNING)

        with tempfile.TemporaryDirectory() as tmpdir:
            archive_path = os.path.join(tmpdir, "test.zip")
            output_dir = os.path.join(tmpdir, "output")

            original_content = b"LZMA compressed data\n" * 100
            compressed = lzma.compress(original_content)

            with zipfile.ZipFile(archive_path, "w", zipfile.ZIP_STORED) as zipf:
                zinfo = zipfile.ZipInfo("lzma_file.txt")
                zinfo.file_size = len(original_content)
                zinfo.compress_size = len(compressed)
                zinfo.compress_type = zipfile.ZIP_STORED
                zipf.writestr(zinfo, compressed)

            decompress_archive(archive_path, output_dir, logger)
            output_file = os.path.join(output_dir, "lzma_file.txt")
            with open(output_file, "rb") as f:
                assert f.read() == original_content

    def test_decompress_zstd(self):
        """测试解压含zstd压缩文件的ZIP"""
        import zstandard as zstd
        logger = logging.getLogger("test")
        logger.setLevel(logging.WARNING)

        with tempfile.TemporaryDirectory() as tmpdir:
            archive_path = os.path.join(tmpdir, "test.zip")
            output_dir = os.path.join(tmpdir, "output")

            original_content = b"ZSTD compressed data\n" * 100
            cctx = zstd.ZstdCompressor(level=9)
            compressed = cctx.compress(original_content)

            with zipfile.ZipFile(archive_path, "w", zipfile.ZIP_STORED) as zipf:
                zinfo = zipfile.ZipInfo("zstd_file.txt")
                zinfo.file_size = len(original_content)
                zinfo.compress_size = len(compressed)
                zinfo.compress_type = zipfile.ZIP_STORED
                zipf.writestr(zinfo, compressed)

            decompress_archive(archive_path, output_dir, logger)
            output_file = os.path.join(output_dir, "zstd_file.txt")
            with open(output_file, "rb") as f:
                assert f.read() == original_content


@pytest.mark.parametrize("method", [zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED])
def test_nested_legacy_logs(tmp_path, method):
    """逐条识别旧日志的多重压缩，保留普通前缀和原本就是压缩文件的附件。"""
    archive = tmp_path / "logs.zip"
    output = tmp_path / "output"
    data = b"daily log\n" * 100
    with zipfile.ZipFile(archive, "w", compression=method) as z:
        z.writestr("old.txt", bz2.compress(bz2.compress(data)))
        z.writestr("mixed.LOG", lzma.compress(zstd.compress(bz2.compress(data))))
        z.writestr("empty.log", zstd.compress(bz2.compress(b"")))
        z.writestr("prefix.log", bz2.compress(b"BZh9 hello world"))
        z.writestr("data.bz2", bz2.compress(bz2.compress(data)))
    decompress_archive(archive, output, logging.getLogger("test"))
    assert (output / "old.txt").read_bytes() == (output / "mixed.LOG").read_bytes() == data
    assert (output / "empty.log").read_bytes() == b""
    assert (output / "prefix.log").read_bytes() == b"BZh9 hello world"
    assert (output / "data.bz2").read_bytes() == bz2.compress(data)


def test_nested_split_header_and_bounded_output(tmp_path, monkeypatch):
    """内层头跨块时不能吞字节，最终输出仍按块限长。"""
    from modules import native_zip, zip_decompress

    monkeypatch.setattr(native_zip, "CHUNK_SIZE", 3)
    archive = tmp_path / "split.zip"
    data = b"same data\n" * 100
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("a.log", bz2.compress(lzma.compress(bz2.compress(data))))
    with zipfile.ZipFile(archive) as z:
        chunks = list(zip_decompress.iter_entry(z, z.getinfo("a.log"), allow_raw=False))
    assert max(map(len, chunks)) <= 3
    assert b"".join(chunks) == data


def test_too_many_layers_do_not_publish(tmp_path):
    """额外压缩超过层数上限时停止，不能留下半解压结果。"""
    data = b"log"
    for _ in range(9):
        data = bz2.compress(data)
    archive = tmp_path / "deep.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("a.log", data)
    with pytest.raises(ValueError, match="层数"):
        decompress_archive(archive, tmp_path, logging.getLogger("test"))
    assert list(tmp_path.iterdir()) == [archive]


@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize("compress", [bz2.compress, lzma.compress, zstd.compress])
@pytest.mark.parametrize("damage", ["truncated", "trailing"])
def test_incomplete_stream_keeps_existing_file(tmp_path, compress, damage, nested):
    """内部压缩流损坏时即使 ZIP 校验正常也不能覆盖旧文件。"""
    archive = tmp_path / "logs.zip"
    output = tmp_path / "output"
    output.mkdir()
    previous = output / "old.log"
    previous.write_bytes(b"original")
    data = compress(b"hello" * 100000)
    with zipfile.ZipFile(archive, "w") as z:
        damaged = data[:len(data) // 2] if damage == "truncated" else data + b"junk"
        z.writestr(previous.name, bz2.compress(damaged) if nested else damaged)

    with pytest.raises(ValueError):
        decompress_archive(archive, output, logging.getLogger("test"))
    assert previous.read_bytes() == b"original"
    assert list(output.iterdir()) == [previous]


@pytest.mark.parametrize("compress", [bz2.compress, lzma.compress, zstd.compress])
def test_output_is_bounded(tmp_path, compress):
    """高压缩比数据必须分块输出且字节完整。"""
    from modules import zip_decompress as decoder

    data = b"single line\n" * 200000
    archive = tmp_path / "bounded.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("a", compress(data))
    with zipfile.ZipFile(archive) as z:
        parts = list(decoder.iter_entry(z, z.getinfo("a")))
    assert max(map(len, parts)) <= decoder.CHUNK_SIZE
    assert b"".join(parts) == data


def test_failed_crc_keeps_previous_file(tmp_path):
    """遇到 ZIP 尾部 CRC 错误时，保留原有输出。"""
    archive = tmp_path / "bad.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("a", b"ab" * 200000)
        last = z.start_dir - 1
    with archive.open("r+b") as stream:
        stream.seek(last)
        stream.write(b"X")
    path = tmp_path / "a"
    path.write_bytes(b"old")
    with pytest.raises(zipfile.BadZipFile):
        decompress_archive(archive, tmp_path, logging.getLogger("test"))
    assert path.read_bytes() == b"old"


def test_zstd_high_ratio_peak(tmp_path):
    """高压缩比 Zstandard 帧不能先完整展开再切块。"""
    import tracemalloc
    from modules.zip_decompress import iter_entry

    archive = tmp_path / "zstd.zip"
    size = 16 * 1024 * 1024
    compressor = zstd.ZstdCompressor(write_content_size=False, write_checksum=True)
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("a", compressor.compress(b"x" * size))
    with zipfile.ZipFile(archive) as z:
        tracemalloc.start()
        try:
            assert sum(map(len, iter_entry(z, z.getinfo("a")))) == size
            assert tracemalloc.get_traced_memory()[1] < 2 * 1024 * 1024
        finally:
            tracemalloc.stop()


@pytest.mark.parametrize("suffix", [b"", zstd.compress(b"")])
def test_zstd_strict_frame_end(tmp_path, suffix):
    """即使数据已完整输出也拒绝校验和缺字节或尾随空帧。"""
    from modules.zip_decompress import iter_entry

    frame = zstd.ZstdCompressor(write_checksum=True).compress(b"abcd" * 65536)
    archive = tmp_path / "logs.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("a", frame + suffix if suffix else frame[:-1])
    with zipfile.ZipFile(archive) as z, pytest.raises(ValueError):
        list(iter_entry(z, z.getinfo("a")))
