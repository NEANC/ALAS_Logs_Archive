"""用实际存档模拟归档发布及恢复阶段的中断。"""
import bz2
import hashlib
import json
import logging
import os
import lzma

import pytest

from modules import zip_compress as arc
from modules.archive_metadata import INDEX_NAME, META_NAME, MIGRATION_NAME, read_metadata
from modules.native_zip import zipfile
from modules.zip_decompress import decompress_archive

LOGGER = logging.getLogger("transaction")


def run(folder, files=(), mode="incremental", algorithm="zstd", name="存档"):
    """通过正常归档入口处理临时目录。"""
    arc.create_archive([str(path) for path in files], str(folder), name, algorithm,
                       1, mode, 2, 131072, LOGGER, target_folder=folder.parent)


def legacy(path, rows):
    """生成混合历史 ZIP，保留旧内部压缩层。"""
    path.parent.mkdir(exist_ok=True)
    with zipfile.ZipFile(path, "w") as z:
        for i, (name, data) in enumerate(rows):
            z.writestr(name, (bz2.compress, lzma.compress)[i % 2](data),
                       compress_type=(8, 0)[i % 2])


def logs(path):
    """直接从 ZIP 读取全部原生日志，独立于工具的解压入口。"""
    with zipfile.ZipFile(path) as z:
        assert z.namelist()[0] == META_NAME
        return {i.filename: z.read(i) for i in z.infolist()[1:]}


def test_migrate_merge_and_append_in_one_publish(tmp_path):
    """组合 v1、STORED、两个附包及新增日志，同名异内容只编号一次。"""
    folder = tmp_path / "out"
    main = folder / "存档.zip"
    legacy(main, [("a.log", b"a"), ("b.log", b"b")])
    for i in (1, 2):
        legacy(folder / f"重复文件_存档_2024-01-0{i}_01-02-03.zip",
               [("a.log", b"next"), ("b.log", b"b")])
    extra = tmp_path / "a_1.log"
    extra.write_bytes(b"user")
    run(folder, [extra])
    assert logs(main) == {"a.log": b"a", "b.log": b"b", "a_2.log": b"next", "a_1.log": b"user"}
    assert not extra.exists() and set(folder.iterdir()) == {main, folder / INDEX_NAME}
    with zipfile.ZipFile(main) as z:
        meta = read_metadata(z)
        assert meta["legacy_entry_count"] == 2 and meta["original_bytes"] == 10
        assert meta["created_at"] is None and meta["migrated_at"]
        assert meta["last_batch"]["merged_archives"] == 2
        assert z.getinfo("a_2.log").comment == b"ALAS:a.log"
    saved = main.read_bytes()
    (folder / INDEX_NAME).write_text("{}", encoding="utf8")
    run(folder)
    assert main.read_bytes() == saved
    assert "存档.zip" in json.loads((folder / INDEX_NAME).read_text(encoding="utf8"))["archives"]


def test_nested_legacy_merge_by_plaintext(tmp_path):
    """主包、附包和新日志按完整明文合并，并用最终长度统计元数据。"""
    folder = tmp_path / "out"
    main = folder / "存档.zip"
    legacy(main, [("a.txt", bz2.compress(b"old")), ("b.log", b"first")])
    side = folder / "重复文件_存档_2024-01-01_01-02-03.zip"
    legacy(side, [("a.txt", b"old"), ("b.log", lzma.compress(b"second"))])
    new = tmp_path / "b.log"
    new.write_bytes(b"second")
    run(folder, [new])
    assert logs(main) == {"a.txt": b"old", "b.log": b"first", "b_1.log": b"second"}
    with zipfile.ZipFile(main) as z:
        meta = read_metadata(z)
        assert meta["original_bytes"] == 14
        assert meta["last_batch"]["deduplicated_files"] == 2
    assert not side.exists() and not new.exists()


@pytest.mark.parametrize("mode", ["scroll", "incremental"])
def test_retry_after_publish_before_cleanup(tmp_path, monkeypatch, mode):
    """发布成功、清理中断后继续清理，不得再建滚动分包。"""
    folder = tmp_path / "out"
    source = tmp_path / "data.log"
    source.write_bytes(b"original")
    with monkeypatch.context() as m:
        def interrupt(*args, **kwargs):
            """模拟进程在第一次清理源文件之前退出。"""
            raise KeyboardInterrupt()
        m.setattr(arc, "safe_remove", interrupt)
        with pytest.raises(KeyboardInterrupt):
            run(folder, [source], mode)
    archive, = folder.glob("*.zip")
    assert source.exists() and (folder / MIGRATION_NAME).exists()
    saved = archive.read_bytes()
    run(folder, [source], mode)
    assert list(folder.glob("*.zip")) == [archive] and archive.read_bytes() == saved
    assert not source.exists() and not (folder / MIGRATION_NAME).exists()


