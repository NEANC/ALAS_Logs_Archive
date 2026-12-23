"""一次归档的确定性输入顺序、版本映射和逐条内容校验。"""

import hashlib
from dataclasses import dataclass
from itertools import zip_longest
from pathlib import Path

from modules.archive_journal import digest_json
from modules.archive_safety import snapshot
from modules.archive_scan import inspect_archive, logical_name
from modules.native_zip import ALGORITHMS, CHUNK_SIZE, METHODS, zipfile
from modules.zip_decompress import iter_entry, restore_key, restored_from


@dataclass
class Entry:
    """保留源条目对象，重复名称不能通过字符串重新查找。"""

    path: Path
    zf: object = None
    info: object = None
    target: str = ""
    comment: bytes = b""
    reused: bool = False
    digest: str = ""

    def chunks(self):
        """按需读取明文，不在磁盘中转旧包内容。"""
        if self.info is not None:
            yield from iter_entry(self.zf, self.info, allow_raw=False)
        else:
            with self.path.open("rb") as src:
                yield from iter(lambda: src.read(CHUNK_SIZE), b"")

    def checksum(self):
        """仅对同名比对候选提前计算明文摘要。"""
        if not self.digest:
            h = hashlib.sha256()
            for block in self.chunks():
                h.update(block)
            self.digest = h.hexdigest()
        return self.digest

    def method(self, algorithm):
        """复用原生条目时保持原压缩算法。"""
        if self.info and self.info.compress_type in ALGORITHMS:
            return self.info.compress_type
        return METHODS[algorithm]


def _restored_origin(entry, main, index, originals):
    """索引只提供来源提示，还需同时验证两端文件身份及原始内容。"""
    record = index["restored"].get(restore_key(entry.path))
    if (restored_from(record, main.name) and record["entry"] in originals
            and record.get("archive_snapshot") == list(snapshot(main))
            and record.get("snapshot") == list(snapshot(entry.path))
            and record.get("sha256") == entry.checksum()):
        return originals[record["entry"]]
    return None


def plan_entries(stack, main, sides, logs, index):
    """先固定主包原有顺序，再按输入顺序为附包及新日志分配唯一名称。"""
    previous, legacy_count = None, 0
    plan, versions, originals = [], {}, {}
    if main.exists():
        zf = stack.enter_context(zipfile.ZipFile(main))
        previous, infos, legacy_count = inspect_archive(zf)
        for info in infos:
            entry = Entry(main, zf, info, info.filename, info.comment)
            plan.append(entry)
            versions.setdefault(logical_name(info), []).append(entry)
            originals[info.filename] = entry

    incoming = []
    history = {logical_name(e.info) for e in plan[:legacy_count]} if sides else set()
    for side in sides:
        zf = stack.enter_context(zipfile.ZipFile(side))
        meta, infos, _ = inspect_archive(zf)
        if meta:
            raise ValueError(f"附包不是历史存档: {side}")
        for info in infos:
            name = logical_name(info)
            if name not in history:
                raise ValueError(f"附包与主包历史清单不符: {side}")
            incoming.append((name, Entry(side, zf, info, comment=info.comment)))
    incoming.extend((path.name, Entry(path)) for path in logs)
    reserved = {name.casefold() for name, _ in incoming}
    used = {name.casefold() for name in originals}
    for name, entry in incoming:
        if name.casefold() == "__alas__":
            raise ValueError("日志名称与 ZIP 内部元数据目录冲突")
        candidates = versions.get(name, [])
        if entry.info is None:
            hint = _restored_origin(entry, main, index, originals)
            candidates = [c for c in (hint, originals.get(name)) if c is not None] + candidates
        for candidate in candidates:
            if candidate.checksum() == entry.checksum():
                entry.reused, entry.target = True, candidate.target
                break
        if not entry.reused:
            target = name
            number = 0
            while target.casefold() in used or (number and target.casefold() in reserved):
                number += 1
                target = f"{Path(name).stem}_{number}{Path(name).suffix}"
            if target != name:
                entry.comment = b"ALAS:" + name.encode("utf8")
            entry.target = target
            used.add(target.casefold())
            versions.setdefault(name, []).append(entry)
        plan.append(entry)
    return plan, previous, legacy_count


def plan_digest(entries):
    """将源条目身份、自动编号和复用结果绑定到同一个断点。"""
    return digest_json([[e.path.name, e.info.header_offset if e.info else None,
                         e.target, e.comment.hex(), e.reused] for e in entries])


def _fixed_blocks(chunks, digest):
    """消除两种解码器输出块大小的差异，使比对严格逐字节进行。"""
    buf = bytearray()
    for data in chunks:
        digest.update(data)
        buf.extend(data)
        if len(buf) >= CHUNK_SIZE:
            yield bytes(buf[:CHUNK_SIZE])
            del buf[:CHUNK_SIZE]
    if buf:
        yield bytes(buf)


def verify_contents(path, plan, meta, *, only_reused=False):
    """重新打开成品，逐一核验全部输入，包括跳过写入的重复版本。"""
    with zipfile.ZipFile(path) as result:
        actual, infos, _ = inspect_archive(result)
        if actual != meta or [i.filename for i in infos] != [e.target for e in plan if not e.reused]:
            raise ValueError("成品清单或元数据不一致")
        for entry in plan:
            if only_reused and not entry.reused:
                continue
            info = result.getinfo(entry.target)
            if not entry.reused and info.comment != entry.comment:
                raise ValueError(f"原始文件名记录不一致: {entry.target}")
            left, right = hashlib.sha256(), hashlib.sha256()
            expected = _fixed_blocks(entry.chunks(), left)
            output = _fixed_blocks(iter_entry(result, info, allow_raw=False), right)
            if (any(a != b for a, b in zip_longest(expected, output))
                    or left.digest() != right.digest()
                    or entry.digest and entry.digest != left.hexdigest()):
                raise ValueError(f"归档内容与源文件不符: {entry.path} / {entry.target}")
            entry.digest = left.hexdigest()
