#!/usr/bin/env python3
# -_- coding: utf-8 -_

"""自更新 PS1 片段模块化与运行时目录隔离测试"""

import logging
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest


# 项目根目录（本文件在 tests/ 下）
ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _assert_sha256_fallbacks(content: str, source_name: str) -> None:
    """验证 SHA256 多路径 fallback 片段（.NET → Get-FileHash → certutil）"""
    assert 'function Get-SHA256($filePath)' in content, \
        f'{source_name}: 缺少 Get-SHA256 函数定义'
    assert '[System.IO.File]::OpenRead' in content, \
        f'{source_name}: 缺少 .NET 文件流读取'
    assert '[System.Security.Cryptography.SHA256]::Create()' in content, \
        f'{source_name}: 缺少 .NET SHA256 创建'
    assert '$sha256.Dispose()' in content, \
        f'{source_name}: 缺少 SHA256 实例释放'
    assert '$stream.Dispose()' in content, \
        f'{source_name}: 缺少文件流释放'
    assert 'Get-Command Get-FileHash -ErrorAction SilentlyContinue' in content, \
        f'{source_name}: 缺少 Get-FileHash 可用性探测'
    assert 'Get-FileHash -Algorithm SHA256 -LiteralPath $filePath' in content, \
        f'{source_name}: 缺少 Get-FileHash 调用'
    assert 'certutil.exe -hashfile' in content, \
        f'{source_name}: 缺少 certutil fallback'
    assert '^[0-9A-Fa-f]{64}$' in content, \
        f'{source_name}: 缺少 64 位 hex 正则'
    assert 'throw "Get-SHA256 failed' in content, \
        f'{source_name}: 缺少 Get-SHA256 失败信息'


# ── 任务 1 测试 ──

def test_ps1_fragments_generate_sha256_function():
    """PS1 片段模块应生成 SHA256 多路径 fallback 函数"""
    from modules.ps1_fragments import generate_sha256_function_ps1

    content = generate_sha256_function_ps1()

    _assert_sha256_fallbacks(content, 'ps1_fragments.generate_sha256_function_ps1')
    assert content.count('function Get-SHA256') == 1
    assert '$errors = @()' in content
    assert '$LASTEXITCODE = 0' in content


# ── 任务 2 测试 ──

def test_ps1_fragments_generate_common_function_groups():
    """公共 PS1 片段应包含基础、状态与移动函数"""
    from modules.ps1_fragments import (
        generate_common_base_functions_ps1,
        generate_common_state_functions_ps1,
        generate_move_with_retry_ps1,
    )

    base = generate_common_base_functions_ps1()
    state = generate_common_state_functions_ps1()
    move = generate_move_with_retry_ps1()

    assert 'function Normalize-IniValue' in base
    assert 'function Assert-NotEmpty' in base
    assert 'function Write-Log' in base
    assert 'function Read-IniValue' in state
    assert 'function Write-IniValue' in state
    assert 'function Set-UpdateStatus' in state
    assert 'function Move-WithRetry' in move
    assert 'function Get-SHA256' not in base + state + move


# ── 任务 3 测试 ──

def test_ps1_fragments_generate_helper_only_function_groups():
    """Helper 独有 PS1 片段应按职责分组且不进入 Update 公共片段"""
    from modules.ps1_fragments import (
        generate_helper_argument_functions_ps1,
        generate_helper_lifecycle_functions_ps1,
        generate_helper_retry_functions_ps1,
    )

    argument = generate_helper_argument_functions_ps1()
    retry = generate_helper_retry_functions_ps1()
    lifecycle = generate_helper_lifecycle_functions_ps1()

    assert 'function Quote-Arg' in argument
    assert 'function Get-RetryOrDefault' in retry
    assert 'function Commit-Update' in lifecycle
    assert 'function Confirm-UpdateCommitted' in lifecycle
    assert 'function Restore-Backup' in lifecycle
    assert 'function Start-ProcWait' in lifecycle
    assert 'function Start-NormalAppVisible' in lifecycle
    assert 'function Start-CleanupAppVisible' in lifecycle


# ── 任务 4 测试 ──

def test_self_updater_build_runtime_paths_uses_localappdata(monkeypatch, tmp_path):
    """默认应使用 LOCALAPPDATA 下的应用 SelfUpdate 目录作为 runtime 根目录"""
    from modules.self_updater import SelfUpdater

    local_appdata = tmp_path / 'LocalAppData'
    exe = tmp_path / 'program' / 'TwoPush.exe'
    exe.parent.mkdir()
    exe.write_bytes(b'exe')
    monkeypatch.setenv('LOCALAPPDATA', str(local_appdata))

    updater = SelfUpdater(
        github_repo='NEANC/TwoPush',
        asset_pattern=r'^TwoPush-.*\.exe$',
        app_name='TwoPush',
        current_version='v1.0.0',
        proxy='',
        temp_folder='',
        logger=logging.getLogger('test_runtime_paths'),
    )

    paths = updater._build_update_runtime_paths(exe, 'v2.0.0')

    assert paths['program_dir'] == exe.parent
    assert paths['state_file'] == exe.parent / 'update_state.ini'
    assert paths['log_file'] == exe.parent / 'update.log'
    assert paths['temp_folder'] == local_appdata / 'TwoPush' / 'SelfUpdate'
    assert paths['runtime_dir'] == local_appdata / 'TwoPush' / 'SelfUpdate' / 'v2.0.0'
    assert paths['helper_ps1'] == paths['runtime_dir'] / 'TwoPush_Update_Helper.ps1'
    assert paths['update_ps1'] == paths['runtime_dir'] / 'TwoPush_Update.ps1'
    assert paths['lock_file'] == paths['runtime_dir'] / 'update_started.lock'
    assert paths['new_file'] == paths['runtime_dir'] / 'TwoPush.new.exe'
    assert paths['backup_file'] == paths['runtime_dir'] / 'TwoPush.backup.exe'


def test_self_updater_build_runtime_paths_uses_custom_temp_folder(tmp_path):
    """传入 temp_folder 时 runtime_dir 应为 temp_folder / version。"""
    from modules.self_updater import SelfUpdater

    exe = tmp_path / 'program' / 'TwoPush.exe'
    exe.parent.mkdir()
    exe.write_bytes(b'exe')
    custom_temp = tmp_path / 'custom-self-update'

    updater = SelfUpdater(
        github_repo='NEANC/TwoPush',
        asset_pattern=r'^TwoPush-.*\.exe$',
        app_name='TwoPush',
        current_version='v1.0.0',
        proxy='',
        temp_folder=str(custom_temp),
        logger=logging.getLogger('test_runtime_paths_custom'),
    )

    paths = updater._build_update_runtime_paths(exe, 'v2.0.0')

    assert paths['temp_folder'] == custom_temp
    assert paths['runtime_dir'] == custom_temp / 'v2.0.0'


