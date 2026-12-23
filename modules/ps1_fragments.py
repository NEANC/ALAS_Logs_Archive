#!/usr/bin/env python3
# -_- coding: utf-8 -_

"""自更新 PowerShell 脚本片段生成器。"""

import textwrap


def generate_sha256_function_ps1() -> str:
    """生成 SHA256 多路径 fallback 函数。"""
    return textwrap.dedent(r'''
        function Get-SHA256($filePath) {
            $errors = @()

            $stream = $null
            $sha256 = $null
            try {
                $stream = [System.IO.File]::OpenRead($filePath)
                $sha256 = [System.Security.Cryptography.SHA256]::Create()
                $hash = $sha256.ComputeHash($stream)
                return [BitConverter]::ToString($hash).Replace('-', '').ToLowerInvariant()
            } catch {
                $errors += ".NET: $($_.Exception.Message)"
            } finally {
                if ($sha256) { $sha256.Dispose() }
                if ($stream) { $stream.Dispose() }
            }

            try {
                if (Get-Command Get-FileHash -ErrorAction SilentlyContinue) {
                    return (Get-FileHash -Algorithm SHA256 -LiteralPath $filePath -ErrorAction Stop).Hash.ToLowerInvariant()
                }
            } catch {
                $errors += "Get-FileHash: $($_.Exception.Message)"
            }

            try {
                $LASTEXITCODE = 0
                $certOutput = & certutil.exe -hashfile $filePath SHA256 2>&1
                if ($LASTEXITCODE -ne 0) {
                    throw ($certOutput -join "`n")
                }
                foreach ($line in $certOutput) {
                    $hex = $line -replace '\s', ''
                    if ($hex -match '^[0-9A-Fa-f]{64}$') {
                        return $hex.ToLowerInvariant()
                    }
                }
                throw "certutil output did not contain a SHA256 hash"
            } catch {
                $errors += "certutil: $($_.Exception.Message)"
            }

            throw "Get-SHA256 failed: $($errors -join ' | ')"
        }
    ''')


def generate_common_base_functions_ps1() -> str:
    """生成 Helper.ps1 与 Update.ps1 共享的基础函数。"""
    return textwrap.dedent(r'''
        function Normalize-IniValue($value) {
            if ($null -eq $value) { return "" }
            return ([string]$value) -replace "(`r`n|`n|`r)", " "
        }

        function Assert-NotEmpty($name, $value) {
            if ([string]::IsNullOrWhiteSpace($value)) {
                throw "missing required ini value: $name"
            }
        }

        function Write-Log($level, $message) {
            try {
                $line = "{0} -> {1} | {2} | {3}" -f $scriptTag, (Get-Date -Format 'yyyy-MM-dd HH:mm:ss.fff'), $level, $message
                Add-Content -LiteralPath $logFile -Value $line -Encoding UTF8
            } catch {}
        }
    ''')


def generate_common_state_functions_ps1() -> str:
    """生成 INI 状态读写与状态更新函数。"""
    return textwrap.dedent(r'''
        function Read-IniValue($section, $key) {
            try {
                $content = Get-Content -LiteralPath $stateFile -Raw -Encoding UTF8 -ErrorAction Stop
                $sectionEsc = [regex]::Escape("[$section]")
                $keyEsc = [regex]::Escape($key)
                $sectionPattern = "(?ms)^$sectionEsc\s*\r?\n(.*?)(?=^\s*\[|\z)"
                if ($content -match $sectionPattern) {
                    $keyPattern = "(?m)^$keyEsc\s*=\s*(.*?)[\r\t ]*$"
                    if ($matches[1] -match $keyPattern) { return $matches[1] }
                }
            } catch {}
            return ""
        }

        function Write-IniValue($section, $key, $value) {
            try {
                $value = Normalize-IniValue $value
                $lines = @(Get-Content -LiteralPath $stateFile -Encoding UTF8 -ErrorAction Stop)

                $out = New-Object System.Collections.Generic.List[string]
                $inSection = $false
                $sectionFound = $false
                $keyWritten = $false
                $keyEsc = [regex]::Escape($key)

                foreach ($line in $lines) {
                    if ($line -match '^\s*\[(.+?)\]\s*$') {
                        if ($inSection -and -not $keyWritten) {
                            $out.Add("$key = $value")
                            $keyWritten = $true
                        }
                        $inSection = ($matches[1] -eq $section)
                        if ($inSection) { $sectionFound = $true }
                        $out.Add($line)
                        continue
                    }

                    if ($inSection -and -not $keyWritten -and $line -match "^\s*$keyEsc\s*=") {
                        $out.Add("$key = $value")
                        $keyWritten = $true
                        continue
                    }

                    $out.Add($line)
                }

                if (-not $sectionFound) {
                    if ($out.Count -gt 0 -and $out[-1].Trim() -ne '') { $out.Add("") }
                    $out.Add("[$section]")
                    $out.Add("$key = $value")
                } elseif ($inSection -and -not $keyWritten) {
                    $out.Add("$key = $value")
                }

                $tmp = "$stateFile.tmp"
                [System.IO.File]::WriteAllLines($tmp, [string[]]$out.ToArray())
                [IO.File]::Replace($tmp, $stateFile, [System.Management.Automation.Language.NullString]::Value)
                return $true
            } catch {
                Write-Log "ERROR" "Write-IniValue failed: $($_.Exception.Message)"
                return $false
            }
        }

        function Set-UpdateStatus($state, $step, $message, $progress, $level) {
            $message = Normalize-IniValue $message
            if ($state -and -not (Write-IniValue "State" "state" $state)) {
                throw "Cannot persist update state: $state"
            }
            if ($step) { Write-IniValue "State" "current_step" $step }
            if ($null -ne $progress) { Write-IniValue "State" "progress" "$progress" }
            if ($level) { Write-IniValue "State" "level" $level }
            Write-IniValue "State" "message" $message
            Write-IniValue "State" "updated_at" (Get-Date -Format 'yyyy-MM-dd HH:mm:ss.fff')
            if ($level -eq "ERROR") { Write-IniValue "State" "last_error" $message }
            Write-Log $level $message
            try {
                Write-Host ("[{0}] [{1}] {2} - {3}" -f (Get-Date -Format "HH:mm:ss"), $level, $step, $message)
            } catch {}
        }
    ''')


