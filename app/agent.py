"""A turn is a bounded native tool-calling loop shared by the UI and evaluation harness."""

import asyncio
import json
import re
from time import monotonic

import httpx

from . import interactions, model, profile, prompt, search
from .config import limits, public_config
from .store import encode, message, view

STOP = re.compile(
    r"(?:先这样|先到这|就这样|(?:先|暂时)?不聊了|结束(?:吧|对话|采集)?|不用再问|停止(?:提问|采集)?|先保存)[了吧。！! ]*$"
)
SUMMARY = re.compile(
    r"^(?:帮我|请|麻烦|先|现在|可以|再)*(?:整理|汇总|总结|预览|保存|导出)(?:一下|下|资料|档案|吧|品牌资料|草稿)*[。！! ]*$"
)
CLAIM = re.compile(
    r"已(?:经)?(?:帮你|为你|替你|将.{0,18})?(?:记好|登记|记下|记录|记入|存入|写入|填好|填入|添加|录入|补上|补充|更新|修改|改成|删除|移除|删掉|确认了)|(?:记录|改好|记下|记好|写入|补上|补充|删掉|移除|更新|修改|删除|加上)了"
)
OPTIONS = re.compile(r"(?:^|\n)\s*(?:\*{0,2}选项[：:]\*{0,2})")


def summary(state):
    result = view(state)["export"]
    label = "已满足 GEO 提交要求" if result["compatible"] else "已保存为草稿"
    details = "；".join(result["issues"])
    filled = [v for k, v in result["payload"].items() if v and k in profile.REQUIRED]
    return f"{label}。已确认{'、'.join(filled) or '的必填资料暂为空'}。" + (
        f"\n{details}。" if details else "可以预览并导出，也可以继续补充。"
    )


def parse_reply(raw):
    parts = OPTIONS.split(raw, maxsplit=1)
    options = []
    if len(parts) == 2:
        for option in re.split(r"[|｜\n]", parts[1]):
            text = option.strip(" *")
            if 0 < len(text) <= 80 and text not in options:
                options.append(text)
    return parts[0].strip(), options[:6]


def unverified(text, initial):
    # On creation only the name has already been committed. A model's own prose is never proof.
    return bool(CLAIM.search(text)) and not (
        initial
        and re.search(
            r"(?:名字|名称|品牌名).{0,6}(?:记下|确认|记录)|(?:记下|确认|记录).{0,5}(?:名字|名称|品牌名)",
            text,
        )
    )


def patch(db, sid, args, user, seen):
    """Reject stale decisions. Isolate independent adds so one bad quote needn't lose a whole message."""
    ops = args.get("operations")
    if isinstance(ops, list):
        for op in ops:
            if not isinstance(op, dict):
                continue
            # Only the actual message, never a reconstructed model quote, can supply missing evidence.
            if op.get("source", "user") == "user" and not op.get("quote"):
                op["quote"] = user["text"]
    expected = args.get("expected_revision")
    if type(expected) is not int or expected != seen:
        raise profile.ConflictError("请按最新 revision 重新决策")
    errors = []
    with db.edit(sid, "agent.patch", errors=errors) as s:
        p = s["profile"]
        sources = interactions.available_sources(s)
        try:
            changed = profile.apply(p, ops, expected, message=user, sources=sources)
        except profile.ConflictError:
            raise
        except ValueError:
            if not (
                isinstance(ops, list)
                and 1 < len(ops) <= 40
                and all(
                    isinstance(op, dict)
                    and op.get("op") in ("add", "delete", "edit", "reject", "no_address")
                    for op in ops
                )
            ):
                raise
            changed = []
            for index, op in enumerate(ops):
                try:
                    changed += profile.apply(p, [op], p["revision"], message=user, sources=sources)
                except ValueError as exc:
                    errors.append({"index": index, "reason": str(exc)})
            changed = list(dict.fromkeys(changed))
    return s, changed, errors


def _reserve(db, sid, key):
    if db.read(sid)["usage"][key] >= limits()[key]:
        return False
    with db.edit(sid, "request", kind=key) as s:
        s["usage"][key] += 1
    return True


