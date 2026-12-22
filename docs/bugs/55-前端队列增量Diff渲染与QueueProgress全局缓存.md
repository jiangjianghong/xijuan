# 55 · 前端队列增量 Diff 渲染与 QueueProgress 全局缓存（对应评估编号 #58）

| 字段 | 说明 |
|---|---|
| 执行顺序 | `55 / 57`（第 8 波：前端并发放大与浏览器侧瓶颈治理） |
| 对应评估项 | `docs/CONCURRENCY_RISK_ASSESSMENT.md` `#58` |
| 严重级别 | `P0` |
| 来源 | `延续 + 深化` |
| 最终采纳方案 | 方案 A：`renderQueue()` 按 `data-id` 增量 DOM diff + 局部 `lucide.createIcons({ root })` + 轮询 `dirty` 标记单轮合并 1 次更新 + `loadFileList()` 300ms 防抖 + `QueueProgress` 按 path `d` 字符串全局 `Map` 缓存 + 出队状态查询批量/并发化 |
| 前置依赖 | `54-前端上传3并发池与后台流管控及日志SSE退避.md` |
| 后续受影响任务 | `56-前端401锁屏全停轮询与请求超时及弹窗竞态修复.md` |

## 一、问题描述与精确代码定位

- `ui/js/app.js:273, 312, 334, 345, 371, 380-437`：`renderQueue()` 全量覆写容器 `innerHTML` 并调用无作用域的全局 `lucide.createIcons()`；每有一个文件上传完成即无防抖调用一次 `loadFileList()`。
- `ui/js/app.js:1720-1731, 1756-1776`：轮询中 `processing.forEach` 对每个文件无条件调用 `updateQueueItem()` → `renderQueue()`（即使数据没有任何变化）；文件出队后使用串行 `await API.getFileStatus(fileId)` 逐个拉终态。
- `ui/js/queueProgress.js:10, 25-33, 51`：路径采样点缓存使用以 DOM SVG 节点为键的 `WeakMap`；每次 `renderQueue()` 覆写 `innerHTML` 销毁旧 SVG 节点后，缓存 **100% 未命中**，每个上传卡片都要重跑约 400 次 `getPointAtLength()`。

## 二、根因、触发条件与实证影响

1. **$O(N^2)$ 重绘与 SVG 采样风暴**：一次拖入 50 个文件时，`addToQueue` 连续触发 50 次全量 `renderQueue()`，累计约 `50 × 25.5 × 400 ≈ 51 万次` `getPointAtLength()` 主线程同步调用 + 50 次整棵 DOM 树 `lucide.createIcons()` + 50 次 `loadFileList()` 轰炸后端。
2. **每 2s 无意义循环重绘**：面对 30 个处理中文件，即使没有任何进度变化，每轮 `pollQueueStatus()` 也在 `forEach` 里调用 30 次全量 `renderQueue()`，导致浏览器持续高 CPU、动画卡顿与点击事件丢失。
3. **出队串行等待**：多个文件同时完成出队时，串行 `await API.getFileStatus(fileId)` 逐个发请求，放大完成态延迟。
4. **实证依据**：静态逐行核实 `app.js` 与 `queueProgress.js`。

## 三、已确认改造方案与详细实施设计

### 3.1 设计原则与定制约束
- 保持上传队列卡片视觉样式、圆角矩形进度环动画、状态文案及交互按钮（取消/查看/重试）完全一致。
- DOM 节点一旦创建，只要仍在队列中就**永不重建销毁**（保留 SVG 元素与绑定引用），只做字段级差异更新。

### 3.2 数据模型 / 配置变更
- 无后端 DDL / 配置变更。
- `loadFileList()` 防抖窗口：`300ms`；出队状态并发限制：`4`（或接入后端批量状态查询接口）。

### 3.3 分文件改造清单与核心实现逻辑

