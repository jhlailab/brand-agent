"""Per-answer bookkeeping. The chat message is the only authority for a merchant quote."""

import json
import re

from . import profile


def _legacy_items(s, msg):
    """Recover rejected adds from pre-ledger sessions, never commit a model suggestion here."""
    calls = {}
    for item in s.get("tool_history", {}).get(msg["id"], []):
        if item.get("role") == "assistant":
            for call in item.get("tool_calls", []):
                fn = call["function"]
                if fn["name"] == "apply_profile_patch":
                    try:
                        calls[call["id"]] = json.loads(fn["arguments"]).get("operations", [])
                    except (ValueError, TypeError, AttributeError):
                        continue
        if item.get("role") == "tool" and item.get("tool_call_id") in calls:
            try:
                result = json.loads(item["content"])
                ops = calls[item["tool_call_id"]]
                for error in result.get("errors", []):
                    op = ops[error["index"]]
                    value = op.get("value")
                    if op.get("op") == "add" and isinstance(value, str) and value and value in msg["text"]:
                        yield value
            except (ValueError, IndexError, KeyError, TypeError, AttributeError):
                continue


def begin(s, msg):
    """Link the original, immutable text to its question; keep individual answers addressable."""
    if (
        msg.get("role") != "user"
        or not msg.get("text")
        or msg.get("action")
        in {"confirm", "reject", "later", "skip", "na", "private", "manual", "address", "edit", "none"}
    ):
        return
    selected = msg.get("selected", []) if not msg.get("source_id") else []
    extra = msg.get("supplement") or ("" if selected else msg["text"])
    record = dict(
        message_id=msg["id"],
        question_id=msg.get("reply_to"),
        selected=selected,
        supplement=extra,
        saved=[],
        unresolved=[],
        reviewed=False,
    )
    s.setdefault("answers", {})[msg["id"]] = record
    for fact in s["profile"]["facts"]:
        if fact["evidence"].get("message_id") == msg["id"]:
            remember(s, msg, fact)


def remember(s, msg, fact):
    entry = s.get("answers", {}).get(msg["id"])
    if entry is None:
        return
    if not any(item["id"] == fact["id"] for item in entry["saved"]):
        entry["saved"].append({k: fact[k] for k in ("id", "field", "value", "status", "scope")})
    entry["unresolved"] = [q for q in entry["unresolved"] if q["value"] != fact["value"]]


def unfinished(s):
    """Read the real stored messages, including unresolved turns from older archives."""
    if s.get("stopped"):
        return []
    out = []
    messages = s["messages"]
    for index in range(len(messages) - 1, 0, -1):
        m = messages[index]
        if m["role"] != "user":
            continue
        work = s.get("answers", {}).get(m["id"])
        reply = messages[index + 1] if index + 1 < len(messages) else {}
        if work and (work.get("deferred") or (work.get("reviewed") and not work["unresolved"])):
            continue
        missing = list(work.get("unresolved", [])) if work else []
        if work is None and (m.get("question") or reply.get("interrupted")):
            missing = [{"value": v} for v in _legacy_items(s, m)]
        interrupted = reply.get("interrupted") or (
            reply.get("role") == "user" and not reply.get("action") == "manual"
        )
        if (
            not missing
            and not interrupted
            and (not work or work.get("reviewed") or index == len(messages) - 1)
        ):
            continue
        if m.get("action") in ("manual", "later", "skip", "na", "private", "none"):
            continue
        facts = [f for f in s["profile"]["facts"] if f["evidence"].get("message_id") == m["id"]]
        missing = [v for v in missing if not any(f["value"] == v["value"] for f in facts)]
        if not missing and not work and not interrupted:
            continue
        out.append(
            dict(
                message_id=m["id"],
                question_id=m.get("reply_to"),
                question=(m.get("question") or {}).get("text"),
                text=m["text"],
                selected=m.get("selected", []),
                supplement=m.get("supplement", ""),
                saved=[
                    dict(id=f["id"], field=f["field"], value=f["value"], status=f["status"]) for f in facts
                ],
                unresolved=missing,
                needs_interpretation=not work or not work.get("reviewed"),
            )
        )
        if len(out) == 8:
            break
    return out


