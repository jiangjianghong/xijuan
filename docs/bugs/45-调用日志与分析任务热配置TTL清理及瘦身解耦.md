# 45 · 调用日志与分析任务热配置 TTL 清理及瘦身解耦（对应评估编号 #54）

| 字段 | 说明 |
|---|---|
| 执行顺序 | `45 / 57`（第 6 波：日志存储治理、边界校验与配置版本一致性） |
| 对应评估项 | `docs/CONCURRENCY_RISK_ASSESSMENT.md` `#54` |
| 严重级别 | `P1` |
| 来源 | `本次新发现` |
| 最终采纳方案 | 方案 A + **可热配置 TTL**：`storage` 组新增 `invocation_log_retention_days`、`analysis_task_retention_days`、`retention_batch_size` 并支持 `cleanup_interval_minutes` 热更立即唤醒 + 去 3 份请求体冗余 + 列表排除 `parameters` + `finalize_file_log` 移出管线槽位 |
| 前置依赖 | `05-设置路由异步化写盘与Windows原子替换重试.md`、`14-同文件并发互斥CAS与执行版本隔离.md`、`44-独立分析热配置限额与Worker池及任务状态一致性.md` |
| 后续受影响任务 | 无 |

## 一、问题描述与精确代码定位

- `blue_print/analysis_router.py:692-700`：`create_log` 同时将 `body`、`raw_body`、`parameters` **3 份完整请求体**写入 `invocation_log`。
- `blue_print/invocation_router.py:34, 51-52`：列表排除了 `request_input`/`result` 却**漏排 `parameters`**，且 `biz_ids` 无截断。
- `service/invocation_log_service.py:24-41, 64, 82-165`：`track_file_call` 持 `global_pipeline` 令牌做 3 次独立事务 / 9 条 SQL（含重复查 3 次全列 `File` 与全历史 `AnalysisRuleVersion`）；`error` 字段未截断 64 KB；`track_analysis_call:67` 多发一次 `UPDATE` 写 `token_usage`。
- 全仓库无任何 `invocation_log` 与 `analysis_task` 的 TTL 删除逻辑（18 张表中 12 张无 TTL 无限增长）。
- `service/retention_service.py:100-101`：`asyncio.sleep(interval)` 期间热更调小 `cleanup_interval_minutes` 不会立即唤醒。

## 二、根因、触发条件与实证影响

1. **数据库体积爆炸与 Buffer Pool 污染**：`invocation_log`（增长最快、单行最大）与 `analysis_task` 永久留存；单次大批量 `/analysis/run` 在 `invocation_log` 中把同一批 `items[].field_values` 存 **3 份**，叠加 `redact_model_config` 对 `raw_body` 二次 `json.loads/dumps`，CPU 与存储双双放大 3–5 倍。
2. **列表接口拖大字段**：`GET /invocations?page_size=100` 把 100 条大 `parameters` JSON 全量拖出 MySQL。
3. **日志收尾霸占 `global_pipeline` 槽位**：文件业务已结束后仍在令牌内做 7 条 SQL（重复 3 次查 `File` 整行与全历史规则版本）。
4. **实证依据**：静态逐行核实。

## 三、已确认改造方案与详细实施设计

### 3.1 设计原则与定制约束（按用户确认）
- **全部 TTL 参数挂进 `storage` 组支持热配置**（已在 `OPEN_GROUPS`），且修改 `cleanup_interval_minutes` 或任意 TTL 天数后通过 `05` 的 `on_config_swapped` 回调**立即唤醒**后台清理循环。
- `0` 表示关闭自动清理（安全默认不擅自删除历史审计日志，生产按需热更开启如 30 天 / 90 天）。

### 3.2 数据模型 / 配置变更
- 无 DDL 变更（依赖 `10` 已补建的 `ix_inv_kind_created`/`ix_analysis_task_status_created` 及既有 `ix_invocation_log_created_at`）。
- `utils/config.py` `StorageConfig` 新增热配置字段（同步加进 `ui/js/settings.js`）：
  ```python
  invocation_log_retention_days: int = Field(0, ge=0, le=3650)
  analysis_task_retention_days: int = Field(0, ge=0, le=3650)
  retention_batch_size: int = Field(500, ge=50, le=5000)
  ```

