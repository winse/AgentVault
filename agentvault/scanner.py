"""Phase 1: AI Agent 资产盘点引擎 (Scanner).

按 工具 -> 核心子目录 -> 大文件 / SQLite 数据库 分层扫描，输出结构化 ScanReport：
  - 逻辑大小 (logical_bytes) 与磁盘实际占用 (disk_bytes) 双口径统计
  - NTFS 压缩属性状态识别
  - SQLite 只读 PRAGMA 健康度诊断与可回收空闲页估算

性能约定：整棵工具目录只遍历一次，工具总量、各核心子目录统计与大文件候选
在同一次 os.scandir 中累积完成（早期实现会重复遍历 3 次，十万级文件时可达数分钟）。
"""

from __future__ import annotations

import os
import platform
import socket
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from .adapters import BaseToolAdapter, list_adapters
from .config import AgentVaultConfig
from .models import AssetNode, ScanReport, SqliteHealth
from .platform_fs import get_file_size_info, is_ntfs_compressed, iter_tree_entries
from .sqlite_diag import SQLITE_EXTENSIONS, diagnose_sqlite, is_sqlite_file


@dataclass
class _DirAgg:
    """遍历途中累积的目录统计与候选大文件."""

    logical_bytes: int = 0
    disk_bytes: int = 0
    file_count: int = 0
    compressed: bool = False
    candidates: List[Tuple[int, str]] = field(default_factory=list)


_SQLITE_SUFFIXES = tuple(SQLITE_EXTENSIONS)
_UNSET = object()
_ROOT_LEVEL = object()


def _looks_like_sqlite(name: str, size: int) -> bool:
    """廉价初筛：只对 SQLite 常见扩展名做文件头校验，避免逐文件 open().

    使用 str.endswith 而非 pathlib.suffix：后者需要重新解析整条路径，
    在十万级文件规模下会额外消耗十秒以上。
    """
    return size > 0 and name.lower().endswith(_SQLITE_SUFFIXES)


