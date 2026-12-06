"""预留扩展工具适配器（Windsurf / Cline），遵循统一 BaseToolAdapter 接口."""

from __future__ import annotations

import os
from pathlib import Path
from typing import List

from .base import BaseToolAdapter, SubdirSpec


class WindsurfAdapter(BaseToolAdapter):
    tool_id = "windsurf"
    display_name = "Windsurf (预留扩展)"
    process_names = ["Windsurf.exe", "windsurf"]
    enabled_by_default = False

    def default_root_path(self) -> Path:
        if os.name == "nt":
            return self.appdata_roaming() / "Windsurf" / "User"
        return self.appdata_roaming() / "Windsurf" / "User"

    def core_subdirs(self) -> List[SubdirSpec]:
        return [
            SubdirSpec(
                name="globalStorage",
                rel_path="globalStorage",
                description="Windsurf 全局状态数据库",
                recommended_strategies=["sqlite_vacuum", "ntfs_compress"],
            ),
            SubdirSpec(
                name="workspaceStorage",
                rel_path="workspaceStorage",
                description="工作区上下文缓存",
                recommended_strategies=["ntfs_compress"],
            ),
        ]


class ClineAdapter(BaseToolAdapter):
    tool_id = "cline"
    display_name = "Cline (预留扩展)"
    process_names = ["Code.exe", "code"]
    enabled_by_default = False

    def default_root_path(self) -> Path:
        return (
            self.appdata_roaming()
            / "Code"
            / "User"
            / "globalStorage"
            / "saoudrizwan.claude-dev"
        )

    def core_subdirs(self) -> List[SubdirSpec]:
        return [
            SubdirSpec(
                name="tasks",
                rel_path="tasks",
                description="Cline 任务历史与对话 JSON",
                recommended_strategies=["ntfs_compress"],
            ),
        ]
