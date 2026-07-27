# Trusted Researcher Web

“信号棱镜”是 Trusted Researcher EAG 的任务指挥中心。它覆盖研究任务创建与切换、
范围确认、实时阶段、报告、证据、更新、任务数据和分析记录，并与 Python 研究控制器
保持契约优先的边界，不直接依赖后端内部领域模型。

## 运行模式

- **演示模式（默认）**：不配置环境变量时使用本地演示数据，不发出后端请求。
- **实时模式**：配置 `VITE_RESEARCH_API_BASE_URL` 后读取任务列表，并可创建或切换任务。
- **任务连接**：选定任务后读取快照并订阅 Server-Sent Events；也可通过
  `?taskId=<uuid>` 或 `VITE_RESEARCH_TASK_ID` 直接进入任务。
- **诚实降级**：请求失败、资源尚未生成或命令未被后端实现时展示明确状态，不伪造完成、
  暂停或恢复。

完整接口见 [`API_CONTRACT.md`](API_CONTRACT.md)，视觉规范见 [`DESIGN_SPEC.md`](DESIGN_SPEC.md)，设计验收记录见 [`design-qa.md`](design-qa.md)。

## 产品视图

- 任务中心：创建、切换和查看最近任务与运行状态
- 范围卡：确认研究维度、关键假设和阻断歧义
- 报告：先回答后展开方法、Claim–Evidence 路径、冲突与缺口
- 证据库：查看来源质量、精确引文、关联 Claim 和回放定位
- 更新：读取经过脱敏的追加式任务审计时间线
- 数据工作区：查看逻辑数据集、不可变版本、模式、质量和分页记录
- 分析：查看自适应分析计划、方法选择、降级、跳过、错误和输出工件

设计概念与真实页面验收图位于
[`design/concepts/`](design/concepts/) 和 [`design/qa/`](design/qa/)。

## 本地开发

需要 Node.js 20+ 和 pnpm 11.9.x。

```powershell
pnpm install --frozen-lockfile
Copy-Item .env.example .env.local
pnpm dev
```

生产构建：

```powershell
pnpm build
```

## 环境变量

| 变量 | 用途 |
|---|---|
| `VITE_RESEARCH_API_BASE_URL` | 研究 API 根地址；留空时保持演示模式 |
| `VITE_RESEARCH_TASK_ID` | 可选默认任务 ID；也可由 URL 查询参数或任务中心选择 |

只配置 API 根地址时即可加载任务列表；选定任务后才请求任务资源和 SSE。不要把凭据写入
Vite 环境变量，因为 `VITE_` 变量会进入浏览器构建产物。授权浏览器会话只在服务端通过
受限的 storage-state 文件名声明，前端不会接收或上传 Cookie 值。

## 技术栈

- React 19
- Vite 6
- GSAP 3
- Phosphor Icons

## 项目状态

当前随 EAG `0.2.0` 版本候选维护。任务创建/切换、快照、SSE、范围修改及各产品资源
视图已接入；暂停和恢复仍以服务端实际能力为准，界面不会在请求失败时伪造状态变化。
