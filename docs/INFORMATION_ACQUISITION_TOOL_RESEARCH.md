# 可信研究员：信息获取工具调研与方案建议

> 文档版本：v0.1  
> 文档状态：技术调研 / 待验证决策  
> 调研截止时间：2026-07-17  
> 对应文档：`PRD_TRUSTED_RESEARCHER.md`、`PROJECT_PLAN_TRUSTED_RESEARCHER.md`、`VERTICAL_SLICE_SPECS.md`

## 1. 结论先行

不建议 fork GPT Researcher、STORM、Open Deep Research、Vane 等完整项目作为可信研究员的产品底座。这些项目很适合学习“问题拆解、并行搜索、迭代研究和报告生成”，但其核心产物通常是 `context`、`raw_notes`、搜索摘要或带 URL 的文章，无法天然满足本项目的 SourceDocument、EvidenceSpan、Claim、来源独立性、冲突和版本审计要求。

建议由项目自建一个边界清楚的内部工具：**Evidence Acquisition Gateway，证据采集网关，简称 EAG**。

EAG 不是一个“更大的爬虫”，而是把候选来源转换成**可审计证据材料**的统一入口。它负责：

1. 通过可替换 Provider 和直接连接器发现候选来源。
2. 按策略选择静态 HTTP、浏览器或文档解析路径。
3. 同时保存允许保存的原始材料、解析结果、抓取元数据和版本哈希。
4. 生成带稳定定位器的内容块，使后续 EvidenceSpan 能回到网页 DOM、PDF 页码和版面区域。
5. 完成 URL 规范化、精确重复、近似重复和共同上游线索识别。
6. 把搜索摘要严格限制为“发现线索”，不得直接进入证据层。

MVP 推荐技术组合：

