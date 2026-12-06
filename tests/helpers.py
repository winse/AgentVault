"""测试夹具：构建逼真的 Cursor / Codex / Claude Code / OpenCode 模拟数据目录."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Dict

from agentvault.config import AgentVaultConfig


def create_mock_workspace(base_dir: Path) -> AgentVaultConfig:
    """在临时目录中构造四大 AI 工具的真实格式数据与带空闲页的 SQLite 库."""
    cursor_root = base_dir / "Cursor" / "User"
    (cursor_root / "globalStorage").mkdir(parents=True, exist_ok=True)
    (cursor_root / "workspaceStorage" / "ws_001").mkdir(parents=True, exist_ok=True)
    (cursor_root / "History").mkdir(parents=True, exist_ok=True)

    state_db = cursor_root / "globalStorage" / "state.vscdb"
    con = sqlite3.connect(str(state_db))
    con.execute("CREATE TABLE cursorDiskKV (key TEXT PRIMARY KEY, value BLOB);")
    con.execute("CREATE TABLE ItemTable (key TEXT PRIMARY KEY, value TEXT);")
    con.execute("CREATE TABLE _bloat (id INTEGER PRIMARY KEY, pad TEXT);")
    con.executemany(
        "INSERT INTO _bloat (pad) VALUES (?);",
        [("X" * 4096,) for _ in range(120)],
    )
    con.execute("DELETE FROM _bloat;")
    composer_data = {
        "name": "优化 SQLite VACUUM 与 NTFS 压缩方案",
        "createdAt": 1733400000000,
        "lastUpdatedAt": 1733403600000,
        "workspacePath": "C:\\Users\\P16\\projects\\agentvault",
        "conversation": [
            {"type": 1, "text": "state.vscdb 已经 35GB 了，怎么安全回收空闲页而不删记录？"},
            {"type": 2, "text": "可以先通过只读 PRAGMA freelist_count 诊断，再在退出 Cursor 后执行 SQLite VACUUM。"},
        ],
    }
    con.execute(
        "INSERT INTO cursorDiskKV (key, value) VALUES (?, ?);",
        ("composerData:comp_001", json.dumps(composer_data, ensure_ascii=False)),
    )
    con.commit()
    con.close()

    codex_root = base_dir / ".codex"
    (codex_root / "workspaces" / "proj_a").mkdir(parents=True, exist_ok=True)
    (codex_root / "sessions" / "2026" / "12").mkdir(parents=True, exist_ok=True)
    (codex_root / "workspaces" / "proj_a" / "snapshot.txt").write_text("codex workspace data\n" * 500, encoding="utf-8")

    codex_jsonl = codex_root / "sessions" / "2026" / "12" / "rollout-001.jsonl"
    lines = [
        json.dumps({"type": "session_meta", "timestamp": "2026-12-05T10:00:00Z", "payload": {"id": "cx-101", "cwd": "C:\\Users\\P16\\repo\\codex-demo"}}),
        json.dumps({"type": "response_item", "timestamp": "2026-12-05T10:01:00Z", "payload": {"role": "user", "content": [{"type": "input_text", "text": "帮我排查 Windows compact /c 的参数"}]}}),
        json.dumps({"type": "response_item", "timestamp": "2026-12-05T10:01:20Z", "payload": {"role": "assistant", "content": [{"type": "output_text", "text": "可以使用 compact /c /s:目录 /i /q，并随时通过 compact /u 还原。"}]}}),
        json.dumps({"type": "response_item", "timestamp": "2026-12-05T10:01:30Z", "payload": {"type": "function_call_output", "output": "EXIT_CODE=0 compressed 142 files"}}),
    ]
    codex_jsonl.write_text("\n".join(lines) + "\n", encoding="utf-8")

    claude_root = base_dir / ".claude"
    (claude_root / "projects" / "agentvault").mkdir(parents=True, exist_ok=True)
    claude_jsonl = claude_root / "projects" / "agentvault" / "sess_cl_1.jsonl"
    cl_lines = [
        json.dumps({"sessionId": "cl-001", "cwd": "C:\\Users\\P16\\agentvault", "timestamp": "2026-12-06T08:00:00Z", "message": {"role": "user", "content": "FTS5 trigram 分词器支持中文检索吗？"}}),
        json.dumps({"sessionId": "cl-001", "cwd": "C:\\Users\\P16\\agentvault", "timestamp": "2026-12-06T08:00:10Z", "message": {"role": "assistant", "content": [{"type": "text", "text": "支持！trigram 会按 3 字符切片，中文和英文代码片段都能毫秒级检索。"}]}}),
    ]
    claude_jsonl.write_text("\n".join(cl_lines) + "\n", encoding="utf-8")

    opencode_root = base_dir / "opencode"
    (opencode_root / "storage").mkdir(parents=True, exist_ok=True)
    (opencode_root / "storage" / "session_oc1.json").write_text(
        json.dumps(
            {
                "id": "oc-77",
                "title": "Zstd 字典压缩压测",
                "directory": "C:\\Users\\P16\\bench",
                "created_at": "2026-12-04T12:00:00Z",
                "updated_at": "2026-12-04T12:15:00Z",
                "messages": [
                    {"role": "user", "content": "测试 Zstd 字典压缩纯文本对话的压缩比"},
                    {"role": "assistant", "content": "纯文本对话通常可达到 8:1 到 12:1 的压缩比，且单条解压在毫秒级。"},
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    overrides: Dict[str, Path] = {
        "cursor": cursor_root,
        "codex": codex_root,
        "claude_code": claude_root,
        "opencode": opencode_root,
    }
    return AgentVaultConfig(
        data_dir=base_dir / "vault_data",
        tool_path_overrides=overrides,
        large_file_threshold_bytes=1024,
    )
