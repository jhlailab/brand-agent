"""Small local snapshots. Never hold a SQLite transaction across a network await."""

import re
import json
import sqlite3
from contextlib import closing, contextmanager
from datetime import timedelta, datetime, timezone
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


def merchant_text(text):
    if re.search(
        r"这次回答还没有写进档案|有些内容和原话或现有资料对不上|有些内容和原话或已有资料对不上|这条信息还未通过核实|可以请我重新整理|暂时无法展示，可以请我",
        text,
    ):
        return "当时有些细节没能核实，原来的记录已保留。"

    text = re.sub(
        r"(?m)^.*(?:额度|调用上限|模型调用|调用模型|还可调用|剩余.*次|还可使用.{0,8}次|必填.{0,6}项|工具调用失败|本轮剩余).*$",
        "",
        text,
    )
    text = re.sub(r"(?:这次回答还没有写进档案。|本轮没有写入新的资料。|自动采集已达上限[^。]*。)", "", text)
    text = re.sub(
        r"(?:剩余网页检索|还可调用模型|还可调用对话模型|追加额度|本轮已达调用上限|这次回答还没有写进档案。|还需补充\d+项必填)[^\n。]*[。]?",
        "",
        text,
    )
    text = re.sub(
        r"(?m)^.*(?:还剩.{0,12}次|上限已达|还能调用|剩余(?:网页|地图|模型)|调用次数|按量计费|必填项|请补充所属行业；|仍可手动编辑|这次回答还没有写进档案|本轮已达调用上限).*$",
        "",
        text,
    )
    text = re.sub(
        r"(?m)^[^\n]*(?:还可调用|调用模型|追加额度|按量计费|必填完成|已达调用上限|剩余网页|还可使用模型|还差.{0,5}项必填|模型.{0,10}次(?:、|，|。|$)|未写入的信息|还没有写进档案)[^\n]*$",
        "",
        text,
    )
    return text.strip() or "资料已保留，可以继续聊天。"


def view(state):
    p = state["profile"]
    result = profile.export_profile(p)
    return {
        **{k: state[k] for k in ("id", "updated_at", "searches", "usage")},
        "messages": [
            {**m, "text": merchant_text(m["text"])} if m["role"] == "assistant" else m
            for m in state["messages"]
            if not m["text"].startswith("已同意追加额度")
        ],
        **{k: p[k] for k in ("revision", "facts", "no_address")},
        "name": result["payload"]["name"] or "未命名品牌",
        "export": result,
        "paused": state.get("stopped", False),
        "last_run": state.get("last_run"),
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

    def delete(self, sid):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("DELETE FROM sessions WHERE id=?", (sid,)).rowcount:
                raise LookupError(sid)
            db.execute("DELETE FROM actions WHERE session_id=?", (sid,))

    def recent_requests(self, sid, key):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute(
                """SELECT count(*) FROM actions WHERE session_id=? AND event='request'
                AND at>=? AND json_extract(detail,'$.kind')=?""",
                (sid, (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(), key),
            ).fetchone()[0]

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
