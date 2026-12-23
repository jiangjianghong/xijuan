"""Local tiktoken encodings and token-budget helpers."""

from __future__ import annotations

import json
import re
import threading
from functools import lru_cache
from pathlib import Path
from typing import Any

from tiktoken import Encoding
from tiktoken.load import load_tiktoken_bpe


TOKENIZER_DIR = Path(__file__).resolve().parent.parent / "tokenizers" / "tiktoken"
_ENCODING_NAME = re.compile(r"^[a-zA-Z0-9_-]+$")


def _encoding_catalog() -> dict[str, tuple[Path, dict[str, Any]]]:
    catalog: dict[str, tuple[Path, dict[str, Any]]] = {}
    if not TOKENIZER_DIR.is_dir():
        return catalog
    for vocab_path in sorted(TOKENIZER_DIR.glob("*.tiktoken")):
        name = vocab_path.stem
        metadata_path = TOKENIZER_DIR / f"{name}.json"
        if not _ENCODING_NAME.fullmatch(name) or not metadata_path.is_file():
            continue
        try:
            metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(metadata, dict) or metadata.get("name") != name:
            continue
        pat_str = metadata.get("pat_str")
        pat_parts = metadata.get("pat_str_parts")
        if not (
            isinstance(pat_str, str) and pat_str
            or isinstance(pat_parts, list)
            and pat_parts
            and all(isinstance(part, str) and part for part in pat_parts)
        ):
            continue
        special_tokens = metadata.get("special_tokens")
        if not isinstance(special_tokens, dict) or any(
            not isinstance(token, str)
            or not isinstance(token_id, int)
            or isinstance(token_id, bool)
            for token, token_id in special_tokens.items()
        ):
            continue
        sha256 = metadata.get("sha256")
        if sha256 is not None and (
            not isinstance(sha256, str) or not re.fullmatch(r"[a-fA-F0-9]{64}", sha256)
        ):
            continue
        vocab_size = metadata.get("explicit_n_vocab")
        if vocab_size is not None and (
            not isinstance(vocab_size, int) or isinstance(vocab_size, bool) or vocab_size < 1
        ):
            continue
        catalog[name] = (vocab_path, metadata)
    return catalog


def available_encodings() -> list[dict[str, str]]:
    """List only encodings whose vocabulary and metadata can be loaded."""
    available = []
    for name in sorted(_encoding_catalog()):
        try:
            validate_encoding(name)
        except Exception:
            # A matching file pair may still contain a bad hash, regex, or BPE
            # vocabulary. Do not offer an encoding that settings cannot apply.
            continue
        available.append({"value": name, "label": name})
    return available


_encoding_lock = threading.Lock()


@lru_cache(maxsize=8)
def _load_encoding_cached(name: str) -> Encoding:
    """Load a local encoding without network access."""
    entry = _encoding_catalog().get(name)
    if entry is None:
        raise ValueError(f"No usable tiktoken encoding found: {name}")
    vocab_path, metadata = entry
    mergeable_ranks = load_tiktoken_bpe(
        str(vocab_path), expected_hash=metadata.get("sha256") or None
    )
    pat_str = metadata.get("pat_str") or "|".join(metadata["pat_str_parts"])
    special_tokens = metadata["special_tokens"]
    return Encoding(
        name=name,
        pat_str=pat_str,
        mergeable_ranks=mergeable_ranks,
        special_tokens=special_tokens,
        explicit_n_vocab=metadata.get("explicit_n_vocab"),
    )


def get_encoding(name: str) -> Encoding:
    """Load a local encoding without network access (thread-safe cold load)."""
    with _encoding_lock:
        return _load_encoding_cached(name)


get_encoding.cache_clear = _load_encoding_cached.cache_clear  # type: ignore[attr-defined]
get_encoding.cache_info = _load_encoding_cached.cache_info  # type: ignore[attr-defined]


def validate_encoding(name: str) -> None:
    """Load the encoding to verify its vocabulary hash and metadata."""
    get_encoding(name)


def encoding_name_for(config: Any | None = None) -> str:
    """Read the selected encoding, with a default for legacy config objects."""
    if config is None:
        from utils.config import get_config

        config = get_config()
    return getattr(getattr(config, "tokenizer", None), "encoding", "o200k_base")


def active_encoding_name() -> str:
    """Read the selected encoding lazily to avoid a config import cycle."""
    return encoding_name_for()


def count_tokens(text: str, encoding_name: str | None = None) -> int:
    """Count ordinary text tokens; special-token spellings remain plain text."""
    if not text:
        return 0
    return len(get_encoding(encoding_name or active_encoding_name()).encode_ordinary(text))


def estimate_message_tokens(message: dict[str, Any], encoding_name: str | None = None) -> int:
    """Estimate one serialized chat message, including a small framing allowance."""
    serialized = json.dumps(message, ensure_ascii=False, separators=(",", ":"))
    return count_tokens(serialized, encoding_name) + 4


def truncate_text_to_tokens(
    text: str,
    max_tokens: int,
    *,
    side: str = "start",
    encoding_name: str | None = None,
) -> str:
    """Keep a prefix or suffix within a token budget without splitting UTF-8 text."""
    if max_tokens <= 0 or not text:
        return ""
    name = encoding_name or active_encoding_name()
    if side not in {"start", "end"}:
        raise ValueError("side must be 'start' or 'end'")
    encoding = get_encoding(name)
    token_ids = encoding.encode_ordinary(text)
    if len(token_ids) <= max_tokens:
        return text
    selected = token_ids[:max_tokens] if side == "start" else token_ids[-max_tokens:]
    candidate = encoding.decode_bytes(selected).decode("utf-8", errors="ignore")
    if len(encoding.encode_ordinary(candidate)) <= max_tokens:
        return candidate

    # 极少数 UTF-8 边界丢字节后重编码 token 数可能略超 max_tokens，用二分搜索替代线性退格。
    low = 0
    high = len(selected) - 1
    best = ""
    while low <= high:
        mid = (low + high) // 2
        if mid == 0:
            low = mid + 1
            continue
        piece = selected[:mid] if side == "start" else selected[-mid:]
        decoded = encoding.decode_bytes(piece).decode("utf-8", errors="ignore")
        if len(encoding.encode_ordinary(decoded)) <= max_tokens:
            best = decoded
            low = mid + 1
        else:
            high = mid - 1
    return best