def test_checkpoint_reuses_finished_logs(tmp_path, monkeypatch):
    """中断时未完成的尾部被丢弃，已完成日志不重复压缩。"""
    folder = tmp_path / "out"
    main = folder / "存档.zip"
    rows = [("a.log", b"old"), ("b.log", b"new"), ("c.log", b"more")]
    legacy(main, rows)
    saved = main.read_bytes()
    calls = []
    original = arc.write_member

    def fail_second(zf, name, *args, **kwargs):
        """第二条留下残缺尾部。"""
        calls.append(name)
        if len(calls) == 2:
            zf.fp.write(b"partial data")
            raise KeyboardInterrupt()
        return original(zf, name, *args, **kwargs)

    monkeypatch.setattr(arc, "write_member", fail_second)
    with pytest.raises(KeyboardInterrupt):
        run(folder)
    assert main.read_bytes() == saved and (folder / MIGRATION_NAME).exists()
    run(folder, algorithm="lzma")
    assert calls == ["a.log", "b.log", "b.log", "c.log"]
    assert logs(main) == dict(rows)
    with zipfile.ZipFile(main) as z:
        assert read_metadata(z)["algorithms"]["zstd"] == 3
    assert not (folder / MIGRATION_NAME).exists()


def test_renumbered_restore_is_not_reimported(tmp_path):
    """解压避让带来的编号以来源和实际内容核对，不能按后缀猜。"""
    folder = tmp_path / "out"
    main = folder / "存档.zip"
    source = tmp_path / "a.log"
    source.write_bytes(b"archived")
    run(folder, [source])
    source.write_bytes(b"current")
    decompress_archive(main, tmp_path, LOGGER)
    restored = tmp_path / "a_1.log"
    assert restored.read_bytes() == b"archived"
    run(folder, [source, restored])
    assert sorted(logs(main).values()) == [b"archived", b"current"]
    assert not restored.exists() and not source.exists()


def test_no_new_claim_from_later_logs(tmp_path):
    """旧附包不能因之后主包追加了同名条目而被收走。"""
    folder = tmp_path / "out"
    legacy(folder / "存档.zip", [("a.log", b"a")])
    side = folder / "重复文件_存档_2020-02-01_00-00-01.zip"
    legacy(side, [("b.log", b"old")])
    new = tmp_path / "b.log"
    new.write_bytes(b"new")
    run(folder, [new])
    (folder / INDEX_NAME).unlink()
    run(folder)
    assert side.exists() and logs(folder / "存档.zip") == {"a.log": b"a", "b.log": b"new"}


def test_broken_side_does_not_block_valid_inputs(tmp_path):
    """旧附包的外层 ZIP 完好、内层损坏时，单独保留并报告该附包。"""
    folder = tmp_path / "out"
    main = folder / "存档.zip"
    good = folder / "重复文件_存档_2024-01-01_11-00-00.zip"
    bad = folder / "重复文件_存档_2024-01-01_12-00-00.zip"
    legacy(main, [("a.log", b"one")])
    legacy(good, [("a.log", b"two")])
    with zipfile.ZipFile(bad, "w") as zf:
        zf.writestr("a.log", bz2.compress(b"broken")[:-1])
    original = bad.read_bytes()
    source = tmp_path / "b.log"
    source.write_bytes(b"three")
    with pytest.raises(ValueError, match=bad.stem):
        run(folder, [source])
    assert logs(main) == {"a.log": b"one", "a_1.log": b"two", "b.log": b"three"}
    assert bad.read_bytes() == original and not good.exists() and not source.exists()
    assert not (folder / MIGRATION_NAME).exists()


