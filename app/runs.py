"""One producer per local conversation. Reading a stream never owns the producer."""

import asyncio
from contextvars import ContextVar
from time import monotonic

from fastapi.responses import StreamingResponse

from .store import encode, view


trace = ContextVar("brand_timing", default=None)


def record(bucket, duration, first=None):
    info = trace.get()
    if info is None:
        return
    info[bucket + "_seconds"] = round(info[bucket + "_seconds"] + duration, 3)
    info[bucket + "_calls"] += 1
    if first is not None and info.get("first_model_text") is None:
        info["first_model_text"] = first


class Run:
    def __init__(self, rid):
        self.id = rid
        self.events = []
        self.ready = asyncio.Event()
        self.status = "running"
        self.task = None
        self.stop_requested = False

    def publish(self, event, data):
        number = len(self.events) + 1
        self.events.append(f"id: {number}\nevent: {event}\ndata: {encode(data)}\n\n")
        self.ready.set()

    def _release(self):
        self.events = []

    def subscribe(self, after=0):
        backlog = self.events

        async def feed():
            index = after
            while True:
                while index < len(backlog):
                    yield backlog[index]
                    index += 1
                if self.status != "running":
                    return
                self.ready.clear()
                try:
                    await asyncio.wait_for(self.ready.wait(), 10)
                except TimeoutError:
                    yield ": keepalive\n\n"

        return StreamingResponse(
            feed(), media_type="text/event-stream", headers={"X-Accel-Buffering": "no", "X-Run-ID": self.id}
        )

    async def produce(self, store, sid, user, initial, changed, running):
        from . import agent

        timing = dict(model_calls=0, model_seconds=0.0, tool_calls=0, tool_seconds=0.0)
        token = trace.set(timing)
        start = monotonic()
        first = None
        state = "failed"
        error = None
        try:
            self.publish("run.started", {"id": self.id})
            if changed:
                self.publish("profile.updated", dict(session=view(store.read(sid)), changed_fields=changed))
            async for event, data in agent.run(store, sid, user, initial):
                if event == "assistant.delta" and first is None:
                    first = round(monotonic() - start, 3)
                if event == "turn.completed":
                    last = data["session"]["messages"][-1]
                    state = (
                        "failed"
                        if last.get("interrupted")
                        else (
                            "waiting"
                            if last.get("mode") or last.get("review") or last.get("source_ids")
                            else "completed"
                        )
                    )
                    data["state"] = state
                    data["session"]["last_run"] = {"id": self.id, "state": state}
                    data["session"].pop("active_run", None)
                self.publish(event, data)
        except asyncio.CancelledError:
            state = "cancelled"
            self.publish("error", {"state": state, "message": "本轮已停止，已保存的内容会保留。"})
        except Exception as exc:
            error = type(exc).__name__
            self.publish("error", {"state": "failed", "message": "本轮未能完成，输入已保留。可以接着聊。"})
        finally:
            trace.reset(token)
            self.status = state
            self.ready.set()
            running.discard(sid)
            # A completed run can be read from SQLite after the reconnect grace period.
            asyncio.get_running_loop().call_later(120, self._release)
            with store.edit(
                sid,
                "run.finished",
                run_id=self.id,
                seconds=round(monotonic() - start, 3),
                first_delta=first,
                state=state,
                error=error,
                **timing,
            ) as s:
                s["last_run"] = {"id": self.id, "state": state}
