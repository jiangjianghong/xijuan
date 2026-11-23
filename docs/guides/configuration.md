# config.yaml 配置手册

> 对应服务版本 0.3.0

析卷 AI 的全部运行参数集中在 `configs/config.yaml`。本页逐节列出配置项、默认值与含义，作为配置的唯一权威参考。

## 加载与生效

- 默认路径 `configs/config.yaml`，可用环境变量 `APP_CONFIG_PATH` 指向其他文件。
- 由 `utils/config.py` 的 `get_config()` 以 `lru_cache` 单例加载；每节对应一个 Pydantic 模型（`ServerConfig`、`MineruConfig` …）。文件缺失时全部回退到模型内置默认。
- 手工编辑 YAML 后需重启服务；设置页保存的开放配置会写回 YAML 并即时替换运行配置，已开始的在途请求继续使用各自已读取的配置快照。
- YAML 里省略某个键，即采用本页「默认值」列的值；省略整节则该节全部取默认。

## 读法约定

- **默认值** 列是代码内置默认（`utils/config.py` 中各 Pydantic 模型的字段默认），即省略该键时实际生效的值。
- 仓库内 `configs/config.yaml` 是**部署示例**，会用环境实际值（真实主机 / 端口 / 密钥 / 模型名）覆盖默认。示例值与默认不同的，在「含义」列以「示例:」标注。
- `extra_params` 是任意 JSON 对象，按键合并到请求顶层；供应商要求的嵌套参数可直接写在对象内，例如 `{"extra_body":{"chat_template_kwargs":{"enable_thinking":false}}}`。

---

## server — HTTP 服务

| 配置项 | 类型 | 默认值 | 含义 |
|---|---|---|---|
| `host` | 字符串 | `"0.0.0.0"` | 监听地址，`0.0.0.0` = 所有网卡 |
| `port` | 整数 | `8080` | 监听端口。示例: `5019` |

## mineru — 外部 PDF 解析服务

| 配置项 | 类型 | 默认值 | 含义 |
|---|---|---|---|
| `base_url` | 字符串 | `"http://localhost:8888"` | MinerU 服务地址 |
| `backend` | 字符串 | `"vllm-async-engine"` | MinerU 解析后端引擎 |
| `queue_width` | 整数 | `1` | 当前进程同时请求 MinerU 的解析并发上限，独立于管线总闸，设置页保存后即时生效 |
| `parse_timeout` | 整数 | `300` | 单文件解析轮询超时（秒）。示例: `1200` |
| `max_file_size` | 整数 | `104857600` | 上传 PDF 大小上限（字节），超限直接拒收。示例: `1048576000`（约 1000MB） |

`queue_width=2`、`concurrency.global_pipeline=10` 时，最多 2 个文件同时请求 MinerU，其余在解析池中等待；请求结束即释放解析令牌，下游阶段继续推进。运行台「MinerU 解析」池可查看运行、排队和等待时间。扩容会唤醒等待任务，缩容不会中断在途请求，待占用低于新上限后才放行后续请求。该值仅限制当前 worker 发出的请求，不修改 MinerU 服务端配置；建议不超过 `global_pipeline`。

## chunking — 递归文本分块

| 配置项 | 类型 | 默认值 | 含义 |
|---|---|---|---|
| `chunk_size` | 整数 | `512` | 目标分块大小，单位由 `length_unit` 决定 |
| `chunk_overlap` | 整数 | `50` | 相邻分块的重叠量，单位由 `length_unit` 决定 |
| `max_chunk_size` | 整数 | `2048` | 分块最大目标长度，单位由 `length_unit` 决定；超长表格另按 `</tr>`/`</td>`/`\n` 边界再切 |
| `length_unit` | `characters` / `tokens` | `characters` | 分块长度计量方式。`tokens` 使用 `tokenizer.encoding`；保留 `characters` 默认值以兼容既有分块参数 |
| `separators` | 字符串数组 | `["\n\n", "\n", "。", " "]` | 递归切分时按优先级依次尝试的分隔符 |

## tokenizer — 本地 Token 计数

| 配置项 | 类型 | 默认值 | 含义 |
|---|---|---|---|
| `encoding` | 字符串 | `"o200k_base"` | 全局本地估算编码。设置页可选 `tokenizers/tiktoken/` 中已识别的编码；保存后对新请求即时生效 |

