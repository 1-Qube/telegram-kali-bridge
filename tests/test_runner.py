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


@pytest.mark.asyncio
async def test_execute_script_over_256k_preserves_head_and_tail(tmp_path: Path):
    code = (
        "print('HEAD_MARKER')\n"
        "print('X' * 300000)\n"
        "print('TAIL_MARKER')\n"
    )
    res = await execute_script(
        code=code,
        runner="python3",
        workdir=tmp_path,
        timeout_sec=15.0,
    )
    assert res.exit_code == 0
    assert "HEAD_MARKER" in res.output
    assert "TAIL_MARKER" in res.output
    assert "truncated" in res.output


@pytest.mark.asyncio
async def test_execute_script_cancellation_kills_process(tmp_path: Path):
    import asyncio
    import os

    pid_file = tmp_path / "child.pid"
    code = (
        f"import os, time\n"
        f"open({str(pid_file)!r}, 'w').write(str(os.getpid()))\n"
        f"time.sleep(30)\n"
    )
    task = asyncio.create_task(
        execute_script(code=code, runner="python3", workdir=tmp_path, timeout_sec=30.0)
    )
    for _ in range(100):
        if pid_file.exists() and pid_file.read_text().strip():
            break
        await asyncio.sleep(0.05)
    assert pid_file.exists()
    pid = int(pid_file.read_text().strip())

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # Give OS a brief moment to reap the killed process, then verify it is gone.
    await asyncio.sleep(0.2)
    if os.name == "posix":
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
    else:
        import subprocess
        out = subprocess.check_output(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH"], text=True
        )
        assert str(pid) not in out


def test_terminate_process_kills_posix_group_even_after_leader_exit(monkeypatch):
    import runner as runner_mod

    killed_groups: list[tuple[int, int]] = []

    class ExitedLeaderProc:
        pid = 4242
        returncode = 0

        def kill(self):
            raise AssertionError("proc.kill() should not run on already-exited leader")

    monkeypatch.setattr(runner_mod.os, "name", "posix")
    monkeypatch.setattr(runner_mod.signal, "SIGKILL", 9, raising=False)
    monkeypatch.setattr(
        runner_mod.os,
        "killpg",
        lambda pid, sig: killed_groups.append((pid, sig)),
        raising=False,
    )

    runner_mod._terminate_process(ExitedLeaderProc())  # type: ignore[arg-type]
    assert killed_groups == [(4242, 9)]


@pytest.mark.asyncio
async def test_execute_script_timeout_drains_buffered_output_and_kills_children(
    tmp_path: Path, monkeypatch
):
    import os
    import subprocess
    import sys
    import runner as runner_mod

    terminate_calls = 0
    real_terminate = runner_mod._terminate_process

    def spy_terminate(proc):
        nonlocal terminate_calls
        terminate_calls += 1
        return real_terminate(proc)

    monkeypatch.setattr(runner_mod, "_terminate_process", spy_terminate)

    pid_file = tmp_path / "grandchild.pid"
    code = (
        "import subprocess, sys\n"
        f"p = subprocess.Popen([{sys.executable!r}, '-c', 'import time; time.sleep(5)'])\n"
        f"open({str(pid_file)!r}, 'w').write(str(p.pid))\n"
        "print('LEADER_DONE', flush=True)\n"
    )
    try:
        res = await execute_script(
            code=code,
            runner="python3",
            workdir=tmp_path,
            timeout_sec=0.5,
        )
        assert res.timed_out is True
        assert res.exit_code is None
        assert "LEADER_DONE" in res.output
        assert terminate_calls == 1
        if os.name == "posix" and pid_file.exists():
            child_pid = int(pid_file.read_text().strip())
            with pytest.raises(ProcessLookupError):
                os.kill(child_pid, 0)
    finally:
        if os.name != "posix" and pid_file.exists():
            child_pid = pid_file.read_text().strip()
            if child_pid:
                subprocess.run(
                    ["taskkill", "/PID", child_pid, "/F"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                )


@pytest.mark.asyncio
async def test_execute_script_closes_stdin_devnull(tmp_path: Path, monkeypatch):
    import asyncio

    seen_stdin = []
    real_exec = asyncio.create_subprocess_exec

    async def spy_exec(*args, **kwargs):
        seen_stdin.append(kwargs.get("stdin"))
        return await real_exec(*args, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spy_exec)
    res = await execute_script(
        code="import sys\nprint(repr(sys.stdin.read()))\n",
        runner="python3",
        workdir=tmp_path,
        timeout_sec=10.0,
    )
    assert res.exit_code == 0
    assert seen_stdin == [asyncio.subprocess.DEVNULL]
    assert "''" in res.output
