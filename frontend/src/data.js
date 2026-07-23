export const demoResearchSnapshot = {
  taskId: "demo-ai-coding-products",
  question: "比较五款 AI 编程产品的核心能力、商业模式、用户口碑和竞争优势",
  runState: "running",
  statusLabel: "正在交叉验证",
  summary: {
    totalSources: 42,
    independentSources: 11,
    asOf: "2026-07-21",
  },
  sources: [
    { id: "docs", label: "官方文档", count: 8, icon: "docs" },
    { id: "pricing", label: "定价页", count: 7, icon: "pricing" },
    { id: "community", label: "用户社区", count: 18, icon: "community" },
    { id: "updates", label: "产品更新日志", count: 5, icon: "updates" },
    { id: "reviews", label: "媒体评测", count: 4, icon: "reviews" },
  ],
  outcomes: [
    {
      id: "facts",
      label: "事实",
      value: "27 条已验证",
      description: "来自 9 个独立来源的可验证事实",
      tone: "blue",
    },
    {
      id: "analysis",
      label: "分析",
      value: "16 条洞察",
      description: "基于证据的归纳与比较分析",
      tone: "violet",
    },
    {
      id: "unknown",
      label: "未知",
      value: "9 个待解问题",
      description: "证据不足或尚未覆盖的关键点",
      tone: "muted",
    },
    {
      id: "conflict",
      label: "反证 / 冲突",
      value: "2 条冲突发现",
      description: "来源间存在矛盾或相互冲突",
      tone: "amber",
    },
  ],
  activities: [
    {
      id: "verified",
      title: "已验证的事实",
      time: "10:42",
      body: "GitHub Copilot 支持 20+ 编程语言，基于 GPT-4o 模型。",
      source: "来源：官方文档（GitHub）",
      tone: "blue",
    },
    {
      id: "conflict",
      title: "发现来源冲突",
      time: "10:41",
      body: "Cursor 定价页显示 Pro 月费 $20，而用户社区有 $18 的年度折算说法。",
      source: "来源：定价页 vs 用户社区",
      tone: "amber",
    },
    {
      id: "unknown",
      title: "未解的关键问题",
      time: "10:40",
      body: "部分产品企业版定价与安全合规细节未在公开资料中找到。",
      source: "来源：企业定价页缺失",
      tone: "violet",
    },
  ],
  stages: [
    { id: "scope", label: "范围确认", state: "done" },
    { id: "discover", label: "资料发现", state: "done" },
    { id: "evidence", label: "证据构建", state: "active" },
    { id: "counter", label: "反证", state: "pending" },
    { id: "verify", label: "验证", state: "pending" },
    { id: "report", label: "报告", state: "pending" },
  ],
  scope: [
    { id: "capabilities", label: "核心能力与产品边界", selected: true },
    { id: "business-model", label: "商业模式与公开定价", selected: true },
    { id: "reputation", label: "用户口碑与样本偏差", selected: true },
    { id: "security", label: "企业安全与合规能力", selected: true },
    { id: "competition", label: "竞争优势与关键风险", selected: true },
  ],
};

export function createEmptyResearchSnapshot(taskId = "") {
  return {
    taskId,
    question: "正在加载研究任务",
    runState: "loading",
    statusLabel: "正在连接研究服务",
    summary: { totalSources: 0, independentSources: 0, asOf: "—" },
    sources: [],
    outcomes: [],
    activities: [],
    stages: demoResearchSnapshot.stages.map((stage, index) => ({
      ...stage,
      state: index === 0 ? "active" : "pending",
    })),
    scope: [],
  };
}
