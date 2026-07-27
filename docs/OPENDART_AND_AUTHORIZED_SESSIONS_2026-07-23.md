# OpenDART 与用户授权浏览器会话验收（2026-07-23）

## 结论

本轮没有用代理绕过远端规则，而是关闭了三个明确的产品缺口：

1. OpenDART 已从“只知道需要 key”升级为接入主研究控制器的正式连接器。
2. DART robots 禁止的韩文 PDF 不会被浏览器或代理偷偷绕过；控制器继续使用可访问的官方搜索、英文 viewer、正文分段和附件链。
3. 登录态平台现在可以通过任务级、域名级的用户授权 Playwright storage-state 会话访问；只加载会话、不额外点击的规则也受支持。

当前本机已经配置并完成 OpenDART 真实密钥调用。最终主控制器验收任务为
`6da9c294-84cf-411b-a6fc-1f1547f2bcb6`。未配置 key 的降级逻辑仍然保留：
任务不会死亡，也不会把能力假标为可用，而是保存
`official_connector_capability` 工件并发送
`research.official_connector.degraded` 事件，同时继续走 DART 官方公开正文链。

## OpenDART 能力

主控制器在问题或主体明确指向韩国 DART 时，会执行以下流程：

1. 从 `OPENDART_API_KEY` 读取并验证 40 字符认证 key。
2. 下载公司代码目录 `corpCode.xml` ZIP，安全解包并按韩文、英文名称或股票代码匹配公司。
3. 支持 `list.json/list.xml`，主控制器默认用 JSON 在研究截止日之前按页获取近三年披露。
4. 把每一条披露映射到可抓取的官方英文 viewer，进入现有导航、正文分段和证据链。
5. 对受限数量的最新披露下载 `document.xml` 原始文件 ZIP，保存原始 ZIP 和安全解包后的每个条目。
6. 对每家公司最新年度报告尝试下载 `fnlttXbrl.xml` XBRL ZIP；整套财务报表同时支持 `fnlttSinglAcntAll.json/.xml`，主控制器默认使用 JSON。

ZIP 解包门禁包括：

- 最大条目数、单条目大小和总解压大小；
- 路径穿越、绝对路径、Windows 盘符路径和加密条目拒绝；
- 异常压缩比拒绝；
- XML 外部实体和网络解析关闭；
- OpenDART XML 错误响应映射为确定性错误码。

支持的上游状态包括无数据、文件不存在、无效或停用 key、IP 未授权、限流、维护和参数错误。它们不会被笼统压成“网络失败”。

## 真实传输稳定性修复

首次在线验收发现 `corpCode.xml` 的 3.59 MB ZIP 会在同一 CDN 地址上随机于
16/32/49 KB 提前断流，而且服务端不支持 Range，无法正常断点续传。最终实现：

- ZIP 请求使用明确的 `application/zip` Accept；
- 每次 ZIP 尝试强制新建连接；
- OpenDART 使用最多 6 次有界完整重试；
- 每次截断的实际字节数写入内部传输 trace；
- 成功响应及解包结果只保存一次；
- 截断记录和重试 URL 同样执行 key 脱敏。

公司目录实测在第 5 次尝试完整返回 3,591,201 字节，解析 118,519 家实体。

## 凭据不会进入研究轨迹

OpenDART 要求把 `crtfc_key` 放在查询字符串中。安全抓取器现在支持敏感查询参数：

- 真实值只存在于内存中的上游请求；
- 进度心跳、请求 trace、`FetchedPage` URL、重定向链和任务工件统一写成 `<redacted>`；
- API key 不进入候选池、报告来源 URL 或异常文本；
- 自动测试确认上游收到真实值，而所有审计对象都不包含真实值。

这项能力是通用的，后续遇到其他“凭据只能放查询参数”的官方 API 也可以复用。

## robots 禁止路径的处理

DART 韩文 PDF 下载路径仍按站点 robots 返回 `robots_denied`。控制器不会：

- 用代理、浏览器或换 User-Agent 绕过；
- 把只发现但未读取的 PDF 标记为已取得证据；
- 因 PDF 被禁止而终止整个研究。

替代链为：

`DART 搜索结果 → englishdart 官方 filing viewer → 正文目录 → 正文分段 → 附件 viewer → 附件正文`

当 OpenDART key 可用时，原始公告 ZIP 和 XBRL ZIP 是另一条官方 API 链，不是对 robots 禁止路径的规避。

