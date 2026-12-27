import pytest
from pathlib import Path
from bridge import BridgeConfig, build_event_filters, extract_pre_entities, load_config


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
    new_ev, edit_ev = build_event_filters(bot_entity="DeepseekAgentAppBot")
    assert new_ev.incoming is True
    assert edit_ev.incoming is True


@pytest.mark.asyncio
async def test_async_prompt_cancels_cleanly_without_hanging():
    import asyncio
    import time
    from bridge import async_prompt

    def blocking_read() -> str:
        time.sleep(10)
        return "late"

    task = asyncio.create_task(async_prompt("> ", _reader=blocking_read))
    await asyncio.sleep(0.05)
    start = time.monotonic()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert (time.monotonic() - start) < 0.5