def generate_move_with_retry_ps1() -> str:
    """生成 Move-WithRetry 函数。"""
    return textwrap.dedent(r'''
        function Move-WithRetry($src, $dst, $timeoutSec, [bool]$keepSource = $false) {
            # 先在目标卷准备完整的副本，避免跨盘移动或文件占用导致目标丢失。
            $deadline = (Get-Date).AddSeconds($timeoutSec)
            $tmp = Join-Path (Split-Path -Parent $dst) ([IO.Path]::GetRandomFileName())
            $lastError = $null
            while ((Get-Date) -lt $deadline) {
                try {
                    [IO.File]::Copy($src, $tmp, $true)
                    if ([IO.File]::Exists($dst)) {
                        [IO.File]::Replace($tmp, $dst, [System.Management.Automation.Language.NullString]::Value)
                    } else {
                        [IO.File]::Move($tmp, $dst)
                    }
                    if (-not $keepSource) {
                        Remove-Item -LiteralPath $src -Force -ErrorAction SilentlyContinue
                    }
                    return
                } catch {
                    $lastError = $_.Exception.Message
                    Start-Sleep -Milliseconds 1000
                } finally {
                    Remove-Item -LiteralPath $tmp -Force -ErrorAction SilentlyContinue
                }
            }
            throw "Move failed after retry: $src -> $dst ; $lastError"
        }
    ''')


def generate_helper_argument_functions_ps1() -> str:
    """生成 Helper.ps1 独有的参数处理函数。"""
    return textwrap.dedent(r'''
        function Quote-Arg($arg) {
            if ($null -eq $arg) { return '""' }
            $s = [string]$arg
            $s = $s -replace '\\(?=")', '\\'
            $s = $s -replace '"', '\"'
            if ($s -match '\s' -or $s -eq '') {
                return '"' + $s + '"'
            }
            return $s
        }
    ''')


def generate_helper_retry_functions_ps1() -> str:
    """生成 Helper.ps1 独有的重试读取函数。"""
    return textwrap.dedent(r'''
        function Get-RetryOrDefault($name, $default) {
            $val = Read-IniValue "Retry" $name
            if ($val -match '^\d+$') { return [int]$val }
            return $default
        }
    ''')


