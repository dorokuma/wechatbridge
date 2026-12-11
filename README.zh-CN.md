<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/dorokuma/wechatbridge/main/assets/logo-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="https://raw.githubusercontent.com/dorokuma/wechatbridge/main/assets/logo-light.svg">
  <img src="https://raw.githubusercontent.com/dorokuma/wechatbridge/main/assets/logo-dark.svg" alt="WeChatBridge logo" width="64" height="64">
</picture>

# WeChatBridge

**用个人微信直接对话本地终端 AI 编程工具：基于官方 iLink 长轮询，无需公网 IP，无需企业微信。**

[![PyPI](https://img.shields.io/pypi/v/wechatbridge-cli?style=flat-square&labelColor=18181b)](https://pypi.org/project/wechatbridge-cli/)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-3776ab?style=flat-square&labelColor=18181b&logo=python&logoColor=white)](https://www.python.org/)
[![CI](https://github.com/dorokuma/wechatbridge/actions/workflows/tests.yml/badge.svg)](https://github.com/dorokuma/wechatbridge/actions/workflows/tests.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green?style=flat-square&labelColor=18181b)](https://github.com/dorokuma/wechatbridge/blob/main/LICENSE)

[功能特性](#功能特性) · [快速开始](#快速开始) · [聊天指令](#聊天指令) · [后端与视频支持](#后端与视频支持) · [持久记忆](#持久记忆) · [配置说明](#配置说明) · [部署与运维](#部署与运维) · [安全与限制](#安全与限制) · [English](README.md)

</div>

WeChatBridge 在你的电脑或服务器上后台运行，通过腾讯官方 iLink 长轮询通道接收个人微信消息。收到任务后，它会调用本地安装好的 CLI 编程工具执行操作，再把文字回复和生成的文件发回微信。

```mermaid
flowchart LR
    A["📱 个人微信<br/>文字 / 语音 / 图片 / 文件 / 视频"] <--> B["微信 iLink<br/>长轮询 · 无需公网 IP"]
    B <--> C["🌉 WeChatBridge"]
    C <--> D["🤖 本地 CLI 工具<br/>agy / codex / grok / dsh / pig"]
    D --> E["📦 生成的文件<br/>≤ 100 MB 经 CDN 发回"]
    E -.-> A
```

## 功能特性

- **个人微信扫码即用**：终端扫码绑定个人微信，不需要公网 IP、域名回调或企业微信账号，二维码过期后自动刷新。
- **5 种 CLI 后端随时切换**：聊天发送 `/backend` 即可在 `agy`、`codex`、`grok`、`dsh`、`pig` 之间切换，无需重启服务；不同实例的工作目录与聊天记录彼此独立。
- **图片、文件与视频收发**：支持接收文字、微信语音转文字、20 MB 以内的图片与普通文件，以及 100 MB 以内的视频（限 `agy` 搭配 Gemini 模型）；单轮最多自动加密发回 10 个生成的文件（单文件最大 100 MB）。
- **引用回复识别与代码块保护**：长按引用微信消息回复时自动带入原文上下文；超长回复分段发送时自动闭合和重开 Markdown 代码块，排版不会错乱。
- **可选的本地持久记忆**：开启后在本地保存历史对话和图片，下次提问自动找回相关上下文或相似图片，也可按需接入向量接口实现语义检索与图文互搜。
- **高危命令确认与低内存占用**：遇到包含 `rm -rf /`、`mkfs`、管道执行等危险命令的消息时先要求回复确认；自带限制在 512 MB 内存以内的 `systemd` 服务模板。

## 快速开始

**1. 安装**（需要 Python 3.10+，推荐用 [pipx](https://pypa.github.io/pipx/) 安装）：

```bash
pipx install wechatbridge-cli
wechatbridge --version
```

**2. 创建 `.env` 并登录任意后端 CLI**

先在本机安装至少一种支持的 CLI 工具并完成登录（`agy` 登录、`codex login`、`grok login`、`dsh login`，或为 `pig` 配置 `WECHATBRIDGE_MAGPIE_API_KEY`）。默认后端为 `agy`：

```bash
mkdir -p ~/.config/wechatbridge
curl -fsSL -o ~/.config/wechatbridge/.env \
  https://raw.githubusercontent.com/dorokuma/wechatbridge/main/deploy/wechatbridge.env.example

# 如果不用默认的 agy，可指定其他后端
echo 'WECHATBRIDGE_BACKEND=grok' >> ~/.config/wechatbridge/.env   # 可选 codex / grok / dsh / pig
```

> [!TIP]
> 本项目是个人自用的单用户机器人，不设发送者白名单。发往绑定会话的每条消息都会在你的机器上执行，请只绑定和授权你自己使用。

**3. 启动并扫码绑定**

运行命令后终端会打印二维码（同时在实例数据目录保存 `qrcode.png`），用个人微信扫码即可开聊：

```bash
wechatbridge
```

## 聊天指令

直接在微信聊天框发送斜杠指令：

| 指令 | 说明 |
|---|---|
| `/help` | 查看当前后端支持的指令列表。 |
| `/backend [agy\|codex\|grok\|dsh\|pig]` | 查看或切换当前后端；切换后端后会自动开启新对话。 |
| `/model <名称>` / `/models` | 在 `agy`、`codex`、`grok` 下切换或列出模型（均支持 `:low`、`:medium`、`:high` 档位后缀）；`pig` 固定使用 `gemini-web/gemini-4-neon`（不可切换其他模型，可用 `:low`、`:medium`、`:high` 切换思考档位）；`dsh` 不支持。 |
| `/new` 或 `/clear` | 开启新对话。 |
| `/planning [on\|off]` | 开启或关闭只读规划模式（`dsh` 不支持）。 |
| `/persona <内容\|show\|clear\|reset>` | 设置、查看或清空助手系统提示词（`dsh` 不支持）。 |
| `/add-dir [路径\|clear]` | 在 `agy`、`codex`、`pig` 下授权访问额外工作目录；`grok` 仅记录路径而不向 CLI 传递目录授权；`dsh` 不支持。 |
| `/agents` | 查询可用子代理列表（仅 `agy` 与 `grok` 支持，`codex`、`pig`、`dsh` 不支持）。 |
| `/mcp` / `/agent <名称> <任务>` | `/mcp` 查看扩展工具说明（`pig` 运行时默认关闭外部 MCP 与扩展，`dsh` 不支持 `/mcp`）；`/agent` 指定子代理执行任务。 |
| `/status` / `/version` | `/status` 查看当前后端、模型、工作区名称与额外目录个数（不暴露服务器完整路径）、待发队列及版本号；`/version` 额外显示实例名与 PyPI 更新提示。 |
| `/stop` | 中止正在运行的任务，或清空排队中的消息。 |
| `/recall on\|off\|status\|last` | 开关自动记忆检索，或查看上一轮匹配到的前 5 条候选记录（需开启 `WECHATBRIDGE_MEMORY=on`）。 |
| `/memory stats\|forget <词\|#id>\|wipe\|reindex [stop]` | 查看记忆统计、删除指定记录、清空全部记忆，或在后台补算向量索引。 |

## 后端与视频支持

可在 `.env` 中通过 `WECHATBRIDGE_BACKEND` 设置默认后端，或在微信里用 `/backend` 随时切换：

| 后端 | CLI 工具 | 登录认证 | 视频理解与说明 |
|---|---|---|---|
| **agy**（默认） | [Antigravity CLI](https://antigravity.google/docs/cli) | 本机 `agy` 登录 | 主力后端；使用 Gemini 系列模型时支持直接理解发给机器人的视频（上限 100 MB，下载超时 120 秒）。 |
| **pig** | `pig` CLI | `WECHATBRIDGE_MAGPIE_API_KEY` | 连接 Magpie 网关（固定使用 `gemini-web/gemini-4-neon`，支持 `:low`、`:medium`、`:high` 思考档位；直接注入图片与 `<= 64 KB` 文本附件，更大文本或二进制文件按保存路径供工具读取；默认关闭外部 MCP 与扩展）；不支持视频。 |
| **codex** | [Codex CLI](https://developers.openai.com/codex/cli) | `codex login` 或 `CODEX_API_KEY` | 已集成验证；不支持视频（收到视频时不下载，直接提示切换 `/backend agy`）。 |
| **grok** | [Grok Build](https://docs.x.ai/build/overview) | `grok login` 或 `XAI_API_KEY` | 已集成验证；不支持视频（收到视频时不下载，直接提示切换 `/backend agy`）。 |
| **dsh** | [DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness/blob/master/apps/cli/README.md) | `dsh login` | 由 [@KOP-XIAO](https://github.com/dorokuma/wechatbridge/pull/3) 贡献；默认自动附带近期对话上下文，或设 `WECHATBRIDGE_DSH_RESUME=true` 恢复原生会话；不支持视频。 |

如果在 `agy` 下选了非 Gemini 模型，或当前处于其他 4 种后端，发给机器人的视频不会触发下载，而是直接返回切换提示（如 `/backend agy` 或 `/model gemini-...`）。

## 持久记忆

设置 `WECHATBRIDGE_MEMORY=on` 后，机器人会把历史对话和收到的图片保存在本地 `~/.local/share/wechatbridge/<实例名>/memory/` 目录（默认关闭，不占资源）。下次提问时，它会自动跳过当前对话最近 10 轮或 30 分钟内的内容，从更早的记录里找回相关上下文和相似图片。

默认模式下，关键词检索和相似图片匹配完全在本地离线完成，不连接网络。开启向量检索后，`gemini` 同时支持对话语义检索与图文互搜，`openai-compatible` 仅支持纯文本语义检索（图片仍走本地离线匹配）；两种向量模式都可搭配 `WECHATBRIDGE_RECALL_RERANK=on` 做相关性二次筛选。外部接口超时会自动退回本地结果，安装 `numpy`（`pipx inject wechatbridge-cli numpy`）还可加速本地向量计算。

> [!IMPORTANT]
> **隐私说明：**
> - **默认 `WECHATBRIDGE_EMBED_PROVIDER=none`**：所有对话与图片都只保存在本机，不发起任何网络请求。
> - **设为 `gemini`**：脱敏后的对话文本与非敏感图片会发往付费层级的 Google Gemini API（`WECHATBRIDGE_GEMINI_BASE_URL`）计算多模态向量。
> - **设为 `openai-compatible`**：仅将脱敏后的对话文本（不含图片）发往你配置的 `WECHATBRIDGE_OPENAI_EMBED_BASE_URL`（默认指向本机 `http://127.0.0.1:11434/v1`，数据是否离开本机取决于你填写的是本机/内网服务还是外部第三方接口）。
> - **开启 `WECHATBRIDGE_RECALL_RERANK=on`**：仅在启用上述任一向量模式时生效，会将脱敏后的提问与候选文本片段（不含图片）发往付费层级的 Google Gemini API，或发往你配置的 `WECHATBRIDGE_RECALL_RERANK_BASE_URL`（`systemone` 筛选接口）。请确认接受对应的数据去向后再开启。

## 配置说明

启动时按顺序查找首个存在的配置文件（不覆盖进程已有的环境变量）：`$WECHATBRIDGE_ENV_FILE`、`~/.config/wechatbridge/<实例名>.env`、`~/.config/wechatbridge/.env`。完整配置模板见 [`deploy/wechatbridge.env.example`](deploy/wechatbridge.env.example)。

<details>
<summary><b>完整环境变量参考表（基础运行与持久记忆）</b></summary>

| 变量名 | 默认值 | 说明 |
|---|---|---|
| `WECHATBRIDGE_BACKEND` | `agy` | 默认 CLI 后端（`agy`、`codex`、`grok`、`dsh`、`pig`）。 |
| `WECHATBRIDGE_INSTANCE` | `default` | 实例名称，用于区分不同微信号的登录态、会话目录、二维码和记忆库。 |
| `WECHATBRIDGE_ENV_FILE` | _空_ | 手动指定 `.env` 文件路径（优先级最高）。 |
| `ILINK_BASE_URL` / `WECHATBRIDGE_CDN_BASE` | 官方地址 | 微信 iLink 接口地址与加密媒体 CDN 地址。 |
| `AGY_BIN_PATH` / `CODEX_BIN_PATH` / `GROK_BIN_PATH` / `DSH_BIN_PATH` / `PIG_BIN_PATH` | 命令名 | 各后端 CLI 的可执行文件名或绝对路径。 |
| `AGY_TIMEOUT` / `DSH_TIMEOUT` / `PIG_TIMEOUT` | `600` / `600` / `570` | 单次 CLI 任务超时秒数（`AGY_TIMEOUT` 同时控制 `agy`、`codex`、`grok`）。 |
| `WECHATBRIDGE_MAGPIE_BASE_URL` / `WECHATBRIDGE_MAGPIE_API_KEY` | _内置_ / _空_ | `pig` 后端连接的 Magpie 网关地址与密钥（未设时读取 `MAGPIE_API_KEY`）。 |
| `XAI_API_KEY` / `CODEX_API_KEY` | _空_ / _空_ | 本机未登录对应 CLI 时分别传给 `grok` 或 `codex` 后端的 API 密钥。 |
| `DSH_PROFILE` / `WECHATBRIDGE_DSH_RESUME` | `headless` / `false` | `dsh` 配置名称与原生会话恢复开关（开启需配合 `dsh-bridge-runner` 插件）。 |
| `WECHATBRIDGE_DSH_MEMORY_TURNS` / `WECHATBRIDGE_DSH_MEMORY_CHARS` | `10` / `6000` | `dsh` 默认滑动窗口附带的近期对话轮数与最大字符数。 |
| `WECHATBRIDGE_DSH_HOME` / `WECHATBRIDGE_DSH_STATE_DIR` | _空_ / `.../dsh_state` | 自定义 `DSH_HOME` 路径与 `dsh` 上下文状态存放目录。 |
| `WECHATBRIDGE_HOST_HOME` | _空_ | 专用服务账号部署时用于查找 `.grok`、`.codex`、`.dsh` 凭据的主目录路径。 |
| `WECHATBRIDGE_SESSION_DIR` / `WECHATBRIDGE_STATE_FILE` | `~/.local/share/wechatbridge/<实例名>/...` | 子进程工作目录根路径与 iLink 登录凭据保存路径。 |
| `WECHATBRIDGE_QRCODE_PATH` / `WECHATBRIDGE_QRCODE_URL_FILE` | `.../qrcode.png` / `.current_qrcode_url.txt` | 登录二维码图片与当前二维码链接的保存路径。 |
| `QRCODE_POLL_TIMEOUT` / `QRCODE_POLL_INTERVAL` | `180` / `1.5` | 二维码等待扫码超时秒数（超时自动换新码）与状态轮询间隔秒数。 |
| `WECHATBRIDGE_MAX_INBOUND_BYTES` / `WECHATBRIDGE_MAX_INBOUND_VIDEO_BYTES` | `20971520` / `104857600` | 接收图片/普通文件（`20 MB`）与接收视频（`100 MB`）的大小上限。 |
| `WECHATBRIDGE_INBOUND_VIDEO_TIMEOUT` / `CDN_UPLOAD_TIMEOUT` | `120` / `120` | 视频下载与文件上传微信 CDN 的超时秒数。 |
| `WECHATBRIDGE_MAX_OUTBOUND_BYTES` / `WECHATBRIDGE_MESSAGE_CHUNK` | `104857600` / `2000` | 发回微信的单文件大小上限（`100 MB`，单轮最多回传 10 个文件）与长文本单条分段字数。 |
| `WECHATBRIDGE_SESSION_RETENTION_DAYS` / `WECHATBRIDGE_HISTORY_RETENTION_DAYS` | `7` / `30` | 临时媒体缓存与不活跃对话历史的保留天数。 |
| `AGY_SCRATCH_DIR` / `AGY_SCRATCH_RETENTION_DAYS` | _空_ / `7` | 兼容旧版的全局 `agy` 临时目录路径及其保留天数。 |
| `WECHATBRIDGE_ADD_DIR_ROOTS` | _空_ | 允许通过 `/add-dir` 额外授权的根目录白名单（英文逗号分隔）。 |
| `WECHATBRIDGE_CONFIRM_KEYWORDS` / `WECHATBRIDGE_CONFIRM_TOKEN` / `WECHATBRIDGE_PENDING_TTL` | _内置_ / `y` / `300` | 自定义高危命令关键词、确认回复口令与等待确认超时秒数。 |
| `WECHATBRIDGE_PROGRESS_NOTICE` / `WECHATBRIDGE_PROGRESS_NOTICE_DELAY` | `true` / `30` | 任务耗时超过指定秒数时发送一次“处理中”提示。 |
| `WECHATBRIDGE_BATCH_DEBOUNCE_TEXT` / `WECHATBRIDGE_BATCH_DEBOUNCE_MEDIA` | `1.5` / `4.0` | 连续发送文字/语音或媒体消息时的合并等待秒数。 |
| `WECHATBRIDGE_BATCH_DEBOUNCE_MAX` / `WECHATBRIDGE_BATCH_MAX_IMAGES` | `10.0` / `9` | 单批次合并的最长等待秒数与单批最多合并图片数。 |
| `WECHATBRIDGE_INTERRUPT_WINDOW` | `30.0` | 任务刚启动多少秒内收到新消息时自动取消当前运行并合并重跑。 |
| `WECHATBRIDGE_UPSTREAM_RETRY_MAX` / `WECHATBRIDGE_UPSTREAM_QUOTA_RETRY_MAX` / `WECHATBRIDGE_UPSTREAM_BACKOFF` | `2` / `0` / `2,5,12` | 上游繁忙限流或额度耗尽时的重试次数与等待秒数。 |
| `WECHATBRIDGE_PENDING_REPLY_FILE` / `WECHATBRIDGE_PENDING_REPLY_MAX_ITEMS` / `WECHATBRIDGE_PENDING_REPLY_MAX_BYTES` | `.../pending_replies.json` / `30` / `1048576` | iLink 回复令牌过期时的待发队列文件路径、条数与体积上限。 |
| `WECHATBRIDGE_ENABLE_MCP` / `WECHATBRIDGE_ENABLE_SUBAGENT` | `true` / `true` | 是否开启 `/mcp` 与 `/agent` 指令。 |
| `WECHATBRIDGE_UPDATE_CHECK` / `WECHATBRIDGE_UPDATE_CHECK_INTERVAL` / `LOG_LEVEL` | `true` / `86400` / `INFO` | PyPI 新版本检查开关、检查间隔秒数与日志级别。 |
| `WECHATBRIDGE_MEMORY` | `off` | 开启本地持久记忆（`on` 或 `off`）。 |
| `WECHATBRIDGE_RECALL_MAX_ITEMS` / `WECHATBRIDGE_RECALL_BUDGET_BYTES` | `3` / `2400` | 每次提问最多附带的历史片段条数与 UTF-8 字节上限。 |
| `WECHATBRIDGE_RECALL_HALF_LIFE_DAYS` / `WECHATBRIDGE_RECALL_IMAGE_HAMMING` | `90` / `6` | 历史记录时间衰减半衰期（天）与相似图片匹配距离上限（`0` 至 `64`）。 |
| `WECHATBRIDGE_RECALL_EXCLUDE_RECENT_TURNS` / `WECHATBRIDGE_RECALL_EXCLUDE_RECENT_MINUTES` | `10` / `30` | 检索时跳过当前对话最近 `N` 轮或 `M` 分钟内的记录。 |
| `WECHATBRIDGE_MEMORY_MEDIA_MAX_MB` / `WECHATBRIDGE_MEMORY_REPLY_MAX_BYTES` | `2048` / `16384` | 归档图片总磁盘上限（MB）与单条消息最多保存的字节数。 |
| `WECHATBRIDGE_EMBED_PROVIDER` | `none` | 向量检索接口：`none`（纯本地离线）、`gemini`（文本与图文多模态向量）或 `openai-compatible`（仅文本向量）。 |
| `WECHATBRIDGE_EMBED_MODEL` / `WECHATBRIDGE_EMBED_DIM` | `gemini-embedding-2` / `768` | Gemini 向量模型名称，以及通用向量维度（`gemini` 与 `openai-compatible` 共用）。 |
| `WECHATBRIDGE_GEMINI_API_KEY` / `WECHATBRIDGE_GEMINI_BASE_URL` | _空_ / 官方地址 | Gemini API 密钥（请保存在权限 `0600` 的 `.env` 中）与接口地址。 |
| `WECHATBRIDGE_OPENAI_EMBED_BASE_URL` / `WECHATBRIDGE_OPENAI_EMBED_MODEL` / `WECHATBRIDGE_OPENAI_EMBED_API_KEY` | `http://127.0.0.1:11434/v1` / `nomic-embed-text` / _空_ | Ollama 或 OpenAI 兼容文本向量服务的地址、模型名与可选密钥（仅发送脱敏文本）。 |
| `WECHATBRIDGE_RECALL_RERANK` / `WECHATBRIDGE_RECALL_RERANK_PROVIDER` / `WECHATBRIDGE_RECALL_RERANK_MODEL` | `off` / `auto` / `gemini-decision-1` | 相关性二次筛选开关（需启用向量检索）、接口类型（`auto`、`gemini` 或 `systemone`；配置了筛选地址时 `auto` 自动走 `systemone`）与模型名（Cloudflare 用 `@cf/cloudflare/clef`，Magpie 用 `group/classifier`）。 |
| `WECHATBRIDGE_RECALL_RERANK_BASE_URL` / `WECHATBRIDGE_RECALL_RERANK_API_KEY` / `WECHATBRIDGE_RECALL_RERANK_DECISION_THRESHOLD` | _空_ / _空_ / `0.5` | 二次筛选接口地址、可选密钥与通过分数阈值（`0.05` 至 `0.95`）。 |
| `WECHATBRIDGE_RECALL_TIMEOUT_S` / `WECHATBRIDGE_EMBED_DAILY_TOKEN_LIMIT` / `WECHATBRIDGE_EMBED_CACHE_MAX_ROWS` | `3.0` / `500000` / `20000` | 外部向量与筛选接口的总超时秒数、每日 Token 上限及内存缓存向量条数。 |
| `WECHATBRIDGE_RECALL_VEC_TEXT_LOW` / `WECHATBRIDGE_RECALL_VEC_TEXT_HIGH` | `0.58` / `0.75` | 文本与文本向量检索的最低与直接命中相似度阈值。 |
| `WECHATBRIDGE_RECALL_VEC_IMAGE_LOW` / `WECHATBRIDGE_RECALL_VEC_IMAGE_HIGH` | `0.62` / `0.78` | 图片与图片向量检索的最低与直接命中相似度阈值（仅 `gemini` 生效）。 |
| `WECHATBRIDGE_RECALL_VEC_CROSS_LOW` / `WECHATBRIDGE_RECALL_VEC_CROSS_HIGH` | `0.33` / `0.40` | 图文互搜向量检索的最低与直接命中相似度阈值（仅 `gemini` 生效）。 |

</details>

## 部署与运维

日常升级无需 `root` 或 `sudo`，直接执行 `pipx upgrade wechatbridge-cli && systemctl --user restart wechatbridge`，或运行一键升级脚本 `curl -fsSL https://raw.githubusercontent.com/dorokuma/wechatbridge/main/deploy/update.sh | bash`（系统级服务可传 `bash -s -- --system`）。升级不会改动 `~/.local/share/wechatbridge/<实例名>/` 下的登录态与历史数据。

<details>
<summary><b>Linux (systemd)、macOS (launchd) 与 Windows 后台自启指南</b></summary>

**Linux（推荐：`systemd --user` 用户级自启，免 `root` / 免 `sudo`）**：

```bash
mkdir -p ~/.config/systemd/user
curl -fsSL -o ~/.config/systemd/user/wechatbridge.service \
  https://raw.githubusercontent.com/dorokuma/wechatbridge/main/deploy/user/wechatbridge.service
curl -fsSL -o ~/.config/systemd/user/wechatbridge@.service \
  https://raw.githubusercontent.com/dorokuma/wechatbridge/main/deploy/user/wechatbridge@.service

systemctl --user daemon-reload
systemctl --user enable --now wechatbridge        # 多开示例：wechatbridge@bot2（读取 ~/.config/wechatbridge/bot2.env）
loginctl enable-linger "$USER"                    # 可选：退出 SSH 后继续保持后台常驻
```

**Linux（可选：`/etc/systemd/system/` 系统级多用户隔离部署）**：

```bash
sudo curl -fsSL -o /etc/systemd/system/wechatbridge.service \
  https://raw.githubusercontent.com/dorokuma/wechatbridge/main/deploy/wechatbridge.service
sudo curl -fsSL -o /etc/systemd/system/wechatbridge@.service \
  https://raw.githubusercontent.com/dorokuma/wechatbridge/main/deploy/wechatbridge@.service

sudo -u wechatbridge pipx install wechatbridge-cli
sudo systemctl daemon-reload
sudo systemctl enable --now wechatbridge          # 多开示例：wechatbridge@bot2
```

服务模板默认带有 `MemoryHigh=450M` 和 `MemoryMax=512M` 内存保护，适配 1 GB 内存云主机；若主机内存在 2 GB 以上，可在 `~/.config/systemd/user/wechatbridge.service.d/memory.conf`（系统级为 `/etc/systemd/system/wechatbridge.service.d/memory.conf`）中按需调高限额。

**macOS 与 Windows**：macOS 可将 [`deploy/wechatbridge.plist`](deploy/wechatbridge.plist) 下载到 `~/Library/LaunchAgents/com.wechatbridge.plist`，按实际 `pipx` 路径修改 `ProgramArguments` 与 `EnvironmentVariables` 下的 `PATH` 后执行 `launchctl load ~/Library/LaunchAgents/com.wechatbridge.plist`。Windows 请参考 [`deploy/wechatbridge-windows.md`](deploy/wechatbridge-windows.md)。

</details>

## 安全与限制

- **仅限个人自用**：为支持微信端无交互运行，后端 CLI 默认开启工具自动批准（如 `agy` 的 `--dangerously-skip-permissions`、`grok` 的 `--always-approve`），请勿将绑定账号开放给他人对话。
- **高危命令确认**：你发送的消息若包含 `rm -rf /`、`mkfs`、`format c:`、管道执行等危险命令字样，必须先回复 `y`（`WECHATBRIDGE_CONFIRM_TOKEN`）才会执行；但模型在任务执行过程中自己发起的工具调用不再二次拦截。
- **文件与密钥保护**：收到的文件会校验大小上限（图片与普通文件 20 MB，视频 100 MB）并校验微信官方 CDN 加密参数；单轮最多回传 10 个生成文件（单文件 `<= 100 MB`），文件必须位于授权工作目录内，且会自动拦截包含本机 OAuth 令牌或 API 密钥的文件。
- **已知限制**：本机需预先安装至少一种后端 CLI；语音输入使用微信自带的语音转文字，回复以文字或文件发送；单个进程绑定一个微信号；`dsh` 后端不支持 `/model`、`/models`、`/planning`、`/persona`、`/add-dir`、`/agents`、`/mcp` 共 7 个指令，`grok` 后端的 `/add-dir` 仅记录路径而不实际生效。

## 致谢与许可

感谢 [@KOP-XIAO](https://github.com/KOP-XIAO) 贡献 `dsh`（DeepSeek Harness）后端支持（[#3](https://github.com/dorokuma/wechatbridge/pull/3)）及会话上下文功能（[#4](https://github.com/dorokuma/wechatbridge/pull/4)）。参与开发请参阅 [`CONTRIBUTING.md`](CONTRIBUTING.md)，版本更新记录见 [`CHANGELOG.md`](CHANGELOG.md)。

本项目基于 [MIT 许可证](LICENSE) 开源。
