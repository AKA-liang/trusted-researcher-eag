# 信息获取评测集 v0.1

本目录冻结两类评测输入，避免在看到供应商结果后移动目标：

- `provider_bakeoff_g01.json`：12 个 G01 金标来源查询，覆盖中文政府、标准、公司披露、论文和厂商页面。
- `provider_bakeoff_g06.json`：12 个 G06 查询，只以 GitHub、Cursor、OpenAI、Anthropic、Google 的官方页面作为金标。
- `provider_bakeoff_g06_v0.2.json`：保留同一组查询，补充 2026-07-17 验证到的官方 URL 迁移别名；v0.1 不覆盖，便于审计金标变化。
- `page_samples_v0.1.json`：50 个固定获取样本，包含 24 个 G01 页面、15 个 G06 页面、3 个本地定位器夹具和 8 个必须拒绝的 URL。

## 运行

先验证契约、适配器、URL 安全和定位器：

```powershell
python -m pytest
```

不发起供应商请求，只校验清单并显示已配置的供应商：

```powershell
$env:PYTHONPATH = "src"
python -m trusted_researcher.acquisition.bakeoff --manifest evals/acquisition/provider_bakeoff_g01.json --dry-run
python -m trusted_researcher.acquisition.bakeoff --list-providers
```

真实 bake-off 只需在进程环境中提供所选供应商的配置。支持：

- `BOCHA_API_KEY`
- `BRAVE_SEARCH_API_KEY`
- `EXA_API_KEY`
- `SEARXNG_BASE_URL`

示例：

```powershell
python -m trusted_researcher.acquisition.bakeoff `
  --manifest evals/acquisition/provider_bakeoff_g06.json `
  --providers bocha,brave,exa `
  --k 10 `
  --output evals/acquisition/results/g06.json
```

输出只保存归一化候选、时延和召回指标，不保存密钥，也不把搜索摘要标记为证据。搜索供应商排序应在 G01 与 G06 都运行后决定。

## 当前边界

`page_samples_v0.1.json` 是获取与定位回归集，不表示 50 个远程页面已经在 2026-07-17 全部成功抓取。当前自动化覆盖本地 DOM 精确回放、内容变化失配、提示注入文本隔离和 URL 拒绝；远程 HTTP、浏览器与 PDF 获取器接入后，应逐项记录 `fetched / blocked / paywalled / robots_denied / failed`，不能静默丢弃失败样本。
