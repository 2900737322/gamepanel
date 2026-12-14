"""Small, bounded history of panel game operations and observed task changes."""
import sqlite3
import time
from contextlib import closing, contextmanager


class RunLog:
    def __init__(self, path, retain=200):
        self.path = path
        self.retain = max(1, int(retain))

    @contextmanager
    def _db(self):
        with closing(sqlite3.connect(self.path, timeout=0.35)) as connection, connection:
            connection.execute("""
                CREATE TABLE IF NOT EXISTS run_events (
                    id INTEGER PRIMARY KEY,
                    stamp INTEGER NOT NULL,
                    game TEXT NOT NULL,
                    source TEXT NOT NULL,
                    action TEXT NOT NULL,
                    tone TEXT NOT NULL,
                    message TEXT NOT NULL
                )
            """)
            connection.row_factory = sqlite3.Row
            yield connection

    def add(self, game, source, action, tone, message):
        with self._db() as con:
            con.execute(
                "INSERT INTO run_events(stamp,game,source,action,tone,message) VALUES(?,?,?,?,?,?)",
                (int(time.time() * 1000), game, source, action, tone, message[:220]),
            )
            con.execute("""
                DELETE FROM run_events WHERE id <= (
                    SELECT id FROM run_events ORDER BY id DESC LIMIT 1 OFFSET ?
                )
            """, (self.retain,))

    def recent(self, count=35):
        with self._db() as con:
            rows = con.execute("""
                SELECT id,stamp,game,source,action,tone,message
                FROM run_events ORDER BY id DESC LIMIT ?
            """, (max(1, min(self.retain, int(count))),)).fetchall()
            return [dict(row) for row in rows]
