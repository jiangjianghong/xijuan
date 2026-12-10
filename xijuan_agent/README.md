# 析卷智能体

`xijuan_agent` 是接入现有 FastAPI 服务的文档研究工作台。每条消息可以引用多个已处理完成的文件，Agent 会使用同一个 OpenAI 兼容模型流式回答、按需激活 Skill、调用检索工具，并可将原始 PDF 页图交给模型视觉分析。完整事件时间线、页图附件和服务端模型续聊状态保存在 `agent_conversation` 及关联表中；刷新后可以无损恢复并继续提问，对话自最后活动起保留 30 天。

## 配置

在系统设置的「智能体主模型」（`agent`）分组配置主模型地址、模型名称和 API Key，并可在「智能体辅助模型」（`agent_helper`）分组独立配置用于后台证据台账摘要、会话自动标题与推荐追问的轻量模型（各项留空自动继承主模型，完全回退主模型时自动关闭思考链）。主模型服务需兼容 `chat/completions` 流式输出、function calling，以及 OpenAI `image_url` data URL 图像输入，工具调用和 PDF 图片阅读共用该主模型。设置页同时提供「获取模型」下拉选模、「测试连接」探活及可开关的 `reasoning_effort`（`none`/`low`/`medium`/`high`）思考强度滑钮。

`agent.max_rounds` 默认为 25，可在设置页调整为 1 到 100。每次 `pdf_reader` 调用最多读取 8 页。原始 PDF 仍按现有 `vl_model.pdf_storage_dir` 配置存放，并受 PDF 保留策略管理。

上下文采用分级压缩滑动窗口：`agent.context_max_tokens` 默认 24000，最大可设为 1,000,000，是应用对模型请求的估算预算，包含消息、工具定义和最大输出预留；不会自动探测模型的真实容量，请按所用模型配置。文本使用设置页「Token 计算」选择的本地 tiktoken 编码估算，PDF 页图每页暂估 1536 tokens，并结合模型返回的真实 `prompt_tokens` 动态平滑校准估算系数。

压缩按「由轻到重、保 KV Cache、可回查」三级执行：（1）**视觉页图即焚**：已被视觉模型消费过的 `pdf_reader` 页图在下一轮前自动卸载为带 `file_id` 与页码的可回查文本占位，未消费的末尾页图严格保留；（2）**零成本观察遮蔽**：采用滞回分批机制（高水位触发一次压回低水位），将较早且已消费的大体积工具结果原地折叠为保留原生坐标（`file_id`、`section_index`/`table_index`/`page_range` 等）的精简 JSON 信封，豁免 `activate_skill`/`calculator`/报错与短结果，并保留原文供后续汇总；同时 `read_table` 对常规 HTML 表格自动转为紧凑 Markdown、复杂合并表剥离冗余属性；（3）**异步锚定增量证据台账**：前两级减负后预计请求仍达到 `context_compress_threshold`（默认 20000）且存在可整理旧证据时，由同一 Agent 模型（自动关闭思考链）在后台将新增滑出片段增量合并进 4 分区结构化证据台账，仅在越过上限时等待摘要并批量计算最小切分组数一次腾出目标余量。稳定前缀（主系统提示与已归位 Skill）固定在记忆台账之前，运行中激活的 Skill 正文以 tool 返回尾部追加，避免改写前缀打穿缓存与竞态失效。回答结束时合并已完成摘要并归位内联 Skill，尚未完成的任务取消；中止、断连和异常同样清理后台任务。

`agent.tool_result_max_chars` 默认 20000 字符，`agent.tool_result_max_tokens` 默认 10000 Token；两者共同限制每次工具调用的最终文本（JSON 结果包含转义及元数据），并保留截断标记及可用来源。章节、表格和页文本使用该限制，页文本也可显式请求更小窗口。PDF 图片不按文本 Token 截断，其输入消耗仍计入上下文估算；尚未被模型读取的页图不会被替换成文字占位摘要，页图本身超出预算时明确报错。`search_context` 的邻近窗口、`search_rule` 的扩展长度和搜索返回条数仍是各工具独立的检索参数。

## 工作台与 API

