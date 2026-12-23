"""日志归档、历史转换和发布恢复。"""

import hashlib
import os
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import datetime, timedelta
from os.path import normcase
from pathlib import Path
from time import perf_counter
from uuid import uuid4
from zlib import crc32

from modules.archive_entries import plan_digest, plan_entries, verify_contents
from modules.archive_journal import (
    DATA_START, Journal, checkpoint, child, file_hash, finish_metadata, open_writer, recover_prefix,
)
from modules.archive_metadata import build_metadata, index_record, load_index, read_marker, save_index
from modules.archive_safety import directory_lock, safe_remove, snapshot as _snapshot
from modules.archive_scan import inspect_archive, scan, side_name
from modules.native_zip import ALGORITHMS, compress_bytes, raw_chunks, write_member, zipfile
from modules.progress_bar import make_byte_bar
from modules.zip_decompress import restore_key

LEVEL_RANGES = {"zstd": (1, 22), "bzip2": (1, 9), "lzma": (0, 19)}
MAX_WORKERS = 32
LARGE_FILE_THRESHOLD = 256 * 1024 * 1024


def _normalize_level(algorithm, level):
    """保留各压缩器原有的等级区间。"""
    lo, hi = LEVEL_RANGES[algorithm.lower()]
    return max(lo, min(hi, level))


def format_size(size_bytes: int) -> str:
    """格式化进度及结果中的数据大小。"""
    for unit in ["B", "KB", "MB", "GB", "TB"]:
        if size_bytes < 1024:
            return f"{size_bytes:.2f} {unit}"
        size_bytes /= 1024.0
    return f"{size_bytes:.2f} PB"


def read_file_fully(file_path, chunk_size, expected_size=None):
    """按排队时的大小限制读取，避免日志增长后超出线程输入预算。"""
    with open(file_path, "rb") as stream:
        data = stream.read(expected_size)
        if expected_size is not None and (len(data) != expected_size or stream.read(1)):
            raise ValueError(f"读取期间日志大小已变化: {file_path}")
        return data


def compress_file(file_path, compression_algorithm, compression_level, chunk_size, expected_size=None):
    """并行生成小文件 ZIP 载荷，同时返回明文大小和 CRC。"""
    data = read_file_fully(file_path, chunk_size, expected_size)
    algorithm = compression_algorithm.lower()
    if algorithm not in LEVEL_RANGES:
        raise ValueError(f"不支持的压缩算法: {algorithm}")
    payload = compress_bytes(data, algorithm, _normalize_level(algorithm, compression_level))
    return os.path.basename(file_path), payload, len(data), crc32(data)


def _ordered_entries(plan, task, workers, chunk_size):
    """线程只预压小日志，按固定输入顺序限量收取结果。"""
    count = min(workers, max(1, len(task["logs"])))
    limit = LARGE_FILE_THRESHOLD // count
    remaining = iter(plan[task["processed"]:])
    pending = deque()
    with ThreadPoolExecutor(max_workers=count) as pool:
        while True:
            while len(pending) < count:
                entry = next(remaining, None)
                if entry is None:
                    break
                job = None
                if not entry.reused and not entry.info:
                    size = task["logs"][entry.path.name]["snapshot"][2]
                    if size <= limit:
                        job = pool.submit(compress_file, entry.path, task["algorithm"], task["level"],
                                          chunk_size, size)
                pending.append((entry, job))
            if not pending:
                return
            entry, job = pending.popleft()
            yield entry, job.result() if job else None
            del job


def _put(zf, entry, task, packed):
    """直接复制原生载荷，旧压缩流和超大明文则逐块转换。"""
    algorithm, level = task["algorithm"], task["level"]
    encoded = None
    if packed is not None:
        _, data, size, crc = packed
        chunks, encoded = (data,), (size, crc)
    elif entry.info and entry.info.compress_type in ALGORITHMS:
        algorithm = ALGORITHMS[entry.info.compress_type]
        chunks = raw_chunks(entry.zf, entry.info)
        encoded = entry.info.file_size, entry.info.CRC
    else:
        chunks = entry.chunks()
    write_member(zf, entry.target, algorithm, level, chunks, entry.comment, encoded=encoded, source=entry.info)


