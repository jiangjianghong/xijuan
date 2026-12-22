# 22 · MinerU 异步轮询抖动退避与配置校验快照加固（对应评估编号 #16）

| 字段 | 说明 |
|---|---|
| 执行顺序 | `22 / 57`（第 3 波：上传入口与 MinerU 异步解析全链路改造） |
| 对应评估项 | `docs/CONCURRENCY_RISK_ASSESSMENT.md` `#16` |
| 严重级别 | `P2` |
| 来源 | `db87fb6 新增` |
| 最终采纳方案 | 方案 A：指数退避 + jitter 覆盖 2–5 分钟容错窗口 + `JSONDecodeError`/`_probe` 容错 + 后端 `poll_interval >= 0.5` 与跨字段校验 + 排队后统一抓取配置快照 + `task_id` URL 编码 |
| 前置依赖 | `05-设置路由异步化写盘与Windows原子替换重试.md`、`08-全局共享HTTP连接池与统一退避及联网搜索限流.md`、`21-MinerU异步任务未知状态收敛与提交下载超时约束.md` |
| 后续受影响任务 | 无 |

## 一、问题描述与精确代码定位

- `service/mineru_client.py:188, 256, 347-359, 459-519, 580-604`：
  - 线性退避 `min(poll_interval * consecutive_errors, 10.0)` 无 jitter，连续 5 次异常仅约 **20s** 即判失败；
  - `_probe_resume_task` 对瞬断/5xx/429 零重试；
  - `service/mineru_client.py:516` 的 `resp.raise_for_status()`（`httpx 0.28.1` 会拦截 3xx/非 2xx 并抛出 `HTTPStatusError`）与 `resp.json()`（未捕获 `JSONDecodeError`/`ValueError`）均位于 `try ... except httpx.HTTPError` **之外**，导致网关偶发 3xx 重定向维护页或 200 HTML 错页时直接抛出未捕获异常中止整次轮询、无法计入瞬断重试；
  - 排队前固定部分参数（`base_url`/`timeout`/`request_mode`），排队后现读其余参数（`poll_interval`/`backend`），产生配置快照撕裂；
  - 直接 Python 调用传入 `submit_timeout=0` 时因 `or` 静默回落 60；
  - 默认 `trust_env=True`（由 `08` 共享客户端统一改为 `False`）；
- `service/mineru_client.py:273, 336, 447`：直接字符串拼接 `task_id` 到 URL 路径，未转义。
- `service/mineru_client.py:73-94`：无法识别的 JSON 结构静默返回 `{"md_content": "", "middle_json": ""}`。
- `utils/config.py:88-108`：`poll_interval: float = Field(2.0, gt=0)` 缺安全下限（API 可传 `1e-6` 触发热循环）；未校验 `submit_timeout`/`poll_timeout`/`result_timeout <= parse_timeout` 及 `base_url` 协议。

## 二、根因、触发条件与实证影响

1. **容错窗口过短导致批量误杀**：远端 MinerU 滚动更新或短时重启通常需 30–60s，当前 `2+4+6+8=20s` 的容错窗口会把全部在途任务批量判失败。
2. **微秒轮询热循环**：虽前端 `ui/js/settings.js:78` 设 `min: 0.5`，但直接调用 `PATCH /settings/config` 可传 `poll_interval=1e-6`（**已实证 `N02`**）打爆远端服务与本机 CPU。
3. **非 JSON / 3xx 网关维护页零容错**：`httpx 0.28.1` 的 `raise_for_status()` 会对 `3xx` 抛出 `HTTPStatusError`，但由于 `service/mineru_client.py:516` 的 `resp.raise_for_status()` 与 `:519` 的 `resp.json()` 均放在 `try/except` 块之外，网关偶发返回 302 重定向或 HTTP 200 HTML 维护页时，会直接抛未捕获异常炸掉整份长任务而无法走瞬断重试。
4. **实证依据**：`N02` 实证 `MineruConfig(poll_interval=1e-6, parse_timeout=10)` 通过校验；其余静态逐行核实。

