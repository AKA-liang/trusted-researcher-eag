# Changelog

本项目采用[语义化版本](https://semver.org/lang/zh-CN/)。在 `1.0.0` 之前，次版本号用于标记重要能力扩展或可能需要适配的接口演进。

## [0.2.0] - 2026-07-22

### Added

- 新增问题驱动的 Research Controller，支持研究规划、查询记忆、候选排序、覆盖审计和动态停止。
- 新增 PDF 原生文本、表格与 OCR 提取，以及 DOCX、XLSX、PPTX 的结构化解析和定位器回放。
- 新增图像 OCR、元数据提取、精确/感知去重及可选视觉理解路径。
- 新增 GitHub、Hacker News、社交平台以及财经、天气、体育、本地信息连接器。
- 新增交互式页面表单发现、风险分类和显式授权边界。
- 新增黄金集覆盖评估、文档评估和研究控制器报告关闭命令。
- 新增版本化研究规格、验证报告和采集恢复评估结果。

### Changed

- 扩展采集契约、路由、回放、安全校验和供应商错误分类。
- 将慢任务治理拆分为空闲超时、可续租工作上限和绝对任务预算。
- 加强 Docker 非 root、只读文件系统、临时目录和浏览器 seccomp 配置。
- 扩展第三方数据出站治理、模型审计、Claim 自动化门禁和成本记录。

### Fixed

- 修复 CDN/VPN fake-IP、robots 路径规则、地区路径规范化和浏览器回退问题。
- 修复 Brave 账户/额度错误分类、站点约束结果越界和搜索供应商重试行为。
- 修复长文档解析、部分下载保存、定位器回放和动态停止中的多项边界条件。

## [0.1.0] - 2026-07-20

### Added

- 建立证据采集、来源质量、反方证据、Claim 自动化、研究导航和工作流治理基础。
- 提供 PostgreSQL、MinIO、SearXNG 和 Docker Compose 本地运行环境。

[0.2.0]: https://github.com/AKA-liang/trusted-researcher-eag/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/AKA-liang/trusted-researcher-eag/releases/tag/v0.1.0
