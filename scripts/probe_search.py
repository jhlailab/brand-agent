"""Opt-in live probe. Run at project root with python -m scripts.probe_search."""

from __future__ import annotations

import argparse
import asyncio
import json
from datetime import datetime
from time import perf_counter

import httpx

from app.config import ROOT, setting
from app.search import _public_link, _text, search

SAMPLES = ("喜茶", "老地方早餐店", "君辉肠粉店")


async def tavily_comparison(name: str) -> dict:
    """Historical selection probe only. No fallback or automatic retries in the application."""
    key = setting("TAVILY_API_KEY")
    result = {"provider": "tavily", "query": name, "status": "error", "sources": []}
    if not key:
        return {**result, "status": "unavailable"}
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.post(
                "https://api.tavily.com/search",
                headers={"Authorization": f"Bearer {key}"},
                json={
                    "query": name,
                    "search_depth": "basic",
                    "max_results": 5,
                    "include_raw_content": "text",
                    "include_usage": True,
                    "auto_parameters": False,
                },
            )
            response.raise_for_status()
            data = response.json()
        rows = data["results"]
        result["returned_count"] = len(rows)
        result["credits"] = data.get("usage", {}).get("credits")
        for row in rows:
            if _public_link(row.get("url")):
                result["sources"].append(
                    {
                        "title": _text(row.get("title"), 160),
                        "url": row["url"],
                        "snippet": _text(row.get("content"), 280),
                        "content": _text(row.get("raw_content"), 550),
                    }
                )
        result["status"] = "success" if result["sources"] else "empty"
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
        pass
    return result


async def run(compare: bool) -> None:
    out = ROOT / "data" / "probes" / datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    out.mkdir(parents=True)
    for name in SAMPLES:
        for kind in ("poi", "web", "tavily") if compare else ("poi", "web"):
            started = perf_counter()
            result = (
                await tavily_comparison(name) if kind == "tavily" else await search(kind, name, brand=name)
            )
            result["seconds"] = round(perf_counter() - started, 3)
            result["at"] = datetime.now().astimezone().isoformat()
            result["name_hits"] = sum(
                name in item["title"] or name in item["content"] for item in result["sources"]
            )
            path = out / f"{name}-{result['provider']}.json"
            path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
            print(
                name,
                result["provider"],
                result["status"],
                result["seconds"],
                "s",
                "返回数",
                result.get("returned_count", "-"),
                "名称原文命中",
                result["name_hits"],
            )
        await asyncio.sleep(0.4)
    print(out.relative_to(ROOT))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="在当前配置下真实查询三组公开店名，结果保存在 data/probes")
    parser.add_argument(
        "--compare-tavily", action="store_true", help="另调用三次 Tavily Basic，消耗 3 credits"
    )
    asyncio.run(run(parser.parse_args().compare_tavily))
