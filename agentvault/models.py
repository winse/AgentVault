"""AgentVault 核心数据结构定义."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional


@dataclass
class SqliteHealth:
    """SQLite 数据库只读健康度诊断结果."""

    path: str
    page_size: int
    page_count: int
    freelist_count: int
    journal_mode: str = "unknown"
    logical_bytes: int = 0
    reclaimable_bytes: int = 0
    reclaimable_ratio: float = 0.0
    wal_bytes: int = 0
    error: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class AssetNode:
    """盘点树节点（工具 / 核心子目录 / 大文件）."""

    id: str
    tool_id: str
    name: str
    path: str
    node_type: str  # "tool" | "subdir" | "file"
    exists: bool
    logical_bytes: int = 0
    disk_bytes: int = 0
    ntfs_compressed: bool = False
    file_count: int = 0
    is_sqlite: bool = False
    sqlite_health: Optional[SqliteHealth] = None
    recommended_strategies: List[str] = field(default_factory=list)
    children: List["AssetNode"] = field(default_factory=list)
    notes: str = ""

    @property
    def compression_ratio(self) -> float:
        if self.disk_bytes <= 0:
            return 1.0
        return round(self.logical_bytes / self.disk_bytes, 3)

    @property
    def saved_by_compression_bytes(self) -> int:
        return max(0, self.logical_bytes - self.disk_bytes)

    def to_dict(self) -> Dict[str, Any]:
        data = asdict(self)
        data["compression_ratio"] = self.compression_ratio
        data["saved_by_compression_bytes"] = self.saved_by_compression_bytes
        return data


@dataclass
class ScanReport:
    """完整盘点报告."""

    scanned_at: str
    platform: str
    hostname: str
    total_logical_bytes: int
    total_disk_bytes: int
    total_reclaimable_sqlite_bytes: int
    tools: List[AssetNode] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "scanned_at": self.scanned_at,
            "platform": self.platform,
            "hostname": self.hostname,
            "total_logical_bytes": self.total_logical_bytes,
            "total_disk_bytes": self.total_disk_bytes,
            "total_reclaimable_sqlite_bytes": self.total_reclaimable_sqlite_bytes,
            "tools": [t.to_dict() for t in self.tools],
        }


@dataclass
class OptimizationTarget:
    """用户勾选的单个优化项."""

    path: str
    tool_id: str
    strategy: str  # "ntfs_compress" | "ntfs_decompress" | "sqlite_vacuum"


@dataclass
class PreflightCheckItem:
    """前置风控单条校验结果."""

    code: str
    category: str  # "process" | "disk_space" | "permission" | "target" | "platform"
    severity: str  # "blocker" | "warning" | "ok"
    passed: bool
    title: str
    detail: str
    target_path: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class SideEffectNotice:
    """副作用与可逆性说明条目."""

    strategy: str
    reversible: bool
    reversibility_label: str
    summary: str
    details: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class PreflightReport:
    """前置风控（Pre-flight Guard）汇总结果."""

    checked_at: str
    can_execute: bool
    blocker_count: int
    warning_count: int
    checks: List[PreflightCheckItem] = field(default_factory=list)
    side_effects: List[SideEffectNotice] = field(default_factory=list)
    targets: List[Dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "checked_at": self.checked_at,
            "can_execute": self.can_execute,
            "blocker_count": self.blocker_count,
            "warning_count": self.warning_count,
            "checks": [c.to_dict() for c in self.checks],
            "side_effects": [s.to_dict() for s in self.side_effects],
            "targets": self.targets,
        }


@dataclass
class DiffItem:
    """单个文件或目录优化前后的量化对比."""

    path: str
    tool_id: str
    strategy: str
    reversible: bool
    status: str  # "success" | "skipped" | "failed" | "dry_run"
    before_logical_bytes: int
    before_disk_bytes: int
    after_logical_bytes: int
    after_disk_bytes: int
    saved_disk_bytes: int
    saved_percent: float
    compression_ratio: float
    duration_seconds: float
    message: str = ""
    undone: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class DiffReport:
    """单次优化任务的完整对比报告."""

    operation_id: str
    created_at: str
    dry_run: bool
    total_before_logical_bytes: int
    total_before_disk_bytes: int
    total_after_logical_bytes: int
    total_after_disk_bytes: int
    total_saved_disk_bytes: int
    total_saved_percent: float
    total_duration_seconds: float
    items: List[DiffItem] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "operation_id": self.operation_id,
            "created_at": self.created_at,
            "dry_run": self.dry_run,
            "total_before_logical_bytes": self.total_before_logical_bytes,
            "total_before_disk_bytes": self.total_before_disk_bytes,
            "total_after_logical_bytes": self.total_after_logical_bytes,
            "total_after_disk_bytes": self.total_after_disk_bytes,
            "total_saved_disk_bytes": self.total_saved_disk_bytes,
            "total_saved_percent": self.total_saved_percent,
            "total_duration_seconds": self.total_duration_seconds,
            "items": [i.to_dict() for i in self.items],
        }


@dataclass
class MessageRecord:
    """统一归档消息结构."""

    role: str  # "user" | "assistant" | "tool" | "system"
    content: str
    timestamp: Optional[str] = None
    seq: int = 0
    metadata: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class SessionRecord:
    """统一归档会话结构."""

    tool_id: str
    session_id: str
    title: str
    project_path: str
    source_path: str
    created_at: str
    updated_at: str
    raw_bytes: int
    messages: List[MessageRecord] = field(default_factory=list)
    metadata: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "tool_id": self.tool_id,
            "session_id": self.session_id,
            "title": self.title,
            "project_path": self.project_path,
            "source_path": self.source_path,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "raw_bytes": self.raw_bytes,
            "message_count": len(self.messages),
            "metadata": self.metadata,
        }
