# 析卷 AI（`wanz_prase2_001`）高并发风险深度评估与改造方案

> **文档说明**：本文档基于项目现状与历史高并发审查基线（`3dbf0bf`），对全仓库 8 个子系统进行逐模块深挖与离线实证复现后编制。逐项列出 **60 个已核实问题（`#01`–`#60`）**，每项均包含精确代码定位、根因与触发条件、影响面与实证依据、以及**多方案对比修改优化建议**（含短期止血、推荐生产方案与长期架构方案）。

---

## 第 0 章：评估元信息、基线对比与证据边界

### 0.1 评估元信息

| 项目 | 值 |
|---|---|
| 评估日期 | 2026 年 12 月 21 日 |
| 代码基线 | `master` · `db87fb6`（"支持异步调用"，`pyproject.toml` `0.3.0`） |
| 对比基线 | `3dbf0bf`（"优化mermaid"，上次高并发评估时间 2026-12-15） |
| 运行环境（离线核验） | Windows / Python 3.12.11 |
| 核心依赖版本（`uv.lock`） | `fastapi 0.128.0`、`starlette 0.50.0`、`uvicorn 0.40.0`（ASGI `spec_version=2.3`）、`sqlalchemy 2.0.46`、`aiomysql 0.3.2`、`pymysql 1.1.2`、`pydantic 2.12.5`、`httpx 0.28.1`、`pymilvus 2.6.8`、`pymupdf 1.27.2.3` |
| 审计范围 | 8 个并行专项只读审计：MinerU 异步与解析链路、管线编排与生命周期、路由入口边界、认证中间件与并发原语、外部客户端与向量检索、抽取/分析/VL/文本计算、Agent 会话子系统、数据库引擎与前端轮询 |
| 仓库状态 | 纯只读审计，未修改任何源码、配置或业务数据 |

### 0.2 `3dbf0bf → db87fb6` 增量变更与行号偏移速览

`db87fb6` 共改动 **11 个文件（`+1305 / -84`）**，核心增量是新增 MinerU 异步任务模式（`POST /tasks` → 轮询 `GET /tasks/{id}` → 拉取 `GET /tasks/{id}/result`）与 `files.mineru_task_id` 续接列；`stage_status.py`、`invocation_log_service.py`、`retention_service.py`、`startup_check.py`、`config_version_service.py`、`type_config_service.py`、`type_param_store.py`、`app.py`、`Dockerfile`、`docker-compose.yaml`、`deploy.sh` 及全部 `blue_print/*.py` 均未改动。

| 文件 | 变更摘要 | 关键行号偏移（`3dbf0bf → db87fb6`） |
|---|---|---|
| `model/tables.py` | `File` 新增 `mineru_task_id: VARCHAR(128) NULL`（`:223`） | `:224` 起 `+1` |
| `service/init_service.py` | `migrations` 新增 `("files", "mineru_task_id", "VARCHAR(128) NULL")`（`:220`） | `recover_abnormal_status` `368→369`、`cleanup_garbage_data` `420→421`、`cleanup_orphan_pdfs` `507→508`、`run_init` `532→533` |
| `service/mineru_client.py` | 扩展 `+644` 行：支持 `sync`/`async`、ZIP 嗅探、探测续接、重试与回调 | 重写结构（706 行） |
| `service/parse_service.py` | 读取/落盘/清理 `mineru_task_id`，区分 `is_mineru_async` | `parse_file` 仍 `:113`；`end_parsing_time` `204→248`；`save_file_content` `223→281` |
| `service/pipeline_service.py` | 新增 `_parse_file_with_stream_progress`（`:68-133`）转发 `parsing_progress` SSE | `run_pipeline_stream` `81→150`、`run_pipeline` `450→524`、`run_from_stage_stream` `696→770`、`run_from_stage` `1226→1305` |
| `service/runtime_monitor_service.py` | 调整 `_mineru_record` 文案（`:143`） | 无结构变化 |
| `utils/config.py` | `MineruConfig` 新增 `request_mode`、`submit_timeout`、`poll_interval`、`poll_timeout`、`result_timeout`、`poll_max_consecutive_errors` 与跨字段校验 | `:88-108` |
| `ui/js/settings.js` | 设置页新增上述 6 个 MinerU 异步配置项 | `:66-81` |
| 测试文件（3 个） | 新增 `test_mineru_client.py`、`test_parse_service_async.py`，补充 `test_settings_service.py` | 本次复跑 5 个解析相关测试文件 **58 passed** |

### 0.3 当前脱敏配置与单进程容量预算

> **脱敏说明**：以下数值依据 `configs/config.yaml` 脱敏核对；实际外部地址、API Key、口令与哈希值均已隐去。部署环境若通过设置页热更新修改，请以线上实际值重新核算。

| 资源 / 配置项 | 当前核对值（脱敏） | 代码默认值 | 实际作用与边界限制 |
|---|---|---|---|
| 部署形态 | 单容器 / 单 worker / 单事件循环 | — | `network_mode: host`，内存锁/会话/限流器均进程内独立 |
| `concurrency.global_pipeline` | `4` | `4` | 覆盖上传与重试的 sync/async/stream 六个入口；独立分析、调试、搜索、Agent 不受此池约束 |
| `mineru.request_mode` | `sync` | `sync` | 默认走 `POST /file_parse` 长连接；可切换 `async`（`/tasks`） |
| `mineru.base_url` | 公网远端 MinerU HTTP 服务 | 本地地址 | 跨网通信，存在公网抖动、NAT/LB 空闲断连与 TCP 半开风险 |
| `mineru.queue_width` | `1` | `1` | 精准解析并发上限，嵌套在 `global_pipeline` 内 |
| `mineru.pymupdf_queue_width` | `4` | `4` | 快速解析并发上限，嵌套在 `global_pipeline` 内；未约束 Agent/VL 的 `fitz` |
| `mineru.parse_timeout` | `90000` 秒（25 小时） | `300` 秒 | `sync` 为单次 HTTP 超时，`async` 为轮询总等待上限 |
| `mineru.submit_timeout / poll_interval / poll_timeout / result_timeout / poll_max_consecutive_errors` | `60s / 2.0s / 15s / 120s / 5` | 同左 | 轮询退避上限 10s，连续 5 次异常约 20s 即判失败 |
| `mineru.max_file_size` | `1048576000` 字节（1000 MiB） | `100 MiB` | 校验发生在 `await file.read()` 全量读入内存之后 |
| `concurrency.global_table_validation / task_table_validation` | `10 / 4` | `10 / 4` | 表名校验全局池与单文件池 |
| `concurrency.global_extraction / task_extraction` | `8 / 4` | `8 / 4` | 字段抽取全局池与单文件池 |
| `concurrency.global_analysis / task_file_analysis / independent_analysis` | `8 / 4 / 4` | `8 / 4 / 4` | 文件分析与独立分析共享 `global_analysis=8` |
| `concurrency.global_llm / global_embedding / global_vl / global_rerank` | `16 / 8 / 8 / 8` | 同左 | 叶子通道池；Agent 主流/标题/追问/摘要共用 `global_llm` |
| `concurrency.task_embedding` / `embedding.batch_size` | `4` / `10` | `4` / `10` | `embedding_dim=4096` |
| `milvus` | 公网远端 Milvus 服务 | — | `max_bruteforce_subchunks=20000`、`index_type=IVF_FLAT`、`nlist=4096` |
| `mysql` 连接池 | `pool_size=50`, `max_overflow=10`, `pool_timeout=10s` | 同左 | 单进程上限 60 连接；`pool_pre_ping=True`, `pool_recycle=300s`，**缺 `connect_args` 网络超时** |
| `agent.extra_params.enable_thinking` | `true`（`max_rounds=25`, `timeout=180s`） | — | 思考链产出大量 delta；单轮最多引用 20 文件 |
| `callback.timeout` | `2.5` 秒（热配置） | `2.5` 秒 | httpx 标量超时等价 `connect/read/write/pool` 各 2.5s，最坏 7.5s |
| `storage` 保留策略 | `max_total_bytes=0`, `max_retention_minutes=0`, `cleanup_interval_minutes=10` | `0 / 0 / 10` | 当前两项阈值均为 `0`（关闭），持续上传将无界占用磁盘 |
| `settings.session_minutes` | `300` 分钟（5 小时） | `300` 分钟 | 内存会话字典上限 4096，重启失效 |

### 0.4 证据边界声明

1. **已实证项**：
   - 历史基线 21 项离线实验（`E01`–`E21`）已在 `db87fb6` 上**完整重跑并 21/21 复现**。
   - 本次新增 11 项离线实证实验（`N01`–`N07`、`N09`–`N12`；`N08` 为编号跳过，已在附录说明）在断网隔离（仅放行 Windows 事件循环回环）下完成定量验证。
   - 17 组并发相关单测重跑结果为 **104 passed / 15 failed**（失败项与 `3dbf0bf` 完全一致，均属测试替身或参数断言滞后）；5 个解析相关测试文件为 **58 passed**。
2. **静态核实项**：未标注 `E*`/`N*` 编号的问题均来自逐行源码调用链、依赖库（`fastapi`/`starlette`/`uvicorn`/`httpx`/`pymupdf`）实现核查及参数边界推导。标有“估算”的内存与耗时数值用于容量规划参考。
3. **未覆盖范围**：未启动真实 FastAPI 生命周期，未对生产 MySQL、公网 Milvus、公网 MinerU、LLM/VL/Embedding/Rerank/博查 API 或回调接收端施压。因此本文**不承诺**真实生产 QPS、最大并发用户数、真实内存峰值或 InnoDB 死锁发生率；相关阈值须按第 11 章压测矩阵在隔离环境实测校准。

---

## 第 1 章：总体上线判断、风险索引与 `sync` vs `async` 决策对比

### 1.1 总体上线判断

> **结论：在完成「阶段 1（P0 止血）」之前，维持单应用进程、单 worker 部署，严格限制批量受理并发，严禁增加 worker、严禁多副本部署、严禁盲目放大 `global_pipeline`。**

相较上次 `3dbf0bf` 评估，本次审查确认了三点关键事实：

1. **历史高危问题零修复**：上次报告全部 4 项 P0、6 项 P1 以及 `E01`–`E21` 在 `db87fb6` 上 100% 依然存在。
2. **`db87fb6` 未解除队头阻塞**：MinerU 异步模式改善了跨网长连接断连风险并增加手动续接能力，但 `global_pipeline(4)` 与 `mineru_parse(1)` 仍全程嵌套持有，且引入了未知状态空转 25h、20s 容错窗口过短、`mineru_task_id` 过早清空/误续接等边界缺陷。
3. **单进程低并发下即可触发全站冻结/OOM/损毁的新增链路已浮现**：登录 Argon2id 持锁冻结主循环（`#19`）、公网 Milvus 无超时与主循环 `np.array` 冻结（`#27`–`#29`）、流式长/双连接占满 DB 池（`#51`）、`ObservableLimiter` 无强引用丢唤醒死锁（`#20`）、用户正则 ReDoS（`#36`）、VL 大页数 OOM（`#37`）、Agent `enable_thinking` 逐 delta 锁行事务风暴（`#45`）、前端 HTTP/1.1 6 连接打满与 $O(N^2)$ 重绘（`#57`–`#58`）。

### 1.2 风险数量统计与 60 项问题总览速查表

**级别分布**：**P0 共 21 项** · **P1 共 35 项** · **P2 共 4 项**（部分条目内同时汇总了相关 P2/P3 子项，明细见各章）。  
**来源分布**：`[延续 3dbf0bf]` 14 项（部分叠加新深化） · `[db87fb6 新增/变化]` 5 项 · `[本次新发现]` 41 项。

| 编号 | 级别 | 来源 | 所属章节/模块 | 问题摘要 |
|---|---|---|---|---|
| `#01` | **P0** | 延续 3dbf0bf | 管线/恢复 | 启动恢复把所有 `queued` 转 `parsing_failed` 毁坏上游数据；清历史 `*_failed` 且删表不一致（`E01`） |
| `#02` | **P0** | 延续 3dbf0bf | 管线/并发 | 同文件并发重试/删除/独立分析无锁与 `run_version` CAS；先删后验、提前污快照、无外键（`E02`） |
| `#03` | **P0** | 延续 3dbf0bf | 管线/终态 | 完成态双写与通知/取消降级，`complete` 可被降为 `analyzing_failed`（`E03`） |
| `#04` | **P0** | 延续 3dbf0bf | 文件/删除 | `DELETE /file/batch` 无 SAVEPOINT 且无上限，异常致半删提交或事务失效失真（`E15`） |
| `#05` | **P0** | 本次新发现 | 初始化/扩容 | 多副本并发启动无分布式锁：DDL/迁移冲突、重复写历史事件、互相误杀在途 |
| `#06` | **P0** | 本次新发现 | 管线/流式 | 流式生成器 `GeneratorExit` 漏捕获、缺 `aclosing()`、跨 `yield` `ContextVar` 崩溃与子任务冲突 |
| `#07` | **P0** | 本次新发现 | 存储/保留 | `retention_service` 不排除在途文件、MySQL/容器时区错配秒删新 PDF、无锁重入双倍淘汰 |
| `#08` | **P1** | 本次新发现 | 管线/取消 | `mark_file_failed_with_retry`/`track_file_call` 取消态未 `shield`，anyio 下卡 `*ing`；重复写库 |
| `#09` | **P1** | 本次新发现 | 管线/入口 | `sync` 上传/重试及 `stream` 重试缺 `pipeline_started`、`mode` 缺校验；`BackgroundTasks` 串行阻塞 |
| `#10` | **P1** | 本次新发现 | 进程/部署 | `uvicorn` 缺优雅停机超时与并发上限、`compose` 缺 `stop_grace_period`/资源限制、`deploy.sh` 不可回滚、`.dockerignore` 漏排配置 |
| `#11` | **P0** | 延续 3dbf0bf | 上传/内存 | 上传先 `file.read()`（1000 MiB）再校验返 HTTP 200（`E19`）、事务内同步写盘、队列钉死 `bytes`（`E05`） |
| `#12` | **P1** | db87fb6 变化 | 解析/调度 | `async` 模式仍全程嵌套持 `global_pipeline` + `mineru_parse`，饿死 `pymupdf` 与重试（`E06`/`N03`） |
| `#13` | **P1** | db87fb6 新增 | MinerU/超时 | `_ACTIVE_STATES` 死代码致未知终态空转 25h（`N02`）；`submit`/`result` 不受 `deadline` 约束 |
| `#14` | **P1** | db87fb6 新增 | MinerU/内存 | 下载无流式/无上限/无 ZIP 炸弹防护、主线程二次 `json.loads`、冗余 `SELECT FileContent` |
| `#15` | **P1** | db87fb6 新增 | MinerU/续接 | `mineru_task_id` 过早清空、不取消远端、参数/地址变更误续接、`401/403` 误清 ID、写库无重试 |
| `#16` | **P2** | db87fb6 新增 | MinerU/容错 | 轮询容错仅 ~20s、无抖动、`resp.json()` 零容错、`poll_interval` 可配 `1e-6`（`N02`）、热配置撕裂 |
| `#17` | **P1** | 延续 3dbf0bf | 解析/PyMuPDF | `fitz 1.27.2.3` 跨 4 线程 + Agent 无上限线程 + VL 主线程无锁并发；无超时；4 处缺 `doc.close()` |
| `#18` | **P2** | 本次新发现 | 快速解析 | `fallback_mineru` 不回退、`get_text("dict")` 未去图、丢弃 `page_mapping` 重算、畸形 `MediaBox` |
| `#19` | **P0** | 本次新发现 | 认证/锁 | `authenticate()` 在全局 `RLock` 内同步跑 Argon2id，主线程 `validate()` 抢锁冻结全站（`N01`） |
| `#20` | **P0** | 本次新发现 | 并发原语 | `ObservableLimiter` 无强引用 `create_task(_wake_waiters)` GC 丢唤醒死锁 + `notify_all` 惊群 |
| `#21` | **P1** | 本次新发现 | 认证/中间件 | 公开路径无条件 `validate()`、全表扫会话、`_failures` 满额全局拒登 DoS、逐请求重解析 CIDR |
| `#22` | **P1** | 本次新发现 | 热配置 | `async def` 设置路由主线程抢跨线程 `RLock` 做 YAML/`fsync`；Windows `os.replace` 无重试 |
| `#23` | **P1** | 本次新发现 | 并发热更 | `replace_limiters` 跨线程失效、`task_*` 变僵尸池不更新活跃实例（`N04`）；`_task_limiters` 无引用计数 |
| `#24` | **P1** | 本次新发现 | 日志系统 | `loguru` 未开 `enqueue=True`、午夜 ZIP 阻塞与句柄冲突；`/log/*` 从头全扫且逐行鉴权 |
| `#25` | **P1** | 本次新发现 | 安全/探测 | `resolve_model_config` 异源泄 `api_key`（`N12`）；`model_probe_service` SSRF + 绕限流 + 无响应上限 |
| `#26` | **P1** | 本次新发现 | 入口/文档 | 全局缺请求体上限（413）与限流中间件；`api_reference` 无缓存同步读盘 503KB；监控重复快照 |
| `#27` | **P0** | 本次新发现 | Milvus/超时 | `pymilvus` 全链路缺 `timeout`/keepalive；单例无锁、`ensure_collection` 每次控制面 RPC、裸建连接 |
| `#28` | **P0** | 延续 3dbf0bf | Milvus/阻塞 | 同步 gRPC 阻塞主循环（`E12`）、`insert` 末尾强 `flush()`、多批写入失败无回滚留脏向量 |
| `#29` | **P0** | 延续 3dbf0bf | 向量索引 | 先拉空迭代器再判 20000 阈值（`E16`）；主循环 `np.array`+归一化冻结（`N11`）；无 singleflight |
| `#30` | **P0** | 延续 3dbf0bf | LLM 流式 | 缺 `[DONE]` EOF 重复输出 3 次（`E10`）；5 处调用缺 `aclosing()` 永久泄漏 `global_llm`（`N09`） |
| `#31` | **P1** | 延续 3dbf0bf | 出站 HTTP | 5 个客户端每次新建 `AsyncClient`、标量超时无总时长、无 `Retry-After`/jitter、`web_search` 无限流 |
| `#32` | **P1** | 延续 3dbf0bf | Embedding | 首批失败关 client 留孤儿批次（`E11`）；全量展开同步截断阻塞 + 4096 维全量驻留内存 |
| `#33` | **P1** | 延续 3dbf0bf | 回调系统 | 逐项回调阻塞 `global_pipeline`、`parsing stage_done` 同步序列化、无熔断/限流/终态重试 |
| `#34` | **P1** | 本次新发现 | 空值重试 | `empty_retry` 包裹整段检索/渲染（最坏 33 倍），无总超时，空检索/缺 PDF 仍白跑 |
| `#35` | **P1** | 本次新发现 | 检索/分词 | `file_id` Milvus `expr` 注入（`N05`）、`top_k` 无上界、大表超 64KB；BM25 主循环重建+无限候选；tokenizer 急切估算 |
| `#36` | **P0** | 本次新发现 | 文本匹配 | 用户正则直通主循环 `re.finditer`，**ReDoS 永久冻结单进程**（`N06`）；3 次重复建投影 |
| `#37` | **P0** | 延续 3dbf0bf | VL 视觉 | `max_concurrent=0` 挂死（`E13`）；数值无校验；500–1000 页 OOM/$O(B^2)$ token；网格无 `max_pixels`；主循环渲染 |
| `#38` | **P1** | 延续 3dbf0bf | 抽取/分析 | `analysis` 跨全组持事务（`E04`）；`extraction` 快照后跨 Milvus/首字段持事务；纯 VL 仍解析 `middle_json` |
| `#39` | **P1** | 延续 3dbf0bf | 落库竞态 | `analysis` 冲突回写失败覆盖成功（`E14`）；`extraction` 无捕获单字段击穿整文件；逐条提交（`E18`） |
| `#40` | **P1** | 本次新发现 | 计算规则 | `numexpr.evaluate` 同步阻塞无深度/幂上限；白名单删字符静默拼字算错（`N07`） |
| `#41` | **P1** | 延续 3dbf0bf | 独立分析 | 一次建 `items×rules` 任务（`E09`）；`source=file` 不检完成态；`analysis_task` 爆包分叉（`E21`）；队列无界 |
| `#42` | **P1** | 延续 3dbf0bf | 表格/分块 | `table_service` 复制前缀（`E07`）；`chunk_service` 双切（`E08`）、`tokens` 长文本 $O(N^2)$（`N10`）、大表 4 缺陷 |
| `#43` | **P1** | 本次新发现 | 页码/上下文 | `page_mapping` 同步 $O(B\cdot P\cdot L\cdot N)$ 与重复建 `positions`；`context_query` 无 `max_matches` 上限 |
| `#44` | **P1** | 本次新发现 | 调试接口 | `/extraction/test*`、`/analysis/test*` 绕阶段限流、双倍查库检索；`use_llm=0` 绕长度上限；`output_schema` 无深度限 |
| `#45` | **P0** | 延续 + 放大 | Agent/流式 | `enable_thinking` 下逐 delta 锁行提交占 `global_llm`（单轮 3200 事务、单会话 3 槽） |
| `#46` | **P0** | 延续 + 新增 | Agent/内存 | 20 文件串行预加载（80 SQL）、同步解析未用的 `middle_json`、向量单轮 ~6.5 GB 且 20 次 embedding |
| `#47` | **P1** | 延续 3dbf0bf | Agent/锁 | 首轮无锁（`E17`）、`conversation_id` 大小写绕过内存锁（`N12`）、无全局并发会话上限 |
| `#48` | **P1** | 本次新发现 | Agent/断连 | 断连先解锁再写取消、`GeneratorExit` 漏 `title_task`；标题丢更新；追问并发击穿烧 token |
| `#49` | **P1** | 延续 + 深化 | Agent/清理 | 30 天清理 TOCTOU + 子→父反向锁序死锁 + 无分批；详情/追问全量读历史缺索引；无删除接口 |
| `#50` | **P1** | 本次新发现 | Agent/CPU | `context.py` 多处无缓存 `tiktoken` 与 $O(L^2)$ 截断、`skills.py` 同步读盘、无工具超时、附件缓存被抵消 |
| `#51` | **P0** | 本次新发现 | DB 引擎 | `aiomysql` 缺网络超时、密码未编码；4 个 `StreamingResponse` + `Depends(get_db)` 长/双连接；不捕 `CancelledError` |
| `#52` | **P0** | 本次新发现 | DB 锁/删除 | `doctype` 强制删未提交事务内同步删 Milvus/PDF；批删未排序 AB-BA 死锁；4 个冗余 `ix_*_file_id` |
| `#53` | **P0** | 延续 + 深化 | DB 索引/查询 | `files` 等表缺复合索引；`/file/list` `page_size=0` 除零（`N05`）与读 `config_snapshot`；`/stats` 无缓存 |
| `#54` | **P1** | 本次新发现 | 表膨胀/日志 | 12/18 张表无 TTL 增长；`invocation_log` 3 份重复请求体且列表漏排 `parameters`；持管线槽做 9 SQL |
| `#55` | **P1** | 本次新发现 | 边界校验 | Pydantic 与路由参数系统性缺少上下界校验总表（`items`/`file_ids`/`top_k`/`context_*`/`vl_config` 等） |
| `#56` | **P1** | 本次新发现 | 类型/版本 | `copy_from`/`import` ID 竞态 500 与截断缺失；`autoflush` 写脏 V1；改名漏 `TypeParam`；删配置锁序反转 |
| `#57` | **P0** | 本次新发现 | 前端/连接 | HTTP/1.1 同源 6 连接被批量 XHR + 后台 Agent 流 + 常驻日志 SSE（3s 无限重连）打满假死 |
| `#58` | **P0** | 延续 + 深化 | 前端/渲染 | `app.js` 队列 $O(N^2)$ `innerHTML` 重绘致 WeakMap 失效、每 2s 循环重绘、50 次并发 `loadFileList()` |
| `#59` | **P1** | 本次新发现 | 前端/轮询 | `Auth.lock()` 锁屏后 6 路轮询不停、全站请求无超时、弹窗竞态定时器泄漏、切页不停主轮询 |
| `#60` | **P1** | 本次新发现 | 前端/资源 | `pdfViewer.js` 未开 `disableAutoFetch` 且不销毁文档；`log-viewer.js` 全扫 5000 节点回流；展开行并发刷新 |

### 1.3 当前配置下「保持 `sync`」vs「切换 `async`」决策对比

| 评估维度 | 保持 `request_mode: "sync"`（当前 `config.yaml`） | 直接切到 `request_mode: "async"`（当前代码） | 切换前完成「阶段 0」后的 `async` |
|---|---|---|---|
| **远端接口依赖** | 仅需 `POST /file_parse` | 强依赖远端支持 `/tasks`、`/tasks/{id}`、`/tasks/{id}/result` | 同左（先联调确认协议） |
| **跨网长连接稳定性** | **高危**：公网 NAT/LB 空闲断连直接失败；TCP 半开可锁死单槽 **25 小时** | **明显改善**：短请求 + 轮询，避开 idle-timeout 与半开长连接 | **最优**：并具备带 jitter 的 2–5 分钟容错窗口 |
| **并发吞吐 & 队头阻塞** | `queue_width=1` 串行，4 个慢 MinerU 饿死 `pymupdf` | **无改善**（`N03` 实证仍全程持双闸门，且多 2s 首轮等待） | 无改善（需阶段 3 拆解异步轮询器才释放槽位） |
| **中断/重启恢复** | 无续接，必须重传重算 | 保留 `mineru_task_id`，仅手动 `retry/parsing` 且原 PDF 未删时可续接 | 延后清空 ID + `401/403` 不误清 + 参数指纹防误续接 |
| **远端短时重启/抖动** | 单次请求失败无重试 | 轮询 5 次连续错仅 **~20s** 即判失败，滚动重启批量失败 | 指数退避 + jitter 覆盖 2–5 分钟滚动重启 |
| **异常状态挂死** | TCP 半开挂 25h | 未知 `status`/空串轮询 45,000 次挂 25h（`N02`） | `_ACTIVE_STATES` 白名单快速失败 + 合理 `parse_timeout` |
| **决策建议** | **不建议长期用于大文件跨网解析** | **不建议跳过前置修复直接切换** | **推荐切换**（上线阶段 0 后切换，收益明确且风险可控） |

---

## 第 2 章：管线状态机、数据一致性与进程生命周期（`#01` – `#10`）

---

### `#01` [P0] `[延续 3dbf0bf]` 启动恢复毁坏已成功上游数据 + 清理范围不一致 + Milvus 先删不可回滚

- **精确代码定位**
  - `service/pipeline_gate.py:21-32, 65-68`（`mark_file_queued`、`pipeline_slot`）
  - `service/init_service.py:369-418`（`recover_abnormal_status`）
  - `service/init_service.py:421-505`（`cleanup_garbage_data`）
  - `service/init_service.py:533-561`（`run_init`）
- **根因与触发条件**
  1. 管线满载时，无论是首次上传还是 `retry/analyzing`，`pipeline_slot` 都无条件调用 `mark_file_queued()` 把 `files.progress` 覆写为 `"queued"`，**丢失了原始起始阶段与历史稳定状态**。
  2. 服务重启时，`recover_abnormal_status()` 将全部 `queued` 统一改为 `"parsing_failed"`；紧接着 `cleanup_garbage_data()` 按 `"parsing_failed"` 删光 `file_content`、`file_table`、`file_chunk` 和 Milvus 向量。
  3. `cleanup_garbage_data()` **不区分「本次重启刚恢复的失败」与「历史早先已失败的文件」**，每次启动全表扫描所有 `*_failed` 文件并清空其中间结果（如 `extracting_failed` 会删掉已成功的 99/100 字段结果）。
  4. **清理表不一致**：`parsing_failed`（`:446-450`）、`chunking_failed`（`:471-473`）、`embedding_failed`（`:481-482`）均漏删 `ExtractionResult`/`AnalysisResult`；`extracting_failed`（`:490-491`）漏删 `AnalysisResult`（仅 `tableing_failed` `:458-463` 删全），导致下游残留跨代脏数据。
  5. **事务外不可逆删除**：`delete_milvus_file`（`:434-440`）在 MySQL `:504` `commit()` 之前执行；若 `commit()` 失败则向量已丢而 MySQL 仍在；若启动时 Milvus 不可达，`milvus_client=None` 静默跳过清理且无重试标记。
- **影响面与实证依据**
  - **已复现 `E01`**：对 `complete` 文件（正文/表/块/抽取/分析各 1 行）发起 `analyzing` 流式重试并在排队中取消，文件保持 `queued`；执行恢复与清理后变为 `parsing_failed`，正文/表/块归零，Milvus 删除被调用 1 次，旧提取和分析残留。若原 PDF 已被保留策略清理，解析成果永久丢失。
- **详细修改优化建议（多方案对比）**
  - **方案 A（短期止血，低改动，半天落地）**
    - **改动点**：
      1. `service/init_service.py:398,407-412`：启动恢复不再将 `queued` 映射为 `parsing_failed`；对已有 `file_content` 行的 `queued` 文件改为 `interrupted_pending_check`（或仅恢复为 `analyzing_failed` / `complete` 待核对状态）且**严禁删除其上游表与向量**。
      2. `cleanup_garbage_data()` 只处理本次 `recover_abnormal_status()` 返回的 `recovered_file_ids`，不再全表扫描历史 `*_failed`。
      3. 发布前运维强制执行「停接入 → 等在途排空 → 确认无 `queued`/`*ing` → 重启」。
    - **优点**：改动最小、立刻阻止重启误删已完成上游数据；**缺点**：仍无法自动精确恢复到失败的起始阶段，不支持多实例。
  - **方案 B（推荐生产方案，1–2 天）**
    - **改动点**：
      1. `model/tables.py` 为 `files` 增加列：`target_stage VARCHAR(32) NULL`（记录本次执行起点）、`last_stable_progress VARCHAR(32) NULL`、`last_run_id VARCHAR(64) NULL`、`recovery_needed TINYINT DEFAULT 0`。
      2. `service/pipeline_gate.py:21-32`：`mark_file_queued()` 仅在首次上传或明确受理时写入 `queued` + `target_stage`；**不覆盖**重试前已存在的上游数据说明。
      3. 启动恢复仅针对 `recovery_needed` 或处于 `*ing` 的行，按 `target_stage` 回退到对应 `*_failed`（无 `target_stage` 的历史 `queued` 保留数据并标记待核对）。
      4. 取消启动时的破坏性全量清理，改为「**重试进入目标阶段时再幂等清理对应下游**」；统一补齐各阶段清理表矩阵，并通过待清理表（Outbox）在 MySQL `commit()` **之后**异步重试删除 Milvus 向量。
    - **优点**：彻底根治误删上游与跨代脏数据，恢复精准；**缺点**：需新增 3–4 个可空列并同步迁移脚本。
  - **方案 C（长期架构方案，面向多副本）**
    - **改动点**：引入 `job_run` 持久任务表与租约字段（`lease_owner`、`lease_expires_at`、`heartbeat_at`），启动时只接管或回滚**租约过期**的任务；业务数据按 `run_id` 多版本存储，完成后原子切换可见版本，旧版本由独立后台 GC 按批回收。
    - **优点**：天然支持滚动发布、崩溃零损恢复与多实例水平扩容；**缺点**：涉及数据模型与查询视图改造。
