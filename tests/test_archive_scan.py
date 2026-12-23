"""用临时目录验证历史扫描与附包归属。"""

import bz2
import logging

import pytest

from modules import archive_metadata as am
from modules import archive_scan as scan
from modules.native_zip import zipfile

LOGGER = logging.getLogger(__name__)


def legacy(path, *names):
    """交替写入两种外层方法的旧包。"""
    with zipfile.ZipFile(path, "w") as zf:
        for i, name in enumerate(names):
            zf.writestr(name, bz2.compress(b"log"), (0, 8)[i % 2])
    return path


def native(path, reverse=False):
    """历史条目带原名注释，末条模拟后来追加的日志。"""
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr(am.META_NAME, b" " * am.META_SIZE)
        for name in ("a_1.log", "b.log", "new.log"):
            zf.writestr(name, b"log", 12)
        infos = zf.infolist()[1:]
        infos[0].comment = b"ALAS:a.log"
        if reverse:
            infos[:2] = infos[1::-1]
        meta = am.build_metadata(infos, "incremental", None, 2, True, {}, "now")
    # 重写首条目，保留真实的日志大小与 CRC。
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr(am.META_NAME, am.encode_metadata(meta))
        for name in ("a_1.log", "b.log", "new.log"):
            zf.writestr(name, b"log", 12)
        zf.infolist()[1].comment = b"ALAS:a.log"
    return path


def test_direct_and_renamed(tmp_path):
    """优先原主包，改名时只能选择唯一覆盖整份清单的候选。"""
    main = legacy(tmp_path / "a_b.zip", "a", "b")
    other = legacy(tmp_path / "2023-12-31_a_b_2.zip", "a")
    first = legacy(tmp_path / "重复文件_旧名_2024-01-01_00-00-01.zip", "b", "a")
    last = legacy(tmp_path / "重复文件_a_b_2024-01-02_00-00-00.zip", "a")
    legacy(tmp_path / "重复文件_冲突_2024-01-01_00-00-00.zip", "a")
    assert scan.side_name(last.name) == main.name
    assert scan.side_name("重复文件_a_2024-02-30_12-34-56.zip") is None
    assert scan.scan(tmp_path, "a_b.zip", am.load_index(tmp_path), LOGGER) == (
        {main: ("incremental", [first, last]), other: ("scroll", [])}, [])


def test_template_and_unknown(tmp_path):
    """未知候选报错并禁止由排除法推断，其余候选照常转换。"""
    main = legacy(tmp_path / "a.2024-01-01.zip", "x")
    bad = tmp_path / "a.2024-01-01_1.zip"
    with zipfile.ZipFile(bad, "w") as zf:
        zf.writestr("x", b"plain")
    before = bad.read_bytes()
    legacy(tmp_path / "ax2024-01-01.zip", "x")
    legacy(tmp_path / "重复文件_旧名_2023-01-02_00-00-00.zip", "x")
    jobs, errors = scan.scan(tmp_path, "a.{date}", am.load_index(tmp_path), LOGGER)
    assert jobs == {main: ("scroll", [])}
    assert len(errors) == 1 and bad.read_bytes() == before


def test_history(tmp_path):
    """只认可迁移时的逻辑名，拒绝顺序被替换的历史摘要。"""
    main = native(tmp_path / "存档.zip")
    first = legacy(tmp_path / "重复文件_存档_2024-01-01_00-00-00.zip", "a.log")
    legacy(tmp_path / "重复文件_存档_2024-01-02_00-00-00.zip", "new.log")
    index = am.load_index(tmp_path)
    assert scan.scan(tmp_path, "存档", index, LOGGER) == ({main: ("incremental", [first])}, [])
    native(main, reverse=True)
    jobs, errors = scan.scan(tmp_path, "存档", index, LOGGER)
    assert not jobs and len(errors) == 1


def test_cache(tmp_path, monkeypatch):
    """重建只需首标记，命中只需快照，消失记录应移除。"""
    main = native(tmp_path / "存档.zip")
    index = am.load_index(tmp_path)

    def fail(*args):
        """禁止不必要的文件读取。"""
        pytest.fail("缓存未生效")

    monkeypatch.setattr(zipfile, "ZipFile", fail)
    assert scan.scan(tmp_path, "存档", index, LOGGER) == ({}, [])
    assert main.name in index["archives"]
    monkeypatch.setattr(am, "read_marker", fail)
    assert scan.scan(tmp_path, "存档", index, LOGGER) == ({}, [])
    main.unlink()
    assert scan.scan(tmp_path, "存档", index, LOGGER) == ({}, [])
    assert not index["archives"]


