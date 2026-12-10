<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/dorokuma/wechatbridge/main/assets/logo-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="https://raw.githubusercontent.com/dorokuma/wechatbridge/main/assets/logo-light.svg">
  <img src="https://raw.githubusercontent.com/dorokuma/wechatbridge/main/assets/logo-dark.svg" alt="WeChatBridge logo" width="64" height="64">
</picture>

# WeChatBridge

**Talk to your terminal coding agent right from personal WeChat — scan a QR code, zero public IP, zero enterprise account needed.**

[![PyPI](https://img.shields.io/pypi/v/wechatbridge-cli?style=flat-square&labelColor=18181b)](https://pypi.org/project/wechatbridge-cli/)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-3776ab?style=flat-square&labelColor=18181b&logo=python&logoColor=white)](https://www.python.org/)
[![CI](https://github.com/dorokuma/wechatbridge/actions/workflows/tests.yml/badge.svg)](https://github.com/dorokuma/wechatbridge/actions/workflows/tests.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green?style=flat-square&labelColor=18181b)](https://github.com/dorokuma/wechatbridge/blob/main/LICENSE)

[Quick Start](#quick-start) · [Highlights](#highlights) · [Commands](#chat-commands) · [Persistent Memory](#persistent-memory) · [Configuration](#more-details) · [简体中文](https://github.com/dorokuma/wechatbridge/blob/main/README.zh-CN.md)

</div>

WeChatBridge runs in the background and keeps long-polling WeChat for new messages through Tencent's official iLink channel. When a message needs the AI, it starts your CLI once, waits for the answer, then closes it again. Most slash commands like `/help`, `/backend`, or `/persona` are answered by the bridge itself; a few like `/model` or `/agents` may query the CLI, and `/agent` runs a real task.

```mermaid
flowchart LR
    A["📱 Personal WeChat<br/>text / voice / image / file"] <--> B["WeChat iLink<br/>long-poll, no public IP"]
    B <--> C["🌉 WeChatBridge"]
    C <--> D["🤖 CLI Agents<br/>agy / codex / grok / dsh / pig"]
    D --> E["📦 Generated files<br/>≤100MB via CDN"]
    E -.-> A
```

<a id="highlights"></a>

## Highlights

| | |
|---|---|
| 📱 **Scan & connect in seconds** | Official iLink long-poll on your personal WeChat — free, no public IP, no enterprise WeChat account |
| 🔀 **5 backends, hot-swap** | `/backend` switches `agy` / `codex` / `grok` / `dsh` / `pig` at runtime — no restart, per-instance workspace & session history |
| 🧠 **Persistent memory** | Local keyword + same-image dHash recall, optional multimodal vector recall (paraphrase, text↔image search) and fuzzy-zone LLM review — off by default, isolated per instance |
| 💬 **Quoted replies & smart chunking** | WeChat quoted replies resolve original text via a lightweight `msg_id` index (covering chunked long replies and self-quotes, independent of the memory toggle); long code blocks auto-close and reopen across chunks |
| 🎤 **Full duplex media** | Voice auto-transcribed; images/files/videos fed straight to the agent (video only on `agy` + Gemini); generated files come back over encrypted CDN (100MB cap) |
| 🛡️ **Danger gate** | Your *prompt* is keyword-checked (`rm -rf /`, `mkfs`…) and needs a confirm token before it runs — it does not gate the agent's own tool calls afterward, so trusted users only |
| ⚡ **Concurrent & RAM-friendly** | Single-user serial queue with built-in systemd cgroup memory-limit template |
| 🐍 **One `pip` away** | Plain Python — `pipx` / `uv` or run from source; expired QR codes auto-refresh without exiting |

## Quick Start

About 30 seconds of commands — then scan a QR code and you're chatting.

**1. Install** (Python 3.10+, [pipx](https://pypa.github.io/pipx/) recommended):

```bash
pipx install wechatbridge-cli
wechatbridge --version
```

**2. Configure `.env`** — pick at least one backend CLI and sign into it (`grok login`, `codex login`, `dsh login`, or `MAGPIE_API_KEY` for pig; `agy` is the default and needs no config):

```bash
mkdir -p ~/.config/wechatbridge
curl -o ~/.config/wechatbridge/.env https://raw.githubusercontent.com/dorokuma/wechatbridge/main/deploy/wechatbridge.env.example
# if your backend isn't agy:
echo 'WECHATBRIDGE_BACKEND=grok' >> ~/.config/wechatbridge/.env   # or codex / dsh / pig
```

> [!TIP]
> This is a private single-user BOT: any inbound WeChat message is processed. Only give it to someone you trust.

**3. Run & scan** — the QR code prints right in your terminal; scan it with WeChat and start chatting. If the code expires, the bridge fetches a fresh one automatically and keeps waiting:

```bash
wechatbridge
```

<a id="chat-commands"></a>

## Chat Commands

Send these in WeChat; most are answered by the bridge itself — `/model`, `/models`, `/agents` may query the CLI, and `/agent` runs a real task.

| Command | What it does |
|---|---|
| `/help` | List commands supported by your current backend |
| `/backend agy\|codex\|grok\|dsh\|pig` | Switch agent (no arg = show current); a real switch starts a fresh session |
| `/model <name>` | Change model — validated against the CLI's live list (`/models` to browse); pig: `gemini-web/gemini-4-neon` + `:low/:medium/:high` |
| `/new` or `/clear` | Start a fresh conversation |
| `/planning` | Toggle planning mode (`on`/`off`, bare repeats flip it) |
| `/persona <text>` | Set your agent persona (`show` / `clear` / `reset`) |
| `/add-dir <path>` | Grant the agent extra working directories (agy/codex/pig) |
| `/agents` | List available agents — agy/grok query the CLI; codex/pig return a note; not supported on dsh |
| `/version` | Show version, instance and backend + upgrade hint |
| `/status` | Show current engine / model / modes / queue / workspace status |
| `/stop` | Abort the running task (or cancel queued messages) |
| `/mcp`, `/agent <name> <task>` | Extension-tool usage hint / rewrite your request into a subagent prompt |
| `/recall on\|off\|status\|last` | Toggle/check automatic memory recall; `last` shows the top-5 recall candidates with admission/rejection diagnostics (memory must be enabled) |
| `/memory stats\|forget <keyword\|#id>\|wipe\|reindex [stop]` | Memory stats / delete matching turns / wipe all memory / recompute vector index (wipe needs confirmation) |

Unsupported or TUI-only commands either get a polite refusal or are passed through to the CLI.

<a id="persistent-memory"></a>

## Persistent Memory

When `WECHATBRIDGE_MEMORY=on`, the bridge keeps a **per-instance, local-only** memory of your turns in `~/.local/share/wechatbridge/<instance>/memory/memory.db` (SQLite WAL) plus archived media under `memory/media/`. Before each reply it automatically recalls a few genuinely relevant past turns and injects a small, conservative snippet into the prompt; after each reply the turn is ingested asynchronously.

**Phase 1 (v1.18.x)** matches by Chinese/English keyword trigrams and same-image dHash (Hamming ≤ 6). **Phase 2 (v1.19.0)** adds pluggable multimodal vector recall: rephrasing the same idea, searching an image by text or text by an image, and optional fuzzy-zone LLM review. Three candidate sources (keyword / dHash / vector cosine) are fused with RRF; thresholds are per-modality (text↔text, image↔image, image↔text). Any vector/review failure or timeout degrades to the keyword/dHash result already locked in and never blocks your message.

> **Privacy notice:** with the default `WECHATBRIDGE_EMBED_PROVIDER=none`, memory runs **entirely locally** — text and images never leave your machine. If you explicitly set `WECHATBRIDGE_EMBED_PROVIDER=gemini`, **redacted** conversation text and non-sensitive images **are sent to the Google Gemini API** (paid tier) for embedding and optional fuzzy-zone review. Only enable this if you consent to that data transfer.

- Each instance has its own store — memories are never shared across instances or machines. The `memory.db` schema migrates forward from `user_version=1` (v1.18.x) to `2` in place with no data loss.
- Disabled by default: with `WECHATBRIDGE_MEMORY=off` there is zero behaviour change, no provider/hook registration and no `memory/` directory created. `/recall` and `/memory` still return a local "not enabled" card and are never forwarded to the backend LLM.
- Optional numpy acceleration: install `pipx inject wechatbridge-cli numpy` (or `pip install 'wechatbridge-cli[memory]'`). Without numpy a bounded pure-Python cosine path is used, so the default install stays lightweight and CI never times out.
- `/memory reindex [stop]` recomputes vectors for missing / model-mismatched entries in the background (rate-limited, interruptible); progress and today's token usage appear in `/memory stats`.
- Recall excludes **only** the most recent 10 turns **or** 30 minutes **within the current epoch** (backend likely still holds them). Older same-epoch history, and every turn before `/new`/`/clear`, is fully recallable — automatic recall works even without ever running `/new`.
- Recalled media is staged into `<session_dir>/recall/` (0700, per-turn overwrite, 7-day cleanup, `@path`-sanitised) so all five backends (agy / grok / codex / dsh / pig) can read it; image-capable backends get an `@recall/...` attachment, dsh gets a text-only description.
- Memory contents and media never enter INFO logs; snapshots are taken online via `VACUUM INTO` (see `deploy/memory-snapshot.py` and `deploy/hive-pull-memory-backup.sh`).

| Environment variable | Default | Meaning |
|---|---|---|
| `WECHATBRIDGE_MEMORY` | `off` | Enable per-instance persistent memory (`on`/`1`/`true`/`yes`) |
| `WECHATBRIDGE_RECALL_MAX_ITEMS` | `3` | Max recalled snippets injected per prompt (0–20) |
| `WECHATBRIDGE_RECALL_BUDGET_BYTES` | `2400` | Byte budget of the injected recall block (≤8192) |
| `WECHATBRIDGE_RECALL_HALF_LIFE_DAYS` | `90` | Half-life in days for recall time decay |
| `WECHATBRIDGE_RECALL_IMAGE_HAMMING` | `6` | Max dHash Hamming distance for same-image recall (0–64) |
| `WECHATBRIDGE_RECALL_EXCLUDE_RECENT_TURNS` | `10` | Exclude the most recent N current-epoch turns from recall (0 = disable) |
| `WECHATBRIDGE_RECALL_EXCLUDE_RECENT_MINUTES` | `30` | Exclude current-epoch turns from the last M minutes from recall (0 = disable) |
| `WECHATBRIDGE_MEMORY_MEDIA_MAX_MB` | `2048` | Archived-media disk cap per instance (0 = no disk copies) |
| `WECHATBRIDGE_MEMORY_REPLY_MAX_BYTES` | `16384` | Max UTF-8 bytes of user/reply text stored per turn |
| `WECHATBRIDGE_EMBED_PROVIDER` | `none` | Vector provider: `none` (fully local) / `gemini` / `openai-compatible` |
| `WECHATBRIDGE_EMBED_MODEL` | `gemini-embedding-2` | Embedding model id |
| `WECHATBRIDGE_EMBED_DIM` | `768` | Embedding dimension (1–4096) |
| `WECHATBRIDGE_GEMINI_API_KEY` | _empty_ | Gemini key, header auth only (`x-goog-api-key`); set in a 0600 `.env`, never in a URL/log |
| `WECHATBRIDGE_GEMINI_BASE_URL` | `https://generativelanguage.googleapis.com/v1beta` | Gemini REST base URL |
| `WECHATBRIDGE_OPENAI_EMBED_BASE_URL` | `http://127.0.0.1:11434/v1` | OpenAI-compatible embedding endpoint (text-only) |
| `WECHATBRIDGE_OPENAI_EMBED_MODEL` | `nomic-embed-text` | OpenAI-compatible embedding model |
| `WECHATBRIDGE_OPENAI_EMBED_API_KEY` | _empty_ | Bearer key (empty = no header, for local Ollama) |
| `WECHATBRIDGE_RECALL_RERANK` | `off` | Fuzzy-zone LLM review on/off |
| `WECHATBRIDGE_RECALL_RERANK_PROVIDER` | `auto` | Rerank protocol provider: `auto` (`systemone` when `BASE_URL` is configured, fail-closed on invalid URL, else `gemini`) / `gemini` / `systemone` |
| `WECHATBRIDGE_RECALL_RERANK_BASE_URL` | _empty_ | System One / Clef / Jev endpoint URL (`https://` or loopback/keyless-LAN `http://`, no userinfo) |
| `WECHATBRIDGE_RECALL_RERANK_API_KEY` | _empty_ | Bearer key for System One / Clef (optional for loopback/keyless-LAN gateways; redacted by `security`) |
| `WECHATBRIDGE_RECALL_RERANK_MODEL` | `gemini-decision-1` | Review model id (`gemini-decision-1`, `gemini-flash-lite-latest`, or under `systemone` defaults to `clef` for Cloudflare — set `group/classifier` explicitly for Magpie) |
| `WECHATBRIDGE_RECALL_RERANK_DECISION_THRESHOLD` | `0.5` | Decision `noul` probability threshold (`0.05`–`0.95`) |
| `WECHATBRIDGE_RECALL_TIMEOUT_S` | `3.0` | Recall provider deadline in seconds (0.5–30) |
| `WECHATBRIDGE_EMBED_DAILY_TOKEN_LIMIT` | `500000` | Daily embed+review token cap (0 = unlimited) |
| `WECHATBRIDGE_EMBED_CACHE_MAX_ROWS` | `20000` | In-memory vector matrix cache soft cap |
| `WECHATBRIDGE_RECALL_VEC_TEXT_LOW/HIGH` | `0.58/0.75` | Text↔text cosine thresholds |
| `WECHATBRIDGE_RECALL_VEC_IMAGE_LOW/HIGH` | `0.62/0.78` | Image↔image cosine thresholds |
| `WECHATBRIDGE_RECALL_VEC_CROSS_LOW/HIGH` | `0.33/0.40` | Cross-modal cosine thresholds |

<details>
<summary><b>Decision Reranker Provider Examples (Google Decision 1 / Cloudflare Clef / Jev &amp; Magpie)</b></summary>

1. **Google Gemini Decision 1** (default when `WECHATBRIDGE_RECALL_RERANK_BASE_URL` is unset):

```dotenv
WECHATBRIDGE_RECALL_RERANK=on
WECHATBRIDGE_GEMINI_API_KEY=<GEMINI_API_KEY>
WECHATBRIDGE_RECALL_RERANK_MODEL=gemini-decision-1
```

2. **Cloudflare Workers AI Clef** (`auto` detects `BASE_URL` and keeps `/ai/run` or `/ai/run/...` intact; `/ai/run` sends `{"model", "input": {"state", "questions"}}`, and default model `clef` targets Cloudflare):

```dotenv
WECHATBRIDGE_RECALL_RERANK=on
WECHATBRIDGE_RECALL_RERANK_BASE_URL=https://api.cloudflare.com/client/v4/accounts/<ACCOUNT_ID>/ai/run
# Or model-scoped path: .../ai/run/@cf/cloudflare/clef
WECHATBRIDGE_RECALL_RERANK_API_KEY=<CF_API_TOKEN>
WECHATBRIDGE_RECALL_RERANK_MODEL=@cf/cloudflare/clef
```

3. **Jev / Local Magpie `/v1/systemone`** (key optional for loopback or keyless LAN gateways; `/systemone` appended automatically; default `clef` targets Cloudflare so set `group/classifier` explicitly for Magpie):

```dotenv
WECHATBRIDGE_RECALL_RERANK=on
WECHATBRIDGE_RECALL_RERANK_BASE_URL=http://127.0.0.1:3425/v1
WECHATBRIDGE_RECALL_RERANK_MODEL=group/classifier
```

</details>

<a id="more-details"></a>

## More Details

Everything else you might need, tucked away.

<a id="backend-setup"></a>

<details>
<summary><b>Backend Setup (agy / codex / grok / dsh / pig)</b></summary>

Install at least one backend CLI and sign in once on the host. `agy` is the default; switch anytime with `/backend`, or set the global default with `WECHATBRIDGE_BACKEND`.

| Backend | CLI | Auth | Notes |
|---|---|---|---|
| **agy** (default) | [Antigravity CLI](https://antigravity.google/docs/cli) | `agy` login on host | Author's daily driver |
| **pig** | pig CLI | `WECHATBRIDGE_MAGPIE_API_KEY` or `MAGPIE_API_KEY` | Magpie-backed, single model `gemini-web/gemini-4-neon`; no interactive login; author's daily driver |
| **codex** | [Codex CLI](https://developers.openai.com/codex/cli) | `codex login` (or `CODEX_API_KEY`) | Implemented & tested; verify in your own setup |
| **grok** | [Grok Build](https://docs.x.ai/build/overview) | `grok login` (or `XAI_API_KEY`) | Implemented & tested; verify in your own setup |
| **dsh** | [DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness/blob/master/apps/cli/README.md) | `dsh login` | Contributed by [@KOP-XIAO](https://github.com/dorokuma/wechatbridge/pull/3) & verified on real hardware; needs `PyYAML`; windowed memory by default or true persistent sessions via `WECHATBRIDGE_DSH_RESUME=true` + the `dsh-bridge-runner` plugin in your own headless profile (not shipped) |

Key env knobs: `AGY_BIN_PATH` / `GROK_BIN_PATH` / `CODEX_BIN_PATH` / `DSH_BIN_PATH` / `PIG_BIN_PATH` (binary paths), `AGY_TIMEOUT` / `DSH_TIMEOUT` / `PIG_TIMEOUT` (run timeouts), `WECHATBRIDGE_MAGPIE_BASE_URL` (pig upstream, `https://` or loopback only), `WECHATBRIDGE_DSH_HOME` / `WECHATBRIDGE_HOST_HOME` (credential & profile home resolution for service-user deployments).

Each instance runs with `HOME` pointed at its isolated session directory — model, effort, mode and persona are remembered per backend; auth files like `~/.codex/auth.json` are symlinked in from the host and atomically copied back when the CLI refreshes them, so renewed tokens are never clobbered.

</details>

<a id="env-vars"></a>

<details>
<summary><b>Full Environment Variables</b></summary>

Config file load order: `$WECHATBRIDGE_ENV_FILE` → `$XDG_CONFIG_HOME/wechatbridge/<instance>.env` → `$XDG_CONFIG_HOME/wechatbridge/.env` → repo-root `.env` (deprecated). Full annotated list: [`deploy/wechatbridge.env.example`](https://github.com/dorokuma/wechatbridge/blob/main/deploy/wechatbridge.env.example).

| Variable | Default | Purpose |
|---|---|---|
| `AGY_BIN_PATH` | `agy` | path to the agy binary |
| `GROK_BIN_PATH` | `grok` | path to the grok binary |
| `CODEX_BIN_PATH` | `codex` | path to the codex binary |
| `DSH_BIN_PATH` | `dsh` | path to the dsh binary |
| `PIG_BIN_PATH` | `pig` | path to the pig binary |
| `PIG_TIMEOUT` | `570` | pig CLI run timeout in seconds (aligned with the Magpie upstream stream deadline) |
| `WECHATBRIDGE_MAGPIE_BASE_URL` | _built-in_ | Magpie OpenAI-compatible base URL for pig; unset falls back to the built-in upstream (only `https://` or loopback `http://` allowed) |
| `WECHATBRIDGE_MAGPIE_API_KEY` | _empty_ | Magpie API key for pig (also read from `MAGPIE_API_KEY`; injected into the pig child, never persisted) |
| `DSH_PROFILE` | `headless` | dsh profile booted for one-shot tasks |
| `DSH_TIMEOUT` | `600` | dsh CLI run timeout in seconds |
| `WECHATBRIDGE_DSH_MEMORY_TURNS` | `10` | dsh backend: recent user+assistant turns injected as context |
| `WECHATBRIDGE_DSH_MEMORY_CHARS` | `6000` | dsh backend: max chars of injected memory context |
| `WECHATBRIDGE_DSH_RESUME` | `false` | dsh backend: true persistent-session mode (one resumed session per instance); requires the dsh-bridge-runner plugin in the headless profile; skips windowed memory |
| `WECHATBRIDGE_DSH_HOME` | _empty_ | explicit `DSH_HOME` for the dsh child; set = dedicated home + auto session cleanup, unset = fall back to `WECHATBRIDGE_HOST_HOME/.dsh` or `~/.dsh` |
| `WECHATBRIDGE_HOST_HOME` | _empty_ | host home override for service-user deployments; fallback base for `~/.grok`, `~/.codex`, `~/.dsh` |
| `WECHATBRIDGE_DSH_STATE_DIR` | _derived_ | bridge-private dsh state dir (memory JSONL + persistent session IDs; default `~/.local/share/wechatbridge/<instance>/dsh_state`) |
| `WECHATBRIDGE_BACKEND` | `agy` | global default backend (`agy` / `grok` / `codex` / `dsh` / `pig`; `/backend` overrides at runtime) |
| `WECHATBRIDGE_INSTANCE` | `default` | instance name; state / session / QR paths derive from it |
| `AGY_TIMEOUT` | `600` | CLI run timeout in seconds (agy / grok / codex) |
| `WECHATBRIDGE_MAX_OUTBOUND_BYTES` | `104857600` | max file size sent back to WeChat (100 MB) |
| `WECHATBRIDGE_MAX_INBOUND_BYTES` | `20971520` | max inbound image/file after download (20 MB) |
| `WECHATBRIDGE_MAX_INBOUND_VIDEO_BYTES` | `104857600` | max inbound video size (100 MB, aligned with the official iLink SDK `WEIXIN_MEDIA_MAX_BYTES`) — video understanding requires agy + a video-capable (Gemini) model |
| `WECHATBRIDGE_INBOUND_VIDEO_TIMEOUT` | `120` | inbound video download timeout in seconds (larger default for big videos on slow links) |
| `WECHATBRIDGE_PROGRESS_NOTICE` | `true` | one-shot "still working" notice after `WECHATBRIDGE_PROGRESS_NOTICE_DELAY` |
| `WECHATBRIDGE_PROGRESS_NOTICE_DELAY` | `30` | seconds before the progress notice fires |
| `WECHATBRIDGE_CONFIRM_TOKEN` | `y` | reply this token to approve a gated dangerous prompt |
| `WECHATBRIDGE_ENABLE_MCP` | `true` | enable the `/mcp` help-text command |
| `WECHATBRIDGE_ENABLE_SUBAGENT` | `true` | enable the `/agent` prompt-rewrite command |
| `WECHATBRIDGE_UPDATE_CHECK` | `true` | check PyPI for new versions on startup and every 24h; failures are silent |
| `WECHATBRIDGE_UPDATE_CHECK_INTERVAL` | `86400` | update check interval in seconds |

</details>

<a id="deployment"></a>

<details>
<summary><b>Production Deployment (systemd & Memory Limits)</b></summary>

**Upgrade an existing install:**

```bash
pipx upgrade wechatbridge-cli
sudo systemctl restart wechatbridge
# or via the deploy script — it upgrades and restarts for you:
curl -fsSL https://raw.githubusercontent.com/dorokuma/wechatbridge/main/deploy/update.sh | sudo bash
```

Your data (`~/.local/share/wechatbridge/<instance>/`: sessions, SQLite history, quote index `ref_index.json`, QR codes, login state) is never touched by upgrades. Before a **major** or **minor** bump, check [`CHANGELOG.md`](https://github.com/dorokuma/wechatbridge/blob/main/CHANGELOG.md) for breaking changes.

**Linux (systemd):**

Fetch the unit files first — either clone the repo or download them straight into place:

```bash
# option A: clone the repo
git clone https://github.com/dorokuma/wechatbridge.git && cd wechatbridge

# option B: download just the unit files
sudo curl -fsSL -o /etc/systemd/system/wechatbridge.service \
  https://raw.githubusercontent.com/dorokuma/wechatbridge/main/deploy/wechatbridge.service
sudo curl -fsSL -o /etc/systemd/system/wechatbridge@.service \
  https://raw.githubusercontent.com/dorokuma/wechatbridge/main/deploy/wechatbridge@.service
```

```bash
sudo -u wechatbridge pipx install wechatbridge-cli
sudo cp deploy/wechatbridge.service /etc/systemd/system/   # option A only
sudo systemctl enable --now wechatbridge
```

**Multi-instance** — one process per WeChat binding, each with its own config & data dir:

```bash
sudo cp deploy/wechatbridge@.service /etc/systemd/system/   # option A; option B already placed it
sudo systemctl enable --now wechatbridge@bot2   # reads ~/.config/wechatbridge/bot2.env
```

Drop each instance's `<name>.env` into the **service user's** config dir (`~/.config/wechatbridge/` for the account the unit runs as).

The bundled units ship cgroup memory limits tuned for small hosts:

```ini
MemoryAccounting=yes
MemoryHigh=450M
MemoryMax=512M
```

- **Why these numbers:** a backend child like `agy` can peak at ~276 MB+ RSS per turn; on a ~1 GB host a hard 300 MB cap causes swap thrashing and breaks streaming. `450M` reclaims gently, `512M` is the OOM-safe ceiling. Budget N × `MemoryMax` across all running instances.
- **Override per instance** with a drop-in (no template edits):

  ```bash
  sudo mkdir -p /etc/systemd/system/wechatbridge@bot2.service.d/
  cat << 'EOF' | sudo tee /etc/systemd/system/wechatbridge@bot2.service.d/memory.conf
  [Service]
  # hosts with >= 2 GB RAM
  MemoryHigh=600M
  MemoryMax=768M
  EOF
  sudo systemctl daemon-reload && sudo systemctl restart wechatbridge@bot2
  systemctl show wechatbridge@bot2 -p MemoryHigh,MemoryMax
  ```
- **Interplay:** a single heavy turn still multiplies child memory — on small hosts lower `WECHATBRIDGE_MAX_INBOUND_BYTES` and rely on `WECHATBRIDGE_PROGRESS_NOTICE` instead of running several turns at once. Don't tighten `MemorySwapMax`; swap headroom degrades gracefully instead of OOM-killing. Single-instance deployments use the same built-in limits via `/etc/systemd/system/wechatbridge.service.d/`. cgroup caps exist only on Linux — macOS launchd and Windows Task Scheduler have no equivalent.

**macOS (launchd):**

```bash
# A. From a repo clone:
mkdir -p ~/Library/LaunchAgents && cp deploy/wechatbridge.plist ~/Library/LaunchAgents/com.wechatbridge.plist
# B. No clone (e.g. pipx install) — fetch the plist instead:
mkdir -p ~/Library/LaunchAgents && curl -fsSL -o ~/Library/LaunchAgents/com.wechatbridge.plist https://raw.githubusercontent.com/dorokuma/wechatbridge/main/deploy/wechatbridge.plist
# edit WorkingDirectory and ProgramArguments
launchctl load ~/Library/LaunchAgents/com.wechatbridge.plist
```

**Windows:** see [`deploy/wechatbridge-windows.md`](https://github.com/dorokuma/wechatbridge/blob/main/deploy/wechatbridge-windows.md).

</details>

<a id="security-notes"></a>

<details>
<summary><b>Security & Architecture Notes</b></summary>

What the bridge actually enforces — read this before exposing it to anyone:

- **Auto-approve CLIs.** agy runs with `--dangerously-skip-permissions`, grok with `--always-approve` (unless planning mode), dsh tools have no host path restrictions. Only give this bot to people you trust — it is not a multi-tenant sandbox.
- **The danger gate matches keywords**, not intent. Defaults catch `rm -rf /`, pipe-to-shell, `mkfs`, `format c:` and a few heavy Chinese phrases — a bare "delete" is *not* gated. Customize via `WECHATBRIDGE_CONFIRM_KEYWORDS`; confirm with `WECHATBRIDGE_CONFIRM_TOKEN` (default `y`) within `WECHATBRIDGE_PENDING_TTL`.
- **Inbound media:** size-capped (20 MB for images/files, 100 MB for videos), streamed, CDN hosts allowlisted, AES-128-ECB decrypt; a missing `aes_key` returns a clear error. Videos are downloaded with an O(1)-memory streaming decryptor and saved under `session_dir/videos/` (excluded from artifact fallback scans and covered by the session TTL cleanup).

**Native video understanding — backend support matrix (aligned with the official iLink protocol, `@tencent-weixin/openclaw-weixin` 2.4.10):**

| Backend | Video understanding | Notes |
|---|---|---|
| `agy` | ✅ Supported (Gemini models only) | Default agy model and Gemini models pass; any other explicitly configured model (`claude*` or unknown) is rejected with a `/model gemini-...` hint |
| `codex` | ❌ Not supported | Notice card, video is never downloaded — switch with `/backend agy` |
| `grok` | ❌ Not supported | Notice card, video is never downloaded — switch with `/backend agy` |
| `dsh` | ❌ Not supported | Notice card, video is never downloaded — switch with `/backend agy` |
| `pig` | ❌ Not supported | Notice card, video is never downloaded — switch with `/backend agy` |

The video cap (100 MiB, `WECHATBRIDGE_MAX_INBOUND_VIDEO_BYTES`) and download timeout (`WECHATBRIDGE_INBOUND_VIDEO_TIMEOUT`, default 120 s) match the official iLink limits; an inbound `video_size` already over the cap is rejected before any download starts.
- **Outbound artifacts:** only from the allowed session tree, `realpath`-checked, capped at `WECHATBRIDGE_MAX_OUTBOUND_BYTES`. The credential scanner also blocks files containing host OAuth tokens or `MAGPIE_API_KEY` material.
- **Concurrency:** strictly serial — the bridge serves one user, so messages are handled one at a time (a queued message waits for the running one; no "busy" reply).
- **Isolation:** the child process runs with `HOME` (and `USERPROFILE` on Windows) pointed at the session dir; common secret-style env vars are stripped before spawning.
- **Retention:** session temps and dialogue history use separate TTLs (`WECHATBRIDGE_SESSION_RETENTION_DAYS`, `WECHATBRIDGE_HISTORY_RETENTION_DAYS`); prefs and auth survive. Runtime dirs prefer `0700`, token/QR files `0600` (Unix; Windows relies on NTFS ACLs).
- **Long replies** are chunked (`WECHATBRIDGE_MESSAGE_CHUNK`, default 2000 chars).
- **dsh-specific:** private state (`dsh_memory.jsonl`, session IDs) lives outside the child session tree so one-level `../` can't reach it — but two-level traversal still can, and that is accepted on purpose. Same trust model: trusted users only.

**Known limitations:** not a standalone agent (you need at least one backend CLI); voice is WeChat-side transcription only; inbound video understanding works only on the `agy` backend with a video-capable (Gemini) model — other backends get a notice card and the video is never downloaded; no native voice-bubble replies; one WeChat binding per process (multi-account = multi-instance); artifact send-back is best-effort within allowed paths; `/mcp`/`/agent` are guidance, not an in-bridge MCP host; dsh's `/model`/`/planning`/`/persona`/`/add-dir` are not wired yet.

</details>

## Platform Support

| Platform | Status | Notes |
|---|---|---|
| Linux | Primary | systemd units + cgroup memory limits included |
| macOS | Supported | launchd plist included |
| Windows | Supported | Task Scheduler guide included |

Default data paths expand from `~` (e.g. `~/.local/share/wechatbridge/<instance>/`).

## Contributors

- [@KOP-XIAO](https://github.com/KOP-XIAO) — the dsh backend ([#3](https://github.com/dorokuma/wechatbridge/pull/3)) and its long-term memory plus resume support ([#4](https://github.com/dorokuma/wechatbridge/pull/4)), verified on real hardware.

## Contributing

See [`CONTRIBUTING.md`](https://github.com/dorokuma/wechatbridge/blob/main/CONTRIBUTING.md). Versions follow SemVer; changes go into [`CHANGELOG.md`](https://github.com/dorokuma/wechatbridge/blob/main/CHANGELOG.md).

## License

[MIT](https://github.com/dorokuma/wechatbridge/blob/main/LICENSE)
