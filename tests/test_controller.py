import asyncio
import pytest
from pathlib import Path
from controller import BridgeController, IncomingBotMessage
from runner import ExecutionResult


@pytest.mark.asyncio
async def test_ignores_outgoing_messages(tmp_path: Path):
    replies, prompts = [], []

    async def send(text):
        replies.append(text)

    async def prompt(msg):
        prompts.append(msg)
        return "y"

    async def edit(code, runner):
        return code

    ctrl = BridgeController(tmp_path, send, prompt, edit, debounce_sec=0.05)
    ctrl.handle_message(IncomingBotMessage(1, "```bash\necho hi\n```", is_outgoing=True))
    await asyncio.sleep(0.12)
    await ctrl.wait_idle()
    assert replies == []
    assert prompts == []


@pytest.mark.asyncio
async def test_debounce_and_fingerprint_dedup(tmp_path: Path):
    replies, executed = [], []

    async def send(text):
        replies.append(text)

    async def prompt(msg):
        return "y"

    async def edit(code, runner):
        return code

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

    async def send(text):
        replies.append(text)

    async def prompt(msg):
        return next(answers)

    async def edit(code, runner):
        return "echo edited"

    async def fake_exec(code, runner, workdir, timeout_sec, stream_cb=None):
        executed.append((runner, code))
        return ExecutionResult(runner, code, 0, "edited\n", 0.1, False)

    ctrl = BridgeController(
        tmp_path,
        send,
        prompt,
        edit,
        debounce_sec=0.05,
        history_log=tmp_path / "history.log",
        executor=fake_exec,
    )
    ctrl.handle_message(
        IncomingBotMessage(20, "```bash\necho orig\n```\n```bash\necho two\n```")
    )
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

    async def send(text):
        replies.append(text)

    async def prompt(msg):
        return next(answers)

    async def edit(code, runner):
        return code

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


@pytest.mark.asyncio
async def test_prompt_escapes_ansi_and_bidi_control_chars(tmp_path: Path):
    printed: list[str] = []

    async def send(text):
        pass

    async def prompt(msg):
        return "n"

    async def edit(code, runner):
        return code

    ctrl = BridgeController(
        tmp_path, send, prompt, edit, debounce_sec=0.02, output_cb=printed.append
    )
    malicious = "```bash\necho ok\x1b[2A\x1b[2Krm -rf /tmp/x\u202e\n```"
    ctrl.handle_message(IncomingBotMessage(100, malicious))
    await asyncio.sleep(0.06)
    await ctrl.wait_idle()

    combined = "\n".join(printed)
    assert "\x1b" not in combined
    assert "\u202e" not in combined
    assert "\\x1b" in combined
    assert "\\u202e" in combined
    assert "WARNING" in combined


@pytest.mark.asyncio
async def test_shutdown_cancels_inflight_execution(tmp_path: Path):
    started = asyncio.Event()
    cancelled = False

    async def send(text):
        pass

    async def prompt(msg):
        return "y"

    async def edit(code, runner):
        return code

    async def slow_exec(code, runner, workdir, timeout_sec, stream_cb=None):
        nonlocal cancelled
        started.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cancelled = True
            raise
        return ExecutionResult(runner, code, 0, "", 0.0, False)

    ctrl = BridgeController(
        tmp_path, send, prompt, edit, debounce_sec=0.02, executor=slow_exec
    )
    ctrl.handle_message(IncomingBotMessage(101, "```bash\nsleep 30\n```"))
    await asyncio.wait_for(started.wait(), timeout=2.0)
    await ctrl.shutdown()
    assert cancelled is True


@pytest.mark.asyncio
async def test_detached_task_error_reported_not_silently_dropped(tmp_path: Path):
    printed: list[str] = []
    sent: list[str] = []
    call_count = 0

    async def flaky_send(text):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            raise RuntimeError("Telegram network down")
        sent.append(text)

    answers = iter(["e", "y", "r", "fallback note"])

    async def prompt(msg):
        return next(answers)

    async def broken_edit(code, runner):
        raise FileNotFoundError("nano not found")

    async def fake_exec(code, runner, workdir, timeout_sec, stream_cb=None):
        return ExecutionResult(runner, code, 0, "ok\n", 0.1, False)

    ctrl = BridgeController(
        tmp_path,
        flaky_send,
        prompt,
        broken_edit,
        debounce_sec=0.02,
        executor=fake_exec,
        output_cb=printed.append,
    )
    ctrl.handle_message(
        IncomingBotMessage(102, "```bash\necho 1\n```\n```bash\necho 2\n```")
    )
    await asyncio.sleep(0.06)
    await ctrl.wait_idle()

    combined = "\n".join(printed)
    assert "nano not found" in combined
    assert "Telegram network down" in combined
    assert sent == ["fallback note"]
