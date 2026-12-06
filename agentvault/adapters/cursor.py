"""Cursor 适配器：目录盘点与 state.vscdb 只读对话解析."""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from typing import Any, Dict, Iterator, List
from urllib.parse import quote

from ..models import MessageRecord, SessionRecord
from .base import BaseToolAdapter, SubdirSpec


class CursorAdapter(BaseToolAdapter):
    tool_id = "cursor"
    display_name = "Cursor"
    process_names = ["Cursor.exe", "cursor", "Cursor"]

    def default_root_path(self) -> Path:
        if os.name == "nt":
            return self.appdata_roaming() / "Cursor" / "User"
        if os.uname().sysname == "Darwin":
            return self.home_dir() / "Library" / "Application Support" / "Cursor" / "User"
        return self.appdata_roaming() / "Cursor" / "User"

    def core_subdirs(self) -> List[SubdirSpec]:
        return [
            SubdirSpec(
                name="globalStorage",
                rel_path="globalStorage",
                description="全局状态库（核心大头 state.vscdb）",
                recommended_strategies=["sqlite_vacuum", "ntfs_compress"],
            ),
            SubdirSpec(
                name="workspaceStorage",
                rel_path="workspaceStorage",
                description="各工作区独立状态与上下文缓存",
                recommended_strategies=["ntfs_compress", "sqlite_vacuum"],
            ),
            SubdirSpec(
                name="History",
                rel_path="History",
                description="本地文件编辑历史快照",
                recommended_strategies=["ntfs_compress"],
            ),
        ]

    def discover_conversation_sources(self, root: Path) -> List[Path]:
        sources: List[Path] = []
        global_db = root / "globalStorage" / "state.vscdb"
        if global_db.is_file():
            sources.append(global_db)
        ws_dir = root / "workspaceStorage"
        if ws_dir.is_dir():
            for vscdb in sorted(ws_dir.glob("*/state.vscdb")):
                if vscdb.is_file():
                    sources.append(vscdb)
        return sources

    def _open_ro(self, db_path: Path) -> sqlite3.Connection:
        uri_path = quote(db_path.resolve().as_posix(), safe="/:")
        try:
            con = sqlite3.connect(f"file:{uri_path}?mode=ro", uri=True, timeout=2.0)
            con.execute("PRAGMA query_only = ON;")
            return con
        except sqlite3.Error:
            con = sqlite3.connect(f"file:{uri_path}?mode=ro&immutable=1", uri=True, timeout=2.0)
            con.execute("PRAGMA query_only = ON;")
            return con

    def parse_source_file(self, source_path: Path, root: Path) -> Iterator[SessionRecord]:
        if not source_path.is_file():
            return
        fallback_ts = self.iso_from_mtime(source_path)
        project_path = self._infer_workspace_project(source_path)

        con = None
        try:
            con = self._open_ro(source_path)
            cur = con.cursor()
            tables = {
                row[0]
                for row in cur.execute("SELECT name FROM sqlite_master WHERE type='table';").fetchall()
            }

            # 1) cursorDiskKV: 现代 Cursor 的 composerData:* 与 bubbleId:* 存储
            if "cursorDiskKV" in tables:
                yield from self._parse_cursor_disk_kv(cur, source_path, project_path, fallback_ts)

            # 2) ItemTable: 工作区级 aiService.prompts / workbench.panel.aichat.view.aichat.chatdata
            if "ItemTable" in tables:
                yield from self._parse_item_table(cur, source_path, project_path, fallback_ts)
        except sqlite3.Error:
            return
        finally:
            if con is not None:
                try:
                    con.close()
                except sqlite3.Error:
                    pass

    def _infer_workspace_project(self, db_path: Path) -> str:
        ws_json = db_path.parent / "workspace.json"
        if ws_json.is_file():
            try:
                data = json.loads(ws_json.read_text(encoding="utf-8", errors="replace"))
                folder = data.get("folder") or data.get("workspace") or ""
                return str(folder)
            except (OSError, json.JSONDecodeError):
                pass
        return "global" if db_path.parent.name == "globalStorage" else db_path.parent.name

    def _parse_cursor_disk_kv(
        self,
        cur: sqlite3.Cursor,
        source_path: Path,
        project_path: str,
        fallback_ts: str,
    ) -> Iterator[SessionRecord]:
        bubbles_by_composer: Dict[str, List[Dict[str, Any]]] = {}
        try:
            for key, raw_val in cur.execute(
                "SELECT key, value FROM cursorDiskKV WHERE key LIKE 'bubbleId:%';"
            ):
                parts = str(key).split(":")
                if len(parts) < 3:
                    continue
                composer_id = parts[1]
                val_str = raw_val.decode("utf-8", errors="replace") if isinstance(raw_val, bytes) else str(raw_val)
                try:
                    obj = json.loads(val_str)
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, dict):
                    bubbles_by_composer.setdefault(composer_id, []).append(obj)
        except sqlite3.Error:
            pass

        try:
            rows = cur.execute(
                "SELECT key, value FROM cursorDiskKV WHERE key LIKE 'composerData:%';"
            ).fetchall()
        except sqlite3.Error:
            rows = []

        for key, raw_val in rows:
            composer_id = str(key).split(":", 1)[1]
            val_str = raw_val.decode("utf-8", errors="replace") if isinstance(raw_val, bytes) else str(raw_val)
            raw_bytes = len(val_str.encode("utf-8", errors="ignore"))
            try:
                data = json.loads(val_str)
            except json.JSONDecodeError:
                continue
            if not isinstance(data, dict):
                continue

            title = str(data.get("name") or data.get("title") or f"Cursor Composer {composer_id[:8]}").strip()
            created_at = self.normalize_timestamp(data.get("createdAt"), fallback_ts)
            updated_at = self.normalize_timestamp(data.get("lastUpdatedAt") or data.get("updatedAt"), created_at)

            messages: List[MessageRecord] = []
            raw_msgs = data.get("conversation") or data.get("messages") or []
            if not raw_msgs and composer_id in bubbles_by_composer:
                raw_msgs = bubbles_by_composer[composer_id]

            for idx, item in enumerate(raw_msgs):
                if not isinstance(item, dict):
                    continue
                role = self._map_cursor_role(item.get("type") or item.get("role"))
                text = self._extract_text(item)
                if not text:
                    continue
                ts = self.normalize_timestamp(item.get("timestamp") or item.get("createdAt"), updated_at)
                messages.append(MessageRecord(role=role, content=text, timestamp=ts, seq=idx))

            if messages:
                yield SessionRecord(
                    tool_id=self.tool_id,
                    session_id=f"cursor:{composer_id}",
                    title=title,
                    project_path=str(data.get("workspacePath") or project_path),
                    source_path=str(source_path),
                    created_at=created_at,
                    updated_at=updated_at,
                    raw_bytes=raw_bytes,
                    messages=messages,
                )

    def _parse_item_table(
        self,
        cur: sqlite3.Cursor,
        source_path: Path,
        project_path: str,
        fallback_ts: str,
    ) -> Iterator[SessionRecord]:
        target_keys = (
            "workbench.panel.aichat.view.aichat.chatdata",
            "aiService.generations",
            "composer.composerData",
        )
        placeholders = ",".join("?" for _ in target_keys)
        try:
            rows = cur.execute(
                f"SELECT key, value FROM ItemTable WHERE key IN ({placeholders});",
                target_keys,
            ).fetchall()
        except sqlite3.Error:
            return

        for key, raw_val in rows:
            val_str = raw_val.decode("utf-8", errors="replace") if isinstance(raw_val, bytes) else str(raw_val)
            try:
                data = json.loads(val_str)
            except json.JSONDecodeError:
                continue

            if key == "workbench.panel.aichat.view.aichat.chatdata" and isinstance(data, dict):
                for tab in data.get("tabs", []):
                    if not isinstance(tab, dict):
                        continue
                    tab_id = str(tab.get("tabId") or tab.get("id") or "tab")
                    title = str(tab.get("chatTitle") or f"Cursor Chat {tab_id[:8]}").strip()
                    created_at = self.normalize_timestamp(tab.get("timestamp"), fallback_ts)
                    messages: List[MessageRecord] = []
                    for idx, bubble in enumerate(tab.get("bubbles", [])):
                        if not isinstance(bubble, dict):
                            continue
                        role = self._map_cursor_role(bubble.get("type") or bubble.get("role"))
                        text = self._extract_text(bubble)
                        if text:
                            messages.append(MessageRecord(role=role, content=text, timestamp=created_at, seq=idx))
                    if messages:
                        raw_bytes = len(json.dumps(tab, ensure_ascii=False).encode("utf-8"))
                        yield SessionRecord(
                            tool_id=self.tool_id,
                            session_id=f"cursor:chat:{source_path.parent.name}:{tab_id}",
                            title=title,
                            project_path=project_path,
                            source_path=str(source_path),
                            created_at=created_at,
                            updated_at=created_at,
                            raw_bytes=raw_bytes,
                            messages=messages,
                        )

    @staticmethod
    def _map_cursor_role(raw_role: Any) -> str:
        if raw_role in (1, "user", "human"):
            return "user"
        if raw_role in (2, "ai", "assistant", "bot"):
            return "assistant"
        if raw_role in (3, "tool", "tool_result", "function"):
            return "tool"
        if raw_role in ("system",):
            return "system"
        return "assistant"

    @staticmethod
    def _extract_text(item: Dict[str, Any]) -> str:
        for field_name in ("text", "rawText", "content", "message", "code"):
            val = item.get(field_name)
            if isinstance(val, str) and val.strip():
                return val.strip()
            if isinstance(val, list):
                parts = []
                for chunk in val:
                    if isinstance(chunk, str):
                        parts.append(chunk)
                    elif isinstance(chunk, dict) and isinstance(chunk.get("text"), str):
                        parts.append(chunk["text"])
                joined = "\n".join(p for p in parts if p.strip())
                if joined:
                    return joined
        return ""