async def lookup(db, sid, kind, query, city="", *, initial=False):
    s = db.read(sid)
    brand = view(s)["export"]["payload"]["name"]
    if not brand or not isinstance(query, str) or brand.casefold() not in query.casefold():
        raise ValueError("检索须包含当前完整品牌名称")
    if not isinstance(city, str) or len(city) > 30:
        raise ValueError("请提供简短城市名")
    if not initial:
        if any(
            (r["kind"], r["query"], r.get("city") or "") == (kind, query.strip(), city.strip())
            for r in s["searches"]
        ):
            raise ValueError("本次检索已有结果，请直接利用，不再重复调用")
        if s["usage"]["model"] >= limits()["model"] - 2:
            raise ValueError("剩余请求仅用于整理和收尾")
    t = monotonic()
    if _reserve(db, sid, kind):
        result = await search.search(kind, query, city, brand=brand)
    else:
        result = dict(
            kind=kind,
            provider="",
            status="unavailable",
            query="",
            city="",
            sources=[],
            message=("高德" if kind == "poi" else "网页") + "搜索已达上限。",
        )
    result["seconds"] = round(monotonic() - t, 3)
    with db.edit(sid, "lookup", kind=kind, status=result["status"], seconds=result["seconds"]) as s:
        s["searches"].append(result)
    return result


async def initial_search(db, sid, name):
    tasks = [asyncio.create_task(lookup(db, sid, k, name, initial=True)) for k in ("poi", "web")]
    try:
        for task in asyncio.as_completed(tasks):
            yield "search.completed", {"search": await task}
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def _track(db, sid, usage, seconds, reply):
    tokens = dict(
        input=usage.get("prompt_tokens") or 0,
        output=usage.get("completion_tokens") or 0,
        cached=usage.get("prompt_cache_hit_tokens")
        or (usage.get("prompt_tokens_details") or {}).get("cached_tokens")
        or 0,
    )
    tools = [t["function"]["name"] for t in reply.get("tool_calls", [])]
    with db.edit(sid, "model", tokens=tokens, seconds=round(seconds, 3), tools=tools) as s:
        for k, v in tokens.items():
            s["usage"][k] += v


def _opening(db, sid):
    """Use the returned POI IDs, never a generated store name or an inferred address."""
    with db.edit(sid, "search.match") as s:
        place, card = interactions.discovery(s)
        changed = []
        if place:
            before = set(interactions.pending_ids(s))
            changed = interactions.prefill(s, place)
            card = interactions.offer(s, set(interactions.pending_ids(s)) - before, first=True)
    return s, card, changed


def _search_note(s):
    results = s["searches"][:2]
    missing = [
        "高德地图" if r["kind"] == "poi" else "网页检索"
        for r in results
        if r["status"] in ("error", "unavailable")
    ]
    if len(missing) == 2:
        return "暂时无法访问高德地图和网页搜索，我们先从实际经营情况聊起。"
    if missing:
        return f"{missing[0]}暂时不可用。" + (
            "" if any(r["sources"] for r in results) else "另一路没有找到匹配资料。"
        )
    if not any(r["sources"] for r in results):
        return "暂时没有找到匹配的公开资料。"
    return ""


def _finish(db, sid, reply):
    with db.edit(sid, "reply") as s:
        answer = message("assistant", reply["text"].strip())
        answer.update(reply, revision=s["profile"]["revision"])
        if (
            view(s)["export"]["compatible"]
            and not answer.get("review")
            and (
                answer.get("mode")
                or answer["options"]
                or re.search(r"[？?]|可以告诉我|愿意补充|方便补充|想再了解", answer["text"])
            )
        ):
            s["optional_asked"] = True
        s["messages"].append(answer)
    return view(s)


