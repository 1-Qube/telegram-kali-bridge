# Telegram-to-Kali Agent Bridge Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build a Python Telethon CLI bridge for Kali Linux that watches `@DeepseekAgentAppBot`, prompts the user to review/approve extracted `bash`/`python3` scripts, streams execution live with timeout protection, and sends formatted terminal output back to `@DeepseekAgentAppBot`.

**Architecture:** Split into four small, testable modules: `extractor.py` (Telegram `MessageEntityPre` + Markdown code-block extraction and fingerprinting), `runner.py` (async subprocess execution with live streaming, process-group timeout cleanup, and Telegram-safe head+tail truncation), `controller.py` (streaming-edit debounce, deduplication, sequential approval queue, and history logging decoupled from Telethon), and `bridge.py` (CLI/env configuration, `$EDITOR` integration, and Telethon client wiring).

**Tech Stack:** Python 3.10+ (tested locally with Python 3.13 via `uv`), `telethon>=1.36,<2`, `python-dotenv>=1.0,<2`, `pytest`, `pytest-asyncio`.

**Spec:** [design.md](file:///C:/Users/Nomad/.gemini/antigravity/brain/5d1b0e1d-46c5-4eac-9fab-1713c42b241d/design.md)

## Global Constraints

- Project directory: `C:\Users\Nomad\.gemini\antigravity\scratch\telegram-kali-bridge`.
- Target bot default: `@DeepseekAgentAppBot` (strictly ignore all other chats/users and outgoing messages).
- Human-in-the-loop approval ON by default: `[y] run / [n] skip / [e] edit / [r] custom reply`.
- Streaming-safe debounce default: `3.0` seconds (configurable via `.env` / CLI).
- Command timeout default: `120` seconds (configurable), killing the full process group on POSIX.
- Output truncation default: `3500` chars (head + tail), final Telegram message strictly `<= 4096` chars.
- Secrets (`.env`, `*.session`, `*.session-journal`) and runtime logs (`bridge_history.log`) must be gitignored and never hardcoded.
- Local test commands run via `uv run --with pytest --with pytest-asyncio --with telethon --with python-dotenv pytest ...`.

## Review Focus

1. **Outgoing-message echo loop:** Sending `[Kali Terminal Output]` (which contains a code block) back to `@DeepseekAgentAppBot` must never re-trigger execution (`is_outgoing=True` messages ignored in `controller.py` and `incoming=True` enforced in `bridge.py`). — *Pinned in Task 3 (`test_ignores_outgoing_messages`) & Task 4 (`test_event_filter_only_incoming`).*
2. **Streaming edits + prose-only re-edits:** Rapid `MessageEdited` updates must debounce until quiet, and editing prose outside an already-handled code block must not re-prompt, while changing the code itself must prompt. — *Pinned in Task 3 (`test_debounce_and_fingerprint_dedup`).*
3. **Telegram `MessageEntityPre` vs raw Markdown with CRLF / non-code blocks:** Bots using Markdown/HTML parse mode strip backticks into `MessageEntityPre`; non-executable blocks (`json`, `yaml`, `text`) must be skipped, and unlabeled blocks must be tagged `"unknown"` so the user explicitly chooses `bash`, `python3`, or skip. — *Pinned in Task 1 (`test_pre_entities_priority_and_filtering`, `test_markdown_fallback_crlf_and_unlabeled`) & Task 3 (`test_unknown_runner_prompts_for_runner`).*
4. **Oversized output, binary bytes, and multi-block replies:** 50,000+ chars, non-UTF-8 bytes, or multiple approved blocks from one message must decode safely and produce a Telegram reply strictly `<= 4096` chars preserving head and tail. — *Pinned in Task 2 (`test_format_reply_hard_limit_4096_multiblock`, `test_execute_script_non_utf8_bytes`).*
5. **Hanging scripts / subprocess timeout cleanup:** A script that sleeps past `timeout_sec` must be killed cleanly (process group on POSIX) and return `timed_out=True, exit_code=None` without hanging the bridge. — *Pinned in Task 2 (`test_execute_script_timeout`).*

---

### Task 1: Project Scaffolding & Code-Block Extractor (`extractor.py`)

**Files:**
- Create: `.gitignore`
- Create: `requirements.txt`
- Create: `.env.example`
- Create: `extractor.py`
- Create: `tests/test_extractor.py`

**Interfaces:**
- Consumes: standard library (`dataclasses`, `hashlib`, `re`, `typing`).
- Produces:
  - `CodeBlock(language: str, runner: Literal["bash", "python3", "unknown"], code: str)`
  - `classify_runner(language: str) -> Literal["bash", "python3", "unknown"] | None`
  - `extract_code_blocks(text: str, pre_entities: Sequence[tuple[str, str]] | None = None) -> list[CodeBlock]`
  - `compute_blocks_fingerprint(blocks: Sequence[CodeBlock]) -> str`

- [ ] **Step 1: Initialize git repo and scaffolding files (`.gitignore`, `requirements.txt`, `.env.example`)**

Create `.gitignore` (ignoring `.env`, `*.session`, `*.session-journal`, `.venv/`, `__pycache__/`, `.pytest_cache/`, `bridge_history.log`), `requirements.txt` (`telethon>=1.36,<2`, `python-dotenv>=1.0,<2`), and `.env.example` with `TG_API_ID`, `TG_API_HASH`, `TARGET_BOT=@DeepseekAgentAppBot`, `TG_SESSION=kali_bridge`, `WORKDIR=.`, `CMD_TIMEOUT=120`, `DEBOUNCE_SECONDS=3.0`, `MAX_OUTPUT_CHARS=3500`, `HISTORY_LOG=bridge_history.log`. Initialize git in the project root (`git init`).

- [ ] **Step 2: Write the failing tests in `tests/test_extractor.py`**

```python
from extractor import (
    CodeBlock,
    classify_runner,
    compute_blocks_fingerprint,
    extract_code_blocks,
)


def test_classify_runner_variants():
    assert classify_runner("bash") == "bash"
    assert classify_runner("SH") == "bash"
    assert classify_runner("shell") == "bash"
    assert classify_runner("zsh") == "bash"
    assert classify_runner("kali") == "bash"
    assert classify_runner("python") == "python3"
    assert classify_runner("Python3") == "python3"
    assert classify_runner("py") == "python3"
    assert classify_runner("") == "unknown"
    assert classify_runner("   ") == "unknown"
    assert classify_runner("json") is None
    assert classify_runner("yaml") is None
    assert classify_runner("text") is None


def test_pre_entities_priority_and_filtering():
    blocks = extract_code_blocks(
        text="Here is a scan:\nwhoami\n{\"a\": 1}",
        pre_entities=[
            ("bash", "whoami\n"),
            ("json", '{"a": 1}'),
            ("python", "print('hi')"),
            ("bash", "   \n  "),
        ],
    )
    assert blocks == [
        CodeBlock(language="bash", runner="bash", code="whoami"),
        CodeBlock(language="python", runner="python3", code="print('hi')"),
    ]


def test_markdown_fallback_crlf_and_unlabeled():
    raw = (
        "Run this:\r\n"
        "```bash\r\n"
        "echo hello\r\n"
        "ls -la\r\n"
        "```\r\n"
        "Config:\r\n"
        "```yaml\r\n"
        "key: val\r\n"
        "```\r\n"
        "```\r\n"
        "uname -a\r\n"
        "```\r\n"
    )
    blocks = extract_code_blocks(raw, pre_entities=None)
    assert blocks == [
        CodeBlock(language="bash", runner="bash", code="echo hello\nls -la"),
        CodeBlock(language="", runner="unknown", code="uname -a"),
    ]


