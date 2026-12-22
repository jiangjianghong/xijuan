# 26 · PyMuPDF 隔离进程池化与句柄关闭兜底（对应评估编号 #17）

| 字段 | 说明 |
|---|---|
| 执行顺序 | `26 / 57`（第 3 波：上传入口与 MinerU 异步解析全链路改造） |
| 对应评估项 | `docs/CONCURRENCY_RISK_ASSESSMENT.md` `#17` |
| 严重级别 | `P1` |
| 来源 | `延续 P1-3 + 深化` |
| 最终采纳方案 | **方案 B**：构建有界常驻 `ProcessPoolExecutor`（`max_tasks_per_child=50`），统一收口 `fast_parse`、Agent `pdf_reader` 与 VL 渲染的全部 `fitz` 操作，支持超时回收与 `with fitz.open(...)` 强关闭 |
| 前置依赖 | `20-上传流式分块落盘路径传参与队列预算控制.md` |
| 后续受影响任务 | `27`、`38`、`53` |

## 一、问题描述与精确代码定位

- `service/parse_service.py:190-196`：`pymupdf_queue_width=4`，通过 `asyncio.to_thread` 在多线程并行执行 `parse_pdf_fast_for_pipeline`，无超时保护。
- `xijuan_agent/tools.py:492-538`：`pdf_reader` 整本 `source.read_bytes()`（上限 1000 MiB）+ 连续 2 次 `fitz.open` + 无并发上限 `asyncio.to_thread`。
- `service/vl_service/model.py:41-43, 62`、`service/vl_service/progressive.py:57-59`、`service/vl_service/locate.py:52-164`、`service/extraction_service.py:2976-2978`：直接在主事件循环同步调 `fitz` 且缺 `try...finally: doc.close()`。

## 二、根因、触发条件与实证影响

1. **MuPDF C 库非多线程安全**：PyMuPDF 1.27.2 官方 `recipes-multiprocessing` 明确声明不支持多线程并发调用（共享全局错误栈/字体缓存/上下文）。当前进程同时存在 `fast_parse` 4 线程 + Agent 无上限线程 + VL 主线程三路无锁并发，高并发下存在静默错乱、内存损坏甚至原生 `SIGSEGV`（直接打挂整个单 worker 进程）。
2. **无超时不可中断**：`fast_parse` 遇到畸形 PDF 协程被取消时，工作线程仍在后台运行，但 `pymupdf_parse` 令牌已释放，实际并发突破上限并耗尽默认线程池。
3. **句柄泄漏与双次打开**：4 处 VL 调用异常/取消时跳过 `doc.close()` 泄漏 C 原生内存；Agent 整本读 1000 MiB 进堆并解析两次极易 OOM。
4. **实证依据**：静态源码核实 + PyMuPDF 官方 1.27.2 文档确认。

## 三、已确认改造方案与详细实施设计

### 3.1 设计原则与定制约束
- **所有 `fitz` 导入与调用严禁再出现在 FastAPI 主事件循环线程或普通 `to_thread` 线程池中**，全部通过统一模块 `utils/pdf_process_pool.py` 派发至子进程。
- 子进程间只传递轻量参数 `(str(pdf_path), page_spec, options)`，**绝不跨 IPC 管道传递整份 PDF `bytes`**！
- 子进程定期轮换（`max_tasks_per_child=50`），彻底释放 MuPDF 原生堆碎片。

### 3.2 数据模型 / 配置变更
- 无 DDL 变更。
- `utils/config.py` `MineruConfig` 新增可选字段：
  - `pdf_task_timeout: int = Field(180, ge=10)`（单次快速解析/渲染子进程任务超时）
  - `pdf_max_tasks_per_child: int = Field(50, ge=5)`

### 3.3 分文件改造清单与核心实现逻辑

