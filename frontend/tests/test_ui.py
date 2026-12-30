"""Chromium 回归。仅替换搜索与模型适配器，实际使用 HTTP、Agent、SSE、SQLite 和 Vue 构建。"""

import asyncio
import json
import os
import re
import socket
import threading
import time
from pathlib import Path

import pytest
import uvicorn
from playwright.sync_api import expect, sync_playwright

NAME = "雨桥花房"
NOTE = "我们是鲜花零售，特点有清晨采购和当天配花。"
SITE = "https://example.test/flowers"


@pytest.fixture
def ui(tmp_path, monkeypatch):
    assert (Path(__file__).parents[1] / "dist/index.html").exists(), "先在 frontend 运行 npm run build"
    # 首次导入 app.main 会生成默认 app，两个实例都放到测试临时目录。
    monkeypatch.setenv("BRAND_DB", str(tmp_path / "default.db"))
    for name in ("LLM_API_KEY", "AMAP_WEB_SERVICE_KEY", "DEEPSEEK_SEARCH_KEY", "OPENSEARCH_API_KEY"):
        monkeypatch.setenv(name, "")
    for key in ("MAX_MODEL_CALLS", "MAX_WEB_SEARCHES", "MAX_POI_SEARCHES", "MAX_TURN_CALLS"):
        monkeypatch.setenv(key, "10")

    from app import agent, main, store

    # 不依赖也不调用本机真实服务。锁住首次模型收尾，验证界面在流结束前已更新。
    finish = threading.Event()
    calls = []

    async def lookup(kind, query, city, *, brand):
        calls.append((kind, query))
        sources = []
        if kind == "web":
            sources.append(
                {
                    "id": "fixture",
                    "kind": "web",
                    "title": brand + " · 经营范围",
                    "url": SITE,
                    "subject": brand,
                    "content": "雨桥花房经营鲜花、绿植。客单价120元。",
                    "has_body": True,
                    "at": store.now(),
                }
            )
        return {
            "kind": kind,
            "query": query,
            "city": city,
            "provider": "离线测试",
            "status": "success" if sources else "error",
            "sources": sources,
            "message": "模拟地图连接超时" if not sources else "",
        }

    async def model(messages, tools):
        if messages[-1]["role"] == "tool":
            for _ in range(500):
                if finish.is_set():
                    break
                await asyncio.sleep(0.02)
            text = "请核对档案中的资料。"
            yield "delta", text
            yield "reply", ({"role": "assistant", "content": text}, {})
            return
        text = messages[-1]["content"]
        if text == NAME:
            ops = [
                {"op": "add", "field": f, "value": v, "quote": v, "source": "web", "source_id": "fixture"}
                for f, v in [
                    ("main_products", "鲜花"),
                    ("main_products", "绿植"),
                    ("average_order_value", "客单价120元"),
                ]
            ]
        elif text == NOTE:
            ops = [
                {"op": "add", "field": f, "value": v, "quote": text, "source": "user"}
                for f, v in [
                    ("industry", "鲜花零售"),
                    ("brand_features", "清晨采购"),
                    ("brand_features", "当天配花"),
                ]
            ]
        else:
            raise AssertionError("界面发送了未预期的文字")
        revision = int(re.search(r'"revision":\s*(\d+)', messages[1]["content"])[1])
        fn = {
            "name": "apply_profile_patch",
            "arguments": json.dumps(
                {
                    "expected_revision": revision,
                    "operations": ops,
                }
            ),
        }
        call = {"type": "function", "function": fn, "id": "ui-patch"}
        yield "reply", ({"role": "assistant", "content": "", "tool_calls": [call]}, {})

    cfg = dict(
        main.public_config(),
        model="离线测试",
        web="离线测试",
        model_ready=True,
        web_ready=True,
        poi_ready=True,
    )
    monkeypatch.setattr(main, "public_config", lambda: cfg)
    monkeypatch.setattr(agent, "public_config", lambda: cfg)
    monkeypatch.setattr(agent.search, "search", lookup)
    monkeypatch.setattr(agent.model, "stream", model)
    app = main.create_app(tmp_path / "isolated.db")
    server = uvicorn.Server(uvicorn.Config(app, log_level="error", ws="none"))
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{sock.getsockname()[1]}"
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        errors = []
        try:
            for _ in range(250):
                if server.started:
                    break
                time.sleep(0.02)
            assert server.started
            with sync_playwright() as pw:
                channel = os.getenv("BRAND_TEST_BROWSER", "chrome")
                browser = pw.chromium.launch(channel=channel or None)
                page = browser.new_page(viewport={"width": 1366, "height": 768})
                page.set_default_timeout(6000)
                page.on("pageerror", lambda error: errors.append(str(error)))
                page.goto(url)
                button = page.get_by_test_id
                button("brand-name").fill(NAME)
                button("create").click()
                expect(button("confirm-group")).to_be_visible()
                expect(page.get_by_role("button", name="停止", exact=True)).to_be_visible()
                assert sorted(calls) == [("poi", NAME), ("web", NAME)]
                finish.set()
                expect(page.locator(".assistant").last).to_contain_text("核对档案")
                yield page, url + "/api/sessions/" + page.url.split("#/")[1]
                browser.close()
        finally:
            finish.set()
            server.should_exit = True
            thread.join(5)
        assert not errors


