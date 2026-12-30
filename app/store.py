"""Small local snapshots. Never hold a SQLite transaction across a network await."""

import json
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from . import profile


def now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def uid():
    return uuid4().hex[:16]


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def message(role, text, options=None):
    return dict(id=uid(), role=role, text=text, at=now(), options=options or [])


def view(state):
    p = state["profile"]
    result = profile.export_profile(p)
    return {
        **{k: state[k] for k in ("id", "updated_at", "messages", "searches", "usage")},
        **{k: p[k] for k in ("revision", "facts", "no_address")},
        "name": result["payload"]["name"] or "未命名品牌",
        "export": result,
        "paused": state.get("stopped", False),
        "extra": state.get("extra", {}),
    }


class Store:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(path)) as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS sessions (
                    id TEXT PRIMARY KEY, updated_at TEXT, name TEXT, compatible INTEGER, body TEXT
                );
                CREATE TABLE IF NOT EXISTS actions (
                    seq INTEGER PRIMARY KEY, session_id TEXT, at TEXT, event TEXT, detail TEXT
                );
                CREATE INDEX IF NOT EXISTS by_session ON actions(session_id, seq);
            """)

    def list(self):
        with closing(sqlite3.connect(self.path)) as db:
            return [
                dict(id=i, updated_at=t, name=n, compatible=bool(c))
                for i, t, n, c in db.execute(
                    "SELECT id,updated_at,name,compatible FROM sessions ORDER BY updated_at DESC,rowid DESC"
                )
            ]

    def create(self, name):
        s = dict(
            id=uid(),
            profile=profile.new_profile(name),
            updated_at=now(),
            messages=[message("user", name)],
            searches=[],
            started=False,
            usage=dict(model=0, web=0, poi=0, input=0, cached=0, output=0),
            optional_asked=False,
            stopped=False,
        )
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                "INSERT INTO sessions VALUES (?,?,?,?,?)",
                (s["id"], s["updated_at"], name, False, encode(s)),
            )
        return view(s)

    @staticmethod
    def _read(db, sid):
        row = db.execute("SELECT body FROM sessions WHERE id=?", (sid,)).fetchone()
        if not row:
            raise LookupError("找不到这份品牌档案")
        return json.loads(row[0])

    def read(self, sid):
        with closing(sqlite3.connect(self.path)) as db:
            return self._read(db, sid)

    @contextmanager
    def edit(self, sid, event, **detail):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            s = self._read(db, sid)
            before = s["profile"]["revision"]
            yield s
            s["updated_at"] = now()
            data = view(s)
            db.execute(
                "UPDATE sessions SET updated_at=?,name=?,compatible=?,body=? WHERE id=?",
                (s["updated_at"], data["name"], data["export"]["compatible"], encode(s), sid),
            )
            detail["revision"] = data["revision"]
            if before != data["revision"]:
                detail["facts"] = data["facts"]
                detail["no_address"] = data["no_address"]
            db.execute(
                "INSERT INTO actions (session_id,at,event,detail) VALUES (?,?,?,?)",
                (sid, s["updated_at"], event, encode(detail)),
            )

    def log(self, sid):
        with closing(sqlite3.connect(self.path)) as db:
            return [
                dict(at=t, event=e, **json.loads(d))
                for t, e, d in db.execute(
                    "SELECT at,event,detail FROM actions WHERE session_id=? ORDER BY seq", (sid,)
                )
            ]
