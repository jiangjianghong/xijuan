# 57 · 前端 PDF 按需 Range 加载释放与日志流 rAF 批量渲染（对应评估编号 #60）

| 字段 | 说明 |
|---|---|
| 执行顺序 | `57 / 57`（第 8 波：前端并发放大与浏览器侧瓶颈治理） |
| 对应评估项 | `docs/CONCURRENCY_RISK_ASSESSMENT.md` `#60` |
| 严重级别 | `P1` |
| 来源 | `本次新发现` |
| 最终采纳方案 | 方案 A：`pdfViewer.js` 启用 `disableAutoFetch: true`、`disableStream: true` 与 `rangeChunkSize: 65536`（并以真实 206 / `Content-Range` / 字节数验收）且销毁文档/取消过期渲染 + `log-viewer.js` `requestAnimationFrame` + `DocumentFragment` 批量追加与 `O(1)` 裁剪 + `invocation-logs.js` 限制运行中展开行并发刷新数 + `statistics.js` `AbortController` 与 ECharts 清理 |
| 前置依赖 | `56-前端401锁屏全停轮询与请求超时及弹窗竞态修复.md` |
| 后续受影响任务 | 无 |

## 一、问题描述与精确代码定位

- `ui/js/pdfViewer.js:24-37, 50, 78-104` 与 `ui/js/app.js:837-841`：
  - `pdfjsLib.getDocument({ url })` 未设 `disableAutoFetch: true`（且未配置 `rangeChunkSize`），尽管后端 `GET /file/{file_id}/pdf`（Starlette `FileResponse`）已原生支持 HTTP 206 Range，`pdf.js` 仍会在首屏后自动把整份数十~数百 MB PDF 全量拉完；
  - `pdfViewer.init()` 切换文档与 `app.js:837-841` `closeDrawer()` 均不调用 `_destroyDoc()`，导致内存与 worker 资源持续泄漏；
  - `gotoPage()` 若当前正在渲染，直接丢弃用户最新请求的页码。
- `ui/js/log-viewer.js:196-246, 309`：每来一条 SSE 日志就单独 `appendChild` + 全量 `querySelectorAll('.runtime-log-entry')` 扫描 5,000 节点 + 强制同步读取/写入 `scrollTop = scrollHeight` 引发连续回流。
- `ui/js/invocation-logs.js:89-93, 208`：`load()` 已基于 `item.status !== cached.status || item.updated_at !== cached.updated_at` 做了缓存判断（已终态记录不会每 10s 重复拉取）；但若用户同时展开多条**运行中**记录且 `updated_at` 持续变更，会一次性并发刷新全部运行中详情。
- `ui/js/statistics.js:91, 134-143`（P3）：加载中切换时间窗口会静默丢弃最新选择；6 个 ECharts 实例切页后未释放。

## 二、根因、触发条件与实证影响

1. **大 PDF 带宽与内存双浪费**：查看一份 100 MB 扫描 PDF 的第 1 页，浏览器会在后台自动持续发起请求把剩余 99 MB 全部下载并常驻内存；连续预览 10 份文档且关闭抽屉从不销毁 `_pdfDoc`，极易拖慢浏览器甚至触发 tab 崩溃，且长时间占用连接槽位。
2. **日志流突发渲染冻结页面**：当日志突发达到数百行/秒，或用户取消「暂停」一次性 flush 5,000 条缓冲日志时，逐条 DOM 操作 + 全扫 `querySelectorAll` + 同步回流会造成高达数秒的主线程卡死。
3. **运行中调用日志并发刷新无上限**：`invocation-logs.js` 已对未变更的已完成记录做了缓存跳过；但在高并发批量观察场景下，若同时展开大量**运行中**（`running` / `queued`）记录，单轮定时刷新仍会无上限并发拉取详情 JSON。
4. **实证依据**：静态逐行核实以上 5 个前端文件；确认后端 `FileResponse` 已支持 Range。

## 三、已确认改造方案与详细实施设计

### 3.1 设计原则与定制约束
- 不改变 PDF 预览工具栏交互、日志过滤/暂停/滚动锁定行为、调用日志展开展示及统计图表样式。
- 仅利用 `pdf.js` 与浏览器标准 DOM API（`requestAnimationFrame`、`DocumentFragment`、`AbortController`），不引入新第三方依赖。

### 3.2 数据模型 / 配置变更
- 无后端 DDL / 配置变更。
- 前端模块常量：
  - `pdfViewer.js`：`RANGE_CHUNK_SIZE = 65536`（64 KiB），`disableAutoFetch: true`，`disableStream: true`（强制避免 `pdf.js` 走单连接流式读完）；
  - `log-viewer.js`：沿用既有 `MAX_LOG_ENTRIES` 上限（如 5,000）；
  - `invocation-logs.js`：`MAX_AUTO_REFRESH_EXPANDED = 3`。

### 3.3 分文件改造清单与核心实现逻辑

