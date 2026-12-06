"""Phase 3: 增量同步引擎 (ArchiveSyncEngine).

基于文件 mtime_ns 与 file_size（增量游标）跳过未变更的历史大文件，
仅解析新增或更新的会话文件，避免重复扫描几十 GB 原始数据。
"""

from __future__ import annotations

import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional

from ..adapters import list_adapters
from ..config import AgentVaultConfig
from .store import ArchiveStore


@dataclass
class SyncSummary:
    started_at: str
    duration_seconds: float
    tools_scanned: List[str] = field(default_factory=list)
    sources_checked: int = 0
    sources_skipped_unchanged: int = 0
    sources_parsed: int = 0
    sessions_upserted: int = 0
    messages_upserted: int = 0
    raw_bytes_indexed: int = 0
    compressed_bytes_stored: int = 0
    errors: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, object]:
        return asdict(self)


class ArchiveSyncEngine:
    """跨工具只读增量归档同步引擎."""

    def __init__(
        self,
        config: Optional[AgentVaultConfig] = None,
        store: Optional[ArchiveStore] = None,
    ) -> None:
        self.config = config or AgentVaultConfig()
        self.store = store or ArchiveStore(self.config.archive_db_path)

    def sync(
        self,
        tool_ids: Optional[List[str]] = None,
        force_full: bool = False,
    ) -> SyncSummary:
        t0 = time.perf_counter()
        started_at = datetime.now(tz=timezone.utc).isoformat()
        adapters = list_adapters(include_optional=False)
        if tool_ids:
            wanted = {t.lower() for t in tool_ids}
            adapters = [a for a in adapters if a.tool_id.lower() in wanted]

        summary = SyncSummary(
            started_at=started_at,
            duration_seconds=0.0,
            tools_scanned=[a.tool_id for a in adapters],
        )

        for adapter in adapters:
            root = adapter.resolve_root_path(self.config)
            if not root.exists():
                continue

            sources = adapter.discover_conversation_sources(root)
            for src in sources:
                summary.sources_checked += 1
                try:
                    st = src.stat()
                except OSError as exc:
                    summary.errors.append(f"无法读取文件状态 {src}: {exc}")
                    continue

                prev = self.store.get_sync_state(str(src))
                if (
                    not force_full
                    and prev is not None
                    and int(prev["mtime_ns"]) == st.st_mtime_ns
                    and int(prev["file_size"]) == st.st_size
                ):
                    summary.sources_skipped_unchanged += 1
                    continue

                summary.sources_parsed += 1
                parsed_sessions = 0
                try:
                    for session in adapter.parse_source_file(src, root):
                        raw_b, comp_b = self.store.upsert_session(session)
                        parsed_sessions += 1
                        summary.sessions_upserted += 1
                        summary.messages_upserted += len(session.messages)
                        summary.raw_bytes_indexed += raw_b
                        summary.compressed_bytes_stored += comp_b

                    self.store.save_sync_state(
                        source_path=str(src),
                        tool_id=adapter.tool_id,
                        mtime_ns=st.st_mtime_ns,
                        file_size=st.st_size,
                        last_synced_at=datetime.now(tz=timezone.utc).isoformat(),
                        session_count=parsed_sessions,
                    )
                except Exception as exc:
                    summary.errors.append(f"解析失败 ({adapter.tool_id}) {src}: {exc}")

        summary.duration_seconds = round(time.perf_counter() - t0, 3)
        return summary