1. **新增 `utils/pdf_process_pool.py`**
   - 维护模块级常驻 `ProcessPoolExecutor`（`max_workers = max(1, cfg.mineru.pymupdf_queue_width)`，`max_tasks_per_child = cfg.mineru.pdf_max_tasks_per_child`；Windows 显式使用 `mp.get_context("spawn")`，子进程 `initializer` 设置最小化环境，**避免导入 `app.py`/SQLAlchemy/Milvus**）。
   - 提供纯顶层可 pickle 函数（全部内部使用 `with fitz.open(pdf_path) as doc:`）：
     - `worker_fast_parse(pdf_path, options)`
     - `worker_get_page_count(pdf_path)`
     - `worker_render_pages(pdf_path, pages, max_pixels, scale, fmt)`
     - `worker_render_grid(pdf_path, page_batch, cols, thumb_scale, max_grid_pixels)`
   - 提供异步调度入口 `run_pdf_task(fn, *args, timeout=...)`：
     - 经 `loop.run_in_executor(_get_pool(), fn, *args)` 执行并包裹 `asyncio.wait_for(..., timeout=timeout)`；
     - 若捕获 `BrokenProcessPool`（如畸形 PDF 导致某个子进程 segfault），自动记录告警、重建进程池且**主 API 进程毫发无损**！
   - 提供 `shutdown_pdf_pool()`，在 `app.py` `lifespan` 关闭时安全回收。

2. **`service/parse_service.py`**：`fast_parse` 改为调用 `await run_pdf_task(worker_fast_parse, str(pdf_path), ..., timeout=cfg.pdf_task_timeout)`。

3. **`xijuan_agent/tools.py:492-538`**：删除 `source.read_bytes()` 与双次 `fitz.open`，改为一次 `await run_pdf_task(worker_render_pages, str(source), ...)` 在单次打开内完成页数校验与按页渲染，并限制单次最多渲染页数。

4. **`service/vl_service/{model,progressive,locate}.py` & `service/extraction_service.py:2976`**
   - 全部改为传 `str(pdf_path)` 调 `run_pdf_task(...)`（同步配合 `38` 的按需网格渲染与像素上限），彻底清除主循环 `fitz.open` 与缺失 `doc.close()` 的问题。

### 3.4 兼容性与防踩坑注意事项
- **Windows `spawn` 模式铁律**：确保 `app.py` 主入口保护在 `if __name__ == "__main__":` 内；`utils/pdf_process_pool.py` 顶层只导入轻标准库，在 worker 函数内部延迟 `import fitz`，大幅缩短子进程启动耗时并避免循环导入/日志竞争。
- Python 3.12 支持 `ProcessPoolExecutor(..., max_tasks_per_child=50)`，注意低版本兼容无需考虑（项目 `requires-python >= 3.12`）。
- 进程池重建时注意加 `asyncio.Lock` 防并发重复创建多套进程池。
- 若容器配置 `mem_limit`（`09`），需预留 `max_workers × 单进程解析内存` 余量（如 `pymupdf_queue_width=4` 建议容器至少 4–8 GiB）。

## 四、测试计划与验收标准

1. **多路安全并发压测**：同时发起 8 路 `worker_fast_parse` + 4 路 Agent `pdf_reader` + 4 路 VL 渲染，断言 100% 成功无崩溃、无解析串页、主事件循环定时器延迟 `<20ms`。
2. **子进程崩溃隔离测试**：模拟某个 worker 函数 `os._exit(139)`（模拟 segfault），断言主 API 进程仍存活、后续任务自动重建进程池并正常成功。
3. **超时与句柄回收测试**：模拟慢渲染超过 `pdf_task_timeout`，断言主调用按时抛 `TimeoutError`；连续跑 60 次任务验证子进程按 `max_tasks_per_child=50` 正常轮换重启。
4. **量化验收红线**：主进程内零 `fitz.open` 直接调用；零 `read_bytes` 传整本 PDF；单文档崩溃零连坐主服务。
