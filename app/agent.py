"""A turn is a bounded native tool-calling loop shared by the UI and evaluation harness."""

import asyncio
import json
import re
from time import monotonic

import httpx

from . import interactions, model, profile, prompt, search
from .config import limits, public_config
from .store import encode, message, view, merchant_text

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
    confirmed = [v for k, v in result["payload"].items() if v and k in profile.REQUIRED]
    return "档案已保存。" + ("、".join(confirmed) + "。" if confirmed else "") + "随时可以继续补充。"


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


def site_name(text):
    match = re.search(
        r"(?:我们|我|旗下|自营|还有|运营|做了|有个|一个|一个叫|个)?(?:网站|平台|子品牌|官网)"
        r"(?:的名字|名称|名)?(?:叫做|叫|是|为|[:：])+\s*[「“《]?"
        r"([\w\u3400-\u9fff.-]{2,40})(?=[」”》\s，,、。；;！!]|$)", text
    )
    if match and not re.search(r"不|别搜|不要|竞品|同行|不是|[?？]", text):
        return match[1]
    return None


async def lookup(db, sid, kind, query, city="", *, initial=False, site=None):
    s = db.read(sid)
    brand = view(s)["export"]["payload"]["name"]
    if site and kind == "web":
        if not isinstance(site, str) or not re.fullmatch(r"[\w.-]{2,40}", site) or not any(
            m["role"] == "user" and site in m["text"] for m in s["messages"]
        ):
            raise ValueError("请使用商家提过的网站名")
        brand = site
        query = site + " 官网"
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
        reply["text"] = merchant_text(reply["text"])
        answer = message("assistant", reply["text"].strip())
        answer.update(reply, revision=s["profile"]["revision"])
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
    resume = bool(
        re.search(
            r"继续.*(?:完善|采集|提问|补充|聊|问|收集)|恢复.*(?:采集|提问)|^继续[吧。！]*$", user["text"]
        )
    )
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
        if card.get("source_ids"):
            card["text"] = "请先核对门店名称和经营地址，选中后确认即可。（单选）"
        card["text"] = (_search_note(s) if initial else "") + card["text"]
        session = _finish(db, sid, card)
        yield "assistant.delta", {"text": card["text"]}
        yield "turn.completed", {"session": session}
        return
    stop = not initial and bool(STOP.search(user["text"]))
    summarize = not initial and bool(SUMMARY.fullmatch(user["text"]))
    if stop or re.fullmatch(r"先这样|暂停(?:一下|采集|提问)?[吧。！]*", user["text"]):
        stop = True
        with db.edit(sid, "stop") as s:
            s["stopped"] = True

    text, options, sent = "", [], ""
    ui = {}
    cfg = public_config()
    s = db.read(sid)
    ceiling = min(8, cfg["limits"]["turn"])
    if stop and (
        STOP.fullmatch(user["text"])
        or user["text"].startswith(("先这样", "暂停"))
        and len(user["text"]) <= 5
    ):
        text = summary(s)
    elif not cfg["model_ready"]:
        text = "助手暂时无法连接，消息已保留。"
    elif not ceiling:
        text = "服务暂时繁忙，消息已保留，稍后可以继续聊天。"
    else:
        site = None if initial or s["stopped"] else site_name(user["text"])
        missing_site = False
        if site and not any(r["query"] == site + " 官网" and r["status"] in ("success", "empty")
                            for r in s["searches"] if r["kind"] == "web"):
            yield "status", {"message": f"正在查找「{site}」的公开介绍…"}
            try:
                result = await lookup(db, sid, "web", site + " 官网", site=site)
                yield "search.completed", {"search": result}
                missing_site = not result["sources"]
                s = db.read(sid)
            except ValueError:
                missing_site = True
        messages = prompt.context(s, initial, ceiling)
        if missing_site:
            messages.append({
                "role": "system",
                "content": "新网站尚无可靠检索结果。处理本轮明确事实后，优先询问网址或首页名称，允许直接回答。不要仅凭名称猜服务或重复搜索。",
            })
        seen = s["profile"]["revision"]
        changed_any = bool(user.get("applied"))
        pending_before = set(interactions.pending_ids(s)) if not card else set()
        rejected = []
        retried = False
        card = None
        for step in range(ceiling):
            left = ceiling - step
            if not _reserve(db, sid, "model"):
                text = "助手暂时繁忙，消息已保留，稍后可以继续聊天。"
                break
            progress = "正在核对资料…" if initial else "正在理解你的回答…"
            if step:
                progress = "正在根据最新档案整理下一问…" if changed_any else "正在核对回答中的细节…"
            yield "status", {"message": progress}
            state = db.read(sid)
            if seen != state["profile"]["revision"]:
                seen = state["profile"]["revision"]
                messages = prompt.context(state, initial, left)
            active_tools = [*prompt.TOOLS, prompt.ASK]
            if missing_site:
                active_tools = [t for t in active_tools if t["function"]["name"] != "web_search"]
            if user.get("action") == "address" and user.get("applied"):
                active_tools = [t for t in active_tools if t["function"]["name"] != "apply_profile_patch"]
            if left == 1:
                messages.append(
                    {
                        "role": "system",
                        "content": "本轮最后一次调用。若仍有商家事实未处理，请调用写入工具；否则可自然答复或使用问题卡。",
                    }
                )
            raw = ""
            started = monotonic()
            try:
                async for kind, data in model.stream(messages, active_tools):
                    if kind == "reply":
                        reply, usage = data
                        _track(db, sid, usage, monotonic() - started, reply)
                        break
                    raw += data
                else:
                    raise model.ModelError("未收到完整模型响应。")
            except (model.ModelError, httpx.HTTPError, ValueError, KeyError, TypeError, IndexError) as exc:
                status = getattr(exc, "status", None)
                why = {
                    402: "对话服务余额不足，需由服务管理员充值后才能继续。回答已保留在聊天记录里，你可以直接编辑左侧档案。",
                    401: "对话服务认证失败，请联系管理员检查连接配置。回答已保留。",
                    403: "对话服务拒绝访问，请联系管理员检查权限。回答已保留。",
                    429: "对话服务正在限流，回答已保留，稍后可以继续。",
                }.get(status, "这条消息已保留，刚才没能生成完整回复。你可以继续补充或提问。")
                if status is None and changed_any and not rejected and not user.get("supplement"):
                    why = "刚才确认的资料已收好，还有什么想补充或调整的吗？"
                elif status is None and isinstance(exc, model.ModelError):
                    why = "刚才的回复没能生成完整。你的原话已保留，可以接着聊。"
                if changed_any and status:
                    why = "本轮已更新部分资料。" + why
                ui = {"interrupted": True}
                text = why
                with db.edit(
                    sid, "model.error", message=why, error_type=type(exc).__name__, status=status,
                    seconds=round(monotonic() - started, 2),
                    reason=str(exc)[:100] if isinstance(exc, model.ModelError) else None,
                ):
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

            if not calls:
                text, options = parse_reply(reply.get("content") or "")
                if (
                    not initial
                    and user.get("action") in ("confirm", "address", "select")
                    and changed_any
                    and not text
                ):
                    text = "已保存你确认的资料。"

                if s["stopped"] and not summarize and "？" in text:
                    text = (
                        text.split("？")[0].rsplit("。", 1)[0] + "。"
                        if "。" in text.split("？")[0]
                        else "采集已暂停，随时可以继续维护资料。"
                    )
                    options = []
                unproven = unverified(text, initial) and not changed_any
                address = interactions.is_address(text) or bool(
                    re.search(r"(?:路|街|巷|区).{1,35}(?:号|楼|店)", text)
                    and re.search("点击|选择|勾选|点选", text)
                )
                invalid_question = not address and (
                    bool(
                        re.search(
                            r"请.{0,6}(?:点击|点选|选择|勾选)|[点勾]选|按下方|点击下方|下列选项|以下选项|下面选项",
                            text,
                        )
                    )
                    or (not summarize and bool(re.search(r"[？?]|请.{0,6}(?:补充|填写)", text)))
                    or bool(options)
                )
                if address:
                    text, options, ui = (
                        "请核对实际经营地址。不同来源或日期的记录可能有变化，请以当前经营地点为准。",
                        [],
                        {"mode": "address"},
                    )
                if (
                    invalid_question
                    and not options
                    and not re.search("请.{0,6}(?:点击|点选|选择|勾选)|[点勾]选|按下方|选项", text)
                    and (
                        s["stopped"]
                        or re.search(r"[?？]|为什么|怎么理解|帮我|解释|举例|如何|不懂", user["text"])
                    )
                ):
                    invalid_question = False
                if invalid_question and left > 1 and not retried:
                    retried = True
                    messages.append(
                        {
                            "role": "system",
                            "content": "上条采集问题缺少可操作选项。请调用 ask_merchant 提供具体可选答案。若是答疑或汇总可直接陈述。",
                        }
                    )
                    text, options = "", []
                    continue
                if invalid_question:
                    text, options = "目前了解的内容已整理好，还有什么想补充或修改的吗？", []
                    ui = {}
                    break
                remaining_topics = prompt.coverage(s)["basics"]
                collecting = (
                    initial
                    or user.get("action")
                    in ("select", "custom", "confirm", "address", "skip", "na", "private")
                    or changed_any
                )
                early_close = bool(
                    remaining_topics
                    and collecting
                    and not s["stopped"]
                    and not summarize
                    and not options
                    and not ui
                    and not re.search(
                        r"不知道|不清楚|不确定|别问|不用问|不要问|只改|只需要|帮我|先这样|先到这",
                        user["text"],
                    )
                    and not re.search(
                        r"具体是指|我理解|没关系|指的是|能理解|不太确定|是什么意思|冲突|想确认|不清楚", text
                    )
                )
                if (unproven or early_close) and left > 1 and not retried:
                    retried = True
                    messages.append(
                        {
                            "role": "system",
                            "content": "根据真实写入情况自然回应。若正在采集且仍有可了解的基础信息，请调用 ask_merchant 选一个具体问题衔接，无需商家点击继续。答疑、整理或暂停可直接答复。",
                        }
                    )
                    text, options = "", []
                    continue
                if unproven:
                    text, options = "我保留了原来的资料。你可以直接告诉我想改哪一句。", []
                if options:
                    ui = {"mode": "single", "topic": text}
                break

            messages.append(reply)
            # Handle a combined write and follow-up only after the write succeeds.
            if len(calls) == 2 and {c["function"]["name"] for c in calls} == {"apply_profile_patch", "ask_merchant"}:
                calls = sorted(calls, key=lambda c: c["function"]["name"])
            for call in calls:
                fn = call["function"]["name"]
                args = {}
                try:
                    args = json.loads(call["function"]["arguments"] or "{}")
                    if not isinstance(args, dict):
                        raise ValueError("请使用对象参数")
                    if fn == "ask_merchant":
                        if s["stopped"]:
                            raise ValueError("已暂停提问，请处理完请求后自然回复")

                        if len(calls) != 1 and not (
                            len(calls) == 2 and calls[0]["function"]["name"] == "apply_profile_patch"
                            and changed_any and not rejected and not interactions.pending_ids(s)
                        ):
                            raise ValueError("请先完成资料更新，再根据最新档案单独提问")
                        if args.get("field") == "company_address" or interactions.is_address(
                            str(args.get("question", ""))
                        ):
                            ui = {"mode": "address"}
                            text = (
                                "请核对实际经营地址。不同来源或日期的记录可能有变化，请以当前经营地点为准。"
                            )
                            break
                        ui = interactions.question(args, s)
                        text = (
                            ui.pop("text")
                            + {"single": "（单选）", "multi": "（可多选）", "free": ""}[ui["mode"]]
                        )
                        options = ui.pop("options")
                        break
                    if fn == "set_collection":
                        if type(args.get("paused")) != bool:
                            raise ValueError("须指定暂停状态")
                        with db.edit(sid, "collection") as s:
                            s["stopped"] = args["paused"]
                        result = prompt.current(s)
                    elif fn == "review_candidates":
                        if len(calls) != 1 or not isinstance(args.get("ids"), list):
                            raise ValueError("请单独调用并提供候选 ID")
                        card = interactions.offer(s, args["ids"])
                        if not card:
                            raise ValueError("没有这些待核对项")
                        text = args.get("text") or card["text"]
                        break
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
                        if fields:
                            rejected.clear()
                        rejected.extend(e["reason"] for e in errors)
                        followup = args.get("next_question")
                        if (isinstance(followup, dict) and len(calls) == 1 and fields and not errors
                                and not interactions.pending_ids(s) and not s["stopped"] and not summarize
                                and not interactions.is_address(str(followup.get("question", "")))):
                            try:
                                ui = interactions.question(followup, s)
                            except ValueError as exc:
                                errors.append({"reason": str(exc)})
                            else:
                                text = ui.pop("text")
                                options = ui.pop("options")
                                break
                        result = dict(changed=fields, errors=errors, latest=prompt.current(s))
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
                    if fn == "ask_merchant":
                        if retried or left <= 1:
                            question = args.get("question") if isinstance(args, dict) else None
                            if (isinstance(question, str) and "？" in question and len(question) < 150
                                    and not re.search(r"点击|选项|点选|单选|多选|勾选|改写|整理成|改成|说法|是否一致", question)
                                    and not rejected):
                                text = question
                            else:
                                text = "目前了解的内容已整理好，还有什么想补充或修改的吗？"
                            ui = {}
                            break
                        retried = True
                    if fn == "apply_profile_patch":
                        rejected.append(why)
                    with db.edit(sid, "tool.rejected", tool=fn, reason=why) as s:
                        pass
                    seen = s["profile"]["revision"]
                    result = dict(error=why, latest=prompt.current(s))
                messages.append({"role": "tool", "tool_call_id": call["id"], "content": encode(result)})
            if text:
                break

        s = db.read(sid)
        new = set(interactions.pending_ids(s)) - pending_before
        if not card and new and not ui.get("mode"):
            card = interactions.offer(s, new, first=initial)
        if card:
            text = card["text"] if ui.get("mode") or not text else text
            ui = {"review": card["review"], **({"interrupted": True} if ui.get("interrupted") else {})}
            options = []
        if rejected and not card and not changed_any and not ui.get("mode") and not ui.get("interrupted"):
            if not text or unverified(text, initial):
                text = clarification(rejected, user, s)

        if (missing_site and site and not card and not ui.get("interrupted") and not rejected
                and not s["stopped"] and not summarize and not re.search("网址|域名|链接|首页", text)
                and not re.search("总结|修改|删除|怎么|为什么|[?？]", user["text"])):
            text = f"我还没查到能核实「{site}」的网页。方便发一下网址或首页上的完整名称吗？"
            options, ui = [], {"mode": "free"}
        if not text and changed_any:
            text = "刚才的修改已保存。还有什么想补充或修改的吗？"
        if not text:
            text = "这条消息我还没理解完整。你可以说说想改哪处，或者直接问我。"
            ui = {}
    s = db.read(sid)
    if initial:
        note = _search_note(s)
        if not note and not ui.get("review"):
            note = "查到了一些公开信息，还不能确定是否属于这家品牌。"
        text = note + text
    if view(s)["export"]["compatible"] and not s.get("notified") and not s["stopped"]:
        with db.edit(sid, "compatible") as s:
            s["notified"] = True
        if not ui.get("mode"):
            text += "\n资料可以导出了。"
    if ui.get("mode") in ("single", "multi") and (
        not options or not all(merchant_text(o) == o for o in options)
    ):
        options = [o for o in options if merchant_text(o) == o]
        if not options:
            text, ui = "目前了解的内容已整理好，还有什么想补充或修改的吗？", {}
    if ui.get("mode") in ("single", "multi"):
        text = re.sub(r"（(?:可多选|多选|单选)）", "", text).strip() + (
            "（可多选）" if ui["mode"] == "multi" else "（单选）"
        )
    if ui.get("mode"):
        ui["topic"] = ui.get("topic") or text
    text = merchant_text(text)
    session = _finish(db, sid, dict(text=text.strip(), options=options, **ui))
    for pos in range(0, len(text), 30):
        yield "assistant.delta", {"text": text[pos : pos + 30]}
    yield "turn.completed", {"session": session}
