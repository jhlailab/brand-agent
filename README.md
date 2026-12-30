# Brand Agent V1.1 本地体验版

在 Windows 双击 `start.cmd`，浏览器打开 [本机网页版](http://127.0.0.1:8787/)。在启动窗口按 Ctrl+C 可停止服务。只绑定本机，刷新或重新启动后可通过「我的品牌档案」继续。

输入品牌或门店名称，助手会并行查找高德门店与网页资料。遇到同名商家先选主体。右侧的候选卡只确认展示过的内容。「部分需要修改」可以只勾选正确项，其余项留在左侧修改。价格、资质、承诺等请逐项核实。

助手会根据最新资料生成单选、多选或开放问题。多选时可在输入框补充细节，再一起发送。也能自定义、跳过或随时纠正。左侧默认收起空白字段，点「未填写」可以展开添加。旧版档案可以点「继续完善」，沿用已有搜索记录和剩余次数。

选择「完成与导出」查看预览。正式文件只含 GEO 九个字符串字段。草稿把这九项放在 `payload` 内，另附 `compatible`、`missing_required`、`issues`。待确认内容不导出。无实体地址或只有一个特点可以保留草稿，详见 [GEO 对接说明](docs/geo.md)。

## 运行和配置

- 这台电脑已构建前端并准备好 Python 虚拟环境。本机使用 DeepSeek V4 Pro、高德 Web 服务与独立 DeepSeek Search。阿里云 OpenSearch Pro 需另配工作空间接入地址和密钥，详见 [检索配置](docs/search.md)。
- 仅在本地 `.env` 配置凭据。换机时安装 uv 与 Node.js 22.12+，把 `.env.example` 复制为 `.env` 后自行填入所需凭据，再运行 `start.cmd`。缺少模型时仍可手填。配置变更后需重启。
- 建档会将品牌名发送给检索服务，后续可能追加公开检索。档案、必要对话与候选会发给所配置的模型，按接口用量计费。请勿输入机密资料。
- 自动保存到 `data/brands.sqlite3`。请勿公开 `.env` 或 `data/`。未接入原 GEO 项目，未部署到公网。

## 修改代码后重新运行

```powershell
uv sync --frozen --python 3.12
Set-Location frontend
npm ci
npm run build
Set-Location ..
.\.venv\Scripts\python.exe -m scripts.serve
```

[实现设计](docs/design.md) 说明了流式消息、工具调用与版本校验。本次为核心流程体验版，完整验收已暂停。自动化评测不随启动运行。
后台按最近一小时统计各服务请求，配置项见 .env.example。MAX_TURN_CALLS 限制每轮请求，最高 8 次。