def test_truncated_native_archive_is_not_cached(tmp_path):
    """首条元数据完好也不能把已丢失中央目录的包登记为正常。"""
    folder = tmp_path / "out"
    main = folder / "存档.zip"
    legacy(main, [("a.log", b"one")])
    run(folder)
    with zipfile.ZipFile(main) as zf:
        end = zf.start_dir
    damaged = main.read_bytes()[:end]
    main.write_bytes(damaged)
    with pytest.raises(ValueError, match=main.stem):
        run(folder)
    assert main.read_bytes() == damaged
    assert main.name not in json.loads((folder / INDEX_NAME).read_text(encoding="utf8"))["archives"]


def test_reports_migration_sizes_and_independent_results(tmp_path, caplog):
    """同轮有旧包、已转换包和损坏包时也要逐包报告并汇总。"""
    folder = tmp_path / "out"
    cached = folder / "2024-01-01_存档.zip"
    legacy(cached, [("old.log", b"old")])
    run(folder)
    main = folder / "存档.zip"
    legacy(main, [("a.log", b"one"), ("b.log", b"two")])
    before = main.stat().st_size
    bad = folder / "2024-01-02_存档.zip"
    bad.write_bytes(b"broken")
    with caplog.at_level(logging.INFO, logger=LOGGER.name), pytest.raises(ValueError):
        run(folder)
    assert logs(main) == {"a.log": b"one", "b.log": b"two"}
    assert bad.name in caplog.text and "成功 1，跳过 1，失败 1" in caplog.text
    assert f"{arc.format_size(before)} → {arc.format_size(main.stat().st_size)}" in caplog.text
    assert "2 个日志" in caplog.text and "耗时" in caplog.text


def test_unmarked_native_zip_is_skipped_but_never_appended(tmp_path):
    """第三方纯原生包不参与历史迁移，也不得成为增量写入目标。"""
    folder = tmp_path / "out"
    folder.mkdir()
    main = folder / "存档.zip"
    with zipfile.ZipFile(main, "w") as zf:
        zf.writestr("a.log", b"third party", compress_type=12)
    original = main.read_bytes()
    run(folder)
    source = tmp_path / "a.log"
    source.write_bytes(b"new")
    with pytest.raises(ValueError):
        run(folder, [source])
    assert main.read_bytes() == original and source.read_bytes() == b"new"


def test_temp_changed_after_verification(tmp_path, monkeypatch):
    """已校验临时件被篡改时不允许覆盖旧包或清理日志。"""
    folder = tmp_path / "out"
    path = tmp_path / "file.log"
    path.write_bytes(b"original")
    run(folder, [path])
    main = folder / "存档.zip"
    before = main.read_bytes()
    path.write_bytes(b"second")
    verify = arc.verify_contents

    def corrupt(temp, *args, **kwargs):
        """模拟外部程序在验证与发布之间改动压缩载荷。"""
        verify(temp, *args, **kwargs)
        with zipfile.ZipFile(temp) as z:
            offset = z.start_dir - 1
        with open(temp, "r+b") as f:
            f.seek(offset)
            byte = f.read(1)[0]
            f.seek(offset)
            f.write(bytes([byte ^ 1]))

    monkeypatch.setattr(arc, "verify_contents", corrupt)
    with pytest.raises(ValueError):
        run(folder, [path])
    assert path.read_bytes() == b"second" and main.read_bytes() == before


def _stop(*args, **kwargs):
    """在被测操作执行前模拟进程退出。"""
    raise KeyboardInterrupt()


@pytest.mark.parametrize("resume", [False, True])
def test_preserve_zip_details_on_migration_and_append(tmp_path, monkeypatch, resume):
    """转换、断点重建和原生追加都保留时间、平台属性和注释。"""
    folder = tmp_path / "out"
    folder.mkdir()
    main = folder / "存档.zip"
    side = folder / "重复文件_存档_2024-01-01_00-00-00.zip"
    for path, data, year in [(main, b"first", 2020), (side, b"second", 2021)]:
        with zipfile.ZipFile(path, "w") as zf:
            zf.comment = b"main" if path == main else b"side"
            info = zipfile.ZipInfo("a.log", (year, 2, 3, 4, 5, 6))
            info.create_system = 3
            info.internal_attr = 1
            info.external_attr = (0o100640 << 16) | 32
            info.comment = b"original"
            zf.writestr(info, bz2.compress(data))
    if resume:
        with monkeypatch.context() as m:
            m.setattr(arc, "finish_metadata", _stop)
            with pytest.raises(KeyboardInterrupt):
                run(folder)
    for files in ([], [tmp_path / "extra.log"]):
        if files:
            files[0].write_bytes(b"more")
        run(folder, files)
        with zipfile.ZipFile(main) as zf:
            assert zf.comment == b"main"
            for name, year, comment in [("a.log", 2020, b"original"), ("a_1.log", 2021, b"ALAS:a.log")]:
                info = zf.getinfo(name)
                assert info.date_time == (year, 2, 3, 4, 5, 6)
                assert (info.create_system, info.internal_attr, info.external_attr) == (3, 1, (0o100640 << 16) | 32)
                assert info.comment == comment


