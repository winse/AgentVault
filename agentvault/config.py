"""AgentVault 运行配置与默认路径管理."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Optional


def default_data_dir() -> Path:
    """返回 AgentVault 自身数据目录（存归档库、操作历史、对比报告）."""
    env_dir = os.environ.get("AGENTVAULT_DATA_DIR")
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "AgentVault"
    return Path.home() / ".agentvault"


@dataclass
class AgentVaultConfig:
    """全局运行配置."""

    data_dir: Path = field(default_factory=default_data_dir)
    # 允许通过覆盖路径进行自定义扫描或沙盒测试
    tool_path_overrides: Dict[str, Path] = field(default_factory=dict)
    # 扫描大文件阈值（默认 10 MB）
    large_file_threshold_bytes: int = 10 * 1024 * 1024
    # 每个子目录最多展示的大文件数量
    max_large_files_per_subdir: int = 20
    # SQLite VACUUM 所需的磁盘剩余空间倍数
    vacuum_free_space_multiplier: float = 1.2
    # Web 服务默认监听地址与端口
    host: str = "127.0.0.1"
    port: int = 18765

    def __post_init__(self) -> None:
        self.data_dir = Path(self.data_dir).expanduser().resolve()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        normalized: Dict[str, Path] = {}
        for k, v in self.tool_path_overrides.items():
            normalized[k.lower()] = Path(v).expanduser().resolve()
        self.tool_path_overrides = normalized

    @property
    def archive_db_path(self) -> Path:
        return self.data_dir / "archive.db"

    @property
    def history_db_path(self) -> Path:
        return self.data_dir / "operations.db"

    def get_override(self, tool_id: str) -> Optional[Path]:
        return self.tool_path_overrides.get(tool_id.lower())
