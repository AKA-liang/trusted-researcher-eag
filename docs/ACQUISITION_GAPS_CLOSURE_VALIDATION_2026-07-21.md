# 信息获取六项缺口补齐与验证（2026-07-21）

## 结论

六项缺口已经进入实际代码路径，并完成单元、容器和公网分层验证。这里的“完成”指：存在可调用实现、失败会显式上报、输出可审计，并至少完成 mock 或真实环境验证；不把缺少第三方凭据时的路径写成成功。

2026-07-22 配置状态更新：Mastodon 已在 `mastodon.social` 完成令牌账户验证和项目连接器全文搜索实测；一次 `AI coding tools` 查询返回 10 条标准化候选。X 官方 recent-search 和 Google Cloud Vision 因当前无法取得凭据而主动暂缓，保持为空配置，并分别记录为 `unavailable` / `not_configured`，不得阻塞研究任务或被写成已成功。替代路径继续保留 X/微信站点约束网页检索、Bluesky 公共 API、本地 OCR、图像去重和普通图像搜索。

## 1. 社交平台发现与覆盖均衡采样

实现文件：

- `src/trusted_researcher/acquisition/social_discovery.py`
- `src/trusted_researcher/acquisition/social_connector.py`

能力：

- X 官方 `/2/tweets/search/recent`：Bearer 认证，作者展开、发布时间、语言、会话和互动指标标准化；明确标注为 recent search，不伪装成全历史检索。
- X 公共网页降级：通过已配置的通用搜索引擎执行 `site:x.com` 约束检索。
- 微信公众号文章：通过 `site:mp.weixin.qq.com` 约束发现文章，再进入静态抓取或 Playwright；文章 URL 被识别为专用社交类型。
- Bluesky：调用不要求认证的公共 AppView `app.bsky.feed.searchPosts`。
- Mastodon：调用目标实例 `/api/v2/search?type=statuses`，仅在有用户令牌时将其标为全文状态搜索。
- Reddit 线程继续优先使用公开 JSON 表示；Hacker News、GitHub 继续走既有专用连接器。
- 对候选按平台轮转、作者上限和时间桶审计生成覆盖均衡样本；输出明确写入 `representativeness_claim: none`，避免把方便样本说成统计代表样本。
- 研究控制器只对 `community` 来源意图启用社交扩展（可配置），并保存 `social_sampling_audit` 任务工件。

站点约束不是搜索 API 的硬过滤：Brave 实测对微信约束返回 10 条上游候选，其中只有 2 条属于 `mp.weixin.qq.com`；X 约束的 10 条中 0 条属于 `x.com`。连接器现在对最终 hostname 再做强过滤，记录 `off_domain_candidate_count`，不会把相邻新闻页误标成平台样本。本次微信可得到 2 条公共文章；X 公共网页兜底为 0，因此当前环境要稳定覆盖 X 仍需 `X_BEARER_TOKEN`，不能声称已经取得 X 样本。

