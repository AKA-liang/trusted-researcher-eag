# 本地部署与任务级数据治理 v0.1

日期：2026-07-17

## 已确认的产品选择

- 首个产品切片：G06，AI 编程工具横向比较。
- 优先效果：先测质量，再根据真实召回、时延和调用量确定预算。
- 部署：Docker 本地版。
- 留存：按研究任务隔离并保存完整运行材料，使结果可以回溯和查验。
- 展示：根据用户权限生成脱敏投影，原始材料不得直接出现在无权查看的界面、导出和日志中。

## 任务存储边界

每次研究生成独立 `task_id`。对象存储键必须采用：

```text
tasks/{task_id}/artifacts/{artifact_id}/{filename}
```

一个任务至少保留：

1. 研究规格、查询计划和供应商参数，但不包含密钥。
2. 搜索候选及排名；搜索摘要只能用于发现。
3. 原始 HTTP 响应、PDF、浏览器 DOM、必要截图和内容哈希。
4. 解析块、定位器、EvidenceSpan、Claim、Conflict 和引用关系。
5. 模型名称、提示模板哈希、输入制品 ID、输出制品和策略决定。
6. 用户修改、人工确认、导出和失败事件。

MinIO 桶开启对象版本控制；PostgreSQL 的 `task_event` 只允许追加。修改后的材料应创建新制品并通过 `parent_artifact_id` 连接旧版本，不能覆盖旧证据。

## 敏感数据的正确边界

仅在用户界面脱敏并不足以保证隐私。系统划分为两条模型路径：

### 公共或可外发任务

可以调用经过批准的远程模型。调用前仍需删除密钥、Cookie、访问令牌和与分析无关的个人信息，并记录 `model_run`。

### 机密或受限任务

默认禁止向远程模型发送原文。可选方案：

- 使用本地模型；
- 使用经过组织批准、具有明确数据处理协议的私有推理端点；
- 先在本地完成实体替换和最小化，再将不可逆的分析副本交给远程模型；
- 由任务所有者对一次性外发给出明确授权，并保留审计事件。

DeepSeek API 当前只进入“公共或可外发”路径。展示端脱敏是第二道控制，不是远程传输授权。

## 本地服务

| 服务 | 用途 | 默认本地地址 |
|---|---|---|
| PostgreSQL | 任务、制品元数据、证据、模型调用与审计 | `127.0.0.1:55432` |
| MinIO | 原始页面、PDF、DOM、截图和派生制品 | `127.0.0.1:9000` |
| MinIO Console | 本地对象检查 | `127.0.0.1:9001` |
| Valkey | SearXNG 状态及后续任务队列 | 仅容器网络 |
| SearXNG | 自建元搜索和搜索失败降级 | `127.0.0.1:8080` |

所有宿主端口只绑定到 `127.0.0.1`。对局域网或公网开放前，必须更换默认密码、添加 TLS、身份认证和任务级授权。

## 启动

复制 `.env.example` 为 `.env`，写入重新生成的密钥和随机本地密码，然后运行：

```powershell
docker compose up -d postgres minio minio-init valkey searxng
docker compose ps
```

测试 SearXNG JSON API：

```powershell
Invoke-RestMethod "http://127.0.0.1:8080/search?q=GitHub+Copilot&format=json"
```

在容器中运行 G06 搜索评测：

```powershell
docker compose --profile tools run --rm eag `
  --manifest evals/acquisition/provider_bakeoff_g06.json `
  --providers bocha,brave,exa,searxng `
  --k 10 `
  --output evals/acquisition/results/g06.json
```
