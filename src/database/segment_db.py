import re
import threading
import time
from pathlib import Path
from typing import List, Optional

try:
    import sqlite3
except ImportError:  # reported with install instructions by check_requirements()
    sqlite3 = None

from ..models.segment import SegmentInfo

class SegmentDB:
    """Single SQLite database file `sentinel_db` with one table per enabled camera.

    Every buffer file gets exactly one row. `status` is LOCAL when the file is
    created on disk and flips to CLOUD once the upload is verified. The row is
    deleted only when the file is deleted from cloud storage (quota cleanup).
    """

    def __init__(self, db_path: Path):
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        # check_same_thread=False: the startup recovery scan runs in a worker thread
        self.conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.lock = threading.Lock()

    def _exec(self, sql: str, params=()):
        with self.lock:
            cur = self.conn.execute(sql, params)
            self.conn.commit()
            return cur

    @staticmethod
    def _table(cam_id: str) -> str:
        if not re.fullmatch(r"[A-Za-z0-9_-]+", cam_id):
            raise ValueError(f"camera id {cam_id!r} cannot be used as a table name")
        return f'"{cam_id}"'

    def init_tables(self, camera_ids: List[str]):
        for cid in camera_ids:
            self._exec(f"""
                CREATE TABLE IF NOT EXISTS {self._table(cid)} (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    filename TEXT NOT NULL UNIQUE,
                    path TEXT NOT NULL,
                    account_key TEXT NOT NULL,
                    size_bytes INTEGER NOT NULL,
                    status TEXT NOT NULL DEFAULT 'LOCAL',  -- LOCAL | CLOUD
                    attempts INTEGER NOT NULL DEFAULT 0,
                    last_error TEXT,
                    created_at REAL NOT NULL,
                    uploaded_at REAL
                )
            """)

    def insert_local(self, cam_id: str, seg: SegmentInfo):
        self._exec(
            f"INSERT OR IGNORE INTO {self._table(cam_id)} "
            "(filename, path, account_key, size_bytes, status, created_at) VALUES (?,?,?,?, 'LOCAL', ?)",
            (seg.path.name, str(seg.path), seg.account_key, seg.size_bytes, seg.start_time),
        )

    def mark_uploaded(self, cam_id: str, seg: SegmentInfo):
        self._exec(
            f"UPDATE {self._table(cam_id)} SET status='CLOUD', uploaded_at=? WHERE filename=?",
            (time.time(), seg.path.name),
        )

    def mark_failed(self, cam_id: str, seg: SegmentInfo, error: str):
        self._exec(
            f"UPDATE {self._table(cam_id)} SET attempts=attempts+1, last_error=? WHERE filename=?",
            (error[:500], seg.path.name),
        )

    def status_of(self, cam_id: str, filename: str) -> Optional[str]:
        with self.lock:
            row = self.conn.execute(
                f"SELECT status FROM {self._table(cam_id)} WHERE filename=?", (filename,)
            ).fetchone()
        return row[0] if row else None

    def delete_row(self, cam_id: str, filename: str):
        self._exec(f"DELETE FROM {self._table(cam_id)} WHERE filename=?", (filename,))

    def oldest_cloud(self, cam_id: str) -> Optional[tuple]:
        """Oldest CLOUD row (by uploaded_at) in this camera's table -> (filename, uploaded_at)."""
        with self.lock:
            row = self.conn.execute(
                f"SELECT filename, uploaded_at FROM {self._table(cam_id)} "
                "WHERE status='CLOUD' ORDER BY uploaded_at ASC, id ASC LIMIT 1"
            ).fetchone()
        return (row[0], row[1]) if row else None

    def close(self):
        with self.lock:
            self.conn.close()