def test_replan_on_new_content_before_publish(tmp_path, monkeypatch):
    """转换未完成时源日志继续写入，可用最新输入重新规划。"""
    folder = tmp_path / "out"
    legacy(folder / "存档.zip", [("a.log", b"before")])
    source = tmp_path / "x.log"
    source.write_bytes(b"old")
    with monkeypatch.context() as m:
        m.setattr(arc, "write_member", _stop)
        with pytest.raises(KeyboardInterrupt):
            run(folder, [source])
    source.write_bytes(b"new content")
    run(folder, [source])
    assert logs(folder / "存档.zip")["x.log"] == b"new content"
    assert not (folder / MIGRATION_NAME).exists()


@pytest.mark.parametrize("stage", ["converting", "verifying", "ready"])
@pytest.mark.parametrize("with_side", [False, True])
def test_restart_old_single_layer_checkpoint(tmp_path, monkeypatch, stage, with_side):
    """旧程序留下的单层输出和编号映射都需要重新计算，仍沿用原压缩参数。"""
    from modules import zip_decompress

    folder = tmp_path / "out"
    main = folder / "存档.zip"
    legacy(main, [("a.txt", bz2.compress(b"log"))])
    side = folder / "重复文件_存档_2024-01-01_01-02-03.zip"
    if with_side:
        legacy(side, [("a.txt", b"log")])
    original = main.read_bytes()
    save = arc.Journal.save

    def old_save(self, task, current):
        """模拟没有多层识别能力的程序，在指定的发布前阶段中断。"""
        task.pop("legacy_decode_version", None)
        save(self, task, current)
        if current == stage and task["processed"]:
            raise KeyboardInterrupt()

    with monkeypatch.context() as m:
        m.setattr(zip_decompress, "_nested_stream", lambda blocks: ("none", blocks))
        m.setattr(arc.Journal, "save", old_save)
        with pytest.raises(KeyboardInterrupt):
            run(folder, algorithm="bzip2")
    assert main.read_bytes() == original
    run(folder, algorithm="lzma")
    assert logs(main) == {"a.txt": b"log"}
    with zipfile.ZipFile(main) as z:
        assert read_metadata(z)["algorithms"]["bzip2"] == 1
    assert set(folder.iterdir()) == {main, folder / INDEX_NAME}


def test_rebuild_missing_temporary_with_original_settings(tmp_path, monkeypatch):
    """发布前只丢失临时件时，按原计划重建并清理断点。"""
    folder = tmp_path / "out"
    main = folder / "存档.zip"
    legacy(main, [("old.log", b"first")])
    source = tmp_path / "new.log"
    source.write_bytes(b"second")
    with monkeypatch.context() as m:
        m.setattr(arc, "finish_metadata", _stop)
        with pytest.raises(KeyboardInterrupt):
            run(folder, [source], algorithm="bzip2")
    temp, = folder.glob("*.migration.tmp")
    temp.unlink()
    run(folder, [source], algorithm="lzma")
    assert logs(main) == {"old.log": b"first", "new.log": b"second"}
    with zipfile.ZipFile(main) as zf:
        assert read_metadata(zf)["algorithms"]["bzip2"] == 2
    assert not source.exists() and not (folder / MIGRATION_NAME).exists()


@pytest.mark.parametrize("replace", [True, False])
def test_old_ready_checkpoint_preserves_modified_temporary(tmp_path, monkeypatch, replace):
    """升级时保留同名替换件或原地改写的待发布临时包。"""
    folder = tmp_path / "out"
    main = folder / "存档.zip"
    legacy(main, [("a.txt", b"data")])
    original = main.read_bytes()
    with monkeypatch.context() as m:
        m.setattr(arc, "_publish", _stop)
        with pytest.raises(KeyboardInterrupt):
            run(folder)
    journal = arc.Journal(folder)
    journal.tasks[main.name].pop("legacy_decode_version")
    journal.flush()
    temp, = folder.glob("*.migration.tmp")
    if replace:
        other = tmp_path / "other"
        other.write_bytes(b"other")
        other.replace(temp)
    else:
        temp.write_bytes(b"other")
    with pytest.raises(ValueError):
        run(folder)
    assert temp.read_bytes() == b"other" and main.read_bytes() == original
    assert (folder / MIGRATION_NAME).exists()