@pytest.mark.parametrize("name", ["../x", "..", "a:b", "__ALAS__", "x/y"])
def test_unsafe(tmp_path, name):
    """旧格式也不得接受内部路径或元数据冲突。"""
    with zipfile.ZipFile(legacy(tmp_path / "存档.zip", name)) as zf:
        with pytest.raises(ValueError):
            scan.inspect_archive(zf)


def test_exclude(tmp_path):
    """恢复中的主包、同名附包及显式排除的附包均不可打开。"""
    names = ["存档.zip", "重复文件_存档_2024-01-01_00-00-00.zip", "重复文件_旧名_2024-01-01_00-00-00.zip"]
    for name in names:
        (tmp_path / name).write_bytes(b"bad")
    assert scan.scan(tmp_path, "存档", am.load_index(tmp_path), LOGGER, names[::2]) == ({}, [])


@pytest.mark.parametrize("mode", [0o120777, 0o040755])
def test_non_regular(tmp_path, mode):
    """条目名没有斜杠也要识别链接和目录属性。"""
    path = tmp_path / "x.zip"
    with zipfile.ZipFile(path, "w") as zf:
        info = zipfile.ZipInfo("a.log")
        info.external_attr = mode << 16
        zf.writestr(info, bz2.compress(b"log"))
    with zipfile.ZipFile(path) as zf, pytest.raises(ValueError):
        scan.inspect_archive(zf)


@pytest.mark.parametrize("comment", [b"ALAS:../x", b"ALAS:\xff", b"ALAS:", b"x"])
def test_invalid_original(comment):
    """不可信的原名注释不能作为匹配证据。"""
    info = zipfile.ZipInfo("x.log")
    info.comment = comment
    assert scan.logical_name(info) == "x.log"


def test_index_failure(tmp_path, monkeypatch):
    """索引构建失败的主包不能继续参与附包归属判断。"""
    native(tmp_path / "归档.zip")
    legacy(tmp_path / "重复文件_归档_2024-01-01_00-00-00.zip", "a.log")
    main = legacy(tmp_path / "2024-01-01_归档.zip", "b.log")

    def fail(path, meta):
        """模拟读取快照失败。"""
        raise OSError("stat failed")

    monkeypatch.setattr(am, "index_record", fail)
    jobs, errors = scan.scan(tmp_path, "归档", am.load_index(tmp_path), LOGGER)
    assert jobs == {main: ("scroll", [])}
    assert len(errors) == 1 and "stat failed" in str(errors[0])


def test_side_like_main(tmp_path):
    """主包名即使符合附包格式也不能合并到自身。"""
    main = legacy(tmp_path / "重复文件_x_2024-01-01_00-00-00.zip", "a.log")
    assert scan.scan(tmp_path, main.stem, am.load_index(tmp_path), LOGGER) == (
        {main: ("incremental", [])}, [])


@pytest.mark.parametrize("name", ["CON .log", "CONOUT$.log", "conin$", "COM¹.log", "LPT³.log"])
def test_devices(tmp_path, name):
    """设备名带空格、扩展名或上标数字也不可作为日志名。"""
    with zipfile.ZipFile(legacy(tmp_path / "存档.zip", name)) as zf, pytest.raises(ValueError):
        scan.inspect_archive(zf)


def test_windows_case(tmp_path):
    """按当前平台路径规则识别主包、原始归属和排除名单。"""
    main = legacy(tmp_path / "Alas.ZIP", "a")
    other = legacy(tmp_path / "2024-01-01_Alas.zip", "a")
    side = legacy(tmp_path / "重复文件_ALAS_2024-01-01_00-00-00.zip", "a")
    index = am.load_index(tmp_path)
    expected = {other: ("scroll", [])}
    if main == tmp_path / "Alas.zip":
        expected[main] = ("incremental", [side])
    else:
        expected[other] = ("scroll", [side])
    assert scan.scan(tmp_path, "Alas", index, LOGGER) == (expected, [])
    if main == tmp_path / "alas.zip":
        assert scan.scan(tmp_path, "alas", index, LOGGER, ["alas.zip"]) == ({other: ("scroll", [])}, [])
