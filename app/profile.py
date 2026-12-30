"""档案事务的纯函数部分。所有写入（含模型调用）经过同一组校验。"""

from __future__ import annotations

import re
from copy import deepcopy
from datetime import UTC, datetime
from unicodedata import normalize
from urllib.parse import urlsplit
from uuid import uuid4

FIELDS = {
    "name": ("公司名称", 100),
    "industry": ("所属行业", 100),
    "company_address": ("公司地址", 200),
    "main_products": ("主营产品", 500),
    "brand_features": ("品牌特点", 1000),
    "feature_details": ("特点详情", 3000),
    "average_order_value": ("客单价", 100),
    "target_customers": ("客户类型", 500),
    "brand_positioning": ("品牌定位", 200),
}
REQUIRED = tuple(FIELDS)[:5]
SINGLE = {"name", "industry", "company_address", "average_order_value"}
EXTERNAL = {"web", "poi"}
SCOPED = {"brand_features", "feature_details", "target_customers"}


class ConflictError(ValueError):
    """客户端基于旧快照写入。"""


def _now():
    return datetime.now(UTC).isoformat()


def _clean(value, label="内容", limit=3000):
    if not isinstance(value, str) or not value.strip() or "\0" in value or len(value.strip()) > limit:
        raise ValueError(f"{label}须为 1 至 {limit} 字的文本")
    return value.strip()


def _key(value):
    return re.sub(r"[\s。！!，,、；;]+", "", normalize("NFKC", value or "")).casefold()


def _scoped_key(value, scope):
    return _key(value if not scope or scope in value else scope + value)


def _active(profile, field):
    return [f for f in profile["facts"] if f["field"] == field]


def _confirmed(profile, field):
    return [f for f in _active(profile, field) if f["status"] == "confirmed"]


def _initial_alias(profile, full_name):
    """仅创建时输入的名称可作为简称。兼容旧快照中没有 initial 标记的首条用户记录。"""
    names = _confirmed(profile, "name")
    if len(names) != 1 or not isinstance(full_name, str) or _length(full_name) > 100:
        return None
    initial = names[0]
    ev = initial["evidence"]
    short, full = _key(initial["value"]), _key(full_name)
    if (
        initial["source"] == "user"
        and not ev.get("confirmation")
        and (ev.get("initial") or not ev.get("message_id"))
        and short
        and short != full
        and short in full
    ):
        return initial
    return None


def _adopt_name(profile, initial, full):
    """同一主体补齐全称，保留原始简称、其余来源和各项依赖。"""
    facts = profile["facts"]
    if full in facts:
        facts.remove(full)
    facts[facts.index(initial)] = full
    full["evidence"]["previous_name"] = initial["value"]
    for fact in facts:
        ev = fact["evidence"]
        if initial["id"] in ev.get("depends_on", []):
            ev["depends_on"] = [full["id"] if d == initial["id"] else d for d in ev["depends_on"]]


def _fact(profile, fact_id):
    fact = next((f for f in profile["facts"] if f["id"] == fact_id), None)
    if not fact:
        raise ValueError("条目不存在或已失效，请重新读取档案")
    return fact


def _visible_value(fact):
    value, scope = fact["value"], fact.get("scope")
    if not scope or scope in value:
        return value
    if fact["field"] == "brand_features":
        return f"{scope}（{value}）"
    return f"{scope}：{value}"


def _length(value):
    # Vue 表单使用 JS String.length（UTF-16 码元），包含非 BMP 字符时比 Python 更严格。
    return len(value.encode("utf-16-le")) // 2


def export_profile(profile: dict) -> dict:
    """只投影确认资料。草稿保留原文与错误，不截断、不添加占位内容。"""
    payload = {}
    issues, missing = [], []
    for field, (label, limit) in FIELDS.items():
        values = [_visible_value(f) for f in _confirmed(profile, field)]
        value = ("\n" if field == "feature_details" else "、").join(values)
        if field == "company_address" and profile["no_address"]:
            value = ""
        payload[field] = value
        error = ""
        if field in REQUIRED and not value:
            error = (
                "原 GEO 要求地址，当前无实体经营地址"
                if (field == "company_address" and profile["no_address"])
                else f"请补充{label}"
            )
        elif _length(value) > limit:
            error = f"{label}不超过 {limit} 字"
        elif field == "brand_features":
            # 旧表单还接受历史长文。新建档案按 V1.1 只导出规范的独立标签。
            tags = [" ".join(t.split()) for t in value.split("、")]
            if len(set(map(_key, tags))) < 2:
                error = "品牌特点至少需要 2 个不同的真实标签"
            elif len(tags) > 6 or len(set(map(_key, tags))) != len(tags):
                error = "品牌特点最多 6 个标签，不能重复"
            elif any(not t or _length(t) > 30 or re.search(r"[，。；！？,.;!?：:]", t) for t in tags):
                error = "品牌特点每个标签须为 1 至 30 字，不含句读标点，标签之间用顿号分隔"
        if error:
            issues.append(error)
            if field in REQUIRED:
                missing.append(field)
    return {"payload": payload, "compatible": not issues, "missing_required": missing, "issues": issues}


