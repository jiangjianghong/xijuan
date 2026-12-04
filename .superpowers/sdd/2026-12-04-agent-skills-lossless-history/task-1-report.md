# Task 1 自审报告：事件与附件存储、旧数据迁移

## 范围

仅完成 Task 1。实现改动位于 `model/tables.py`、`service/agent_conversation_service.py`、`service/init_service.py`；测试位于 `tests/test_agent_conversation_service.py`。未修改原始工作区，也未派发子任务。

## 实现自审

- `AgentConversationEvent` 提供 brief 要求的字段；`event_id` 使用 `BigInteger().with_variant(Integer, "sqlite")` 自增主键，并以 `(conversation_id, event_id)` 建立顺序索引。
- `AgentConversationAttachment` 保存会话、轮次、工具调用、文件、页码、MIME 类型、原始图片字节和创建时间；会话外键带级联删除，并为会话归属查询建立索引。
- `migrate_legacy_agent_conversations(session) -> int` 逐条扫描旧会话。消息按原数组顺序插入；每个用户消息开始一个稳定的 `legacy-N` 轮次，随后助手消息沿用当前轮次。消息、文件引用和 context usage 都带 `source="legacy_migration"` 并使用会话创建时间。
- 对有任意旧内容的行，在同一 session 事务内写入全部事件并清空 `messages`、`file_ids`、`context_usage`，最后统一提交。迁移后的行下一次扫描无旧内容，因此不会重复插入。无内容行跳过写入及字段赋值。
- 初始化在 `Base.metadata.create_all()` 和现有旧列补齐流程之后调用迁移；这样 `context_usage` 列缺失的旧库先完成兼容列迁移，再读取旧会话。
- 测试以 SQLite 实际创建并持久化两种模型，验证自增 ID、JSON payload 和图片字节往返；迁移测试覆盖消息顺序及契约、轮次关联、文件引用、用量快照、字段清理、重复运行和空行不变。

## TDD 与验证证据

RED（按 brief 指定命令）：

```text
uv run pytest tests/test_agent_conversation_service.py -k "legacy_migration or conversation_event or conversation_attachment" -v
```

结果：测试收集失败，`ImportError: cannot import name 'AgentConversationAttachment' from 'model.tables'`。失败原因是待实现模型不存在，符合预期的 RED。

GREEN（按 brief 指定命令）：

```text
uv run pytest tests/test_agent_conversation_service.py -v
```

结果：`10 passed in 21.07s`，覆盖新增迁移/模型测试及原有会话、标题、API 和 SSE 持久化测试。

最终差异检查：`git diff --check` 退出码为 0，无空白错误。

## 残余风险

本任务的聚焦测试使用 SQLite；真实 MySQL 启动及迁移未在本地环境连接验证。数据库端列类型使用现有 SQLAlchemy MySQL JSON 模式，SQLite 测试覆盖其本地建表和读写行为。