def test_compute_blocks_fingerprint_stable_and_sensitive():
    b1 = [CodeBlock("bash", "bash", "id")]
    b2 = [CodeBlock("sh", "bash", "id")]
    b3 = [CodeBlock("bash", "bash", "whoami")]
    assert compute_blocks_fingerprint(b1) == compute_blocks_fingerprint(b2)
    assert compute_blocks_fingerprint(b1) != compute_blocks_fingerprint(b3)
```

- [ ] **Step 3: Run test to verify it fails**

Run: `uv run --with pytest pytest tests/test_extractor.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'extractor'`

- [ ] **Step 4: Implement `extractor.py`**

Implement `CodeBlock`, `classify_runner`, `extract_code_blocks`, and `compute_blocks_fingerprint` in `extractor.py`:
- Normalize `\r\n` to `\n`, strip outer empty lines (`code.strip("\n")` and ignore whitespace-only blocks).
- Shell language set: `{"bash", "sh", "shell", "zsh", "console", "kali"}`; Python set: `{"python", "python3", "py"}`; empty string -> `"unknown"`; any other language -> `None`.
- If `pre_entities` has at least one entry, extract exclusively from `pre_entities` (even if all are filtered out as non-executable); otherwise parse Markdown triple-backtick fences with regex `r"```([A-Za-z0-9_+-]*)[ \t]*\r?\n(.*?)```"` (`re.DOTALL`).
- `compute_blocks_fingerprint` hashes `"\0".join(f"{b.runner}\x1f{b.code}" for b in blocks)` with SHA-256.

- [ ] **Step 5: Run tests to verify they pass**

Run: `uv run --with pytest pytest tests/test_extractor.py -v`
Expected: 4 passed

- [ ] **Step 6: Commit**

```bash
git add .gitignore requirements.txt .env.example extractor.py tests/test_extractor.py
git commit -m "feat: add project scaffold and code-block extractor"
```

---

### Task 2: Async Script Runner & Telegram Output Formatter (`runner.py`)

**Files:**
- Create: `runner.py`
- Create: `tests/test_runner.py`

**Interfaces:**
- Consumes: standard library (`asyncio`, `dataclasses`, `os`, `pathlib`, `signal`, `sys`, `tempfile`, `time`, `typing`).
- Produces:
  - `TELEGRAM_MAX_LEN = 4096`
  - `ExecutionResult(runner: str, code: str, exit_code: int | None, output: str, duration_sec: float, timed_out: bool)`
  - `truncate_output(output: str, max_chars: int = 3500) -> str`
  - `format_telegram_reply(results: Sequence[ExecutionResult], max_output_chars: int = 3500) -> str`
  - `async def execute_script(code: str, runner: Literal["bash", "python3"], workdir: Path, timeout_sec: float = 120.0, stream_cb: Callable[[str], None] | None = None, python_bin: str = sys.executable, bash_bin: str = "/bin/bash") -> ExecutionResult`

- [ ] **Step 1: Write the failing tests in `tests/test_runner.py`**

```python
import pytest
from pathlib import Path
from runner import (
    TELEGRAM_MAX_LEN,
    ExecutionResult,
    execute_script,
    format_telegram_reply,
    truncate_output,
)