def test_self_updater_build_runtime_paths_falls_back_to_program_dir(monkeypatch, tmp_path):
    """LOCALAPPDATA 不可用时应 fallback 到程序目录 SelfUpdate"""
    from modules.self_updater import SelfUpdater

    exe = tmp_path / 'program' / 'TwoPush.exe'
    exe.parent.mkdir()
    exe.write_bytes(b'exe')
    monkeypatch.delenv('LOCALAPPDATA', raising=False)

    updater = SelfUpdater(
        github_repo='NEANC/TwoPush',
        asset_pattern=r'^TwoPush-.*\.exe$',
        app_name='TwoPush',
        current_version='v1.0.0',
        proxy='',
        temp_folder='',
        logger=logging.getLogger('test_runtime_paths_fallback'),
    )

    paths = updater._build_update_runtime_paths(exe, 'v2.0.0')

    assert paths['temp_folder'] == exe.parent / 'SelfUpdate'
    assert paths['runtime_dir'] == exe.parent / 'SelfUpdate' / 'v2.0.0'


def test_main_get_self_update_root_returns_self_update_root(monkeypatch, tmp_path):
    """LOCALAPPDATA 存在时主程序应返回计划中的 SelfUpdate 根目录。"""
    import ALAS_Logs_Archive as app

    monkeypatch.setattr(app.sys, 'platform', 'win32')
    local_appdata = tmp_path / 'LocalAppData'
    monkeypatch.setenv('LOCALAPPDATA', str(local_appdata))

    assert Path(app.get_self_update_root()) == local_appdata / 'ALAS_Logs_Archive' / 'SelfUpdate'


def test_main_get_self_update_root_returns_empty_without_localappdata(monkeypatch, tmp_path):
    """Windows 且 LOCALAPPDATA 缺失时主程序不应使用 TEMP 伪造 SelfUpdate 根目录。"""
    import ALAS_Logs_Archive as app

    monkeypatch.setattr(app.sys, 'platform', 'win32')
    monkeypatch.delenv('LOCALAPPDATA', raising=False)
    monkeypatch.setenv('TEMP', str(tmp_path / 'Temp'))

    assert app.get_self_update_root() == ''


def test_main_build_updater_uses_self_update_runtime_root(monkeypatch, tmp_path):
    """主程序构建的 updater 应将运行时文件写入 SelfUpdate 版本目录。"""
    import ALAS_Logs_Archive as app

    monkeypatch.setattr(app.sys, 'platform', 'win32')
    local_appdata = tmp_path / 'LocalAppData'
    exe = tmp_path / 'program' / 'ALAS_Logs_Archive.exe'
    exe.parent.mkdir()
    exe.write_bytes(b'exe')
    monkeypatch.setenv('LOCALAPPDATA', str(local_appdata))
    monkeypatch.setattr(app, 'VERSION', 'v1.0.0')

    updater = app._build_updater(
        logging.getLogger('test_main_build_updater_runtime_root'),
        SimpleNamespace(github_proxy='', self_update_channel='stable'),
        True,
        'Nuitka',
    )

    paths = updater._build_update_runtime_paths(exe, 'v2.0.0')

    assert Path(updater.temp_folder) == local_appdata / 'ALAS_Logs_Archive' / 'SelfUpdate'
    assert paths['runtime_dir'] == local_appdata / 'ALAS_Logs_Archive' / 'SelfUpdate' / 'v2.0.0'


def test_main_build_updater_falls_back_to_program_dir_without_localappdata(monkeypatch, tmp_path):
    """_build_updater 在 LOCALAPPDATA 缺失时应回退到程序目录 SelfUpdate 版本目录。"""
    import ALAS_Logs_Archive as app

    exe = tmp_path / 'program' / 'ALAS_Logs_Archive.exe'
    exe.parent.mkdir()
    exe.write_bytes(b'exe')
    monkeypatch.setattr(app.sys, 'platform', 'win32')
    monkeypatch.delenv('LOCALAPPDATA', raising=False)
    monkeypatch.setenv('TEMP', str(tmp_path / 'Temp'))
    monkeypatch.setattr(app, 'VERSION', 'v1.0.0')

    updater = app._build_updater(
        logging.getLogger('test_main_build_updater_runtime_root_fallback'),
        SimpleNamespace(github_proxy='', self_update_channel='stable'),
        True,
        'Nuitka',
    )

    paths = updater._build_update_runtime_paths(exe, 'v2.0.0')

    assert updater.temp_folder == ''
    assert paths['runtime_dir'] == exe.parent / 'SelfUpdate' / 'v2.0.0'


def test_check_self_update_download_cache_falls_back_to_program_dir(monkeypatch, tmp_path):
    """LOCALAPPDATA 缺失时下载缓存应落在程序目录 SelfUpdate 下。"""
    import hashlib

    from modules.self_updater import SelfUpdater

    exe = tmp_path / 'program' / 'ALAS_Logs_Archive.exe'
    exe.parent.mkdir()
    exe.write_bytes(b'old')
    monkeypatch.setattr(sys, 'argv', [str(exe)])
    downloaded = b'new version content'
    new_sha256 = hashlib.sha256(downloaded).hexdigest()
    captured = {}

    def fake_download(url: str, save_path: str) -> bool:
        """模拟下载新版本文件。"""
        captured['download_url'] = url
        captured['save_path'] = Path(save_path)
        Path(save_path).write_bytes(downloaded)
        return True

    def fake_replace(tmp_path: Path, sha_path: Path, *args) -> None:
        """记录替换阶段收到的新版本缓存路径。"""
        captured['tmp_path'] = tmp_path
        captured['sha_path'] = sha_path

    monkeypatch.delenv('LOCALAPPDATA', raising=False)
    monkeypatch.setattr('modules.self_updater.get_exe_path', lambda: exe)

    updater = SelfUpdater(
        github_repo='NEANC/ALAS_Logs_Archive',
        asset_pattern=r'^ALAS_Logs_Archive-(Nuitka|PyInstaller)-v[\d.]+.*\.exe$',
        app_name='ALAS_Logs_Archive',
        current_version='v1.0.0',
        proxy='',
        temp_folder='',
        logger=logging.getLogger('test_download_cache_fallback'),
        download_func=fake_download,
        self_update_channel='stable',
        is_bundled=True,
        package_type='Nuitka',
    )
    monkeypatch.setattr(updater, '_check_system_requirements', lambda: True)
    monkeypatch.setattr(updater, '_fetch_latest_release', lambda: {
        'tag_name': 'v2.0.0',
        'assets': [{
            'name': 'ALAS_Logs_Archive-Nuitka-v2.0.0.exe',
            'browser_download_url': 'https://example.invalid/update.exe',
        }],
    })
    monkeypatch.setattr(updater, '_get_asset_sha256', lambda release, asset_name: new_sha256)
    monkeypatch.setattr(updater, '_fetch_current_release_sha256', lambda package_type: '')
    monkeypatch.setattr(updater, '_replace_executable', fake_replace)

    assert updater.check_self_update() is True

    expected_cache = exe.parent / 'SelfUpdate' / 'UpdateCache' / 'installs' / 'v2.0.0'
    assert captured['save_path'] == expected_cache / 'ALAS_Logs_Archive-v2.0.0.exe'
    assert captured['tmp_path'] == expected_cache / 'ALAS_Logs_Archive-v2.0.0.exe'
    assert captured['sha_path'] == expected_cache / 'ALAS_Logs_Archive-v2.0.0.sha256'


