"""
Persistent download queue (SQLite).

Every file to download is one row. The row survives restarts, so a failed or
interrupted file can be retried on its own instead of re-running the whole
profile.
"""
import os
import sqlite3
import threading
import time
from dataclasses import dataclass, fields
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from .local_index import is_thumbnail, url_key

QUEUED = "queued"
DOWNLOADING = "downloading"
PAUSED = "paused"
DONE = "done"
FAILED = "failed"
MISSING = "missing"  # every server answered 404/410: retrying will not help

# error_kind of files the site keeps no permanent copy of: they are fetched
# through a temporary link, or as a preview image. Kept across retries.
PREVIEW_ONLY = "preview_only"

ALL_STATUSES = (QUEUED, DOWNLOADING, PAUSED, DONE, FAILED, MISSING)

STATUS_LABELS = {
    QUEUED: "等待中",
    DOWNLOADING: "下载中",
    PAUSED: "已暂停",
    DONE: "已完成",
    FAILED: "失败",
    MISSING: "服务器无此文件",
}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    site        TEXT DEFAULT '',
    service     TEXT DEFAULT '',
    user_id     TEXT DEFAULT '',
    artist      TEXT DEFAULT '',
    post_id     TEXT DEFAULT '',
    post_title  TEXT DEFAULT '',
    post_url    TEXT DEFAULT '',
    file_index  INTEGER DEFAULT 0,
    name        TEXT DEFAULT '',
    url         TEXT NOT NULL,
    path        TEXT NOT NULL,
    path_key    TEXT NOT NULL UNIQUE,
    status      TEXT NOT NULL,
    size        INTEGER DEFAULT 0,
    downloaded  INTEGER DEFAULT 0,
    error       TEXT DEFAULT '',
    error_kind  TEXT DEFAULT '',
    attempts    INTEGER DEFAULT 0,
    created_at  REAL,
    updated_at  REAL,
    content_key TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS ix_tasks_status ON tasks(status);
