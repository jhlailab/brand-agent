"""Bind replies to server-side facts, sources and choices that the merchant actually saw."""

import re

from . import profile

from .search import _norm
from .store import message, merchant_text

# These fields can safely use a plain clicked label as evidence. Richer answers go through the agent.
DIRECT = {"industry", "main_products", "brand_features", "target_customers", "feature_details"}
YES = re.compile(
    r"(?:对|对的|是|是的|就是这家|就是这个|没错|正确|都正确|全部正确|都对|确认|确认无误|都没问题|全部确认|没问题|是这家|对就是这家|是的就是这家)"
)
FALLBACK = re.compile(
    r"^(?:其他.*|其它.*|都不是|以上都不是|都不选|不确定|不知道|暂不提供|跳过.*|自定义.*|自己填.*|我来填.*|稍后再说)$"
)


def available_sources(s):
    excluded = set(s.get("rejected_sources", []))
    return [src for result in s["searches"] for src in result["sources"] if src["id"] not in excluded]


def pending_ids(s):
    return [f["id"] for f in s["profile"]["facts"] if f["status"] == "pending"]


def offer(s, ids, *, first=False):
    """Offer one coherent source at a time. Never include a hidden row in a confirmation."""
    pending = [f for f in s["profile"]["facts"] if f["status"] == "pending" and f["id"] in ids]
    if not pending:
        return None
    group = pending[0]["evidence"].get("source_id")
    shown = [f["id"] for f in pending if group and f["evidence"].get("source_id") == group] or [
        pending[0]["id"]
    ]
    if group:
        origin = "高德地图" if pending[0]["source"] == "poi" else "公开网页"
        intro = (
            f"在{origin}找到了相关资料，请核对下面的内容。"
            if first
            else f"{origin}还提供了这些线索，哪些符合实际？"
        )
    else:
        intro = "我把这部分整理成了候选，请看看是否准确。"
    return dict(text=intro, review=shown)


def discovery(s):
    """Resolve the identity before proposing facts. Treat similar names as clues, not aliases."""
    p = s["profile"]
    name = profile.export_profile(p)["payload"]["name"]
    sources = available_sources(s)
    places = [
        x
        for x in sources
        if x["kind"] == "poi"
        and x.get("name_match") != "near"
        and name
        and _norm(name) in _norm(x["title"])
    ]
    if not places:
        return None, None
    single = places[0]
    corroborated = any(
        x["kind"] == "web" and _norm(single["title"]) in _norm(x["title"] + " " + x["content"])
        for x in sources
    )
    if len(places) == 1 and (_norm(name) == _norm(single["title"]) or corroborated):
        return single, None
    choices = [f"{x['title']} · {x.get('address') or x.get('city') or '位置待核实'}" for x in places]
    question = (
        "找到几家名称相近的商家，你经营的是哪一家？"
        if len(places) > 1
        else "找到一家名称相近的商家，是这家吗？"
    )
    return None, dict(text=question, options=choices, mode="single", source_ids=[x["id"] for x in places])


def prefill(s, place):
    """Use only the original POI title/address. Classifications remain clues for the model."""
    p = s["profile"]
    name = profile.export_profile(p)["payload"]["name"]
    changed = []
    for field, value in (("name", place["title"]), ("company_address", place.get("address"))):
        if not value or (field == "name" and _norm(name) == _norm(value)):
            continue
        if any(f["field"] == field and (field != "name" or f["status"] == "pending") for f in p["facts"]):
            continue
        op = dict(op="add", field=field, source="poi", source_id=place["id"], value=value, quote=value)
        try:
            changed += profile.apply(
                p, [op], p["revision"], message={"text": ""}, sources=available_sources(s)
            )
        except ValueError:
            # A manual edit, a rejected candidate or an address exemption always wins.
            continue
    return changed