def download(page):
    page.get_by_test_id("export").click()
    with page.expect_download() as result:
        page.get_by_test_id("download").click()
    page.keyboard.press("Escape")
    return json.loads(result.value.path().read_text(encoding="utf-8"))


def commit(page):
    page.get_by_test_id("commit").click()
    expect(page.locator("dialog")).to_have_count(0)


def test_confirm_edit_download_and_reopen(ui):
    p, api = ui
    b = p.get_by_test_id
    draft = download(p)
    assert not draft["compatible"]
    assert not draft["payload"]["main_products"]
    assert not draft["payload"]["average_order_value"]
    p.locator(".source-group button").first.click()
    expect(p.locator("dialog a")).to_have_attribute("href", SITE)
    p.keyboard.press("Escape")
    b("confirm-group").click()
    expect(b("confirm-group")).to_have_count(0)
    state = p.request.get(api).json()
    assert state["export"]["payload"]["main_products"] == "鲜花、绿植"
    assert not state["export"]["payload"]["average_order_value"]
    b("confirm").click()
    expect(p.locator("dialog")).to_contain_text("客单价120元")
    commit(p)
    b("chat-input").fill(NOTE)
    b("send").click()
    expect(p.locator('[data-field="industry"]')).to_contain_text("鲜花零售")
    address = p.locator('[data-field="company_address"]')
    b("toggle-empty").click()
    address.get_by_test_id("add").click()
    p.get_by_text("我没有实体经营地址").click()
    commit(p)
    assert p.request.get(api).json()["no_address"]
    address.get_by_test_id("add").click()
    b("fact-value").fill("浙江省杭州市西湖区测试路8号")
    commit(p)
    payload = download(p)
    assert len(payload) == 9
    assert payload["brand_features"] == "清晨采购、当天配花"
    assert payload["average_order_value"] == "客单价120元"
    b("save").click()
    b("history").click()
    b("new").click()
    p.set_viewport_size({"width": 390, "height": 844})
    b("history").click()
    p.locator("dialog .list-row").first.click()
    expect(b("chat")).to_be_visible()
    expect(b("profile")).to_be_hidden()
    b("mobile-profile").click()
    expect(address).to_contain_text(payload["company_address"])
    address.get_by_test_id("edit").click()
    expect(b("commit")).to_be_disabled()
    b("fact-value").fill("浙江省杭州市西湖区测试路9号")
    commit(p)
    expect(address).to_contain_text("9号")
    address.get_by_test_id("delete").click()
    commit(p)
    assert not p.request.get(api).json()["export"]["compatible"]
    assert p.evaluate("document.documentElement.scrollWidth <= innerWidth")


def test_stale_revision_and_disconnection(ui):
    p, api = ui
    b = p.get_by_test_id
    p.locator(".searches").get_by_text("检索失败").click()
    expect(p.locator("dialog")).to_contain_text("模拟地图连接超时")
    p.keyboard.press("Escape")
    industry = p.locator('[data-field="industry"]')
    b("toggle-empty").click()
    industry.get_by_test_id("add").click()
    b("fact-value").fill("花卉批发")
    current = p.request.get(api).json()
    response = p.request.patch(
        api + "/profile",
        data={
            "expected_revision": current["revision"],
            "operations": [{"op": "add", "field": "industry", "value": "鲜花零售"}],
        },
    )
    assert response.ok
    b("commit").click()
    expect(p.locator("dialog")).to_contain_text("版本已变化")
    expect(b("commit")).to_be_disabled()
    p.keyboard.press("Escape")
    expect(industry).to_contain_text("鲜花零售")
    p.route("**/messages", lambda route: route.abort())
    b("chat-input").fill("测试断线")
    b("send").click()
    expect(p.locator(".chat [role=alert]")).to_contain_text("连接中断")
    expect(b("chat-input")).to_have_value("测试断线")
    p.reload()
    expect(industry).to_contain_text("鲜花零售")
    assert p.request.get(api).json()["export"]["payload"]["industry"] == "鲜花零售"
