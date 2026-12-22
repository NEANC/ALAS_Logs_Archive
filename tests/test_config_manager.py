#!/usr/bin/env python3
# -_- coding: utf-8 -_

"""测试 modules.config_manager 的 ConfigManager.validate() 方法"""

import logging

import pytest

from modules.config_manager import ConfigManager

# 测试用配置文件模板
_CONFIG_HEAD = """[settings]
target_folder = C:\\test
archive_folder = C:\\archive
[zip]
"""
_LOG_TAIL = """
[log]
save_logs = true
log_folder = logs
max_log_files = 15
log_level = INFO
"""


class TestConfigManagerValidate:
    """ConfigManager.validate() 测试（替代已移除的三个独立 validate 函数）"""

    def test_validate_all_valid(self, tmp_path):
        """所有配置合法时返回True"""
        config_path = tmp_path / "test.ini"
        config_path.write_text(_CONFIG_HEAD + """compression_algorithm = bzip2
compression_level = 9
archive_mode = scroll
max_workers = 1
""" + _LOG_TAIL, encoding="utf-8")

        mgr = ConfigManager(str(config_path))
        mgr.load()
        assert mgr.validate() is True

    @pytest.mark.parametrize("algo,valid", [
        ("zstd", True),
        ("bzip2", True),
        ("lzma", True),
        ("ZSTD", True),
        ("BZIP2", True),
        ("LZMA", True),
        ("gzip", False),
        ("zip", False),
        ("", False),
    ])
    def test_validate_compression_algorithm(self, algo, valid, tmp_path):
        """校验压缩算法"""
        config_path = tmp_path / "test.ini"
        config_path.write_text(_CONFIG_HEAD + f"""compression_algorithm = {algo}
compression_level = 9
archive_mode = scroll
max_workers = 1
""" + _LOG_TAIL, encoding="utf-8")

        mgr = ConfigManager(str(config_path))
        mgr.load()
        assert mgr.validate() is valid

    @pytest.mark.parametrize("algo,level,valid", [
        # bzip2: 1-9
        ("bzip2", 1, True),
        ("bzip2", 5, True),
        ("bzip2", 9, True),
        ("bzip2", 0, False),
        ("bzip2", 10, False),
        ("bzip2", -1, False),
        # zstd: 1-22
        ("zstd", 1, True),
        ("zstd", 15, True),
        ("zstd", 22, True),
        ("zstd", 0, False),
        ("zstd", 23, False),
        # lzma: 0-19
        ("lzma", 0, True),
        ("lzma", 9, True),
        ("lzma", 10, True),
        ("lzma", 19, True),
        ("lzma", 20, False),
        ("lzma", -1, False),
    ])
    def test_validate_compression_level(self, algo, level, valid, tmp_path):
        """校验压缩等级（按算法不同范围）"""
        config_path = tmp_path / "test.ini"
        config_path.write_text(_CONFIG_HEAD + f"""compression_algorithm = {algo}
compression_level = {level}
archive_mode = scroll
max_workers = 1
""" + _LOG_TAIL, encoding="utf-8")

        mgr = ConfigManager(str(config_path))
        mgr.load()
        assert mgr.validate() is valid

    @pytest.mark.parametrize("mode,valid", [
        ("scroll", True),
        ("incremental", True),
        ("SCROLL", True),
        ("INCREMENTAL", True),
        ("overwrite", False),
        ("append", False),
        ("", False),
    ])
    def test_validate_archive_mode(self, mode, valid, tmp_path):
        """校验归档模式"""
        config_path = tmp_path / "test.ini"
        config_path.write_text(_CONFIG_HEAD + f"""compression_algorithm = bzip2
compression_level = 9
archive_mode = {mode}
max_workers = 1
""" + _LOG_TAIL, encoding="utf-8")

        mgr = ConfigManager(str(config_path))
        mgr.load()
        assert mgr.validate() is valid

    def test_validate_empty_target_folder(self, tmp_path):
        """target_folder 为显式空值时返回False（load自动补默认值，需手动覆盖）"""
        config_path = tmp_path / "test.ini"
        config_path.write_text(_CONFIG_HEAD + """compression_algorithm = bzip2
compression_level = 9
archive_mode = scroll
max_workers = 1
""" + _LOG_TAIL, encoding="utf-8")

        mgr = ConfigManager(str(config_path))
        mgr.load()
        mgr.target_folder = ""  # 手动清空以模拟异常状态
        assert mgr.validate() is False

    def test_validate_invalid_max_workers(self, tmp_path):
        """max_workers 为0时返回False"""
        config_path = tmp_path / "test.ini"
        config_path.write_text(_CONFIG_HEAD + """compression_algorithm = bzip2
compression_level = 9
archive_mode = scroll
max_workers = 0
""" + _LOG_TAIL, encoding="utf-8")

        mgr = ConfigManager(str(config_path))
        mgr.load()
        assert mgr.validate() is False


def test_bom_config_preserves_values_and_migrations(tmp_path):
    """Windows 带 BOM 的配置补全后再次读取仍保留自定义值和迁移标记。"""
    path = tmp_path / "config.ini"
    path.write_text(_CONFIG_HEAD + "archive_name_format = 记录\n[__migrations__]\n7 = done\n",
                    encoding="utf-8-sig")
    for _ in range(2):
        mgr = ConfigManager(str(path)).load()
        assert mgr.target_folder == r"C:\test"
        assert mgr.archive_name_format == "记录"
        assert mgr.config.get("__migrations__", "7") == "done"


def test_unreadable_config_is_not_replaced(tmp_path):
    """未能修复的配置文件应保留供用户检查。"""
    path = tmp_path / "config.ini"
    data = b"[settings\ntarget_folder = important\n"
    path.write_bytes(data)
    with pytest.raises(SystemExit) as exc:
        ConfigManager(str(path)).load()
    assert exc.value.code != 0 and path.read_bytes() == data


def test_config_rejects_overlapping_paths(tmp_path):
    """使用规范路径判断别名与清理目录的重叠。"""
    mgr = ConfigManager(str(tmp_path / "config.ini"))
    mgr.target_folder = str(tmp_path)
    for dest in ("child/..", "error", "error/sub"):
        mgr.archive_folder = str(tmp_path / dest)
        assert not mgr.validate()
