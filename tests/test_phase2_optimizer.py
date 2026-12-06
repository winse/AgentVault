"""Phase 2 测试：前置风控、SQLite VACUUM 原地重组、NTFS 压缩与一键撤销."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from agentvault.models import OptimizationTarget
from agentvault.optimizer import InPlaceOptimizer, PreflightBlockedError
from agentvault.preflight import PreflightGuard
from agentvault.sqlite_diag import diagnose_sqlite
from tests.helpers import create_mock_workspace


class TestPhase2Optimizer(unittest.TestCase):
    def test_preflight_blocks_running_process_and_low_disk(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = create_mock_workspace(Path(tmp))
            vscdb = cfg.get_override("cursor") / "globalStorage" / "state.vscdb"
            target = OptimizationTarget(path=str(vscdb), tool_id="cursor", strategy="sqlite_vacuum")

            guard = PreflightGuard(
                cfg,
                process_provider=lambda: {"cursor.exe", "explorer.exe"},
                free_space_provider=lambda _p: 1024,
            )
            pre = guard.check([target])
            self.assertFalse(pre.can_execute)
            codes = {c.code for c in pre.checks}
            self.assertIn("PROCESS_RUNNING", codes)
            self.assertIn("DISK_SPACE_INSUFFICIENT", codes)
            self.assertTrue(len(pre.side_effects) >= 1)

            opt = InPlaceOptimizer(cfg, guard=guard)
            with self.assertRaises(PreflightBlockedError):
                opt.execute([target], dry_run=False)

    def test_sqlite_vacuum_reclaims_freelist_and_saves_diff(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = create_mock_workspace(Path(tmp))
            vscdb = cfg.get_override("cursor") / "globalStorage" / "state.vscdb"
            before_health = diagnose_sqlite(vscdb)
            self.assertGreater(before_health.freelist_count, 0)

            guard = PreflightGuard(cfg, process_provider=lambda: set())
            opt = InPlaceOptimizer(cfg, guard=guard)
            target = OptimizationTarget(path=str(vscdb), tool_id="cursor", strategy="sqlite_vacuum")

            diff = opt.execute([target], dry_run=False)
            self.assertEqual(diff.items[0].status, "success")
            self.assertGreater(diff.total_before_logical_bytes, diff.total_after_logical_bytes)

            after_health = diagnose_sqlite(vscdb)
            self.assertEqual(after_health.freelist_count, 0)

            history = opt.diff_store.list_reports()
            self.assertEqual(len(history), 1)
            self.assertEqual(history[0]["operation_id"], diff.operation_id)

    def test_ntfs_compress_and_undo_flow(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = create_mock_workspace(Path(tmp))
            sessions_dir = cfg.get_override("codex") / "sessions"
            calls = []

            def fake_compact(path: Path, compress: bool):
                calls.append((str(path), compress))
                return True, "mock compact ok"

            guard = PreflightGuard(cfg, process_provider=lambda: set())
            opt = InPlaceOptimizer(cfg, guard=guard, compact_runner=fake_compact)
            target = OptimizationTarget(path=str(sessions_dir), tool_id="codex", strategy="ntfs_compress")

            diff = opt.execute([target], dry_run=False)
            self.assertEqual(diff.items[0].status, "success")
            self.assertEqual(calls[-1], (str(sessions_dir), True))

            undo_diff = opt.undo_operation(diff.operation_id, dry_run=False)
            self.assertEqual(undo_diff.items[0].strategy, "ntfs_decompress")
            self.assertEqual(calls[-1], (str(sessions_dir), False))

            with self.assertRaises(ValueError):
                opt.undo_operation(diff.operation_id)


if __name__ == "__main__":
    unittest.main()
