"""持久化登记：每条稿号只登记一次，进程重启后原有登记继续可查。

两张表：
- ``registrations``：待校登记（稿号唯一约束），同时记录登记瞬间原件的
  标识（inode）与内容指纹（size/sha256），供归档前核验“同名文件是否还是原件”；
- ``archives``：已确认归档记录，``manuscript`` 主键。插入此行即代表归档完成
  （原件已在同一数据卷的归档目录），待校清单通过 NOT EXISTS 自动剔除该稿号。
"""
from __future__ import annotations

import sqlite3
import threading
from typing import Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS registrations (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    manuscript  TEXT NOT NULL UNIQUE,
    source      TEXT NOT NULL,            -- scan | inotify | recovery_scan | startup_scan
    reg_index   INTEGER NOT NULL,         -- 扫描时的枚举序号（0 表示事件触发，无序号）
    file_path   TEXT NOT NULL,
    inode       INTEGER,
    size        INTEGER,                  -- 登记瞬间原件字节数
    sha256      TEXT,                     -- 登记瞬间原件内容指纹
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    detail      TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS recovery_runs (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    ran_at         TEXT NOT NULL DEFAULT (datetime('now')),
    new_dir        TEXT NOT NULL,
    entries_seen   INTEGER NOT NULL,      -- 实际枚举到的目录项数
    pdf_entries    INTEGER NOT NULL,
    first_seen     INTEGER NOT NULL,      -- 靠补收首次登记的件数
    already_known  INTEGER NOT NULL,
    note           TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS archives (
    manuscript     TEXT PRIMARY KEY,      -- 按原稿号归档，一稿至多一条确认记录
    archived_at    TEXT NOT NULL DEFAULT (datetime('now')),
    archive_dir    TEXT NOT NULL,         -- 归档目录（与出图目录同一数据卷）
    archive_path   TEXT NOT NULL,         -- 归档后原件绝对路径
    file_name      TEXT NOT NULL,         -- 固定 <稿号>.pdf
    size           INTEGER NOT NULL,      -- 归档原件字节数（与登记原件一致）
    sha256         TEXT NOT NULL,         -- 归档原件 sha256
    reg_inode      INTEGER,               -- 登记时记录的 inode
    archive_inode  INTEGER,               -- 归档文件 inode（同卷 rename 后与登记 inode 相同）
    note           TEXT NOT NULL DEFAULT ''
);
"""

# 旧版库可能缺少后加的列，启动时幂等补列
_MIGRATIONS = [
    "ALTER TABLE registrations ADD COLUMN size INTEGER",
    "ALTER TABLE registrations ADD COLUMN sha256 TEXT",
]

_REG_COLS = (
    "manuscript, source, reg_index, file_path, inode, size, sha256, "
    "created_at, detail"
)


class Registry:
    def __init__(self, db_path: str):
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(SCHEMA)
        for stmt in _MIGRATIONS:
            try:
                self._conn.execute(stmt)
            except sqlite3.OperationalError:
                # 列已存在
                pass
        self._conn.commit()

    def register(
        self,
        manuscript: str,
        source: str,
        file_path: str,
        inode: Optional[int],
        reg_index: int = 0,
        detail: str = "",
        size: Optional[int] = None,
        sha256: Optional[str] = None,
    ) -> bool:
        """登记一个稿号；已存在则跳过并返回 False（保证每稿只登记一次）。

        已存在的登记**绝不**被覆盖：即使同名文件后来被替换，登记时记录的
        inode/指纹仍是归档核验的基准。
        """
        with self._lock:
            try:
                self._conn.execute(
                    "INSERT INTO registrations"
                    " (manuscript, source, reg_index, file_path, inode, size, sha256, detail)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (manuscript, source, reg_index, file_path, inode, size, sha256, detail),
                )
                self._conn.commit()
                return True
            except sqlite3.IntegrityError:
                return False

    def is_known(self, manuscript: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM registrations WHERE manuscript = ?", (manuscript,)
            ).fetchone()
            return row is not None

    def is_archived(self, manuscript: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM archives WHERE manuscript = ?", (manuscript,)
            ).fetchone()
            return row is not None

    def list_pending(self) -> list[dict]:
        """待校清单：按登记顺序列出*尚未归档*的稿号。

        归档成功（archives 有确认行）后该稿号立即从清单消失；登记行本身保留，
        仍可按稿号查询与下载原件。
        """
        with self._lock:
            rows = self._conn.execute(
                f"SELECT {_REG_COLS} FROM registrations r"
                " WHERE NOT EXISTS ("
                "   SELECT 1 FROM archives a WHERE a.manuscript = r.manuscript"
                " ) ORDER BY r.id"
            ).fetchall()
            return [dict(r) for r in rows]

    def count_registrations(self) -> int:
        with self._lock:
            return int(
                self._conn.execute("SELECT COUNT(*) FROM registrations").fetchone()[0]
            )

    def count_pending(self) -> int:
        return len(self.list_pending())

    def count_archives(self) -> int:
        with self._lock:
            return int(self._conn.execute("SELECT COUNT(*) FROM archives").fetchone()[0])

    def get(self, manuscript: str) -> Optional[dict]:
        with self._lock:
            row = self._conn.execute(
                f"SELECT {_REG_COLS} FROM registrations WHERE manuscript = ?",
                (manuscript,),
            ).fetchone()
            return dict(row) if row else None

    # ---------------- 归档 ----------------
    def get_archive(self, manuscript: str) -> Optional[dict]:
        with self._lock:
            row = self._conn.execute(
                "SELECT manuscript, archived_at, archive_dir, archive_path, file_name,"
                " size, sha256, reg_inode, archive_inode, note"
                " FROM archives WHERE manuscript = ?",
                (manuscript,),
            ).fetchone()
            return dict(row) if row else None

    def list_archives(self) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT manuscript, archived_at, archive_dir, archive_path, file_name,"
                " size, sha256, reg_inode, archive_inode, note"
                " FROM archives ORDER BY archived_at, manuscript"
            ).fetchall()
            return [dict(r) for r in rows]

    def insert_archive(
        self,
        manuscript: str,
        archive_dir: str,
        archive_path: str,
        file_name: str,
        size: int,
        sha256: str,
        reg_inode: Optional[int],
        archive_inode: Optional[int],
        note: str = "",
    ) -> dict:
        """写入归档确认行；若已存在（并发/重复/对账竞态）则返回原行。

        这是归档“已确认”的持久标记：只有原件已原子移动到归档目录后才调用。
        """
        with self._lock:
            try:
                self._conn.execute(
                    "INSERT INTO archives"
                    " (manuscript, archive_dir, archive_path, file_name, size, sha256,"
                    "  reg_inode, archive_inode, note)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        manuscript,
                        archive_dir,
                        archive_path,
                        file_name,
                        size,
                        sha256,
                        reg_inode,
                        archive_inode,
                        note,
                    ),
                )
                self._conn.commit()
            except sqlite3.IntegrityError:
                # 同一稿号已有确认记录：以原结果为准（重复归档幂等）
                self._conn.rollback()
            row = self._conn.execute(
                "SELECT manuscript, archived_at, archive_dir, archive_path, file_name,"
                " size, sha256, reg_inode, archive_inode, note"
                " FROM archives WHERE manuscript = ?",
                (manuscript,),
            ).fetchone()
            return dict(row)

    def record_recovery(
        self,
        new_dir: str,
        entries_seen: int,
        pdf_entries: int,
        first_seen: int,
        already_known: int,
        note: str = "",
    ) -> int:
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO recovery_runs"
                " (new_dir, entries_seen, pdf_entries, first_seen, already_known, note)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (new_dir, entries_seen, pdf_entries, first_seen, already_known, note),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def list_recoveries(self) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM recovery_runs ORDER BY id"
            ).fetchall()
            return [dict(r) for r in rows]

    def known_manuscripts(self) -> set[str]:
        with self._lock:
            rows = self._conn.execute("SELECT manuscript FROM registrations").fetchall()
            return {r["manuscript"] for r in rows}

    def close(self) -> None:
        with self._lock:
            self._conn.close()
