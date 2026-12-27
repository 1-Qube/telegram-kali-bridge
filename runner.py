"""Async script runner with live terminal streaming, timeouts, and Telegram formatting."""

from __future__ import annotations

import asyncio
import codecs
from collections import deque
import os
import signal
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Literal, Sequence

TELEGRAM_MAX_LEN = 4096
_HEAD_BUFFER_CHARS = 96_000
_TAIL_BUFFER_CHARS = 160_000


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

    dropped = len(output) - max_chars
    marker = f"\n... [truncated {dropped} chars] ...\n"
    if len(marker) >= max_chars:
        return output[:max_chars]

    available = max_chars - len(marker)
    head_len = max(1, int(available * 0.35))
    tail_len = max(0, available - head_len)
    dropped = len(output) - (head_len + tail_len)
    marker = f"\n... [truncated {dropped} chars] ...\n"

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
    """Kill the subprocess and, on POSIX, its entire process group (even if leader exited)."""
    if os.name == "posix":
        # With start_new_session=True, pgid == proc.pid stays reserved while any
        # grandchild remains alive, so killpg safely terminates lingering children
        # even if the leader already exited and set proc.returncode.
        try:
            os.killpg(proc.pid, signal.SIGKILL)
            return
        except ProcessLookupError:
            return
        except (PermissionError, OSError):
            pass

    if proc.returncode is None:
        try:
            proc.kill()
        except ProcessLookupError:
            pass


class _HeadTailBuffer:
    """Bounded character buffer that preserves both head and rolling tail."""

    def __init__(
        self,
        head_limit: int = _HEAD_BUFFER_CHARS,
        tail_limit: int = _TAIL_BUFFER_CHARS,
    ) -> None:
        self._head_limit = head_limit
        self._tail_limit = tail_limit
        self._head: list[str] = []
        self._head_len = 0
        self._tail: deque[str] = deque()
        self._tail_len = 0
        self.dropped_chars = 0

    def append(self, text: str) -> None:
        if not text:
            return

        if self._head_len < self._head_limit:
            room = self._head_limit - self._head_len
            if len(text) <= room:
                self._head.append(text)
                self._head_len += len(text)
                return
            self._head.append(text[:room])
            self._head_len += room
            text = text[room:]

        self._tail.append(text)
        self._tail_len += len(text)

        while self._tail_len > self._tail_limit:
            excess = self._tail_len - self._tail_limit
            oldest = self._tail[0]
            if len(oldest) <= excess:
                self._tail.popleft()
                self._tail_len -= len(oldest)
                self.dropped_chars += len(oldest)
            else:
                self._tail[0] = oldest[excess:]
                self._tail_len -= excess
                self.dropped_chars += excess

    def getvalue(self) -> str:
        head_text = "".join(self._head)
        tail_text = "".join(self._tail)
        if self.dropped_chars > 0:
            return (
                f"{head_text}"
                f"\n... [output buffer truncated {self.dropped_chars} chars] ...\n"
                f"{tail_text}"
            )
        return head_text + tail_text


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
    proc: asyncio.subprocess.Process | None = None
    drain_task: asyncio.Task[None] | None = None
    start = time.monotonic()
    deadline = start + timeout_sec
    buffer = _HeadTailBuffer()

    def _record(text: str) -> None:
        if not text:
            return
        if stream_cb is not None:
            stream_cb(text)
        buffer.append(text)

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
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            cwd=str(workdir),
            start_new_session=(os.name == "posix"),
        )

        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")

        async def _drain_stdout() -> None:
            assert proc is not None and proc.stdout is not None
            while True:
                data = await proc.stdout.read(4096)
                if not data:
                    break
                _record(decoder.decode(data, final=False))
            _record(decoder.decode(b"", final=True))

        drain_task = asyncio.create_task(_drain_stdout())
        timed_out = False

        # Wait on stdout drain first (without auto-cancelling drain_task on timeout)
        # so buffered output can still be drained right after process-group termination.
        done, _ = await asyncio.wait({drain_task}, timeout=timeout_sec)
        if drain_task not in done:
            timed_out = True
        else:
            # Propagate any unexpected exception from the drain task.
            drain_task.result()
            remaining = max(0.0, deadline - time.monotonic())
            try:
                await asyncio.wait_for(proc.wait(), timeout=remaining)
            except asyncio.TimeoutError:
                timed_out = True

        if timed_out:
            _terminate_process(proc)
            if not drain_task.done():
                try:
                    await asyncio.wait_for(drain_task, timeout=1.0)
                except (asyncio.TimeoutError, asyncio.CancelledError):
                    drain_task.cancel()
                    try:
                        await drain_task
                    except asyncio.CancelledError:
                        pass
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except asyncio.TimeoutError:
                pass
            transport = getattr(proc, "_transport", None)
            if transport is not None:
                transport.close()

        duration = time.monotonic() - start
        return ExecutionResult(
            runner=runner,
            code=code,
            exit_code=None if timed_out else proc.returncode,
            output=buffer.getvalue(),
            duration_sec=duration,
            timed_out=timed_out,
        )
    except BaseException:
        if proc is not None:
            _terminate_process(proc)
        if drain_task is not None and not drain_task.done():
            drain_task.cancel()
            try:
                await drain_task
            except BaseException:
                pass
        if proc is not None and proc.returncode is None:
            try:
                await asyncio.wait_for(proc.wait(), timeout=1.0)
            except BaseException:
                pass
        raise
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
