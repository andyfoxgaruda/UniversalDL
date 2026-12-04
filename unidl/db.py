import hashlib
import json
import sqlite3
import time
import uuid
from contextlib import contextmanager

from .config import ACTIVE, DATA, DEFAULTS

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
 id TEXT PRIMARY KEY, url TEXT NOT NULL, source_key TEXT NOT NULL, state TEXT NOT NULL,
 options TEXT NOT NULL, priority INTEGER NOT NULL DEFAULT 0, created REAL NOT NULL, updated REAL NOT NULL,
 attempt INTEGER NOT NULL DEFAULT 0, next_run REAL NOT NULL DEFAULT 0, command TEXT,
 engine TEXT, progress REAL, speed REAL, eta REAL, size INTEGER, title TEXT, error TEXT,
 candidates TEXT NOT NULL DEFAULT '[]', selected TEXT, final_path TEXT, planned_path TEXT,
 fingerprint TEXT, metadata TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS jobs_queue ON jobs(state, priority DESC, created);
CREATE INDEX IF NOT EXISTS jobs_source ON jobs(source_key);
CREATE INDEX IF NOT EXISTS jobs_fingerprint ON jobs(fingerprint);
CREATE TABLE IF NOT EXISTS events (
 seq INTEGER PRIMARY KEY AUTOINCREMENT, job TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
 time REAL NOT NULL, stage TEXT NOT NULL, message TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS events_job ON events(job, seq);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS runtime (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS extension_tokens (
 id TEXT PRIMARY KEY, digest TEXT NOT NULL UNIQUE, name TEXT NOT NULL, created REAL NOT NULL
);
PRAGMA user_version=1;
"""


@contextmanager
def connect(write=False):
    DATA.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(DATA / "universaldl.db", timeout=20)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA foreign_keys=ON")
        if write:
            connection.execute("BEGIN IMMEDIATE")
        yield connection
        connection.commit()
    except BaseException:
        connection.rollback()
        raise
    finally:
        connection.close()


def init():
    with connect() as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(SCHEMA)


def settings():
    with connect() as conn:
        return DEFAULTS | {r[0]: json.loads(r[1]) for r in conn.execute("SELECT key,value FROM settings") if r[0] in DEFAULTS}


def save_settings(values):
    with connect(True) as conn:
        conn.executemany("INSERT OR REPLACE INTO settings VALUES (?,?)", [(k, json.dumps(v)) for k, v in values.items()])


def submit(url, options):
    source_key = hashlib.sha256(url.encode()).hexdigest()
    job = uuid.uuid4().hex
    now = time.time()
    with connect(True) as conn:
        if options.get("mode") == "auto":
            found = conn.execute(
                """SELECT id FROM jobs WHERE source_key=? AND options=?
                   AND state NOT IN ('failed','cancelled','analyzed')
                   AND (state!='completed' OR final_path IS NOT NULL) ORDER BY created DESC LIMIT 1""",
                (source_key, json.dumps(options, sort_keys=True)),
            ).fetchone()
            if found:
                return found["id"], True
        conn.execute("INSERT INTO jobs(id,url,source_key,state,options,created,updated) VALUES(?,?,?,'queued',?,?,?)",
                     (job, url, source_key, json.dumps(options, sort_keys=True), now, now))
    return job, False


def claim(storage_available):
    with connect(True) as conn:
        row = conn.execute(
            """SELECT * FROM jobs WHERE next_run<=? AND
            (state IN ('queued','waiting_storage')) AND
            (? OR (state='queued' AND json_extract(options,'$.mode') IN ('analyze','manual')))
            ORDER BY priority DESC,created LIMIT 1""", (time.time(), storage_available)).fetchone()
        if row:
            conn.execute("UPDATE jobs SET state='fetching',updated=?,attempt=attempt+1 WHERE id=?", (time.time(), row["id"]))
            return dict(row) | {"attempt": row["attempt"] + 1}


def defer_storage(message):
    with connect(True) as conn:
        conn.execute("""UPDATE jobs SET state='waiting_storage',error=?,updated=?
                     WHERE state='queued' AND json_extract(options,'$.mode')='auto'""", (message, time.time()))


def recover():
    states = ",".join("?" for _ in ACTIVE)
    with connect(True) as conn:
        conn.execute(f"""UPDATE jobs SET state=CASE command WHEN 'cancel' THEN 'cancelled'
                     WHEN 'pause' THEN 'paused' ELSE 'queued' END, command=NULL,
                     error='Recovered after worker restart',updated=? WHERE state IN ({states})""", (time.time(), *ACTIVE))


def get(job):
    with connect() as conn:
        row = conn.execute("SELECT * FROM jobs WHERE id=?", (job,)).fetchone()
        return dict(row) if row else None


MUTABLE = {"state", "next_run", "engine", "progress", "speed", "eta", "size", "title",
           "error", "candidates", "selected", "final_path", "planned_path", "fingerprint", "metadata", "command", "attempt"}


def update(job, **values):
    if not values or set(values) - MUTABLE:
        raise ValueError("Invalid job update")
    columns = ",".join(f"{name}=?" for name in values)
    with connect(True) as conn:
        conn.execute(f"UPDATE jobs SET {columns},updated=? WHERE id=?", (*values.values(), time.time(), job))


def event(job, stage, message):
    with connect(True) as conn:
        conn.execute("INSERT INTO events(job,time,stage,message) VALUES(?,?,?,?)", (job, time.time(), stage, message[:600]))
        conn.execute("DELETE FROM events WHERE job=? AND seq < COALESCE((SELECT seq FROM events WHERE job=? ORDER BY seq DESC LIMIT 1 OFFSET 249),0)", (job, job))


def runtime(key, value):
    with connect(True) as conn:
        conn.execute("INSERT OR REPLACE INTO runtime VALUES(?,?)", (key, json.dumps(value)))
