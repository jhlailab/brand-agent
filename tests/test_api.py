"""Exercise the browser's HTTP + SSE path with only the outbound I/O replaced."""

import asyncio
import json
from copy import deepcopy
from types import SimpleNamespace

import httpx
import pytest

from app import model, search
from app.profile import FIELDS

BRAND = "晴田园艺"
BASE = "/api/sessions"
TOKENS = {"prompt_tokens": 25, "completion_tokens": 8, "prompt_tokens_details": {"cached_tokens": 4}}


def add(field, value, **extra):
    return {"op": "add", "field": field, "value": value, **extra}


def call(name, /, **args):
    return {
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)},
    }


def patch(revision, *ops):
    return [call("apply_profile_patch", expected_revision=revision, operations=list(ops))]


def client(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver")


@pytest.fixture
async def api(tmp_path, monkeypatch):
    # app.main constructs its default application on import. Redirect even that DB into the test sandbox.
    db = tmp_path / "test.sqlite3"
    monkeypatch.setenv("BRAND_DB", str(db))
    monkeypatch.setenv("LLM_API_KEY", "offline-model-key")
    monkeypatch.setenv("LLM_BASE_URL", "https://offline.invalid")
    monkeypatch.setenv("LLM_MODEL", "fake-tools")
    for key in ("MAX_MODEL_CALLS", "MAX_TURN_CALLS", "MAX_WEB_SEARCHES", "MAX_POI_SEARCHES"):
        monkeypatch.delenv(key, raising=False)

    async def offline(*args, **kwargs):
        pytest.fail("An offline API test attempted an outbound connection")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", offline)
    from app.main import create_app

    app = create_app(db)
    fake = SimpleNamespace(
        script=[], prompts=[], lookups=[], results={}, app=app, factory=create_app, db=db
    )

    async def stream(messages, tools):
        fake.prompts.append(deepcopy(messages))
        assert fake.script, "unexpected model call"
        step = fake.script.pop(0)
        if callable(step):
            step = await step()
        if isinstance(step, Exception):
            raise step
        reply = {"role": "assistant", "content": None}
        if isinstance(step, str):
            reply["content"] = step
            for pos in range(0, len(step), 5):
                yield "text", step[pos : pos + 5]
        else:
            reply["tool_calls"] = [{**item, "id": f"tool-{i}"} for i, item in enumerate(step)]
        yield "reply", (reply, TOKENS)

    async def lookup(kind, query, city="", *, brand=""):
        fake.lookups.append((kind, query, city, brand))
        # Both initial calls must have started before either response is available.
        await asyncio.sleep(0)
        if len(fake.lookups) == 1 and query == BRAND:
            pytest.fail("initial searches ran sequentially")
        return {
            "kind": kind,
            "query": query,
            "city": city,
            "provider": "offline",
            "status": "empty",
            "message": "无匹配",
            "sources": [],
            **fake.results.get(kind, {}),
        }

    monkeypatch.setattr(model, "stream", stream)
    monkeypatch.setattr(search, "search", lookup)
    async with client(app) as http:
        fake.http = http
        initial = await http.post(BASE, json={"name": f" {BRAND} "})
        assert initial.status_code == 201
        fake.start = initial.json()
        fake.path = f"{BASE}/{fake.start['id']}"
        yield fake
        assert not fake.script, "model did not reach a scripted step"


async def manual(api, revision, *ops, status=200):
    response = await api.http.patch(
        api.path + "/profile", json={"operations": ops, "expected_revision": revision}
    )
    assert response.status_code == status, response.text
    return response.json()


async def turn(api, text=None):
    data = {"initial": True} if text is None else {"text": text}
    response = await api.http.post(api.path + "/messages", json=data)
    assert response.status_code == 200 and response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["cache-control"] == "no-store"
    events = []
    for frame in response.text.strip().split("\n\n"):
        event, body = frame.split("\n")
        events.append((event.removeprefix("event: "), json.loads(body.removeprefix("data: "))))
    assert events[-1][0] == "turn.completed", events[-1]
    session = events[-1][1]["session"]
    prose = "".join(body["text"] for kind, body in events if kind == "assistant.delta")
    assert prose.strip() == session["messages"][-1]["text"]
    assert session == (await api.http.get(api.path)).json()
    return SimpleNamespace(
        session=session,
        reply=session["messages"][-1],
        events=events,
        types=[e[0] for e in events],
        text=prose,
    )


async def test_name_entry_validation_local_access_and_rollback(api):
    assert api.start["name"] == BRAND and api.start["revision"] == 1
    assert len(api.start["facts"]) == 1 and not api.start["export"]["compatible"]
    config = await api.http.get("/api/config")
    assert "offline-model-key" not in config.text
    assert config.json()["limits"] == {"model": 20, "turn": 4, "web": 3, "poi": 2}
    for data in ({}, {"name": " "}, {"name": "名" * 101}, {"name": BRAND, "industry": "花卉"}):
        assert (await api.http.post(BASE, json=data)).status_code == 422
    assert (await api.http.get(BASE + "/missing")).status_code == 404
    assert (
        await api.http.post(BASE, json={"name": BRAND}, headers={"Origin": "https://unrelated.example"})
    ).status_code == 403
    assert (await api.http.post(api.path + "/messages", json={"text": "  "})).status_code == 422
    await manual(api, 1, add("industry", "花卉"), add("unknown", "拒绝整批"), status=422)
    assert (await api.http.get(api.path)).json() == api.start
    current = await manual(api, 1, add("industry", "园林设计"))
    await manual(api, 1, add("main_products", "绿植"), status=409)
    assert current == (await api.http.get(api.path)).json()


async def test_search_candidates_same_source_review_export_and_reopen(api):
    api.results.update(
        poi={"status": "error", "message": "地图连接失败"},
        web={
            "status": "success",
            "message": "有网页候选",
            "sources": [
                {
                    "id": "page1",
                    "kind": "web",
                    "title": BRAND,
                    "subject": BRAND,
                    "has_body": True,
                    "url": "https://shop.example/about",
                    "at": "2026-01-02T00:00:00+00:00",
                    "content": "晴田园艺，主营盆栽、花盆，支持上门服务。",
                }
            ],
        },
    )
    api.script.extend(
        [
            patch(
                1,
                *(
                    add(field, value, source="web", source_id="page1", quote=value)
                    for field, value in (
                        ("main_products", "盆栽"),
                        ("main_products", "花盆"),
                        ("brand_features", "上门服务"),
                    )
                ),
            ),
            "有三项资料需要你核实。\n选项：我来核对|稍后再说",
        ]
    )
    result = await turn(api)
    assert sorted(api.lookups) == [("poi", BRAND, "", BRAND), ("web", BRAND, "", BRAND)]
    assert result.types.count("search.completed") == 2
    assert result.types.index("profile.updated") < result.types.index("assistant.delta")
    assert result.reply["options"] == ["我来核对", "稍后再说"]
    assert not result.session["export"]["payload"]["main_products"]
    assert result.session["usage"] == {
        "model": 2,
        "web": 1,
        "poi": 1,
        "input": 50,
        "cached": 8,
        "output": 16,
    }
    pending = [f for f in result.session["facts"] if f["status"] == "pending"]
    assert len(pending) == 3 and pending[-1]["sensitive"]
    ops = [{"op": "confirm", "id": f["id"]} for f in pending]
    await manual(api, 2, *ops, status=422)
    reviewed = await manual(api, 2, *ops[:2])
    assert reviewed["export"]["payload"]["main_products"] == "盆栽、花盆"
    assert not reviewed["export"]["payload"]["brand_features"]
    final = await manual(api, 3, ops[-1])
    async with client(api.factory(api.db)) as reopened:
        assert (await reopened.get(api.path)).json() == final
        assert (await reopened.get(BASE)).json()[0]["id"] == final["id"]
        export = (await reopened.get(api.path + "/export")).json()
        assert export == final["export"] and set(export["payload"]) == set(FIELDS)
        assert not export["compatible"] and "brand_features" in export["missing_required"]
        assert (await reopened.post(api.path + "/messages", json={"initial": True})).status_code == 409


async def test_cross_field_update_committed_before_next_model_call(api):
    async def check_database():
        partial = (await api.http.get(api.path)).json()
        assert partial["revision"] == 2
        assert partial["messages"][-1]["role"] == "user"
        assert partial["export"]["payload"]["target_customers"] == "办公室白领"
        return "已记下这两项。"

    api.script.extend(
        [
            "可以介绍一下业务。",
            patch(1, add("main_products", "桌面绿植"), add("target_customers", "办公室白领")),
            check_database,
        ]
    )
    await turn(api)
    result = await turn(api, "主要卖桌面绿植，顾客通常是办公室白领。")
    [change] = [body for kind, body in result.events if kind == "profile.updated"]
    assert set(change["changed_fields"]) == {"main_products", "target_customers"}
    for fact in result.session["facts"][1:]:
        assert fact["status"] == "confirmed"
        assert fact["evidence"]["message_id"] == result.session["messages"][-2]["id"]
    assert api.prompts[-1][-1]["role"] == "tool"


async def test_manual_edit_during_inflight_tool_decision_wins(api):
    waiting, resume = asyncio.Event(), asyncio.Event()

    async def delayed():
        waiting.set()
        await resume.wait()
        return patch(1, add("industry", "园林设计"))

    api.script.extend(["欢迎补充经营信息。", delayed, "以你的修改为准。"])
    await turn(api)
    task = asyncio.create_task(turn(api, "行业是园林设计。"))
    try:
        await asyncio.wait_for(waiting.wait(), timeout=3)
        assert (await api.http.post(api.path + "/messages", json={"text": "重入"})).status_code == 409
        changed = await manual(api, 1, add("industry", "绿植租赁"))
    finally:
        resume.set()
    result = await asyncio.wait_for(task, timeout=3)
    assert result.session["facts"] == changed["facts"]
    assert "profile.updated" not in result.types
    assert "绿植租赁" in str(api.prompts[-1])
    assert result.session["usage"]["model"] == 3


async def test_limits_apply_across_turns_and_both_search_tools(api, monkeypatch):
    monkeypatch.setenv("MAX_MODEL_CALLS", "5")
    api.script.extend(
        [
            [
                call("web_search", query=BRAND + " 官网"),
                call("web_search", query=BRAND + " 产品"),
                call("web_search", query=BRAND + " 额外"),
                call("search_poi", name=BRAND, city="上海"),
                call("search_poi", name=BRAND, city="北京"),
            ],
            *[[call("get_brand_profile")] for _ in range(3)],
            patch(1, add("main_products", "绿植")),
        ]
    )
    first = await turn(api)
    counts = first.session["usage"]
    assert (counts["model"], counts["web"], counts["poi"]) == (4, 3, 2)
    assert len(api.lookups) == 5 and "草稿" in first.text
    final = await turn(api, "卖绿植")
    assert "上限" in final.text and final.session["usage"]["model"] == 5
    assert final.session["export"]["payload"]["main_products"] == "绿植"
    next_turn = await turn(api, "还想补充")
    assert next_turn.session["usage"] == final.session["usage"] and "手动" in next_turn.text
    edited = await manual(api, 2, add("industry", "花卉"))
    assert edited["revision"] == 3 and len(api.prompts) == 5


async def test_compatible_asks_at_most_once_then_keeps_accepting_facts(api):
    await manual(
        api,
        1,
        add("industry", "园艺"),
        add("company_address", "青竹路3号"),
        add("main_products", "盆栽"),
        add("brand_features", "自主育苗"),
        add("brand_features", "手工换盆"),
    )
    api.script.extend(
        [
            "客户一般是什么人？\n选项：上班族|学生",
            patch(2, add("target_customers", "上班族")),
            "还想问问客单价？\n选项：不确定|其他",
        ]
    )
    first = await turn(api)
    assert first.session["export"]["compatible"] and first.reply["options"]
    second = await turn(api, "客户是上班族。")
    assert second.session["export"]["payload"]["target_customers"] == "上班族"
    assert not second.reply["options"] and "？" not in second.text and "GEO" in second.text


async def test_explicit_stop_summary_and_later_voluntary_update(api):
    api.script.extend(["想先聊哪些信息？", patch(1, add("main_products", "多肉")), "还有什么想补充的？"])
    await turn(api)
    for text in ("帮我整理一下", "先这样"):
        result = await turn(api, text)
        assert "草稿" in result.text and result.session["usage"]["model"] == 1
    later = await turn(api, "也卖多肉。")
    assert "？" not in later.text and not later.reply["options"]
    assert later.session["export"]["payload"]["main_products"] == "多肉"


async def test_partial_turn_failure_preserves_patch_and_accounts_for_failed_request(api):
    api.script.extend(
        [
            "想先聊哪些信息？",
            patch(1, add("main_products", "多肉")),
            httpx.ReadTimeout("private-network-detail"),
            "可以继续。",
        ]
    )
    await turn(api)
    result = await turn(api, "卖多肉")
    assert "private-network-detail" not in str(result.events)
    assert result.session["usage"]["model"] == 3 and result.session["usage"]["input"] == 50
    assert "profile.updated" in result.types and "保留" in result.text
    assert result.session["export"]["payload"]["main_products"] == "多肉"
    assert (await turn(api, "继续")).session["usage"]["model"] == 4


async def test_no_model_degrades_without_inventing_facts(api, monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", "")
    result = await turn(api)
    assert not api.prompts and len(api.lookups) == 2 and result.session["usage"]["model"] == 0
    assert result.session["facts"] == api.start["facts"] and "配置" in result.text
    assert (await manual(api, 1, add("industry", "园艺")))["revision"] == 2


async def test_bad_evidence_unrelated_search_and_false_success_are_suppressed(api):
    api.script.extend(
        [
            [call("web_search", query="别家的品牌"), call("web_search", query=BRAND)],
            patch(1, add("main_products", "编造的经营内容", source="web", source_id="missing")),
            "已记录编造的经营内容。",
            "已记录编造的经营内容。",
        ]
    )
    result = await turn(api)
    assert len(api.lookups) == 2
    assert result.session["facts"] == api.start["facts"]
    assert "profile.updated" not in result.types and "编造的经营内容" not in result.text
    assert api.prompts[2][-1]["role"] == "tool" and "error" in api.prompts[2][-1]["content"]
    assert result.session["usage"]["model"] == 4


async def test_unexpected_error_is_safe_and_does_not_lock_session(api):
    api.script.extend([RuntimeError("private-upstream-detail"), "可以继续。"])
    response = await api.http.post(api.path + "/messages", json={"initial": True})
    assert "event: error" in response.text and "private-upstream-detail" not in response.text
    saved = (await api.http.get(api.path)).json()
    assert len(saved["searches"]) == 2 and saved["usage"]["model"] == 1
    assert (await turn(api, "继续")).session["usage"]["model"] == 2