def test_clean_update_cache_empty_temp_folder_falls_back_to_program_dir(monkeypatch, tmp_path):
    """空 temp_folder 清理程序目录 SelfUpdate 缓存，且在目录为空时删除 SelfUpdate。"""
    from modules.self_updater import SelfUpdater

    exe = tmp_path / 'program' / 'ALAS_Logs_Archive.exe'
    exe.parent.mkdir()
    exe.write_bytes(b'exe')
    program_root = exe.parent / 'SelfUpdate'
    program_cache = program_root / 'UpdateCache'
    relative_cwd = tmp_path / 'cwd'
    relative_cache = relative_cwd / 'UpdateCache'
    program_cache.mkdir(parents=True)
    relative_cache.mkdir(parents=True)
    (program_cache / 'cached.txt').write_text('program cache', encoding='utf-8')
    (relative_cache / 'cached.txt').write_text('relative cache', encoding='utf-8')

    monkeypatch.chdir(relative_cwd)
    monkeypatch.setattr('modules.self_updater.get_exe_path', lambda: exe)

    SelfUpdater.clean_update_cache('', logging.getLogger('test_clean_cache_fallback'))

    assert not program_cache.exists()
    assert not program_root.exists()
    assert relative_cache.exists()


def test_clean_update_cache_keeps_non_empty_temp_folder(monkeypatch, tmp_path):
    """SelfUpdate 目录中还有其他文件时，不应删除 temp_folder。"""
    from modules.self_updater import SelfUpdater

    exe = tmp_path / 'program' / 'ALAS_Logs_Archive.exe'
    exe.parent.mkdir()
    exe.write_bytes(b'exe')
    program_root = exe.parent / 'SelfUpdate'
    program_cache = program_root / 'UpdateCache'
    program_extra = program_root / 'keep.txt'
    program_cache.mkdir(parents=True)
    program_extra.write_text('keep me', encoding='utf-8')
    (program_cache / 'cached.txt').write_text('program cache', encoding='utf-8')

    monkeypatch.setattr('modules.self_updater.get_exe_path', lambda: exe)

    SelfUpdater.clean_update_cache('', logging.getLogger('test_clean_cache_keep_root'))

    assert not program_cache.exists()
    assert program_root.exists()
    assert program_extra.exists()


def test_self_updater_ps_quote_escapes_powershell_special_chars(tmp_path):
    """PowerShell 双引号字符串路径应转义变量、反引号和双引号。"""
    from modules.self_updater import SelfUpdater

    path = tmp_path / 'Dir $Name' / 'tick`dir' / 'quote"dir'

    assert SelfUpdater._ps_quote(path) == str(path).replace('`', '``').replace('$', '`$').replace('"', '`"')


def test_generated_update_scripts_escape_injected_special_chars(tmp_path):
    """生成脚本注入特殊字符路径时应使用 PowerShell 转义结果。"""
    from modules.self_updater import SelfUpdater

    program_dir = tmp_path / 'program $root'
    runtime_dir = tmp_path / 'runtime`root' / 'version $name'
    program_dir.mkdir()
    runtime_dir.mkdir(parents=True)

    updater = SelfUpdater(
        github_repo='NEANC/TwoPush',
        asset_pattern=r'^TwoPush-.*\.exe$',
        app_name='TwoPush',
        current_version='v1.0.0',
        proxy='',
        temp_folder='',
        logger=logging.getLogger('test_escaped_injected_paths'),
    )
    paths = {
        'state_file': program_dir / 'update_state.ini',
        'log_file': program_dir / 'update.log',
        'runtime_dir': runtime_dir,
        'helper_ps1': runtime_dir / 'TwoPush_Update_Helper.ps1',
        'update_ps1': runtime_dir / 'TwoPush_Update.ps1',
        'lock_file': runtime_dir / 'update_started.lock',
    }

    updater._generate_helper_ps1(paths)
    updater._generate_update_ps1(paths)

    helper_text = paths['helper_ps1'].read_text(encoding='utf-8-sig')
    update_text = paths['update_ps1'].read_text(encoding='utf-8-sig')

    assert '$stateFile = "' + SelfUpdater._ps_quote(paths['state_file']) + '"' in helper_text
    assert '$runtimeDir = "' + SelfUpdater._ps_quote(paths['runtime_dir']) + '"' in helper_text
    assert '$stateFile  = "' + SelfUpdater._ps_quote(paths['state_file']) + '"' in update_text
    assert '$runtimeDir = "' + SelfUpdater._ps_quote(paths['runtime_dir']) + '"' in update_text


# ── 任务 5 测试 ──

def test_generated_update_scripts_use_injected_absolute_paths(tmp_path):
    """生成的 PS1 应使用注入路径，不再从 scriptDir 推导 state/log"""
    from modules.self_updater import SelfUpdater

    program_dir = tmp_path / 'program'
    runtime_dir = tmp_path / 'runtime' / 'v2.0.0'
    program_dir.mkdir()
    runtime_dir.mkdir(parents=True)

    updater = SelfUpdater(
        github_repo='NEANC/TwoPush',
        asset_pattern=r'^TwoPush-.*\.exe$',
        app_name='TwoPush',
        current_version='v1.0.0',
        proxy='',
        temp_folder='',
        logger=logging.getLogger('test_injected_paths'),
    )
    paths = {
        'state_file': program_dir / 'update_state.ini',
        'log_file': program_dir / 'update.log',
        'runtime_dir': runtime_dir,
        'helper_ps1': runtime_dir / 'TwoPush_Update_Helper.ps1',
        'update_ps1': runtime_dir / 'TwoPush_Update.ps1',
        'lock_file': runtime_dir / 'update_started.lock',
    }

    updater._generate_helper_ps1(paths)
    updater._generate_update_ps1(paths)

    helper_text = paths['helper_ps1'].read_text(encoding='utf-8-sig')
    update_text = paths['update_ps1'].read_text(encoding='utf-8-sig')

    # 应使用注入路径
    assert '$stateFile = "' + str(paths['state_file']) + '"' in helper_text
    assert '$logFile   = "' + str(paths['log_file']) + '"' in helper_text
    assert '$lockFile   = "' + str(paths['lock_file']) + '"' in helper_text
    assert '$updatePs1 = "' + str(paths['update_ps1']) + '"' in helper_text
    assert '$stateFile  = "' + str(paths['state_file']) + '"' in update_text
    assert '$logFile    = "' + str(paths['log_file']) + '"' in update_text
    # 不应再从 $scriptDir 推导状态文件路径
    assert '$stateFile = Join-Path $scriptDir "update_state.ini"' not in helper_text
    assert '$stateFile = Join-Path $scriptDir "update_state.ini"' not in update_text


# ── Helper 提交边界与异步 cleanup 启动测试 ──