def _metadata(zf, task, plan, main, previous, legacy_count):
    """按实际写入结果统计本批变更，历史范围只在首次转换时建立。"""
    migrated = previous is None and task["before"] is not None
    new = [e for e in plan if e.path != main and not e.reused]
    operation = "migrate" if migrated else ("append" if previous else "create")
    if task["sides"]:
        operation += "_merge"
    batch = dict(operation=operation, algorithm=task["algorithm"], level=task["level"],
                 added_files=len(new), added_original_bytes=sum(zf.getinfo(e.target).file_size for e in new),
                 merged_archives=len(task["sides"]), deduplicated_files=sum(e.reused for e in plan),
                 renamed_files=sum(e.comment.startswith(b"ALAS:") for e in new))
    return build_metadata(zf.infolist()[1:], task["mode"], previous, legacy_count, migrated,
                          batch, task["started_at"])


def _write_archive(temp, main, task, journal, plan, previous, legacy_count, workers, chunk_size, logger):
    """一次写完主包、附包和日志，只有历史转换与合并逐条提交。"""
    durable = bool(task["sides"] or (task["before"] and previous is None))
    signature = plan_digest(plan)
    if "plan" in task and task["plan"] != signature:
        raise ValueError("输入映射已变化，拒绝沿用迁移断点")
    if "plan" not in task or not temp.exists():
        if "plan" in task:
            logger.warning(f"{main.name} 的迁移临时文件缺失，按已核对的原计划重建")
        with temp.open("xb") as fp:
            task["temp_id"] = list(_snapshot(fp.fileno())[:2])
        task.update(plan=signature, offset=DATA_START, processed=0, written=0,
                    prefix_digest=hashlib.sha256().hexdigest())
        if durable:
            journal.save(task, "converting")
    with temp.open("r+b") as fp:
        if list(_snapshot(fp.fileno())[:2]) != task["temp_id"]:
            raise ValueError("临时 ZIP 已被替换")
        members = [(e.target, e.comment, e.method(task["algorithm"]), e.info)
                   for e in plan[:task["processed"]] if not e.reused]
        try:
            digest, infos = recover_prefix(fp, task, members)
        except ValueError as exc:
            logger.warning(f"{main.name} 断点损坏，仅重新转换此包: {exc}")
            task.update(processed=0, written=0, offset=DATA_START,
                        prefix_digest=hashlib.sha256().hexdigest())
            journal.save(task, "converting")
            fp.seek(0)
            fp.truncate()
            digest, infos = hashlib.sha256(), []
        size = sum(e.info.file_size if e.info else task["logs"][e.path.name]["snapshot"][2]
                   for e in plan[task["processed"]:])
        with open_writer(fp, infos) as zf, make_byte_bar(size, desc=f"归档 {main.name}") as bar:
            if task["before"]:
                zf.comment = plan[0].zf.comment
            items = _ordered_entries(plan, task, workers, chunk_size)
            for number, (entry, packed) in enumerate(items, task["processed"] + 1):
                bar.set_description(f"归档 {main.name} ({number}/{len(plan)})", refresh=False)
                if not entry.reused:
                    _put(zf, entry, task, packed)
                del packed
                if durable:
                    checkpoint(zf, task, journal, digest, number)
                bar.update(entry.info.file_size if entry.info else task["logs"][entry.path.name]["snapshot"][2])
            if durable:
                journal.save(task, "verifying")
            meta = _metadata(zf, task, plan, main, previous, legacy_count)
            finish_metadata(zf, meta)
        fp.flush()
        os.fsync(fp.fileno())
    return meta


def _state(path):
    """快照使用 JSON 可无损往返的整数列表。"""
    return list(_snapshot(path)) if path.exists() else None


def _start(main, mode, sides, logs, root, algorithm, level):
    """冻结本批来源，恢复时不重新选择源目录和清理对象。"""
    if main.is_symlink() or main.suffix.lower() != ".zip":
        raise ValueError(f"归档路径无效: {main}")
    before = _state(main)
    records = {}
    for path in sorted(logs, key=lambda p: p.name):
        if path.parent != root or path.is_symlink() or not path.is_file():
            raise ValueError(f"无效的日志来源: {path}")
        state = _state(path)
        if before and before[:2] == state[:2]:
            raise ValueError("归档文件不能作为自己的输入")
        records[path.name] = {"snapshot": state}
    return dict(target=main.name, transaction_id=uuid4().hex, mode=mode, algorithm=algorithm,
                legacy_decode_version=2,
                level=level, before=before, started_at=datetime.now().astimezone().isoformat(),
                root=restore_key(root) if records else None, logs=records,
                sides={p.name: {"snapshot": _state(p)} for p in sides}, stage="new")


