"""Async script runner with live terminal streaming, timeouts, and Telegram formatting."""

from __future__ import annotations

import asyncio
import codecs
import os
import signal
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Literal, Sequence

TELEGRAM_MAX_LEN = 4096
_MAX_BUFFER_CHARS = 262_144


@dataclass(frozen=True)
class ExecutionResult:
    """Captured outcome of running a single extracted script."""

    runner: str
    code: str
    exit_code: int | None
    output: str
    duration_sec: float
    timed_out: bool


def truncate_output(output: str, max_chars: int = 3500) -> str:
    """Trim long output to fit within `max_chars`, preserving both head and tail."""
    if max_chars <= 0:
        return ""
    if len(output) <= max_chars:
        return output

    # Estimate marker size, then refine with the exact dropped count.
    dropped = len(output) - max_chars
    marker = f"\n... [truncated {dropped} chars] ...\n"
    if len(marker) >= max_chars:
        return output[:max_chars]

    available = max_chars - len(marker)
    head_len = max(1, int(available * 0.35))
    tail_len = max(0, available - head_len)
    dropped = len(output) - (head_len + tail_len)
    marker = f"\n... [truncated {dropped} chars] ...\n"

    # Re-adjust if the dropped digit count grew by 1-2 chars.
    while head_len + len(marker) + tail_len > max_chars and (head_len > 0 or tail_len > 0):
        if tail_len > head_len:
            tail_len -= 1
        elif head_len > 0:
            head_len -= 1
        dropped = len(output) - (head_len + tail_len)
        marker = f"\n... [truncated {dropped} chars] ...\n"

    if head_len + len(marker) + tail_len > max_chars:
        return output[:max_chars]

    head = output[:head_len] if head_len > 0 else ""
    tail = output[-tail_len:] if tail_len > 0 else ""
    return f"{head}{marker}{tail}"


def _sanitize_for_fence(text: str) -> str:
    return text.replace("```", "` ` `")


def _format_header(result: ExecutionResult, index: int | None = None, total: int = 1) -> str:
    status = "Status: TIMEOUT" if result.timed_out else f"Exit code: {result.exit_code}"
    prefix = f"[Block {index}/{total}] " if index is not None else ""
    return f"{prefix}Runner: {result.runner} | {status} | Duration: {result.duration_sec:.1f}s"


def format_telegram_reply(
    results: Sequence[ExecutionResult],
    max_output_chars: int = 3500,
) -> str:
    """Format one or more ExecutionResults into a Telegram-safe message (<= 4096 chars)."""
    if not results:
        return "[Kali Terminal Output]\n(no commands executed)"

    total = len(results)
    headers = [
        _format_header(res, index=(i + 1 if total > 1 else None), total=total)
        for i, res in enumerate(results)
    ]

    # Calculate exact fixed chrome size so combined text never exceeds TELEGRAM_MAX_LEN.
    title = "[Kali Terminal Output]"
    # Each section joined by "\n\n" adds: "\n\n" (2) + header + "\n```\n" (5) + body + "\n```" (4).
    fixed_len = len(title) + sum(len(h) + 11 for h in headers)
    available_total = max(0, min(max_output_chars, TELEGRAM_MAX_LEN - fixed_len))
    per_block_budget = available_total // total if total else 0

    sections: list[str] = [title]
    for header, res in zip(headers, results):
        raw_body = res.output.strip("\r\n")
        body = _sanitize_for_fence(raw_body) if raw_body else "(no output)"
        if per_block_budget > 0 and len(body) > per_block_budget:
            body = truncate_output(body, max_chars=per_block_budget)
        elif per_block_budget == 0:
            body = ""
        sections.append(f"{header}\n```\n{body}\n```")

    message = "\n\n".join(sections)
    if len(message) > TELEGRAM_MAX_LEN:
        message = message[: TELEGRAM_MAX_LEN - 4] + "\n```"
    return message


def _terminate_process(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is not None:
        return
    if os.name == "posix":
        try:
            os.killpg(proc.pid, signal.SIGKILL)
            return
        except (ProcessLookupError, PermissionError, OSError):
            pass
    try:
        proc.kill()
    except ProcessLookupError:
        pass


async def execute_script(
    code: str,
    runner: Literal["bash", "python3"],
    workdir: Path,
    timeout_sec: float = 120.0,
    stream_cb: Callable[[str], None] | None = None,
    python_bin: str = sys.executable,
    bash_bin: str = "/bin/bash",
) -> ExecutionResult:
    """Execute a bash or python3 script, streaming output live and enforcing timeout."""
    if runner == "bash":
        suffix = ".sh"
        cmd = [bash_bin]
    elif runner == "python3":
        suffix = ".py"
        cmd = [python_bin, "-u"]
    else:
        raise ValueError(f"Unsupported runner: {runner!r}")

    tmp_path: str | None = None
    start = time.monotonic()
    chunks: list[str] = []
    captured_len = 0
    overflowed = False

    def _record(text: str) -> None:
        nonlocal captured_len, overflowed
        if not text:
            return
        if stream_cb is not None:
            stream_cb(text)
        if captured_len < _MAX_BUFFER_CHARS:
            remaining = _MAX_BUFFER_CHARS - captured_len
            if len(text) <= remaining:
                chunks.append(text)
                captured_len += len(text)
            else:
                chunks.append(text[:remaining])
                captured_len += remaining
                overflowed = True
        else:
            overflowed = True

    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            suffix=suffix,
            encoding="utf-8",
            newline="\n",
            delete=False,
        ) as handle:
            handle.write(code)
            if not code.endswith("\n"):
                handle.write("\n")
            tmp_path = handle.name

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            tmp_path,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            cwd=str(workdir),
            start_new_session=(os.name == "posix"),
        )

        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")

        async def _drain_stdout() -> None:
            assert proc.stdout is not None
            while True:
                data = await proc.stdout.read(4096)
                if not data:
                    break
                _record(decoder.decode(data, final=False))
            _record(decoder.decode(b"", final=True))

        drain_task = asyncio.create_task(_drain_stdout())
        timed_out = False
        try:
            await asyncio.wait_for(
                asyncio.gather(drain_task, proc.wait()),
                timeout=timeout_sec,
            )
        except asyncio.TimeoutError:
            timed_out = True
            _terminate_process(proc)
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except asyncio.TimeoutError:
                pass
            try:
                await asyncio.wait_for(drain_task, timeout=1.0)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                drain_task.cancel()
                try:
                    await drain_task
                except asyncio.CancelledError:
                    pass

        output = "".join(chunks)
        if overflowed:
            output += "\n... [output buffer capped at 256 KiB] ...\n"

        duration = time.monotonic() - start
        return ExecutionResult(
            runner=runner,
            code=code,
            exit_code=None if timed_out else proc.returncode,
            output=output,
            duration_sec=duration,
            timed_out=timed_out,
        )
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