# 敏感条目不能随同来源一起确认。保留业务原文，业务自己的报价不归入客单价。
_RISK = re.compile(
    r"资质|执照|认证|证书|持证|许可|执业|从业|经验|年限|专利|获奖|授权|成功率|胜诉|收费|"
    r"价格|报价|费用|单价|起价|折扣|免费|承诺|保证|包退|包赔|包修|保修|质保|保底|无理由|终身|"
    r"退款|上门|送货|包邮|全国|唯一|首家|第一|百分之|每单|元|万元|人民币|[¥￥$%％]|"
    r"[一二三四五六七八九十百千万两半]+(?:年|折|天|小时|万|千)|\d"
)
_NO_ADDRESS = re.compile(
    r"纯线上|仅(?:在线上|线上|在线)|只(?:做|在)?(?:线上|网店)|(?:没有|未设|无|没)(?:任何|开设|自己的)?"
    r"(?:(?:实体|线下|固定|实际|经营)的?)*(?:门店|地址|店铺|场所|店面|店|地点|办公地点)"
)
_DENIAL = re.compile(
    r"不(?:是|要|对|选|确定|卖|做|提供|属于|经营|支持|接|含|再|作|能|敢|会|保证|承诺|包|含|免费|"
    r"确认|属实|正确|记得|清楚|知道|一定|方便|愿|填|写|算)|并非|没有|取消|停(?:售|卖|止)|"
    r"未(?:确认|曾|承诺|取得|获得|提供|获|必|知)|没(?:说|有|做|卖|承诺|保证|拿到|取得)|"
    r"无(?:资质|证|许可|执照|法|意|保证|承诺)|从未|并不|别删|删掉|删除|别填|好像|猜测|可能|也许|"
    r"大概是|听说|据说|假设|例如|假如|如果|能否|是否|别人|别家|同行|竞品|对手|[?？]|吗"
)
_COMMITMENT = re.compile(
    r"承诺|保证|保修|包(?:退|换|邮|赔|送|修)|上门|免费|质保|送货|成功率|胜诉|收费|报价|元|[¥￥%％]"
)
_ORDER = re.compile(r"客单|人均|整单|每单|一单|一笔|订单|每次|平均消费|每位|面议|按项目")
_NUMBER = re.compile(r"\d+(?:[.,]\d+)*")
_CORRECTION = re.compile(
    r"改[成为回掉]|换(?:成|为|到)|更正|实际是|其实是|写错|有误|错了|不是|不对|取消|"
    r"去掉|移除|删|撤|不用|不再|不(?:做|卖|提供|经营|要|是|属于|选|接)|停[售卖止]|下架|"
    r"否认|拒绝|没有|别填|搬[到去]|迁[至到]|改名|改一下|更新[成为]|调整[成为]"
)


def _sensitive(field, value):
    if field in ("name", "company_address"):
        return False
    return field == "average_order_value" or bool(_RISK.search(value))


def _quote(op, message):
    text = message.get("text", "")
    quote = _clean(op.get("quote"), "回答原话", 12000)
    if (
        message.get("role") != "user"
        or not message.get("id")
        or not isinstance(text, str)
        or quote not in text
    ):
        raise ValueError("证据必须来自指定商家消息的原话")
    return quote


def _clause(text, value):
    """检查截取的原话之外是否还有限定、否定或疑问。"""
    return next((s for s in re.split(r"[，,。；;！!\n]", text) if value in s), text)


def _declared(field, value, text):
    if field not in ("name", "company_address") or not isinstance(value, str) or not value:
        return False
    label = (
        r"(?:公司|企业|品牌|门店|店铺|商家)?(?:全名|全称|名称)"
        if field == "name"
        else r"(?:公司|企业|门店|店铺|经营|详细)?地址"
    )
    return bool(
        re.fullmatch(
            rf"(?:确认)?(?:我们|我家|本店|我司|本公司)?的?{label}(?:就是|是|为|叫)?\s*[：:]?\s*"
            rf"[「『“‘《\"']?{re.escape(value)}[」』”’》\"']?\s*",
            _clause(text, value).strip(),
        )
    )