def generate_helper_lifecycle_functions_ps1() -> str:
    """生成 Helper.ps1 独有的提交、回滚和进程启动函数。"""
    return textwrap.dedent(r'''
        function Commit-Update {
            if (-not (Write-IniValue "Retry" "retry_count" "0")) { return $false }
            if (-not (Write-IniValue "State" "last_error" "")) { return $false }
            if (-not (Write-IniValue "State" "state" "verified")) { return $false }

            # 备份和锁由确认成功后的清理入口统一处理。
            if (-not (Confirm-UpdateCommitted)) { return $false }
            Write-Log "INFO" "update committed"
            return $true
        }

        function Confirm-UpdateCommitted {
            return ((Read-IniValue "State" "state") -eq "verified")
        }

        function Restore-Backup($reason) {
            $stage = Read-IniValue "State" "state"
            if ($stage -notin @("replacing", "pending_new_verify", "rollback")) {
                if ($stage -eq "helper_started") {
                    Set-UpdateStatus "failed_disabled" "prepare_failed" "替换前更新失败：$reason" 100 "ERROR"
                }
                exit 2
            }
            Set-UpdateStatus "rollback" "rollback_start" "准备回滚：$reason" 80 "ERROR"
            try {
                $target = Read-IniValue "Files" "target"
                $backup = Read-IniValue "Files" "backup_file"

                Assert-NotEmpty "Files.target" $target
                Assert-NotEmpty "Files.backup_file" $backup

                if (!(Test-Path -LiteralPath $backup)) {
                    Set-UpdateStatus "failed_disabled" "rollback_no_backup" "备份文件不存在: $backup" 100 "ERROR"
                    if (Test-Path -LiteralPath $target) {
                        Start-NormalAppVisible $target @('--update-failed')
                    }
                    exit 2
                }

                Move-WithRetry $backup $target 60 $true
                Set-UpdateStatus "rollback_done" "rollback_done" "已恢复旧版本：$reason" 100 "ERROR"

                $retry = Get-RetryOrDefault "retry_count" 0
                $max   = Get-RetryOrDefault "max_retry" 3
                $retry++
                if (-not (Write-IniValue "Retry" "retry_count" "$retry")) {
                    throw "Cannot persist retry count"
                }
                Remove-Item -LiteralPath $backup -Force -ErrorAction SilentlyContinue

                if ($retry -lt $max) {
                    Start-NormalAppVisible $target @('--retry-update')
                } else {
                    Set-UpdateStatus "failed_disabled" "retry_limit_reached" "更新失败次数达到上限，已禁用本版本更新" 100 "ERROR"
                    Start-NormalAppVisible $target @('--update-failed')
                }
                exit 1
            } catch {
                Set-UpdateStatus "" "rollback_failed" "回滚失败: $($_.Exception.Message)" 100 "ERROR"
                exit 3
            }
        }

        function Start-ProcWait($filePath, [string[]]$argList, $timeoutSec, [bool]$resetPyInstallerEnv = $false) {
            $psi = New-Object System.Diagnostics.ProcessStartInfo
            $psi.FileName = $filePath
            $psi.UseShellExecute = $false
            $psi.CreateNoWindow = $true
            $psi.WorkingDirectory = Split-Path -Parent $filePath
            $argsArr = @($argList | ForEach-Object { Quote-Arg $_ })
            $psi.Arguments = if ($argsArr.Count -gt 0) { $argsArr -join ' ' } else { '' }

            if ($resetPyInstallerEnv) {
                $psi.EnvironmentVariables["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
                foreach ($k in @("_PYI_ARCHIVE_FILE", "_PYI_PARENT_PROCESS_LEVEL",
                                 "_PYI_APPLICATION_HOME_DIR", "_PYI_SPLASH_IPC",
                                 "_PYI_LINUX_PROCESS_NAME")) {
                    if ($psi.EnvironmentVariables.ContainsKey($k)) {
                        $psi.EnvironmentVariables.Remove($k)
                    }
                }
            }

            $proc = [System.Diagnostics.Process]::Start($psi)
            if ($proc.WaitForExit($timeoutSec * 1000)) {
                return $proc.ExitCode
            }
            try {
                if (-not $proc.HasExited) {
                    $proc.Kill()
                    $proc.WaitForExit(5000) | Out-Null
                }
            } catch {}
            return -1
        }

        function Start-AppVisibleWithReset($filePath, [string[]]$argList = @()) {
            $workDir = Split-Path -Parent $filePath

            $oldReset = [Environment]::GetEnvironmentVariable("PYINSTALLER_RESET_ENVIRONMENT", "Process")
            $oldPyi = @{}
            $pyiKeys = @("_PYI_ARCHIVE_FILE", "_PYI_PARENT_PROCESS_LEVEL",
                         "_PYI_APPLICATION_HOME_DIR", "_PYI_SPLASH_IPC",
                         "_PYI_LINUX_PROCESS_NAME")
            foreach ($k in $pyiKeys) {
                $oldPyi[$k] = [Environment]::GetEnvironmentVariable($k, "Process")
            }

            try {
                [Environment]::SetEnvironmentVariable("PYINSTALLER_RESET_ENVIRONMENT", "1", "Process")
                foreach ($k in $pyiKeys) {
                    [Environment]::SetEnvironmentVariable($k, $null, "Process")
                }

                $argsArr = @($argList | ForEach-Object { Quote-Arg $_ })
                $argString = if ($argsArr.Count -gt 0) { $argsArr -join ' ' } else { '' }

                $startArgs = @{
                    FilePath = $filePath
                    WorkingDirectory = $workDir
                    WindowStyle = 'Normal'
                    ErrorAction = 'Stop'
                }
                if ($argString) {
                    $startArgs.ArgumentList = $argString
                }
                Start-Process @startArgs
            }
            finally {
                [Environment]::SetEnvironmentVariable("PYINSTALLER_RESET_ENVIRONMENT", $oldReset, "Process")
                foreach ($k in $pyiKeys) {
                    [Environment]::SetEnvironmentVariable($k, $oldPyi[$k], "Process")
                }
            }
        }

        function Start-NormalAppVisible($filePath, [string[]]$argList = @()) {
            Start-AppVisibleWithReset $filePath $argList
        }

        function Start-CleanupAppVisible($filePath, [string[]]$argList = @()) {
            Start-AppVisibleWithReset $filePath $argList
        }
    ''')