- **验收标准**：`complete` 文件排队重试后重启，正文/表格/分块/抽取/分析/向量全部完好；注入 MySQL `commit()` 失败时 Milvus 向量不被提前销毁。

---

### `#02` [P0] `[延续 3dbf0bf]` 同文件并发重试/删除/独立分析互相覆盖与永久孤儿数据

- **精确代码定位**
  - `blue_print/file_router.py:922-950, 953-1057, 1116-1158`（`delete_file`、`retry_file`）
  - `service/pipeline_service.py:837-897, 928, 977, 1022, 1093`（`run_from_stage_stream`）
  - `service/pipeline_service.py:1337-1399, 1429, 1461, 1502, 1559`（`run_from_stage`）
  - `service/analysis_run_service.py:326-412`（`source=file, persist=true`）
  - `model/tables.py:257-301, 444-485`（子表无外键）
- **根因与触发条件**
  1. `retry_file` 不校验 `file_record.progress` 是否处于 `PROCESSING_STATES`，也无 `FOR UPDATE` 行锁或 `file_id` 互斥锁；同一文件双击重试或超时重试会并发抢占多个 `global_pipeline` 槽位。
  2. **提前覆写配置快照**：`file_router.py:1039, 1056-1057` 在抢到 `pipeline_slot` 之前即覆写 `parser` 和 `config_snapshot` 并 `commit`；并发到达的两个重试都会在各自阶段读到**后写入者的版本**。
  3. **先删下游再校验前置 + 双事务窗口**：`run_from_stage*` 先 `DELETE` 下游表和 Milvus 并提交，随后在第二个事务重置时间戳（`:892-897`/`:1394-1399`），且直到进入目标阶段才改 `files.progress`；而 `pdf_file.exists()`、`file_content` 非空、`chunks` 非空都在**删完数据之后**才校验！排队期间若 PDF 被清理，拿到令牌后会先删光全部历史成果再抛 `FileNotFoundError`。
  4. **无外键致永久孤儿数据**：`file_content`/`file_table`/`file_chunk`/`extraction_result`/`analysis_result` 均无 `ForeignKey("files.file_id")`。删除在途文件后，执行中的管线继续向子表和 Milvus 写回；因 `files` 行已删，`cleanup_garbage_data` 永远无法回收这些孤儿数据。
- **影响面与实证依据**
  - **已复现 `E02`**：两次异步重试分别提交规则版本 1 和 2，并发峰值 2，两个执行器读到的快照均为版本 2。
  - 静态核实：`DELETE` 并发写回会产生永久孤儿行与孤儿向量，且 `GET /search` 不二次核验 `files` 是否存在。
- **详细修改优化建议（多方案对比）**
  - **方案 A（短期止血）**
    - **改动点**：
      1. `retry_file` 入口增加原子条件更新：`UPDATE files SET progress='queued' WHERE file_id=:id AND progress NOT IN ('queued','parsing','tableing','chunking','embedding','extracting','analyzing')`；`rowcount == 0` 返回 **HTTP 409 Conflict**。
      2. `delete_file` 同理拒绝删除 `PROCESSING_STATES` 中的文件（返回 409）。
      3. 将 `pdf_file.exists()`、`file_content`/`chunks` 非空校验全部移到执行任何 `DELETE` **之前**。
    - **优点**：实现极快，立刻挡住常规并发双击与删前误毁；**缺点**：未解决独立分析 `persist=true` 覆盖与异常残留。
  - **方案 B（推荐生产方案）**
    - **改动点**：
      1. `files` 表新增单调递增 `run_version BIGINT NOT NULL DEFAULT 0` 与 `active_run_id VARCHAR(64) NULL`。
      2. 受理 `retry` 时在短事务内 `SELECT ... FOR UPDATE` 原子完成：校验状态 → `run_version += 1` → 分配 `active_run_id` → 冻结该次独立 `config_snapshot`（存入 `job_run` 或带 `run_version`）→ 前置校验 → 返回 202；冲突返回 409，支持可选 `Idempotency-Key` 幂等返回已有任务。
      3. 将「前置校验 → 删下游 → 重置时间戳 → 更新 `progress`」合并为**同一短事务**（Milvus 清理移至提交后）。
      4. 所有阶段的落库、终态更新、失败补写全部追加 `WHERE file_id=:id AND run_version=:ver`（若 `rowcount==0` 立即停止并放弃写回）；`DELETE` 维护进程内 `active_tasks[file_id]` 并先取消旧任务。
      5. `source=file, persist=true` 的独立分析强制校验目标 `run_version`（默认禁止与在途文件分析并发写入）。
    - **优点**：单实例/多实例下均保证「同一文件同时至多一个生效执行版本」，旧任务无法覆写新结果；**缺点**：所有阶段写库 SQL 需透传 `run_version`。
  - **方案 C（长期架构方案：MVCC 多版本 + 外键）**
    - **改动点**：子表增加 `run_id`（新写入指向新 `run_id`，完成后单事务切换 `files.visible_run_id`），彻底消除重试先删旧数据导致查询空窗的问题；补建 `FOREIGN KEY (file_id) REFERENCES files(file_id) ON DELETE CASCADE` 或采用逻辑删除 + 后台 GC；`/search` 关联或校验 `visible_run_id`。
    - **优点**：重试期间旧结果始终可读且零破坏；**缺点**：迁移存量表结构改动较大。
- **验收标准**：同文件 10 路并发 `retry` 仅有 1 路返回受理、9 路返回 409；删除在途文件后无孤儿子表行与向量残留；`retry/parsing` 缺少 PDF 时旧解析/抽取/分析数据毫发无损。

---

### `#03` [P0] `[延续 3dbf0bf]` 完成态双写与通知/取消降级，状态与回调分叉

- **精确代码定位**
  - `service/analysis_service.py:854-870, 898-901`（`run_analysis`、`run_analysis_stream` 提前写 `complete`）
  - `service/pipeline_service.py:486-520`（`run_pipeline_stream`）
  - `service/pipeline_service.py:735-766`（`run_pipeline`）
  - `service/pipeline_service.py:1267-1301`（`run_from_stage_stream`）
  - `service/pipeline_service.py:1652-1685`（`run_from_stage`）
  - `utils/callback.py:55, 99`（仅捕 `Exception`，`_resolve_timeout()` 在 `try` 外）
  - `service/extraction_service.py:4060-4071`（先发 `stage_done` 后写 `end_extracting_time`）
- **根因与触发条件**
  1. **双写 `complete`**：`analysis_service` 在结束时先将 `files.progress` 设为 `"complete"` 并提交（此时 `end_analyzing_time` 仍为 `NULL`）且发送 `analyzing + stage_done`；回到 `pipeline_service` 后再第二次更新 `complete + end_analyzing_time`，再发送 `complete` 回调或 `yield complete`。
  2. **终态未脱离失败降级作用域**：上述第二次 `UPDATE`、回调 `await notify_callback(..., "complete")`、`yield complete` 全部仍在主 `try:` 块内，且 `current_stage` 仍保持 `"analyzing"`。一旦回调等待期间发生 `CancelledError`（`callback.py:55` 只捕 `Exception`）或客户端收到 `complete` 后主动断连或第二次 `UPDATE` 瞬断，都会落入 `except` 调用 `mark_file_failed_with_retry(..., "analyzing_failed", e)`，把已完成文件直接降级为 `analyzing_failed`！
  3. **通知与状态时序颠倒**：`extraction_service` 先推 `extracting stage_done` 后写 `end_extracting_time`；`analysis_router.py:539-548` 先完成日志再更新 `analysis_task` 再发回调，且 `:549` 不捕 `CancelledError`。
- **影响面与实证依据**
  - **已复现 `E03`**：在最终 `complete` 回调等待时取消协程，数据库状态从 `complete` 降级为 `analyzing_failed`；下次重启后 `cleanup_garbage_data` 会进一步删光分析结果。
  - **已复现 `E21`**（独立分析侧）：终态写库持续失败时，数据库仍为 `analyzing` 而最后回调发出 `task_failed`。
- **详细修改优化建议（多方案对比）**
  - **方案 A（推荐直接落地，小改动高收益）**
    - **改动点**：
      1. 移除 `service/analysis_service.py:854-857, 898-901` 对 `File.progress` 的写入，**由 `pipeline_service` 唯一原子提交一次** `progress="complete", end_analyzing_time=now, error=None`。
      2. 提交成功后立即置标志 `completed = True`（或 `current_stage = "complete"`）；所有 `notify_callback(..., "complete")` 与 `yield complete` 移出失败捕获块；`except` 仅在 `not completed` 时才调用 `mark_file_failed*`。
      3. `mark_file_failed*` 的 SQL 增加防御条件：`WHERE file_id=:id AND progress != 'complete'`（并结合 `#02` 的 `run_version`）。
      4. `stage_done` 统一在阶段时间戳提交**之后**触发；`utils/callback.py:99` 将 `_resolve_timeout()` 移入 `try` 内。
    - **优点**：彻底消除 `complete → analyzing_failed` 降级，改动集中且兼容现有对外契约；**缺点**：回调仍为实时发送，若通知本身在提交后进程崩溃仍可能丢通知。
  - **方案 B（强一致事务发件箱 Outbox）**
    - **改动点**：新增 `callback_outbox` 表，阶段提交 / `complete` / `stage_failed` 时与业务状态**同一事务**插入待投递事件（含唯一 `event_id`）；由独立异步后台 worker 顺序投递、退避重试并记录投递状态。
    - **优点**：状态与回调绝对一致、不阻塞管线槽位、支持重启补发；**缺点**：需新增表与投递 worker，要求消费端按 `event_id` 幂等去重。
- **验收标准**：在 `complete` 提交后、`notify_callback` 等待中注入 `CancelledError` 或断连，`files.progress` 保持 `complete`、`end_analyzing_time` 非空、不发矛盾的 `stage_failed`。

---

### `#04` [P0] `[延续 3dbf0bf]` `DELETE /file/batch` 无 SAVEPOINT 且无上限，导致半提交或整批回滚失真

- **精确代码定位**
  - `blue_print/file_router.py:487-536`（`batch_delete_files`）
  - `model/schemas.py:1143-1144`（`BatchDeleteRequest`）
- **根因与触发条件**
  1. `BatchDeleteRequest.file_ids: List[str]` 无长度上限。
  2. 循环 `for file_id in request.file_ids:`（`:502`）在**同一事务**内逐个执行 1 次全列 `SELECT FileModel`（含大 JSON `config_snapshot`）+ 6 条独立 `DELETE`（`:512-517`），**未使用 `SAVEPOINT`（`db.begin_nested()`）**。
  3. `except Exception`（`:521-524`）只记日志并追加 `failed_ids`，既不回滚当前文件已删的子表，也不调用 `rollback_if_broken(db)`：
     - 若某文件删完第 1 张子表后抛局部异常，事务仍活跃，末尾 `:526` `await db.commit()` **将残缺半删直接提交**；
     - 若遇 MySQL 1205/1213/断连导致 session 进入 `DEACTIVE`，后续迭代全抛 `PendingRollbackError` 进 `failed_ids`，最终 `:526` `commit()` 抛 500，此前已计入 `deleted_count` 的文件全被隐式回滚。
  4. `file_ids` 未去重排序（详见 `#52` AB-BA 死锁）。
- **影响面与实证依据**
  - **已复现 `E15`**：第 1 张子表删除后、第 2 张前注入异常，接口返回 `{"deleted_count": 0, "failed_ids": ["partial"]}`，但 `file_content` 已被提交删除（行数归 0），文件仍保持 `complete`，后续表与外部清理均未执行。
- **详细修改优化建议（多方案对比）**
  - **方案 A（逐项成功语义 + SAVEPOINT，推荐当调用方需要 `failed_ids` 明细）**
    - **改动点**：
      1. `BatchDeleteRequest.file_ids` 加 `Field(..., min_length=1, max_length=200)`；入口 `file_ids = sorted(set(request.file_ids))` 去重排序。
      2. 每个 `file_id` 包裹在 `async with db.begin_nested():` 中（或改为每文件独立短事务 `async with session_factory() as s:`）；仅在对应事务/SAVEPOINT 成功后才计入 `deleted_ids`。
      3. 若捕获 session 失效类异常（1205/1213/2006/2013），立即 `rollback_if_broken()` 并终止剩余迭代或切换新会话。
      4. `BackgroundTasks` 合并为一个批量清理任务（按批删除 Milvus 与 PDF）。
    - **优点**：完全保留现有响应结构 `{deleted_count, failed_ids}`，零半删；**缺点**：200 个文件仍有 200 组小语句。
  - **方案 B（全有或全无原子批删，最快且最干净）**
    - **改动点**：先对 `sorted(set(file_ids))` 执行单条 `SELECT file_id FROM files WHERE file_id IN (...) ORDER BY file_id FOR UPDATE` 校验存在性与非在途状态，再按固定顺序对 6 张表各执行 **1 条** `DELETE ... WHERE file_id IN (...)`，统一 `commit()`；任何异常整批 `rollback()` 并返回明确错误。
    - **优点**：从 `7N` 条 SQL 降至 7 条 SQL，锁持有时间大幅缩短，严格原子；**缺点**：单个在途文件会导致整批拒绝（409），需确认调用方接受全批语义。
- **验收标准**：在任意子表删除前注入异常，`E15` 场景下 `file_content` 行数保持 1，响应与数据库状态 100% 一致；重复乱序 `file_ids` 并发批删无 1213 死锁或脏状态。

---

### `#05` [P0] `[本次新发现]` 多副本并发启动无分布式锁：DDL/迁移冲突、重复写事件与互相误杀在途

- **精确代码定位**
  - `service/init_service.py:35-40`（`CREATE DATABASE` 缺 `IF NOT EXISTS`）
  - `service/init_service.py:117-122, 222-330`（`CREATE UNIQUE INDEX` / `ADD COLUMN` / `CREATE INDEX`）
  - `service/init_service.py:359-362, 555-561`（`backfill_config_versions`、`migrate_legacy_agent_conversations`、`recover_*`、`cleanup_*`）
  - `service/agent_conversation_service.py:55-102`（无锁全表迁移写入自增 `event_id`）
  - `app.py:45-68`（每实例无条件跑 `run_init()`）
- **根因与触发条件**
  - 当前 `app.py` 每次启动都无条件执行建库、DDL 迁移、历史回填、Agent 旧会话迁移、全表崩溃恢复、孤儿 PDF 清理与过期会话删除，**没有任何分布式锁或独立迁移阶段**。
  - 若运维通过 `uvicorn --workers N`、双容器滚动更新或误启第二实例共享同一 MySQL，上述逻辑会同时并发执行。
- **影响面与实证依据**
  - 静态核实（高确定性）：
    1. `CREATE DATABASE` / `ADD COLUMN` / `CREATE INDEX` 并发抛错并争抢 MDL 锁，新实例启动失败；
    2. `backfill_config_versions` 并发撞主键 1062；
    3. `migrate_legacy_agent_conversations` 因 `event_id` 自增无幂等键，**并发会重复写入两份历史事件**；
    4. `recover_abnormal_status` + `cleanup_garbage_data` + `cleanup_orphan_pdfs` 会直接将正在运行的旧实例的在途任务打成 `*_failed` 并删光其数据与刚上传尚未 `commit` 的 PDF。
- **详细修改优化建议（多方案对比）**
  - **方案 A（短期单实例防呆 + MySQL 咨询锁，半天）**
    - **改动点**：
      1. `CREATE DATABASE` 补 `IF NOT EXISTS`（`:40`）。
      2. `run_init()` 启动时获取 MySQL `SELECT GET_LOCK('xijuan_init_lock', 30)`，建表/迁移/回填/迁移会话全程持锁并保证幂等（`INSERT IGNORE`）；未拿到锁的实例失败退出或仅做只读连通性检查。
      3. 运行时增加显式单实例警示/心跳表校验：检测到另一活跃实例且未开启多实例模式时拒绝启动并打印中文错误日志。
    - **优点**：彻底防止运维误启双实例/多 worker 导致灾难性毁数据；**缺点**：仍依赖单实例运行模型。
  - **方案 B（推荐生产方案：拆分 Migration Job 与应用启动）**
    - **改动点**：引入独立 CLI/脚本（或 Alembic）在发布前一次性执行建表与 DDL 迁移（如 `python -m scripts.migrate`）；应用 `lifespan` 仅校验 schema 版本匹配、确保 Milvus 连接，不再在启动时自动跑全量历史回填与破坏性恢复（恢复由 `#01` 方案 C 的租约巡检负责）。
    - **优点**：大幅缩短应用冷启动就绪时间，为滚动发布与水平扩容铺平道路；**缺点**：需调整 `deploy.sh` 与运维发布流程。
- **验收标准**：同时启动两个进程指向同一测试库时，不会发生 DDL 冲突、历史事件翻倍写入或互相更改活跃文件状态。

---

### `#06` [P0] `[本次新发现]` 流式管线生成器提前关闭（`GeneratorExit`）漏捕获、缺 `aclosing()` 与 `ContextVar` 跨任务崩溃

- **精确代码定位**
  - `service/pipeline_service.py:189, 415, 464, 941, 1195, 1245`（内层异步生成器未用 `aclosing()`）
  - `service/pipeline_service.py:506-520, 1287-1301`（只捕 `CancelledError`/`Exception`，不捕 `GeneratorExit`）
  - `blue_print/file_router.py:595-632, 1074-1086`（`log_context` 跨 `yield` 持有 `ContextVar`）
  - `service/pipeline_gate.py:77`（`limiter_context` 跨 `yield`）
  - `service/invocation_log_service.py:87, 90`（`token_usage_scope` 跨 `yield`，且不捕 `GeneratorExit`）
- **根因与触发条件**
  - 实测 `starlette 0.50.0` `StreamingResponse.stream_response` 在 `uvicorn 0.40.0`（ASGI `spec_version=2.3 < 2.4`）下，客户端中途断开会取消 `stream_response` task，**但未包裹 `contextlib.aclosing(self.body_iterator)`**。
  - 当异步生成器恰好挂起在 `yield` 时，直到 GC 在另一 Task 异步调用 `aclose()` 才会注入 `GeneratorExit`（继承 `BaseException`）：
    1. 跳过 `except CancelledError`，文件与 `InvocationLog` 永久卡在 `*ing`/`running`；
    2. 延迟释放 `global_pipeline` 令牌与 `AsyncSession`；
    3. 跨 Task 执行 `ContextVar.reset(token)` 抛出 `ValueError: was created in a different Context`；
    4. 内层 `_parse_file_with_stream_progress`、`run_extraction_stream`、`run_analysis_stream` 未被 `aclose()`，后台子任务（MinerU 轮询 / 并发 LLM）继续运行并与外层 `session.rollback()` 并发触碰同一 `AsyncSession`（`InvalidRequestError`）。
- **影响面与实证依据**
  - 静态源码 + `.venv` 中 `starlette 0.50.0` / `uvicorn 0.40.0` 源码联合核实；流式上传/重试在公网断连频繁时将持续泄漏管线槽位与连接。
- **详细修改优化建议（多方案对比）**
  - **方案 A（推荐直接落地：自定义 `ClosingStreamingResponse` + `aclosing` + `finally`）**
    - **改动点**：
      1. 定义通用 `ClosingStreamingResponse(StreamingResponse)`，在 `stream_response` 结束（含取消/异常）时使用 `asyncio.shield` + `await self.body_iterator.aclose()`（参考项目已有 `xijuan_agent/router.py` 做法并补全）。
      2. 在 `pipeline_service.py` 全部 6 处内层异步生成器消费处统一包裹 `async with contextlib.aclosing(...) as stream:`。
      3. `run_pipeline_stream` / `run_from_stage_stream` 改用 `try ... finally: if not completed:` 统一收尾（注意 `finally` 中绝不 `yield`，防 `RuntimeError: async generator ignored GeneratorExit`）。
      4. 所有跨 `yield` 的 `ContextVar`（`log_context`、`limiter_context`、`token_usage_scope`）改用逐次 `anext()` 临时绑定模式（直接复用项目已有的 `utils/model_config.py:220` `model_config_stream` 实现）。
    - **优点**：彻底消除断连导致的 `ContextVar` 报错、延迟释放与 `AsyncSession` 并发冲突；**缺点**：需封装统一流式适配器。
  - **方案 B（架构解耦：将长管线与 SSE 连接解绑）**
    - **改动点**：所有上传/重试始终以**独立后台任务**执行（不随 HTTP 断开而中止）；`mode=stream` 仅作为订阅该 `run_id` 事件流的观察者（有界 `asyncio.Queue`），断开只取消订阅而不中断管线。
    - **优点**：彻底根治客户端网络抖动对后端状态机的破坏，天然支持断线重连；**缺点**：需变更「断连即取消」的既有语义并与调用方确认。
- **验收标准**：在解析、抽取、分析三个流式阶段任意 `yield` 处强制断开 HTTP 连接，无 `ValueError: different Context` 日志、`global_pipeline.active` 立刻归零、内层子任务立刻取消且文件进入明确的终态/失败态。

---

### `#07` [P0] `[本次新发现]` PDF 保留策略 `retention_service` 不排除在途文件、时区错配秒删新 PDF、无锁重入双倍淘汰

- **精确代码定位**
  - `service/retention_service.py:27, 34-90`（`enforce_pdf_retention`、`_try_unlink`）
  - `model/tables.py:231`（`File.create_time` 使用 MySQL `func.now()`）
  - `blue_print/file_router.py:787`（每次上传后触发）
  - `service/init_service.py:563`（启动时触发）
- **根因与触发条件**
  1. **不排除在途/排队/重试文件**：`:46-88` 只查询 `(File.file_id, File.create_time)`，未过滤 `File.progress`；当 `max_total_bytes` 偏小或 `max_retention_minutes` 启用后，可直接删掉刚上传排队等待 `retry/parsing` 的 PDF、VL 阶段正在读的 PDF，甚至删掉单文件大于 `max_total_bytes` 的刚上传文件本身。
  2. **跨时钟/时区错配**：`File.create_time` 由 MySQL `func.now()` 生成，而 `retention_service.py:66` 使用容器本地 `datetime.now()`（naive）。若 MySQL 使用 UTC 而容器设为 `TZ=Asia/Shanghai`（+8 小时），只要开启 `max_retention_minutes < 480`，**所有刚上传的 PDF 在计算上都会显得"已过期数小时"，1 秒内被全部误删**。
  3. **无锁并发重入导致双倍过度淘汰**：启动、每次上传、定时循环（每 10 分钟）可并发重入 `enforce_pdf_retention()`；协程 A 删完旧文件 X 后，协程 B 删 X 遇 `FileNotFoundError` 返回 `False`，B **未扣减 `total`**（`:84-87`），导致 B 继续多删本应保留的更新文件 Y。
  4. **同步扫盘阻塞主循环 + 只读事务跨扫盘**：`:43` `exists()`、`:51` `glob()`、`:56` `stat()`、`:27` `unlink()` 均在事件循环主线程同步执行，且 `:46` 查询后未 `rollback()` 即开始扫盘。
  5. **运行期孤儿 PDF 滞留**：写盘后 `db.commit()` 失败留下的孤儿 PDF 仅在重启时清理（`init_service.py:508-530`），不计入 `max_total_bytes`。
- **影响面与实证依据**
  - 静态核实；当前 `configs/config.yaml` 中两项阈值均为 `0`（关闭）故暂未爆炸，但**一旦运维为控磁盘而开启 TTL/容量限制，会立刻触发上述误删与过度淘汰事故**。
- **详细修改优化建议（多方案对比）**
  - **方案 A（推荐直接落地，加固现有服务）**
    - **改动点**：
      1. 增加进程内 `asyncio.Lock`（配合脏标记防抖合并：正在执行时新触发仅置 `dirty=True`，结束后最多补跑 1 次）。
      2. 过滤排除所有在途/可续接文件：`WHERE progress NOT IN ('queued','parsing','tableing','chunking','embedding','extracting','analyzing')` 且跳过 `mineru_task_id IS NOT NULL` 与创建时间不足保护窗（如 15 分钟）的文件。
      3. **统一时钟基准**：用 MySQL `SELECT NOW()` 计算 `cutoff`（或全链路改用 `UTC_TIMESTAMP()`/`datetime.now(timezone.utc)`）。
      4. 扫描与删除移入 `asyncio.to_thread()`（使用 `os.scandir`），且 DB 查询后立即 `rollback()` 释放连接。
      5. `_try_unlink` 遇 `FileNotFoundError` 时按该文件已不存在扣除 `total`（或重新核算剩余磁盘总量），消除双倍淘汰；对 `create_time` 相同的记录追加 `file_id` 作为稳定次排序键。
      6. 对存在超过保护窗（如 10 分钟）的磁盘孤儿 PDF 顺带分批清理。
    - **优点**：彻底安全，开启 `storage` 保留策略不再有误删风险；**缺点**：仍依赖单进程锁。
  - **方案 B（独立低优先级清理任务 + 硬磁盘保护）**
    - **改动点**：取消「每次上传触发全表+扫盘」，仅由后台定时循环按 `cleanup_interval_minutes`（或磁盘可用率低于阈值，如 `shutil.disk_usage < 15%`）触发；上传入口前仅做 `O(1)` 的 `disk_usage` 检查，磁盘不足直接返 HTTP 507/503。
    - **优点**：上传路径零扫盘开销，同时具备即时防写满能力；**缺点**：突发大批量上传时清理略有滞后（靠入口磁盘阈值兜底）。
- **验收标准**：模拟 MySQL UTC + 容器 +8h 与 `max_retention_minutes=30`，刚上传及 `queued`/`extracting` 文件均不被删除；5 路并发触发清理不会超额多删应保留文件。

---

### `#08` [P1] `[本次新发现]` 取消态写库未 `shield` 且仅捕 `Exception`，anyio 下卡 `*ing` 并放大连接池雪崩

- **精确代码定位**
  - `service/stage_status.py:66-123`（`mark_file_failed_with_retry`）
  - `service/invocation_log_service.py:60-67, 96-107`（`track_analysis_call`、`track_file_call`）
  - `model/database.py:66`（`get_db()` 仅 `except Exception`）
- **根因与触发条件**
  - 在 Starlette `StreamingResponse`（anyio level-triggered `CancelScope`）触发取消时，外层 `except CancelledError` 调用 `await mark_file_failed_with_retry(...)` 或 `await finalize_file_log(...)`；由于内部**未用 `asyncio.shield` / `anyio.CancelScope(shield=True)`**，第一个 `await session.rollback()` / `execute()` / `commit()` / `sleep()` 会立即再抛 `CancelledError` 跳过状态落库。
  - 同时，各阶段失败时先调用一次 `mark_file_failed`，异常上抛至 `pipeline_service` 后又调用一次 `mark_file_failed_with_retry`（退避 `1+2+4=7s` + 最多 4 次 `pool_timeout=10s`，最坏 **47 秒**），数据库抖动时反而加剧连接池耗尽。
- **影响面与实证依据**
  - 静态源码核实；高频断连或 DB 瞬断时会出现文件永久卡 `*ing`、`invocation_log` 永久卡 `running` 与连接池被重试写库堵死。
- **详细修改优化建议（多方案对比）**
  - **方案 A（推荐直接落地）**
    - **改动点**：
      1. 取消/异常路径写失败状态与收尾日志时，包裹 `anyio.CancelScope(shield=True)`（或 `asyncio.shield`）**并强制加短总超时**（如 `asyncio.wait_for(..., timeout=3.0)`），超时立即放弃并记错误日志，防止停机卡死。
      2. 消除重复失败落库：由 `pipeline_service` 统一写一次 `*_failed`（阶段内部仅清理局部资源并上抛异常，或在异常上附加 `_already_marked_failed=True` 标志）。
      3. `model/database.py:66` 将 `except Exception:` 改为 `except BaseException:` 确保取消时也执行回滚。
    - **优点**：取消落库成功率高且最坏阻塞严格封顶 3s；**缺点**：DB 彻底宕机时仍依赖启动/租约恢复兜底。
  - **方案 B（异步故障补偿队列）**
    - **改动点**：取消态下若 1s 内写 DB 失败，仅将 `(file_id, run_version, failed_stage, err)` 写入进程内/本地故障补偿队列，由独立后台协程按限速重试，绝不阻塞取消链路与连接池。
    - **优点**：故障隔离最好；**缺点**：进程崩死会丢内存补偿项（仍需 `#01` 兜底）。
- **验收标准**：在 anyio `CancelScope` 中模拟取消并延迟 DB 写入，3s 内干净退出；DB 正常时取消后文件状态与调用日志均落入明确失败/取消态且仅写库 1 次。

---

### `#09` [P1] `[本次新发现]` 管线入口取消兜底不一致、`mode` 缺枚举校验、`BackgroundTasks` 串行阻断管线

- **精确代码定位**
  - `blue_print/file_router.py:787-801`（`BackgroundTasks` 先挂 `_enforce_retention_background` 后挂 `_run_pipeline_background`）
  - `blue_print/file_router.py:789-839`（`parse_file` 的 `mode` 无枚举校验，`sync` 分支缺 `pipeline_started` 保护）
  - `blue_print/file_router.py:1073-1114`（`retry_file` 的 `stream`/`sync` 分支缺 `pipeline_started` 保护，`mode` 拼错静默走 `async`）
- **根因与触发条件**
  1. Starlette `BackgroundTasks.__call__` 是**严格串行 `await`**。上传时把 `_enforce_retention_background` 排在 `_run_pipeline_background` 之前，前者扫盘慢或异常/取消会直接延迟或阻断本次文件管线启动。
  2. 新上传 `async`/`stream` 和重试 `async` 有启动前取消补偿（`pipeline_started`），但 `parse sync`、`retry stream`、`retry sync` 缺失相同保护；排队等 `pipeline_slot` 期间断连会让文件永久卡 `queued`。
  3. `mode` 参数为裸 `str` 而非 `Literal["async", "sync", "stream"]`，拼写错误（如 `mode=asyn`）在上传接口落入 `else` 走同步阻塞、在重试接口落入 `async` 后台执行，行为分裂。
- **影响面与实证依据**
  - 静态源码及 Starlette `background.py:17-36` 核实；配合 `#07` 开启保留策略后，每次上传后台都会先卡一次扫盘才开始解析。
- **详细修改优化建议**
  - **方案 A（统一入口包装器，推荐）**
    - **改动点**：
      1. `mode` 统一校验为 `Literal["async", "sync", "stream"]`（非法值返回 422）。
      2. 抽取统一的 `_execute_pipeline_entry()` 上下文包装器，为 6 个入口（上传/重试 × async/sync/stream）提供完全一致的 `pipeline_started` 取消补偿、`log_context` 绑定和 `InvocationLog` 收尾。
      3. 移除上传请求里挂载 `_enforce_retention_background`，保留策略仅由独立定时循环运行（见 `#07` 方案 B）。
    - **优点**：消除 6 入口行为分叉与上传管线启动延迟；**缺点**：无明显缺点。
