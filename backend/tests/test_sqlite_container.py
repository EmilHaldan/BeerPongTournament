"""The SQLite fallback must survive overlapping use from the API's thread pool."""

from __future__ import annotations

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from beerpong_api.db.sqlite_container import SqliteContainer

WORKERS = 8
OPERATIONS_PER_WORKER = 150


def test_concurrent_reads_and_writes_on_shared_connection_do_not_raise(tmp_path: Path) -> None:
    conn = sqlite3.connect(str(tmp_path / "t.db"), check_same_thread=False, timeout=10)
    matches = SqliteContainer(conn, table_name="matches")
    state = SqliteContainer(conn, table_name="state")

    def hammer(worker: int) -> int:
        reads = 0
        for i in range(OPERATIONS_PER_WORKER):
            state.upsert_item({"id": f"w{worker}-{i}", "tournamentId": "default"})
            reads += len(matches.query_items("SELECT * FROM c"))
            reads += len(state.query_items("SELECT * FROM c"))
            state.delete_item(f"w{worker}-{i}", "default")
        return reads

    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        results = list(pool.map(hammer, range(WORKERS)))

    assert len(results) == WORKERS
    assert state.query_items("SELECT * FROM c") == []