def test_truncate_output_keeps_head_and_tail():
    text = "A" * 2000 + "M" * 4000 + "Z" * 2000
    truncated = truncate_output(text, max_chars=500)
    assert len(truncated) <= 500
    assert truncated.startswith("AAA")
    assert truncated.endswith("ZZZ")
    assert "truncated" in truncated


def test_format_reply_hard_limit_4096_multiblock():
    r1 = ExecutionResult("bash", "cmd1", 0, "X" * 50000, 0.5, False)
    r2 = ExecutionResult("python3", "cmd2", 1, "Y" * 50000, 1.2, False)
    msg = format_telegram_reply([r1, r2], max_output_chars=3500)
    assert len(msg) <= TELEGRAM_MAX_LEN
    assert "[Kali Terminal Output]" in msg
    assert "Exit code: 0" in msg
    assert "Exit code: 1" in msg


def test_format_reply_empty_and_timeout():
    r = ExecutionResult("bash", "sleep 999", None, "", 2.0, True)
    msg = format_telegram_reply([r])
    assert "TIMEOUT" in msg
    assert "(no output)" in msg


@pytest.mark.asyncio
async def test_execute_script_streams_and_captures(tmp_path: Path):
    chunks: list[str] = []
    res = await execute_script(
        code="import sys\nprint('hello')\nprint('err', file=sys.stderr)\n",
        runner="python3",
        workdir=tmp_path,
        timeout_sec=10.0,
        stream_cb=chunks.append,
    )
    assert res.exit_code == 0
    assert res.timed_out is False
    assert "hello" in res.output
    assert "err" in res.output
    assert "".join(chunks) == res.output


