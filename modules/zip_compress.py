#!/usr/bin/env python3
# -_- coding: utf-8 -_-

import bz2
import concurrent.futures
import shutil
import logging
import lzma
import os
import tempfile
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

import zstandard as zstd
from typing import List, Tuple

from modules.progress_bar import make_byte_bar
from modules.zip_decompress import iter_entry

# 压缩相关硬编码参数
# 各算法支持的压缩等级范围
LEVEL_RANGES = {
    'zstd': (1, 22),
    'bzip2': (1, 9),
    'lzma': (0, 19),  # 0-9 常规模式, 10-19 是添加了 PRESET_EXTREME 的 0-9
}
MAX_WORKERS = 32
# 所有并发任务共享读入预算，超过单线程份额时直接流式写入 ZIP
LARGE_FILE_THRESHOLD = 256 * 1024 * 1024  # 256MB


def _normalize_level(compression_algorithm: str, compression_level: int) -> int:
    """将用户传入的压缩等级钳位到算法支持的范围内

    Args:
        compression_algorithm: 压缩算法
        compression_level: 用户输入的压缩等级

    Returns:
        int: 钳位后的压缩等级
    """
    algo = compression_algorithm.lower()
    lo, hi = LEVEL_RANGES.get(algo, (1, 9))
    return max(lo, min(hi, compression_level))


def format_size(size_bytes: int) -> str:
    """格式化文件大小

    Args:
        size_bytes: 文件大小（字节）

    Returns:
        str: 格式化后的文件大小
    """
    for unit in ['B', 'KB', 'MB', 'GB', 'TB']:
        if size_bytes < 1024.0:
            return f"{size_bytes:.2f} {unit}"
        size_bytes /= 1024.0
    return f"{size_bytes:.2f} PB"


def _ratio(compressed: int, original: int) -> float:
    """压缩率 = 压缩后 / 原始 × 100"""
    return compressed / original * 100 if original > 0 else 0.0


def _space_saving(compressed: int, original: int) -> float:
    """空间节省率 = (1 - 压缩后/原始) × 100"""
    return (1 - compressed / original) * 100 if original > 0 else 0.0


def read_file_fully(file_path: str, chunk_size: int) -> bytes:
    """读取已分流的小文件，保留 chunk_size 参数以兼容现有调用。"""
    with open(file_path, "rb") as stream:
        return stream.read()


def _lzma_preset(level: int) -> int:
    """将 10 至 19 级映射到 LZMA 的极限预设。"""
    return level % 10 | (lzma.PRESET_EXTREME if level > 9 else 0)


def compress_file(file_path: str, compression_algorithm: str, compression_level: int, chunk_size: int) -> Tuple[str, bytes, int, float]:
    """压缩单个文件

    Args:
        file_path: 文件路径
        compression_algorithm: 压缩算法
        compression_level: 压缩等级
        chunk_size: 块大小

    Returns:
        Tuple[str, bytes, int, float]: (文件名, 压缩后的数据, 原始大小, 耗时秒)
    """
    t0 = time.time()
    data = read_file_fully(file_path, chunk_size)
    original_size = len(data)

    algo = compression_algorithm.lower()
    level = _normalize_level(algo, compression_level)

    if algo == "lzma":
        compressed_data = lzma.compress(data, preset=_lzma_preset(level))
    elif algo == "bzip2":
        compressed_data = bz2.compress(data, level)
    elif algo == "zstd":
        compressed_data = zstd.ZstdCompressor(level=level, write_checksum=True).compress(data)
    else:
        raise ValueError(f"不支持的压缩算法: {compression_algorithm}")

    return (os.path.basename(file_path), compressed_data, original_size, time.time() - t0)


def _stream_compress_to_zip(file_path: str, arcname: str, algorithm: str,
                            level: int, chunk_size: int, zipf: zipfile.ZipFile) -> None:
    """直接写 ZIP64 条目，压缩过程中无需落地第二个临时文件。"""
    info = zipfile.ZipInfo(arcname, time.localtime()[:6])
    with open(file_path, "rb") as src, zipf.open(info, "w", force_zip64=True) as dst:
        if algorithm == "zstd":
            writer = zstd.ZstdCompressor(level=level, write_checksum=True).stream_writer(dst, closefd=False)
        elif algorithm == "bzip2":
            writer = bz2.BZ2File(dst, "w", compresslevel=level)
        elif algorithm == "lzma":
            writer = lzma.LZMAFile(dst, "w", preset=_lzma_preset(level))
        else:
            raise ValueError(f"不支持的压缩算法: {algorithm}")
        with writer:
            shutil.copyfileobj(src, writer, length=chunk_size)


