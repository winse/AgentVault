"""Phase 3 测试：四大工具解析器、增量同步、压缩存储、FTS5 检索、正则与 Markdown 导出."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from agentvault.archive import ArchiveSearchEngine, ArchiveStore, ArchiveSyncEngine
from tests.helpers import create_mock_workspace


class TestPhase3Archive(unittest.TestCase):
    def test_sync_incremental_browse_search_and_export(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = create_mock_workspace(Path(tmp))
            store = ArchiveStore(cfg.archive_db_path)
            sync = ArchiveSyncEngine(cfg, store=store)
            search = ArchiveSearchEngine(store)

            s1 = sync.sync()
            self.assertEqual(s1.sources_checked, 4)
            self.assertEqual(s1.sources_parsed, 4)
            self.assertEqual(s1.sessions_upserted, 4)
            self.assertEqual(s1.errors, [])

            s2 = sync.sync()
            self.assertEqual(s2.sources_checked, 4)
            self.assertEqual(s2.sources_skipped_unchanged, 4)
            self.assertEqual(s2.sources_parsed, 0)

            stats = store.get_stats()
            self.assertEqual(stats["session_count"], 4)
            self.assertGreaterEqual(stats["message_count"], 8)

            browsed = search.browse_sessions(tool_id="cursor")
            self.assertEqual(browsed["total"], 1)
            cursor_sid = browsed["items"][0]["session_id"]

            hits_cn = search.search_messages("空闲页")
            self.assertGreaterEqual(hits_cn["total"], 1)
            self.assertIn("<mark>", hits_cn["items"][0]["snippet"])

            hits_tool = search.search_messages("EXIT_CODE=0", role="tool")
            self.assertEqual(hits_tool["total"], 1)
            self.assertEqual(hits_tool["items"][0]["tool_id"], "codex")

            hits_rx = search.search_messages(r"8:1.*12:1", use_regex=True)
            self.assertEqual(hits_rx["total"], 1)
            self.assertEqual(hits_rx["items"][0]["tool_id"], "opencode")

            md = search.export_session_markdown(cursor_sid)
            self.assertIsNotNone(md)
            self.assertIn("# 优化 SQLite VACUUM 与 NTFS 压缩方案", md)
            self.assertIn("## User", md)
            self.assertIn("## Assistant", md)

    def test_zstd_record_fallback_to_fts_when_zstd_unavailable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = create_mock_workspace(Path(tmp))
            store = ArchiveStore(cfg.archive_db_path)
            ArchiveSyncEngine(cfg, store=store).sync()

            browsed = ArchiveSearchEngine(store).browse_sessions(tool_id="cursor")
            sid = browsed["items"][0]["session_id"]

            with store._session() as con:
                con.execute("UPDATE messages SET codec = 'zstd', content_blob = X'28B52FFD' WHERE session_id = ?;", (sid,))

            original_decompress = store.codec.decompress

            def _raise_missing_zstd(blob: bytes, codec: str, dict_bytes=None) -> str:
                if codec in ("zstd", "zstd+dict"):
                    raise RuntimeError("该记录使用 Zstd 压缩，请先安装 zstandard: pip install zstandard")
                return original_decompress(blob, codec, dict_bytes=dict_bytes)

            store.codec.decompress = _raise_missing_zstd  # type: ignore[method-assign]
            msgs = store.read_session_messages(sid)
            self.assertGreaterEqual(len(msgs), 2)
            self.assertTrue(any("state.vscdb" in m.content for m in msgs))


if __name__ == "__main__":
    unittest.main()
