"""Opt-in real service test through the built page, using an isolated temporary database."""
import argparse
import asyncio
import json
import os
import socket
import time
from datetime import datetime
from pathlib import Path

import uvicorn
from playwright.async_api import async_playwright

from app.config import ROOT, public_config

CASES = json.loads((ROOT / "scripts/cases.json").read_text(encoding="utf-8"))


def dump(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


async def test(browser, base, db, folder, n):
    case = CASES[n-1]
    ctx = await browser.new_context(viewport={"width": 1440, "height": 900}, locale="zh-CN")
    page = await ctx.new_page()
    page.set_default_timeout(120_000)
    issues = []
    page.on("pageerror", lambda exc: issues.append(str(exc)))
    result = {"case":case, "config": public_config(), "turns": [], "errors": issues}
    try:
        await page.goto(base)
        for i, text in enumerate([case["name"], *case["turns"]]):
            start = time.monotonic()
            await page.get_by_test_id("chat-input" if i else "brand-name").fill(text)
            async with page.expect_response(lambda r: r.url.endswith("/messages")) as info:
                await page.get_by_test_id("send" if i else "create").click()
            response = await info.value
            assert response.ok
            sid = response.url.split("/")[-2]
            body = (await response.body()).decode()
            events = [line[7:] for line in body.splitlines() if line.startswith("event: ")]
            assert events[-1] == "turn.completed", events
            await page.get_by_test_id("send").wait_for()
            s = (await (await page.request.get(base+"/api/sessions/"+sid)).json())
            assert s["messages"][-1]["role"] == "assistant"
            assert len(s["searches"]) >= 2
            assert await page.locator("[data-field]").count() == 9
            result["turns"].append(dict(text=text, seconds=round(time.monotonic()-start,2),
                                        events=events, answer=s["messages"][-1], revision=s["revision"],
                                        facts=s["facts"], no_address=s["no_address"], export=s["export"]))
            result.update(usage=s["usage"], searches=s["searches"], id=sid, actions=db.log(sid))
            print(n, i, s["usage"]["model"], s["messages"][-1]["text"], flush=True)
            dump(folder / f"{n}.json", result)
            await page.screenshot(path=folder / f"{n}-{i}.png")
    finally:
        await ctx.close()


async def run(args):
    folder = ROOT/"data"/"runs"/datetime.now().strftime("%Y%m%d-%H%M%S")
    folder.mkdir(parents=True)
    print(folder, flush=True)
    assert (ROOT/"frontend/dist/index.html").exists(), "请先构建前端"
    assert public_config()["model_ready"], "请先配置模型"
    os.environ["BRAND_DB"] = str(folder/"eval.sqlite3")
    from app.main import app
    with socket.socket() as sock:
        sock.bind(("127.0.0.1",0))
        port=sock.getsockname()[1]
        server=uvicorn.Server(uvicorn.Config(app,log_level="warning"))
        task=asyncio.create_task(server.serve(sockets=[sock]))
        while not server.started:
            await asyncio.sleep(.05)
        try:
            async with async_playwright() as pw:
                browser=await pw.chromium.launch(channel=args.browser,headless=True)
                slots = asyncio.Semaphore(2)
                async def limited(n):
                    async with slots:
                        await test(browser,f"http://127.0.0.1:{port}",app.state.store,folder,n)
                await asyncio.gather(*(limited(n) for n in args.cases))
                await browser.close()
        finally:
            server.should_exit=True
            await task


if __name__=="__main__":
    parser=argparse.ArgumentParser(description="经真实网页调用模型与搜索，将产生 API 费用")
    parser.add_argument("--cases",nargs="+",type=int,choices=range(1,len(CASES)+1),default=list(range(1,9)))
    parser.add_argument("--browser",default="chrome")
    asyncio.run(run(parser.parse_args()))