@pytest.mark.asyncio
async def test_execute_script_non_utf8_bytes(tmp_path: Path):
    res = await execute_script(
        code="import sys\nsys.stdout.buffer.write(b'ok\\xff\\xfeend\\n')\n",
        runner="python3",
        workdir=tmp_path,
        timeout_sec=10.0,
    )
    assert res.exit_code == 0
    assert "ok" in res.output and "end" in res.output


@pytest.mark.asyncio
async def test_execute_script_timeout(tmp_path: Path):
    res = await execute_script(
        code="import time\nprint('starting', flush=True)\ntime.sleep(30)\n",
        runner="python3",
        workdir=tmp_path,
        timeout_sec=0.5,
    )
    assert res.timed_out is True
    assert res.exit_code is None
    assert "starting" in res.output
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run --with pytest --with pytest-asyncio pytest tests/test_runner.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'runner'`

- [ ] **Step 3: Implement `runner.py`**

Implement `TELEGRAM_MAX_LEN`, `ExecutionResult`, `truncate_output`, `format_telegram_reply`, and `execute_script`:
- `truncate_output`: if `len(output) <= max_chars`, return unchanged. Otherwise split budget ~35% head / ~65% tail minus marker `\n... [truncated {dropped} chars] ...\n`, clamping cleanly if `max_chars` is tiny.
- `format_telegram_reply`: divide `max_output_chars` across `results` (subtracting header/fence overhead so total stays `<= TELEGRAM_MAX_LEN`), sanitize triple backticks inside captured output (replace ```` ``` ```` with ```` ` ` ` ```` so Markdown fence doesn't break), and hard-cap final string to `TELEGRAM_MAX_LEN`.
- `execute_script`: write temp file with `.sh` or `.py` suffix (`newline="\n"`), launch via `asyncio.create_subprocess_exec` with `stdout=PIPE, stderr=STDOUT, cwd=str(workdir)` and `start_new_session=True` on `os.name == "posix"`. Stream chunks via `proc.stdout.read(4096)` decoded with `errors="replace"` (cap stored output at 256 KB keeping head+tail if exceeded), wrap reading+`proc.wait()` in `asyncio.wait_for(..., timeout=timeout_sec)`, kill process group (`os.killpg`) on POSIX or `proc.kill()` on Windows on timeout, and remove temp file in `finally`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run --with pytest --with pytest-asyncio pytest tests/test_runner.py -v`
Expected: 6 passed

- [ ] **Step 5: Commit**

```bash
git add runner.py tests/test_runner.py
git commit -m "feat: add async script runner and Telegram output formatter"
```

---

### Task 3: Streaming Debouncer, Deduplication & Approval Controller (`controller.py`)

**Files:**
- Create: `controller.py`
- Create: `tests/test_controller.py`

**Interfaces:**
- Consumes:
  - `extractor.py`: `CodeBlock`, `extract_code_blocks`, `compute_blocks_fingerprint`
  - `runner.py`: `ExecutionResult`, `execute_script`, `format_telegram_reply`
- Produces:
  - `IncomingBotMessage(message_id: int, text: str, pre_entities: list[tuple[str, str]] | None = None, is_outgoing: bool = False)`
  - `BridgeController(workdir: Path, send_reply: Callable[[str], Awaitable[None]], prompt_fn: Callable[[str], Awaitable[str]], edit_fn: Callable[[str, str], Awaitable[str]], debounce_sec: float = 3.0, timeout_sec: float = 120.0, max_output_chars: int = 3500, history_log: Path | None = None, executor: Callable[..., Awaitable[ExecutionResult]] = execute_script, output_cb: Callable[[str], None] = print)`
  - `BridgeController.handle_message(msg: IncomingBotMessage) -> None`
  - `BridgeController.wait_idle() -> None`
  - `BridgeController.shutdown() -> None`

- [ ] **Step 1: Write the failing tests in `tests/test_controller.py`**

