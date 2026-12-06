"""Phase 1: AI Agent 资产盘点引擎 (Scanner).

按 工具 -> 核心子目录 -> 大文件 / SQLite 数据库 分层扫描，输出结构化 ScanReport：
  - 逻辑大小 (logical_bytes) 与磁盘实际占用 (disk_bytes) 双口径统计
  - NTFS 压缩属性状态识别
  - SQLite 只读 PRAGMA 健康度诊断与可回收空闲页估算
"""

from __future__ import annotations

import os
import platform
import socket
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional, Set

from .adapters import BaseToolAdapter, list_adapters
from .config import AgentVaultConfig
from .models import AssetNode, ScanReport, SqliteHealth
from .platform_fs import get_dir_size_info, get_file_size_info, is_ntfs_compressed
from .sqlite_diag import diagnose_sqlite, is_sqlite_file


class AssetScanner:
    """多工具本地存储资产盘点引擎."""

    def __init__(self, config: Optional[AgentVaultConfig] = None) -> None:
        self.config = config or AgentVaultConfig()

    def scan_all(
        self,
        tool_ids: Optional[List[str]] = None,
        include_optional: bool = False,
    ) -> ScanReport:
        adapters = list_adapters(include_optional=include_optional)
        if tool_ids:
            wanted = {t.lower() for t in tool_ids}
            adapters = [a for a in adapters if a.tool_id.lower() in wanted]

        tool_nodes: List[AssetNode] = []
        total_logical = 0
        total_disk = 0
        total_reclaimable = 0

        for adapter in adapters:
            node, reclaimable = self.scan_tool(adapter)
            tool_nodes.append(node)
            total_logical += node.logical_bytes
            total_disk += node.disk_bytes
            total_reclaimable += reclaimable

        return ScanReport(
            scanned_at=datetime.now(tz=timezone.utc).isoformat(),
            platform=f"{platform.system()} {platform.release()}",
            hostname=socket.gethostname(),
            total_logical_bytes=total_logical,
            total_disk_bytes=total_disk,
            total_reclaimable_sqlite_bytes=total_reclaimable,
            tools=tool_nodes,
        )

    def scan_tool(self, adapter: BaseToolAdapter) -> tuple[AssetNode, int]:
        root = adapter.resolve_root_path(self.config)
        reclaimable_sum = 0

        if not root.exists():
            return (
                AssetNode(
                    id=f"tool:{adapter.tool_id}",
                    tool_id=adapter.tool_id,
                    name=adapter.display_name,
                    path=str(root),
                    node_type="tool",
                    exists=False,
                    notes="未检测到默认数据目录",
                ),
                0,
            )

        logical, disk, fcount, compressed = get_dir_size_info(root)
        children: List[AssetNode] = []
        seen_paths: Set[Path] = set()

        # 1) 核心子目录
        for spec in adapter.core_subdirs():
            sub_path = root / spec.rel_path
            seen_paths.add(sub_path.resolve())
            if not sub_path.exists():
                children.append(
                    AssetNode(
                        id=f"subdir:{adapter.tool_id}:{spec.name}",
                        tool_id=adapter.tool_id,
                        name=spec.name,
                        path=str(sub_path),
                        node_type="subdir",
                        exists=False,
                        recommended_strategies=list(spec.recommended_strategies),
                        notes=spec.description,
                    )
                )
                continue

            s_logical, s_disk, s_count, s_comp = get_dir_size_info(sub_path)
            large_files, sub_reclaim = self._collect_notable_files(adapter.tool_id, sub_path)
            reclaimable_sum += sub_reclaim
            children.append(
                AssetNode(
                    id=f"subdir:{adapter.tool_id}:{spec.name}",
                    tool_id=adapter.tool_id,
                    name=spec.name,
                    path=str(sub_path),
                    node_type="subdir",
                    exists=True,
                    logical_bytes=s_logical,
                    disk_bytes=s_disk,
                    ntfs_compressed=s_comp,
                    file_count=s_count,
                    recommended_strategies=list(spec.recommended_strategies),
                    children=large_files,
                    notes=spec.description,
                )
            )

        # 2) 工具根目录下的重要 SQLite 或大文件（如 thread_history_1.sqlite）
        for entry in sorted(root.iterdir(), key=lambda p: p.name.lower()):
            if entry.resolve() in seen_paths:
                continue
            if entry.is_file():
                fnode, f_reclaim = self._build_file_node_if_notable(adapter.tool_id, entry)
                if fnode is not None:
                    children.append(fnode)
                    reclaimable_sum += f_reclaim

        children.sort(key=lambda c: c.disk_bytes, reverse=True)
        tool_node = AssetNode(
            id=f"tool:{adapter.tool_id}",
            tool_id=adapter.tool_id,
            name=adapter.display_name,
            path=str(root),
            node_type="tool",
            exists=True,
            logical_bytes=logical,
            disk_bytes=disk,
            ntfs_compressed=compressed or is_ntfs_compressed(root),
            file_count=fcount,
            recommended_strategies=["ntfs_compress"],
            children=children,
        )
        return tool_node, reclaimable_sum

    def _collect_notable_files(self, tool_id: str, subdir: Path) -> tuple[List[AssetNode], int]:
        candidates: List[tuple[int, Path]] = []
        reclaimable_sum = 0
        threshold = self.config.large_file_threshold_bytes

        for dirpath, _dirnames, filenames in os.walk(subdir):
            for fname in filenames:
                fpath = Path(dirpath) / fname
                try:
                    size = fpath.stat().st_size
                except OSError:
                    continue
                if size >= threshold or is_sqlite_file(fpath):
                    candidates.append((size, fpath))

        candidates.sort(key=lambda pair: pair[0], reverse=True)
        nodes: List[AssetNode] = []
        for _size, fpath in candidates[: self.config.max_large_files_per_subdir]:
            node, reclaim = self._build_file_node(tool_id, fpath)
            nodes.append(node)
            reclaimable_sum += reclaim
        return nodes, reclaimable_sum

    def _build_file_node_if_notable(self, tool_id: str, fpath: Path) -> tuple[Optional[AssetNode], int]:
        try:
            size = fpath.stat().st_size
        except OSError:
            return None, 0
        if size >= self.config.large_file_threshold_bytes or is_sqlite_file(fpath):
            return self._build_file_node(tool_id, fpath)
        return None, 0

    def _build_file_node(self, tool_id: str, fpath: Path) -> tuple[AssetNode, int]:
        info = get_file_size_info(fpath)
        sqlite_flag = is_sqlite_file(fpath)
        health: Optional[SqliteHealth] = None
        reclaim = 0
        strategies = ["ntfs_compress"]

        if sqlite_flag:
            health = diagnose_sqlite(fpath)
            if health.error is None and health.reclaimable_bytes > 0:
                reclaim = health.reclaimable_bytes
                strategies = ["sqlite_vacuum", "ntfs_compress"]

        node = AssetNode(
            id=f"file:{tool_id}:{fpath.name}",
            tool_id=tool_id,
            name=fpath.name,
            path=str(fpath),
            node_type="file",
            exists=True,
            logical_bytes=info.logical_bytes,
            disk_bytes=info.disk_bytes,
            ntfs_compressed=info.ntfs_compressed,
            file_count=1,
            is_sqlite=sqlite_flag,
            sqlite_health=health,
            recommended_strategies=strategies,
        )
        return node, reclaim