def test_helper_success_path_commits_then_starts_cleanup(tmp_path):
    """Helper 应确认提交后携带自身 PID 异步启动 cleanup。"""
    from modules.self_updater import SelfUpdater

    updater = SelfUpdater(
        github_repo='NEANC/TwoPush',
        asset_pattern=r'^TwoPush-.*\.exe$',
        app_name='TwoPush',
        current_version='v1.0.0',
        proxy='',
        temp_folder=str(tmp_path / 'self-update-root'),
        logger=logging.getLogger('test_helper_commit_cleanup'),
    )
    paths = updater._build_update_runtime_paths(
        tmp_path / 'ALAS_Logs_Archive.exe', 'v2.0.0'
    )
    paths['runtime_dir'].mkdir(parents=True)
    updater._generate_helper_ps1(paths)
    content = paths['helper_ps1'].read_text(encoding='utf-8-sig')

    assert content.index('Commit-Update') < content.index('Confirm-UpdateCommitted')
    assert '--self-update-cleanup' in content
    assert '--self-update-parent-pid' in content
    assert '"$PID"' in content
    assert 'Start-CleanupAppVisible' in content
    # 可见启动需将启动错误转为终止错误，确保 Helper 能记录 cleanup 启动失败
    assert "ErrorAction = 'Stop'" in content
    # 主流程真实调用 Commit-Update 并检查返回值
    assert 'if (-not (Commit-Update))' in content
    # 成功路径（Commit-Update 到 exit 0）不再直接普通启动主程序
    # （Start-NormalAppVisible 仅保留在回滚分支）
    success_start = content.index('if (-not (Commit-Update))')
    success_exit = content.index('exit 0', success_start)
    success_section = content[success_start:success_exit]
    assert 'Start-NormalAppVisible' not in success_section
    assert 'Start-CleanupAppVisible' in success_section
    # 成功路径异步启动 cleanup 后立即退出，不等待其退出码
    assert 'WaitForExit' not in success_section
    assert '$LASTEXITCODE' not in success_section
    # verify 非 0 路径仍保留回滚兜底
    assert 'Restore-Backup "verify failed' in content

    # 提交后的 cleanup 启动阶段异常不流入回滚：cleanup 启动与 exit 0 之间没有 Restore-Backup
    cleanup_start = content.index('Start-CleanupAppVisible $target')
    commit_exit = content.index('exit 0', cleanup_start)
    cleanup_stage = content[cleanup_start:commit_exit]
    assert 'Restore-Backup' not in cleanup_stage
    # 该阶段由独立 try/catch 保护（catch 出现在 exit 0 之前）
    assert content.index('catch {', cleanup_start) < commit_exit


def test_replace_executable_writes_runtime_paths_to_state(monkeypatch, tmp_path):
    """替换准备阶段应将 runtime 路径写入 update_state.ini"""
    from modules.config_self_updater import UpdateState
    from modules.self_updater import SelfUpdater

    exe = tmp_path / 'program' / 'TwoPush.exe'
    exe.parent.mkdir()
    exe.write_bytes(b'old')
    tmp_new = tmp_path / 'downloaded.exe'
    tmp_new.write_bytes(b'new')
    sha = tmp_path / 'downloaded.sha256'
    sha.write_text('hash', encoding='utf-8')
    custom_temp = tmp_path / 'self-update-root'

    monkeypatch.setattr('modules.self_updater.get_exe_path', lambda: exe)
    monkeypatch.setattr('modules.self_updater.os.getpid', lambda: 1234)
    monkeypatch.setattr('modules.self_updater.subprocess.CREATE_NEW_PROCESS_GROUP', 0, raising=False)
    monkeypatch.setattr('modules.self_updater.subprocess.CREATE_NO_WINDOW', 0, raising=False)

    class FakeProc:
        returncode = None
        def poll(self):
            return None
        def kill(self):
            return None

    def fake_popen(*args, **kwargs):
        lock_file = custom_temp / 'v2.0.0' / 'update_started.lock'
        lock_file.parent.mkdir(parents=True, exist_ok=True)
        lock_file.write_text('started', encoding='utf-8')
        return FakeProc()

    monkeypatch.setattr('modules.self_updater.subprocess.Popen', fake_popen)
    monkeypatch.setattr(sys, 'argv', [str(exe)])

    updater = SelfUpdater(
        github_repo='NEANC/TwoPush',
        asset_pattern=r'^TwoPush-.*\.exe$',
        app_name='TwoPush',
        current_version='v1.0.0',
        proxy='',
        temp_folder=str(custom_temp),
        logger=logging.getLogger('test_replace_runtime_state'),
    )

    updater._replace_executable(tmp_new, sha, 'v2.0.0', 'oldhash', 'newhash')

    state = UpdateState.load()
    assert state is not None
    assert state['runtime_dir'] == str(custom_temp / 'v2.0.0')
    assert state['helper_ps1'] == str(custom_temp / 'v2.0.0' / 'TwoPush_Update_Helper.ps1')
    assert state['update_ps1'] == str(custom_temp / 'v2.0.0' / 'TwoPush_Update.ps1')
    assert state['lock_file'] == str(custom_temp / 'v2.0.0' / 'update_started.lock')
    assert state['new_file'] == str(custom_temp / 'v2.0.0' / 'TwoPush.new.exe')
    assert state['backup_file'] == str(custom_temp / 'v2.0.0' / 'TwoPush.backup.exe')


def test_replace_executable_aborts_when_initial_state_save_fails(monkeypatch, tmp_path):
    """状态文件首次写入失败时中止替换流程，不生成更新脚本也不启动 helper。"""
    from modules.self_updater import SelfUpdater

    exe = tmp_path / 'program' / 'TwoPush.exe'
    exe.parent.mkdir()
    exe.write_bytes(b'old')
    tmp_new = tmp_path / 'downloaded.exe'
    tmp_new.write_bytes(b'new')
    sha = tmp_path / 'downloaded.sha256'
    sha.write_text('hash', encoding='utf-8')
    custom_temp = tmp_path / 'self-update-root'

    monkeypatch.setattr('modules.self_updater.get_exe_path', lambda: exe)
    monkeypatch.setattr('modules.self_updater.os.getpid', lambda: 1234)
    monkeypatch.setattr('modules.self_updater.subprocess.CREATE_NEW_PROCESS_GROUP', 0, raising=False)
    monkeypatch.setattr('modules.self_updater.subprocess.CREATE_NO_WINDOW', 0, raising=False)
    monkeypatch.setattr('modules.self_updater.UpdateState.save',
                        mock.Mock(return_value=False))
    popen = mock.Mock()
    monkeypatch.setattr('modules.self_updater.subprocess.Popen', popen)
    monkeypatch.setattr(sys, 'argv', [str(exe)])

    updater = SelfUpdater(
        github_repo='NEANC/TwoPush',
        asset_pattern=r'^TwoPush-.*\.exe$',
        app_name='TwoPush',
        current_version='v1.0.0',
        proxy='',
        temp_folder=str(custom_temp),
        logger=logging.getLogger('test_replace_save_fail'),
    )

    with pytest.raises(RuntimeError):
        updater._replace_executable(tmp_new, sha, 'v2.0.0', 'oldhash', 'newhash')
    popen.assert_not_called()


