"""Local same-origin server for the Vue application and its streaming API."""

import asyncio
from uuid import uuid4
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, StrictInt
from starlette.middleware.trustedhost import TrustedHostMiddleware

from contextlib import asynccontextmanager
from .runs import Run
from . import model
from . import agent, answers, interactions, profile, search
from .config import ROOT, public_config, setting
from .store import Store, message, view


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class New(Input):
    name: str = Field(min_length=1, max_length=100)


class Action(Input):
    kind: Literal[
        "confirm",
        "reject",
        "select",
        "skip",
        "none",
        "private",
        "na",
        "custom",
        "edit",
        "address",
        "later",
    ]
    expected_revision: int = Field(strict=True, ge=1)
    message_id: str = Field(min_length=1, max_length=64)
    fact_ids: list[str] = Field(default_factory=list, max_length=40)
    indices: list[StrictInt] = Field(default_factory=list, max_length=16)


class Turn(Input):
    text: str = Field(default="", max_length=16000)
    initial: bool = False
    request_id: str | None = Field(default=None, pattern=r"^[a-zA-Z0-9_-]{8,80}$")
    edit_revision: int | None = Field(default=None, ge=1)
    action: Action | None = None


class Edit(Input):
    expected_revision: int = Field(strict=True, ge=1)
    operations: list[dict] = Field(min_length=1, max_length=40)


