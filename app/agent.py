"""A turn is a bounded native tool-calling loop shared by the UI and evaluation harness."""

import asyncio
import json
import re
from time import monotonic

import httpx

from . import interactions, model, profile, prompt, search
from .config import limits, public_config
from .runs import record
from .store import encode, message, view, merchant_text, uid

CLAIM = re.compile(
    r"已(?:经)?(?:帮你|为你|替你|将.{0,18})?(?:记好|登记|记下|记录|记入|存入|写入|填好|填入|添加|录入|补上|补充|更新|修改|改成|删除|移除|删掉|确认了)|(?:记录|改好|记下|记好|写入|补上|补充|删掉|移除|更新|修改|删除|加上)了"
)


def safe_prefix(raw):
    """Emit verified clauses and the safe prefix of the current unfinished clause."""
    block = re.search(
        r"<|[{}\x60]|ask_merchant|apply_profile_patch|web_search|tool_calls|额度|模型调用|工具调用|必填|调用次数",
        raw,
    )
    if block:
        raw = raw[: block.start()]
    claim = CLAIM.search(raw)
    if claim:
        raw = raw[: claim.start()]
    # Wait for the end of a word that could begin a success claim. Don't buffer
    # every later sentence just because an earlier line contained a common verb.
    hold = re.search(
        r"(?:已[^。！？，,\n]{0,28}|[记改写保补新录删添更移存确填加].{0,2}|[工调额余模])$", raw
    )
    return raw[: hold.start()] if hold else raw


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
            if (
                op.get("op") == "edit"
                and op.get("source", "user") == "user"
                and isinstance(op.get("value"), str)
                and op["value"] in user["text"]
            ):
                # Preserve the whole correction, including the original value or the field label.
                op["quote"] = user["text"]
            # Only the actual message, never a reconstructed model quote, can supply missing evidence.
            if op.get("source", "user") == "user" and not op.get("quote"):
                op["quote"] = user["text"]
    expected = args.get("expected_revision")
    if type(expected) is not int or expected != seen:
        raise profile.ConflictError("请按最新 revision 重新决策")
    errors = []
    with db.edit(sid, "agent.patch", errors=errors) as s:
        p = s["profile"]
        if isinstance(ops, list) and ops and user.get("applied"):
            # A click already committed the exact facts. Treat duplicate confirmations as no-ops.
            committed = [
                f for f in p["facts"] if f["status"] == "confirmed" and f["field"] in user["applied"]
            ]

            def duplicate(op):
                if not isinstance(op, dict):
                    return False
                return any(
                    (op.get("op") == "confirm" and op.get("id") == f["id"])
                    or (
                        op.get("op") == "add"
                        and op.get("source", "user") == "user"
                        and op.get("field") == f["field"]
                        and op.get("value") == f["value"]
                        and (op.get("scope") or None) == f["scope"]
                    )
                    for f in committed
                )

            ops = [o for o in ops if not duplicate(o)]
            if not ops:
                return s, [], []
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


def clarification(reasons, user, state):
    why = " ".join(reasons)
    if "版本" in why or "revision" in why:
        return "你刚改过资料，我保留了最新版本。刚才那条补充和左边的内容，哪一处需要再调整？"
    if "归属" in why or "范围" in why:
        return "我还不确定这项说明适用于哪种产品或服务，先保留你原来的说法。"
    if "数字" in why or "价格" in why or "单价" in why:
        return "这个数字的计价方式还不清楚，先保留原话。"
    if "已确认" in why or "存在" in why:
        return "我会沿用已有的记录。你可以直接告诉我想把哪一条改成什么。"
    return "我没能确定这部分说法的具体含义，先保留你的原话。"


def _reserve(db, sid, key):
    if db.recent_requests(sid, key) >= limits()[key]:
        return False
    with db.edit(sid, "request", kind=key) as s:
        s["usage"][key] += 1
    return True


