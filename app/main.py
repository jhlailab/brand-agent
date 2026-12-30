"""Local same-origin server for the Vue application and its streaming API."""

import asyncio
import logging
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, StrictInt
from starlette.middleware.trustedhost import TrustedHostMiddleware

from . import agent, interactions, profile, search
from .config import ROOT, public_config, setting
from .store import Store, encode, view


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
    action: Action | None = None


class Edit(Input):
    expected_revision: int = Field(strict=True, ge=1)
    operations: list[dict] = Field(min_length=1, max_length=40)


def create_app(path: Path | None = None):
    app = FastAPI(title="Brand Agent", version="1.1")
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "testserver"])
    app.state.store = store = Store(path or ROOT / setting("BRAND_DB", "data/brands.sqlite3"))
    running = set()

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
        return {"deleted": sid}

    @app.get("/api/sessions/{sid}")
    async def read(sid: str):
        return view(store.read(sid))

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
            s["edits"] = s["edits"][-12:]
        return view(s)

    @app.post("/api/sessions/{sid}/messages")
    async def submit(sid: str, body: Turn):
        if sid in running:
            raise HTTPException(409, "助手正在回复，请稍后再发送")
        with store.edit(sid, "turn", initial=body.initial) as s:
            changed = []
            if body.initial:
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
            s["started"] = True
        running.add(sid)

        async def events():
            try:
                if changed:
                    update = dict(session=view(s), changed_fields=changed)
                    yield f"event: profile.updated\ndata: {encode(update)}\n\n"
                async for event, data in agent.run(store, sid, user, body.initial):
                    yield f"event: {event}\ndata: {encode(data)}\n\n"
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logging.error("会话 %s 本轮中断 (%s)", sid, type(exc).__name__)
                detail = {"message": "本轮处理失败。已保存的内容仍在，请重新打开档案。"}
                yield f"event: error\ndata: {encode(detail)}\n\n"
            finally:
                running.discard(sid)

        return StreamingResponse(
            events(), media_type="text/event-stream", headers={"X-Accel-Buffering": "no"}
        )

    app.mount("/", StaticFiles(directory=ROOT / "frontend" / "dist", html=True, check_dir=False), name="ui")
    return app


app = create_app()
