# 双路检索验证

本机于 2026-12-29 使用已有凭据查询三个公开名称。高德 Web 服务、DeepSeek 独立网页搜索、Tavily Basic 均能返回结构化数据。未找到已开通的阿里云 OpenSearch 工作空间密钥与接入地址，因此当前项目本机用高德和 DeepSeek Search。阿里云保留为默认配置，已验证请求与响应格式，真实鉴权和效果仍待补验。

## 三个样本

每个渠道只按名称查询一次，不提供城市，最多取前 5 项。原始探测 9 次请求全部成功。在分别筛掉无关结果后，名称相关结果与用户实际经营主体仍需分开判断。

| 输入 | 高德 | DeepSeek Search | Tavily Basic | 处理 |
| --- | --- | --- | --- | --- |
| 喜茶 | 取到北京、廊坊等地 5 个网点 | 5 条相关新闻或机构介绍 | 5 条介绍、百科及讨论 | 先区分品牌与门店，不能把新闻中的加盟信息写成该店承诺 |
| 老地方早餐店 | 2 条省略“店”的近名，北京和廊坊各一条 | 5 条中仅五华县商户条目明确命中 | 5 条中仅许昌一家明确命中 | 来源所指地区不同，需商家补充城市或门店名称 |
| 君辉肠粉店 | 3 条，均属其他行业或商户 | 5 条，未命中原名 | 5 条，未命中原名 | 不填候选，继续对话 |

第三组测试依据[梅州市梅县区政府发布的食品经营许可名单](https://www.gdmx.gov.cn/attachment/0/182/182622/2613571.pdf#page=2)选取真实小店简称。名单只能证明公示时存在该名称，无法据此确认当前经营状态。测试没有把这份名单或地址放入检索输入。

DeepSeek 搜索这三次耗时 0.73、0.89、0.92 秒，Tavily 为 2.11、1.56、1.38 秒。两者在同名和稀疏样本上都不足以识别唯一主体。考虑这批样本的等待时间、已有凭据和正文提取能力，采用 DeepSeek 的独立文本 Search 接口。样本量很小，未做召回率或全国商户覆盖率推断。Tavily 只留在对照脚本中。

随后用项目的 `app.search.search` 复跑高德和 DeepSeek，6 次请求正常返回。两路都各有 2 次留下可展示候选、1 次无匹配。按上表顺序，高德返回数为 5、2、3，过滤后保留 5、2、0。网页返回数为 5、5、5，保留 5、1、0。排序有波动，复跑时喜茶具体分店和新闻可与首次不同。

## 接口、权益与费用

| 渠道 | 调用方式 | 公开价格与配额 |
| --- | --- | --- |
| 高德 | [基础地点关键词搜索](https://lbs.amap.com/api/webservice/guide/api/search/)，`extensions=base`，有城市时额外限定 `citylimit=true` | [基础搜索计费](https://lbs.amap.com/pages/base_service_price)为 30 元/万次，个人认证开发者表列月配额 5000 次、3 QPS。未登录控制台核查本账号剩余额度、减免及商业授权 |
| 阿里云 | [OpenSearch Web Search](https://help.aliyun.com/zh/open-search/ai-search-open-platform/web-search)，默认 `way=pro` 和 `content_type=mainText`，关闭改写，不启用扩展搜索 | [调价公告](https://help.aliyun.com/zh/open-search/web-search-price-adjustment-announcement)列明 Lite、Pro、Max 分别为 12、18、28 元/千次。接口文档列工作空间上限 3 QPS |
| DeepSeek | [独立 Search API](https://api-docs.deepseek.com/zh-cn/guides/search/)，`POST /v1/tools/search`，开启 `need_content` | [公开报价](https://api-docs.deepseek.com/zh-cn/quick_start/pricing/)为每千次成功请求 5 元。独立请求按搜索计费，返回内容送入模型还需另计输入 token |
| Tavily | [Basic Search](https://docs.tavily.com/documentation/api-reference/endpoint/search)，固定 basic，关闭自动参数选择 | [公开报价](https://docs.tavily.com/documentation/api-credits)为 1 credit/次，免费档 1000 credits/月，按量计费 0.008 美元/credit。三次响应各计 1 credit，[用量接口](https://docs.tavily.com/documentation/api-reference/endpoint/usage)显示查询时仍在月度额度内 |

仅上述两批探测共调用高德 6 次、DeepSeek 6 次、Tavily 3 次。按基础公开单价估算，前两项合计 0.048 元，Tavily 消耗 3 credits，按量等值 0.024 美元。未包含 Agent 对话和其他验收用例，未开通新服务、充值或升级套餐。以账号实际账单为准。

按单份档案最多 3 次网页和 2 次地图检索计算，当前组合搜索费上限估算为 0.021 元，切换为阿里 Pro 后为 0.060 元，均未扣除配额减免、未计入模型费用。

## 配置与证据边界

- 高德仅使用后端 `AMAP_WEB_SERVICE_KEY`。结果只取 POI ID、名称、地区、地址和类目。电话字段不写入档案、模型输入或探测文件。
- `WEB_PROVIDER=opensearch` 使用 `OPENSEARCH_API_KEY`、`OPENSEARCH_ENDPOINT` 和 `OPENSEARCH_WAY=pro`。在[工作空间 API Keys 页面](https://help.aliyun.com/zh/open-search/ai-search-open-platform/get-service-call-address)取得 HTTPS 域名，接入地址填写完整路径，如 `https://<工作空间域名>/v3/openapi/workspaces/default/web-search/ops-web-search-001`，替换为实际工作空间名。
- `WEB_PROVIDER=deepseek` 使用 `DEEPSEEK_SEARCH_KEY`。仅当模型地址为官方 HTTPS 根路径或 `/v1` 时，可省略独立搜索密钥并复用 `LLM_API_KEY`。不会把第三方模型密钥转给 DeepSeek。
- 每次只请求选定服务一次。失败、配置缺失、无匹配分开返回；不会自动切换其他付费接口。检索限于简短关键词和城市，拒绝常见联系方式及密钥格式，不提交对话历史。请勿在名称和查询词中输入隐私或凭据。
- 仅展示与品牌名有文字关联的候选。地图名称省略末尾“店”时可提示为近名，不能凭此确定身份。网页保留实际标题、链接、摘要、提取时间及可用的正文片段，正文缺失时标注仅有摘要。来源页面内容是未核实的数据。正文截取和字面过滤可能漏掉别名、异体字和超长网页中的信息，检索次数不能替代核实。

## 复跑与记录

在项目根目录执行以下命令。第一行使用模拟响应离线检查协议和错误处理。第二行会对当前配置的两个真实接口各发起三次查询。若额外配置了 `TAVILY_API_KEY` 且需要复核选型，可为第二行加上 `--compare-tavily`，另计 3 credits。

```powershell
uv run python -m pytest -q tests/test_search.py
uv run python -m scripts.probe_search
```

首次三路探测保留在本机 `data/probes/<渠道>-<店名>.json`。文件保留响应条目、请求时间、耗时、返回状态和可用的用量信息，省略无关字段并遮盖长数字及联系方式。部分原始链接中的数字也会被遮盖。项目复跑的标准化记录在 `data/probes/20261229-212456-729252/`，含可核查的来源链接。后续脚本每次创建独立的时间戳目录。所有探测记录仅存本机，已排除出版本控制。