def _check_claim(profile, field, value, scope, clause):
    """实质性数字要完整，报价归属和承诺适用范围不能靠裁掉限定词改变。"""
    numbers = _NUMBER.findall(clause)
    if any(n not in numbers for n in _NUMBER.findall(value)):
        raise ValueError("数字未完整出现在证据中")
    if _NUMBER.fullmatch(value) and re.search(
        re.escape(value) + r"\s*(?:[％%元折万千年小时天]|个月|公斤|分钟)", clause
    ):
        raise ValueError("请保留完整数字及其单位")
    if not _sensitive(field, value):
        return
    if _DENIAL.search(clause):
        raise ValueError("敏感信息需要明确肯定的原话")
    if field == "average_order_value":
        if not _ORDER.search(clause) or re.search(
            r"(?<![客每一整订])单价|单品|每件|每款|一件|每个|一个|起售价", clause
        ):
            raise ValueError("单品价或业务报价请记入有归属的特点详情，不能当作整单客单价")
        # 同一分句含多个数字时不能靠同句的“客单”把其他数字认作整单金额。
        if numbers and len(numbers) != len(_NUMBER.findall(value)) and not _ORDER.search(value):
            raise ValueError("请单独注明客单价及原话中的计价范围")
    if not _COMMITMENT.search(value) or field == "average_order_value":
        return
    mentioned = [p["value"] for p in _confirmed(profile, "main_products") if p["value"] in clause]
    if scope and scope not in clause:
        raise ValueError("请引用包含业务归属的同一分句")
    if (not scope and any(p not in value for p in mentioned)) or re.search(
        r"仅|只限|限于|部分|针对|限量|起订|满\d|指定|有条件", clause.replace(value, "")
    ):
        raise ValueError("请保留承诺或报价的适用范围和条件")


def _evidence_user(profile, op, message, field, value, scope):
    quote = _quote(op, message)
    exact = value in quote
    question = message.get("question") or {}
    picked = (
        value
        if value == quote and value in message.get("selected", []) and not message.get("supplement")
        else None
    )
    clause = picked or _clause(message["text"], value if exact else quote)
    # A card supplies the subject only for its own literal choices, never for a supplement.
    contextual = (
        picked
        and scope
        and scope == question.get("scope")
        and scope in question["text"]
        and question.get("field") == field
        and question.get("atomic")
        and not _DENIAL.search(question["text"].split("？")[0].split("?")[0])
    )
    if contextual:
        clause = scope + "：" + picked
    if scope and scope not in quote and not contextual:
        raise ValueError("请引用包含业务归属的原话")
    _check_claim(profile, field, value, scope, clause)
    if not exact and (_sensitive(field, value) or field in SINGLE):
        raise ValueError("单值或敏感信息请直接摘录原话，推断的行业可用 derived 提议")
    # 单纯摘录不意味着商家肯定了这一条。对归纳、推断和语境存疑的内容先展示候选。
    certain = exact and not _DENIAL.search(clause) and (not scope or scope in clause)
    if _sensitive(field, value) and not certain:
        raise ValueError("敏感信息需要明确肯定的原话")
    evidence = {"message_id": message["id"], "quote": quote}
    if message.get("question"):
        evidence["question_id"] = message.get("reply_to") or message["question"].get("id")
        evidence["question"] = message["question"]["text"]
        evidence["selected"] = message.get("selected", [])
    return evidence, certain and not (message.get("selected") and _sensitive(field, value))


def _evidence_derived(profile, op, field, value, scope):
    deps = op.get("depends_on")
    if not isinstance(deps, list) or not deps or not all(isinstance(d, str) for d in deps):
        raise ValueError("推导内容必须引用已确认的事实 ID")
    facts = [_fact(profile, d) for d in deps]
    if any(f["status"] != "confirmed" for f in facts):
        raise ValueError("请先确认推导依据")
    if field in ("name", "company_address") or _sensitive(field, value):
        raise ValueError("不能推导主体名称、地址、价格、资质或服务承诺")
    if scope and not any(scope in _visible_value(f) for f in facts):
        raise ValueError("推导依据未包含这项业务")
    return {"depends_on": list(dict.fromkeys(deps)), "quote": "、".join(map(_visible_value, facts))}


def _poi_candidates(profile, sources):
    names = _confirmed(profile, "name")
    brand = _key(names[0]["value"]) if names else ""
    return [s for s in sources if s.get("kind") == "poi" and brand and brand in _key(s.get("title"))]


def _poi_identity(poi):
    return poi.get("poi_id") or (_key(poi.get("title")), _key(poi.get("address")))