def create_app(path: Path | None = None):
    @asynccontextmanager
    async def lifespan(app):
        yield
        tasks = [j.task for j in runs.values() if j.status == "running"]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await model.close()

    app = FastAPI(lifespan=lifespan, title="Brand Agent", version="1.1")
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "testserver"])
    app.state.store = store = Store(path or ROOT / setting("BRAND_DB", "data/brands.sqlite3"))
    running = set()
    runs: dict[str, Run] = {}

    @app.middleware("http")
    async def local_only(request: Request, call_next):
        origin = request.headers.get("origin")
        allowed = {
            f"{request.url.scheme}://{request.headers.get('host')}",
            "http://localhost:5173",
            "http://127.0.0.1:5173",
        }
        if request.method != "GET" and origin and origin not in allowed:
            return JSONResponse({"detail": "请在本地应用页面操作"}, 403)
        response = await call_next(request)
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(ValueError)
    async def invalid(_, exc):
        return JSONResponse({"detail": str(exc)}, 409 if isinstance(exc, profile.ConflictError) else 422)

    @app.exception_handler(LookupError)
    async def missing(_, exc):
        return JSONResponse({"detail": "找不到这份档案"}, 404)

    @app.get("/api/config")
    async def config():
        public = public_config()
        public.pop("limits", None)
        return public

    @app.get("/api/sessions")
    async def sessions():
        return store.list()

    @app.post("/api/sessions", status_code=201)
    async def create(body: New):
        return store.create(body.name)

    @app.post("/api/sessions/{sid}/places")
    async def places(sid: str, body: New):
        if sid in running:
            raise HTTPException(409, "请等助手回复后再查询。")
        state = store.read(sid)
        for previous in reversed(state["searches"]):
            if (
                previous["kind"] == "poi"
                and previous["query"] == body.name
                and previous["status"] == "success"
                and not previous.get("city")
                and all(x["id"] not in state.get("rejected_sources", []) for x in previous["sources"])
            ):
                return {"session": view(state), "result": previous}
        running.add(sid)
        try:
            if not agent._reserve(store, sid, "poi"):
                raise HTTPException(429, "地图现在比较忙，可稍后重试或直接输入地址。")
            result = await search.search("poi", body.name, brand=state["messages"][0]["text"], manual=True)
            with store.edit(sid, "address.lookup") as state:
                state["searches"].append(result)
            return {"session": view(state), "result": result}
        finally:
            running.discard(sid)

    @app.delete("/api/sessions/{sid}")
    async def delete(sid: str):
        if sid in running:
            raise HTTPException(409, "助手正在回复，请等本轮结束再删除。")
        store.delete(sid)
        runs.pop(sid, None)
        return {"deleted": sid}

    @app.get("/api/sessions/{sid}")
    async def read(sid: str):
        result = view(store.read(sid))
        job = runs.get(sid)
        if job and job.status == "running":
            result["active_run"] = job.id
        elif job:
            result["last_run"] = {"id": job.id, "state": job.status}
        return result

    @app.get("/api/sessions/{sid}/export")
    async def export(sid: str):
        return profile.export_profile(store.read(sid)["profile"])

    @app.patch("/api/sessions/{sid}/profile")
    async def manual(sid: str, body: Edit):
        with store.edit(sid, "manual") as s:
            p = s["profile"]
            before = {f["id"]: (f["field"], f["value"], f["scope"], f["status"]) for f in p["facts"]}
            profile.apply(p, body.operations, body.expected_revision)
            after = {f["id"]: (f["field"], f["value"], f["scope"], f["status"]) for f in p["facts"]}
            s.setdefault("edits", []).append(
                dict(
                    revision=p["revision"],
                    old=[v for k, v in before.items() if k not in after],
                    new=[v for k, v in after.items() if k not in before],
                    no_address=p["no_address"],
                )
            )
            last = s["messages"][-1]
            if last.get("mode") or last.get("review") or last.get("source_ids"):
                last["superseded"] = True
        return view(s)

    @app.post("/api/sessions/{sid}/messages")
    async def submit(sid: str, body: Turn):
        rid = body.request_id or uuid4().hex
        current = runs.get(sid)
        if current and current.id == rid:
            if not current.events and current.status != "running":
                raise HTTPException(409, "本轮已结束，请查看已保存的对话")
            return current.subscribe()
        if sid in running:
            raise HTTPException(409, "助手正在回复，请稍后再发送")
        with store.edit(sid, "turn", initial=body.initial) as s:
            if any(m.get("request_id") == rid for m in s["messages"]):
                raise HTTPException(409, "这条消息已接收，请查看对话记录")
            changed = []
            if body.edit_revision is not None:
                if any(m.get("edit_revision") == body.edit_revision for m in s["messages"]):
                    raise HTTPException(409, "已根据本次编辑更新对话")
                if (
                    body.text
                    or body.action
                    or body.initial
                    or s["profile"]["revision"] != body.edit_revision
                ):
                    raise HTTPException(409, "请按最新档案继续")
                if not s.get("edits") or s["edits"][-1]["revision"] != body.edit_revision:
                    raise HTTPException(409, "没有本次手动修改")
                user = message("user", "我刚在左侧手动修改了资料，请按最新档案接着聊。")
                user.update(
                    action="manual", edit_revision=body.edit_revision, reply_to=s["messages"][-1]["id"]
                )
                s["messages"].append(user)
            elif body.initial:
                if body.text or body.action or s["started"]:
                    raise HTTPException(409, "当前档案已创建，请直接继续对话")
                user = s["messages"][0]
            else:
                if not body.text and not body.action:
                    raise HTTPException(422, "请输入消息")
                user, changed = interactions.respond(
                    s, body.text, body.action.model_dump() if body.action else None
                )
                s["messages"].append(user)
                answers.begin(s, user)
            if s.get("last_run", {}).get("state") in ("failed", "cancelled") and not body.initial:
                user["previous_state"] = s["last_run"]["state"]
            user["request_id"] = rid
            s["started"] = True
        running.add(sid)
        runs[sid] = job = Run(rid)
        job.task = asyncio.create_task(
            job.produce(store, sid, user, body.initial, changed, running), name=f"brand:{rid}"
        )
        return job.subscribe()

    @app.get("/api/sessions/{sid}/runs/{rid}")
    async def follow(sid: str, rid: str, after: int = 0):
        job = runs.get(sid)
        if not job or job.id != rid or (not job.events and job.status != "running"):
            raise HTTPException(404, "本轮已结束，请查看已保存的对话")
        if not 0 <= after <= len(job.events):
            raise HTTPException(422, "事件序号无效")
        return job.subscribe(after)

    @app.post("/api/sessions/{sid}/runs/{rid}/stop")
    async def stop_turn(sid: str, rid: str):
        job = runs.get(sid)
        if not job or job.id != rid:
            raise HTTPException(404, "找不到本轮")
        if job.status == "running" and not job.stop_requested:
            job.stop_requested = True
            # Scheduling cancellation lets even a not-yet-started job enter its cleanup block.
            asyncio.get_running_loop().call_soon(job.task.cancel)
        return {"id": rid, "state": job.status}

    app.mount("/", StaticFiles(directory=ROOT / "frontend" / "dist", html=True, check_dir=False), name="ui")
    return app


app = create_app()
