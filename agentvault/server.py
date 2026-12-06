"""Phase 4: AgentVault 本地 HTTP REST API 与 Web UI 服务器（零外部框架依赖）."""

from __future__ import annotations

import copy
import json
import mimetypes
import os
import sys
import threading
import time
import urllib.parse
import webbrowser
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional

from .archive import ArchiveSearchEngine, ArchiveStore, ArchiveSyncEngine
from .config import AgentVaultConfig
from .diff_store import DiffStore
from .models import AssetNode, OptimizationTarget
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


def _mark_tree_scanning(tools: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """复制工具树并给所有已存在的工具与核心子目录打上 scanning 标记."""
    cloned = copy.deepcopy(tools)
    for tool in cloned:
        if tool.get("exists"):
            tool["scanning"] = True
            for child in tool.get("children") or []:
                if child.get("exists") and child.get("node_type") == "subdir":
                    child["scanning"] = True
    return cloned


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
        self._scan_lock = threading.Lock()
        self._progress_lock = threading.Lock()
        self._scan_cache: Optional[Dict[str, Any]] = None
        self._scan_progress: Optional[Dict[str, Any]] = None
        self._scan_progress_opt: Optional[bool] = None
        self._refresh_thread: Optional[threading.Thread] = None
        self._scan_started_at = 0.0
        self._scan_completed_at = 0.0

    def _init_progress_state(
        self,
        include_optional: bool,
        base_report: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        if base_report is not None and isinstance(base_report.get("tools"), list):
            progress = copy.deepcopy(base_report)
            progress["tools"] = _mark_tree_scanning(progress["tools"])
            progress["in_progress"] = True
            progress["stale"] = True
            return progress
        skeleton = self.scanner.discover_skeleton(include_optional=include_optional)
        skeleton["stale"] = True
        return skeleton

    def _run_scan(
        self,
        include_optional: bool,
        seed_progress: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        started = time.monotonic()
        self._scan_started_at = started

        with self._progress_lock:
            if seed_progress is not None:
                self._scan_progress = seed_progress
            elif self._scan_progress is None or self._scan_progress_opt != include_optional:
                self._scan_progress = self._init_progress_state(include_optional)
            self._scan_progress_opt = include_optional

        done_reclaimable: Dict[str, int] = {}

        def _on_tool_done(node: AssetNode, reclaimable: int) -> None:
            node_dict = node.to_dict()
            node_dict["scanning"] = False
            for child in node_dict.get("children") or []:
                child["scanning"] = False
            done_reclaimable[node.tool_id] = reclaimable

            with self._progress_lock:
                prog = self._scan_progress
                if prog is None:
                    return
                tools = prog.get("tools") or []
                replaced = False
                for idx, existing in enumerate(tools):
                    if existing.get("tool_id") == node.tool_id:
                        tools[idx] = node_dict
                        replaced = True
                        break
                if not replaced:
                    tools.append(node_dict)
                prog["tools"] = tools
                prog["total_logical_bytes"] = sum(int(t.get("logical_bytes") or 0) for t in tools)
                prog["total_disk_bytes"] = sum(int(t.get("disk_bytes") or 0) for t in tools)
                prog["total_reclaimable_sqlite_bytes"] = sum(done_reclaimable.values())
                prog["in_progress"] = any(t.get("scanning") for t in tools)

        try:
            report = self.scanner.scan_all(
                include_optional=include_optional,
                on_tool_done=_on_tool_done,
            ).to_dict()
            report["duration_seconds"] = round(time.monotonic() - started, 2)
            report["in_progress"] = False
            self._scan_cache = {
                "expires_at": time.monotonic() + max(0, int(self.config.scan_cache_ttl_seconds)),
                "include_optional": include_optional,
                "report": report,
            }
            self._save_snapshot(include_optional, report)
            self._scan_completed_at = time.monotonic()
            return report
        finally:
            with self._progress_lock:
                self._scan_progress = None
                self._scan_progress_opt = None

    def _save_snapshot(self, include_optional: bool, report: Dict[str, Any]) -> None:
        payload = {
            "include_optional": include_optional,
            "saved_at": datetime.now(tz=timezone.utc).isoformat(),
            "report": report,
        }
        path = self.config.scan_snapshot_path
        tmp = path.with_suffix(".tmp")
        try:
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, path)
        except OSError:
            pass

    def _load_snapshot(self, include_optional: bool) -> Optional[Dict[str, Any]]:
        path = self.config.scan_snapshot_path
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if payload.get("include_optional") != include_optional:
            return None
        report = payload.get("report")
        if not isinstance(report, dict):
            return None
        report = dict(report)
        report["stale"] = True
        report["snapshot_saved_at"] = payload.get("saved_at")
        return report

    def _start_background_refresh(
        self,
        include_optional: bool,
        seed_report: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        with self._progress_lock:
            if (
                self._refresh_thread is not None
                and self._refresh_thread.is_alive()
                and self._scan_progress is not None
                and self._scan_progress_opt == include_optional
            ):
                return copy.deepcopy(self._scan_progress)

            seed = self._init_progress_state(include_optional, base_report=seed_report)
            self._scan_progress = seed
            self._scan_progress_opt = include_optional
            snapshot_copy = copy.deepcopy(seed)

        def _worker() -> None:
            with self._scan_lock:
                self._run_scan(include_optional, seed_progress=seed)

        thread = threading.Thread(target=_worker, name="agentvault-scan-refresh", daemon=True)
        self._refresh_thread = thread
        thread.start()
        return snapshot_copy

    def scan_report(
        self,
        include_optional: bool = False,
        force: bool = False,
        progressive: bool = False,
    ) -> Dict[str, Any]:
        def _fresh() -> bool:
            cache = self._scan_cache
            return bool(
                cache
                and cache["expires_at"] > time.monotonic()
                and cache["include_optional"] == include_optional
            )

        if progressive:
            if not force and _fresh():
                return self._scan_cache["report"]  # type: ignore[index]

            with self._progress_lock:
                if (
                    self._refresh_thread is not None
                    and self._refresh_thread.is_alive()
                    and self._scan_progress is not None
                    and self._scan_progress_opt == include_optional
                ):
                    return copy.deepcopy(self._scan_progress)

            base = None
            if self._scan_cache is not None and self._scan_cache["include_optional"] == include_optional:
                base = self._scan_cache["report"]
            else:
                base = self._load_snapshot(include_optional)
            return self._start_background_refresh(include_optional, seed_report=base)

        if not force and _fresh():
            return self._scan_cache["report"]  # type: ignore[index]

        request_started = time.monotonic()

        if not force:
            snapshot = self._load_snapshot(include_optional)
            if snapshot is not None:
                self._start_background_refresh(include_optional, seed_report=snapshot)
                return snapshot

        with self._scan_lock:
            if not force and _fresh():
                return self._scan_cache["report"]  # type: ignore[index]
            if self._scan_cache is not None and (
                self._scan_started_at >= request_started or self._scan_completed_at >= request_started
            ):
                return self._scan_cache["report"]
            return self._run_scan(include_optional)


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
            self.send_header("Cache-Control", "no-store, must-revalidate")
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
                    force = qs.get("refresh", ["false"])[0].lower() == "true"
                    progressive = qs.get("progressive", ["false"])[0].lower() == "true"
                    self._send_json(
                        service.scan_report(
                            include_optional=include_opt,
                            force=force,
                            progressive=progressive,
                        )
                    )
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


def _port_is_taken(host: str, port: int) -> bool:
    import socket

    probe_host = "127.0.0.1" if host in ("0.0.0.0", "", "::") else host
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.3)
        return sock.connect_ex((probe_host, port)) == 0


def run_server(
    config: Optional[AgentVaultConfig] = None,
    host: str = "127.0.0.1",
    port: int = 18765,
    open_browser: bool = False,
) -> None:
    if _port_is_taken(host, port):
        url = f"http://{host}:{port}"
        print(f"检测到 AgentVault 已在运行: {url}")
        if open_browser:
            try:
                webbrowser.open(url)
            except Exception:
                pass
        return

    try:
        server = create_server(config=config, host=host, port=port)
    except OSError as exc:
        print(f"无法监听 {host}:{port}（{exc}）。若已有实例在运行，请直接访问 http://{host}:{port}")
        return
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
