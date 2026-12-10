<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/dorokuma/wechatbridge/main/assets/logo-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="https://raw.githubusercontent.com/dorokuma/wechatbridge/main/assets/logo-light.svg">
  <img src="https://raw.githubusercontent.com/dorokuma/wechatbridge/main/assets/logo-dark.svg" alt="WeChatBridge logo" width="64" height="64">
</picture>

# WeChatBridge

**在个人微信里直接指挥你的终端 AI 编程助手——扫码即连，不需要公网 IP，也不需要企业微信。**

[![PyPI](https://img.shields.io/pypi/v/wechatbridge-cli?style=flat-square&labelColor=18181b)](https://pypi.org/project/wechatbridge-cli/)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-3776ab?style=flat-square&labelColor=18181b&logo=python&logoColor=white)](https://www.python.org/)
[![CI](https://github.com/dorokuma/wechatbridge/actions/workflows/tests.yml/badge.svg)](https://github.com/dorokuma/wechatbridge/actions/workflows/tests.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green?style=flat-square&labelColor=18181b)](https://github.com/dorokuma/wechatbridge/blob/main/LICENSE)

[快速开始](#快速开始) · [核心特性](#核心特性) · [常用指令](#常用指令) · [持久记忆](#持久记忆) · [更多配置](#更多配置与运维) · [English](README.md)

</div>

WeChatBridge 在后台常驻，通过腾讯官方 iLink 通道长轮询收消息。你发的内容需要 AI 处理时，它才把 CLI 拉起一次，拿到答案再关掉。`/help`、`/backend`、`/persona` 这类控制指令由桥自己应答；少数如 `/model`、`/agents` 会按需调起 CLI 查询，`/agent` 则会触发一次真实任务执行。

```mermaid
flowchart LR
    A["📱 个人微信<br/>文字 / 语音 / 图片 / 文件"] <--> B["微信 iLink<br/>长轮询 · 无需公网 IP"]
    B <--> C["🌉 WeChatBridge"]
    C <--> D["🤖 CLI 后端<br/>agy / codex / grok / dsh / pig"]
    D --> E["📦 生成的文件<br/>≤100MB 经 CDN 回传"]
    E -.-> A
```

<a id="核心特性"></a>

## 核心特性

| | |
|---|---|
| 📱 **扫码即连** | 官方 iLink 长轮询，个人微信直接用——免费、零公网 IP、零企业微信资质 |
| 🔀 **5 套后端热切换** | `/backend` 在 `agy` / `codex` / `grok` / `dsh` / `pig` 间秒切——免重启，按实例隔离的工作区与会话历史 |
| 🧠 **持久记忆** | 本地关键词 + 同图 dHash，按需开启多模态向量召回（换说法、以文搜图 / 以图搜文）与模糊区 LLM 复核，默认关闭且按实例隔离 |
| 💬 **引用还原与智能分片** | 微信引用回复按 `msg_id` 轻量索引还原原文（覆盖长回复分片与自引用，独立于记忆开关），长代码块跨分片自动闭合续开 |
| 🎤 **全媒体双向收发** | 语音自动转文字、图片/文件/视频直喂 Agent（视频仅限 `agy` + Gemini）、AI 生成的文件经加密 CDN 自动发回微信（默认上限 100MB） |
| 🛡️ **高危命令闸门** | 仅对**你发的 prompt** 做关键词检查（`rm -rf /`、`mkfs`…），命中需回复确认口令才放行——不拦截 Agent 随后自行发起的工具执行，只适合可信用户 |
| ⚡ **并发与小内存友好** | 单用户串行队列、防并发冲撞与内置 systemd cgroup 内存保护模板 |
| 🐍 **一条命令装好** | 纯 Python，`pipx` / `uv` 或源码启动都行；二维码过期自动刷新不退出 |

## 快速开始

命令不到 30 秒，扫个码就能聊。

**1. 安装**（需 Python 3.10+，推荐 [pipx](https://pypa.github.io/pipx/)）：

```bash
pipx install wechatbridge-cli
wechatbridge --version
```

**2. 配置 `.env`** —— 选一个后端 CLI 装好并登录一次（`grok login`、`codex login`、`dsh login`，或给 pig 配 `MAGPIE_API_KEY`；默认 `agy`，不用额外配置）：

```bash
mkdir -p ~/.config/wechatbridge
curl -o ~/.config/wechatbridge/.env https://raw.githubusercontent.com/dorokuma/wechatbridge/main/deploy/wechatbridge.env.example
# 如果用的不是 agy：
echo 'WECHATBRIDGE_BACKEND=grok' >> ~/.config/wechatbridge/.env   # 或 codex / dsh / pig
```

> [!TIP]
> 这是私用的单用户 BOT：任何入站微信消息都会被处理，只给你信任的人用。

**3. 启动扫码** —— 二维码直接打在终端里，微信扫完就能聊。码过期了桥会自动拿新的继续等，不用重启：

```bash
wechatbridge
```

<a id="常用指令"></a>

## 常用指令

直接在微信里发。大多数由桥自己应答；`/model`、`/models`、`/agents` 会按需调起 CLI 查询，`/agent` 会跑一次真实任务。

| 指令 | 作用 |
|---|---|
| `/help` | 列出当前后端支持的指令 |
| `/backend agy\|codex\|grok\|dsh\|pig` | 切换引擎（不带参数查看当前）；真切换会起新会话 |
| `/model <名称>` | 换模型——对照 CLI 实时列表校验（`/models` 看可用项）；pig 固定 `gemini-web/gemini-4-neon`，可加 `:low/:medium/:high` 调思考强度 |
| `/new` 或 `/clear` | 开新对话 |
| `/planning` | 只读规划模式开关（可带 `on`/`off`，无参再按一次关闭） |
| `/persona <内容>` | 设助手人格（`show` / `clear` / `reset`） |
| `/add-dir <路径>` | 给 Agent 追加可用目录（agy/codex/pig） |
| `/agents` | 列出可用助手——agy/grok 调起 CLI 查询；codex/pig 返回说明；dsh 不支持 |
| `/version` | 查看版本、实例名和后端，有新版本会提示 |
| `/status` | 查看当前引擎/模型/模式/待发队列/工作区状态 |
| `/stop` | 中止正在执行的任务（或取消排队消息） |
| `/mcp`、`/agent <名称> <任务>` | 扩展工具用法说明 / 把请求改写成子助手提示 |
| `/recall on\|off\|status\|last` | 自动召回开关 / 状态 / 最近一次召回的前 5 个候选及准入/拒绝诊断（需先启用记忆） |
| `/memory stats\|forget <关键词\|#id>\|wipe\|reindex [stop]` | 记忆统计 / 删除匹配轮次 / 清空记忆 / 重算向量索引（清空需二次确认） |

不支持或 TUI 专用的指令，要么礼貌回绝，要么透传给 CLI。

<a id="持久记忆"></a>

## 持久记忆

启用 `WECHATBRIDGE_MEMORY=on` 后，桥会在**实例私有**目录 `~/.local/share/wechatbridge/<实例>/memory/memory.db`（SQLite WAL）中保存你的历史轮次，媒体归档在 `memory/media/`。每次回复前自动从历史里召回少量真正相关的内容注入提示词；回复后异步入库。

**一期（v1.18.x）采用中英文关键词 trigram + 同图 dHash 识别**（64 位感知哈希，Hamming ≤ 6）。**二期（v1.19.0）新增可插拔多模态向量召回**：同一件事换种说法、以文搜图 / 以图搜文，以及可选的模糊区 LLM 复核。关键词 / dHash / 向量余弦三路候选以 RRF 融合，阈值按模态区分（文↔文、图↔图、图↔文）。任何向量/复核失败或超时都会退化为已锁存的关键词 + dHash 结果，绝不阻塞你的消息。

> **隐私提示：** 默认 `WECHATBRIDGE_EMBED_PROVIDER=none` 时，记忆**完全本地**运行——文本和图片不会离开你的机器。若你显式设置 `WECHATBRIDGE_EMBED_PROVIDER=gemini`，**脱敏后**的对话文本与非敏感图片**将被发送到 Google Gemini API**（付费档）用于向量化与可选模糊区复核。仅在你同意该数据传输时才启用。

- 每个实例独立存储——记忆绝不在实例之间或机器之间共享。`memory.db` 结构会从 `user_version=1`（v1.18.x）原地前向迁移到 `2`，无数据丢失。
- 默认关闭：`WECHATBRIDGE_MEMORY=off` 时零行为变化，不注册 provider/hook、不创建 `memory/` 目录。此时 `/recall`、`/memory` 仍返回本地「未启用」提示，绝不转发给后端 LLM。
- 可选的 numpy 加速：安装 `pipx inject wechatbridge-cli numpy`（或 `pip install 'wechatbridge-cli[memory]'`）。不装 numpy 时使用有界的纯 Python 余弦路径，默认安装保持轻量、CI 不会超时。
- `/memory reindex [stop]` 在后台为缺失/模型不一致的条目补算向量（限速、可中断）；进度与当日 token 用量见 `/memory stats`。
- 召回**仅排除当前纪元最近 10 轮或 30 分钟内的轮次**（后端大概率仍持有上下文）；更早的同纪元历史以及 `/new`、`/clear` 之前的全部旧纪元历史均可召回——即使从未执行 `/new`，自动召回也能正常工作。
- 召回媒体被暂存到 `<session_dir>/recall/`（0700、每轮覆盖、7 天清理、经 `@path` 清洗），供全部五个后端（agy / grok / codex / dsh / pig）读取；支持图片的后端收到 `@recall/...` 附件，dsh 只收到文字描述。
- 中文召回采用重叠 trigram + 查询字符覆盖准入（覆盖 ≥4 字且覆盖率 ≥34%）；时间衰减只影响排序，绝不让陈旧但高度相关的记忆被埋没。`/recall last` 展示前 5 个候选（含被拒项及原因）供校准。
- 记忆内容与媒体绝不写入 INFO 日志；快照通过在线 `VACUUM INTO` 生成（见 `deploy/memory-snapshot.py` 与 `deploy/hive-pull-memory-backup.sh`）。

| 环境变量 | 默认值 | 含义 |
|---|---|---|
| `WECHATBRIDGE_MEMORY` | `off` | 启用实例级持久记忆（`on`/`1`/`true`/`yes`） |
| `WECHATBRIDGE_RECALL_MAX_ITEMS` | `3` | 每次注入的最多召回片段数（0–20） |
| `WECHATBRIDGE_RECALL_BUDGET_BYTES` | `2400` | 召回块的字节预算（≤8192） |
| `WECHATBRIDGE_RECALL_HALF_LIFE_DAYS` | `90` | 召回时间衰减的半衰期（天） |
| `WECHATBRIDGE_RECALL_IMAGE_HAMMING` | `6` | 同图 dHash 最大 Hamming 距离（0–64） |
| `WECHATBRIDGE_RECALL_EXCLUDE_RECENT_TURNS` | `10` | 排除当前纪元最近 N 轮不参与召回（0 = 关闭） |
| `WECHATBRIDGE_RECALL_EXCLUDE_RECENT_MINUTES` | `30` | 排除当前纪元最近 M 分钟内的轮次不参与召回（0 = 关闭） |
| `WECHATBRIDGE_MEMORY_MEDIA_MAX_MB` | `2048` | 每实例媒体归档磁盘上限（0 = 不落盘） |
| `WECHATBRIDGE_MEMORY_REPLY_MAX_BYTES` | `16384` | 每轮用户输入/回复文本最多存储的 UTF-8 字节数 |
| `WECHATBRIDGE_EMBED_PROVIDER` | `none` | 向量 provider：`none`（纯本地）/ `gemini` / `openai-compatible` |
| `WECHATBRIDGE_EMBED_MODEL` | `gemini-embedding-2` | 向量模型 id |
| `WECHATBRIDGE_EMBED_DIM` | `768` | 向量维度（1–4096） |
| `WECHATBRIDGE_GEMINI_API_KEY` | _空_ | Gemini key，仅请求头鉴权（`x-goog-api-key`）；写入 0600 `.env`，绝不入 URL/日志 |
| `WECHATBRIDGE_GEMINI_BASE_URL` | `https://generativelanguage.googleapis.com/v1beta` | Gemini REST 基址 |
| `WECHATBRIDGE_OPENAI_EMBED_BASE_URL` | `http://127.0.0.1:11434/v1` | OpenAI 兼容向量端点（纯文本） |
| `WECHATBRIDGE_OPENAI_EMBED_MODEL` | `nomic-embed-text` | OpenAI 兼容向量模型 |
| `WECHATBRIDGE_OPENAI_EMBED_API_KEY` | _空_ | Bearer key（空 = 不带 Authorization 头，供本地 Ollama） |
| `WECHATBRIDGE_RECALL_RERANK` | `off` | 模糊区 LLM 复核开关 |
| `WECHATBRIDGE_RECALL_RERANK_PROVIDER` | `auto` | 复核协议 provider：`auto`（配了 `BASE_URL` 时自动走 `systemone`，URL 非法时 fail-closed，未配置则走 `gemini`）/ `gemini` / `systemone` |
| `WECHATBRIDGE_RECALL_RERANK_BASE_URL` | _空_ | System One / Clef / Jev 复核基址或完整端点（仅允许 `https://`、回环或无 key 局域网 `http://`，禁 userinfo） |
| `WECHATBRIDGE_RECALL_RERANK_API_KEY` | _空_ | System One / Clef Bearer key（本地回环或无 key 局域网网关可留空；自动纳入 `security` 脱敏） |
| `WECHATBRIDGE_RECALL_RERANK_MODEL` | `gemini-decision-1` | 复核模型 id（`gemini-decision-1`、`gemini-flash-lite-latest`；`systemone` 下默认 `clef` 面向 Cloudflare，接 Magpie 建议显式设为 `group/classifier`） |
| `WECHATBRIDGE_RECALL_RERANK_DECISION_THRESHOLD` | `0.5` | Decision `noul` 概率判定阈值（`0.05`–`0.95`） |
| `WECHATBRIDGE_RECALL_TIMEOUT_S` | `3.0` | 召回 provider 超时秒数（0.5–30） |
| `WECHATBRIDGE_EMBED_DAILY_TOKEN_LIMIT` | `500000` | 当日向量+复核 token 上限（0 = 不限） |
| `WECHATBRIDGE_EMBED_CACHE_MAX_ROWS` | `20000` | 内存向量矩阵缓存软上限 |
| `WECHATBRIDGE_RECALL_VEC_TEXT_LOW/HIGH` | `0.58/0.75` | 文本↔文本余弦阈值 |
| `WECHATBRIDGE_RECALL_VEC_IMAGE_LOW/HIGH` | `0.62/0.78` | 图↔图余弦阈值 |
| `WECHATBRIDGE_RECALL_VEC_CROSS_LOW/HIGH` | `0.33/0.40` | 跨模态余弦阈值 |

<details>
<summary><b>决策复核 3 种常见接入示例（Google Decision 1 / Cloudflare Clef / Jev &amp; 本地 Magpie）</b></summary>

1. **Google Gemini Decision 1**（未设置 `WECHATBRIDGE_RECALL_RERANK_BASE_URL` 时默认使用）：

```dotenv
WECHATBRIDGE_RECALL_RERANK=on
WECHATBRIDGE_GEMINI_API_KEY=<GEMINI_API_KEY>
WECHATBRIDGE_RECALL_RERANK_MODEL=gemini-decision-1
```

2. **Cloudflare Workers AI Clef**（`auto` 检测到 `BASE_URL` 自动走 `systemone` 并原样保留 `/ai/run` 或 `/ai/run/...` 路径；`/ai/run` 按 `{"model", "input": {"state", "questions"}}` 发送，默认模型 `clef` 面向 Cloudflare）：

```dotenv
WECHATBRIDGE_RECALL_RERANK=on
WECHATBRIDGE_RECALL_RERANK_BASE_URL=https://api.cloudflare.com/client/v4/accounts/<ACCOUNT_ID>/ai/run
# 或带模型路径写法：.../ai/run/@cf/cloudflare/clef
WECHATBRIDGE_RECALL_RERANK_API_KEY=<CF_API_TOKEN>
WECHATBRIDGE_RECALL_RERANK_MODEL=@cf/cloudflare/clef
```

3. **Jev / 本地 Magpie `/v1/systemone`**（回环/无 key 局域网网关可免 key，基址自动拼接 `/systemone`；注意默认模型 `clef` 面向 Cloudflare，接 Magpie 时建议显式设为 `group/classifier`）：

```dotenv
WECHATBRIDGE_RECALL_RERANK=on
WECHATBRIDGE_RECALL_RERANK_BASE_URL=http://127.0.0.1:3425/v1
WECHATBRIDGE_RECALL_RERANK_MODEL=group/classifier
```

</details>

<a id="更多配置与运维"></a>

## 更多配置与运维

剩下的都在这儿，折叠好了。

<a id="各后端配置说明"></a>

<details>
<summary><b>各后端配置说明（agy / codex / grok / dsh / pig）</b></summary>

至少装一个后端 CLI 并在宿主机登录一次。默认 `agy`；随时可在微信里用 `/backend` 切换，全局默认用 `WECHATBRIDGE_BACKEND` 设。

| 后端 | CLI | 认证 | 说明 |
|---|---|---|---|
| **agy**（默认） | [Antigravity CLI](https://antigravity.google/docs/cli) | 宿主机 `agy` 登录 | 作者日常在用 |
| **pig** | pig CLI | `WECHATBRIDGE_MAGPIE_API_KEY` 或 `MAGPIE_API_KEY` | Magpie 上游单模型 `gemini-web/gemini-4-neon`，无需交互登录；作者日常在用 |
| **codex** | [Codex CLI](https://developers.openai.com/codex/cli) | `codex login`（或 `CODEX_API_KEY`） | 已实现并有测试，依赖前请先自行实测 |
| **grok** | [Grok Build](https://docs.x.ai/build/overview) | `grok login`（或 `XAI_API_KEY`） | 已实现并有测试，依赖前请先自行实测 |
| **dsh** | [DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness/blob/master/apps/cli/README.md) | `dsh login` | 由 [@KOP-XIAO](https://github.com/dorokuma/wechatbridge/pull/3) 贡献并在真机验证；需要 `PyYAML`；默认窗口记忆，也可 `WECHATBRIDGE_DSH_RESUME=true` 开启常驻会话（需在自己的 headless profile 挂载 `dsh-bridge-runner` 插件，本仓库不附带） |

常用环境变量：`AGY_BIN_PATH` / `GROK_BIN_PATH` / `CODEX_BIN_PATH` / `DSH_BIN_PATH` / `PIG_BIN_PATH`（二进制路径）、`AGY_TIMEOUT` / `DSH_TIMEOUT` / `PIG_TIMEOUT`（执行超时）、`WECHATBRIDGE_MAGPIE_BASE_URL`（pig 上游，仅允许 `https://` 或回环 `http://`）、`WECHATBRIDGE_DSH_HOME` / `WECHATBRIDGE_HOST_HOME`（服务用户部署时的凭证与 profile 目录解析）。

运行时 `HOME` 指到该实例隔离的会话目录——模型、推理强度、模式和人格按后端分别记忆；`~/.codex/auth.json` 这类凭证以软链挂进会话目录，CLI 刷新 token 时桥会原子写回宿主，新凭证不会被旧副本覆盖。

</details>

<a id="完整环境变量表"></a>

<details>
<summary><b>完整环境变量表</b></summary>

配置文件加载顺序：`$WECHATBRIDGE_ENV_FILE` → `$XDG_CONFIG_HOME/wechatbridge/<实例名>.env` → `$XDG_CONFIG_HOME/wechatbridge/.env` → 仓库根目录 `.env`（已废弃）。带注释的完整清单：[`deploy/wechatbridge.env.example`](deploy/wechatbridge.env.example)。

| 变量 | 默认值 | 用途 |
|---|---|---|
| `AGY_BIN_PATH` | `agy` | agy 可执行文件路径 |
| `GROK_BIN_PATH` | `grok` | grok 可执行文件路径 |
| `CODEX_BIN_PATH` | `codex` | codex 可执行文件路径 |
| `DSH_BIN_PATH` | `dsh` | dsh 可执行文件路径 |
| `PIG_BIN_PATH` | `pig` | pig 可执行文件路径 |
| `PIG_TIMEOUT` | `570` | pig CLI 执行超时秒数（对齐 Magpie 上游流式截止） |
| `WECHATBRIDGE_MAGPIE_BASE_URL` | _内置_ | pig 后端的 Magpie OpenAI-compatible base URL；未设时使用内置上游（仅允许 `https://` 或回环 `http://`） |
| `WECHATBRIDGE_MAGPIE_API_KEY` | _空_ | pig 后端的 Magpie API key（也读 `MAGPIE_API_KEY`；注入 pig 子进程，不落盘） |
| `DSH_PROFILE` | `headless` | dsh 单轮任务启动的 profile |
| `DSH_TIMEOUT` | `600` | dsh CLI 执行超时秒数 |
| `WECHATBRIDGE_DSH_MEMORY_TURNS` | `10` | dsh 后端：注入上下文的最近对话轮数（user+assistant 对） |
| `WECHATBRIDGE_DSH_MEMORY_CHARS` | `6000` | dsh 后端：注入记忆上下文的字符上限 |
| `WECHATBRIDGE_DSH_RESUME` | `false` | dsh 后端：常驻会话模式（每实例一个会话持续恢复）；需在 headless profile 挂载 dsh-bridge-runner 插件；启用时跳过窗口记忆 |
| `WECHATBRIDGE_DSH_HOME` | _空_ | 传给 dsh 子进程的显式 `DSH_HOME`；显式设置 = 专用目录+自动会话清理，未设 = 回退 `WECHATBRIDGE_HOST_HOME/.dsh` 或 `~/.dsh` |
| `WECHATBRIDGE_HOST_HOME` | _空_ | 宿主主目录覆盖（服务用户部署用）；`~/.grok`、`~/.codex`、`~/.dsh` 的回退基准 |
| `WECHATBRIDGE_DSH_STATE_DIR` | _派生_ | 桥私有 dsh 状态目录（记忆 JSONL 与持久会话 ID；默认 `~/.local/share/wechatbridge/<实例名>/dsh_state`） |
| `WECHATBRIDGE_BACKEND` | `agy` | 全局默认后端（`agy` / `grok` / `codex` / `dsh` / `pig`，可被 `/backend` 运行时覆盖） |
| `WECHATBRIDGE_INSTANCE` | `default` | 实例名；state / 会话 / 二维码路径由它派生 |
| `AGY_TIMEOUT` | `600` | CLI 执行超时秒数（agy / grok / codex） |
| `WECHATBRIDGE_MAX_OUTBOUND_BYTES` | `104857600` | 回传微信文件大小上限（100 MB） |
| `WECHATBRIDGE_MAX_INBOUND_BYTES` | `20971520` | 入站图片/文件下载后上限（20 MB） |
| `WECHATBRIDGE_MAX_INBOUND_VIDEO_BYTES` | `104857600` | 入站视频上限（100 MB，对齐官方 iLink SDK 的 `WEIXIN_MEDIA_MAX_BYTES`）——视频理解仅限 agy + 支持视频的 Gemini 模型 |
| `WECHATBRIDGE_INBOUND_VIDEO_TIMEOUT` | `120` | 入站视频下载超时秒数（大视频在慢链路下需要更长超时） |
| `WECHATBRIDGE_PROGRESS_NOTICE` | `true` | 处理超过 `WECHATBRIDGE_PROGRESS_NOTICE_DELAY` 秒发一次「仍在处理中」提示 |
| `WECHATBRIDGE_PROGRESS_NOTICE_DELAY` | `30` | 进度提示触发阈值（秒） |
| `WECHATBRIDGE_CONFIRM_TOKEN` | `y` | 危险闸门确认口令 |
| `WECHATBRIDGE_ENABLE_MCP` | `true` | 是否启用 `/mcp` 说明指令 |
| `WECHATBRIDGE_ENABLE_SUBAGENT` | `true` | 是否启用 `/agent` 提示改写指令 |
| `WECHATBRIDGE_UPDATE_CHECK` | `true` | 启动时及每 24h 检查 PyPI 新版本；失败静默不影响运行 |
| `WECHATBRIDGE_UPDATE_CHECK_INTERVAL` | `86400` | 版本检查间隔（秒） |

</details>

<a id="生产部署"></a>

<details>
<summary><b>生产部署（systemd 与内存限制）</b></summary>

**升级已有安装：**

```bash
pipx upgrade wechatbridge-cli
sudo systemctl restart wechatbridge
# 或用部署脚本一键升级并重启：
curl -fsSL https://raw.githubusercontent.com/dorokuma/wechatbridge/main/deploy/update.sh | sudo bash
```

数据放在 `~/.local/share/wechatbridge/<实例名>/`（会话、SQLite 历史、引用消息索引 `ref_index.json`、二维码、登录态），升级不动它。升 **major** 或 **minor** 前，先查 [`CHANGELOG.md`](CHANGELOG.md) 里的破坏性变更。

**Linux（systemd）：**

先拿到 unit 文件——克隆仓库或直接下载到位：

```bash
# 方式 A：克隆仓库
git clone https://github.com/dorokuma/wechatbridge.git && cd wechatbridge

# 方式 B：只下载 unit 文件
sudo curl -fsSL -o /etc/systemd/system/wechatbridge.service \
  https://raw.githubusercontent.com/dorokuma/wechatbridge/main/deploy/wechatbridge.service
sudo curl -fsSL -o /etc/systemd/system/wechatbridge@.service \
  https://raw.githubusercontent.com/dorokuma/wechatbridge/main/deploy/wechatbridge@.service
```

```bash
sudo -u wechatbridge pipx install wechatbridge-cli
sudo cp deploy/wechatbridge.service /etc/systemd/system/   # 仅方式 A
sudo systemctl enable --now wechatbridge
```

**多实例** —— 一个进程绑一个微信号，各实例读自己的配置、存自己的数据：

```bash
sudo cp deploy/wechatbridge@.service /etc/systemd/system/   # 方式 A；方式 B 已下载到位
sudo systemctl enable --now wechatbridge@bot2   # 读 ~/.config/wechatbridge/bot2.env
```

每个实例的 `<实例名>.env` 放在**服务运行用户**的配置目录下（即该账号的 `~/.config/wechatbridge/`）。

自带 unit 里内置了针对小内存主机调优的 cgroup 限制：

```ini
MemoryAccounting=yes
MemoryHigh=450M
MemoryMax=512M
```

- **为什么是这个数：** `agy` 这类后端子进程单轮 RSS 能到 ~276 MB 以上；在 ~1 GB 内存的主机上给 300 MB 硬顶会剧烈换页、流式中断。`450M` 温和回收，`512M` 防整机 OOM。容量按全部在跑实例的 N × `MemoryMax` 来留。
- **按实例用 drop-in 覆盖**（不动基础模板）：

  ```bash
  sudo mkdir -p /etc/systemd/system/wechatbridge@bot2.service.d/
  cat << 'EOF' | sudo tee /etc/systemd/system/wechatbridge@bot2.service.d/memory.conf
  [Service]
  # 适用于 >= 2 GB 内存的主机
  MemoryHigh=600M
  MemoryMax=768M
  EOF
  sudo systemctl daemon-reload && sudo systemctl restart wechatbridge@bot2
  systemctl show wechatbridge@bot2 -p MemoryHigh,MemoryMax
  ```
- **注意联动：** 单条重型任务仍会成倍放大子进程内存——小内存主机先把 `WECHATBRIDGE_MAX_INBOUND_BYTES` 调小，并用 `WECHATBRIDGE_PROGRESS_NOTICE` 观察处理进度，别同时堆多条任务。别收紧 `MemorySwapMax`，swap 余量是承压时的缓冲。单实例部署用同样的内置上限，drop-in 放 `/etc/systemd/system/wechatbridge.service.d/`。cgroup 上限只有 Linux systemd 有，macOS launchd 和 Windows 任务计划没有等价物。

**macOS（launchd）：**

```bash
# A. 在仓库克隆里执行：
mkdir -p ~/Library/LaunchAgents && cp deploy/wechatbridge.plist ~/Library/LaunchAgents/com.wechatbridge.plist
# B. 未克隆（如 pipx 安装）——直接拉取 plist：
mkdir -p ~/Library/LaunchAgents && curl -fsSL -o ~/Library/LaunchAgents/com.wechatbridge.plist https://raw.githubusercontent.com/dorokuma/wechatbridge/main/deploy/wechatbridge.plist
# 编辑 plist 里的 WorkingDirectory 和 ProgramArguments
launchctl load ~/Library/LaunchAgents/com.wechatbridge.plist
```

**Windows：** 见 [`deploy/wechatbridge-windows.md`](deploy/wechatbridge-windows.md)。

</details>

<a id="安全机制"></a>

<details>
<summary><b>安全机制与架构细节</b></summary>

桥实际管到什么——开放给别人用之前先读这段：

- **CLI 自动批准。** agy 带 `--dangerously-skip-permissions`，grok 带 `--always-approve`（planning 模式除外），dsh 的工具无宿主路径约束。只给你信任的人用，这不是多租户沙箱。
- **危险闸门是关键词匹配**，不识别意图。默认盯 `rm -rf /`、管道进 shell、`mkfs`、`format c:` 和少量重型中文句式——一个单独的「删除」*不会*拦。列表用 `WECHATBRIDGE_CONFIRM_KEYWORDS` 自定义；确认口令 `WECHATBRIDGE_CONFIRM_TOKEN`（默认 `y`），时限 `WECHATBRIDGE_PENDING_TTL`。
- **入站媒体：** 大小上限（图片/文件默认 20 MB，视频 100 MB）、流式下载、CDN 域名白名单、AES-128-ECB 解密；缺 `aes_key` 会明确报错。视频以 O(1) 内存的流式解密器落盘到 `session_dir/videos/`（不进入产物 fallback 扫描，受会话 TTL 自动清理）。

**原生视频理解——5 后端支持矩阵（对齐微信官方 iLink 协议，`@tencent-weixin/openclaw-weixin` 2.4.10）：**

| 后端 | 视频理解 | 说明 |
|---|---|---|
| `agy` | ✅ 支持（仅限 Gemini 模型） | 默认模型与 Gemini 模型放行；显式配置的其它模型（`claude` 开头或未知模型）会被拒并提示 `/model gemini-...` |
| `codex` | ❌ 不支持 | 直接回提示卡片，视频不下载——用 `/backend agy` 切换 |
| `grok` | ❌ 不支持 | 直接回提示卡片，视频不下载——用 `/backend agy` 切换 |
| `dsh` | ❌ 不支持 | 直接回提示卡片，视频不下载——用 `/backend agy` 切换 |
| `pig` | ❌ 不支持 | 直接回提示卡片，视频不下载——用 `/backend agy` 切换 |

视频上限 100 MiB（`WECHATBRIDGE_MAX_INBOUND_VIDEO_BYTES`）与下载超时（`WECHATBRIDGE_INBOUND_VIDEO_TIMEOUT`，默认 120 秒）对齐官方 iLink 限制；入站 `video_size` 已超限时在下载前快速拒绝。
- **出站产物：** 只从会话允许目录发出，经 `realpath` 校验，不超过 `WECHATBRIDGE_MAX_OUTBOUND_BYTES`。凭据扫描还会拦下含宿主 OAuth token 或 `MAGPIE_API_KEY` 内容的文件。
- **并发：** 严格串行——桥只服务一个用户，消息一条条处理（排队的消息等上一条跑完，不再回「忙」）。
- **隔离：** 子进程 `HOME`（Windows 另设 `USERPROFILE`）指到会话目录；常见密钥类环境变量在拉起子进程前剥掉。
- **清理：** 会话临时文件与对话历史用不同 TTL（`WECHATBRIDGE_SESSION_RETENTION_DAYS`、`WECHATBRIDGE_HISTORY_RETENTION_DAYS`）；偏好和登录态不按此删。运行目录倾向 `0700`，token/二维码倾向 `0600`（Unix；Windows 依赖 NTFS ACL）。
- **长回复**按字数切块（`WECHATBRIDGE_MESSAGE_CHUNK`，默认 2000 字符）。
- **dsh 特有：** 私有状态（`dsh_memory.jsonl`、会话 ID）放在子进程会话目录树之外，一级 `../` 摸不到——但两级穿越仍然可达，这是有意接受的。同一信任模型：只给可信用户用。

**已知限制：** 不是独立 agent（至少需要一个后端 CLI）；语音只靠微信转写，没有本地 ASR；入站视频理解仅 `agy` 后端 + 支持视频的 Gemini 模型可用，其余后端回提示卡片且视频不下载；不回原生语音气泡；一个进程绑一个微信号（多号 = 多实例）；产物回传是允许路径内的尽力而为；`/mcp`/`/agent` 是引导不是桥内 MCP 宿主；dsh 的 `/model`/`/planning`/`/persona`/`/add-dir` 暂未接通。

</details>

## 平台支持

| 平台 | 状态 | 说明 |
|---|---|---|
| Linux | 主力 | 附 systemd unit 与 cgroup 内存限制 |
| macOS | 支持 | 附 launchd plist |
| Windows | 支持 | 附任务计划说明 |

默认数据路径从 `~` 展开（如 `~/.local/share/wechatbridge/<实例名>/`）。

## 贡献者

- [@KOP-XIAO](https://github.com/KOP-XIAO) — dsh 后端（[#3](https://github.com/dorokuma/wechatbridge/pull/3)）及其长期记忆与 resume 支持（[#4](https://github.com/dorokuma/wechatbridge/pull/4)），并在真机上验证过。

## 贡献

见 [`CONTRIBUTING.md`](CONTRIBUTING.md)。语义化版本，改动记入 [`CHANGELOG.md`](CHANGELOG.md)。

## 许可证

[MIT](LICENSE)
