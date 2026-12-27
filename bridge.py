#!/usr/bin/env python3
"""Telethon two-way bridge between a Telegram AI bot and your Kali Linux terminal."""

from __future__ import annotations

import argparse
import asyncio
import os
import shlex
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from dotenv import load_dotenv
from telethon import TelegramClient, events
from telethon.tl.types import MessageEntityPre

from controller import BridgeController, IncomingBotMessage


@dataclass(frozen=True)
class BridgeConfig:
    """Validated runtime configuration for the Telegram-to-Kali bridge."""

    api_id: int
    api_hash: str
    target_bot: str
    session_name: str
    workdir: Path
    timeout_sec: float
    debounce_sec: float
    max_output_chars: int
    history_log: Path | None
    initial_prompt: str | None = None


def _normalize_bot_username(raw: str) -> str:
    cleaned = raw.strip()
    if not cleaned:
        raise ValueError("TARGET_BOT cannot be empty.")
    return cleaned if cleaned.startswith("@") else f"@{cleaned}"


def load_config(
    argv: Sequence[str] | None = None,
    env: Mapping[str, str] | None = None,
) -> BridgeConfig:
    """Load bridge settings from `.env`/environment variables with CLI flag overrides."""
    if env is None:
        load_dotenv()
        environ: Mapping[str, str] = os.environ
    else:
        environ = env

    parser = argparse.ArgumentParser(
        prog="bridge.py",
        description="Two-way Telethon bridge between @DeepseekAgentAppBot and Kali Linux.",
    )
    parser.add_argument(
        "--bot",
        default=environ.get("TARGET_BOT", "@DeepseekAgentAppBot"),
        help="Target Telegram bot username (default: @DeepseekAgentAppBot).",
    )
    parser.add_argument(
        "--workdir",
        default=environ.get("WORKDIR", "."),
        help="Working directory where approved scripts execute.",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=float(environ.get("CMD_TIMEOUT", "120")),
        help="Max seconds before killing a running script (default: 120).",
    )
    parser.add_argument(
        "--debounce",
        type=float,
        default=float(environ.get("DEBOUNCE_SECONDS", "3.0")),
        help="Seconds to wait after streaming message edits stop (default: 3.0).",
    )
    parser.add_argument(
        "--max-output",
        type=int,
        default=int(environ.get("MAX_OUTPUT_CHARS", "3500")),
        help="Max characters of captured output per Telegram reply (default: 3500).",
    )
    parser.add_argument(
        "--session",
        default=environ.get("TG_SESSION", "kali_bridge"),
        help="Local Telethon session name (default: kali_bridge).",
    )
    parser.add_argument(
        "--history-log",
        default=environ.get("HISTORY_LOG", "bridge_history.log"),
        help="Audit log file path (default: bridge_history.log).",
    )
    parser.add_argument(
        "--no-log",
        action="store_true",
        help="Disable writing executed scripts and outputs to the history log.",
    )
    parser.add_argument(
        "--prompt",
        default=None,
        help="Optional initial message to send to the bot right after connecting.",
    )

    args = parser.parse_args(list(argv) if argv is not None else None)

    raw_api_id = (environ.get("TG_API_ID") or "").strip()
    if not raw_api_id:
        raise ValueError(
            "TG_API_ID is missing. Get it at https://my.telegram.org and set it in .env."
        )
    try:
        api_id = int(raw_api_id)
    except ValueError as exc:
        raise ValueError(f"TG_API_ID must be an integer, got: {raw_api_id!r}") from exc
    if api_id <= 0:
        raise ValueError("TG_API_ID must be a positive integer.")

    api_hash = (environ.get("TG_API_HASH") or "").strip()
    if not api_hash or api_hash == "replace_with_your_api_hash":
        raise ValueError(
            "TG_API_HASH is missing. Get it at https://my.telegram.org and set it in .env."
        )

    if args.timeout <= 0:
        raise ValueError("--timeout must be greater than 0.")
    if args.debounce < 0:
        raise ValueError("--debounce must be >= 0.")
    if args.max_output < 200:
        raise ValueError("--max-output must be at least 200.")

    workdir = Path(args.workdir).expanduser().resolve()
    if not workdir.is_dir():
        raise ValueError(f"Working directory does not exist: {workdir}")

    history_log: Path | None = None
    if not args.no_log and (args.history_log or "").strip():
        history_log = Path(args.history_log).expanduser().resolve()

    return BridgeConfig(
        api_id=api_id,
        api_hash=api_hash,
        target_bot=_normalize_bot_username(args.bot),
        session_name=args.session.strip() or "kali_bridge",
        workdir=workdir,
        timeout_sec=args.timeout,
        debounce_sec=args.debounce,
        max_output_chars=args.max_output,
        history_log=history_log,
        initial_prompt=args.prompt,
    )


def extract_pre_entities(message: Any) -> list[tuple[str, str]]:
    """Extract (language, code) tuples using Telethon's UTF-16-safe entity helper."""
    if not hasattr(message, "get_entities_text"):
        return []
    pairs = message.get_entities_text(MessageEntityPre)
    return [(getattr(entity, "language", "") or "", text) for entity, text in pairs]


