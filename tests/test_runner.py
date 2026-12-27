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