def test_recovery_checks_open_temporary_before_truncating(tmp_path, monkeypatch):
    """打开断点前临时文件被换掉，替换品和原主包都必须保留。"""
    folder = tmp_path / "out"
    main = folder / "存档.zip"
    legacy(main, [("a.log", b"original")])
    original = main.read_bytes()
    with monkeypatch.context() as m:
        m.setattr(arc, "finish_metadata", _stop)
        with pytest.raises(KeyboardInterrupt):
            run(folder)
    temp, = folder.glob("*.migration.tmp")
    other = tmp_path / "other"
    other.write_bytes(b"other content")
    real_open = type(temp).open

    def replace_on_open(path, mode="r", *args, **kwargs):
        """模拟检查路径后、实际打开前的外部替换。"""
        if path == temp and mode == "r+b":
            other.replace(temp)
        return real_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(type(temp), "open", replace_on_open)
    with pytest.raises(ValueError):
        run(folder)
    assert temp.read_bytes() == b"other content" and main.read_bytes() == original
    assert (folder / MIGRATION_NAME).exists()


def test_replacement_after_publish_survives_cleanup(tmp_path, monkeypatch):
    """已发布事务只删除旧版本，清理时发现新文件不锁住其余任务。"""
    folder = tmp_path / "out"
    a, b = tmp_path / "a.log", tmp_path / "b.log"
    for p in (a, b):
        p.write_bytes(b"old")
    with monkeypatch.context() as m:
        m.setattr(arc, "safe_remove", _stop)
        with pytest.raises(KeyboardInterrupt):
            run(folder, [a, b], "scroll")
    a.unlink()
    a.write_bytes(b"replaced")
    run(folder, [a, b], "scroll")
    assert a.read_bytes() == b"replaced" and not b.exists()
    assert len(list(folder.glob("*.zip"))) == 1 and not (folder / MIGRATION_NAME).exists()
    run(folder, [a], "scroll")
    assert len(list(folder.glob("*.zip"))) == 2 and not a.exists()


def test_index_lost_mid_migration(tmp_path, monkeypatch):
    """恢复计划必须独立于可丢弃的目录索引。"""
    folder = tmp_path / "out"
    main = folder / "存档.zip"
    legacy(main, [("a.log", b"archived")])
    source = tmp_path / "a.log"
    source.write_bytes(b"active")
    decompress_archive(main, tmp_path, LOGGER)
    inputs = [source, tmp_path / "a_1.log"]
    with monkeypatch.context() as m:
        m.setattr(arc, "write_member", _stop)
        with pytest.raises(KeyboardInterrupt):
            run(folder, inputs)
    (folder / INDEX_NAME).unlink()
    run(folder, inputs)
    assert sorted(logs(main).values()) == [b"active", b"archived"]


@pytest.mark.skipif(os.name != "nt", reason="Windows 路径大小写")
def test_busy_cleanup_case_change(tmp_path, monkeypatch):
    """同一主包在 Windows 下只改大小写也不能绕过未完成任务。"""
    folder = tmp_path / "out"
    a, b = tmp_path / "a.log", tmp_path / "b.log"
    a.write_bytes(b"old")
    b.write_bytes(b"new")

    def busy(*args, **kwargs):
        """模拟源文件占用。"""
        raise PermissionError("busy")

    monkeypatch.setattr(arc, "safe_remove", busy)
    with pytest.raises(PermissionError):
        run(folder, [a], name="Base")
    with pytest.raises(PermissionError):
        run(folder, [a, b], name="base")
    assert logs(folder / "Base.zip") == {"a.log": b"old"}