def _can_confirm(facts, chosen):
    if len(chosen) == 1:
        return True
    for f in chosen:
        if (
            f["field"] in profile.SINGLE
            and sum(other["field"] == f["field"] and other["status"] == "pending" for other in facts) > 1
        ):
            return False
    return (
        not any(f["sensitive"] for f in chosen)
        and len({f["evidence"].get("source_id") for f in chosen}) == 1
        and bool(chosen[0]["evidence"].get("source_id"))
    )


def _affirmative(text, previous, p):
    answer = re.sub(r"[，,。.!！\s]", "", text)
    if not YES.fullmatch(answer) or previous.get("revision") != p["revision"]:
        return None
    shown = previous.get("review", [])
    facts = [f for f in p["facts"] if f["status"] == "pending" and f["id"] in shown]
    if (
        facts
        and len(facts) == len(shown)
        and not any(f["sensitive"] for f in facts)
        and _can_confirm(p["facts"], facts)
    ):
        if "这家" in answer:
            names = [f["id"] for f in facts if f["field"] == "name"]
            return {"kind": "confirm", "fact_ids": names} if names else None
        return {"kind": "confirm", "fact_ids": shown}
    if len(previous.get("source_ids", [])) == 1:
        return {"kind": "select", "indices": [0]}
    return None


def business_question(question):
    """Legacy industry cards sometimes actually ask which services the merchant provides."""
    if question.get("field") != "industry":
        return False
    subject = question.get("text", "").splitlines()[-1]
    return bool(re.search(r"业务|主营|经营项目|产品|服务项目|提供.{0,6}服务", subject)) and not re.search(
        r"所属行业|属于.{0,4}行业|行业分类|行业大类", subject
    )


def answer_field(question):
    if business_question(question):
        return "main_products"
    return question.get("field")


def correction_context(state, user):
    """Resolve actual messages within this archive and revision, never trust tool-supplied context."""
    turns = state["messages"]
    if turns[-1]["id"] == user["id"]:
        turns = turns[:-1]
    result = dict(user)
    if turns and turns[-1]["role"] == "assistant" and turns[-1]["id"] == user.get("reply_to"):
        result["question"] = turns[-1]
    else:
        result.pop("question", None)
    prior = []
    for m in reversed(turns):
        if (
            m["role"] == "assistant"
            and m.get("revision", state["profile"]["revision"]) != state["profile"]["revision"]
        ):
            break
        if m["role"] == "user":
            prior.append(m)
            if len(prior) == 4:
                break
    result["_prior_users"] = prior
    return result