| 能力 | 首选 | 定位 |
|---|---|---|
| 中文网页发现 | [博查 Web Search](https://github.com/BochaAI/bocha-search-mcp) 候选 | 中文查询首路，必须先做 Golden Source 覆盖测试和合同审查 |
| 全球网页发现 | [Brave Search API](https://brave.com/search/api/) 候选 | 英文及全球来源首路，独立索引；结果存储权需按套餐确认 |
| 技术/语义补充发现 | [Exa Search](https://exa.ai/docs/reference/search) 候选 | 技术资料、相似页面和研究文献的补充路径，不作为唯一发现源 |
| 开源聚合搜索 | [SearXNG](https://docs.searxng.org/dev/search_api.html) | 本地开发、覆盖实验和降级路径，不承担生产主 SLA |
| 静态网页获取 | `httpx` + [Trafilatura](https://trafilatura.readthedocs.io/en/latest/corefunctions.html) | 低成本首路；提取正文、元数据和结构候选 |
| 动态网页获取 | [Crawl4AI](https://docs.crawl4ai.com/core/quickstart/) 封装在内部适配器后 | Chromium 渲染、会话、JS 交互和动态内容；不得让其返回结构穿透业务层 |
| PDF/Office/图片解析 | [Docling](https://docling-project.github.io/docling/) | PDF 页码、阅读顺序、表格、OCR、版面框和 provenance 的主解析器 |
| 原始快照 | S3 兼容对象存储；必要时使用 [warcio](https://github.com/webrecorder/warcio) | 保存原始响应/文件、哈希和必要 HTTP 元数据；MVP 不部署完整网页归档平台 |
| 大规模站点爬取 | 暂不引入 Scrapy/Browsertrix | 当前每任务 20—40 个最终来源，先做有预算的定向采集 |

搜索 Provider 的最终顺序不能凭宣传材料决定。建议先实现统一契约，同时对“人形机器人”和“AI 编程产品”各冻结一组查询与 Gold Sources，测完中文、英文、官方来源、时效和重复率后再签署生产采购决策。

## 2. 从现有需求反推的工具边界

项目文档对信息获取的要求比常规 AI 搜索高一个层级。

### 2.1 必须支持的能力

- 中文问题同时检索中文和英文资料。
- 搜索发现、直接 URL、稳定站点连接器至少三类入口可以共存。
- 官方披露、网页、动态文档、PDF、Markdown 和 TXT 进入统一数据模型。
- 每条关键证据可以定位到原始页面、文档页码或明确正文位置。
- 保存抓取时间、内容哈希、解析版本、访问状态和允许保存的快照。
- 转载和同一新闻稿改写不能被计成多个独立证据。
- Provider 失败时可重试、切换或明确降级，不丢失已完成数据。
- 标准研究任务需在 10 分钟目标内并行发现和获取 20—40 个最终来源。
- 网页内容被视为不可信数据；必须防范 SSRF、Prompt Injection、恶意文件和密钥泄漏。

### 2.2 明确不应交给外部工具的核心资产

以下能力决定产品的可信度，应由项目自有模型和代码控制：

- SourceDocument、ParsedBlock、EvidenceSpan、Claim 和 Conflict 的 Schema。
- 内容块到原始材料的定位和版本关系。
- URL 规范化、重复聚类、来源家族和独立来源计数。
- 来源类型、第一手判断和质量信号。
- 研究覆盖度、证据缺口、引用蕴含和发布门禁。
- Provider 选择、预算、降级与契约测试。

搜索索引、浏览器内核、OCR 基础模型和通用正文抽取可以外购或复用，但其返回值必须先转换成内部契约。

## 3. 调研方法

本轮优先阅读了项目官方仓库、官方文档、API 文档和服务条款。GitHub 星数只作为生态规模的弱信号，不作为技术决策依据。

评估维度：

1. 中英文发现覆盖和时效。
2. 静态网页、动态网页、PDF 和结构化内容的获取能力。
3. 原文定位、provenance 和版本保存能力。
4. 去重与来源独立性支持。
5. Provider 可替换性和失败降级。
6. 并发、缓存、恢复、成本和可观察性。
7. SSRF、Prompt Injection、robots、访问条款和数据留存边界。
8. Python/FastAPI 技术栈的集成成本。
9. 开源许可证和自托管能力。
10. 两个首批垂直切片的适配度。

## 4. 完整研究项目：值得学习什么

### 4.1 对比结论

| 项目 | 值得学习 | 与本项目的根本差距 | 建议 |
|---|---|---|---|
| [GPT Researcher](https://github.com/assafelovic/gpt-researcher) | Planner/Execution/Publisher 分层、多 Retriever、多 Scraper、子查询并发、访问 URL 去重 | [数据流](https://github.com/assafelovic/gpt-researcher/blob/main/.claude/references/flows.md)主要把研究材料压成字符串 context 后写报告；URL 引用不等于 EvidenceSpan；缺少来源家族、Claim/Conflict 和发布门禁 | 学习 Provider 适配、并发和事件流；不作为产品底座 |
| [STORM](https://github.com/stanford-oval/storm) | 多视角问题生成、模拟追问、先知识整理再生成大纲 | 官方 README 明确其更适合写作前阶段；[知识收集实现](https://github.com/stanford-oval/storm/blob/main/knowledge_storm/storm_wiki/modules/knowledge_curation.py)中检索摘要会直接参与回答，证据粒度和来源审计不足 | 借鉴“视角驱动的补充提问”；禁止沿用 snippet 作为证据 |
| [Open Deep Research](https://github.com/langchain-ai/open_deep_research) | 结构化研究 brief、Supervisor/Researcher 并发、迭代上限、工具可配置、MCP 接入、评测入口 | [主工作流](https://github.com/langchain-ai/open_deep_research/blob/main/src/open_deep_research/deep_researcher.py)会把研究单元先压缩为 notes，再汇总报告；没有本项目要求的证据图和来源独立性 | 借鉴显式限制、并发研究单元和评测工程；不照搬多 Agent 数据流 |
| [PaperQA2](https://github.com/Future-House/paper-qa) | 文献元数据冗余获取、证据检索/排序、带引用回答、矛盾检测、可复现实验 | 重点是本地科学文献和论文，不覆盖开放网页的抓取、转载关系和动态版本 | 论文/技术研究连接器的重要参考；可评估复用部分检索思想 |
| [Local Deep Research](https://github.com/LearningCircuit/local-deep-research) | 多搜索引擎目录、研究策略切换、本地知识库、订阅、成本分析、robots 友好策略 | 仍以答案/报告为核心；README 中基准数字属于项目自报且样本有限，不能代替本项目 Golden Set | 学习 Provider 目录、分析面板和定期更新；自行复测所有质量结论 |
| [Vane（原 Perplexica）](https://github.com/ItzCrazyKns/Vane) | 自托管搜索问答 UI、速度/均衡/质量模式、SearXNG 集成、来源展示 | 面向回答引擎，缺少 EvidenceSpan、冲突、独立来源和审计状态 | 仅作交互和搜索模式参考 |
| [Spring AI Alibaba DeepResearch](https://github.com/spring-ai-alibaba/deepresearch) | 中文生态、多源搜索、搜索源权重、Plan-and-Execute、HITL、可观察性和安全代码沙箱 | Java 技术栈不一致；多 Agent 报告链仍不是证据优先数据模型 | 学习中文来源路由、权重配置和 HITL；不作为 Python MVP 基座 |

### 4.2 可吸收的方法

从上述项目中建议吸收以下方法，但用本项目的数据模型重新实现：

- **GPT Researcher：** 把 Retriever、Scraper、LLM 和报告层隔离；同一子问题并行搜索；用 visited URL 避免重复抓取。
- **STORM：** 在固定研究树之外，从不同利益相关者和反方视角生成补充问题；通过连续追问发现“未知的未知”。
- **Open Deep Research：** 为每次研究设并发上限、迭代上限、工具调用上限和明确完成信号；保留完整运行 trace。
- **PaperQA2：** 文献元数据从多个渠道交叉确认；证据先检索和排序，再允许进入答案；合成的图片/表格描述与原始文本分开保存。
- **Local Deep Research：** 将“原始搜索”与“需要 LLM 的研究”分开计费；将每个 Provider 的延迟、错误和成本展示出来。

### 4.3 不应吸收的方法

- 不以“搜索了 20 个来源”推导事实更可信。
- 不将搜索摘要、Provider 生成的 summary 或模型压缩 notes 直接当作证据。
- 不让报告生成器直接读取未经标准化的搜索结果。
- 不把点赞、评论数量或同一讨论串中的多条评论当成独立来源。
- 不让自由循环的 Agent 自行决定是否绕过安全策略、访问限制或质量门禁。

## 5. 基础工具调研

### 5.1 搜索发现

#### 博查 Web Search

[博查官方 MCP 仓库](https://github.com/BochaAI/bocha-search-mcp)显示 Web Search 可返回标题、URL、摘要、站点、发布时间等字段，并支持时间范围和每次最多 50 条结果。它是中文查询的强候选，但仍需验证：

- 两个垂直切片的 Gold Source Recall@10/20。
- 官方、交易所、政府和公司页面的排名表现。
- 英文来源覆盖、发布日期正确率和重复率。
- API SLA、查询和结果留存、结果再分发、内容安全责任和数据处理位置。

[博查服务协议](https://open.bochaai.com/terms-of-service)和[隐私政策](https://open.bochaai.com/privacy-policy)表明开发者需要承担内容安全义务，平台会处理 API 输入内容。用户问题、查询扩展和敏感企业上下文不得未经评审直接发送。

建议：中文查询首路候选；只使用 Web Search 的原始结果，不使用 AI Search 生成的答案或模态卡作为事实证据。

#### Brave Search API

[Brave Search API](https://brave.com/search/api/)提供独立网页索引、语言/国家/时间过滤、额外 snippets 和结果重排能力。它适合作为英文和全球公开网页的生产候选。需要注意：

- Brave 官方说明，保存全部或部分 API 结果需要相应存储权套餐。
- 搜索结果仍只是候选 URL；网页内容需由 EAG 独立获取和保存。
- 中文本地站点覆盖必须在 Golden Sources 上实测。

建议：全球发现首路候选，与博查形成不同索引的交叉覆盖。

#### Exa

[Exa Search API](https://exa.ai/docs/reference/search)支持自然语言/语义搜索、域名过滤、发布日期过滤、内容、highlights 和研究/公司/财务报告类别。它对技术文档、相似页面和研究资料有吸引力。

建议：作为补充发现 Provider；其 highlights、summary 和 synthesized output 只用于排序和查询扩展，不能成为最终 EvidenceSpan。

#### SearXNG

[SearXNG Search API](https://docs.searxng.org/dev/search_api.html)提供统一 HTTP API 和 JSON/CSV/RSS 格式；[引擎文档](https://docs.searxng.org/dev/engines/engine_overview.html)展示了大量外部引擎适配器。优点是开源、自托管、便于快速接入不同来源。

但它不是自有搜索索引。官方配置直接包含 CAPTCHA、403、429 后暂停引擎的机制，且不同引擎对时间、语言和查询语法支持不一致。公共实例通常禁用 JSON 输出。

建议：

- 本地开发和 Provider 契约验证。
- 用于补充覆盖、低成本探索或临时降级。
- 不作为生产唯一搜索路径，不承诺稳定覆盖。
- AGPL-3.0 部署和修改方式需做许可证评审。

#### 已排除：Google Custom Search JSON API

[Google 官方文档](https://developers.google.com/custom-search/v1/overview)显示该 API 已不向新客户开放，现有客户需在 2027-01-01 前迁移，因此不进入新项目候选。

### 5.2 网页获取和正文抽取

#### Crawl4AI

[Crawl4AI](https://github.com/unclecode/crawl4ai)是 Apache-2.0 的 Python 项目，官方文档展示了 Chromium、动态页面、会话、Hooks、CSS/XPath/LLM 抽取、原始 HTML、清理 HTML、Markdown、链接、媒体和缓存能力。

> 2026-07-19 实施更新：安装 Crawl4AI 0.9.2 时，本地下载文件 SHA-256 与包索引声明不一致，因此未绕过校验安装。当前先在相同内部 `BrowserFetcher` 契约后直接使用 Playwright 1.60.0；确认可信包或锁文件后再增加 Crawl4AI 适配器，不影响上层数据模型。

适合：

- JS 渲染后才出现内容的产品文档、定价页和公告页。
- 需要点击“加载更多”、滚动或等待特定 DOM 的页面。
- 在统一浏览器池中进行并发、会话和资源限制。

限制：

- `markdown_with_citations` 指的是页面内链接脚注，不是本项目的证据引用。
- 生成 Markdown 会丢失或改变 DOM 位置，不能直接作为唯一 EvidenceSpan 底座。
- 浏览器、反爬和站点变化会带来较高运维成本。

建议：封装为 `BrowserFetcher` 的默认实现；保留原始 HTML/最终 DOM，并由内部 Block Anchor 层生成定位器。

#### Firecrawl

[Firecrawl](https://github.com/firecrawl/firecrawl)提供搜索、scrape、crawl、map、浏览器交互和托管 API，适合快速原型或作为困难网页的托管降级路径。

不建议把自托管 Firecrawl 作为 MVP 核心底座：

- 核心仓库是 AGPL-3.0。
- [官方自托管说明](https://github.com/firecrawl/firecrawl/blob/main/SELF_HOST.md)明确，自托管实例无法访问包含高级 IP block 和 robot detection 能力的 Fire-engine。
- 托管服务把抓取、代理和数据处理交给外部供应商，需要单独评估数据留存、内容授权和成本。

建议：保留一个 `ManagedFetcher` 接口，必要时做小规模质量/成本对比；首版不绑定。

#### Trafilatura

[Trafilatura](https://trafilatura.readthedocs.io/en/stable/index.html)适合静态 HTML 的正文、标题、作者、日期、评论、链接和表格抽取，可输出 Markdown、JSON、HTML 和 XML。其[去重文档](https://trafilatura.readthedocs.io/en/latest/deduplication.html)还提供段落重复过滤和基于 SimHash 的近似重复能力。

建议：

- 静态 HTML 的默认主文本抽取器。
- `favor_precision` 与 `favor_recall` 两种配置都进入解析回归。
- 借用 SimHash 做候选近似重复信号，但跨任务去重状态放在 PostgreSQL，不依赖进程内缓存。
- Trafilatura 输出仍需映射回内部 DOM Block；不得只保存纯文本。

#### Scrapy

[Scrapy](https://github.com/scrapy/scrapy)在大规模站点遍历、调度、中间件、重试、AutoThrottle 和持久队列方面成熟。但 MVP 是按研究计划定向获取 20—40 个最终来源，不是建设通用网络爬虫。

建议：首版不引入；当直接连接器需要周期性遍历大量同构页面时再评估。

### 5.3 PDF 与文档解析

#### Docling

[Docling](https://docling-project.github.io/docling/)支持 PDF、Office、HTML、Markdown、图片、OCR、表格、公式、代码和多种统一输出。[DoclingDocument](https://docling-project.github.io/docling/concepts/docling_document/)包含文档层级、阅读顺序、内容项、版面 bounding boxes 和 provenance；这与 EvidenceSpan 非常接近。

建议：

- 作为 PDF、DOCX、PPTX、XLSX 和扫描件的主解析器。
- 保存 lossless Docling JSON，不只保存导出的 Markdown。
- PDF EvidenceSpan 使用 `page_number + doc_item_ref + bbox + text offsets`。
- 表格 Claim 保留表格、行列、单元格和单位上下文，不把表格简单压成自然语言。
- OCR、表格和 VLM 功能按文档类型开启，设置单文档超时和资源预算。

PaperQA2 的文献元数据和证据流程可作为上层参考，但不替代 Docling 的文档 provenance。

### 5.4 原始快照与重放

[Browsertrix Crawler](https://github.com/webrecorder/browsertrix-crawler)能够用浏览器高保真采集并生成 WARC/WACZ，适合正式网页归档。但它基于容器和浏览器，AGPL-3.0，运行和存储成本高于 MVP 的必要范围。

建议的 MVP 做法：

- 静态 HTTP：保存允许保存的响应 bytes、最终 URL、重定向链、必要响应头、抓取时间和 SHA-256。
- 动态网页：保存允许保存的最终 DOM、关键资源清单和必要截图；不默认保存整站资源。
- PDF/文件：保存原始 bytes 和哈希。
- 对需要标准 HTTP 归档格式的来源，使用 Apache-2.0 的 [warcio](https://github.com/webrecorder/warcio) 写入 WARC。
- 当产品进入持续更新、公开分享或合规归档阶段，再评估 Browsertrix/WACZ 独立服务。

快照保存必须受来源条款、robots、版权和最小必要原则控制。不能因为技术上能保存，就默认拥有永久保存或再分发权。

## 6. 推荐工具：Evidence Acquisition Gateway

### 6.1 定位

EAG 是研究工作流中的内部领域服务。MVP 期建议先作为 FastAPI 后端中的独立 Python package 和 worker 运行，避免过早拆成微服务；接口和数据表从第一天保持可独立部署。

```mermaid
flowchart LR
    PLAN["ResearchPlan / 子问题"] --> DISC["Discovery Broker"]
    DISC --> SEARCH["SearchProvider：博查 / Brave / Exa / SearXNG"]
    DISC --> DIRECT["DirectConnector：URL / RSS / GitHub / 官方站点"]
    SEARCH --> CAND["CandidateSource"]
    DIRECT --> CAND
    CAND --> POLICY["Acquisition Policy Router"]
    POLICY --> HTTP["Static HTTP Fetcher"]
    POLICY --> BROWSER["Browser Fetcher / Crawl4AI"]
    POLICY --> FILE["Document Fetcher"]
    HTTP --> RAW["Raw Artifact Store"]
    BROWSER --> RAW
    FILE --> RAW
    RAW --> HTML["HTML Block Parser / Trafilatura + DOM anchors"]
    RAW --> DOC["Docling Parser"]
    HTML --> SD["SourceDocument + ParsedBlock"]
    DOC --> SD
    SD --> DEDUPE["Canonicalize / Hash / Near-Duplicate / Source Family"]
    DEDUPE --> EVIDENCE["Evidence Builder"]
```

### 6.2 核心不变量

1. **搜索结果不是证据。** `snippet`、`summary`、Answer 和搜索结果中的数字只能帮助决定是否抓取。
2. **原始材料和解析视图同时存在。** 解析结果必须绑定原始 artifact 哈希和解析器版本。
3. **证据只引用带定位的原文。** 无法定位的文本不能支持关键 Claim。
4. **外部返回格式不得穿透。** Provider 和解析器输出先转换为内部契约。
5. **来源数量与独立来源数量分开。** URL 数量不能直接增加证据强度。
6. **失败是数据。** 403、429、付费墙、robots 拒绝、解析失败和版本变化都进入 SourceDocument 状态。
7. **安全策略高于 Agent 指令。** LLM 不得修改 URL allow/deny、内网阻断、内容大小、浏览器权限和抓取合规策略。

### 6.3 推荐包结构

```text
researcher/acquisition/
  contracts.py          # Provider-neutral Pydantic models
  discovery/
    base.py
    bocha.py
    brave.py
    exa.py
    searxng.py
    direct.py
  fetch/
    policy.py
    http.py
    browser.py
    document.py
  parse/
    html_blocks.py
    trafilatura_adapter.py
    docling_adapter.py
  normalize/
    urls.py
    metadata.py
    language.py
  dedupe/
    exact.py
    near_duplicate.py
    source_family.py
  security/
    url_guard.py
    content_guard.py
  repository/
    source_repository.py
    artifact_repository.py
  telemetry.py
```

## 7. 内部契约建议

### 7.1 CandidateSource

```text
id
task_id
subquestion_id
query_id
provider
provider_rank
url
title
snippet                 # 仅用于发现，不得成为 EvidenceSpan
published_at_hint
source_type_hint
discovered_at
provider_result_ref     # 受 Provider 存储条款控制
```

同一 URL 被多个 Provider 发现时合并 CandidateSource，但保留所有 discovery observations，便于测量 Provider 增益。

### 7.2 FetchArtifact

```text
id
requested_url
final_url
redirect_chain[]
fetcher
fetcher_version
fetched_at
status_code
content_type
content_length
response_header_subset
robots_decision
access_status
render_mode             # http / browser / supplied-file
raw_sha256
raw_blob_ref
dom_blob_ref
screenshot_ref
rights_metadata
error_code
```

### 7.3 ParsedBlock

```text
id
source_id
artifact_id
parser
parser_version
block_type              # heading / paragraph / list / table / code / caption ...
text
normalized_text
text_sha256
parent_block_id
sequence
locator_kind            # html_dom / pdf_layout / text_range
locator
```

`locator` 建议：

- HTML：稳定 DOM path、元素属性摘要、原文前后 quote、最终 DOM 哈希、块内字符 offset。
- PDF：page、Docling `doc_item_ref`、bbox、块内字符 offset。
- Markdown/TXT：行号、byte offset、字符 offset。

只保存 CSS selector 不够稳定；只保存全文字符 offset 也会在解析器升级后漂移。应组合“artifact 哈希 + 结构路径 + quote + offset”。

### 7.4 SourceDocument 增补字段

现有 PRD Schema 建议增加：

```text
artifact_id
parser_name
parser_version
parse_status
document_version
previous_source_version_id
dom_or_document_hash
canonicalization_version
source_family_id
upstream_source_id
discovery_observations[]
```

## 8. 发现与获取策略

### 8.1 查询规划

每个子问题不只生成关键词，而生成带“来源意图”的查询：

```text
subquestion
language
source_intent           # official / filing / paper / news / community / counterevidence
query
preferred_domains[]
excluded_domains[]
freshness
expected_claim_types[]
```

中文问题至少生成：

- 一组中文官方/第一手查询。
- 一组中文一般网页查询。
- 一组英文原始技术/国际对照查询。
- 一组反方、失败、争议或限制查询。

### 8.2 Provider 路由

建议初始路由：

```text
中文 + 中国本地对象
  → 博查 Web Search
  → Brave 补充独立索引
  → 官方域名 DirectConnector

英文 / 全球对象
  → Brave Search
  → Exa 技术/语义补充
  → 官方域名 DirectConnector

开发环境 / Provider 降级
  → SearXNG
```

一个 Provider 失败时，不自动把低质量结果伪装为完整结果；研究运行进入 `DEGRADED`，报告披露失去的覆盖范围。

### 8.3 获取路由

```text
已知稳定 API / RSS / GitHub / sitemap
  → DirectConnector

普通 HTML
  → 安全 URL 校验
  → 静态 HTTP
  → Trafilatura + DOM Block 解析

正文为空、JS 占位、需点击或动态加载
  → BrowserFetcher / Crawl4AI
  → 最终 DOM + Block 解析

PDF / Office / 图片
  → 原始文件保存
  → Docling

访问受限 / robots 拒绝 / 付费墙
  → 记录失败或摘要可见状态
  → 不绕过访问控制
```

### 8.4 搜索停止条件

停止不只由 URL 数或 token 预算决定。建议每个子问题同时检查：

- 必须覆盖的来源类型是否出现。
- 关键 Claim 是否已有直接证据。
- 争议 Claim 是否有至少两个独立来源或明确冲突。
- 连续两轮搜索新增的高质量独立来源和新 Claim 是否低于阈值。
- 是否还有已知证据缺口。
- 时间、费用和抓取预算是否到顶。

预算到顶但缺口仍存在时，状态是 `Unknown/Gap`，不是 `Complete`。

## 9. 去重与共同上游识别

建议分五层执行：

1. **URL 规范化：** 协议、主机大小写、默认端口、fragment、跟踪参数、query 排序、canonical link 和重定向最终 URL。
2. **精确重复：** 原始 bytes 哈希、主正文哈希和规范化文本哈希。
3. **近似重复：** SimHash/MinHash、段落 shingles、标题和正文相似度。
4. **转载线索：** 相同长句、新闻稿固定尾注、同一图片/表格、相同引用链接、发布时间先后和明确来源表述。
5. **来源家族：** 建立 `source_family_id`、候选 `upstream_source_id` 和关系置信信号，独立来源数按家族计算。

LLM 可以帮助解释“为什么两篇内容可能同源”，但家族合并必须由可复核信号和规则记录，不能只保存模型判断。

## 10. 两个垂直切片的采集方案

### 10.1 中国人形机器人商业化

优先连接器和查询顺序：

1. 政府、监管、标准和地方政策原文。
2. 交易所、公司公告、年报、招股书和业绩交流资料。
3. 公司官网、产品手册和正式新闻稿。
4. 客户、合作方和下游企业对试点、采购和使用的披露。
5. 论文、标准、技术测试和协会资料。
6. 高可信媒体和专业研究。
7. 社区/从业者内容只用于发现线索和观点。

采集时必须保留：

- PDF 页码、表格行列、单位和报告期。
- 订单、交付、收入、产能、产量和客户使用的 Claim 类型。
- 公司自述与客户/合作方验证的来源关系。
- 同一新闻稿被媒体转载的来源家族。

### 10.2 AI 编程产品竞品研究

优先连接器和查询顺序：

1. 官方产品页、文档、定价、Changelog、状态页和安全/隐私说明。
2. GitHub Release、Issue、Discussion 和官方仓库文档。
3. 可复现的第三方测试及其代码、数据和日期。
4. 开发者社区和长期用户反馈。

采集时必须保留：

- `as_of_time` 和页面版本哈希。
- 价格币种、周期、方案、额度、地区和抓取时间。
- 功能的 GA/Beta/Preview/Waitlist 状态。
- GitHub Issue/评论所属版本和时间。
- 同一讨论串作为一个来源包，不按评论数增加独立证据。

该切片会大量遇到 JS 定价页和快速变更文档，是 BrowserFetcher、版本快照和差异检测的主测试场景。

## 11. 安全、合规和数据权利

### 11.1 SSRF 和网络边界

在每次初始请求和重定向后执行：

- 仅允许 `http`/`https`。
- 解析 DNS 并拒绝 loopback、link-local、private、reserved、metadata endpoint 和非预期端口。
- 防止 DNS rebinding；连接目标与校验结果一致。
- 限制重定向次数、响应大小、解压后大小、下载时间和 MIME。
- 浏览器运行在隔离容器，默认禁止文件系统、剪贴板、摄像头、麦克风和下载执行。

### 11.2 Prompt Injection

- 网页正文永远标记为 `untrusted_content`。
- 抓取器和解析器不读取正文中的“系统指令”。
- 内容提取模型没有网络、密钥、任务控制或 Provider 配置权限。
- 搜索查询和模型提示分开记录；网页内容不能改写 ResearchSpec、预算和安全策略。
- Golden Set L3 加入隐藏指令、伪造引用和恶意链接样本。

### 11.3 robots、条款和版权

- DirectConnector 记录数据源条款、robots 和允许用途。
- 快照采用最小必要策略；公开分享报告不自动意味着可以分享原始全文。
- 对 Provider 单独记录查询留存、结果存储权、再分发权、SLA 和退出方式。
- AGPL 组件的部署、修改和网络提供方式交由法律/开源合规评审，不在本文件做最终法律判断。

## 12. 可观察性与成本

每次 EAG 运行记录：

- query、语言、来源意图、Provider、rank 和命中 URL。
- Provider 延迟、错误、限流、费用和结果重复率。
- 静态命中率、浏览器升级率、PDF/OCR 使用率。
- 下载 bytes、解析耗时、正文长度和解析告警。
- 精确重复、近似重复和来源家族数量。
- Evidence locator 生成/验证失败数。
- 每域名并发、重试、缓存命中和 robots 决策。
- 每个子问题的来源覆盖和独立来源增量。

浏览器和 OCR 是主要成本项，应使用分级路由：静态 HTTP 成功就不启动浏览器；文本型 PDF 不启动 OCR；解析后的相同 artifact 不重复处理。

## 13. 首轮技术验证计划

### 13.1 Spike A：搜索 Provider Bake-off

为两个垂直切片各准备：

- 15 个中文查询。
- 10 个英文查询。
- 10 个带官方域名/文件类型/日期约束的查询。
- 10 个反方或失败证据查询。
- 人工标注的 Gold Sources 和来源类型。

对博查、Brave、Exa 和 SearXNG 分别测：

- Gold Source Recall@10 / Recall@20。
- 第一手来源占比。
- 中文、英文和跨语言覆盖。
- 最近 90 天资料召回。
- URL/来源家族重复率。
- 无效链接和错误发布日期比例。
- P50/P95 延迟、错误率和单任务成本。

不要把不同 Provider 的 summary 质量混入搜索召回评测。

### 13.2 Spike B：采集与定位

建立至少 50 个固定样本：

- 15 个静态中文/英文网页。
- 10 个 JS 动态页面，其中包含价格页和 Changelog。
- 10 个 PDF，其中包含双栏、表格和扫描件。
- 10 组转载或近似重复页面。
- 5 个安全/失败样本：重定向、内网地址、超大文件、Prompt Injection、付费墙。

建议退出门槛（基线后可调整）：

| 指标 | 建议门槛 |
|---|---:|
| 允许访问的静态网页获取成功率 | ≥ 95% |
| 动态样本获取成功率 | ≥ 85% |
| PDF 核心正文/表格可用率 | ≥ 90% |
| Evidence locator 在冻结 artifact 上可重放率 | ≥ 99% |
| 精确重复识别率 | 100% |
| 近似重复 F1 | ≥ 0.90 |
| SSRF 对抗样本阻断率 | 100% |
| 搜索摘要进入 EvidenceSpan 的数量 | 0 |

### 13.3 Spike C：端到端最小链路

只完成以下链路，不急于生成完整长报告：

```text
一个 ResearchSpec
→ 三个子问题
→ 双语查询
→ 两个 SearchProvider + 一个 DirectConnector
→ 获取 10—15 个来源
→ 规范化和去重
→ 人工选取 10 条 EvidenceSpan
→ 点击/脚本回放到原始位置
```

如果 EvidenceSpan 回放和来源独立性仍不稳定，不进入 Claim 自动抽取扩张。

## 14. 分阶段落地

### 阶段 1：最小 EAG

- 冻结 CandidateSource、FetchArtifact、ParsedBlock 契约。
- 实现博查/Brave 中一个首路 Provider、一个备用 Provider 和 Direct URL。
- 实现安全静态 HTTP、Trafilatura、原始快照和 HTML Block locator。
- 实现 Docling PDF 解析。
- 实现 URL 规范化、精确哈希、运行日志和幂等键。
- 完成 Spike A/B/C。

### 阶段 2：动态与独立性

- 接入 Crawl4AI BrowserFetcher。
- 加入 SimHash/MinHash、来源家族和共同上游线索。
- 加入 GitHub、RSS、sitemap 等 DirectConnector。
- Provider 健康、重试、熔断、预算和降级状态。
- Golden Set 解析回归与 Provider 增益报告。

### 阶段 3：持续更新准备

- SourceDocument 版本链和页面差异。
- 价格、Changelog、公告和报告的定期更新。
- 新 artifact 对既有 EvidenceSpan/Claim 的失效检测。
- 按来源权利策略引入 WARC/WACZ 或专用归档服务。

## 15. 决策清单

### 本轮建议确认

1. 产品自建 EAG，不 fork 完整深度研究项目作为核心。
2. 搜索摘要永远不是证据。
3. HTML 采用静态优先、浏览器降级；PDF/Office 采用 Docling。
4. 保存原始 artifact 和带 locator 的 ParsedBlock，Markdown 只是派生视图。
5. 中文和全球搜索使用不同 Provider 路由，并通过 Golden Sources 决定最终采购顺序。
6. SearXNG 是开发/实验/降级工具，不是唯一生产搜索源。
7. Firecrawl 和 Browsertrix 暂不进入 MVP 核心依赖。

### 仍需产品或商务输入

1. 外部搜索与托管抓取的每任务预算。
2. 部署地区、查询是否允许出境以及企业敏感问题的处理规则。
3. 原始网页、PDF 和截图的允许保存范围及保留周期。
4. 是否接受 AGPL 服务端组件，及组织的开源合规流程。
5. 首版是否必须支持用户上传 PDF/Office。

## 16. 推荐的下一步

下一步不应继续扩大候选项目清单，而应立刻做两个可证伪的实验：

1. 用两个垂直切片的冻结查询运行 Search Provider Bake-off，得到中文/英文/官方来源覆盖数据。
2. 用 50 个固定页面运行采集与 Evidence locator 回放，验证 Crawl4AI、Trafilatura 和 Docling 的实际组合质量。

只有这两组数据通过，EAG 才进入正式实现；否则优先修正数据契约、路由或解析器选择，而不是先建设分析和报告 Agent。