@pytest.mark.skipif(os.name != "nt", reason="Windows 路径大小写")
def test_restore_and_rearchive_with_different_archive_case(tmp_path):
    """同一主包用不同大小写解压、追加时只保留两个真实版本和一份索引。"""
    folder = tmp_path / "out"
    source = tmp_path / "a.log"
    source.write_bytes(b"old")
    run(folder, [source], name="Mixed")
    source.write_bytes(b"new")
    for name in ("mixed.zip", "Mixed.zip"):
        decompress_archive(folder / name, tmp_path, LOGGER)
    restored = tmp_path / "a_1.log"
    assert set(tmp_path.glob("*.log")) == {source, restored}
    run(folder, [source, restored], name="MIXED")
    main, = folder.glob("*.zip")
    assert sorted(logs(main).values()) == [b"new", b"old"]
    index = json.loads((folder / INDEX_NAME).read_text(encoding="utf8"))
    assert list(index["archives"]) == [main.name] and not index["restored"]


@pytest.mark.skipif(os.name != "nt", reason="Windows 路径大小写")
def test_uppercase_extension_in_config_and_side(tmp_path):
    """配置、主包、附包扩展名大小写可混用。"""
    folder = tmp_path / "out"
    main = folder / "Alas.ZIP"
    legacy(main, [("a.log", b"before")])
    side = folder / "重复文件_ALAS_2024-01-02_10-11-12.ZIP"
    legacy(side, [("a.log", b"after")])
    b = tmp_path / "b.log"
    b.write_bytes(b"extra")
    run(folder, [b], name="ALAS.ZIP")
    assert logs(main) == {"a.log": b"before", "a_1.log": b"after", "b.log": b"extra"}
    assert not side.exists()


@pytest.mark.parametrize("mode", ["incremental", "scroll"])
def test_ready_before_publish_keeps_later_writes(tmp_path, monkeypatch, mode):
    """ready 落盘后源日志又写入，发布已验证版本并保留当前日志。"""
    folder = tmp_path / "out"
    source = tmp_path / "a.log"
    source.write_bytes(b"old")
    with monkeypatch.context() as m:
        m.setattr(arc, "_publish", _stop)
        with pytest.raises(KeyboardInterrupt):
            run(folder, [source], mode)
    assert not list(folder.glob("*.zip"))
    source.write_bytes(b"new")
    run(folder, [source], mode)
    archive, = folder.glob("*.zip")
    assert logs(archive) == {"a.log": b"old"}
    assert source.read_bytes() == b"new" and not (folder / MIGRATION_NAME).exists()


@pytest.mark.parametrize("single_layer", [True, False])
def test_ready_after_replace_and_renamed_entry(tmp_path, monkeypatch, single_layer):
    """原子替换刚完成即中断时，不得再次读取已被替换的旧主包。"""
    folder = tmp_path / "out"
    main = folder / "存档.zip"
    legacy(main, [("a.log", b"old")])
    side = folder / "重复文件_存档_2024-01-01_10-11-12.zip"
    legacy(side, [("a.log", b"extra")])
    save = arc.Journal.save

    def after_replace(self, task, stage):
        """模拟已发布而状态仍停在 ready。"""
        if stage == "published":
            raise KeyboardInterrupt()
        if single_layer:
            task.pop("legacy_decode_version", None)
        save(self, task, stage)

    with monkeypatch.context() as m:
        m.setattr(arc.Journal, "save", after_replace)
        with pytest.raises(KeyboardInterrupt):
            run(folder)
    published = main.read_bytes()
    assert side.exists() and logs(main)["a_1.log"] == b"extra"
    with monkeypatch.context() as m:
        m.setattr(arc, "write_member", _stop)
        run(folder)
    assert main.read_bytes() == published and not side.exists()


@pytest.mark.parametrize("stop_at", ["ready", "published", "cleaning"])
def test_recheck_nested_side_after_old_publish(tmp_path, monkeypatch, stop_at):
    """旧程序发布后剩下的附包必须按明文复核，不能随旧事务直接删除。"""
    from modules import zip_decompress

    folder = tmp_path / "out"
    main = folder / "存档.zip"
    side = folder / "重复文件_存档_2024-01-01_10-11-12.zip"
    legacy(main, [("a.log", b"old")])
    payload = bz2.compress(b"other")
    legacy(side, [("a.log", payload)])
    save = arc.Journal.save

    def interrupt(self, task, stage):
        """先让旧版完整发布单层解码的包，在清理附包之前停机。"""
        task.pop("legacy_decode_version", None)
        if stop_at == "ready" and stage == "published":
            raise KeyboardInterrupt()
        save(self, task, stage)
        if stage == stop_at and stage != "ready":
            raise KeyboardInterrupt()

    with monkeypatch.context() as m:
        m.setattr(zip_decompress, "_nested_stream", lambda blocks: ("none", blocks))
        m.setattr(arc.Journal, "save", interrupt)
        with pytest.raises(KeyboardInterrupt):
            run(folder)
    assert side.exists() and logs(main) == {"a.log": b"old", "a_1.log": payload}
    run(folder)
    assert logs(main) == {"a.log": b"old", "a_1.log": payload, "a_2.log": b"other"}
    assert set(folder.iterdir()) == {main, folder / INDEX_NAME}


