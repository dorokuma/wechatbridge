<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/dorokuma/wechatbridge/main/assets/logo-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="https://raw.githubusercontent.com/dorokuma/wechatbridge/main/assets/logo-light.svg">
  <img src="https://raw.githubusercontent.com/dorokuma/wechatbridge/main/assets/logo-dark.svg" alt="WeChatBridge logo" width="64" height="64">
</picture>

# WeChatBridge

**Connect personal WeChat to local terminal coding agents over iLink long-polling, with no public IP or enterprise account required.**

[![PyPI](https://img.shields.io/pypi/v/wechatbridge-cli?style=flat-square&labelColor=18181b)](https://pypi.org/project/wechatbridge-cli/)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-3776ab?style=flat-square&labelColor=18181b&logo=python&logoColor=white)](https://www.python.org/)
[![CI](https://github.com/dorokuma/wechatbridge/actions/workflows/tests.yml/badge.svg)](https://github.com/dorokuma/wechatbridge/actions/workflows/tests.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green?style=flat-square&labelColor=18181b)](https://github.com/dorokuma/wechatbridge/blob/main/LICENSE)

[Features](#features) · [Quick Start](#quick-start) · [Commands](#commands) · [Persistent Memory](#persistent-memory) · [Backend Configuration](#backend-configuration) · [Environment Variables](#environment-variables) · [Production Deployment](#production-deployment) · [Security](#security-and-limitations) · [简体中文](https://github.com/dorokuma/wechatbridge/blob/main/README.zh-CN.md)

</div>

WeChatBridge runs as a background daemon that receives personal WeChat messages through Tencent's official iLink HTTP long-polling channel. For each task, the bridge invokes your configured CLI agent once, streams or collects the output, and returns text replies and generated files to WeChat. Control slash commands such as `/help`, `/backend`, and `/persona` are handled directly by the bridge; metadata commands such as `/model` and `/agents` query the underlying CLI on demand, and `/agent` executes a subagent-formatted task.

```mermaid
flowchart LR
    A["📱 Personal WeChat<br/>text / voice / image / file / video"] <--> B["WeChat iLink<br/>long-poll, no public IP"]
    B <--> C["🌉 WeChatBridge"]
    C <--> D["🤖 CLI Agents<br/>agy / codex / grok / dsh / pig"]
    D --> E["📦 Generated files<br/><=100MB via CDN"]
    E -.-> A
```

## Features

| Capability | Details |
|---|---|
| 📱 **Direct personal WeChat binding** | Connects via official iLink HTTP long-polling after a terminal QR scan. Requires no public IP, webhook endpoint, or WeChat Work account, and refreshes expired QR codes automatically. |
| 🔀 **5 hot-swappable CLI backends** | Switch between `agy`, `codex`, `grok`, `dsh`, and `pig` at runtime with `/backend`. Each instance maintains isolated workspaces, preferences, and session history. |
| 🧠 **Local-first persistent memory** | Optional per-instance SQLite WAL store combining keyword trigram matching and 64-bit perceptual image dHash recall, with optional multimodal vector search and fuzzy-zone reranking. Disabled by default. |
| 💬 **Quoted reply resolution & safe chunking** | Resolves WeChat quoted replies via a lightweight `msg_id` index (`ref_index.json`) across multi-chunk outputs and self-quotes independently of persistent memory. Long code fences close and reopen cleanly across message chunks. |
| 🎤 **Bidirectional media support** | Accepts WeChat voice transcripts, images, files (up to 20 MB), and native inbound videos (up to 100 MB on `agy` with Gemini models). Uploads generated artifacts back over encrypted CDN (up to 100 MB). |
| 🛡️ **Prompt confirmation gate** | Checks inbound user prompts against destructive command keywords (`rm -rf /`, `mkfs`, shell pipes) and requires an explicit confirmation token before invoking the CLI. |
| ⚡ **Serial queue & bounded memory** | Single-user serial execution with message batch debouncing, early interrupt-and-merge, and systemd unit templates preconfigured with cgroup memory limits (`MemoryHigh=450M`, `MemoryMax=512M`). |
| 🐍 **Standard Python packaging** | Installable via `pipx`, `uv`, or a virtual environment on Python 3.10+. |

## Quick Start

**1. Install** (Python 3.10+, [pipx](https://pypa.github.io/pipx/) recommended):

```bash
pipx install wechatbridge-cli
wechatbridge --version
```

**2. Configure `.env` and authenticate a backend CLI**

Install at least one supported CLI on the host and complete its login flow (`agy` login, `grok login`, `codex login`, `dsh login`, or set `WECHATBRIDGE_MAGPIE_API_KEY` for `pig`). `agy` is the default backend:

```bash
mkdir -p ~/.config/wechatbridge
curl -fsSL -o ~/.config/wechatbridge/.env \
  https://raw.githubusercontent.com/dorokuma/wechatbridge/main/deploy/wechatbridge.env.example

# Optional: switch default backend if not using agy
echo 'WECHATBRIDGE_BACKEND=grok' >> ~/.config/wechatbridge/.env   # codex / grok / dsh / pig
```

> [!TIP]
> WeChatBridge is a single-user private bot without multi-tenant sender allowlists. Every inbound WeChat message sent to the bound session is processed. Bind and share access only with trusted operators.

**3. Start the bridge and scan the QR code**

Run the daemon to print an ASCII QR code in the terminal (and save `qrcode.png` in the instance data directory). Scan it with personal WeChat to complete binding:

```bash
wechatbridge
```

## Commands

Send slash commands directly in the WeChat chat. Most commands execute locally inside the bridge; `/model`, `/models`, and `/agents` query the active CLI when needed, and `/agent` dispatches a task run.

| Command | Description |
|---|---|
| `/help` | List commands supported by the active backend. |
| `/backend agy\|codex\|grok\|dsh\|pig` | Switch the active backend (omit argument to inspect current backend). Switching backends starts a new conversation session. |
| `/model <name>` | Switch the active model, validated against the CLI's live model list (use `/models` to list available models). On `pig`, selects `gemini-web/gemini-4-neon` with optional `:low`, `:medium`, or `:high` reasoning effort. |
| `/new` or `/clear` | Start a new conversation session. |
| `/planning` | Toggle read-only planning mode (`on` or `off`, or run without arguments to flip state). |
| `/persona <text>` | Configure the assistant persona prompt (`show`, `clear`, or `reset`). |
| `/add-dir <path>` | Grant extra working directories to the agent (`clear` to reset, no arguments to list; supported on `agy`, `codex`, and `pig`). |
| `/agents` | List available subagents (`agy` and `grok` query the CLI; `codex` and `pig` return a static note; unsupported on `dsh`). |
| `/version` | Display bridge version, instance name, active backend, and available PyPI upgrade notice. |
| `/status` | Display active backend, model, modes, pending outbox queue, and workspace paths. |
| `/stop` | Abort the in-flight CLI task or clear queued messages. |
| `/mcp`, `/agent <name> <task>` | Show MCP tool usage guidance, or rewrite a request into a subagent task prompt. |
| `/recall on\|off\|status\|last` | Toggle or inspect automatic memory recall; `last` displays the top 5 candidates with admission and rejection diagnostics (requires `WECHATBRIDGE_MEMORY=on`). |
| `/memory stats\|forget <keyword\|#id>\|wipe\|reindex [stop]` | View memory metrics, delete matching turns, wipe all stored memory (requires confirmation), or run/stop background vector reindexing. |

Unsupported or TUI-only slash commands either return a local refusal notice or pass through to the backend CLI.

## Persistent Memory

When `WECHATBRIDGE_MEMORY=on`, the bridge stores conversation turns in an instance-private SQLite WAL database at `~/.local/share/wechatbridge/<instance>/memory/memory.db` and archives media files under `memory/media/`. Before each CLI run, the recall engine selects relevant historical snippets within a bounded byte budget and prepends them to the prompt; after each reply, the completed turn is ingested asynchronously.

**Phase 1 (`v1.18.x`)** performs local lexical recall using Chinese/English character trigrams (requiring at least 4 matched characters and 34% query coverage for Chinese queries) alongside 64-bit perceptual dHash matching for identical or recompressed images (`Hamming <= 6`). **Phase 2 (`v1.19.0`)** adds optional multimodal vector recall (paraphrase matching, text-to-image search, and image-to-text search) plus optional fuzzy-zone reranking. Candidate rankings from keyword trigrams, image dHash, and vector cosine similarity fuse via Reciprocal Rank Fusion (RRF) with per-modality cosine thresholds (`text<->text`, `image<->image`, and `image<->text`). Any vector provider error or deadline timeout falls back immediately to the local keyword and dHash results without delaying message processing.

> [!IMPORTANT]
> **Privacy boundary:** With the default `WECHATBRIDGE_EMBED_PROVIDER=none`, persistent memory runs **strictly locally** and no text or media leaves the host. Setting `WECHATBRIDGE_EMBED_PROVIDER=gemini` sends **redacted** conversation text and non-sensitive images to the **Google Gemini API** (paid tier) for embedding generation and optional fuzzy-zone reranking. Enable external providers only if you consent to that data transfer.

Key operational behaviors:

- **Per-instance isolation and schema migration:** Memory databases are never shared across instances. Existing `memory.db` files migrate automatically in place from `user_version=1` (`v1.18.x`) to `user_version=2` without data loss.
- **Zero overhead when disabled:** With `WECHATBRIDGE_MEMORY=off` (default), no memory hooks or providers register and no `memory/` directory is created. `/recall` and `/memory` still intercept locally to return a disabled status notice and never reach the LLM.
- **Optional `numpy` acceleration:** Install `pipx inject wechatbridge-cli numpy` (or `pip install 'wechatbridge-cli[memory]'`) for vectorized matrix scoring. When `numpy` is absent, a bounded pure-Python cosine implementation runs automatically.
- **Background reindexing:** `/memory reindex [stop]` backfills missing or model-mismatched embeddings asynchronously under rate limits. Progress and daily token consumption appear in `/memory stats`.
- **Recent-window exclusion:** Recall skips only the most recent 10 turns or 30 minutes within the current session epoch (already present in the backend's live context). Older turns in the same epoch and all turns prior to `/new` or `/clear` remain eligible for recall.
- **Recalled media staging:** Admitted historical media copies atomically into `<session_dir>/recall/` (`0700` permissions, overwritten per turn, 7-day TTL cleanup, `@path`-sanitized). Image-capable backends (`agy`, `grok`, `codex`, `pig`) receive `@recall/...` file references, while `dsh` receives text descriptions.
- **Log hygiene and online backup:** Memory text and media paths are excluded from `INFO` logs. Online backups use SQLite `VACUUM INTO` (see `deploy/memory-snapshot.py` and `deploy/hive-pull-memory-backup.sh`).

| Variable | Default | Description |
|---|---|---|
| `WECHATBRIDGE_MEMORY` | `off` | Enable per-instance persistent memory (`on`, `1`, `true`, `yes`). |
| `WECHATBRIDGE_RECALL_MAX_ITEMS` | `3` | Maximum recalled snippets injected per prompt (`0` to `20`). |
| `WECHATBRIDGE_RECALL_BUDGET_BYTES` | `2400` | Maximum UTF-8 byte budget for the injected recall block (up to `8192`). |
| `WECHATBRIDGE_RECALL_HALF_LIFE_DAYS` | `90` | Exponential time-decay half-life in days (affects ranking order only). |
| `WECHATBRIDGE_RECALL_IMAGE_HAMMING` | `6` | Maximum 64-bit dHash Hamming distance for near-duplicate image recall (`0` to `64`). |
| `WECHATBRIDGE_RECALL_EXCLUDE_RECENT_TURNS` | `10` | Skip the most recent `N` turns in the current epoch (`0` disables). |
| `WECHATBRIDGE_RECALL_EXCLUDE_RECENT_MINUTES` | `30` | Skip current-epoch turns from the last `M` minutes (`0` disables). |
| `WECHATBRIDGE_MEMORY_MEDIA_MAX_MB` | `2048` | Per-instance archived media disk cap in MB (`0` disables media archiving). |
| `WECHATBRIDGE_MEMORY_REPLY_MAX_BYTES` | `16384` | Maximum UTF-8 bytes stored per user prompt or assistant reply (minimum `256`). |
| `WECHATBRIDGE_EMBED_PROVIDER` | `none` | Embedding provider: `none` (local only), `gemini`, or `openai-compatible`. |
| `WECHATBRIDGE_EMBED_MODEL` | `gemini-embedding-2` | Embedding model identifier for `gemini`. |
| `WECHATBRIDGE_EMBED_DIM` | `768` | Embedding vector dimension (`1` to `4096`). |
| `WECHATBRIDGE_GEMINI_API_KEY` | _empty_ | Gemini API key sent exclusively via `x-goog-api-key` header; store in a `0600` `.env` file. |
| `WECHATBRIDGE_GEMINI_BASE_URL` | `https://generativelanguage.googleapis.com/v1beta` | Gemini REST API base URL (`https://` or loopback `http://`, no userinfo). |
| `WECHATBRIDGE_OPENAI_EMBED_BASE_URL` | `http://127.0.0.1:11434/v1` | OpenAI-compatible text embedding base URL. |
| `WECHATBRIDGE_OPENAI_EMBED_MODEL` | `nomic-embed-text` | OpenAI-compatible embedding model identifier. |
| `WECHATBRIDGE_OPENAI_EMBED_API_KEY` | _empty_ | Optional Bearer token for OpenAI-compatible endpoints (empty omits `Authorization` header for local Ollama). |
| `WECHATBRIDGE_RECALL_RERANK` | `off` | Enable fuzzy-zone LLM reranking (`on` or `off`). |
| `WECHATBRIDGE_RECALL_RERANK_PROVIDER` | `auto` | Rerank protocol: `auto` (`systemone` when `BASE_URL` is set, fail-closed on invalid URL, otherwise `gemini`), `gemini`, or `systemone`. |
| `WECHATBRIDGE_RECALL_RERANK_BASE_URL` | _empty_ | System One / Clef / Jev endpoint URL (`https://` or loopback/keyless-LAN `http://`, no userinfo). |
| `WECHATBRIDGE_RECALL_RERANK_API_KEY` | _empty_ | Bearer key for System One / Clef (optional on loopback or keyless LAN gateways; redacted in logs). |
| `WECHATBRIDGE_RECALL_RERANK_MODEL` | `gemini-decision-1` | Rerank model ID (`gemini-decision-1`, `gemini-flash-lite-latest`; defaults to `clef` under `systemone` for Cloudflare, set `group/classifier` explicitly for Magpie). |
| `WECHATBRIDGE_RECALL_RERANK_DECISION_THRESHOLD` | `0.5` | Calibrated `noul` probability threshold (`0.05` to `0.95`). |
| `WECHATBRIDGE_RECALL_TIMEOUT_S` | `3.0` | Total deadline in seconds for embedding and rerank calls (`0.5` to `30.0`). |
| `WECHATBRIDGE_EMBED_DAILY_TOKEN_LIMIT` | `500000` | Daily token cap across embedding and rerank requests (`0` = unlimited). |
| `WECHATBRIDGE_EMBED_CACHE_MAX_ROWS` | `20000` | Soft row cap for the in-memory `float32` vector cache (minimum `64`). |
| `WECHATBRIDGE_RECALL_VEC_TEXT_LOW` / `HIGH` | `0.58` / `0.75` | Lower and upper cosine thresholds for `text<->text` vector recall. |
| `WECHATBRIDGE_RECALL_VEC_IMAGE_LOW` / `HIGH` | `0.62` / `0.78` | Lower and upper cosine thresholds for `image<->image` vector recall. |
| `WECHATBRIDGE_RECALL_VEC_CROSS_LOW` / `HIGH` | `0.33` / `0.40` | Lower and upper cosine thresholds for cross-modal (`image<->text`) recall. |

<details>
<summary><b>Decision Reranker Configuration Examples (Google Decision 1 / Cloudflare Clef / Jev &amp; Magpie)</b></summary>

1. **Google Gemini Decision 1** (default when `WECHATBRIDGE_RECALL_RERANK_BASE_URL` is unset):

```dotenv
WECHATBRIDGE_RECALL_RERANK=on
WECHATBRIDGE_GEMINI_API_KEY=<GEMINI_API_KEY>
WECHATBRIDGE_RECALL_RERANK_MODEL=gemini-decision-1
```

2. **Cloudflare Workers AI Clef** (`auto` selects `systemone` when `BASE_URL` is set and preserves `/ai/run` or `/ai/run/...` paths; `/ai/run` sends `{"model", "input": {"state", "questions"}}`):

```dotenv
WECHATBRIDGE_RECALL_RERANK=on
WECHATBRIDGE_RECALL_RERANK_BASE_URL=https://api.cloudflare.com/client/v4/accounts/<ACCOUNT_ID>/ai/run
# Or model-scoped URL: .../ai/run/@cf/cloudflare/clef
WECHATBRIDGE_RECALL_RERANK_API_KEY=<CF_API_TOKEN>
WECHATBRIDGE_RECALL_RERANK_MODEL=@cf/cloudflare/clef
```

3. **Jev / Local Magpie `/v1/systemone`** (API key optional on loopback or keyless LAN gateways; `/systemone` appends automatically; set `group/classifier` explicitly because the default `clef` model ID targets Cloudflare):

```dotenv
WECHATBRIDGE_RECALL_RERANK=on
WECHATBRIDGE_RECALL_RERANK_BASE_URL=http://127.0.0.1:3425/v1
WECHATBRIDGE_RECALL_RERANK_MODEL=group/classifier
```

</details>

## Backend Configuration

Install at least one supported CLI binary on the host and complete authentication before starting the bridge. Set `WECHATBRIDGE_BACKEND` for the default engine or switch dynamically in chat via `/backend`.

| Backend | CLI | Authentication | Notes |
|---|---|---|---|
| **agy** (default) | [Antigravity CLI](https://antigravity.google/docs/cli) | Host `agy` login | Primary production backend; supports native inbound video understanding on Gemini models. |
| **pig** | `pig` CLI | `WECHATBRIDGE_MAGPIE_API_KEY` or `MAGPIE_API_KEY` | Connects to a Magpie OpenAI-compatible gateway using `gemini-web/gemini-4-neon` (`:low`, `:medium`, `:high`); requires no interactive login. |
| **codex** | [Codex CLI](https://developers.openai.com/codex/cli) | `codex login` or `CODEX_API_KEY` | Tested integration; verify behavior against your installed Codex CLI release. |
| **grok** | [Grok Build](https://docs.x.ai/build/overview) | `grok login` or `XAI_API_KEY` | Tested integration; verify behavior against your installed Grok CLI release. |
| **dsh** | [DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness/blob/master/apps/cli/README.md) | `dsh login` | Contributed by [@KOP-XIAO](https://github.com/dorokuma/wechatbridge/pull/3) and verified on hardware. Requires `PyYAML`. Uses bridge-managed sliding-window context by default, or native persistent sessions via `WECHATBRIDGE_DSH_RESUME=true` with the external `dsh-bridge-runner` plugin mounted in your headless profile. |

Each child CLI runs with `HOME` (and `USERPROFILE` on Windows) pointed at the instance's isolated session directory. Model selection, reasoning effort, planning mode, and persona preferences persist per backend. Host authentication files such as `~/.codex/auth.json` are symlinked into the session directory and atomically synced back when refreshed by the CLI so renewed tokens are preserved.

## Environment Variables

Environment files load in the following precedence order (first match wins, without overriding existing process environment variables):

1. `$WECHATBRIDGE_ENV_FILE`
2. `$XDG_CONFIG_HOME/wechatbridge/<instance>.env` (defaults to `~/.config/wechatbridge/<instance>.env`)
3. `$XDG_CONFIG_HOME/wechatbridge/.env` (defaults to `~/.config/wechatbridge/.env`)
4. Repository-root `.env` (deprecated; logs a migration warning)

See [`deploy/wechatbridge.env.example`](https://github.com/dorokuma/wechatbridge/blob/main/deploy/wechatbridge.env.example) for the full annotated template.

<details>
<summary><b>Complete Runtime Environment Variables Reference</b></summary>

| Variable | Default | Description |
|---|---|---|
| `ILINK_BASE_URL` | `https://ilinkai.weixin.qq.com` | Base URL for the Tencent WeChat iLink bot API. |
| `WECHATBRIDGE_BACKEND` | `agy` | Default CLI backend (`agy`, `grok`, `codex`, `dsh`, or `pig`); overridden at runtime by `/backend`. |
| `WECHATBRIDGE_INSTANCE` | `default` | Instance identifier used to derive default state, session, memory, and QR code paths. |
| `WECHATBRIDGE_ENV_FILE` | _empty_ | Explicit path to the `.env` file (highest load precedence). |
| `AGY_BIN_PATH` | `agy` | Path or binary name for the `agy` CLI. |
| `GROK_BIN_PATH` | `grok` | Path or binary name for the `grok` CLI. |
| `CODEX_BIN_PATH` | `codex` | Path or binary name for the `codex` CLI. |
| `DSH_BIN_PATH` | `dsh` | Path or binary name for the `dsh` CLI. |
| `PIG_BIN_PATH` | `pig` | Path or binary name for the `pig` CLI. |
| `XAI_API_KEY` | _empty_ | Optional API key re-injected specifically for `grok` when host `~/.grok/auth.json` is absent. |
| `AGY_TIMEOUT` | `600` | Subprocess execution timeout in seconds for `agy`, `grok`, and `codex`. |
| `PIG_TIMEOUT` | `570` | Subprocess execution timeout in seconds for `pig` (aligned with the Magpie upstream stream idle timeout). |
| `WECHATBRIDGE_MAGPIE_BASE_URL` | _built-in_ | Magpie OpenAI-compatible base URL for `pig` (`https://` or loopback `http://` only). |
| `WECHATBRIDGE_MAGPIE_API_KEY` | _empty_ | Magpie API key for `pig` (falls back to `MAGPIE_API_KEY`; injected in memory, never written to disk). |
| `DSH_PROFILE` | `headless` | DeepSeek Harness profile booted for one-shot tasks. |
| `DSH_TIMEOUT` | `600` | Subprocess execution timeout in seconds for `dsh`. |
| `WECHATBRIDGE_DSH_MEMORY_TURNS` | `10` | Number of recent `user` + `assistant` turn pairs injected into `dsh` prompts in windowed mode. |
| `WECHATBRIDGE_DSH_MEMORY_CHARS` | `6000` | Maximum character budget for injected `dsh` windowed context. |
| `WECHATBRIDGE_DSH_RESUME` | `false` | Enable native `dsh` session resumption (requires `dsh-bridge-runner` in the headless profile; disables windowed injection). |
| `WECHATBRIDGE_DSH_HOME` | _empty_ | Explicit `DSH_HOME` for `dsh` child processes (enables automatic session retention cleanup when set; otherwise falls back to `WECHATBRIDGE_HOST_HOME/.dsh` or `~/.dsh`). |
| `WECHATBRIDGE_HOST_HOME` | _empty_ | Host home directory override for dedicated service accounts; fallback base for `.grok`, `.codex`, and `.dsh`. |
| `WECHATBRIDGE_DSH_STATE_DIR` | `~/.local/share/wechatbridge/<instance>/dsh_state` | Bridge-private directory storing `dsh` memory JSONL and persistent session IDs outside `session_base_dir`. |
| `WECHATBRIDGE_SESSION_DIR` | `~/.local/share/wechatbridge/<instance>/sessions` | Base workspace directory for isolated child CLI sessions. |
| `WECHATBRIDGE_STATE_FILE` | `~/.local/share/wechatbridge/<instance>/.ilink_state.json` | Persistence file for the iLink bot token and polling cursor. |
| `WECHATBRIDGE_QRCODE_PATH` | `~/.local/share/wechatbridge/<instance>/qrcode.png` | Output file path for the login QR code PNG image. |
| `WECHATBRIDGE_QRCODE_URL_FILE` | `~/.local/share/wechatbridge/<instance>/.current_qrcode_url.txt` | Output file path recording the active QR login URL. |
| `QRCODE_POLL_TIMEOUT` | `180` | QR login scan wait timeout in seconds before auto-refreshing. |
| `QRCODE_POLL_INTERVAL` | `1.5` | QR login status polling interval in seconds. |
| `LOG_LEVEL` | `INFO` | Python logging verbosity (`DEBUG`, `INFO`, `WARNING`, `ERROR`). |
| `WECHATBRIDGE_CDN_BASE` | `https://novac2c.cdn.weixin.qq.com/c2c` | Default iLink CDN base URL for encrypted media transfers. |
| `CDN_UPLOAD_TIMEOUT` | `120` | Outbound CDN upload timeout in seconds. |
| `AGY_SCRATCH_DIR` | _empty_ | Optional legacy global `agy` scratch path override (when empty, uses `<session_dir>/.gemini/antigravity-cli/scratch`). |
| `AGY_SCRATCH_RETENTION_DAYS` | `7` | Retention period in days for global `agy` scratch cleanup. |
| `WECHATBRIDGE_SESSION_RETENTION_DAYS` | `7` | Retention period in days for session media, temp files, videos, and caches (defaults to `AGY_SCRATCH_RETENTION_DAYS`). |
| `WECHATBRIDGE_HISTORY_RETENTION_DAYS` | `30` | Idle TTL in days for inactive backend conversation history (preferences and auth are never deleted). |
| `WECHATBRIDGE_MAX_OUTBOUND_BYTES` | `104857600` | Maximum outbound artifact size sent back to WeChat (`100 MB`). |
| `WECHATBRIDGE_MAX_INBOUND_BYTES` | `20971520` | Maximum inbound image or file size after download (`20 MB`). |
| `WECHATBRIDGE_MAX_INBOUND_VIDEO_BYTES` | `104857600` | Maximum inbound video size (`100 MB`, aligned with `WEIXIN_MEDIA_MAX_BYTES` in `@tencent-weixin/openclaw-weixin`). |
| `WECHATBRIDGE_INBOUND_VIDEO_TIMEOUT` | `120` | Inbound video streaming download timeout in seconds. |
| `WECHATBRIDGE_MESSAGE_CHUNK` | `2000` | Maximum character length per outbound WeChat text chunk. |
| `WECHATBRIDGE_ADD_DIR_ROOTS` | _empty_ | Comma-separated absolute root paths permitted for `/add-dir` beyond the session directory. |
| `WECHATBRIDGE_PROGRESS_NOTICE` | `true` | Send a one-time progress notice when a task exceeds `WECHATBRIDGE_PROGRESS_NOTICE_DELAY`. |
| `WECHATBRIDGE_PROGRESS_NOTICE_DELAY` | `30` | Delay in seconds before emitting the in-flight progress notice. |
| `WECHATBRIDGE_CONFIRM_KEYWORDS` | _empty_ | Comma-separated custom keywords triggering the prompt confirmation gate (empty uses the built-in destructive pattern list). |
| `WECHATBRIDGE_PENDING_TTL` | `300` | Expiration window in seconds for a pending confirmation prompt. |
| `WECHATBRIDGE_CONFIRM_TOKEN` | `y` | Reply token required to approve a gated prompt. |
| `WECHATBRIDGE_ENABLE_MCP` | `true` | Enable the `/mcp` guidance slash command. |
| `WECHATBRIDGE_ENABLE_SUBAGENT` | `true` | Enable the `/agent` prompt-rewrite slash command. |
| `WECHATBRIDGE_UPDATE_CHECK` | `true` | Check PyPI for newer releases on startup and periodically (silent on network failure). |
| `WECHATBRIDGE_UPDATE_CHECK_INTERVAL` | `86400` | Interval in seconds between PyPI version checks (`24 hours`). |
| `WECHATBRIDGE_UPSTREAM_RETRY_MAX` | `2` | Extra retry attempts for transient upstream rate-limit errors (up to 3 total attempts). |
| `WECHATBRIDGE_UPSTREAM_QUOTA_RETRY_MAX` | `0` | Extra retry attempts for account or daily quota exhaustion errors. |
| `WECHATBRIDGE_UPSTREAM_BACKOFF` | `2,5,12` | Comma-separated backoff delays in seconds indexed by failed retry attempt. |
| `WECHATBRIDGE_PENDING_REPLY_FILE` | `~/.local/share/wechatbridge/<instance>/pending_replies.json` | Outbox persistence path for replies deferred by expired iLink `context_token` values. |
| `WECHATBRIDGE_PENDING_REPLY_MAX_ITEMS` | `30` | Maximum queued items retained in the persistent outbox before dropping oldest entries. |
| `WECHATBRIDGE_PENDING_REPLY_MAX_BYTES` | `1048576` | Maximum serialized byte size of the persistent outbox (`1 MB`). |
| `WECHATBRIDGE_BATCH_DEBOUNCE_TEXT` | `1.5` | Quiet debounce window in seconds for coalescing consecutive text or voice messages. |
| `WECHATBRIDGE_BATCH_DEBOUNCE_MEDIA` | `4.0` | Quiet debounce window in seconds after inbound image, file, or video messages. |
| `WECHATBRIDGE_BATCH_DEBOUNCE_MAX` | `10.0` | Maximum total debounce wait in seconds before flushing a coalesced batch. |
| `WECHATBRIDGE_BATCH_MAX_IMAGES` | `9` | Maximum images merged into a single batch before splitting into a follow-up batch. |
| `WECHATBRIDGE_INTERRUPT_WINDOW` | `30.0` | Early auto-interrupt window in seconds during which a new message cancels and merges with an in-flight batch (`<= 0` disables). |

</details>

## Production Deployment

### Upgrading

Upgrade the package via `pipx` and restart the service, or run the bundled update script:

```bash
pipx upgrade wechatbridge-cli
sudo systemctl restart wechatbridge

# Alternative: automated upgrade and service restart script
curl -fsSL https://raw.githubusercontent.com/dorokuma/wechatbridge/main/deploy/update.sh | sudo bash
```

Runtime data under `~/.local/share/wechatbridge/<instance>/` (sessions, SQLite memory, `ref_index.json`, QR codes, and `.ilink_state.json`) is preserved across upgrades. Review [`CHANGELOG.md`](https://github.com/dorokuma/wechatbridge/blob/main/CHANGELOG.md) before applying major or minor version upgrades.

### Linux (`systemd` and cgroup Memory Tuning)

Download the unit templates directly or copy them from a local clone:

```bash
# Option A: from a repository clone
git clone https://github.com/dorokuma/wechatbridge.git && cd wechatbridge
sudo cp deploy/wechatbridge.service deploy/wechatbridge@.service /etc/systemd/system/

# Option B: download unit files directly
sudo curl -fsSL -o /etc/systemd/system/wechatbridge.service \
  https://raw.githubusercontent.com/dorokuma/wechatbridge/main/deploy/wechatbridge.service
sudo curl -fsSL -o /etc/systemd/system/wechatbridge@.service \
  https://raw.githubusercontent.com/dorokuma/wechatbridge/main/deploy/wechatbridge@.service
```

Install the CLI under the dedicated service user and enable the unit:

```bash
sudo -u wechatbridge pipx install wechatbridge-cli
sudo systemctl daemon-reload
sudo systemctl enable --now wechatbridge
```

**Multi-instance deployments** run one process per WeChat binding, isolating configuration and state per instance name:

```bash
# Reads ~/.config/wechatbridge/bot2.env under the service user's home directory
sudo systemctl enable --now wechatbridge@bot2
```

Both `wechatbridge.service` and `wechatbridge@.service` include cgroup v2 memory controls tuned for small Linux VPS hosts:

```ini
MemoryAccounting=yes
MemoryHigh=450M
MemoryMax=512M
```

- **Sizing rationale:** A backend subprocess such as `agy` can reach ~276 MB+ RSS during image analysis or long sessions. On a ~1 GB host, a tight 300 MB hard cap causes heavy swap thrashing and stream stalls. `MemoryHigh=450M` triggers kernel memory reclaim smoothly, while `MemoryMax=512M` protects the host from system-wide OOM kills. Budget `N * MemoryMax` across `N` concurrent instances.
- **Per-instance override via systemd drop-in** (recommended on hosts with 2 GB+ RAM without editing the base unit):

```bash
sudo mkdir -p /etc/systemd/system/wechatbridge@bot2.service.d/
cat << 'EOF' | sudo tee /etc/systemd/system/wechatbridge@bot2.service.d/memory.conf
[Service]
MemoryHigh=600M
MemoryMax=768M
EOF
sudo systemctl daemon-reload && sudo systemctl restart wechatbridge@bot2
systemctl show wechatbridge@bot2 -p MemoryHigh,MemoryMax
```

Single-instance deployments use `/etc/systemd/system/wechatbridge.service.d/memory.conf`. On ~1 GB hosts, lower `WECHATBRIDGE_MAX_INBOUND_BYTES` if needed, keep `WECHATBRIDGE_PROGRESS_NOTICE=true`, and avoid restricting `MemorySwapMax` so transient spikes can page out cleanly. Linux cgroup limits have no built-in equivalent in macOS `launchd` or Windows Task Scheduler.

### macOS (`launchd`) and Windows

On macOS, install the LaunchAgent plist, adjust `WorkingDirectory` and `ProgramArguments` to match your `pipx` binary path, and load the agent:

```bash
mkdir -p ~/Library/LaunchAgents
curl -fsSL -o ~/Library/LaunchAgents/com.wechatbridge.plist \
  https://raw.githubusercontent.com/dorokuma/wechatbridge/main/deploy/wechatbridge.plist
# Edit WorkingDirectory and ProgramArguments in ~/Library/LaunchAgents/com.wechatbridge.plist
launchctl load ~/Library/LaunchAgents/com.wechatbridge.plist
```

On Windows, follow the Task Scheduler deployment guide in [`deploy/wechatbridge-windows.md`](https://github.com/dorokuma/wechatbridge/blob/main/deploy/wechatbridge-windows.md).

## Security and Limitations

Review the trust model before binding an account or granting chat access:

- **Unattended CLI tool execution:** Backend CLIs run non-interactively (`agy` uses `--dangerously-skip-permissions`, `grok` uses `--always-approve` outside planning mode, and `dsh` tools execute without host filesystem confinement). WeChatBridge is designed for a single trusted operator, not untrusted multi-tenant access.
- **Keyword-scoped confirmation gate:** The prompt gate matches explicit destructive strings (`rm -rf /`, shell pipes, `mkfs`, `format c:`, and selected destructive Chinese phrases) in the user's message. Generic words such as `delete` are not gated, and the gate does not intercept subsequent tool calls issued autonomously by the CLI agent. Customize patterns with `WECHATBRIDGE_CONFIRM_KEYWORDS`, token `WECHATBRIDGE_CONFIRM_TOKEN` (default `y`), and timeout `WECHATBRIDGE_PENDING_TTL`.
- **Inbound media validation:** Downloads enforce size caps (`20 MB` for images and files, `100 MB` for videos), CDN hostname allowlists, and AES-128-ECB decryption (missing `aes_key` metadata fails closed with an explicit error). Inbound videos use an O(1)-memory streaming decryptor writing to `<session_dir>/videos/`, which is excluded from outbound artifact fallback scans and swept by session TTL cleanup. Videos whose declared `video_size` exceeds `WECHATBRIDGE_MAX_INBOUND_VIDEO_BYTES` are rejected before any network download begins.
- **Outbound artifact screening:** Return files must resolve inside allowed workspace directories via `realpath`, stay within `WECHATBRIDGE_MAX_OUTBOUND_BYTES`, and pass a credential scanner that blocks host OAuth tokens and `MAGPIE_API_KEY` secrets.
- **Process isolation and retention:** Child CLIs spawn with `HOME` (and `USERPROFILE` on Windows) scoped to the session workspace and common `*API_KEY` / secret environment variables stripped (re-injecting only backend-specific keys when configured). Session temporary files and dialogue history expire under separate TTLs (`WECHATBRIDGE_SESSION_RETENTION_DAYS` and `WECHATBRIDGE_HISTORY_RETENTION_DAYS`). Unix runtime directories use `0700` permissions and state/QR files use `0600` (Windows relies on NTFS ACLs).
- **`dsh` state directory boundary:** Bridge-managed `dsh` files (`dsh_memory.jsonl` and session IDs) reside in `dsh_state` outside `session_base_dir`, preventing single-level `../` relative traversal from the child working directory. Because child processes run under the same host UID without container isolation, two-level traversal (`../../dsh_state/`) remains readable on disk under the same trusted-user threat model.

### Native Inbound Video Understanding Matrix (`v1.22.0`)

Aligned with the official WeChat iLink protocol (`@tencent-weixin/openclaw-weixin` 2.4.10, `100 MiB` media limit and `120 s` download timeout):

| Backend | Inbound Video Understanding | Behavior |
|---|---|---|
| `agy` | Supported (Gemini models only) | Default `agy` model and Gemini models download and analyze inbound video; explicitly configured non-Gemini models (`claude*` or unknown IDs) reject before download with a `/model gemini-...` hint. |
| `codex` | Not supported | Returns a capability notice card without downloading the video; switch via `/backend agy`. |
| `grok` | Not supported | Returns a capability notice card without downloading the video; switch via `/backend agy`. |
| `dsh` | Not supported | Returns a capability notice card without downloading the video; switch via `/backend agy`. |
| `pig` | Not supported | Returns a capability notice card without downloading the video; switch via `/backend agy`. |

### Known Limitations

- Requires at least one external backend CLI installed on the host; WeChatBridge does not bundle an LLM runtime.
- Voice input relies on WeChat's built-in speech-to-text field (`voice_text`) rather than local ASR, and replies are sent as text or files rather than native WeChat voice bubbles.
- One WeChat account binding per OS process; run multiple systemd instances (`wechatbridge@<name>`) for multiple accounts.
- `/mcp` and `/agent` provide prompt rewriting and CLI guidance rather than hosting an in-bridge MCP server.
- On the `dsh` backend, `/model`, `/planning`, `/persona`, and `/add-dir` are not yet wired.

## Platform Support

| Platform | Status | Included Deployment Assets |
|---|---|---|
| Linux | Primary | `systemd` single-instance and template units with cgroup v2 memory limits |
| macOS | Supported | `launchd` LaunchAgent plist (`deploy/wechatbridge.plist`) |
| Windows | Supported | Task Scheduler deployment guide (`deploy/wechatbridge-windows.md`) |

Default runtime data paths expand under `~` (for example, `~/.local/share/wechatbridge/<instance>/`).

## Contributors and Contributing

- [@KOP-XIAO](https://github.com/KOP-XIAO): contributed the `dsh` (DeepSeek Harness) backend ([#3](https://github.com/dorokuma/wechatbridge/pull/3)) and its sliding-window memory and native session resume support ([#4](https://github.com/dorokuma/wechatbridge/pull/4)), verified on physical hardware.

Contribution workflow, version bump rules, and test requirements are documented in [`CONTRIBUTING.md`](https://github.com/dorokuma/wechatbridge/blob/main/CONTRIBUTING.md). Releases follow Semantic Versioning and are recorded in [`CHANGELOG.md`](https://github.com/dorokuma/wechatbridge/blob/main/CHANGELOG.md).

## License

Released under the [MIT License](https://github.com/dorokuma/wechatbridge/blob/main/LICENSE).
