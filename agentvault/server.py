"""Phase 4: AgentVault 本地 HTTP REST API 与 Web UI 服务器（零外部框架依赖）."""

from __future__ import annotations

import json
import mimetypes
import sys
import urllib.parse
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional

from .archive import ArchiveSearchEngine, ArchiveStore, ArchiveSyncEngine
from .config import AgentVaultConfig
from .diff_store import DiffStore
from .models import OptimizationTarget
from .optimizer import InPlaceOptimizer, PreflightBlockedError
from .scanner import AssetScanner


def _resolve_web_dir() -> Path:
    """兼容源码运行与 PyInstaller 单文件打包（sys._MEIPASS）的静态资源路径."""
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidate = Path(meipass) / "agentvault" / "web"
        if candidate.is_dir():
            return candidate
    return Path(__file__).resolve().parent / "web"


WEB_DIR = _resolve_web_dir()


class AgentVaultService:
    """聚合四大模块的服务层容器."""

    def __init__(self, config: Optional[AgentVaultConfig] = None) -> None:
        self.config = config or AgentVaultConfig()
        self.scanner = AssetScanner(self.config)
        self.diff_store = DiffStore(self.config.history_db_path)
        self.optimizer = InPlaceOptimizer(self.config, diff_store=self.diff_store)
        self.archive_store = ArchiveStore(self.config.archive_db_path)
        self.sync_engine = ArchiveSyncEngine(self.config, store=self.archive_store)
        self.search_engine = ArchiveSearchEngine(self.archive_store)


def _parse_targets(raw_targets: List[Dict[str, Any]]) -> List[OptimizationTarget]:
    targets: List[OptimizationTarget] = []
    for item in raw_targets:
        targets.append(
            OptimizationTarget(
                path=str(item["path"]),
                tool_id=str(item.get("tool_id", "unknown")),
                strategy=str(item.get("strategy", "ntfs_compress")),
            )
        )
    return targets