官方边界参考：[X recent search](https://docs.x.com/x-api/posts/search-recent-posts)、[Bluesky public AppView](https://docs.bsky.app/docs/api/app-bsky-feed-get-author-feed)、[Mastodon search](https://docs.joinmastodon.org/methods/search/)。

## 2. 图像 OCR、视觉理解、反向图片检索与去重

实现文件：

- `src/trusted_researcher/acquisition/image_extractor.py`
- `src/trusted_researcher/acquisition/image_dedup.py`

能力：

- Pillow 安全解码、最大像素门禁、格式和尺寸记录。
- Tesseract TSV OCR；按 OCR 行生成像素 bounding box、原图 SHA-256、引擎版本、语言和 `image_region` 定位器。
- 批量定位器回放只执行一次 OCR，逐块核对 bbox 与原文。
- SHA-256 精确去重、dHash 感知去重、OCR token 与视觉标签联合相似度判断；不会只按 URL 去重。
- 可选 Google Cloud Vision 同时请求 OCR、标签、Logo 和 Web Detection；全图、局部、相似图及匹配网页会转成二跳导航线索。
- 未配置 Google key 时，本地 OCR 仍可用，视觉状态明确为 `not_configured`。

Google 官方 Web Detection 会返回匹配网页、全匹配、局部匹配和视觉相似图片：[Web detection](https://docs.cloud.google.com/vision/docs/internet-detection?hl=en)。

容器实测：主 EAG 镜像内 Tesseract `5.5.0` 对生成图片识别出 `Revenue 125`，并生成可回放定位块。

## 3. Word、Excel、PowerPoint 完整提取与定位器回放

实现文件：`src/trusted_researcher/acquisition/office_documents.py`。

现代 Office Open XML 支持范围：

- Word：正文、页眉、页脚、脚注、尾注、批注、替代文本。
- Excel：共享字符串、内联字符串、布尔值、公式与缓存值、单元格坐标、批注、图表文本和替代文本。
- PowerPoint：幻灯片、备注、批注、图表、图示和替代文本。

证据块直接锚定原始 OOXML ZIP 的 part name、对象类型、对象序号和对象键，例如 `xl/worksheets/sheet1.xml + B1`；Markdown 只保留为人类审阅子工件，不再作为原始证据替身。通用 replay runner 已支持 `office_xml_item`。

容器实测：动态生成 DOCX 后提取 `Annual revenue 125`，对原文件定位回放通过。

边界：旧式二进制 `.doc/.xls/.ppt` 仍显式返回 `unsupported_office_format`；不能把经 LibreOffice 转换的子文件冒充原二进制对象定位。若产品必须覆盖旧格式，应作为单独连接器和样本集验收。

## 4. 财经、天气、体育、本地结构化连接器

实现文件：`src/trusted_researcher/acquisition/vertical_connectors.py`。

- 财经：SEC ticker→CIK、Company Facts XBRL、submissions filing index；保存原 JSON 和标准化事实行，并标记为监管一手来源。官方说明：[SEC EDGAR APIs](https://www.sec.gov/search-filings/edgar-application-programming-interfaces)。
- 天气：Open-Meteo 地名解析、逐小时和逐日预报，包含坐标、时区、模型生成耗时。官方说明：[Forecast API](https://open-meteo.com/en/docs)、[Geocoding API](https://open-meteo.com/en/docs/geocoding-api)。
- 本地：Open-Meteo 地名/邮编解析与 Nominatim 地址/POI 搜索；Nominatim 返回值标注缓存和公共实例限速义务。
- 体育：TheSportsDB 赛事名称、赛季、日期和指定日期赛事；持久化来源 URL 中 API key 被替换为 `{api_key}`。官方说明：[TheSportsDB API](https://www.thesportsdb.com/documentation)。

公网实测：

- Open-Meteo：上海地点 1 条、未来 2 日记录 2 条，成功。
- SEC EDGAR：AAPL Company Facts 24,852 条标准化事实记录，成功。
- TheSportsDB：`Arsenal vs Chelsea` 返回 1 条赛事，成功。
- Nominatim：不合规 `.invalid` 联系标识得到 HTTP 403；使用合规自定义 User-Agent 后“上海外滩”返回 2 条，身份配置错误可复现且不会被吞掉。

## 5. 任意站点登录与表单流程自动发现

实现文件：

- `src/trusted_researcher/acquisition/interaction_discovery.py`
- `src/trusted_researcher/acquisition/browser_fetcher.py`

渲染完成后自动识别普通 `<form>` 和由 JavaScript 控制、没有 form 容器的字段集合。记录字段类型、name/id、autocomplete、required、标签、提交动作、方法和按钮；识别 credential、OTP、CAPTCHA、上传、支付、删除及 POST 状态变更风险。

发现器不读取或持久化字段 value。它只生成从环境变量填充的建议步骤。GET 搜索/筛选表单可标为 `safe_read_only_candidate`；登录、OTP、POST、支付和未知流程必须由 `owner_authorized=true` 的显式浏览器规则执行。已有 storage-state 会话可继续复用。

容器实测：`trusted-researcher-eag-browser` 成功构建，Chromium `150.0.7871.124` 实际启动并从渲染 DOM 中识别出登录表单。此前“Playwright 容器未通过”的状态已关闭。

## 6. 本地 SearXNG 零候选

实现文件：

- `infra/searxng/settings.yml`
- `src/trusted_researcher/acquisition/providers/searxng.py`

根因不是单一网络不通：DuckDuckGo/Startpage/Brave/Google News 等抓取引擎在本机出口出现 CAPTCHA、429 或空响应，但 HTTP 聚合端仍可能返回 200；旧适配器把 200 + 空结果当成成功。

修复：

- 默认引擎按本机出口实测结果分为 general/news/images 稳定池，失败引擎显式禁用。
- 默认返回空时按垂直类型重试显式稳定池。
- 两轮仍无候选时抛出 `zero_candidates`，保存首轮/末轮 unresponsive engine、vertical 和 fallback 状态。
- 研究控制器把成功页 diagnostics 写入 QueryAttempt；失败不再混入成功率。

容器第一次复验：连续 3 轮 × 4 类查询，共 12 次。网页“智元 10000台”每轮 30 条；“优必选 年报”23–30 条；新闻 32 条；图像 201–209 条。12 次 `unresponsive_engines` 均为 0。

随后继续压力复验发现 Google CSE 在密集调用后会进入限流，且默认 5 秒 httpx 超时会把部分仍在工作的本地聚合请求截断。没有沿用第一次结果宣称问题结束，而是继续调整：中文 general 稳定池改为 360 Search + Bing，英文为 Bing；Google CSE、百度及出现 CAPTCHA 的搜狗/夸克退出稳定池；新闻固定 DuckDuckGo News + Wikinews；图像固定 Bing Images + DuckDuckGo Images。生产控制器使用 20 秒 discovery read timeout，并对 transport error 最多重试 3 次。

最终适配器级并发复验（生产 20 秒 timeout）：网页 17、年报 16、新闻 32、图像 183 条，4/4 首次请求成功，4 类 `unresponsive_engines` 均为 0。

## 验证总表

| 项目 | 单元/契约测试 | 容器测试 | 公网测试 | 当前状态 |
|---|---:|---:|---:|---|
| 社交连接器与采样 | 通过 | 代码已入两镜像 | Bluesky/站点检索可用；X/Mastodon 官方路径待凭据 | 可用，凭据边界显式 |
| 图像 OCR/回放/去重 | 通过 | Tesseract 实识别通过 | Google Web Detection 待 key | 本地链可用，云视觉待配置 |
| Office OOXML | 通过 | 原文件回放通过 | 不需要外部服务 | 可用 |
| 四类结构化垂直 | 通过 | 导入通过 | 4 类实测，Nominatim 合规 UA 后通过 | 可用 |
| 登录/表单发现 | 通过 | Chromium 实启动通过 | 任意站点执行仍受授权/站点凭据约束 | 发现可用，执行受控 |
| SearXNG | 通过 | 健康；最终 4 类并发均非空、零 unresponsive | 多引擎真实出口并经历限流压力校准 | 已关闭零候选伪成功 |

全量测试：267 项通过。Docker Compose 配置校验通过；主 EAG 和浏览器镜像均构建成功。