- **验收标准**：非法 `mode` 返回 422；在 `retry/stream` 与 `sync` 排队等待 `global_pipeline` 时取消，文件状态与调用日志正确退出 `queued`。

---

### `#10` [P1] `[本次新发现]` 优雅停机必被 `SIGKILL` 强杀、缺资源/日志限制、`deploy.sh` 不可回滚与 `.dockerignore` 漏排敏感配置

- **精确代码定位**
  - `app.py:45-68`（`lifespan` 串行等后台任务无超时、缺异常隔离、未 `dispose()` 引擎与断 Milvus）
  - `app.py:122`（`uvicorn.run("app:app", ...)` 双倍导入模块，且缺 `timeout_graceful_shutdown` 与 `limit_concurrency`）
  - `docker-compose.yaml:1-28`（缺 `stop_grace_period`、`mem_limit`/`cpus`/`pids_limit`、`logging` 轮转、`init: true`，硬编码健康检查端口 `5019`）
  - `deploy.sh:6, 79, 96, 103, 132-138, 207-220`（先停容器+删旧镜像再构建；未加 `set -u -o pipefail`；`docker rmi $DANGLING` 误删他人镜像）
  - `.dockerignore:1-55` + `Dockerfile:2, 27`（未排除 `configs/config*.yaml`、`.uv-cache*`、`.worktrees`、`.auth-checks`、`.superpowers`）
- **根因与触发条件**
  1. `uvicorn 0.40.0` 默认 `timeout_graceful_shutdown=None`（无限等待活跃连接/SSE/后台任务退出），`limit_concurrency=None`（无过载 503 背压）；而 `docker-compose.yaml` 缺 `stop_grace_period`（Docker 默认仅 10s）。一旦有任何 `/log/stream` SSE 或在途管线，`docker stop` 10s 后必发 `SIGKILL`，跳过所有取消收尾并直接触发 `#01` 毁数据！
  2. `python app.py` 已将脚本加载为 `__main__`，`uvicorn.run("app:app", ...)` 会作为 `app` 模块**第二次导入**并重复初始化日志与路由对象。
  3. 缺 Docker `logging` `max-size`/`max-file` 限制时，`logs/__init__.py` 写 stderr 的日志可撑爆宿主机磁盘；缺 `mem_limit` 时 OOM Killer 可能无差别杀掉宿主机 MySQL 或其他关键进程。
  4. `deploy.sh` 在 `build_image` **之前**执行 `stop_existing_container` 和 `docker rmi -f`（`--no-cache` 时），构建失败立刻彻底宕机且无法回滚。
  5. `.dockerignore` 漏排 `configs/config*.yaml`，`COPY . .` 会把生产密钥打包进镜像层。
- **影响面与实证依据**
  - 静态核实（已查阅 `.venv` 中 `uvicorn 0.40.0` 默认参数与 `docker-compose.yaml`/`deploy.sh`/`.dockerignore` 全文）。
- **详细修改优化建议（多方案对比）**
  - **方案 A（推荐基础加固，1 天内完成）**
    - **改动点**：
      1. `app.py`：改为 `uvicorn.run(app, ...)`；设置 `timeout_graceful_shutdown=20`、`limit_concurrency=200`、`timeout_keep_alive=15`（全部可由 `ServerConfig` 配置）；`lifespan` shutdown 使用 `asyncio.wait(..., timeout=15)` 并行等待并捕获单项异常，末尾调用 `await get_engine().dispose()` 与 `connections.disconnect("default")`。
      2. `docker-compose.yaml`：补充 `init: true`、`stop_grace_period: 45s`、`mem_limit`（如按机器规格设 `8g`–`16g`）、`pids_limit: 512`、`logging: { driver: json-file, options: { max-size: "100m", max-file: "5" } }`；健康检查改读 `${APP_PORT:-5019}` 且 `start_period: 30s`。
      3. `.dockerignore`：排除 `configs/config*.yaml`（仅保留 `config.yaml.example`）、`.uv-cache*`、`.worktrees`、`.auth-checks`、`.superpowers`。
      4. `deploy.sh`：改为「先 `build` 新 tag（如 `:next`）成功 → 再停旧容器 → 切 tag 启动并等待 `/health` healthy → 失败自动回滚保留 `:prev`」；补 `set -euo pipefail`；去掉危险的全局 `docker rmi $DANGLING`。
    - **优点**：消除停机强杀、敏感文件入镜像、日志撑盘和构建失败无回滚四大运维事故；**缺点**：发布切换时仍有秒级短暂中断。
  - **方案 B（零停机蓝绿发布，配合 `#01` 方案 C 与 `#05` 方案 B 后启用）**
    - **改动点**：前置 Nginx/Caddy 反代，新容器就绪（`/health/ready`）后再切流量，旧容器进入排空模式（拒绝新上传、等待存量管线完成）后再优雅下线。
    - **优点**：真正零停机发布；**缺点**：需完成多实例兼容性改造。
- **验收标准**：保持一个 `/log/stream` SSE 连接时执行 `docker stop`，容器在 25s 内以退出码 0/143 正常退出而非 137（`SIGKILL`）；构建后的镜像层内不存在 `configs/config.yaml`。

---

## 第 3 章：MinerU 异步调用（`db87fb6`）与 PDF 解析链路（`#11` – `#18`）

---

### `#11` [P0] `[延续 3dbf0bf + 深化]` 上传先全量读内存（1000 MiB）再校验返 HTTP 200、事务内同步写盘、队列钉死 `bytes`

- **精确代码定位**
  - `configs/config.yaml`（`mineru.max_file_size = 1048576000`，即 1000 MiB；代码默认 100 MiB）
  - `blue_print/file_router.py:687-692`（先 `await file.read()` 再判大小，超限返回 HTTP 200 `ResponseWrapper(code=400)`）
  - `blue_print/file_router.py:705-775, 749`（DB 事务未 `commit` 时在主线程同步 `pdf_target.write_bytes(file_content_bytes)`）
  - `blue_print/file_router.py:790-801, 812-814, 826-831`（将原始 `bytes` 传入 `BackgroundTasks` / 生成器 / `run_pipeline`）
  - `service/pipeline_service.py:930, 1431`（重试 `parsing` 整文件 `read_bytes`，即使可能直接续接远端 `mineru_task_id`）
  - `service/mineru_client.py:182, 211`（`httpx` 传 `bytes` 不做 base64 也不做二次拷贝，但一次性 `yield` 整块内存且栈帧在轮询期持续持有引用）
- **根因与触发条件**
  - 入口无流式落盘与网关请求体限制，任何大文件都会被全量读入堆内存后再校验大小；写盘失败仅打警告仍继续受理；一旦 `global_pipeline=4` 满载，后续排队文件的原始 `bytes` 全都钉死在 `BackgroundTasks` 参数中，且已进入管线的文件也会把 `bytes` 一直留到第 6 阶段 `analyzing` 结束。
- **影响面与实证依据**
  - **已复现 `E05`**：12 份各 2 MiB 文件（4 执行、8 等待）同时保留 12 份独立字节对象共 24 MiB（等待占 16 MiB）。按 20 个 200 MiB 文件排队估算即常驻 **≥4 GiB RAM**，叠加 500 MiB 主线程同步 `write_bytes` 会冻住单 worker 数秒（触发 5s `/health` 失败）并占住 DB 连接。
  - **已复现 `E19`**：超限 1 字节上传返回 **HTTP 200** + 业务码 `400`，标准 HTTP 客户端/网关会误判为成功。
- **详细修改优化建议（多方案对比）**
  - **方案 A（短期止血，半天）**
    - **改动点**：
      1. 立即调低 `mineru.max_file_size` 至业务合理值（如 `100–200 MiB`）并在反代层（Nginx `client_max_body_size`）同步拦截。
      2. 超限改返回标准 **HTTP 413 Payload Too Large**。
      3. 在 `file_router.py:749` 写盘改为 `await asyncio.to_thread(pdf_target.write_bytes, ...)` 并移到 DB 事务 `commit` 之前、不占 DB 连接（失败直接 500 拒绝受理，不落库）。
      4. 增加简单排队深度硬上限（`limiter.queued >= MAX_QUEUED` 时立即返 **HTTP 429** + `Retry-After`）。
    - **优点**：改动极小，先挡住 1 GB 恶意/误传与无界排队；**缺点**：仍需在接收阶段短暂持有整份 `bytes`。
  - **方案 B（推荐生产方案：流式分块落盘 + 路径传参 + 总字节预算）**
    - **改动点**：
      1. 分块流式读取 `while chunk := await file.read(1024 * 1024):` 边写临时文件（`uploads/.tmp/{file_id}.part`）边累计字节；超限立刻停止读取、`unlink` 临时文件并返回 **HTTP 413**；校验完成后原子 `os.replace` 为 `uploads/{file_id}.pdf`。
      2. `BackgroundTasks`、`run_pipeline`、`run_pipeline_stream`、`run_from_stage*` **一律只传 `file_id` / `pdf_path`，不再传递 `bytes`**。
      3. `mineru_client` 提交上传改为按文件句柄流式发送（`open(pdf_path, "rb")`）；`retry/parsing` 仅在确认无有效可续接 `mineru_task_id` 且提交时才读取文件。
      4. 受理前联合检查「排队件数、排队总字节数、最老等待时间、磁盘余量」，任一超限返回 **429 / 503**。
    - **优点**：单文件内存占用从 `O(file_size)` 降为恒定 **1 MiB**，即使 100 个大文件排队也几乎不吃内存；**缺点**：需小幅调整 `run_pipeline*` 函数签名（可用兼容参数过渡）。
- **验收标准**：上传超过阈值 1 字节返回 HTTP 413 且内存增长 <5 MiB；20 个 50 MiB 文件同时入队期间，Python RSS 不随等待文件数线性上涨。

---

### `#12` [P1] `[db87fb6 变化 / 延续 P1-2]` `request_mode=async` 仍全程嵌套持有双闸门，跨解析器队头阻塞未解除

- **精确代码定位**
  - `service/pipeline_gate.py:36-79`（`pipeline_slot` 全程持有 `global_pipeline=4`）
  - `service/parse_service.py:213-241`（`is_mineru_async` 分支仍用 `async with limiter.context(...)` 包裹整个 `parse_pdf` 的 `probe → submit → poll → sleep → fetch_result`）
  - `blue_print/file_router.py:570, 610, 824, 1078, 1099, 1122`
- **根因与触发条件**
  - `db87fb6` 仅把「单次长 HTTP 请求」替换为「提交 + 短轮询」，**但没有把「远端异步等待期」从 `global_pipeline` 和 `mineru_parse` 令牌中释放出来**。只要 4 个 MinerU 文件同时进入管线，1 个在远端执行/轮询、3 个已占死剩余 3 个 `global_pipeline` 槽位干等在 `mineru_parse(1)` 门外。
- **影响面与实证依据**
  - **已复现 `E06`（sync）与 `N03`（async）**：`N03` 中设 `global_pipeline=2, mineru.queue_width=1, pymupdf_queue_width=4`，两个异步 MinerU 任务进入轮询等待后，`global_pipeline` 满载 `[active=2, queued=1]`，`mineru_parse` 为 `[1, 1]`，第 3 个 PyMuPDF 快速任务 `fast_started_while_mineru_polling = false`——空闲的 4 个快速解析槽位和下游 LLM 池全部被饿死。
- **详细修改优化建议（多方案对比）**
  - **方案 A（短期缓解：限制解析器在 `global_pipeline` 中的占比 + 预留快通道）**
    - **改动点**：
      1. 在 `pipeline_gate` 层按解析器/阶段拆分入口配额（例如 4 槽中 MinerU 最多同时占 2 槽，留 2 槽给 PyMuPDF 与后段重试 `extracting`/`analyzing`）。
      2. **更好顺序**：先按目标解析器队列排队（`mineru_parse` / `pymupdf_parse`），真正拿到解析器令牌或无需解析时再获取 `global_pipeline` 下游名额。
    - **优点**：改动小，立刻避免 4 个慢 MinerU 彻底饿死快任务和纯分析重试；**缺点**：`mineru_parse` 内部仍是同步等待远端完成，单机能并发挂在 MinerU 上的任务数仍受 `queue_width` 限制。
  - **方案 B（长期推荐：彻底解耦「异步提交 → 统一轮询 → 推进下游」）**
    - **改动点**：
      1. 将 `parsing` 拆为 `submitting`（占 `mineru_submit` 短槽位，传完文件落库 `mineru_task_id` 后**立刻释放 `global_pipeline`**）→ `remote_parsing`（不占任何管线/解析器槽位，由单个后台协程按 5–10s 批量轮询所有 `remote_parsing` 文件；若 MinerU 支持 Webhook 回调更佳）→ 拉取结果成功后重新入队获取 `global_pipeline` 槽位进入 `tableing` 后续阶段。
      2. `mineru_in_flight` 单独设上限控制远端 GPU 总积压（可显著大于 `global_pipeline`）。
    - **优点**：真正发挥 MinerU 异步模式的吞吐潜力，同时彻底消除 HOL 阻塞与重启丢任务；**缺点**：需重构管线状态机（新增 `remote_parsing` 状态）并兼容同步/流式接口等待语义。
- **验收标准**：4 个慢 MinerU 任务处于轮询期间，新增 PyMuPDF 任务与 `retry/analyzing` 均能立即启动并完成。

---

### `#13` [P1] `[db87fb6 新增]` `_ACTIVE_STATES` 死代码致未知终态空转 25h；`deadline` 未约束提交与下载

- **精确代码定位**
  - `service/mineru_client.py:24-34`（`_ACTIVE_STATES` 定义但**全文件零引用**）
  - `service/mineru_client.py:360-377, 520-532`（仅判 `_COMPLETED_STATES` 和 `_FAILED_STATES`，其余任意字符串或空串均视作“仍在运行”）
  - `service/mineru_client.py:399, 424-429, 434-443, 552-557`（`_submit_async_task` 与 `_fetch_async_result` 未传入/截断 `remaining = deadline - time.monotonic()`）
  - `configs/config.yaml`（`mineru.parse_timeout = 90000`）
- **根因与触发条件**
  1. 若远端 MinerU 版本升级返回未收录终态（如 `"expired"`、`"timeout"`、`"aborted"`、`"rejected"`）或异常返回空 `status`，轮询循环会无限继续直到耗尽 `parse_timeout=90000s`（25 小时，45,000 次 HTTP GET）。
  2. `_submit_async_task` 最坏耗时 `3 × submit_timeout + 3s = 183s`、`_fetch_async_result` 最坏 `3 × result_timeout + 3s = 363s`，均不受 `deadline` 限制；且 `httpx` 单值 `timeout` 只约束单次 socket 操作，慢速滴流响应可无限延长。
- **影响面与实证依据**
  - **已实证 `N02`**：模拟远端返回 `{"task_id": "t1", "status": "expired"}`，客户端持续轮询直至触发 `TimeoutError`。线上配置下会锁死 `mineru_parse(1)` 和 `global_pipeline` 长达 25 小时。
- **详细修改优化建议（多方案对比）**
  - **方案 A（推荐必改：状态白名单 + 墙钟 `timeout_at` + 合理上限）**
    - **改动点**：
      1. 启用 `_ACTIVE_STATES` 白名单；遇到既不在 `_COMPLETED_STATES`、`_FAILED_STATES` 也不在 `_ACTIVE_STATES` 的状态（或空串）时，记录原值并计数，连续 3 次未知状态即抛 `MineruTaskTerminalError`（或明确协议异常）退出。
      2. 将整个 `_parse_pdf_async` 包裹在 Python 3.12 原生 `async with asyncio.timeout_at(deadline):` 中，并将 `remaining` 透传限制 `_submit_async_task` 与 `_fetch_async_result` 的单次超时与重试退避。
      3. `configs/config.yaml` 将 `parse_timeout` 调整为 `1800–3600`；`MineruConfig` 增加合理上限校验（如 `le=14400`）。
    - **优点**：根治未知状态 25h 空转与滴流无限挂起；**缺点**：需先核对目标 MinerU 版本的全部合法状态枚举并补充进 `_ACTIVE_STATES`。
- **验收标准**：远端返回 `"expired"` 或空串时在 3 次轮询内快速失败；总耗时严格不超过 `parse_timeout`（含慢速滴流场景）。

---

### `#14` [P1] `[db87fb6 新增 / 延续]` 结果下载无流式/无大小与 ZIP 炸弹上限、主循环二次解析 JSON、冗余读回 `FileContent`

- **精确代码定位**
  - `service/mineru_client.py:66-70, 97-135, 189, 278`（非 `stream` 下载、`zf.read()` 未校验 `ZipInfo.file_size`、`resp.json()` 后同步 `json.dumps`）
  - `service/pipeline_service.py:41-60, 196, 562, 948, 1439`（主线程二次 `json.loads` 与日志统计 `.encode("utf-8")`）
  - `service/parse_service.py:32-45, 297-302`（另一轮全量 `.encode("utf-8")`）
  - `service/pipeline_service.py:959-961, 1443-1445`（刚 `save_file_content` 完又 `SELECT FileContent` 读回大字段）
  - `utils/page_mapping.py:14, 440, 455`（内部 `json.loads`）
- **根因与触发条件**
  1. 响应嗅探允许触发 ZIP 解压分支（虽已默认传 `response_format_zip="false"`），但 `zf.read()` 未限制解压字节数，高压缩比 ZIP 或恶意响应可致 OOM（**纠偏**：纯内存 `zf.read()` 不落盘，**无 Zip Slip 路径穿越写盘漏洞**）。
  2. 一份 50 MB `middle_json` 在主事件循环内依次经历：`resp.json()` → `json.dumps` → 传给 `build_page_mapping` 二次 `json.loads` → 两轮仅用于日志的 `.encode("utf-8")` → `callback` 序列化，**瞬时内存膨胀至 400–600 MB+** 并冻结主循环数秒至数十秒。
  3. 重试 `parsing` 刚写完 `file_content` 又 `SELECT` 整行拖回内存，纯属浪费。
- **影响面与实证依据**
  - 静态调用链核实；多份大文档并发解析完成回传时易触发 OOM 与 `/health` 超时。
- **详细修改优化建议（多方案对比）**
  - **方案 A（推荐直接落地：流式限长 + 线程卸载 + 消除重复编码与查询）**
    - **改动点**：
      1. 使用 `client.stream("GET", ...)` 校验 `Content-Length` 与累计接收字节（硬上限如 `256 MiB`，可配置），超限立刻断开报错。
      2. ZIP 分支使用 `zf.open(name)` 分块读取并累计校验实际解压字节（防伪造 `file_size` 头的压缩炸弹）。
      3. 将 `_parse_response_payload` 与 `build_page_mapping` 全部放入 `asyncio.to_thread()`；直接保留 `middle_json` dict 传给 `build_page_mapping`（其签名已兼容 `dict`），消除二次 `json.loads`。
      4. 日志大小改用 `len(s)` 估算或仅在 DEBUG 下抽样，删除两轮全量 `.encode("utf-8")`；删除 `pipeline_service.py:959,1443` 冗余 `SELECT FileContent`。
    - **优点**：峰值内存降为原来的 1/3～1/4，事件循环零冻结；**缺点**：需小幅调整 `parse_file` 返回值或内部缓存结构。
  - **方案 B（大结果落盘流式处理）**
    - **改动点**：响应体超过阈值（如 32 MiB）时直接流式落盘到临时文件，在独立进程/线程中按页解析提取后入库并清理临时文件。
    - **优点**：可安全处理数百 MB 超级扫描文档；**缺点**：开发成本更高。
- **验收标准**：模拟返回 300 MB JSON 或 10 KB→500 MB ZIP 炸弹时立刻拦截报错且 RSS 不飙升；解析 50 MB `middle_json` 期间事件循环延迟 `<50ms`。

---

### `#15` [P1] `[db87fb6 新增]` `mineru_task_id` 生命周期与续接边界多处缺陷

- **精确代码定位**
  - `service/parse_service.py:128-149`（在获取 `mineru_parse` **之前**读取 `existing_mineru_task_id`）
  - `service/parse_service.py:205-211`（`_save_mineru_task_id` 无独立会话重试、无 `rollback_if_broken`，`String(128)` 超长会抛 `DataError`）
  - `service/parse_service.py:245-251`（在 `build_page_mapping` 与 `save_file_content` **之前**就清 `mineru_task_id=None`）
  - `service/parse_service.py:262-276`（终态清理未合并进 `mark_file_failed`、未先 `rollback_if_broken`，失败被吞）
  - `service/pipeline_service.py:837-847, 1337-1347`（`retry/parsing` 不清旧 `mineru_task_id`）
  - `service/mineru_client.py:417-432, 509-514`（`probe` 报 `miss` 不先清死 ID；`completed` 后拉结果 404 不自动重提；`401/403` 被归入终态误清有效 ID）
  - `service/pipeline_service.py:107, 132`（`_parse_file_with_stream_progress` 子 Task 共享父 `session`，二次取消时可能与外层 `rollback` 并发访问同一 session）
- **根因与触发条件**
  1. 若 `save_file_content` 因 `max_allowed_packet` 或 MySQL 瞬断失败，此时 `mineru_task_id` 已被提前清空，重试只能浪费远端 GPU 重跑。
  2. 管理员修改 `max_parse_pages`/`backend`/`mineru.base_url` 后调用 `retry/parsing`，仍续接旧 `task_id` 返回旧参数结果（更换 MinerU 服务若 ID 撞号甚至**跨文件串读**）。
  3. 网关鉴权抖动返回 `401/403` 被视为不可续接终态，误清正在远端正常执行的有效 `task_id`。
  4. 任务取消或删除文件时从不向远端发送 cancel 请求，远端 GPU 继续空耗并可能挤爆实际并发。
- **影响面与实证依据**
  - 静态逐行核实（`db87fb6` 新增逻辑）。
- **详细修改优化建议（多方案对比）**
  - **方案 A（推荐直接落地：修复生命周期与原子性）**
    - **改动点**：
      1. 拿到 `mineru_parse` 令牌**之后**再读取 `existing_mineru_task_id` 和当前配置。
      2. `_save_mineru_task_id` 改为使用**独立短会话** + `1/2/4s` 重试，避免与流式外层 session 并发冲突，且校验 `len(task_id) <= 128`。
      3. 将 `mineru_task_id=None` 移至 `save_file_content` 成功提交**之后**；终态失败清理直接通过 `mark_file_failed(..., mineru_task_id=None)` 原子写入。
      4. `401/403` 不清 `mineru_task_id`（`_probe_resume_task` 遇 `401/403` 抛出认证错误而非返回 `miss`）；`probe` 报 `completed` 但紧接着 `GET /result` 返 404 时允许回落重提交 1 次。
      5. `files` 表增加 `mineru_task_fingerprint VARCHAR(64)`（记录 `sha256(base_url, backend, max_parse_pages)`）或提供 `force_reparse=true` 参数，参数变更时自动作废旧 `task_id`；`retry/parsing` 存在可续接 ID 时不强制要求本地原 PDF 存在。
      6. 若远端 MinerU 提供取消接口（如 `DELETE /tasks/{id}`），在取消/删除时尽力异步调用（短超时 2s，失败仅告警）。
    - **优点**：彻底闭合 `mineru_task_id` 全部状态漏洞；**缺点**：需小幅补 1 个指纹列（或暂存于 `input_params`/JSON 字段免 DDL）。
  - **方案 B（最小改动版，暂不加列）**
    - **改动点**：先落地上述第 1、2、3、4、6 点；第 5 点暂改为「仅当未传新 `parser`/未改 `base_url` 时续接，否则 `retry/parsing` 加 `?force_reparse=true` 清空」。
    - **优点**：零 DDL 迁移；**缺点**：改 `backend`/`max_parse_pages` 时仍需调用方显式传 `force_reparse=true`。
- **验收标准**：`save_file_content` 失败后重试可复用原 `mineru_task_id`；`401` 错误不清空数据库 ID；更换 `backend`/`base_url` 后不会复用旧远端任务。

---

### `#16` [P2] `[db87fb6 新增]` 轮询容错窗口仅 ~20s、无抖动、`resp.json()` 零容错、`poll_interval` 缺安全下限与热配置撕裂

- **精确代码定位**
  - `service/mineru_client.py:188, 256, 347-359, 459-519, 580-604`
  - `utils/config.py:88-108`（`poll_interval: float = Field(2.0, gt=0)`，无下限 `ge=0.5` 与跨字段上限校验）
  - `ui/js/settings.js:78`（仅前端限制 `min: 0.5`）
  - `service/mineru_client.py:273, 336, 447`（URL 未对 `task_id` 转义）
  - `service/mineru_client.py:73-94`（未知 JSON 结构静默返回空内容）
- **根因与触发条件**
  1. 线性退避 `min(poll_interval * consecutive_errors, 10.0)` 且无 jitter：连续 5 次 502/ConnectError 仅 `2+4+6+8=20s` 即判失败，MinerU 滚动重启 30–60s 会批量打挂全部在途任务。
  2. `_probe_resume_task` 对瞬断零重试；`service/mineru_client.py:516` 的 `resp.raise_for_status()`（`httpx 0.28.1` 会对 `3xx` 抛 `HTTPStatusError`）与 `resp.json()`（未捕 `JSONDecodeError`）均位于 `try/except` 之外，导致网关偶发 302 重定向或 200 HTML 错页直接炸掉整次轮询而不走瞬断重试。
  3. 后端 `poll_interval` 仅校验 `gt=0`，API 可传入 `1e-6` 触发热循环；未校验 `submit_timeout`/`result_timeout <= parse_timeout`。
  4. `parse_file` 在排队 `mineru_parse` 前固定 `base_url`/`timeout`/`request_mode`，排队后才现读 `poll_interval`/`backend`，热更新时会产生配置快照撕裂。
  5. 默认 `trust_env=True`（`network_mode: host` 下易受宿主机代理变量劫持）；直接调用传入 `submit_timeout=0` 会因 `or` 静默回落 `60`。
- **影响面与实证依据**
  - **已实证 `N02`**：`MineruConfig(poll_interval=1e-6, parse_timeout=10)` 直接校验通过。
- **详细修改优化建议**
  - **方案 A（推荐直接落地）**
    - **改动点**：
      1. 轮询退避改为指数退避（上限 `30–60s`）+ `±25%` 随机 jitter，使默认容错窗口覆盖 2–5 分钟；`429` 尊重 `Retry-After`；将 `JSONDecodeError`/`BadZipFile`/非 2xx 纳入瞬断计数。
      2. `_probe_resume_task` 复用轻量重试（2–3 次）。
      3. `MineruConfig` 改为 `poll_interval: float = Field(2.0, ge=0.5, le=60.0)`、`parse_timeout: le=14400`，并校验 `submit_timeout/poll_timeout/result_timeout <= parse_timeout` 及 `base_url` 为 `http(s)` URL。
      4. `parse_file` 在拿到 `mineru_parse` 令牌**之后**一次性抓取 `cfg = get_config().mineru` 并全量透传；显式设置 `trust_env=False`；使用 `urllib.parse.quote(task_id, safe="")` 拼 URL；无法识别的 JSON 结构直接抛异常而非静默返回空内容。
    - **优点**：消除抖动误杀、微秒热循环与代理劫持风险；**缺点**：无明显缺点。
- **验收标准**：`PATCH /settings/config` 传入 `poll_interval=0.01` 返回 422；模拟远端 60s 502 恢复后异步任务成功完成。

---

### `#17` [P1] `[延续 P1-3 + 深化]` PyMuPDF（`fitz 1.27.2.3`）跨多线程与主线程无锁并发、无超时、4 处缺 `doc.close()`

- **精确代码定位**
  - `service/parse_service.py:190-196`（`pymupdf_queue_width=4` 经 `asyncio.to_thread` 并发执行）
  - `xijuan_agent/tools.py:492-538`（`pdf_reader` 整本 `read_bytes()` + 双次打开 + 无上限 `to_thread`）
  - `service/vl_service/model.py:41-43, 62`、`progressive.py:57-59`、`locate.py:52-164`、`service/extraction_service.py:2976-2978`（直接在主事件循环调用且缺 `try...finally: doc.close()`）
- **根因与触发条件**
  - PyMuPDF 官方明确指出底层 MuPDF C 库**不支持多线程并行调用**（共享全局错误栈/字体缓存/上下文）。当前进程同时存在：`fast_parse` 4 线程 + Agent `pdf_reader` 无上限线程 + VL 抽取主线程，三路无任何互斥地并行调用 `fitz`。
  - `parse_pdf_fast_for_pipeline` 无超时，协程被取消后工作线程仍继续运行，但 `pymupdf_parse` 令牌已释放，实际并发突破上限并耗尽线程池。
  - VL 4 处缺 `with fitz.open(...) as doc:`，遇异常/取消直接泄漏 C 层原生内存句柄。
- **影响面与实证依据**
  - 静态核实 + PyMuPDF 1.27.2 官方 `recipes-multiprocessing` 文档确认：高并发混合调用存在静默解析错乱、内存损坏甚至原生段错误（`SIGSEGV` 直接打崩单 worker 全站）。
- **详细修改优化建议（多方案对比）**
  - **方案 A（短期止血，半天）**
    - **改动点**：
      1. `configs/config.yaml` 将 `pymupdf_queue_width` 降至 `1`。
      2. 封装全局统一 `utils/pdf_runtime.py`，维护唯一一把 `threading.Lock`（或单线程 `ThreadPoolExecutor(max_workers=1)`），让 `fast_parse`、Agent `pdf_reader`、VL 渲染**所有 `fitz` 调用全部串行通过**并移出主事件循环。
      3. 全部 `fitz.open` 强制改为 `with fitz.open(...) as doc:`；Agent `pdf_reader` 直接 `fitz.open(str(source))` 按文件路径单次打开（消除整本 `read_bytes()` 与双次解析）。
    - **优点**：改动小、立刻消除 C 层并发崩溃与主循环阻塞；**缺点**：吞吐为单核串行，不可强杀卡死的畸形 PDF 线程。
  - **方案 B（推荐生产方案：有界 `ProcessPoolExecutor` 进程池隔离）**
    - **改动点**：建立专用 `ProcessPoolExecutor(max_workers=cfg.pymupdf_queue_width, max_tasks_per_child=50)`，只传递 `(pdf_path, page_range, render_params)`；每子进程独立打开文档；配合任务级超时（超时回收子进程防畸形 PDF 永久挂死）。
    - **优点**：真正安全多核并行、自带 C 内存定期回收（`max_tasks_per_child`）、单文档 segfault 不拖死主 API 进程；**缺点**：Windows 下需注意 `spawn` 启动开销（须保持常驻池并避开顶层副作用导入）。
- **验收标准**：并发压测 `fast_parse` + VL 抽取 + Agent `pdf_reader` 无崩溃/异常；异常取消后句柄/RSS 无持续增长。

---

