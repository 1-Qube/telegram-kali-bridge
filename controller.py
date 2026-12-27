"""Debounced message handling, deduplication, and interactive approval workflow."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Awaitable, Callable, Literal
import unicodedata

from extractor import CodeBlock, compute_blocks_fingerprint, extract_code_blocks
from runner import ExecutionResult, execute_script, format_telegram_reply

SendReplyFn = Callable[[str], Awaitable[None]]
PromptFn = Callable[[str], Awaitable[str]]
EditFn = Callable[[str, str], Awaitable[str]]
ExecutorFn = Callable[..., Awaitable[ExecutionResult]]

_MAX_TRACKED_MESSAGES = 500


def sanitize_for_display(code: str) -> tuple[str, bool]:
    """Escape terminal control and Unicode BiDi/format characters for safe display.

    Returns `(safe_display_text, had_hidden_controls)`. Keeps `\n` and `\t` intact.
    """
    parts: list[str] = []
    had_controls = False

    for ch in code:
        if ch in ("\n", "\t"):
            parts.append(ch)
            continue
        codepoint = ord(ch)
        if (
            codepoint < 0x20
            or 0x7F <= codepoint <= 0x9F
            or unicodedata.category(ch) == "Cf"
        ):
            had_controls = True
            if codepoint <= 0xFF:
                parts.append(f"\\x{codepoint:02x}")
            elif codepoint <= 0xFFFF:
                parts.append(f"\\u{codepoint:04x}")
            else:
                parts.append(f"\\U{codepoint:08x}")
        else:
            parts.append(ch)

    return "".join(parts), had_controls


@dataclass(frozen=True)
class IncomingBotMessage:
    """Normalized incoming message from the target Telegram bot."""

    message_id: int
    text: str
    pre_entities: list[tuple[str, str]] | None = None
    is_outgoing: bool = False


class BridgeController:
    """Coordinates debouncing, deduplication, user approval, execution, and replies."""

    def __init__(
        self,
        workdir: Path,
        send_reply: SendReplyFn,
        prompt_fn: PromptFn,
        edit_fn: EditFn,
        debounce_sec: float = 3.0,
        timeout_sec: float = 120.0,
        max_output_chars: int = 3500,
        history_log: Path | None = None,
        executor: ExecutorFn = execute_script,
        output_cb: Callable[[str], None] = print,
    ) -> None:
        self.workdir = workdir
        self.send_reply = send_reply
        self.prompt_fn = prompt_fn
        self.edit_fn = edit_fn
        self.debounce_sec = debounce_sec
        self.timeout_sec = timeout_sec
        self.max_output_chars = max_output_chars
        self.history_log = history_log
        self.executor = executor
        self.output_cb = output_cb

        self._debounce_tasks: dict[int, asyncio.Task[None]] = {}
        self._active_tasks: set[asyncio.Task[None]] = set()
        self._handled_fingerprints: dict[int, str] = {}
        self._process_lock = asyncio.Lock()

    def handle_message(self, msg: IncomingBotMessage) -> None:
        """Accept a new or edited message and debounce before prompting."""
        if msg.is_outgoing:
            return

        existing = self._debounce_tasks.get(msg.message_id)
        if existing is not None and not existing.done():
            existing.cancel()

        task = asyncio.create_task(self._debounced_process(msg))
        self._debounce_tasks[msg.message_id] = task
        self._active_tasks.add(task)
        task.add_done_callback(self._active_tasks.discard)

    async def wait_idle(self) -> None:
        """Wait until all pending debounces and in-flight approvals finish."""
        while True:
            pending = [t for t in self._active_tasks if not t.done()]
            if not pending:
                break
            await asyncio.gather(*pending, return_exceptions=True)
        async with self._process_lock:
            pass

    async def shutdown(self) -> None:
        """Cancel all pending debounce timers and any in-flight execution cleanly."""
        self._debounce_tasks.clear()
        tasks = [t for t in self._active_tasks if not t.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _debounced_process(self, msg: IncomingBotMessage) -> None:
        current = asyncio.current_task()
        try:
            await asyncio.sleep(self.debounce_sec)
        except asyncio.CancelledError:
            return
        finally:
            if self._debounce_tasks.get(msg.message_id) is current:
                del self._debounce_tasks[msg.message_id]

        async with self._process_lock:
            try:
                await self._process_message(msg)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.output_cb(
                    f"\n[ERROR] Unexpected error handling msg #{msg.message_id}: {exc}"
                )

    def _record_fingerprint(self, message_id: int, fingerprint: str) -> None:
        if message_id in self._handled_fingerprints:
            del self._handled_fingerprints[message_id]
        self._handled_fingerprints[message_id] = fingerprint
        while len(self._handled_fingerprints) > _MAX_TRACKED_MESSAGES:
            oldest = next(iter(self._handled_fingerprints))
            del self._handled_fingerprints[oldest]

    def _stream_chunk(self, chunk: str) -> None:
        if self.output_cb is print:
            print(chunk, end="", flush=True)
        else:
            self.output_cb(chunk)

    def _append_history(self, message_id: int, result: ExecutionResult) -> None:
        if self.history_log is None:
            return
        ts = datetime.now(timezone.utc).isoformat()
        status = "TIMEOUT" if result.timed_out else f"exit={result.exit_code}"
        entry = (
            f"\n=== {ts} | msg={message_id} | runner={result.runner} "
            f"| {status} | {result.duration_sec:.2f}s ===\n"
            f"--- SCRIPT ---\n{result.code}\n"
            f"--- OUTPUT ---\n{result.output}\n"
        )
        self.history_log.parent.mkdir(parents=True, exist_ok=True)
        with self.history_log.open("a", encoding="utf-8") as fh:
            fh.write(entry)

    async def _prompt_for_block(
        self,
        block: CodeBlock,
        index: int,
        total: int,
        message_id: int,
    ) -> tuple[Literal["bash", "python3"] | None, str, str | None]:
        """Prompt user for a single block.

        Returns `(chosen_runner, final_code, custom_reply)`.
        """
        code = block.code
        runner = block.runner

        while True:
            label = (
                f"{runner} ({block.language})"
                if block.language and runner != "unknown"
                else ("unlabeled — pick runner" if runner == "unknown" else runner)
            )
            safe_display, has_controls = sanitize_for_display(code)
            warning_line = (
                "[WARNING] Script contains hidden terminal/control characters "
                "(escaped below for safe review)!\n"
                if has_controls
                else ""
            )
            self.output_cb(
                f"\n{'=' * 60}\n"
                f"Script {index}/{total} (msg #{message_id}) | Runner: {label}\n"
                f"{warning_line}"
                f"{'-' * 60}\n"
                f"{safe_display}\n"
                f"{'=' * 60}"
            )

            if runner == "unknown":
                choice = (
                    await self.prompt_fn(
                        "[b] run as bash / [p] run as python3 / [e] edit / [n] skip / [r] custom reply > "
                    )
                ).strip().lower()
                if choice == "b":
                    return "bash", code, None
                if choice == "p":
                    return "python3", code, None
                if choice == "e":
                    try:
                        code = await self.edit_fn(code, "bash")
                    except Exception as exc:
                        self.output_cb(f"[ERROR] Failed to edit script: {exc}")
                    continue
                if choice == "r":
                    reply = (await self.prompt_fn("Custom reply to send > ")).strip()
                    return None, code, (reply or None)
                if choice in ("n", ""):
                    return None, code, None
                self.output_cb("Please enter b, p, e, n, or r.")
            else:
                choice = (
                    await self.prompt_fn(
                        "[y] run / [n] skip / [e] edit / [r] custom reply > "
                    )
                ).strip().lower()
                if choice == "y":
                    return runner, code, None
                if choice == "e":
                    try:
                        code = await self.edit_fn(code, runner)
                    except Exception as exc:
                        self.output_cb(f"[ERROR] Failed to edit script: {exc}")
                    continue
                if choice == "r":
                    reply = (await self.prompt_fn("Custom reply to send > ")).strip()
                    return None, code, (reply or None)
                if choice in ("n", ""):
                    return None, code, None
                self.output_cb("Please enter y, n, e, or r.")

    async def _process_message(self, msg: IncomingBotMessage) -> None:
        blocks = extract_code_blocks(msg.text, pre_entities=msg.pre_entities)
        if not blocks:
            return

        fingerprint = compute_blocks_fingerprint(blocks)
        if self._handled_fingerprints.get(msg.message_id) == fingerprint:
            return
        self._record_fingerprint(msg.message_id, fingerprint)

        results: list[ExecutionResult] = []
        custom_replies: list[str] = []

        for idx, block in enumerate(blocks, start=1):
            chosen_runner, final_code, custom_reply = await self._prompt_for_block(
                block, idx, len(blocks), msg.message_id
            )
            if custom_reply:
                custom_replies.append(custom_reply)
            if chosen_runner is None:
                continue

            self.output_cb(
                f"\n>>> Running with {chosen_runner} (timeout {self.timeout_sec:.0f}s)..."
            )
            try:
                result = await self.executor(
                    final_code,
                    chosen_runner,
                    self.workdir,
                    self.timeout_sec,
                    stream_cb=self._stream_chunk,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.output_cb(f"\n[ERROR] Failed to execute script: {exc}")
                continue

            status = "TIMEOUT" if result.timed_out else f"exit {result.exit_code}"
            self.output_cb(f"\n<<< Finished ({status}, {result.duration_sec:.1f}s)")
            results.append(result)
            try:
                self._append_history(msg.message_id, result)
            except OSError as exc:
                self.output_cb(f"[WARNING] Failed to write history log: {exc}")

        if results:
            reply_text = format_telegram_reply(
                results, max_output_chars=self.max_output_chars
            )
            try:
                await self.send_reply(reply_text)
                self.output_cb(">>> Sent terminal output back to bot.")
            except Exception as exc:
                self.output_cb(f"[ERROR] Failed to send terminal output to bot: {exc}")

        for custom in custom_replies:
            try:
                await self.send_reply(custom)
                self.output_cb(">>> Sent custom reply to bot.")
            except Exception as exc:
                self.output_cb(f"[ERROR] Failed to send custom reply to bot: {exc}")