## 用户授权登录态会话

API 创建任务现在接受：

```json
{
  "question": "调查登录后可见的公开资料",
  "owner_authorized": true,
  "browser_session_grants": [
    {
      "domain": "example.com",
      "session_file": "example-session.json",
      "url_pattern": "^https://example\\.com/"
    }
  ]
}
```

约束如下：

- `owner_authorized=true` 是强制条件；
- 只允许 `TR_BROWSER_SESSION_DIR` 下的 JSON basename，拒绝目录穿越；
- 文件最大 10 MB，必须符合 Playwright storage-state 的对象、cookies 数组和 origins 数组结构；
- Docker 浏览器服务只读挂载 `./browser-sessions:/browser-sessions:ro`；
- 会话只对规则声明的域名和 URL 模式生效；
- 浏览器仍执行域名白名单、DNS/IP 公网校验、robots 和子资源拦截；
- cookie 值不会进入任务工件或网络 trace；
- 任意登录、OTP、验证码或表单自动发现仍不会被自动提交，除非任务另有显式授权步骤。

这解决的是“用户已经合法登录并授权项目复用会话”的路径，不等同于自动破解登录或验证码。

## 路由入口修复

验收时发现并修复了两个会让连接器永远不被调度的问题：

- 明确写了 `DART`、`KRX` 或其他交易所，但问题没有同时出现 `filing/上市` 关键词时，原逻辑会提前返回空路由；
- 交易所、年报、披露和“海力士”等中文正则包含历史乱码，真实中文问题可能漏判。

现在明确市场名本身可以触发对应官方路由，真实中文、英文和韩文海力士名称均可进入韩国官方连接器；历史乱码测试兼容性仍保留。

## 配置

本地 `.env`：

```dotenv
OPENDART_API_KEY=<OpenDART-issued-key>
TR_BROWSER_SESSION_DIR=browser-sessions
```

Docker 已把 `OPENDART_API_KEY` 传入工具和浏览器服务，并为浏览器服务只读挂载授权会话目录。

## 验证

- OpenDART 请求构造、状态码、公司目录、ZIP 门禁和匹配测试通过。
- 敏感查询参数“上游可见、审计不可见”测试通过。
- API 会话授权、缺少 owner 授权拒绝和 session-only 规则测试通过。
- DART 明确市场路由和真实中文/英文主体路由测试通过。
- 真实公司目录：SK hynix 匹配到公司代码 `00164779`、股票代码 `000660`。
- 真实披露列表：2024-01-01 至 2026-07-23 共 892 条、9 页；第一页 100 条。
- 2025 年年报接收号：`20260317000635`。
- 原始年报 ZIP：685,293 字节，3 个 XML 条目，解压后 9,868,569 字节。
- XBRL ZIP：982,619 字节，7 个 XBRL/XML/XSD 条目，解压后 24,350,177 字节。
- 合并财务报表：230 行，覆盖 BS、CF、CIS、SCE，币种 KRW。
- 最终任务保持 12 个候选上限，只匹配 `00164779`；年报按问题中的明确文档义务提升。
- 该问题只需最新年报和财务数据，因此主控制器抓取第一页 100 条后停止；
  结果摘要现会明确记录上游总数 892、总页数 9、抓取页数 1、
  `complete_result_set=false` 和 `candidate_injection_budget_satisfied`，不会把
  “已满足当前任务”表述成“已下载全部历史披露”。
- 最终任务保存 24 个工件：8 份官方响应、6 个原始公告 XML 条目、
  7 个 XBRL 条目、公司目录条目、robots 和结果摘要。
- 对最终任务逐一扫描 source URL、24 个工件内容和事件载荷，key 命中均为 0；
  8 个 OpenDART source URL 保存为 `<redacted>`。
- `docker compose config --quiet` 通过。
- `ruff` 定向检查通过。
- 全量测试：420 项通过。
- `git diff --check` 通过（仅有 Windows LF/CRLF 提示，无空白错误）。

## 当前边界

OpenDART 真实在线验收已经完成，不再缺少外部输入。远端公司目录偶发断流仍是
上游稳定性风险，但现在有有界恢复和明确 trace，不会再被误报成 key 错误。
DART robots 禁止的韩文 PDF 仍不会绕过；OpenDART 原始 ZIP、XBRL 和公开英文
viewer 共同构成合规替代链。
