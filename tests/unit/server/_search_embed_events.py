# ^ see #2386; durable_embed_events installs the real writer over SQLite and yields `[row count]`, filled after the block
from __future__ import annotations

import contextlib
import sqlite3
from pathlib import Path
from typing import Iterator, List

from code_indexer.server.services.search_embed_event_emit import (
    clear_search_embed_event_writer,
    set_search_embed_event_writer,
)
from code_indexer.server.services.search_embed_event_writer import (
    SearchEmbedEventSqliteBackend,
    SearchEmbedEventWriter,
)


@contextlib.contextmanager
def durable_embed_events(db_path: Path) -> Iterator[List[int]]:
    writer = SearchEmbedEventWriter(SearchEmbedEventSqliteBackend(str(db_path)))
    set_search_embed_event_writer(writer)
    rows: List[int] = []
    try:
        yield rows
        writer.flush()
    finally:
        clear_search_embed_event_writer()
    with sqlite3.connect(str(db_path)) as conn:
        rows.append(
            conn.execute("SELECT COUNT(*) FROM search_embed_event").fetchone()[0]
        )