def test_replace_executable_aborts_when_helper_started_transition_fails(monkeypatch, tmp_path):
    """helper_started 状态持久化失败时中止替换流程，不启动 helper。"""
    from modules.self_updater import SelfUpdater

    exe = tmp_path / 'program' / 'TwoPush.exe'
    exe.parent.mkdir()
    exe.write_bytes(b'old')
    tmp_new = tmp_path / 'downloaded.exe'
    tmp_new.write_bytes(b'new')
    sha = tmp_path / 'downloaded.sha256'
    sha.write_text('hash', encoding='utf-8')
    custom_temp = tmp_path / 'self-update-root'

    monkeypatch.setattr('modules.self_updater.get_exe_path', lambda: exe)
    monkeypatch.setattr('modules.self_updater.os.getpid', lambda: 1234)
    monkeypatch.setattr('modules.self_updater.subprocess.CREATE_NEW_PROCESS_GROUP', 0, raising=False)
    monkeypatch.setattr('modules.self_updater.subprocess.CREATE_NO_WINDOW', 0, raising=False)
    # 首次 save() 正常写入，仅 helper_started 状态转换持久化失败
    monkeypatch.setattr('modules.self_updater.UpdateState.transition',
                        mock.Mock(return_value=False))
    popen = mock.Mock()
    monkeypatch.setattr('modules.self_updater.subprocess.Popen', popen)
    monkeypatch.setattr(sys, 'argv', [str(exe)])

    updater = SelfUpdater(
        github_repo='NEANC/TwoPush',
        asset_pattern=r'^TwoPush-.*\.exe$',
        app_name='TwoPush',
        current_version='v1.0.0',
        proxy='',
        temp_folder=str(custom_temp),
        logger=logging.getLogger('test_replace_transition_fail'),
    )

    with pytest.raises(RuntimeError):
        updater._replace_executable(tmp_new, sha, 'v2.0.0', 'oldhash', 'newhash')
    popen.assert_not_called()


# ── 任务 6 测试 ──

def test_cleanup_update_residue_removes_recorded_runtime_files(monkeypatch, tmp_path):
    """清理更新残留时应只删除状态文件记录的运行时文件"""
    from modules.config_self_updater import UpdateState
    from modules.self_updater import SelfUpdater

    program_dir = tmp_path / 'program'
    runtime_dir = tmp_path / 'runtime' / 'v2.0.0'
    program_dir.mkdir()
    runtime_dir.mkdir(parents=True)

    target = program_dir / 'TwoPush.exe'
    target.write_bytes(b'target')
    helper = runtime_dir / 'TwoPush_Update_Helper.ps1'
    update = runtime_dir / 'TwoPush_Update.ps1'
    lock = runtime_dir / 'update_started.lock'
    new_file = runtime_dir / 'TwoPush.new.exe'
    backup = runtime_dir / 'TwoPush.backup.exe'
    foreign = program_dir / 'Other_Update_Helper.ps1'

    for path in [helper, update, lock, new_file, backup, foreign]:
        path.write_text('test', encoding='utf-8')

    monkeypatch.setattr(sys, 'argv', [str(target)])
    state = UpdateState()
    state['state'] = 'verified'
    state['target'] = str(target)
    state['runtime_dir'] = str(runtime_dir)
    state['helper_ps1'] = str(helper)
    state['update_ps1'] = str(update)
    state['lock_file'] = str(lock)
    state['new_file'] = str(new_file)
    state['backup_file'] = str(backup)
    state.save()

    log_file = program_dir / 'update.log'
    log_file.write_text('log', encoding='utf-8')

    SelfUpdater._cleanup_update_residue(logging.getLogger('test_cleanup_runtime'))

    assert not helper.exists()
    assert not update.exists()
    assert not lock.exists()
    assert not new_file.exists()
    assert not backup.exists()
    assert not runtime_dir.exists()
    assert not (program_dir / 'update_state.ini').exists()
    assert not log_file.exists()
    assert foreign.exists()


def test_cleanup_update_residue_removes_legacy_program_dir_files(monkeypatch, tmp_path):
    """清理旧版终态状态时应删除程序目录中的旧布局残留。"""
    from modules.self_updater import SelfUpdater

    program_dir = tmp_path / 'program'
    program_dir.mkdir()

    target = program_dir / 'ALAS_Logs_Archive.exe'
    helper = program_dir / 'ALAS_Logs_Archive_Update_Helper.ps1'
    update = program_dir / 'ALAS_Logs_Archive_Update.ps1'
    lock = program_dir / 'update_started.lock'
    new_file = program_dir / 'ALAS_Logs_Archive.new.exe'
    backup = program_dir / 'ALAS_Logs_Archive.backup.exe'
    log_file = program_dir / 'update.log'
    foreign = program_dir / 'Other_Update_Helper.ps1'
    state_file = program_dir / 'update_state.ini'

    target.write_bytes(b'target')
    for path in [helper, update, lock, new_file, backup, log_file, foreign]:
        path.write_text('test', encoding='utf-8')

    monkeypatch.setattr(sys, 'argv', [str(target)])
    state_file.write_text(
        '[State]\n'
        'state = verified\n'
        '\n'
        '[Files]\n'
        f'target = {target}\n'
        f'new_file = {new_file}\n'
        f'backup_file = {backup}\n'
        '\n'
        '[Version]\n'
        '\n'
        '[Retry]\n'
        'retry_count = 0\n'
        'max_retry = 3\n',
        encoding='utf-8',
    )
    state_content = state_file.read_text(encoding='utf-8')
    for key in ['runtime_dir', 'helper_ps1', 'update_ps1', 'lock_file']:
        assert key not in state_content

    SelfUpdater._cleanup_update_residue(logging.getLogger('test_cleanup_legacy'))

    assert not helper.exists()
    assert not update.exists()
    assert not lock.exists()
    assert not new_file.exists()
    assert not backup.exists()
    assert not log_file.exists()
    assert not (program_dir / 'update_state.ini').exists()
    assert foreign.exists()


def test_cleanup_update_residue_does_not_use_legacy_layout_when_runtime_fields_partial(monkeypatch, tmp_path):
    """运行时新增字段不全为空时不应按旧布局清理程序目录文件。"""
    from modules.self_updater import SelfUpdater

    program_dir = tmp_path / 'program'
    runtime_dir = tmp_path / 'runtime' / 'v2.0.0'
    program_dir.mkdir()
    runtime_dir.mkdir(parents=True)

    target = program_dir / 'ALAS_Logs_Archive.exe'
    legacy_helper = program_dir / 'ALAS_Logs_Archive_Update_Helper.ps1'
    legacy_update = program_dir / 'ALAS_Logs_Archive_Update.ps1'
    legacy_lock = program_dir / 'update_started.lock'
    runtime_helper = runtime_dir / 'ALAS_Logs_Archive_Update_Helper.ps1'
    runtime_update = runtime_dir / 'ALAS_Logs_Archive_Update.ps1'
    state_file = program_dir / 'update_state.ini'

    target.write_bytes(b'target')
    for path in [legacy_helper, legacy_update, legacy_lock, runtime_helper, runtime_update]:
        path.write_text('test', encoding='utf-8')

    monkeypatch.setattr(sys, 'argv', [str(target)])
    state_file.write_text(
        '[State]\n'
        'state = verified\n'
        '\n'
        '[Files]\n'
        f'target = {target}\n'
        f'runtime_dir = {runtime_dir}\n'
        f'helper_ps1 = {runtime_helper}\n'
        f'update_ps1 = {runtime_update}\n'
        '\n'
        '[Version]\n'
        '\n'
        '[Retry]\n'
        'retry_count = 0\n'
        'max_retry = 3\n',
        encoding='utf-8',
    )

    result = SelfUpdater._cleanup_update_residue(
        logging.getLogger('test_cleanup_partial_runtime'))

    assert legacy_helper.exists()
    assert legacy_update.exists()
    assert legacy_lock.exists()
    assert not runtime_helper.exists()
    assert not runtime_update.exists()
    assert not state_file.exists()

    assert result.success is True
    assert not any('legacy' in p or p.endswith('_Update_Helper.ps1')
                   for p in result.failed_paths)


