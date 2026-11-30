"""Conversation messages and turn status, scoped to a browser owner."""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from uuid import uuid4


def now():
    return datetime.now(timezone.utc).isoformat(timespec='microseconds')


class ChatStore:
    def __init__(self, path):
        self.path = path
        with self.connection() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS threads (
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL, title TEXT NOT NULL, updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS threads_owner_time ON threads(owner, updated_at DESC);
                CREATE TABLE IF NOT EXISTS messages (
                    seq INTEGER PRIMARY KEY, id TEXT NOT NULL UNIQUE, thread_id TEXT NOT NULL REFERENCES threads(id),
                    role TEXT NOT NULL, text TEXT NOT NULL, files TEXT NOT NULL, status TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS messages_thread ON messages(thread_id, seq);
                CREATE TABLE IF NOT EXISTS comparison_views (
                    thread_id TEXT PRIMARY KEY REFERENCES threads(id), payload TEXT NOT NULL
                );
            """)
    def recover(self):
        with self.connection() as db:
            db.execute("UPDATE messages SET status='cancelled' WHERE status='running'")

    @contextmanager
    def connection(self):
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute('PRAGMA foreign_keys = ON')
            yield db

    def threads(self, owner):
        with self.connection() as db:
            return [dict(row) for row in db.execute(
                'SELECT id,title,updated_at FROM threads WHERE owner=? ORDER BY updated_at DESC LIMIT 100', (owner,)
            )]

    def create(self, owner):
        item = {'id': uuid4().hex, 'title': '新会话', 'updated_at': now()}
        with self.connection() as db:
            db.execute('INSERT INTO threads(id,owner,title,updated_at) VALUES(?,?,?,?)',
                       (item['id'], owner, item['title'], item['updated_at']))
        return item

    def get(self, owner, thread_id):
        with self.connection() as db:
            row = db.execute('SELECT id,title,updated_at FROM threads WHERE owner=? AND id=?', (owner, thread_id)).fetchone()
            return dict(row) if row else None

    def messages(self, thread_id, limit=100):
        with self.connection() as db:
            rows = db.execute(
                'SELECT id,role,text,files,status FROM messages WHERE thread_id=? ORDER BY seq DESC LIMIT ?',
                (thread_id, limit),
            ).fetchall()
        return [{**dict(row), 'files': json.loads(row['files'])} for row in reversed(rows)]

    def begin(self, thread_id, message):
        title = ' '.join(message['text'].split())[:42] or '截图房源'
        with self.connection() as db:
            db.execute('INSERT INTO messages(id,thread_id,role,text,files,status) VALUES(?,?,?,?,?,?)',
                       (message['id'], thread_id, 'user', message['text'], json.dumps(message['files']), 'running'))
            db.execute("UPDATE threads SET title=CASE WHEN title='新会话' THEN ? ELSE title END,updated_at=? WHERE id=?",
                       (title, now(), thread_id))

    def retry(self, thread_id, message_id):
        with self.connection() as db:
            db.execute("UPDATE messages SET status='running' WHERE id=? AND thread_id=? AND role='user'",
                       (message_id, thread_id))

    def comparison(self, thread_id, revision):
        with self.connection() as db:
            row = db.execute('SELECT payload FROM comparison_views WHERE thread_id=?', (thread_id,)).fetchone()
        payload = json.loads(row['payload']) if row else {}
        return payload.get('items', []) if payload.get('revision') == revision else []

    def save_comparison(self, thread_id, comparison):
        with self.connection() as db:
            db.execute("""INSERT INTO comparison_views(thread_id,payload) VALUES(?,?)
                          ON CONFLICT(thread_id) DO UPDATE SET payload=excluded.payload""",
                       (thread_id, json.dumps(comparison, ensure_ascii=False)))

    def finish(self, thread_id, message_id, status, answer):
        with self.connection() as db:
            row = db.execute("UPDATE messages SET status=? WHERE id=? AND thread_id=? AND status='running'",
                             (status, message_id, thread_id))
            if row.rowcount:
                db.execute('INSERT INTO messages(id,thread_id,role,text,files,status) VALUES(?,?,?,?,?,?)',
                           (uuid4().hex, thread_id, 'assistant', answer, '[]', status))
                db.execute('UPDATE threads SET updated_at=? WHERE id=?', (now(), thread_id))