```python
import asyncio
import pytest
from pathlib import Path
from controller import BridgeController, IncomingBotMessage
from runner import ExecutionResult


@pytest.mark.asyncio
async def test_ignores_outgoing_messages(tmp_path: Path):
    replies, prompts = [], []
    async def send(text): replies.append(text)
    async def prompt(msg): prompts.append(msg); return "y"
    async def edit(code, runner): return code

    ctrl = BridgeController(tmp_path, send, prompt, edit, debounce_sec=0.05)
    ctrl.handle_message(IncomingBotMessage(1, "```bash\necho hi\n```", is_outgoing=True))
    await asyncio.sleep(0.12)
    await ctrl.wait_idle()
    assert replies == []
    assert prompts == []


@pytest.mark.asyncio
async def test_debounce_and_fingerprint_dedup(tmp_path: Path):
    replies, executed = [], []
    async def send(text): replies.append(text)
    async def prompt(msg): return "y"
    async def edit(code, runner): return code
    async def fake_exec(code, runner, workdir, timeout_sec, stream_cb=None):
        executed.append((runner, code))
        return ExecutionResult(runner, code, 0, "ok\n", 0.1, False)

    ctrl = BridgeController(
        tmp_path, send, prompt, edit, debounce_sec=0.08, executor=fake_exec
    )
    # Rapid streaming edits on message 10
    ctrl.handle_message(IncomingBotMessage(10, "Thinking..."))
    await asyncio.sleep(0.03)
    ctrl.handle_message(IncomingBotMessage(10, "```bash\nwhoami\n```"))
    await asyncio.sleep(0.15)
    await ctrl.wait_idle()
    assert executed == [("bash", "whoami")]
    assert len(replies) == 1

    # Prose-only edit on same message 10 must NOT re-prompt
    ctrl.handle_message(IncomingBotMessage(10, "Done!\n```bash\nwhoami\n```"))
    await asyncio.sleep(0.15)
    await ctrl.wait_idle()
    assert len(executed) == 1

    # Code change on message 10 MUST prompt again
    ctrl.handle_message(IncomingBotMessage(10, "```bash\nid\n```"))
    await asyncio.sleep(0.15)
    await ctrl.wait_idle()
    assert executed == [("bash", "whoami"), ("bash", "id")]


@pytest.mark.asyncio
async def test_approval_actions_edit_skip_and_custom_reply(tmp_path: Path):
    replies, executed = [], []
    answers = iter(["e", "y", "r", "Please use python instead"])
    async def send(text): replies.append(text)
    async def prompt(msg): return next(answers)
    async def edit(code, runner): return "echo edited"
    async def fake_exec(code, runner, workdir, timeout_sec, stream_cb=None):
        executed.append((runner, code))
        return ExecutionResult(runner, code, 0, "edited\n", 0.1, False)

    ctrl = BridgeController(
        tmp_path, send, prompt, edit, debounce_sec=0.05,
        history_log=tmp_path / "history.log", executor=fake_exec,
    )
    ctrl.handle_message(IncomingBotMessage(20, "```bash\necho orig\n```\n```bash\necho two\n```"))
    await asyncio.sleep(0.12)
    await ctrl.wait_idle()

    assert executed == [("bash", "echo edited")]
    assert len(replies) == 2
    assert "edited" in replies[0]
    assert replies[1] == "Please use python instead"
    assert (tmp_path / "history.log").exists()


@pytest.mark.asyncio
async def test_unknown_runner_prompts_for_runner(tmp_path: Path):
    replies, executed = [], []
    answers = iter(["p"])  # run unlabeled block as python3
    async def send(text): replies.append(text)
    async def prompt(msg): return next(answers)
    async def edit(code, runner): return code
    async def fake_exec(code, runner, workdir, timeout_sec, stream_cb=None):
        executed.append((runner, code))
        return ExecutionResult(runner, code, 0, "42\n", 0.1, False)

    ctrl = BridgeController(
        tmp_path, send, prompt, edit, debounce_sec=0.05, executor=fake_exec
    )
    ctrl.handle_message(IncomingBotMessage(30, "```\nprint(42)\n```"))
    await asyncio.sleep(0.12)
    await ctrl.wait_idle()
    assert executed == [("python3", "print(42)")]
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run --with pytest --with pytest-asyncio pytest tests/test_controller.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'controller'`

