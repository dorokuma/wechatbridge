<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/dorokuma/wechatbridge/main/assets/logo-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="https://raw.githubusercontent.com/dorokuma/wechatbridge/main/assets/logo-light.svg">
  <img src="https://raw.githubusercontent.com/dorokuma/wechatbridge/main/assets/logo-dark.svg" alt="WeChatBridge logo" width="64" height="64">
</picture>

# WeChatBridge

**通过个人微信连接本地终端 AI 编程代理：基于官方 iLink 长轮询，无需公网 IP，无需企业微信。**

[![PyPI](https://img.shields.io/pypi/v/wechatbridge-cli?style=flat-square&labelColor=18181b)](https://pypi.org/project/wechatbridge-cli/)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-3776ab?style=flat-square&labelColor=18181b&logo=python&logoColor=white)](https://www.python.org/)
[![CI](https://github.com/dorokuma/wechatbridge/actions/workflows/tests.yml/badge.svg)](https://github.com/dorokuma/wechatbridge/actions/workflows/tests.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green?style=flat-square&labelColor=18181b)](https://github.com/dorokuma/wechatbridge/blob/main/LICENSE)

[功能特性](#功能特性) · [快速开始](#快速开始) · [聊天指令](#聊天指令) · [持久记忆](#持久记忆) · [后端与环境变量配置](#后端与环境变量配置) · [生产环境部署](#生产环境部署) · [安全边界与已知限制](#安全边界与已知限制) · [English](README.md)

</div>

WeChatBridge 作为后台守护进程运行，通过腾讯官方 iLink HTTP 长轮询通道接收个人微信消息。当入站消息需要调用模型时，守护进程按需启动一次本地 CLI 代理，获取输出后退出，并将文本回复与生成文件回传至微信。`/help`、`/backend`、`/persona` 等控制指令由桥接层在本地直接响应；`/model`、`/agents` 等元数据指令按需查询底层 CLI，`/agent` 则触发一次子代理格式的任务执行。

```mermaid
flowchart LR
    A["📱 个人微信<br/>文本 / 语音 / 图片 / 文件 / 视频"] <--> B["微信 iLink<br/>长轮询 · 无需公网 IP"]
    B <--> C["🌉 WeChatBridge"]
    C <--> D["🤖 CLI 后端<br/>agy / codex / grok / dsh / pig"]
    D --> E["📦 生成产物<br/>≤100MB 经 CDN 回传"]
    E -.-> A
```

## 功能特性

| 特性 | 说明 |
|---|---|
| 📱 **个人微信扫码接入** | 基于官方 iLink 长轮询协议接入个人微信，无需公网 IP、Webhook 回调地址或企业微信账号；二维码超时后自动刷新，进程不退出。 |
| 🔀 **5 类 CLI 后端运行时切换** | 通过 `/backend` 在 `agy`、`codex`、`grok`、`dsh`、`pig` 之间实时切换，无需重启服务；各实例拥有独立的工作区目录与会话历史。 |
| 🧠 **本地优先的持久记忆** | 可选开启实例级 SQLite WAL 记忆库，支持中英文关键词 trigram 检索与 64 位感知哈希（dHash）同图匹配，并可按需接入多模态向量召回与模糊区 LLM 复核；默认关闭。 |
| 💬 **引用消息还原与代码块分片** | 基于轻量 `msg_id` 索引（`ref_index.json`）还原微信引用回复原文（覆盖长文本分片与自引用，不依赖持久记忆开关）；超长回复切分时自动闭合与重开 Markdown 代码围栏。 |
| 🎤 **多模态媒体双向传输** | 支持微信语音转写文本、图片与文件入站（上限 20 MB）、原生入站视频理解（上限 100 MB，限 `agy` + Gemini 模型），以及生成产物经加密 CDN 自动回传（上限 100 MB）。 |
| 🛡️ **高危提示词确认门控** | 对用户发送的提示词执行危险模式关键词匹配（如 `rm -rf /`、`mkfs`、管道执行等），命中后须回复确认口令方可放行。 |
| ⚡ **串行队列与内存受控** | 单用户严格串行调度，支持连发消息防抖合并与早期中断合并，附带预置 cgroup v2 内存上限（`MemoryHigh=450M`、`MemoryMax=512M`）的 systemd 单元模板。 |
| 🐍 **标准 Python 分发** | 纯 Python 实现（Python 3.10+），支持通过 `pipx`、`uv` 或虚拟环境安装与升级。 |

## 快速开始

**1. 安装软件包**（要求 Python 3.10+，推荐使用 [pipx](https://pypa.github.io/pipx/) 隔离安装）：

```bash
pipx install wechatbridge-cli
wechatbridge --version
```

**2. 初始化 `.env` 并完成后端 CLI 登录**

在宿主机安装至少一个受支持的后端 CLI 并完成登录认证（宿主机 `agy` 登录、`grok login`、`codex login`、`dsh login`，或为 `pig` 配置 `WECHATBRIDGE_MAGPIE_API_KEY`）。默认后端为 `agy`：

```bash
mkdir -p ~/.config/wechatbridge
curl -fsSL -o ~/.config/wechatbridge/.env \
  https://raw.githubusercontent.com/dorokuma/wechatbridge/main/deploy/wechatbridge.env.example

# 若默认后端不是 agy，可写入对应引擎名称：
echo 'WECHATBRIDGE_BACKEND=grok' >> ~/.config/wechatbridge/.env   # 可选 codex / grok / dsh / pig
```

> [!TIP]
> 本项目为单用户私有 Bot，不设多租户白名单。绑定会话收到的所有入站微信消息均会被处理，请仅向完全可信的使用者开放扫码绑定或聊天权限。

**3. 启动服务并扫码绑定**

执行命令后终端将输出二维码（同时写入实例数据目录下的 `qrcode.png`），使用个人微信扫码即可完成绑定：

```bash
wechatbridge
```

## 聊天指令

在微信聊天窗口中直接发送斜杠指令即可。大部分控制指令由桥接进程在本地响应；`/model`、`/models`、`/agents` 按需调用 CLI 查询列表，`/agent` 会执行一次实际任务。

| 指令 | 功能说明 |
|---|---|
| `/help` | 列出当前活跃后端支持的指令清单。 |
| `/backend agy\|codex\|grok\|dsh\|pig` | 切换活跃后端（无参数时显示当前后端）；发生后端切换时自动开启新会话。 |
| `/model <名称>` | 切换模型，并对照 CLI 实时模型列表校验（可用 `/models` 浏览）；`pig` 后端固定为 `gemini-web/gemini-4-neon`，支持追加 `:low`、`:medium`、`:high` 调整推理强度。 |
| `/new` 或 `/clear` | 开启全新的对话会话。 |
| `/planning` | 切换只读规划模式（支持传入 `on` 或 `off`，无参数时反转当前状态）。 |
| `/persona <内容>` | 配置助手系统人格提示词（支持 `show` 查看、`clear` 清除、`reset` 重置）。 |
| `/add-dir <路径>` | 向代理授权额外工作目录（`clear` 清空，无参数查看当前列表；在 `agy`、`codex`、`pig` 后端生效）。 |
| `/agents` | 列出可用子代理（`agy`、`grok` 调用 CLI 查询；`codex`、`pig` 返回静态说明；`dsh` 不支持）。 |
| `/version` | 显示桥接器版本、实例名称、当前后端以及 PyPI 新版本升级提示。 |
| `/status` | 显示当前后端、模型、运行模式、待发补偿队列及工作区路径状态。 |
| `/stop` | 中止正在执行的 CLI 任务，或清空排队中的消息。 |
| `/mcp`、`/agent <名称> <任务>` | 查看扩展工具使用说明，或将请求改写为子代理提示词执行。 |
| `/recall on\|off\|status\|last` | 切换或查看自动记忆召回状态；`last` 展示最近一次召回的前 5 个候选条目及准入/拒绝原因诊断（需启用 `WECHATBRIDGE_MEMORY=on`）。 |
| `/memory stats\|forget <关键词\|#id>\|wipe\|reindex [stop]` | 查看记忆库统计、按关键词或 ID 删除历史轮次、清空全部记忆（需二次确认），或在后台补算/停止向量索引。 |

当前后端不支持或仅限终端 TUI 使用的指令，将由桥接层返回提示或原样透传给底层 CLI。

## 持久记忆

启用 `WECHATBRIDGE_MEMORY=on` 后，桥接器会在实例私有目录 `~/.local/share/wechatbridge/<实例名>/memory/memory.db`（SQLite WAL 模式）中持久化历史对话轮次，并将关联媒体归档至 `memory/media/`。每次执行前，召回引擎自动检索高相关度历史片段并在字节预算内注入提示词；每次回复完成后异步写入数据库。

**一期（`v1.18.x`）**提供纯本地的中英文字符重叠 trigram 检索（中文查询要求至少匹配 4 个字符且查询词覆盖率不低于 34%）与 64 位感知哈希（dHash，`Hamming <= 6`）近似原图识别。**二期（`v1.19.0`）**引入可插拔的多模态向量召回（同义改写召回、以文搜图、以图搜文）与可选的模糊区 LLM 复核。关键词、dHash 与向量余弦三路候选通过倒数排名融合（RRF）汇总，并按模态分别设定余弦阈值（文本对文本、图片对图片、图文跨模态）。当外部向量接口或复核接口超时、报错时，系统立即回退至本地已锁定的关键词与 dHash 结果，不阻塞正常回复。

> [!IMPORTANT]
> **数据隐私边界：** 默认 `WECHATBRIDGE_EMBED_PROVIDER=none` 时，持久记忆**完全在本地运行**，任何文本与图片均不会发往外部网络。仅当你显式设置 `WECHATBRIDGE_EMBED_PROVIDER=gemini` 时，经**脱敏处理**的对话文本与非敏感图片才会发送至 **Google Gemini API**（付费层级）以计算向量及执行可选的模糊区复核。请仅在明确知悉并同意上述数据传输时启用外部 Provider。

核心运行机制：

- **实例级物理隔离与原地升级：** 不同实例之间的记忆库完全独立，不跨实例或跨主机共享。既有 `memory.db` 会从 `user_version=1`（`v1.18.x`）自动原地迁移至 `user_version=2`，不丢失历史数据。
- **默认零副作用：** `WECHATBRIDGE_MEMORY=off` 时不注册任何钩子或 Provider，也不会创建 `memory/` 目录；此时发送 `/recall` 与 `/memory` 仍由本地直接拦截并返回“未启用”状态卡，不会泄露至后端模型。
- **可选 `numpy` 向量加速：** 可通过 `pipx inject wechatbridge-cli numpy`（或 `pip install 'wechatbridge-cli[memory]'`）启用矩阵加速；未安装 `numpy` 时自动退回有界的纯 Python 余弦计算路径，保持默认依赖轻量。
- **后台增量补算索引：** `/memory reindex [stop]` 可在后台限速补算缺失或模型变更后的向量并支持随时中断，实时进度与当日 Token 消耗可通过 `/memory stats` 查看。
- **近期上下文排除窗口：** 自动召回仅排除**当前会话纪元内最近 10 轮或 30 分钟内**的对话（该部分通常仍在后端活跃上下文中）；更早的同纪元历史以及执行 `/new`、`/clear` 之前的全部历史轮次均可正常召回。
- **召回媒体安全暂存：** 命中的历史媒体会原子复制到 `<session_dir>/recall/`（权限 `0700`、按轮覆盖、7 天定期清理、路径经 `@path` 安全清洗）。支持图像输入的后端（`agy`、`grok`、`codex`、`pig`）接收 `@recall/...` 附件引用，`dsh` 接收纯文本描述。
- **日志脱敏与在线热备：** 记忆正文与媒体路径均不写入 `INFO` 级别日志；支持通过 SQLite `VACUUM INTO` 执行在线一致性快照备份（参见 `deploy/memory-snapshot.py` 与 `deploy/hive-pull-memory-backup.sh`）。

| 环境变量 | 默认值 | 说明 |
|---|---|---|
| `WECHATBRIDGE_MEMORY` | `off` | 启用实例级持久记忆（支持 `on`、`1`、`true`、`yes`）。 |
| `WECHATBRIDGE_RECALL_MAX_ITEMS` | `3` | 单次提示词最多注入的历史召回片段数（范围 `0` 至 `20`）。 |
| `WECHATBRIDGE_RECALL_BUDGET_BYTES` | `2400` | 注入召回块的 UTF-8 字节上限（最大 `8192`）。 |
| `WECHATBRIDGE_RECALL_HALF_LIFE_DAYS` | `90` | 召回时间衰减半衰期（天，仅影响排序权重，不淘汰早期高相关记录）。 |
| `WECHATBRIDGE_RECALL_IMAGE_HAMMING` | `6` | 同图 dHash 召回允许的最大 Hamming 距离（范围 `0` 至 `64`）。 |
| `WECHATBRIDGE_RECALL_EXCLUDE_RECENT_TURNS` | `10` | 排除当前会话纪元内最近 `N` 轮不参与召回（`0` 表示关闭该排除条件）。 |
| `WECHATBRIDGE_RECALL_EXCLUDE_RECENT_MINUTES` | `30` | 排除当前会话纪元内最近 `M` 分钟的轮次不参与召回（`0` 表示关闭该排除条件）。 |
| `WECHATBRIDGE_MEMORY_MEDIA_MAX_MB` | `2048` | 单实例归档媒体磁盘容量上限（单位 MB，`0` 表示不保存媒体副本）。 |
| `WECHATBRIDGE_MEMORY_REPLY_MAX_BYTES` | `16384` | 每轮用户输入或模型回复最多存储的 UTF-8 字节数（下限 `256`）。 |
| `WECHATBRIDGE_EMBED_PROVIDER` | `none` | 向量计算后端：`none`（纯本地）、`gemini` 或 `openai-compatible`。 |
| `WECHATBRIDGE_EMBED_MODEL` | `gemini-embedding-2` | `gemini` 模式使用的向量模型 ID。 |
| `WECHATBRIDGE_EMBED_DIM` | `768` | 向量维度（范围 `1` 至 `4096`）。 |
| `WECHATBRIDGE_GEMINI_API_KEY` | _空_ | Gemini API 密钥，仅通过 `x-goog-api-key` 请求头传递；须保存在权限 `0600` 的 `.env` 中，禁止写入 URL。 |
| `WECHATBRIDGE_GEMINI_BASE_URL` | `https://generativelanguage.googleapis.com/v1beta` | Gemini REST API 基础地址（仅允许 `https://` 或本地回环 `http://`，禁止包含 userinfo）。 |
| `WECHATBRIDGE_OPENAI_EMBED_BASE_URL` | `http://127.0.0.1:11434/v1` | OpenAI 兼容文本向量接口基础地址。 |
| `WECHATBRIDGE_OPENAI_EMBED_MODEL` | `nomic-embed-text` | OpenAI 兼容文本向量模型名称。 |
| `WECHATBRIDGE_OPENAI_EMBED_API_KEY` | _空_ | OpenAI 兼容接口的 Bearer 密钥（留空时不发送 `Authorization` 头，适配本地 Ollama）。 |
| `WECHATBRIDGE_RECALL_RERANK` | `off` | 启用模糊区候选的 LLM 二次复核（`on` 或 `off`）。 |
| `WECHATBRIDGE_RECALL_RERANK_PROVIDER` | `auto` | 复核协议类型：`auto`（配置 `BASE_URL` 时自动选用 `systemone`，非法 URL 直接拒绝；未配置时选用 `gemini`）、`gemini` 或 `systemone`。 |
| `WECHATBRIDGE_RECALL_RERANK_BASE_URL` | _空_ | System One / Clef / Jev 复核端点地址（允许 `https://`，或本地回环及无密钥局域网 `http://`，禁止包含 userinfo）。 |
| `WECHATBRIDGE_RECALL_RERANK_API_KEY` | _空_ | System One / Clef Bearer 密钥（回环地址或无密钥局域网网关可留空，自动纳入日志脱敏）。 |
| `WECHATBRIDGE_RECALL_RERANK_MODEL` | `gemini-decision-1` | 复核模型 ID（`gemini-decision-1`、`gemini-flash-lite-latest`；`systemone` 模式下默认 `clef` 适配 Cloudflare，接入 Magpie 时请显式设为 `group/classifier`）。 |
| `WECHATBRIDGE_RECALL_RERANK_DECISION_THRESHOLD` | `0.5` | Decision `noul` 校准概率准入阈值（范围 `0.05` 至 `0.95`）。 |
| `WECHATBRIDGE_RECALL_TIMEOUT_S` | `3.0` | 向量检索与复核请求的总超时秒数（范围 `0.5` 至 `30.0`）。 |
| `WECHATBRIDGE_EMBED_DAILY_TOKEN_LIMIT` | `500000` | 每日向量计算与复核合计 Token 上限（`0` 表示不限制）。 |
| `WECHATBRIDGE_EMBED_CACHE_MAX_ROWS` | `20000` | 内存 `float32` 向量矩阵缓存软上限行数（下限 `64`）。 |
| `WECHATBRIDGE_RECALL_VEC_TEXT_LOW` / `HIGH` | `0.58` / `0.75` | 文本对文本余弦相似度下界与上界阈值。 |
| `WECHATBRIDGE_RECALL_VEC_IMAGE_LOW` / `HIGH` | `0.62` / `0.78` | 图片对图片余弦相似度下界与上界阈值。 |
| `WECHATBRIDGE_RECALL_VEC_CROSS_LOW` / `HIGH` | `0.33` / `0.40` | 图文跨模态余弦相似度下界与上界阈值。 |

<details>
<summary><b>决策复核（Reranker）3 种常见接入配置示例（Google Decision 1 / Cloudflare Clef / Jev &amp; Magpie）</b></summary>

1. **Google Gemini Decision 1**（未设置 `WECHATBRIDGE_RECALL_RERANK_BASE_URL` 时的默认方式）：

```dotenv
WECHATBRIDGE_RECALL_RERANK=on
WECHATBRIDGE_GEMINI_API_KEY=<GEMINI_API_KEY>
WECHATBRIDGE_RECALL_RERANK_MODEL=gemini-decision-1
```

2. **Cloudflare Workers AI Clef**（`auto` 检测到 `BASE_URL` 后自动切换为 `systemone` 并原样保留 `/ai/run` 或 `/ai/run/...` 路径；`/ai/run` 按 `{"model", "input": {"state", "questions"}}` 格式发送请求）：

```dotenv
WECHATBRIDGE_RECALL_RERANK=on
WECHATBRIDGE_RECALL_RERANK_BASE_URL=https://api.cloudflare.com/client/v4/accounts/<ACCOUNT_ID>/ai/run
# 或直接指定含模型名的端点路径：.../ai/run/@cf/cloudflare/clef
WECHATBRIDGE_RECALL_RERANK_API_KEY=<CF_API_TOKEN>
WECHATBRIDGE_RECALL_RERANK_MODEL=@cf/cloudflare/clef
```

3. **Jev / 本地 Magpie `/v1/systemone`**（回环地址或无密钥局域网网关可省略 API Key，基础路径自动拼接 `/systemone`；由于默认模型名 `clef` 面向 Cloudflare，接入 Magpie 时请显式指定 `group/classifier`）：

```dotenv
WECHATBRIDGE_RECALL_RERANK=on
WECHATBRIDGE_RECALL_RERANK_BASE_URL=http://127.0.0.1:3425/v1
WECHATBRIDGE_RECALL_RERANK_MODEL=group/classifier
```

</details>

## 后端与环境变量配置

启动服务前，请在宿主机安装至少一种受支持的 CLI 工具并完成认证。可通过 `WECHATBRIDGE_BACKEND` 指定全局默认后端，或在聊天中通过 `/backend` 随时切换。

| 后端 | CLI 工具 | 认证方式 | 说明 |
|---|---|---|---|
| **agy**（默认） | [Antigravity CLI](https://antigravity.google/docs/cli) | 宿主机 `agy` 登录 | 主力生产后端；配合 Gemini 模型支持原生入站视频理解。 |
| **pig** | `pig` CLI | `WECHATBRIDGE_MAGPIE_API_KEY` 或 `MAGPIE_API_KEY` | 对接 Magpie OpenAI 兼容网关，固定单模型 `gemini-web/gemini-4-neon`（支持 `:low`、`:medium`、`:high` 推理强度），无需交互式登录。 |
| **codex** | [Codex CLI](https://developers.openai.com/codex/cli) | `codex login` 或 `CODEX_API_KEY` | 已完成集成与单元测试，生产使用前建议结合本地 CLI 版本实测验证。 |
| **grok** | [Grok Build](https://docs.x.ai/build/overview) | `grok login` 或 `XAI_API_KEY` | 已完成集成与单元测试，生产使用前建议结合本地 CLI 版本实测验证。 |
| **dsh** | [DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness/blob/master/apps/cli/README.md) | `dsh login` | 由 [@KOP-XIAO](https://github.com/dorokuma/wechatbridge/pull/3) 贡献并通过真机验证；依赖 `PyYAML`；默认采用桥接层维护的滑动窗口上下文，也可通过 `WECHATBRIDGE_DSH_RESUME=true` 开启原生持久会话恢复（需在自定义 headless profile 中挂载外部 `dsh-bridge-runner` 插件，本仓库不内置该插件）。 |

运行时子进程的 `HOME`（Windows 下同时设置 `USERPROFILE`）均指向当前实例隔离的会话目录，模型选择、推理强度、规划模式及人格设定按后端独立持久化。宿主机认证凭据（如 `~/.codex/auth.json`）通过符号链接挂载进会话目录；当 CLI 自动刷新 OAuth 令牌时，桥接器会原子同步回宿主机路径，避免新凭据被旧副本覆盖。

环境变量文件按以下优先级顺序加载（命中首个存在的文件即停止，且不覆盖进程已有的同名环境变量）：

1. `$WECHATBRIDGE_ENV_FILE`
2. `$XDG_CONFIG_HOME/wechatbridge/<实例名>.env`（默认 `~/.config/wechatbridge/<实例名>.env`）
3. `$XDG_CONFIG_HOME/wechatbridge/.env`（默认 `~/.config/wechatbridge/.env`）
4. 仓库根目录 `.env`（已弃用，加载时会输出迁移告警）

带完整注释的配置模板见 [`deploy/wechatbridge.env.example`](deploy/wechatbridge.env.example)。

<details>
<summary><b>完整运行时环境变量参考表</b></summary>

| 变量名 | 默认值 | 用途说明 |
|---|---|---|
| `ILINK_BASE_URL` | `https://ilinkai.weixin.qq.com` | 微信官方 iLink Bot API 基础地址。 |
| `WECHATBRIDGE_BACKEND` | `agy` | 全局默认后端（`agy`、`grok`、`codex`、`dsh`、`pig`），可被 `/backend` 在运行时覆盖。 |
| `WECHATBRIDGE_INSTANCE` | `default` | 实例名称；登录态、会话工作区、记忆库及二维码默认路径均由此派生。 |
| `WECHATBRIDGE_ENV_FILE` | _空_ | 显式指定 `.env` 配置文件路径（最高加载优先级）。 |
| `AGY_BIN_PATH` | `agy` | `agy` 可执行文件路径或命令名。 |
| `GROK_BIN_PATH` | `grok` | `grok` 可执行文件路径或命令名。 |
| `CODEX_BIN_PATH` | `codex` | `codex` 可执行文件路径或命令名。 |
| `DSH_BIN_PATH` | `dsh` | `dsh` 可执行文件路径或命令名。 |
| `PIG_BIN_PATH` | `pig` | `pig` 可执行文件路径或命令名。 |
| `XAI_API_KEY` | _空_ | 可选的 Grok API 密钥（当宿主机无 `~/.grok/auth.json` 登录态时由 `grok` 后端定向注入子进程）。 |
| `AGY_TIMEOUT` | `600` | `agy`、`grok`、`codex` CLI 单次执行超时秒数。 |
| `PIG_TIMEOUT` | `570` | `pig` CLI 单次执行超时秒数（对齐 Magpie 上游流式空闲截止时间）。 |
| `WECHATBRIDGE_MAGPIE_BASE_URL` | _内置_ | `pig` 后端对接的 Magpie OpenAI 兼容网关基址（仅允许 `https://` 或本地回环 `http://`）。 |
| `WECHATBRIDGE_MAGPIE_API_KEY` | _空_ | `pig` 后端使用的 Magpie API 密钥（未设置时回退读取 `MAGPIE_API_KEY`；仅内存注入子进程，不落盘）。 |
| `DSH_PROFILE` | `headless` | `dsh` 执行单轮任务时加载的 Profile 名称。 |
| `DSH_TIMEOUT` | `600` | `dsh` CLI 单次执行超时秒数。 |
| `WECHATBRIDGE_DSH_MEMORY_TURNS` | `10` | `dsh` 窗口记忆模式下注入提示词的最近对话轮数（用户与助手成对计数）。 |
| `WECHATBRIDGE_DSH_MEMORY_CHARS` | `6000` | `dsh` 窗口记忆模式下注入历史上下文的最大字符数。 |
| `WECHATBRIDGE_DSH_RESUME` | `false` | `dsh` 原生持久会话恢复模式（需在 headless profile 中挂载 `dsh-bridge-runner` 插件；启用后跳过窗口记忆注入）。 |
| `WECHATBRIDGE_DSH_HOME` | _空_ | 传递给 `dsh` 子进程的显式 `DSH_HOME`（显式配置时使用独立目录并开启过期会话自动清理；未配置时按 `WECHATBRIDGE_HOST_HOME/.dsh`、`~/.dsh` 顺序回退）。 |
| `WECHATBRIDGE_HOST_HOME` | _空_ | 专用服务账号部署时的宿主主目录覆盖项，作为 `.grok`、`.codex`、`.dsh` 凭据查找的回退基准目录。 |
| `WECHATBRIDGE_DSH_STATE_DIR` | `~/.local/share/wechatbridge/<实例名>/dsh_state` | 桥接层私有的 `dsh` 状态目录（存放记忆 JSONL 与持久会话 ID，位于 `session_base_dir` 之外）。 |
| `WECHATBRIDGE_SESSION_DIR` | `~/.local/share/wechatbridge/<实例名>/sessions` | 子进程隔离会话工作区的根目录。 |
| `WECHATBRIDGE_STATE_FILE` | `~/.local/share/wechatbridge/<实例名>/.ilink_state.json` | iLink `bot_token` 与长轮询游标的持久化文件路径。 |
| `WECHATBRIDGE_QRCODE_PATH` | `~/.local/share/wechatbridge/<实例名>/qrcode.png` | 登录二维码 PNG 图片落盘路径。 |
| `WECHATBRIDGE_QRCODE_URL_FILE` | `~/.local/share/wechatbridge/<实例名>/.current_qrcode_url.txt` | 当前有效登录二维码 URL 的文本记录路径。 |
| `QRCODE_POLL_TIMEOUT` | `180` | 登录二维码单轮等待扫码超时秒数（超时后自动申请新码）。 |
| `QRCODE_POLL_INTERVAL` | `1.5` | 登录二维码扫码状态轮询间隔秒数。 |
| `LOG_LEVEL` | `INFO` | 日志输出级别（`DEBUG`、`INFO`、`WARNING`、`ERROR`）。 |
| `WECHATBRIDGE_CDN_BASE` | `https://novac2c.cdn.weixin.qq.com/c2c` | 微信 iLink 加密媒体传输的默认 CDN 基础地址。 |
| `CDN_UPLOAD_TIMEOUT` | `120` | 出站文件上传至 CDN 的超时秒数。 |
| `AGY_SCRATCH_DIR` | _空_ | 兼容旧版的全局 `agy` 临时产物目录覆盖项（默认留空，使用 `<session_dir>/.gemini/antigravity-cli/scratch`）。 |
| `AGY_SCRATCH_RETENTION_DAYS` | `7` | 全局 `agy` 临时目录文件的保留天数。 |
| `WECHATBRIDGE_SESSION_RETENTION_DAYS` | `7` | 会话临时文件（入站媒体、视频、缓存与日志）的自动清理保留天数（默认与 `AGY_SCRATCH_RETENTION_DAYS` 一致）。 |
| `WECHATBRIDGE_HISTORY_RETENTION_DAYS` | `30` | 不活跃对话历史的空闲保留天数（用户偏好与认证凭据永久保留）。 |
| `WECHATBRIDGE_MAX_OUTBOUND_BYTES` | `104857600` | 出站回传微信的单个文件大小上限（默认 `100 MB`）。 |
| `WECHATBRIDGE_MAX_INBOUND_BYTES` | `20971520` | 入站图片与普通文件下载后的大小上限（默认 `20 MB`）。 |
| `WECHATBRIDGE_MAX_INBOUND_VIDEO_BYTES` | `104857600` | 入站视频大小上限（默认 `100 MB`，对齐微信官方 iLink SDK `@tencent-weixin/openclaw-weixin` 的 `WEIXIN_MEDIA_MAX_BYTES`）。 |
| `WECHATBRIDGE_INBOUND_VIDEO_TIMEOUT` | `120` | 入站视频流式下载超时秒数。 |
| `WECHATBRIDGE_MESSAGE_CHUNK` | `2000` | 长文本回复切分为单条微信消息的最大字符数。 |
| `WECHATBRIDGE_ADD_DIR_ROOTS` | _空_ | 允许通过 `/add-dir` 挂载的额外绝对路径白名单根目录（英文逗号分隔）。 |
| `WECHATBRIDGE_PROGRESS_NOTICE` | `true` | 单条任务耗时超过延迟阈值时是否发送一次“仍在处理中”状态提示。 |
| `WECHATBRIDGE_PROGRESS_NOTICE_DELAY` | `30` | 触发处理进度提示的等待阈值（秒）。 |
| `WECHATBRIDGE_CONFIRM_KEYWORDS` | _空_ | 自定义高危提示词匹配关键词列表（英文逗号分隔；留空时启用内置高危命令规则库）。 |
| `WECHATBRIDGE_PENDING_TTL` | `300` | 待确认高危指令的确认有效期（秒）。 |
| `WECHATBRIDGE_CONFIRM_TOKEN` | `y` | 放行高危提示词所需的确认回复口令。 |
| `WECHATBRIDGE_ENABLE_MCP` | `true` | 是否启用 `/mcp` 扩展工具说明指令。 |
| `WECHATBRIDGE_ENABLE_SUBAGENT` | `true` | 是否启用 `/agent` 子代理提示词改写指令。 |
| `WECHATBRIDGE_UPDATE_CHECK` | `true` | 启动时及运行期间每 24 小时自动检查 PyPI 新版本（网络异常时静默忽略）。 |
| `WECHATBRIDGE_UPDATE_CHECK_INTERVAL` | `86400` | PyPI 新版本检查周期（秒）。 |
| `WECHATBRIDGE_UPSTREAM_RETRY_MAX` | `2` | 上游短时限流（通道繁忙/请求过多）时的额外自动重试次数（默认最多执行 3 次尝试）。 |
| `WECHATBRIDGE_UPSTREAM_QUOTA_RETRY_MAX` | `0` | 上游账户配额或日额度耗尽时的额外重试次数（默认不重试，避免无效消耗）。 |
| `WECHATBRIDGE_UPSTREAM_BACKOFF` | `2,5,12` | 上游限流重试的退避等待秒数序列（按失败次数索引，英文逗号分隔）。 |
| `WECHATBRIDGE_PENDING_REPLY_FILE` | `~/.local/share/wechatbridge/<实例名>/pending_replies.json` | 因 iLink `context_token` 过期而暂存的待发回复持久化文件路径（下次收到新消息时自动冲刷重发）。 |
| `WECHATBRIDGE_PENDING_REPLY_MAX_ITEMS` | `30` | 待发回复持久化队列保留的最大条目数（超限后淘汰最早条目）。 |
| `WECHATBRIDGE_PENDING_REPLY_MAX_BYTES` | `1048576` | 待发回复持久化队列的最大序列化体积（`1 MB`）。 |
| `WECHATBRIDGE_BATCH_DEBOUNCE_TEXT` | `1.5` | 连续发送文本或语音消息时的静默合并等待窗口（秒）。 |
| `WECHATBRIDGE_BATCH_DEBOUNCE_MEDIA` | `4.0` | 发送图片、文件或视频消息后的静默合并等待窗口（秒）。 |
| `WECHATBRIDGE_BATCH_DEBOUNCE_MAX` | `10.0` | 单批次防抖合并的最大总等待时长（秒）。 |
| `WECHATBRIDGE_BATCH_MAX_IMAGES` | `9` | 单个合并批次最多包含的图片数量（超出部分自动拆入下一批次）。 |
| `WECHATBRIDGE_INTERRUPT_WINDOW` | `30.0` | 任务启动初期的自动中断合并窗口（秒，窗口内新到达的普通消息会取消当前执行并合并重跑；`<= 0` 关闭）。 |

</details>

## 生产环境部署

### 升级既有版本

通过 `pipx` 升级软件包后重启服务，或直接执行仓库提供的升级脚本：

```bash
pipx upgrade wechatbridge-cli
sudo systemctl restart wechatbridge

# 或使用自动化升级脚本完成包更新与服务重启：
curl -fsSL https://raw.githubusercontent.com/dorokuma/wechatbridge/main/deploy/update.sh | sudo bash
```

实例运行数据保存在 `~/.local/share/wechatbridge/<实例名>/`（包含会话目录、SQLite 记忆库、引用索引 `ref_index.json`、二维码与 `.ilink_state.json` 登录态），升级过程不会修改或清理该目录。跨主版本（Major）或次版本（Minor）升级前，请先查阅 [`CHANGELOG.md`](CHANGELOG.md) 中的变更说明。

### Linux（`systemd` 与 cgroup 内存调优）

准备 systemd 单元配置文件（可从本地克隆复制，或直接下载至 `/etc/systemd/system/`）：

```bash
# 方式 A：从本地克隆复制单元文件
git clone https://github.com/dorokuma/wechatbridge.git && cd wechatbridge
sudo cp deploy/wechatbridge.service deploy/wechatbridge@.service /etc/systemd/system/

# 方式 B：直接下载单元文件至 systemd 目录
sudo curl -fsSL -o /etc/systemd/system/wechatbridge.service \
  https://raw.githubusercontent.com/dorokuma/wechatbridge/main/deploy/wechatbridge.service
sudo curl -fsSL -o /etc/systemd/system/wechatbridge@.service \
  https://raw.githubusercontent.com/dorokuma/wechatbridge/main/deploy/wechatbridge@.service
```

在服务运行账号下安装 CLI 并启动守护进程：

```bash
sudo -u wechatbridge pipx install wechatbridge-cli
sudo systemctl daemon-reload
sudo systemctl enable --now wechatbridge
```

**多实例部署**支持单机绑定多个微信号（每个实例对应独立进程、独立 `.env` 配置与独立数据目录）：

```bash
# 读取服务运行账号主目录下的 ~/.config/wechatbridge/bot2.env
sudo systemctl enable --now wechatbridge@bot2
```

仓库内置的 `wechatbridge.service` 与 `wechatbridge@.service` 已针对小内存 Linux 主机预置 cgroup v2 内存保护参数：

```ini
MemoryAccounting=yes
MemoryHigh=450M
MemoryMax=512M
```

- **参数取值依据：** `agy` 等后端子进程在多图识别或长上下文会话中的单轮峰值 RSS 可超过 276 MB；在约 1 GB 内存的主机上若将硬上限压低至 300 MB，会导致剧烈换页并中断流式响应。`MemoryHigh=450M` 用于触发内核温和回收内存，`MemoryMax=512M` 作为硬上限防止整机耗尽内存。多实例同机部署时，请按 `实例数 N * MemoryMax` 规划总可用内存。
- **按实例使用 drop-in 覆盖限额**（适用于 2 GB 及以上内存主机，无需修改基础单元模板）：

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

单实例部署可将同名覆盖文件放置于 `/etc/systemd/system/wechatbridge.service.d/memory.conf`。在 1 GB 级小内存主机上处理大体积附件时，建议适当调低 `WECHATBRIDGE_MAX_INBOUND_BYTES` 并保持 `WECHATBRIDGE_PROGRESS_NOTICE=true`，同时保留默认 Swap 空间（请勿额外收紧 `MemorySwapMax`）以吸收瞬时内存峰值。cgroup 内存约束仅在 Linux `systemd` 下生效，macOS `launchd` 与 Windows 任务计划程序无内置等价机制。

### macOS（`launchd`）与 Windows

在 macOS 上拉取 LaunchAgent 配置文件，按实际安装路径修改 `WorkingDirectory` 与 `ProgramArguments` 后加载：

```bash
mkdir -p ~/Library/LaunchAgents
curl -fsSL -o ~/Library/LaunchAgents/com.wechatbridge.plist \
  https://raw.githubusercontent.com/dorokuma/wechatbridge/main/deploy/wechatbridge.plist
# 编辑 ~/Library/LaunchAgents/com.wechatbridge.plist 中的 WorkingDirectory 与 ProgramArguments
launchctl load ~/Library/LaunchAgents/com.wechatbridge.plist
```

Windows 环境的后台自启配置请参考 [`deploy/wechatbridge-windows.md`](deploy/wechatbridge-windows.md)。

## 安全边界与已知限制

在对外开放绑定或投入日常运行前，请确认以下安全边界：

- **CLI 子进程默认开启工具自动批准：** 为适配无交互聊天场景，`agy` 默认附带 `--dangerously-skip-permissions`，`grok` 默认附带 `--always-approve`（规划模式除外），`dsh` 工具执行不受宿主路径沙箱限制。本项目仅面向完全可信的单用户场景，不可作为多租户隔离沙箱使用。
- **高危门控基于提示词关键词匹配：** 确认门控仅检查用户发送的文本是否包含特定高危模式（如 `rm -rf /`、管道交由 Shell 执行、`mkfs`、`format c:` 及特定破坏性中文指令），不包含单独的“删除”一词，也不会拦截底层代理在任务执行期间自主发起的工具调用。可通过 `WECHATBRIDGE_CONFIRM_KEYWORDS`、`WECHATBRIDGE_CONFIRM_TOKEN`（默认 `y`）与 `WECHATBRIDGE_PENDING_TTL` 自定义策略。
- **入站媒体校验与流式解密：** 入站下载强制校验体积上限（图片与普通文件 20 MB，视频 100 MB）、微信 CDN 域名白名单及 AES-128-ECB 解密密钥（缺失 `aes_key` 时直接报错拒绝）。入站视频采用 O(1) 内存占用的流式解密器写入 `<session_dir>/videos/`，该目录已排除在出站产物回退扫描范围之外并受会话 TTL 自动清理；当消息声明的 `video_size` 已超出上限时，桥接层会在发起网络下载前直接拒绝。
- **出站产物路径与凭据扫描：** 回传文件必须经 `realpath` 校验落在允许的会话目录或授权目录树内，体积不超过 `WECHATBRIDGE_MAX_OUTBOUND_BYTES`，且必须通过凭据内容扫描（自动拦截包含宿主机 OAuth 令牌或 `MAGPIE_API_KEY` 密钥材料的文件）。
- **串行调度、环境剥离与文件权限：** 桥接器严格按单用户串行顺序处理消息；拉起子进程前将 `HOME`（Windows 同步设置 `USERPROFILE`）重定向至会话目录，并剥离常见密钥类环境变量（仅按当前后端按需回注指定密钥）。会话临时文件与历史记录按独立 TTL（`WECHATBRIDGE_SESSION_RETENTION_DAYS`、`WECHATBRIDGE_HISTORY_RETENTION_DAYS`）清理。Unix 环境下运行目录权限设为 `0700`，凭据与二维码文件设为 `0600`（Windows 依赖 NTFS ACL）。
- **`dsh` 私有状态目录边界：** `dsh` 的桥接状态文件（`dsh_memory.jsonl` 与持久会话 ID）存放在子进程会话目录树之外的 `dsh_state` 目录，可防止子进程工作目录下的单层父目录相对路径（`../`）误触；但由于子进程与桥接器共享同一宿主 UID 且无容器隔离，双层相对路径（`../../dsh_state/`）在磁盘层面仍可访问，同样遵循“仅限可信用户”的威胁模型。

### 原生入站视频理解支持矩阵（`v1.22.0`）

对齐微信官方 iLink 协议规范（`@tencent-weixin/openclaw-weixin` 2.4.10，视频上限 `100 MiB`，默认下载超时 `120` 秒）：

| 后端 | 原生视频理解 | 运行行为说明 |
|---|---|---|
| `agy` | 支持（仅限 Gemini 系列模型） | 默认模型及 Gemini 系列模型正常流式下载并分析视频；若显式配置为非 Gemini 模型（如 `claude*` 或未知模型名），在下载前直接拒绝并提示切换 `/model gemini-...`。 |
| `codex` | 不支持 | 直接返回能力提示卡片，不发起视频下载；可通过 `/backend agy` 切换。 |
| `grok` | 不支持 | 直接返回能力提示卡片，不发起视频下载；可通过 `/backend agy` 切换。 |
| `dsh` | 不支持 | 直接返回能力提示卡片，不发起视频下载；可通过 `/backend agy` 切换。 |
| `pig` | 不支持 | 直接返回能力提示卡片，不发起视频下载；可通过 `/backend agy` 切换。 |

### 已知限制

- 本项目并非独立大模型运行时，宿主机至少需安装并认证一种后端 CLI。
- 语音输入依赖微信客户端自带的语音转文字字段，不内置本地 ASR；回复仅支持文本与文件，不发送原生微信语音气泡。
- 单个系统进程仅绑定一个微信号；多账号并行使用请部署多个 systemd 实例（`wechatbridge@<实例名>`）。
- `/mcp` 与 `/agent` 仅提供提示词改写与 CLI 用法引导，桥接进程本身不充当 MCP Server 宿主。
- `dsh` 后端暂未接通 `/model`、`/planning`、`/persona` 与 `/add-dir` 指令。

## 平台支持

| 操作系统 | 支持状态 | 配套部署文件 |
|---|---|---|
| Linux | 主力支持 | `systemd` 单实例与多实例模板单元（内置 cgroup v2 内存限制） |
| macOS | 支持 | `launchd` LaunchAgent 配置文件（`deploy/wechatbridge.plist`） |
| Windows | 支持 | 任务计划程序部署指南（`deploy/wechatbridge-windows.md`） |

默认运行时数据目录均基于用户主目录 `~` 展开（例如 `~/.local/share/wechatbridge/<实例名>/`）。

## 贡献与致谢

- [@KOP-XIAO](https://github.com/KOP-XIAO)：贡献了 `dsh`（DeepSeek Harness）后端集成（[#3](https://github.com/dorokuma/wechatbridge/pull/3)）以及滑动窗口记忆与原生会话恢复支持（[#4](https://github.com/dorokuma/wechatbridge/pull/4)），并完成真机验证。

开发流程、测试规范与版本检查要求请参阅 [`CONTRIBUTING.md`](CONTRIBUTING.md)。版本号遵循语义化版本（SemVer），发版记录见 [`CHANGELOG.md`](CHANGELOG.md)。

## 开源许可

本项目基于 [MIT 许可证](LICENSE) 开源。
