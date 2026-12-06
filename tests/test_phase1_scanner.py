"""Phase 1 测试：资产盘点引擎、Adapter 框架与 SQLite 只读诊断."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from agentvault.scanner import AssetScanner
from agentvault.sqlite_diag import diagnose_sqlite
from tests.helpers import create_mock_workspace


class TestPhase1Scanner(unittest.TestCase):
    def test_scan_all_four_tools_and_sqlite_health(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = create_mock_workspace(Path(tmp))
            scanner = AssetScanner(cfg)
            report = scanner.scan_all()

            self.assertEqual(len(report.tools), 4)
            self.assertTrue(all(t.exists for t in report.tools))
            self.assertGreater(report.total_logical_bytes, 0)
            self.assertGreater(report.total_reclaimable_sqlite_bytes, 0)

            cursor_node = next(t for t in report.tools if t.tool_id == "cursor")
            gs = next(c for c in cursor_node.children if c.name == "globalStorage")
            vscdb = next(f for f in gs.children if f.name == "state.vscdb")
            self.assertTrue(vscdb.is_sqlite)
            self.assertIsNotNone(vscdb.sqlite_health)
            self.assertIsNone(vscdb.sqlite_health.error)
            self.assertGreater(vscdb.sqlite_health.freelist_count, 0)
            self.assertIn("sqlite_vacuum", vscdb.recommended_strategies)

    def test_include_optional_adapters(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = create_mock_workspace(Path(tmp))
            report = AssetScanner(cfg).scan_all(include_optional=True)
            ids = {t.tool_id for t in report.tools}
            self.assertIn("windsurf", ids)
            self.assertIn("cline", ids)

    def test_diagnose_missing_sqlite(self) -> None:
        health = diagnose_sqlite(Path("/nonexistent/does_not_exist.sqlite"))
        self.assertIsNotNone(health.error)


if __name__ == "__main__":
    unittest.main()
