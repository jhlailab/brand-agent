"""档案域的纯函数测试。检索结果均为本地构造，真实接口另行验收。"""

from copy import deepcopy

import pytest

from app.profile import FIELDS, ConflictError, apply, export_profile, new_profile

WEB = {
    "kind": "web",
    "title": "晓湾工坊官网",
    "subject": "晓湾工坊",
    "url": "https://example.org/studio",
    "id": "w1",
    "at": "2026-12-29T00:00:00Z",
    "has_body": True,
    "content": "晓湾工坊属于艺术教育行业，开设水彩课、油画课。提供画材。客单价180元。持有培训资质。承诺免费试听。",
}
POI = [
    {
        "kind": "poi",
        "id": i,
        "poi_id": "poi" + i,
        "city": city,
        "address": city + "湖边路9号",
        "title": "晓湾工坊(" + store + "店)",
        "category": "艺术培训",
    }
    for i, city, store in [("p1", "青岛市", "北岸"), ("p2", "重庆市", "公园"), ("p3", "重庆市", "商场")]
]


def add(field, value, **kw):
    return {"op": "add", "field": field, "value": value, **kw}


def write(p, *ops, text=None, sources=None):
    msg = None if text is None else {"role": "user", "text": text, "id": "msg"}
    return apply(p, list(ops), p["revision"], message=msg, sources=sources)


def web(field, value, **kw):
    return add(field, value, source="web", source_id="w1", **kw)


def address(i):
    return add("company_address", POI[i]["address"], source="poi", source_id=POI[i]["id"])


def action(op, fact, **kw):
    return {"op": op, "id": fact["id"], **kw}


def payload(p):
    return export_profile(p)["payload"]


@pytest.fixture
def p():
    return new_profile("晓湾工坊")


def test_export(p):
    assert set(payload(p)) == set(FIELDS)
    assert len(export_profile(p)["missing_required"]) == 4
    write(
        p,
        add("industry", "培训 / 自定义水彩"),
        add("main_products", "水彩课"),
        add("brand_features", "提供画材"),
        add("company_address", "市区南路3号"),
    )
    single = export_profile(p)
    assert not single["compatible"] and single["missing_required"] == ["brand_features"]
    assert single["payload"]["brand_features"] == "提供画材"
    write(p, add("brand_features", "户外写生"))
    assert export_profile(p)["compatible"]
    assert payload(p)["industry"] == "培训 / 自定义水彩"
    assert payload(p)["brand_features"] == "提供画材、户外写生"
    assert all(type(v) is str for v in payload(p).values())
    write(p, {"op": "no_address", "quote": "没有固定经营地址"}, text="纯线上，没有固定经营地址。")
    assert p["no_address"] and not payload(p)["company_address"]
    assert "原 GEO 要求地址" in export_profile(p)["issues"][0]
    with pytest.raises(ValueError):
        write(p, address(0), text="", sources=POI[:1])
    write(p, add("company_address", "新城西路5号"))
    assert not p["no_address"] and export_profile(p)["compatible"]


@pytest.mark.parametrize("value", ["无", "线上经营", "纯线上", "没有门店", "无实体经营地址"])
def test_no_address_placeholder(p, value):
    with pytest.raises(ValueError):
        write(p, add("company_address", value))


@pytest.mark.parametrize(
    "value", ["甲、甲", "甲、乙、乙", "甲、乙、丙、丁、戊、己、庚", "甲、乙。", "甲、" + "乙" * 31]
)
def test_bad_tags(p, value):
    write(p, add("brand_features", value))
    assert "brand_features" in export_profile(p)["missing_required"]
    assert payload(p)["brand_features"] == value


def test_js_length_and_optional_limit(p):
    write(p, add("industry", "🚗" * 51), add("brand_positioning", "形" * 201))
    result = export_profile(p)
    assert "industry" in result["missing_required"]
    assert "品牌定位不超过 200 字" in result["issues"]


def test_manual_priority_and_atomicity(p):
    r = p["revision"]
    name = p["facts"][0]
    write(p, action("edit", name, value="晓湾美术"))
    newer = deepcopy(p)
    with pytest.raises(ConflictError):
        apply(p, [action("edit", name, value="旧名")], r)
    with pytest.raises(ValueError):
        write(p, add("industry", "教育"), add("other", "未知字段"))
    with pytest.raises(ValueError):
        write(p, add("name", "另一家"))
    assert p == newer
    assert payload(p)["name"] == "晓湾美术"


