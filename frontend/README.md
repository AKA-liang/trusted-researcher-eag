# Trusted Researcher Web

“信号棱镜”是 Trusted Researcher EAG 的研究过程界面，用于展示来源进入、证据折射、冲突提示、研究阶段和实时活动。它与 Python 研究控制器保持契约优先的边界，不直接依赖后端内部领域模型。

## 运行模式

- **演示模式（默认）**：不配置环境变量时使用本地演示数据，不发出后端请求。
- **实时模式**：同时配置 `VITE_RESEARCH_API_BASE_URL` 和任务 ID 后，读取任务快照并订阅 Server-Sent Events。
- **运行时任务选择**：可通过 `?taskId=<uuid>` 覆盖构建时任务 ID。

完整接口见 [`API_CONTRACT.md`](API_CONTRACT.md)，视觉规范见 [`DESIGN_SPEC.md`](DESIGN_SPEC.md)，设计验收记录见 [`design-qa.md`](design-qa.md)。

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
| `VITE_RESEARCH_TASK_ID` | 默认任务 ID；也可由 URL 查询参数覆盖 |

只有两个值都存在时才启用实时请求。不要把凭据写入 Vite 环境变量，因为 `VITE_` 变量会进入浏览器构建产物。

## 技术栈

- React 19
- Vite 6
- GSAP 3
- Phosphor Icons

## 项目状态

当前随 EAG `0.2.0` 版本候选维护。快照读取和 SSE 投影已接入；暂停、恢复和范围修改仍以服务端实际能力为准，界面不会在请求失败时伪造状态变化。