def respond(s, text, action):
    """Runs inside the same short transaction as appending the user message."""
    p = s["profile"]
    prev = s["messages"][-1]
    clicked = action is not None

    if not action:
        free = message("user", text)
        if prev.get("role") == "assistant":
            free["reply_to"] = prev["id"]
            if prev.get("mode") and not prev.get("superseded"):
                free["question"] = {
                    k: prev[k]
                    for k in (
                        "id",
                        "text",
                        "field",
                        "mode",
                        "topic",
                        "scope",
                        "options",
                        "revision",
                        "goal",
                        "edit_id",
                    )
                    if k in prev
                }
                free["in_context_of"] = prev["text"]
        return free, []
    kind = action["kind"]
    if (prev["role"] != "assistant" and kind not in ("confirm", "edit", "reject", "later")) or (
        clicked
        and (
            prev.get("superseded")
            or action["message_id"] != prev["id"]
            or action["expected_revision"] != p["revision"]
        )
    ):
        raise profile.ConflictError("问题已更新，请按最新档案操作")
    if (
        kind in ("skip", "na", "private", "none", "custom", "select")
        and prev.get("revision", p["revision"]) != p["revision"]
    ):
        raise profile.ConflictError("问题已过期，请重新提问")
    changed = []
    if kind == "address":
        ids = action["fact_ids"]
        if len(ids) > 1:
            raise ValueError("请只确认一个地址")
        valid = {v["id"] for v in current_places(s)}
        if prev.get("mode") == "address" and (
            prev.get("revision") != p["revision"]
            or (ids and (ids[0] not in prev.get("place_ids", valid) or ids[0] not in valid))
        ):
            raise profile.ConflictError("门店候选已变化，请按最新结果核对")
        place = next(
            (
                x
                for x in available_sources(s)
                if ids == [x["id"]] and x["kind"] == "poi" and x.get("poi_id") and x.get("address")
            ),
            None,
        )
        if ids and not place:
            raise profile.ConflictError("该门店地址已过期，请重新搜索")
        value = place["address"] if place else text
        if not value:
            raise ValueError("请选择门店或填写实际地址")
        user = message(
            "user", ("确认高德门店 " + place["title"] + "，" if place else "确认经营地址为") + value
        )
        existing = profile._confirmed(p, "company_address")
        op = (
            dict(op="edit", id=existing[0]["id"], value=value)
            if existing
            else dict(op="add", field="company_address", value=value)
        )
        changed = profile.apply(p, [op], p["revision"])
        fact = profile._confirmed(p, "company_address")[0]
        if not changed:
            p["revision"] += 1
        if place:
            if place.get("name_match") in ("exact", "contains"):
                p["selected_source_id"] = place["id"]
            else:
                p.pop("selected_source_id", None)
            fact.update(
                source="poi",
                evidence=dict(
                    source_id=place["id"],
                    title=place["title"],
                    poi_id=place["poi_id"],
                    url=place["url"],
                    at=place["at"],
                    quote=value,
                    confirmation=dict(message_id=user["id"], via="address_card"),
                ),
            )
            user["source_id"] = place["id"]
        else:
            p.pop("selected_source_id", None)
            fact["evidence"].update(message_id=user["id"], quote=value)
        changed = ["company_address"]
    elif kind == "edit":
        ids = action["fact_ids"]
        if len(ids) != 1 or ids[0] not in pending_ids(s):
            raise profile.ConflictError("候选已失效")
        fact = profile._fact(p, ids[0])
        op = (
            dict(op="confirm", id=ids[0])
            if text == fact["value"]
            else dict(op="edit", id=ids[0], value=text)
        )
        changed = profile.apply(p, [op], p["revision"])
        user = message("user", "修改并确认" + profile.FIELDS[fact["field"]][0] + "为" + text)
    elif kind in ("later", "skip", "na", "private", "custom", "none"):
        if kind == "later" and not prev.get("review"):
            raise ValueError("本条没有待核对的候选")
        user = message(
            "user",
            {
                "later": "稍后核对",
                "skip": "先跳过",
                "na": "不适用",
                "private": "不方便透露",
                "custom": text,
                "none": "以上都不是",
            }[kind],
        )
        if kind == "custom" and not text:
            raise ValueError("请填写回答")
        if kind == "none" and prev.get("source_ids"):
            s["rejected_sources"] = list(set(s.get("rejected_sources", [])) | set(prev["source_ids"]))
    elif kind in ("confirm", "reject"):
        ids = action.get("fact_ids", [])
        shown = set(prev.get("review", []))
        chosen = [f for f in p["facts"] if f["id"] in ids and f["status"] == "pending"]
        if not ids or not set(ids) <= shown or len(chosen) != len(ids):
            raise profile.ConflictError("候选资料已变更，请查看最新档案")
        if kind == "confirm" and not _can_confirm(p["facts"], chosen):
            raise ValueError("请分开核对不同来源及敏感内容")
        reject_brand = (
            kind == "reject"
            and text == "不是这个品牌"
            and any(f["source"] in profile.EXTERNAL for f in chosen)
        )
        if reject_brand:
            excluded = {f["evidence"]["source_id"] for f in chosen if f["source"] in profile.EXTERNAL}
            subjects = {
                _norm(x["title"])
                for x in available_sources(s)
                if x["kind"] == "poi" and x["id"] in excluded
            }
            for x in available_sources(s):
                if x["kind"] == "web" and any(
                    name in _norm(x["title"] + " " + x["content"]) for name in subjects
                ):
                    excluded.add(x["id"])
            s["rejected_sources"] = list(set(s.get("rejected_sources", [])) | excluded)
            if p.get("selected_source_id") in excluded:
                p.pop("selected_source_id")
        user = message(
            "user",
            ("不是这个品牌" if reject_brand else "这项不正确")
            if kind == "reject"
            else ("全部正确" if set(ids) == shown else "确认所选资料"),
        )
        if not clicked:
            user["text"] = text
        if reject_brand:
            ids = [
                f["id"]
                for f in p["facts"]
                if f["status"] == "pending" and f["evidence"].get("source_id") in excluded
            ]
        changed = profile.apply(p, [{"op": kind, "id": i} for i in ids], p["revision"])
        user.update(fact_ids=ids)
        user["selected"] = [(f["scope"] + " · " if f.get("scope") else "") + f["value"] for f in chosen]
        for f in p["facts"]:
            if f["id"] in ids:
                f["evidence"]["confirmation"] = dict(message_id=user["id"], via="review")
    elif kind == "select":
        opts = prev.get("options", [])
        indices = action.get("indices", [])
        if (
            not indices
            or len(set(indices)) != len(indices)
            or any(i < 0 or i >= len(opts) for i in indices)
            or (prev.get("source_ids") and len(indices) > 1)
        ):
            raise ValueError("请从当前问题中选择有效选项")
        if prev.get("revision", p["revision"]) != p["revision"]:
            raise profile.ConflictError("档案刚刚修改过，请继续对话或要求重新提问")
        if prev.get("mode") == "single" and len(indices) > 1:
            raise ValueError("请只选择一项")
        labels = [opts[i] for i in indices]
        if len(labels) > 1 and any(
            re.fullmatch(r"没有|都没有|不适用|以上都不是|无|均无|都不做|都不提供", v) for v in labels
        ):
            raise ValueError("否定选项请单独提交")
        if not clicked:
            text = ""
        user = message("user", "、".join(labels) + ("。" + text if text else ""))
        user["selected"] = labels
        user["supplement"] = text
        user["question"] = {
            k: prev[k]
            for k in ("text", "topic", "mode", "options", "field", "scope", "atomic")
            if k in prev
        }
        if prev.get("mode") == "single" and len(indices) > 1:
            raise ValueError("这道问题只能选择一项")
        if (
            clicked
            and not text
            and not prev.get("source_ids")
            and prev.get("mode") == "single"
            and (
                prev.get("edit_id")
                or prev.get("goal") == "name"
                or prev.get("field") == "name"
                or prev.get("topic") in ("公司名称", "品牌名称", "企业名称")
            )
        ):
            targets = profile._confirmed(p, "name")
            target = profile._fact(p, prev["edit_id"]) if prev.get("edit_id") else next(iter(targets), None)
            user["question"].update(
                id=prev["id"],
                revision=prev.get("revision"),
                goal=prev.get("goal"),
                edit_id=prev.get("edit_id"),
            )
            user["reply_to"] = prev["id"]
            if target and target["value"] != labels[0] and not FALLBACK.fullmatch(labels[0]):
                op = dict(op="edit", id=target["id"], value=labels[0], quote=labels[0])
                evidence = correction_context(s, user)
                if profile._contextual_edit(p, target, op, evidence, labels[0]):
                    try:
                        changed = profile.apply(p, [op], p["revision"], message=evidence)
                    except profile.ConflictError:
                        raise
                    except ValueError as exc:
                        user["edit_issue"] = str(exc)
        elif prev.get("source_ids"):
            source_id = prev["source_ids"][indices[0]]
            place = next((src for src in available_sources(s) if src["id"] == source_id), None)
            if not place or source_id not in {v["id"] for v in current_places(s)}:
                raise profile.ConflictError("门店候选已失效")
            s["rejected_sources"] = list(
                set(s.get("rejected_sources", [])) | (set(prev["source_ids"]) - {source_id})
            )
            p["selected_source_id"] = source_id
            changed = prefill(s, place)
            user["source_id"] = source_id
            # The button displays the exact store name and street, never an inferred category.
            if clicked:
                ids = [
                    f["id"]
                    for f in p["facts"]
                    if f["status"] == "pending"
                    and f["evidence"].get("source_id") == source_id
                    and f["field"] in changed
                    and f["value"] in labels[0]
                ]
                if ids:
                    profile.apply(p, [{"op": "confirm", "id": i} for i in ids], p["revision"])
                    for f in p["facts"]:
                        if f["id"] in ids:
                            f["evidence"]["confirmation"] = dict(message_id=user["id"], via="store_choice")
        elif (
            answer_field(prev) in DIRECT
            and not prev.get("edit_id")
            and prev.get("atomic", True)
            and (not prev.get("scope") or prev.get("scope") in prev["text"])
            and not text
            and not re.search(r"哪款|哪种产品的|针对|其中|仅限|是否|有没有|哪一项业务", prev["text"])
        ):
            field = answer_field(prev)
            scope = prev.get("scope") or None
            if scope and field not in profile.SCOPED:
                scope = None
            for v in labels:
                if (
                    profile._sensitive(field, v)
                    or profile._DENIAL.search(v)
                    or re.fullmatch(r"是|是的|对|好|有|没有|否|都行|其他|同意|确认|按需|以上都不是", v)
                    or re.search(r"仅|只限|须|起订|不含|[？?，。；]|(?:元|折|年|小时)$", v)
                    or FALLBACK.fullmatch(v)
                    or re.search(r"承诺|资质|保证|专利|认证|资深|获奖|授权|免费|全国|首家|上门", v)
                ):
                    continue

                try:
                    changed += profile.apply(
                        p,
                        [dict(op="add", field=field, value=v, scope=scope, quote=v, source="user")],
                        p["revision"],
                        message=user,
                    )
                except ValueError:
                    continue
    else:
        raise ValueError("不支持的回答方式")
    if kind == "select" and not prev.get("source_ids"):
        # Check this turn's writes, since the same label can describe two different services.
        user["unprocessed"] = [
            v
            for v in labels
            if not any(
                f["value"] == v
                and f["field"] == ("name" if "name" in changed else answer_field(prev))
                and f["evidence"].get("message_id") == user["id"]
                for f in p["facts"]
            )
        ]
    if prev.get("mode") and kind in ("select", "skip", "none", "custom", "na", "private"):
        if "question" not in user:
            user["question"] = {
                k: prev[k]
                for k in ("text", "topic", "mode", "options", "field", "scope", "atomic")
                if k in prev
            }
        if kind in ("skip", "na", "private") or (
            kind == "select" and changed and not user.get("unprocessed") and not user.get("supplement")
        ):
            s.setdefault("open_questions", {}).pop(prev["id"], None)
        s.setdefault("responses", []).append(
            dict(
                topic=prev.get("topic") or prev["text"],
                field=prev.get("field"),
                goal=prev.get("goal"),
                scope=prev.get("scope"),
                message_id=prev["id"],
                clicked=user["id"] if kind == "skip" else None,
                result="submitted" if kind == "custom" else kind,
                answer=user["text"][:300],
            )
        )
    if kind in ("confirm", "reject", "edit"):
        s["deferred_reviews"] = [q for q in s.get("deferred_reviews", []) if q in pending_ids(s)]
    if kind == "later":
        s["deferred_reviews"] = list(
            dict.fromkeys([*s.get("deferred_reviews", []), *prev.get("review", [])])
        )
    if kind in ("confirm", "reject", "edit", "later"):
        user["reviewed"] = (
            [dict(field=f["field"], value=f["value"], scope=f["scope"]) for f in chosen]
            if kind in ("confirm", "reject")
            else []
        )
    if user.get("question"):
        for k in ("goal", "revision", "edit_id"):
            if k in prev:
                user["question"][k] = prev[k]
        user["question"]["id"] = prev["id"]
    user.update(action=kind, reply_to=prev["id"], applied=list(dict.fromkeys(changed)))
    return user, user["applied"]


