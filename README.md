# AI Release Tracker

<div align="center">

[![][claude-code-shield]][claude-code-link]
[![][codex-shield]][codex-link]
[![][openclaw-shield]][openclaw-link]

</div>

A monitoring tool for tracking version updates of AI coding tools. Automatically checks for new releases and sends bilingual notifications (English + Chinese) to Telegram.

[中文文档](README_CN.md)

<!-- Links & Images -->
[claude-code-shield]: https://img.shields.io/badge/Telegram-@claude__code__push-0088CC?logo=telegram
[claude-code-link]: https://t.me/claude_code_push
[codex-shield]: https://img.shields.io/badge/Telegram-@codex__push-0088CC?logo=telegram
[codex-link]: https://t.me/codex_push
[openclaw-shield]: https://img.shields.io/badge/Telegram-@openclaw__push-0088CC?logo=telegram
[openclaw-link]: https://t.me/openclaw_push

## Features

- Monitor multiple AI coding tools for version updates
- Parse changelogs from GitHub (CHANGELOG.md or Atom feed)
- AI-powered translation via any OpenAI-compatible API (OpenRouter by default)
- Bilingual Telegram notifications
- GitHub Actions for automated checking every 30 minutes
- Docker support for self-hosting

## Supported Tools

| Tool | Script | Data Source | Telegram |
|------|--------|-------------|----------|
| Claude Code | products/claude_code/checker.py | GitHub CHANGELOG.md | [@claude_code_push](https://t.me/claude_code_push) |
| OpenAI Codex | products/codex/checker.py | GitHub releases Atom feed | [@codex_push](https://t.me/codex_push) |
| OpenClaw | products/openclaw/checker.py | GitHub CHANGELOG.md | [@openclaw_push](https://t.me/openclaw_push) |
| Hermes Agent | products/hermes/checker.py | GitHub Releases API (Atom fallback) | Not configured |

## Quick Start

### Installation

**Requirements:** Python >= 3.14

```bash
# Install uv (if not installed)
# See: https://docs.astral.sh/uv/getting-started/installation/
# macOS/Linux:
curl -LsSf https://astral.sh/uv/install.sh | sh
# Windows:
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"

# Clone and install dependencies
git clone https://github.com/your-username/ai-release-tracker.git
cd ai-release-tracker
uv sync
```

<details>
<summary>Without uv</summary>

```bash
git clone https://github.com/your-username/ai-release-tracker.git
cd ai-release-tracker
pip install .
# Then use `python` instead of `uv run python`
```

</details>

### Usage

```bash
# Check all tools for version updates
uv run python main.py

# Check Claude Code only
uv run python products/claude_code/checker.py

# Check OpenAI Codex only (only stable Rust CLI releases with rust-vX.Y.Z tags; excludes SDK releases)
uv run python products/codex/checker.py

# Check OpenClaw only (excludes beta versions)
uv run python products/openclaw/checker.py

# Check Hermes Agent only
uv run python products/hermes/checker.py

# Push Hermes Agent historical releases (defaults to 3 pending releases)
uv run python products/hermes/pusher.py
uv run python products/hermes/pusher.py --count 5
uv run python products/hermes/pusher.py --all
uv run python products/hermes/pusher.py --dry-run --all

# Batch push Claude Code historical versions to Telegram
uv run python products/claude_code/pusher.py              # Push 3 versions (default)
uv run python products/claude_code/pusher.py --count 5    # Push 5 versions
uv run python products/claude_code/pusher.py --all        # Push all unpushed versions

# Batch push OpenAI Codex historical versions to Telegram
uv run python products/codex/pusher.py

# Fetch all OpenAI Codex releases
uv run python products/codex/fetcher.py

# Batch push OpenClaw historical versions to Telegram
uv run python products/openclaw/pusher.py

# Fetch all OpenClaw releases
uv run python products/openclaw/fetcher.py
```

## Configuration

Create a `.env` file to configure environment variables (auto-loaded by scripts):

```bash
# Telegram notifications (independent config per tool, can use different bots/channels)
CLAUDE_CODE_BOT_TOKEN=your_bot_token
CLAUDE_CODE_CHAT_ID=your_chat_id
CODEX_BOT_TOKEN=your_bot_token
CODEX_CHAT_ID=your_chat_id
OPENCLAW_BOT_TOKEN=your_bot_token
OPENCLAW_CHAT_ID=your_chat_id
HERMES_BOT_TOKEN=
HERMES_CHAT_ID=

# AI Translation (optional, English only if not configured)
LLM_API_KEY=your_llm_api_key
LLM_MODEL=openrouter/deepseek/deepseek-v4-flash-0731
```

Scripts run normally without configuration, just skip the corresponding features.

## GitHub Actions

The project includes automated version checking (`.github/workflows/version-check.yml`):

- Runs every 30 minutes
- Automatically commits version record updates
- Required secrets: `CLAUDE_CODE_BOT_TOKEN`, `CLAUDE_CODE_CHAT_ID`, `CODEX_BOT_TOKEN`, `CODEX_CHAT_ID`, `OPENCLAW_BOT_TOKEN`, `OPENCLAW_CHAT_ID`, `LLM_API_KEY`

## Docker Deployment

### Build

```bash
docker compose build
```

### Run as Persistent Daemon (Recommended)

```bash
docker compose up -d
docker compose logs -f
```

### Run Once

```bash
docker compose run --rm version-checker python main.py --once
```

docker-compose auto-loads the `.env` file from project root. Do not schedule bare `docker compose run --rm version-checker` from cron alongside the daemon container.

## How It Works

1. Fetch version info from remote (CHANGELOG.md or Atom feed)
2. Parse latest version number and changelog content
3. Compare with local `output/*_latest_version.txt`
4. If version changed, print changelog and update local record
5. Translate content using AI (via the openai SDK)
6. Send bilingual Telegram notification

## License

MIT