def test_cleanup_update_residue_keeps_runtime_dir_when_not_verified(monkeypatch, tmp_path):
    """更新未 verified 时不应主动清理 runtime_dir"""
    from modules.config_self_updater import UpdateState
    from modules.self_updater import SelfUpdater

    program_dir = tmp_path / 'program'
    runtime_dir = tmp_path / 'runtime' / 'v2.0.0'
    program_dir.mkdir()
    runtime_dir.mkdir(parents=True)
    target = program_dir / 'TwoPush.exe'
    target.write_bytes(b'target')
    backup = runtime_dir / 'TwoPush.backup.exe'
    backup.write_text('backup', encoding='utf-8')

    monkeypatch.setattr(sys, 'argv', [str(target)])
    state = UpdateState()
    state['state'] = 'replacing'
    state['target'] = str(target)
    state['runtime_dir'] = str(runtime_dir)
    state['backup_file'] = str(backup)
    state.save()

    SelfUpdater._cleanup_update_residue(logging.getLogger('test_cleanup_not_verified'))

    assert runtime_dir.exists()
    assert backup.exists()
    assert (program_dir / 'update_state.ini').exists()


def test_cleanup_update_residue_removes_runtime_files_after_rollback_done(monkeypatch, tmp_path):
    """回滚完成终态也应清理状态文件记录的运行时残留。"""
    from modules.config_self_updater import UpdateState
    from modules.self_updater import SelfUpdater

    program_dir = tmp_path / 'program'
    runtime_dir = tmp_path / 'runtime' / 'v2.0.0'
    program_dir.mkdir()
    runtime_dir.mkdir(parents=True)

    target = program_dir / 'TwoPush.exe'
    target.write_bytes(b'target')
    helper = runtime_dir / 'TwoPush_Update_Helper.ps1'
    update = runtime_dir / 'TwoPush_Update.ps1'
    lock = runtime_dir / 'update_started.lock'
    new_file = runtime_dir / 'TwoPush.new.exe'
    backup = runtime_dir / 'TwoPush.backup.exe'

    for path in [helper, update, lock, new_file, backup]:
        path.write_text('test', encoding='utf-8')

    monkeypatch.setattr(sys, 'argv', [str(target)])
    state = UpdateState()
    state['state'] = 'rollback_done'
    state['target'] = str(target)
    state['runtime_dir'] = str(runtime_dir)
    state['helper_ps1'] = str(helper)
    state['update_ps1'] = str(update)
    state['lock_file'] = str(lock)
    state['new_file'] = str(new_file)
    state['backup_file'] = str(backup)
    state.save()

    log_file = program_dir / 'update.log'
    log_file.write_text('log', encoding='utf-8')

    SelfUpdater._cleanup_update_residue(logging.getLogger('test_cleanup_rollback_done'))

    assert not helper.exists()
    assert not update.exists()
    assert not lock.exists()
    assert not new_file.exists()
    assert not backup.exists()
    assert not runtime_dir.exists()
    assert not log_file.exists()
    assert not (program_dir / 'update_state.ini').exists()


# ── 任务 7 测试 ──

def test_rollback_uses_backup_file_in_runtime_dir(monkeypatch, tmp_path):
    """回滚应使用状态文件中 runtime_dir 内的 backup_file。"""
    from modules.config_self_updater import UpdateState
    from modules.self_updater import SelfUpdater

    program_dir = tmp_path / 'program'
    runtime_dir = tmp_path / 'runtime' / 'v2.0.0'
    program_dir.mkdir()
    runtime_dir.mkdir(parents=True)
    target = program_dir / 'TwoPush.exe'
    backup = runtime_dir / 'TwoPush.backup.exe'
    target.write_bytes(b'broken')
    backup.write_bytes(b'old')

    monkeypatch.setattr(sys, 'argv', [str(target)])
    state = UpdateState()
    state['state'] = 'failed_disabled'
    state['target'] = str(target)
    state['runtime_dir'] = str(runtime_dir)
    state['backup_file'] = str(backup)
    state.save()

    assert SelfUpdater.rollback(logging.getLogger('test_rollback_runtime')) is True
    assert target.read_bytes() == b'old'
    assert not backup.exists()


def test_rollback_keeps_backup_when_rollback_done_persist_fails(monkeypatch, tmp_path):
    """文件已恢复但状态尚未写入时，不能移除备份或允许启动清理。"""
    from modules.config_self_updater import UpdateState
    from modules.self_updater import SelfUpdater

    program_dir = tmp_path / 'program'
    runtime_dir = tmp_path / 'runtime' / 'v2.0.0'
    program_dir.mkdir()
    runtime_dir.mkdir(parents=True)
    target = program_dir / 'TwoPush.exe'
    backup = runtime_dir / 'TwoPush.backup.exe'
    target.write_bytes(b'broken')
    backup.write_bytes(b'old')

    monkeypatch.setattr(sys, 'argv', [str(target)])
    state = UpdateState()
    state['state'] = 'failed_disabled'
    state['target'] = str(target)
    state['runtime_dir'] = str(runtime_dir)
    state['backup_file'] = str(backup)
    state.save()

    monkeypatch.setattr('modules.self_updater.UpdateState.transition',
                        mock.Mock(return_value=False))

    assert SelfUpdater.rollback(logging.getLogger('test_rollback_persist_fail')) is False
    assert target.read_bytes() == b'old'
    assert backup.read_bytes() == b'old'


# ── 完整清理协调与失败保留测试 ──

def test_cleanup_self_update_runs_residue_before_cache(monkeypatch):
    """完整清理应先处理运行时残留，再清理缓存。"""
    from modules.self_updater import CleanupResult
    from modules.self_updater import SelfUpdater

    calls = []
    residue_result = CleanupResult(cleaned_paths=["runtime"])
    cache_result = CleanupResult(cleaned_paths=["cache"])

    monkeypatch.setattr(
        SelfUpdater,
        "_cleanup_update_residue",
        lambda logger: calls.append("residue") or residue_result,
    )
    monkeypatch.setattr(
        SelfUpdater,
        "clean_update_cache",
        lambda root, logger: calls.append("cache") or cache_result,
    )

    result = SelfUpdater.cleanup_self_update("C:/SelfUpdate", logging.getLogger("test"))

    assert calls == ["residue", "cache"]
    assert result.success is True
    assert result.cleaned_paths == ["runtime", "cache"]


