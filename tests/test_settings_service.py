from __future__ import annotations

import re
from pathlib import Path

import pytest
from ruamel.yaml import YAML

from utils.config import get_config, replace_config
from service.settings_service import (
    ConfigConflictError,
    ConfigFieldError,
    SettingsService,
)


CONFIG_TEXT = """\
# 保留这条顶部注释
server:
  host: 0.0.0.0
  port: 5019
mineru:
  base_url: http://mineru.test
  backend: vllm-async-engine
  queue_width: 1
  parse_timeout: 1200
  max_file_size: 104857600
chunking:
  chunk_size: 512  # 保留行内注释
  chunk_overlap: 50
  max_chunk_size: 2048
  separators: ["\\n\\n", "\\n", "。", " "]
embedding:
  base_url: http://embedding.test/v1
  model_name: embedding-old
  api_key: embedding-secret
  embedding_dim: 1024
  batch_size: 8
  timeout: 60
  retry_count: 3
milvus:
  host: milvus.internal
  port: 19530
  password: milvus-secret
mysql:
  host: mysql.internal
  port: 3306
  database: parser
  username: root
  password: mysql-secret
extraction:
  llm_base_url: http://llm.test/v1
  llm_model: qwen
  llm_api_key: extraction-secret
  llm_timeout: 60
  llm_retry_count: 3
  max_context_length: 4096
  extra_params: {}
table_name_validation:
  llm_base_url: null
  llm_model: null
  llm_api_key: table-secret
  llm_timeout: null
  llm_retry_count: null
  max_context_length: null
  max_context_lines: 3
  max_concurrency: 20
  extra_params: null
analysis:
  calc_precision: 2
  judge_timeout: 30
  max_concurrency: 10
  enable_thinking: true
  extra_body: {legacy: true}
rerank:
  base_url: http://rerank.test/v2
  model: rerank-test
  api_key: rerank-secret
  timeout: 30
  retry_count: 2
concurrency:
  task_analysis: 4
vl_model:
  base_url: http://vl.test/v1
  api_key: vl-secret
  model: vl-old
  temperature: 0.1
  max_tokens: 4096
  timeout: 180
  extra_params: {}
  global_max_concurrency: 8
  default_max_pixels: 4000000
  pdf_storage_dir: uploads
web_search:
  base_url: https://api.bochaai.com/v1/web-search
  api_key: bocha-secret
  count: 5
  summary: true
  freshness: noLimit
  timeout: 10
  retry_count: 2
  max_result_length: 4000
storage:
  max_total_bytes: 0
  max_retention_minutes: 0
  cleanup_interval_minutes: 10
settings:
  password: admin-password
  session_minutes: 30
  secure_cookie: false
"""


@pytest.fixture
def config_path(tmp_path: Path) -> Path:
    path = tmp_path / "config.yaml"
    path.write_text(CONFIG_TEXT, encoding="utf-8")
    return path


@pytest.fixture(autouse=True)
def restore_runtime_config():
    original = get_config()
    yield
    replace_config(original)


def test_public_config_only_exposes_allowed_groups_and_secret_status(config_path: Path):
    payload = SettingsService(config_path).read_public_config()

    assert set(payload["config"]) == {
        "mineru",
        "chunking",
        "tokenizer",
        "embedding",
        "milvus",
        "extraction",
        "table_name_validation",
        "analysis",
        "agent",
        "agent_helper",
        "rerank",
        "vl_model",
        "web_search",
        "callback",
        "storage",
        "concurrency",
    }
    assert set(payload["config"]["milvus"]) == {
        "connect_timeout",
        "rpc_timeout",
        "insert_timeout",
        "flush_timeout",
        "keep_alive_time_ms",
        "keep_alive_timeout_ms",
    }
    serialized = repr(payload)
    for secret in (
        "embedding-secret",
        "extraction-secret",
        "table-secret",
        "vl-secret",
        "bocha-secret",
        "rerank-secret",
        "admin-password",
        "mysql-secret",
        "milvus-secret",
    ):
        assert secret not in serialized
    assert payload["config"]["embedding"]["api_key"] == {"configured": True}
    assert payload["config"]["rerank"]["api_key"] == {"configured": True}
    assert payload["config"]["agent"]["api_key"] == {"configured": False}
    assert payload["config"]["agent_helper"]["api_key"] == {"configured": False}
    assert payload["readonly"]["embedding"] == [
        "embedding_dim",
        "batch_size",
        "timeout",
        "retry_count",
    ]
    assert {item["value"] for item in payload["options"]["tokenizer"]["encoding"]} >= {
        "o200k_base"
    }