## 三、已确认改造方案与详细实施设计

### 3.1 设计原则与定制约束
- 保持 `21` 约束：**不**对 `parse_timeout` 添加小上限（支持超大文件超长解析）。
- 兼容 `settings.js` 前端已有最小/步长约束，后端补齐防呆下限。

### 3.2 数据模型 / 配置变更
- `utils/config.py` `MineruConfig` 校验加强：
  - `poll_interval: float = Field(2.0, ge=0.5, le=60.0)`
  - `poll_max_consecutive_errors: int = Field(8, ge=1, le=50)`（配合指数退避默认覆盖 ~3–5 分钟；若保留旧 `config.yaml` 的 `5` 仍合法并受益于新指数退避）
  - `model_validator` 补充校验：`submit_timeout <= parse_timeout`、`poll_timeout <= parse_timeout`、`result_timeout <= parse_timeout`、`base_url` 必须为 `http://` 或 `https://` 且含合法 `netloc`。

### 3.3 分文件改造清单与核心实现逻辑

1. **`service/mineru_client.py`**
   - 轮询退避改用 `08` 的 `compute_retry_delay(consecutive_errors - 1, resp.headers.get("retry-after"), base=poll_interval, cap=30.0)`（±jitter，使 5 次连续错即可跨越 ~60–120s，8 次跨越 ~3–5 分钟）。
   - `_parse_json_safe(resp)`：将 `resp.raise_for_status()` 与 JSON 解析统一纳入 `try/except` 保护；检查 `200 <= resp.status_code < 300`，遇到非预期 `3xx`（重定向维护页）或解析 JSON 抛 `(ValueError, json.JSONDecodeError)` 时，均转为可重试瞬断异常计入 `consecutive_errors`，避免单次网关抖动炸掉长轮询。
   - `_probe_resume_task` 增加 2–3 次轻量重试（仅对网络错误/429/5xx）。
   - 所有 URL 拼接使用 `urllib.parse.quote(task_id, safe="")`。
   - 未知 JSON 响应结构（既无 `results` 也无 `md_content`/`middle_json`）抛出明确协议错误 `RuntimeError` 而非静默返回空字符串。
   - 参数兜底判断改为 `is not None`（不用 `or` 吞掉显式 `0`）。

2. **`service/parse_service.py`**
   - 在拿到 `mineru_parse` 令牌（或在 `25` 的提交器内执行提交前）**一次性抓取 `cfg = get_config().mineru`**，并将 `base_url`、`backend`、`timeout`、`submit_timeout`、`poll_interval`、`poll_timeout`、`result_timeout`、`poll_max_consecutive_errors` 全量显式透传，消除排队前后配置撕裂。

### 3.4 兼容性与防踩坑注意事项
- 若 `test_mineru_client.py` 中有极短 `poll_interval=0.005` 的内部函数调用单测，保持底层 `_parse_pdf_async` 仅做 `max(0.0, poll_interval)` 而非强拒小值，将 `ge=0.5` 校验严格放在 Pydantic `MineruConfig` 层即可。

## 四、测试计划与验收标准

1. **校验测试**：`MineruConfig(poll_interval=0.01)`、`base_url="ftp://x"`、`submit_timeout > parse_timeout` 均抛 `ValidationError`；`MineruConfig(parse_timeout=90000)` 通过。
2. **滚动重启容错测试**：模拟轮询连续 4 次返回 502、第 5 次返回 HTTP 200 HTML 错页、第 6 次返回 `completed`，断言最终解析成功。
3. **URL 安全测试**：`task_id="a/b?c=1"` 探测/拉取路径被正确编码为 `a%2Fb%3Fc%3D1`。
4. **快照一致性测试**：排队期间热更 `backend`/`poll_interval`，断言任务全程使用拿令牌时刻的一份完整快照。
5. **量化验收红线**：`PATCH /settings/config` 传 `poll_interval=1e-6` 返回 422；远端 60s 抖动不误杀在途任务。
