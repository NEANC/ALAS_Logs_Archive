#!/usr/bin/env python3
# -_- coding: utf-8 -_-

import bz2
import logging
import lzma
import os
import tempfile
from contextlib import closing
from typing import Iterator
import sys
import zipfile

import zstandard as zstd

from modules.progress_bar import make_byte_bar

# 压缩算法 magic bytes（6 字节足够区分全部格式）
ZSTD_MAGIC = b"\x28\xB5\x2F\xFD"
BZIP2_MAGIC = b"BZh"
XZ_MAGIC = b"\xFD\x37\x7A\x58\x5A\x00"

CHUNK_SIZE = 131072  # 128KB


def _detect_compression_algorithm(magic: bytes) -> str:
    """通过 magic bytes 检测压缩算法"""
    if len(magic) >= 4 and magic[:4] == ZSTD_MAGIC:
        return "zstd"
    if len(magic) >= 3 and magic[:3] == BZIP2_MAGIC:
        return "bzip2"
    if len(magic) >= 6 and magic[:6] == XZ_MAGIC:
        return "lzma"
    return "none"


def decompress_archive(archive_path: str, output_dir: str, logger: logging.Logger) -> None:
    """解压由本工具创建的归档文件

    自动检测压缩算法（zstd/bzip2/lzma）并还原原始文件。
    由于本工具在归档时先压缩再存入ZIP（ZIP_STORED模式），
    直接用常规解压工具提取得到的将是压缩后的乱码数据，
    必须使用本函数才能正确还原。
    全程分块解压，完整读取条目后再替换目标文件。
    包含 Zip Slip 路径穿越防护。

    Args:
        archive_path: 归档文件路径（ZIP文件）
        output_dir: 解压输出目录
        logger: 日志记录器
    """
    if not os.path.exists(archive_path):
        logger.critical(f"归档文件不存在: {archive_path}")
        sys.exit(1)

    if not zipfile.is_zipfile(archive_path):
        logger.critical(f"文件不是有效的ZIP归档: {archive_path}")
        sys.exit(1)

    if not os.path.exists(output_dir):
        os.makedirs(output_dir)

    real_output_dir = os.path.realpath(output_dir)

    with zipfile.ZipFile(archive_path, "r") as zipf:
        entries = [info for info in zipf.infolist() if not info.filename.endswith("/")]
        total_entries = len(entries)
        total_bytes = sum(info.file_size for info in entries)
        logger.info(f"归档中共有 {total_entries} 个文件（{total_bytes:,} bytes），开始解压")

        extracted_count = skipped_count = 0
        with closing(make_byte_bar(total_bytes, desc="正在解压: ")) as pbar:
            for info in entries:
                output_path = os.path.join(output_dir, info.filename)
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
                    _decompress_entry_streaming(zipf, info, output_path, logger)
                    extracted_count += 1
                pbar.update(info.file_size)
                pbar.set_description(f"正在解压 ({os.path.basename(info.filename)})", refresh=False)

    logger.info(f"解压完成，共 {extracted_count} 个文件，输出到: {output_dir}")
    if skipped_count:
        logger.warning(f"共跳过 {skipped_count} 个异常文件")


def iter_entry(zipf: zipfile.ZipFile, info: zipfile.ZipInfo, *, allow_raw: bool = True) -> Iterator[bytes]:
    """解码单个条目，检查 ZIP 校验和以及内部压缩流的结束位置。"""
    with zipf.open(info) as src:
        chunk = src.read(6)
        algo = _detect_compression_algorithm(chunk)
        if algo == "none":
            if not allow_raw:
                raise ValueError(f"未知压缩格式: {info.filename}")
            while chunk:
                yield chunk
                chunk = src.read(CHUNK_SIZE)
            return

        if algo == "zstd":
            decoder = zstd.ZstdDecompressor().decompressobj()
            # 按 RFC 8878 §3.1.1.2 每次只解一个块，保留 decompressobj 的帧尾检查。
            frame_header = chunk + src.read(zstd.frame_header_size(chunk) - len(chunk))
            decoder.decompress(frame_header)
            while len(block_header := src.read(3)) == 3:
                flags = int.from_bytes(block_header, "little")
                # RLE 块只保存一个字节，其余块的长度在高 21 位。
                size = 1 if (flags >> 1) & 3 == 1 else flags >> 3
                if size > CHUNK_SIZE:
                    raise ValueError(f"Zstandard 数据块过大: {info.filename}")
                last = flags & 1
                if last and zstd.get_frame_parameters(frame_header).has_checksum:
                    size += 4
                data = decoder.decompress(block_header + src.read(size))
                if data:
                    yield data
                if last:
                    break
            chunk = src.read(1)
        else:
            decoder = bz2.BZ2Decompressor() if algo == "bzip2" else lzma.LZMADecompressor()
            while not decoder.eof and (chunk or not decoder.needs_input):
                data = decoder.decompress(chunk, max_length=CHUNK_SIZE)
                if data:
                    yield data
                chunk = src.read(CHUNK_SIZE) if decoder.eof or decoder.needs_input else b""

        if not decoder.eof or decoder.unused_data or chunk:
            raise ValueError(f"压缩流截断或存在多余数据: {info.filename}")


def _decompress_entry_streaming(zipf: zipfile.ZipFile, info: zipfile.ZipInfo,
                                output_path: str, logger: logging.Logger) -> None:
    """先在输出目录写入临时文件，成功后再原子替换原文件。"""
    logger.debug(f"正在解压 {info.filename} 到 {output_path}")
    fd, temp_path = tempfile.mkstemp(dir=os.path.dirname(output_path))
    try:
        with os.fdopen(fd, "wb") as dst:
            for data in iter_entry(zipf, info):
                dst.write(data)
        os.replace(temp_path, output_path)
    finally:
        if os.path.exists(temp_path):
            os.unlink(temp_path)