def _check_sources(main, task, sides, logs):
    """发布之前再次核对所有输入，拒绝覆盖外部更改。"""
    if _state(main) != task["before"]:
        raise ValueError(f"目标归档已变化: {main}")
    for paths, records in ((sides, task["sides"]), (logs, task["logs"])):
        for path in paths:
            if _state(path) != records[path.name]["snapshot"]:
                raise ValueError(f"来源文件已变化: {path}")


def _prepare(main, temp, task, journal, sides, logs, index, workers, chunk_size, logger):
    """生成、回读及核对成品，在原子发布前持久化全部清理依据。"""
    _check_sources(main, task, sides, logs)
    if "origins" not in task:
        hints = index["restored"]
        task["origins"] = {key: hints[key] for key in map(restore_key, logs) if key in hints}
    with ExitStack() as stack:
        plan, previous, count = plan_entries(stack, main, sides, logs, {"restored": task["origins"]})
        if previous and previous["archive_mode"] != task["mode"]:
            raise ValueError(f"归档模式与目标不符: {main}")
        write = not previous or any(not e.reused and e.path != main for e in plan)
        if write:
            meta = _write_archive(temp, main, task, journal, plan, previous, count, workers, chunk_size, logger)
        else:
            meta = previous
        result = temp if write else main
        task.update(verified_sha256=file_hash(result), verified_archive_bytes=result.stat().st_size,
                    replace=write)
        for side in sides:
            task["sides"][side.name]["sha256"] = file_hash(side)
        if write:
            verify_contents(temp, plan, meta)
        else:
            # 全重复时只复核相关条目，不重新复制历史整包。
            verify_contents(main, plan, previous, only_reused=True)
        for entry in plan:
            if entry.info is None:
                task["logs"][entry.path.name]["sha256"] = entry.digest
    if not _verified(result, task):
        raise ValueError(f"校验期间归档发生变化: {result}")
    _check_sources(main, task, sides, logs)
    journal.save(task, "ready")


def _verified(path, task):
    """仅返回在完整摘要校验前后保持一致的文件快照。"""
    state = _state(path)
    if (state and state[2] == task["verified_archive_bytes"]
            and file_hash(path) == task["verified_sha256"] and _state(path) == state):
        return state
    return None


def _publish(main, temp, task, journal, resumed):
    """识别已发布版本，替换前先验临时包，再核对目标是否变化。"""
    published = _verified(main, task) if resumed else None
    if task["replace"] and not published:
        verified = _verified(temp, task)
        if not verified or verified[:2] != task["temp_id"]:
            raise ValueError(f"待发布归档已变化: {temp}")
        if _state(main) != task["before"]:
            raise ValueError(f"目标归档已变化，停止发布: {main}")
        if task["before"] is not None:
            os.replace(temp, main)
        elif os.name == "nt":
            os.rename(temp, main)
        else:
            os.link(temp, main)
            temp.unlink()
    published = published or _verified(main, task)
    if not published:
        raise ValueError(f"发布结果与预期不一致: {main}")
    task["published"] = published
    journal.save(task, "published")


def _complete(main, task, journal, sides, logs, index, logger, started):
    """只处理冻结的待删文件，清理中断后跳过已删除项。"""
    if _state(main) != task["published"]:
        raise ValueError(f"正式主包已被替换，停止清理: {main}")
    with zipfile.ZipFile(main) as archive:
        meta, _, _ = inspect_archive(archive)
        if not meta:
            raise ValueError(f"正式主包缺少元数据: {main}")
    changed = set()
    if task["stage"] != "indexing":
        journal.save(task, "cleaning")
        for paths, records in ((sides, task["sides"]), (logs, task["logs"])):
            for path in paths:
                record = records[path.name]
                if path.exists():
                    if (_state(main) != task["published"] or path.samefile(main)
                            or not record.get("sha256")):
                        raise ValueError(f"主包或清理对象异常，保留 {path}")
                    if paths is sides and "legacy_decode_version" not in task:
                        # 单层解码的旧成品不能证明附包明文已写入，交给随后的扫描重新比对。
                        if _state(path) != record["snapshot"] or file_hash(path) != record["sha256"]:
                            changed.add(path)
                        logger.info(f"保留旧事务的附包，待按明文重新核对: {path.name}")
                        continue
                    try:
                        safe_remove(path, tuple(record["snapshot"]), record["sha256"],
                                    published=(main, tuple(task["published"])))
                    except ValueError:
                        logger.warning(f"清理时发现新版本，留待下次归档: {path}")
                        changed.add(path)
                        continue
                if paths is logs:
                    index["restored"].pop(restore_key(path), None)
                else:
                    index["archives"].pop(path.name, None)
                    logger.info(f"已合并附包 {path.name} 至 {main.name}")
        journal.save(task, "indexing")
    index["archives"][main.name] = index_record(main, meta)
    size = format_size(task["verified_archive_bytes"])
    if task["before"]:
        size = f"{format_size(task['before'][2])} → {size}"
    logger.info(f"已确认 {main.name}，共 {meta['file_count']} 个日志，"
                f"原始大小 {format_size(meta['original_bytes'])}，归档大小 {size}，"
                f"本次耗时 {perf_counter() - started:.2f} 秒")

    return changed