async def lookup(db, sid, kind, query, city="", *, initial=False, site=None):
    s = db.read(sid)
    brand = view(s)["export"]["payload"]["name"]
    if site and kind == "web":
        if (
            not isinstance(site, str)
            or not re.fullmatch(r"[\w.-]{2,40}", site)
            or not any(m["role"] == "user" and site in m["text"] for m in s["messages"])
        ):
            raise ValueError("请使用商家提过的网站名")
        brand = site
        query = query or site + " 官网"
    if not brand or not isinstance(query, str) or brand.casefold() not in query.casefold():
        raise ValueError("检索须包含当前完整品牌名称")
    if not isinstance(city, str) or len(city) > 30:
        raise ValueError("请提供简短城市名")
    if not initial:
        if any(
            (r["kind"], r["query"], r.get("city") or "") == (kind, query.strip(), city.strip())
            for r in s["searches"]
            if r["status"] in ("success", "empty")
        ):
            raise ValueError("本次检索已有结果，请直接利用，不再重复调用")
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
            message=("高德" if kind == "poi" else "网页") + "暂时无法查询，请稍后再试。",
        )
    result["seconds"] = round(monotonic() - t, 3)
    if initial:
        record("tool", result["seconds"])
    with db.edit(sid, "lookup", kind=kind, status=result["status"], seconds=result["seconds"]) as s:
        s["searches"].append(result)
        if result["status"] in ("error", "unavailable"):
            result["retryable"] = True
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


def _track(db, sid, usage, seconds, reply, first_delta):
    tokens = dict(
        input=usage.get("prompt_tokens") or 0,
        output=usage.get("completion_tokens") or 0,
        cached=usage.get("prompt_cache_hit_tokens")
        or (usage.get("prompt_tokens_details") or {}).get("cached_tokens")
        or 0,
    )
    tools = [t["function"]["name"] for t in reply.get("tool_calls", [])]
    with db.edit(
        sid, "model", tokens=tokens, seconds=round(seconds, 3), tools=tools, first_delta=first_delta
    ) as s:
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
        reply["text"] = merchant_text(reply["text"])
        answer = message("assistant", reply["text"].strip())
        answer.update(reply, revision=s["profile"]["revision"], reply_to=s["messages"][-1]["id"])
        if answer.get("review"):
            shown = set(answer["review"])
            answer["review_items"] = [
                {k: fact[k] for k in ("id", "field", "value", "scope")}
                for fact in s["profile"]["facts"]
                if fact["id"] in shown
            ]
        if answer.get("mode"):
            active = s.setdefault("open_questions", {})
            for mid, question in list(active.items()):
                if question["text"] == answer["text"]:
                    active.pop(mid)
            active[answer["id"]] = {
                k: answer.get(k) for k in ("id", "field", "topic", "text", "scope", "revision")
            }
        s["messages"].append(answer)
    return view(s)