def _selected(source, candidates, text):
    """以完整名称、地址、城市或门店后缀选择。相同城市有多家时，城市不足以消歧。"""
    if not text or _DENIAL.search(text):
        return False

    def labels(poi):
        title = poi.get("title") or ""
        city = (poi.get("city") or "").removesuffix("市")
        suffix = re.findall(r"[（(]([^()（）]+)[）)]", title)
        return {_key(t) for t in (title, poi.get("address"), city, *suffix) if t and len(t) >= 2}

    alternatives = [s for s in candidates if _poi_identity(s) != _poi_identity(source)]
    other = {label for s in alternatives for label in labels(s)}
    own = labels(source)
    if any(s in _key(text) for s in other - own):
        return False
    for label in own - other:
        # 仅仅提到城市（如“我在某地工作”）不能确认该城市的任意一个门店。
        part = _key(_clause(text, label))
        if re.fullmatch(
            rf"(?:(?:我们|我|本店|门店)?(?:选择|选|是|就是|确认|位于|在))?{re.escape(label)}"
            r"(?:市)?(?:的)?(?:这家店?|那家店?|门店|分店|店|这一家|那一家)?",
            part,
        ):
            return True
    return False


def _evidence_external(profile, op, field, value, scope, message, sources):
    source = next((s for s in sources if s.get("id") == op.get("source_id")), None)
    if not source or source.get("kind") != op["source"]:
        raise ValueError("检索来源无效，请引用当前档案真实返回的来源 ID")
    kind = source["kind"]
    text = "\n".join(source.get(k) or "" for k in ("title", "content", "snippet", "address", "category"))
    names = _confirmed(profile, "name")
    if not names or _key(names[0]["value"]) not in _key(source["title"] if kind == "poi" else text):
        raise ValueError("来源与当前主体不匹配，请先核对品牌名称")
    if kind == "web":
        url = urlsplit(source.get("url") or "")
        if url.scheme not in ("http", "https") or not url.hostname:
            raise ValueError("网页来源须含可核查的网址")
        if _sensitive(field, value) and (
            source.get("has_body") is False or value not in (source.get("content") or "")
        ):
            raise ValueError("网页正文不足以支持敏感信息，不能仅凭摘要或标题记录")
    if kind == "poi" and field not in ("name", "company_address", "industry"):
        raise ValueError("高德类目仅提供行业线索，不能据此认定经营事实")
    if kind == "poi" and field == "company_address" and _key(value) != _key(source.get("address")):
        raise ValueError("请选择该门店的完整高德地址")
    quote = _clean(op.get("quote") or value, "检索原文", 12000)
    if quote not in text or value not in quote or (scope and scope not in quote):
        raise ValueError("候选内容未见于该来源，请逐字引用检索原文")
    if kind == "web":
        brand = _key(names[0]["value"])
        subject = _key(source.get("subject"))
        title = _key(source.get("title"))
        if (subject and subject != title and brand not in subject) or (
            brand not in title and brand not in _key(quote)
        ):
            raise ValueError("网页主体不明确，请引用包含品牌名的原始资料")
        # 站点正文可能并列多个商家，不能仅凭标题命中目标就摘取另一家公司的介绍。
        clause = _clause(text, value)
        if re.search(r"公司|分店|总店|总部|旗舰店|门店|别家|同行|竞品", clause) and brand not in _key(
            clause
        ):
            raise ValueError("网页包含其他主体或分店线索，请核对该条信息的归属")
        _check_claim(profile, field, value, scope, clause)
    candidates = _poi_candidates(profile, sources)
    multiple = len({_poi_identity(s) for s in candidates}) > 1
    known = _confirmed(profile, "company_address")
    selected_id = profile.get("selected_source_id")
    selected = next(
        (p for p in candidates if selected_id and selected_id in (p["id"], p.get("poi_id"))), None
    )
    if kind == "poi":
        if selected_id and (not selected or _poi_identity(selected) != _poi_identity(source)):
            raise ValueError("检索条目与已选门店不一致")
        if (multiple and not selected) or known:
            chosen = known[0]["value"] if known else message.get("text", "")
            if not _selected(source, candidates, chosen) and (
                not known or _key(source.get("address")) != _key(chosen)
            ):
                raise ValueError("门店主体尚未匹配，请先让商家明确具体分店")
    elif multiple and (not known or _key(known[0]["value"]) not in _key(text)):
        raise ValueError("存在同名门店，请先核对分店及网页对应地址")
    if field == "name":
        if not _initial_alias(profile, value):
            raise ValueError("仅可提供包含初始简称的同主体完整名称")
        if kind == "poi" and _key(value) != _key(source["title"]):
            raise ValueError("候选名称须与高德门店全名一致")
        if (
            kind == "web"
            and candidates
            and not any(_key(value) == _key(p["title"]) for p in ([selected] if selected else candidates))
        ):
            raise ValueError("网页全名与门店信息不一致，请商家明确说明公司全名")
    evidence = {k: source[k] for k in ("subject", "title", "url", "at", "poi_id", "city") if source.get(k)}
    evidence.update(source_id=source["id"], quote=quote)
    return evidence


def _products_in(text, products):
    """优先识别完整产品名，避免把“无线耳机”同时归到“耳机”。"""
    matches = []
    for product in sorted(products, key=lambda p: len(p["value"]), reverse=True):
        if product["value"] in text:
            matches.append(product)
            text = text.replace(product["value"], "\0")
    return matches


