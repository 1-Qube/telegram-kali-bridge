"""Extract runnable code blocks from Telegram bot messages."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Literal, Sequence

RunnerType = Literal["bash", "python3", "unknown"]

_SHELL_LANGS = frozenset({"bash", "sh", "shell", "zsh", "console", "kali"})
_PYTHON_LANGS = frozenset({"python", "python3", "py"})
_FENCE_RE = re.compile(r"```([A-Za-z0-9_+-]*)[ \t]*\r?\n(.*?)```", re.DOTALL)


@dataclass(frozen=True)
class CodeBlock:
    """A single extracted runnable (or unlabeled) code block."""

    language: str
    runner: RunnerType
    code: str


def classify_runner(language: str) -> RunnerType | None:
    """Map a code-block language tag to a runner, 'unknown', or None (skip)."""
    norm = language.strip().lower()
    if not norm:
        return "unknown"
    if norm in _SHELL_LANGS:
        return "bash"
    if norm in _PYTHON_LANGS:
        return "python3"
    return None


def _normalize_code(raw: str) -> str:
    return raw.replace("\r\n", "\n").replace("\r", "\n").strip("\n")


def _build_blocks(pairs: Sequence[tuple[str, str]]) -> list[CodeBlock]:
    result: list[CodeBlock] = []
    for raw_lang, raw_code in pairs:
        lang = (raw_lang or "").strip()
        runner = classify_runner(lang)
        if runner is None:
            continue
        code = _normalize_code(raw_code)
        if not code.strip():
            continue
        result.append(CodeBlock(language=lang, runner=runner, code=code))
    return result


def extract_code_blocks(
    text: str,
    pre_entities: Sequence[tuple[str, str]] | None = None,
) -> list[CodeBlock]:
    """Extract executable code blocks from Telegram MessageEntityPre or Markdown fences.

    When `pre_entities` is provided and non-empty, Telegram's native pre-formatted
    entities take precedence (because Telegram strips backticks from parsed text).
    Otherwise falls back to fenced ```lang ... ``` Markdown blocks in `text`.
    """
    if pre_entities:
        return _build_blocks(pre_entities)

    if not text:
        return []

    matches = _FENCE_RE.findall(text)
    return _build_blocks(matches)


def compute_blocks_fingerprint(blocks: Sequence[CodeBlock]) -> str:
    """Compute a stable SHA-256 fingerprint for deduplicating edited messages."""
    payload = "\0".join(f"{block.runner}\x1f{block.code}" for block in blocks)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()