每个可选编码由同名 `.tiktoken` 词表和 `.json` 元数据组成。元数据需定义 tiktoken 正则、特殊 token，并建议提供词表 SHA-256；目录格式见 [tokenizers/tiktoken/README.md](../../tokenizers/tiktoken/README.md)。计数用于预算估算，不保证等同于远端模型 tokenizer、消息协议开销或多模态图片计费。

## embedding — 向量化（OpenAI 兼容 Embedding API）

| 配置项 | 类型 | 默认值 | 含义 |
|---|---|---|---|
| `base_url` | 字符串 | `"http://localhost:8000/v1"` | Embedding API 地址 |
| `model` | 字符串 | `"bge-large-zh"` | 向量模型名。示例: `qwen3-embedding-8b` |
| `api_key` | 字符串 | `""` | API 密钥 |
| `embedding_dim` | 整数 | `1024` | 向量维度，**必须与模型输出及 Milvus 集合维度一致**。示例: `4096` |
| `batch_size` | 整数 | `32` | 每批向量化的文本条数。示例: `10` |
| `timeout` | 整数 | `60` | 请求超时（秒） |
| `retry_count` | 整数 | `3` | 失败重试次数 |

> 单条文本超过 **8192 Token**会在向量化前按当前选择的编码截断。远端 embedding 服务的实际 tokenizer 可能不同。

## milvus — 向量数据库

| 配置项 | 类型 | 默认值 | 含义 |
|---|---|---|---|
| `host` | 字符串 | `"localhost"` | Milvus 地址 |
| `port` | 整数 | `19530` | 端口。示例: `7067` |
| `user` | 字符串 | `""` | 用户名 |
| `password` | 字符串 | `""` | 密码 |
| `collection_name` | 字符串 | `"file_chunks"` | 集合名，启动时不存在则自动创建 |
| `index_type` | 字符串 | `"IVF_FLAT"` | 向量索引类型 |
| `metric_type` | 字符串 | `"COSINE"` | 距离度量方式 |
| `nlist` | 整数 | `1024` | IVF 聚类桶数。示例: `4096` |
| `search_topk` | 整数 | `10` | 语义检索默认返回条数 |

## mysql — 关系库（异步 aiomysql）

| 配置项 | 类型 | 默认值 | 含义 |
|---|---|---|---|
| `host` | 字符串 | `"localhost"` | MySQL 地址 |
| `port` | 整数 | `3306` | 端口。示例: `8117` |
| `database` | 字符串 | `"file_parser"` | 库名。示例: `wanzi_prase2_001` |
| `username` | 字符串 | `"root"` | 用户名 |
| `password` | 字符串 | `""` | 密码 |
| `pool_size` | 整数 | `50` | 连接池常驻连接数 |
| `max_overflow` | 整数 | `10` | 连接池允许溢出的额外连接数 |
| `pool_timeout` | 整数 | `10` | 从连接池获取连接的等待超时（秒） |

## extraction — 字段提取 LLM（OpenAI 兼容 Chat API）

| 配置项 | 类型 | 默认值 | 含义 |
|---|---|---|---|
| `base_url` | 字符串 | `"http://localhost:8000/v1"` | LLM API 地址 |
| `model` | 字符串 | `"qwen-7b"` | 模型名。示例: `qwen3.5-122b` |
| `api_key` | 字符串 | `""` | API 密钥 |
| `timeout` | 整数 | `60` | 请求超时（秒） |
| `retry_count` | 整数 | `3` | 失败重试次数；指数退避，4xx（除 429）不重试 |
| `max_context_length` | 整数 | `4096` | 注入 prompt 的检索证据字符硬上限；多标签时按比例保留各标签文本开头 |
| `max_context_tokens` | 整数 | `4096` | 最终抽取提示词（含静态指令、system prompt 和注入证据）的本地 Token 估算上限；证据按比例裁剪，优先保留各检索标签 |
| `temperature` | 数字 | `0.1` | 文本抽取请求的顶层温度 |
| `top_p` | 数字 / null | `null` | 可选顶层参数；留空时不传 |
| `extra_params` | 对象 | `{}` | 按键合并到请求顶层；例如 `{enable_thinking: true}` 会作为顶层参数，`{extra_body: {enable_thinking: true}}` 会保持嵌套 |

## table_name_validation — 表名校验 LLM（tableing 阶段，独立且可回退）

本节全部字段可为空（`null`）。为空时回退到 `extraction` 的同名配置，便于表名校验复用主 LLM 又能单独覆写。