async def run(db, sid, user, initial):
    if initial:
        yield "status", {"message": "正在查找高德门店和公开网页…"}
        async for event in initial_search(db, sid, user["text"]):
            yield event
        user = {**user, "text": ""}  # The initial name isn't evidence for any additional fact.
    s = db.read(sid)
    card = None
    if initial:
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
        if card.get("source_ids"):
            card["text"] = "请先核对门店名称和经营地址，选中后确认即可。（单选）"
        card["text"] = (_search_note(s) if initial else "") + card["text"]
        session = _finish(db, sid, card)
        yield "assistant.delta", {"text": card["text"]}
        yield "turn.completed", {"session": session}
        return
    text, options, sent = "", [], ""
    ui = {}
    cfg = public_config()
    s = db.read(sid)
    ceiling = min(8, cfg["limits"]["turn"])
    if not cfg["model_ready"]:
        ui["interrupted"] = True
        text = "助手暂时无法连接，消息已保留。"
    elif not ceiling:
        ui["interrupted"] = True
        text = "服务暂时繁忙，消息已保留，稍后可以继续聊天。"
    else:
        messages = prompt.context(s, initial, ceiling)
        seen = s["profile"]["revision"]
        changed_any = bool(user.get("applied"))

        rejected = []

        card = None
        for step in range(ceiling):
            left = ceiling - step
            if not _reserve(db, sid, "model"):
                ui["interrupted"] = True
                text = "助手暂时繁忙，消息已保留，稍后可以继续聊天。"
                break
            progress = "正在核对资料…" if initial else "正在理解你的回答…"
            if step:
                progress = "正在根据最新档案回复…" if changed_any else "正在核对回答中的细节…"
            yield "status", {"message": progress}
            state = db.read(sid)
            if seen != state["profile"]["revision"]:
                seen = state["profile"]["revision"]
                messages = prompt.context(state, initial, left)
            if sum(len(encode(m)) for m in messages) > 60000:
                messages = prompt.context(state, initial, left)
            active_tools = [*prompt.TOOLS, prompt.ASK]
            if left == 1:
                messages.append(
                    {
                        "role": "system",
                        "content": "本轮最后一次调用。若仍有商家事实未处理，请调用写入工具；否则可自然答复或使用问题卡。",
                    }
                )
            raw = ""
            first_delta = None
            started = monotonic()
            try:
                async for kind, data in model.stream(messages, active_tools):
                    if kind == "reply":
                        reply, usage = data
                        record("model", monotonic() - started, first_delta)
                        _track(db, sid, usage, monotonic() - started, reply, first_delta)
                        break
                    raw += data
                    visible = safe_prefix(raw)
                    if (
                        visible.startswith(sent)
                        and len(visible) > len(sent)
                        and merchant_text(visible) == visible.strip()
                    ):
                        if first_delta is None:
                            first_delta = round(monotonic() - started, 3)
                        yield "assistant.delta", {"text": visible[len(sent) :]}
                        sent = visible
                else:
                    raise model.ModelError("未收到完整模型响应。")
            except (model.ModelError, httpx.HTTPError, ValueError, KeyError, TypeError, IndexError) as exc:
                record("model", monotonic() - started, first_delta)
                status = getattr(exc, "status", None)
                why = {
                    402: "对话服务余额不足，需由服务管理员充值后才能继续。回答已保留在聊天记录里，你可以直接编辑左侧档案。",
                    401: "对话服务认证失败，请联系管理员检查连接配置。回答已保留。",
                    403: "对话服务拒绝访问，请联系管理员检查权限。回答已保留。",
                    429: "对话服务正在限流，回答已保留，稍后可以继续。",
                }.get(status, "这条消息已保留，刚才没能生成完整回复。你可以继续补充或提问。")
                if changed_any:
                    why = "本轮已更新部分资料。" + why
                ui = {"interrupted": True}
                text = (sent + "\n" if sent else "") + why
                with db.edit(
                    sid,
                    "model.error",
                    message=why,
                    error_type=type(exc).__name__,
                    status=status,
                    seconds=round(monotonic() - started, 2),
                    reason=str(exc)[:100] if isinstance(exc, model.ModelError) else None,
                ):
                    pass
                break

            s = db.read(sid)
            if s["profile"]["revision"] != seen:
                # A human edited while we were waiting for the model. Never replay the old write intent.
                if sent:
                    yield "assistant.reset", {}
                    sent = ""
                if left == 1:
                    text = "刚刚已按你的手动修改更新档案。"
                    break
                seen = s["profile"]["revision"]
                messages = prompt.context(s, initial, left - 1)
                messages.insert(
                    1, {"role": "system", "content": "刚发生手工修改，勿覆盖或重写，按最新资料回复。"}
                )
                continue

            calls = reply.get("tool_calls") or []

            if not calls:
                text = (reply.get("content") or "").strip()
                text = re.sub(
                    r"<(?:think|analysis)>.*?(?:</(?:think|analysis)>|$)", "", text, flags=re.S
                ).strip()
                if re.match(r"^(?:```json)?\s*\{", text) and re.search(
                    r'"(?:tool_calls|function|arguments|operations|expected_revision)"', text
                ):
                    text = "刚才没能生成完整答复，输入已保留。可以继续聊。"
                    ui = {"interrupted": True}
                if (
                    unverified(text, initial)
                    and (not changed_any or rejected)
                    and user.get("action") != "manual"
                ):
                    text = (
                        clarification(rejected, user, s)
                        if rejected
                        else "这次没有改动档案。你想调整哪一条？"
                    )
                break

            intro_text = reply.get("content") or ""
            reply = {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": c.get("id") or uid(),
                        "type": "function",
                        "function": {
                            "name": c["function"]["name"],
                            "arguments": c["function"].get("arguments") or "{}",
                        },
                    }
                    for c in calls
                ],
            }
            calls = reply["tool_calls"]
            if sent:
                # A tool supersedes a draft. No arguments or discarded prose are part of the final answer.
                yield "assistant.reset", {}
                sent = ""
            messages.append(reply)
            trace_start = len(messages) - 1
            # Handle a combined write and follow-up only after the write succeeds.
            if len(calls) > 1:
                calls = sorted(
                    calls, key=lambda c: c["function"]["name"] in ("ask_merchant", "review_candidates")
                )
            write_ok = True
            for call in calls:
                fn = call["function"]["name"]
                tool_start = monotonic()
                try:
                    args = json.loads(call["function"]["arguments"] or "{}")
                    if not isinstance(args, dict):
                        raise ValueError("请使用对象参数")
                    if fn in ("ask_merchant", "review_candidates") and call is not calls[-1]:
                        raise ValueError("交互卡须作为最后一个工具调用，一轮只展示一张")
                    if fn == "ask_merchant":
                        if len(calls) > 1 and (
                            not write_ok
                            or any(t["function"]["name"] in ("web_search", "search_poi") for t in calls)
                        ):
                            raise ValueError("写入未完成，请先核对真实工具结果")
                        if args.get("field") == "company_address":
                            text = args.get("question")
                            if not isinstance(text, str) or not text.strip() or len(text) > 400:
                                raise ValueError("请提供需要核对的经营地址问题")
                            ui = {"mode": "address", "field": "company_address"}
                        else:
                            ui = interactions.question(args, s)
                            text, options = ui.pop("text"), ui.pop("options")
                        if (
                            intro_text
                            and not unverified(intro_text, initial)
                            and not re.search(
                                r"<|[{}]|(?:ask_merchant|apply_profile_patch|tool_calls|web_search)",
                                intro_text,
                            )
                        ):
                            intro = merchant_text(intro_text).strip()
                            if intro and intro not in text:
                                text = intro + "\n" + text
                        result = dict(displayed=True, question=text)
                    elif fn == "mark_topic":
                        with db.edit(sid, "topic") as s:
                            result = interactions.mark_topic(s, args.get("message_id"), args.get("status"))
                    elif fn == "set_collection":
                        if type(args.get("paused")) != bool:
                            raise ValueError("须指定暂停状态")
                        with db.edit(sid, "collection") as s:
                            s["stopped"] = args["paused"]
                        result = prompt.current(s)
                    elif fn == "review_candidates":
                        if not isinstance(args.get("ids"), list) or not all(
                            isinstance(q, str) for q in args["ids"]
                        ):
                            raise ValueError("请单独调用并提供候选 ID")
                        if user.get("action") == "later" and set(args["ids"]) & set(
                            s.get("deferred_reviews", [])
                        ):
                            raise ValueError("用户本轮已选择稍后核对，候选仍保留，请先处理当前意图")
                        if not set(args["ids"]) <= set(interactions.pending_ids(s)):
                            raise ValueError("候选已变更，请以最新档案为准")
                        card = interactions.offer(s, args["ids"])
                        if not card:
                            raise ValueError("没有这些待核对项")
                        text = (
                            args.get("text")
                            if isinstance(args.get("text"), str) and args["text"].strip()
                            else card["text"]
                        )
                        result = dict(displayed=card["review"])
                    elif fn == "get_brand_profile":
                        s = db.read(sid)
                        result = prompt.current(s)
                        seen = result["revision"]
                    elif fn == "apply_profile_patch":
                        if user.get("action") == "address" and user.get("applied"):
                            raise ValueError("已由商家提交地址，请使用最新档案")
                        yield "status", {"message": "正在把确认的内容写入档案…"}
                        s, fields, errors = patch(db, sid, args, user, seen)
                        seen = s["profile"]["revision"]
                        if fields:
                            changed_any = True
                            yield "profile.updated", dict(session=view(s), changed_fields=fields)
                        write_ok = bool(fields) and not errors
                        if fields:
                            rejected.clear()
                        rejected.extend(e["reason"] for e in errors)
                        followup = args.get("next_question")
                        if (
                            isinstance(followup, dict)
                            and len(calls) == 1
                            and fields
                            and not errors
                            and not rejected
                        ):
                            try:
                                ui = interactions.question(followup, s)
                            except ValueError as exc:
                                errors.append({"reason": str(exc)})
                            else:
                                text, options = ui.pop("text"), ui.pop("options")
                                if followup.get("field") == "company_address":
                                    options, ui = [], {"mode": "address", "field": "company_address"}
                        result = dict(changed=fields, errors=errors, latest=prompt.current(s))
                        if text:
                            result["displayed"] = text
                    elif fn in ("web_search", "search_poi") and left > 1:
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
                            site=args.get("site_name"),
                        )
                        yield "search.completed", {"search": r}
                        result = prompt.results(r)
                    else:
                        raise ValueError("该工具不可用，请基于当前档案收尾")
                except (ValueError, KeyError, TypeError) as exc:
                    why = str(exc) if isinstance(exc, ValueError) else "工具参数格式不正确"
                    write_ok = False
                    if fn == "apply_profile_patch":
                        rejected.append(why)
                    with db.edit(sid, "tool.rejected", tool=fn, reason=why) as s:
                        pass
                    seen = s["profile"]["revision"]
                    result = dict(error=why, latest=prompt.current(s))
                messages.append({"role": "tool", "tool_call_id": call["id"], "content": encode(result)})
                record("tool", monotonic() - tool_start)
                with db.edit(sid, "tool", name=fn, seconds=round(monotonic() - tool_start, 3)) as live:
                    if call is calls[-1]:
                        history = live.setdefault("tool_history", {})
                        records = history.setdefault(user["id"], [])
                        records.append(reply)
                        for item in messages[trace_start + 1 :]:
                            compact = json.loads(item["content"])
                            if isinstance(compact, dict):
                                compact = {k: v for k, v in compact.items() if k not in ("latest", "facts")}
                                if isinstance(compact.get("sources"), list):
                                    compact["sources"] = [
                                        {k: row[k] for k in ("id", "title", "url") if k in row}
                                        for row in compact["sources"][:5]
                                    ]
                            if isinstance(compact, dict) and not compact:
                                compact = {"read": True}
                            content = encode(compact)
                            if len(content) > 2400:
                                content = encode({"summary": content[:2000], "truncated": True})
                            records.append({**item, "content": content})
            if text:
                break

        s = db.read(sid)
        if card:
            text = card["text"] if ui.get("mode") or not text else text
            ui = {"review": card["review"]}
            options = []
        if rejected and not card and not changed_any and not ui.get("mode") and not ui.get("interrupted"):
            if not text or unverified(text, initial):
                text = clarification(rejected, user, s)

        if not text and changed_any and not rejected:
            text = "刚才的修改已保存。"
        if not text:
            text = "本轮还没处理完，你的消息已保留，可以继续聊。"
            ui = {"interrupted": True}
    if ui.get("mode") in ("single", "multi"):
        options = [opt for opt in options if merchant_text(opt) == opt]
        if not options:
            ui["mode"] = "free"
    if ui.get("mode") in ("single", "multi"):
        text = re.sub(r"（(?:可多选|多选|单选)）", "", text).strip() + (
            "（可多选）" if ui["mode"] == "multi" else "（单选）"
        )
    if ui.get("mode"):
        ui["topic"] = ui.get("topic") or text
    text = merchant_text(text)
    session = _finish(db, sid, dict(text=text.strip(), options=options, **ui))
    if sent and not text.startswith(sent):
        yield "assistant.reset", {}
        sent = ""
    if text.startswith(sent) and text[len(sent) :]:
        yield "assistant.delta", {"text": text[len(sent) :]}
    yield "turn.completed", {"session": session}