### `#18` [P2] `[本次新发现]` `fast_parse_service` 门控不回退、解码无用图片、丢弃 `page_mapping` 重算与畸形 `MediaBox`

- **精确代码定位**
  - `service/fast_parse_service.py:112, 700-702` & `service/parse_service.py:197-203`（`fallback_mineru` 仅打 warning 不回退，仍解析全页）
  - `service/fast_parse_service.py:302, 746-748`（`page.get_text("dict")` 未清 `TEXT_PRESERVE_IMAGES`）
  - `service/fast_parse_service.py:223, 243, 346-351`（`occ = [0] * width` 与 `occupied` 二维数组未限制畸形宽度/行列数；逐格 `get_text`）
  - `service/fast_parse_service.py:952-1022, 1134`（`include_preview_extras=False` 仍建 `pages_view` 与 `page_mapping` 后丢弃，下游重算）
- **根因与触发条件**
  - 扫描件/复杂表触发门控后仍跑完所有页却静默产空/低质结果；`get_text("dict")` 默认解码并拷贝 PDF 中全部嵌入图片字节后再跳过；`MediaBox` 异常巨大的 PDF 会一次性分配巨型 `occ` 列表触发 OOM。
- **影响面与实证依据**
  - 静态逐行核实。
- **详细修改优化建议**
  - **方案 A（推荐优化）**
    - **改动点**：明确 `fallback_mineru` 语义（配置允许时自动切 MinerU，或早退返回明确失败/告警，不浪费 CPU 跑完全页）；`get_text("dict", flags=fitz.TEXTFLAGS_DICT & ~fitz.TEXT_PRESERVE_IMAGES)`；`include_preview_extras=False` 跳过 `pages_view` 并将已构建的 `page_mapping` 透传复用给 `pipeline_service`；对 `MediaBox` 宽度、`n_rows * n_cols` 加安全上限（超限降级或拒解析）。
    - **优点**：显著降低快速解析 CPU/内存开销，避免畸形 PDF 炸内存；**缺点**：若自动回退 MinerU 需注意配额与费用语义提示。
- **验收标准**：带大图 PDF 的快速解析峰值内存显著下降；`fast_parse` 产出的 `page_mapping` 不被 `pipeline_service` 重算第二次。

---

## 第 4 章：认证鉴权、并发原语、热配置与日志基础设施（`#19` – `#26`）

---

### `#19` [P0] `[本次新发现]` `SettingsAuthService.authenticate()` 在全局 `threading.RLock` 内同步跑 Argon2id，冻结全站事件循环

- **精确代码定位**
  - `service/settings_auth_service.py:60`（`self._lock = threading.RLock()`）
  - `service/settings_auth_service.py:94-108`（`authenticate()` 持锁调用 `PasswordHasher().verify(encoded, supplied)`）
  - `service/settings_auth_service.py:135-143`（`validate()` 获取同一把 `self._lock`）
  - `utils/auth_middleware.py:173`（纯 `async` 中间件在主事件循环同步调用 `self.auth.validate(...)`）
  - `blue_print/settings_router.py:132`（`def login(...)` 运行在 AnyIO 默认 40 线程池）
- **根因与触发条件**
  - `argon2-cffi` 默认构造参数为 `Argon2id(time_cost=3, memory_cost=65536 KiB = 64 MiB, parallelism=4)`。工作线程处理 `POST /auth/login`（即使密码错误）会在**持有全局 `self._lock` 期间**执行约 73ms（容器限核下可达 150–500ms）的 CPU/内存密集型哈希验证。
  - 与此同时，**所有携带 Cookie 的 HTTP 请求**（UI、轮询、SSE、静态资源、甚至 `/health`）都会在主事件循环线程上进入 `AuthMiddleware:173` 同步争抢同一把 `self._lock`。
- **影响面与实证依据**
  - **已实证 `N01`**：并发启动 1 次错密码登录，主事件循环中 `auth.validate(token)` 被硬生生阻塞 **72.9 ms**。高并发登录或恶意爆破（分散 IP 绕过单 IP 5 次锁定）会：1）连续冻结单进程事件循环致全站假死；2）占满 AnyIO 默认 40 线程池，顺带饿死 `asyncio.to_thread` 与同步路由。
- **详细修改优化建议（多方案对比）**
  - **方案 A（推荐直接落地：移出锁 + 独立并发上限）**
    - **改动点**：
      1. `authenticate()` 拆为三段：① 短持锁做限速检查并读取 `(encoded, expected, expected_user)` 快照后**立刻释放锁**；② 锁外通过独立有界信号量（如最多 4 并发，防止 40 × 64 MiB = 2.5 GiB 内存尖峰）执行 `PasswordHasher().verify()`；③ 验证完成后再短持锁更新失败计数或签发会话。
      2. `login` 路由改为 `async def`，内部经独立 `asyncio.Semaphore(4)` + `asyncio.to_thread`（或专用 `ThreadPoolExecutor(max_workers=2)`）执行哈希校验，彻底隔离全局 AnyIO 线程池。
      3. 若需要防多 IP 爆破，可叠加轻量级全局登录令牌桶。
    - **优点**：`validate()` 耗时回归微秒级，登录与正常请求彻底解耦，内存峰值封顶 256 MiB；**缺点**：并发登录超过 4 路时会排队等待或快拒（429）。
  - **方案 B（独立只读/无锁会话快照）**
    - **改动点**：在方案 A 基础上，`_sessions` 仅存不可变元组，读路径无锁查 dict 并在命中时判过期，彻底消除 `validate()` 的锁竞争。
    - **优点**：读性能极致；**缺点**：CPython 外实现移植性较弱，建议仍保留方案 A 的微秒级短锁。
- **验收标准**：同时发起 20 路错密码登录时，主事件循环 `/health` 与带 Cookie 的 `/file/processing` 延迟波动 `<10ms`，RSS 增长 `<300 MiB`。

---

### `#20` [P0] `[本次新发现]` `ObservableLimiter` 无强引用 `create_task(_wake_waiters)` GC 丢唤醒死锁 + `notify_all` 惊群

- **精确代码定位**
  - `utils/concurrency.py:170`（`set_limit()` 中 `loop.create_task(self._wake_waiters())`）
  - `utils/concurrency.py:172-174`（`_wake_waiters()` 内调用 `self._condition.notify_all()`）
  - `utils/concurrency.py:190-191`（`while self._active >= self._limit: await self._condition.wait()`）
  - `utils/concurrency.py:235, 247`（`release()` 锁外 `_active -= 1`，再无强引用 `loop.create_task(self._wake_waiters())`）
- **根因与触发条件**
  1. **永久丢唤醒死锁**：Python 3.12 的 event loop 对 `create_task()` 返回的 Task 仅保留**弱引用**。在大文档解析、向量加载、批量分析等高频对象分配触发 GC 时，尚未执行的 `_wake_waiters` Task 可被回收，导致 `notify_all()` 永不调用，排队协程永久挂死。
  2. **$O(N^2)$ 惊群效应**：每释放 1 个许可都 `notify_all()` 唤醒全部 $N$ 个等待者争抢 1 个槽位，其余 $N-1$ 个重新挂起；缩容时 `set_limit()` 亦做无意义全员唤醒。叠加 `E09`（500 规则任务排队）时事件循环 CPU 严重空转。
  3. **不公平插队**：`release()` 同步递减 `_active` 后延迟到下一 tick 才唤醒，新到达的 `acquire()` 可在此窗口直接插队抢走槽位，造成早期任务饥饿。
- **影响面与实证依据**
  - 静态逐行核实（与 Python 官方 `asyncio.create_task` 文档警示一致）；属于高负载偶发、极难复现但一旦触发即永久卡死管线/LLM 池的致命隐患。
- **详细修改优化建议（多方案对比）**
  - **方案 A（最小补丁，10 分钟）**
    - **改动点**：在 `ObservableLimiter` 上维护 `self._pending_wake_tasks: set[asyncio.Task]`，保存强引用并在 `done_callback` 中 `discard`；`_wake_waiters` 改用 `self._condition.notify(max(1, self._limit - self._active))`。
    - **优点**：改动极小，立刻修掉 GC 丢唤醒与大部分惊群；**缺点**：仍有 `create_task` 调度延迟与插队窗口。
  - **方案 B（推荐生产方案：`collections.deque[asyncio.Future]` 严格 FIFO 直转交）**
    - **改动点**：参考标准库 `asyncio.Semaphore` 重写核心等待逻辑：
      - 维护 `self._waiters: deque[asyncio.Future]`；
      - `acquire()` 在 `self._active < self._limit and not self._waiters` 时直接 `_active += 1` 立刻返回；否则压入 `Future` 并 `await`（`except BaseException` 若 `fut.done() and not fut.cancelled()` 则说明已收到转交许可，须立刻转交给下一个未取消 waiter 防丢许可）；
      - 同步 `release()` 中直接弹出第一个未完成 waiter 并 `fut.set_result(None)`（**保持 `_active` 不变，防插队、零 `create_task`、$O(1)$ 单点唤醒**）；无 waiter 才 `_active -= 1`；
      - `set_limit(new_limit)` 仅在扩容时循环转交 `max(0, new_limit - self._active)` 个 waiter，缩容不唤醒。
    - **优点**：彻底根治丢唤醒、惊群与插队饥饿，同步路径性能大幅提升；**缺点**：需补充针对取消转交与动态扩缩容的单元测试。
- **验收标准**：500 协程排队压测 + 强制高频 `gc.collect()` 100 轮，无一挂死、严格 FIFO 唤醒、CPU 开销明显下降。

---

### `#21` [P1] `[本次新发现]` `AuthMiddleware` 公开路径无条件验会话、`validate()` 全表扫、`_failures` 全局拒登 DoS 与逐请求重解析 CIDR

- **精确代码定位**
  - `utils/auth_middleware.py:30-32`（`in_networks` 逐请求 `ipaddress.ip_network(net)`）
  - `utils/auth_middleware.py:115-118`（$O(K)$ 遍历 `api_keys`）
  - `utils/auth_middleware.py:173`（在 `if not public:` **之前**无条件调用 `self.auth.validate(...)`）
  - `utils/auth_middleware.py:182-187`（API Key 命中后未短路仍查白名单，且 `client_ip(request)` 调用 2 次）
  - `service/settings_auth_service.py:66-76, 90-92, 135-143`（`_cleanup_sessions` 全表遍历、`_credential_fingerprint` 每次重算、`_failures` 满 4096 全局拒登）
- **根因与触发条件**
  1. 浏览器请求 `/ui/js/*`、`/ui/css/*`、`/health` 等公开静态资源也会带 Cookie，全部进入 `_lock` 全表扫描 `_sessions` 并重复 `repr` + SHA256 计算凭证指纹。
  2. `_failures` 字典上限 4096；攻击者用 4096 个不同 IP（或伪造来源经可信代理）各输错 1 次密码，5 分钟内**全站所有新 IP 的合法管理员均在第 76 行被直接 429 拒登**。
  3. 满配 200 条 CIDR 白名单 + 50 条可信代理时，每次请求实测消耗 **~0.65 ms** 纯事件循环 CPU，即便已通过 `Bearer` API Key 认证也不短路跳过。
- **影响面与实证依据**
  - 静态核实 + 微基准实测（200 条 CIDR 实时解析 ~0.65ms/次；与 `#24` `/log/stream` 逐行鉴权叠加时被放大成百上千倍）。
- **详细修改优化建议**
  - **方案 A（推荐直接落地）**
    - **改动点**：
      1. 将 `self.auth.validate(...)` 移入 `if not public:` 分支内（`/auth/session` 按需单独调用）。
      2. `validate()` 改为惰性清理（仅检查命中 token 是否过期，全量清理移到 `authenticate()` 或每 60s 一次）；缓存 `_credential_fingerprint`（依赖配置版本号或元组引用比较）。
      3. `_failures` 满额时按 `last_failed_at` **LRU 淘汰最旧的未锁定条目**，不再拒绝新 IP 合法登录。
      4. `AccessControlConfig` 加载/热更时预编译 `trusted_proxies`/`ip_allowlist` 为不可变 `tuple[IPv4Network|IPv6Network, ...]`，并为 `api_keys` 建 `dict[key_hash, entry]` 索引（查找后再用 `secrets.compare_digest` 复核）。
      5. `AuthMiddleware:182-187` 改为短路：先判 `api_key_identity`，失败后再调 **1 次** `ip = client_ip(request)` 查白名单。
    - **优点**：公开资源零锁零开销，受保护接口鉴权耗时降一个数量级，消除全局登录 DoS；**缺点**：无明显缺点。
- **验收标准**：向 `_failures` 注入 4096 条不同 IP 失败记录后，新 IP 正确密码仍可正常登录；静态资源请求不进入 `SettingsAuthService._lock`。

---

### `#22` [P1] `[本次新发现]` `settings_router` 主线程抢跨线程 `RLock` 做 YAML/`fsync`；Windows `os.replace` 无重试

- **精确代码定位**
  - `blue_print/settings_router.py:170-202`（`async def read_config` / `async def update_config`）
  - `service/settings_service.py:175, 228-230, 285-344`（`_write_lock = RLock()`、`ruamel.yaml`、`validate_encoding`、`os.fsync`、`os.replace`）
  - `blue_print/access_control_router.py:57-96`（同步 `def` 路由在线程池共用同一把 `_write_lock`）
- **根因与触发条件**
  1. `GET/PATCH /settings/config` 声明为 `async def`，在主事件循环直接抢占与线程池共享的 `_write_lock`，并同步做磁盘读、YAML 序列化、`tiktoken` 校验（首次切编码会同步读词表算 SHA256）、`fsync` 和 `os.replace`。当 `/settings/access` 正在线程池持锁写盘时，主事件循环会被同步卡死。
  2. Windows 下杀软/外部读句柄占用 `config.yaml` 或刚写入的临时文件时，`os.replace()` 会直接抛 `PermissionError (WinError 5/32)` 导致 500。
- **影响面与实证依据**
  - 静态核实；慢盘、频繁刷新 API Key/设置或 Windows 实时扫描环境下会冻结全站或配置保存失败。
- **详细修改优化建议**
  - **方案 A（推荐直接落地，配合 `#23`）**
    - **改动点**：
      1. `read_config`/`update_config` 保持 `async def`，将磁盘读、YAML 校验、写盘、`fsync`、`os.replace` 全部包进 `await asyncio.to_thread(...)`；**返回主事件循环后**再调用 `replace_limiters(limits)`（绝不在工作线程调用 `replace_limiters`，防止触发 `#23`）。
      2. `_write_atomic` 对 `os.replace` 增加针对 `PermissionError` 的 3–5 次短退避重试（20ms/50ms/100ms）。
    - **优点**：事件循环零阻塞、Windows 原子替换更稳、限流器热更始终在主循环生效；**缺点**：需拆开 `SettingsService.update_config` 的落盘与 `replace_limiters` 步骤。
- **验收标准**：模拟磁盘 `fsync` 延迟 500ms 时并发调用 `PATCH /settings/config`，`/health` 延迟 `<10ms` 且新并发限额生效。

---

### `#23` [P1] `[本次新发现]` `replace_limiters` 跨线程静默失效与僵尸池；`_task_limiters` 缺引用计数

- **精确代码定位**
  - `utils/concurrency.py:300-330`（`register_task_limiter`、`unregister_task_limiter`）
  - `utils/concurrency.py:375-391`（`replace_limiters`）
  - `service/settings_service.py:338-342`（将含 4 个 `task_*` 键的全量 `concurrency.model_dump()` 传入 `replace_limiters`）
  - `service/access_control_service.py:39`（由同步线程池路由调用 `replace_limiters`）
  - `service/extraction_service.py:3683, 3735, 3816, 3973`、`service/table_service.py:195, 256`、`service/analysis_service.py:180, 217`、`utils/llm_client.py:399, 483`
- **根因与触发条件**
  1. `replace_limiters()` 在工作线程中调用 `asyncio.get_running_loop()` 抛 `RuntimeError` 后**静默 `return`**，导致并发上限热更新无声失效（监控面板却读配置显示新上限）。
  2. `settings_service.py:338` 把 `task_table_validation`、`task_extraction`、`task_file_analysis`、`task_embedding` 4 个局部池键传入 `replace_limiters`，将其错塞进全局 `_limiters` 成为永远 `active=0` 的僵尸池，却**不更新**运行中的 `_task_limiters` 实例。
  3. `_task_limiters` 仅以 `(loop_id, pool_name, file_id)` 为键且**无引用计数**。同文件并发执行两个流程（如正式管线 + `re_extract=True` 规则调试），先结束者直接 `pop` 掉注册表条目，导致监控失明与后续并发新建独立 limiter 突破单文件上限；此外 `_run_field_group`（`:3735`）封装了会注册 limiter 的生成器但本身无 `finally: unregister`。
- **影响面与实证依据**
  - **已实证 `N04`**：在工作线程调 `replace_limiters({'global_llm': 99})` 后仍保持 `16`；主循环调 `replace_limiters({'global_llm': 12, 'task_extraction': 2})` 后，活跃 `task_limiter.limit` 仍为 `4`，且 `zombie_task_in_global = true`。
- **详细修改优化建议**
  - **方案 A（推荐直接落地）**
    - **改动点**：
      1. `replace_limiters()` 明确区分全局池与 `TASK_POOL_NAMES = {"task_table_validation", "task_extraction", "task_file_analysis", "task_embedding"}`：对 `task_*` 键只遍历更新 `_task_limiters` 中匹配 `pool_name` 的活跃实例，绝不写入 `_limiters`。
      2. 启动时记录主事件循环引用（或在 async 路由回到主循环后调用，见 `#22`）；跨线程调用改为 `loop.call_soon_threadsafe(...)` 而非静默跳过。
      3. `_task_limiters` 条目增加引用计数（提供 `task_limiter_scope` 上下文管理器），仅当 `ref_count == 0 and active == 0 and queued == 0` 时移除；调试 `re_extract=True` 使用独立 `instance_id` 前缀（如 `f"debug:{file_id}:{uuid}"`）。
    - **优点**：热更新准确生效、无僵尸池、无并发注销竞态；**缺点**：无明显缺点。
- **验收标准**：`N04` 用例下 `zombie_task_in_global=false`、活跃 `task_limiter.limit` 同步更新为 `2`；同文件管线与调试并发结束其一时监控不断线。

---

### `#24` [P1] `[本次新发现]` `loguru` 同步写盘/午夜 ZIP 阻塞与 Windows 句柄冲突；`/log/*` 从头全扫且逐行鉴权

- **精确代码定位**
  - `logs/__init__.py:53-68, 115-132`（两个 `logger.add` 均未设 `enqueue=True`；`level="DEBUG"`、`rotation="00:00"`、`compression="zip"`、**无单文件大小上限**）
  - `blue_print/log_router.py:129-137`（`_tail_lines` 从第 0 字节顺序读全文件）
  - `blue_print/log_router.py:141-266`（同步 `glob`/`stat`/`open`/`readline`；无最大订阅数；`yield` 挂起持句柄；`:223, 250` **每行日志调用 1 次 `session_valid()`**）
- **根因与触发条件**
  1. 高并发 DEBUG 日志同步写 stderr 与磁盘；跨天 00:00 首条日志触发时，主事件循环同步 ZIP 压缩可能达数百 MB~GB 的前日日志，直接冻住服务数秒至数十秒。
  2. Windows 下 00:00 轮转/压缩撞上 `/log/stream` 或 `/log/recent` 正在打开的文件，触发 `WinError 32` 权限冲突。
  3. `/log/recent` 与 `/log/stream` 建连均在主线程从头读完整个无大小上限的日志文件；突发日志下慢 SSE 客户端挂起在 `yield` 时持续占住文件句柄；无最大并发订阅上限；且每推送 1 行日志就跑 1 次完整 `session_valid()`（触发 SHA256 或 200 条 CIDR 实时解析）。
  4. 小竞态：先 `_tail_lines` 再 `position = path.stat().st_size`，两步间新写入日志会丢失。
- **影响面与实证依据**
  - 静态核实；高并发日志爆发期 + 多人开日志页时，CPU 与磁盘 I/O 成倍放大并冻结主循环。
- **详细修改优化建议（多方案对比）**
  - **方案 A（推荐直接落地）**
    - **改动点**：
      1. `logs/__init__.py` 对文件与控制台 sink 开启 `enqueue=True`（并在 `app.py` `lifespan finally` 中调用 `logger.complete()` 刷盘）；轮转策略改为 `rotation="50 MB"` 或 `"00:00"` 与大小双限（可用自定义 `rotation` 函数）；生产建议文件日志可配置降为 `INFO`。
      2. `_tail_lines` 改为从文件尾按 64 KB 块倒序 `seek` 读取；返回 `(lines, end_offset)` 消除竞态；所有磁盘 I/O 放进 `asyncio.to_thread()`。
      3. `stream_logs` 单批读出若干行并关闭文件句柄后再 `yield`；`session_valid()` 降频为按时间节流（如每 1–2s 检查 1 次而非每行）；限制 `/log/stream` 最大并发订阅者数（如 20，超限返 429）。
    - **优点**：彻底解决主循环写盘阻塞、午夜冻住与逐行鉴权 CPU 放大；**缺点**：`enqueue=True` 在极端 `SIGKILL` 下可能丢失最后数毫秒内存队列日志（可配合 `#10` 优雅停机规避）。
  - **方案 B（单读盘扇出广播 + 外部日志采集）**
    - **改动点**：服务端只启动 1 个增量 tail 协程，向各订阅者的有界 `asyncio.Queue(maxsize=500)` 扇出（慢客户端丢旧行并提示 `dropped`）；生产容器直接输出 JSON 日志到 stdout 交给 Loki/ELK 采集检索，应用内仅保留轻量最近缓冲。
    - **优点**：无论多少查看者都只有 1 份读盘开销；**缺点**：需外部日志基础设施。
- **验收标准**：对 500 MB 日志文件调用 `/log/recent?lines=200` 响应 `<50ms` 且主循环不阻塞；10 万行突发日志期间 `/log/stream` 仅按 1–2s 周期执行鉴权。

---

### `#25` [P1] `[本次新发现]` `resolve_model_config` 异源泄 `api_key` 与 `model_probe_service` SSRF/绕限流

- **精确代码定位**
  - `utils/model_config.py:134-144`（`resolve_model_config` 未校验 `same_endpoint_origin`）
  - `service/model_probe_service.py:63-70, 269, 408`（`_validate_http_url` 未禁内网/云元数据 IP；每次新建 `AsyncClient`；无并发/频控/响应体上限）
  - `blue_print/settings_router.py:205-254`（允许任意 API Key / IP 白名单访问探测端点）
- **根因与触发条件**
  1. 与 `utils/config.py:400-405`（已校验 `same_endpoint_origin`）不同，`resolve_model_config()` 允许请求级 `model_config` 仅覆盖 `base_url` 而不传 `api_key`，合并后仍保留服务端配置的 `api_key` 发往异源地址，导致服务端密钥泄露。
  2. `model_probe_service` 仅校验 `http/https` + `netloc`，任何持业务 API Key 或白名单 IP 的客户端均可向 `127.0.0.1`、`169.254.169.254`、内网 MySQL/Milvus/MinerU 发起请求并回显最多 300 字符响应体（SSRF），且绕过全部限流器、每次新建客户端且无响应体上限。
- **影响面与实证依据**
  - **已实证 `N12`**：传入 `{'extraction': {'base_url': 'https://attacker.evil/v1'}}`（不传 `api_key`），`resolve_model_config()` 返回对象仍携带服务端真实密钥（`leaked_api_key_cross_origin: true`）。
- **详细修改优化建议**
  - **方案 A（推荐直接落地）**
    - **改动点**：
      1. `utils/model_config.py:141-144`：当 `fields` 含 `base_url` 且不含 `api_key`，同时 `not same_endpoint_origin(fields["base_url"], original.base_url)` 时，**清空有效 `api_key`**（或直接拒绝 400）。
      2. `model_probe_service` 增加独立信号量（如并发 4）+ 每分钟频控、复用到外部共享 `AsyncClient`、流式读取限制响应体 `<= 2 MiB`。
      3. 增加 SSRF 出口校验：默认拒绝云元数据（`169.254.0.0/16`）与链路本地地址；对私有/回环 IP 若业务需连内网私有大模型，提供显式 `settings.probe_allow_private_hosts` 白名单配置，并将 `/settings/models/*` 收紧为仅管理员会话可调用（或仅允许探测已配置的同源主机）。
    - **优点**：消除密钥外泄与 SSRF 内网探测面，防止探测接口耗尽端口/内存；**缺点**：若调用方依赖 API Key 自动调用探测或覆盖私有异源地址需先确认兼容。
- **验收标准**：`N12` 中异源覆盖 `base_url` 不再携带服务端 `api_key`；探测 `169.254.169.254` 被 400/403 拒绝。

---

### `#26` [P1] `[本次新发现]` 全局缺请求体上限（413）与分层限流中间件；`api_reference` 无缓存读盘与监控重复快照

- **精确代码定位**
  - `app.py:70-74`（仅挂载 `AuthMiddleware`）
  - `blue_print/api_reference_router.py:18-33`（每次请求同步 `read_text` 503 KB `docs/API_FULL_REFERENCE.md`）
  - `utils/concurrency.py:340, 350` & `service/runtime_monitor_service.py:74, 171-213, 278-297`（每秒重复算 2 次无用的 `task_pools` 快照；每次 GET `/runtime/concurrency` 不复用缓存且重算 1800 点 `history_payload`）
- **根因与触发条件**
  - 除 `/auth/login` 限速与上传后验外，全站所有 JSON 接口（`/analysis/run`、`/doctype/import`、`/extraction/test`、`/search` 等）均无请求体字节上限（数百 MB JSON 直接撑爆内存与日志落库）与调用速率限制。
  - 503 KB 文档无缓存且被 `no-store` 禁止浏览器缓存；运行台每秒及每次轮询都做冗余快照排序计算。
- **影响面与实证依据**
  - 静态核实（`docs/API_FULL_REFERENCE.md` 实测 `503,063` 字节）。
- **详细修改优化建议**
  - **方案 A（反代层 + 应用层双保险，推荐）**
    - **改动点**：
      1. 在 Nginx/Caddy 反代层按路由限制 `client_max_body_size` 与 `limit_req`；应用层新增轻量纯 ASGI `RequestBodyLimitMiddleware`（非上传路由默认 10 MiB，流式计数兼容 chunked，超限立即 413）。
      2. 增加按 `auth_identity` 分层的令牌桶限流（对 `/file/stats`、`/search`、`/extraction/test*`、`/analysis/test*`、`/log/stream`、`/settings/models/*` 设更严配额，超限返 429）。
      3. `api_reference_router` 按 `(mtime_ns, size)` 缓存已构建响应 dict/bytes，变更时在 `to_thread` 重载。
      4. `runtime_snapshot(include_task_pools=False)` 去掉 `_task_pool_snapshot` 重复调用；`runtime_monitor_service` 缓存每秒生成的最新快照与各窗口 payload 供 GET 复用，且 `limit` 直接读 `limiter.snapshot()["limit"]`。
    - **优点**：入口抗突发能力大幅提升，彻底消除无意义重复读盘与排序开销；**缺点**：限流阈值需结合实际业务峰值调优。
- **验收标准**：向 JSON 接口发送 20 MiB 请求体立刻返回 HTTP 413 且内存不剧增；连续 100 次请求 `/api-reference` 无磁盘重读。

---

## 第 5 章：外部客户端、公网 Milvus、向量检索与回调（`#27` – `#35`）

---

### `#27` [P0] `[本次新发现]` `pymilvus` 全链路缺 `timeout`/keepalive、单例无锁、`ensure_collection` 每次控制面 RPC、裸建连接

- **精确代码定位**
  - `utils/milvus_client.py:176`（`connections.connect`）、`:195`（`has_collection`）、`:196/210/223`（`Collection`/`load`）、`:221`（`create_index`）、`:253`（`insert`）、`:261`（`flush`）、`:295`（`search`）、`:329`（`search_iterator`）、`:392`（`delete`）
  - `utils/milvus_client.py:178-224, 396-413`（`get_milvus_client()` 无锁；`ensure_collection()` 未判 `self._collection is not None`）
  - `service/file_vector_index.py:153-154`（`query_iterator` 无 `timeout`，且每次调用 `ensure_collection()`）
  - `service/search_service.py:44-46`、`service/pipeline_service.py:833-834, 1333-1334`、`blue_print/doctype_router.py:541-542`（多处裸建 `MilvusClient().connect()` 篡改全局 `alias="default"`）
- **根因与触发条件**
  - **部署背景**：当前 `configs/config.yaml` 中 Milvus 位于**公网远端**，RTT 与抖动显著高于局域网。
  - 全部 `pymilvus` 调用均未传 `timeout` 也未配 gRPC keepalive；遇公网丢包、防火墙静默断链（TCP 半开）或远端重启时，调用会**永久挂死**（在主循环则冻死全站，在线程则逐步耗尽线程池）。
  - `get_milvus_client()` 无双检锁，并发冷启动重复建连建索引；`ensure_collection()` 每次必发 `has_collection`/`describe`/`load`/`get_loading_progress` 公网控制面 RPC；多处绕过单例覆盖全局 `alias="default"` 连接，可打断其他并发 RPC/迭代器。
- **影响面与实证依据**
  - 静态逐行核实（公网远端 Milvus 高风险放大）。
- **详细修改优化建议**
  - **方案 A（推荐必改）**
    - **改动点**：
      1. `MilvusConfig` 增加分级超时（`connect_timeout=10`, `rpc_timeout=30`, `insert_timeout=60`, `flush_timeout=60`, `iterator_timeout=30`）与 gRPC keepalive（`keep_alive_time_ms`、`keep_alive_timeout_ms`）。
      2. **所有** pymilvus 调用强制传 `timeout=...`；外层协程配合 `asyncio.wait_for` 兜底（但须以 pymilvus 自身 timeout 为第一防线，因被挂死线程不可强杀）。
      3. `get_milvus_client()` 与 `ensure_collection()` 加 `threading.Lock` 与双检缓存（仅在 `self._collection is None` 或显式 `force_refresh=True` 时走远端检查）。
      4. 全仓清理裸 `MilvusClient().connect()`，统一复用单例；连接异常时自动按需重建一次并带锁保护。
    - **优点**：消除公网半开永久挂死、多余控制面 RTT 与连接篡改竞态；**缺点**：远端重建集合时需支持 `force_refresh` 失效缓存。
- **验收标准**：通过本地黑洞/代理模拟 Milvus 丢包挂起，所有 RPC 在配置超时内报错返回且不拖死事件循环或耗尽线程池。

---

### `#28` [P0] `[延续 P1-5 + 深化]` 同步 Milvus gRPC 阻塞主循环、`insert` 强 `flush()` 风暴与多批写入失败脏向量

