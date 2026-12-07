"""How much moved, per camera and second: the activity graph on the Recordings timeline.

The detector already measures motion on every analysed frame (motion masks applied). We keep
the peak of each second as the share of the picture that moved, in hundredths of a percent
(0-10000). Quiet seconds aren't stored. Rows go with the recordings (storage.retention_days).
"""

from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS motion (
    camera  TEXT NOT NULL,
    ts      INTEGER NOT NULL,     -- whole second
    level   INTEGER NOT NULL,     -- share of the frame that moved, 0-10000 (= 0-100%)
    PRIMARY KEY (camera, ts)
) WITHOUT ROWID;
"""
FULL = 10000
MAX_BUCKETS = 20000


def level_of(boxes, frame_w: int, frame_h: int) -> int:
    """Moving area (sum of motion boxes, capped at the whole frame) as 0-10000."""
    area = sum(max(0, x2 - x1) * max(0, y2 - y1) for x1, y1, x2, y2 in boxes)
    return min(FULL, round(area / max(1, frame_w * frame_h) * FULL))


class MotionLog:
    def __init__(self, db_path: Path, flush_seconds: float = 10.0, clock=time.monotonic):
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(db_path, check_same_thread=False, isolation_level=None, timeout=10)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(SCHEMA)
        self._lock = threading.Lock()
        self._pending: dict[tuple[str, int], int] = {}
        self.flush_seconds, self.clock = flush_seconds, clock
        self._last_flush = clock()

    # -- writing (detector) ----------------------------------------------------------
    def add(self, camera: str, ts: float, level: int) -> None:
        if level <= 0:
            return
        key = (camera, int(ts))
        with self._lock:
            if level > self._pending.get(key, 0):
                self._pending[key] = level
            due = self.clock() - self._last_flush >= self.flush_seconds
        if due:
            self.flush()

    def flush(self) -> None:
        with self._lock:
            rows, self._pending = [(c, t, lv) for (c, t), lv in self._pending.items()], {}
            self._last_flush = self.clock()
            if rows:
                self._db.executemany(
                    "INSERT INTO motion (camera, ts, level) VALUES (?, ?, ?) "
                    "ON CONFLICT (camera, ts) DO UPDATE SET level = MAX(level, excluded.level)", rows)

    def delete_older_than(self, cutoff_ts: float) -> int:
        with self._lock:
            return self._db.execute("DELETE FROM motion WHERE ts < ?", (int(cutoff_ts),)).rowcount

    # -- reading (web) ---------------------------------------------------------------
    def series(self, camera: str, start: float, end: float, step: int) -> list[int]:
        """Peak level per `step` seconds from start to end (0 where nothing moved)."""
        step = max(1, int(step))
        start, end = int(start), int(end)
        n = max(0, min(MAX_BUCKETS, -(-(end - start) // step)))
        out = [0] * n
        if not n:
            return out
        with self._lock:
            rows = self._db.execute(
                "SELECT (ts - ?) / ? AS b, MAX(level) FROM motion WHERE camera = ? AND ts >= ? AND ts < ? GROUP BY b",
                (start, step, camera, start, start + n * step)).fetchall()
        for b, lv in rows:
            if 0 <= b < n:
                out[b] = lv
        return out

    def close(self) -> None:
        self.flush()
        with self._lock:
            self._db.close()