- [ ] **Step 3: Implement `controller.py`**

Implement `IncomingBotMessage` and `BridgeController`:
- `handle_message`: immediately ignore if `msg.is_outgoing`. Cancel any pending debounce `asyncio.Task` for `msg.message_id`, schedule a new timer waiting `debounce_sec` before enqueueing `(msg.message_id, blocks, fingerprint)` into an internal serialized processing lock (`asyncio.Lock`) so stdin prompts never overlap.
- Track `self._handled_fingerprints: dict[int, str]`. Skip if `self._handled_fingerprints.get(message_id) == fingerprint`, else record fingerprint once processing starts.
- For each `CodeBlock` in the message:
  - Display header + full code via `output_cb`.
  - If `block.runner == "unknown"`, prompt `[b] run as bash / [p] run as python3 / [e] edit / [n] skip / [r] custom reply`; otherwise prompt `[y] run / [n] skip / [e] edit / [r] custom reply`.
  - On `e`, call `await edit_fn(code, runner)` and re-prompt with the updated code.
  - On `y` (or `b`/`p` for unknown), call `await executor(...)`, collect `ExecutionResult`, and append an entry to `history_log` if configured.
  - On `r`, ask for custom reply text via `prompt_fn("Custom reply to send: ")` and queue it to send via `send_reply`.
  - On `n` (or empty), skip the block.
- After processing all blocks in the message: if any `ExecutionResult`s ran, send `format_telegram_reply(results, max_output_chars)` via `send_reply`; also send any queued custom replies.
- `wait_idle()` awaits pending debounce tasks and acquires/releases the processing lock; `shutdown()` cancels pending timers cleanly.

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run --with pytest --with pytest-asyncio pytest tests/test_controller.py -v`
Expected: 4 passed

- [ ] **Step 5: Commit**

```bash
git add controller.py tests/test_controller.py
git commit -m "feat: add debounced bridge controller with approval workflow"
```

---

### Task 4: Telethon Entrypoint (`bridge.py`), Config Tests & Kali Setup Guide (`README.md`)

**Files:**
- Create: `bridge.py`
- Create: `tests/test_bridge_config.py`
- Create: `README.md`

**Interfaces:**
- Consumes:
  - `controller.py`: `BridgeController`, `IncomingBotMessage`
  - `telethon`: `TelegramClient`, `events`, `tl.types.MessageEntityPre`
  - `dotenv`: `load_dotenv`
- Produces:
  - `BridgeConfig(api_id: int, api_hash: str, target_bot: str, session_name: str, workdir: Path, timeout_sec: float, debounce_sec: float, max_output_chars: int, history_log: Path | None, initial_prompt: str | None = None)`
  - `load_config(argv: Sequence[str] | None = None, env: Mapping[str, str] | None = None) -> BridgeConfig`
  - `extract_pre_entities(message: Any) -> list[tuple[str, str]]`
  - `build_event_filters(bot_entity: Any) -> tuple[events.NewMessage, events.MessageEdited]`
  - `edit_in_editor(code: str, runner: str) -> str`
  - `async def run_bridge(config: BridgeConfig) -> None`

- [ ] **Step 1: Write the failing tests in `tests/test_bridge_config.py`**

```python
import pytest
from pathlib import Path
from bridge import BridgeConfig, extract_pre_entities, load_config


def test_load_config_from_env_and_cli_override(tmp_path: Path):
    env = {
        "TG_API_ID": "123456",
        "TG_API_HASH": "abcdef123456",
        "TARGET_BOT": "@DeepseekAgentAppBot",
        "WORKDIR": str(tmp_path),
        "CMD_TIMEOUT": "90",
        "DEBOUNCE_SECONDS": "2.5",
    }
    cfg = load_config(argv=["--timeout", "45", "--bot", "CustomBot"], env=env)
    assert isinstance(cfg, BridgeConfig)
    assert cfg.api_id == 123456
    assert cfg.api_hash == "abcdef123456"
    assert cfg.target_bot == "@CustomBot"
    assert cfg.timeout_sec == 45.0
    assert cfg.debounce_sec == 2.5
    assert cfg.workdir == tmp_path.resolve()