class AssetScanner:
    """多工具本地存储资产盘点引擎."""

    def __init__(self, config: Optional[AgentVaultConfig] = None) -> None:
        self.config = config or AgentVaultConfig()

    def discover_skeleton(
        self,
        tool_ids: Optional[List[str]] = None,
        include_optional: bool = False,
    ) -> Dict[str, Any]:
        """毫秒级目录骨架探测：不递归遍历文件，仅检测各工具与核心大目录是否存在."""
        adapters = list_adapters(include_optional=include_optional)
        if tool_ids:
            wanted = {t.lower() for t in tool_ids}
            adapters = [a for a in adapters if a.tool_id.lower() in wanted]

        tool_dicts: List[Dict[str, Any]] = []
        for adapter in adapters:
            root = adapter.resolve_root_path(self.config)
            root_exists = root.exists()
            children: List[Dict[str, Any]] = []
            if root_exists:
                for spec in adapter.core_subdirs():
                    sub_path = root / spec.rel_path
                    sub_exists = sub_path.exists()
                    sub_node = AssetNode(
                        id=f"subdir:{adapter.tool_id}:{spec.name}",
                        tool_id=adapter.tool_id,
                        name=spec.name,
                        path=str(sub_path),
                        node_type="subdir",
                        exists=sub_exists,
                        recommended_strategies=list(spec.recommended_strategies),
                        notes=spec.description,
                    ).to_dict()
                    sub_node["scanning"] = sub_exists
                    children.append(sub_node)

            tool_node = AssetNode(
                id=f"tool:{adapter.tool_id}",
                tool_id=adapter.tool_id,
                name=adapter.display_name,
                path=str(root),
                node_type="tool",
                exists=root_exists,
                recommended_strategies=["ntfs_compress"] if root_exists else [],
                notes="" if root_exists else "未检测到默认数据目录",
            ).to_dict()
            tool_node["children"] = children
            tool_node["scanning"] = root_exists
            tool_dicts.append(tool_node)

        return {
            "scanned_at": datetime.now(tz=timezone.utc).isoformat(),
            "platform": f"{platform.system()} {platform.release()}",
            "hostname": socket.gethostname(),
            "total_logical_bytes": 0,
            "total_disk_bytes": 0,
            "total_reclaimable_sqlite_bytes": 0,
            "tools": tool_dicts,
            "in_progress": any(t.get("scanning") for t in tool_dicts),
            "skeleton": True,
        }

    def scan_all(
        self,
        tool_ids: Optional[List[str]] = None,
        include_optional: bool = False,
        on_tool_done: Optional[Callable[[AssetNode, int], None]] = None,
    ) -> ScanReport:
        adapters = list_adapters(include_optional=include_optional)
        if tool_ids:
            wanted = {t.lower() for t in tool_ids}
            adapters = [a for a in adapters if a.tool_id.lower() in wanted]

        tool_nodes: List[AssetNode] = []
        total_logical = 0
        total_disk = 0
        total_reclaimable = 0

        # 注意：这里必须串行。实测四工具并行(ThreadPoolExecutor)反而更慢
        # （GIL 争用 + 元数据枚举的磁盘抖动，46s vs 串行 24s），勿再尝试并行化。
        for adapter in adapters:
            node, reclaimable = self.scan_tool(adapter)
            tool_nodes.append(node)
            total_logical += node.logical_bytes
            total_disk += node.disk_bytes
            total_reclaimable += reclaimable
            if on_tool_done is not None:
                on_tool_done(node, reclaimable)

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

        specs = adapter.core_subdirs()
        threshold = self.config.large_file_threshold_bytes
        root_key = os.path.normcase(str(root))

        buckets: Dict[str, _DirAgg] = {}
        prefixes: List[Tuple[str, str]] = []
        for spec in specs:
            key = os.path.normcase(str(root / spec.rel_path))
            buckets[key] = _DirAgg()
            prefixes.append((key + os.sep, key))
        prefixes.sort(key=lambda pair: len(pair[0]), reverse=True)

        totals = _DirAgg()
        root_candidates: List[Tuple[int, str]] = []
        bucket_of_dir: Dict[str, object] = {}

        for entry in iter_tree_entries(root):
            totals.logical_bytes += entry.size
            totals.disk_bytes += entry.disk_bytes
            totals.file_count += 1
            if entry.compressed:
                totals.compressed = True

            target = bucket_of_dir.get(entry.dir, _UNSET)
            if target is _UNSET:
                ndir = os.path.normcase(entry.dir)
                target = None
                for prefix, key in prefixes:
                    if ndir == key or ndir.startswith(prefix):
                        target = buckets[key]
                        break
                else:
                    if ndir == root_key:
                        target = _ROOT_LEVEL
                bucket_of_dir[entry.dir] = target
            if target is None:
                continue

            if entry.size >= threshold:
                notable = True
            elif _looks_like_sqlite(entry.name, entry.size):
                notable = is_sqlite_file(Path(entry.path))
            else:
                notable = False

            if target is _ROOT_LEVEL:
                if notable:
                    root_candidates.append((entry.size, entry.path))
                continue

            target.logical_bytes += entry.size
            target.disk_bytes += entry.disk_bytes
            target.file_count += 1
            if entry.compressed:
                target.compressed = True
            if notable:
                target.candidates.append((entry.size, entry.path))

        children: List[AssetNode] = []
        for spec in specs:
            sub_path = root / spec.rel_path
            agg = buckets[os.path.normcase(str(sub_path))]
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

            large_files, sub_reclaim = self._build_candidate_nodes(
                adapter.tool_id, agg.candidates, self.config.max_large_files_per_subdir
            )
            reclaimable_sum += sub_reclaim
            children.append(
                AssetNode(
                    id=f"subdir:{adapter.tool_id}:{spec.name}",
                    tool_id=adapter.tool_id,
                    name=spec.name,
                    path=str(sub_path),
                    node_type="subdir",
                    exists=True,
                    logical_bytes=agg.logical_bytes,
                    disk_bytes=agg.disk_bytes,
                    ntfs_compressed=agg.compressed,
                    file_count=agg.file_count,
                    recommended_strategies=list(spec.recommended_strategies),
                    children=large_files,
                    notes=spec.description,
                )
            )

        root_nodes, root_reclaim = self._build_candidate_nodes(adapter.tool_id, root_candidates, None)
        children.extend(root_nodes)
        reclaimable_sum += root_reclaim

        children.sort(key=lambda c: c.disk_bytes, reverse=True)
        tool_node = AssetNode(
            id=f"tool:{adapter.tool_id}",
            tool_id=adapter.tool_id,
            name=adapter.display_name,
            path=str(root),
            node_type="tool",
            exists=True,
            logical_bytes=totals.logical_bytes,
            disk_bytes=totals.disk_bytes,
            ntfs_compressed=totals.compressed or is_ntfs_compressed(root),
            file_count=totals.file_count,
            recommended_strategies=["ntfs_compress"],
            children=children,
        )
        return tool_node, reclaimable_sum

    def _build_candidate_nodes(
        self,
        tool_id: str,
        candidates: List[Tuple[int, str]],
        limit: Optional[int],
    ) -> tuple[List[AssetNode], int]:
        candidates.sort(key=lambda pair: pair[0], reverse=True)
        picked = candidates if limit is None else candidates[:limit]
        nodes: List[AssetNode] = []
        reclaimable_sum = 0
        for _size, path in picked:
            node, reclaim = self._build_file_node(tool_id, Path(path))
            nodes.append(node)
            reclaimable_sum += reclaim
        return nodes, reclaimable_sum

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
