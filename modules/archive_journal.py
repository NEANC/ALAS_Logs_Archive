"""保存归档事务及可核验的 ZIP 条目边界。"""

import hashlib
import json
import os
import struct
from pathlib import Path
from zlib import crc32

from modules.archive_metadata import META_NAME, META_SIZE, MIGRATION_NAME, atomic_json, encode_metadata
from modules.native_zip import CHUNK_SIZE, member_info, register, zipfile

_HEADER = struct.Struct("<4s5H3I2H")
DATA_START = _HEADER.size + len(META_NAME) + META_SIZE


def digest_json(value):
    """对有序映射或进度记录生成可重复校验的摘要。"""
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def file_hash(path):
    """按块计算已关闭的文件内容摘要。"""
    with open(path, "rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def child(folder, name):
    """事务只允许使用指定目录内的单个文件名。"""
    if (not isinstance(name, str) or not name or name in (".", "..")
            or any(c in name for c in "/\\:\0") or Path(name).name != name):
        raise ValueError(f"事务文件名无效: {name!r}")
    path = folder / name
    if path.is_symlink():
        raise ValueError(f"不能操作链接: {path}")
    return path


class Journal:
    """同一目录各归档可独立恢复，损坏的记录不能作为删除依据。"""

    def __init__(self, folder):
        """启动时先读取并核对未完成任务。"""
        self.path = folder / MIGRATION_NAME
        self.tasks = {}
        if self.path.exists():
            data = json.loads(self.path.read_text(encoding="utf8"))
            if (data.get("schema_version") != 1 or not isinstance(data.get("tasks"), dict)
                    or data.get("checksum") != digest_json(data["tasks"])):
                raise ValueError(f"迁移记录损坏，保留现场: {self.path}")
            self.tasks = data["tasks"]

    def save(self, task, stage):
        """先落盘数据，再原子推进事务状态。"""
        task["stage"] = stage
        self.tasks[task["target"]] = task
        self.flush()

    def flush(self):
        """所有任务完成时才删除本次事务记录。"""
        if self.tasks:
            atomic_json(self.path, {"schema_version": 1, "tasks": self.tasks,
                                    "checksum": digest_json(self.tasks)})
        else:
            self.path.unlink(missing_ok=True)


def _update_hash(fp, digest, start, end):
    """仅重读本次新增的完整本地头和压缩数据。"""
    fp.seek(start)
    while fp.tell() < end:
        part = fp.read(min(CHUNK_SIZE, end - fp.tell()))
        if not part:
            raise ValueError("迁移临时文件短于已提交区域")
        digest.update(part)


def checkpoint(zf, task, journal, digest, processed):
    """去重只推进输入游标，其余条目刷盘后再登记偏移。"""
    end = zf.start_dir
    if end != task["offset"]:
        zf.fp.flush()
        os.fsync(zf.fp.fileno())
        _update_hash(zf.fp, digest, task["offset"], end)
    task.update(processed=processed, written=len(zf.filelist)-1, offset=end,
                prefix_digest=digest.hexdigest())
    journal.save(task, "converting")


def _local_info(fp, name, comment, method, source):
    """仅解析本工具写出的固定本地头与可选 ZIP64 长度。"""
    offset = fp.tell()
    data = fp.read(_HEADER.size)
    if len(data) != _HEADER.size:
        raise ValueError("迁移断点头截断")
    sig, version, flags, kind, clock, date, crc, packed, size, n, extra = _HEADER.unpack(data)
    if (sig != b"PK\x03\x04" or kind != method or flags & ~0x802 or extra not in (0, 20)
            or fp.read(n) != name.encode("utf8")):
        raise ValueError("迁移条目与预期映射不匹配")
    if extra:
        header = fp.read(extra)
        if len(header) != extra or header[:4] != b"\x01\x00\x10\x00":
            raise ValueError("迁移 ZIP64 头损坏")
        size, packed = struct.unpack_from("<QQ", header, 4)
    stamp = ((date >> 9) + 1980, date >> 5 & 15, date & 31, clock >> 11, clock >> 5 & 63, (clock & 31)*2)
    if source is not None and stamp != source.date_time:
        raise ValueError("迁移条目时间与原始记录不匹配")
    info = member_info(name, stamp, comment, source)
    info.header_offset, info.flag_bits, info.CRC = offset, flags, crc
    info.file_size, info.compress_size, info.compress_type = size, packed, kind
    info.create_version = info.extract_version = version
    fp.seek(packed, os.SEEK_CUR)
    return info


def recover_prefix(fp, task, members):
    """先核验前缀，再丢弃半条日志或未提交的中央目录，重建哈希状态。"""
    digest = hashlib.sha256()
    if len(members) != task["written"] or task["offset"] < DATA_START:
        raise ValueError("迁移条目数量或偏移不正确")
    _update_hash(fp, digest, DATA_START, task["offset"])
    if digest.hexdigest() != task["prefix_digest"]:
        raise ValueError("已提交的迁移数据损坏")
    fp.seek(DATA_START)
    infos = [_local_info(fp, *item) for item in members]
    if fp.tell() != task["offset"]:
        raise ValueError("断点位置不是完整条目边界")
    fp.truncate()
    fp.seek(0)
    return digest, infos


def open_writer(fp, infos):
    """预留固定大小的元数据，重放已验证的条目登记信息。"""
    zf = zipfile.ZipFile(fp, "w", allowZip64=True)
    zf.writestr(META_NAME, b" " * META_SIZE, compress_type=zipfile.ZIP_STORED)
    if infos:
        fp.seek(0, os.SEEK_END)
        for info in infos:
            register(zf, info)
    return zf


def finish_metadata(zf, meta):
    """只回填固定区域，关闭时同一 ZipInfo 也会写入中央目录。"""
    data = encode_metadata(meta)
    info = zf.filelist[0]
    info.CRC = crc32(data)
    zf.fp.seek(0)
    zf.fp.write(info.FileHeader(False))
    zf.fp.write(data)
    if zf.fp.tell() != DATA_START:
        raise ValueError("内部元数据大小不符")
    zf.fp.seek(zf.start_dir)
