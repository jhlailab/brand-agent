"""在独立进程中让原 GEO 读取一份品牌资料，只使用内存 SQLite。"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_GEO = ROOT.parent / "geo-agent"

CHECK_FORM = r"""
import { registerHooks } from 'node:module'
import { pathToFileURL } from 'node:url'
import { readFileSync } from 'node:fs'
import assert from 'node:assert/strict'
registerHooks({resolve(specifier, context, next) {
    if (specifier.startsWith('@/')) {
        return { shortCircuit: true, url: pathToFileURL('src/'+specifier.slice(2)+'.ts').href }
    }
    return next(specifier, context)
}})
const { useBrandForm } = await import('./src/composables/useBrandForm.ts')
const { INDUSTRY_GROUPS } = await import('./src/data/brandFormOptions.ts')
const { parseIndustry, formatIndustry } = await import('./src/utils/brandFormCodec.ts')
const data = JSON.parse(readFileSync(0,'utf8'))
const vm = useBrandForm()
Object.assign(vm.form, data)
assert.equal(vm.canSubmit.value, true)
for (const [k,v] of Object.entries(data)) assert.equal(vm.toPayload()[k], v)
for (const industry of [data.industry, '水彩体验工坊', INDUSTRY_GROUPS[0].name+' / 水彩体验工坊']) {
    assert.equal(formatIndustry(parseIndustry(industry, INDUSTRY_GROUPS)), industry)
}
vm.form.brand_features = '小班授课'
assert.equal(vm.canSubmit.value, false)
vm.form.brand_features = data.brand_features
vm.form.company_address = ''
assert.equal(vm.canSubmit.value, false)
console.log("GEO useBrandForm + industry codec OK")
"""


def sample():
    sys.path.insert(0, str(ROOT))
    from app.profile import apply, export_profile, new_profile

    p = new_profile("映蓝水彩工坊")
    values = {
        "industry": "艺术教育 / 水彩创作",
        "company_address": "示例市一街一号",
        "main_products": "水彩体验课、写生课",
        "brand_features": "小班授课、提供画材",
        "feature_details": "主打服务：水彩体验课",
        "average_order_value": "约 180 元",
        "target_customers": "绘画初学者",
        "brand_positioning": "社区水彩工作坊",
    }
    apply(p, [{"op": "add", "field": k, "value": v} for k, v in values.items()], p["revision"])
    apply(
        p,
        [
            {
                "op": "add",
                "field": "main_products",
                "value": "未经确认的课程",
                "source": "derived",
                "depends_on": [p["facts"][0]["id"]],
            }
        ],
        p["revision"],
        message={"id": "m", "role": "user", "text": ""},
    )
    result = export_profile(p)
    assert result["compatible"] and result["payload"] == {"name": "映蓝水彩工坊", **values}
    return result["payload"]


def check(backend: Path, payload: dict):
    sys.path.insert(0, str(backend))
    from app.modules.article.agent_workflow import _load_input
    from app.modules.article.schemas import AgentAngleRequest
    from app.modules.brand.facts import confirmed_facts
    from app.modules.brand.repository import create
    from app.modules.brand.schemas import BrandCreate
    from sqlmodel import Session, SQLModel, create_engine

    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as db:
        brand = create(db, BrandCreate.model_validate(payload))
        facts = {f["key"]: f["value"] for f in confirmed_facts(brand)}
        keys = [
            "name",
            "industry",
            "address",
            "products",
            "features",
            "details",
            "price",
            "target",
            "positioning",
        ]
        assert facts == dict(zip(keys, payload.values(), strict=True))
        record = _load_input(db, AgentAngleRequest(brand_id=brand.id, article_type="search_qa"))
        assert record.profile["brand_name"] == payload["name"]
        for key in ("industry", "main_products", "company_address"):
            assert record.profile[key] == payload[key]
        assert "未经确认的课程" not in repr(record)
        print(
            json.dumps(
                {
                    "confirmed_facts": facts,
                    "article_profile": record.profile,
                    "restricted_features": record.restricted_features,
                },
                ensure_ascii=False,
                indent=2,
            )
        )


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--geo", type=Path, default=DEFAULT_GEO, help="原 GEO 仓库路径")
    parser.add_argument("--frontend", action="store_true", help="用 Node 24 加载原 GEO 的 Vue 表单校验")
    parser.add_argument("--verify", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    backend = args.geo.resolve() / "backend"
    if args.verify:
        check(backend, json.loads(sys.stdin.buffer.read().decode("utf-8")))
        return
    interpreter = backend / ".venv" / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    if not interpreter.exists():
        parser.error(f"需要原 GEO 已有虚拟环境 {interpreter}")
    data = json.dumps(sample(), ensure_ascii=False).encode("utf-8")
    if args.frontend:
        subprocess.run(
            ["node", "--input-type=module", "-e", CHECK_FORM],
            cwd=backend.parent / "frontend",
            input=data,
            check=True,
        )
    # 两个项目都使用 app 包，隔离解释器并关闭字节码缓存以免写入原仓库。
    subprocess.run(
        [str(interpreter), "-I", "-B", str(Path(__file__).resolve()), "--verify", "--geo", str(args.geo)],
        input=data,
        check=True,
    )


if __name__ == "__main__":
    main()
