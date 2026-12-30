"""Independent, single-request search adapters. All hits are untrusted evidence."""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import UTC, datetime
from ipaddress import ip_address
from unicodedata import normalize
from urllib.parse import unquote, urlsplit
from uuid import uuid4

import httpx

from .config import base_url
from .config import setting as _env

# AMap v3 requires its key in the URL. Do not let httpx INFO request logs include it.
logging.getLogger("httpx").addFilter(lambda record: "restapi.amap.com" not in record.getMessage())

_CONTACT = re.compile(
    r"(?:\+?[\d][\s.()（）\-—]*){7,}|\b[\w.+-]{1,60}@[\w.-]{1,90}|"
    r"(?:微信(?:号)?|wxid|QQ|微X|v信|vx)\s*[:：=]?\s*[a-z0-9_-]{4,}|"
    r"(?:sk-|tvly-|OS-|bearer\s+)[\w.-]{6,}",
    re.IGNORECASE,
)
_UNSAFE = re.compile(
    r"[\x00-\x1f#?@%=\\]|://|api[ _-]?key|token|password|secret|[a-z0-9_-]{24,}|"
    r"密钥|密码|联系方式|联系人|电话号|手机号|微信号|邮箱|身份证|住址|家庭地址|QQ号|"
    r"(?:[零一二三四五六七八九幺〇]){7,}",
    re.IGNORECASE,
)
_NAMES = {"amap": "高德地图", "opensearch": "阿里云联网搜索", "deepseek": "DeepSeek 搜索"}
_KEY_NAMES = (
    "LLM_API_KEY",
    "AMAP_WEB_SERVICE_KEY",
    "OPENSEARCH_API_KEY",
    "DEEPSEEK_SEARCH_KEY",
    "TAVILY_API_KEY",
)


class _Unavailable(Exception):
    pass


def _secrets() -> list[str]:
    return [s for k in _KEY_NAMES if len(s := _env(k)) >= 6]


def _safe_query(query: str, city: str) -> bool:
    if not (1 <= len(query) <= 140 and re.fullmatch(r"[\u3400-\u9fff]{0,20}|[0-9]{3,6}", city)):
        return False
    text = normalize("NFKC", query + (" " + city if city else ""))
    return not (
        _UNSAFE.search(text)
        or _CONTACT.search(text)
        or any(k in text for k in _secrets())
        or any(not c.isprintable() for c in text)
    )


def _request(provider: str, query: str, city: str) -> httpx.Request:
    if provider == "amap":
        key = _env("AMAP_WEB_SERVICE_KEY")
        if not key:
            raise _Unavailable("未配置高德 Web 服务密钥，可以直接提供门店地址。")
        params = {"key": key, "keywords": query, "extensions": "base", "page": 1, "offset": 5}
        if city:
            params.update(city=city, citylimit="true")
        return httpx.Request("GET", "https://restapi.amap.com/v3/place/text", params=params)

    if provider == "opensearch":
        key = _env("OPENSEARCH_API_KEY")
        url = _env("OPENSEARCH_ENDPOINT").rstrip("/")
        way = _env("OPENSEARCH_WAY") or "pro"
        if not key or not url:
            raise _Unavailable("阿里云联网搜索尚未配置工作空间密钥和接入地址。")
        if not re.fullmatch(
            r"https://[a-zA-Z0-9.-]+\.opensearch\.aliyuncs\.com/v3/openapi/workspaces/"
            r"[\w-]+/web-search/ops-web-search-001",
            url,
        ) or way not in {"lite", "pro", "pro-fetch"}:
            raise _Unavailable("请检查阿里云联网搜索的完整 HTTPS 接入地址与检索规格。")
        body = {"query": query, "way": way, "top_k": 5, "query_rewrite": False, "content_type": "mainText"}
    elif provider == "deepseek":
        key = _env("DEEPSEEK_SEARCH_KEY")
        if not key and re.fullmatch(r"https://api\.deepseek\.com(?:/v1)?", base_url()):
            key = _env("LLM_API_KEY")
        if not key:
            raise _Unavailable("DeepSeek 独立网页搜索尚未配置密钥。")
        url = "https://api.deepseek.com/v1/tools/search"
        body = {"query": query, "count": 5, "need_content": True}
    else:
        raise _Unavailable("网页搜索提供方未正确配置。")
    return httpx.Request("POST", url, headers={"Authorization": f"Bearer {key}"}, json=body)


def _text(value, limit=500) -> str:
    if not isinstance(value, str):
        return ""
    text = " ".join(value[:limit].split())
    for key in _secrets():
        text = text.replace(key, "[已隐藏]")
    return _CONTACT.sub("[已隐藏]", text)


def _public_link(url) -> bool:
    if not isinstance(url, str) or len(url) > 2048 or re.search(r"[\s\\]", url):
        return False
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").rstrip(".")
        if parts.scheme not in {"http", "https"} or parts.username is not None or not host:
            return False
        if parts.port not in (None, 80, 443) or host.endswith((".local", ".localhost", ".internal")):
            return False
        if re.search(
            r"(?:[?&#])(?:token|access_token|key|api_key|sign|password|phone|mobile|email|tel)=",
            unquote(url),
            re.IGNORECASE,
        ):
            return False
        if any(s in unquote(url) for s in _secrets()):
            return False
    except ValueError:
        return False
    try:
        return ip_address(host).is_global
    except ValueError:
        return "." in host and not host.rpartition(".")[-1].isdigit()


def _norm(value: str) -> str:
    return re.sub(r"\s+", "", normalize("NFKC", value).casefold())


