"""Phase 4 测试：本地 HTTP API 与静态 Web UI 端到端集成测试."""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
import urllib.parse
import urllib.request
from pathlib import Path

from agentvault.server import create_server
from tests.helpers import create_mock_workspace


class TestPhase4Server(unittest.TestCase):
    def test_end_to_end_http_api(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = create_mock_workspace(Path(tmp))
            server = create_server(cfg, host="127.0.0.1", port=0)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{port}"

            try:
                with urllib.request.urlopen(f"{base}/") as resp:
                    html_text = resp.read().decode("utf-8")
                    self.assertEqual(resp.status, 200)
                    self.assertIn("AgentVault", html_text)

                with urllib.request.urlopen(f"{base}/api/scan") as resp:
                    scan_data = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(len(scan_data["tools"]), 4)

                req = urllib.request.Request(
                    f"{base}/api/archive/sync",
                    data=b"{}",
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req) as resp:
                    sync_data = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(sync_data["sessions_upserted"], 4)

                with urllib.request.urlopen(f"{base}/api/archive/search?q=trigram") as resp:
                    search_data = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(search_data["total"], 2)
                    sid = search_data["items"][0]["session_id"]

                with urllib.request.urlopen(f"{base}/api/archive/export?id={urllib.parse.quote(sid)}") as resp:
                    md = resp.read().decode("utf-8")
                    self.assertIn("FTS5 trigram", md)
            finally:
                server.shutdown()
                server.server_close()

    def test_progressive_scan_returns_skeleton_then_completes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = create_mock_workspace(Path(tmp))
            server = create_server(cfg, host="127.0.0.1", port=0)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{port}"

            try:
                with urllib.request.urlopen(f"{base}/api/scan?progressive=true") as resp:
                    first = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(len(first["tools"]), 4)

                final = first
                for _ in range(30):
                    if not final.get("in_progress") and not final.get("stale"):
                        break
                    time.sleep(0.1)
                    with urllib.request.urlopen(f"{base}/api/scan?progressive=true") as resp:
                        final = json.loads(resp.read().decode("utf-8"))

                self.assertFalse(final.get("in_progress", False))
                self.assertGreater(final["total_logical_bytes"], 0)
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