- **精确代码定位**
  - `service/embedding_service.py:99`（`submit_to_milvus` 主循环同步 `insert` + `flush`）
  - `service/search_service.py:44-53`（`/search` 主循环同步 `connect`/`ensure_collection`/`search`）
  - `service/pipeline_service.py:833-874, 1333-1377`（`run_from_stage*` 即使只重试 `extracting`/`analyzing` 也先同步连 Milvus）
  - `blue_print/doctype_router.py:541-545`（主循环串行逐个 `delete_by_file_id`）
  - `service/extraction_service.py:1998`（冷启动首次同步 `get_milvus_client()`）
  - `utils/milvus_client.py:240-262`（多批 `insert` 末尾强制 `collection.flush()`，失败无回滚）
- **根因与触发条件**
  - 上述 5 条链路均直接在 asyncio 主事件循环线程同步执行公网 Milvus gRPC。20,000 × 4096 维向量约切 11 批 × 32 MiB，公网串行 `insert` + `flush()` 可冻结事件循环数秒至数分钟；且每次 `insert` 后强 `flush()` 在并发写入时会产生大量小 segment，诱发 Milvus 服务端 Compaction 风暴。
  - 若第 $K$ 批 `insert` 超时/失败，前 $K-1$ 批已写入且未清理，MySQL 仅标 `embedding_failed`，留下残缺孤儿向量。
- **影响面与实证依据**
  - **已复现 `E12`**：注入 150ms 同步 `insert`，10ms 定时器延迟至 **150.9 ms** 才执行；**已复现 `E03`**：纯 `analyzing` 重试仍连接 Milvus 1 次。
- **详细修改优化建议（多方案对比）**
  - **方案 A（推荐直接落地）**
    - **改动点**：
      1. 创建专用有界 `ThreadPoolExecutor(max_workers=8, thread_name_prefix="milvus")`（与通用 `to_thread` 线程池隔离），封装异步方法将全部同步 Milvus 调用卸载至此执行。
      2. **移除**每次 `insert()` 末尾的强制 `collection.flush()`（Milvus 2.x growing segment 已可检索，交由服务端自动刷盘，查询用 `consistency_level="Bounded"` 或 `"Session"`）。
      3. `pipeline_service` 仅在 `stage in ("parsing", "tableing", "chunking", "embedding")` 且类型开启向量化时才操作 Milvus。
      4. `submit_to_milvus` 写入前先删同 `file_id` 残余（或第 $K$ 批失败时 `except` 尽力调 `delete_by_file_id` 回滚脏批）；`doctype_router` 改按每批 100 个拼接 `file_id in [...]` 并在提交后后台执行。
    - **优点**：事件循环零阻塞，写入吞吐大幅提升且消除残缺向量；**缺点**：若查询强依赖立即可见需设为 `consistency_level="Session"`。
  - **方案 B（原生 `AsyncMilvusClient` / 独立向量写入 Worker）**
    - **改动点**：评估升级至 `pymilvus` 支持的异步客户端或将向量写入剥离为独立队列消费者。
    - **优点**：进一步降低线程开销与写入并发尖峰；**缺点**：需验证 `pymilvus 2.6.8` 异步接口对 `query_iterator` 等能力的完整度。
- **验收标准**：`submit_to_milvus` 注入 500ms 延迟期间，主循环 10ms 定时器延迟 `<15ms`；纯 `analyzing` 重试对 Milvus 连接调用次数为 `0`；第 3 批 `insert` 失败后该 `file_id` 在 Milvus 中无残缺向量。

---

### `#29` [P0] `[延续 E16 + 重大新发现]` `file_vector_index` 超限拉空 OOM、主循环 `np.array` 冻结 2.75s、无 singleflight

- **精确代码定位**
  - `service/file_vector_index.py:72`（`l2_normalize` 非原地拷贝）
  - `service/file_vector_index.py:109-118`（`select_parent_hits` 在主循环做矩阵乘 + Python `zip`）
  - `service/file_vector_index.py:136-166`（`_drain_iterator` 拉空全部迭代器后才判 `len(rows) > limit`）
  - `service/file_vector_index.py:189, 197-209`（`np.array` + `l2_normalize` 留在事件循环主线程；降级时仍构造 `sub_ids`/`parent_ids` 大元组）
- **根因与触发条件**
  1. **超限先拉空 OOM（`E16`）**：4096 维下 pymilvus 返回 `list[float]` 约 `131 KB/条`。20,000 条单文件瞬时峰值：`rows` **2.62 GB** + `np.array` **327 MB** + 归一化副本 **327 MB** ≈ **3.3 GB**（4 管线并发即 ~13 GB！）；若文件含 10 万子块，会先把 ~13 GB 拖进 Python 堆后再丢弃降级 ANN。
  2. **主循环硬冻结**：`load_file_vector_index` 只把网络拉取放进了 `to_thread`，却把拆箱 8,192 万个 Python float 的 `np.array()` 与 327 MB `l2_normalize()` 留在**事件循环主线程**执行。
  3. **无 singleflight 惊群**：多用户 Agent 对话或高频调试并发查同一份大文件时，每请求都从公网 Milvus 独立拉取 ~327 MB 浮点数据。
- **影响面与实证依据**
  - **已复现 `E16`**：限制 3 行时仍实际拉取全部 10 行后才降级。
  - **已实证 `N11`**：仅 **4,000 × 4096 行**，`load_ms = 549.2 ms`，10ms 定时器被硬冻结至 **549.2 ms** 才触发！按线性外推，满阈值 **20,000 行将冻结整个单进程事件循环约 2.75 秒**（且尚未计入 GC 暂停）。
- **详细修改优化建议（多方案对比）**
  - **方案 A（推荐直接落地：早停 + 预分配原地归一化 + 全程线程化 + singleflight）**
    - **改动点**：
      1. `_drain_iterator` 每批 `extend` 后若 `len(rows) > limit` **立即 `break` 并 `close()`**；降级路径返回 `sub_ids=(), parent_ids=()`。
      2. 更好：边拉批边写入预分配 `np.empty((limit, dim), dtype=np.float32)`（按实际有效行数切片），使用**原地归一化** `matrix /= norms`，并把矩阵构建与归一化**全部移入 `_load_sync` 工作线程内部**（将单文件加载峰值从 **3.3 GB 降到 ~350 MB**）。
      3. `select_parent_hits` 在 `index.size > 2000` 时放进工作线程，改用 `np.maximum.at` 向量化聚合替代 Python `for` 循环。
      4. 增加按 `(file_id, vec_version)` 的异步 singleflight 字典 + 受总字节预算（如 `1 GiB`）控制的 LRU 缓存（在 `delete_by_file_id`/`submit_to_milvus` 时失效）。
    - **优点**：峰值内存降 **~90%**、事件循环冻结降为 **0ms**、多并发同文件只拉 1 次公网 Milvus；**缺点**：LRU 失效需与写入/删除链路联动。
  - **方案 B（彻底取消内存暴力检索，全走 Milvus 服务端过滤 ANN）**
    - **改动点**：调低 `max_bruteforce_subchunks`（如 `0` 或 `2000`），大文件统一走公网 Milvus `search`（带 `file_id` 过滤与合理 `nprobe`）。
    - **优点**：应用层近乎零向量内存与零拉取延迟；**缺点**：需实测 Milvus 过滤小集合的召回率与公网 QPS 表现。
- **验收标准**：`N11` 场景下 10ms 定时器延迟 `<15ms`；`E16` 场景下最多只拉取 1 个超过阈值的 batch 即停止；4 并发查同大文件仅触发 1 次 Milvus 查询。

---

### `#30` [P0] `[延续 E10 + 新发现]` `chat_completion_stream_events` EOF 重复输出 3 次且 5 处调用缺 `aclosing()` 漏令牌

- **精确代码定位**
  - `utils/llm_client.py:241-305`（仅收到 `data: [DONE]` 才 `return`，正常 EOF 落入下一轮 `for attempt`）
  - `utils/llm_client.py:246-297`（`yield` 位于 `async with limiter.context(...)` 内）
  - 缺少 `aclosing()` 的 5 处调用点：`utils/llm_client.py:341`、`service/extraction_service.py:3360, 4245, 4540`、`service/analysis_service.py:1055, 1179`
- **根因与触发条件**
  1. 若上游兼容网关/本地模型在最后一个 data chunk 后直接正常关闭 HTTP 流而未发送 `[DONE]`，迭代结束后 `:298-304` 记完 token 用量却**没有 `return`**，立刻无退避重发请求，把回答连吐 3 遍、计费 3 倍、占用 3 倍槽位。
  2. 所有消费处均为裸 `async for`，客户端断连或 `break`/异常时异步生成器未立即 `aclose()`；若 GC 延迟或不调用 `await gen.aclose()`，`LimiterLease.__aexit__` 永不执行，`global_llm` 活跃计数永久泄漏（满 16 次后全站 LLM 池死锁！）。
- **影响面与实证依据**
  - **已复现 `E10`**：缺 `[DONE]` 正常 EOF 时请求 3 次输出 `"AAA"`。
  - **已实证 `N09`**：裸 `async for ...: break` 后 `global_llm.active` 保持 `1`（泄漏），显式 `await gen.aclose()` 后才恢复 `0`。
- **详细修改优化建议**
  - **方案 A（推荐必改）**
    - **改动点**：
      1. `utils/llm_client.py:304` 正常迭代完 `resp.aiter_lines()` 后无条件 `return`（并可加防御：若 `observed_any_chunk` 则禁止自动重放）。
      2. 在上述全部 5 处调用点强制包裹 `async with contextlib.aclosing(chat_completion_stream_events(...)) as stream:`。
      3. 为整个流式消费加上层总墙钟 `asyncio.timeout(...)`。
    - **优点**：根治重复输出扣费与 `global_llm` 令牌泄漏；**缺点**：无。
- **验收标准**：`E10` 场景下请求次数为 `1`、输出 `"A"`；`N09` 中 `break` 退出 `async with aclosing(...)` 后 `global_llm.active` 立即归 `0`。

---

### `#31` [P1] `[延续 P1-6 + 深化]` 5 个出站 HTTP 客户端无连接复用、标量超时无总时长、无 `Retry-After`/jitter、`web_search` 无限流

- **精确代码定位**
  - `utils/llm_client.py:128, 240, 418`（每次新建 `AsyncClient`）
  - `utils/vl_client.py:85`（**放在 `for attempt` 循环内部**，每次重试都新建/销毁连接，且将 `resp.json()` 与token估算包在 `sem.context` 内）
  - `utils/rerank_client.py:47`、`utils/web_search.py:94`、`utils/callback.py:46`
  - 退避点：`utils/llm_client.py:160,175,311,320,459,470`、`utils/vl_client.py:111,124`、`utils/rerank_client.py:77,86`、`utils/web_search.py:127`
  - `utils/web_search.py:54-130`（无并发限流器、未前置校验空 `api_key`/`base_url`）
- **根因与触发条件**
  1. 每次模型调用或回调事件都重走 DNS + TCP + TLS 握手，高并发下大量连接堆积 `TIME_WAIT`，Windows 默认临时端口（~16,384，TIME_WAIT 120–240s）易耗尽。
  2. 标量 `timeout=T` 等价 `connect=T, read=T, write=T, pool=T`：无快速建连失败，也无总墙钟上限（流式每 59s 吐 1 token 可永久占槽；回调标称 2.5s 最坏 7.5s）。
  3. 全部退避硬编码 `2 ** attempt`、无 jitter、不读 `Retry-After`，上游 429 时全并发同步齐射重试雪崩；均默认 `trust_env=True`（可能被代理环境变量或 `~/.netrc` 劫持内网回调）。
  4. `bocha_web_search` 没有任何全局限流器（`global_analysis=8` + `independent_analysis=4` + Agent 可同时打爆外部 QPS）。
- **影响面与实证依据**
  - 静态核实。**正向核实**：`global_llm`、`global_embedding`、`global_vl`、`global_rerank` 在进入重试 `asyncio.sleep` 前均已退出 `limiter.context`，退避期间不占底层模型令牌（但仍占上层阶段令牌）。
- **详细修改优化建议**
  - **方案 A（推荐直接落地：统一共享连接池管理器 + 统一退避工具）**
    - **改动点**：
      1. 新增 `utils/http_pool.py`，在 `lifespan` 创建并关闭至少 2 个进程级共享 `httpx.AsyncClient`（`model_client` 与 `callback_client`），显式设 `Limits(max_connections=200, max_keepalive_connections=50, keepalive_expiry=30)`、分阶段 `Timeout(connect=10, pool=10, write=30, read=...)` 与 `trust_env=False`。
      2. 统一 `retry_delay(attempt, headers)` 实现 Full Jitter 指数退避 + `Retry-After` 解析（设上限如 30s）；每次请求外层加总墙钟 `asyncio.timeout`。
      3. `vl_client.py:85` 把 `client` 移出重试循环，并将 `resp.json()` 与 token 估算移出 `global_vl` 槽位。
      4. `web_search` 接入 `global_web_search` limiter 并前置校验 `api_key`/`base_url`。
    - **优点**：连接复用大幅降低延迟与端口耗尽风险，消除 429 重试风暴；**缺点**：若上游热更新切换代理需支持重建客户端。
- **验收标准**：压测 100 次连续 LLM/回调调用复用同一批 Keep-Alive 连接（`TIME_WAIT` 剧减）；收到 `429 + Retry-After: 3` 时严格按退避等待并含随机抖动。

---

### `#32` [P1] `[延续 E11 + 深化]` `get_embeddings` 首批失败关闭共享 client 留孤儿批次 + 全量同步截断阻塞 + 向量内存峰值

- **精确代码定位**
  - `utils/llm_client.py:412-485`（`get_embeddings`：`gather` 默认不取消其他任务、`:418` 退出关闭 client、`:424` 入池前同步截断、`:445` 有 `usage` 仍估算、`:460` 错误日志未截断、`:483` 误注销 limiter）
  - `service/embedding_service.py:36-40, 82-99`（20,000 × 4096 维全量 `embeddings` 驻留内存再行转列 `insert`）
- **根因与触发条件**
  1. `asyncio.gather` 任一批次抛错立即穿透 `finally` 注销 limiter 并关闭共享 `httpx.AsyncClient`，其余数十/数百个并发 `_run_batch` 协程仍在运行或退避，醒来后集体报 `RuntimeError: client has been closed` 成为未检索异常。
  2. 20,000 子块在单个 tick 内切 625 个协程并同步跑完 20,000 次 `truncate_text_to_tokens`，同时驻留全部 payload 与 4096 维浮点列表（单文件纯 Python 堆 **2.5–3 GB**）。
- **影响面与实证依据**
  - **已复现 `E11`**：首批抛错后共享客户端已关闭，另 **7 个批次**仍存活未结束。
- **详细修改优化建议**
  - **方案 A（推荐直接落地）**
    - **改动点**：
      1. 改用 Python 3.12 `asyncio.TaskGroup()`（或手动 `create_task` + `except BaseException` 显式取消并 `await gather(..., return_exceptions=True)`），确保所有子任务收尾后再注销 limiter 与关闭客户端。
      2. 改为固定数量 worker 队列（宽度 = `task_embedding`）流式生产批次并立即截断（或先批量 `to_thread` 截断），避免 625 份 payload 同时驻留。
      3. `embedding_service.py` 改为「每攒满 1 个 Milvus 插入批（如 1,000–2,000 条）→ 立刻异步 `submit_to_milvus` → 释放该批向量内存」，将内存峰值降为原来的 **1/10**。
      4. `llm_client.py:460` 截断错误响应体日志 `[:500]`。
    - **优点**：零孤儿任务、内存剧降、事件循环零长卡顿；**缺点**：若第 5 批 embed 失败需配合 `#28` 清理前 4 批已写向量。
- **验收标准**：`E11` 场景下首批失败时 `pending_batches == 0` 且无 `client has been closed` 未捕获异常。

---

### `#33` [P1] `[延续 P1-6 + 深化]` `callback.py` 阻塞 `global_pipeline`、`stage_done` 大载荷同步序列化、无熔断与终态重试

- **精确代码定位**
  - `utils/callback.py:34-64`（每次新建 `AsyncClient`、标量 `timeout=2.5` 最坏 7.5s、非 2xx 仅 `logger.debug`）
  - `service/pipeline_service.py:558-765, 1435-1678`（位于 `global_pipeline` 槽位内，且 `parsing stage_done` 含整份 `content` + `middle_json` + `page_mapping`）
  - `service/extraction_service.py:4054-4060`、`service/analysis_service.py:846, 859`、`blue_print/analysis_router.py:521-568`
- **根因与触发条件**
  1. `full` 模式下每个 `field_done`/`rule_done` 由主协程串行 `await` 发送；接收端宕机或慢响应时，50 个字段额外阻塞 **125–375 秒**，全程霸占 `global_pipeline(4)` 并拖慢后续写库与屏障推进。
  2. `parsing stage_done` 将数十 MB 已序列化 `middle_json` 字符串再次 JSON 转义发送，主线程 `json.dumps().encode()` 触发数百 ms 冻结与 2–3× 瞬时内存峰值，且极易在 2.5s `write` 超时里白费 CPU 与带宽。
  3. 无目标域名并发上限、无连续失败熔断、非 2xx 静默吞掉、无终态重试、独立分析多 item 并发推送无保序。
- **影响面与实证依据**
  - 静态核实（容量估算见上）。
- **详细修改优化建议（多方案对比）**
  - **方案 A（短期配置缓解）**
    - 若外部消费者仅需阶段汇总，显式传 `callback_mode=simple` 跳过全部 `field_done`/`rule_done`。
  - **方案 B（推荐生产方案：异步保序队列 + 熔断 + 大载荷卸载）**
    - **改动点**：
      1. 引入进程内有界异步回调队列与 per-file/per-task 保序发送 worker，管线主协程只做 `put_nowait`（不再阻塞 `global_pipeline` 槽位）。
      2. 增加 per-host 并发信号量与轻量熔断器（同目标连续超时 3 次后短时跳过/降级非关键逐项事件，保留终态事件）。
      3. 大载荷（>1 MiB）序列化放入 `asyncio.to_thread()`；HTTP `>= 400` 升为 `logger.warning`，并对终态事件（`stage_done`/`complete`/`stage_failed`）支持有限退避重试。
      4. 建议扩展可选 `callback_mode=digest`：大 `parsing` 回调仅发摘要与 `/file/{id}/content` 拉取路径，避免公网推送数十 MB JSON。
    - **优点**：外部接收端故障与慢网络彻底与主处理管线隔离；**缺点**：进程崩死时内存队列可能丢通知（强一致需上 `#03` 方案 B Outbox）。
- **验收标准**：回调地址指向黑洞 IP 时，50 字段文件处理总耗时不增加超过 1s，`global_pipeline` 槽位按计算结束时间正常释放。

---

### `#34` [P1] `[本次深化]` `empty_retry` 包裹整段检索/渲染（最坏 33 倍），无总超时且确定性空结果白跑

- **精确代码定位**
  - `utils/empty_retry.py:12, 74-92, 95-134`
  - 装饰点：`service/extraction_service.py:2521, 2754, 2869, 3285, 4156`
  - 漏标确定性失败点：`service/extraction_service.py:2819`（无检索命中返回空）、`:2885, 2890`（PDF 不存在/读失败）
- **根因与触发条件**
  - `empty_retry_count` 允许 `1..10`（共 `2..11` 轮），包裹的是整个 `extract_*_field`，叠加下层 HTTP `retry_count=3`，单字段最坏放大 **3×3=9**（默认）到 **11×3=33** 倍，同时反复重跑 `get_embeddings` + Milvus ANN + 全量 BM25 建索引 + Rerank + PDF `read_bytes()` 与高清渲染！
  - 空检索命中、PDF 缺失/损坏等确定性空结果未调用 `mark_retry_failure()`，仍白跑全部轮次；无总超时与退避，长尾字段可长期占死 `task_extraction` + `global_extraction` + `global_pipeline`。
- **影响面与实证依据**
  - 静态核实。**正向核实**：`bocha_web_search` 仅在分析阶段使用，不会被 `empty_retry` 重跑；`empty_retry` 通过 `_attempt` ContextVar 已防止 `hybrid` 子通道嵌套叠加。
- **详细修改优化建议**
  - **方案 A（推荐直接落地）**
    - **改动点**：
      1. 在 `extraction_service.py:2819, 2885, 2890` 等确定性空检索/缺文件/损坏分支显式调用 `mark_retry_failure()`，立即跳过空值重试。
      2. 将空值重试**下沉**为仅包裹「最终 LLM/VL 推理调用」，复用已检索好的证据与已渲染的页面图片，不再重跑检索与渲染。
      3. 将 `empty_retry_count` 上限收紧至 `3`–`5`（或至少对 `vl_progressive`/`vl_locate` 禁开高次重试），并增加单字段总 wall-clock 超时。
    - **优点**：成本与尾延迟大幅下降，消除无意义的检索/渲染放大；**缺点**：对极少数靠模型非确定性抖动触发的重新检索场景无重检效果（检索本身是确定性的）。
- **验收标准**：无检索命中的字段调用 LLM/Embedding/BM25 次数均为 0 或 1 次，不会重复跑满 `empty_retry_count` 轮。

---

### `#35` [P1] `[本次新发现]` `/search` Milvus `expr` 注入、大表格超 64KB、BM25 主循环重建与无限候选、tokenizer 急切估算

- **精确代码定位**
  - `utils/milvus_client.py:88, 293, 328, 391`、`model/schemas.py:1066-1070`、`service/search_service.py:30-56`
  - `service/subchunk_service.py:65`（大表格块未做 65535 UTF-8 字节截断）
  - `service/bm25_search.py:66-142`、`service/extraction_service.py:2426-2430, 2499-2506, 2806, 4421`、`blue_print/extraction_router.py:786`
  - `utils/tokenizer.py:65-97, 119-155`、`utils/llm_client.py:136-142, 264-270, 298-304, 442-447`、`utils/vl_client.py:96-102`
- **根因与触发条件**
  1. **Milvus 过滤表达式注入**：`expr = f'file_id == "{file_id}"'` 未转义/校验字符集，`POST /search` 传构造串可绕过 `file_id` 隔离；且 `top_k` 无 `ge=1, le=100` 上界、`query` 无 `max_length` 且全文打日志。
  2. **大表格超 Milvus VARCHAR(65535)**：表格子块原样保留不做 UTF-8 字节截断，超 65535 字节会导致整文件向量化 `insert` 失败。
  3. **BM25 主循环重建与无上限 Rerank 候选**：抽取链路 3 处均直接在事件循环同步跑 `search_bm25`，每次重新正则分词+生成 2-gram 并保留全部原始 token 列表（实际只需 `len(terms)`）；`candidate_only=True` 不截断 `top_k`，可把数百上千条候选全量灌给 Rerank（400/413），且按 keyword 串行发请求。
  4. **tokenizer 急切求值与冷加载竞态**：`record_token_usage` 调用前先同步算 `estimate_messages_tokens` + `count_tokens`，即使上游已返回真实 `usage` 也被直接丢弃；`lru_cache` 不防并发冷加载竞态；`truncate_text_to_tokens` 退格循环最坏 $O(K \cdot \text{max\_tokens})$；`rerank_client.py:31` `retry_count=0` 会静默返回 `[]`。
- **影响面与实证依据**
  - **已实证 `N05`**：`SearchRequest(query='test', top_k=999999, file_id='a" or file_id != "')` 校验通过，拼出注入表达式 `file_id == "a" or file_id != ""`。其余静态核实。
- **详细修改优化建议**
  - **方案 A（推荐直接落地）**
    - **改动点**：
      1. `SearchRequest`：`query: min_length=1, max_length=4000`、`top_k: ge=1, le=100`、`file_id: pattern=r"^[a-zA-Z0-9_-]{1,64}$"`；`milvus_client` 对 `expr` 统一使用 `json.dumps(file_id)` 转义；日志截断 `query[:200]`。
      2. `submit_to_milvus` 前按 UTF-8 字节安全截断 `chunk_content` 至 `<= 65535` 字节（或在 `subchunk_service` 拆分超限表格）。
      3. 在 `FileExtractionSnapshot` 上懒构建并缓存只读 BM25 索引（只存 `doc_lengths: list[int]` + `postings`），并把索引构建与查询移入 `asyncio.to_thread`；`candidate_only` 路径限制候选上限 `max(top_k * 5, 50)`。
      4. `record_token_usage` 改惰性回调（仅在 `not has_actual_usage` 时估算）；`get_encoding` 加 `threading.Lock`；`truncate_text_to_tokens` 改二分/按字节边界截断；`rerank_client.py:31` 加 `max(1, int(retry_count or 1))`。
    - **优点**：消除注入、向量化失败与无意义 CPU 浪费；**缺点**：无。
- **验收标准**：`POST /search` 传入带引号 `file_id` 或 `top_k=500` 返回 422；BM25 多次检索同一文档只建 1 次索引。

---

## 第 6 章：抽取、分析、VL 视觉与文本计算引擎（`#36` – `#44`）

---

### `#36` [P0] `[本次新发现]` 用户配置正则直通主循环 `re.finditer`，ReDoS 永久冻结单进程 + 3 次重复建 `TextProjection`

- **精确代码定位**
  - `service/text_matching.py:44-51, 73-86, 152-163`（`compile_keyword`、`TextProjection.spans`）
  - `service/extraction_service.py:1813`、`service/search_ranking.py:48-53, 69-70, 113`（重复构建全量 `TextProjection`、`ignore_whitespace=True` 无短路全量收集）
- **根因与触发条件**
  1. `compile_keyword` 仅做 `re.compile` 语法检查，不防灾难性回溯。配置中出现嵌套量词（如 `(a+)+b`、`(.*)*金额`、`(\d+\s*)+元`）时，在主事件循环同步执行 `finditer`；若开启 `ignore_whitespace=True`，还会在投影文本和原文上**跑两遍完整正则**并先排序后才 `yield` 第一项，使 `next(..., None)` 失去短路能力。
  2. `search_chunk_db` + `compute_keyword_weights` + `score_segment` 对同一批 chunks 连续重建 **3 次** `TextProjection`（每次为每字符分配 8B `array("Q")`）。
- **影响面与实证依据**
  - **已实证 `N06`**：仅 24 字符输入 `'a'*23+'c'` 匹配 `(a+)+b` 耗时 **436.3 ms**；每增加 1 字符耗时翻倍（30 字符约 **28 秒**，35 字符约 **15 分钟**，永久冻死单进程）。
- **详细修改优化建议（多方案对比）**
  - **方案 A（推荐生产方案：默认字面量 + `google-re2` 线性正则）**
    - **改动点**：
      1. 关键词匹配默认改为字面量（`str.find` / `re.escape`）；仅当用户显式开启「正则模式」时走正则引擎。
      2. 正则引擎引入 `google-re2`（严格 $O(N)$ 线性时间保证，天然免疫 ReDoS），保存配置时同步校验表达式长度上限（如 `<= 256`）与 re2 兼容性。
      3. 在 `FileExtractionSnapshot` 上缓存一次 `TextProjection` 复用；提供短路 `has_match()`（使用 `pattern.search()`）。
    - **优点**：从算法根本上消除 ReDoS；**缺点**：`re2` 不支持反向引用/前瞻后顾等极少数回溯语法（极少在抽取关键词中使用）。
  - **方案 B（兼容 Python 全部正则语法：第三方 `regex` 库 `timeout` + 线程卸载）**
    - **改动点**：改用 `regex` 库并传 `timeout=0.5`（超时抛异常标该规则失败，不冻结服务），大文档匹配放入 `asyncio.to_thread()`；保留 `re` 全部语法兼容。
    - **优点**：100% 兼容现有正则；**缺点**：需注意 `regex` 仍需释放 GIL 且高并发下大量超时会消耗 CPU。
- **验收标准**：`N06` 中 `(a+)+b` 匹配 50 字符 `'a'*49+'c'` 在 `<10ms` 内完成或返回明确错误，主循环无冻结。

---

### `#37` [P0] `[延续 E13 + 重大新发现]` VL 视觉参数无校验、`max_concurrent=0` 挂死、大页数 OOM/$O(B^2)$ token、主循环渲染

- **精确代码定位**
  - `service/vl_service/locate.py:52-164`（`max_concurrent=0` 死锁；先预渲染全网格驻留内存；缺 `try...finally: doc.close()`）
  - `service/vl_service/model.py:41-73`（默认 `page_range="all", max_pages=None`，缺 `doc.close()`）
  - `service/vl_service/progressive.py:57-59, 89-155`（`accumulated` 无 token 上限呈 $O(B^2)$；每批重 `fitz.open` 整份 PDF）
  - `utils/vl_client.py:193-278`（`render_thumbnail` 与 `make_grid_image` **无 `max_pixels` 限制**；PNG 保存用最慢 `optimize=True`；`_compute_safe_scale` 对 `max_pixels <= 0` 崩溃）
  - `model/schemas.py:629-657`（`vl_config` 全数值缺校验）
  - `service/extraction_service.py:2888, 2971, 2976`（多 VL 字段重复 `pdf_file.read_bytes()`；同步读盘与渲染）
- **根因与触发条件**
  1. `max_concurrent=0` 直接生成 `asyncio.Semaphore(0)` 永久挂死，连带占死 `task_extraction` + `global_extraction` + `global_pipeline`；`batch_size=0`/`grid_cols=0` 致除零；`max_pixels<=0` 产复数或 0 崩 `fitz.Matrix`。
  2. 500–1000 页 PDF 下：`vl_model` 全页高清进内存（1–3 GB，拼 JSON 峰值 4–8 GB）；`vl_progressive` 跑 500 批且每批带全量历史（$O(B^2)$ token 爆炸 + 500 次重复打开 PDF）；`vl_locate` 预渲染 167 张网格图，且 `grid_pages=200` 或大尺寸工程图（A0/A1）因无 `max_pixels` 保护单图即可达数 GB OOM。
  3. 全部 PyMuPDF/PIL 渲染与 `optimize=True` 同步阻塞主事件循环；多 VL 字段并发时各自 `read_bytes()` 复制整份 PDF。
- **影响面与实证依据**
  - **已复现 `E13`**：`max_concurrent=0` 等待 50ms 仍未发起 VL 调用且无其他释放者，永久挂起。大页数/像素数值为静态核实 + 估算。
- **详细修改优化建议**
  - **方案 A（推荐分两步落地：强校验封顶 + 按需流式渲染）**
    - **改动点**：
      1. 在 `model/schemas.py` 与 `vl_service` 入口双层强校验：`max_concurrent [1,32]`、`batch_size [1,10]`、`grid_pages [1,16]`、`grid_cols [1,6]`、`thumb_scale (0.1, 2.0]`、`max_pixels [100_000, 16_000_000]`、`key_pages_limit [1,20]`、`fallback_pages [0,10]`。
      2. `vl_model` 默认/强制 `max_pages` 硬上限（如 `<= 30`）；`vl_progressive` 复用已打开 `doc`、限制最大批次数并对 `accumulated` 设滚动 token 上限压缩；`vl_locate` 改为在 `sem` 内**按需渲染当前网格并立即释放**，不再预先缓存全部 `grids`。
      3. `render_thumbnail` 与 `make_grid_image` 增加总网格像素上限（`<= max_pixels`），移除 `optimize=True`（改用 `compress_level=1` 或 JPEG `quality=85`）。
      4. 所有 `fitz.open` 改为 `with fitz.open(str(pdf_path)) as doc:`（不再重复 `read_bytes`），并统一通过 `#17` 的线程锁或进程池卸载执行。
    - **优点**：彻底消除 `E13` 死锁、大页数 OOM、$O(B^2)$ token 爆炸与主循环阻塞；**缺点**：超长文档需配合 `vl_locate` 或显式 `page_range` 抽取。