def _snapshot(path: str) -> tuple:
    """记录文件身份、大小和纳秒级时间，用于发现归档期间的替换或写入。"""
    stat = os.stat(path)
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def _entry_matches(zipf: zipfile.ZipFile, name: str, path: str) -> bool:
    """逐块比对完整内容，发现差异后仍读到结尾，避免漏掉 CRC 或尾帧损坏。"""
    matches = True
    with open(path, "rb") as source:
        for data in iter_entry(zipf, zipf.getinfo(name), allow_raw=False):
            if source.read(len(data)) != data:
                matches = False
        return matches and not source.read(1)


def _plan_entries(files, existing: zipfile.ZipFile | None) -> tuple[dict, dict]:
    """复用相同条目，为内容不同的同名日志保留互不冲突的文件名。"""
    used = {name.casefold() for name in existing.namelist()} if existing else set()
    reserved = {os.path.basename(path).casefold() for path in files}
    additions, reused = {}, {}
    versions = {}
    if existing:
        for info in existing.infolist():
            if info.comment.startswith(b"ALAS:"):
                versions.setdefault(info.comment, []).append(info.filename)
    for path in files:
        name = os.path.basename(path)
        if existing:
            candidates = versions.get(b"ALAS:" + name.encode("utf-8"), [])
            if name in existing.NameToInfo:
                candidates = [name, *candidates]
            for candidate in candidates:
                if _entry_matches(existing, candidate, path):
                    reused[path] = candidate
                    break
            if path in reused:
                continue
        stem, ext = os.path.splitext(name)
        candidate = name
        counter = 0
        while candidate.casefold() in used or (counter and candidate.casefold() in reserved):
            counter += 1
            candidate = f"{stem}_{counter}{ext}"
        used.add(candidate.casefold())
        additions[path] = candidate
    return additions, reused


def _write_entries(zipf, additions, snapshots, algorithm, level, max_workers, chunk_size, logger):
    """最多并发处理 max_workers 个小文件，大文件按顺序流式写入。"""
    small, large = [], []
    read_limit = LARGE_FILE_THRESHOLD // min(max_workers, len(additions))
    total = 0
    for path in additions:
        size = snapshots[path][2]
        total += size
        (large if size > read_limit else small).append(path)

    logger.info(f"开始压缩 {len(additions)} 个文件（{format_size(total)}），使用 {max_workers} 个线程")
    if large:
        logger.info(f"对 {len(large)} 个大文件使用流式压缩")
    with make_byte_bar(total, desc="正在压缩: ") as pbar:
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            pending = {}
            paths = iter(small)
            while True:
                while len(pending) < max_workers:
                    path = next(paths, None)
                    if path is None:
                        break
                    job = pool.submit(compress_file, path, algorithm, level, chunk_size)
                    pending[job] = path
                if not pending:
                    break
                job = next(concurrent.futures.as_completed(pending))
                path = pending.pop(job)
                _, data, size, elapsed = job.result()
                name = additions[path]
                zipf.writestr(name, data, compress_type=zipfile.ZIP_STORED)
                logger.debug(f"已归档 {name} ({format_size(size)} → {format_size(len(data))}, {elapsed:.2f}s)")
                del data, job
                pbar.update(size)
                pbar.set_description(f"正在压缩 ({name})", refresh=False)

        for path in large:
            name = additions[path]
            pbar.set_description(f"正在压缩 ({name})")
            _stream_compress_to_zip(path, name, algorithm, level, chunk_size, zipf)
            pbar.update(snapshots[path][2])
            logger.debug(f"已流式归档 {name} ({format_size(zipf.getinfo(name).file_size)})")
    return total


