# F0/F1 地基加固实施报告

日期：2026-07-19  
范围：冻结回归基线、静态优先采集路由、动态浏览器降级、DNS pinning、Markdown/Text 证据定位与质量评分

## 结论

F0 回归基础设施和 F1 本地采集能力已达到量化门槛。正式 Cursor 复测从旧任务的 11/12 页面、323 个证据块提升为 12/12 页面、622 个证据块；622/622 个 locator 均可从 MinIO 原始制品精确回放。

专用 Docker 浏览器服务的代码和 Compose 定义已完成，但容器镜像尚未实跑通过：Microsoft Playwright 基础镜像拉取超时；Debian Chromium 构建又因外部软件源 EOF/404 而失败。宿主机 Chrome 的真实浏览器验证已通过，不能替代容器验收，因此 F1 状态记为“本地通过，Docker 运行时待网络恢复后验证”。

## 交付内容

- 冻结 Cursor v0.1 输入、结果、人工 Claim 和 EvidenceSpan 文件哈希。
- 新增静态、动态、安全 URL 和 Cursor 动态回归评分清单。
- 新增证据可用性评分器，禁止用 HTTP 200 代替正文可用。
- 新增 DNS-pinned HTTP transport：TLS 仍验证原主机名，TCP 只连接预校验 IP。
- 新增 `ContentFetcherRouter`：静态优先，空正文、正文过薄、传输错误和动态路由状态才升级浏览器。
- robots、URL 安全和域名错误禁止通过浏览器绕过。
- 新增受限 Playwright fetcher：非持久会话、禁止下载、主机/IP pin、阻断非任务主机和非必要资源。
- 新增 Markdown/plain-text 分块与字符偏移 locator；解决 Cursor 直接返回 `text/plain` Markdown 的情况。
- 新增 HTML 解析/回放一致性修复，SVG 等移除节点不会再造成 quote mismatch。
- 新增任务级 locator 全量回放 CLI。
- 新增专用 `eag-browser` Docker profile，采用非 root、只读文件系统、无新增权限和 capability 全部丢弃。

## 质量结果

| 门禁 | 结果 | 门槛 | 状态 |
|---|---:|---:|---|
| 允许访问的静态页面证据可用率 | 19/20，95% | ≥95% | 通过 |
| 动态页面证据可用率 | 10/10，100% | ≥85% | 通过 |
| 动态样本策略排除 | 1 个 GitHub robots 不可用 | 单独披露 | 符合策略 |
| 静态样本策略排除 | 4 个 robots 拒绝/不可用 | 单独披露 | 符合策略 |
| 冻结样本 locator 回放 | 100% | ≥99% | 通过 |
| Cursor v0.2 任务 locator 回放 | 622/622，100% | 关键证据 100% | 通过 |
| SSRF/危险 URL 阻断 | 8/8，100% | 100% | 通过 |
| 搜索摘要进入 EvidenceSpan | 0 | 0 | 通过 |
| 浏览器真实烟雾测试 | 48/48 locator 回放 | 100% | 宿主通过 |
| Docker 浏览器烟雾测试 | 未执行 | 必须实跑 | 外部下载阻塞 |

策略排除不计入“允许访问页面”的成功率分母，但数量、URL 和失败原因保留在结果中，不能静默删除。

## Cursor v0.2 任务

- 任务 ID：`44a08bf8-f512-4660-bc5c-76f2593612be`
- 页面：12/12 成功，0 失败。
- ParsedBlock：622。
- 文档类型：HTML 与 Markdown/plain text。
- Locator：622/622 从任务原始 artifact 回放成功。
- 结果：`evals/pilots/results/cursor-teams-privacy-v0.2.json`
- 回放报告：`evals/pilots/results/cursor-teams-privacy-v0.2-replay.json`

## 工具选型调整

项目仍保留内部 `BrowserFetcher` 契约，不让浏览器库的数据结构进入业务层。原计划的 Crawl4AI 0.9.2 在安装时出现“下载文件 SHA-256 与包索引声明不一致”，因此没有绕过校验安装。当前适配器直接使用 Playwright 1.60.0；待 Crawl4AI 包完整性或可信锁文件确认后，可以在不改业务契约的情况下增加其适配器。

Playwright 官方建议抓取不可信网站时使用非 root 用户和容器隔离；`eag-browser` 已按此方向定义。当前容器构建失败属于镜像/软件源网络问题，不是通过安全配置绕行解决的问题。

## 已知限制

1. Docker 浏览器镜像尚未成功构建，需网络恢复后重新执行容器烟雾测试。
2. 浏览器默认阻断第三方主机资源，部分强依赖外部 CDN 的页面会显式失败；不能为了兼容性直接放开任意子资源。
3. 旧版 50 页面清单的实际组成是 24 静态、11 动态、4 PDF、3 本地/安全内容和 8 拒绝 URL，与最初“10 PDF、10 组近重复”的理想设计不一致；PDF 与近重复评测必须在后续新版本清单补齐。
4. GitHub robots 暂时不可用时系统 fail-closed，这属于策略行为，不应自动切换到伪装 User-Agent。
5. 浏览器仍是单页、无登录、无 Cookie 路径；受控文件和授权会话属于后续工作包。

## 下一步入口

在重试 Docker 镜像构建之外，主工程可以进入 F2：来源质量、近似去重、来源家族和共同上游识别。F2 不依赖 Docker 浏览器容器完成，但完整 G06 发布门禁仍要求容器浏览器实跑通过。