- **验收标准**：`vl_config.max_concurrent=0` 保存或执行立即报 422/400；1000 页合成 PDF 下 `vl_locate` 内存峰值受单批网格控制（无全量预渲染）且 `doc` 异常退出后零泄漏。

---

### `#38` [P1] `[延续 E04 + 新发现]` `analysis`/`extraction` 跨外部等待持长事务 + 纯 VL 配置仍加载解析 `middle_json`

- **精确代码定位**
  - `service/analysis_service.py:822-833, 877-888, 946-1215`（`_load_file_analysis_context` 后未 `rollback()` 即进入 `_compute_file_rules`）
  - `service/extraction_service.py:4001-4048, 4094-4135, 3569-3644, 4158-4583`（快照后未 `rollback()` 即拉 Milvus 向量并等待首个字段 LLM/VL）
  - `service/extraction_snapshot.py:73-168`（仅 `need_vectors` 按需，其余无条件全量加载 `FileContent`/`FileTable`/`FileChunk` 并在主循环解析 `middle_json`）
- **根因与触发条件**
  - 文件分析读完规则和字段值后、文件抽取读完正文/表格/块后，均未结束隐式只读事务即开始等待数秒~数分钟的 Milvus/LLM/VL/WebSearch；且当某文档类型全为 `source_type="vl"`（纯视觉）或仅含 `table` 字段时，仍无条件加载并主线程同步解析几十 MB 的 `middle_json` 与 `split_md_by_pages()`（翻倍内存）。
- **影响面与实证依据**
  - **已复现 `E04`**：真实 SQLAlchemy 池上观测到文件分析计算时借出 **1 条连接**，提交后归 0（对比独立分析计算时为 0）。
- **详细修改优化建议**
  - **方案 A（推荐直接落地）**
    - **改动点**：
      1. 在 `analysis_service` 加载完 `FileRuleSnapshot` 与 `field_values` 后、`extraction_service` 执行完 `load_extraction_snapshot` 的全部 SQL 后（`load_file_vector_index` 之前），**立即执行 `await session.rollback()`**（确保依赖已转为纯数据 dataclass，对齐 `analysis_run_service.py:453`）。
      2. `extraction_snapshot` 按 `all_fields` 精细判定 `need_content` / `need_tables` / `need_chunks` / `need_page_projection` / `need_vectors`；纯 VL 配置零查文本/表/块；`build_page_projection` 仅在含 `search_type="page"` 时于 `asyncio.to_thread` 按需执行。
    - **优点**：计算期连接占用直接归零，纯 VL 抽取内存与延迟大幅下降；**缺点**：需排查确保快照投影不再持有懒加载 ORM 属性。
- **验收标准**：`E04` 场景下 `file_analysis_during_compute == 0`、`extraction` 首字段等待期间连接借出数为 `0`；纯 VL 类型不查询 `file_content` 表。

---

### `#39` [P1] `[延续 E14/E18 + 新发现]` 落库竞态双面爆破：`analysis` 失败覆盖成功、`extraction` 无捕获击穿整文件、逐条提交

- **精确代码定位**
  - `service/analysis_service.py:704-766, 826-857, 881-901`（先查后插；冲突后失败兜底覆盖成功；等待全组算完才开始落库/推流）
  - `service/extraction_service.py:3871-3931`（`_persist_field_computation` 无锁先查后插且 **`commit()` 无异常捕获**）
  - `model/tables.py:447-448, 454, 472-473`（`reason` 列仍为 `Text` 65535 字节上限）
- **根因与触发条件**
  1. `analysis_service` 与独立分析 `persist=true` 或并发重试撞 `(file_id, rule_id)` 主键后，`_persist_file_computation_safely` 捕获异常构造失败空值结果二次写入，进入 `if existing:` 分支**把并发方刚提交的成功结果覆盖清空**！
  2. `extraction_service` 更脆：`_persist_field_computation` 末尾 `await session.commit()` 无 `try/except`，单字段主键冲突或 `reason` 超 `Text`(64 KB) 抛 `DataError 1406`，直接穿透并取消整组其余字段，**连坐整份文件 `extracting_failed`**。
  3. 两者均逐条 `SELECT + INSERT/UPDATE + COMMIT`（N+1 事务），且 `analysis_service` 用 `[await task for task in tasks]` 等最慢规则完成才输出首个结果。
- **影响面与实证依据**
  - **已复现 `E14`**：注入滞后读取触发主键冲突后，成功结果 `("ok", 2)` 被覆写为 `("", 1)`。
  - **已复现 `E18`**：20 条新规则执行 22 SELECT + 20 INSERT + 1 UPDATE + 21 次提交（仅文件分析服务）。
- **详细修改优化建议（多方案对比）**
  - **方案 A（推荐生产方案：`ON DUPLICATE KEY UPDATE` + 单字段隔离 + `as_completed`）**
    - **改动点**：
      1. 两者落库改用 MySQL 原生 `sqlalchemy.dialects.mysql.insert(...).on_duplicate_key_update(...)`（带 `#02` 的 `run_version` 条件：`WHERE existing.run_version <= VALUES(run_version)`，防止旧结果覆盖新结果）。
      2. `_persist_file_computation_safely` 严禁在 `IntegrityError` 分支覆写已存在记录；`_persist_field_computation` 包裹单字段 `try/except` 并在失败时回滚记录单字段失败而不连坐整文件。
      3. `reason` 字段截断至安全字节上限（或升级为 `MEDIUMTEXT`）。
      4. `analysis_service._compute_file_rules` 重构为 `asyncio.as_completed` 逐条产出（对齐 `extraction_service`），消除最慢规则拖延整组首结果。
    - **优点**：消除覆盖、消除 N+1 `SELECT`、消除单字段连坐失败，并保留逐项提交后回调语义；**缺点**：MySQL 方言 upsert 在 SQLite 离线单测中需方言适配。
  - **方案 B（合并批量提交，当仅用 `callback_mode=simple` 时可选）**
    - 在方案 A 基础上按每 5–10 条结果或整组结束 `commit()` 一次，进一步降低 redo flush 压力。
- **验收标准**：`E14` 并发撞主键后成功结果 `("ok", 2)` 完好无损；单字段 `reason` 塞入 100 KB 文本不击穿其余字段；20 条新规则 `SELECT` 次数从 22 降至 ≤2。

---

### `#40` [P1] `[本次新发现]` `execute_calc` 的 `numexpr.evaluate` 同步阻塞/无上限 + 白名单删字符静默拼字算错

- **精确代码定位**
  - `service/analysis_service.py:508-551`（字符白名单 `0123456789+-*/().eE `、`numexpr.evaluate(cleaned_expr)`）
- **根因与触发条件**
  1. **静态好消息**：字符白名单过滤了字母与函数名（`arange`/`sin`/`__import__` 无法注入）。
  2. **真实风险**：① `numexpr.evaluate` 同步跑在主循环且未设 `numexpr.set_num_threads`（默认启多达 8 个后台线程），无表达式长度/嵌套深度/幂运算限制，外部 `/analysis/run` 传入数万个括号或 `9**9**9` 可阻塞主循环、触发 `RecursionError` 或溢出；② **静默算错**：非白名单字符被直接删除并拼接剩余字符（而非报错）。
- **影响面与实证依据**
  - **已实证 `N07`**：输入 `"2024年金额100万元"`，返回 `["2024100", "计算公式: 2024100 = 2024100"]`（把完全非纯算术文本静默拼成 `2024100` 返回成功！）。
- **详细修改优化建议**
  - **方案 A（推荐直接落地：替换 `numexpr` 为受控 AST `Decimal` 求值器）**
    - **改动点**：直接复用/抽出项目中已经安全验证过的 `xijuan_agent/calculator.py` AST + `Decimal` 求值逻辑（仅允许数字、`+ - * /` 与受限 `**`，限长 `<= 2048`、AST 节点 `<= 200`、深度 `<= 20`、指数 `<= 1000`）；遇到非法字符**明确返回失败原因**而非静默删除拼接；校验结果有限性。
    - **优点**：彻底去除非必要的 `numexpr` 线程池开销、杜绝静默算错与表达式 DoS、提高财务金额十进制精度；**缺点**：若有历史规则依赖脏文本被自动剥离单位（如 `"100万元"` → `100`），应改为显式的单位/数字提取正则并在失败时提示，而非暴力去字符拼接。
- **验收标准**：`N07` 输入 `"2024年金额100万元"` 返回明确错误而非 `2024100`；超长深嵌套表达式 `<5ms` 安全拒绝。

---

### `#41` [P1] `[延续 E09/E20/E21 + 深化]` 独立分析一次建 `items×rules` 任务、`source=file` 不检完成态、`analysis_task` 爆包与无限增长

- **精确代码定位**
  - `model/schemas.py:957`（`AnalysisRunRequest.items` 仅 `min_length=1` 无上界）
  - `service/analysis_run_service.py:326-364, 370-412, 456, 490-511, 537-608`
  - `blue_print/analysis_router.py:524-568, 584, 652`
  - `service/analysis_task_store.py:12-57`（无 TTL 清理、单行存巨型 JSON）
- **根因与触发条件**
  1. 一次传入 500 items × 50 rules 会瞬间创建 25,000 个 Task 阻塞在 `ObservableLimiter` 上，叠加 `#20` 的 `notify_all()` 惊群退化为 $O(N^2)$。
  2. `source=file, persist=true` 不校验 `File.progress` 是否完成，可读取残缺字段集计算并覆盖 `analysis_result`；并发无锁 `SELECT + INSERT` 撞主键整批回滚。
  3. `source=file` 模式下每条规则 `source_refs` 合并所有依赖字段全文/bbox，整批结果同时双份写入 `analysis_task.result` 与 `invocation_log.result`，极易撞 `max_allowed_packet` 导致 `invocation_log` / `analysis_result` / `analysis_task` / 回调四方状态分叉（`E21`）。
  4. `stream` 模式 `asyncio.Queue()` 无 `maxsize`；`async` 回调并发无上限；无任务列表分页接口、无 `analysis_task` TTL 清理。
- **影响面与实证依据**
  - **已复现 `E09`**：25 × 20 = 500 规则一次创建，4 执行、496 等待。
  - **已复现 `E20`**：确认独立分析与文件分析共享 `global_analysis`。
  - **已复现 `E21`**：终态写库持续失败时，数据库保持 `analyzing`、回调已发 `task_failed`。
- **详细修改优化建议**
  - **方案 A（推荐直接落地）**
    - **改动点**：
      1. `AnalysisRunRequest.items` 加 `max_length=200`（可配置），同时限制总 `items × rules` 上限（如 `<= 2000`）。
      2. `run_analysis_batch` 改用**固定数量 worker 池**从队列公平轮转消费（避免一次建数万 Task，同时防大批量饿死小请求）。
      3. `load_file_snapshots` 检查 `File.progress == 'complete'`（或至少非 `extracting`/失败），未完成返回明确 item 级错误；`persist_analysis_results` 改用原子 `ON DUPLICATE KEY UPDATE`。
      4. `analysis_router` **先写 `analysis_task` 再完成 `invocation_log`**，写库超限降级写精简摘要指针；失败写入增加重试并统一以已提交版本为准；增加 `analysis_task` TTL 清理（如 7–30 天）与分页列表接口。
      5. `stream` 使用 `asyncio.Queue(maxsize=256)`；`async` 回调走 `#33` 异步队列。
    - **优点**：消除内存/协程风暴、脏读半成品与四方分叉；**缺点**：超大批次需调用方分批提交。
- **验收标准**：25 × 20 请求下同时活跃的规则 Task 数不超过 worker 池上限；对 `extracting` 中文件调 `source=file` 明确返回未完成错误。

---

### `#42` [P1] `[延续 E07/E08 + 新发现]` `table_service` 前缀复制风暴与 `chunk_service` 双切 / `tokens` $O(N^2)$ / 超大表 4 缺陷

- **精确代码定位**
  - `service/table_service.py:186, 206-224, 239-256`、`service/table_name_utils.py:78-118`
  - `service/chunk_service.py:34-38, 120-122, 180-200, 243-260, 280, 316, 343-386`
  - `service/subchunk_service.py:28-34, 65`、`model/tables.py:294`（`FileChunk.chunk_content` 为 `Text` 64 KB）
- **根因与触发条件**
  1. **表格前缀复制（`E07`）**：信号量外一次性创建全部 $T$ 个 task，每个立即复制 `content[:start_pos].rstrip()` 并反复 `splitlines()` + `.lower()`（300 张表 × 2 MB 文档瞬时复制 ~300 MB～1 GB）；未闭合 `<table>` 正则二次退化；`gather` 取消未等子任务完成就注销 limiter。
  2. **无表正文双切（`E08`）**：`table_positions` 为空时先切全文一遍，又进 `if not table_positions` 再切一遍覆盖结果。
  3. **`length_unit="tokens"` 无分隔长文本**：循环反复对 `text[start:]` 剩余全文调用 `truncate_text_to_tokens` 编码，退化为 $O(N^2)$；正常分支也反复重算 `candidate` token。
  4. **超大表格 4 连环缺陷**：① 拼 `f"{table_name}\n"` 前缀后仍传 `base_offset=start` 导致子块偏移漂移；② 按 `> 8192` tokens 切分但 DB 列是 `Text(65535B)`，英文/HTML 标签多的表格会超 64 KB 报 `DataError 1406`；③ 拆开的第 2 块起不含 `<table>` 被 `subchunk_service` 误当普通文本碎切；④ `table_name_map` 用 `table_content` 作 key，同内容表名相互覆盖；⑤ `chunk_content` 虽为 `async def` 却零 `await` 全程同步阻塞主循环。
- **影响面与实证依据**
  - **已复现 `E07`**：20 万字符、20 / 80 / 160 张表时 `tracemalloc` 在用增量约 `2.09 / 8.02 / 15.89 MiB`（线性放大）。
  - **已复现 `E08`**：无表样本文本切分函数调用 2 次。
  - **已实证 `N10`**：冷启动 15.2 KB base64 串耗时 **338.6 ms**（主因同步冷加载词表），热态 30.4 KB 耗时 **11.6 ms**（MB 级残留 base64 才显著放大 $O(N^2)$ 阻塞）。
- **详细修改优化建议**
  - **方案 A（推荐直接落地）**
    - **改动点**：
      1. `table_service` 仅传 `(prev_end, start_pos)` 位置索引，进工作池/信号量后再截取固定窗口 `content[max(prev_end, start_pos - 4096):start_pos]`；补充 `except BaseException` 取消并 `gather` 子任务。
      2. 删除 `chunk_service.py:379-386` 重复切分块；`chunk_content` 与 `split_into_subchunks` 整体移入 `asyncio.to_thread`。
      3. `length_unit="tokens"` 强制切分改为对整段只做 **1 次** `encode_ordinary`，按 token 数组步进切片解码（$O(N^2) \to O(N)$）。
      4. 表格切分同时受 UTF-8 字节上限（如 `<= 60000B`）保护（或升级 `chunk_content` 为 `LONGTEXT`）；`table_name` 切分后单独前置或扣减偏移；传显式 `is_table=True` 标志防子块误碎切；`table_name_map` 改用 `(start_pos, end_pos)` 做 key。
    - **优点**：内存、CPU 与数据准确性一并修复；**缺点**：无。
- **验收标准**：`E07` 中 160 张表等待期内存增量 `<1 MiB`；`E08` 中 `split_calls == 1`；100 KB 英文/HTML 大表格切分写入 MySQL 不报 1406 且子块不误碎切。

---

### `#43` [P1] `[本次新发现]` `utils/page_mapping.py` 同步 $O(B\cdot P\cdot L\cdot N)$ 扫描 + 重复建 `positions`；`context_query` 无上限

- **精确代码定位**
  - `utils/page_mapping.py:33-101, 448-458`（`build_page_mapping` 对每个 block 全文 `_unique_find`，`blocks` 驻留全量 probes）
  - `utils/page_mapping.py:106, 122, 165, 266, 272, 336`（`_TABLE_RE` 未闭合退化；`_is_continuation_table_block` 等将同一大表完整提取拼接 3 次）
  - `utils/page_mapping.py:514, 553, 561, 620, 632, 698`（每次 `lookup_*` 重建 `positions` 并切片浅拷贝 `mapping[idx:]`）
  - `service/file_context_service.py:38-159`、`blue_print/file_router.py:477-484`、`model/schemas.py:298-307`（拉取无用 `middle_json`；高频词 $O(M\cdot P + C\cdot M)$；无 `max_matches` 与 `context_*` 上限）
- **根因与触发条件**
  - 500 页 / 100 万字符 / 1,000 张表文档下，`build_page_mapping` 同步触发数万次全篇 `find` 扫描阻塞主循环数秒至数十秒；批量查询（大纲/分块/表格/上下文查询）反复重建万级 `positions` 列表并切片拷贝。
  - `POST /file/context_query` 搜索高频单字（如 `"的"`/`"1"`）配 `context_before=100000` 可单请求产出数 GB 响应直接 OOM（好消息：该接口已用 `re.escape`，无 ReDoS）。
- **影响面与实证依据**
  - 静态逐行复杂度核实。
- **详细修改优化建议**
  - **方案 A（推荐直接落地）**
    - **改动点**：
      1. `build_page_mapping` / `build_page_projection`（含 `POST /file/{id}/recompute_page_mapping`）全部放进 `asyncio.to_thread()`。
      2. 限制单块 `probes` 数量，采用**游标邻域优先搜索**（围绕上一锚点窗口先搜）；`_is_continuation_table_block` 改惰性 `any(...)` 零拼接；`_TABLE_RE` 改线性手工扫描。
      3. `lookup_*` 改用 Python 3.12 原生 `bisect_right(mapping, pos, key=lambda m: m["start_pos"])` 与 `range(idx, len(mapping))`（零临时列表与零切片分配），并提供 `PageMappingIndex` 供批量查询复用。
      4. `file_context_service`：投影排除 `middle_json`；`_count_chunk_hits` 改 `bisect`（$O(C \log M)$）；`FileContextQueryRequest` 加 `context_before/after: le=5000`、`query: max_length=2000` 与 `max_matches=500` 上限。
    - **优点**：大文档页码映射与上下文查询耗时降 1–2 个数量级，消除主循环冻结与 OOM；**缺点**：无。
- **验收标准**：500 页合成文档 `build_page_mapping` 期间事件循环延迟 `<50ms`；`/file/context_query` 搜索 `"1"` 带极大窗口返回 422 或受限 `max_matches`。

---

### `#44` [P1] `[本次新发现]` 调试接口绕过阶段限流、双倍查库检索；`use_llm=0` 绕长度上限；`output_schema` 无深度限制

- **精确代码定位**
  - `blue_print/extraction_router.py:669-857`（`POST /extraction/test`、`POST /extraction/test/stream`；`:706-793` 重复查表/正文/重复检索；`:795` 吞掉 `:767` 的 404 变 500）
  - `blue_print/analysis_router.py:384-464, 752-816`（`POST /analysis/test`、`POST /analysis/test/stream`）
  - `service/extraction_service.py:2617, 2826, 3329`（`use_llm=0` 绕过 `max_context_length` 裁剪）
  - `service/analysis_service.py:1022-1206`（`test_rule_analysis_stream` 漏 `_validate_analysis_prompt_budget`）
  - `utils/output_schema.py:35-127`（递归无深度/节点数上限）
- **根因与触发条件**
  - 全部调试接口均绕过 `global_pipeline`/`global_extraction`/`global_analysis`，并发调用可无上限加载百 MB 向量快照并打穿内存；`/extraction/test` 先 `load_extraction_snapshot` 又手动查库并跑两遍检索（含 LLM/Embedding/Milvus）；`use_llm=0` 直接落库无上限拼接文本；深嵌套 `output_schema` 可触发 `RecursionError` 500。
- **影响面与实证依据**
  - 静态逐行核实（与 `#51` 长事务、`#23` 误注销 limiter 叠加危害更大）。
- **详细修改优化建议**
  - **方案 A（推荐直接落地）**
    - **改动点**：
      1. 新增独立轻量限流池（如 `debug_tasks=4`）或复用 `global_extraction`/`global_analysis` 约束调试入口。
      2. 删除 `/extraction/test` 的重复查库与重复检索，显式放行 `HTTPException`；修复 `test_rule_analysis_stream` 补上 `_validate_analysis_prompt_budget`。
      3. 为 `use_llm=0` 输出增加安全字符/字节上限；为 `output_schema` 校验与渲染加最大递归深度（如 `<= 16`）与节点数上限。
    - **优点**：堵住调试旁路压垮主服务的风险并让调试响应提速一倍；**缺点**：无。
- **验收标准**：`/extraction/test` 对 `section`/`vector_db` 仅触发 1 次检索且不存在文件正确返回 404；并发 20 路调试请求受 `debug_tasks` 限制排队或返回 429。

---

## 第 7 章：Agent 与会话子系统（`#45` – `#50`）

---

### `#45` [P0] `[延续 + 重大放大]` `enable_thinking: true` 下逐 delta 锁行提交嵌套在 `global_llm` 与慢流之内

- **精确代码定位**
  - `xijuan_agent/agent.py:277-335, 712`（`_stream_turn` 持有 `global_llm` 期间逐个 `yield` `thinking`/`token`/`tool_call_delta`）
  - `xijuan_agent/router.py:494, 515-563`（每 delta 反序列化 JSON → `await append_event()` → 再序列化 SSE → `await send()`）
  - `service/agent_conversation_service.py:207-235`（每次 `append_event` 独立开 session + `pool_pre_ping` + `SELECT ... FOR UPDATE` + `INSERT` + `UPDATE updated_at` + `COMMIT`）
  - `configs/config.yaml`（`agent.extra_params.enable_thinking: true`、`global_llm: 16`）
- **根因与触发条件**
  1. **逐 delta 事务风暴**：开启思考链后，单轮 2,000 thinking + 1,000 token + 200 tool_call_delta = **3,200 次独立事务（12,800 条 SQL + 3,200 次 ping + 3,200 次 redo flush）**，且经历 3 次无意义的 JSON 编解码；16 并发 × 40 delta/s = **640 事务/秒**。
  2. **慢库与慢客户端反压死占 `global_llm`**：全部 `append_event()` 和客户端 `send()` 都挂在 `async with limiter.context("global_llm")` 和 `httpx` 流之内，DB 抖动或客户端弱网会长期占满全局 LLM 池饿死管线抽取/分析。
  3. **单会话最多同时占 3 个 `global_llm` 槽**：主 `_stream_turn` + `title_task` + L3 后台摘要 `window.task`（`context.py:1209`）。仅 6–16 个活跃会话即可打满 `global_llm=16`。
  4. **无整流总超时、无子池隔离**：`httpx.Timeout(180, connect=20)` 防不住滴流；`pdf_reader` 视觉调用走主模型挤占 `global_llm` 而非 `global_vl`。
- **影响面与实证依据**
  - 静态核实 + 量化测算（与 `8bd3564` / `enable_thinking: true` 强相关）。
- **详细修改优化建议（多方案对比）**
  - **方案 A（推荐直接落地：delta 批聚合 + 内部传 dict + 拆子池）**
    - **改动点**：
      1. `token`/`thinking`/`tool_call_delta` 在内存缓冲区按 **每 200–500 ms / 每 2 KB / 关键业务事件前 / 轮次结束或取消时** 合并为一条事件批量落库（单轮事务从 3,200 次骤降至 **10–30 次**，降幅 >99%）。
      2. 去除 `append_event` 每次的 `SELECT ... FOR UPDATE` 与 `UPDATE updated_at`（依赖外键约束校验会话存在，仅在 `begin_turn`、轮末、终态更新 `updated_at`）。
      3. `agent.py` ↔ `router.py` 内部直接传递 Python `dict` 而非 SSE 字符串，消除每 delta 3 次 JSON 编解码；引入有界发送队列解耦慢客户端反压。
      4. 拆分 `global_agent` / `global_agent_helper` 子池（例如不超 `global_llm` 的 50%），为 `_stream_turn` 加整流总超时。
    - **优点**：DB 写压力降 2 个数量级，慢客户端/慢库不再拖死 `global_llm`；**缺点**：极端 `SIGKILL` 可能丢失最近 300ms 未 flush 的纯展示 delta（不影响业务一致性）。
  - **方案 B（仅轮末落库最终文本，历史事件不含逐 delta）**
    - **改动点**：流式推送时完全不持久化 `delta`，仅持久化 `message`/`thinking_summary`/`tool_call`/`tool_result`/`done` 等语义事件。
    - **优点**：最简单、数据库体积最小；**缺点**：无法逐 token 精确回放打字机历史。
- **验收标准**：单轮 3,000 个 delta 输出期间，`agent_conversation_event` 事务提交次数 `<40`；模拟客户端暂停读取 10s 不无限占用 `global_llm` 槽位。

---

### `#46` [P0] `[延续 + 重大新发现]` Agent 20 文件串行预加载（80 SQL）、同步解析未用 `middle_json`、向量常驻 ~6.5 GB

- **精确代码定位**
  - `xijuan_agent/router.py:347-361`（先查 20 条完整 `File` ORM 含 `config_snapshot`）
  - `xijuan_agent/agent.py:503-545`（串行循环再查 20 次 `File` 整行 + 20 次 `load_extraction_snapshot`；`parse_sections` 算完 `section_count` 直接丢弃）
  - `service/extraction_snapshot.py:101-125`（全量拉出 `middle_json` 并持 DB 连接在主循环同步执行 `build_page_projection`）
  - `xijuan_agent/tools.py:569-582, 687-701`（20 个文件的 `FileVectorIndex` 全缓存在本轮上下文，无上限；同 `query_text` 调 **20 次** `get_embeddings()`）
- **根因与触发条件**
  1. **最多 80 条串行 SQL 且全程占 1 条 DB 连接**，60 并发请求即打满 `50+10` 连接池。
  2. **重大新发现**：`xijuan_agent/*.py` 对 `page_projection` **零引用**，但每次提问仍把 20 份大 PDF 的 `LONGTEXT middle_json` 从 MySQL 拉出并在主循环持连接同步 `json.loads` + 遍历全页树，随后白白丢弃。
  3. **向量内存炸弹**：20 文件 × 20,000 子块 × 4096 维 float32 ≈ **~6.5 GB/轮常驻内存**（叠加 `#29` 的加载峰值），无跨会话共享缓存与 LRU 上限；且 `search_vector_db` 在 `for item in files:` 循环内重复调 20 次 `get_embeddings`。
- **影响面与实证依据**
  - 静态逐行核实与全仓 grep 确认（`page_projection` 在 `xijuan_agent/` 零命中）。
- **详细修改优化建议**
  - **方案 A（推荐直接落地）**
    - **改动点**：
      1. `load_extraction_snapshot` 增加 `include_middle_json: bool = True`，Agent 路径传 `False`（使用列投影跳过 `middle_json` 读取与 `build_page_projection`）；`split_md_by_pages` 移出 DB 会话按需执行。
      2. 复用 `router.py` 已查的轻量 `File` 元数据（仅投影 5 列），批量 `IN` 查询而非 20 次串行循环；缓存 `sections` 避免重复 `parse_sections`。
      3. `search_vector_db` 先只调 **1 次** `get_embeddings([query_text])` 再分发给各文件；向量检索结合 `#29` 全局 LRU 或跨多文件默认直走 Milvus ANN，禁止单轮无上限驻留 20 个全量矩阵。
    - **优点**：预加载 SQL 从 80 条降至 ~5 条、消除无用 `middle_json` 传输与主循环冻结、Embedding 成本降 20 倍；**缺点**：无。
- **验收标准**：引用 20 个大文件发起 Agent 提问时，`SELECT` 不包含 `middle_json` 列；`search_vector_db` 仅调用 `get_embeddings` 1 次。

---

### `#47` [P1] `[延续 E17 + 新发现]` Agent 首轮无锁（`E17`）、`conversation_id` 大小写绕过内存锁、无全局活跃会话上限

- **精确代码定位**
  - `xijuan_agent/router.py:60, 363-390, 487-492`（`conversation_id` 未 `.strip().lower()`；首轮 `turn_lock=None` 并在进入流之前就已下发 ID）
  - `service/agent_conversation_service.py:38-52`（`_CONVERSATION_TURN_LOCKS: WeakValueDictionary`）
- **根因与触发条件**
  1. 首轮创建尚无 `payload.conversation_id`，跳过加锁并立刻在首个 SSE 交付新 ID，导致第二轮续聊可并行进入，造成事件交错与 `model_state` 后写覆盖。
  2. MySQL `utf8mb4` 默认排序规则（`*_ci`）大小写不敏感：传入 `"abc-123"` 与 `"ABC-123"` 命中同一 DB 行，却在 Python `WeakValueDictionary` 中拿到**两把不同的锁**！
  3. 无 `max_active_agent_sessions` 全局闸门，大量请求可先全量预加载快照再堆积在 `global_llm` 队列。
- **影响面与实证依据**
  - **已复现 `E17`**：首轮 200、续聊 200、第三轮 409。
  - **已实证 `N12`**：`try_acquire_conversation_turn_lock('abc-123')` 与 `'ABC-123'` 同时成功（`case_variant_both_acquired: true`）。
  - **正向核实**：使用 `WeakValueDictionary` + 非阻塞 `try_acquire`，**无字典内存泄漏与经典 per-key lock cleanup race**。
- **详细修改优化建议**
  - **方案 A（推荐直接落地）**
    - **改动点**：
      1. `AgentRunRequest.conversation_id` 校验严格 UUID 并统一归一化 `.strip().lower()`。
      2. 首轮请求**先在内存预生成 UUID 并取得 `turn_lock`**，然后再调用 `begin_turn()` 与向外发送 SSE ID。
      3. 增加 `max_active_agent_sessions` 全局并发闸门（超限直接返回 HTTP 429）。
    - **优点**：彻底闭合首轮并发与大小写绕过漏洞；**缺点**：仅单进程有效（多实例需切换 DB 租约或 Redis 锁）。
- **验收标准**：`E17` 首轮未结束时续聊立即返回 409；大小写混合同 UUID 并发请求返回 409。

---

### `#48` [P1] `[本次新发现]` Agent SSE 断连 4 处竞态、标题丢更新与追问接口并发击穿烧 token

- **精确代码定位**
  - `xijuan_agent/router.py:35-52, 493-500, 515-654`（`AgentStreamingResponse`、`title_task`）
  - `xijuan_agent/agent.py:703, 878-880` & `xijuan_agent/context.py:1230-1236`（缺 `aclosing`、`window.close()` 吞取消）
  - `service/agent_conversation_service.py:318-334, 470-543, 763-859`（`update_conversation`、`generate_title`、`generate_follow_up_questions`）
