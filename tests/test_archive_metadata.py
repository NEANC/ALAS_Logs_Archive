import json
import os
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

import pytest

from modules import archive_metadata as am
from modules.archive_safety import snapshot
from modules.version import VERSION


def test_metadata_history():
    """迁移后追加日志应保留旧清单和时间。"""
    infos = []
    for method in (12, 14, 93):
        info = ZipInfo(str(method))
        info.compress_type = method
        info.comment = b'comment'
        info.file_size, info.compress_size, info.CRC = 10, 5, method
        infos.append(info)
    old = am.build_metadata(infos[:2], 'scroll', None, 2, True, {}, 'then')
    new = am.build_metadata(infos, 'scroll', old, 2, False, {'added': 1}, 'now')
    assert new['created_at'] is None
    assert new['migrated_at'] == 'then'
    assert new['legacy_manifest_sha256'] == old['legacy_manifest_sha256']
    assert new['algorithms'] == {'zstd': 1, 'bzip2': 1, 'lzma': 1}
    assert new['original_bytes'] == 30 and new['compressed_data_bytes'] == 15
    assert new['file_count'] == 3 and new['app_version'] == VERSION
    digest = am.manifest_digest(infos)
    assert digest != am.manifest_digest(infos[::-1])
    infos[0].comment = b'changed'
    assert digest != am.manifest_digest(infos)


def test_marker(tmp_path):
    """只保留首条目也能读取标记，内容损坏时拒绝。"""
    path = tmp_path / 'test.zip'
    meta = am.build_metadata([], 'incremental', None, 0, False, {'名称': '测试'}, 'now')
    payload = am.encode_metadata(meta)
    assert len(payload) == 2048 and json.loads(payload) == meta
    with pytest.raises(ValueError):
        am.encode_metadata({'name': '测' * 1000})
    with ZipFile(path, 'w') as zf:
        zf.writestr(am.META_NAME, payload)
        end = zf.fp.tell()
    with ZipFile(path) as zf:
        assert am.read_metadata(zf) == meta
    raw = path.read_bytes()
    path.write_bytes(raw[:end])
    assert am.read_marker(path) == meta
    path.write_bytes(raw[:end-1] + b'\t' + raw[end:])
    assert am.read_marker(path) is None
    with ZipFile(path) as zf:
        assert am.read_metadata(zf) is None


@pytest.mark.parametrize('name,method,version', [('other', 0, 1), (am.META_NAME, ZIP_DEFLATED, 1),
                                                (am.META_NAME, 0, 2)])
def test_invalid_marker(tmp_path, name, method, version):
    """外部文件或不支持的版本不能识别为内部存档。"""
    path = tmp_path / 'test.zip'
    meta = am.build_metadata([], 'scroll', None, 0, False, {}, 'now')
    with ZipFile(path, 'w') as zf:
        zf.writestr(name, am.encode_metadata(dict(meta, schema_version=version)), method)
    with ZipFile(path) as zf:
        assert am.read_metadata(zf) is am.read_marker(path) is None


def test_index(tmp_path, monkeypatch):
    """索引损坏可重建，无变化不写，替换失败时保持原内容。"""
    path = tmp_path / am.INDEX_NAME
    empty = am.load_index(tmp_path)
    path.write_bytes(b'bad')
    index = am.load_index(tmp_path)
    assert index == empty
    am.save_index(tmp_path, empty)
    assert json.loads(path.read_bytes()) == empty
    backup, = tmp_path.glob(f'{am.INDEX_NAME}.*.bak')
    assert backup.read_bytes() == b'bad'
    archive = tmp_path / 'file.zip'
    archive.write_bytes(b'data')
    meta = am.build_metadata([], 'scroll', None, 0, False, {}, 'now')
    record = am.index_record(archive, meta)
    assert record['snapshot'] == list(snapshot(archive))
    assert record['archive_bytes'] == 4
    index['archives'][archive.name] = record
    am.save_index(tmp_path, index)
    assert am.load_index(tmp_path) == index

    def fail(*args):
        """模拟目标文件被占用。"""
        raise PermissionError

    monkeypatch.setattr(os, 'replace', fail)
    am.save_index(tmp_path, index)
    with pytest.raises(PermissionError):
        am.save_index(tmp_path, empty)
    assert am.load_index(tmp_path) == index
    assert set(tmp_path.iterdir()) == {archive, path, backup}
