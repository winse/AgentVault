"""AgentVault 命令行接口 (CLI)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Dict, List, Optional

from .archive import ArchiveSearchEngine, ArchiveStore, ArchiveSyncEngine
from .config import AgentVaultConfig
from .diff_store import DiffStore
from .models import OptimizationTarget
from .optimizer import InPlaceOptimizer, PreflightBlockedError
from .platform_fs import format_bytes
from .scanner import AssetScanner
from .server import run_server


def _configure_stdio() -> None:
    """在 Windows 非 UTF-8 控制台或重定向场景下强制 UTF-8 输出.

    `json.dumps(..., ensure_ascii=False)` 会输出中文；当 stdout 被重定向到文件/管道时，
    Python 会按系统 locale（如英文 Windows 的 cp1252）编码，导致 UnicodeEncodeError
    并使命令以非 0 退出码失败（CI 冒烟测试即因此失败）。
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="backslashreplace")
        except (ValueError, OSError):
            # 某些包装流不支持重新配置，保持原样即可
            pass


def _build_config(args: argparse.Namespace) -> AgentVaultConfig:
    overrides: Dict[str, Path] = {}
    for pair in getattr(args, "override", None) or []:
        if "=" in pair:
            k, v = pair.split("=", 1)
            overrides[k.strip().lower()] = Path(v.strip())
    kwargs = {"tool_path_overrides": overrides}
    if getattr(args, "data_dir", None):
        kwargs["data_dir"] = Path(args.data_dir)
    return AgentVaultConfig(**kwargs)


def cmd_scan(args: argparse.Namespace) -> int:
    cfg = _build_config(args)
    scanner = AssetScanner(cfg)
    report = scanner.scan_all(tool_ids=args.tools, include_optional=args.include_optional)
    if args.json:
        print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
        return 0

    print(f"=== AgentVault 资产盘点报告 ({report.platform}) ===")
    print(
        f"总逻辑大小: {format_bytes(report.total_logical_bytes)} | "
        f"总磁盘占用: {format_bytes(report.total_disk_bytes)} | "
        f"SQLite 可回收空闲页: {format_bytes(report.total_reclaimable_sqlite_bytes)}\n"
    )
    for t in report.tools:
        status = "已检测" if t.exists else "未找到"
        comp = " [NTFS已压缩]" if t.ntfs_compressed else ""
        print(
            f"- {t.name} ({status}){comp}: 逻辑 {format_bytes(t.logical_bytes)} / "
            f"占用 {format_bytes(t.disk_bytes)} | {t.path}"
        )
        for sub in t.children:
            if not sub.exists:
                continue
            extra = ""
            if sub.sqlite_health and sub.sqlite_health.error is None:
                h = sub.sqlite_health
                extra = f" [SQLite 空闲页可回收 {format_bytes(h.reclaimable_bytes)} ({h.reclaimable_ratio*100:.1f}%)]"
            print(
                f"    ├─ {sub.name} ({sub.node_type}): 逻辑 {format_bytes(sub.logical_bytes)} / "
                f"占用 {format_bytes(sub.disk_bytes)}{extra}"
            )
    return 0


def cmd_optimize(args: argparse.Namespace) -> int:
    cfg = _build_config(args)
    opt = InPlaceOptimizer(cfg)
    target = OptimizationTarget(path=args.path, tool_id=args.tool, strategy=args.strategy)
    pre = opt.preflight([target])
    if args.preflight_only:
        print(json.dumps(pre.to_dict(), ensure_ascii=False, indent=2))
        return 0 if pre.can_execute else 2
    try:
        diff = opt.execute([target], dry_run=args.dry_run)
        print(json.dumps(diff.to_dict(), ensure_ascii=False, indent=2))
        return 0
    except PreflightBlockedError as exc:
        print(json.dumps({"error": str(exc), "preflight": exc.report.to_dict()}, ensure_ascii=False, indent=2))
        return 2


def cmd_undo(args: argparse.Namespace) -> int:
    cfg = _build_config(args)
    opt = InPlaceOptimizer(cfg)
    diff = opt.undo_operation(args.operation_id, dry_run=args.dry_run)
    print(json.dumps(diff.to_dict(), ensure_ascii=False, indent=2))
    return 0


def cmd_history(args: argparse.Namespace) -> int:
    cfg = _build_config(args)
    store = DiffStore(cfg.history_db_path)
    print(json.dumps(store.list_reports(limit=args.limit), ensure_ascii=False, indent=2))
    return 0