def is_address(text):
    return bool(
        re.search(r"地址|门牌|具体位置|经营地点|门店位置|门店在哪|哪家门店|哪一家店|哪家分店", text)
        and re.search(r"[?？]|点选|点击|选择|选中|核对|确认|填写|请提供", text)
    )


def current_places(state):
    latest = next((r for r in reversed(state["searches"]) if r["kind"] == "poi"), None)
    if not latest or latest.get("status") != "success":
        return []
    excluded = set(state.get("rejected_sources", []))
    return [
        x
        for x in latest["sources"]
        if x.get("poi_id")
        and x.get("address")
        and x.get("title")
        and x.get("id")
        and x["id"] not in excluded
        and x.get("kind") == "poi"
        and merchant_text(x["address"]) == x["address"]
        and merchant_text(x["title"]) == x["title"]
    ]


class InvalidCard(ValueError):
    """The model may repair one unusable collection question in this turn."""


def question(args, state):
    try:
        return _question(args, state)
    except ValueError as exc:
        raise InvalidCard(str(exc)) from exc


def _question(args, state):
    """Validate a model-authored question. The labels are suggestions until selected."""
    text, mode = args.get("question"), args.get("mode")
    values = args.get("options", [])
    if isinstance(text, str):
        text = merchant_text(text).strip()
        if not text or text == "资料已保留，可以继续聊天。":
            raise ValueError("请重新提供面向商家的问题，不含内部参数")
    if mode not in ("single", "multi"):
        raise ValueError("仅支持 single 或 multi，请围绕本题生成两项以上具体答案")
    if (
        mode in ("single", "multi")
        and args.get("field") == "company_address"
        and isinstance(text, str)
        and text.strip()
        and len(text) <= 400
        and text.count("？") + text.count("?") <= 1
    ):
        places = current_places(state)
        if places:
            return dict(
                text=text,
                mode="address",
                field="company_address",
                options=[],
                place_ids=[p["id"] for p in places],
            )
        raise ValueError(
            "最新查询没有可用地址，请换成能点选的经营区域或经营方式问题，使用 context，不猜具体地址。"
        )
    if not isinstance(text, str) or not text.strip() or len(text) > 400:
        raise ValueError("请提出一个简短的具体问题并给出回答方式")
    if text.count("？") + text.count("?") > 1:
        raise ValueError("只提供一个简短的采集问题，不在问题后重复举例")
    if not isinstance(values, list):
        raise ValueError("选项须为短语数组")
    options = []
    for item in values:
        if not isinstance(item, str):
            continue
        item = item.strip()
        if merchant_text(item) != item or re.search(
            r"自[己行]填|手动输入|直接输入|自行输入|自己写|自定义回答", item
        ):
            continue
        if re.fullmatch(
            r"不适用|不便透露|不方便透露|以上都不是|不想透露|以上都不符合|不清楚|不方便回答", item
        ):
            continue
        if (
            0 < len(item) <= 70
            and profile._key(item)
            and profile._key(item) not in {profile._key(v) for v in options}
            and not FALLBACK.fullmatch(item)
            and not re.fullmatch("不适用|不方便透露|以上都不是|不便透露|不方便透露.*|不方便说|不想说", item)
        ):
            options.append(item)
    goal = args.get("goal")
    if goal is not None and (not isinstance(goal, str) or goal not in profile.FIELDS):
        raise ValueError("请标明实际采集的主题")
    field = answer_field({"text": text, "field": args.get("field")})
    if (
        mode == "single"
        and not args.get("edit_id")
        and field
        in (
            "main_products",
            "brand_features",
            "target_customers",
            "feature_details",
        )
    ):
        if not re.search(r"唯一|只能|最常|最大|最多|最主要|首选|第一位|优先选|只能选一|占比最高", text):
            mode = "multi"
    topic_key = field if isinstance(field, str) and field in profile.FIELDS else None
    if not isinstance(field, str) or field not in DIRECT:
        field = None
    if mode == "multi" and field == "industry":
        field = None
    scope = str(args.get("scope") or "").strip()
    if scope in ("无", "通用", "全店", "全品牌"):
        scope = ""
    if field in profile.SCOPED and scope and scope not in text:
        raise ValueError("请在问题中写清具体是哪项业务，不要求商家在选项中重复业务名称")
    if (
        field in profile.SCOPED
        and scope
        and not any(scope in m["text"] for m in state["messages"] if m["role"] == "user")
        and not any(
            scope in (f.get("scope"), f["value"])
            for f in state["profile"]["facts"]
            if f["status"] == "confirmed"
        )
    ):
        field = None
    if field:
        known = {
            f["value"]
            for f in state["profile"]["facts"]
            if f["field"] == field and f["status"] == "confirmed" and (f["scope"] or "") == scope
        }
        if field in profile.SINGLE and known and not args.get("edit_id"):
            raise ValueError("该项已确认，请选其他具体问题")
        if not args.get("edit_id"):
            options = [opt for opt in options if opt not in known]
        if any(
            opt in ("对", "是", "是的", "否", "没有", "有", "不是", "正确", "不正确", "都可以", "都有")
            for opt in options
        ):
            field = None
    if len(options) < 2:
        raise ValueError("同一主题需要至少两个不同的具体选项，请换个容易选择的角度")
    edit_id = args.get("edit_id")
    if edit_id:
        fact = profile._fact(state["profile"], edit_id)
        if fact["field"] != (topic_key or goal) or fact["status"] != "confirmed":
            raise ValueError("请标明待改条目的真实主题")
        field = None
    for m in reversed(state["messages"]):
        if m["role"] != "assistant" or not m.get("mode") or edit_id:
            continue
        prior = m["text"].splitlines()[-1].removesuffix("（单选）").removesuffix("（可多选）")
        if m.get("topic") == text or prior == text or prior.endswith(text):
            raise ValueError("此前已问过这个问题，利用已有回答，确有缺口再换一个新角度")
    meta = {k: str(args.get(k) or "")[:300] for k in ("topic", "purpose", "grounding", "reason", "scope")}
    meta["scope"] = scope[:300]
    meta["topic"] = meta["topic"] or text
    return dict(
        text=text.strip(),
        mode=mode,
        options=options[:16],
        edit_id=edit_id,
        field=field or topic_key,
        goal=topic_key or goal,
        atomic=bool(field),
        **meta,
    )


