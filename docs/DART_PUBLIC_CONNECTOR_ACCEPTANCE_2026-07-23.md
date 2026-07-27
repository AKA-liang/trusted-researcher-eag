# DART 公开披露连接器验收（2026-07-23）

> 阶段说明：本文记录无 key 公开链的先行验收。其后 OpenDART 结构化客户端已接入并
> 完成真实调用；最新能力与凭据边界见
> [`OPENDART_AND_AUTHORIZED_SESSIONS_2026-07-23.md`](OPENDART_AND_AUTHORIZED_SESSIONS_2026-07-23.md)。

## 结论

DART 并非“没有 OpenDART API key 就只能停在入口页”。项目现在可以在不使用
API key、不中断 SSRF/robots 安全门禁的条件下完成：

1. 公司名称查询；
2. 公告列表和分页；
3. 从公告接收号进入 FSS 官方英文 viewer；
4. 将 JavaScript 目录转换为可回放的正文分段 GET；
5. 枚举附件并进入附件 viewer；
6. 将附件目录继续转换为可回放的正文分段 GET。

韩文 DART 的 `/dsaf001/main.do`、`/report/viewer.do`、
`/pdf/download/` 和公司详情弹窗被其 `robots.txt` 明确禁止。因此项目不会绕过
该门禁。正文和附件改走同属韩国金融监督院的
`englishdart.fss.or.kr` 官方 viewer；PDF 下载仍保持为“已发现但 robots
阻塞”，不能宣称无 key 端到端成功。

## 无 key 的自动链

| 阶段 | 可回放 URL 形态 | 状态 |
|---|---|---|
| 公司公告查询 | `dart.fss.or.kr/dsab007/detailSearch.ax?...` | 已通过 GET 验证 |
| 分页 | 保留全部查询参数，仅替换 `currentPage` | 已实现 |
| 公司识别 | 搜索结果行中的公司名、8 位 DART 公司代码、提交人和日期 | 已解析 |
| 公告 viewer | `englishdart.fss.or.kr/dsbh001/main.do?rcpNo=...` | 已通过安全抓取器验证 |
| 正文分段 | `englishdart.fss.or.kr/report/eng/viewer.do?...` | 已通过安全抓取器验证 |
| 附件 viewer | `englishdart.fss.or.kr/dsbh001/main.do?rcpNo=...&dcmNo=...` | 已通过安全抓取器验证 |
| 附件正文 | 英文 viewer 暴露的分段 URL | 已通过安全抓取器验证 |
| PDF 下载 | 韩文站 `/pdf/download/` | robots 明确阻塞 |

搜索页使用网站自身 XHR 接口的 GET 形式，不依赖 POST、浏览器执行或登录态。
调用方可以传明确的 `YYYYMMDD` 起止日期以固定历史回放；日期留空时使用 DART
当前公开搜索默认值。

## 真实验收样本

样本为 SK hynix 2025-03-19 的 2024 年度事业报告，
接收号 `20250319000665`：

- 搜索响应：HTTP 200，82,529 bytes，命中 74 条公告；
- 英文官方 viewer：HTTP 200，107,830 bytes；
- 正文目录：127 个可回放分段；
- 附件：7 个可回放 viewer；
- 抽样正文分段：HTTP 200，5,151 bytes；
- 抽样附件 viewer：HTTP 200，39,992 bytes；
- 抽样附件正文：HTTP 200，2,533 bytes；
- 韩文 PDF 下载：项目安全抓取器返回 `robots_denied`，符合站点声明。

项目的 `ResilientHostResolver` 在本机 VPN/TUN 合成 DNS 环境中通过 DoH 得到并
验证公网地址，SSRF 规则没有放宽。DART 偶尔会提前关闭 chunked 响应；现有受限
重试可以恢复大部分请求，但这是仍需观察的站点级稳定性指标。

## 需要 OpenDART key 的边界

以下官方结构化接口仍需要 `crtfc_key`：

- 全量公司代码文件；
- `list.json/list.xml` 公告检索；
- `company.json/company.xml` 公司概况；
- 原始文档 ZIP/XML 下载；
- 结构化财务、股权和重大事项 API。

后续实现已补齐 OpenDART 结构化 API 客户端：配置有效 key 时以结构化 API 取得公司
目录、披露列表、原始文档和财务数据，再把官方 viewer 用于正文回放与人工核对；未配置
或 key 不可用时，仍诚实降级到本文验收的公开网页链。客户端不会绕过 robots 门禁，也
不会把认证参数写入研究轨迹。

## 实现与测试

- `src/trusted_researcher/acquisition/dart.py`
- `src/trusted_researcher/acquisition/opendart.py`
- `src/trusted_researcher/acquisition/document_links.py`
- `tests/acquisition/test_dart.py`
- `tests/acquisition/test_opendart.py`
- `tests/acquisition/test_document_links.py`

本轮全部 acquisition 测试通过：197 项。DART/文档链接定向测试通过：18 项。
定向 Ruff 检查通过。全 acquisition Ruff 的三个告警来自并行开发中的其他模块，
不属于 DART 改动。