def test_tokenizer_encoding_is_selectable_and_hot_applied(config_path: Path, tmp_path: Path, monkeypatch):
    import json
    import shutil

    from utils import tokenizer
    from utils.tokenizer import count_tokens

    alternate_dir = tmp_path / "tiktoken"
    alternate_dir.mkdir()
    source_vocab = tokenizer.TOKENIZER_DIR / "o200k_base.tiktoken"
    source_metadata = tokenizer.TOKENIZER_DIR / "o200k_base.json"
    shutil.copyfile(source_vocab, alternate_dir / source_vocab.name)
    shutil.copyfile(source_metadata, alternate_dir / source_metadata.name)
    shutil.copyfile(source_vocab, alternate_dir / "char_test.tiktoken")
    metadata = json.loads(source_metadata.read_text(encoding="utf-8"))
    metadata["name"] = "char_test"
    metadata["pat_str"] = "(?s)."
    metadata.pop("pat_str_parts", None)
    (alternate_dir / "char_test.json").write_text(
        json.dumps(metadata), encoding="utf-8"
    )
    monkeypatch.setattr(tokenizer, "TOKENIZER_DIR", alternate_dir)
    tokenizer.get_encoding.cache_clear()

    try:
        service = SettingsService(config_path)
        before = service.read_public_config()
        choices = {item["value"] for item in before["options"]["tokenizer"]["encoding"]}
        assert choices == {"char_test", "o200k_base"}

        updated = service.update_config(
            base_version=before["version"],
            changes={"tokenizer": {"encoding": "char_test"}},
            secrets={},
        )

        assert updated["config"]["tokenizer"]["encoding"] == "char_test"
        assert get_config().tokenizer.encoding == "char_test"
        assert count_tokens("Hello") == 5
        assert "encoding: char_test" in config_path.read_text(encoding="utf-8")
    finally:
        tokenizer.get_encoding.cache_clear()


def test_analysis_model_settings_and_secret_are_independent(config_path: Path):
    service = SettingsService(config_path)
    before = service.read_public_config()
    assert before["config"]["analysis"]["extra_params"] == {}
    result = service.update_config(
        base_version=before["version"],
        changes={"analysis": {"base_url": "http://judge.test/v1", "model": "judge",
                              "retry_count": 2,
                              "extra_params": {"enable_thinking": False,
                                               "temperature": 0.1}}},
        secrets={"analysis.api_key": {"action": "replace", "value": "analysis-secret"}},
    )
    assert result["config"]["analysis"]["api_key"] == {"configured": True}
    assert "analysis-secret" not in repr(result)
    assert get_config().analysis.api_key == "analysis-secret"
    assert get_config().analysis.model == "judge"
    assert get_config().analysis.extra_params == {
        "enable_thinking": False,
        "temperature": 0.1,
    }
    assert get_config().extraction.api_key == "extraction-secret"
    result = service.update_config(
        base_version=result["version"], changes={},
        secrets={"analysis.api_key": {"action": "clear"}},
    )
    assert get_config().analysis.api_key == ""
    assert get_config().extraction.api_key == "extraction-secret"
    assert result["config"]["analysis"]["api_key"] == {"configured": False}
    written = YAML().load(config_path.read_text(encoding="utf-8"))
    assert "enable_thinking" not in written["analysis"]
    assert "extra_body" not in written["analysis"]


def test_agent_model_secret_and_round_limit_are_settings_managed(config_path: Path):
    service = SettingsService(config_path)
    before = service.read_public_config()
    result = service.update_config(
        base_version=before["version"],
        changes={"agent": {
            "base_url": "http://agent.test/v1",
            "model": "vision-agent",
            "max_rounds": 18,
            "tool_result_max_chars": 32000,
            "extra_params": {"enable_thinking": True},
        }},
        secrets={"agent.api_key": {"action": "replace", "value": "agent-secret"}},
    )

    assert result["config"]["agent"]["api_key"] == {"configured": True}
    assert "agent-secret" not in repr(result)
    assert get_config().agent.model == "vision-agent"
    assert get_config().agent.max_rounds == 18
    assert get_config().agent.tool_result_max_chars == 32000
    assert result["config"]["agent"]["tool_result_max_chars"] == 32000
    assert YAML().load(config_path.read_text(encoding="utf-8"))["agent"]["tool_result_max_chars"] == 32000
    assert get_config().agent.extra_params == {"enable_thinking": True}


