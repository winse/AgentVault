"""OpenCode 适配器：~/.local/share/opencode 下 SQLite / JSON 本地会话盘点与解析."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any, Dict, Iterator, List
from urllib.parse import quote

from ..models import MessageRecord, SessionRecord
from .base import BaseToolAdapter, SubdirSpec


class OpenCodeAdapter(BaseToolAdapter):
    tool_id = "opencode"
    display_name = "OpenCode"
    process_names = ["opencode.exe", "opencode", "OpenCode.exe"]

    def default_root_path(self) -> Path:
        return self.local_share() / "opencode"

    def core_subdirs(self) -> List[SubdirSpec]:
        return [
            SubdirSpec(
                name="storage",
                rel_path="storage",
                description="JSON 会话与消息块存储目录",
                recommended_strategies=["ntfs_compress"],
            ),
            SubdirSpec(
                name="log",
                rel_path="log",
                description="本地运行日志",
                recommended_strategies=["ntfs_compress"],
            ),
        ]

    def discover_conversation_sources(self, root: Path) -> List[Path]:
        sources: List[Path] = []
        for pattern in ("*.db", "*.sqlite", "*.sqlite3"):
            sources.extend(sorted(root.glob(pattern)))
        storage_dir = root / "storage"
        if storage_dir.is_dir():
            sources.extend(sorted(storage_dir.rglob("*.json")))
        return sources

    def parse_source_file(self, source_path: Path, root: Path) -> Iterator[SessionRecord]:
        if not source_path.is_file():
            return
        if source_path.suffix.lower() == ".json":
            yield from self._parse_json_session(source_path)
        elif source_path.suffix.lower() in (".db", ".sqlite", ".sqlite3"):
            yield from self._parse_sqlite(source_path)

    def _parse_json_session(self, source_path: Path) -> Iterator[SessionRecord]:
        fallback_ts = self.iso_from_mtime(source_path)
        try:
            raw_text = source_path.read_text(encoding="utf-8", errors="replace")
            data = json.loads(raw_text)
        except (OSError, json.JSONDecodeError):
            return
        if not isinstance(data, dict):
            return

        raw_messages = data.get("messages")
        if not isinstance(raw_messages, list) or not raw_messages:
            return

        session_id = str(data.get("id") or source_path.stem)
        title = str(data.get("title") or f"OpenCode {session_id[:12]}").strip()
        project_path = str(data.get("directory") or data.get("project_path") or "unknown")
        created_at = self.normalize_timestamp(data.get("created_at") or data.get("time", {}).get("created") if isinstance(data.get("time"), dict) else data.get("created_at"), fallback_ts)
        updated_at = self.normalize_timestamp(data.get("updated_at") or data.get("time", {}).get("updated") if isinstance(data.get("time"), dict) else data.get("updated_at"), created_at)

        messages: List[MessageRecord] = []
        for idx, item in enumerate(raw_messages):
            if not isinstance(item, dict):
                continue
            role = str(item.get("role") or "assistant").lower()
            if role not in ("user", "assistant", "tool", "system"):
                role = "assistant"
            content = self._extract_text(item)
            if not content:
                continue
            ts = self.normalize_timestamp(item.get("timestamp") or item.get("created_at"), updated_at)
            messages.append(MessageRecord(role=role, content=content, timestamp=ts, seq=idx))

        if messages:
            yield SessionRecord(
                tool_id=self.tool_id,
                session_id=f"opencode:{session_id}",
                title=title,
                project_path=project_path,
                source_path=str(source_path),
                created_at=created_at,
                updated_at=updated_at,
                raw_bytes=len(raw_text.encode("utf-8")),
                messages=messages,
            )

    def _parse_sqlite(self, db_path: Path) -> Iterator[SessionRecord]:
        fallback_ts = self.iso_from_mtime(db_path)
        uri_path = quote(db_path.resolve().as_posix(), safe="/:")
        con = None
        try:
            try:
                con = sqlite3.connect(f"file:{uri_path}?mode=ro", uri=True, timeout=2.0)
            except sqlite3.Error:
                con = sqlite3.connect(f"file:{uri_path}?mode=ro&immutable=1", uri=True, timeout=2.0)
            con.execute("PRAGMA query_only = ON;")
            cur = con.cursor()
            tables = {
                row[0]
                for row in cur.execute("SELECT name FROM sqlite_master WHERE type='table';").fetchall()
            }
            if "sessions" in tables and "messages" in tables:
                rows = cur.execute("SELECT id, title, directory, created_at, updated_at FROM sessions;").fetchall()
                for sid, title, directory, created, updated in rows:
                    msg_rows = cur.execute(
                        "SELECT role, content, created_at FROM messages WHERE session_id = ? ORDER BY rowid ASC;",
                        (sid,),
                    ).fetchall()
                    msgs = [
                        MessageRecord(
                            role=str(r or "assistant").lower(),
                            content=str(c or "").strip(),
                            timestamp=self.normalize_timestamp(ts, fallback_ts),
                            seq=i,
                        )
                        for i, (r, c, ts) in enumerate(msg_rows)
                        if str(c or "").strip()
                    ]
                    if msgs:
                        yield SessionRecord(
                            tool_id=self.tool_id,
                            session_id=f"opencode:db:{sid}",
                            title=str(title or f"OpenCode {str(sid)[:10]}"),
                            project_path=str(directory or "unknown"),
                            source_path=str(db_path),
                            created_at=self.normalize_timestamp(created, fallback_ts),
                            updated_at=self.normalize_timestamp(updated, fallback_ts),
                            raw_bytes=sum(len(m.content.encode("utf-8")) for m in msgs),
                            messages=msgs,
                        )
        except sqlite3.Error:
            return
        finally:
            if con is not None:
                try:
                    con.close()
                except sqlite3.Error:
                    pass

    @staticmethod
    def _extract_text(item: Dict[str, Any]) -> str:
        content = item.get("content") or item.get("text") or ""
        if isinstance(content, str):
            return content.strip()
        if isinstance(content, list):
            parts = []
            for p in content:
                if isinstance(p, str):
                    parts.append(p)
                elif isinstance(p, dict) and isinstance(p.get("text"), str):
                    parts.append(p["text"])
            return "\n".join(parts).strip()
        return ""