def test_multifield_and_scope(p):
    text = "做水彩课和书法课，水彩课提供画材，书法课按次收费，学员都是成人。"
    changed = write(
        p,
        add("main_products", "水彩课", quote=text),
        add("main_products", "书法课", quote=text),
        add("brand_features", "提供画材", scope="水彩课", quote=text),
        add("feature_details", "按次收费", scope="书法课", quote=text),
        add("target_customers", "成人", quote=text),
        text=text,
    )
    assert len(changed) == 4 and p["revision"] == 2
    assert payload(p)["brand_features"] == "水彩课（提供画材）"
    assert payload(p)["feature_details"] == "书法课：按次收费"
    assert payload(p)["average_order_value"] == ""
    assert p["facts"][-1]["evidence"]["message_id"] == "msg"
    product = p["facts"][1]
    write(p, action("delete", product, quote="水彩课不做了"), text="水彩课不做了。")
    assert not payload(p)["brand_features"] and payload(p)["main_products"] == "书法课"
    with pytest.raises(ValueError):
        write(p, web("main_products", "水彩课"), text="", sources=[WEB])


def test_candidate_edit_invalidates_dependants(p):
    write(p, add("main_products", "油画课"))
    product = p["facts"][-1]
    write(p, add("brand_positioning", "社区油画课", source="derived", depends_on=[product["id"]]), text="")
    dependent = p["facts"][-1]
    assert not payload(p)["brand_positioning"]
    write(p, action("confirm", dependent))
    assert payload(p)["brand_positioning"] == "社区油画课"
    write(p, action("edit", product, value="书法课"))
    assert not payload(p)["brand_positioning"] and len(p["facts"]) == 2


def test_external_group_and_individual(p):
    write(
        p,
        web("industry", "艺术教育"),
        web("main_products", "水彩课"),
        web("main_products", "油画课"),
        web("average_order_value", "180元"),
        web("feature_details", "持有培训资质"),
        web("brand_features", "承诺免费试听"),
        text="",
        sources=[WEB],
    )
    assert not payload(p)["industry"] and not payload(p)["main_products"]
    _, sector, one, two, price, certificate, promise = p["facts"]
    assert sector["evidence"]["url"] == WEB["url"]
    for fact in (price, certificate, promise):
        with pytest.raises(ValueError, match="单独确认"):
            write(p, action("confirm", sector), action("confirm", fact))
    write(p, action("confirm", sector), action("confirm", one))
    assert payload(p)["industry"] == "艺术教育" and payload(p)["main_products"] == "水彩课"
    assert not payload(p)["average_order_value"]
    write(p, action("confirm", price))
    assert payload(p)["average_order_value"] == "180元"
    write(p, action("reject", two))
    with pytest.raises(ValueError, match="撤回"):
        write(p, web("main_products", "油画课"), text="", sources=[WEB])


def test_conflicting_sources_and_candidate_selection(p):
    write(
        p,
        web("industry", "艺术教育"),
        add("industry", "艺术培训", source="poi", source_id="p1"),
        web("main_products", "水彩课"),
        text="",
        sources=[WEB, POI[0]],
    )
    _, sector, map_sector, product = p["facts"]
    with pytest.raises(ValueError, match="同一检索来源"):
        write(p, action("confirm", map_sector), action("confirm", product))
    with pytest.raises(ValueError, match="单项消歧"):
        write(p, action("confirm", sector), action("confirm", product))
    write(p, action("confirm", map_sector))
    assert payload(p)["industry"] == "艺术培训" and len(p["facts"]) == 3
    with pytest.raises(ValueError):
        write(p, web("industry", "艺术教育"), text="", sources=[WEB])


def test_no_fake_evidence(p):
    for op, sources in [
        (web("main_products", "水彩课"), []),
        (web("main_products", "钢琴课"), [WEB]),
        (web("main_products", "水彩课", quote="油画课"), [WEB]),
        (web("main_products", "水彩课"), [{**WEB, "subject": "其他公司"}]),
        (web("main_products", "水彩课"), [{**WEB, "url": "javascript:bad()"}]),
        (web("average_order_value", "180元"), [{**WEB, "has_body": False}]),
        (web("main_products", "水彩课"), [{**WEB, "content": "其他公司提供水彩课。"}]),
        (web("main_products", "水彩课"), [WEB, *POI]),
        (add("industry", "艺术", quote="艺术"), []),
        (add("industry", "艺术", source="manual"), []),
        (add("brand_positioning", "培训", source="derived", depends_on=["missing"]), []),
        (add("brand_features", "成功率100%", source="derived", depends_on=[p["facts"][0]["id"]]), []),
    ]:
        with pytest.raises(ValueError):
            write(p, op, text="", sources=sources)
    assert len(p["facts"]) == 1