def _bind_scopes(profile, new_ids, message):
    # 批内可能先提交特点再提交产品。只在实际写入的产品上建立依赖，不能凭空采用模型提出的关联。
    products = _confirmed(profile, "main_products")
    for fact in profile["facts"]:
        ev = fact["evidence"]
        # 同一轮逐项重试时，先提交的特点也要关联随后提交的产品。
        same_turn = message and fact["source"] == "user" and ev.get("message_id") == message.get("id")
        if fact["field"] not in SCOPED or (
            fact["id"] not in new_ids and not (same_turn and not ev.get("depends_on"))
        ):
            continue
        value, scope = fact["value"], fact["scope"]
        context = value
        if message and fact["source"] == "user" and value in message["text"]:
            context = (
                ev["quote"]
                if ev["quote"] in message.get("selected", [])
                else _clause(message["text"], value)
            )
        matches = _products_in(value, products) or _products_in(context, products)
        if not matches:
            continue
        if len(matches) == 1 and (not scope or scope == matches[0]["value"]):
            fact["scope"] = matches[0]["value"]
            if fact["source"] == "user" and fact["scope"] not in ev["quote"]:
                ev["quote"] = context
        elif message:
            # 同时提到不同业务或与模型给出的归属矛盾，保留原始上下文供商家核对。
            if fact["sensitive"]:
                raise ValueError("报价或承诺的业务归属不明确，请分别引用各业务的原话")
            fact.update(scope=None, status="pending", sensitive=True)
            if fact["source"] == "user":
                ev["quote"] = context
        ev["depends_on"] = list(dict.fromkeys([*ev.get("depends_on", []), *(p["id"] for p in matches)]))


def _retire(profile, fact):
    """撤回条目及任何依赖，不留下可再次用于导出的旧推导。"""
    profile["facts"].remove(fact)
    profile.setdefault("removed", []).append(
        {
            "field": fact["field"],
            "value": fact["value"],
            "scope": fact.get("scope"),
            "source_id": fact["evidence"].get("source_id"),
            "at": _now(),
        }
    )
    for child in list(profile["facts"]):
        if child not in profile["facts"]:
            continue
        depends = fact["id"] in child["evidence"].get("depends_on", [])
        scoped = (
            fact["field"] == "main_products"
            and fact["status"] == "confirmed"
            and child["field"] in SCOPED
            and (
                _key(child.get("scope")) == _key(fact["value"])
                or (not child.get("scope") and fact["value"] in child["value"])
            )
        )
        # 主体更正时旧的联网结果失效。地址调整也要丢弃该旧门店下的其他结果。
        external = (
            fact["status"] == "confirmed"
            and child["source"] in EXTERNAL
            and (
                fact["field"] == "name"
                or (
                    fact["field"] == "company_address"
                    and child["status"] == "pending"
                    and child["field"] != "name"
                    and fact["evidence"].get("source_id") == child["evidence"].get("source_id")
                )
            )
        )
        if depends or scoped or external:
            _retire(profile, child)


def _make_fact(field, value, scope, source, evidence, confirmed):
    return {
        "id": uuid4().hex[:16],
        "field": field,
        "value": value,
        "scope": scope,
        "source": source,
        "evidence": evidence,
        "sensitive": _sensitive(field, value),
        "status": "confirmed" if confirmed else "pending",
        "updated_at": _now(),
    }


def new_profile(name: str) -> dict:
    name = _clean(name, "品牌名称", 100)
    if _length(name) > 100:
        raise ValueError("品牌名称不超过 100 字")
    fact = _make_fact("name", name, None, "user", {"quote": name, "initial": True}, True)
    return {"revision": 1, "facts": [fact], "no_address": False}


