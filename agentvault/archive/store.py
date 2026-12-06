"""Phase 3: SQLite + FTS5 (trigram) + Zstd 统一高压缩归档存储引擎."""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

from ..models import MessageRecord, SessionRecord
from .codec import CompressionCodec


class ArchiveStore:
    """高压缩可检索归档库（sessions + messages + messages_fts + sync_state + zstd_dicts）."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()
        self._dict_cache: Dict[int, bytes] = {}
        self.codec = self._load_active_codec()

    def _connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(str(self.db_path), timeout=10.0)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA foreign_keys = ON;")
        con.execute("PRAGMA journal_mode = WAL;")
        return con

    @contextmanager
    def _session(self) -> Iterator[sqlite3.Connection]:
        """事务上下文：正常提交、异常回滚，并始终关闭连接释放文件句柄.

        sqlite3.Connection 自身的 `with` 只管理事务、不关闭连接，
        在 Windows 上会因句柄未释放而锁住 archive.db（WAL/临时目录清理失败）。
        """
        con = self._connect()
        try:
            with con:
                yield con
        finally:
            con.close()

    def _init_schema(self) -> None:
        with self._session() as con:
            con.executescript(
                """
                CREATE TABLE IF NOT EXISTS zstd_dicts (
                    dict_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    sample_count INTEGER NOT NULL,
                    dict_blob BLOB NOT NULL
                );

                CREATE TABLE IF NOT EXISTS sessions (
                    session_id TEXT PRIMARY KEY,
                    tool_id TEXT NOT NULL,
                    title TEXT NOT NULL,
                    project_path TEXT NOT NULL,
                    source_path TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    raw_bytes INTEGER NOT NULL DEFAULT 0,
                    compressed_bytes INTEGER NOT NULL DEFAULT 0,
                    message_count INTEGER NOT NULL DEFAULT 0,
                    metadata_json TEXT NOT NULL DEFAULT '{}'
                );
                CREATE INDEX IF NOT EXISTS idx_sessions_tool ON sessions(tool_id);
                CREATE INDEX IF NOT EXISTS idx_sessions_updated ON sessions(updated_at DESC);
                CREATE INDEX IF NOT EXISTS idx_sessions_raw_bytes ON sessions(raw_bytes DESC);

                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL REFERENCES sessions(session_id) ON DELETE CASCADE,
                    tool_id TEXT NOT NULL,
                    seq INTEGER NOT NULL,
                    role TEXT NOT NULL,
                    timestamp TEXT,
                    content_blob BLOB NOT NULL,
                    codec TEXT NOT NULL,
                    dict_id INTEGER,
                    raw_bytes INTEGER NOT NULL,
                    compressed_bytes INTEGER NOT NULL,
                    metadata_json TEXT NOT NULL DEFAULT '{}'
                );
                CREATE INDEX IF NOT EXISTS idx_messages_session ON messages(session_id, seq);
                CREATE INDEX IF NOT EXISTS idx_messages_role ON messages(role);

                CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
                    content,
                    session_id UNINDEXED,
                    tool_id UNINDEXED,
                    role UNINDEXED,
                    tokenize = 'trigram'
                );

                CREATE TABLE IF NOT EXISTS sync_state (
                    source_path TEXT PRIMARY KEY,
                    tool_id TEXT NOT NULL,
                    mtime_ns INTEGER NOT NULL,
                    file_size INTEGER NOT NULL,
                    content_hash TEXT,
                    last_synced_at TEXT NOT NULL,
                    session_count INTEGER NOT NULL DEFAULT 0
                );
                """
            )

    def _load_active_codec(self) -> CompressionCodec:
        with self._session() as con:
            row = con.execute(
                "SELECT dict_id, dict_blob FROM zstd_dicts ORDER BY dict_id DESC LIMIT 1;"
            ).fetchone()
        if row:
            self._dict_cache[int(row["dict_id"])] = bytes(row["dict_blob"])
            return CompressionCodec(dict_bytes=bytes(row["dict_blob"]))
        return CompressionCodec()

    def active_dict_id(self) -> Optional[int]:
        if not self._dict_cache:
            return None
        return max(self._dict_cache.keys())

    def get_dict_bytes(self, dict_id: Optional[int]) -> Optional[bytes]:
        if dict_id is None:
            return None
        if dict_id in self._dict_cache:
            return self._dict_cache[dict_id]
        with self._session() as con:
            row = con.execute(
                "SELECT dict_blob FROM zstd_dicts WHERE dict_id = ?;",
                (dict_id,),
            ).fetchone()
        if row:
            blob = bytes(row["dict_blob"])
            self._dict_cache[dict_id] = blob
            return blob
        return None

    def upsert_session(self, session: SessionRecord) -> Tuple[int, int]:
        """写入或增量更新单个会话及其压缩消息与 FTS5 索引，返回 (raw_bytes, compressed_bytes)."""
        active_dict_id = self.active_dict_id() if self.codec.backend_name == "zstd+dict" else None
        total_msg_raw = 0
        total_msg_comp = 0

        encoded_rows = []
        for idx, msg in enumerate(session.messages):
            raw_len = len(msg.content.encode("utf-8"))
            blob, codec_name = self.codec.compress(msg.content)
            comp_len = len(blob)
            total_msg_raw += raw_len
            total_msg_comp += comp_len
            encoded_rows.append(
                (
                    session.session_id,
                    session.tool_id,
                    msg.seq if msg.seq is not None else idx,
                    msg.role,
                    msg.timestamp,
                    blob,
                    codec_name,
                    active_dict_id if codec_name == "zstd+dict" else None,
                    raw_len,
                    comp_len,
                    json.dumps(msg.metadata, ensure_ascii=False),
                    msg.content,
                )
            )

        effective_raw = max(session.raw_bytes, total_msg_raw)

        with self._session() as con:
            old_ids = [
                r[0]
                for r in con.execute(
                    "SELECT id FROM messages WHERE session_id = ?;", (session.session_id,)
                ).fetchall()
            ]
            if old_ids:
                placeholders = ",".join("?" for _ in old_ids)
                con.execute(f"DELETE FROM messages_fts WHERE rowid IN ({placeholders});", old_ids)
                con.execute("DELETE FROM messages WHERE session_id = ?;", (session.session_id,))

            con.execute(
                """
                INSERT OR REPLACE INTO sessions (
                    session_id, tool_id, title, project_path, source_path,
                    created_at, updated_at, raw_bytes, compressed_bytes,
                    message_count, metadata_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    session.session_id,
                    session.tool_id,
                    session.title,
                    session.project_path,
                    session.source_path,
                    session.created_at,
                    session.updated_at,
                    effective_raw,
                    total_msg_comp,
                    len(encoded_rows),
                    json.dumps(session.metadata, ensure_ascii=False),
                ),
            )

            for row in encoded_rows:
                cur = con.execute(
                    """
                    INSERT INTO messages (
                        session_id, tool_id, seq, role, timestamp,
                        content_blob, codec, dict_id, raw_bytes, compressed_bytes, metadata_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    row[:11],
                )
                msg_id = cur.lastrowid
                con.execute(
                    """
                    INSERT INTO messages_fts (rowid, content, session_id, tool_id, role)
                    VALUES (?, ?, ?, ?, ?);
                    """,
                    (msg_id, row[11], session.session_id, session.tool_id, row[3]),
                )

        return effective_raw, total_msg_comp

    def get_sync_state(self, source_path: str) -> Optional[Dict[str, Any]]:
        with self._session() as con:
            row = con.execute(
                "SELECT * FROM sync_state WHERE source_path = ?;", (source_path,)
            ).fetchone()
        return dict(row) if row else None

    def save_sync_state(
        self,
        source_path: str,
        tool_id: str,
        mtime_ns: int,
        file_size: int,
        last_synced_at: str,
        session_count: int,
        content_hash: Optional[str] = None,
    ) -> None:
        with self._session() as con:
            con.execute(
                """
                INSERT OR REPLACE INTO sync_state (
                    source_path, tool_id, mtime_ns, file_size,
                    content_hash, last_synced_at, session_count
                ) VALUES (?, ?, ?, ?, ?, ?, ?);
                """,
                (source_path, tool_id, mtime_ns, file_size, content_hash, last_synced_at, session_count),
            )

    def get_stats(self) -> Dict[str, Any]:
        with self._session() as con:
            row = con.execute(
                """
                SELECT
                    COUNT(*) AS session_count,
                    COALESCE(SUM(message_count), 0) AS message_count,
                    COALESCE(SUM(raw_bytes), 0) AS total_raw_bytes,
                    COALESCE(SUM(compressed_bytes), 0) AS total_compressed_bytes
                FROM sessions;
                """
            ).fetchone()
            by_tool = [
                dict(r)
                for r in con.execute(
                    """
                    SELECT tool_id, COUNT(*) AS sessions, COALESCE(SUM(message_count), 0) AS messages,
                           COALESCE(SUM(raw_bytes), 0) AS raw_bytes,
                           COALESCE(SUM(compressed_bytes), 0) AS compressed_bytes
                    FROM sessions GROUP BY tool_id ORDER BY raw_bytes DESC;
                    """
                ).fetchall()
            ]

        raw_b = int(row["total_raw_bytes"])
        comp_b = int(row["total_compressed_bytes"])
        db_file_size = self.db_path.stat().st_size if self.db_path.exists() else 0
        ratio = round(raw_b / comp_b, 2) if comp_b > 0 else 1.0
        return {
            "db_path": str(self.db_path),
            "db_file_bytes": db_file_size,
            "codec": self.codec.backend_name,
            "zstd_available": CompressionCodec.zstd_available(),
            "session_count": int(row["session_count"]),
            "message_count": int(row["message_count"]),
            "total_raw_bytes": raw_b,
            "total_compressed_bytes": comp_b,
            "content_compression_ratio": ratio,
            "by_tool": by_tool,
        }

    def read_session_messages(self, session_id: str) -> List[MessageRecord]:
        with self._session() as con:
            rows = con.execute(
                """
                SELECT m.seq, m.role, m.timestamp, m.content_blob, m.codec, m.dict_id,
                       m.metadata_json, f.content AS fts_content
                FROM messages m
                LEFT JOIN messages_fts f ON f.rowid = m.id
                WHERE m.session_id = ?
                ORDER BY m.seq ASC, m.id ASC;
                """,
                (session_id,),
            ).fetchall()
        result: List[MessageRecord] = []
        for r in rows:
            db_dict = self.get_dict_bytes(r["dict_id"])
            try:
                text = self.codec.decompress(bytes(r["content_blob"]), r["codec"], dict_bytes=db_dict)
            except RuntimeError:
                if r["fts_content"] is not None:
                    text = str(r["fts_content"])
                else:
                    raise
            result.append(
                MessageRecord(
                    role=r["role"],
                    content=text,
                    timestamp=r["timestamp"],
                    seq=int(r["seq"]),
                    metadata=json.loads(r["metadata_json"] or "{}"),
                )
            )
        return result
