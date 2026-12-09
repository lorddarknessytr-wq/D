"""Small SQLite user database; DB_PATH can be overridden in Actions."""

import os
import sqlite3
from contextlib import closing
from typing import Optional

from src.config import DB_PATH


class Database:
    def __init__(self, db_file: Optional[str] = None):
        self.db_file = db_file or DB_PATH
        parent = os.path.dirname(os.path.abspath(self.db_file))
        os.makedirs(parent, exist_ok=True)
        self.create_table()

    def create_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_file, timeout=30)
        conn.execute("PRAGMA busy_timeout = 30000")
        return conn

    def create_table(self) -> None:
        with closing(self.create_connection()) as conn, conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER UNIQUE NOT NULL,
                    username TEXT
                )
                """
            )

    def add_user(self, user_id: int, username: Optional[str]) -> None:
        with closing(self.create_connection()) as conn, conn:
            conn.execute(
                "INSERT OR IGNORE INTO users (user_id, username) VALUES (?, ?)",
                (user_id, username),
            )

    def get_user(self, user_id: int):
        with closing(self.create_connection()) as conn, conn:
            return conn.execute(
                "SELECT * FROM users WHERE user_id = ?", (user_id,)
            ).fetchone()

    def get_all_users(self) -> list[int]:
        with closing(self.create_connection()) as conn, conn:
            rows = conn.execute("SELECT user_id FROM users ORDER BY user_id").fetchall()
        return [row[0] for row in rows]