def _add(profile, op, message, sources, old=None):
    field = op.get("field") or (old and old["field"])
    if not isinstance(field, str) or field not in FIELDS or (old and old["field"] != field):
        raise ValueError("请选择有效字段，编辑时不可跨字段替换")
    value = _clean(op.get("value"))
    scope = op.get("scope", old and old.get("scope"))
    scope = _clean(scope, "业务归属", 500) if scope else None
    if scope and field in SINGLE:
        raise ValueError("单一业务的报价应记录在特点详情，单值字段无需业务归属")
    if field == "company_address" and (
        _NO_ADDRESS.search(value)
        or _key(value)
        in {"未知", "无", "不详", "待定", "线上", "线上经营", "网店", "暂无", "待补充", "不方便透露"}
    ):
        raise ValueError("需填写真实经营地址，无地址时请选择无实体地址")
    if message is None:
        source, evidence, certain = "manual", {"quote": value}, True
    else:
        source = op.get("source") or "user"
        if old and source != "user":
            raise ValueError("只有商家明确更正才能编辑原条目")
        if source == "user":
            evidence, certain = _evidence_user(profile, op, message, field, value, scope)
        elif source == "derived":
            evidence, certain = _evidence_derived(profile, op, field, value, scope), False
        elif isinstance(source, str) and source in EXTERNAL:
            evidence, certain = (
                _evidence_external(profile, op, field, value, scope, message, sources),
                False,
            )
        else:
            raise ValueError("来源须为 user、web、poi 或 derived")
        if old and not certain:
            raise ValueError("更正请直接引用商家明确的新值，不能用候选覆盖原条目")
        if field in SCOPED and any(
            r["field"] == "main_products"
            and (r["value"] == scope or r["value"] in value)
            and not any(r["value"] == p["value"] for p in _confirmed(profile, "main_products"))
            for r in profile.get("removed", [])
        ):
            raise ValueError("这项业务已经移除，请勿恢复其旧资料")
        if any(
            r["field"] == field
            and _key(r["value"]) == _key(value)
            and (not r.get("scope") or not scope or _key(scope) == _key(r["scope"]))
            for r in profile.get("removed", [])
        ):
            raise ValueError("已撤回的内容不能自动恢复，商家可手动重新添加")
    if field == "company_address" and profile["no_address"]:
        if source != "manual" and not (source == "user" and certain):
            raise ValueError("商家已声明无实体地址，不能使用检索或推导地址")
        profile["no_address"] = False
        profile.pop("address_evidence", None)
    if old and value == old["value"] and scope == old["scope"]:
        # 仅打开编辑框再保存，不应使与该产品、门店或品牌关联的其他资料失效。
        if not (field == "name" and old["status"] == "pending" and message and certain):
            return
    if (
        old
        and field == "name"
        and old["status"] == "confirmed"
        and certain
        and not op.get("switch_subject")
    ):
        # A spelling correction is not a switch of legal entity. Preserve confirmed
        # records and transfer dependencies, retiring only stale name suggestions.
        for other in list(_active(profile, "name")):
            if other is not old:
                _retire(profile, other)
        _adopt_name(profile, old, _make_fact(field, value, None, source, evidence, True))
        return
    initial = _initial_alias(profile, value) if field == "name" else None
    if initial and not op.get("switch_subject"):
        proposals = [f for f in _active(profile, "name") if f is not initial]
        if source in EXTERNAL:
            if proposals:
                raise ValueError("已有完整名称候选，请先核对该名称")
            profile["facts"].append(_make_fact(field, value, None, source, evidence, False))
            return
        if certain and (
            (message is None and old is not None and (old is initial or old in proposals))
            or (message and _declared("name", value, message["text"]))
        ):
            match = next((f for f in proposals if _key(f["value"]) == _key(value)), None)
            if match:
                _confirm(profile, match, op, message, sources)
                return
            for other in proposals:
                _retire(profile, other)
            _adopt_name(profile, initial, _make_fact(field, value, None, source, evidence, True))
            return
    if (
        field == "name"
        and message is None
        and old
        and old["status"] == "pending"
        and _initial_alias(profile, old["value"])
    ):
        # A manual correction of the proposal replaces both the proposal and its short name.
        original = _initial_alias(profile, old["value"])
        _retire(profile, old)
        if _key(original["value"]) == _key(value):
            return
        old = original
    same = [f for f in _active(profile, field) if f is not old]
    for f in same:
        if _scoped_key(value, scope) == _scoped_key(f["value"], f["scope"]):
            if not old and certain and f["status"] == "pending":
                _retire(profile, f)
                break
            raise ValueError("相同条目已存在")
    if field in SINGLE and any(f["status"] == "confirmed" for f in same):
        raise ValueError(f"{FIELDS[field][0]}已确认，请明确更正并编辑原项")
    if old:
        _retire(profile, old)
    if field in SINGLE and certain:
        for alt in list(_active(profile, field)):
            _retire(profile, alt)
    profile["facts"].append(_make_fact(field, value, scope, source, evidence, certain))