"""
_INDEXES = """
CREATE INDEX IF NOT EXISTS ix_tasks_content ON tasks(site, user_id, post_id, content_key);
"""


@dataclass
class Task:
    id: int = 0
    site: str = ""
    service: str = ""
    user_id: str = ""
    artist: str = ""
    post_id: str = ""
    post_title: str = ""
    post_url: str = ""
    file_index: int = 0
    name: str = ""
    url: str = ""
    path: str = ""
    path_key: str = ""
    status: str = QUEUED
    size: int = 0
    downloaded: int = 0
    error: str = ""
    error_kind: str = ""
    attempts: int = 0
    created_at: float = 0.0
    updated_at: float = 0.0
    content_key: str = ""  # file hash from the URL: same file = same key


_TASK_FIELDS = [f.name for f in fields(Task)]
_INSERT_FIELDS = [n for n in _TASK_FIELDS if n != "id"]


def path_key(path: str) -> str:
    return os.path.normcase(os.path.abspath(path))


def _row_to_task(row: sqlite3.Row) -> Task:
    return Task(**{k: row[k] for k in row.keys() if k in _TASK_FIELDS})


class TaskStore:
    """Thread-safe wrapper around one SQLite connection."""

    def __init__(self, db_path: str):
        os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
        self.db_path = db_path
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.executescript(_SCHEMA)
            columns = {r["name"] for r in self._conn.execute("PRAGMA table_info(tasks)")}
            if "content_key" not in columns:  # database from an earlier version
                self._conn.execute("ALTER TABLE tasks ADD COLUMN content_key TEXT DEFAULT ''")
                rows = self._conn.execute("SELECT id, url FROM tasks").fetchall()
                self._conn.executemany("UPDATE tasks SET content_key = ? WHERE id = ?",
                                       [(url_key(r["url"]), r["id"]) for r in rows])
            self._conn.executescript(_INDEXES)
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ------------------------------------------------------------------ add
    def add_tasks(self, items: Iterable[Dict[str, Any]]) -> Tuple[List[int], List[int]]:
        """Insert tasks without creating duplicates.

        A file is already in the list when a row has the same path, or the
        same content (hash) in the same post; such a row is reused: it follows
        the new path, and becomes DONE if the file is complete on disk.
        Returns (ids of new rows, ids of rows that already existed).
        """
        now = time.time()
        new_ids: List[int] = []
        existing: List[int] = []
        columns = ", ".join(_INSERT_FIELDS)
        marks = ", ".join("?" for _ in _INSERT_FIELDS)
        sql = f"INSERT INTO tasks ({columns}) VALUES ({marks})"
        with self._lock:
            for item in items:
                task = Task(**{k: v for k, v in item.items() if k in _TASK_FIELDS})
                task.path = os.path.abspath(task.path)
                task.path_key = path_key(task.path)
                task.content_key = task.content_key or url_key(task.url)
                task.created_at = task.updated_at = now
                if not task.status:
                    task.status = QUEUED

                row = self._conn.execute(
                    "SELECT * FROM tasks WHERE path_key = ?", (task.path_key,)).fetchone()
                if row is None and task.content_key and task.post_id:
                    row = self._conn.execute(
                        "SELECT * FROM tasks WHERE site = ? AND user_id = ? AND post_id = ? "
                        "AND content_key = ? ORDER BY id LIMIT 1",
                        (task.site, task.user_id, task.post_id, task.content_key)).fetchone()
                if row is not None:
                    self._reuse(row, task)
                    existing.append(row["id"])
                    continue
                cursor = self._conn.execute(sql, [getattr(task, n) for n in _INSERT_FIELDS])
                new_ids.append(cursor.lastrowid)
            self._conn.commit()
        return new_ids, existing

    def _reuse(self, row: sqlite3.Row, task: Task) -> None:
        """Point an existing row at the new item (same file)."""
        updates: Dict[str, Any] = {}
        if row["path_key"] != task.path_key and row["status"] != DOWNLOADING:
            old_part, new_part = row["path"] + ".part", task.path + ".part"
            if os.path.exists(old_part) and not os.path.exists(new_part):
                try:
                    os.makedirs(os.path.dirname(new_part), exist_ok=True)
                    os.replace(old_part, new_part)
                except OSError:
                    pass
            clash = self._conn.execute(
                "SELECT id FROM tasks WHERE path_key = ? AND id != ?",
                (task.path_key, row["id"])).fetchone()
            if clash is None:
                updates.update(path=task.path, path_key=task.path_key, name=task.name,
                               file_index=task.file_index)
        if is_thumbnail(task.url) != is_thumbnail(row["url"]) and row["status"] != DOWNLOADING:
            # preview <-> original for the same file name: take the new item over
            updates.update(url=task.url, content_key=task.content_key, status=task.status,
                           error=task.error, error_kind=task.error_kind,
                           size=task.size, downloaded=task.downloaded, attempts=0)
        elif (row["status"] == DONE and task.status == QUEUED and row["content_key"]
              and task.content_key != row["content_key"]):
            # same name, but the site has another file there now
            updates.update(content_key=task.content_key, status=QUEUED, error="",
                           error_kind=task.error_kind, size=0, downloaded=0, attempts=0)
        elif task.status == DONE and row["status"] != DONE:
            updates.update(status=DONE, size=task.size, downloaded=task.size,
                           error=task.error, error_kind="")
        elif (task.error_kind == PREVIEW_ONLY and task.status == QUEUED
              and row["status"] in (QUEUED, PAUSED, FAILED, MISSING)):
            # now known to need a temporary link; "not on the server" rows get
            # another try that way
            updates.update(error_kind=PREVIEW_ONLY)
            if row["status"] == MISSING:
                updates.update(status=QUEUED, error=task.error, attempts=0)
        if task.url != row["url"] and row["status"] != DOWNLOADING:
            updates["url"] = task.url
        if updates:
            updates["updated_at"] = time.time()
            assignments = ", ".join(f"{k} = ?" for k in updates)
            self._conn.execute(f"UPDATE tasks SET {assignments} WHERE id = ?",
                               [*updates.values(), row["id"]])

    # ----------------------------------------------------------------- read
    def get(self, task_id: int) -> Optional[Task]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
        return _row_to_task(row) if row else None

    def get_many(self, ids: Sequence[int]) -> List[Task]:
        result: List[Task] = []
        ids = list(ids)
        with self._lock:
            for start in range(0, len(ids), 500):
                chunk = ids[start:start + 500]
                marks = ",".join("?" for _ in chunk)
                rows = self._conn.execute(
                    f"SELECT * FROM tasks WHERE id IN ({marks})", chunk
                ).fetchall()
                result.extend(_row_to_task(r) for r in rows)
        return result

    def all_tasks(self) -> List[Task]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM tasks ORDER BY id").fetchall()
        return [_row_to_task(r) for r in rows]

    def ids_with_status(self, statuses: Sequence[str],
                        among: Optional[Sequence[int]] = None) -> List[int]:
        marks = ",".join("?" for _ in statuses)
        sql = f"SELECT id FROM tasks WHERE status IN ({marks})"
        params: List[Any] = list(statuses)
        with self._lock:
            rows = self._conn.execute(sql + " ORDER BY id", params).fetchall()
        ids = [r["id"] for r in rows]
        if among is not None:
            wanted = set(among)
            ids = [i for i in ids if i in wanted]
        return ids

    def counts(self) -> Dict[str, int]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT status, COUNT(*) AS n FROM tasks GROUP BY status"
            ).fetchall()
        result = {s: 0 for s in ALL_STATUSES}
        for r in rows:
            result[r["status"]] = r["n"]
        return result

    # ---------------------------------------------------------------- write
    def claim_next(self) -> Optional[Task]:
        """Atomically take the next queued task and mark it downloading."""
        with self._lock:
            row = self._conn.execute(
                # links to files without a permanent copy expire: those first
                "SELECT * FROM tasks WHERE status = ? "
                "ORDER BY (error_kind = ?) DESC, id LIMIT 1", (QUEUED, PREVIEW_ONLY)
            ).fetchone()
            if not row:
                return None
            self._conn.execute(
                "UPDATE tasks SET status = ?, attempts = attempts + 1, updated_at = ? "
                "WHERE id = ?",
                (DOWNLOADING, time.time(), row["id"]),
            )
            self._conn.commit()
        task = _row_to_task(row)
        task.status = DOWNLOADING
        task.attempts += 1
        return task

    def update(self, task_id: int, **values: Any) -> None:
        values = {k: v for k, v in values.items() if k in _TASK_FIELDS and k != "id"}
        if not values:
            return
        values["updated_at"] = time.time()
        assignments = ", ".join(f"{k} = ?" for k in values)
        with self._lock:
            self._conn.execute(
                f"UPDATE tasks SET {assignments} WHERE id = ?",
                [*values.values(), task_id],
            )
            self._conn.commit()

    def set_status(self, ids: Sequence[int], status: str,
                   only_from: Optional[Sequence[str]] = None,
                   reset_error: bool = False) -> List[int]:
        """Change status of the given tasks; returns ids actually changed."""
        changed: List[int] = []
        now = time.time()
        extra = (", error = '', attempts = 0, error_kind = CASE WHEN error_kind = "
                 f"'{PREVIEW_ONLY}' THEN error_kind ELSE '' END") if reset_error else ""
        with self._lock:
            for task_id in ids:
                if only_from:
                    marks = ",".join("?" for _ in only_from)
                    cursor = self._conn.execute(
                        f"UPDATE tasks SET status = ?, updated_at = ?{extra} "
                        f"WHERE id = ? AND status IN ({marks})",
                        [status, now, task_id, *only_from],
                    )
                else:
                    cursor = self._conn.execute(
                        f"UPDATE tasks SET status = ?, updated_at = ?{extra} WHERE id = ?",
                        (status, now, task_id),
                    )
                if cursor.rowcount:
                    changed.append(task_id)
            self._conn.commit()
        return changed

    def apply_renames(self, renames: Sequence[Tuple[str, str]]) -> List[int]:
        """Follow folders/files renamed on disk: (old, new) paths."""
        changed: List[int] = []
        with self._lock:
            for old, new in renames:
                old_key = path_key(old)
                rows = self._conn.execute("SELECT id, path, path_key FROM tasks").fetchall()
                for row in rows:
                    key = row["path_key"]
                    if key == old_key:
                        new_path = os.path.abspath(new)
                    elif key.startswith(old_key + os.sep.lower()) or key.startswith(old_key + os.sep):
                        new_path = os.path.abspath(new) + row["path"][len(os.path.abspath(old)):]
                    else:
                        continue
                    try:
                        self._conn.execute(
                            "UPDATE tasks SET path = ?, path_key = ?, updated_at = ? WHERE id = ?",
                            (new_path, path_key(new_path), time.time(), row["id"]),
                        )
                    except sqlite3.IntegrityError:
                        self._conn.execute("DELETE FROM tasks WHERE id = ?", (row["id"],))
                    changed.append(row["id"])
            self._conn.commit()
        return changed

    def delete(self, ids: Sequence[int]) -> None:
        with self._lock:
            self._conn.executemany(
                "DELETE FROM tasks WHERE id = ?", [(i,) for i in ids]
            )
            self._conn.commit()

    def recover_interrupted(self, resume: bool) -> int:
        """After a restart, tasks left queued/downloading become paused
        (or queued when resume=True). Returns how many were touched."""
        target = QUEUED if resume else PAUSED
        with self._lock:
            cursor = self._conn.execute(
                "UPDATE tasks SET status = ?, updated_at = ? WHERE status IN (?, ?)",
                (target, time.time(), QUEUED, DOWNLOADING),
            )
            self._conn.commit()
            return cursor.rowcount