def test_retired_model_fields_cannot_be_updated(config_path: Path):
    service = SettingsService(config_path)
    before = service.read_public_config()
    with pytest.raises(ConfigFieldError, match="不允许修改配置字段"):
        service.update_config(
            base_version=before["version"],
            changes={"analysis": {"enable_thinking": False}},
            secrets={},
        )


def test_update_changes_editable_values_and_preserves_closed_config(config_path: Path):
    service = SettingsService(config_path)
    before = service.read_public_config()

    result = service.update_config(
        base_version=before["version"],
        changes={
            "mineru": {"max_file_size": 209715200},
            "chunking": {"chunk_size": 768},
            "embedding": {
                "base_url": "http://embedding-new.test/v1",
                "model_name": "embedding-new",
            },
        },
        secrets={"embedding.api_key": {"action": "keep"}},
    )

    assert result["config"]["mineru"]["max_file_size"] == 209715200
    assert result["config"]["chunking"]["chunk_size"] == 768
    assert result["config"]["embedding"]["model_name"] == "embedding-new"
    written = config_path.read_text(encoding="utf-8")
    assert "# 保留这条顶部注释" in written
    assert "# 保留行内注释" in written
    assert "mysql-secret" in written
    assert "milvus-secret" in written
    assert "admin-password" in written
    assert "embedding-secret" in written


def test_update_can_change_unified_concurrency(config_path: Path):
    service = SettingsService(config_path)
    before = service.read_public_config()

    result = service.update_config(
        base_version=before["version"],
        changes={
            "concurrency": {
                "global_llm": 6,
                "global_embedding": 3,
                "global_rerank": 5,
                "task_extraction": 2,
            }
        },
        secrets={},
    )

    assert result["config"]["concurrency"]["global_llm"] == 6
    assert result["config"]["concurrency"]["global_embedding"] == 3
    assert result["config"]["concurrency"]["global_rerank"] == 5
    assert result["config"]["concurrency"]["task_extraction"] == 2


@pytest.mark.parametrize(
    "changes, rejected_path",
    [
        ({"concurrency": {"task_analysis": 7}}, "concurrency.task_analysis"),
        ({"analysis": {"max_concurrency": 7}}, "analysis.max_concurrency"),
    ],
)
def test_update_rejects_removed_analysis_concurrency_fields(
    config_path: Path, changes: dict, rejected_path: str
):
    service = SettingsService(config_path)
    version = service.read_public_config()["version"]

    with pytest.raises(ConfigFieldError, match=re.escape(rejected_path)):
        service.update_config(base_version=version, changes=changes, secrets={})


def test_successful_save_purges_removed_analysis_concurrency_fields(
    config_path: Path,
):
    service = SettingsService(config_path)
    version = service.read_public_config()["version"]

    result = service.update_config(
        base_version=version,
        changes={"concurrency": {"independent_analysis": 6}},
        secrets={},
    )

    document = YAML(typ="safe").load(config_path.read_text(encoding="utf-8"))
    assert "task_analysis" not in document["concurrency"]
    assert "max_concurrency" not in document["analysis"]
    assert document["table_name_validation"]["max_concurrency"] == 20
    assert result["config"]["concurrency"]["task_file_analysis"] == 4
    assert result["config"]["concurrency"]["independent_analysis"] == 6
    assert "task_analysis" not in result["config"]["concurrency"]
    assert "max_concurrency" not in result["config"]["analysis"]


def test_update_supports_replace_and_clear_secret_actions(config_path: Path):
    service = SettingsService(config_path)
    version = service.read_public_config()["version"]

    replaced = service.update_config(
        base_version=version,
        changes={},
        secrets={
            "embedding.api_key": {"action": "replace", "value": "new-embedding-key"},
            "web_search.api_key": {"action": "clear"},
        },
    )

    assert replaced["config"]["embedding"]["api_key"] == {"configured": True}
    assert replaced["config"]["web_search"]["api_key"] == {"configured": False}
    written = config_path.read_text(encoding="utf-8")
    assert "new-embedding-key" in written
    assert "bocha-secret" not in written


