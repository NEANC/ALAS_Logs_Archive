#!/usr/bin/env python3
# -_- coding: utf-8 -_-

import bz2
import hashlib
import logging
import lzma
import os
import re
import tempfile
from contextlib import closing, contextmanager
from typing import Iterator
import sys
from itertools import chain, count
from pathlib import Path

from modules.archive_metadata import INDEX_NAME, _read_index, load_index, read_metadata, save_index
from modules.archive_safety import directory_lock, snapshot

from modules.native_zip import ALGORITHMS, CHUNK_SIZE, decode_blocks, native_chunks, zipfile, zstd

from modules.progress_bar import make_byte_bar

# 旧包的 ZIP 外层不计入内部压缩层数。
MAX_LEGACY_LAYERS = 8
ZSTD_MAGIC = b"\x28\xB5\x2F\xFD"
BZIP2_MAGIC = b"BZh"
XZ_MAGIC = b"\xFD\x37\x7A\x58\x5A\x00"



def _detect_compression_algorithm(magic: bytes) -> str:
    """通过 magic bytes 检测压缩算法"""
    if len(magic) >= 4 and magic[:4] == ZSTD_MAGIC:
        return "zstd"
    if len(magic) >= 3 and magic[:3] == BZIP2_MAGIC:
        return "bzip2"
    if len(magic) >= 6 and magic[:6] == XZ_MAGIC:
        return "lzma"
    return "none"


def _nested_stream(blocks):
    """跨块探测下一层，按原分块重放前缀，避免把 BZh 开头的文本当成压缩流。"""
    prefix = []
    header = b""
    for block in blocks:
        prefix.append(block)
        header += block[:10 - len(header)]
        if len(header) == 10:
            break
    algo = _detect_compression_algorithm(header)
    # BZIP2 的块大小后必须是首块标记或空流结束标记。
    if algo == "bzip2" and not (b"1" <= header[3:4] <= b"9"
                                and header[4:] in (b"1AY&SY", b"\x17rE8P\x90")):
        algo = "none"
    return algo, chain(prefix, blocks)


def decompress_archive(archive_path: str, output_dir: str, logger: logging.Logger) -> None:
    """解压新版原生日志及历史多层存档，保留目录边界和完整性检查。"""
    if not os.path.exists(archive_path):
        logger.critical(f"归档文件不存在: {archive_path}")
        sys.exit(1)

    if not zipfile.is_zipfile(archive_path):
        logger.critical(f"文件不是有效的ZIP归档: {archive_path}")
        sys.exit(1)

    archive_path = Path(archive_path)
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    real_output_dir = os.path.realpath(output_dir)

    with zipfile.ZipFile(archive_path, "r") as zipf:
        archive_state = snapshot(zipf.fp.fileno())
        start = 1 if read_metadata(zipf) is not None else 0
        members = zipf.infolist()[start:]
        entries = [info for info in members if not info.is_dir()]
        reserved = set()
        for member in members:
            path = Path(os.path.realpath(output_dir / member.filename))
            reserved.add(path)
            reserved.update(path.parents)
        total_entries = len(entries)
        total_bytes = sum(info.file_size for info in entries)
        logger.info(f"归档中共有 {total_entries} 个文件（{total_bytes:,} bytes），开始解压")

        extracted_count = skipped_count = 0
        with (_restore_index(archive_path, reserved, logger) as records,
              closing(make_byte_bar(total_bytes, desc="正在解压: ")) as pbar):
            for info in entries:
                output_path = output_dir / info.filename
                real_output_path = os.path.realpath(output_path)
                try:
                    inside = os.path.commonpath([real_output_dir, real_output_path]) == real_output_dir
                except ValueError:
                    inside = False
                if not inside:
                    logger.warning(f"文件解压路径异常，已跳过该文件: {info.filename}")
                    skipped_count += 1
                else:
                    if os.path.normcase(real_output_path) == os.path.normcase(os.path.realpath(archive_path)):
                        raise ValueError("解压目标不能覆盖归档本身")
                    os.makedirs(os.path.dirname(output_path), exist_ok=True)
                    logger.debug(f"正在解压 {info.filename} 到 {output_path}")
                    source = {"archive": archive_path.name, "entry": info.filename,
                              "archive_snapshot": list(archive_state)}
                    _decompress_entry_streaming(zipf, info, output_path, reserved, source, records)
                    extracted_count += 1
                pbar.update(info.file_size)
                pbar.set_description(f"正在解压 ({os.path.basename(info.filename)})", refresh=False)

    logger.info(f"解压完成，共 {extracted_count} 个文件，输出到: {output_dir}")
    if skipped_count:
        logger.warning(f"共跳过 {skipped_count} 个异常文件")