def test_clean_update_cache_reports_failed_path(monkeypatch, tmp_path):
    """缓存删除失败时应返回失败路径。"""
    from modules.self_updater import SelfUpdater

    cache_dir = tmp_path / "SelfUpdate" / "UpdateCache"
    cache_dir.mkdir(parents=True)
    monkeypatch.setattr(
        "modules.self_updater.shutil.rmtree",
        mock.Mock(side_effect=OSError("locked")),
    )

    result = SelfUpdater.clean_update_cache(
        str(cache_dir.parent), logging.getLogger("test")
    )

    assert result.success is False
    assert str(cache_dir) in result.failed_paths
    assert result.cache_deleted is False


def test_cleanup_update_residue_keeps_state_when_file_delete_fails(
        monkeypatch, tmp_path):
    """运行时文件删除失败时应保留 verified 状态和精确路径。"""
    from modules.config_self_updater import UpdateState
    from modules.self_updater import SelfUpdater

    program_dir = tmp_path / "program"
    runtime_dir = tmp_path / "SelfUpdate" / "v2.0.0"
    program_dir.mkdir()
    runtime_dir.mkdir(parents=True)
    target = program_dir / "ALAS_Logs_Archive.exe"
    helper = runtime_dir / "ALAS_Logs_Archive_Update_Helper.ps1"
    target.write_bytes(b"exe")
    helper.write_text("helper", encoding="utf-8")
    monkeypatch.setattr(sys, "argv", [str(target)])

    state = UpdateState()
    state["state"] = "verified"
    state["target"] = str(target)
    state["runtime_dir"] = str(runtime_dir)
    state["helper_ps1"] = str(helper)
    state.save()

    original_unlink = Path.unlink

    def fail_helper(path, *args, **kwargs):
        if path == helper:
            raise OSError("locked")
        return original_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", fail_helper)
    result = SelfUpdater._cleanup_update_residue(logging.getLogger("test"))

    assert result.success is False
    assert str(helper) in result.failed_paths
    assert helper.exists()
    assert (program_dir / "update_state.ini").exists()
    assert UpdateState.load()["helper_ps1"] == str(helper)
    assert str(runtime_dir) in result.failed_paths
    assert result.state_deleted is False


def test_rollback_keeps_target_if_restore_fails(tmp_path, monkeypatch):
    """替换失败时原目标和备份都应存在。"""
    from modules.config_self_updater import UpdateState
    from modules.self_updater import SelfUpdater

    target, backup = tmp_path / 'program.exe', tmp_path / 'backup.exe'
    target.write_bytes(b'new')
    backup.write_bytes(b'old')
    monkeypatch.setattr(sys, 'argv', [str(target)])
    state = UpdateState()
    state['target'], state['backup_file'] = str(target), str(backup)
    assert state.transition('pending_new_verify')

    def locked(src, dst):
        """模拟 Windows 文件锁阻止最后一步更名。"""
        raise PermissionError("locked")

    monkeypatch.setattr(os, 'rename', locked)
    monkeypatch.setattr(os, 'replace', locked)
    assert not SelfUpdater.rollback()
    assert target.read_bytes() == b'new'
    assert backup.read_bytes() == b'old'
    assert UpdateState.load()['state'] == 'pending_new_verify'


@pytest.mark.skipif(sys.platform != "win32", reason="Windows PowerShell 5.1")
@pytest.mark.parametrize("locked", [True, False])
def test_powershell_commit_preserves_backup_until_cleanup(tmp_path, monkeypatch, locked):
    """在真实状态文件上验证提交与清理边界，锁定时不能删除备份。"""
    from modules.config_self_updater import UpdateState
    from modules.ps1_fragments import (
        generate_common_base_functions_ps1, generate_common_state_functions_ps1,
        generate_helper_lifecycle_functions_ps1,
    )

    monkeypatch.setattr(sys, "argv", [str(tmp_path / "app.exe")])
    backup = tmp_path / "backup.exe"
    backup.write_bytes(b"old")
    state = UpdateState()
    state["backup_file"] = str(backup)
    assert state.transition("pending_new_verify")
    script = (generate_common_base_functions_ps1() + generate_common_state_functions_ps1()
              + generate_helper_lifecycle_functions_ps1() + r"""
$stateFile = Join-Path $PWD 'update_state.ini'
$logFile = Join-Path $PWD 'update.log'
$lockFile = Join-Path $PWD 'update_started.lock'
if ($env:TEST_LOCK -eq '1') {
    $lock = [IO.File]::Open($stateFile, 'Open', 'Read', 'Read')
}
try {
    if (Commit-Update) { exit 0 }
    exit 1
} finally {
    if ($lock) { $lock.Dispose() }
}
""")
    result = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                            cwd=tmp_path, env=dict(os.environ, TEST_LOCK=str(int(locked))),
                            timeout=30, capture_output=True)
    assert result.returncode == int(locked), result.stderr
    assert UpdateState.load()["state"] == ("pending_new_verify" if locked else "verified")
    assert backup.read_bytes() == b"old"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows PowerShell 5.1")
def test_powershell_locked_backup_keeps_current_target(tmp_path):
    """真实占用备份文件时，移动失败不能破坏原目标。"""
    from modules.ps1_fragments import generate_move_with_retry_ps1

    target, backup = tmp_path / "app.exe", tmp_path / "backup.exe"
    target.write_bytes(b"current")
    backup.write_bytes(b"previous")
    script = generate_move_with_retry_ps1() + r"""
$src = Join-Path $PWD 'backup.exe'
$dst = Join-Path $PWD 'app.exe'
$lock = [IO.File]::Open($src, 'Open', 'Read', 'None')
try {
    Move-WithRetry $src $dst 1
    exit 1
} catch {
    exit 0
} finally {
    $lock.Dispose()
}
"""
    result = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                            cwd=tmp_path, timeout=30, capture_output=True)
    assert result.returncode == 0
    assert target.read_bytes() == b"current"
    assert backup.read_bytes() == b"previous"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows PowerShell 5.1")
@pytest.mark.parametrize("locked", [False, True])
def test_generated_update_checks_state_before_replacement(tmp_path, monkeypatch, locked):
    """在隔离目录实际执行生成的脚本，状态不可写时禁止替换。"""
    from modules.config_self_updater import UpdateState
    from modules.self_updater import SelfUpdater
    from modules.self_utils import calculate_sha256

    target = tmp_path / "主程序.exe"
    target.write_bytes(b"original")
    monkeypatch.setattr(sys, "argv", [str(target)])
    updater = SelfUpdater("owner/demo", "demo", "demo", "v1.0.0", "", str(tmp_path / "cache"),
                          logging.getLogger("test"))
    paths = updater._build_update_runtime_paths(target, "v2.0.0")
    paths["runtime_dir"].mkdir()
    paths["new_file"].write_bytes(b"next")
    state = UpdateState()
    state["target"] = str(target)
    for key in ("new_file", "backup_file"):
        state[key] = str(paths[key])
    state["new_sha256"] = calculate_sha256(paths["new_file"])
    assert state.transition("helper_started")
    updater._generate_update_ps1(paths)
    script = paths["update_ps1"].read_bytes()
    assert script.startswith(b"\xef\xbb\xbf") and b"\n" not in script.replace(b"\r\n", b"")
    script = script.decode("utf-8-sig")
    if locked:
        script = "$lock = [IO.File]::Open((Join-Path $PWD 'update_state.ini'), 'Open', 'Read', 'Read')\n" + script
    result = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                            cwd=tmp_path, timeout=30, capture_output=True)
    if locked:
        assert result.returncode != 0
        assert target.read_bytes() == b"original"
        assert paths["new_file"].read_bytes() == b"next"
    else:
        assert result.returncode == 0, result.stderr
        assert target.read_bytes() == b"next"
        assert paths["backup_file"].read_bytes() == b"original"


