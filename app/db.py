"""SQLite (WAL) persistence. One connection per thread; writes use BEGIN IMMEDIATE transactions."""
import sqlite3
import threading
from contextlib import contextmanager

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(id TEXT PRIMARY KEY, email TEXT UNIQUE NOT NULL, name TEXT, pw_hash TEXT NOT NULL,
  created_at REAL);
CREATE TABLE IF NOT EXISTS firms(id TEXT PRIMARY KEY, name TEXT NOT NULL, created_at REAL);
CREATE TABLE IF NOT EXISTS memberships(user_id TEXT NOT NULL REFERENCES users(id), firm_id TEXT NOT NULL REFERENCES firms(id),
  role TEXT NOT NULL CHECK(role IN ('owner','admin','accountant','client')), PRIMARY KEY(user_id, firm_id));
CREATE TABLE IF NOT EXISTS clients(id TEXT PRIMARY KEY, firm_id TEXT NOT NULL REFERENCES firms(id), name TEXT NOT NULL,
  index_version INTEGER NOT NULL DEFAULT 0, created_at REAL);
CREATE TABLE IF NOT EXISTS assignments(client_id TEXT NOT NULL REFERENCES clients(id), user_id TEXT NOT NULL REFERENCES users(id),
  PRIMARY KEY(client_id, user_id));
CREATE TABLE IF NOT EXISTS sessions(token_hash TEXT PRIMARY KEY, user_id TEXT NOT NULL, expires_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS documents(
  id TEXT PRIMARY KEY, firm_id TEXT NOT NULL, client_id TEXT NOT NULL REFERENCES clients(id), filename TEXT NOT NULL,
  mime TEXT NOT NULL, size INTEGER NOT NULL, sha256 TEXT NOT NULL, storage_path TEXT NOT NULL, uploaded_by TEXT,
  status TEXT NOT NULL CHECK(status IN ('queued','processing','ready','failed')),
  stage TEXT NOT NULL CHECK(stage IN ('extraction','indexing','done')),
  attempts INTEGER NOT NULL DEFAULT 0, max_attempts INTEGER NOT NULL, next_run_at REAL NOT NULL, lease_until REAL,
  error_stage TEXT, last_error TEXT, fault TEXT, page_count INTEGER, progress TEXT,
  created_at REAL NOT NULL, updated_at REAL NOT NULL, ready_at REAL,
  UNIQUE(client_id, sha256));
CREATE INDEX IF NOT EXISTS documents_queue ON documents(status, next_run_at);
CREATE TABLE IF NOT EXISTS job_events(id INTEGER PRIMARY KEY, doc_id TEXT NOT NULL, at REAL NOT NULL, event TEXT NOT NULL,
  detail TEXT);
CREATE INDEX IF NOT EXISTS job_events_doc ON job_events(doc_id);
CREATE TABLE IF NOT EXISTS pages(doc_id TEXT NOT NULL, page_no INTEGER NOT NULL, width REAL, height REAL, method TEXT,
  text TEXT, blocks_json TEXT, flags_json TEXT, PRIMARY KEY(doc_id, page_no));
CREATE TABLE IF NOT EXISTS extractions(doc_id TEXT PRIMARY KEY, doc_type TEXT, data_json TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS chunks(id INTEGER PRIMARY KEY, doc_id TEXT NOT NULL, client_id TEXT NOT NULL, firm_id TEXT NOT NULL,
  page_no INTEGER NOT NULL, bbox TEXT, kind TEXT, section TEXT, text TEXT NOT NULL, meta TEXT, ctx_before TEXT,
  ctx_after TEXT, ord INTEGER);
CREATE INDEX IF NOT EXISTS chunks_doc ON chunks(doc_id);
CREATE INDEX IF NOT EXISTS chunks_client ON chunks(client_id);
CREATE VIRTUAL TABLE IF NOT EXISTS chunk_fts USING fts5(text, section, meta, tokenize='porter unicode61');
CREATE TABLE IF NOT EXISTS chat_messages(id INTEGER PRIMARY KEY, client_id TEXT NOT NULL, user_id TEXT NOT NULL,
  role TEXT NOT NULL, content TEXT NOT NULL, payload_json TEXT, created_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS chat_client_user ON chat_messages(client_id, user_id);
"""

_local = threading.local()


def conn():
    c = getattr(_local, "conn", None)
    if c is None:
        config.DATA_DIR.mkdir(parents=True, exist_ok=True)
        c = sqlite3.connect(config.DB_PATH, timeout=30, isolation_level=None, check_same_thread=False)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA synchronous=NORMAL")
        c.execute("PRAGMA foreign_keys=ON")
        _local.conn = c
    return c


def init():
    conn().executescript(SCHEMA)


def reset_connection():
    c = getattr(_local, "conn", None)
    if c is not None:
        c.close()
        _local.conn = None


@contextmanager
def tx():
    c = conn()
    c.execute("BEGIN IMMEDIATE")
    try:
        yield c
        c.execute("COMMIT")
    except BaseException:
        c.execute("ROLLBACK")
        raise


def one(sql, *args):
    r = conn().execute(sql, args).fetchone()
    return dict(r) if r else None


def all_(sql, *args):
    return [dict(r) for r in conn().execute(sql, args).fetchall()]