def _confirm(profile, fact, op, message, sources):
    if fact["status"] != "pending":
        raise ValueError("只能确认待确认条目")
    if message is not None:
        quote = _quote(op, message)
        text = message["text"]
        value = fact["value"]
        clause = _clause(text, value)
        proof = value in quote and (
            re.search(r"确认|就是|没错|正确|属实|确实|选|对的|是的", clause)
            or _declared(fact["field"], value, text)
        )
        if proof and fact["sensitive"]:
            proof = all(n in _NUMBER.findall(clause) for n in _NUMBER.findall(value)) and (
                not fact["scope"] or fact["scope"] in clause
            )
        if fact["source"] == "poi" and fact["field"] == "company_address":
            candidates = _poi_candidates(profile, sources)
            source = next((s for s in candidates if s["id"] == fact["evidence"].get("source_id")), None)
            proof = proof or (source and _selected(source, candidates, text))
        if not proof or _DENIAL.search(text) or re.search(r"帮我|帮忙|待确认|请核实|能确认|需确认", text):
            raise ValueError("确认须有明确指向该候选的商家原话，或请商家在档案中点击确认")
        fact["evidence"]["confirmation"] = {"quote": quote, "message_id": message["id"]}
    else:
        fact["evidence"]["confirmation"] = {"manual": True}
    if fact["field"] == "name":
        initial = _initial_alias(profile, fact["value"])
        if not initial or fact["source"] not in EXTERNAL or len(_active(profile, "name")) != 2:
            raise ValueError("无法核实名称候选，请直接编辑公司名称")
        _adopt_name(profile, initial, fact)
    elif fact["field"] in SINGLE:
        for other in list(_active(profile, fact["field"])):
            if other is not fact:
                if other["status"] == "confirmed":
                    raise ValueError("请先解决同字段的冲突")
                _retire(profile, other)
    fact.update(status="confirmed", updated_at=_now())


def _check_batch(profile, operations):
    confirmations = [_fact(profile, o.get("id")) for o in operations if o.get("op") == "confirm"]
    if len(confirmations) > 1:
        origins = {f["evidence"].get("source_id") for f in confirmations}
        if any(f["sensitive"] for f in confirmations):
            raise ValueError("价格、资质、承诺及其他敏感内容须单独确认")
        if len(origins) != 1 or None in origins:
            raise ValueError("批量确认仅限同一检索来源")
        if any(
            f["field"] in SINGLE
            and len(_active(profile, f["field"])) > 1
            and not (
                f["field"] == "name"
                and _initial_alias(profile, f["value"])
                and len(_active(profile, "name")) == 2
            )
            for f in confirmations
        ):
            raise ValueError("存在同字段的多个候选，请先单项消歧")


def _contextual_edit(p, fact, op, message, quote):
    """Match the current literal answer to a server-stored correction, never a tool-supplied question."""
    value = op.get("value")
    if (
        op.get("source", "user") != "user"
        or not isinstance(value, str)
        or not value.strip()
        or value not in quote
        or fact["status"] != "confirmed"
        or op.get("field", fact["field"]) != fact["field"]
        or op.get("scope", fact.get("scope")) != fact.get("scope")
    ):
        return False
    field = fact["field"]
    target = fact["value"]
    label = FIELDS[field][0]

    def points_to(text):
        return target in text or (
            (field in SINGLE or (len(_confirmed(p, field)) == 1 and not fact.get("scope")))
            and (label in text or (field == "name" and re.search(r"公司名|品牌名|全称|企业名|店名", text)))
        )

    def intent(turn):
        text = turn["text"]
        return (
            points_to(text)
            and _CORRECTION.search(text)
            and not re.search(r"不(?:要|用|能|必)?(?:再)?(?:删|改|撤)|别删|别改|作废|撤回|算了|[?？]", text)
        )

    if (
        intent(message)
        and value in message["text"]
        and not _DENIAL.search(_clause(message["text"], value).replace(target, ""))
    ):
        return True
    prev = message.get("question") or {}
    if not prev or prev.get("revision") != p["revision"] or prev.get("id") != message.get("reply_to"):
        return False
    selected = message.get("selected", [])
    picked = selected == [value] and value in prev.get("options", []) and not message.get("supplement")
    if not picked and (selected or message["text"].strip() != value or _DENIAL.search(value)):
        return False
    if not (
        points_to(prev["text"])
        or points_to(prev.get("topic", ""))
        or (
            (field in SINGLE or prev.get("edit_id") == fact["id"])
            and (prev.get("goal") or prev.get("field")) == field
        )
    ):
        return False
    if prev.get("edit_id") and prev["edit_id"] != fact["id"]:
        return False
    if prev.get("scope") and prev["scope"] != fact.get("scope"):
        return False
    # The current choice confirms a replacement only after a real request targeting this fact.
    for turn in message.get("_prior_users", []):
        if turn.get("action") in ("manual", "skip", "private", "na") or re.search(
            r"别改|不要改|不用改|不改了|撤回|算了|取消|保持原样|作废", turn["text"]
        ):
            break
        if turn.get("question") and (turn["question"].get("goal") or turn["question"].get("field")) not in (
            field,
            None,
            "context",
        ):
            break
        if _CORRECTION.search(turn["text"]):
            if not intent(turn) or op.get("intent_id", turn["id"]) != turn["id"]:
                return False
            # A bare prior denial is ambiguous if the new literal was explicitly rejected.
            if value in turn["text"] and _DENIAL.search(_clause(turn["text"], value)):
                return False
            return True
    return False


