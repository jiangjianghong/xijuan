# 24 · MinerU 结果流式落盘防 OOM 与消除二次 JSON 解析（对应评估编号 #14）

| 字段 | 说明 |
|---|---|
| 执行顺序 | `24 / 57`（第 3 波：上传入口与 MinerU 异步解析全链路改造） |
| 对应评估项 | `docs/CONCURRENCY_RISK_ASSESSMENT.md` `#14` |
| 严重级别 | `P1` |
| 来源 | `db87fb6 新增 / 延续` |
| 最终采纳方案 | **方案 B（定制：绝不拒绝大结果）**：`client.stream("GET")` 自适应 `SpooledTemporaryFile` 溢出磁盘 + ZIP 流式解压（异常高压缩比仅告警不拒收）+ 线程解析 + 消除二次 `json.loads`、重复编码与冗余 `SELECT FileContent` |
| 前置依赖 | `21-MinerU异步任务未知状态收敛与提交下载超时约束.md` |
| 后续受影响任务 | `25`、`43`、`45` |

## 一、问题描述与精确代码定位

- `service/mineru_client.py:66-70, 97-135, 189, 278`：非流式下载整包进内存；`zf.read()` 一次性读入解压字节；`resp.json()` 解析后又 `_stringify_middle_json()` 做 `json.dumps`。
- `service/pipeline_service.py:41-60, 196, 562, 948, 1439`：主事件循环同步二次 `json.loads(middle_json_str)` 并做日志统计 `.encode("utf-8")`。
- `service/parse_service.py:32-45, 297-302`：再做一轮全量 `.encode("utf-8")`。
- `service/pipeline_service.py:959-961, 1443-1445`：重试 `parsing` 刚 `save_file_content` 完又 `SELECT FileContent` 把整行大字段读回内存。
- `utils/page_mapping.py:14, 440, 455`：支持 `Union[str, dict]` 但当前上游总传字符串引发重复解析。

## 二、根因、触发条件与实证影响

1. **50 MB 响应瞬间膨胀 400–600 MB+**：同一份 `middle_json` 在主事件循环内依次经历：`httpx` `resp.content` → `resp.json()` Python dict → `json.dumps` 字符串 → 二次 `json.loads` → 两轮日志 `.encode("utf-8")` → 重试冗余 `SELECT FileContent`。
2. **主循环长时间冻结**：上述反序列化、序列化、编码和 ZIP 解压全在事件循环主线程同步执行，并发回传大文档时直接卡死 `/health` 与全部 API。
3. **超大结果风险（用户明确要求：不可拒收）**：不能用硬拒绝上限打挂合法超巨型扫描文档，必须通过流式落盘 + 工作线程解析安全消化。
4. **实证依据**：静态逐行核实（**纠偏**：ZIP 使用 `zf.read()` 不落盘，无 Zip Slip 写盘漏洞）。

## 三、已确认改造方案与详细实施设计

### 3.1 设计原则与定制约束
- **硬约束（按用户确认）**：**绝不因为响应体大或解压体积大而拒绝结果报错！**
- 采用自适应阈值分流：常规小文档（`< 32 MiB`）走内存保持高速；大文档（`>= 32 MiB`）自动无缝溢出临时磁盘文件并在工作线程解析，兼顾速度与安全。
- 解析后保留 `middle_json_obj`（`dict`）直接传给 `build_page_mapping`，彻底消除二次 `json.loads`。

### 3.2 数据模型 / 配置变更
- 无 DDL 变更。
- `utils/config.py` `MineruConfig` 新增可选字段（支持热配置）：
  - `result_spool_threshold_bytes: int = Field(32 * 1024 * 1024, ge=1048576)`（默认 32 MiB 溢出磁盘阈值）
  - `zip_warn_ratio: float = Field(50.0, ge=2.0)`（ZIP 解压膨胀比超过该值时**仅打 WARNING 日志告警，绝不拒收**）

### 3.3 分文件改造清单与核心实现逻辑