@pytest.mark.parametrize(
    "changes",
    [
        {"mysql": {"host": "attacker"}},
        {"server": {"port": 9999}},
        {"settings": {"password": "changed"}},
        {"embedding": {"embedding_dim": 4096}},
        {"embedding": {"unknown": 1}},
        {"milvus": {"host": "attacker"}},
        {"milvus": {"password": "changed"}},
        {"milvus": {"collection_name": "evil"}},
    ],
)
def test_update_rejects_closed_readonly_and_unknown_fields(config_path: Path, changes: dict):
    service = SettingsService(config_path)
    before = config_path.read_text(encoding="utf-8")

    with pytest.raises(ConfigFieldError):
        service.update_config(
            base_version=service.read_public_config()["version"],
            changes=changes,
            secrets={},
        )

    assert config_path.read_text(encoding="utf-8") == before


def test_update_rejects_stale_version_without_writing(config_path: Path):
    service = SettingsService(config_path)
    before = config_path.read_text(encoding="utf-8")

    with pytest.raises(ConfigConflictError):
        service.update_config(
            base_version="stale-version",
            changes={"mineru": {"queue_width": 2}},
            secrets={},
        )

    assert config_path.read_text(encoding="utf-8") == before


def test_update_can_create_an_open_group_missing_from_legacy_yaml(config_path: Path):
    text = config_path.read_text(encoding="utf-8")
    start = text.index("storage:\n")
    end = text.index("settings:\n")
    config_path.write_text(text[:start] + text[end:], encoding="utf-8")
    service = SettingsService(config_path)

    result = service.update_config(
        base_version=service.read_public_config()["version"],
        changes={"storage": {"max_total_bytes": 1024}},
        secrets={},
    )

    assert result["config"]["storage"]["max_total_bytes"] == 1024
    assert "storage:" in config_path.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "changes",
    [
        {"mineru": {"queue_width": 0}},
        {"chunking": {"chunk_size": -1}},
        {"chunking": {"chunk_size": 100, "chunk_overlap": 100}},
        {"chunking": {"chunk_size": 2049, "max_chunk_size": 2048}},
        {"vl_model": {"global_max_concurrency": 0}},
        {"storage": {"cleanup_interval_minutes": 0}},
    ],
)
def test_update_rejects_invalid_ranges_and_cross_field_values(
    config_path: Path, changes: dict
):
    service = SettingsService(config_path)
    before = config_path.read_text(encoding="utf-8")

    with pytest.raises(ConfigFieldError):
        service.update_config(
            base_version=service.read_public_config()["version"],
            changes=changes,
            secrets={},
        )

    assert config_path.read_text(encoding="utf-8") == before


def test_unknown_top_level_nodes_are_preserved_and_never_exposed(config_path: Path):
    config_path.write_text(
        config_path.read_text(encoding="utf-8")
        + "\ncustom_plugin:\n  api_key: plugin-top-secret\n  enabled: true\n",
        encoding="utf-8",
    )
    service = SettingsService(config_path)

    public = service.read_public_config()
    assert "custom_plugin" not in public["config"]
    assert "plugin-top-secret" not in repr(public)
    updated = service.update_config(
        base_version=public["version"],
        changes={"mineru": {"queue_width": 3}},
        secrets={},
    )

    assert "plugin-top-secret" not in repr(updated)
    written = config_path.read_text(encoding="utf-8")
    assert "custom_plugin:" in written
    assert "plugin-top-secret" in written


@pytest.mark.asyncio
async def test_update_resizes_live_mineru_limiter(config_path: Path):
    """扩容唤醒排队请求，缩容保留在途令牌并阻止新请求超限。"""
    import asyncio
    from utils.concurrency import clear_limiters, get_limiter

    clear_limiters()
    service = SettingsService(config_path)
    limiter = get_limiter("mineru_parse", 1)
    entered, release = asyncio.Event(), asyncio.Event()

    def resize(width):
        service.update_config(
            base_version=service.read_public_config()["version"],
            changes={"mineru": {"queue_width": width}}, secrets={},
        )

    async def waiter():
        async with limiter.context({"file_id": "waiter"}):
            entered.set()
            await release.wait()

    task = None
    try:
        async with limiter.context({"file_id": "holder"}):
            task = asyncio.create_task(waiter())
            await asyncio.sleep(0)
            assert limiter.snapshot()["queued"] == 1
            resize(2)
            await asyncio.wait_for(entered.wait(), 1)
            assert get_limiter("mineru_parse", 2) is limiter
            assert limiter.snapshot()["active"] == 2
            resize(1)
            assert limiter.limit == 1
            assert limiter.snapshot()["active"] == 2
            release.set()
            await asyncio.wait_for(task, 1)
            entered.clear()
            task = asyncio.create_task(waiter())
            await asyncio.sleep(0)
            assert not entered.is_set()
            assert limiter.snapshot()["queued"] == 1
        await asyncio.wait_for(task, 1)
        assert entered.is_set()
        assert limiter.snapshot()["active"] == 0
    finally:
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        clear_limiters()