| 配置项 | 类型 | 默认值 | 含义 |
|---|---|---|---|
| `base_url` | 字符串 / null | `null` | 为空回退 `extraction.base_url` |
| `model` | 字符串 / null | `null` | 为空回退 `extraction.model` |
| `api_key` | 字符串 / null | `null` | 为空回退 `extraction.api_key` |
| `timeout` | 整数 / null | `null` | 为空回退 `extraction.timeout` |
| `retry_count` | 整数 / null | `null` | 为空回退 `extraction.retry_count` |
| `max_context_length` | 整数 / null | `null` | 表名上文取样的字符上限；为空回退 `extraction.max_context_length` |
| `max_context_tokens` | 整数 / null | `null` | 表名校验上文的 Token 上限；为空回退 `extraction.max_context_tokens` |
| `temperature` | 数字 / null | `null` | 表格名校验温度；为空回退 `extraction.temperature` |
| `top_p` | 数字 / null | `null` | 表格名校验 Top P；为空回退 `extraction.top_p` |
| `max_context_lines` | 整数 / null | `null` | 表格前用于推断表名的上文行数；为空按 `3` |
| `extra_params` | 对象 / null | `null` | 未设置 `enable_thinking` 时仅继承 extraction 中该键；其它附加参数不继承 |

## analysis — 逻辑分析

| 配置项 | 类型 | 默认值 | 含义 |
|---|---|---|---|
| `temperature` | 数字 | `0.1` | 逻辑分析请求的顶层温度 |
| `top_p` | 数字 / null | `null` | 可选顶层参数；留空时不传 |
| `max_context_tokens` | 整数 | `20000` | judge/custom 完整提示词 Token 上限；按当前编码估算，超限时拒绝调用以避免静默丢失字段证据 |
| `extra_params` | 对象 | `{}` | 按键合并到请求顶层；可包含供应商要求的嵌套 `extra_body` |
| `calc_precision` | 整数 | `2` | `calc` 规则 numexpr 计算结果保留的小数位 |
| `judge_timeout` | 整数 | `60` | 分析阶段单次 LLM 请求超时（秒）。覆盖 `judge` 与 `custom` 两种规则，正式与调试路径共用；`calc` 走 numexpr 不调模型，不受影响 |

## agent — 文档研究智能体

| 配置项 | 类型 | 默认值 | 含义 |
|---|---|---|---|
| `context_max_tokens` | 整数 | `24000` | Agent 请求预算估算，最大 1,000,000，包含消息、工具定义和最大输出预留 |
| `context_compress_threshold` | 整数 | `18000` | 达到此估算 Token 数后后台启动历史整理，最大 1,000,000 且不能大于 `context_max_tokens` |
| `context_recent_tool_rounds` | 整数 | `4` | 常规整理时保留的最近工具调用组数 |
| `tool_result_max_chars` | 整数 | `20000` | 单次工具结果的字符硬上限 |
| `tool_result_max_tokens` | 整数 | `10000` | 单次工具结果的 Token 硬上限；图片数据不按文本 Token 截断 |

Agent 使用所选本地编码估算序列化消息和工具输出；消息 framing 与图片开销仍是近似值，预算不是服务端真实用量。

## rerank — 检索结果重排（Cohere-compatible）

| 配置项 | 类型 | 默认值 | 含义 |
|---|---|---|---|
| `base_url` | 字符串 | 空字符串 | Rerank API 根地址；调用时在末尾追加 `/rerank`，例如 `https://api.example.com/v2` |
| `model` | 字符串 | 空字符串 | Rerank 模型名 |
| `api_key` | 字符串 | 空字符串 | API 密钥；为空时不发送鉴权头 |
| `timeout` | 整数 | `30` | 单次 Rerank 请求超时（秒） |
| `retry_count` | 整数 | `2` | 最大尝试次数，包含首次调用 |

只有候选数超过对应检索方式的最终条数上限时才调用 Rerank。未配置服务地址或模型、或请求失败时，会保留原检索顺序并按相同上限截断。设置页面的「Rerank 重排」分组可热更新这些模型连接参数；请求级 `model_config.rerank` 也可为单次抽取覆盖模型配置。

## concurrency — 并发限制

所有限制均为当前进程内限制；多 worker 部署时每个 worker 各自拥有一套限制器。

