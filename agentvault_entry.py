"""AgentVault Portable 单文件可执行程序入口.

- 双击直接运行（无命令行参数）时：自动启动本地 Web 控制台并打开浏览器，数据保存在同级 data/ 目录。
- 带命令行参数运行时（如 AgentVault.exe scan）：透传至标准 CLI。
"""

from __future__ import annotations

import sys

from agentvault.cli import main


def entrypoint() -> int:
    if len(sys.argv) <= 1:
        return main(["serve", "--open"])
    return main(sys.argv[1:])


if __name__ == "__main__":
    sys.exit(entrypoint())
