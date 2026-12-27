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
