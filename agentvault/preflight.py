"""Phase 2: 前置风控面板 (Pre-flight Guard).

执行原地优化前强制进行自动化校验，未通过硬性条件 (blocker) 时禁止执行：
  1. 进程占用检测：扫描 Cursor.exe / codex / claude / opencode 等进程
  2. 磁盘空间检测：VACUUM 需满足同盘符可用空间 > 目标数据库体积 * 1.2
  3. 权限检测：校验当前进程对目标文件/目录的修改与写入权限
  4. 副作用与可逆性明示：生成结构化风险提示清单
"""

from __future__ import annotations

import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Set

from .adapters import get_adapter
from .config import AgentVaultConfig
from .models import (
    OptimizationTarget,
    PreflightCheckItem,
    PreflightReport,
    SideEffectNotice,
)
from .platform_fs import (
    check_write_permission,
    format_bytes,
    get_free_disk_bytes,
    is_windows,
)
from .sqlite_diag import is_sqlite_file

try:
    import psutil  # type: ignore
except ImportError:
    psutil = None


def list_running_process_names() -> Set[str]:
    """返回当前系统运行中的进程名集合（小写）."""
    names: Set[str] = set()
    if psutil is not None:
        for proc in psutil.process_iter(["name"]):
            try:
                pname = proc.info.get("name")
                if pname:
                    names.add(str(pname).lower())
            except Exception:
                continue
        return names

    try:
        if os.name == "nt":
            out = subprocess.check_output(
                ["tasklist", "/FO", "CSV", "/NH"],
                text=True,
                stderr=subprocess.DEVNULL,
                timeout=5,
            )
            for line in out.splitlines():
                line = line.strip()
                if line.startswith('"'):
                    first = line.split('"', 2)[1]
                    if first:
                        names.add(first.lower())
        else:
            out = subprocess.check_output(
                ["ps", "-eo", "comm="],
                text=True,
                stderr=subprocess.DEVNULL,
                timeout=5,
            )
            for line in out.splitlines():
                val = line.strip()
                if val:
                    names.add(Path(val).name.lower())
    except Exception:
        pass
    return names


