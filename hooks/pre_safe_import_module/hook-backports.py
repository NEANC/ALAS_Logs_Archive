"""为 PyInstaller 补全 setuptools 也会提供的 backports 命名空间。"""

import sys
from importlib.metadata import distribution


def pre_safe_import_module(api):
    """显式加入当前环境的 zstd 包路径，避免被 vendored backports 遮蔽。"""
    if sys.version_info < (3, 14):
        api.append_package_path(str(distribution("backports.zstd").locate_file("backports")))
