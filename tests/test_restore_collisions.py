"""解压冲突和来源记录测试。"""

import hashlib
import logging
import os
import zipfile

import pytest

from modules import archive_metadata as metadata
from modules import zip_decompress as decoder
from modules.archive_safety import snapshot

LOGGER = logging.getLogger(__name__)


def test_numbered_restore(tmp_path):
    """跳过已有同内容编号和包内真实名称，只复用本工具生成的编号。"""
    archive = tmp_path / "logs.zip"
    output = tmp_path / "out"
    output.mkdir()
    (output / "a.log").write_bytes(b"old")
    (output / "a_1.log").write_bytes(b"new")
    with zipfile.ZipFile(archive, "w") as zf:
        meta = metadata.build_metadata([], "test", None, 0, False, {}, "now")
        zf.writestr(metadata.META_NAME, metadata.encode_metadata(meta))
        zf.writestr("a.log", b"new")
        zf.writestr("a_2.log", b"real")
    for _ in range(2):
        decoder.decompress_archive(archive, output, LOGGER)
        assert {p.name: p.read_bytes() for p in output.iterdir()} == {
            "a.log": b"old", "a_1.log": b"new", "a_2.log": b"real", "a_3.log": b"new"
        }
    restored = output / "a_3.log"
    assert metadata.load_index(tmp_path)["restored"] == {decoder.restore_key(restored): {
        "archive": archive.name, "entry": "a.log", "snapshot": list(snapshot(restored)),
        "archive_snapshot": list(snapshot(archive)), "sha256": hashlib.sha256(b"new").hexdigest()
    }}


def test_publish_race(tmp_path, monkeypatch):
    """并发创建目标时重试，索引写入失败仍保留解压结果。"""
    archive = tmp_path / "logs.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("a.log", b"new")
    name = "rename" if os.name == "nt" else "link"
    publish = getattr(os, name)
    target = tmp_path / "a.log"

    def race(src, dst):
        """模拟其他进程抢先发布。"""
        if dst == target:
            target.write_bytes(b"other")
        publish(src, dst)

    monkeypatch.setattr(os, name, race)
    (tmp_path / metadata.INDEX_NAME).mkdir()
    decoder.decompress_archive(archive, tmp_path, LOGGER)
    assert target.read_bytes() == b"other"
    assert (tmp_path / "a_1.log").read_bytes() == b"new"


def test_invalid_metadata_and_broken_stream(tmp_path):
    """保留普通同名元数据，解码失败不留下临时文件或索引。"""
    archive = tmp_path / "logs.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr(metadata.META_NAME, b"ordinary")
        zf.writestr("a.log", b"BZh")
    output = tmp_path / "out"
    with pytest.raises(ValueError):
        decoder.decompress_archive(archive, output, LOGGER)
    assert (output / metadata.META_NAME).read_bytes() == b"ordinary"
    assert list(output.iterdir()) == [output / "__ALAS__"]
    assert not (tmp_path / metadata.INDEX_NAME).exists()


def test_restore_after_gap_and_replacement(tmp_path):
    """编号空缺时复用已有结果，用户替换同内容文件后重新选择最低编号。"""
    archive = tmp_path / "logs.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("a.log", b"new")
    (tmp_path / "a.log").write_bytes(b"old")
    first = tmp_path / "a_1.log"
    first.write_bytes(b"user")
    decoder.decompress_archive(archive, tmp_path, LOGGER)
    first.unlink()
    decoder.decompress_archive(archive, tmp_path, LOGGER)
    assert not first.exists()
    replacement = tmp_path / "user"
    replacement.write_bytes(b"new")
    replacement.replace(tmp_path / "a_2.log")
    decoder.decompress_archive(archive, tmp_path, LOGGER)
    assert first.read_bytes() == b"new"


def test_replaced_output_not_recorded(tmp_path, monkeypatch):
    """发布后被并发替换的同名文件不能登记为解压结果。"""
    archive = tmp_path / "logs.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("a.log", b"new")
    (tmp_path / "a.log").write_bytes(b"old")
    replacement = tmp_path / "user"
    replacement.write_bytes(b"new")
    name = "rename" if os.name == "nt" else "link"
    publish = getattr(os, name)

    def race(src, dst):
        """模拟发布与登记之间发生文件替换。"""
        publish(src, dst)
        replacement.replace(dst)

    monkeypatch.setattr(os, name, race)
    decoder.decompress_archive(archive, tmp_path, LOGGER)
    assert not (tmp_path / metadata.INDEX_NAME).exists()


@pytest.mark.parametrize("origin", ["existing", "entry", "valid_entry"])
def test_index_path_conflict(tmp_path, origin, caplog):
    """普通文件及本次解出的有效索引都不能被来源记录覆盖。"""
    archive = tmp_path / "logs.zip"
    index = tmp_path / metadata.INDEX_NAME
    data = b"ordinary"
    if origin == "existing":
        index.write_bytes(data)
    elif origin == "valid_entry":
        metadata.save_index(tmp_path, metadata.load_index(tmp_path))
        data = index.read_bytes()
        index.unlink()
    (tmp_path / "a.log").write_bytes(b"old")
    with zipfile.ZipFile(archive, "w") as zf:
        if origin != "existing":
            zf.writestr(metadata.INDEX_NAME, data)
        zf.writestr("a.log", b"new")
    decoder.decompress_archive(archive, tmp_path, LOGGER)
    assert index.read_bytes() == data
    assert (tmp_path / "a_1.log").read_bytes() == b"new"
    assert "索引" in caplog.text


@pytest.mark.parametrize("entry", ["a_1.log/child.log", "a_1.log/"])
def test_number_skips_reserved_directories(tmp_path, entry):
    """显式目录和后续条目的父目录都不可用作自动编号。"""
    archive = tmp_path / "logs.zip"
    (tmp_path / "a.log").write_bytes(b"old")
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("a.log", b"new")
        zf.writestr(entry, b"" if entry.endswith("/") else b"child")
    for _ in range(2):
        decoder.decompress_archive(archive, tmp_path, LOGGER)
        assert (tmp_path / "a_2.log").read_bytes() == b"new"
        assert not (tmp_path / "a_3.log").exists()
        if not entry.endswith("/"):
            assert (tmp_path / entry).read_bytes() == b"child"