class PreflightGuard:
    """执行前风险与前置条件校验器."""

    def __init__(
        self,
        config: Optional[AgentVaultConfig] = None,
        process_provider: Optional[Callable[[], Set[str]]] = None,
        free_space_provider: Optional[Callable[[Path], int]] = None,
    ) -> None:
        self.config = config or AgentVaultConfig()
        self._process_provider = process_provider or list_running_process_names
        self._free_space_provider = free_space_provider or get_free_disk_bytes

    def check(self, targets: Iterable[OptimizationTarget]) -> PreflightReport:
        target_list = list(targets)
        checks: List[PreflightCheckItem] = []

        if not target_list:
            checks.append(
                PreflightCheckItem(
                    code="NO_TARGETS",
                    category="target",
                    severity="blocker",
                    passed=False,
                    title="未勾选任何优化目标",
                    detail="请至少勾选一个工具目录或数据库文件后再执行预检。",
                )
            )
            return self._finalize(checks, [], target_list)

        running_procs = self._process_provider()
        checked_tools: Set[str] = set()
        used_strategies: Set[str] = set()

        for item in target_list:
            tpath = Path(item.path)
            used_strategies.add(item.strategy)

            if not tpath.exists():
                checks.append(
                    PreflightCheckItem(
                        code="TARGET_MISSING",
                        category="target",
                        severity="blocker",
                        passed=False,
                        title=f"目标路径不存在: {tpath.name}",
                        detail=f"路径 {tpath} 不存在或已被移动。",
                        target_path=str(tpath),
                    )
                )
                continue

            if item.strategy == "sqlite_vacuum" and not is_sqlite_file(tpath):
                checks.append(
                    PreflightCheckItem(
                        code="NOT_SQLITE",
                        category="target",
                        severity="blocker",
                        passed=False,
                        title=f"非有效 SQLite 文件: {tpath.name}",
                        detail="SQLite VACUUM 仅适用于有效的 .sqlite / .db / .vscdb 数据库文件。",
                        target_path=str(tpath),
                    )
                )
                continue

            if item.tool_id not in checked_tools:
                checked_tools.add(item.tool_id)
                adapter = get_adapter(item.tool_id)
                expected_procs = adapter.process_names if adapter else []
                matched = [p for p in expected_procs if p.lower() in running_procs]
                if matched:
                    checks.append(
                        PreflightCheckItem(
                            code="PROCESS_RUNNING",
                            category="process",
                            severity="blocker",
                            passed=False,
                            title=f"检测到 {adapter.display_name if adapter else item.tool_id} 正在运行",
                            detail=(
                                f"活动进程: {', '.join(matched)}。"
                                "为避免文件句柄锁定或 SQLite 数据库损坏，请先完全退出对应工具后再执行优化。"
                            ),
                            target_path=str(tpath),
                        )
                    )
                else:
                    checks.append(
                        PreflightCheckItem(
                            code="PROCESS_CLEAR",
                            category="process",
                            severity="ok",
                            passed=True,
                            title=f"{adapter.display_name if adapter else item.tool_id} 进程未占用",
                            detail="未检测到相关客户端活动进程，可安全操作。",
                            target_path=str(tpath),
                        )
                    )

            perm_ok, perm_msg = check_write_permission(tpath)
            checks.append(
                PreflightCheckItem(
                    code="PERMISSION_OK" if perm_ok else "PERMISSION_DENIED",
                    category="permission",
                    severity="ok" if perm_ok else "blocker",
                    passed=perm_ok,
                    title=f"权限校验: {tpath.name}",
                    detail=perm_msg,
                    target_path=str(tpath),
                )
            )

            if item.strategy == "sqlite_vacuum":
                db_size = tpath.stat().st_size
                required = int(db_size * self.config.vacuum_free_space_multiplier)
                free_bytes = self._free_space_provider(tpath)
                if free_bytes < required:
                    checks.append(
                        PreflightCheckItem(
                            code="DISK_SPACE_INSUFFICIENT",
                            category="disk_space",
                            severity="blocker",
                            passed=False,
                            title=f"同盘符剩余空间不足 ({tpath.name})",
                            detail=(
                                f"VACUUM 需预留数据库体积的 {self.config.vacuum_free_space_multiplier}x 空间"
                                f"（需 {format_bytes(required)}，当前剩余 {format_bytes(free_bytes)}）。"
                            ),
                            target_path=str(tpath),
                        )
                    )
                else:
                    checks.append(
                        PreflightCheckItem(
                            code="DISK_SPACE_OK",
                            category="disk_space",
                            severity="ok",
                            passed=True,
                            title=f"磁盘剩余空间充足 ({tpath.name})",
                            detail=(
                                f"当前剩余 {format_bytes(free_bytes)}，"
                                f"满足 VACUUM 所需的 {format_bytes(required)} (1.2x)。"
                            ),
                            target_path=str(tpath),
                        )
                    )

            if item.strategy in ("ntfs_compress", "ntfs_decompress") and not is_windows():
                checks.append(
                    PreflightCheckItem(
                        code="NON_WINDOWS_NTFS",
                        category="platform",
                        severity="warning",
                        passed=True,
                        title="当前为非 Windows 环境",
                        detail="NTFS 透明压缩 (compact.exe) 仅在 Windows NTFS 分区生效；非 Windows 环境仅支持 Dry-Run 演练。",
                        target_path=str(tpath),
                    )
                )

        side_effects = self._build_side_effects(used_strategies)
        return self._finalize(checks, side_effects, target_list)

    @staticmethod
    def _build_side_effects(strategies: Set[str]) -> List[SideEffectNotice]:
        notices: List[SideEffectNotice] = []
        if "ntfs_compress" in strategies:
            notices.append(
                SideEffectNotice(
                    strategy="ntfs_compress",
                    reversible=True,
                    reversibility_label="100% 可逆（支持一键 compact /u 解压还原）",
                    summary="原地启用 Windows NTFS 透明压缩，不修改路径、不删除任何数据。",
                    details=[
                        "SQLite 4KB 随机写与 NTFS 64KB 压缩块在高频写入时可能带来极轻微写入放大，读取性能基本无感知。",
                        "对目录开启 NTFS 压缩后，后续该目录中新写入的文件也会自动继承压缩属性。",
                        "任何时候均可在 AgentVault 操作历史中点击“撤销（解压）”一键还原。",
                    ],
                )
            )
        if "ntfs_decompress" in strategies:
            notices.append(
                SideEffectNotice(
                    strategy="ntfs_decompress",
                    reversible=True,
                    reversibility_label="100% 可逆（可随时重新启用压缩）",
                    summary="移除目标文件/目录的 NTFS 压缩属性，恢复未压缩物理占用。",
                    details=[
                        "解压后磁盘实际占用将恢复至接近逻辑大小，请确认目标分区具备充足剩余空间。",
                    ],
                )
            )
        if "sqlite_vacuum" in strategies:
            notices.append(
                SideEffectNotice(
                    strategy="sqlite_vacuum",
                    reversible=False,
                    reversibility_label="不可逆（数据 100% 无损，仅回收空闲页）",
                    summary="执行 SQLite 原地 VACUUM 重组数据库文件，回收已删除记录留下的 freelist 空闲页。",
                    details=[
                        "不会删除任何表或对话记录，仅消除内部页碎片并收缩文件体积。",
                        "执行期间 SQLite 会在同目录生成临时副本，因此必须保证同盘符可用空间 > 1.2x 数据库体积。",
                        "耗时与数据库体积成正比（几十 GB 数据库可能需要数分钟），期间请勿启动对应 AI 工具。",
                    ],
                )
            )
        return notices

    @staticmethod
    def _finalize(
        checks: List[PreflightCheckItem],
        side_effects: List[SideEffectNotice],
        targets: List[OptimizationTarget],
    ) -> PreflightReport:
        blocker_count = sum(1 for c in checks if c.severity == "blocker" and not c.passed)
        warning_count = sum(1 for c in checks if c.severity == "warning")
        return PreflightReport(
            checked_at=datetime.now(tz=timezone.utc).isoformat(),
            can_execute=(blocker_count == 0),
            blocker_count=blocker_count,
            warning_count=warning_count,
            checks=checks,
            side_effects=side_effects,
            targets=[
                {"path": t.path, "tool_id": t.tool_id, "strategy": t.strategy}
                for t in targets
            ],
        )
