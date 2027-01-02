"""A turn is a bounded native tool-calling loop shared by the UI and evaluation harness."""

import asyncio
import json
import re
from time import monotonic

import httpx

from . import answers, interactions, model, profile, prompt, search
from .config import limits, public_config
from .runs import record
from .store import encode, message, view, merchant_text, public_content, uid

CLAIM = re.compile(
    r"已(?:经)?(?:帮你|为你|替你|将.{0,18})?(?:记好|登记|记下|记录|记入|存入|写入|填好|填入|添加|录入|补上|补充|更新|修改|改成|删除|移除|删掉|确认了)|(?:记录|改好|记下|记好|写入|补上|补充|删掉|移除|更新|修改|删除|加上)了"
)


def safe_prefix(raw):
    """Emit verified clauses and the safe prefix of the current unfinished clause."""
    block = re.search(
        r"<|[{}\x60\[]|ask_merchant|apply_profile_patch|web_search|tool_calls|额度|模型调用|工具调用|必填|调用次数",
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
    """Keep the original batch validator. Only independent adds may succeed separately."""
    ops = args.get("operations")
    expected = args.get("expected_revision")
    if type(expected) is not int or expected != seen:
        raise profile.ConflictError("请按最新 revision 重新决策")
    if not isinstance(ops, list) or not 1 <= len(ops) <= 40 or not all(isinstance(op, dict) for op in ops):
        raise ValueError("请提供 1 到 40 条操作")
    outcomes = []
    with db.edit(sid, "agent.patch", outcomes=outcomes) as s:
        p = s["profile"]
        if p["revision"] != expected:
            raise profile.ConflictError("请重新读取档案")
        sources = interactions.available_sources(s)
        failed = set()
        queue = []
        independent = all(op.get("op") == "add" for op in ops)

        for index, proposed in enumerate(ops):
            op = dict(proposed)
            row = dict(
                index=index,
                field=op.get("field"),
                value=op.get("value"),
                id=op.get("id"),
                status="rejected",
                saved=False,
            )
            outcomes.append(row)
            try:
                original = answers.evidence(s, op, user)
                row["message_id"] = original["id"]
                if op.get("source", "user") == "user":
                    if not op.get("quote") or (
                        op.get("op") == "edit"
                        and isinstance(op.get("value"), str)
                        and op["value"] in user["text"]
                    ):
                        op["quote"] = original["text"]
                    # Older cards sometimes used the industry slot for a business question.
                    question = original.get("question") or {}
                    value = op.get("value")
                    if (
                        op.get("op") == "add"
                        and op.get("field") == "industry"
                        and interactions.answer_field(question) == "main_products"
                        and isinstance(value, str)
                        and value in original["text"]
                        and (
                            value in original.get("selected", [])
                            or re.search(
                                r"(?:也|还)?(?:有做|做|经营|提供|有).{0,8}" + re.escape(value),
                                profile._clause(original["text"], value),
                            )
                        )
                        and "行业" not in profile._clause(original["text"], value)
                    ):
                        row["requested_field"] = "industry"
                        op["field"] = row["field"] = "main_products"
                if op.get("op") == "add":
                    field = op.get("field")
                    if not isinstance(field, str) or field not in profile.FIELDS:
                        raise ValueError("请核对事实归属")
                    value = profile._clean(op.get("value"))
                    scope = op.get("scope") or None
                    if scope and not isinstance(scope, str):
                        raise ValueError("业务归属须为文本")
                    same = next(
                        (
                            f
                            for f in profile._active(p, field)
                            if profile._scoped_key(f["value"], f["scope"])
                            == profile._scoped_key(value, scope)
                            and f["status"] == "confirmed"
                        ),
                        None,
                    )
                    if same and op.get("source", "user") == "user":
                        profile._quote(op, original)
                        if value not in op["quote"]:
                            raise ValueError("请按原文引用具体内容")
                        row.update(status="existing", saved=True, id=same["id"], field=same["field"])
                        continue
                queue.append((op, original, row))
            except (TypeError, ValueError) as exc:
                row["reason"] = str(exc)
                failed.add(index)

        changed = []
        if failed and not independent:
            for _, _, row in queue:
                row["reason"] = "关联操作尚未通过校验，未提交整组修改"
        elif queue:

            def commit(batch):
                changed.extend(
                    profile.apply(
                        p,
                        [o for o, _, _ in batch],
                        p["revision"],
                        message=(
                            interactions.correction_context(s, batch[0][1])
                            if any(o.get("op") == "edit" for o, _, _ in batch)
                            else batch[0][1]
                        ),
                        sources=sources,
                    )
                )
                for op, original, row in batch:
                    target = next((f for f in p["facts"] if f["id"] == op.get("id")), None)
                    if op.get("op") in ("add", "edit"):
                        target = next(
                            (
                                f
                                for f in p["facts"]
                                if f["field"] == op.get("field", row["field"])
                                and f["value"] == op.get("value")
                                and (f.get("scope") == op.get("scope") or not op.get("scope"))
                            ),
                            target,
                        )
                    if target:
                        row.update(
                            id=target["id"],
                            field=target["field"],
                            value=target["value"],
                            scope=target.get("scope"),
                            status=target["status"],
                            saved=True,
                        )
                    else:
                        row.update(status="applied", saved=True)

            def reject(batch, exc):
                for op, original, row in batch:
                    row["reason"] = str(exc)
                    existing = [
                        f
                        for f in p["facts"]
                        if f["id"] == op.get("id")
                        or (
                            f["field"] == op.get("field")
                            and (f["field"] in profile.SINGLE or f["value"] == op.get("value"))
                        )
                    ]
                    row["existing"] = [
                        {k: f[k] for k in ("id", "field", "value", "status", "scope")} for f in existing
                    ]

            # Preserve single-revision batch semantics for all operations quoting the same turn.
            if len({msg["id"] for _, msg, _ in queue}) == 1:
                try:
                    commit(queue)
                except profile.ConflictError:
                    raise
                except ValueError as exc:
                    if not independent or len(queue) == 1:
                        reject(queue, exc)
                    else:
                        for item in queue:
                            try:
                                commit([item])
                            except ValueError as err:
                                reject([item], err)
            elif independent:
                for item in queue:
                    try:
                        commit([item])
                    except ValueError as exc:
                        reject([item], exc)
            else:
                raise ValueError("历史补录请与本轮更正分别提交")
        for item, op in zip(outcomes, ops):
            answers.update(s, item, op, user)
    return s, list(dict.fromkeys(changed)), [r for r in outcomes if not r["saved"]], outcomes


def card_text(body, question, initial=False, *, response=""):
    """Preserve a conversational reply separately from the one collection question."""
    if not isinstance(response,str):
        response=""
    intro = public_content(response or body or "").strip()
    if not intro or unverified(intro,initial) or "<" in intro or "tool_calls" in intro:
        return question
    if response:
        if intro in question:
            return question
        if question in intro:
            intro=intro.split(question,1)[0].strip()
        return (intro+"\n\n" if intro else "")+question
    # Split by sentence boundary, not by whether two paraphrases share words.
    statements = []
    for part in re.split(r"(?<=[。！？!?])|\n", intro):
        if "?" in part or "？" in part:
            break
        if part.strip().endswith(("。", "！", "!")):
            statements.append(part.strip())
    intro = "".join(statements)
    if not intro or intro in question:
        return question
    return intro + "\n" + question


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
    manual = (
        kind == "poi"
        and not initial
        and isinstance(query, str)
        and any(m["role"] == "user" and query.strip() in m["text"] for m in s["messages"][-2:])
    )
    if not brand or not isinstance(query, str) or (not manual and brand.casefold() not in query.casefold()):
        raise ValueError("检索须包含当前完整品牌名称")
    if not isinstance(city, str) or len(city) > 30:
        raise ValueError("请提供简短城市名")
    if not initial:
        if any(
            (r["kind"], r["query"], r.get("city") or "") == (kind, query.strip(), city.strip())
            for r in s["searches"]
            if r["status"] in ("success", "empty")
            and (kind != "poi" or r.get("turn_id") == s["messages"][-1]["id"])
        ):
            raise ValueError("本次检索已有结果，请直接利用，不再重复调用")
    t = monotonic()
    if _reserve(db, sid, kind):
        if initial:
            try:
                # Bound each provider independently, keeping evidence from the faster one.
                async with asyncio.timeout(18):
                    result = await search.search(kind, query, city, brand=brand)
            except (TimeoutError, httpx.HTTPError, OSError, ValueError, RuntimeError, KeyError, TypeError):
                result = dict(
                    kind=kind,
                    provider="",
                    status="error",
                    query=query,
                    city=city,
                    sources=[],
                    message="本次未能取得公开信息，可以继续聊。",
                )
        else:
            result = await search.search(kind, query, city, brand=brand, manual=manual)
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
    result["turn_id"] = s["messages"][-1]["id"]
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
            answer["card_question"]=answer["text"].splitlines()[-1]
            active = s.setdefault("open_questions", {})
            for mid, question in list(active.items()):
                if question["text"] == answer["card_question"] or (
                    question.get("topic")
                    and question["topic"] == answer.get("topic")
                    and question.get("scope") == answer.get("scope")
                    and question.get("field") == answer.get("field")
                ):
                    active.pop(mid)
            active[answer["id"]] = {
                k: answer.get(k)
                for k in ("id", "field", "goal", "topic", "text", "scope", "revision", "edit_id")
            }
            active[answer["id"]]["text"]=answer["card_question"]
        answers.finish(s, answer)
        s["messages"].append(answer)
    return view(s)


async def run(db, sid, user, initial):
    if initial:
        yield "status", {"message": "正在查找高德门店和公开网页…"}
        async for event in initial_search(db, sid, user["text"]):
            yield event
        yield "initial.ready", {}
        user = {**user, "text": ""}  # The initial name isn't evidence for any additional fact.
    s = db.read(sid)
    card = None
    if not initial and user.get("source_id") and not user.get("supplement"):
        card = interactions.offer(
            s,
            [f["id"] for f in s["profile"]["facts"] if f["evidence"].get("source_id") == user["source_id"]],
            first=True,
        )
    if card:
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
        no_evidence = initial and not any(r["sources"] for r in s["searches"])
        if initial:
            # One matching name may supply candidates. The assistant still
            # decides whether they are relevant enough to present right now.
            with db.edit(sid, "search.match") as s:
                place, _ = interactions.discovery(s)
                fields = interactions.prefill(s, place) if place else []
            if fields:
                yield "profile.updated", dict(session=view(s), changed_fields=fields)
        messages = prompt.context(s, initial, ceiling)
        seen = s["profile"]["revision"]
        changed_any = bool(user.get("applied"))

        rejected = []
        attempted = {}
        repair = False
        repaired = False
        topic_open = False
        merchant_asks = any(c in user["text"] for c in "？?")
        responding = merchant_asks and not initial and not user.get("selected")
        response = ""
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
            if initial:
                # Opening already has both searches. Never ask a provider twice during setup.
                active_tools = [
                    tool
                    for tool in active_tools
                    if tool["function"]["name"] not in ("search_poi", "web_search")
                ]
                if not step and no_evidence:
                    active_tools = [prompt.opening_question()]
            if (
                not step
                and user.get("action") == "skip"
                and not state.get("stopped")
                and not state.get("collection_complete")
            ):
                # The click already deferred this question. A pure skip has no prose to interpret.
                gap = prompt.coverage(state)
                if any(gap["goals"][k] != "skip" for k in gap["remaining"]):
                    active_tools = [prompt.ASK]
            if repair:
                messages.append(
                    dict(
                        role="system",
                        content="仅修正上次拟问的问题。保留主题，展示至少两个有依据、可以实际选择的答案。不要重复写入或检索。",
                    )
                )
                active_tools = [prompt.ASK]
                repair = False
                repaired = True
            if left == 1:
                messages.append(
                    {
                        "role": "system",
                        "content": "最后一步，先处理明确事实，写入时合并 next_question 或同一回复末尾调用 ask_merchant。不要只标记话题。尊重暂停、跳过和用户当前意图。",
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
                text = public_content(text).strip()
                if not text:
                    text = "刚才没能生成完整答复，输入已保留。可以继续聊。"
                    ui = {"interrupted": True}
                # Plain answers are valid in chat. A collection request without a card gets
                # at most one chance to return actionable choices, never an open text form.
                active = not s.get("stopped") and not s.get("collection_complete")
                collecting = (
                    initial
                    or user.get("action") in ("select", "skip", "confirm", "address")
                    or ((state.get("open_questions") or user.get("question")) and not merchant_asks)
                    or changed_any
                )
                plain_request = (
                    (collecting and not (topic_open or responding) and any(c in text for c in "？?"))
                    or (
                        not merchant_asks
                        and text.rstrip().endswith(("？", "?"))
                        and any(label in text for label, _ in profile.FIELDS.values())
                    )
                    or (
                        collecting
                        and not (topic_open or responding)
                        and any(
                            v in text
                            for v in (
                                "请填写",
                                "请提供",
                                "请补充",
                                "请直接输入",
                                "请告诉我",
                                "您直接打",
                                "直接填入",
                            )
                        )
                    )
                )
                if active and not ui.get("interrupted") and plain_request:
                    if not repaired and left > 1:
                        if sent:
                            yield "assistant.reset", {}
                            sent = ""
                        messages.append(
                            {
                                "role": "system",
                                "content": "刚才的采集问题没有卡片。按原主题用 ask_merchant 给商家具体可选答案。原草稿："
                                + text[:400],
                            }
                        )
                        repair = True
                        continue
                    text = "这次没能生成合适的候选，刚才的回答已经保留。"
                    ui = {"interrupted": True}
                if (
                    unverified(text, initial)
                    and (not changed_any or rejected)
                    and user.get("action") != "manual"
                ):
                    # A topic acknowledgement can share a reply with a useful answer.
                    # Discard only the unverified claim, never redirect a skip to editing.
                    text = "".join(
                        part for part in re.split(r"(?<=[。！？\n])", text) if not unverified(part, initial)
                    ).strip()
                    if not text:
                        if rejected:
                            text = clarification(rejected, user, s)
                        elif user.get("action") == "skip":
                            text = "这题先放一放。"
                        else:
                            text = "刚才那条消息还在聊天里，档案暂时保留原来的内容。"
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
            # Keep the streamed prefix until the final message is known. The final
            # reconciliation resets only a genuinely replaced draft.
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
                        if s.get("stopped"):
                            raise ValueError("商家已暂停主动提问，请直接回应当前意图。")
                        if no_evidence and (
                            args.get("mode") not in ("single", "multi")
                            or args.get("field") == "company_address"
                        ):
                            raise ValueError("还未查到可核实的主体，请就实际经营提出一个带具体选项的问题")
                        if len(calls) > 1 and (
                            not write_ok
                            or any(t["function"]["name"] in ("web_search", "search_poi") for t in calls)
                        ):
                            raise ValueError("写入未完成，请先核对真实工具结果")
                        ui = interactions.question(args, s)
                        text, options = ui.pop("text"), ui.pop("options")
                        answer_body = args.get("response") or response or (intro_text if topic_open or responding else "")
                        text = card_text(intro_text, text, initial, response=answer_body)
                        result = dict(displayed=True, question=text)
                    elif fn == "mark_topic":
                        with db.edit(sid, "topic") as s:
                            result = interactions.mark_topic(s, args.get("message_id"), args.get("status"))
                            if result["result"]=="open":
                                topic_open=True
                                if intro_text:
                                    response=intro_text
                            result["coverage"] = prompt.coverage(s)
                            if not s.get("stopped") and result["coverage"]["remaining"]:
                                result["guidance"] = (
                                    "这次先完整回答用户，允许纯聊天，不用立刻出题。"
                                    if topic_open else "尊重当下意图，承接刚才的业务回答，跳过时换题。"
                                )
                    elif fn == "set_collection":
                        with db.edit(sid, "collection") as s:
                            result = prompt.collection(s, user, args)
                    elif fn == "review_candidates":
                        if not isinstance(args.get("ids"), list) or not all(
                            isinstance(q, str) for q in args["ids"]
                        ):
                            raise ValueError("请单独调用并提供候选 ID")
                        if user.get("action") == "later" and set(args["ids"]) & set(
                            s.get("deferred_reviews", [])
                        ):
                            raise ValueError("用户本轮已选择稍后核对，候选仍保留，请先处理当前意图")
                        if (
                            initial
                            and args["ids"]
                            and set(args["ids"])
                            <= {
                                src["id"]
                                for src in interactions.available_sources(s)
                                if src["kind"] == "poi"
                            }
                        ):
                            # Only expose original POI labels and their matching IDs.
                            _, candidates = interactions.discovery(s)
                            if not candidates or not set(args["ids"]) <= set(candidates["source_ids"]):
                                raise ValueError("请使用可消歧的真实门店，或用经营线索澄清主体")
                            if not isinstance(args.get("text"), str) or not args["text"].strip():
                                raise ValueError("请说明需要区分的商家")
                            text = args["text"].strip()
                            options = candidates["options"]
                            ui = {"mode": "single", "source_ids": candidates["source_ids"]}
                            result = dict(displayed=ui["source_ids"])
                        elif not set(args["ids"]) <= set(interactions.pending_ids(s)):
                            raise ValueError("候选已变更，请以最新档案为准")
                        else:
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
                        if "name" in user.get("applied", []) and any(
                            isinstance(op, dict)
                            and (
                                op.get("field") == "name"
                                or op.get("id") == (user.get("question") or {}).get("edit_id")
                            )
                            and op.get("op") in ("edit", "delete")
                            for op in (args.get("operations") or [])
                        ):
                            raise ValueError("已按商家的点选更新名称，按最新档案回应，无需再操作名称")
                        signature = json.dumps(args.get("operations"), sort_keys=True, ensure_ascii=False)
                        if signature in attempted:
                            raise ValueError(
                                "相同操作已经处理过。请利用前一次的结果，避免重写，先回应用户并承接原主题"
                            )
                        attempted[signature] = True
                        s, fields, errors, outcomes = patch(db, sid, args, user, seen)
                        seen = s["profile"]["revision"]
                        if fields:
                            changed_any = True
                            yield "profile.updated", dict(session=view(s), changed_fields=fields)
                        write_ok = not errors and all(item["saved"] for item in outcomes)
                        if write_ok and not any(a["unresolved"] for a in answers.unfinished(s)):
                            rejected.clear()
                        rejected.extend(e["reason"] for e in errors)
                        followup = args.get("next_question")
                        if (
                            isinstance(followup, dict)
                            and len(calls) == 1
                            and write_ok
                            and not rejected
                            and not s.get("stopped")
                        ):
                            try:
                                ui = interactions.question(followup, s)
                            except interactions.InvalidCard as exc:
                                errors.append(
                                    {
                                        "reason": str(exc)
                                        + "。只修正下一题，保留原主题，勿重写已成功的操作。"
                                    }
                                )
                                if not repaired and left > 1:
                                    repair = True
                                else:
                                    text = "刚才的输入已保留，下一题暂时没能生成合适的选项。"
                            else:
                                text, options = ui.pop("text"), ui.pop("options")
                                answer_body = followup.get("response") or response or (intro_text if topic_open or responding else "")
                                text = card_text(intro_text, text, initial, response=answer_body)
                        result = dict(
                            changed=fields,
                            errors=errors,
                            outcomes=outcomes,
                            unfinished_answers=answers.unfinished(s),
                            latest=prompt.current(s),
                        )
                        if text:
                            result["displayed"] = text
                    elif fn in ("web_search", "search_poi") and left > 1 and not initial:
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
                        s = db.read(sid)
                        result = prompt.results(r)
                    else:
                        raise ValueError("该工具不可用，请基于当前档案收尾")
                except (ValueError, KeyError, TypeError) as exc:
                    if isinstance(exc, interactions.InvalidCard):
                        if not repaired and left > 1:
                            repair = True
                        else:
                            text = "这次没能生成合适的候选，刚才的消息已保留。"
                            ui = {"interrupted": True}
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

        if (
            not text
            and changed_any
            and not rejected
            and not answers.unfinished(s)
            and not user.get("supplement")
        ):
            text = "刚才的修改已保存。"
        if not text and response and not unverified(response, initial):
            text=public_content(response)
        if not text:
            text = "这条回答已保留。刚才没能整理完，你接着说时我会先核对这条补充。"
            ui = {"interrupted": True}
    if ui.get("mode") in ("single", "multi"):
        if len(options) < (1 if ui.get("source_ids") else 2) or any(
            merchant_text(opt) != opt for opt in options
        ):
            text, options, ui = "暂时没有合适的候选，已保留你刚才的消息。", [], {"interrupted": True}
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
