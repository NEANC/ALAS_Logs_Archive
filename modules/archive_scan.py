"""只读识别历史 ZIP，并按历史原名为重复附包确定归属。"""

import re
import stat
from datetime import date, datetime
from os.path import normcase
from pathlib import Path

from modules import archive_metadata as am
from modules.archive_safety import snapshot
from modules.native_zip import ALGORITHMS, zipfile
from modules.zip_decompress import _detect_compression_algorithm, iter_entry

_DATE = r"[0-9]{4}-[0-9]{2}-[0-9]{2}"
_SIDE = re.compile(rf"重复文件_(.+)_({_DATE}_[0-9]{{2}}-[0-9]{{2}}-[0-9]{{2}})\.zip")


def _safe(name):
    """限制为 Windows 和 POSIX 下均可直接使用的平面文件名。"""
    return (bool(name) and not name.endswith((" ", ".")) and name.casefold() != "__alas__"
            and not re.search(r'[\x00-\x1f\\/:*?"<>|]', name)
            and not re.match(r"(?i)(con|conin\$|conout\$|prn|aux|nul|(?:com|lpt)[1-9¹²³]) *(?:\.|$)", name))


def logical_name(info):
    """仅采用合法的 UTF-8 原名注释。"""
    if info.comment.startswith(b"ALAS:"):
        try:
            name = info.comment[5:].decode("utf-8")
        except UnicodeDecodeError:
            return info.filename
        if _safe(name):
            return name
    return info.filename


def _check_meta(meta):
    """校验首标记中可独立判断的模式、数量和摘要格式。"""
    count = meta.get("legacy_entry_count")
    total = meta.get("file_count")
    digest = meta.get("legacy_manifest_sha256")
    if (meta.get("archive_mode") not in ("incremental", "scroll")
            or type(total) is not int or total <= 0 or type(count) is not int or not 0 <= count <= total
            or not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest)):
        raise ValueError("无效的存档元数据")
    return count


def inspect_archive(zf):
    """检查中央目录、旧条目压缩标识和原生包历史摘要。"""
    meta = am.read_metadata(zf)
    entries = zf.infolist()
    infos = entries[1:] if meta else entries
    if not infos:
        raise ValueError("存档缺少日志")
    seen = set()
    for info in entries:
        name = info.filename
        kind = stat.S_IFMT(info.external_attr >> 16)
        if (info.orig_filename != name or info.flag_bits & 1 or kind not in (0, stat.S_IFREG)
                or info.external_attr & 16 or name.casefold() in seen):
            raise ValueError(f"存档条目不安全或存在歧义: {name}")
        seen.add(name.casefold())
    for info in infos:
        if not _safe(info.filename):
            raise ValueError(f"不安全的日志名: {info.filename}")
        if meta:
            if info.compress_type not in ALGORITHMS:
                raise ValueError("不支持的原生日志方法")
        else:
            if info.compress_type not in (0, 8):
                raise ValueError("不支持的历史日志方法")
            with zf.open(info) as stream:
                magic = stream.read(6)
            if len(magic) < 6 or _detect_compression_algorithm(magic) == "none":
                raise ValueError(f"未知历史日志格式: {info.filename}")
    if not meta:
        return None, infos, len(infos)
    count = _check_meta(meta)
    if (entries[0].header_offset != 0 or meta["file_count"] != len(infos)
            or meta["legacy_manifest_sha256"] != am.manifest_digest(infos[:count])):
        raise ValueError("存档日志数量或历史清单不符")
    return meta, infos, count


def side_name(name):
    """从右端校验附包时间戳并还原主包名。"""
    match = _SIDE.fullmatch(name[:-4] + ".zip") if normcase(name).endswith(".zip") else None
    if match and _safe(match[1]):
        try:
            datetime.strptime(match[2], "%Y-%m-%d_%H-%M-%S")
        except ValueError:
            return None
        return match[1] + ".zip"
    return None