1. **`ui/js/app.js:380-437`（`renderQueue()` 增量 diff + 局部图标扫描）**
   - 给每张队列卡片根节点固定属性 `data-id="${item.queueId}"`；
   - `renderQueue()` 按以下三步执行：
     1. **移除**：收集当前 `queue` 中的 `queueId` 集合，遍历容器现有子元素，移除已不在集合中的节点；
     2. **新增/更新**：按顺序遍历 `queue`：
        - 若容器内不存在 `[data-id="${id}"]`，通过模板创建新 DOM 元素插入对应位置，并对**该单个新节点**调用 `lucide.createIcons({ root: newCard })`（不再扫描整棵文档树！）；
        - 若已存在，仅对比缓存的上一帧快照（`status`、`stage`、`progress`、`text`、`error`）是否发生变化：只更新变化的文本节点、`className` 与 `QueueProgress.setProgress(...)`，未变化的卡片**零 DOM 写入**；
     3. **排序微调**：仅在位置确实不同时调用 `insertBefore`。
   - 为 `updateQueueItem(id, patch, { skipRender = false })` 增加 `skipRender` 选项；同时在 `addToQueue` 批量拖入时改为**全部入队后统一调 1 次 `renderQueue()`**。

2. **`ui/js/app.js:1720-1731, 1756-1776`（轮询 `dirty` 合并渲染 + 出队并发/批量）**
   - `pollQueueStatus()` 在 `processing.forEach` 循环中传 `{ skipRender: true }`，仅当某卡片的 `stage` / `progress` / `status` 真实变更时置 `dirty = true`；循环结束后仅当 `dirty === true` 才调用 **1 次** `renderQueue()`。
   - 出队终态查询：若后端已提供批量状态接口则优先 1 次批量拉取；否则用有限并发（如 `MAX_DEQUEUE_STATUS_CONCURRENCY = 4` 的并发池 / `Promise.allSettled`）代替串行逐个 `await`，全部收口后统一更新状态并触发一次防抖刷新列表。

3. **`ui/js/app.js:312, 334, 345, 371`（`loadFileList()` 防抖）**
   - 封装 `scheduleLoadFileList(delay = 300)`：用单一 `timer` 合并 `300ms` 内的多次列表刷新请求（如 50 个文件批量上传完成瞬间仅发出 **1 次** `GET /file/list`）。

4. **`ui/js/queueProgress.js:10, 25-33, 51`（全局 path `d` 字符串缓存）**
   - 将以 DOM 节点为键的 `WeakMap` 替换为以圆角矩形 SVG `path` 字符串 `d` 为键的全局 `Map`（可设简易上限如 64 条防止异常尺寸无限增长）：
     - 同一尺寸的进度卡片在整站生命周期内仅采样 **1 次**（约 400 个点），后续所有卡片与重绘直接 `O(1)` 复用采样数组；
     - 仍保留每节点当前进度值缓存，若进度差值 `< 0.001` 则跳过属性写入。

### 3.4 兼容性与防踩坑注意事项
- `lucide.createIcons({ root: cardEl })` 需确认项目中引入的 `lucide` 版本支持 `root` 参数；若旧版本不支持 `root`，可仅对 `cardEl.querySelectorAll('[data-lucide]')` 做局部替换，或者在状态切换改变图标时才重建图标节点。
- 取消上传按钮点击事件建议改为**队列容器事件委托**（`data-action="cancel"` + `closest('[data-id]')`），配合增量 diff 更稳且减少监听器数量。
- `scheduleLoadFileList` 遇用户主动翻页/切筛选条件时，应立即取消待决防抖定时器并马上请求新条件，避免旧防抖响应覆盖新筛选视图。
- 若 SVG `path` 尺寸随视口响应式变化，基于 `d` 字符串缓存天然按不同几何尺寸分桶，不会算错路径长度。

## 四、测试计划与验收标准

1. **Performance / 调用计数验证**：
   - 在浏览器 DevTools 对 `SVGPathElement.prototype.getPointAtLength` 打计数桩，一次性模拟拖入 50 个文件：断言 `getPointAtLength` 总调用次数降至 **`<= 500` 次**（约 1 种尺寸只采样 1 次，而非 ~51 万次）；
   - 模拟 30 个处理中文件保持状态不变连续 3 轮 2s 轮询：断言每轮触发 **0 次**队列 DOM 重写与 **0 次** `getPointAtLength()`；当其中 2 个文件进度变化时，每轮仅更新这 **2 个卡片**且 `renderQueue()` 仅执行 **1 次**。
2. **列表请求合并验证**：模拟 20 个文件在 100ms 内连续上传/完成，断言 `GET /file/list` 仅发出 **`1` 次**。
3. **出队查询验证**：10 个文件同批出队时，状态查询并发推进而非 10 段串行瀑布流。
4. **量化验收红线**：零全量 `innerHTML` 销毁卡片；零无变化轮询重绘；50 文件批量导入无明显主线程掉帧。
