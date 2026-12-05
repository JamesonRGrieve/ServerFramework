# SPDX-License-Identifier: AGPL-3.0-or-later
"""Counting tokens with a model server's own tokenizer. llama.cpp, vLLM and
KoboldCpp each answer a tokenize request at the server's root (its base URL
without ``/v1``); a server that answers none of them has no count to give,
and the caller falls back to an estimate."""

import re
from typing import Any

# A tokenize call is a quick lookup; one slower than this is no answer.
TOKENIZE_TIMEOUT_MS = 5000


def tokenizer_root(base_url: str) -> str:
    """The server's own root, where its tokenize routes are: the base URL
    without ``/v1`` or a completions path."""
    url = re.sub(r"/(chat/)?completions$", "", base_url.rstrip("/"))
    return re.sub(r"/v1$", "", url)


def tokenize_requests(base_url: str, model: str, text: str) -> list[dict[str, Any]]:
    """The requests to try, in order: llama.cpp, vLLM, then KoboldCpp."""
    root = tokenizer_root(base_url)
    return [
        {"url": f"{root}/tokenize", "body": {"content": text}},
        {"url": f"{root}/tokenize", "body": {"model": model, "prompt": text}},
        {"url": f"{root}/api/extra/tokencount", "body": {"prompt": text}},
    ]


def token_count_from(answer: Any) -> int | None:
    """The count in a tokenize answer (vLLM's ``count``, KoboldCpp's
    ``value``, else llama.cpp's ``tokens``), or None when it holds none."""
    if not isinstance(answer, dict):
        return None
    for key in ("count", "value"):
        value = answer.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            return value if value >= 0 else None
    tokens = answer.get("tokens")
    return len(tokens) if isinstance(tokens, list) else None