def build_event_filters(
    bot_entity: Any,
) -> tuple[events.NewMessage, events.MessageEdited]:
    """Build Telethon filters restricted strictly to incoming messages from the bot."""
    return (
        events.NewMessage(chats=bot_entity, incoming=True),
        events.MessageEdited(chats=bot_entity, incoming=True),
    )


def edit_in_editor(code: str, runner: str) -> str:
    """Open the extracted script in $EDITOR (default: nano on Linux, notepad on Windows)."""
    suffix = ".py" if runner == "python3" else ".sh"
    default_editor = "nano" if os.name == "posix" else "notepad"
    editor_cmd = shlex.split(os.environ.get("EDITOR") or default_editor)

    tmp_path: str | None = None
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

        subprocess.run([*editor_cmd, tmp_path], check=False)
        return Path(tmp_path).read_text(encoding="utf-8").strip("\n")
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _readline_stdin() -> str:
    line = sys.stdin.readline()
    return line.rstrip("\r\n") if line else ""


async def async_prompt(
    prompt: str,
    *,
    _reader: Callable[[], str] | None = None,
) -> str:
    """Read a line from stdin in a Ctrl+C / cancellation-safe manner.

    Uses `loop.add_reader` on POSIX (no threads, immediate cancellation on Ctrl+C)
    and falls back to a daemon thread on Windows/non-selectable streams so
    `asyncio.run`'s default executor never blocks on shutdown.
    """
    if prompt:
        sys.stdout.write(prompt)
        sys.stdout.flush()

    loop = asyncio.get_running_loop()

    if _reader is None and os.name == "posix":
        try:
            fd = sys.stdin.fileno()
        except (AttributeError, OSError, ValueError):
            fd = None

        if fd is not None:
            fut: asyncio.Future[str] = loop.create_future()

            def _on_readable() -> None:
                if fut.done():
                    return
                try:
                    fut.set_result(_readline_stdin())
                except Exception as exc:
                    fut.set_exception(exc)

            try:
                loop.add_reader(fd, _on_readable)
            except (NotImplementedError, OSError, ValueError):
                pass
            else:
                try:
                    return await fut
                finally:
                    loop.remove_reader(fd)

    reader = _reader or _readline_stdin
    fut = loop.create_future()

    def _worker() -> None:
        try:
            value = reader()
        except EOFError:
            value = ""
        except Exception as exc:
            if not fut.done():
                loop.call_soon_threadsafe(fut.set_exception, exc)
            return
        if not fut.done():
            loop.call_soon_threadsafe(fut.set_result, value)

    thread = threading.Thread(target=_worker, daemon=True)
    thread.start()
    return await fut


async def run_bridge(config: BridgeConfig) -> None:
    """Connect to Telegram and run the two-way Kali terminal approval loop."""
    client = TelegramClient(config.session_name, config.api_id, config.api_hash)
    await client.start()

    try:
        bot_entity = await client.get_entity(config.target_bot)
        bot_id = getattr(bot_entity, "id", None)

        async def send_reply(text: str) -> None:
            await client.send_message(bot_entity, text)

        async def edit_fn(code: str, runner: str) -> str:
            return await asyncio.to_thread(edit_in_editor, code, runner)

        controller = BridgeController(
            workdir=config.workdir,
            send_reply=send_reply,
            prompt_fn=async_prompt,
            edit_fn=edit_fn,
            debounce_sec=config.debounce_sec,
            timeout_sec=config.timeout_sec,
            max_output_chars=config.max_output_chars,
            history_log=config.history_log,
        )

        new_filter, edit_filter = build_event_filters(bot_entity)

        async def on_bot_event(event: Any) -> None:
            message = event.message
            if message is None or getattr(message, "out", False):
                return
            if bot_id is not None and getattr(message, "sender_id", bot_id) != bot_id:
                return

            incoming = IncomingBotMessage(
                message_id=message.id,
                text=message.raw_text or "",
                pre_entities=extract_pre_entities(message),
                is_outgoing=False,
            )
            controller.handle_message(incoming)

        client.add_event_handler(on_bot_event, new_filter)
        client.add_event_handler(on_bot_event, edit_filter)

        print("=" * 60)
        print("Telegram-to-Kali Agent Bridge is running")
        print(f"  Target bot : {config.target_bot}")
        print(f"  Workdir    : {config.workdir}")
        print(f"  Timeout    : {config.timeout_sec:.0f}s | Debounce: {config.debounce_sec:.1f}s")
        print(f"  History log: {config.history_log or 'disabled'}")
        print("  Safety     : Always review every script before pressing [y].")
        print("  Stop       : Press Ctrl+C to disconnect.")
        print("=" * 60)

        if config.initial_prompt:
            await send_reply(config.initial_prompt)
            print(">>> Sent initial prompt to bot.")

        try:
            await client.run_until_disconnected()
        finally:
            await controller.shutdown()
    finally:
        await client.disconnect()


def main(argv: Sequence[str] | None = None) -> int:
    try:
        config = load_config(argv=argv)
    except ValueError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2

    try:
        asyncio.run(run_bridge(config))
    except KeyboardInterrupt:
        print("\nBridge stopped.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