def _candidates(paths, name_format):
    """按创建时的命名规则匹配增量主包及带可选序号的滚动包。"""
    stem = name_format[:-4] if normcase(name_format).endswith(".zip") else name_format
    template = stem if "{date}" in stem else "{date}_" + stem
    parts = [re.escape(normcase(part)) for part in template.split("{date}")]
    pattern = parts[0] + rf"(?P<date>{_DATE})" + "(?P=date)".join(parts[1:])
    scroll = re.compile(pattern + r"(?:_[1-9][0-9]*)?\.zip")
    for path in paths:
        if normcase(path.name) == normcase(stem) + ".zip":
            yield path, "incremental"
        elif match := scroll.fullmatch(normcase(path.name)):
            try:
                date.fromisoformat(match["date"])
            except ValueError:
                continue
            yield path, "scroll"


def _history(path, *, side=False):
    """读取历史清单，附包入队前独立验证全部内层压缩流。"""
    if path.is_symlink():
        raise ValueError("不处理链接存档")
    with zipfile.ZipFile(path) as zf:
        entries = zf.infolist()
        if not side and entries and all(
                i.compress_type in ALGORITHMS and i.filename != am.META_NAME for i in entries):
            return None, None
        meta, infos, count = inspect_archive(zf)
        if side:
            if meta:
                raise ValueError("附包不是历史格式")
            for info in infos:
                for _ in iter_entry(zf, info, allow_raw=False):
                    pass
        return meta, {logical_name(info) for info in infos[:count]}


def scan(folder: Path, name_format: str, index: dict, logger, exclude=(), *, outcomes=None):
    """收集转换和合并工作，按包隔离异常，仅更新内存索引。"""
    jobs, errors, histories = {}, [], {}
    if outcomes is None:
        outcomes = {}
    records = index["archives"]
    paths = {p.name: p for p in folder.iterdir() if normcase(p.name).endswith(".zip")}
    candidates = dict(_candidates(paths.values(), name_format))
    excluded = {normcase(name) for name in exclude}
    for name in records.keys() - paths.keys():
        if normcase(name) not in excluded:
            del records[name]
    sides = []
    for name, path in paths.items():
        if path in candidates or normcase(name) in excluded:
            continue
        original = side_name(normcase(name))
        if original and original not in excluded:
            outcomes.setdefault(path, "跳过")
            if folder / original not in candidates and (folder / original).exists():
                logger.warning(f"原主包不属于本次归档范围，保留附包: {name}")
                continue
            sides.append((normcase(name).rsplit("_", 2)[1:], name, original, path))

    uncertain = False
    for path, mode in candidates.items():
        name = path.name
        if normcase(name) in excluded:
            uncertain = True
            continue
        outcomes.setdefault(path, "跳过")
        try:
            record = records.get(name)
            if not sides and isinstance(record, dict) and record.get("snapshot") == list(snapshot(path)):
                continue
            records.pop(name, None)
            if not sides and path.is_symlink():
                raise ValueError("不处理链接存档")
            meta = None if sides else am.read_marker(path)
            if meta:
                _check_meta(meta)
                if not zipfile.is_zipfile(path):
                    raise ValueError("ZIP 中央目录结束记录缺失")
            else:
                meta, names = _history(path)
                if names is None:
                    logger.warning(f"跳过无本工具标记的原生 ZIP: {name}")
                    uncertain = True
                    continue
            if meta:
                records[name] = am.index_record(path, meta)
            else:
                jobs[path] = (mode, [])
            if sides:
                histories[normcase(name)] = (path, names)
        except Exception as exc:
            outcomes[path] = "失败"
            errors.append(ValueError(f"{name}: {exc}"))
            uncertain = True

    for _, name, original, path in sorted(sides):
        try:
            _, names = _history(path, side=True)
        except Exception as exc:
            outcomes[path] = "失败"
            errors.append(ValueError(f"{name}: {exc}"))
            continue
        if original in histories and names <= histories[original][1]:
            main = histories[original][0]
        else:
            matches = [candidate for candidate, history in histories.values() if names <= history]
            if uncertain or len(matches) != 1:
                logger.warning(f"无法唯一确认归属，保留附包: {name}")
                continue
            main = matches[0]
        if main not in jobs:
            jobs[main] = (records[main.name]["archive_mode"], [])
        jobs[main][1].append(path)
    return jobs, errors