def test_recover_deduplicated_inputs_and_comments(tmp_path, monkeypatch):
    """去重不增长偏移，恢复后保留已提交的原名注释。"""
    folder = tmp_path / "out"
    main = folder / "存档.zip"
    legacy(main, [("a.log", b"old")])
    for i, data in enumerate([b"other", b"other", b"last"], 1):
        legacy(folder / f"重复文件_存档_2024-01-0{i}_12-00-00.zip", [("a.log", data)])
    put = arc.write_member
    calls = []

    def interrupt(z, name, *args, **kwargs):
        """在已处理一次复用之后中断。"""
        calls.append(name)
        if len(calls) == 3:
            raise KeyboardInterrupt()
        put(z, name, *args, **kwargs)

    monkeypatch.setattr(arc, "write_member", interrupt)
    with pytest.raises(KeyboardInterrupt):
        run(folder)
    run(folder)
    assert calls == ["a.log", "a_1.log", "a_2.log", "a_2.log"]
    assert logs(main) == {"a.log": b"old", "a_1.log": b"other", "a_2.log": b"last"}
    with zipfile.ZipFile(main) as z:
        assert z.getinfo("a_1.log").comment == b"ALAS:a.log"


def test_corrupt_recovery_record_never_cleans(tmp_path, monkeypatch):
    """不可验证的进度必须阻止本轮常规归档和源文件清理。"""
    folder = tmp_path / "out"
    source = tmp_path / "a.log"
    source.write_bytes(b"old")
    with monkeypatch.context() as m:
        m.setattr(arc, "safe_remove", _stop)
        with pytest.raises(KeyboardInterrupt):
            run(folder, [source], "scroll")
    (folder / MIGRATION_NAME).write_text("{}", encoding="utf8")
    with pytest.raises(ValueError):
        run(folder, [source], "scroll")
    assert source.read_bytes() == b"old" and len(list(folder.glob("*.zip"))) == 1


def test_recover_after_index_write_failure(tmp_path, monkeypatch):
    """索引提交失败只需重建索引，不能重复压缩已发布的日志。"""
    folder = tmp_path / "out"
    source = tmp_path / "a.log"
    source.write_bytes(b"old")
    with monkeypatch.context() as m:
        m.setattr(arc, "save_index", _stop)
        with pytest.raises(KeyboardInterrupt):
            run(folder, [source], "scroll")
    archive, = folder.glob("*.zip")
    before = archive.read_bytes()
    assert not source.exists()
    run(folder, mode="scroll")
    assert (folder / INDEX_NAME).exists() and archive.read_bytes() == before
    assert not (folder / MIGRATION_NAME).exists()


@pytest.mark.parametrize("resume", [False, True])
def test_target_replaced_during_final_hash(tmp_path, monkeypatch, resume):
    """校验大临时包期间外部替换主包，首次发布和断点恢复都必须保留该版本。"""
    folder = tmp_path / "out"
    main = folder / "存档.zip"
    source = tmp_path / "b.log"
    legacy(main, [("a.log", b"before")])
    source.write_bytes(b"new")
    if resume:
        with monkeypatch.context() as m:
            m.setattr(arc, "_publish", _stop)
            with pytest.raises(KeyboardInterrupt):
                run(folder, [source])
    replacement = tmp_path / "other.zip"
    legacy(replacement, [("only-copy.log", b"unique")])
    saved = replacement.read_bytes()
    verify = arc._verified

    def switch_target(path, task):
        """模拟外部工具在发布前的最后一次全包校验中替换主包。"""
        if path != main and task["stage"] == "ready":
            replacement.replace(main)
        return verify(path, task)

    monkeypatch.setattr(arc, "_verified", switch_target)
    with pytest.raises(ValueError, match="目标归档已变化"):
        run(folder, [source])
    assert main.read_bytes() == saved and source.read_bytes() == b"new"