async def run(db, sid, user, initial):
    if initial:
        yield "status", {"message": "正在查找高德门店和公开网页…"}
        async for event in initial_search(db, sid, user["text"]):
            yield event
        user = {**user, "text": ""}  # The initial name isn't evidence for any additional fact.
    s = db.read(sid)
    # Older conversations had no actionable review. Reuse their saved evidence on explicit resume.
    resume = user["text"] == "继续完善"
    if resume and s["stopped"]:
        with db.edit(sid, "resume") as s:
            s["stopped"] = False
    legacy = resume and not any("revision" in m for m in s["messages"] if m["role"] == "assistant")
    card = None
    if initial or legacy:
        s, card, fields = _opening(db, sid)
        if fields:
            yield "profile.updated", dict(session=view(s), changed_fields=fields)
    elif user.get("source_id") and not user.get("supplement"):
        card = interactions.offer(
            s,
            [f["id"] for f in s["profile"]["facts"] if f["evidence"].get("source_id") == user["source_id"]],
            first=True,
        )
    if card:
        card["text"] = (_search_note(s) if initial else "") + card["text"]
        session = _finish(db, sid, card)
        yield "assistant.delta", {"text": card["text"]}
        yield "turn.completed", {"session": session}
        return
    stop = not initial and bool(STOP.search(user["text"]))
    summarize = not initial and bool(SUMMARY.fullmatch(user["text"]))
    if stop:
        with db.edit(sid, "stop") as s:
            s["stopped"] = True

    text, options, sent = "", [], ""
    ui = {}
    cfg = public_config()
    s = db.read(sid)
    ceiling = min(cfg["limits"]["turn"], max(0, cfg["limits"]["model"] - s["usage"]["model"]))
    if summarize or (stop and STOP.fullmatch(user["text"])):
        text = summary(s)
    elif not cfg["model_ready"]:
        text = "模型尚未配置，暂时无法自动整理。可在品牌资料中直接填写或修改，已保存的信息会保留。"
    elif not ceiling:
        text = "自动采集已达上限，可继续手动编辑。\n" + summary(s)
    else:
        messages = prompt.context(s, initial, ceiling)
        seen = s["profile"]["revision"]
        changed_any = bool(user.get("applied"))
        # A click already carries explicit, validated evidence. The model plans the next question.
        ask_only = (
            user.get("action") in ("confirm", "reject", "skip", "none")
            or (user.get("action") == "select" and changed_any and not user.get("supplement"))
            or (initial and not interactions.available_sources(s))
        )
        pending_before = set(interactions.pending_ids(s))
        failures = 0
        reminded = False
        for step in range(ceiling):
            left = ceiling - step
            if not _reserve(db, sid, "model"):
                break
            yield "status", {"message": "正在核对资料…" if initial else "正在整理你补充的信息…"}
            state = db.read(sid)
            if seen != state["profile"]["revision"]:
                seen = state["profile"]["revision"]
                messages = prompt.context(state, initial, left)
            state_info = prompt.current(state)
            ask = state_info["can_ask"] and state["usage"]["model"] < cfg["limits"]["model"]
            collecting = ask and not state_info["compatible"]
            active_tools = prompt.TOOLS if left > 2 and not stop else prompt.TOOLS[:2]
            if ask:
                active_tools = [*active_tools, prompt.ASK]
            if collecting and (ask_only or (left == 1 and step > 0)):
                active_tools = [prompt.ASK]
            raw = ""
            started = monotonic()
            try:
                async for kind, data in model.stream(messages, active_tools):
                    if kind == "reply":
                        reply, usage = data
                        _track(db, sid, usage, monotonic() - started, reply)
                        break
                    raw += data
                    # Show only merchant-facing prose. Hold the options line and unverified write claims.
                    prefix = raw.lstrip().split("\n", 1)[0].rstrip()
                    if not changed_any:
                        # Do not release unverified claims before their entire sentence is available.
                        end = max(prefix.rfind(c) for c in "。？！")
                        prefix = prefix[: end + 1]
                        if unverified(prefix, initial):
                            continue
                    if (
                        ask
                        and not collecting
                        and not initial
                        and not prefix.startswith(("选项", "{", "<"))
                        and len(prefix) > len(sent)
                        and (len(prefix) >= 8 or sent)
                    ):
                        if not sent and db.read(sid)["profile"]["revision"] != seen:
                            continue
                        yield "assistant.delta", {"text": prefix[len(sent) :]}
                        sent = prefix
                else:
                    raise model.ModelError("未收到完整模型响应。")
            except (model.ModelError, httpx.HTTPError, ValueError, KeyError, TypeError, IndexError) as exc:
                why = str(exc) if isinstance(exc, model.ModelError) else "模型连接中断或返回格式异常。"
                text = sent + ("\n" if sent else "") + why + "已写入的内容已保留，可继续补充或手动编辑。"
                with db.edit(sid, "model.error", message=why):
                    pass
                break

            s = db.read(sid)
            if s["profile"]["revision"] != seen:
                # A human edited while we were waiting for the model. Never replay the old write intent.
                if sent or left == 1:
                    text = sent + "\n已保留你的手动修改，请以最新档案为准。"
                    break
                seen = s["profile"]["revision"]
                messages = prompt.context(s, initial, left - 1)
                messages.insert(
                    1, {"role": "system", "content": "刚发生手工修改，勿覆盖或重写，按最新资料回复。"}
                )
                continue

            calls = reply.get("tool_calls") or []
            partial = False
            if not calls:
                text, options = parse_reply(reply.get("content") or "")
                if not changed_any and unverified(text, initial):
                    if not sent and not reminded and left > 1:
                        reminded = True
                        messages.append(
                            {
                                "role": "system",
                                "content": "系统检测到本轮尚无任何工具成功写入。请现在调用 apply_profile_patch 存储用户本轮的全部新事实或纠正，切勿只在正文中声称已修改。若没有可写入内容，直接提问。",
                            }
                        )
                        text, options = "", []
                        continue
                    text = sent + ("\n" if sent else "") + "这条资料还没核实，我先保留原来的内容。"
                    options = []
                if collecting and not options and left > 1 and not ask_only:
                    ask_only = True
                    messages.append(
                        {
                            "role": "system",
                            "content": "请调用 ask_merchant，给出有针对性的具体问题和可直接选择的答案。",
                        }
                    )
                    text = ""
                    continue
                if not ask:
                    text, options = summary(s), []
                break

            messages.append(reply)
            for call in calls:
                fn = call["function"]["name"]
                try:
                    args = json.loads(call["function"]["arguments"] or "{}")
                    if not isinstance(args, dict):
                        raise ValueError("请使用对象参数")
                    if fn == "ask_merchant" and ask:
                        if len(calls) != 1:
                            raise ValueError("请先完成资料更新，再根据最新档案单独提问")
                        ui = interactions.question(args, s)
                        text = ui.pop("text")
                        options = ui.pop("options")
                        break
                    if fn == "get_brand_profile":
                        s = db.read(sid)
                        result = prompt.current(s)
                        seen = result["revision"]
                    elif fn == "apply_profile_patch":
                        s, fields, errors = patch(db, sid, args, user, seen)
                        seen = s["profile"]["revision"]
                        if fields:
                            changed_any = True
                            yield "profile.updated", dict(session=view(s), changed_fields=fields)
                        failures += int(not fields)
                        partial = bool(errors)
                        result = dict(changed=fields, errors=errors, latest=prompt.current(s))
                    elif fn in ("web_search", "search_poi") and left > 2 and not stop:
                        kind = "web" if fn == "web_search" else "poi"
                        yield (
                            "status",
                            {"message": "正在核对网页来源…" if kind == "web" else "正在查找门店…"},
                        )
                        r = await lookup(
                            db,
                            sid,
                            kind,
                            args.get("query" if kind == "web" else "name"),
                            args.get("city", ""),
                        )
                        yield "search.completed", {"search": r}
                        result = prompt.results(r)
                    else:
                        raise ValueError("该工具不可用，请基于当前档案收尾")
                except (ValueError, KeyError, TypeError) as exc:
                    why = str(exc) if isinstance(exc, ValueError) else "工具参数格式不正确"
                    if fn in ("apply_profile_patch", "ask_merchant"):
                        failures += 1
                        partial = True
                    with db.edit(sid, "tool.rejected", tool=fn, reason=why) as s:
                        pass
                    seen = s["profile"]["revision"]
                    result = dict(error=why, latest=prompt.current(s))
                messages.append({"role": "tool", "tool_call_id": call["id"], "content": encode(result)})
            new_pending = set(interactions.pending_ids(s)) - pending_before
            if new_pending and not stop:
                offered = interactions.offer(s, new_pending, first=initial)
                if offered:
                    text, options = offered.pop("text"), []
                    ui = offered
                    break
            if text:
                break
            if failures >= 2 or (changed_any and not partial):
                ask_only = True
            if left == 2:
                messages.append(
                    {
                        "role": "system",
                        "content": "不要重复操作。如需继续，直接用 ask_merchant 问一件具体的事。",
                    }
                )
    s = db.read(sid)
    if not text:
        if not stop and not view(s)["export"]["compatible"]:
            text = f"关于「{view(s)['name']}」，顾客通常来找你解决什么问题？"
            ui = {"mode": "free"}
        else:
            text = summary(s)
    if initial:
        note = _search_note(s)
        if not note and not ui.get("review"):
            note = "查到了一些公开信息，还不能确定是否属于这家品牌。"
        text = note + text
    if s["usage"]["model"] >= cfg["limits"]["model"] and "上限" not in text:
        text = (sent + "\n" if sent else "") + "自动采集已达上限，请继续手动编辑。\n" + summary(s)
        options, ui = [], {}
    session = _finish(db, sid, dict(text=text.strip(), options=options, **ui))
    if tail := text[len(sent) :]:
        yield "assistant.delta", {"text": tail}
    yield "turn.completed", {"session": session}