- `GET /agent`：独立工作台页面，复用现有管理员会话、API Key 或 IP 白名单鉴权。
- `GET /agent/files?q=...`：只返回 `complete` 文件，供工作台搜索、多选并生成引用标签。
- `GET /agent/conversations?page=1&page_size=30`：按最近更新时间倒序分页返回会话 ID、标题和时间。
- `GET /agent/conversations/{conversation_id}`：读取标题状态、引用文件及按 `event_id` 排序的完整事件时间线；其中 `model_state` 供服务端续聊，工作台不展示或作为请求 history 回传。
- `PATCH /agent/conversations/{conversation_id}`：仅更新标题；提交 `title` 会将标题标记为用户手动编辑。
- `POST /agent/conversations/{conversation_id}/suggestions`：基于指定 `turn_id`（默认最新已完成的 `done` 轮次）的问答上下文生成至多 3 条推荐追问，并作为 `suggested_questions` 事件持久化到该轮历史；同一轮次重复请求直接返回缓存，不再调用模型。
- `GET /agent/skills`：动态返回可用 Skill 的名称和描述，不返回正文。
- `GET /agent/conversations/{conversation_id}/attachments/{attachment_id}`：读取仅属于该会话的 PDF 页图附件。
- `POST /agent/stream`：SSE 智能体运行接口，请求体为 `{ "file_ids": ["..."], "question": "...", "conversation_id": "...", "reasoning_effort": "none|low|medium|high" }`；首次请求可省略 `conversation_id`，`reasoning_effort` 可选（不传则跟随系统设置，传入仅覆盖主模型、不影响辅助模型）。服务端恢复模型状态并在 SSE 发送前持久化事件；文件尚未处理完成或同一会话已有运行轮次时返回 HTTP 409。
- 自动标题使用首个问题的前缀作为初始标题，在第 1、3、5 个用户问题后异步总结；总结输入只包含用户问题。用户手动编辑标题后，后续自动生成会停止。
- SSE 事件包含 `conversation`、`conversation_title`、`status`、`context_ready`、`context_window`、`context_compact`、`token`、`thinking`、`tool_call_delta`、`tool_call`、`skill_activated`、`tool_result`、`done`、`error` 和 `persistence_error`。客户端中止连接时，服务端将安全续聊快照和 `cancelled` 终态保存到事件历史；重新打开对话会显示为已停止。服务端内部的 `history_state` 用于保存模型续聊状态，不下发给客户端。`context_window` 提供消息估算、含工具定义及输出预留的请求估算与总预算；`context_compact` 通过 `task_id` 更新同一条整理状态。

## Skills

标准 Skill 位于 `xijuan_agent/skills/<skill-name>/SKILL.md`，运行时扫描直接子目录。前端目录由 `GET /agent/skills` 动态载入；模型初始只收到 Skill 名称与描述，通过 `activate_skill` 按需读取正文并启用其 `allowed-tools`。新增 Skill 无需改前端目录。

`document-research` 包含文档检索、章节和表格工具；其 `allowed-tools` 精确列出 `search_context`、`search_rule`、`search_chunk_db`、`search_bm25`、`search_vector_db`、`search_page`、`list_sections`、`read_section`、`list_tables`、`read_table`。章节和表格读取不包含 `search_section` 或 `search_table`；`web_search`、`pdf_reader`、`calculator` 是不依赖 Skill 激活的共享工具。

`workflow-config-advisor` 面向「基于已有研究结论与现场调用工具测试，推荐同类文档字段抽取与逻辑分析配置」场景，共用上述 10 个文档工具的 `allowed-tools`（搭配共享工具 `pdf_reader`、`web_search`、`calculator`），并在正文中完整定义智能体工具（含 `list_sections`/`read_section`、`list_tables`/`read_table`）到生产配置的映射规则、参数选型与调优方法、保存校验红线及多文档泛化建议。

## 工具

- 文本检索：`search_context`、`search_rule`、`search_chunk_db`、`search_bm25`、`search_vector_db`、`search_page`。
- 章节：`list_sections` 列出标题和层级，`read_section` 按章节索引读取完整章节。
- 表格：`list_tables` 列出表名和索引，`read_table` 按索引读取内容，不运行表名匹配模式。
- 外部、视觉与计算：`web_search` 调用已配置的博查搜索；`pdf_reader` 按页码范围渲染页图，并将图像放回同一 Agent 模型上下文；`calculator` 执行高精度十进制数学与统计计算。

