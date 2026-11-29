"""Persist page excerpts and rank them with SQLite FTS5."""

from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sqlite3


class Cache:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS discoveries (
                    key TEXT PRIMARY KEY, sources TEXT NOT NULL, fetched_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS pages (
                    url TEXT PRIMARY KEY, fetched_at REAL NOT NULL
                );
                CREATE VIRTUAL TABLE IF NOT EXISTS chunks USING fts5(
                    url UNINDEXED, title, heading, markdown, tokenize='porter unicode61'
                );
            """)

    def connect(self):
        return closing(sqlite3.connect(self.path))

    def discovery(self, key):
        with self.connect() as db:
            row = db.execute("SELECT sources, fetched_at FROM discoveries WHERE key = ?", (key,)).fetchone()
        return (json.loads(row[0]), row[1]) if row else ({}, None)

    def store_discovery(self, key, sources, now):
        with self.connect() as db, db:
            db.execute("REPLACE INTO discoveries VALUES (?, ?, ?)", (key, json.dumps(sources), now))

    def page_times(self, urls):
        if not urls:
            return {}
        placeholders = ", ".join("?" for _ in urls)
        with self.connect() as db:
            return dict(db.execute(f"SELECT * FROM pages WHERE url IN ({placeholders})", tuple(urls)))

    def store_page(self, url, title, chunks, now):
        with self.connect() as db, db:
            db.execute("REPLACE INTO pages VALUES (?, ?)", (url, now))
            db.execute("DELETE FROM chunks WHERE url = ?", (url,))
            db.executemany("INSERT INTO chunks VALUES (?, ?, ?, ?)",
                           ((url, title, heading, body) for heading, body in chunks))

    def rank(self, urls, topic, limit):
        words = list(dict.fromkeys(re.findall(r"[^\W_]+", topic.casefold())))[:32]
        if not urls or not words:
            return []
        terms = " OR ".join(f'"{word}"' for word in words)
        placeholders = ", ".join("?" for _ in urls)
        with self.connect() as db:
            db.row_factory = sqlite3.Row
            rows = db.execute(f"""
                SELECT chunks.url, title, heading, markdown, pages.fetched_at
                FROM chunks JOIN pages ON pages.url = chunks.url
                WHERE chunks MATCH ? AND chunks.url IN ({placeholders})
                ORDER BY bm25(chunks, 0.0, 3.0, 2.0, 1.0), chunks.rowid LIMIT ?
            """, (terms, *urls, limit)).fetchall()
        return [
            dict(row) | {"fetched_at": datetime.fromtimestamp(row["fetched_at"], timezone.utc).isoformat()}
            for row in rows
        ]
