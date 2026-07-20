# F2 Cursor 来源分类校准（可选人工复核）

状态：任务所有者已于 2026-07-20 委托 AI 完成全部 27 个候选的联网核验。本文件保留为可选的独立人工盲审材料，不再阻塞 F3；AI 结果没有被标记成人工结论。

这一步只校准“页面身份和利益关系”，不判断文章中的事实是否正确。所有 15 项目前都只是搜索线索，不能作为证据。

请为每项判断系统分类是否合理；如不合理，给出下列一种修正：

- `community`：社区或自发布平台线索
- `competitor_content`：竞争厂商内容
- `vendor_marketing`：商业供应商或服务商的营销/获客内容
- `seo_aggregator`：SEO、联盟营销、聚合或低原创度评测内容
- `independent_analysis`：个人或机构分析候选，但独立性仍需核查
- `independent_journalism`：有编辑责任和可核验记者身份的独立新闻材料
- `academic`：论文或学术材料
- `unknown`：仅凭当前信息不能分类

回复示例：`01 对；02 对；03 改为 vendor_marketing，因为作者销售相关课程；其余对。`

| 编号 | 系统分类 | 独立性 | 来源 |
|---|---|---|---|
| 01 | community | community | [Reddit：Anthropic privacy policy discussion](https://www.reddit.com/r/ClaudeAI/comments/1nd73si/anthropics_new_privacy_policy_is_systematically/) |
| 02 | competitor_content | interested_third_party | [Augment：Cursor vs Tabnine](https://www.augmentcode.com/tools/cursor-vs-tabnine) |
| 03 | independent_analysis | unknown | [Steve Kinney：Cursor Privacy Mode and Data Governance](https://stevekinney.com/courses/ai-development/cursor-ghost-mode) |
| 04 | seo_aggregator | unknown | [Safe Password Generator：Cursor security audit](https://safepasswordgenerator.net/blog/is-cursor-ai-safe/) |
| 05 | vendor_marketing | interested_third_party | [MintMCP：AI coding tools security comparison](https://www.mintmcp.com/blog/claude-code-cursor-vs-copilot) |
| 06 | community | community | [LinkedIn：Is your coding agent uploading code?](https://www.linkedin.com/pulse/your-coding-agent-uploading-all-code-laurie-voss-z2dgc) |
| 07 | independent_analysis | unknown | [Aivy：Cursor vs Windsurf](https://aivy.com.au/resources/cursor-vs-windsurf-devin-desktop/) |
| 08 | seo_aggregator | unknown | [Future Stack Reviews：Cursor Review 2026](https://future-stack-reviews.com/cursor-review/) |
| 09 | vendor_marketing | interested_third_party | [TechJack Solutions：Cursor vs GitHub Copilot](https://techjacksolutions.com/ai-tools/cursor/cursor-vs-github-copilot/) |
| 10 | independent_analysis | unknown | [alexi.sh：Is Cursor AI Safe?](https://alexi.sh/posts/is-cursor-ai-safe) |
| 11 | seo_aggregator | unknown | [CriticNest：Is Cursor Pro Worth It?](https://criticnest.com/cursor-ai-worth-paying-for/) |
| 12 | vendor_marketing | interested_third_party | [Decode Agency：Cursor vs Claude Code](https://decode.agency/article/cursor-vs-claude-code/) |
| 13 | independent_analysis | unknown | [systemprompt.io：Claude Code vs Cursor](https://systemprompt.io/guides/claude-code-vs-cursor) |
| 14 | seo_aggregator | unknown | [CheckThat.ai：Cursor Reviews 2026](https://checkthat.ai/brands/cursor/reviews) |
| 15 | vendor_marketing | interested_third_party | [Strac：Cursor Data Privacy](https://www.strac.io/blog/cursor-data-privacy) |

门禁要求：至少审阅 10 项；系统分类与人工分类一致率不低于 90%。人工意见会作为任务下的新校准制品保存，不覆盖原始系统结果。