文档在当前对话中持续引用，无需每条消息重新添加；新对话会清空文件范围。每次文档工具调用都会显式携带文件范围：批量检索、章节/表格列表传 `file_ids`（默认传入当前对话已添加的全部文件，结果标注 `file_id/file_name`）；章节、表格和 `pdf_reader` 精读传单个 `file_id`。服务端会拒绝不属于当前对话引用范围的 ID。章节和表格先列索引，再用 `file_id + index` 精确读取。各工具的参数、边界和结果语义定义在 `tools.py` 的 OpenAI function schemas 中。

Agent 模型请求支持 `agent.extra_params`，设置页“附加参数”会把 JSON 对象合并到 Chat Completions 顶层请求中；同时提供可开关的 `reasoning_effort` 4 档滑钮与附加参数双向同步，工作台输入框底部也提供独立的“思考”开关与 4 档滑钮（默认关闭不传参，开启后仅覆盖本次主模型请求的 `reasoning_effort`）。流式响应里的 `reasoning_content`、`reasoning`、`analysis` 或 `thinking` 增量会通过 SSE 独立发送，工作台在默认收起的“思考过程”区域显示。

## 工作台交互

- 页面结构位于 `xijuan_agent/ui/agent.html`，样式与交互分别位于 `ui/css/agent.css` 和 `ui/js/agent.js`，复用现有 `/ui` 静态资源服务，不引入构建工具或额外前端依赖。
- 桌面左侧为研究资料，右侧为对话与输入。860px 以下资料栏折叠为抽屉，支持 Escape 关闭与键盘焦点约束；文档选择使用原生 dialog。
- 快捷问题只填入输入框，仍由用户提交；未选文档时打开选择器并保留问题。文档支持搜索、跨页与跨搜索多选，最多 20 份。首条问题提交前可移除文档；提交后保留已有引用以维护历史工具依赖，可继续添加，需更换整个范围时开启新研究。
- Ctrl / Command + Enter 发送，普通 Enter 换行。研究时允许准备下一条问题；停止后保留已生成的回答。失败或意外断流有明确提示并可重试。
- 研究过程包含工具参数、结果、PDF 页图及上下文整理事件，默认折叠，出错时自动展开以便查看错误与重试；用户手动改变展开状态时予以保留。思考过程独立收起。上下文用量来自服务端估算事件，不是精确 token 计数。
- 流式生成过程中实时格式化常见 Markdown 标题、列表、表格、引用和代码（同批次 token 通过微任务合并渲染，并对未完成的末尾表格做防闪烁处理），原始 HTML 始终转义；无法可靠识别的表格保留原文。围栏代码块（`` ``` ``）支持鼠标悬停（及键盘聚焦）时在右上角显示复制按钮一键复制原始代码。`` ```mermaid `` 代码块支持按需加载本地离线 `ui/vendor/mermaid/mermaid.min.js`（`securityLevel: 'strict'`）渲染流程图/时序图/架构图等 SVG 图表，流式未闭合前先按普通代码块显示避免闪烁，渲染后提供「查看源码 / 查看图表」切换、一键复制源码、弹窗放大缩放预览和下载 SVG，语法异常时自动降级展示源码。支持复制原始回答，以及将引用文档与问答文本导出为 Markdown（不含页图和原始工具结果）。
- 每轮回答正常完成（`done`）后，自动异步请求当前轮次的推荐追问并展示在回答下方；点击任一推荐问题即可直接发起追问，重开历史对话时会恢复最新完成轮次的推荐问题。
- 最近对话按更新时间显示；选中后恢复可见问答与引用文件并可继续提问。用户向上阅读时，流式输出不抢滚动位置；“回到最新内容”恢复跟随。新研究清空前要求确认，历史记录保留在数据库中。
- 动效使用 CSS/SVG 和原生状态：卷页描边、轻量内容进入、悬停与按压反馈、对话框和抽屉过渡、执行波形；`prefers-reduced-motion` 会关闭所有动画。流式 Markdown 渲染按微任务合并，滚动更新合并到一帧。

前端回归：`node --test tests/ui/*.test.cjs`。智能体专项为 `agent-context.test.cjs` 与 `agent-workbench.test.cjs`，覆盖事件解析、多轮历史、停止/清空竞态、文件检索与选择、表格数据完整性和工具卡关联。