def create_server(
    config: Optional[AgentVaultConfig] = None,
    host: Optional[str] = None,
    port: Optional[int] = None,
) -> ThreadingHTTPServer:
    service = AgentVaultService(config)
    bind_host = host or service.config.host
    bind_port = service.config.port if port is None else port
    web_root = _resolve_web_dir().resolve()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_json(self, payload: Any, status: int = 200) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _send_text(self, text: str, content_type: str, status: int = 200, filename: Optional[str] = None) -> None:
            body = text.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            if filename:
                self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
            self.end_headers()
            self.wfile.write(body)

        def _read_json_body(self) -> Dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0:
                return {}
            raw = self.rfile.read(length)
            return json.loads(raw.decode("utf-8"))

        def _serve_static(self, rel_path: str) -> None:
            clean = rel_path.lstrip("/") or "index.html"
            if ".." in clean:
                self.send_error(HTTPStatus.FORBIDDEN)
                return
            file_path = (web_root / clean).resolve()
            if not str(file_path).startswith(str(web_root)) or not file_path.is_file():
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            ctype, _ = mimetypes.guess_type(str(file_path))
            data = file_path.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", f"{ctype or 'application/octet-stream'}; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)

            try:
                if path == "/api/health":
                    self._send_json({"status": "ok"})
                elif path == "/api/scan":
                    include_opt = qs.get("include_optional", ["false"])[0].lower() == "true"
                    report = service.scanner.scan_all(include_optional=include_opt)
                    self._send_json(report.to_dict())
                elif path == "/api/history":
                    limit = int(qs.get("limit", ["50"])[0])
                    self._send_json({"items": service.diff_store.list_reports(limit=limit)})
                elif path == "/api/archive/stats":
                    self._send_json(service.archive_store.get_stats())
                elif path == "/api/archive/sessions":
                    res = service.search_engine.browse_sessions(
                        tool_id=qs.get("tool_id", [None])[0] or None,
                        project_query=qs.get("project", [None])[0] or None,
                        date_from=qs.get("date_from", [None])[0] or None,
                        date_to=qs.get("date_to", [None])[0] or None,
                        sort_by=qs.get("sort_by", ["updated_at"])[0],
                        sort_order=qs.get("sort_order", ["desc"])[0],
                        limit=int(qs.get("limit", ["50"])[0]),
                        offset=int(qs.get("offset", ["0"])[0]),
                    )
                    self._send_json(res)
                elif path == "/api/archive/search":
                    res = service.search_engine.search_messages(
                        query=qs.get("q", [""])[0],
                        tool_id=qs.get("tool_id", [None])[0] or None,
                        role=qs.get("role", [None])[0] or None,
                        use_regex=qs.get("regex", ["false"])[0].lower() == "true",
                        limit=int(qs.get("limit", ["50"])[0]),
                        offset=int(qs.get("offset", ["0"])[0]),
                    )
                    self._send_json(res)
                elif path == "/api/archive/session":
                    sid = qs.get("id", [""])[0]
                    detail = service.search_engine.get_session_detail(sid)
                    if detail is None:
                        self._send_json({"error": "会话不存在"}, status=404)
                    else:
                        self._send_json(detail)
                elif path == "/api/archive/export":
                    sid = qs.get("id", [""])[0]
                    md = service.search_engine.export_session_markdown(sid)
                    if md is None:
                        self._send_json({"error": "会话不存在"}, status=404)
                    else:
                        safe_name = sid.replace(":", "_").replace("/", "_") + ".md"
                        self._send_text(md, "text/markdown; charset=utf-8", filename=safe_name)
                elif not path.startswith("/api/"):
                    self._serve_static(path)
                else:
                    self._send_json({"error": f"未知接口: {path}"}, status=404)
            except Exception as exc:
                self._send_json({"error": str(exc)}, status=500)

        def do_POST(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path

            try:
                body = self._read_json_body()
                if path == "/api/preflight":
                    targets = _parse_targets(body.get("targets", []))
                    report = service.optimizer.preflight(targets)
                    self._send_json(report.to_dict())
                elif path == "/api/optimize":
                    targets = _parse_targets(body.get("targets", []))
                    dry_run = bool(body.get("dry_run", False))
                    report = service.optimizer.execute(targets, dry_run=dry_run)
                    self._send_json(report.to_dict())
                elif path == "/api/undo":
                    op_id = str(body.get("operation_id", ""))
                    dry_run = bool(body.get("dry_run", False))
                    report = service.optimizer.undo_operation(op_id, dry_run=dry_run)
                    self._send_json(report.to_dict())
                elif path == "/api/archive/sync":
                    tool_ids = body.get("tool_ids")
                    force_full = bool(body.get("force_full", False))
                    summary = service.sync_engine.sync(tool_ids=tool_ids, force_full=force_full)
                    self._send_json(summary.to_dict())
                else:
                    self._send_json({"error": f"未知接口: {path}"}, status=404)
            except PreflightBlockedError as exc:
                self._send_json({"error": str(exc), "preflight": exc.report.to_dict()}, status=409)
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=400)
            except Exception as exc:
                self._send_json({"error": str(exc)}, status=500)

    server = ThreadingHTTPServer((bind_host, bind_port), Handler)
    server.service = service  # type: ignore[attr-defined]
    return server


def run_server(
    config: Optional[AgentVaultConfig] = None,
    host: str = "127.0.0.1",
    port: int = 18765,
    open_browser: bool = False,
) -> None:
    server = create_server(config=config, host=host, port=port)
    url = f"http://{host}:{server.server_address[1]}"
    print(f"AgentVault 本地 Web 控制台已启动: {url}")
    print(f"数据目录: {server.service.config.data_dir}")  # type: ignore[attr-defined]
    print("按 Ctrl+C 停止服务。")
    if open_browser:
        try:
            webbrowser.open(url)
        except Exception:
            pass
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n正在关闭 AgentVault 服务...")
    finally:
        server.server_close()