def _discard_temporary(temp, task):
    """仅清除当前事务创建的临时件，已校验的成品还需核对摘要。"""
    if temp.exists():
        state = _snapshot(temp)
        if list(state[:2]) != task.get("temp_id"):
            raise ValueError("迁移临时文件已被替换")
        safe_remove(temp, state, task.get("verified_sha256") if task["stage"] == "ready" else None)


def _execute(folder, root, task, journal, index, workers, chunk_size, logger):
    """按实际落盘状态恢复单个主包，避免发布后回头查找已被替换的旧主包。"""
    started = perf_counter()
    main = child(folder, task["target"])
    if task["root"] is not None and (root is None or task["root"] != restore_key(root)):
        raise ValueError("目标日志目录与未完成任务不符，保留所有关联文件")
    temp = child(folder, f".{task['transaction_id']}.migration.tmp")
    sides = [child(folder, name) for name in task["sides"]]
    logs = [child(root, name) for name in task["logs"]]
    if main in sides or any(not side_name(p.name) for p in sides) or main.suffix.lower() != ".zip":
        raise ValueError("无效的归档事务路径")
    prior = task["stage"]
    if prior in ("converting", "verifying"):
        try:
            _check_sources(main, task, sides, logs)
        except ValueError:
            # 发布前的输入已变。只有原件齐全、临时件身份可证时才能放弃旧断点。
            if not all(p.is_file() for p in [main, *sides, *logs]):
                raise
            _discard_temporary(temp, task)
            logger.warning(f"输入已变化，放弃未发布的断点并重新分析 {main.name}")
            return set()
    # 旧断点里的明文、去重和编号都可能变化。替换已完成时只走原有发布恢复流程。
    if ("legacy_decode_version" not in task and prior in ("converting", "verifying", "ready")
            and task["before"] and _state(main) == task["before"] and (sides or not read_marker(main))):
        _check_sources(main, task, sides, logs)
        _discard_temporary(temp, task)
        task.pop("plan", None)
        task["legacy_decode_version"] = 2
        prior = "converting"
        journal.save(task, prior)
        logger.warning(f"历史日志解码规则已更新，按原参数重新转换 {main.name}")
    try:
        if prior in ("new", "converting", "verifying"):
            _prepare(main, temp, task, journal, sides, logs, index, workers, chunk_size, logger)
        if task["stage"] == "ready":
            _publish(main, temp, task, journal, prior == "ready")
        elif prior not in ("published", "cleaning", "indexing") or not _verified(main, task):
            raise ValueError(f"无法确认正式主包，保留现场: {main}")
        return _complete(main, task, journal, sides, logs, index, logger, started)
    finally:
        if (main.name not in journal.tasks and temp.exists()
                and list(_snapshot(temp)[:2]) == task.get("temp_id")):
            temp.unlink()


def _new_path(folder, name, mode):
    """保持增量包原名与滚动日期、模板和序号约定。"""
    name = name if normcase(name).endswith(".zip") else name + ".zip"
    if mode == "incremental":
        path = child(folder, name)
        if os.name == "nt" and path.is_file():
            return path.with_name(path.resolve().name)
        return path
    date = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
    base = name.replace("{date}", date) if "{date}" in name else f"{date}_{name}"
    path = child(folder, base)
    number = 0
    while path.exists():
        number += 1
        path = child(folder, f"{base[:-4]}_{number}.zip")
    return path


