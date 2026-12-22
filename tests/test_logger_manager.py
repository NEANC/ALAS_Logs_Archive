import logging
import os

from modules.logger_manager import setup_logger


def test_retention_counts_current_and_protects_foreign_logs(tmp_path, monkeypatch):
    """仅对本程序的日志执行清理，保留数含当前文件。"""
    foreign = tmp_path / "other.log"
    foreign.write_bytes(b"retain")
    files = [tmp_path / f"2000-01-0{i}_01-02-03.log" for i in (1, 2)]
    for i, file in enumerate([foreign, *files]):
        file.touch()
        os.utime(file, (1000000000 + i,) * 2)
    logger = logging.Logger("retention")
    monkeypatch.setattr(logging, "getLogger", lambda: logger)
    try:
        setup_logger(str(tmp_path), max_log_files=2)
        assert foreign.read_bytes() == b"retain"
        assert files[1].exists() and not files[0].exists()
        assert len(list(tmp_path.glob("*.log"))) == 3
    finally:
        for handler in logger.handlers:
            handler.close()
