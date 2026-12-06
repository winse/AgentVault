"""Codex 适配器：workspaces、sessions/*.jsonl 与 thread_history_*.sqlite 只读解析."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any, Dict, Iterator, List
from urllib.parse import quote

from ..models import MessageRecord, SessionRecord
from .base import BaseToolAdapter, SubdirSpec


class CodexAdapter(BaseToolAdapter):
    tool_id = "codex"
    display_name = "Codex"
    process_names = ["codex.exe", "codex", "Codex.exe"]

    def default_root_path(self) -> Path:
        return self.home_dir() / ".codex"

    def core_subdirs(self) -> List[SubdirSpec]:
        return [
            SubdirSpec(
                name="workspaces",
                rel_path="workspaces",
                description="沙盒工作区与项目快照（通常占比最大）",
                recommended_strategies=["ntfs_compress"],
            ),
            SubdirSpec(
                name="sessions",
                rel_path="sessions",
                description="纯文本 JSONL 历史会话记录（NTFS 压缩收益极高）",
                recommended_strategies=["ntfs_compress"],
            ),
        ]

    def discover_conversation_sources(self, root: Path) -> List[Path]:
        sources: List[Path] = []
        sessions_dir = root / "sessions"
        if sessions_dir.is_dir():
            sources.extend(sorted(sessions_dir.rglob("*.jsonl")))
        for db in sorted(root.glob("thread_history*.sqlite*")):
            if db.is_file() and db.suffix in (".sqlite", ".sqlite3", ".db"):
                sources.append(db)
        return sources

    def parse_source_file(self, source_path: Path, root: Path) -> Iterator[SessionRecord]:
        if not source_path.is_file():
            return
        if source_path.suffix.lower() == ".jsonl":
            yield from self._parse_jsonl(source_path)
        elif source_path.suffix.lower() in (".sqlite", ".sqlite3", ".db"):
            yield from self._parse_thread_history_sqlite(source_path)

    def _parse_jsonl(self, source_path: Path) -> Iterator[SessionRecord]:
        fallback_ts = self.iso_from_mtime(source_path)
        messages: List[MessageRecord] = []
        session_id = source_path.stem
        project_path = ""
        title = ""
        created_at = fallback_ts
        updated_at = fallback_ts

        try:
            raw_bytes = source_path.stat().st_size
            with source_path.open("r", encoding="utf-8", errors="replace") as f:
                for idx, line in enumerate(f):
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(obj, dict):
                        continue

                    ts = self.normalize_timestamp(obj.get("timestamp") or obj.get("created_at"), fallback_ts)
                    if idx == 0:
                        created_at = ts
                    updated_at = ts

                    obj_type = obj.get("type")
                    payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else obj
                    if obj_type == "session_meta":
                        session_id = str(payload.get("id") or session_id)
                        project_path = str(payload.get("cwd") or payload.get("project_path") or project_path)
                        continue

                    role, text = self._extract_codex_message(obj, payload)
                    if text:
                        if not title and role == "user":
                            title = text.splitlines()[0][:80]
                        messages.append(
                            MessageRecord(role=role, content=text, timestamp=ts, seq=len(messages))
                        )
        except OSError:
            return

        if messages:
            yield SessionRecord(
                tool_id=self.tool_id,
                session_id=f"codex:{session_id}",
                title=title or f"Codex Session {session_id[:12]}",
                project_path=project_path or "unknown",
                source_path=str(source_path),
                created_at=created_at,
                updated_at=updated_at,
                raw_bytes=raw_bytes,
                messages=messages,
            )

    @staticmethod
    def _extract_codex_message(obj: Dict[str, Any], payload: Dict[str, Any]) -> tuple[str, str]:
        raw_role = payload.get("role") or obj.get("role") or ""
        p_type = payload.get("type") or obj.get("type") or ""

        if p_type in ("function_call_output", "tool_output", "tool_result"):
            out = payload.get("output") or payload.get("content") or ""
            return "tool", str(out).strip()

        role = "assistant"
        if raw_role in ("user", "human"):
            role = "user"
        elif raw_role in ("tool", "function"):
            role = "tool"
        elif raw_role == "system":
            role = "system"
        elif raw_role == "assistant":
            role = "assistant"

        content = payload.get("content") if "content" in payload else payload.get("text")
        if isinstance(content, str):
            return role, content.strip()
        if isinstance(content, list):
            parts: List[str] = []
            for part in content:
                if isinstance(part, str):
                    parts.append(part)
                elif isinstance(part, dict):
                    txt = part.get("text") or part.get("input_text") or part.get("output_text") or ""
                    if txt:
                        parts.append(str(txt))
            return role, "\n".join(parts).strip()
        return role, ""

    def _parse_thread_history_sqlite(self, db_path: Path) -> Iterator[SessionRecord]:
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
            if "threads" in tables and "messages" in tables:
                threads = cur.execute("SELECT id, title, cwd, created_at, updated_at FROM threads;").fetchall()
                for tid, title, cwd, created, updated in threads:
                    msg_rows = cur.execute(
                        "SELECT role, content, created_at FROM messages WHERE thread_id = ? ORDER BY rowid ASC;",
                        (tid,),
                    ).fetchall()
                    msgs = [
                        MessageRecord(
                            role=str(r or "assistant"),
                            content=str(c or "").strip(),
                            timestamp=self.normalize_timestamp(ts, fallback_ts),
                            seq=i,
                        )
                        for i, (r, c, ts) in enumerate(msg_rows)
                        if str(c or "").strip()
                    ]
                    if msgs:
                        raw_bytes = sum(len(m.content.encode("utf-8")) for m in msgs)
                        yield SessionRecord(
                            tool_id=self.tool_id,
                            session_id=f"codex:thread:{tid}",
                            title=str(title or f"Codex Thread {str(tid)[:10]}"),
                            project_path=str(cwd or "unknown"),
                            source_path=str(db_path),
                            created_at=self.normalize_timestamp(created, fallback_ts),
                            updated_at=self.normalize_timestamp(updated, fallback_ts),
                            raw_bytes=raw_bytes,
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