1. **`ui/js/pdfViewer.js:24-37, 50, 78-104` & `ui/js/app.js:837-841`**
   - 文档加载配置调整（**注意：不能仅凭此配置就假定已走 Range，必须按第四节实测 206 / `Content-Range` / 字节数验收**）：
     ```js
     this._loadingTask = pdfjsLib.getDocument({
       url,
       disableAutoFetch: true,
       disableStream: true,
       rangeChunkSize: 65536,
       withCredentials: true,
     });
     ```
   - 补齐 `_destroyDoc()`（幂等）：
     - 若存在 `this._renderTask`，调用 `this._renderTask.cancel()` 并吞掉 `RenderingCancelledException`；
     - 若存在 `this._loadingTask`，调用 `await this._loadingTask.destroy()`；
     - 若存在 `this._pdfDoc`，调用 `await this._pdfDoc.destroy()`，全部置 `null`。
   - 在 `pdfViewer.init()` 切换新文件**之前**、以及 `app.js:837-841` `closeDrawer()` 关闭预览抽屉时主动调用 `pdfViewer._destroyDoc()`。
   - `gotoPage(pageNum)` 排队取消机制：
     - 若当前有在途 `this._renderTask`，记录 `this._pendingPage = pageNum` 并立即 `this._renderTask.cancel()`；
     - 在当前渲染 `finally` 中检查若 `this._pendingPage !== null`，立即取出最新页码补渲（不再丢弃最新点击的页码）。

2. **`ui/js/log-viewer.js:196-246, 309`**
   - 引入待渲染数组 `this._pendingEntries = []` 与 `this._rafId = null`：
     - 收到 SSE 日志（或取消暂停 flush 缓冲）时只 push 进 `_pendingEntries`，若 `_rafId === null` 则调用 `requestAnimationFrame(() => this._flushPendingEntries())`；
   - `_flushPendingEntries()` 在**单帧**内执行：
     1. 若当前处于滚动贴底状态，在批量插入前**仅读取 1 次** `isAtBottom`；
     2. 创建 `DocumentFragment`，循环构造本批节点并 `fragment.appendChild(el)`，最后一次性 `container.appendChild(fragment)`；
     3. 裁剪超限节点使用 **$O(1)$** 循环替代 `querySelectorAll`：
        ```js
        while (container.childElementCount > MAX_LOG_ENTRIES) {
          container.firstElementChild.remove();
        }
        ```
     4. 若 `isAtBottom`，仅在最后写入 **1 次** `container.scrollTop = container.scrollHeight`（消除每行强制同步回流！）。

3. **`ui/js/invocation-logs.js:89-93, 208`**
   - 保留现有基于 `status + updated_at` 的缓存比对逻辑（已终态记录不重复拉取）；在此基础上对本轮命中的待刷新展开行（主要为 `running` / `queued` 或首次展开未缓存行）增加单轮并发刷新上限（如最多并发刷新最近展开的 **`3` 条**，其余下轮或手动刷新时拉取），避免高并发观察时瞬间发出一批大详情请求。

4. **`ui/js/statistics.js:91, 134-143`**
   - 时间窗口切换引入 `this._abortController` 与请求代次 `this._reqToken`：发起新请求前先 `abort()` 旧请求，仅当响应代次等于最新 `this._reqToken` 时才更新图表（彻底修复加载中切换时间窗口被静默丢弃）；
   - 提供 `cleanup()` / 离开视图钩子，按需对 ECharts 实例执行 `dispose()`（并在切回时惰性重init，避免长期常驻 6 个大画布内存）。

### 3.4 兼容性与防踩坑注意事项
- 若反向代理位于前端与 FastAPI 之间，需确认反代透传 `Range` 请求头且响应保留 `Accept-Ranges: bytes` 与 `206 Partial Content`（且**不能**对 PDF 响应开启 gzip 压缩，否则 Range 会失效退化为 200 全量下载）。
- `pdf.js` 取消 `renderTask` 时会以 `RenderingCancelledException` reject，必须在 `.catch()` 中过滤该错误名，不触发错误弹窗或 console error。
- `log-viewer.js` 清空日志或断开重连时，必须同时 `cancelAnimationFrame(this._rafId)` 并清空 `_pendingEntries`，防止旧缓冲幽灵出现在新视图里。
- `invocation-logs.js` 中用户手动点击「展开」新行或点击「刷新」按钮时不受 3 条自动刷新上限影响，始终拉取最新详情。

## 四、测试计划与验收标准

1. **大 PDF Range 与释放验证**：
   - 打开 100 MB PDF 仅浏览第 1 页：在 DevTools Network 中**逐项核验**真实请求响应：
     - 返回状态码为 **`HTTP 206 Partial Content`**（非 `200 OK`）；
     - 响应头包含 **`Accept-Ranges: bytes`** 与合法 **`Content-Range: bytes ...`**，且未被 gzip/br 压缩（无 `Content-Encoding`）；
     - 首屏所有分段请求**累计传输字节数远小于完整 PDF 体积**（如显著低于全文的 10%–20%）；
   - 快速连续点翻页 1→5→12→20，断言最终稳定停在并渲染出第 **20** 页；
   - 关闭抽屉或连续切换 5 份 PDF 后，验证 `_destroyDoc()` 均被调用、旧 `loadingTask` 被销毁、浏览器堆内存无持续累加。
2. **日志流突发渲染验证**：在暂停状态积攒或通过脚本突发注入 **2,000 条**日志并恢复渲染，断言 DOM 中最多保留上限条数、无 `querySelectorAll` 全扫、`Performance` 火焰图无长任务卡顿（每帧批量追加）。
3. **调用日志与统计页验证**：展开 8 条已完成且 `updated_at` 未变的历史记录等待 30s，断言不触发重复详情拉取（保留现有缓存行为）；展开 6 条持续更新的运行中记录，断言单轮自动刷新并发不超过 3 条；在统计页弱网下先点「7 天」立刻点「30 天」，断言最终图表渲染为 **30 天** 数据。
4. **量化验收红线**：大 PDF 首屏实测 `206` + `Content-Range` + 按需字节数显著小于全文；关抽屉必销毁 `_pdfDoc`；日志流突发 2,000 条页面保持流畅。
