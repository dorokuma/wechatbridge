<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/dorokuma/wechatbridge/main/assets/logo-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="https://raw.githubusercontent.com/dorokuma/wechatbridge/main/assets/logo-light.svg">
  <img src="https://raw.githubusercontent.com/dorokuma/wechatbridge/main/assets/logo-dark.svg" alt="WeChatBridge logo" width="64" height="64">
</picture>

# WeChatBridge

**Chat with local CLI coding agents from personal WeChat over official iLink long-polling, with no public IP or enterprise account needed.**

[![PyPI](https://img.shields.io/pypi/v/wechatbridge-cli?style=flat-square&labelColor=18181b)](https://pypi.org/project/wechatbridge-cli/)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-3776ab?style=flat-square&labelColor=18181b&logo=python&logoColor=white)](https://www.python.org/)
[![CI](https://github.com/dorokuma/wechatbridge/actions/workflows/tests.yml/badge.svg)](https://github.com/dorokuma/wechatbridge/actions/workflows/tests.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green?style=flat-square&labelColor=18181b)](https://github.com/dorokuma/wechatbridge/blob/main/LICENSE)

[Features](#features) · [Quick Start](#quick-start) · [Commands](#commands) · [Backends](#backends-and-video-support) · [Persistent Memory](#persistent-memory) · [Configuration](#configuration) · [Deployment](#deployment) · [Security](#security-and-limitations) · [简体中文](https://github.com/dorokuma/wechatbridge/blob/main/README.zh-CN.md)

</div>

WeChatBridge runs in the background on your machine and receives messages from personal WeChat through Tencent's official iLink HTTP long-polling channel. When you send a task, it runs your chosen local CLI agent and sends text replies and generated files right back to the chat.

```mermaid
flowchart LR
    A["📱 Personal WeChat<br/>text / voice / image / file / video"] <--> B["WeChat iLink<br/>long-poll · no public IP"]
    B <--> C["🌉 WeChatBridge"]
    C <--> D["🤖 Local CLI Agents<br/>agy / codex / grok / dsh / pig"]
    D --> E["📦 Generated files<br/><= 100 MB via CDN"]
    E -.-> A
```

## Features

- **Direct personal WeChat login**: Scan a terminal QR code with personal WeChat. Requires no public IP, webhook server, or WeChat Work account, and refreshes expired QR codes automatically.
- **5 switchable CLI backends**: Switch between `agy`, `codex`, `grok`, `dsh`, and `pig` in chat with `/backend`. Each instance keeps its own workspace, settings, and chat history.
- **Two-way media and file transfer**: Accepts text, WeChat voice transcripts, images and files up to `20 MB`, and videos up to `100 MB` (on `agy` with Gemini models). Sends up to 10 generated files per turn (each up to `100 MB`) back to WeChat.
- **Quoted reply context and clean code splitting**: Restores quoted WeChat messages accurately across long replies, and closes and reopens Markdown code fences cleanly when splitting long outputs.
- **Optional local persistent memory**: Saves chat history and images locally in SQLite so future tasks automatically find related past context and matching images, with optional vector search.
- **Risky command confirmation and low RAM footprint**: Pauses for manual confirmation when a message contains destructive shell patterns (`rm -rf /`, `mkfs`, shell pipes), and ships `systemd` templates capped at `512 MB` RAM.

## Quick Start

**1. Install** (requires Python 3.10+, [pipx](https://pypa.github.io/pipx/) recommended):

```bash
pipx install wechatbridge-cli
wechatbridge --version
```

**2. Create `.env` and log in to a backend CLI**

Install at least one supported CLI on your machine and sign in (`agy` login, `codex login`, `grok login`, `dsh login`, or set `WECHATBRIDGE_MAGPIE_API_KEY` for `pig`). `agy` is the default backend:

```bash
mkdir -p ~/.config/wechatbridge
curl -fsSL -o ~/.config/wechatbridge/.env \
  https://raw.githubusercontent.com/dorokuma/wechatbridge/main/deploy/wechatbridge.env.example

# Optional: change the default backend if you do not use agy
echo 'WECHATBRIDGE_BACKEND=grok' >> ~/.config/wechatbridge/.env   # codex / grok / dsh / pig
```

> [!TIP]
> WeChatBridge is a single-user private bot with no sender allowlist. Every message sent to the bound WeChat chat runs on your machine, so bind and share it only with yourself.

**3. Start and scan the QR code**

Run `wechatbridge` to print a QR code in the terminal (also saved as `qrcode.png` in the instance data folder), then scan it with personal WeChat:

```bash
wechatbridge
```

## Commands

Send slash commands directly in WeChat:

| Command | What it does |
|---|---|
| `/help` | List commands supported by the active backend. |
| `/backend [agy\|codex\|grok\|dsh\|pig]` | View or switch the active CLI backend (switching starts a fresh conversation). |
| `/model <name>` / `/models` | Switch or list models on `agy`, `codex`, and `grok` (all three also accept `:low`, `:medium`, or `:high` effort suffixes). `pig` is fixed to `gemini-web/gemini-4-neon` and uses `:low`, `:medium`, or `:high` to switch thinking effort; unsupported on `dsh`. |
| `/new` or `/clear` | Start a new conversation. |
| `/planning [on\|off]` | Toggle read-only planning mode (unsupported on `dsh`). |
| `/persona <text\|show\|clear\|reset>` | Set, inspect, or reset the assistant persona prompt (unsupported on `dsh`). |
| `/add-dir [path\|clear]` | Grant extra working folders on `agy`, `codex`, and `pig`; `grok` only records paths without passing directory permissions to the CLI; unsupported on `dsh`. |
| `/agents` | Query available subagents from the CLI on `agy` and `grok` (unsupported on `codex`, `pig`, and `dsh`). |
| `/mcp` / `/agent <name> <task>` | `/mcp` shows MCP usage tips (`pig` disables external MCP and extensions by default; unsupported on `dsh`); `/agent` runs a prompt formatted for a named subagent. |
| `/status` / `/version` | `/status` shows active backend, model, workspace name and extra-folder count (without exposing full server paths), pending reply queue, and version; `/version` also shows the instance name and PyPI update notices. |
| `/stop` | Cancel the running CLI task or clear queued messages. |
| `/recall on\|off\|status\|last` | Toggle automatic memory lookup or inspect the top 5 matches from the last reply (`WECHATBRIDGE_MEMORY=on`). |
| `/memory stats\|forget <kw\|#id>\|wipe\|reindex [stop]` | View memory stats, delete specific entries, wipe all memory, or backfill vector embeddings. |

## Backends and Video Support

Set `WECHATBRIDGE_BACKEND` in `.env` for the startup default, or switch live in chat with `/backend`:

| Backend | CLI | Login / Auth | Video Analysis & Notes |
|---|---|---|---|
| **agy** (default) | [Antigravity CLI](https://antigravity.google/docs/cli) | Host `agy` login | Primary backend. Supports videos sent to the bot (up to `100 MB`, `120 s` download timeout) when using Gemini models. |
| **pig** | `pig` CLI | `WECHATBRIDGE_MAGPIE_API_KEY` | Connects to a Magpie gateway (fixed to `gemini-web/gemini-4-neon` with `:low`, `:medium`, `:high` thinking levels; directly injects images and `<= 64 KB` text attachments, passing larger text or binary files by saved path for tools to read; disables external MCP and extensions by default). No video support. |
| **codex** | [Codex CLI](https://developers.openai.com/codex/cli) | `codex login` or `CODEX_API_KEY` | Verified integration. No video support (returns a prompt to switch via `/backend agy`). |
| **grok** | [Grok Build](https://docs.x.ai/build/overview) | `grok login` or `XAI_API_KEY` | Verified integration. No video support (returns a prompt to switch via `/backend agy`). |
| **dsh** | [DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness/blob/master/apps/cli/README.md) | `dsh login` | Contributed by [@KOP-XIAO](https://github.com/dorokuma/wechatbridge/pull/3). Keeps recent context automatically or resumes native sessions via `WECHATBRIDGE_DSH_RESUME=true`. No video support. |

If you send a video while using a non-Gemini model on `agy` or any other backend, the bridge replies immediately without downloading the video and shows how to switch to `/backend agy` or `/model gemini-...`.

## Persistent Memory

Set `WECHATBRIDGE_MEMORY=on` to save your conversations and images locally under `~/.local/share/wechatbridge/<instance>/memory/` (disabled by default with zero overhead). Before each new task, the bridge skips the last 10 turns or 30 minutes of the current conversation and automatically attaches earlier matching chats or visually similar images.

By default, keyword search and image similarity matching run 100% offline on your machine. If you enable vector search, `gemini` supports both semantic text search and cross-modal image-text search, while `openai-compatible` supports text semantic search only (images continue to match locally offline). Both vector modes can pair with `WECHATBRIDGE_RECALL_RERANK=on` for secondary relevance filtering. External timeouts fall back to local results immediately, and `pipx inject wechatbridge-cli numpy` speeds up local vector scoring.

> [!IMPORTANT]
> **Privacy notice:**
> - **Default (`WECHATBRIDGE_EMBED_PROVIDER=none`)**: All chats and images stay on your machine, and no network requests are made.
> - **`gemini`**: Sends redacted chat text and non-sensitive images to the paid Google Gemini API (`WECHATBRIDGE_GEMINI_BASE_URL`) to compute multimodal embeddings.
> - **`openai-compatible`**: Sends redacted chat text only (never images) to your configured `WECHATBRIDGE_OPENAI_EMBED_BASE_URL` (defaults to `http://127.0.0.1:11434/v1`; whether data leaves your machine or LAN depends on whether you point it to a local service or a remote third-party API).
> - **`WECHATBRIDGE_RECALL_RERANK=on`**: Active only when one of the vector providers above is enabled. Sends redacted query and candidate text snippets (no images) to the paid Google Gemini API, or to your configured `WECHATBRIDGE_RECALL_RERANK_BASE_URL` (`systemone`). Enable external endpoints only if you accept that data transfer.

## Configuration

WeChatBridge loads the first `.env` file found in this order (without overriding existing environment variables): `$WECHATBRIDGE_ENV_FILE`, `~/.config/wechatbridge/<instance>.env`, or `~/.config/wechatbridge/.env`. See [`deploy/wechatbridge.env.example`](https://github.com/dorokuma/wechatbridge/blob/main/deploy/wechatbridge.env.example) for a complete template with comments.

<details>
<summary><b>Environment Variables Reference (Runtime &amp; Persistent Memory)</b></summary>

| Variable | Default | Description |
|---|---|---|
| `WECHATBRIDGE_BACKEND` | `agy` | Default CLI backend (`agy`, `codex`, `grok`, `dsh`, `pig`). |
| `WECHATBRIDGE_INSTANCE` | `default` | Instance name used for isolated state, session, QR code, and memory folders. |
| `WECHATBRIDGE_ENV_FILE` | _empty_ | Explicit path to `.env` file (highest priority). |
| `ILINK_BASE_URL` / `WECHATBRIDGE_CDN_BASE` | Official URLs | WeChat iLink API base URL and encrypted media CDN base URL. |
| `AGY_BIN_PATH` / `CODEX_BIN_PATH` / `GROK_BIN_PATH` / `DSH_BIN_PATH` / `PIG_BIN_PATH` | CLI name | Executable name or full path for each backend CLI. |
| `AGY_TIMEOUT` / `DSH_TIMEOUT` / `PIG_TIMEOUT` | `600` / `600` / `570` | Per-task CLI timeout in seconds (`AGY_TIMEOUT` controls `agy`, `codex`, and `grok`). |
| `WECHATBRIDGE_MAGPIE_BASE_URL` / `WECHATBRIDGE_MAGPIE_API_KEY` | _built-in_ / _empty_ | Magpie gateway URL and API key for `pig` (falls back to `MAGPIE_API_KEY`). |
| `XAI_API_KEY` / `CODEX_API_KEY` | _empty_ / _empty_ | Optional API keys passed to `grok` or `codex` when local CLI login files are not present. |
| `DSH_PROFILE` / `WECHATBRIDGE_DSH_RESUME` | `headless` / `false` | `dsh` profile name and optional native session resume toggle (requires `dsh-bridge-runner`). |
| `WECHATBRIDGE_DSH_MEMORY_TURNS` / `WECHATBRIDGE_DSH_MEMORY_CHARS` | `10` / `6000` | Sliding-window turn pairs and character cap for `dsh` when `WECHATBRIDGE_DSH_RESUME=false`. |
| `WECHATBRIDGE_DSH_HOME` / `WECHATBRIDGE_DSH_STATE_DIR` | _empty_ / `.../dsh_state` | Optional `DSH_HOME` override and private directory for `dsh` history files. |
| `WECHATBRIDGE_HOST_HOME` | _empty_ | Host home directory override for service accounts looking up `.grok`, `.codex`, or `.dsh`. |
| `WECHATBRIDGE_SESSION_DIR` / `WECHATBRIDGE_STATE_FILE` | `~/.local/share/wechatbridge/<instance>/...` | Isolated CLI session workspace root and iLink login token file. |
| `WECHATBRIDGE_QRCODE_PATH` / `WECHATBRIDGE_QRCODE_URL_FILE` | `.../qrcode.png` / `.current_qrcode_url.txt` | Saved login QR image path and active QR URL text file. |
| `QRCODE_POLL_TIMEOUT` / `QRCODE_POLL_INTERVAL` | `180` / `1.5` | Seconds before refreshing an unscanned QR code, and scan check interval. |
| `WECHATBRIDGE_MAX_INBOUND_BYTES` / `WECHATBRIDGE_MAX_INBOUND_VIDEO_BYTES` | `20971520` / `104857600` | Size limits for received images/files (`20 MB`) and videos (`100 MB`). |
| `WECHATBRIDGE_INBOUND_VIDEO_TIMEOUT` / `CDN_UPLOAD_TIMEOUT` | `120` / `120` | Timeout in seconds for video downloads and file uploads to WeChat CDN. |
| `WECHATBRIDGE_MAX_OUTBOUND_BYTES` / `WECHATBRIDGE_MESSAGE_CHUNK` | `104857600` / `2000` | Max size per returned file (`100 MB`, up to 10 files per turn) and max characters per text message chunk. |
| `WECHATBRIDGE_SESSION_RETENTION_DAYS` / `WECHATBRIDGE_HISTORY_RETENTION_DAYS` | `7` / `30` | Cleanup age in days for temporary media/caches and idle chat history. |
| `AGY_SCRATCH_DIR` / `AGY_SCRATCH_RETENTION_DAYS` | _empty_ / `7` | Optional legacy global `agy` scratch folder override and its cleanup age in days. |
| `WECHATBRIDGE_ADD_DIR_ROOTS` | _empty_ | Comma-separated parent paths allowed for `/add-dir` outside the session workspace. |
| `WECHATBRIDGE_CONFIRM_KEYWORDS` / `WECHATBRIDGE_CONFIRM_TOKEN` / `WECHATBRIDGE_PENDING_TTL` | _built-in_ / `y` / `300` | Custom risky-command keywords, approval reply token, and confirmation timeout in seconds. |
| `WECHATBRIDGE_PROGRESS_NOTICE` / `WECHATBRIDGE_PROGRESS_NOTICE_DELAY` | `true` / `30` | Send a status hint when a task runs longer than `N` seconds. |
| `WECHATBRIDGE_BATCH_DEBOUNCE_TEXT` / `WECHATBRIDGE_BATCH_DEBOUNCE_MEDIA` | `1.5` / `4.0` | Wait windows in seconds for merging consecutive text/voice or media messages. |
| `WECHATBRIDGE_BATCH_DEBOUNCE_MAX` / `WECHATBRIDGE_BATCH_MAX_IMAGES` | `10.0` / `9` | Max total merge wait in seconds and max images combined into a single run. |
| `WECHATBRIDGE_INTERRUPT_WINDOW` | `30.0` | Seconds after task start during which a new message cancels and merges with the running task. |
| `WECHATBRIDGE_UPSTREAM_RETRY_MAX` / `WECHATBRIDGE_UPSTREAM_QUOTA_RETRY_MAX` / `WECHATBRIDGE_UPSTREAM_BACKOFF` | `2` / `0` / `2,5,12` | Retry counts and delay seconds for transient upstream rate limits vs. quota exhaustion. |
| `WECHATBRIDGE_PENDING_REPLY_FILE` / `WECHATBRIDGE_PENDING_REPLY_MAX_ITEMS` / `WECHATBRIDGE_PENDING_REPLY_MAX_BYTES` | `.../pending_replies.json` / `30` / `1048576` | Queued replies saved when an iLink token expires and resent on your next message. |
| `WECHATBRIDGE_ENABLE_MCP` / `WECHATBRIDGE_ENABLE_SUBAGENT` | `true` / `true` | Enable `/mcp` and `/agent` slash commands. |
| `WECHATBRIDGE_UPDATE_CHECK` / `WECHATBRIDGE_UPDATE_CHECK_INTERVAL` / `LOG_LEVEL` | `true` / `86400` / `INFO` | Periodic PyPI update check toggle, interval in seconds, and log level. |
| `WECHATBRIDGE_MEMORY` | `off` | Enable local persistent memory (`on` or `off`). |
| `WECHATBRIDGE_RECALL_MAX_ITEMS` / `WECHATBRIDGE_RECALL_BUDGET_BYTES` | `3` / `2400` | Max recalled snippets and UTF-8 byte cap added per prompt. |
| `WECHATBRIDGE_RECALL_HALF_LIFE_DAYS` / `WECHATBRIDGE_RECALL_IMAGE_HAMMING` | `90` / `6` | Time-decay half-life in days and visual similarity threshold for matching images (`0` to `64`). |
| `WECHATBRIDGE_RECALL_EXCLUDE_RECENT_TURNS` / `WECHATBRIDGE_RECALL_EXCLUDE_RECENT_MINUTES` | `10` / `30` | Skip the last `N` turns or `M` minutes of the current conversation during recall. |
| `WECHATBRIDGE_MEMORY_MEDIA_MAX_MB` / `WECHATBRIDGE_MEMORY_REPLY_MAX_BYTES` | `2048` / `16384` | Disk cap in MB for archived media and max bytes stored per message. |
| `WECHATBRIDGE_EMBED_PROVIDER` | `none` | Vector search provider: `none` (offline local only), `gemini` (text and image vectors), or `openai-compatible` (text vectors only). |
| `WECHATBRIDGE_EMBED_MODEL` / `WECHATBRIDGE_EMBED_DIM` | `gemini-embedding-2` / `768` | Gemini embedding model name, and shared vector dimension (used by both `gemini` and `openai-compatible`). |
| `WECHATBRIDGE_GEMINI_API_KEY` / `WECHATBRIDGE_GEMINI_BASE_URL` | _empty_ / Google URL | Gemini API key (store in `0600` `.env`) and REST base URL. |
| `WECHATBRIDGE_OPENAI_EMBED_BASE_URL` / `WECHATBRIDGE_OPENAI_EMBED_MODEL` / `WECHATBRIDGE_OPENAI_EMBED_API_KEY` | `http://127.0.0.1:11434/v1` / `nomic-embed-text` / _empty_ | Endpoint URL, model name, and optional API key for Ollama or OpenAI-compatible text embeddings (sends redacted text only). |
| `WECHATBRIDGE_RECALL_RERANK` / `WECHATBRIDGE_RECALL_RERANK_PROVIDER` / `WECHATBRIDGE_RECALL_RERANK_MODEL` | `off` / `auto` / `gemini-decision-1` | Optional secondary relevance filter (requires vector search), provider (`auto`, `gemini`, or `systemone`; `auto` uses `systemone` when `WECHATBRIDGE_RECALL_RERANK_BASE_URL` is set), and model name (`@cf/cloudflare/clef` on Cloudflare, `group/classifier` on Magpie). |
| `WECHATBRIDGE_RECALL_RERANK_BASE_URL` / `WECHATBRIDGE_RECALL_RERANK_API_KEY` / `WECHATBRIDGE_RECALL_RERANK_DECISION_THRESHOLD` | _empty_ / _empty_ / `0.5` | Endpoint URL, optional key, and score threshold (`0.05` to `0.95`) for secondary relevance filtering. |
| `WECHATBRIDGE_RECALL_TIMEOUT_S` / `WECHATBRIDGE_EMBED_DAILY_TOKEN_LIMIT` / `WECHATBRIDGE_EMBED_CACHE_MAX_ROWS` | `3.0` / `500000` / `20000` | Timeout in seconds, daily token cap, and max cached vectors in RAM. |
| `WECHATBRIDGE_RECALL_VEC_TEXT_LOW` / `WECHATBRIDGE_RECALL_VEC_TEXT_HIGH` | `0.58` / `0.75` | Lower and upper similarity cutoffs for text-to-text vector search. |
| `WECHATBRIDGE_RECALL_VEC_IMAGE_LOW` / `WECHATBRIDGE_RECALL_VEC_IMAGE_HIGH` | `0.62` / `0.78` | Lower and upper similarity cutoffs for image-to-image vector search (`gemini` only). |
| `WECHATBRIDGE_RECALL_VEC_CROSS_LOW` / `WECHATBRIDGE_RECALL_VEC_CROSS_HIGH` | `0.33` / `0.40` | Lower and upper similarity cutoffs for image-to-text and text-to-image vector search (`gemini` only). |

</details>

## Deployment

Upgrade an existing installation without `root` or `sudo` using `pipx upgrade wechatbridge-cli && systemctl --user restart wechatbridge`, or run `curl -fsSL https://raw.githubusercontent.com/dorokuma/wechatbridge/main/deploy/update.sh | bash` (use `bash -s -- --system` for system-wide units). User data under `~/.local/share/wechatbridge/<instance>/` stays intact across upgrades.

<details>
<summary><b>Linux (systemd), macOS (launchd), and Windows Background Service Setup</b></summary>

**Linux (`systemd --user`, recommended, no `root` or `sudo` needed)**:

```bash
mkdir -p ~/.config/systemd/user
curl -fsSL -o ~/.config/systemd/user/wechatbridge.service \
  https://raw.githubusercontent.com/dorokuma/wechatbridge/main/deploy/user/wechatbridge.service
curl -fsSL -o ~/.config/systemd/user/wechatbridge@.service \
  https://raw.githubusercontent.com/dorokuma/wechatbridge/main/deploy/user/wechatbridge@.service

systemctl --user daemon-reload
systemctl --user enable --now wechatbridge        # or wechatbridge@bot2 (reads ~/.config/wechatbridge/bot2.env)
loginctl enable-linger "$USER"                    # optional: keep running after SSH logout
```

**Linux (optional `/etc/systemd/system/` multi-user isolated service)**:

```bash
sudo curl -fsSL -o /etc/systemd/system/wechatbridge.service \
  https://raw.githubusercontent.com/dorokuma/wechatbridge/main/deploy/wechatbridge.service
sudo curl -fsSL -o /etc/systemd/system/wechatbridge@.service \
  https://raw.githubusercontent.com/dorokuma/wechatbridge/main/deploy/wechatbridge@.service

sudo -u wechatbridge pipx install wechatbridge-cli
sudo systemctl daemon-reload
sudo systemctl enable --now wechatbridge          # or wechatbridge@bot2
```

All unit templates include `MemoryHigh=450M` and `MemoryMax=512M` for `1 GB` Linux VPS hosts. On `2 GB+` hosts, raise the limit with a drop-in file at `~/.config/systemd/user/wechatbridge.service.d/memory.conf` (or `/etc/systemd/system/wechatbridge.service.d/memory.conf` for system units).

**macOS & Windows**: On macOS, download [`deploy/wechatbridge.plist`](https://raw.githubusercontent.com/dorokuma/wechatbridge/main/deploy/wechatbridge.plist) to `~/Library/LaunchAgents/com.wechatbridge.plist`, update `ProgramArguments` and `PATH` under `EnvironmentVariables` to your `pipx` path, and run `launchctl load ~/Library/LaunchAgents/com.wechatbridge.plist`. On Windows, follow [`deploy/wechatbridge-windows.md`](https://github.com/dorokuma/wechatbridge/blob/main/deploy/wechatbridge-windows.md).

</details>

## Security and Limitations

- **Single-user trust boundary**: Backend CLIs run non-interactively with tool auto-approval enabled (e.g., `--dangerously-skip-permissions` on `agy`, `--always-approve` on `grok`). Bind the bot only to your own WeChat account.
- **High-risk command confirmation**: Prompts matching destructive shell patterns (`rm -rf /`, `mkfs`, `format c:`, shell pipes) require replying `y` (`WECHATBRIDGE_CONFIRM_TOKEN`) before running. Tool calls started later by the agent itself are not re-checked.
- **Media and secret checks**: Received files enforce size limits (`20 MB` images/files, `100 MB` videos) and official WeChat CDN decryption; up to 10 generated files per turn (each `<= 100 MB`) are returned only from permitted workspace paths after passing a credential scan blocking OAuth tokens and API keys.
- **Known limits**: Requires an installed backend CLI; voice messages rely on WeChat's speech-to-text and replies return as text or files; one WeChat account per OS process; `dsh` does not support `/model`, `/models`, `/planning`, `/persona`, `/add-dir`, `/agents`, or `/mcp`, and `/add-dir` does not take effect on `grok` (paths are recorded only without passing directory access to the CLI).

## Acknowledgements and License

Thanks to [@KOP-XIAO](https://github.com/KOP-XIAO) for contributing the `dsh` (DeepSeek Harness) backend ([#3](https://github.com/dorokuma/wechatbridge/pull/3)) and session context support ([#4](https://github.com/dorokuma/wechatbridge/pull/4)). See [`CONTRIBUTING.md`](https://github.com/dorokuma/wechatbridge/blob/main/CONTRIBUTING.md) and [`CHANGELOG.md`](https://github.com/dorokuma/wechatbridge/blob/main/CHANGELOG.md) for development guides and release notes.

Released under the [MIT License](https://github.com/dorokuma/wechatbridge/blob/main/LICENSE).
