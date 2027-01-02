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


def _internal_payload(obj):
    if isinstance(obj, list):
        return bool(obj) and all(_internal_payload(v) for v in obj)
    if not isinstance(obj, dict):
        return False
    if set(obj) == {"id"}:
        return isinstance(obj["id"], str) and bool(
            re.fullmatch(r"[a-fA-F0-9]{16,64}|(?:call_|fact_)[\w-]+", obj["id"])
        )
    return bool(
        {"tool_calls", "tool_call_id", "expected_revision", "function_call"} & obj.keys()
        or ("function" in obj and isinstance(obj["function"], dict) and "arguments" in obj["function"])
        or ("arguments" in obj and "name" in obj)
        or ("op" in obj and "id" in obj)
        or (
            "operations" in obj
            and isinstance(obj["operations"], list)
            and any(isinstance(v, dict) and "op" in v for v in obj["operations"])
        )
    )


def _clean_block(match):
    try:
        if _internal_payload(json.loads(match.group(1))):
            return ""
    except ValueError:
        pass
    return match.group(0)


def public_content(text):
    """Only remove standalone protocol fragments. Keep inline examples in merchant prose."""
    decoder = json.JSONDecoder()
    # Restrict inspection to whole blocks and trailing protocol objects. Inline API
    # examples remain part of the explanation; JSON keys alone are not keywords.
    text = re.sub(r"(?ms)^`{3}(?:json)?[ \t]*\n(.*?)^`{3}[ \t]*$", _clean_block, text)
    chunks = []
    cursor = 0
    for start in re.finditer(r"[\[{]", text):
        i = start.start()
        if i < cursor:
            continue
        try:
            obj, end = decoder.raw_decode(text, i)
        except ValueError:
            continue
        before = text[cursor:i]
        after = text[end:]
        standalone = not before.rsplit("\n", 1)[-1].strip() and not after.split("\n", 1)[0].strip()
        tail = not after.strip() and (
            not before or before.rstrip().endswith(("。", "！", "？", ".", "!", "?"))
        )
        if (standalone or tail) and _internal_payload(obj):
            chunks.append(before)
            cursor = end
    chunks.append(text[cursor:])
    return "".join(chunks).strip()


def merchant_text(text):
    text = public_content(text)
    if not text:
        return ""
    if re.search(
        r"这次回答还没有写进档案|有些内容和原话或现有资料对不上|有些内容和原话或已有资料对不上|这条信息还未通过核实|可以请我重新整理|暂时无法展示，可以请我",
        text,
    ):
        return "当时有些细节没能核实，原来的记录已保留。"

    text = re.sub(
        r"(?m)^.*(?:助手额度|采集额度|本轮调用上限|本轮模型调用|调用模型还剩|还可调用工具|剩余检索.*次|还可使用.{0,8}次|必填.{0,6}项|工具调用失败|本轮剩余).*$",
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
        r"(?m)^.*(?:还剩.{0,12}次|上限已达|还能调用|剩余(?:网页|地图|模型)|调用次数|助手按量计费|必填项|请补充所属行业；|仍可手动编辑|这次回答还没有写进档案|本轮已达调用上限).*$",
        "",
        text,
    )
    text = re.sub(
        r"(?m)^[^\n]*(?:还可调用|调用模型|追加额度|助手按量计费|必填完成|已达调用上限|剩余网页|还可使用模型|还差.{0,5}项必填|模型.{0,10}次(?:、|，|。|$)|未写入的信息|还没有写进档案)[^\n]*$",
        "",
        text,
    )
    return text.strip() or "资料已保留，可以继续聊天。"


def _assistant_text(m):
    text = merchant_text(m["text"])
    if m.get("mode") and not m.get("card_question") and sum(text.count(q) for q in "？?") > 1:
        lines = text.splitlines()
        # Old histories may contain a complete draft paragraph before the actual card.
        if len(lines) > 1 and any(c in lines[-1] for c in "？?"):
            text = (
                "\n".join(line for line in lines[:-1] if not any(c in line for c in "？?"))
                + "\n"
                + lines[-1]
            )
    return text.strip()


def view(state):
    p = state["profile"]
    result = profile.export_profile(p)
    return {
        **{k: state[k] for k in ("id", "updated_at", "searches", "usage")},
        "messages": [
            {**m, "text": _assistant_text(m)} if m["role"] == "assistant" else m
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