def mark_topic(state, message_id, status):
    allowed = {"open", "answered", "unknown", "skip", "na", "private"}
    if not isinstance(status, str) or status not in allowed:
        raise ValueError("无效的话题处理状态")
    question = next(
        (m for m in state["messages"] if m["id"] == message_id and m["role"] == "assistant"), None
    )
    if not question or not question.get("mode"):
        raise ValueError("找不到对应的问题")
    record = dict(
        message_id=message_id, topic=question.get("topic") or question["text"], field=question.get("field")
    )
    previous = next((r for r in state.get("responses", []) if r.get("message_id") == message_id), {})
    if (
        previous.get("result") == "skip"
        and previous.get("clicked")
        and status != "skip"
        and previous["clicked"] == state["messages"][-1]["id"]
    ):
        raise ValueError("商家仅跳过了当前问题，请保持延后并改问其他基础主题")
    record.update(
        goal=question.get("goal"),
        clicked=previous.get("clicked"),
        revision=question.get("revision"),
        id=message_id,
        text=question["text"],
        scope=question.get("scope"),
    )
    active = state.setdefault("open_questions", {})
    for answer in state.get("answers", {}).values():
        if answer.get("question_id") != message_id:
            continue
        if status == "answered" and answer["unresolved"]:
            raise ValueError("还有未核实的补充，请先处理或澄清")
        if status in ("skip", "na", "private", "unknown"):
            answer["deferred"] = True
        elif status == "answered":
            answer["reviewed"] = True
    if status == "open":
        active[message_id] = record
    else:
        active.pop(message_id, None)
    responses = state.setdefault("responses", [])
    responses[:] = [r for r in responses if r.get("message_id") != message_id]
    responses.append(dict(**record, result=status))
    return dict(**record, result=status)