def test_no_implicit_confirmation(p):
    write(p, web("main_products", "水彩课", status="confirmed"), text="", sources=[WEB])
    fact = p["facts"][-1]
    for text in ("都可以", "确认油画课", "水彩课没有确认", "确认水彩课吗？"):
        with pytest.raises(ValueError):
            write(p, action("confirm", fact, quote=text), text=text)
    write(p, action("confirm", fact, quote="确认水彩课"), text="确认水彩课")
    assert payload(p)["main_products"] == "水彩课"


def test_disambiguate_poi(p):
    for i, text in [(0, ""), (0, "不是青岛"), (0, "我在青岛工作"), (1, "重庆的"), (0, "青岛还是重庆？")]:
        with pytest.raises(ValueError):
            write(p, address(i), text=text, sources=POI)
    write(p, address(0), text="青岛的，开设国画课", sources=POI)
    fact = p["facts"][-1]
    assert not payload(p)["company_address"]
    with pytest.raises(ValueError):
        write(p, action("confirm", fact, quote="青岛"), text="我在青岛工作", sources=POI)
    write(p, action("confirm", fact, quote="青岛的"), text="青岛的，开设国画课", sources=POI)
    assert payload(p)["company_address"] == POI[0]["address"]
    write(p, action("edit", p["facts"][0], value="新主体"))
    assert not payload(p)["company_address"]


@pytest.mark.parametrize(
    ("text", "value"),
    [
        ("我们不保证成功率", "保证成功率"),
        ("并不保证成功率", "成功率"),
        ("没有资质", "资质"),
        ("一般不承诺退款", "承诺退款"),
        ("保证退款吗？", "保证退款"),
        ("听说可以免费试听", "免费试听"),
        ("我们不提供送货", "送货"),
        ("书法课收费1200元", "200元"),
        ("书法课收费1200元", "12"),
        ("水彩课承诺包退", "承诺包退"),
    ],
)
def test_cannot_invent_claims_or_crop_denials(p, text, value):
    write(p, add("main_products", "水彩课"))
    with pytest.raises(ValueError):
        write(p, add("feature_details", value, quote=value), text=text)


@pytest.mark.parametrize(
    ("text", "value"),
    [
        ("单价200元，客单价500元", "200元"),
        ("单价200元客单价500元", "200元"),
        ("水彩课200元", "200元"),
        ("人均100元", "10"),
        ("我们不确定客单价是否300元", "300元"),
    ],
)
def test_not_order_amount(p, text, value):
    with pytest.raises(ValueError):
        write(p, add("average_order_value", value, quote=text), text=text)


def test_user_edit_denial_and_explicit_correction(p):
    write(p, add("main_products", "水彩课"))
    fact = p["facts"][-1]
    with pytest.raises(ValueError):
        write(p, action("delete", fact, quote="删除水彩课"), text="不要删除水彩课")
    text = "不是水彩课，是手工课"
    write(p, action("edit", fact, value="手工课", quote=text), text=text)
    assert payload(p)["main_products"] == "手工课"
    write(p, add("industry", "教育培训", source="derived", depends_on=[p["facts"][-1]["id"]]), text="")
    assert p["facts"][-1]["status"] == "pending"


def test_paraphrasing_is_not_confirmation(p):
    text = "顾客都是附近的居民"
    write(p, add("target_customers", "社区居民", quote=text), text=text)
    assert p["facts"][-1]["status"] == "pending"
    assert payload(p)["target_customers"] == ""


def test_sale_stop_retires_implicit_dependencies_and_export(p):
    # 模拟批内先描述特点再给出产品，两个条目均缺省 scope。
    text = "我们是花卉零售，店在宁波市海曙区云青路42号，卖绿植和鲜花，鲜花当天采购，绿植可换盆，客户大多是附近上班族。"
    write(
        p,
        add("brand_features", "鲜花当天采购", quote=text),
        add("brand_features", "绿植可换盆", quote=text),
        add("industry", "花卉零售", quote=text),
        add("company_address", "宁波市海曙区云青路42号", quote=text),
        add("main_products", "鲜花", quote=text),
        add("main_products", "绿植", quote=text),
        add("feature_details", "可换盆", quote="可换盆"),
        add("target_customers", "附近上班族", quote=text),
        text=text,
    )
    assert export_profile(p)["compatible"]
    assert [f["scope"] for f in p["facts"] if f["field"] == "brand_features"] == ["鲜花", "绿植"]
    assert payload(p)["feature_details"] == "绿植：可换盆"
    plants = next(f for f in p["facts"] if f["value"] == "绿植")
    flowers = next(f for f in p["facts"] if f["value"] == "鲜花")
    stop = "我们不卖绿植了，主要做鲜花。"
    with pytest.raises(ValueError):
        write(p, action("delete", flowers, quote=stop), text=stop)
    changed = write(p, action("delete", plants, quote=stop), text=stop)
    assert changed == ["main_products", "brand_features", "feature_details"]
    draft = export_profile(p)
    assert not draft["compatible"]
    assert draft["missing_required"] == ["brand_features"]
    assert draft["payload"]["brand_features"] == "鲜花当天采购"
    assert draft["payload"]["target_customers"] == "附近上班族"
    assert "绿植" not in repr(draft)
    with pytest.raises(ValueError):
        write(p, add("brand_features", "绿植可换盆", quote=text), text=text)


