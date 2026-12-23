"""原生 ZIP 日志条目的编码、受限解码和压缩数据复用。"""

import bz2
import lzma
import struct
import sys
import time
from itertools import chain
from zlib import crc32

import zstandard

if sys.version_info >= (3, 14):
    import zipfile
    from compression import zstd
else:
    from backports import zstd
    from backports.zstd import zipfile


CHUNK_SIZE = 128 * 1024
METHODS = {"zstd": 93, "bzip2": 12, "lzma": 14}
ALGORITHMS = {method: name for name, method in METHODS.items()}


def _compressor(algorithm, level, size):
    """按 ZIP 规范生成压缩器及可选的 LZMA 属性头。"""
    if algorithm == "zstd":
        return zstandard.ZstdCompressor(level=level, write_checksum=True).compressobj(size), b""
    if algorithm == "bzip2":
        return bz2.BZ2Compressor(level), b""
    if algorithm != "lzma":
        raise ValueError(f"不支持的压缩算法: {algorithm}")
    preset = level % 10 | (lzma.PRESET_EXTREME if level > 9 else 0)
    settings = {"id": lzma.FILTER_LZMA1, "preset": preset}
    props = lzma._encode_filter_properties(settings)
    coder = lzma.LZMACompressor(lzma.FORMAT_RAW, filters=[settings])
    return coder, struct.pack("<BBH", 9, 4, len(props)) + props


def compress_bytes(data, algorithm, level):
    """在工作线程中一次压缩小文件，保留 Zstandard 内容长度。"""
    coder, header = _compressor(algorithm, level, len(data))
    return header + coder.compress(data) + coder.flush()


def raw_chunks(zf, info):
    """先由 ZIP 读取器检查名称和重叠边界，再限长读取压缩载荷。"""
    with zf.open(info) as stream:
        remaining = info.compress_size
        while remaining:
            # ZipExtFile 的解压缓冲可能远大于请求长度，直接读取校验过的载荷区间。
            block = stream._fileobj.read(min(remaining, CHUNK_SIZE))
            if not block:
                raise zipfile.BadZipFile(f"压缩数据截断: {info.filename}")
            remaining -= len(block)
            yield block


def decode_blocks(blocks, decoder):
    """限制每次解码输出，并在用尽全部输入后验证唯一完整压缩流。"""
    for block in blocks:
        if decoder.eof:
            raise ValueError("压缩流存在多余数据")
        while True:
            try:
                data = decoder.decompress(block, max_length=CHUNK_SIZE)
            except (zstd.ZstdError, lzma.LZMAError, OSError) as exc:
                raise zipfile.BadZipFile("条目压缩数据损坏") from exc
            if data:
                yield data
            if decoder.eof or decoder.needs_input:
                break
            block = b""
    if not decoder.eof or decoder.unused_data:
        raise ValueError("压缩流截断或存在多余数据")


def native_chunks(zf, info):
    """直接解码原生条目一次，检查明文长度、流结束及 ZIP CRC。"""
    blocks = raw_chunks(zf, info)
    if info.compress_type == 93:
        decoder = zstd.ZstdDecompressor()
    elif info.compress_type == 12:
        decoder = bz2.BZ2Decompressor()
    else:
        first = next(blocks, b"")
        if len(first) < 9 or first[2:4] != b"\x05\x00":
            raise zipfile.BadZipFile("ZIP LZMA 属性头损坏")
        properties = lzma._decode_filter_properties(lzma.FILTER_LZMA1, first[4:9])
        decoder = lzma.LZMADecompressor(lzma.FORMAT_RAW, filters=[properties])
        blocks = chain([first[9:]], blocks)
    size = checksum = 0
    for data in decode_blocks(blocks, decoder):
        size += len(data)
        if size > info.file_size:
            raise zipfile.BadZipFile(f"条目长度异常: {info.filename}")
        checksum = crc32(data, checksum)
        yield data
    if (size, checksum) != (info.file_size, info.CRC):
        raise zipfile.BadZipFile(f"条目长度或 CRC 校验失败: {info.filename}")


def register(zf, info):
    """登记手工写入或从断点恢复的条目，由 zipfile 统一生成中央目录。"""
    zf._didModify = True
    zf.filelist.append(info)
    zf.NameToInfo[info.filename] = info
    zf.start_dir = zf.fp.tell()


def member_info(name, stamp, comment, source):
    """从原条目继承文件属性，压缩方法和 ZIP64 信息由新载荷决定。"""
    info = zipfile.ZipInfo(name, stamp)
    info.comment = comment
    if source is None:
        info.external_attr = 0o600 << 16
    else:
        info.create_system = source.create_system
        info.internal_attr = source.internal_attr
        info.external_attr = source.external_attr
    return info


def write_member(zf, name, algorithm, level, chunks, comment=b"", *, encoded=None, source=None):
    """写原始压缩载荷或流式编码明文，回填本地头后才登记完整条目。"""
    fp = zf.fp
    fp.seek(zf.start_dir)
    stamp = source.date_time if source is not None else time.localtime()[:6]
    info = member_info(name, stamp, comment, source)
    info.compress_type = METHODS[algorithm]
    info.flag_bits = 2 if algorithm == "lzma" else 0
    info.header_offset = fp.tell()
    info.CRC = 0
    if encoded is not None:
        info.file_size, info.CRC = encoded
    zip64 = encoded is None or info.file_size * 1.05 > zipfile.ZIP64_LIMIT
    fp.write(info.FileHeader(zip64))
    start = fp.tell()
    if encoded is not None:
        for block in chunks:
            fp.write(block)
    else:
        coder, header = _compressor(algorithm, level, -1)
        fp.write(header)
        for block in chunks:
            info.file_size += len(block)
            info.CRC = crc32(block, info.CRC)
            fp.write(coder.compress(block))
        fp.write(coder.flush())
    end = fp.tell()
    info.compress_size = end - start
    if not zip64 and info.compress_size > zipfile.ZIP64_LIMIT:
        raise ValueError("压缩数据超过 ZIP32 范围")
    fp.seek(info.header_offset)
    fp.write(info.FileHeader(zip64))
    fp.seek(end)
    register(zf, info)
    return info