def _poi(row: dict, brand: str, manual=False) -> dict | None:
    name = _text(row.get("name"), 160)
    poi_id = row.get("id")
    if (
        not name
        or not isinstance(poi_id, str)
        or not re.fullmatch(r"[a-zA-Z0-9_-]{1,50}", poi_id)
        or any(k in poi_id for k in _secrets())
    ):
        return None
    target, title = _norm(brand), _norm(name)
    if target and target in title:
        match = "exact" if title == target else "contains"
    elif len(target) >= 4 and target.endswith("店") and target[:-1] in title:
        match = "near"
    elif manual:
        match = "other"
    else:
        return None
    province, city, district, street, category = (
        _text(row.get(k), 200) for k in ("pname", "cityname", "adname", "address", "type")
    )
    regions = list(dict.fromkeys(r for r in (province, city, district) if r))
    for i in range(len(regions)):
        if street.startswith("".join(regions[i:])):
            regions = regions[:i]
            break
    # A city or district alone cannot resolve a store's address.
    address = "".join(regions) + street if street else ""
    return {
        "title": name,
        "subject": name,
        "poi_id": poi_id,
        "address": address,
        "city": city,
        "category": category,
        "url": f"https://www.amap.com/place/{poi_id}",
        "name_match": match,
        "content": " · ".join(filter(None, (name, address or city, category))),
    }


def _web(row: dict, brand: str) -> dict | None:
    url = row.get("link") or row.get("url")
    title = _text(row.get("title"), 160)
    if not title or not _public_link(url):
        return None
    snippet = _text(row.get("snippet") or row.get("summary"), 280)
    body = _text(row.get("content"), 6000)
    # Keep a short passage close to the literal match. A snippet is never labelled as body text.
    pos = body.casefold().find(brand.casefold())
    start = max(0, pos - 100)
    passage = body[start : start + 1500] or snippet
    if not passage or not any(_norm(brand) in _norm(v) for v in (title, passage)):
        return None
    published = row.get("date") or row.get("publish_time")
    try:
        published = datetime.fromisoformat(published).isoformat()
    except (TypeError, ValueError):
        published = ""
    return {
        "title": title,
        "subject": title,
        "url": url,
        "content": passage,
        "name_match": "exact" if _norm(title) == _norm(brand) else "contains",
        "snippet": snippet,
        "has_body": bool(body and body != _text(row.get("snippet"), 6000)),
        "published_at": published,
    }


async def search(kind: str, query: str, city: str = "", *, brand: str = "", manual: bool = False) -> dict:
    """Return one independent result. The caller budgets each invocation before making it."""
    provider = "amap" if kind == "poi" else (_env("WEB_PROVIDER").lower() or "opensearch")
    result = {
        "kind": kind,
        "provider": provider if provider in _NAMES else "unknown",
        "query": "",
        "city": "",
        "sources": [],
        "status": "error",
    }
    label = _NAMES.get(provider, "网页搜索")
    if kind not in {"poi", "web"} or (kind == "web" and provider == "amap"):
        return {**result, "message": "请检查搜索类型及配置。"}
    query = query.strip() if isinstance(query, str) else ""
    city = city.strip() if isinstance(city, str) else ""
    if not _safe_query(query, city):
        return {**result, "message": "请使用简短的公开品牌名称和城市，搜索词不能含联系方式或密钥。"}
    result.update(query=query, city=city)
    try:
        request = _request(provider, query, city)
        async with asyncio.timeout(16):
            from .model import connection

            request.extensions["timeout"] = httpx.Timeout(12).as_dict()
            response = await connection().send(request)
            if not response.is_success:
                return {
                    **result,
                    "message": f"{label}暂时无法访问，请稍后重试。",
                }
            data = response.json()
        if data.get("error") or data.get("errors"):
            return {**result, "message": f"{label}返回错误，请稍后再试或直接补充。"}
        if provider == "amap":
            if str(data.get("status")) != "1":
                code = str(data.get("infocode", ""))
                code = f"（{code}）" if re.fullmatch(r"\d{5}", code) else ""
                return {**result, "message": f"高德查询失败{code}，请稍后再试或直接补充。"}
            rows = data.get("pois")
        elif provider == "opensearch":
            rows = data["result"]["search_result"]
        else:
            rows = data["results"]
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise ValueError
        at = datetime.now(UTC).isoformat()
        found = {}
        for row in rows[:5]:
            source = (
                _poi(row, brand.strip() or query, manual)
                if kind == "poi"
                else _web(row, brand.strip() or query)
            )
            if source and source["url"] not in found:
                found[source["url"]] = dict(id=uuid4().hex[:12], at=at, kind=kind, **source)
        result.update(sources=list(found.values()), returned_count=len(rows))
        if not found:
            return {**result, "status": "empty", "message": f"{label}未找到名称匹配的可用资料。"}
        message = f"{label}找到 {len(found)} 条候选，需核对主体。"
        if kind == "web" and any(not item["has_body"] for item in found.values()):
            message += "部分网页仅有摘要，无法核对原文。"
        return {**result, "status": "success", "message": message}
    except _Unavailable as exc:
        return {**result, "status": "unavailable", "message": str(exc)}
    except (TimeoutError, httpx.TimeoutException):
        return {**result, "message": f"{label}超时，可继续对话。"}
    except (httpx.HTTPError, httpx.InvalidURL, OSError):
        return {**result, "message": f"{label}连接失败，可继续对话。"}
    except (ValueError, KeyError, TypeError, RecursionError, AttributeError):
        return {**result, "message": f"{label}返回格式异常，未采用结果。"}