@pytest.mark.asyncio
async def test_failed_save_keeps_mineru_limiter_capacity(config_path: Path, monkeypatch):
    from service.settings_service import ConfigWriteError
    from utils.concurrency import clear_limiters, get_limiter

    clear_limiters()
    service = SettingsService(config_path)
    limiter = get_limiter("mineru_parse", 1)
    original = get_config()

    def fail_write(document):
        raise ConfigWriteError("写入失败")

    monkeypatch.setattr(service, "_write_atomic", fail_write)
    try:
        with pytest.raises(ConfigWriteError):
            service.update_config(
                base_version=service.read_public_config()["version"],
                changes={"mineru": {"queue_width": 3}}, secrets={},
            )
        assert limiter.limit == 1
        assert get_config() is original
    finally:
        clear_limiters()


def test_invalid_existing_config_error_does_not_echo_input_value(config_path: Path):
    marker = "sensitive-invalid-value"
    config_path.write_text(
        config_path.read_text(encoding="utf-8").replace("queue_width: 1", f"queue_width: {marker}"),
        encoding="utf-8",
    )

    with pytest.raises(ConfigFieldError) as exc_info:
        SettingsService(config_path).read_public_config()

    assert "mineru.queue_width" in str(exc_info.value)
    assert marker not in str(exc_info.value)


@pytest.mark.parametrize(
    "secret_path,operation",
    [
        ("mysql.password", {"action": "clear"}),
        ("embedding.api_key", {"action": "replace", "value": ""}),
        ("embedding.api_key", {"action": "unknown"}),
    ],
)
def test_update_rejects_invalid_secret_operations(
    config_path: Path, secret_path: str, operation: dict
):
    service = SettingsService(config_path)

    with pytest.raises(ConfigFieldError):
        service.update_config(
            base_version=service.read_public_config()["version"],
            changes={},
            secrets={secret_path: operation},
        )


def test_update_mineru_async_settings_and_validate_poll_interval(config_path: Path):
    service = SettingsService(config_path)
    initial = service.read_public_config()
    assert initial["config"]["mineru"]["request_mode"] == "sync"

    updated = service.update_config(
        base_version=initial["version"],
        changes={
            "mineru": {
                "request_mode": "async",
                "parse_timeout": 120,
                "submit_timeout": 30,
                "poll_interval": 1.5,
                "poll_timeout": 10,
                "result_timeout": 90,
                "poll_max_consecutive_errors": 3,
            }
        },
        secrets={},
    )

    mineru_cfg = updated["config"]["mineru"]
    assert mineru_cfg["request_mode"] == "async"
    assert mineru_cfg["submit_timeout"] == 30
    assert mineru_cfg["poll_interval"] == 1.5
    assert mineru_cfg["poll_timeout"] == 10
    assert mineru_cfg["result_timeout"] == 90
    assert mineru_cfg["poll_max_consecutive_errors"] == 3

    with pytest.raises(ConfigFieldError, match="poll_interval"):
        service.update_config(
            base_version=updated["version"],
            changes={"mineru": {"parse_timeout": 5, "poll_interval": 10}},
            secrets={},
        )


def test_write_atomic_retries_permission_error_and_cleans_temp_file(
    config_path: Path, monkeypatch
):
    from service import settings_service as ss

    service = SettingsService(config_path)
    original_replace = ss.os.replace
    attempts = 0
    delays: list[float] = []

    def flaky_replace(src, dst):
        nonlocal attempts
        attempts += 1
        if attempts <= 2:
            raise PermissionError(13, "Access denied")
        return original_replace(src, dst)

    monkeypatch.setattr(ss.os, "replace", flaky_replace)
    monkeypatch.setattr(ss.time, "sleep", delays.append)

    before = service.read_public_config()
    updated = service.update_config(
        base_version=before["version"],
        changes={"mineru": {"queue_width": 4}},
        secrets={},
    )

    assert attempts == 3
    assert delays == [0.02, 0.05]
    assert updated["config"]["mineru"]["queue_width"] == 4
    assert "queue_width: 4" in config_path.read_text(encoding="utf-8")
    assert list(config_path.parent.glob("*.tmp")) == []


