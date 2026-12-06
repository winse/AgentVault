"""Phase 2: 原地空间优化执行器 (In-Place Optimizer).

支持：
  - NTFS 透明压缩 (`compact /c`) 与一键解压还原 (`compact /u`)
  - SQLite 原地重组 (`VACUUM`)
  - 强制执行前置风控校验 (PreflightGuard)
  - 自动采集前后双口径体积，生成并持久化 DiffReport
"""

from __future__ import annotations

import sqlite3
import subprocess
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable, List, Optional, Tuple

from .config import AgentVaultConfig
from .diff_store import DiffStore
from .models import DiffItem, DiffReport, OptimizationTarget, PreflightReport
from .platform_fs import get_dir_size_info, get_file_size_info, is_windows
from .preflight import PreflightGuard


class PreflightBlockedError(RuntimeError):
    """当存在未通过的硬性前置条件 (blocker) 时抛出."""

    def __init__(self, report: PreflightReport) -> None:
        self.report = report
        reasons = [c.title for c in report.checks if c.severity == "blocker" and not c.passed]
        super().__init__(f"前置风控未通过 ({report.blocker_count} 项阻断): " + "; ".join(reasons))


class InPlaceOptimizer:
    """原地空间优化器（不删除、不迁移）."""

    def __init__(
        self,
        config: Optional[AgentVaultConfig] = None,
        guard: Optional[PreflightGuard] = None,
        diff_store: Optional[DiffStore] = None,
        compact_runner: Optional[Callable[[Path, bool], Tuple[bool, str]]] = None,
    ) -> None:
        self.config = config or AgentVaultConfig()
        self.guard = guard or PreflightGuard(self.config)
        self.diff_store = diff_store or DiffStore(self.config.history_db_path)
        self._compact_runner = compact_runner or self._run_windows_compact

    def preflight(self, targets: Iterable[OptimizationTarget]) -> PreflightReport:
        return self.guard.check(targets)

    def execute(
        self,
        targets: Iterable[OptimizationTarget],
        dry_run: bool = False,
        force_skip_preflight: bool = False,
    ) -> DiffReport:
        target_list = list(targets)
        if not force_skip_preflight:
            pre = self.guard.check(target_list)
            if not pre.can_execute and not dry_run:
                raise PreflightBlockedError(pre)

        t0 = time.perf_counter()
        diff_items: List[DiffItem] = []

        for target in target_list:
            diff_items.append(self._execute_single(target, dry_run=dry_run))

        total_duration = round(time.perf_counter() - t0, 3)
        tot_b_log = sum(i.before_logical_bytes for i in diff_items)
        tot_b_disk = sum(i.before_disk_bytes for i in diff_items)
        tot_a_log = sum(i.after_logical_bytes for i in diff_items)
        tot_a_disk = sum(i.after_disk_bytes for i in diff_items)
        tot_saved = tot_b_disk - tot_a_disk
        tot_pct = round((tot_saved / tot_b_disk) * 100.0, 2) if tot_b_disk > 0 else 0.0

        report = DiffReport(
            operation_id=f"op_{datetime.now(tz=timezone.utc).strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}",
            created_at=datetime.now(tz=timezone.utc).isoformat(),
            dry_run=dry_run,
            total_before_logical_bytes=tot_b_log,
            total_before_disk_bytes=tot_b_disk,
            total_after_logical_bytes=tot_a_log,
            total_after_disk_bytes=tot_a_disk,
            total_saved_disk_bytes=tot_saved,
            total_saved_percent=tot_pct,
            total_duration_seconds=total_duration,
            items=diff_items,
        )
        self.diff_store.save_report(report)
        return report

    def undo_operation(self, operation_id: str, dry_run: bool = False) -> DiffReport:
        """对历史记录中某次 NTFS 压缩任务一键执行撤销（解压）."""
        original = self.diff_store.get_report(operation_id)
        if original is None:
            raise ValueError(f"未找到操作记录: {operation_id}")

        undo_targets = [
            OptimizationTarget(
                path=item.path,
                tool_id=item.tool_id,
                strategy="ntfs_decompress",
            )
            for item in original.items
            if item.strategy == "ntfs_compress" and item.status == "success" and not item.undone
        ]
        if not undo_targets:
            raise ValueError(f"操作 {operation_id} 中没有可撤销的 NTFS 压缩项")

        undo_report = self.execute(undo_targets, dry_run=dry_run)
        if not dry_run:
            self.diff_store.mark_undone(operation_id)
        return undo_report

    def _measure_path(self, path: Path) -> Tuple[int, int]:
        if not path.exists():
            return 0, 0
        if path.is_file():
            info = get_file_size_info(path)
            return info.logical_bytes, info.disk_bytes
        logical, disk, _cnt, _comp = get_dir_size_info(path)
        return logical, disk

    def _execute_single(self, target: OptimizationTarget, dry_run: bool) -> DiffItem:
        path = Path(target.path)
        b_log, b_disk = self._measure_path(path)
        t0 = time.perf_counter()
        reversible = target.strategy in ("ntfs_compress", "ntfs_decompress")

        if dry_run:
            return DiffItem(
                path=str(path),
                tool_id=target.tool_id,
                strategy=target.strategy,
                reversible=reversible,
                status="dry_run",
                before_logical_bytes=b_log,
                before_disk_bytes=b_disk,
                after_logical_bytes=b_log,
                after_disk_bytes=b_disk,
                saved_disk_bytes=0,
                saved_percent=0.0,
                compression_ratio=round(b_log / b_disk, 3) if b_disk > 0 else 1.0,
                duration_seconds=round(time.perf_counter() - t0, 3),
                message="演练模式（Dry-Run）：未修改任何磁盘文件",
            )

        status = "success"
        message = ""
        try:
            if target.strategy == "ntfs_compress":
                ok, message = self._compact_runner(path, True)
                status = "success" if ok else "failed"
            elif target.strategy == "ntfs_decompress":
                ok, message = self._compact_runner(path, False)
                status = "success" if ok else "failed"
            elif target.strategy == "sqlite_vacuum":
                ok, message = self._run_sqlite_vacuum(path)
                status = "success" if ok else "failed"
            else:
                status = "failed"
                message = f"不支持的优化策略: {target.strategy}"
        except Exception as exc:
            status = "failed"
            message = f"执行异常: {exc}"

        a_log, a_disk = self._measure_path(path)
        saved = b_disk - a_disk
        saved_pct = round((saved / b_disk) * 100.0, 2) if b_disk > 0 else 0.0
        comp_ratio = round(a_log / a_disk, 3) if a_disk > 0 else 1.0
        duration = round(time.perf_counter() - t0, 3)

        return DiffItem(
            path=str(path),
            tool_id=target.tool_id,
            strategy=target.strategy,
            reversible=reversible,
            status=status,
            before_logical_bytes=b_log,
            before_disk_bytes=b_disk,
            after_logical_bytes=a_log,
            after_disk_bytes=a_disk,
            saved_disk_bytes=saved,
            saved_percent=saved_pct,
            compression_ratio=comp_ratio,
            duration_seconds=duration,
            message=message,
        )

    @staticmethod
    def _run_windows_compact(path: Path, compress: bool) -> Tuple[bool, str]:
        if not is_windows():
            return False, "当前操作系统不支持 Windows NTFS compact 命令"
        flag = "/c" if compress else "/u"
        if path.is_dir():
            cmd = ["compact", flag, f"/s:{path}", "/i", "/q"]
        else:
            cmd = ["compact", flag, "/i", "/q", str(path)]
        proc = subprocess.run(cmd, capture_output=True, text=True)
        if proc.returncode == 0:
            action = "NTFS 压缩完成" if compress else "NTFS 解压还原完成"
            return True, f"{action}: {proc.stdout.strip()[:200]}"
        err = (proc.stderr or proc.stdout).strip()
        return False, f"compact 返回错误码 {proc.returncode}: {err[:200]}"

    @staticmethod
    def _run_sqlite_vacuum(db_path: Path) -> Tuple[bool, str]:
        con = sqlite3.connect(str(db_path), timeout=5.0)
        try:
            con.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            con.execute("VACUUM;")
            return True, "SQLite VACUUM 重组完成，空闲页已回收"
        finally:
            con.close()
