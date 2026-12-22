> [!CAUTION]
> 本项目使用 TRAE IDE 生成与迭代

> [!WARNING]
> 请注意：由 AI 生成的代码可能有：不可预知的风险和错误！  
> 如您需要直接使用本项目，请**审查并测试后再使用**；  
> 如您要将本项目引用到其他项目，请**重构后再使用**。

---

# ALAS 日志归档工具

自动归档 AzurLaneAutoScript 日志文件的 Python 工具。

> [!CAUTION]
> **必须使用本工具解压归档文件**  
> 常规压缩软件提取得到的是压缩后的二进制乱码，无法直接查看。

---

> [!TIP]
>
> 1. 可将 ZIP 直接拖放到 exe 上，自动解压到 ZIP 旁的同名文件夹
> 2. 增量模式可混合使用不同压缩算法，解压时会自动识别压缩算法
> 3. 解压时可用 `-L true` 控制日志文件输出

## 功能特性

- 自动删除历史 `_gui.txt` 文件和 `error` 文件夹
- 将非当日日志文件打包压缩存档并删除原始文件
- 支持 ZSTD / BZIP2 / LZMA 压缩算法
- 支持滚动模式（每次创建新归档）和增量模式（追加到同一 ZIP）
- 支持解压归档文件（自动识别压缩算法）
- 支持命令行参数调用并覆盖配置
- 支持拖放 ZIP 直接解压
- 压缩流程：`原始文件 → ZSTD/BZIP2/LZMA 压缩 → 压缩后的二进制包 → ZIP 存档`

## 快速开始

首次运行自动生成 `config.ini`，修改 `target_folder` 和 `archive_folder` 后重新运行即可。

### 命令行参数

程序支持通过命令行参数覆盖配置文件中的设置：

| 参数              | 短参数 | 说明                                | 示例                             |
| ----------------- | ------ | ----------------------------------- | -------------------------------- |
| `--help`          | `-h`   | 显示帮助信息                        |                                  |
| `--target`        | `-t`   | 目标文件夹路径                      | `-t "C:\AzurLaneAutoScript\log"` |
| `--archive`       | `-a`   | 存档文件夹路径                      | `-a "D:\ALAS_Logs"`              |
| `--name`          | `-n`   | 存档文件名（支持 {date} 占位符）    | `-n "备份_{date}.zip"`           |
| `--compression`   | `-c`   | 压缩算法：`zstd` / `lzma` / `bzip2` | `-c lzma`                        |
| `--level`         | `-l`   | 压缩等级按算法设置                        | `-l 9`                           |
| `--mode`          | `-m`   | 存档模式（滚动 或 增量）            | `-m scroll` 或 `-m incremental`  |
| `--workers`       | `-w`   | 压缩时的并发线程数（1 至 32）       | `-w 4`                           |
| `--save-logs`     | `-L`   | 日志文件输出控制                    | `-L false`                       |
| `--decompress`    | `-d`   | 解压指定 ZIP 文件（需指定文件路径） | `-d "D:\ALAS_Logs\存档.zip"`     |
| `--output`        | `-o`   | 解压输出目录（配合 `-d`）           | `-o "E:\ALAS_存档"`              |
| `--console-level` | `-C`   | 控制台日志等级                      | `-C DEBUG`                       |

#### 示例

```powershell
# 压缩归档
.\ALAS_Logs_Archive.exe -t "X:\AzurLaneAutoScript\log" -a "X:\ALAS_Logs" -c lzma -l 9 -w 4

# 解压到指定目录
.\ALAS_Logs_Archive.exe -d "X:\ALAS_Logs\存档.zip" -o "E:\ALAS_存档"

# 解压并保存日志
.\ALAS_Logs_Archive.exe -d "存档.zip" -L true
```

### 配置文件

| 配置项                  | 说明                                | 默认值                      |
| ----------------------- | ----------------------------------- | --------------------------- |
| `target_folder`         | 目标文件夹路径                      | `X:\AzurLaneAutoScript\log` |
| `archive_folder`        | 存档文件夹路径                      | `X:\ALAS_Logs`              |
| `archive_name_format`   | 存档文件名（支持 `{date}` 占位符）  | `存档`                      |
| `compression_algorithm` | 压缩算法（zstd、lzma 或 bzip2）     | `zstd`                      |
| `compression_level`     | 压缩等级（范围见下文）              | `15`                        |
| `archive_mode`          | 存档模式（滚动或增量）              | `incremental`               |
| `max_workers`           | 压缩时的并发线程数（1 至 32）       | `1`                         |
| `save_logs`             | 日志文件输出控制                    | `true`                      |
| `log_folder`            | 程序日志文件夹                      | `logs`                      |
| `max_log_files`         | 保留的最大日志文件数                | `15`                        |
| `log_level`             | 日志等级                            | `INFO`                      |

#### 存档模式说明

配置文件默认使用增量模式。同时指定 `-t` 和 `-a` 时不读取配置文件，默认以 `scroll` 模式、ZSTD 等级 9、单线程运行，程序日志仅输出到控制台。单独使用 `--update` 或 `--update-force` 检查或强制更新。

程序只清理以时间戳命名且带有 `_ALAS_Logs_Archive.log` 后缀的程序日志，保留数包含当前文件。旧版仅以时间戳命名的日志会保留，避免误删同目录中的其他日志。

目标目录和归档目录必须不同，归档目录也不能放在目标目录下的 `error` 目录中。归档失败时程序返回非零退出码。

| 模式          | 说明                                   |
| ------------- | -------------------------------------- |
| `scroll`      | 滚动模式，当日多次运行时创建新存档文件 |
| `incremental` | 增量模式，将文件追加到同一ZIP文件中    |

#### 压缩算法

> [!TIP]
> 增量模式可混合使用不同压缩算法，解压时会自动识别压缩算法。

`compression_algorithm` 用于选择压缩算法，支持以下选项：

| 算法    | 说明           | 压缩比 | 速度 |
| ------- | -------------- | ------ | ---- |
| `lzma`  | LZMA2 压缩     | 最高   | 最慢 |
| `bzip2` | BZIP2 压缩     | 高     | 中等 |
| `zstd`  | Zstandard 压缩 | 高     | 最快 |

#### 压缩等级

ZSTD 支持 1–22，BZIP2 支持 1–9，LZMA 支持 0–9。LZMA 的 10–19 对应 0–9 级加上极限压缩选项。请同时设置与算法匹配的等级。

#### 存档文件名格式

滚动模式会将 `{date}` 替换为前一天的日期，省略时自动添加日期前缀。增量模式使用固定文件名，同名同内容条目复用，内容不同时自动为新条目编号。文件名不能包含路径。

增量写入需要为一份完整的新归档预留空间。待本批日志全部校验通过、归档替换完成后，再清理未发生变化的源文件。请避免并行归档同一目录。

#### 压缩流程说明

详见 [compression-process.md](./compression-process.md)

---

## License

[WTFPL](./LICENSE)
