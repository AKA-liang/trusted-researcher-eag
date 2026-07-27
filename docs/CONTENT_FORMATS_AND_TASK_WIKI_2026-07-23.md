# 全球内容格式与任务知识 Wiki 实施说明

日期：2026-07-23

## 结论

项目已从“识别格式并建议路由”推进为“在研究主流程中实际执行、保存派生物并记录失败原因”。默认知识检索没有采用混合向量索引，而是采用任务级、证据链接的编译式 Wiki：

`不可变原始资料 → 可回放证据块 → 通过门禁的 Claim → 单一主归属知识页 → Unicode 词项索引 → 搜索/阅读/跟链/充分性判断 → 必要时回到原文定位器`

这套设计吸收了：

- GBrain 的 MECE 目录、一个知识点只有一个主归属、目录索引承担导航职责；
- LLM Wiki 的 immutable raw、derived wiki、可重建索引、显式 Wikilink、多跳读取、Error Book 和原文回退；
- 本项目已有的 Claim—Evidence、反证审阅、引用回放和任务级审计要求。

参考：

- https://github.com/garrytan/gbrain
- https://github.com/garrytan/gbrain/blob/master/docs/GBRAIN_RECOMMENDED_SCHEMA.md
- https://github.com/garrytan/gbrain/blob/master/docs/guides/brain-vs-memory.md
- https://github.com/nashsu/llm_wiki
- https://github.com/nvk/llm-wiki
- https://arxiv.org/abs/2605.25480

## 1. 压缩包

实际支持：

- ZIP、TAR、TAR.GZ、TGZ、TAR.BZ2、TAR.XZ、GZIP、BZIP2、XZ；
- 7z：`py7zr` 内存展开；
- RAR/RAR5：`libarchive` 内存读取。

统一安全边界：

- 最大嵌套深度、成员数、单文件大小、总展开字节数和压缩比；
- 路径穿越、盘符路径、符号链接和非普通文件不落盘；
- 加密、损坏、超限、依赖缺失均产生明确错误码；
- 嵌套容器链写入成员 provenance。

2026-07-23 实测：

- 构造 7z 样本真实展开成功；
- libarchive 官方 RAR 测试档案真实展开出两个文本成员；
- RAR 内的符号链接被记录为 `rejected`，其余普通文件继续处理。

## 2. 多语言与 OCR

策略不是把所有 OCR 模型同时跑一遍，而是根据“发现该来源的查询语言”动态选择至多三个已安装模型，并以英语作为有界回退。

容器当前安装并发现 22 个模型：

`ara, chi_sim, chi_tra, deu, eng, fra, heb, hin, ind, ita, jpn, kor, nld, osd, pol, por, rus, spa, tha, tur, ukr, vie`

原文始终保存。选择性翻译、跨语言 Claim 审阅与跨语言去重都不得替换原始证据。

## 3. 跨语言译文级语义去重

没有使用重型向量库。流程为：

1. 仅在不同语言来源之间，用日期、数字、百分比、实体名等硬锚点生成少量候选；
2. 模型必须分别判断事实、数字、时间范围、否定、限定词是否一致；
3. 只有 `translation_duplicate`、置信度不低于 0.90、五项全部一致时，才合并独立来源簇；
4. 少一个限定词、只谈同一主题或只能确认部分重叠时，只保留待审关系，不改变独立来源数；
5. 输入、原始模型输出、结构化决定和图关系全部保存在任务下。

## 4. 旧 Office

DOC/XLS/PPT：

- 要求 OLE 文件签名和扩展名/MIME 一致；
- 使用无界面的 LibreOffice、隔离用户配置目录和超时限制；
- 转换为 DOCX/XLSX/PPTX；
- 保存原始文件、转换物、转换器版本和父子 artifact 关系；
- 随后复用现代 Office 的 XML 定位器与回放逻辑。

2026-07-23 容器实测：

- 真实 Word 97 `.doc` 转为 `.docx`，提取出 2 个文本块并找到目标文本；
- 真实 Excel 97 `.xls` 转为 `.xlsx`，提取出 6 个文本块并找到目标单元格；
- 1997 年公开 `.ppt` 转为 `.pptx`，读取 51 个 OOXML 部件、提取 242 个文本项。

## 5. 邮件

已实现：

- EML：正文、HTML 降噪、常用头、附件；
- MBOX：多消息迭代、消息与附件数量上限；
- MSG：`extract-msg` 本地解析、正文、头和附件；
- 所有附件以原邮件 artifact 为父节点独立保存；
- 压缩包中的邮件同样进入解析流程。

2026-07-23：EML/MBOX 构造样本通过；公开真实 MSG 样本在容器中解析成功，得到正文和 2 个附件。

## 6. 音视频

已实现：

- ffprobe 元数据、时长与流信息；
- ffmpeg 提取内嵌字幕；
- faster-whisper 本地语音识别；
- 每段保留起止时间，形成可引用 Markdown 转写稿；
- 模型缓存在 Docker 持久卷；
- 时长上限与依赖/下载/推理错误码。

2026-07-23：ffmpeg/ffprobe 7.1.5 和 faster-whisper 依赖已在容器中可用。首次 Whisper 模型下载曾发现命名卷权限问题；镜像修复模型目录所有权并重建后，`tiny` 模型已真实下载、加载并完成一次本地推理。

## 7. 任务知识 Wiki

每个研究任务生成三个派生 artifact：

- `task_knowledge_wiki`：完整页面、事实、链接、Error Book、证据定位器、编译日志；
- `task_knowledge_wiki_markdown`：人工可读版本；
- `task_knowledge_wiki_index`：可删除并从 Wiki 重建的 Unicode 词项索引。

规则：

- 只有最终报告中通过门禁的 Claim 能进入事实页；
- 每个 Claim 只能有一个 `primary_home`；
- Index 和 Error Book 不复制 Claim；
- 冲突、缺口和反证边界进入 Error Book，不能被静默编译为事实；
- 每条事实保留 block ID、完整引文、原始 artifact ID 和 locator；
- 原始资料不可变，Wiki 是可重建投影；
- 默认不启用向量索引。

API：

- `GET /api/v1/research/tasks/{task_id}/wiki`
- `GET /api/v1/research/tasks/{task_id}/wiki/search?q=...`
- `GET /api/v1/research/tasks/{task_id}/wiki/pages/{slug}`

搜索 API 会返回命中页、继续跟链的页面和充分性判断。充分性不足时，下一步是继续跟链或回到原始证据，不是直接凭 Wiki 补写答案。

## 8. 当前诚实边界

本轮尚不能宣称全部格式在所有真实文件上都已完全验收：

- RAR 和 DOC 已有真实容器样本；
- 7z、EML、MBOX 有构造样本；
- DOC、XLS、PPT、MSG 均已有真实容器样本；仍需持续补充不同生产软件、损坏文件、密码文件和复杂嵌入对象的回归语料；
- Whisper 代码、依赖、模型卷、首次模型下载与本地推理已接通；仍需用有清晰人声的多语种音视频样本验收转写质量；
- 跨语言候选与严格合并门已通过单测，但仍需用一次真实多语言研究报告观察模型判定质量；
- Wiki 编译、链接、搜索和充分性判断已通过单测，仍需随下一次真实完整研究任务做端到端 artifact 验收。