def _run(files, folder, name, algorithm, level, mode, workers, chunk_size, logger, root, exact=None):
    """先恢复再扫描，归档目录内串行发布，各主包分别报告错误。"""
    if not 1 <= workers <= MAX_WORKERS or chunk_size < 1:
        raise ValueError(f"线程数须为 1 至 {MAX_WORKERS}，读写块大小必须大于零")
    algorithm = algorithm.lower()
    level = _normalize_level(algorithm, level)
    if root is None and files and not callable(files):
        root = Path(files[0]).absolute().parent
    if root is not None:
        root = Path(root).absolute()
    folder = Path(folder).absolute()
    folder.mkdir(parents=True, exist_ok=True)
    with directory_lock(folder):
        journal = Journal(folder)
        index = load_index(folder)
        completed, blocked, held_logs, errors = set(), set(), set(), []
        outcomes = {}
        for key, task in list(journal.tasks.items()):
            if key != task["target"]:
                raise ValueError("迁移目标记录不一致")
            try:
                changed = _execute(folder, root, task, journal, index, workers, chunk_size, logger)
                if task["stage"] == "indexing":
                    outcomes[folder / key] = "成功"
                    for side in task["sides"]:
                        if not (folder / side).exists():
                            outcomes[folder / side] = "成功"
                for path in changed:
                    (blocked if path.parent == folder else held_logs).add(normcase(path.name))
                completed.add(key)
            except Exception as exc:
                logger.error(f"恢复 {key} 失败: {exc}")
                outcomes[folder / key] = "失败"
                errors.append(exc)
                blocked.update(map(normcase, [key, *task["sides"]]))
                held_logs.update(map(normcase, task["logs"]))
        if completed:
            save_index(folder, index)
            for key in completed:
                del journal.tasks[key]
            journal.flush()
        had_archives = bool(index["archives"])
        if exact is None:
            jobs, issues = scan(folder, name, index, logger, exclude=blocked, outcomes=outcomes)
            for issue in issues:
                logger.error(f"扫描失败: {issue}")
            errors.extend(issues)
        else:
            jobs = {}
        paths = files() if callable(files) else files
        logs = [Path(p).absolute() for p in paths if normcase(Path(p).name) not in held_logs and Path(p).exists()]
        target = None
        if logs:
            target = exact or _new_path(folder, name, mode)
            if normcase(target.name) not in blocked and outcomes.get(target) != "失败":
                if exact and mode == "scroll" and target.exists():
                    raise FileExistsError(target)
                jobs.setdefault(target, (mode, []))
        finished = []
        for main, (job_mode, sides) in jobs.items():
            try:
                if main == target and mode != job_mode:
                    raise ValueError("归档模式与现有主包冲突")
                task = _start(main, job_mode, sides, logs if main == target else [], root, algorithm, level)
                _execute(folder, root, task, journal, index, workers, chunk_size, logger)
                finished.append(main.name)
                outcomes.update(dict.fromkeys([main, *sides], "成功"))
            except Exception as exc:
                logger.error(f"处理 {main.name} 失败: {exc}")
                outcomes[main] = "失败"
                errors.append(exc)
        if exact is None and (index["archives"] or had_archives):
            save_index(folder, index)
        if finished:
            for key in finished:
                del journal.tasks[key]
            journal.flush()
        counts = Counter(outcomes.values())
        logger.info(f"归档汇总（按 ZIP 计）成功 {counts['成功']}，跳过 {counts['跳过']}，失败 {counts['失败']}")
        if errors:
            raise errors[0]
        if not jobs and not completed:
            logger.info("没有文件需要归档")


def create_archive_generic(files, archive_path, compression_algorithm, compression_level,
                           max_workers, chunk_size, incremental_mode, logger):
    """按显式目标路径执行单包归档，保留旧调用接口。"""
    path = Path(archive_path).absolute()
    _run(files, path.parent, path.name, compression_algorithm, compression_level,
         "incremental" if incremental_mode else "scroll", max_workers, chunk_size, logger, None, path)


def create_archive(files, archive_folder, archive_name_format, compression_algorithm,
                   compression_level, archive_mode, max_workers, chunk_size, logger, *, target_folder=None):
    """自动迁移命名范围内的旧包，并将本次增量追加并入同一次写入。"""
    _run(files, archive_folder, archive_name_format, compression_algorithm, compression_level,
         archive_mode, max_workers, chunk_size, logger, target_folder)