def iter_entry(zipf: zipfile.ZipFile, info: zipfile.ZipInfo, *, allow_raw: bool = True) -> Iterator[bytes]:
    """解码单个条目，检查 ZIP 校验和以及内部压缩流的结束位置。"""
    if info.compress_type in ALGORITHMS:
        yield from native_chunks(zipf, info)
        return
    with zipf.open(info) as src:
        first = src.read(6)
        algo = _detect_compression_algorithm(first)
        blocks = chain([first] if first else [], iter(lambda: src.read(CHUNK_SIZE), b""))
        if algo == "none":
            if not allow_raw:
                raise ValueError(f"未知压缩格式: {info.filename}")
            yield from blocks
            return
        decoders = {"zstd": zstd.ZstdDecompressor, "bzip2": bz2.BZ2Decompressor,
                    "lzma": lzma.LZMADecompressor}
        blocks = decode_blocks(blocks, decoders[algo]())
        if info.filename.lower().endswith((".txt", ".log")):
            for depth in range(1, MAX_LEGACY_LAYERS + 1):
                algo, blocks = _nested_stream(blocks)
                if algo == "none":
                    break
                if depth == MAX_LEGACY_LAYERS:
                    raise ValueError(f"历史日志压缩层数超过 {MAX_LEGACY_LAYERS}: {info.filename}")
                blocks = decode_blocks(blocks, decoders[algo]())
        yield from blocks


def restore_key(path) -> str:
    """用规范路径的摘要关联解压来源，避免在索引中保存绝对路径。"""
    return hashlib.sha256(os.fsencode(os.path.normcase(os.path.realpath(path)))).hexdigest()


def restored_from(record, archive):
    """按当前文件系统的大小写规则匹配索引中的来源包名。"""
    return (isinstance(record, dict) and isinstance(record.get("entry"), str)
            and isinstance(record.get("archive"), str)
            and os.path.normcase(record["archive"]) == os.path.normcase(archive))


@contextmanager
def _restore_index(archive, reserved, logger):
    """退出时加锁合并本次新增记录，索引不可用时仍保留解压结果。"""
    folder = archive.parent
    try:
        previous = load_index(folder)["restored"]
    except OSError as exc:
        logger.warning(f"读取解压索引失败: {exc}")
        previous = {}
    pending = {}
    try:
        yield previous, pending, {}
    finally:
        path = folder / INDEX_NAME
        if pending and (archive == path or Path(os.path.realpath(path)) in reserved):
            logger.warning("索引路径与归档或解压条目重合，跳过索引写入")
        elif pending:
            try:
                with directory_lock(folder):
                    index = _read_index(folder)
                    if path.is_symlink() or (index is None and path.exists()):
                        raise ValueError("索引路径已被其他文件占用")
                    if index is None:
                        index = load_index(folder)
                    index["restored"].update(pending)
                    save_index(folder, index)
            except (OSError, ValueError, RecursionError) as exc:
                logger.warning(f"写入解压索引失败，已保留日志: {exc}")


def _matches(path, digest):
    """只读取普通文件，完整核对已有明文。"""
    if path.is_symlink() or not path.is_file():
        return False
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest() == digest


def _has_restore(output, reserved, source, records):
    """按目录缓存来源对应的文件，即使编号中间出现空缺也能找到旧结果。"""
    previous, pending, folders = records
    if not previous and not pending:
        return False
    if output.parent not in folders:
        folders[output.parent] = {}
        for path in output.parent.iterdir():
            key = restore_key(path)
            record = pending.get(key, previous.get(key))
            if restored_from(record, source["archive"]):
                folders[output.parent].setdefault(record["entry"], []).append((path, record))
    pattern = re.compile(re.escape(output.stem) + r"_[1-9][0-9]*" + re.escape(output.suffix))
    for path, record in folders[output.parent].get(source["entry"], []):
        if (pattern.fullmatch(path.name) and not path.is_symlink() and path.is_file()
                and Path(os.path.realpath(path)) not in reserved
                and record == dict(source, archive=record["archive"], snapshot=list(snapshot(path)))
                and _matches(path, source["sha256"])):
            return True
    return False


def _decompress_entry_streaming(zipf, info, output_path, reserved, source, records):
    """解码成功后独占发布，原文件冲突时按最小可用编号重试。"""
    _, pending, folders = records
    fd, temp_path = tempfile.mkstemp(dir=output_path.parent)
    try:
        digest = hashlib.sha256()
        with os.fdopen(fd, "wb") as dst:
            for data in iter_entry(zipf, info):
                dst.write(data)
                digest.update(data)
            dst.flush()
            identity = snapshot(fd)[:2]
        source["sha256"] = digest.hexdigest()
        publish = os.rename if os.name == "nt" else os.link
        for number in count():
            target = output_path
            if number:
                target = output_path.with_name(f"{output_path.stem}_{number}{output_path.suffix}")
                if Path(os.path.realpath(target)) in reserved or target.is_symlink():
                    continue
            try:
                publish(temp_path, target)
            except FileExistsError:
                if not number and (_matches(target, source["sha256"])
                                   or _has_restore(target, reserved, source, records)):
                    return
                continue
            if os.name != "nt":
                os.unlink(temp_path)
            temp_path = None
            if number:
                state = snapshot(target)
                if state[:2] == identity:
                    record = dict(source, snapshot=list(state))
                    pending[restore_key(target)] = record
                    if target.parent in folders:
                        folders[target.parent].setdefault(info.filename, []).append((target, record))
            return
    finally:
        if temp_path is not None:
            Path(temp_path).unlink(missing_ok=True)