### 3.3 分文件改造清单与核心实现逻辑

1. **`blue_print/analysis_router.py` & `blue_print/invocation_router.py`**
   - `create_log` 去重：`request_input` 仅存 **1 份**脱敏解析后结构（不再并存 `body` + `raw_body`）；`parameters` 仅存轻量摘要 `{mode, source, item_count, rule_count, biz_ids_preview: biz_ids[:20]}`。
   - `GET /invocations` 列表查询显式排除 `parameters` 列，`biz_ids` 摘要截断最多返回前 20 个。

2. **`service/invocation_log_service.py`**
   - 将 `finalize_file_log` 移出 `pipeline_slot`（在 `pipeline_slot` 释放后由短任务执行，**传入本次 `run_id` / `run_version` 与内存汇总结果**，避免读取到下一次重试的数据与重复查 3 次全列 `File`）。
   - `error` 写入前统一调用 `utils/errors.py:format_exception()` 截断至 `4000` 字符。
   - `track_analysis_call` 合并 `token_usage` 写入到 `complete_analysis_log` 同一次 `UPDATE` 中，省掉多余往返。
   - `analysis_router` 详情读取已按 `10` 只查实际 `rule_version`。

3. **`service/retention_service.py`（统一热配置分批 TTL 清理）**
   - 维护模块级 `_wakeup_event = asyncio.Event()`，在 `05` 的 `on_config_swapped` 回调检测到 `storage` 变更时触发 `_wakeup_event.set()`（`retention_loop` 用 `asyncio.wait_for(_wakeup_event.wait(), timeout=interval)` 替代死睡 `asyncio.sleep`）。
   - 新增 `cleanup_expired_db_records()`：
     - 使用 MySQL `SELECT NOW()` 计算 `cutoff`；
     - `invocation_log`：仅当 `invocation_log_retention_days > 0`，循环按 `WHERE created_at < :cutoff ORDER BY created_at ASC LIMIT :batch_size` 分批短事务删除（跳过 `status='running'`）；
     - `analysis_task`：仅当 `analysis_task_retention_days > 0`，循环按 `WHERE status IN ('complete','failed','analysis_failed') AND created_at < :cutoff ORDER BY created_at ASC LIMIT :batch_size` 分批短事务删除。
     - 每批之间 `await asyncio.sleep(0.05)` 主动让出 DB 与事件循环，避免长时间压制线上写入。

### 3.4 兼容性与防踩坑注意事项
- 确认前端调用日志页面列表不依赖完整 `parameters`（展开详情时仍调用 `GET /invocations/{log_id}` 获取完整 `request_input` 与 `result`）。
- 删除 `invocation_log` 与 `analysis_task` 均只删除已终态记录，绝不触碰仍在 `running`/`queued`/`analyzing` 的活跃任务。

## 四、测试计划与验收标准

1. **去冗余体积验证**：发起含 50 条大文本 item 的 `POST /analysis/run`，断言 `invocation_log` 记录体积大幅下降、不含双份 `raw_body`、`GET /invocations` SQL 不含 `parameters` 列。
2. **热配置即时唤醒验证**：`cleanup_interval_minutes=60` 休眠中热更 `invocation_log_retention_days=7` 与 `cleanup_interval_minutes=1`，断言清理循环 `<1s` 内立刻唤醒并分批删光 8 天前的终态日志，保留 6 天前记录与 `running` 记录。
3. **槽位释放解耦验证**：mock `finalize_file_log` 延迟 500ms，断言 `global_pipeline.active` 已在业务结束后立即归 `0`。
4. **量化验收红线**：列表零 `parameters` 拖库、TTL 热更即时生效、默认 `0` 不误删存量。
