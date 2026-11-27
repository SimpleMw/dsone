"""SQLite 向量库：记忆条目的向量存储与余弦检索。

- 单文件 sqlite，vector 存 float32 bytes；检索为全表载入 + numpy 点积
  （10^5 条 × 512 维 float32 ≈ 200MB 内存，毫秒级，无需 faiss）。
- 默认库路径 ~/.dsone/memory/memory.vec.db，与记忆 markdown 同目录。
"""
from __future__ import annotations

import os
import sqlite3
import threading
from datetime import datetime
from pathlib import Path

import numpy as np

DEFAULT_DB = Path(os.path.expanduser("~")) / ".dsone" / "memory" / "memory.vec.db"


class VectorStore:
    def __init__(self, db_path: str | Path = DEFAULT_DB):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.execute(
            """CREATE TABLE IF NOT EXISTS entry (
                id TEXT PRIMARY KEY,
                topic TEXT NOT NULL,
                text TEXT NOT NULL,
                vector BLOB NOT NULL,
                updated_at TEXT NOT NULL
            )"""
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_entry_topic ON entry(topic)"
        )
        self._conn.commit()

    def upsert(self, entry_id: str, topic: str, text: str, vector: np.ndarray) -> None:
        blob = np.ascontiguousarray(vector, dtype=np.float32).tobytes()
        now = datetime.now().isoformat(timespec="seconds")
        with self._lock:
            self._conn.execute(
                "INSERT INTO entry(id, topic, text, vector, updated_at) VALUES(?,?,?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET topic=excluded.topic, "
                "text=excluded.text, vector=excluded.vector, updated_at=excluded.updated_at",
                (entry_id, topic, text, blob, now),
            )
            self._conn.commit()

    def delete(self, entry_id: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM entry WHERE id=?", (entry_id,))
            self._conn.commit()

    def get(self, entry_id: str):
        row = self._conn.execute(
            "SELECT topic, text FROM entry WHERE id=?", (entry_id,)
        ).fetchone()
        return row  # (topic, text) 或 None

    def search(self, query_vec: np.ndarray, top_k: int = 10):
        """返回 [(entry_id, cosine), ...] 按余弦降序；query_vec 已归一化。"""
        rows = self._conn.execute("SELECT id, vector FROM entry").fetchall()
        if not rows:
            return []
        ids = [r[0] for r in rows]
        mat = np.stack([np.frombuffer(r[1], dtype=np.float32) for r in rows])
        scores = mat @ query_vec.astype(np.float32)  # 双方已归一化 → 点积即余弦
        top = np.argsort(scores)[::-1][:top_k]
        return [(ids[i], float(scores[i])) for i in top]

    def count(self) -> int:
        return self._conn.execute("SELECT COUNT(*) FROM entry").fetchone()[0]

    def close(self) -> None:
        with self._lock:
            self._conn.close()


# 模块级单例（懒加载）
_store = None
_store_lock = threading.Lock()


def get_store() -> VectorStore:
    global _store
    with _store_lock:
        if _store is None:
            _store = VectorStore()
        return _store
