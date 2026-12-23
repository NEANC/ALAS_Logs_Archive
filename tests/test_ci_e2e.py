"""端到端测试入口必须让失败传递到发布工作流。"""

import sys

import pytest

from tests import ci_e2e_helper as helper


def test_command_failure_stops_e2e():
    """任意阶段命令失败都应中止测试。"""
    with pytest.raises(SystemExit) as exc:
        helper.run_archive([sys.executable, "-c", "raise SystemExit(7)"])
    assert exc.value.code == 7


def test_nonempty_directory_is_not_erased(tmp_path, monkeypatch):
    """运行测试时不能递归删除调用者已有的文件。"""
    target = tmp_path / "input"
    target.mkdir()
    saved = target / "existing.log"
    saved.write_bytes(b"keep")
    monkeypatch.setattr(sys, "argv", ["ci_e2e_helper.py", "--mode", "source",
                                     "--target", str(target), "--archive", str(tmp_path / "out")])

    def stop_on_generation(path):
        """若越过目录检查，终止后续大文件生成。"""
        pytest.fail("Should not generate test data in a populated directory")

    monkeypatch.setattr(helper, "generate_test_data", stop_on_generation)
    with pytest.raises(SystemExit) as exc:
        helper.main()
    assert exc.value.code != 0 and saved.read_bytes() == b"keep"


def test_verify_requires_exact_file_set(tmp_path):
    """额外文件及非标准 GUI 文件丢失都必须使端到端验证失败。"""
    note = tmp_path / "notes_gui.txt"
    note.write_bytes(b"retain")
    manifest = {note.name: {"sha256": helper.sha256_file(note)}, f"{helper.DATES[1]}_gui.txt": {}}
    assert helper.verify_decompression(str(tmp_path), manifest)
    extra = tmp_path / "unexpected.log"
    extra.write_bytes(b"unexpected")
    assert not helper.verify_decompression(str(tmp_path), manifest)
    extra.unlink()
    note.unlink()
    assert not helper.verify_decompression(str(tmp_path), manifest)