def test_write_atomic_raises_after_exhausting_permission_retries_and_cleans_temp(
    config_path: Path, monkeypatch
):
    from service import settings_service as ss
    from service.settings_service import ConfigWriteError, _REPLACE_RETRY_DELAYS

    service = SettingsService(config_path)
    before_text = config_path.read_text(encoding="utf-8")
    attempts = 0
    delays: list[float] = []

    def always_denied(src, dst):
        nonlocal attempts
        attempts += 1
        raise PermissionError(13, "Access denied")

    monkeypatch.setattr(ss.os, "replace", always_denied)
    monkeypatch.setattr(ss.time, "sleep", delays.append)

    before = service.read_public_config()
    with pytest.raises(ConfigWriteError, match="配置文件被占用"):
        service.update_config(
            base_version=before["version"],
            changes={"mineru": {"queue_width": 4}},
            secrets={},
        )

    assert attempts == len(_REPLACE_RETRY_DELAYS) + 1 == 6
    assert delays == list(_REPLACE_RETRY_DELAYS)
    assert config_path.read_text(encoding="utf-8") == before_text
    assert list(config_path.parent.glob("*.tmp")) == []


def test_write_atomic_does_not_retry_non_permission_os_error(
    config_path: Path, monkeypatch
):
    from service import settings_service as ss
    from service.settings_service import ConfigWriteError

    service = SettingsService(config_path)
    attempts = 0
    delays: list[float] = []

    def disk_full(src, dst):
        nonlocal attempts
        attempts += 1
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(ss.os, "replace", disk_full)
    monkeypatch.setattr(ss.time, "sleep", delays.append)

    before = service.read_public_config()
    with pytest.raises(ConfigWriteError, match="写入配置文件失败"):
        service.update_config(
            base_version=before["version"],
            changes={"mineru": {"queue_width": 4}},
            secrets={},
        )

    assert attempts == 1
    assert delays == []
    assert list(config_path.parent.glob("*.tmp")) == []


def test_persist_config_update_swaps_snapshot_under_lock_without_calling_callbacks(
    config_path: Path, monkeypatch
):
    from service import settings_service as ss

    service = SettingsService(config_path)
    calls: list[str] = []
    lock_held_on_replace: list[bool] = []
    original_replace_config = ss.replace_config

    def spy_replace_config(cfg):
        lock_held_on_replace.append(service._write_lock._is_owned())
        return original_replace_config(cfg)

    monkeypatch.setattr(ss, "replace_config", spy_replace_config)
    monkeypatch.setattr(ss, "replace_limiters", lambda limits: calls.append("limiters"))
    monkeypatch.setattr(ss, "notify_config_swapped", lambda cfg: calls.append("hook"))

    before = service.read_public_config()
    new_cfg, new_limits, payload = service.persist_config_update(
        base_version=before["version"],
        changes={"concurrency": {"global_llm": 9}},
        secrets={},
    )

    assert lock_held_on_replace == [True]
    assert calls == []
    assert new_cfg is get_config()
    assert new_limits["global_llm"] == 9
    assert payload["config"]["concurrency"]["global_llm"] == 9


def test_config_swapped_hook_receives_new_config_and_isolates_errors(config_path: Path):
    from service.settings_service import (
        on_config_swapped,
        register_config_swapped_hook,
        unregister_config_swapped_hook,
    )

    received: list[int] = []

    def bad_hook(cfg):
        raise RuntimeError("hook exploded")

    @on_config_swapped
    def good_hook(cfg):
        received.append(cfg.mineru.queue_width)

    register_config_swapped_hook(bad_hook)
    try:
        service = SettingsService(config_path)
        before = service.read_public_config()
        updated = service.update_config(
            base_version=before["version"],
            changes={"mineru": {"queue_width": 5}},
            secrets={},
        )
        assert updated["config"]["mineru"]["queue_width"] == 5
        assert received == [5]
    finally:
        unregister_config_swapped_hook(bad_hook)
        unregister_config_swapped_hook(good_hook)