1. **`service/mineru_client.py`**
   - `_download_to_spool(client, method, url, timeout, spool_threshold, ...)`：
     - 使用 `async with client.stream(method, url, timeout=...) as resp:`；
     - 创建 `tempfile.SpooledTemporaryFile(max_size=spool_threshold)`（超出阈值自动切换为真实磁盘临时文件，**零拒收限制**）；
     - 循环 `async for chunk in resp.aiter_bytes(chunk_size=1024 * 1024):` 写入 spool，同步记录 `downloaded_bytes` 与头字节（嗅探是否 `PK\x03\x04`）。
   - **工作线程解析 `_parse_spool_sync(spool_file, content_type, zip_warn_ratio)`**：
     - 通过 `await asyncio.to_thread(_parse_spool_sync, ...)` 移出主事件循环；
     - 若为 ZIP：直接把 `spool_file` 交给 `zipfile.ZipFile(spool_file)`，用 `zf.open(name)` 分块读取并流式 UTF-8 解码；若累计解压字节 / 压缩字节 `> zip_warn_ratio`，仅记录 `logger.warning("MinerU 返回 ZIP 解压膨胀比较高: ratio={:.1f} ...")`，继续正常处理；
     - 若为 JSON：用 `json.load(spool_file)` 直接解析；保留 `middle_json_obj`（`dict`）与序列化一次的 `middle_json_str` 供落库；
     - `finally` 中必须关闭 `spool_file`（自动删除临时文件，杜绝磁盘泄漏）。
   - 注意同步模式 `_parse_pdf_sync` 与异步模式 `_fetch_async_result` 均复用该流式下载与线程解析器。

2. **`service/parse_service.py`**
   - 日志记录改用字符长度 `len(content)`、`len(middle_json_str)` 近似（或仅 `DEBUG` 下算真实字节），删除 `:32-45, 297-302` 的全量 `.encode("utf-8")`。
   - 可选返回 `(content, middle_json_str, middle_json_obj)` 或透传内部结构体，避免下游重复 `json.loads`。

3. **`service/pipeline_service.py`**
   - `_build_page_mapping_with_metrics` 优先直接接收 `middle_json_obj`（`dict`），放入 `asyncio.to_thread` 执行（与 `43` 协同）；删除日志中重复 `.encode("utf-8")`。
   - 删除 `:959-961, 1443-1445` 重试 `parsing` 后紧接着冗余 `SELECT FileContent` 的代码，直接复用内存中刚解析完的 `content` 与 `page_mapping`。

### 3.4 兼容性与防踩坑注意事项
- 临时目录建议遵循 `TMPDIR` 或独立子目录（如 `uploads/.tmp/`），并注意 Docker 容器 `/tmp` 挂载空间足够容纳超大 PDF 的解析结果。
- 对 `middle_json` 在写入 MySQL 前注意检测是否接近/超过服务器 `max_allowed_packet` 并打明确提示日志（不静默截断数据）。
- 兼容轻量测试替身 `FakeResponse`（若测试返回非 stream 对象则走轻量 fallback）。

## 四、测试计划与验收标准

1. **超大结果不拒收与溢出验证**：把 `result_spool_threshold_bytes` 调为 `64 KiB`，返回 `2 MiB` JSON 与高压缩比 ZIP，断言：均**正常解析成功不报错**、`spool._rolled == True`（确已溢出磁盘）、日志含高膨胀比 `WARNING`、结束后无临时文件残留。
2. **事件循环非阻塞验证**：解析 30 MB 模拟 `middle_json`，并发运行 10ms 定时器探针，断言探针延迟 `<30ms`。
3. **消除重复解析验证**：spy `json.loads`，断言单次解析到 `build_page_mapping` 完成，`middle_json` 反序列化次数从 `2` 降为 `0/1`；重试 `parsing` 后不发冗余 `SELECT FileContent`。
4. **量化验收红线**：大结果零拒收、零临时文件泄漏、解析大 JSON 期间事件循环延迟 `<50ms`。
