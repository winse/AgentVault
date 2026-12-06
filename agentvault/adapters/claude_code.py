"""Claude Code 适配器：~/.claude/projects 下纯文本 JSONL 盘点与只读解析."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, Iterator, List

from ..models import MessageRecord, SessionRecord
from .base import BaseToolAdapter, SubdirSpec


class ClaudeCodeAdapter(BaseToolAdapter):
    tool_id = "claude_code"
    display_name = "Claude Code"
    process_names = ["claude.exe", "claude", "claude-code"]

    def default_root_path(self) -> Path:
        return self.home_dir() / ".claude"

    def core_subdirs(self) -> List[SubdirSpec]:
        return [
            SubdirSpec(
                name="projects",
                rel_path="projects",
                description="按项目组织的纯文本 JSONL 对话记录",
                recommended_strategies=["ntfs_compress"],
            ),
            SubdirSpec(
                name="todos",
                rel_path="todos",
                description="会话任务列表快照",
                recommended_strategies=["ntfs_compress"],
            ),
        ]

    def discover_conversation_sources(self, root: Path) -> List[Path]:
        projects_dir = root / "projects"
        if not projects_dir.is_dir():
            return []
        return sorted(projects_dir.rglob("*.jsonl"))

    def parse_source_file(self, source_path: Path, root: Path) -> Iterator[SessionRecord]:
        if not source_path.is_file():
            return
        fallback_ts = self.iso_from_mtime(source_path)
        messages: List[MessageRecord] = []
        session_id = source_path.stem
        project_path = source_path.parent.name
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

                    ts = self.normalize_timestamp(obj.get("timestamp"), fallback_ts)
                    if idx == 0:
                        created_at = ts
                    updated_at = ts

                    if obj.get("sessionId"):
                        session_id = str(obj["sessionId"])
                    if obj.get("cwd"):
                        project_path = str(obj["cwd"])

                    msg_obj = obj.get("message") if isinstance(obj.get("message"), dict) else obj
                    raw_role = msg_obj.get("role") or obj.get("type") or ""
                    role = self._map_role(raw_role)
                    text = self._extract_content(msg_obj.get("content"))
                    if not text:
                        continue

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
                session_id=f"claude:{session_id}",
                title=title or f"Claude Code {session_id[:12]}",
                project_path=project_path,
                source_path=str(source_path),
                created_at=created_at,
                updated_at=updated_at,
                raw_bytes=raw_bytes,
                messages=messages,
            )

    @staticmethod
    def _map_role(raw: Any) -> str:
        val = str(raw).lower()
        if val in ("user", "human"):
            return "user"
        if val in ("assistant", "model"):
            return "assistant"
        if val in ("tool", "tool_result", "tool_use"):
            return "tool"
        if val == "system":
            return "system"
        return "assistant"

    @staticmethod
    def _extract_content(content: Any) -> str:
        if isinstance(content, str):
            return content.strip()
        if isinstance(content, list):
            parts: List[str] = []
            for block in content:
                if isinstance(block, str):
                    parts.append(block)
                elif isinstance(block, dict):
                    btype = block.get("type", "")
                    if btype == "text" and isinstance(block.get("text"), str):
                        parts.append(block["text"])
                    elif btype == "tool_use":
                        name = block.get("name", "tool")
                        inp = json.dumps(block.get("input", {}), ensure_ascii=False)
                        parts.append(f"[tool_use: {name}] {inp}")
                    elif btype == "tool_result":
                        res = block.get("content", "")
                        if isinstance(res, list):
                            res = "\n".join(str(x.get("text", x)) if isinstance(x, dict) else str(x) for x in res)
                        parts.append(f"[tool_result] {res}")
            return "\n".join(p for p in parts if p.strip()).strip()
        return ""
