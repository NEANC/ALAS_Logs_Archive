"""原生 ZIP 的固定长度元数据与目录索引。"""

import hashlib
import json
import os
import struct
import tempfile
from pathlib import Path
from uuid import uuid4
from zipfile import BadZipFile, ZIP_STORED
from zlib import crc32

from modules.archive_safety import snapshot
from modules.native_zip import zipfile
from modules.version import VERSION

META_NAME = '__ALAS__/metadata.json'
META_SIZE = 2048
INDEX_NAME = 'ALAS_Logs_Archive.index.json'
MIGRATION_NAME = 'ALAS_Logs_Archive.migration.json'
_FORMAT = {'format': 'ALAS_Logs_Archive', 'schema_version': 1, 'archive_format': 'native_zip'}
_LOCAL = struct.Struct('<4s5H3I2H')


def encode_metadata(meta):
    """以 UTF-8 编码并补齐空格，允许原位更新。"""
    data = json.dumps(meta, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    if len(data) > META_SIZE:
        raise ValueError('存档元数据超过固定长度')
    return data.ljust(META_SIZE)


def _decode(data, crc):
    """验证固定长度、校验和及格式标识。"""
    if len(data) != META_SIZE or crc32(data) != crc:
        return None
    try:
        meta = json.loads(data.decode('utf-8'))
    except (ValueError, RecursionError):
        return None
    if (isinstance(meta, dict) and type(meta.get('schema_version')) is int
            and all(meta.get(key) == value for key, value in _FORMAT.items())):
        return meta
    return None


def read_metadata(zf):
    """从已打开的存档读取首条目元数据。"""
    infos = zf.infolist()
    if not infos:
        return None
    first = infos[0]
    if (first.filename != META_NAME or first.compress_type != ZIP_STORED
            or first.file_size != META_SIZE or first.compress_size != META_SIZE
            or first.flag_bits & 9):
        return None
    try:
        return _decode(zf.read(first), first.CRC)
    except (BadZipFile, zipfile.BadZipFile, NotImplementedError, UnicodeError):
        return None


def read_marker(path):
    """跳过扩展字段，仅读取首个本地头、名称及元数据。"""
    with open(path, 'rb') as source:
        header = source.read(_LOCAL.size)
        if len(header) != _LOCAL.size:
            return None
        sig, _, flags, method, _, _, crc, size, original, length, extra = _LOCAL.unpack(header)
        if (sig != b'PK\x03\x04' or flags & 9 or method != ZIP_STORED
                or size != META_SIZE or original != META_SIZE
                or length != len(META_NAME) or source.read(length) != META_NAME.encode()):
            return None
        source.seek(extra, os.SEEK_CUR)
        return _decode(source.read(META_SIZE), crc)


def manifest_digest(infos):
    """按顺序摘要物理名称、注释原始字节、明文大小和 CRC。"""
    digest = hashlib.sha256()
    for info in infos:
        row = [info.filename, info.comment.hex(), info.file_size, info.CRC]
        digest.update(json.dumps(row, separators=(',', ':')).encode('ascii'))
    return digest.hexdigest()


def build_metadata(infos, mode, previous, legacy_count, migrated, last_batch, now):
    """汇总日志条目并保留首次创建和迁移时间。"""
    previous = previous or {}
    return {
        **_FORMAT,
        'app_version': VERSION,
        'archive_mode': mode,
        'created_at': None if migrated else previous.get('created_at', now),
        'updated_at': now,
        'migrated_at': now if migrated else previous.get('migrated_at'),
        'file_count': len(infos),
        'original_bytes': sum(info.file_size for info in infos),
        'compressed_data_bytes': sum(info.compress_size for info in infos),
        'algorithms': {
            name: sum(info.compress_type == method for info in infos)
            for name, method in [('zstd', 93), ('bzip2', 12), ('lzma', 14)]
        },
        'legacy_entry_count': legacy_count,
        'legacy_manifest_sha256': manifest_digest(infos[:legacy_count]),
        'last_batch': last_batch,
    }


def atomic_json(path, data):
    """同目录写入并同步临时文件，关闭后原子替换目标。"""
    temp = tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=Path(path).parent, delete=False)
    try:
        with temp:
            json.dump(data, temp, ensure_ascii=False, indent=2)
            temp.flush()
            os.fsync(temp.fileno())
        os.replace(temp.name, path)
    finally:
        Path(temp.name).unlink(missing_ok=True)


def _read_index(folder):
    """读取可用索引，保留缺失和损坏状态供写入时判断。"""

    try:
        index = json.loads((Path(folder) / INDEX_NAME).read_text(encoding='utf-8'))
    except (FileNotFoundError, ValueError, RecursionError):
        return None
    if (isinstance(index, dict) and index.get('format') == 'ALAS_Logs_Archive_Index'
            and type(index.get('schema_version')) is int and index['schema_version'] == 1
            and isinstance(index.get('archives'), dict) and isinstance(index.get('restored'), dict)):
        return index
    return None


def load_index(folder):
    """索引缺失、损坏或版本不支持时返回空索引。"""
    return _read_index(folder) or {
        'format': 'ALAS_Logs_Archive_Index', 'schema_version': 1, 'archives': {}, 'restored': {}
    }


def save_index(folder, index):
    """索引内容变化时才写入，重建前保留无法识别的同名文件。"""
    path = Path(folder) / INDEX_NAME
    previous = _read_index(folder)
    if previous == index:
        return
    if previous is None and path.exists():
        path.rename(path.with_name(f'{INDEX_NAME}.{uuid4().hex}.bak'))
    atomic_json(path, index)


def index_record(path, meta):
    """基于同一次文件快照生成索引记录。"""
    state = list(snapshot(path))
    return {
        'snapshot': state,
        'archive_bytes': state[2],
        'mtime_ns': state[3],
        'file_id': state[:2],
        'archive_mode': meta['archive_mode'],
        'file_count': meta['file_count'],
        'original_bytes': meta['original_bytes'],
        'updated_at': meta['updated_at'],
    }