def test_archive_replaced_during_published_hash(tmp_path, monkeypatch):
    """正式主包验算时换件，不能把替换品作为删除源文件的依据。"""
    folder = tmp_path / "out"
    main = folder / "存档.zip"
    source = tmp_path / "a.log"
    source.write_bytes(b"source")
    alternate = tmp_path / "other"
    other = tmp_path / "other.log"
    other.write_bytes(b"another")
    run(alternate, [other])
    original = arc.file_hash

    def switch_after_hash(path):
        """模拟读完正式主包后、登记已发布快照前发生替换。"""
        digest = original(path)
        if path == main:
            (alternate / main.name).replace(main)
        return digest

    monkeypatch.setattr(arc, "file_hash", switch_after_hash)
    with pytest.raises(ValueError):
        run(folder, [source])
    assert source.read_bytes() == b"source" and logs(main) == {"other.log": b"another"}


@pytest.mark.parametrize("side", [False, True])
def test_main_replaced_during_cleanup_hash(tmp_path, monkeypatch, side):
    """核对源日志或附包摘要期间主包被替换，应中止清理并保留恢复记录。"""
    folder = tmp_path / "out"
    main = folder / "存档.zip"
    if side:
        legacy(main, [("a.log", b"original")])
        source = folder / "重复文件_存档_2024-01-01_00-00-00.zip"
        legacy(source, [("a.log", b"version")])
    else:
        source = tmp_path / "a.log"
        source.write_bytes(b"version")
    saved = source.read_bytes()
    replacement = tmp_path / "other.zip"
    legacy(replacement, [("b.log", b"other")])
    other = replacement.read_bytes()
    digest = hashlib.file_digest

    def replace_main(stream, *args):
        """在清理阶段读取最后一块源数据后模拟外部同步。"""
        result = digest(stream, *args)
        if stream.name == str(source) and arc.Journal(folder).tasks[main.name]["stage"] == "cleaning":
            replacement.replace(main)
        return result

    monkeypatch.setattr(hashlib, "file_digest", replace_main)
    with pytest.raises(OSError, match="主包"):
        run(folder, [] if side else [source])
    assert main.read_bytes() == other and source.read_bytes() == saved
    assert (folder / MIGRATION_NAME).exists()


def test_other_named_main_keeps_its_side(tmp_path):
    """同目录中另一主包仍在时，不能按共同日志名推断其已改名。"""
    folder = tmp_path / "out"
    main, other = folder / "A.zip", folder / "B.zip"
    side = folder / "重复文件_B_2024-01-01_00-00-00.zip"
    for path, data in [(main, b"A"), (other, b"B"), (side, b"B2")]:
        legacy(path, [("a.log", data)])
    saved = other.read_bytes(), side.read_bytes()
    run(folder, name="A")
    assert logs(main) == {"a.log": b"A"}
    assert (other.read_bytes(), side.read_bytes()) == saved
    run(folder, name="B")
    assert logs(other) == {"a.log": b"B", "a_1.log": b"B2"} and not side.exists()


@pytest.mark.parametrize("replaced", ["main", "side"])
def test_recheck_side_history_after_scan(tmp_path, monkeypatch, replaced):
    """扫描与实际迁移之间更换主包或附包，必须重新确认历史清单归属。"""
    folder = tmp_path / "out"
    main = folder / "存档.zip"
    side = folder / "重复文件_存档_2024-02-01_00-00-00.zip"
    legacy(main, [("a.log", b"old")])
    legacy(side, [("a.log", b"version")])
    original = arc.scan
    saved = {}

    def switch_after_scan(*args, **kwargs):
        """在确定归属后换入另一个历史包。"""
        result = original(*args, **kwargs)
        legacy(main if replaced == "main" else side, [("other.log", b"different")])
        saved.update({path: path.read_bytes() for path in (main, side)})
        return result

    monkeypatch.setattr(arc, "scan", switch_after_scan)
    with pytest.raises(ValueError, match="附包"):
        run(folder)
    assert all(path.read_bytes() == content for path, content in saved.items())


def test_no_work_preserves_unrecognized_index(tmp_path):
    """没有归档可登记时，不得改写占用索引路径的用户文件。"""
    folder = tmp_path / "out"
    folder.mkdir()
    path = folder / INDEX_NAME
    path.write_bytes(b"old user content")
    run(folder)
    assert list(folder.iterdir()) == [path] and path.read_bytes() == b"old user content"