| 配置项 | 默认值 | 含义 |
|---|---:|---|
| `global_llm` | `16` | 全项目普通文本 LLM HTTP 请求并发 |
| `global_embedding` / `task_embedding` | `8 / 4` | Embedding HTTP 请求全局 / 单文件并发 |
| `global_vl` | `8` | 全项目 VL HTTP 请求并发 |
| `global_rerank` | `8` | 全项目 Rerank HTTP 请求并发，运行台显示为独立模型通道 |
| `global_table_validation` / `task_table_validation` | `10 / 4` | 表格名校验阶段全局 / 单文件并发 |
| `global_extraction` / `task_extraction` | `8 / 4` | 字段抽取阶段全局 / 单文件并发 |
| `global_analysis` / `task_file_analysis` | `8 / 4` | 逻辑分析阶段全局 / 单文件并发 |
| `independent_analysis` | `4` | `POST /analysis/run` 所有请求合计的规则并发 |
| `global_pipeline` | `4` | 同时处理的文件数闸门，超限文件落 `queued` 排队 |

一次模型请求同时受对应模型通道、业务阶段和单文件限制；请求级模型覆盖仍使用服务端并发池。旧配置 `table_name_validation.max_concurrency`、`vl_model.global_max_concurrency` 会分别迁移到 `task_table_validation`、`global_vl`。

> **单文件值必须小于对应全局值才起作用。** `task_table_validation=4` 配 `global_table_validation=10` 时，能保证至少 2 个文件并行推进；两者相等则单个文件即可占满全局池，这一层形同虚设——一个几百张表的文件会把后到的小文件连续堵在队尾（head-of-line blocking）。检测到 `task_* >= global_*` 时启动日志会打 WARNING。
>
> 这四个单文件池**不在运行台展示**（原因见 [runtime.md](../api/runtime.md)），被它们吸收的排队通过各全局池的 `total_wait_p95_ms` 观察：该值显著大于 `gate_wait_p95_ms` 就说明堵在这一层。

## vl_model — 视觉模型抽取（OpenAI 兼容多模态）

| 配置项 | 类型 | 默认值 | 含义 |
|---|---|---|---|
| `base_url` | 字符串 | `"https://dashscope.aliyuncs.com/compatible-mode/v1"` | VL 模型 API 地址 |
| `api_key` | 字符串 | `""` | API 密钥 |
| `model` | 字符串 | `"qwen-vl-max"` | 多模态模型名。示例: `qwen3.5-122b` |
| `temperature` | 浮点 | `0.1` | 采样温度 |
| `max_tokens` | 整数 | `4096` | 单次生成的最大 token |
| `timeout` | 整数 | `180` | 请求超时（秒） |
| `extra_params` | 对象 | `{}` | 按键合并到请求顶层；可显式包含供应商要求的嵌套 `extra_body` |
| `default_max_pixels` | 整数 | `4000000` | 单图默认像素上限，可被字段 `vl_config.max_pixels` 覆盖 |
| `pdf_storage_dir` | 字符串 | `"uploads"` | 上传 PDF 的持久化目录，VL 抽取直接读取原始字节 |

## web_search — 网络搜索（博查 Bocha AI，judge 规则使用）

| 配置项 | 类型 | 默认值 | 含义 |
|---|---|---|---|
| `base_url` | 字符串 | `"https://api.bochaai.com/v1/web-search"` | 搜索 API 地址 |
| `api_key` | 字符串 | `""` | API 密钥 |
| `count` | 整数 | `5` | 默认返回条数（可被规则 `web_search.count` 覆盖） |
| `summary` | 布尔 | `true` | 是否返回长摘要 |
| `freshness` | 字符串 | `"noLimit"` | 默认时间范围：`noLimit` / `oneDay` / `oneWeek` / `oneMonth` / `oneYear` |
| `timeout` | 整数 | `10` | 请求超时（秒） |
| `retry_count` | 整数 | `2` | 失败重试次数 |
| `max_result_length` | 整数 | `4000` | 注入 prompt 的搜索文本字符上限，超长从末尾截断 |
| `max_result_tokens` | 整数 | `4000` | 注入分析 prompt 的搜索文本 Token 上限，按 `tokenizer.encoding` 截断 |

> 搜索失败不致命：占位符替换为失败提示后继续判断。溯源存 `source_refs._web_search`。

## callback — 异步回调

`POST /file/parse` / `retry`（`async` / `sync` 模式）携带 `callback_url` 时，管线每阶段开始、每条 `field_done` / `rule_done`、每阶段 `stage_done` 都会 POST 通知；`POST /analysis/run` 的异步模式同样使用这一超时。回调失败只记 warning，**绝不阻断主流程**，故该值宁短勿长——接收端慢会直接占住管线协程。契约细节见 [callbacks.md](../api/callbacks.md)。