@pytest.mark.parametrize("force", [False, True])
def test_pending_state_blocks_next_update(tmp_path, monkeypatch, force):
    """上一次替换未恢复时，自动与强制更新均不能覆盖原有状态。"""
    from modules.config_self_updater import UpdateState
    from modules.self_updater import SelfUpdater

    monkeypatch.setattr(sys, "argv", [str(tmp_path / "program.exe")])
    assert UpdateState().transition("pending_new_verify")
    updater = SelfUpdater("owner/demo", "demo", "demo", "v1.0.0", "", str(tmp_path),
                          logging.getLogger("test"), is_bundled=True)
    monkeypatch.setattr(updater, "_check_system_requirements", lambda: True)
    fetch = mock.Mock(return_value=None)
    monkeypatch.setattr(updater, "_fetch_latest_release", fetch)
    assert not updater.check_self_update(force=force)
    fetch.assert_not_called()
    assert UpdateState.load()["state"] == "pending_new_verify"


@pytest.mark.parametrize("stage", ["downloaded_verified", "helper_started"])
def test_interrupted_before_replacement_keeps_original(tmp_path, monkeypatch, stage):
    """在生成备份前中断，保留仍完好的原程序并结束本次更新。"""
    from modules.config_self_updater import UpdateState
    from modules.self_updater import SelfUpdater

    target = tmp_path / "program.exe"
    target.write_bytes(b"original")
    monkeypatch.setattr(sys, "argv", [str(target)])
    state = UpdateState()
    state["target"], state["backup_file"] = str(target), str(tmp_path / "backup.exe")
    assert state.transition(stage)
    assert SelfUpdater.rollback()
    assert target.read_bytes() == b"original"
    assert UpdateState.load()["state"] == "rollback_done"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows PowerShell 5.1")
def test_powershell_rollback_preserves_backup_on_state_error(tmp_path, monkeypatch):
    """模拟恢复后无法提交状态，不允许丢掉最后的备份或继续重试。"""
    from modules.config_self_updater import UpdateState
    from modules.ps1_fragments import (
        generate_common_base_functions_ps1, generate_common_state_functions_ps1,
        generate_helper_lifecycle_functions_ps1, generate_move_with_retry_ps1,
    )

    target, backup = tmp_path / "a.exe", tmp_path / "b.exe"
    target.write_bytes(b"bad")
    backup.write_bytes(b"good")
    monkeypatch.setattr(sys, "argv", [str(target)])
    state = UpdateState()
    state["target"], state["backup_file"] = str(target), str(backup)
    assert state.transition("pending_new_verify")
    script = (generate_common_base_functions_ps1() + generate_common_state_functions_ps1()
              + generate_move_with_retry_ps1() + generate_helper_lifecycle_functions_ps1() + r"""
$stateFile = Join-Path $PWD 'update_state.ini'
$logFile = Join-Path $PWD 'update.log'
function Set-UpdateStatus($state) {
    if ($state -eq 'rollback_done') { throw 'cannot persist' }
}
function Start-NormalAppVisible { exit 4 }
Restore-Backup 'verify failed'
""")
    result = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                            cwd=tmp_path, timeout=30, capture_output=True)
    assert result.returncode == 3, result.stderr
    assert target.read_bytes() == backup.read_bytes() == b"good"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows PowerShell 5.1")
@pytest.mark.parametrize("new_file_ready", [False, True])
def test_helper_restores_only_current_backup(tmp_path, monkeypatch, new_file_ready):
    """替换前失败不能恢复旧备份，替换后自检失败必须恢复本次备份。"""
    from modules.config_self_updater import UpdateState
    from modules.self_updater import SelfUpdater
    from modules.self_utils import calculate_sha256

    target = tmp_path / "app.exe"
    target.write_bytes(b"current")
    monkeypatch.setattr(sys, "argv", [str(target)])
    updater = SelfUpdater("owner/demo", "demo", "demo", "v1.0.0", "", str(tmp_path / "cache"),
                          logging.getLogger("test"))
    paths = updater._build_update_runtime_paths(target, "v2.0.0")
    paths["runtime_dir"].mkdir()
    paths["backup_file"].write_bytes(b"stale")
    state = UpdateState()
    state["target"] = str(target)
    for key in ("new_file", "backup_file"):
        state[key] = str(paths[key])
    if new_file_ready:
        paths["new_file"].write_bytes(b"next")
        state["new_sha256"] = calculate_sha256(paths["new_file"])
    assert state.transition("helper_started")
    updater._generate_update_ps1(paths)
    updater._generate_helper_ps1(paths)
    # 实际运行两个脚本，仅模拟应用的自检失败及后续交互式启动。
    helper = paths["helper_ps1"]
    script = helper.read_text(encoding="utf-8-sig")
    script = script.replace("Start-ProcWait $target $verifyArgs 60 $true", "3")
    script = script.replace("Start-AppVisibleWithReset $filePath $argList", "return")
    helper.write_text(script, encoding="utf-8-sig", newline="\r\n")
    result = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy",
                             "Bypass", "-File", str(helper), "-ParentPid", "0"],
                            cwd=tmp_path, timeout=30, capture_output=True)
    assert result.returncode != 0
    assert target.read_bytes() == b"current"
    if new_file_ready:
        assert UpdateState.load()["state"] == "rollback_done"
        assert not paths["new_file"].exists()
    else:
        assert paths["backup_file"].read_bytes() == b"stale"
        assert UpdateState.load()["state"] == "failed_disabled"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows PowerShell 5.1")
def test_rollback_failure_stays_pending(tmp_path, monkeypatch):
    """备份暂不可恢复时，下次启动仍须重试回滚。"""
    from modules.config_self_updater import UpdateState
    from modules.ps1_fragments import (
        generate_common_base_functions_ps1, generate_common_state_functions_ps1,
        generate_helper_lifecycle_functions_ps1,
    )

    target, backup = tmp_path / "app.exe", tmp_path / "backup.exe"
    target.write_bytes(b"new")
    backup.write_bytes(b"original")
    monkeypatch.setattr(sys, "argv", [str(target)])
    state = UpdateState()
    state["target"], state["backup_file"] = str(target), str(backup)
    assert state.transition("pending_new_verify")
    script = (generate_common_base_functions_ps1() + generate_common_state_functions_ps1()
              + generate_helper_lifecycle_functions_ps1() + r"""
$stateFile = Join-Path $PWD 'update_state.ini'
$logFile = Join-Path $PWD 'update.log'
function Move-WithRetry { throw 'target is busy' }
Restore-Backup 'verify failed'
""")
    result = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                            cwd=tmp_path, timeout=30, capture_output=True)
    assert result.returncode == 3, result.stderr
    assert UpdateState.load()["state"] == "rollback"
    assert backup.read_bytes() == b"original"
