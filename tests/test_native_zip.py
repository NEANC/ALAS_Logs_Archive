"""用独立的 ZIP 读取器验证单层压缩及历史兼容。"""
import bz2
import io
import lzma
import sys
import zipfile as stdlib

import pytest

from modules.zip_decompress import iter_entry


@pytest.mark.parametrize("method", [0, 8])
@pytest.mark.parametrize("pack", [bz2.compress, lzma.compress])
def test_legacy_layers(method, pack):
    """旧版 DEFLATE 与 STORED 中的嵌套载荷均需还原。"""
    f = io.BytesIO()
    data = b"old log\n" * 100
    with stdlib.ZipFile(f, "w", compression=method) as z:
        z.writestr("test.log", pack(data))
    with stdlib.ZipFile(f) as z:
        assert b"".join(iter_entry(z, z.getinfo("test.log"), allow_raw=False)) == data


@pytest.mark.parametrize("method", [12, 14])
def test_magic_in_native_log(method):
    """原生压缩的明文即便恰好能再次解压，也必须原样还原。"""
    data = bz2.compress(b"log")
    f = io.BytesIO()
    with stdlib.ZipFile(f, "w", compression=method) as z:
        z.writestr("a", data)
    with stdlib.ZipFile(f) as z:
        assert b"".join(iter_entry(z, z.getinfo("a"))) == data


@pytest.mark.parametrize("algo,level,method", [("bzip2", 1, 12), ("lzma", 10, 14), ("zstd", 5, 93)])
@pytest.mark.parametrize("data", [b"", b"x" * 1048577], ids=["empty", "high-ratio"])
def test_raw_write_and_direct_extract(algo, level, method, data):
    """输出可用原生解压器直接读取，复用后 CRC、压缩数据、大小保持一致。"""
    from modules.native_zip import zipfile, write_member, raw_chunks
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as z:
        write_member(z, "日志.log", algo, level, [data], b"ALAS:a.log")
    reader = stdlib if method != 93 or sys.version_info >= (3, 14) else zipfile
    with reader.ZipFile(stream) as z:
        assert z.read("日志.log") == data
        assert z.getinfo("日志.log").compress_type == method
    with zipfile.ZipFile(stream) as src:
        entry = src.infolist()[0]
        assert entry.comment == b"ALAS:a.log"
        assert b"".join(iter_entry(src, entry)) == data
        assert all(len(block) <= 131072 for block in iter_entry(src, entry))
        copied = io.BytesIO()
        with zipfile.ZipFile(copied, "w") as dest:
            write_member(dest, "copied.log", algo, level, raw_chunks(src, entry),
                         encoded=(entry.file_size, entry.CRC))
        with zipfile.ZipFile(copied) as dest:
            assert dest.read("copied.log") == data
            assert b"".join(raw_chunks(src, entry)) == b"".join(raw_chunks(dest, dest.infolist()[0]))


def test_appending_native_member_rebuilds_directory():
    """读过旧条目后再追加也必须保留新旧两条中央目录记录。"""
    from modules.native_zip import zipfile, write_member
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("first", b"a")
    with zipfile.ZipFile(buf, "a") as z:
        assert z.read("first") == b"a"
        write_member(z, "second", "bzip2", 1, [b"b"])
    with stdlib.ZipFile(buf) as z:
        assert [z.read(n) for n in z.namelist()] == [b"a", b"b"]


def test_corrupt_internal_marker_with_runtime_backend():
    """实际 ZIP 后端遇到损坏的首条目时不能认可该标记。"""
    from modules.native_zip import zipfile
    from modules.archive_metadata import META_NAME, encode_metadata, read_metadata
    f = io.BytesIO()
    with zipfile.ZipFile(f, "w") as z:
        z.writestr(META_NAME, encode_metadata({"value": "sample"}))
    f = io.BytesIO(f.getvalue().replace(b"sample", b"broken"))
    with zipfile.ZipFile(f) as z:
        assert read_metadata(z) is None