def test_load_config_requires_credentials():
    with pytest.raises(ValueError, match="TG_API_ID"):
        load_config(argv=[], env={})


def test_extract_pre_entities_uses_telethon_utf16_helper():
    class FakePre:
        def __init__(self, language):
            self.language = language

    class FakeMsg:
        def get_entities_text(self, cls=None):
            return [(FakePre("bash"), "echo 🚀"), (FakePre(""), "ls")]

    assert extract_pre_entities(FakeMsg()) == [("bash", "echo 🚀"), ("", "ls")]


def test_event_filter_only_incoming():
    # Ensure Telethon handler factory enforces incoming=True
    from bridge import build_event_filters
    new_ev, edit_ev = build_event_filters(bot_entity="DeepseekAgentAppBot")
    assert new_ev.incoming is True
    assert edit_ev.incoming is True
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run --with pytest --with telethon --with python-dotenv pytest tests/test_bridge_config.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'bridge'`

- [ ] **Step 3: Implement `bridge.py` and `README.md`**

Implement `bridge.py`:
- `load_config`: parses `.env` (when `env is None`, via `load_dotenv()`) + `argparse` flags (`--bot`, `--workdir`, `--timeout`, `--debounce`, `--max-output`, `--session`, `--no-log`, `--prompt` to optionally send an initial message on startup). Normalizes `target_bot` to start with `@`, validates `TG_API_ID` (int) and `TG_API_HASH` (non-empty), resolves `workdir`.
- `extract_pre_entities(message)`: calls `message.get_entities_text(MessageEntityPre)` and returns `[(getattr(ent, "language", "") or "", txt) for ent, txt in ...]`.
- `build_event_filters(bot_entity)`: returns `(events.NewMessage(chats=bot_entity, incoming=True), events.MessageEdited(chats=bot_entity, incoming=True))`.
- `edit_in_editor(code, runner)`: writes temp file (`.sh` or `.py`), opens `$EDITOR` (default `nano` on POSIX, `notepad` on Windows) via `subprocess.run`, reads updated text, cleans up temp file.
- `run_bridge(config)`: starts `TelegramClient(config.session_name, config.api_id, config.api_hash)`, resolves `bot_entity = await client.get_entity(config.target_bot)`, wires `BridgeController` with `send_reply=lambda text: client.send_message(bot_entity, text)`, `prompt_fn=lambda p: asyncio.to_thread(input, p)`, and `edit_fn=lambda c, r: asyncio.to_thread(edit_in_editor, c, r)`, attaches both `NewMessage` and `MessageEdited` incoming handlers (double-checking `event.out` is False and sender matches `bot_entity.id`), optionally sends `config.initial_prompt`, prints startup banner with working directory and safety notice, and runs until `KeyboardInterrupt`.

Write `README.md`:
- Clear step-by-step Kali Linux setup (`git`/`copy` folder, `python3 -m venv .venv`, `pip install -r requirements.txt`, getting free `TG_API_ID` & `TG_API_HASH` from `my.telegram.org`, copying `.env.example` to `.env`, running `python3 bridge.py`).
- Explanation of interactive approval controls (`y`, `n`, `e`, `r`, plus `b`/`p` for unlabeled blocks) and safety notes (authorized local/lab use only; keep `.env` and `*.session` private).
- Copy-paste **Starter Prompt** to send to `@DeepseekAgentAppBot` so it knows it has a connected Kali Linux terminal and outputs clean `bash`/`python` code blocks one step at a time.

- [ ] **Step 4: Run full test suite**

Run: `uv run --with pytest --with pytest-asyncio --with telethon --with python-dotenv pytest -v`
Expected: All tests in `tests/test_extractor.py`, `tests/test_runner.py`, `tests/test_controller.py`, and `tests/test_bridge_config.py` PASS (18 tests).

- [ ] **Step 5: Commit**

```bash
git add bridge.py tests/test_bridge_config.py README.md
git commit -m "feat: add Telethon bridge CLI entrypoint and Kali Linux setup guide"
```
