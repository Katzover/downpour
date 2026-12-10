from __future__ import annotations

import sqlite3
import threading
from pathlib import Path

from .util import app_dir, utc_now

SCHEMA = """
CREATE TABLE IF NOT EXISTS files (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    output_dir TEXT NOT NULL,
    share_url TEXT NOT NULL,
    code TEXT,
    filename TEXT,
    direct_url TEXT,
    size INTEGER,
    downloaded INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    sha256 TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(output_dir, share_url)
);
CREATE INDEX IF NOT EXISTS idx_files_status ON files(output_dir, status);

CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    output_dir TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    total INTEGER NOT NULL DEFAULT 0,
    done INTEGER NOT NULL DEFAULT 0,
    failed INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'running'
);
"""


class StateStore:
    def __init__(self, path: Path | None = None):
        self.path = path or (app_dir("state") / "state.db")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(self.path, timeout=30)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.executescript(SCHEMA)
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def add_links(self, output_dir: str, links: list[str]) -> None:
        now = utc_now()
        with self._lock:
            self._conn.executemany(
                """INSERT OR IGNORE INTO files (output_dir, share_url, created_at, updated_at)
                   VALUES (?, ?, ?, ?)""",
                [(output_dir, link, now, now) for link in links],
            )
            self._conn.commit()

    def set_resolved(
        self,
        output_dir: str,
        share_url: str,
        *,
        direct_url: str,
        filename: str,
        code: str | None,
        size: int | None,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """UPDATE files SET direct_url=?, filename=?, code=?, size=?, status='resolved',
                   error=NULL, updated_at=? WHERE output_dir=? AND share_url=?""",
                (direct_url, filename, code, size, utc_now(), output_dir, share_url),
            )
            self._conn.commit()

    def set_status(
        self,
        output_dir: str,
        share_url: str,
        status: str,
        *,
        error: str | None = None,
        increment_attempts: bool = False,
    ) -> None:
        with self._lock:
            if increment_attempts:
                self._conn.execute(
                    """UPDATE files SET status=?, error=?, attempts=attempts+1, updated_at=?
                       WHERE output_dir=? AND share_url=?""",
                    (status, error, utc_now(), output_dir, share_url),
                )
            else:
                self._conn.execute(
                    """UPDATE files SET status=?, error=?, updated_at=?
                       WHERE output_dir=? AND share_url=?""",
                    (status, error, utc_now(), output_dir, share_url),
                )
            self._conn.commit()

    def set_progress(self, output_dir: str, share_url: str, downloaded: int, size: int | None) -> None:
        with self._lock:
            self._conn.execute(
                """UPDATE files SET downloaded=?, size=COALESCE(?, size), updated_at=?
                   WHERE output_dir=? AND share_url=?""",
                (downloaded, size, utc_now(), output_dir, share_url),
            )
            self._conn.commit()

    def set_done(self, output_dir: str, share_url: str, *, size: int, sha256: str, filename: str) -> None:
        with self._lock:
            self._conn.execute(
                """UPDATE files SET status='done', downloaded=?, size=?, sha256=?, filename=?,
                   error=NULL, updated_at=? WHERE output_dir=? AND share_url=?""",
                (size, size, sha256, filename, utc_now(), output_dir, share_url),
            )
            self._conn.commit()

    def get(self, output_dir: str, share_url: str) -> sqlite3.Row | None:
        with self._lock:
            cur = self._conn.execute(
                "SELECT * FROM files WHERE output_dir=? AND share_url=?",
                (output_dir, share_url),
            )
            return cur.fetchone()

    def pending(self, output_dir: str) -> list[sqlite3.Row]:
        with self._lock:
            cur = self._conn.execute(
                """SELECT * FROM files WHERE output_dir=? AND status NOT IN ('done','skipped')
                   ORDER BY id""",
                (output_dir,),
            )
            return cur.fetchall()

    def done(self, output_dir: str) -> list[sqlite3.Row]:
        with self._lock:
            cur = self._conn.execute(
                "SELECT * FROM files WHERE output_dir=? AND status='done' ORDER BY id",
                (output_dir,),
            )
            return cur.fetchall()

    def summary(self, output_dir: str) -> dict[str, int]:
        with self._lock:
            cur = self._conn.execute(
                "SELECT status, COUNT(*) AS n FROM files WHERE output_dir=? GROUP BY status",
                (output_dir,),
            )
            return {row["status"]: row["n"] for row in cur.fetchall()}

    def start_run(self, output_dir: str, total: int) -> int:
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO runs (output_dir, started_at, total) VALUES (?, ?, ?)",
                (output_dir, utc_now(), total),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def finish_run(self, run_id: int, *, done: int, failed: int, status: str = "finished") -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE runs SET finished_at=?, done=?, failed=?, status=? WHERE id=?",
                (utc_now(), done, failed, status, run_id),
            )
            self._conn.commit()