| 配置项 | 类型 | 默认值 | 含义 |
|---|---|---|---|
| `timeout` | 浮点 | `2.5` | 单次回调 HTTP 请求超时（秒），必须大于 0 |

> `stage_done` 会把整篇 markdown / 全部 chunks 塞进一次 POST，大文档下 2.5s 容易不够。消费端接收慢时调大这里，而不是让事件静默丢失。

## storage — PDF 保留治理

治理 `uploads` 下的原始 PDF，**只删物理文件、不动数据库**；被清文件的解析 / 抽取结果仍可查，仅 PDF 预览与 VL 抽取会返回 404。启动时、每 `cleanup_interval_minutes` 分钟、每次上传后各触发一次清理。

| 配置项 | 类型 | 默认值 | 含义 |
|---|---|---|---|
| `max_total_bytes` | 整数 | `0` | PDF 总大小上限（字节），`0` = 不限；超限按最旧 `create_time` 优先淘汰。示例: `10737418240`（10GB） |
| `max_retention_minutes` | 整数 | `0` | PDF 最长保留时长（分钟），`0` = 不限；超时即删除。示例: `4320`（3 天） |
| `cleanup_interval_minutes` | 整数 | `10` | 后台清理扫描周期（分钟） |

## settings — 系统设置页面安全配置

页面头部“管理”右侧的“设置”按钮提供运行时配置管理。管理员账号和密码哈希保存在唯一的 `configs/config.yaml` 中；该分组不会通过设置 API 返回，也不能在页面中修改。先停止服务，运行 `python scripts/set_admin_password.py` 交互设置密码，再启动服务；避免运行中的设置 API 与脚本同时写文件。旧明文密码在启动时自动转换为 Argon2id 哈希。

| 配置项 | 类型 | 默认值 | 含义 |
|---|---|---|---|
| `username` | 字符串 | `admin` | 管理员账号 |
| `password_hash` | 字符串 | `""` | Argon2id 密码哈希；未配置时无法登录，接口仍然受保护 |
| `session_minutes` | 整数 | `300` | 登录会话有效期（分钟），最小为 1；从登录成功起固定计时，不随操作续期 |
| `secure_cookie` | 布尔 | `false` | HTTPS 部署时设为 `true`，为会话 Cookie 增加 `Secure` |

设置页开放 `mineru`、`chunking`、`embedding`、`extraction`、`table_name_validation`、`analysis`、`rerank`、`vl_model`、`web_search`、`callback`、`storage` 和 `concurrency`。其中向量化只允许修改 `base_url`、`api_key`、`model`，其他参数只读；`server`、`mysql`、`milvus` 完全不返回且不能修改。

API Key 只显示“已配置/未配置”，旧值不会返回浏览器。管理员可以明确选择保留、覆盖或清除密钥。保存使用同目录临时文件和原子替换，保留 YAML 注释、顺序和未开放配置；写盘成功后，新请求和新任务立即使用新配置，已运行任务不强制切换。

登录超时通过 `configs/config.yaml` 的 `settings.session_minutes` 配置，默认 300 分钟（5 小时）；修改后重启服务并重新登录生效。例如：

```yaml
settings:
  # 保留现有账号、密码哈希等设置
  session_minutes: 300
```

当前会话和热配置引用均为单进程内存状态，因此运行服务必须保持单 worker。进程重启后设置会话失效；直接手工修改 YAML 仍需重启服务才能加载。

## access_control — 调用端访问控制

`api_keys` 和 `ip_allowlist` 由「设置 → 接口访问控制」维护，写入后即时生效。Key 仅保存哈希，IP 白名单支持 IPv4/IPv6/CIDR，不限定来源端口。两者均授予全部接口权限，包括规则配置、系统设置、删除、日志和密钥管理。`trusted_proxies` 仅在 YAML 设置可信代理的 IP/CIDR，默认空；CLI 启动须加 `--no-proxy-headers`。完整说明见 [登录与接口访问控制](../api/auth.md)。

反向代理改写 Host 时，可在 `access_control.allowed_origins` 显式配置外部来源，例如 `["https://docs.example.com"]`。默认空，仅接受 HTTP(S) 协议、主机和端口，不允许通配符或路径；只通过来源检查，不免登录。手工修改后重启服务。
