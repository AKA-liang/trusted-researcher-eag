# Brave Search HTTP 402 诊断

诊断日期：2026-07-20

## 结论

旧 Brave Key 的 HTTP 402 已由 2026-07-22 提供的新 Key 消除。新 Key 已通过项目自己的 `BraveProvider` 完成真实 Web Search 请求，不需要 VPN。

新 Key 的首轮验证还暴露了另一个问题：中文查询最初混入大量站外噪声，而且 Brave 不保证严格执行 `site:` 操作符。项目现已在 provider 结果归一化阶段再次强制执行 `include_domains` / `exclude_domains`；同一条上交所约束查询只保留 `sse.com.cn` 及其子域结果。域名过滤是检索边界，不再只依赖搜索引擎理解查询语法。

## 验证结果

| 检查 | 结果 |
|---|---|
| 本地配置变量 | `BRAVE_SEARCH_API_KEY` 已加载；不记录 Key 原文 |
| API 地址 | `https://api.search.brave.com/res/v1/web/search` |
| 认证头 | `X-Subscription-Token` |
| 缺少 Token 对照 | HTTP 422，必填字段缺失 |
| 无效 Token 对照 | HTTP 422，`SUBSCRIPTION_TOKEN_INVALID` |
| 当前 Token | HTTP 402，`USAGE_LIMIT_EXCEEDED` |
| 套餐安全诊断 | plan=`Search`，current_spend=`5.0`，usage_limit=`5.0`，usage_limit_type=`monthly` |
| Docker 网络 | 已到达 Brave 并获得经过认证的业务错误响应 |
| Windows 宿主机 | 当前可到达 Brave；无 Token 请求获得预期 HTTP 422 |

## 是否需要 VPN

当前 Docker 与 Windows 宿主机都能到达 Brave，所以不需要为 Brave 配置 VPN。VPN 或代理只能解决 DNS、路由或 TLS 连接失败，不能消除账号侧的 402 使用上限。

若以后只在 Windows 宿主机出现连接超时，应单独诊断 DNS/代理；该问题与 `USAGE_LIMIT_EXCEEDED` 必须分开上报。

## 修复方式

1. 在 Brave API Dashboard 调高 spending limit，确认支付方式允许超出月度 credits 后继续计费；或等待月度额度重置。
2. 也可以改用同一订阅下仍有可用额度的有效 Key，但新建 Key 不会绕过同一订阅的总额度限制。
3. 修复后重新运行 provider bakeoff；只有真实查询返回结果，Brave 才能标记为 available。

## 已实施的代码改进

- `ProviderError` 增加稳定 `code` 和安全 `diagnostics`。
- Brave 402 现在上报 `usage_limit_exceeded`，并保留白名单中的 plan、current_spend、usage_limit 和周期。
- Brave 无效 Token 的 HTTP 422 上报 `invalid_token`。
- 任意响应正文、未知 metadata 和凭证不会写入诊断。
- bakeoff 会把不可恢复的认证/额度错误传播到后续查询的 skipped 状态，避免重复消耗和误判。
