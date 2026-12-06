"""Phase 3: 归档浏览（Browse）与跨工具全文检索（Search & Markdown Export）."""

from __future__ import annotations

import html
import re
from typing import Any, Dict, List, Optional

from .store import ArchiveStore


class ArchiveSearchEngine:
    """列（Browse）与搜（Search）查询引擎."""

    def __init__(self, store: ArchiveStore) -> None:
        self.store = store

    def browse_sessions(
        self,
        tool_id: Optional[str] = None,
        project_query: Optional[str] = None,
        date_from: Optional[str] = None,
        date_to: Optional[str] = None,
        sort_by: str = "updated_at",
        sort_order: str = "desc",
        limit: int = 50,
        offset: int = 0,
    ) -> Dict[str, Any]:
        allowed_sort = {
            "updated_at": "updated_at",
            "created_at": "created_at",
            "raw_bytes": "raw_bytes",
            "message_count": "message_count",
            "title": "title",
        }
        col = allowed_sort.get(sort_by, "updated_at")
        direction = "ASC" if sort_order.lower() == "asc" else "DESC"

        clauses: List[str] = []
        params: List[Any] = []
        if tool_id:
            clauses.append("tool_id = ?")
            params.append(tool_id.lower())
        if project_query:
            clauses.append("(project_path LIKE ? OR title LIKE ?)")
            like = f"%{project_query}%"
            params.extend([like, like])
        if date_from:
            clauses.append("updated_at >= ?")
            params.append(date_from)
        if date_to:
            clauses.append("updated_at <= ?")
            params.append(date_to)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self.store._connect() as con:
            total = int(
                con.execute(f"SELECT COUNT(*) FROM sessions {where_sql};", params).fetchone()[0]
            )
            rows = con.execute(
                f"""
                SELECT session_id, tool_id, title, project_path, source_path,
                       created_at, updated_at, raw_bytes, compressed_bytes, message_count
                FROM sessions
                {where_sql}
                ORDER BY {col} {direction}
                LIMIT ? OFFSET ?;
                """,
                [*params, limit, offset],
            ).fetchall()

        return {
            "total": total,
            "limit": limit,
            "offset": offset,
            "items": [dict(r) for r in rows],
        }

    def search_messages(
        self,
        query: str,
        tool_id: Optional[str] = None,
        role: Optional[str] = None,
        use_regex: bool = False,
        limit: int = 50,
        offset: int = 0,
    ) -> Dict[str, Any]:
        q = (query or "").strip()
        if not q:
            return {"query": "", "total": 0, "items": []}

        if use_regex:
            return self._regex_search(q, tool_id=tool_id, role=role, limit=limit, offset=offset)

        clauses: List[str] = []
        params: List[Any] = []

        use_fts = len(q) >= 3
        if use_fts:
            escaped = q.replace('"', '""')
            clauses.append("messages_fts MATCH ?")
            params.append(f'"{escaped}"')
        else:
            clauses.append("messages_fts.content LIKE ?")
            params.append(f"%{q}%")

        if tool_id:
            clauses.append("m.tool_id = ?")
            params.append(tool_id.lower())
        if role:
            clauses.append("m.role = ?")
            params.append(role.lower())

        where_sql = " AND ".join(clauses)
        snippet_expr = (
            "snippet(messages_fts, 0, '<mark>', '</mark>', ' … ', 24)"
            if use_fts
            else "substr(messages_fts.content, 1, 240)"
        )

        with self.store._connect() as con:
            total = int(
                con.execute(
                    f"""
                    SELECT COUNT(*)
                    FROM messages_fts
                    JOIN messages m ON m.id = messages_fts.rowid
                    WHERE {where_sql};
                    """,
                    params,
                ).fetchone()[0]
            )
            rows = con.execute(
                f"""
                SELECT m.id AS message_id, m.session_id, m.tool_id, m.seq, m.role, m.timestamp,
                       s.title AS session_title, s.project_path,
                       {snippet_expr} AS snippet
                FROM messages_fts
                JOIN messages m ON m.id = messages_fts.rowid
                JOIN sessions s ON s.session_id = m.session_id
                WHERE {where_sql}
                ORDER BY m.timestamp DESC, m.id DESC
                LIMIT ? OFFSET ?;
                """,
                [*params, limit, offset],
            ).fetchall()

        items: List[Dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            if not use_fts:
                item["snippet"] = self._highlight_plain(item["snippet"], q)
            items.append(item)

        return {"query": q, "use_regex": False, "total": total, "items": items}

    def _regex_search(
        self,
        pattern: str,
        tool_id: Optional[str],
        role: Optional[str],
        limit: int,
        offset: int,
    ) -> Dict[str, Any]:
        try:
            rx = re.compile(pattern, re.IGNORECASE | re.MULTILINE)
        except re.error as exc:
            return {"query": pattern, "use_regex": True, "error": f"无效正则表达式: {exc}", "total": 0, "items": []}

        clauses: List[str] = []
        params: List[Any] = []
        if tool_id:
            clauses.append("m.tool_id = ?")
            params.append(tool_id.lower())
        if role:
            clauses.append("m.role = ?")
            params.append(role.lower())
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""

        matched: List[Dict[str, Any]] = []
        with self.store._connect() as con:
            rows = con.execute(
                f"""
                SELECT m.id AS message_id, m.session_id, m.tool_id, m.seq, m.role, m.timestamp,
                       s.title AS session_title, s.project_path,
                       messages_fts.content AS content
                FROM messages_fts
                JOIN messages m ON m.id = messages_fts.rowid
                JOIN sessions s ON s.session_id = m.session_id
                {where_sql}
                ORDER BY m.timestamp DESC, m.id DESC;
                """,
                params,
            )
            for r in rows:
                content = r["content"] or ""
                m = rx.search(content)
                if not m:
                    continue
                start = max(0, m.start() - 60)
                end = min(len(content), m.end() + 100)
                raw_slice = content[start:end]
                highlighted = rx.sub(lambda mm: f"<mark>{html.escape(mm.group(0))}</mark>", html.escape(raw_slice))
                if start > 0:
                    highlighted = "… " + highlighted
                if end < len(content):
                    highlighted = highlighted + " …"
                matched.append(
                    {
                        "message_id": r["message_id"],
                        "session_id": r["session_id"],
                        "tool_id": r["tool_id"],
                        "seq": r["seq"],
                        "role": r["role"],
                        "timestamp": r["timestamp"],
                        "session_title": r["session_title"],
                        "project_path": r["project_path"],
                        "snippet": highlighted,
                    }
                )

        return {
            "query": pattern,
            "use_regex": True,
            "total": len(matched),
            "items": matched[offset : offset + limit],
        }

    def get_session_detail(self, session_id: str) -> Optional[Dict[str, Any]]:
        with self.store._connect() as con:
            row = con.execute(
                "SELECT * FROM sessions WHERE session_id = ?;", (session_id,)
            ).fetchone()
        if not row:
            return None
        messages = self.store.read_session_messages(session_id)
        data = dict(row)
        data["messages"] = [m.to_dict() for m in messages]
        return data

    def export_session_markdown(self, session_id: str) -> Optional[str]:
        detail = self.get_session_detail(session_id)
        if detail is None:
            return None
        lines = [
            f"# {detail['title']}",
            "",
            f"- **Tool**: `{detail['tool_id']}`",
            f"- **Session ID**: `{detail['session_id']}`",
            f"- **Project**: `{detail['project_path']}`",
            f"- **Created**: {detail['created_at']}",
            f"- **Updated**: {detail['updated_at']}",
            f"- **Messages**: {detail['message_count']}",
            "",
        ]
        role_labels = {
            "user": "User",
            "assistant": "Assistant",
            "tool": "Tool Output",
            "system": "System",
        }
        for msg in detail["messages"]:
            label = role_labels.get(msg["role"], msg["role"])
            ts = f" ({msg['timestamp']})" if msg.get("timestamp") else ""
            lines.append(f"## {label}{ts}")
            lines.append("")
            lines.append(msg["content"])
            lines.append("")
        return "\n".join(lines)

    @staticmethod
    def _highlight_plain(text: str, query: str) -> str:
        safe = html.escape(text)
        rx = re.compile(re.escape(html.escape(query)), re.IGNORECASE)
        return rx.sub(lambda m: f"<mark>{m.group(0)}</mark>", safe)
