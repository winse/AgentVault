"""Phase 2/3: 优化对比报告与可撤销操作历史持久化存储 (DiffStore)."""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

from .models import DiffItem, DiffReport


class DiffStore:
    """将每次优化的 DiffReport 持久化到 operations.db，支持历史回溯与撤销标记."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(str(self.db_path), timeout=5.0)
        con.row_factory = sqlite3.Row
        return con

    @contextmanager
    def _session(self) -> Iterator[sqlite3.Connection]:
        """事务上下文：正常提交、异常回滚，并始终关闭连接释放文件句柄.

        sqlite3.Connection 自身的 `with` 只管理事务、不关闭连接，
        在 Windows 上会因句柄未释放而锁住 operations.db（导致清理失败）。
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
                CREATE TABLE IF NOT EXISTS operations (
                    operation_id TEXT PRIMARY KEY,
                    created_at TEXT NOT NULL,
                    dry_run INTEGER NOT NULL,
                    total_before_logical_bytes INTEGER NOT NULL,
                    total_before_disk_bytes INTEGER NOT NULL,
                    total_after_logical_bytes INTEGER NOT NULL,
                    total_after_disk_bytes INTEGER NOT NULL,
                    total_saved_disk_bytes INTEGER NOT NULL,
                    total_saved_percent REAL NOT NULL,
                    total_duration_seconds REAL NOT NULL,
                    report_json TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_operations_created
                    ON operations(created_at DESC);
                """
            )

    def save_report(self, report: DiffReport) -> None:
        with self._session() as con:
            con.execute(
                """
                INSERT OR REPLACE INTO operations (
                    operation_id, created_at, dry_run,
                    total_before_logical_bytes, total_before_disk_bytes,
                    total_after_logical_bytes, total_after_disk_bytes,
                    total_saved_disk_bytes, total_saved_percent,
                    total_duration_seconds, report_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    report.operation_id,
                    report.created_at,
                    1 if report.dry_run else 0,
                    report.total_before_logical_bytes,
                    report.total_before_disk_bytes,
                    report.total_after_logical_bytes,
                    report.total_after_disk_bytes,
                    report.total_saved_disk_bytes,
                    report.total_saved_percent,
                    report.total_duration_seconds,
                    json.dumps(report.to_dict(), ensure_ascii=False),
                ),
            )

    def get_report(self, operation_id: str) -> Optional[DiffReport]:
        with self._session() as con:
            row = con.execute(
                "SELECT report_json FROM operations WHERE operation_id = ?;",
                (operation_id,),
            ).fetchone()
        if not row:
            return None
        return self._from_dict(json.loads(row["report_json"]))

    def list_reports(self, limit: int = 50) -> List[Dict[str, Any]]:
        with self._session() as con:
            rows = con.execute(
                "SELECT report_json FROM operations ORDER BY created_at DESC LIMIT ?;",
                (limit,),
            ).fetchall()
        return [json.loads(r["report_json"]) for r in rows]

    def mark_undone(self, operation_id: str) -> bool:
        report = self.get_report(operation_id)
        if report is None:
            return False
        changed = False
        for item in report.items:
            if item.strategy == "ntfs_compress" and item.status == "success":
                item.undone = True
                changed = True
        if changed:
            self.save_report(report)
        return changed

    @staticmethod
    def _from_dict(data: Dict[str, Any]) -> DiffReport:
        items = [DiffItem(**i) for i in data.get("items", [])]
        return DiffReport(
            operation_id=data["operation_id"],
            created_at=data["created_at"],
            dry_run=bool(data.get("dry_run", False)),
            total_before_logical_bytes=int(data["total_before_logical_bytes"]),
            total_before_disk_bytes=int(data["total_before_disk_bytes"]),
            total_after_logical_bytes=int(data["total_after_logical_bytes"]),
            total_after_disk_bytes=int(data["total_after_disk_bytes"]),
            total_saved_disk_bytes=int(data["total_saved_disk_bytes"]),
            total_saved_percent=float(data["total_saved_percent"]),
            total_duration_seconds=float(data["total_duration_seconds"]),
            items=items,
        )