- **根因与触发条件**
  1. **先解锁再写取消终态**：`AgentStreamingResponse` 先 `body_iterator.aclose()` 触发 `finally: release_turn_lock()`，再调用 `persist_cancelled_turn()`，新续聊可在无锁空窗抢入。
  2. **`GeneratorExit` 漏取消 `title_task`**：`router.py:636` 仅捕 `CancelledError`，`aclose()` 注入 `GeneratorExit` 时 `title_task` 变孤儿任务继续占 `global_llm`；内层 `agent_stream`/`_stream_turn` 未用 `aclosing` 延迟释放令牌；`source.aclose()` 未 shield。
  3. **标题窄窗口 TOCTOU 竞态与无截断**：`generate_title` 已在 LLM 调用前与写回前两次检查 `title_edited` 和 `title_generation_count`，但 `update_conversation` 与 `generate_title` 均无 `FOR UPDATE` 且缺原子条件 `UPDATE ... WHERE title_edited=0 AND title_generation_count=:n`，`session.get()` 到 `commit()` 的窄窗口内（`REPEATABLE READ`）仍存在丢更新覆盖风险；prompt 未截断（最高 6 万字）；`await title_task` 拖住 `done` 与 `turn_lock`，且建在 `token_usage_scope` 外未计费。
  4. **追问并发击穿**：`POST .../suggestions` 无 `(conversation_id, turn_id)` single-flight 合并与负缓存，并发 N 次请求调 N 次 LLM 丢弃 N-1 份，失败/空数组也不缓存导致重复烧 token。
- **影响面与实证依据**
  - 静态逐行核实。
- **详细修改优化建议**
  - **方案 A（推荐直接落地）**
    - **改动点**：
      1. 调整 `router.py` 关闭顺序：先在 `shield + asyncio.timeout(3.0)` 内完成 `source.aclose()` 与 `persist_cancelled_turn()`，**最后**再 `release_turn_lock()`。
      2. `_event_stream` 改 `finally` 取消并 `await title_task`；内层生成器全包 `contextlib.aclosing`。
      3. `generate_title` 改条件 `UPDATE ... WHERE conversation_id=:id AND title_edited=0 AND title_generation_count=:n`，截断单条问题长度（如 500 字），纳入 `token_usage_scope`，或改为彻底异步不阻挡 `done`。
      4. `suggestions` 增加基于 `(conversation_id, turn_id)` 的 single-flight `WeakValueDictionary[key, Task]` 与短 TTL（如 60s）负缓存。
    - **优点**：消除断连竞态、孤儿任务、标题覆写与追问重复扣费；**缺点**：无。
- **验收标准**：断连瞬间新续聊不会抢入取消终态写入之前；用户改名后异步标题任务返回不覆盖新标题；5 路并发请求同一 `turn_id` 的 `suggestions` 仅调用 LLM 1 次。

---

### `#49` [P1] `[延续 + 深化]` Agent 30 天清理反向锁序死锁与 TOCTOU；详情/追问全量读历史缺索引；无删除接口

- **精确代码定位**
  - `service/agent_conversation_retention_service.py:24-56`（先查后删无锁；顺序 **`attachment → event → conversation`**；无 `LIMIT` 单事务；启动时同步跑）
  - `service/agent_conversation_service.py:55-102`（每次启动无 `WHERE` 全表迁移扫描）
  - `service/agent_conversation_service.py:294-306, 373-414, 768-778, 829-840`（`get_model_state`、详情、追问全量拉取全部历史事件含全部历史 `model_state`）
  - `model/tables.py:81-83`（仅 `(conversation_id, event_id)`，缺 `(conversation_id, event_type, event_id)` 与 `(conversation_id, turn_id, event_type)`）
- **根因与触发条件**
  1. **严格反向锁序死锁**：线上写入顺序为 `conversation(FOR UPDATE) → event/attachment`，而清理任务顺序为 `attachment → event → conversation`，两者并发操作同一临界会话时构成经典 InnoDB 死锁。
  2. **TOCTOU 误删 + 单事务阻塞**：先查旧 ID 列表再删（不复查 `updated_at < cutoff`、不跳过活跃 `_CONVERSATION_TURN_LOCKS`）；无 `LIMIT` 单事务删大量含 `MEDIUMBLOB` 的附件易爆 `max_allowed_packet` 与启动卡顿。
  3. **历史膨胀与无删除接口**：每轮重复保存完整 `model_state` 快照；列表无 `(updated_at, created_at, conversation_id)` 匹配索引；未提供会话删除/导出 API；删 `File` 不级联清理附件。
- **影响面与实证依据**
  - 静态逐行核实。
- **详细修改优化建议**
  - **方案 A（推荐直接落地）**
    - **改动点**：
      1. 保留清理改为按批循环（`ORDER BY conversation_id LIMIT 100`），每批用 `SELECT conversation_id FROM agent_conversation WHERE updated_at < :cutoff ORDER BY conversation_id LIMIT 100 FOR UPDATE SKIP LOCKED` 锁父行（与写入保持同序！），剔除活跃锁中 ID 后直接 `DELETE FROM agent_conversation`（利用已有 `ON DELETE CASCADE`），每批立即 `commit()`。
      2. 启动时仅清少量或交给后台定时循环异步运行；`migrate_legacy_agent_conversations` 改分批且仅查未迁移行。
      3. `agent_conversation_event` 补建复合索引 `(conversation_id, event_type, event_id)` 与 `(conversation_id, turn_id, event_type)`；最新 `model_state` 单独存储（仅留最新 1 份），详情接口过滤 `event_type != 'model_state'` 并支持游标分页。
      4. 补齐 `DELETE /agent/conversations/{id}` 接口。
    - **优点**：彻底消除死锁、TOCTOU 误删与启动阻塞，会话详情加载提速数倍；**缺点**：需增补 2 个复合索引。
- **验收标准**：清理任务并发续聊临界会话无 1213 死锁且不误删活跃会话；详情接口不再全量回传所有历史 `model_state`。

---

### `#50` [P1] `[本次新发现]` Agent `context.py`/`tools.py`/`skills.py` 高频主循环 CPU 阻塞、无工具超时、附件缓存被抵消

- **精确代码定位**
  - `xijuan_agent/context.py:36-61, 138-144, 197-208, 594, 639, 883-906, 978-1000`
  - `xijuan_agent/agent.py:159-173, 227-253, 341-351, 683-685, 750`
  - `xijuan_agent/tools.py:320-359, 379-436, 651-656, 741-751`
  - `xijuan_agent/skills.py:83, 103-162`
  - `xijuan_agent/router.py:219, 251, 278` & `utils/auth_middleware.py:202`
- **根因与触发条件**
  1. **无缓存 `tiktoken` 与重复算力**：`estimate_tokens` 无消息级缓存；`agent.py:683,685` 连续重复算 2 次；有真实 `usage` 仍无条件估算；`mask_old_observations` 与 `_select_force_cutoff` 呈 $O(G \times N)$；`_truncate_markdown_to_tokens` 每加一行重算整段呈 $O(L^2)$；`plan_compaction` 重复 4 次序列化、`sha256` 未剥离图片 base64、`deepcopy` 整份前缀。
  2. **工具层同步阻塞与缺限额**：`search_context`/`search_rule`/`search_chunk_db` 均为零 `await` 伪 async（20 文件 ≈ 1.5s 冻结）；`compact_html_table` 主循环 `HTMLParser` + 3 遍正则；`_json_result` 二分截断反复 `json.dumps` + `count_tokens`；无单轮 tool call 数量上限与单工具超时；`skills.py` 每次同步读盘无缓存；`GET /agent/files` 前导 `%` `ilike` 全表扫。
  3. **附件缓存失效**：`GET /agent/conversations/{id}/attachments/{att_id}` 返回 `Cache-Control: private, max-age=3600`，但被 `AuthMiddleware:202` 无条件追加 `cache-control: no-store` 抵消，每次切换会话重复从 MySQL 拉 `MEDIUMBLOB`。
- **影响面与实证依据**
  - 静态核实。**正向核实**：`xijuan_agent/calculator.py` AST + `Decimal` 安全（无 `9**9**9` 爆炸，仅 `log(10, 1+1e-20)` 未包装 `ZeroDivisionError` 等 P3 细节）；`8bd3564` VL 数据卸载为纯内存占位符替换，无写盘/磁盘泄漏风险；技能激活已改尾部内联注入消除旧竞态。
- **详细修改优化建议**
  - **方案 A（推荐直接落地）**
    - **改动点**：
      1. 为消息缓存 `_agent_tokens`；仅在 `not usage` 时估算；`_truncate_markdown_to_tokens` 改二分/按行累加；`sha256` 脱敏图片 base64；重度 `plan_compaction` / 伪 async 检索 / `compact_html_table` 移入 `asyncio.to_thread`。
      2. 限制单轮 tool call 上限（如 `<= 10`）与单工具 `asyncio.wait_for` 超时（如 30s）；`skills.py` 按 `mtime` 内存缓存。
      3. `AuthMiddleware:202` 改为「响应尚未设置 `cache-control` 时才设为 `no-store`」（`setdefault`），释放附件私有缓存。
    - **优点**：长对话压缩与工具执行不再冻结主循环，附件不再反复拖库；**缺点**：无。
- **验收标准**：切换已加载附件的 Agent 会话时命中浏览器缓存（不重复拉 `MEDIUMBLOB`）；长上下文压缩期间 `/health` 延迟 `<20ms`。

---

## 第 8 章：数据库引擎、Schema 索引、InnoDB 锁与路由配置管理（`#51` – `#56`）

---

### `#51` [P0] `[本次新发现]` `aiomysql` 缺网络超时与密码编码；4 个流式接口 `Depends(get_db)` 长/双连接占用

- **精确代码定位**
  - `model/database.py:13-37`（`_build_database_url()`、`create_async_engine` 无 `connect_args`、`isolation_level`）
  - `model/database.py:54-56`（顶层无效 `@property def engine()`）
  - `model/database.py:59-68`（`get_db()` 对只读请求多余 `commit()`，且仅 `except Exception` 不捕 `CancelledError`）
  - `service/init_service.py:30-31`（密码未转义且无 `connect_args`）
  - 4 个流式接口：`blue_print/file_router.py:612, 665, 811, 968, 1080, 1088`（**双连接占用**）、`blue_print/extraction_router.py:823-857`、`blue_print/analysis_router.py:754-816`
- **根因与触发条件**
  1. **底层超时全缺失**：`aiomysql 0.3.2` 仅支持 `connect_timeout`（不支持 `read_timeout`/`write_timeout`），默认不设建连超时、会话级执行/网络超时与客户端 `wait_for` 兜底时，遇 MySQL 网络抖动/TCP 半开，连 `pool_pre_ping=True` 的 `SELECT 1` 都会无限挂起；60 个连接槽位被耗尽后全站 10s 报 `QueuePool limit reached`。
  2. **密码未编码**：含 `@:/#?%` 的强密码直接拼进 DSN URL 导致解析崩溃无法启动。
  3. **FastAPI 0.128 流式长/双连接**：`yield` 依赖默认直到 `StreamingResponse` 彻底消费完毕才关闭！
     - `POST /file/parse?mode=stream` 与 `POST /file/{id}/retry/{stage}?mode=stream` 在签名注入 `Depends(get_db)`，而生成器内部又各自开新 `session_factory()`，导致排队与全 6 阶段执行期间**同时占用 2 条 DB 连接**；
     - `POST /extraction/test/stream` 与 `POST /analysis/test/stream` 把 `get_db()` 闭包裹进生成器，跨 60–180s LLM/VL 流式等待始终占着连接（15–30 个并发调试流即可拖垮连接池，对比 `POST /analysis/run` 已正确避开 `Depends(get_db)`）。
- **影响面与实证依据**
  - 静态核实（已查阅 `fastapi 0.128.0` 依赖生命周期与 4 条路由完整源码）。
- **详细修改优化建议（多方案对比）**
  - **方案 A（推荐直接落地）**
    - **改动点**：
      1. `_build_database_url()` 与 `init_service.py:30` 改用 `sqlalchemy.engine.URL.create(...)`；`create_async_engine` 增加 `connect_args={"connect_timeout": 5, "init_command": "SET SESSION max_execution_time=30000, lock_wait_timeout=15, innodb_lock_wait_timeout=10, net_read_timeout=30, net_write_timeout=30"}`（严禁传 `aiomysql 0.3.2` 不支持的 `read_timeout`/`write_timeout`），客户端关键查询辅以 `asyncio.wait_for` + `invalidate()` 兜底。
      2. **4 个流式接口全部移除路由级 `Depends(get_db)`**（或使用 FastAPI 0.121+ `Depends(get_db, scope="function")`），仅在真正读写 DB 的短临界区开启会话，**绝不跨 LLM/VL/MinerU 等待持连接**。
      3. `get_db()` 将 `except Exception:` 改为 `except BaseException:`；新增只读 `get_readonly_db()` 去除多余 `commit()`；修复 `model/database.py:54` 无效 `@property`。
      4. 高并发写删场景下评估将 `isolation_level` 改为 `"READ COMMITTED"`（配合业务验证，大幅减少 Gap Lock 死锁与 Undo 膨胀）。
    - **优点**：彻底消除连接池半开挂死与流式占池雪崩；**缺点**：切 `READ COMMITTED` 前需回归测试所有依赖 `REPEATABLE READ` 的并发逻辑（如 `#48` 修复前勿盲切）。
- **验收标准**：同时开启 20 个慢 `/extraction/test/stream` 时，SQLAlchemy 连接池 `checkedout` 保持 `0`；流式上传/重试期间连接占用不翻倍。

---

### `#52` [P0] `[本次新发现]` `doctype` 强制删除未提交事务内同步删 Milvus/PDF；批删 AB-BA 死锁；4 个冗余 `ix_*_file_id` 索引

- **精确代码定位**
  - `blue_print/doctype_router.py:528-571, 595, 612-613`（`_delete_one_type`、`batch_delete_types`）
  - `blue_print/file_router.py:502-526`（`batch_delete_files` 未排序）
  - `model/tables.py:281, 300, 463, 484`（`file_table`、`file_chunk`、`extraction_result`、`analysis_result` 冗余单列 `ix_*_file_id`）
  - 高并发「先查后插」：`extraction_service.py:3897-3924`、`analysis_service.py:709-736`、`analysis_run_service.py:386-411`、`parse_service.py:91-110`、`doctype_router.py:217-243, 395+, 1410+`
- **根因与触发条件**
  1. **`_delete_one_type` 长事务外部销毁**：在未提交事务内执行 6 表 `DELETE ... WHERE file_id IN (...)` 后，**在 `await db.commit()` 之前**直接同步循环新建 `MilvusClient().connect()` + 逐个 `delete_by_file_id` + 逐个磁盘 `unlink`。一旦 Milvus 慢/抖动，X 锁与间隙锁持有数十秒至数分钟导致全站 1205 锁超时；一旦后续 `commit()` 失败回滚，MySQL 记录复活但向量与 PDF 已永久销毁！
  2. **AB-BA 死锁**：`batch_delete_files` 与 `batch_delete_types` 未对 `file_ids`/`type_ids` 去重排序，两请求分别传 `[f1, f2]` 和 `[f2, f1]` 必撞 1213 死锁。
  3. **100% 冗余二级索引**：上述 4 张表复合主键均以 `file_id` 打头，再建单列 `ix_*_file_id(file_id)` 只会倍增每次写入/删除的二级索引维护与 RR 间隙锁冲突。
- **影响面与实证依据**
  - 静态逐行核实（与 `#04`、`#28`、`#39` 相互放大）。
- **详细修改优化建议**
  - **方案 A（推荐直接落地）**
    - **改动点**：
      1. `doctype_router._delete_one_type` 严格遵循「先短事务 `DELETE`（按 `sorted(file_ids)` 每批 100–500）→ `await db.commit()` → 后 `BackgroundTasks`（或异步清理表）批量删 Milvus 与 PDF」（对齐 `file_router.py:946-948`）。
      2. 所有批量删除入口先 `sorted(set(ids))` 并限制批量上限（`type_ids <= 50`、`file_ids <= 200`）。
      3. 删除 4 个冗余单列 `ix_*_file_id` 索引；为 `file_chunk` 评估补 `(file_id, chunk_index)` 避免排序。
      4. 所有幂等写库逐步改为 MySQL `INSERT ... ON DUPLICATE KEY UPDATE`。
    - **优点**：消除事务内外部 I/O 毁数据与 AB-BA 死锁，降低子表写锁开销；**缺点**：删除冗余索引需在低峰执行 DDL（MySQL 8.0 支持 `INPLACE`）。
- **验收标准**：`force=true` 删除含 50 个文件的类型时，在 `db.commit()` 前注入异常，Milvus 向量与物理 PDF 均完好无损；乱序并发批删无 1213 死锁。

---

### `#53` [P0] `[延续 + 深化]` 核心表缺失复合索引、`/file/list` `page_size=0` 除零、大列 `config_snapshot`/`middle_json` 拖库

- **精确代码定位**
  - `model/tables.py:250-252`（`files` 仅有单列 `ix_files_type_id`，缺 `progress`/`create_time` 组合索引）
  - `model/tables.py:118-136`（`invocation_log` 仅 6 个单列索引，缺复合索引）
  - `blue_print/file_router.py:92-147`（`GET /file/list`：`page`/`page_size` 无校验、`:125` 除零、`select(FileModel)` 全列读含 `config_snapshot`）
  - `blue_print/file_router.py:165-209`（`GET /file/processing` 硬截断 500 条无游标/截断标识）
  - `blue_print/file_router.py:274-474`（`GET /file/stats` 5 趟无缓存全表聚合）
  - `blue_print/file_router.py:842-863`（`GET /file/{id}/status` 全列读含 `config_snapshot`）
  - `blue_print/file_router.py:1249-1353`（`/content`、`/outline` 全列读出无用 `middle_json`；`/outline` `tree_content` 按树深倍增内存；`/recompute_page_mapping` 主循环同步 CPU；`/tables`/`/chunks` 无分页；`/analysis` 查全量历史版本）
- **根因与触发条件**
  - 2s 前端轮询 `/file/processing` 与 `/file/list`、统计页 `/file/stats`（5 条聚合含 31 列 `TIMESTAMPDIFF`）均在 `files` 上触发全表扫描 + filesort；同时 `/file/list` 与 `/file/{id}/status` 每次都将庞大的 `config_snapshot` JSON 拖出并反序列化；传 `page_size=0` 且 `total>0` 直接触发 `ZeroDivisionError` 500，传 `page_size=100000` 可拖垮内存。
- **影响面与实证依据**
  - **已实证 `N05`**：源码 `file_router.py:125` `(total + page_size - 1) // page_size` 在 `total>0, page_size=0` 下必抛 `ZeroDivisionError`（离线替身在 `:123` 因替身缺 `scalars()` 先抛属性错，源码行 125 表达式已直接核实）。
- **详细修改优化建议**
  - **方案 A（推荐直接落地）**
    - **改动点**：
      1. **索引补齐**（先在隔离库用 `SHOW INDEX` 与 `EXPLAIN ANALYZE` 确认）：
         - `files`：`ix_files_progress_create (progress, create_time, file_id)`、`ix_files_type_progress_create (type_id, progress, create_time, file_id)`、`ix_files_create (create_time, file_id)`（或按实际筛选分布择优）；
         - `invocation_log`：`(kind, created_at, log_id)`、`(status, created_at, log_id)`、`(type_id, created_at, log_id)`；
         - `agent_conversation_event`：`(conversation_id, event_type, event_id)`、`analysis_task`：`(status, created_at)`。
      2. `GET /file/list` 加 `page: Query(1, ge=1, le=100000)`、`page_size: Query(20, ge=1, le=100)`；`/list` 与 `/status` 改为显式列投影排除 `config_snapshot`/`input_params`。
      3. `GET /file/processing` 返回 `truncated`/`total` 或支持游标；`/file/stats` 按 `range` 加 15–60s 进程内 TTL 缓存 + `asyncio.Lock` singleflight。
      4. `/content` 与 `/outline` 排除 `middle_json`，`/outline` 增加 `include_tree_content: bool = False`；`/tables`/`/chunks` 增加可选分页；`/extraction`/`/analysis` 仅投影 `FileModel.config_snapshot` 并按实际 `rule_version` 过滤版本表。
    - **优点**：高频查询扫描行数与网络/序列化字节骤降一个数量级；**缺点**：新增二级索引有极轻微写放大，须结合 `EXPLAIN` 取舍。
- **验收标准**：`GET /file/list?page_size=0` 返回 422；10 万行测试库下 `/file/processing` 与 `/file/list` 命中索引且无 filesort，返回体不含 `config_snapshot`。

---

### `#54` [P1] `[本次新发现]` 12/18 张表无 TTL 无限增长、`invocation_log` 存 3 份请求体、持管线槽跑 9 SQL

- **精确代码定位**
  - `blue_print/analysis_router.py:692-700`（同时存 `body`、`raw_body`、`parameters` **3 份完整请求体**）
  - `blue_print/invocation_router.py:34, 51-52`（列表虽排除 `request_input`/`result` 但**漏排 `parameters`**，且 `biz_ids` 无截断）
  - `service/invocation_log_service.py:24-41, 64, 82-165`（`track_file_call` 在 `global_pipeline` 槽位内跑 3 次独立事务 / 9 条 SQL，含重复查 3 次全列 `File` 与全历史 `AnalysisRuleVersion`；`error` 字段未截断 64 KB）
  - `blue_print/file_router.py:570-573, 610-613, 824-825, 1078-1081, 1099-1100, 1122-1125`
- **全库 18 张表 TTL 盘点清单**
  - **已有 TTL（3 张）**：`agent_conversation`、`agent_conversation_event`、`agent_conversation_attachment`（30 天，但见 `#49`）。
  - **元数据/配置表（3 张，低增长）**：`doc_type`、`project`、`type_param`（以及主配置 `extraction_field`/`analysis_rule`）。
  - **无 TTL 无限增长（10 张数据表 + 2 张版本表 = 12 张）**：`files`、`file_content`、`file_table`、`file_chunk`、`extraction_result`、`analysis_result`、**`invocation_log`（增长最快/单行最大！）**、**`analysis_task`（双份存大结果）**、`extraction_field_version`、`analysis_rule_version`（外加配置本体 `extraction_field`/`analysis_rule` 人工管理）。
- **影响面与实证依据**
  - 静态逐行核实；大批量 `/analysis/run` 调用下 `invocation_log` 存储与 JSON 序列化 CPU 均被放大 3–5 倍。
- **详细修改优化建议**
  - **方案 A（推荐直接落地）**
    - **改动点**：
      1. `analysis_router.py:692-700` 去重：不再存双份 `body+raw_body`；`parameters` 仅存轻量摘要（`mode/source/item_count/biz_ids[:20]`）；`invocation_router.py:51` 列表接口排除 `parameters` 列。
      2. 将 `finalize_file_log` 移出 `global_pipeline` 槽位（注意必须绑定本次 `run_version` 快照，防读取到下一次重试数据），复用内存结果避免重复查 3 次 `File` 与全历史版本；`error` 改用 `format_exception` 截断至 4000 字符。
      3. 新增后台定时分批清理任务（如 `invocation_log` 保留 30–90 天、`analysis_task` 保留 7–30 天，按 `ORDER BY created_at LIMIT 500` 分批短事务删除，可配置关闭/天数）。
      4. 长期可将 `file_content.middle_json` 与 `agent_conversation_attachment.image_bytes` 评估外置对象存储（MinIO/OSS）。
    - **优点**：数据库体积受控、列表查询提速数倍、管线槽位释放提前；**缺点**：历史日志超 TTL 后不可再查（需与合规/审计要求确认保留天数）。
- **验收标准**：`POST /analysis/run` 落库 `invocation_log` 后体积降为原来的 ~1/3；`GET /invocations` SQL 投影不含 `parameters`/`request_input`/`result`。

---

### `#55` [P1] `[本次新发现]` Pydantic Schema 与路由参数系统性边界校验缺失总表

- **精确代码定位与建议约束总表**

| 级别 | 位置 | 字段 / 参数 | 当前校验 | 风险 | 建议安全约束 |
|---|---|---|---|---|---|
| **P0** | `blue_print/file_router.py:94-95` | `GET /file/list`: `page`, `page_size` | 无 | `page_size=0` 除零 500；负值 SQL 错；极大值拖库 OOM | `page: ge=1, le=100000`；`page_size: ge=1, le=100` |
| **P0** | `model/schemas.py:957` | `AnalysisRunRequest.items` | 仅 `min_length=1` | 数万 item 爆协程、内存与 `max_allowed_packet` | `min_length=1, max_length=200`（可配置） |
| **P0** | `model/schemas.py:1144` | `BatchDeleteRequest.file_ids` | `List[str]` | 超长单事务 + 死锁 + 上万后台清理 | `min_length=1, max_length=200`，元素 `max_length=64` |
| **P0** | `model/schemas.py:629-657` | `vl_config.*` | 无 | `max_concurrent=0` 挂死；大网格/极大 `thumb_scale` OOM | 见 `#37` 逐项范围 |
| **P1** | `model/schemas.py:238, 263` | `DocTypeBatchDeleteRequest.type_ids` / `BatchAssignProjectRequest.type_ids` | 无上界 | 级联大事务卡死 DB 与 Milvus | `min_length=1, max_length=100` |
| **P1** | `model/schemas.py:1066-1070` | `SearchRequest.top_k`, `query`, `file_id`, `score_threshold` | 无上界/无正则 | Milvus 注入（`N05`）、拉巨量文本、`NaN` | `top_k: 1..100`、`query: 1..4000`、`file_id: ^[a-zA-Z0-9_-]{1,64}$`、有限数 |
| **P1** | `model/schemas.py:298-306` | `FileContextQueryRequest.context_before/after`, `query`, `file_id` | 仅 `ge=0` | 高频词 + 大窗口 GB 级 OOM | `context_*: 0..5000`、`query: max_length=2000`、`file_id: max_length=64` |
| **P1** | `model/schemas.py:205-207` | `ExportPayload.params/fields/rules` | 无上界 | 超大 JSON 导入炸事务与版本表 | `params<=200`、`fields/rules<=500` |
| **P1** | `model/schemas.py:856-862, 956` | `AnalysisRunItem.field_values/rule_ids/params` | 无条目/大小上限 | 巨型 dict 撑爆内存、prompt 与日志 | 限制键数 `<=500` 与单值字节上限 |
| **P2** | `model/schemas.py:63, 96-98, 387-391, 412-440, 756-765, 1016-1052` | `enabled`/`use_llm`/`is_advanced`、BM25 `top_k`、`table_match_max_results`、`CopyConfigsRequest.*`、`ExtractionFieldCreate.*` | 部分缺 `0..1`/上界 | 运行期才报错或配置膨胀 | 布尔整型 `0..1`、`top_k/max_results: 1..200`、ID `max_length=64` |

- **已有良好边界（保持）**：`GET /invocations`（`1..100`）、`GET /doctype/list` 分页（`1..500`）、`xijuan_agent/router.py`（`<=50/100`）、`empty_retry_count`（`1..10`）。
- **详细修改优化建议**：集中补齐上述 `Field` / `Query` 约束，并通过单测覆盖超界/0/负值/非法字符返回 **HTTP 422**；注意对存量调用方确认 `items`/`file_ids`/`top_k` 上限阈值。

---

### `#56` [P1] `[本次新发现]` `copy_from`/`import` ID 竞态 500、`autoflush` 写脏 V1、改名漏 `TypeParam`、删配置锁序反转

- **精确代码定位**
  - `blue_print/doctype_router.py:274-330`（`PUT /doctype/{type_id}` 改名漏更新 `TypeParam.type_id`；全量加载历史版本 JSON 改写）
  - `blue_print/doctype_router.py:405-428, 746-773, 827-869, 892-914, 1117, 1130-1181, 1211-1242, 1256-1298, 1322-1344`
  - `model/database.py:45-49`（未关 `autoflush`）+ `model/tables.py:488-543`（`before_flush` 钩子 `_snapshot_new_config_rows`）
  - `blue_print/extraction_router.py:244, 376, 533-560`、`blue_print/analysis_router.py:123, 194, 329-340`
- **根因与触发条件**
  1. **副本 ID 竞态 500 + 超列宽截断缺失**：`copy_from`/`import` 无锁全表读所有 `field_id`/`rule_id` 内存算 `A_0002` / `_copy_N` 后插入且不捕 `IntegrityError`，并发必 500；`import` 拼接 `_copy_{suffix}` 未按 `VARCHAR(100)` 截断会报 DataError 1406。
  2. **`autoflush` 写脏 V1**：`import` 添加 `new_field` 后，在 `:1236-1240` 重映射进阶字段 `depend_fields` **之前**执行了 `:1222` `select(ExtractionField)`，触发 `autoflush` 与 `before_flush` 钩子，把未重映射的旧依赖固化进 `ExtractionFieldVersion` V1！
  3. **改名漏 `TypeParam`**：重命名 `type_id` 更新了文件/字段/规则/版本表，却漏掉 `TypeParam.type_id`，导致该类型入参定义孤立丢失。
  4. **锁序反转与竞态**：`delete_field`/`delete_rule` 未锁父行且**先删子表再删父表**（与 `upsert`/`rename` 先父后子相反，易死锁）；`upsert` 并发新建不存在 ID 在 RR 间隙锁下可能 1213 死锁（仅捕 `IntegrityError` 未捕 1213/1205）；指定版本编辑缺乐观锁（静默 Lost Update）。
  5. **正向核实**：版本号递增本身已对父表加 `with_for_update()`（非无锁 `MAX(version)+1`）。
- **影响面与实证依据**
  - 静态逐行核实。
- **详细修改优化建议**
  - **方案 A（推荐直接落地）**
    - **改动点**：
      1. `PUT /doctype/{type_id}` 补全 `update(TypeParam).where(TypeParam.type_id == old_type_id).values(type_id=new_type_id)`；历史版本表改用 SQL `JSON_SET` 原地更新。
      2. `import` 中在 `with db.no_autoflush:` 下先完成全部字段 ID 生成与进阶依赖重映射后再 `flush()` 触发版本快照。
      3. `copy_from`/`import` 对 `IntegrityError` 增加有限重试（或使用进程/DB 咨询锁），`_copy_{suffix}` 严格截断保留总长 `<= 100`；`TypeParam` 改为批量预读；`upsert` 捕获 1213/1205 短重试。
      4. `delete_field`/`delete_rule` 统一改为「先 `SELECT ... FOR UPDATE` 锁父行 → 再删子表 → 再删父行」。
      5. 指定版本编辑增加 `expected_updated_at`（或 `If-Match`）乐观锁校验。
    - **优点**：消除静默配置损坏、孤儿入参与死锁；**缺点**：乐观锁需前端配合透传 `updated_at`。
- **验收标准**：导入含进阶依赖字段的 JSON 后，`ExtractionFieldVersion` V1 中的 `depend_fields` 均为新重映射 ID；重命名 `type_id` 后原 `TypeParam` 仍可正常查询。

