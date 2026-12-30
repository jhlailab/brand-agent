"""Bind replies to server-side facts, sources and choices that the merchant actually saw."""

import re

from . import profile
from .config import limits
from .search import _norm
from .store import message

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


def respond(s, text, action):
    """Runs inside the same short transaction as appending the user message."""
    p = s["profile"]
    prev = s["messages"][-1]
    clicked = action is not None
    if not action:
        action = _affirmative(text, prev, p)
    if not action:
        return message("user", text), []
    kind = action["kind"]
    if (
        prev["role"] != "assistant"
        and kind not in ("retry", "extend", "confirm", "edit", "reject", "later")
    ) or (clicked and (action["message_id"] != prev["id"] or action["expected_revision"] != p["revision"])):
        raise profile.ConflictError("问题已更新，请按最新档案操作")
    if kind == "extend":
        extra = s.setdefault("extra", {})
        for k in ("model", "web", "poi"):
            extra[k] = extra.get(k, 0) + limits()[k]
        last = next((m for m in reversed(s["messages"]) if m["role"] == "user"), prev)
        if prev.get("retry") or prev["role"] == "user":
            return {**last, "retrying": True}, []
        return message("user", "已同意追加额度，请继续"), []
    if kind == "retry":
        last = next(m for m in reversed(s["messages"]) if m["role"] == "user")
        return {**last, "retrying": True}, []
    if (
        kind in ("skip", "na", "private", "none", "custom", "select")
        and prev.get("revision", p["revision"]) != p["revision"]
    ):
        raise profile.ConflictError("问题已过期，请重新提问")
    changed = []
    if kind == "edit":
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
        shown = set(pending_ids(s)) if clicked else set(prev.get("review", []))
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
        if prev.get("source_ids"):
            source_id = prev["source_ids"][indices[0]]
            place = next((src for src in available_sources(s) if src["id"] == source_id), None)
            if not place:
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
    else:
        raise ValueError("不支持的回答方式")
    if prev.get("mode") and kind in ("select", "skip", "none", "custom", "na", "private"):
        user["question"] = {
            k: prev[k] for k in ("text", "topic", "mode", "options", "field", "scope") if k in prev
        }
        s.setdefault("responses", []).append(
            dict(topic=prev.get("topic") or prev["text"], result=kind, answer=user["text"][:300])
        )
    if kind in ("confirm", "reject", "edit", "later"):
        user["reviewed"] = (
            [dict(field=f["field"], value=f["value"], scope=f["scope"]) for f in chosen]
            if kind in ("confirm", "reject")
            else []
        )
    user.update(action=kind, reply_to=prev["id"], applied=list(dict.fromkeys(changed)))
    return user, user["applied"]


def question(args, state):
    """Validate a model-authored question. The labels are suggestions until selected."""
    text, mode = args.get("question"), args.get("mode")
    values = args.get("options", [])
    if (
        not isinstance(text, str)
        or not text.strip()
        or len(text) > 400
        or mode not in ("single", "multi", "free")
    ):
        raise ValueError("请提出一个简短的具体问题并给出回答方式")
    if re.search(r"复述|逐字|请回复[「“]|请照着|品牌定位|撰写|请补充.{0,15}、", text):
        raise ValueError("换成一个商家能直接点选回答的具体经营问题，不要求复述")
    if not isinstance(values, list):
        raise ValueError("选项须为短语数组")
    options = []
    for item in values:
        if not isinstance(item, str):
            continue
        item = item.strip()
        if 0 < len(item) <= 70 and item not in options and not FALLBACK.fullmatch(item):
            options.append(item)
    field = args.get("field")
    if not isinstance(field, str) or field not in DIRECT or mode == "free":
        field = None
    if mode == "multi" and field == "industry":
        field = None
    if field:
        known = {
            f["value"]
            for f in state["profile"]["facts"]
            if f["field"] == field and f["status"] == "confirmed"
        }
        if field in profile.SINGLE and known:
            raise ValueError("该项已确认，请选其他具体问题")
        options = [opt for opt in options if opt not in known]
        if any(
            opt in ("对", "是", "是的", "否", "没有", "有", "不是", "正确", "不正确", "都可以", "都有")
            for opt in options
        ):
            field = None
    if mode != "free" and not options:
        raise ValueError("请给出紧扣问题的非敏感、具体回答选项")
    meta = {k: str(args.get(k) or "")[:300] for k in ("topic", "purpose", "grounding", "reason", "scope")}
    meta["topic"] = meta["topic"] or text
    if any(
        r["topic"] == meta["topic"] and r["result"] in ("private", "na") for r in state.get("responses", [])
    ):
        raise ValueError("该主题不适用或不便透露")
    return dict(
        text=text.strip(), mode=mode, options=options[:16] if mode != "free" else [], field=field, **meta
    )