def cmd_archive(args: argparse.Namespace) -> int:
    cfg = _build_config(args)
    store = ArchiveStore(cfg.archive_db_path)
    if args.archive_cmd == "sync":
        engine = ArchiveSyncEngine(cfg, store=store)
        summary = engine.sync(tool_ids=args.tools, force_full=args.full)
        print(json.dumps(summary.to_dict(), ensure_ascii=False, indent=2))
        return 0
    search = ArchiveSearchEngine(store)
    if args.archive_cmd == "stats":
        print(json.dumps(store.get_stats(), ensure_ascii=False, indent=2))
        return 0
    if args.archive_cmd == "list":
        res = search.browse_sessions(
            tool_id=args.tool,
            project_query=args.project,
            sort_by=args.sort,
            limit=args.limit,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    if args.archive_cmd == "search":
        res = search.search_messages(
            query=args.query,
            tool_id=args.tool,
            role=args.role,
            use_regex=args.regex,
            limit=args.limit,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    if args.archive_cmd == "export":
        md = search.export_session_markdown(args.session_id)
        if md is None:
            print(f"未找到会话: {args.session_id}", file=sys.stderr)
            return 1
        if args.output:
            Path(args.output).write_text(md, encoding="utf-8")
            print(f"已导出到 {args.output}")
        else:
            print(md)
        return 0
    return 1


def cmd_serve(args: argparse.Namespace) -> int:
    cfg = _build_config(args)
    run_server(cfg, host=args.host, port=args.port, open_browser=args.open)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agentvault",
        description="AgentVault — AI Agent 本地存储优化与可检索归档工具",
    )
    parser.add_argument("--data-dir", help="自定义 AgentVault 数据目录（存 archive.db 与 operations.db）")
    parser.add_argument(
        "--override",
        action="append",
        help="覆盖工具数据路径，如 --override cursor=D:\\mock\\Cursor\\User",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_scan = sub.add_parser("scan", help="盘点各 AI Agent 工具的本地存储占用与 SQLite 健康度")
    p_scan.add_argument("--tools", nargs="*", help="仅扫描指定工具 ID（如 cursor codex）")
    p_scan.add_argument("--include-optional", action="store_true", help="包含预留扩展工具（Windsurf / Cline）")
    p_scan.add_argument("--json", action="store_true", help="以 JSON 格式输出盘点报告")
    p_scan.set_defaults(func=cmd_scan)

    p_opt = sub.add_parser("optimize", help="执行前置风控预检或原地空间优化")
    p_opt.add_argument("--tool", required=True, help="所属工具 ID（cursor / codex / claude_code / opencode）")
    p_opt.add_argument("--path", required=True, help="目标文件或目录路径")
    p_opt.add_argument(
        "--strategy",
        required=True,
        choices=["ntfs_compress", "ntfs_decompress", "sqlite_vacuum"],
        help="优化策略",
    )
    p_opt.add_argument("--preflight-only", action="store_true", help="仅运行前置风控预检，不执行")
    p_opt.add_argument("--dry-run", action="store_true", help="演练模式，不修改磁盘文件")
    p_opt.set_defaults(func=cmd_optimize)

    p_undo = sub.add_parser("undo", help="一键撤销历史 NTFS 压缩操作（解压还原）")
    p_undo.add_argument("operation_id", help="要撤销的操作 ID")
    p_undo.add_argument("--dry-run", action="store_true", help="演练模式")
    p_undo.set_defaults(func=cmd_undo)

    p_hist = sub.add_parser("history", help="查看优化前后对比历史记录")
    p_hist.add_argument("--limit", type=int, default=20)
    p_hist.set_defaults(func=cmd_history)

    p_arch = sub.add_parser("archive", help="高压缩归档同步、浏览与跨工具全文检索")
    arch_sub = p_arch.add_subparsers(dest="archive_cmd", required=True)

    p_as = arch_sub.add_parser("sync", help="增量同步各工具对话到统一归档库")
    p_as.add_argument("--tools", nargs="*")
    p_as.add_argument("--full", action="store_true", help="强制全量重扫")
    p_as.set_defaults(func=cmd_archive)

    p_ast = arch_sub.add_parser("stats", help="查看归档库统计信息与压缩比")
    p_ast.set_defaults(func=cmd_archive)

    p_al = arch_sub.add_parser("list", help="按工具/项目/时间/体积浏览历史会话")
    p_al.add_argument("--tool")
    p_al.add_argument("--project")
    p_al.add_argument("--sort", default="updated_at", choices=["updated_at", "created_at", "raw_bytes", "message_count"])
    p_al.add_argument("--limit", type=int, default=30)
    p_al.set_defaults(func=cmd_archive)

    p_aq = arch_sub.add_parser("search", help="跨工具全文检索与正则搜索")
    p_aq.add_argument("query", help="搜索关键词或正则表达式")
    p_aq.add_argument("--tool")
    p_aq.add_argument("--role", choices=["user", "assistant", "tool", "system"])
    p_aq.add_argument("--regex", action="store_true")
    p_aq.add_argument("--limit", type=int, default=30)
    p_aq.set_defaults(func=cmd_archive)

    p_ae = arch_sub.add_parser("export", help="将指定会话一键导出为 Markdown")
    p_ae.add_argument("session_id")
    p_ae.add_argument("-o", "--output", help="输出文件路径")
    p_ae.set_defaults(func=cmd_archive)

    p_srv = sub.add_parser("serve", help="启动本地 Web UI 仪表盘")
    p_srv.add_argument("--host", default="127.0.0.1")
    p_srv.add_argument("--port", type=int, default=18765)
    p_srv.add_argument("--open", action="store_true", help="启动后自动打开默认浏览器")
    p_srv.set_defaults(func=cmd_serve)

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    _configure_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