def test_multiple_businesses_and_scope_mismatch(p):
    write(p, add("main_products", "民事调解"), add("main_products", "劳动仲裁"))
    text = "民事调解和劳动仲裁里有一项支持线上沟通，民事调解可以远程办理。"
    write(
        p,
        add("brand_features", "支持线上沟通", quote=text),
        add("feature_details", "可以远程办理", scope="劳动仲裁", quote=text),
        text=text,
    )
    assert all(f["status"] == "pending" and not f["scope"] for f in p["facts"][-2:])
    assert not payload(p)["brand_features"] and not payload(p)["feature_details"]
    text = "民事调解和劳动仲裁只有一项收费300元"
    with pytest.raises(ValueError):
        write(p, add("feature_details", "收费300元", scope="民事调解", quote=text), text=text)


def test_order_value_and_product_price_in_separate_clauses(p):
    text = "油画课单价120元，客单价约350元"
    write(
        p,
        add("average_order_value", "约350元", quote=text),
        add("feature_details", "单价120元", scope="油画课", quote=text),
        text=text,
    )
    assert payload(p)["average_order_value"] == "约350元"
    assert payload(p)["feature_details"] == "油画课：单价120元"


def test_repeated_drafts_do_not_leak_internal_state(p):
    write(p, web("main_products", "油画课"), text="", sources=[WEB])
    draft = export_profile(p)
    assert isinstance(draft["payload"], dict) and set(draft["payload"]) == set(FIELDS)
    assert "油画课" not in repr(draft)
    draft["payload"]["name"] = "外部修改"
    assert payload(p)["name"] == "晓湾工坊"
    write(p, action("delete", p["facts"][0]))
    assert len(p["facts"]) == 0 and set(payload(p).values()) == {""}
    assert set(export_profile(p)["missing_required"]) == set(list(FIELDS)[:5])


def test_confirm_different_number_or_lookup_request_rejected(p):
    write(p, web("average_order_value", "180元"), text="", sources=[WEB])
    amount = p["facts"][-1]
    for text in ("确认客单价1180元", "帮我确认客单价180元", "客单价180元，确认的是产品"):
        with pytest.raises(ValueError):
            write(p, action("confirm", amount, quote=text), text=text)
    write(p, action("confirm", amount, quote="确认客单价180元"), text="确认客单价180元")
    assert payload(p)["average_order_value"] == "180元"


def test_retried_operations_bind_scope_without_duplicates(p):
    text = "我们卖绿植，绿植可换盆。"
    write(p, add("brand_features", "可换盆", quote="可换盆"), text=text)
    write(p, add("main_products", "绿植", quote="卖绿植"), text=text)
    assert p["facts"][1]["scope"] == "绿植"
    assert p["facts"][1]["evidence"]["quote"] == "绿植可换盆"
    with pytest.raises(ValueError):
        write(p, add("brand_features", "绿植可换盆", quote="绿植可换盆"), text=text)


def test_past_or_negated_online_status_does_not_remove_address(p):
    write(p, add("company_address", "青山路11号"))
    for text in ("以前是纯线上", "我们不是没有门店", "假如没有固定的经营地址"):
        with pytest.raises(ValueError):
            write(p, {"op": "no_address", "quote": text}, text=text)
    assert payload(p)["company_address"] == "青山路11号"


def test_unchanged_edit_preserves_every_dependency(p):
    write(p, add("main_products", "木工课"), add("brand_features", "木工课提供工具"))
    write(p, web("industry", "艺术教育"), text="", sources=[WEB])
    actual = deepcopy(p)
    for fact in p["facts"]:
        assert write(p, action("edit", fact, value=fact["value"])) == []
    assert p == actual
    assert not payload(p)["industry"]
    assert p["facts"][-1]["evidence"]["url"] == WEB["url"]