def _execute(profile, op, message, sources):
    action = op.get("op")
    if action == "add":
        return _add(profile, op, message, sources)
    if action == "no_address":
        evidence = {"manual": True}
        if message is not None:
            quote = _quote(op, message)
            if not _NO_ADDRESS.search(quote) or re.search(
                r"[?？]|不是(?:纯线上|没有|只|无)|并非|不再|并不|假如|假设|如果|以前|之前|过去|曾经",
                message["text"],
            ):
                raise ValueError("须有商家明确表示没有实体经营地址的原话")
            evidence = {"quote": quote, "message_id": message["id"]}
        for f in list(_active(profile, "company_address")):
            _retire(profile, f)
        profile.update(no_address=True, address_evidence=evidence)
        return
    fact = _fact(profile, op.get("id"))
    if action == "confirm":
        return _confirm(profile, fact, op, message, sources)
    if action not in ("reject", "delete", "edit"):
        raise ValueError("不支持的资料操作")
    if action == "reject" and fact["status"] != "pending":
        raise ValueError("仅可拒绝候选，已确认条目请明确删除")
    if op.get("switch_subject"):
        declaration = message["text"] if message else ""
        if (
            action != "edit"
            or fact["field"] != "name"
            or not re.search(
                r"(?:更换|切换|换成|换个|改为|另一个|另一家|换一家).{0,6}(?:品牌|主体|企业|公司|商家|店铺)",
                declaration,
            )
            or re.search(r"别换|不换|不要换|不更换|不切换|只是改名|不是换|[?？]", declaration)
        ):
            raise ValueError("只有商家明确要求切换经营主体时才允许撤销原主体来源")
    if message is not None:
        quote = _quote(op, message)
        if (
            action == "edit"
            and message.get("question")
            and message["question"].get("edit_id")
            and message["question"]["edit_id"] != fact["id"]
        ):
            raise ValueError("核对卡指向另一条原记录，请读取最新档案")
        if (
            action == "edit"
            and message.get("selected")
            and (message.get("supplement") or len(message["selected"]) != 1)
        ):
            raise ValueError("选择与补充需先合并核对，不能用其中一项直接覆盖原记录")
        if (
            action == "edit"
            and fact["field"] == "name"
            and (
                not isinstance(op.get("value"), str)
                or op.get("value") not in quote
                or not re.search(re.escape(op["value"]) + r"(?![\w·-])", message["text"])
                or (message.get("selected") and message["selected"] != [op["value"]])
            )
        ):
            raise ValueError("请逐字沿用商家本次选定或明确输入的完整名称，不要自动调整后缀")
        if action == "edit" and _contextual_edit(profile, fact, op, message, quote):
            return _add(profile, op, message, sources, old=fact)
        if (
            action == "edit"
            and fact["field"] == "name"
            and _initial_alias(profile, op.get("value"))
            and _declared("name", op["value"], message["text"])
        ):
            return _add(profile, op, message, sources, old=fact)
        if (
            not _CORRECTION.search(quote)
            or (
                action in ("delete", "reject")
                and not _CORRECTION.search(_clause(message["text"], fact["value"]))
            )
            or (
                fact["value"] not in quote
                and not (action == "edit" and fact["field"] in SINGLE and FIELDS[fact["field"]][0] in quote)
            )
            or re.search(r"不(?:要|用|能|必)?(?:再)?(?:删|改|撤)|别删|别改|[?？]", message["text"])
        ):
            raise ValueError("更正或删除需明确指向原条目，并提供本轮纠正原话")
    if action == "edit":
        return _add(profile, op, message, sources, old=fact)
    _retire(profile, fact)


def apply(
    profile: dict,
    operations: list,
    expected_revision: int,
    *,
    message: dict | None = None,
    sources: list | None = None,
) -> list[str]:
    """原子提交。只有完全成功才修改传入字典，版本按批次递增。"""
    if type(expected_revision) is not int or expected_revision != profile["revision"]:
        raise ConflictError("档案版本已更新，请读取最新内容后重试")
    if (
        not isinstance(operations, list)
        or not 1 <= len(operations) <= 40
        or not all(isinstance(o, dict) for o in operations)
    ):
        raise ValueError("每次请提交 1 至 40 项资料操作")
    updated = deepcopy(profile)
    _check_batch(updated, operations)
    for op in operations:
        _execute(updated, op, message, sources or [])
    new_ids = {f["id"] for f in updated["facts"]} - {f["id"] for f in profile["facts"]}
    _bind_scopes(updated, new_ids, message)
    changed = [
        key
        for key in FIELDS
        if _active(profile, key) != _active(updated, key)
        or (key == "company_address" and updated["no_address"] != profile["no_address"])
    ]
    if changed:
        updated["revision"] += 1
        profile.update(updated)
    return changed
