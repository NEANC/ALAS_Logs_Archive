#!/usr/bin/env python3
# -_- coding: utf-8 -_-

import os
import re
import logging
import colorama
from datetime import datetime
from typing import Optional


# 日志格式常量
# LOG_FORMAT 与 LOG_FILE_FORMAT 的格式字符串完全相同，差异仅在日期精度：
# 控制台用 LOG_DATE_FORMAT（%H:%M:%S，只到秒），文件 datefmt 含年月日（见 setup_logger）
LOG_FORMAT = "%(asctime)s.%(msecs)03d | %(levelname)s | %(message)s"
LOG_DATE_FORMAT = "%H:%M:%S"
LOG_FILE_FORMAT = "%(asctime)s.%(msecs)03d | %(levelname)s | %(message)s"

class ColoredConsoleFormatter(logging.Formatter):
    """带颜色的控制台日志格式化器"""

    LEVEL_COLORS = {
        'DEBUG': colorama.Fore.CYAN,
        'INFO': colorama.Fore.WHITE,
        'WARNING': colorama.Fore.YELLOW,
        'ERROR': colorama.Fore.RED,
        'CRITICAL': colorama.Back.RED + colorama.Fore.BLACK + colorama.Style.BRIGHT,
    }

    def format(self, record: logging.LogRecord) -> str:
        color = self.LEVEL_COLORS.get(record.levelname, colorama.Fore.WHITE)
        result = super().format(record)
        return f"{color}{result}{colorama.Style.RESET_ALL}"


def cleanup_old_logs(log_folder: str, max_files: int, logger: Optional[logging.Logger] = None,
                     current_path: Optional[str] = None) -> None:
    """清理旧的日志文件，保留最新的 max_files 个文件

    Args:
        log_folder: 日志文件夹路径
        max_files: 保留的最大日志文件数量
        logger: 日志记录器（可选）
        current_path: 当前写入的日志始终优先保留
    """
    if not os.path.exists(log_folder):
        return

    log_files = []
    for filename in os.listdir(log_folder):
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}_ALAS_Logs_Archive\.log", filename):
            continue

        file_path = os.path.join(log_folder, filename)
        if not os.path.isfile(file_path):
            continue

        log_files.append((file_path, os.path.getmtime(file_path)))

    if len(log_files) <= max_files:
        if logger:
            logger.debug(f"日志文件数量 {len(log_files)} 未超过限制 {max_files}，无需清理")
        return

    log_files.sort(key=lambda x: (x[0] == current_path, x[1]), reverse=True)
    files_to_delete = log_files[max_files:]

    deleted_count = 0
    for file_path, _ in files_to_delete:
        try:
            os.remove(file_path)
            if logger:
                logger.debug(f"删除旧日志文件: {os.path.basename(file_path)}")
            deleted_count += 1
        except Exception as e:
            if logger:
                logger.error(f"删除日志文件: {os.path.basename(file_path)} 失败: {e}")

    if logger and deleted_count > 0:
        logger.info(f"已清理 {deleted_count} 个日志文件")


def setup_logger(log_folder: str = "logs", max_log_files: int = 15, log_level: int = logging.INFO, save_logs: bool = True) -> logging.Logger:
    """设置日志记录器

    控制台输出等级由 log_level 参数控制，日志文件始终输出完整记录（含 DEBUG）。

    Args:
        log_folder: 日志文件夹路径
        max_log_files: 保留的最大日志文件数量
        log_level: 控制台日志等级
        save_logs: 是否保存日志文件到本地

    Returns:
        logging.Logger: 配置好的日志记录器
    """
    logger = logging.getLogger()  # 根 logger，确保所有模块输出可见
    logger.setLevel(logging.DEBUG)

    if logger.handlers:
        return logger

    console_handler = logging.StreamHandler()
    console_handler.setLevel(log_level)
    console_formatter = ColoredConsoleFormatter(LOG_FORMAT, datefmt=LOG_DATE_FORMAT)
    console_handler.setFormatter(console_formatter)
    logger.addHandler(console_handler)

    if save_logs:
        if not os.path.exists(log_folder):
            os.makedirs(log_folder)

        log_filename = f"{datetime.now().strftime('%Y-%m-%d_%H-%M-%S')}_ALAS_Logs_Archive.log"
        log_file_path = os.path.join(log_folder, log_filename)

        file_handler = logging.FileHandler(log_file_path, encoding="utf-8")
        file_handler.setLevel(logging.DEBUG)
        file_formatter = logging.Formatter(LOG_FILE_FORMAT, datefmt="%Y-%m-%d %H:%M:%S")
        file_handler.setFormatter(file_formatter)
        logger.addHandler(file_handler)
        cleanup_old_logs(log_folder, max_log_files, logger, log_file_path)

    return logger
