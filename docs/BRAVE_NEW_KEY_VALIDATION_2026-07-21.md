# Brave 新 Key 验证与重新校准

日期：2026-07-21

## 结论

新 Key 已替换本地 `.env` 中的 `BRAVE_SEARCH_API_KEY`。真实 Brave Web Search API 调用成功，旧 Key 的 HTTP 402 / `USAGE_LIMIT_EXCEEDED` 状态不再适用于当前配置。

## 发现并修复的问题

第一次冻结集运行中，英文查询成功，但三个中文查询返回 HTTP 422。API 的安全诊断显示 `search_lang=zh` 不在 Web Search API 的枚举中；简体中文需要 `zh-hans`，繁体中文需要 `zh-hant`。

适配器现按 Brave 枚举映射常用 BCP-47 语言：

- `zh-CN`、`zh-SG` → `zh-hans`
- `zh-TW`、`zh-HK`、`zh-MO` → `zh-hant`
- `ja`、`ja-JP` → `jp`
- `en-GB` → `en-gb`
- 未知语言不发送无效 `search_lang` 参数

## 冻结集结果

输入：`provider_bakeoff_g01_recovery_v0.2.json`

结果：`brave-new-key-g01-recovery-v0.2.json`

- 健康状态：`available`
- 查询：6
- 成功：6
- 错误：0
- Recall@10：0.6667
- MRR：0.5833
- 平均延迟：约 941 ms

尚未召回的两个目标属于检索排序/索引覆盖问题，不是 Key、额度、VPN 或请求参数错误。

## 任务级审计

- 任务：`8dc5c694-e9f2-486c-b0cd-abfaeb153a1c`
- 结果工件：`9d1f6e83-c2e2-4bf7-be67-df64be1866e6`
- Key 原文未写入任务工件或事件。