def create_archive_generic(files: List[str], archive_path: str, compression_algorithm: str,
                           compression_level: int, max_workers: int, chunk_size: int,
                           incremental_mode: bool, logger: logging.Logger) -> None:
    """对同目录临时归档完整校验后发布，只清理内容已确认且未变化的源文件。"""
    if not files:
        return
    if not 1 <= max_workers <= MAX_WORKERS or chunk_size < 1:
        raise ValueError(f"线程数须为 1 至 {MAX_WORKERS}，读写块大小必须大于零")
    start = time.monotonic()
    snapshots = {path: _snapshot(path) for path in files}
    previous = _snapshot(archive_path) if os.path.exists(archive_path) else None
    if previous:
        if any(snap[:2] == previous[:2] for snap in snapshots.values()):
            raise ValueError("归档文件不能作为自己的输入")
        if not incremental_mode:
            raise FileExistsError(archive_path)
        with zipfile.ZipFile(archive_path) as existing:
            additions, reused = _plan_entries(snapshots, existing)
    else:
        additions, reused = _plan_entries(snapshots, None)

    if additions:
        fd, temp_path = tempfile.mkstemp(dir=os.path.dirname(archive_path) or ".", suffix=".tmp")
        os.close(fd)
        try:
            if previous:
                shutil.copyfile(archive_path, temp_path)
            algorithm = compression_algorithm.lower()
            level = _normalize_level(algorithm, compression_level)
            with zipfile.ZipFile(temp_path, "a" if previous else "w") as z:
                total = _write_entries(z, additions, snapshots, algorithm, level, max_workers, chunk_size, logger)
                for path, name in additions.items():
                    original = os.path.basename(path)
                    if name != original:
                        z.getinfo(name).comment = b"ALAS:" + original.encode("utf-8")
            with zipfile.ZipFile(temp_path) as z:
                for path in snapshots:
                    name = additions.get(path) or reused[path]
                    if not _entry_matches(z, name, path):
                        raise ValueError(f"归档内容与源文件不符: {path}")
            current = _snapshot(archive_path) if os.path.exists(archive_path) else None
            if current != previous:
                raise ValueError("写入期间目标归档已变化，保留原始文件")
            os.replace(temp_path, archive_path)
        finally:
            if os.path.exists(temp_path):
                os.unlink(temp_path)
        final_size = os.path.getsize(archive_path)
        added = final_size - (previous[2] if previous else 0)
        logger.info(f"已归档 {len(additions)} 个文件到 {archive_path}，归档总大小: {format_size(final_size)}")
        logger.info(f"新增 {format_size(total)} → {format_size(added)}，压缩率: {_ratio(added, total):.1f}% "
                    f"(节省率: {_space_saving(added, total):.1f}%)，耗时: {time.monotonic() - start:.2f}秒")
    elif _snapshot(archive_path) != previous:
        raise ValueError("校验期间目标归档已变化，保留原始文件")

    logger.info("完整性校验通过，开始清理已归档的原始文件")
    for path, before in snapshots.items():
        if _snapshot(path) != before:
            raise ValueError(f"归档期间源文件已变化，保留原始文件: {path}")
        os.remove(path)
    logger.info(f"共删除 {len(snapshots)} 个原始文件")


def create_archive(files: List[str], archive_folder: str, archive_name_format: str, compression_algorithm: str, compression_level: int, archive_mode: str, max_workers: int, chunk_size: int, logger: logging.Logger) -> None:
    """创建归档文件

    Args:
        files: 需要归档的文件路径列表
        archive_folder: 归档文件夹路径
        archive_name_format: 归档文件名格式（可选包含 {date} 占位符，可选包含 .zip 扩展名）
        compression_algorithm: 压缩算法（zstd、lzma 或 bzip2）
        compression_level: 对应算法的压缩等级
        archive_mode: 归档模式（scroll 或 incremental）
        max_workers: 最大工作线程数
        chunk_size: 读取块大小
        logger: 日志记录器
    """
    if not files:
        logger.info("没有文件需要归档")
        return

    if not os.path.exists(archive_folder):
        os.makedirs(archive_folder)
        logger.info(f"创建归档文件夹: {archive_folder}")

    archive_date = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
    incremental_mode = archive_mode == "incremental"

    # 处理文件名
    if incremental_mode:
        # 增量模式：直接使用提供的文件名，不添加日期前缀
        archive_filename = archive_name_format
        # 自动添加 .zip 扩展名（如果缺少）
        if not archive_filename.endswith(".zip"):
            archive_filename += ".zip"
        archive_path = os.path.join(archive_folder, archive_filename)

        if os.path.exists(archive_path):
            logger.info(f"增量模式：追加到现有归档文件: {archive_filename}")
        else:
            logger.info(f"未找到现有归档文件，将创建新归档文件: {archive_filename}")
    else:  # scroll 模式
        # 滚动模式：使用年-月-日作为前缀
        base_name = archive_name_format
        # 处理扩展名
        if not base_name.endswith(".zip"):
            base_name += ".zip"

        # 检查是否包含 {date} 占位符
        if "{date}" in base_name:
            archive_filename = base_name.replace("{date}", archive_date)
        else:
            # 如果不包含 {date} 占位符，在文件名前添加日期前缀
            name_without_ext = base_name.rsplit(".", 1)[0]
            ext = base_name.rsplit(".", 1)[1]
            archive_filename = f"{archive_date}_{name_without_ext}.{ext}"

        archive_path = os.path.join(archive_folder, archive_filename)

        # 处理文件已存在的情况
        counter = 0
        original_filename = archive_filename
        while os.path.exists(archive_path):
            counter += 1
            name_without_ext = original_filename.rsplit(".", 1)[0]
            ext = original_filename.rsplit(".", 1)[1]
            archive_filename = f"{name_without_ext}_{counter}.{ext}"
            archive_path = os.path.join(archive_folder, archive_filename)

        if counter > 0:
            logger.info(f"检测到已有归档文件，将创建: {archive_filename}")
        else:
            logger.info(f"创建新归档文件: {archive_filename}")

    logger.info(f"使用压缩算法: {compression_algorithm.upper()}，压缩等级: {compression_level}")

    try:
        create_archive_generic(files, archive_path, compression_algorithm, compression_level, max_workers, chunk_size, incremental_mode, logger)
    except Exception as e:
        logger.error(f"创建归档文件失败: {e}")
        raise
