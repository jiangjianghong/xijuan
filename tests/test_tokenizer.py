from __future__ import annotations

import shutil

import pytest

from utils.tokenizer import (
    available_encodings,
    count_tokens,
    truncate_text_to_tokens,
    validate_encoding,
)


def test_local_o200k_encoding_is_discoverable_and_counts_text():
    assert "o200k_base" in {item["value"] for item in available_encodings()}
    validate_encoding("o200k_base")
    assert count_tokens("你好，世界。 Hello world", "o200k_base") == 6


@pytest.mark.parametrize("side", ["start", "end"])
def test_truncation_obeys_token_budget_without_invalid_utf8(side: str):
    text = "合同金额为人民币壹佰万元。 " * 80
    result = truncate_text_to_tokens(
        text, 37, side=side, encoding_name="o200k_base"
    )

    assert result
    assert count_tokens(result, "o200k_base") <= 37
    assert "合同金额" in result if side == "start" else "人民币壹佰万元" in result


def test_unknown_local_encoding_is_rejected():
    with pytest.raises(ValueError, match="No usable tiktoken encoding"):
        validate_encoding("missing_encoding")


def test_catalog_hides_corrupted_vocabularies(monkeypatch, tmp_path):
    from utils import tokenizer

    vocab_path = tokenizer.TOKENIZER_DIR / "o200k_base.tiktoken"
    metadata_path = tokenizer.TOKENIZER_DIR / "o200k_base.json"
    shutil.copyfile(vocab_path, tmp_path / vocab_path.name)
    shutil.copyfile(metadata_path, tmp_path / metadata_path.name)
    (tmp_path / vocab_path.name).write_text("not a valid vocabulary", encoding="utf-8")
    monkeypatch.setattr(tokenizer, "TOKENIZER_DIR", tmp_path)
    tokenizer.get_encoding.cache_clear()

    try:
        assert tokenizer.available_encodings() == []
    finally:
        tokenizer.get_encoding.cache_clear()