def evidence(s, op, current):
    """Only permit literal, still-valid additions from an earlier merchant turn."""
    mid = op.get("message_id", current["id"])
    if mid == current["id"]:
        return current
    if op.get("source", "user") != "user" or op.get("op") != "add":
        raise ValueError("历史证据仅允许补录原话，编辑、移除和确认必须按当前指示执行")
    history = s["messages"]
    i = next((i for i, m in enumerate(history) if m["id"] == mid and m["role"] == "user"), None)
    if not i or history[i].get("action") in {
        "manual",
        "later",
        "skip",
        "private",
        "na",
        "none",
        "reject",
        "confirm",
        "address",
    }:
        raise ValueError("请使用本档案内商家实际回答的消息 ID")
    original = history[i]
    quote = profile._quote(op, original)
    value = op.get("value")
    if not isinstance(value, str) or not value.strip() or value not in quote:
        raise ValueError("历史补录必须逐字引用该条消息中的事实，不得改写")
    pending = next((item for item in unfinished(s) if item["message_id"] == mid), None)
    if not pending or (
        not pending["needs_interpretation"]
        and not any(item["value"] == value for item in pending["unresolved"])
    ):
        raise ValueError("只能补录当前档案中尚未处理的原始回答")
    if op.get("scope") and not isinstance(op["scope"], str):
        raise ValueError("请核实业务归属")
    field = op.get("field")
    if not isinstance(field, str) or field not in profile.FIELDS:
        raise ValueError("请核实原始事实的归属")
    clause = profile._clause(original["text"], value)
    if profile._DENIAL.search(clause) or profile._DENIAL.search(quote):
        raise ValueError("原话中存在否定或不确定语境，不能直接补录")
    if any(
        r["field"] == field and profile._key(r["value"]) == profile._key(value)
        for r in s["profile"].get("removed", [])
    ):
        raise ValueError("商家已修改或撤回该项，旧原话不再有效")
    for later in history[i + 1 :]:
        if later["role"] != "user":
            continue
        text = later["text"]
        if later.get("action") == "manual" and any(
            edit["revision"] == later.get("edit_revision")
            and any(row[0] == field and (field in profile.SINGLE or row[1] == value) for row in edit["old"])
            for edit in s.get("edits", [])
        ):
            raise ValueError("请尊重商家后续手动修改")
        if (
            value in text
            or (op.get("scope") and op["scope"] in text)
            or profile.FIELDS[field][0] in text
            or re.search("上条|上次|刚才|前面|上一条|刚刚|那条|那项", text)
        ):
            if (
                profile._DENIAL.search(text)
                or profile._CORRECTION.search(text)
                or re.search(r"取消|更正|说错|作废|改为|撤回|填错|别记|别写|不再做|不做了|不用记", text)
            ):
                raise ValueError("后续商家已更正或撤回，请使用更新后的回答")
    if field in profile.SINGLE and any(
        f["field"] == field and f["value"] != value and f["status"] == "confirmed"
        for f in s["profile"]["facts"]
    ):
        raise ValueError("该项已有确认内容，旧回答不能覆盖")
    return original


def update(s, outcome, op, current):
    mid = outcome.get("message_id", current["id"])
    msg = next((m for m in s["messages"] if m["id"] == mid and m["role"] == "user"), None)
    if (
        not msg
        or op.get("source", "user") != "user"
        or op.get("op") != "add"
        or "message_id" not in outcome
    ):
        return
    if mid not in s.get("answers", {}):
        begin(s, msg)
    entry = s.get("answers", {}).get(mid)
    if not entry:
        return
    if outcome["saved"]:
        fact = next((x for x in s["profile"]["facts"] if x["id"] == outcome.get("id")), None)
        if fact:
            remember(s, msg, fact)
            if mid != current["id"] and not entry["unresolved"]:
                entry["reviewed"] = True
                s.setdefault("open_questions", {}).pop(entry["question_id"], None)
        return
    value = op.get("value")
    if not isinstance(value, str) or not value.strip() or value not in msg["text"]:
        return
    if any(
        x["value"] == value and x["field"] == outcome.get("field") and x["status"] == "confirmed"
        for x in s["profile"]["facts"]
    ):
        return
    if not any(r["value"] == value for r in entry["unresolved"]):
        entry["unresolved"].append(
            dict(
                field=outcome.get("field"),
                value=value,
                reason=outcome.get("reason"),
                scope=op.get("scope"),
                message_id=mid,
            )
        )


def finish(state, reply):
    """Keep unfinished work separate from the outcome of the chat turn."""
    latest = state["messages"][-1]
    answer = state.get("answers", {}).get(latest["id"])
    if answer and not reply.get("interrupted") and not answer["unresolved"]:
        answer["reviewed"] = True
    if answer and answer["unresolved"]:
        return
    if (
        answer
        and answer["saved"]
        and not latest.get("unprocessed")
        and not latest.get("supplement")
        and not reply.get("interrupted")
    ):
        state.setdefault("open_questions", {}).pop(latest.get("reply_to"), None)
