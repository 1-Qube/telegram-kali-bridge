# Telegram-to-Kali Agent Bridge

A two-way Python (`Telethon`) bridge that connects a third-party Telegram AI chatbot (default: `@DeepseekAgentAppBot`) to your Kali Linux terminal:

1. You chat with `@DeepseekAgentAppBot` in Telegram (or send a starting prompt via `--prompt`).
2. Whenever `@DeepseekAgentAppBot` outputs a `bash`/`sh` or `python` script, this bridge catches it (even if the bot streams its reply by editing the message), displays the full script in your Kali terminal, and asks for your approval (`[y] run / [n] skip / [e] edit / [r] custom reply`).
3. Approved scripts run live in your Kali terminal with a timeout guardrail, and the captured stdout/stderr + exit code are automatically sent right back to `@DeepseekAgentAppBot` so it can continue to the next step.

> **Safety notice:** Intended strictly for running scripts you review and approve in your own authorized Kali Linux machine or lab environment. Never share your `.env` or `*.session` files.

---

## Step-by-Step Setup on Kali Linux

### 1. Copy this folder to Kali Linux
Copy the `telegram-kali-bridge` folder onto your Kali Linux machine and open a terminal inside it:

```bash
cd telegram-kali-bridge
```

### 2. Create a Python virtual environment and install dependencies
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### 3. Get your free Telegram `api_id` and `api_hash`
1. Open https://my.telegram.org in your browser and log in with your phone number.
2. Click **API development tools**.
3. Create an app (any title/short name works, e.g. `kali-bridge`, platform `Desktop`).
4. Copy your numeric **App api_id** and string **App api_hash**.

### 4. Configure `.env`
```bash
cp .env.example .env
nano .env
```

Fill in your credentials:
```ini
TG_API_ID=12345678
TG_API_HASH=your_actual_api_hash_here
TARGET_BOT=@DeepseekAgentAppBot
WORKDIR=.
CMD_TIMEOUT=120
DEBOUNCE_SECONDS=3.0
MAX_OUTPUT_CHARS=3500
HISTORY_LOG=bridge_history.log
```

### 5. Run the bridge
```bash
python3 bridge.py
```

On the **first run only**, Telethon will ask for your Telegram phone number (with country code, e.g. `+1...`), the login code Telegram sends you, and your 2FA password if you have one enabled. It saves a local `kali_bridge.session` file so future runs connect automatically.

Optional CLI flags:
```bash
python3 bridge.py --workdir ~/lab --timeout 180 --debounce 2.5
python3 bridge.py --prompt "Check what tools and interfaces are available on this Kali VM."
```

---

## Interactive Controls

When `@DeepseekAgentAppBot` replies with a script, the Kali terminal prints it and asks:

- **`y`** — Run the script in Kali, stream output live, and send the captured output back to `@DeepseekAgentAppBot`.
- **`n`** (or Enter) — Skip this script without running it.
- **`e`** — Open the script in `$EDITOR` (defaults to `nano` on Kali) so you can tweak it before deciding whether to run it.
- **`r`** — Skip execution and type a custom text reply to send back to `@DeepseekAgentAppBot`.

For unlabeled code blocks (```` ``` ```` without `bash` or `python`), the bridge asks `[b] run as bash / [p] run as python3 / [e] edit / [n] skip / [r] custom reply`. Non-executable data blocks like `json`, `yaml`, or `text` are automatically ignored.

---

## Starter Prompt for `@DeepseekAgentAppBot`

Paste this into `@DeepseekAgentAppBot` at the start of a chat so it formats scripts reliably for the bridge:

```text
You are connected to my Kali Linux terminal through a two-way bridge.
Whenever you want me to run a command or script:
1. Put it in a single fenced ```bash or ```python code block.
2. Keep each step non-interactive (no prompts waiting for stdin, use flags like -y where appropriate).
3. Stop after outputting the code block and wait for my [Kali Terminal Output] message before taking the next step.
```

---

## Running Tests

```bash
pip install pytest pytest-asyncio
pytest -v
```
