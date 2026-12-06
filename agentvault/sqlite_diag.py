"""SQLite 只读健康度诊断模块.

严格以只读方式打开目标 SQLite / .vscdb 数据库，执行只读 PRAGMA：
  - page_size
  - page_count
  - freelist_count
  - journal_mode
统计总大小、可回收空闲页体积与空闲率，不产生任何写入或锁冲突。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from urllib.parse import quote

from .models import SqliteHealth

SQLITE_EXTENSIONS = {".sqlite", ".sqlite3", ".db", ".vscdb"}
SQLITE_MAGIC = b"SQLite format 3\x00"


def is_sqlite_file(path: Path) -> bool:
    """判断路径是否为 SQLite 数据库文件（扩展名 + 文件头双重确认）."""
    if not path.is_file():
        return False
    if path.suffix.lower() not in SQLITE_EXTENSIONS:
        return False
    try:
        with path.open("rb") as f:
            header = f.read(16)
        return header == SQLITE_MAGIC
    except OSError:
        return False


def _open_readonly_connection(path: Path, immutable: bool = False) -> sqlite3.Connection:
    resolved = path.resolve()
    uri_path = quote(resolved.as_posix(), safe="/:")
    query = "mode=ro&immutable=1" if immutable else "mode=ro"
    uri = f"file:{uri_path}?{query}"
    con = sqlite3.connect(uri, uri=True, timeout=2.0)
    con.execute("PRAGMA query_only = ON;")
    return con


def diagnose_sqlite(path: Path) -> SqliteHealth:
    """对 SQLite 文件执行只读 PRAGMA 健康度诊断."""
    logical_bytes = path.stat().st_size if path.exists() else 0
    wal_path = Path(f"{path}-wal")
    wal_bytes = wal_path.stat().st_size if wal_path.exists() else 0

    if not path.exists() or not path.is_file():
        return SqliteHealth(
            path=str(path),
            page_size=0,
            page_count=0,
            freelist_count=0,
            logical_bytes=0,
            error="文件不存在",
        )

    last_err: str | None = None
    # 先尝试标准只读（可看到 WAL 状态），若数据库被占用锁定则回退到 immutable=1 只读快照
    for immutable in (False, True):
        con = None
        try:
            con = _open_readonly_connection(path, immutable=immutable)
            cur = con.cursor()
            page_size = int(cur.execute("PRAGMA page_size;").fetchone()[0])
            page_count = int(cur.execute("PRAGMA page_count;").fetchone()[0])
            freelist_count = int(cur.execute("PRAGMA freelist_count;").fetchone()[0])
            jm_row = cur.execute("PRAGMA journal_mode;").fetchone()
            journal_mode = str(jm_row[0]) if jm_row else "unknown"

            total_from_pages = page_size * page_count
            reclaimable_bytes = page_size * freelist_count
            denom = max(total_from_pages, logical_bytes, 1)
            reclaimable_ratio = round(reclaimable_bytes / denom, 4)

            return SqliteHealth(
                path=str(path),
                page_size=page_size,
                page_count=page_count,
                freelist_count=freelist_count,
                journal_mode=journal_mode,
                logical_bytes=logical_bytes,
                reclaimable_bytes=reclaimable_bytes,
                reclaimable_ratio=reclaimable_ratio,
                wal_bytes=wal_bytes,
                error=None,
            )
        except sqlite3.Error as exc:
            last_err = str(exc)
        finally:
            if con is not None:
                try:
                    con.close()
                except sqlite3.Error:
                    pass

    return SqliteHealth(
        path=str(path),
        page_size=0,
        page_count=0,
        freelist_count=0,
        logical_bytes=logical_bytes,
        wal_bytes=wal_bytes,
        error=f"只读诊断失败: {last_err}",
    )
