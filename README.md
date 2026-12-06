# AgentVault — AI Agent 本地存储优化与可检索归档工具

**不清理、不迁移、前置风控、量化反馈、冷热分离的只读高压缩归档。**

AgentVault 面向在 Windows 环境下高频使用 **Codex**、**Cursor**、**OpenCode**、**Claude Code**（并预留 Windsurf / Cline 扩展位）的开发者，帮助你在保留全部历史对话与原有软件路径的前提下，安全完成原地磁盘空间优化与跨工具毫秒级全文检索。

## 核心功能模块

1. **模块一：AI Agent 资产盘点（Scanner）**
   - 采用 Adapter 模式，按 `工具 → 核心子目录 → 大文件 / SQLite 数据库` 分层盘点。
   - Windows 下调用 Win32 `GetCompressedFileSizeW` / `GetFileAttributesW` 精确读取**逻辑大小**与**磁盘实际占用（Size on Disk）**及 NTFS 压缩状态。
   - 对 `state.vscdb`、`thread_history_*.sqlite` 等数据库执行只读 `PRAGMA`（`page_size`、`page_count`、`freelist_count`）诊断，统计可回收空闲页体积。
2. **模块二：勾选式原地空间优化与前置风控（In-Place Optimizer & Pre-flight Guard）**
   - 支持 **NTFS 透明压缩**（`compact /c`，100% 可逆）与 **SQLite 原地重组**（`VACUUM`，无损回收空闲页）。
   - 执行前强制预检：活动进程锁检测（`Cursor.exe` / `codex` / `claude` / `opencode`）、VACUUM 同盘符 `1.2x` 剩余空间校验、写入权限检测，并明示副作用与可逆性。
3. **模块三：处理前后对比报告与撤销（Diff Report）**
   - 持久化保存每次优化的前后体积对比、节省空间（GB / %）、压缩比与耗时，支持在历史记录中对 NTFS 压缩一键“撤销（解压）”。
4. **模块四：高压缩可检索归档库（SQLite + FTS5 + Zstd）**
   - 只读解析四大工具异构格式（SQLite KV / JSONL / JSON），使用 Zstd（支持字典压缩，未安装时自动降级 zlib）压缩消息 BLOB，并建立 FTS5 `trigram` 全文索引（天然支持中英文检索）。
   - 支持增量同步（按文件 `mtime_ns` + 体积跳过未变更文件）、多维度会话浏览、跨工具关键词/正则/角色检索、高亮命中片段与一键导出 Markdown。

## 快速开始（Windows）

### 1. 安装推荐依赖（可选，零依赖也可直接运行）

```bash
pip install -r requirements.txt
```

> 安装 `zstandard` 可启用 Zstd 高压缩比（8:1 ~ 12:1）；安装 `psutil` 可提升进程检测速度。若未安装，AgentVault 会自动平滑降级为 Python 内置 `zlib` 与 Windows 原生 `tasklist`。

### 2. 启动本地 Web 控制台

双击 `run.bat`，或在终端执行：

```bash
python -m agentvault serve --open
```

浏览器将自动打开 `http://127.0.0.1:18765`。

### 3. 命令行用法（CLI）

```bash
# 盘点全部已安装 AI 工具的本地占用与 SQLite 空闲页
python -m agentvault scan

# 仅执行前置风控预检
python -m agentvault optimize --tool cursor --path "C:\Users\P16\AppData\Roaming\Cursor\User\globalStorage\state.vscdb" --strategy sqlite_vacuum --preflight-only

# 执行原地 NTFS 压缩（支持 --dry-run 演练）
python -m agentvault optimize --tool codex --path "C:\Users\P16\.codex\sessions" --strategy ntfs_compress

# 查看优化历史并一键撤销某次 NTFS 压缩
python -m agentvault history
python -m agentvault undo <operation_id>

# 增量同步归档并跨工具全文检索
python -m agentvault archive sync
python -m agentvault archive search "SQLite VACUUM" --role assistant
python -m agentvault archive export <session_id> -o session.md
```

## 运行自动化测试

```bash
python -m unittest discover -s tests -v
```