---

## 第 9 章：前端并发放大与浏览器侧瓶颈（`#57` – `#60`）

---

### `#57` [P0] `[本次新发现]` HTTP/1.1 同源 6 连接被批量 XHR + 后台 Agent 流 + 常驻日志 SSE 打满致整站假死

- **精确代码定位**
  - `ui/js/app.js:273`（`pdfFiles.forEach(file => this.uploadFile(...))` 瞬间齐发 N 个 XHR）
  - `ui/js/agent.js:95-111, 1360, 1594, 1779-1807`（切对话 `detachCurrentRun()` 不中止后台 `/agent/stream`；`watchConversationTitle` 每 1s 拉完整对话详情）
  - `ui/js/log-viewer.js:129, 158-161`（后台 tab 常驻 `EventSource('/log/stream')`，断网原生 3s 无限无退避重连）
- **根因与触发条件**
  - HTTP/1.1 下浏览器对同一 `scheme+host+port` 严格限制 **6 条并发 TCP 连接**。拖入 ≥6 个大 PDF、或在 Agent 页连续切换跑多个对话、或同时打开日志 SSE 标签页后，6 个连接槽位被瞬间吃光，后续所有短请求（状态查询、翻页、配置、甚至登出）全部 `Stalled` 假死；同时多标签页按倍放大后端轮询压力。
- **影响面与实证依据**
  - 静态核实（浏览器标准 HTTP/1.1 行为 + 前端源码核对）。
- **详细修改优化建议（多方案对比）**
  - **方案 A（前端并发治理，推荐必改）**
    - **改动点**：
      1. `app.js` 批量上传引入有界并发池（如 `MAX_CONCURRENT_UPLOADS = 2`），其余卡片显示「等待上传」。
      2. `agent.js` 限制 `backgroundRuns` 并发流上限（如最多 2 条，超限提示先等待或显式取消）；`watchConversationTitle` 改为每 3s 查轻量元信息接口并监听 `visibilitychange`。
      3. `log-viewer.js` 监听 `visibilitychange`，后台 tab 延迟 30s 断开 SSE、切回重连；`onerror` 改用手动指数退避（1s → 2s → 4s → … → 30s，设上限重试次数）。
    - **优点**：在 HTTP/1.1 下立竿见影消除整站假死；**缺点**：无法彻底突破单源 6 连接物理上限。
  - **方案 B（生产部署启用 HTTP/2 + 跨 Tab 选主）**
    - **改动点**：前置 Nginx/Caddy 开启 TLS + **HTTP/2**（多路复用彻底消除 6 连接限制）；多标签页通过 `BroadcastChannel` 选出唯一主标签页负责轮询并广播状态。
    - **优点**：从协议层根治连接饥饿，并将多 Tab 后端轮询压力压回 1 倍；**缺点**：需反代 TLS 配置配合。
- **验收标准**：HTTP/1.1 下一次性拖入 20 个大 PDF，同时网络上传请求数 `<= 2`，翻页与队列状态请求均可在 `<500ms` 内返回。

---

### `#58` [P0] `[延续 + 深化]` `app.js` 队列 $O(N^2)$ `innerHTML` 重绘致 WeakMap 失效、每 2s 循环重绘与 50 次 `loadFileList()`

- **精确代码定位**
  - `ui/js/app.js:273, 312, 334, 345, 371, 380-437`（`renderQueue()` 全量覆写 `innerHTML` + 全局 `lucide.createIcons()`；每文件上传完成调用 `loadFileList()`）
  - `ui/js/app.js:1720-1731, 1756-1776`（轮询 `processing.forEach` 对每个文件无条件调 `updateQueueItem()` → `renderQueue()`；出队串行 `await API.getFileStatus(fileId)`）
  - `ui/js/queueProgress.js:10, 25-33, 51`（按 DOM 节点做 `WeakMap` 缓存，每次重绘被销毁 100% 未命中，每个上传卡片重跑 400 次 `getPointAtLength()`）
- **根因与触发条件**
  - 批量上传 50 个文件：`addToQueue` 连续触发 50 次全量 `renderQueue()`（累计约 **51 万次 `getPointAtLength()`** + 50 次整棵 DOM 树 `lucide.createIcons()`）+ 50 次 `loadFileList()` 轰炸后端；即使状态毫无变化，每 2s 轮询面对 30 个在途文件也会全量重绘 30 次队列！
- **影响面与实证依据**
  - 静态逐行核实（与上次报告一致并深化定位到 `WeakMap` 失效根因）。
- **详细修改优化建议**
  - **方案 A（推荐直接落地）**
    - **改动点**：
      1. `renderQueue()` 改为按 `data-id` **增量 diff 更新**（不销毁既有卡片 DOM 节点，只改进度/文案/状态 class）；`lucide.createIcons({ root: this.els.queueContainer })` 仅扫描队列容器（或仅对新增节点调用）。
      2. `pollQueueStatus()` 在循环内只标记 `dirty = true`（仅当进度/阶段真实变化），循环结束后统一 `renderQueue()` **1 次**。
      3. `loadFileList()` 增加 `300ms` 防抖合并。
      4. `QueueProgress` 改为按固定圆角矩形 `path` 字符串 `d` 做全局 `Map` 缓存（全站仅采样 1 次而非每节点 400 次）。
      5. 出队终态查询改为后端批量状态接口（或并发限流 `Promise.all`），消除串行逐个 `await`。
    - **优点**：50 文件批量上传与轮询从明显卡顿变为丝滑流畅，后端列表 QPS 骤降；**缺点**：需小幅重构 `renderQueue` 节点更新逻辑。
- **验收标准**：同时模拟 30 个处理中文件，每轮 2s 轮询仅触发 0–1 次队列局部 DOM 更新与 0 次多余 `getPointAtLength()` 调用。

---

### `#59` [P1] `[本次新发现]` `Auth.lock()` 401 锁屏后 6 路轮询不停、全站请求无超时、`openAllQueueModal` 竞态泄漏

- **精确代码定位**
  - `ui/js/auth.js:7-21, 70-82`（`Auth.lock()` 未暂停定时器，`auth.js` 30s 轮询无防重入与 `visibilitychange`）
  - `ui/js/api.js:37-55, 198-241`（全站 `fetch` 和 `XMLHttpRequest` 均无超时）
  - `ui/js/app.js:443-464`（`openAllQueueModal()` 先 `await refreshAllQueue()` 后 `setInterval(..., 3000)` 竞态泄漏；无防重入）
  - `ui/js/app.js:1520-1689`（切离文件处理页后主轮询继续每 2s 刷 `/file/processing`；隐藏页仍 5s 刷）
  - `ui/js/runtime-monitor.js:180`、`ui/js/invocation-logs.js:53`、`ui/js/ruleConfig.js:525`（锁屏后均继续发 401）
- **根因与触发条件**
  1. 会话过期触发 401 锁屏后，6 路定时器（`auth` 30s、`app` 2s/5s、`app` 全部队列弹窗 3s、`runtime-monitor` 2s、`invocation-logs` 10s、`ruleConfig` 8s）**全部继续狂打后端 401**。
  2. 全站请求无超时：网络半挂时，有防重入锁的模块永久锁死不再刷新；无防重入锁的模块（`auth`/`allQueue`/`ruleConfig`）则请求无限堆叠耗光连接。
  3. 打开全部队列弹窗后在首个 `await` 返回前关闭弹窗，`closeAllQueueModal()` 清了 `null`，随后 `await` 恢复直接启动孤儿 3s 定时器永久泄漏！
- **影响面与实证依据**
  - 静态逐行核实。
- **详细修改优化建议**
  - **方案 A（推荐直接落地）**
    - **改动点**：
      1. `Auth.lock()` 派发全局事件 `auth:locked`（解锁派发 `auth:unlocked`），所有 6 个轮询模块监听统一暂停/恢复，并强制调用 `App.closeAllQueueModal()`。
      2. 在 `API.request`/`Auth.check`/`InvocationLogs.request` 统一加 `AbortSignal.timeout(15000)`，上传 XHR 设合理 `xhr.timeout` 与 `ontimeout` 处理（注意 SSE 长流除外，改用心跳超时检测）。
      3. `openAllQueueModal()` 在 `await` 返回后检查弹窗仍为打开态且核对代次 `modalToken` 再启定时器，并加 `allQueueInFlight` 防重入。
      4. `app.js` 主轮询监听 `visibilitychange`（隐藏时暂停；非文件处理页且队列为空时暂停）。
    - **优点**：消除锁屏 401 风暴、半挂死锁与弹窗定时器泄漏；**缺点**：无。
- **验收标准**：手动触发 401 锁屏后观察 Network 面板 60s，零新增后台轮询请求；快速开/关全部队列弹窗 5 次无残留定时器。

---

### `#60` [P1] `[本次新发现]` `pdfViewer.js` 自动全量下载大 PDF 且不销毁文档；`log-viewer.js` 全扫 5000 节点回流

- **精确代码定位**
  - `ui/js/pdfViewer.js:24-37, 50, 78-104`（`getDocument({ url })` 未设 `disableAutoFetch: true`；`init()` 与 `app.js:837-841` `closeDrawer()` 均不调 `_destroyDoc()`；`gotoPage()` 渲染中直接丢弃新页码）
  - `ui/js/log-viewer.js:196-246, 309`（每条 SSE 日志单独 `appendChild` + `querySelectorAll('.runtime-log-entry')` 全扫 5000 节点 + 强制同步回流 `scrollTop = scrollHeight`）
  - `ui/js/invocation-logs.js:89-93, 208`（已基于 `status + updated_at` 缓存跳过已完成记录；仅当同时展开大量运行中且持续更新的记录时才存在并发刷新压力）
  - `ui/js/statistics.js:91, 134-143`（P3：加载中切时间窗口静默丢弃最新选择；6 个 ECharts 实例切页未释放）
- **根因与触发条件**
  - 后端 `GET /file/{file_id}/pdf` 已使用 Starlette `FileResponse` **原生支持 HTTP 206 Range 分段下载**，但前端 `pdf.js` 默认自动在首屏后将整份数十~数百 MB PDF 全量拉完，吃满连接与带宽；且关闭抽屉永不销毁 `_pdfDoc` 致内存持续泄漏。
  - 日志流突发数百行/秒（或取消暂停 flush 5,000 条缓冲）时，逐行 `querySelectorAll` 与同步回流直接卡死浏览器主线程。
- **影响面与实证依据**
  - 静态逐行核实。
- **详细修改优化建议**
  - **方案 A（推荐直接落地）**
    - **改动点**：
      1. `pdfViewer.js:50` 改为 `pdfjsLib.getDocument({ url, disableAutoFetch: true, rangeChunkSize: 65536 })`；在 `init()` 换文档与 `app.js:closeDrawer()` 主动调用 `_destroyDoc()`；`gotoPage()` 取消在途 `renderTask` 并保留最新 `pendingPage`。
      2. `log-viewer.js` 使用 `requestAnimationFrame` + `DocumentFragment` 批量追加；裁剪超限节点改用 `while (container.childElementCount > MAX) container.firstElementChild.remove()`（$O(1)$ 替代 `querySelectorAll`）。
      3. `invocation-logs.js` 保留现有 `status + updated_at` 缓存判定，仅对同时展开的多条运行中记录限制单轮并发刷新上限（如最多并发 3 条）。
      4. `statistics.js` 加 `AbortController` + 代次校验防丢选择，切页时适当 `dispose()` 或复用 ECharts 实例。
    - **优点**：大 PDF 首屏带宽与浏览器内存占用大幅下降，日志高并发浏览不再卡死页面；**缺点**：翻页未缓存页面需额外 1 次轻量 Range 请求。
- **验收标准**：打开 100 MB PDF 仅看第 1 页时，网络传输量远小于全文（206 Range）；关闭抽屉后 `pdfViewer` 文档实例销毁；突发注入 2,000 条日志页面保持流畅。

---

## 第 10 章：已核实的良好设计与防误报纠偏清单

### 10.1 应予以保留的良好设计

1. **15 个并发限流器严格构成 4 层单向 DAG（无循环死锁）**
   - `Layer 0`：`global_pipeline`
   - `Layer 1`：`mineru_parse` / `pymupdf_parse`、`task_table_validation`、`task_embedding`、`task_extraction`、`task_file_analysis`、`independent_analysis`
   - `Layer 2`：`global_table_validation`、`global_extraction`、`global_analysis`
   - `Layer 3`（叶子）：`global_llm`、`global_embedding`、`global_vl`、`global_rerank`
2. **底层模型令牌与重试退避解耦**：`global_llm`、`global_embedding`、`global_vl`、`global_rerank` 均在进入 `asyncio.sleep` 退避前已退出 `limiter.context`，且均对 4xx（除 429）跳过重试。
3. **纯 ASGI 鉴权中间件**：`utils/auth_middleware.py` 不继承 `BaseHTTPMiddleware`、不缓冲上传/SSE、`X-Forwarded-For` 限长 2048 字节并从右向左逐跳剥离可信代理；`api_keys`/`ip_allowlist` 已有上限 200；`utils/model_config.py` 对 `ContextVar` 跨请求隔离严密（流式已用逐 `anext` 绑定）。
4. **配置版本主表行锁**：`upsert_field` / `upsert_rule` 及 `config_version_service.py` 已对父表行加 `with_for_update()`，基于 `latest_version + 1` 递增。
5. **局部强保护已到位**：
   - `xijuan_agent/calculator.py` 使用受控 AST + `Decimal`（实测 `9**9**9` <1ms 拦截）；
   - `GET /file/{file_id}/pdf` 使用 Starlette `FileResponse` 原生支持 `Range` 且有 `re.fullmatch(r"[\w-]+", file_id)` 防路径穿越；
   - `log_router._resolve_log_file` 严格限制目录、前缀、后缀与符号链接逃逸；
   - `service/parse_service.py` 解析等待期间已先释放 DB 连接，大字段落库具备 `2006/2013/2055` 断连重试；
   - `service/file_vector_index` 与 `utils/milvus_client` 已有 32 MiB 写入分批预算与启动 schema 一致性校验；
   - Agent `8bd3564` VL 卸载为纯内存占位符替换，无写盘/磁盘泄漏；`_CONVERSATION_TURN_LOCKS` 使用 `WeakValueDictionary` 无字典内存泄漏；
   - `app.py` 对 3 个常驻后台循环保存强引用并隔离单轮异常。

### 10.2 关键防误报纠偏（避免浪费研发工时）

| 常见误判 | 源码核实后的真实情况 |
|---|---|
| `db87fb6` 每次轮询都新建 `httpx.AsyncClient`？ | **否**。单次异步任务内全程复用 1 个 `AsyncClient`（`mineru_client.py:408`）；跨任务尚未共享。 |
| `db87fb6` 异步轮询期间占用 DB 连接？ | **否**。`parse_file` 在进 `mineru_parse` 前已 `rollback()`/`commit()` 归还连接。 |
| `httpx` 上传 PDF 时做了 base64 和二次拷贝？ | **否**。`httpx 0.28.1` 直接 `yield` 原始 `bytes`；真正问题是入口先全量 `file.read()` 与队列钉死 `bytes`。 |
| MinerU ZIP 兜底存在 Zip Slip 路径穿越写盘？ | **否**。使用纯内存 `zf.read()` 而非 `extractall()`；真正问题是无解压字节上限（ZIP 炸弹）。 |
| `MineruConfig` 允许 `poll_interval=0` 或负数/`NaN`？ | **否**。`gt=0` 已拦住 `0`/负数/`NaN`/`inf`；真正问题是缺少下限 `ge=0.5`（允许 `1e-6` 热循环）与上限校验。 |
| 15 个并发单测失败 = 15 个生产并发 Bug？ | **否**。均属测试替身缺失 `.rollback()`（2）、断言未含新参数 `parser=None`（12）与旧预期 `ValueError`（1），见第 11.4 节。 |
| `calculator.py` 存在 `9**9**9` 爆炸？ | **否**。`xijuan_agent/calculator.py` 已严防；真正危险的是 `service/analysis_service.py:536` 的 `execute_calc`（`numexpr`）。 |

---

## 第 11 章：分阶段实施路线图、容量估算、压测矩阵与离线实验附录

### 11.1 分阶段实施路线图

#### 阶段 0：切换 `mineru.request_mode = "async"` 的前置最小必改（约 0.5 天）
- 对应条目：`#13`、`#15`（最小版）、`#16`
- 动作：
  1. 联调确认远端 MinerU 支持 `/tasks`、`/tasks/{id}`、`/tasks/{id}/result` 协议与全部合法状态枚举；
  2. 将 `configs/config.yaml` 中 `mineru.parse_timeout` 从 `90000` 降至 `1800–3600`；
  3. 启用 `_ACTIVE_STATES` 白名单收敛未知状态；`_submit`/`_fetch` 受 `deadline` 约束；
  4. 轮询加入 jitter 与 2–5 分钟指数退避窗口，容错 `JSONDecodeError` 与 `_probe_resume_task` 瞬断；后端设 `poll_interval: ge=0.5`；
  5. `mineru_task_id` 延后至 `save_file_content` 成功后清空，`401/403` 不误清有效 ID。

#### 阶段 1：P0 止血——保数据、防冻结、防爆池、防 OOM（约 3–5 天）
- 对应条目：`#01`–`#07`、`#11`、`#17`（短期锁）、`#19`–`#20`、`#27`–`#30`、`#36`–`#37`、`#45`–`#46`、`#51`–`#53`、`#57`–`#58`
- 核心目标：
  1. **数据安全**：`run_version` + 入口 CAS（409）；停用把 `queued` 全转 `parsing_failed` 的毁灭恢复；`complete` 唯一提交且提交后脱离失败降级；`DELETE /file/batch` 改 SAVEPOINT/批量单语句并排序去重；`doctype` 强制删移到 `commit()` 后异步清理；`extraction`/`analysis` 改 `ON DUPLICATE KEY UPDATE` 且单字段隔离；`retention_service` 排除在途、统一 DB/UTC 时钟并加锁。
  2. **消除主循环硬冻结**：Argon2id 移出 `_lock` 且公开路径跳过 `validate()`；`ObservableLimiter` 改 `deque[Future]` 单点唤醒；`pymilvus` 全链路加 `timeout`、统一单例带锁缓存、专用线程池、移除强 `flush()`；`file_vector_index` 超限早停 + 全程线程化；`text_matching` 默认字面量或 `re2` 防 ReDoS；`vl_config` 强校验 + 大页数封顶；修复 `chat_completion_stream_events` EOF 重复并补全 `aclosing()`。
  3. **连接池与入口/停机安全**：`aiomysql` 加网络超时与 `URL.create`；4 个流式接口脱离 `Depends(get_db)`；`GET /file/list` 校验 + 列投影、`files` 补核心复合索引；Pydantic 补齐边界、`search` 严防 `expr` 注入、`resolve_model_config` 补同源校验；`uvicorn` 配 `timeout_graceful_shutdown` + `compose` 配 `stop_grace_period` 与内存/日志限制；`.dockerignore` 排配置；前端限并发上传（`<=2`）+ 队列增量重绘 + `QueueProgress` 全局路径缓存。

#### 阶段 2：P1 治理——消积压、解耦、瘦身与可观测（约 1–2 周）
- 对应条目：`#08`–`#10`、`#14`、`#17`（进程池）、`#18`、`#21`–`#26`、`#31`–`#35`、`#38`–`#44`、`#47`–`#50`、`#54`–`#56`、`#59`–`#60`
- 核心目标：
  - 上传分块流式落盘 + 路径传参 + 总等待字节/件数/磁盘上限（413/429/503）；
  - MinerU 下载流式限长 + ZIP 解压上限 + 消除二次 `json.loads`；
  - `fitz` 迁入有界 `ProcessPoolExecutor`（`max_tasks_per_child=50`）；
  - 共享 `httpx.AsyncClient` 连接池 + Full Jitter/`Retry-After` + `web_search` 限流 + `callback` 异步保序队列与熔断；
  - `empty_retry` 下沉推理层；`execute_calc` 换受控 AST `Decimal` 求值器；`page_mapping`/`chunk_service`/`bm25` 线程化与算法降阶；
  - `loguru` 开 `enqueue=True`、`/log/*` 倒序分块读与鉴权节流；`settings_router` 写盘移入线程 + 修复 `replace_limiters`；
  - `invocation_log`/`analysis_task` 去冗余与分批 TTL；`Agent` delta 批聚合、跳 `middle_json`、修首轮/大小写锁、修 30 天清理反向锁序与追问 single-flight；
  - 调试接口限流与去重复检索；前端 401 统一停轮询、全站超时、`pdfViewer` 按需 Range、反代启用 HTTP/2。

#### 阶段 3：面向多实例与更高吞吐（中长期演进）
- MinerU 异步解析彻底拆为「提交落库 → 释放 `global_pipeline` → 后台统一轻量化轮询 → 就绪重新入队 `tableing`」；
- 独立数据库 Migration Job + `job_run` 持久任务队列与租约机制（`lease_owner`/`lease_expires_at`）；
- 子表 MVCC `run_id` 多版本与外键 / 逻辑删除 GC；
- 共享对象存储（PDF、`middle_json`、Agent 附件）、分布式会话/限流/配置同步、事务 Outbox 回调投递，之后再放开多 worker / 多副本水平扩容。

### 11.2 积压容量估算模型

假设所有文件均走 MinerU、初始队列为空、单文件解析固定耗时 $S$ 秒、`queue_width = 1`、每分钟稳定受理 $A$ 个、持续 $T$ 分钟，忽略后续阶段：

$$\text{解析上限} \approx \frac{60}{S}\ \text{份/分钟}, \qquad \text{净积压量} \approx \max\!\left(0,\ A - \frac{60}{S}\right) \times T$$

- 若每份文件平均 $B\ \text{MiB}$，仅原始 PDF 积压体量约为 $\text{净积压量} \times B\ \text{MiB}$。
- 示例：每分钟上传 6 份、单份解析 30 秒（上限 2 份/分钟）、持续 10 分钟 → 净积压约 **40 份**；若每份 50 MiB，仅原始字节即约 **1.95 GiB**（在修复 `#11` 前会常驻应用堆内存）。
- 全链路吞吐还受 `global_pipeline=4` 约束：若单文件持有管线令牌平均时长为 $H$ 秒，则管线理论上限为 $\frac{4 \times 60}{H}$ 份/分钟，**实际系统稳定吞吐取解析上限、管线上限与模型/DB 配额三者的最小值**。

### 11.3 隔离环境压测矩阵

> **安全提醒**：压测必须使用独立测试库、替身依赖或隔离的外部配额，**严禁与生产库共用启动恢复或清理路径**。

| 压测场景 | 操作设计 | 核心观测指标 |
|---|---|---|
| 普通查询与轮询 | `/file/list`、`/status`、`/processing`、`/stats`；数据量分 1 万 / 10 万 / 100 万行 | HTTP P50/P95/P99、`EXPLAIN ANALYZE` 扫描行数、响应字节、池等待 |
| 文件受理与内存 | 2 / 20 / 100 MiB 合成 PDF，1 / 4 / 8 / 16 路加压 | 受理 vs 完成吞吐、RSS 峰值、排队件数与最老年龄、413/429 拒绝率 |
| 混合解析器与慢上游 | 慢 MinerU + 快速 PyMuPDF + 后段重试 + 模拟 60s 502/超时 | 各解析器活跃数、快文件首事件延迟、超时/重启后远端任务处理 |
| 文档复杂度放大 | 增表格数、增页数（500–1000 页）、长无分隔文本、大 `middle_json`（50 MB） | 事件循环 lag（目标 P99 <50ms）、单阶段内存峰值、子进程回收 |
| 登录/安全与并发原语 | 20 路并发登录 + 轮询、高频日志 + 多 `/log/stream`、大小批独立分析交错、Agent 多轮 thinking | `/health` 延迟、Argon2 内存峰值、限流器 FIFO 公平性、DB TPS |
| 一致性与故障注入 | 同文件并发重试/删除/独立写、排队取消、`complete` 回调取消、批删故障、Milvus 丢包挂起 | 执行版本唯一终态、无孤儿数据/向量、回调与 DB 一致、优雅停机退出码 |

建议按阶段记录完整时间戳链路：`受理 → 入队 → 获得管线 → 获得解析器 → 各阶段提交 → 通知 → 释放管线`（注意当前 `start_parsing_time` 记录在抢 `mineru_parse` 之前，混入了排队耗时）。

### 11.4 离线实验完整索引（`E01`–`E21` 复跑 + `N01`–`N12` 新增）

#### A. 历史基线 21 项复跑（全部在 `db87fb6` 上 21/21 复现）

| 编号 | 输出键 | `db87fb6` 复跑结果 | 对应问题 |
|---|---|---|---|
| E01 | `check_recovery` | 排队取消后仍 `queued`，恢复变 `parsing_failed`，正文/表/块归 `0`，旧提取分析留存，向量删除调 `1` 次 | `#01` |
| E02 | `check_retry` | 提交版本 `[1, 2]`，并发峰值 `2`，两执行器均读到 `[2, 2]` | `#02` |
| E03 | `check_cancel` | `complete` → `analyzing_failed`；纯分析重试仍连接 Milvus `1` 次 | `#03`/`#28` |
| E04 | `check_db` | 文件分析计算时占 `1` 条连接，提交后 `0`；独立分析为 `0` | `#38` |
| E05 | `check_upload` | 12 个独立缓冲共 `24 MiB`，其中 8 个等待共 `16 MiB` | `#11` |
| E06 | `check_mixed_parsers` | 管线 `[4, 1]`，MinerU `[1, 3]`，PyMuPDF `[0, 0]`，快任务未启动 | `#12` |
| E07 | `check_table_memory` | 20 万字符、20/80/160 张表，`tracemalloc` 在用增量 `2.09 / 8.02 / 15.89 MiB` | `#42` |
| E08 | `check_chunks` | 无表样本文本切分调用 `2` 次 | `#42` |
| E09 | `check_batch` | 25×20 共 `500` 条规则，执行 `4`，等待 `496` | `#41` |
| E10 | `check_stream` | 带 `[DONE]` 输出 `[1, "A"]`；缺结束标识正常 EOF 输出 `[3, "AAA"]` | `#30` |
| E11 | `check_embedding_error` | 首批抛错后共享 client 已关闭，另 `7` 个批次仍存活 | `#32` |
| E12 | `check_sync_insert` | 模拟同步插入 `150ms`，`10ms` 定时器延迟至 `150.9ms` 执行 | `#28` |
| E13 | `check_vl_zero` | `max_concurrent=0` 等待 `50ms` 仍挂起，VL 调用 `0` 次 | `#37` |
| E14 | `check_result_overwrite` | 滞后读取触发真实主键冲突后，`["ok", 2]` 被覆盖为 `["", 1]` | `#39` |
| E15 | `check_partial_delete` | 返回 `deleted_count=0, failed_ids=["partial"]`，但第 1 张子表删除已提交 | `#04` |
| E16 | `check_vector_overflow` | 限制 `3` 行，拉取全部 `10` 行后才降级 | `#29` |
| E17 | `check_first_turn` | 首轮 `200`，续聊 `200`，第三轮 `409` | `#47` |
| E18 | `check_persistence_cost` | 20 条新规则共 `SELECT:22, INSERT:20, UPDATE:1`，提交 `21` 次 | `#39` |
| E19 | `check_http_limit` | 1024B 上限上传 1025B，返回 HTTP `200` + 业务码 `400` | `#11` |
| E20 | `check_shared_analysis` | 共享上限调为 `2`，文件与独立各 8 条合计峰值 `2` | `#41` |
| E21 | `check_task_status` | 终态写入失败时库仍为 `analyzing`，最后回调已发 `task_failed` | `#03`/`#41` |

#### B. 本次新增离线实证（`N01`–`N12`，注：`N08` 编号预留未使用）

| 编号 | 验证目标 | 实测输出关键值 | 对应问题 |
|---|---|---|---|
| **N01** | Argon2id 在 `_lock` 内阻塞主循环 `validate()` | `validate_blocked_ms: 72.9`, `validate_ok: true` | `#19` |
| **N02** | `db87fb6` 未知状态轮询 + 极小 `poll_interval` 校验 | `tiny_poll_interval_accepted: 1e-06`, `"expired"` 轮询至 `TimeoutError` | `#13`/`#16` |
| **N03** | `db87fb6` `async` 模式仍锁死双闸门饿死 PyMuPDF | `global_pipeline: [2, 1]`, `mineru_parse: [1, 1]`, `fast_started: false` | `#12` |
| **N04** | `replace_limiters` 跨线程无效 + `task_*` 僵尸池 | `after_worker_thread: 16`, `active_task_limiter_limit: 4`, `zombie_task_in_global: true` | `#23` |
| **N05** | `GET /file/list` 边界 + `/search` 上界与 Milvus 注入 | `list_files` 行 125 `page_size=0` 除零；`top_k=999999` 通过；`expr: file_id == "a" or file_id != ""` | `#35`/`#53`/`#55` |
| **N06** | `text_matching` 用户正则 ReDoS | 24 字符 `'a'*23+'c'` 匹配 `(a+)+b` 耗时 **436.3 ms** | `#36` |
| **N07** | `execute_calc` 白名单删字符静默拼字 | `"2024年金额100万元"` → `["2024100", "计算公式: 2024100 = 2024100"]` | `#40` |
| **N09** | `chat_completion_stream_events` 未 `aclosing` 泄漏 | `before: 0` → `after_break_no_aclose: 1` → `after_aclose: 0` | `#30` |
| **N10** | `chunk_content` `length_unit="tokens"` 耗时 | 冷启动 15.2 KB 耗时 `338.6 ms`（含词表冷加载）；热态 30.4 KB 耗时 `11.6 ms` | `#42` |
| **N11** | `file_vector_index` 主循环 `np.array` + 归一化冻结 | 4,000×4096 行：`load_ms: 549.2`, `10ms timer` 延迟至 **549.2 ms** | `#29` |
| **N12** | `resolve_model_config` 异源泄密 + Agent 锁大小写绕过 | `leaked_api_key_cross_origin: true`, `case_variant_both_acquired: true` | `#25`/`#47` |

#### C. 仓库测试复跑现状

- **17 组并发相关测试**：**104 passed / 15 failed**（退出码 1，失败原因与 `3dbf0bf` 完全一致，不属于生产回归）：
  1. 2 项分析并发测试传入 `object()` 替身缺少 `rollback()` 方法（`service/analysis_run_service.py:453`）；
  2. 12 项 `tests/test_retry_optional_callback.py:75` 断言未更新以包含新增透传参数 `parser=None`；
  3. 1 项 `tests/test_pipeline_failure_callback.py:242-253` 仍预期拒绝解析重试并抛 `ValueError`（当前已支持，因未准备 PDF 抛 `FileNotFoundError`）。
- **5 个解析相关测试文件**（`test_mineru_client.py`、`test_parse_service_async.py`、`test_settings_service.py`、`test_mineru_queue_width.py`、`test_parse_service.py`）：**58 passed**。
