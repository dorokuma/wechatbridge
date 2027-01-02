# Changelog

All notable changes follow [Keep a Changelog](https://keepachangelog.com/) and
[Semantic Versioning](https://semver.org/).

## [Unreleased]

## [1.26.4] - 2027-01-02

### Security & Fixed

- **`agy` 会话 OAuth 凭据软链双向原子同步、单次 fd 校验回流与防回滚守卫**：`wechatbridge/agy.py` 通过 `security._host_home()` 定位宿主 `antigravity-oauth-token`，将 `_validate_agy_oauth_token_file` / `_read_regular_agy_token` 合并为单次 `O_RDONLY|O_NOFOLLOW|O_NONBLOCK` + `fstat` 内存读取与严格 JSON 校验（校验顶层 `"token"` 含非空 `"access_token"` 或 `"refresh_token"`，零凭据值入日志）；`_promote_session_agy_auth` 与 `_sync_agy_auth` 增加 `samefile`/`samestat`（`lstat(dest)` vs `stat(realpath(host))`）对称自保护、锁前只读 `host_newer` 快速重链路径（支持只读 `:ro`/`0o500` 外部凭据库轮转时零写入跳过写锁直接原子重链）与跨进程有界非阻塞 `fcntl.flock` 互斥锁（同目录 `O_NOFOLLOW`/`0600` `.antigravity-oauth-token.lock`，`LOCK_EX|LOCK_NB` 每 `0.02s` 轮询至 `5.0s` 超时 fail-closed，锁内重检宿主有效性与 `host_mtime_ns > dest_mtime_ns` 防并发回滚）、空/损坏宿主凭据守卫（禁止用 0 字节或损坏宿主覆盖有效/非空会话凭据，合法会话凭据改为原子回流修复宿主）、保留源因果时间戳（`os.utime(..., ns=...)`）的 `O_CREAT|O_EXCL|O_NOFOLLOW` + `0600` 原子回写，以及随机临时软链 + `os.replace` 零空窗原子软链替换（不支持软链平台回退原子复制）；异步路径 `_ensure_gemini_dir_async`、`_run_agy_impl` 与 `_run_agy_subcommand`（统一复用 `_ensure_gemini_dir_async` 以共享 `tavern_rp.ensure_tavern_runtime_async` 异步取消链路）通过 `asyncio.to_thread` 卸载 `_ensure_gemini_dir_core` 与 `_promote_session_agy_auth` 并向下透传协作取消 `cancel_event`（取消时即刻中断 `flock` 轮询并优雅退出、不误刷错误日志，保留 `CancelledError` 告警并重抛），同时在重链前以 `os.lstat` 复核 `dest` 常规文件身份一致性（`st_dev`/`st_ino`/`st_mtime_ns`/`st_size`），杜绝跨进程锁等待阻塞事件循环、取消后僵尸线程覆写后续轮次新凭据或滞留 `tavern_rp._RUNTIME_THREAD_LOCK` 与过期运行时挂载；同时在 `_ensure_gemini_dir_core`、`ensure_gemini_dir`/`_ensure_gemini_dir_async`、`_sync_agy_auth`、`_promote_session_agy_auth`、`run_agy` RP 模式分支（`prepare_rp_turn`/`finalize_rp_turn` 前）、`_run_agy_impl`（含默认模型配额回退、瞬态流重试、新会话重试与全部重试期 `prepare_rp_turn` 前）及 `_run_agy_subcommand` 逐级 `lstat` 复检 `.gemini`/`antigravity-cli` 祖先目录，并在 `wechatbridge/tavern_rp.py` 的 `_ensure_tavern_runtime_impl` 入口预检补齐 `antigravity-cli` 软链（消除半挂载 `wrapper` 残留）以及在 `call_tavern`（`_validate_tavern_session_dir`）增加祖先目录与 `wrapper_root/dist` 软链目标校验（软链须指向宿主 `tavern_plugin_root()/dist` 实路径，真实 `dist` 下 `core`/`agy` 禁为软链），校验失败直接 fail-closed 拒绝 `makedirs`/`chmod 0o700`/植链/回写、跳过 Tavern 运行时挂载与拉起 `node`/`agy`（返回 `RunStatus.ERROR`/`ErrorCategory.ENV_INIT` 或 `BRIDGE_ERROR`），且在 `finally` 回流收尾时自动将运行期被篡改的末级异常软链恢复为指向宿主凭据。
- **`agy` 结构化 OAuth 凭据提取、输出/错误日志脱敏与会话软链读取边界加固**：`wechatbridge/security.py` 将 `antigravity-oauth-token`（含 `antigravity-oauth-token.*` 前缀）纳入 `_extract_secret_tokens_from_bytes` 结构化 JSON 凭据提取（保留纯文本兜底），使单字段 `access_token`/`refresh_token` 同步受 `is_sensitive_artifact_path`、`_sanitize_prompt_at_paths` 与 `redact_sensitive_text` 保护；收紧 `_collect_secret_file_paths` 对会话目录下符号链接的读取边界，以 `_allowed_host_cred_files` 替代目录前缀白名单（仅允许解析至 `sess_real` 内或双根下精确宿主凭据文件路径及其 `realpath`，彻底阻断篡改软链诱导 `_CRED_FILE_CACHE` 越界读取 `~/.gemini/antigravity-cli/scratch/*`、`~/.codex/config.toml`、`~/.ssh`、`/etc/shadow` 等宿主非凭据文件）；`wechatbridge/agy.py` 在所有返回展示文本（主路径、配额回退、流重试、新会话重试、RP 渲染与 `_run_agy_subcommand`）及 `stderr_text` 告警/错误结果路径统一执行 `redact_sensitive_text`。
- **`agy` 强制文件凭据存储与禁用后台共享常驻 Server**：`wechatbridge/agy.py` 在 `_run_agy_impl`（含默认模型配额回退、流重试与新会话重试路径）及 `_run_agy_subcommand` 子进程环境中注入 `AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1`，阻断 `uid=0` 跨会话穿透宿主 keyring；在 `_run_agy_impl` 构造 `agy` 命令参数时加入 `--no-server`，杜绝附着或拉起后台常驻 shared language server 缓存旧内存 `TokenSource`；`tests/test_stage3_audit_fixes.py` 新增回归单测覆盖软链建立、刷新回流、存量与并发入锁 `flock`/`mtime_ns` 二次复检守卫、只读外部凭据库 `host_newer` 重链与有界超时锁、异步等锁不阻塞事件循环及协作取消（含 `cancel_event`、`dest` `lstat` 身份复核及 `_run_agy_subcommand` 酒馆锁取消不泄漏 `_RUNTIME_THREAD_LOCK`）、空/损坏宿主保护、同 inode 自保护、结构化字段拦截与输出/日志脱敏、RP 模式/`call_tavern`（含 `wrapper_root/dist` 与 `dist/core|agy` 软链校验及 `antigravity-cli` 入口预检）/二次重试期祖先软链拒绝 fail-closed、末级异常软链修复、精确宿主凭据白名单正反向校验及 `--no-server`/`AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1` 参数注入。

## [1.26.3] - 2026-12-31

### Security & Fixed

- **iLink 扫码轮询重试告警日志脱敏**：`wechatbridge/ilink.py` 的 `poll_qrcode_status` 在 `HTTPStatusError` 与 `RequestError` 分支不再原样输出包含 `?qrcode=...` 临时扫码票据的异常对象，改为仅记录状态码或异常类名与经 `_safe_log_url` 脱敏的 URL；`tests/test_stage3_audit_fixes.py` 新增回归测试覆盖两种错误路径与超时语义。
- **iLink HTTP/网络错误全链路脱敏与客户端加固（WB-05/WB-07/WB-08/R4）**：`wechatbridge/ilink.py` 新增 `_safe_log_url`、`_sanitize_httpx_http_error` 与 `_sanitize_httpx_request_error`，脱敏 `get_upload_url`、`upload_ciphertext` 与 `download_and_decrypt_media` 的日志及重抛异常，拦截非白名单主机细节回显；`ILinkClient` 禁用重定向（`follow_redirects=False`）并在 `__init__` 中将 `httpx` logger 级别下限钳制为 `WARNING`，`get_qrcode` 缺失 `qrcode` 时仅在异常中记录键名/类型而不回显原始响应体；`ILinkState.save` 与 `wechatbridge/prefs.py` 的 `save_prefs` 均改用随机后缀 + `O_CREAT|O_EXCL|O_NOFOLLOW` + `0600` 原子写并在失败时清理临时文件；`message_flow.py` 的 `login_flow` 对二维码图片/URL 采用同样原子写并在 `finally` 中无条件清理临时扫码文件。
- **SPreset 无头 `node:vm` 沙箱与子进程环境隔离（WB-01/R3）**：`wechatbridge/tavern_rp.py` 的 `call_tavern` 通过 `sanitize_env` 剥离敏感环境变量，仅在显式设置 `WECHATBRIDGE_ALLOW_UNSAFE_SPRESET_JS=1` 时透传；`wechatbridge/tavern_bridge_cli.mjs` 默认禁用 SPreset JS 执行并升级 `node:vm` 沙箱（`microtaskMode: 'afterEvaluate'`、阶段 1/2 隔离、预捕获内建对象与随机临时键、`safeVmErrorMessage` 防宿主 Proxy/getter 挂起或逃逸、拦截函数与 thenable 返回）。
- **凭据扫描 fail-closed 与结构化字段扩展（WB-02/WB-06）**：`wechatbridge/security.py` 将 `models.json` 与 `settings.json` 纳入结构化凭据提取；凭据扫描遇到非 `ENOENT`/`ENOTDIR` 的 `OSError` 或读取失败时按 fail-closed 拦截且不写入 clean 缓存。
- **RP 直连 URL HTTPS 校验与酒馆文件锁 fail-closed（WB-03/WB-04）**：`wechatbridge/rp_direct.py` 的 `validate_api_url` 禁止非回环地址使用明文 `http://`（回环判定改用 `ipaddress.ip_address(...).is_loopback`）；`wechatbridge/tavern_rp.py` 对锁文件启用 `O_NOFOLLOW`、新增 `BridgeLockError` 在 POSIX 拿锁失败时拒绝继续执行，并由 `agy.py` 与斜杠命令入口统一捕获返回友好错误。
- **Outbox/媒体防 FIFO 阻塞与超长补发头防重放（WB-07/R3）**：`wechatbridge/outbox.py` 与 `wechatbridge/ilink.py` 打开媒体文件使用 `O_NONBLOCK|O_NOFOLLOW` 并校验 `S_ISREG`；`outbox.py` 在补发合并头超长或代码围栏溢出时按 `chunk_limit` 严格分片发送、逐片持久化进度并维持取消语义，防止已发送前缀重复投递。
- **日志与持久化记忆脱敏、防符号链接绕过及斜杠命令归一化（WB-08/WB-09/WB-10）**：`agy.py`、`codex.py`、`dsh.py`、`grok.py`、`pig.py`、`main.py`、`message_flow.py`、`outbound_artifacts.py`、`outbox.py` 与 `memory.py` 统一脱敏审计 prompt、路径日志、异常消息与持久化 `artifacts`；`security.py` 的 `_sanitize_prompt_at_paths` 在 `realpath` 解析后校验 `st_nlink > 1`；`memory_store.py` 与 `deploy/memory-snapshot.py` 将快照改为在 `0700` 私有临时目录内执行 `VACUUM INTO` 并清理，`archive_media` 改用 `O_NOFOLLOW`；`message_flow.py` 使用 `text.lstrip().startswith("/")` 防止前导空格绕过 `/stop` 等控制指令。

## [1.26.2] - 2026-12-26

### Security & Fixed

- **敏感凭据扫描与四端 CLI 输出脱敏加固**：`wechatbridge/security.py`、`wechatbridge/codex.py`、`wechatbridge/grok.py`、`wechatbridge/dsh.py`、`wechatbridge/pig.py` 新增扫描 `CODEX_API_KEY`、`XAI_API_KEY` 与 `.ilink_state.json` `bot_token`，支持对 `auth.json`/`.credentials.yaml`/`prefs.json`/`.ilink_state.json` 做结构化凭据字段提取；将非机密人设/`AGENTS`/`GEMINI` 文档移出内容子串黑名单（同时保留路径拦截）；对 `codex`/`grok`/`dsh`/`pig` 展示输出统一应用 `redact_sensitive_text`。
- **持久记忆 SQLite 事务原子性与重索引线程连接回收**：`wechatbridge/memory.py`、`wechatbridge/memory_store.py`、`wechatbridge/memory_vector.py` 将媒体归档与 dhash 计算前置到单一 `BEGIN IMMEDIATE` 事务内原子写入 `turns`/`media`/`turn_media`；孤儿媒体清理改在 `BEGIN IMMEDIATE` 内条件删库后再 unlink 磁盘文件；重索引工作线程在 `finally` 中可靠关闭并反注册线程本地连接。
- **会话鉴权提升安全校验**：`wechatbridge/codex.py` 与 `wechatbridge/grok.py` 的 `_promote_session_auth` 在覆盖宿主 `auth.json` 前严格校验 JSON 字典结构与凭据字段，拒绝损坏或非凭据内容。
- **iLink 协议规范化、媒体下载防护与优雅停机**：`wechatbridge/ilink.py` 与 `wechatbridge/main.py` 在 `poll_qrcode_status` 和 `ILinkState.load` 中统一规范化 `baseurl`（缺失回退 `ILINK_BASE`、去除尾部斜杠、强制 `https://`）；`download_and_decrypt_media` 显式发送 `Accept-Encoding: identity`、拒绝压缩响应并施加单调时钟总超时；安全持久化 `get_updates_buf` 并捕获 `SIGTERM` 在退出前排空 `_inbox`。
- **子进程组级无条件回收**：`wechatbridge/proc.py`、`wechatbridge/codex.py`、`wechatbridge/grok.py`、`wechatbridge/dsh.py` 在子进程拉起时立即记录 `pgid`，并在 `finally` 中无条件终止整个进程组（覆盖重试与子命令路径），消除孤儿进程残留。
- **Outbox 多分段切片独立入队**：`wechatbridge/outbox.py` 与 `wechatbridge/main.py` 将未发送的多分段切片逐片独立入队，防止重新合并破坏 Markdown 代码围栏。
- **入站媒体落盘安全加固**：`wechatbridge/inbound_media.py` 启用落盘扩展名白名单校验，并使用 `O_NOFOLLOW | O_CREAT | O_EXCL` 与 `0600` 权限原子写入入站图片与文件。
- **记忆召回头部精确剥离**：`wechatbridge/memory.py` 仅剥离前导注入的召回上下文块，完整保留其后的用户正文。
- **Runner 输入约束与产物根目录白名单预过滤**：`wechatbridge/grok.py`、`wechatbridge/dsh.py`、`wechatbridge/codex.py`、`wechatbridge/outbound_artifacts.py`、`wechatbridge/runner_common.py` 将 `grok` 人设上限约束为 8000 字符、拒绝空 prompt 与超长 argv（含 `--rules`）；在 `codex`/`grok`/`dsh` 产物解析前按 `allowed_roots` 预过滤，并在 `run_grok`（主路径及 `--continue` 重试路径）与 `run_dsh` 中加载并校验 `prefs.add_dirs`（上限 `MAX_ADD_DIRS`）传入 `[session_dir] + validated_add_dirs`。
- **出站媒体配文防重发与 `TOKEN_INVALID` 延迟容错**：`wechatbridge/main.py` 与 `wechatbridge/outbox.py` 在配文遇 `TOKEN_INVALID` 时立即短路 `send_media` 并将未发配文持久化至 outbox，避免重试/flush 时重复发送配文，且延迟入队时不再发送误导性失败提示。
- **部署备份脚本与配置加载回退加固**：`deploy/hive-pull-memory-backup.sh` 禁止无 `WECHATBRIDGE_BACKUP_ROOT`/`HOME` 时回退至 `/tmp`、设置 `umask 077`、规范化 `BACKUP_ROOT` 为绝对路径且禁止符号链接、为演练临时目录注册 `EXIT/INT/TERM/HUP` 清理；`deploy/update.sh` 为目标用户注入 `~/.local/bin` 至 `PATH` 并以目标用户预检 `pipx`；`deploy/wechatbridge@.service`、`deploy/user/wechatbridge@.service` 与 `wechatbridge/config.py` 统一先加载共享 `.env` 再由 `%i.env` 覆盖。

## [1.26.1] - 2026-12-26

### Changed

- **酒馆 RP 单轮 ~500 字快节奏篇幅硬约束与彻底移除每轮状态栏输出**：
  - `wechatbridge/tavern_rp.py` & `wechatbridge/tavern_bridge_cli.mjs`：两端 `WECHAT_RP_LAYOUT_GUIDE` 逐字节同步升级为最高优先级硬约束，将单轮剧情正文严格控制在 `500 字左右（400~600 字）`（明确覆盖预设、世界书或角色卡中的 `1000 字以上` 字数要求），聚焦当前动作与即时反应并停在玩家决策点；明确声明禁止输出 `<status>...</status>`、`<status_bar>...</status_bar>` 或任何状态栏块，仅保留剧情正文与末尾 `<options>` 3 个简短可选行动。
  - `wechatbridge/tavern_bridge_cli.mjs`：`formatWeChatTurnMessages`（`post-turn`、`commit-direct-turn`、`/last`）彻底移除所有状态栏区块渲染（不再输出自定义 `📋 **状态速览**`、MVU `**实时状态**` 或基础 `statsSnapshot`），每轮仅输出楼层头 + 剧情正文（含开启时的思考/摘要）+ `**可选行动**`；正文清洗新增 `stripStatusBlocksForWeChat` 与自底向上 `stripHtmlStatusWidgets`，完整静默剥除闭合/跨变体闭合 `<status>...</status_bar>`、尾部截断未闭合 `<status>...`、裸露扩展管道块 `{*_info|...}` 及嵌套 HTML 状态卡片（零误杀外层正文容器与围栏代码块）；直连 `assembleDirectMessages` 同步在开场白与历史楼层拼装时静默剥离状态块以切断 few-shot 惯性，后台 `commitDirectTurn` 的 `applyMvuUpdates` 变量更新与显式 `/state` 查询无损保留。
  - `tests/test_tavern_rp.py` & `tests/test_rp_direct.py`：同步更新旧状态栏断言至无状态栏新契约，并补齐 `WECHAT_RP_LAYOUT_GUIDE` 500 字约束、跨变体/未闭合/嵌套 HTML 状态块防漏防误杀、直连开场白/历史状态剥离及后台 MVU 保留专项单测。

## [1.26.0] - 2026-12-26

### Added

- **酒馆 RP 多步撤回 `/rollback [N]` 与无损原话/改词重刷 `/retry [新内容]`（别名 `/reroll`）**：
  - `wechatbridge/tavern_bridge_cli.mjs`：原生接管 `/rollback [N]`（支持 `1`~`50` 正整数步数校验、`N > turns.length` 防手滑清空保护、末楼 MVU `statData`/`statsSnapshot`/`latestOptions` 精确回退、撤至 `#0` 楼重跑世界书与开场白 `[initvar]`，并自动剥离 `1\n【已选行动】...` 包装展示原输入参考）；新增 `prepare-retry` 与 `restore-retry-turn` 协议命令（支持 `RP_DISABLED`/`NO_ACTIVE_CARD`/`NO_TURN_TO_RETRY`/`EMPTY_LAST_INPUT` 前置校验、快捷数字行动解包、字节级无损楼层写回及切卡/切槽/并发楼层变更 `STALE_RESTORE` 防串卡保护）；`assemble-direct-messages` 与 `commit-direct-turn` 补齐 `expectedTurnCount` 与 `expectedCardId` 并发一致性校验。
  - `wechatbridge/tavern_rp.py` & `wechatbridge/slash_meta.py` & `wechatbridge/message_flow.py` & `wechatbridge/rp_direct.py`：新增 `/retry [新内容]`（别名 `/reroll`）闭环，运行于 `_serial_worker` / `_active_run` 执行槽位以原生支持 `/stop` 即时中断与多气泡严格保序；`prepare-retry` 与 `restore-retry-turn` 全程采用独立任务 + 循环 `asyncio.shield` 防二次取消撕裂，在 LLM 报错、`EMPTY_REPLY` 或 `/stop` 取消时 100% 自动无损恢复原楼层；`agy` 引擎内置前置 + 还原后双重 `is_dangerous` 高危指令安全门控，非 RP 模式下安全拦截 `/retry`。

### Fixed

- **酒馆 RP 选项 emoji 前置数字序号重复清洗修复**：
  - `wechatbridge/tavern_bridge_cli.mjs`：`parseRawOptionLine` 与 `sanitizeWeChatOptionEntry` 支持识别并剥离「emoji 在数字序号之前」前缀（如 `😏 1. [先探储油间]：...`），保留前导 emoji 与动作标签，消除微信渲染卡片中 `1. 😏 1.` 重复序号。
  - `tests/test_tavern_rp.py` & `tests/test_rp_direct.py`：补齐单步/多步 `/rollback`、`/retry` 原话解包与改词重刷、报错与 `/stop` 取消无损恢复、跨卡 `STALE_RESTORE`/`STALE_TURN`、`agy` 危险指令门控及 `😏 1.` 选项清洗回归单测。

## [1.25.1] - 2026-12-25

### Fixed

- **酒馆 RP 选项提取、标签清洗与状态栏优先源修复**：
  - `wechatbridge/tavern_bridge_cli.mjs`：新增统一选项提取与清洗管线（`extractWeChatOptions`、`extractXmlOptionItemsFromText`、`parseRawOptionLine`、`sanitizeWeChatOptionEntry`），支持无数字前缀、带前导 emoji 与 `[标签]：` / `【标签】` 的 `<option>...</option>` 列表，彻底剥离裸露的 `<option>`/`</option>` 标签、重复序号与多余外层括号，统一接入 `buildWeChatOptionsBlock`、`commitDirectTurn`、`resetShared`、`assembleDirectMessages` 与 `pre-turn` 快捷数字展开闭环；`extractCustomStatusBlocksFromTurn` 优先从干净的 `narrative` 提取 `{basic_info|...}` 管道状态块，避免被角色卡正则生成的 HTML `<div>` 装饰卡片覆盖，并在 `sanitizeStatusFieldText` 中解码常见 HTML 实体。
  - `tests/test_tavern_rp.py` & `tests/test_rp_direct.py`：补齐带序号 `<option>`、无编号带 emoji `<option>`、直连提交与数字快捷回复展开、以及 `displayNarrative` 含 HTML 装饰卡片时的状态栏优先源回归测试。

## [1.25.0] - 2026-12-25

### Added

- **酒馆 RP 通用无头 `SPreset` 运行时（支持 `Meowssiah` 小猫之神等复杂改包预设）**：
  - `wechatbridge/tavern_bridge_cli.mjs`：导入带 `extensions.SPreset` 的预设时自动校验并持久化至 `<dataDir>/spreset/<id>.json`（`0600` 权限、路径穿越防御、8MB 上限）；新增安全隔离的 `node:vm` 无头运行器（全沙箱 Realm 构造、零宿主原型泄露、5s 同步/异步双超时、2MB 输出上限）；`assemble-direct-messages` 接入 `RegexBinding` / `ToolBindings` / `ChatSquash` / `FinalRequestProcessing` 产出完整 `requestPayload`；`commit-direct-turn` 接入 `toolCallFormatter`（自动提升 `function.arguments` 并支持异常透传回退）与 `OutputPreprocessing`，剥离 `<think_nya>`/`<report_nya>`/`<game>` 并过滤前端 HTML 折叠栏正则，纯思考无正文直接拒收返回 `EMPTY_REPLY`。
  - `wechatbridge/rp_direct.py`：OpenAI 直连通道支持完整透传 `requestPayload`（含 `tools`/`tool_choice`/`toolConfig`/`stop` 与历史 `tool_calls`/`role:"tool"`/`thoughtSignature`/`extra_content`，不补回被删除的 `reasoning_effort`），新增 `toolConfig` HTTP 400 自动降级重试（与 `reasoning_effort` 降级共存且各最多 1 次）；`parse_openai_response` 支持 `content=None` 且 `tool_calls` 非空不误报空回复。
  - `wechatbridge/tavern_rp.py` & `tests/test_rp_direct.py`：导入含 `SPreset` 的预设时展示加载提示；补齐 `SPreset` 导入、路径穿越防御、FRP 请求改包、`toolConfig` 400 降级、`tool_calls` 解包与无 HTML 折叠栏、普通预设零回归等完整单测。

## [1.24.0] - 2026-12-25

### Added

- **酒馆 RP 直连引擎（Gemini 官方 REST + 通用 OpenAI 兼容 / `magpie`）**：
  - `wechatbridge/rp_direct.py`：新增纯 Python `httpx` 直连传输层，支持 Gemini 官方 REST（`x-goog-api-key` 请求头、4 项标准 `BLOCK_NONE` 安全阈值、Gemini 2.5 `thinkingBudget` 与 Gemini 3 `thinkingLevel` 适配、`thinkingBudget` 自动抬升 `maxOutputTokens`、`part.thought` 思考分离、禁止 `contents` 以 `model` 结尾、429/5xx 指数退避重试）与通用 OpenAI 兼容 / `magpie` 端点（URL 智能规范化、本机回环禁用代理环境变量、`reasoning_effort` 400 自动降级、`reasoning_content` 提取）。
  - `wechatbridge/tavern_bridge_cli.mjs`：新增 `assemble-direct-messages` 与 `commit-direct-turn` 本地协议命令（复用 `Tavern-In-AGY` 核心完成预设 `prompt_order`、`@D` 深度插槽、QuickJS EJS、世界书扫描、数字选项展开、MVU 状态更新、StoryLog 落盘与微信多气泡渲染），并内置 `STALE_TURN` 一致性防跨卡污染校验与 16MB `stdin` 上限保护。
  - `wechatbridge/prefs.py` & `wechatbridge/tavern_rp.py` & `wechatbridge/main.py` & `wechatbridge/slash_meta.py` & `wechatbridge/message_flow.py`：新增 `/rp engine|model|thinking|api (status|url|key|model|effort|test)` 指令与多引擎独立配置槽位（支持环境变量回退且不固化至磁盘）、非 `agy` 日常后端独立运行直连 RP、`prefs.json` 强制 `0600` 权限、日志与 `ref_index` 全链路脱敏 `/rp api key`。

## [1.23.5] - 2026-12-25

### Changed

- **酒馆 RP 精简状态速览、`/state` 完整状态栏与快捷数字选项**：
  - `tavern_bridge_cli.mjs` 新增 `parseCustomStatusToMarkdown(rawBlocks, { compact = true })`：默认用于 `post-turn` 与 `/last` 的附卡渲染为 `📋 **状态速览**`，时间/地点合并单行胶囊，近况/关键持有/契约自动剥除冗长括号并压短截断，默认隐藏 `body_status` 与 `skill_info`，有隐藏或精简内容时底部提示 `> 发送 \`/state\` 查看完整状态`。
  - `slash()` 拦截 `/state`：最新楼层含 `<status>` 时输出 `📋 **完整状态栏**`（保留完整身体状态、技能、装备、契约与括号说明，同时附带 MVU 或基础状态），无 `<status>` 时透传上游 `/state`。
  - `WECHAT_RP_LAYOUT_GUIDE`（Python 与 Node 逐字同步）新增 `<status>` 精炼约束与末尾 `<options>...</options>` 3 项行动引导（`1. [标签]：具体行动`，每条 ≤ 28 字）；`formatWeChatTurnMessages` 从正文剥离 `<options>` 块不重复展示，附卡通过 `buildWeChatOptionsBlock` 渲染为 `**可选行动**（回复数字或直接输入）`（支持无冒号标签兜底清洗与本地提取回退）。
  - `pre-turn` 返回对齐上游 `Tavern-In-AGY` `story-input.ts` 的 `latestOptions`，`tavern_rp.py` 在 `wrap_rp_prompt` 追加排版提示前通过 `_resolve_selected_action` 展开 `1`/`选2`/`第3个` 等快捷回复为 `【已选行动】`，自由输入与越界数字不受影响。

## [1.23.4] - 2026-12-25

### Fixed

- **酒馆 RP 并发锁、多气泡保序与 Markdown/状态栏解析加固**：
  - `tavern_rp.py` 与 `agy.py`：`_acquire_file_lock` 改为非阻塞轮询 + 超时与取消事件保护，`ensure_tavern_runtime_async` 卸载锁等待出事件循环，`call_tavern` 拿锁期间被取消时严格释放 `flock` 不泄漏；`/last` 响应清洗 `file:///` 链接；`rp_notices` 与正文合并超 `message_chunk_chars`（2000 字）时自动拆为独立前置气泡；内联媒体预算超限新会话重试时刷新 `fresh_cmd` 中的 `layoutGuide`；`/rp off` 成功卡片对齐 Style-B 样式。
  - `message_flow.py`：新增 `_send_bubbles_in_order`，多气泡顺序发送中途任一气泡失败时停止直发并将剩余气泡按原序写入持久化 `outbox`，保证重放顺序严格不乱序。
  - `tavern_bridge_cli.mjs`：全面加固 Markdown 围栏（支持 `~~~` 围栏与行内三反引号保护，`quoteLines` 不再吞掉行内反引号文本）、CommonMark 中文标点紧贴 `**`/`*` 自动补空、`<status>` 解析（`basic_info` 空槽位不左移、嵌套花括号平衡提取、保留 `<`/`>` 比较符、管道与非管道混写、未闭合尾部兜底、绝不从 `<thinking>` 草稿泄露状态栏且尊重显式 `includeStats: false`）、`enhanceNarrativeBreathing`（孤立 `*`/`**` 不反相劈断、保护 `_`/`__` 与词内下划线、支持 `「...」` 直角引号）、`splitPrimaryBubblesByScene`（首行 `---` 不孤立楼层头 + 单幕超 1900 字二级段落/句末降级拆分），以及 `raw`/`summary` 输出模式下 `pre-turn` 返回空 `layoutGuide`。

## [1.23.3] - 2026-12-25

### Changed

- **酒馆 RP 方案 A（轻小说/剧本分层风）排版与单气泡篇幅控制**：
  - 升级 `WECHAT_RP_LAYOUT_GUIDE`（`wechatbridge/tavern_rp.py` 与 `wechatbridge/tavern_bridge_cli.mjs` 逐字同步）：明确单轮正文篇幅控制在 1200~1800 字以装入微信 2000 字单气泡；引入 ``▸ `时间 · 地点` `` 切镜胶囊、短段黑字主线（≤ 4 行/~120 字）+ 独立对话 + 适度 `**加粗**`/`*斜体*`/`` `胶囊` ``、`> ` 灰字降噪层与 `---` 分幕线，附 5 行微型示范，继续禁用 `#` 标题/表格/HTML/引用内代码块并保留原卡文风与 `<status>`。
  - `tavern_bridge_cli.mjs` 新增确定性呼吸感拆段 `enhanceNarrativeBreathing`：保护围栏代码块、`> ` 引用块、列表行、分隔线与 ≤180 字短段不动；对 >180 字且含完整中文引号台词的普通段落，在台词边界与句末安全插入空行，并跟踪粗体/斜体/删除线与行内反引号状态避免撕裂行内 Markdown，内置去空白恒等校验确保 100% 无损。
  - `tavern_bridge_cli.mjs` 新增 `splitPrimaryBubblesByScene`：在 `formatWeChatTurnMessages` 中，正文超过 1900 字符且代码块外存在 `---` 分幕线时，优先按幕合并拆分至多个 ≤1900 字符气泡；≤1900 字符仍保持单一正文气泡 + 独立状态栏/选项附卡气泡。

## [1.23.2] - 2026-12-25

### Changed

- **酒馆 RP 自定义状态栏卡片解析与多气泡拆分**：
  - `tavern_bridge_cli.mjs` 在正文净化前提取角色卡自定义的 `<status>` / `<status_bar>` 块，解析 `{key|v1|v2|...}` 管道字段与非管道文本为微信安全的 `📋 **状态栏**` 卡片（过滤图片 URL 占位与“无/无异状/完好无异感”等噪音，零 `#` 标题、零表格、零裸 HTML），并从剧情正文中干净剥离。
  - 新增 `formatWeChatTurnMessages`，`post-turn` 与 `/last` 保持 `formattedText`/`replyText` 向后兼容的同时输出 `formattedMessages` 数组，将剧情正文与状态栏/可选行动/本轮摘要拆分为独立气泡；`RunResult` 新增 `extra_texts`（保留 2 元解包兼容），`agy.py`、`tavern_rp.py` 与 `message_flow.py` 全链路按序发送独立附卡气泡（非 RP 模式零影响）。
  - `pre-turn` 与 `agy.py` 在 RP 回合向模型注入轻量微信 Markdown 排版引导（适度使用加粗、斜体、引用与分隔线，禁用 `#` 标题与表格，保留原角色卡文风与 `<status>` 格式）。

## [1.23.1] - 2026-12-25

### Changed

- **酒馆 RP 微信原生 Markdown 排版升级**：
  - 剧情楼层（`post-turn`）与 `/last` 统一接入微信 Markdown 渲染器（`formatWeChatTurnOutput`）：以 `✦ **角色名** · \`#楼层\`` 为楼层头，保护围栏代码块并将 `<b>`/`<i>`/`<s>`/`<code>` 等 HTML 强调标签转换为 Markdown，逐行闭合行内样式防 2000 字符分片炸版，降级裸 `#` 标题为粗体；思考过程与本轮摘要以独立引用块呈现（自动剥离引用内围栏代码块），MVU 实时状态与可选行动采用 `---` 分隔的紧凑列表（零 Markdown 表格、零裸 HTML），完整保留 `imBridge.outputFormat` 开关。
  - 酒馆斜杠命令与媒体导入回复全面对齐 Style-B 卡片规范（`⚪/🟢/🟡/🔴 **标题**`、反引号高亮命令与状态标签、角色卡开场白预览独立引用块与 HTML→MD 转换），并剔除 `/ping` 与 `/format` 中遗留的 AGY/Discord 提示文案。

### Fixed

- **Python 3.10 测试兼容**：`tests/test_tavern_rp.py` 对 `tomllib` 增加 `ModuleNotFoundError` 降级校验，修复 Python 3.10 环境下 CI 单测导入失败问题。

## [1.23.0] - 2026-12-25

### Added

- **Tavern-In-AGY 酒馆角色扮演（RP）模式集成（仅 `agy` 引擎）**：
  - 新增本地零模型调用管理桥 `wechatbridge/tavern_rp.py` 与 `wechatbridge/tavern_bridge_cli.mjs`（随 wheel `package-data` 一并打包），通过浅层符号链接挂载 `tavern-in-agy` 插件运行时并屏蔽 `sidecars/`，默认关闭且对非 RP 用户零回归。
  - 新增 `/rp [on|off|status]` 开关与 15 个零 Token 酒馆管理斜杠命令（`/cards`、`/card`、`/slots`、`/slot`、`/presets`、`/preset`、`/lorebooks`、`/lorebook`、`/regex`、`/mvu`、`/state`、`/last`、`/rollback`、`/format`、`/ping`），支持微信直接发送 PNG/JSON 角色卡及 SillyTavern 预设、世界书、正则脚本自动识别导入（PNG ≤ 10MB、JSON ≤ 5MB）。
  - 全链路状态隔离：RP 模式下彻底隔离日常持久记忆（`prompting` / `memory_recall` / `memory` / `postrun` / `/recall` / `/memory`）与全局引用索引（`ref_index`），拦截不适用于 RP 的 `/agent`、`/planning`、`/persona` 并精简 `/help`；切换模式或引擎时自动清理挂起的危险确认槽 `pending_confirm` 及残留 `rp_mode`，退出 RP 自动还原租约配置。
  - 运行时与安全加固：`run_agy` 仅在 `RunStatus.OK` 时执行 `finalize_rp_turn` 并保留配额降级/新会话重试提示、清空 RP 回合 `artifacts`、无新楼层时不透传原始 stdout、脱敏 RP 审计日志并注入 `NODE_OPTIONS=--max-old-space-size=192`；`call_tavern` 支持跨进程文件锁、自动绕过 `mise`/`nvm` shim 直连真实 `node` 二进制、抗 `console.log` stdout 污染及 `telegram.apiBaseUrl` 隔离；单条/批量 RP 媒体导入统一 `in_reply_phase` 防重放与带附言续发语义。

## [1.22.7] - 2026-12-20

### Fixed

- **配额耗尽卡与自动回退通知净化**：`formatting.format_cli_error` 的配额卡统一经 `sanitize_optional_model_label` 净化模型名，`agy` 的两处自动切回默认模型通知也使用净化后的标签，防止非法模型名、路径、凭据、反引号与换行伪造内容回显；空模型、纯 ASCII 空格及类型收敛后为空的模型仍保留账号级配额卡文案，不显示“默认（未指定）”。
- **`/model` 回显净化**：`agy`、`grok`、`codex` 的模型切换成功卡与未知参数错误卡，以及 `pig` 的“模型不可用”错误卡统一经 `format_model_label` 净化；合法模型名与合法未知参数仍原样展示，模型匹配和偏好保存语义不变。
- **`/models` 列表卡净化**：`codex`、`agy`、`grok` 的可解析模型列表逐项经 `format_model_label` 安全展示，阻断活凭据泄漏与反引号、换行伪造卡片；`agy`、`grok` 非标准成功输出不再回显原始 stdout，改为返回固定提示卡（提示在服务器运行对应 `models` 命令），空输出（`RunStatus.EMPTY`）与失败错误卡原样返回，原始模型解析与 `/model` 匹配语义不变。
- **可选模型标签抽离**：`prefs.sanitize_optional_model_label` 独立保留空模型语义，`format_model_label` 仍提供既有默认展示；配额卡不再依赖“默认（未指定）”哨兵文案，并明确记录非空模型脱敏可能涉及尽力而为的会话凭据扫描与会话目录解析 I/O（首次访问可能初始化工作区目录/标记）。

## [1.22.6] - 2026-12-20

### Fixed

- **模型标签安全展示**：`prefs.format_model_label` 对**已保存模型标签**执行严格 ASCII 白名单（`[A-Za-z0-9@._:/+-]`）净化，覆盖 `/status`、无参 `/model` 查询以及 `/planning` 与 `/backend` 的当前模型展示；非字符串输入仍复用偏好类型收敛；含任何非白名单字符（反引号、换行/制表符、U+2800/U+034F 等不可见字符、全角形近字符、反斜杠）、服务端绝对路径、超过 128 字符或命中敏感信息脱敏（`redact_sensitive_text` 现传入 `session_dir`）的模型名统一显示为“未知（无效模型名）”，防止伪造状态行与凭据、路径回显；合法模型名（含 `@cf/...` 等提供商命名空间与 `/`、`:`、`.`、`@`、`-`、`+`）及空值/纯空格值的默认模型展示保持不变。`/model <未知参数>` 错误卡片原文回显不在本版修复范围内，将与配额卡一并后续处理。

## [1.22.5] - 2026-12-20

### Added

- **跨平台文件身份原语模块 `wechatbridge/file_identity.py`**：抽象零业务依赖的标准库原语（`stat_identity`、`stat_change_sig`、`is_symlink_or_reparse`、`entry_identity`、`dir_identity_matches`、`sha256_file_chunked`），统一 POSIX 与 Windows 零身份/重解析点处理；`security._stat_sig` 与 `inbound_media` 全面收口复用（保留 `_stat_sig` 与 `_sha256_file_chunked` 兼容门面），并修复 `inbound_media.download_and_save_video` 中 `videos_stat` 在 Windows 零身份下的对称归 `None` 处理。

### Fixed

- **存量 `prefs.json` 遗留 `effort` 展示与清理**：`/status` 状态面板在活跃 `prefs.effort` 非空时新增 `- 推理档位: \`...\`` 展示（为空时输出保持不变）；`agy` 后端 `/model` 显式切换任意模型（含 `-xhigh` 后缀、裸家族名、无后缀未知模型及前缀匹配）时主动清空遗留 `effort=""`，消除无效 WARNING 与意外后缀拼接；同时保护 `codex` / `grok` / `pig` 的独立推理档位语义（`parse_model_effort` 保持 3 档严格匹配并防裸后缀误拆，不误伤 `gpt-5.1-codex-max` 等模型名）。

## [1.22.4] - 2026-12-16

### Fixed

- **Grok 会话产物扫描中止日志**：`_scan_grok_session_artifacts` 命中上限（>2000 文件 / >200 目录 / >2 秒）中止时原先静默返回空列表，导致该轮产物被跳过完全不可追踪；现于返回前发射一条脱敏 `WARNING` 日志，含限制类型、阈值与实测计数（路径经 `_log_safe` 清洗，绝不带文件名），同时覆盖 POSIX fd 锚定遍历与非 POSIX `os.walk` 回退两条路径；返回值与扫描语义不变。

## [1.22.3] - 2026-12-15

### Fixed

- **outbox 取消安全**：逐条持久化已发送/跳过项，取消时等待在途发送的真实结果，避免下次冲刷重复补发已送达内容；多次取消交错下仍等待当前条目真实结果（后续取消经 uncancel 吸收），落盘后重抛首个取消，媒体失效跳过通知同样纳入取消安全等待。
- **取消轮次记忆与 dedup**：取消的半成品轮次不进入持久记忆；同一 dedup key 的历史空回复可由后续真实回复补齐，保持非空回复幂等。
- **重登录排空**：将永不自行结束的串行 worker 排除出 90 秒消息排空等待，单独取消并回收，避免空闲重登录无谓卡住；worker 自身异常仅记录日志，不再跳过连接关闭。
- **agy 预算重试短路**：配额回退或流式重试轮命中内联媒体预算时，回收相关进程组并仅新开会话重试一次，不将非空 stdout 误当成功；配额回退命中预算时，新会话重试剥离 --model/--effort 以默认模型运行（耗尽配额的 Claude 模型正是超限模型），成功才按既有回退语义清理 prefs 并叠加「已自动切换至默认模型」通知，失败不清理；流式重试轮的预算短路仅在重试进程非零退出时触发（rc==0 的真实回答不因 stderr 碰巧匹配而丢弃）。
- **媒体下载/上传安全**：显式禁止跟随并拒绝 CDN 重定向；校验上传 URL 白名单，非法完整地址仅可回退到合法构造地址，否则拒绝发送。
- **视频错误卡脱敏**：网络/处理失败卡片不再透传异常类型、路径或其它异常细节。
- **@路径校验**：拒绝 `@file://host/...`、解码后 NUL 与残留双编码路径，保留允许根内的本地绝对 file URI；file: 前缀大小写不敏感匹配（`@FILE:` 同样走允许根与敏感内容校验）。
- **persona 安全写入**：agy / grok / codex 写入及默认人格复制改用私有原子文件，拒绝符号链接、硬链接和非普通目标；POSIX 固定父目录（裸文件名固定到当前目录，Windows 追加 O_BINARY），无目录描述符能力的平台安全校验后按路径原子替换。

### Changed

- **AGENTS 安全不变量**：明确可信小圈子边界、双 HOME 凭据扫描、允许根与 CDN 校验、日志/记忆脱敏、persona 链接防护及出站产物发送前的已知窄 TOCTOU 窗口。

## [1.22.2] - 2026-12-15

### Added

- **agy 内联媒体预算超限自动新会话重试一次**：续聊命中 agy 1.5.31 两种真实报错措辞（`request inline media budget exceeded` 与 `exceeds remaining inline media budget (cap <数字>)`；Go 模板串 `(cap %d)` 不匹配）且进程非零退出时触发——即使首轮 stdout 非空也触发，仅检查清洗后的 stderr；`first=True` 不重试。触发后先以 `terminate_process(graceful=False, pgid=首轮pid)` 回收首轮进程组并置 `process=None`，再仅清除 `.initialized.agy`（旧会话历史、附件、`prefs.json`、planning mode 与其它后端 `.initialized.<backend>` 标记全部保留，不调用 `_cmd_clear`、不动 `rec.epoch_boundary`），随后以在追加 `-c` 之前构造的 `fresh_cmd`（不含 `-c`，保留 `--model/--effort/--mode/--add-dir` 与原始 prompt/附件 @路径）新开会话重试一次：重试成功（rc==0 且 cleaned 非空）无条件 `mark_initialized`、`continued=False`，从显式链接 + 重试后 fallback 扫描提取产物，并前置不超过 90 字节的「已开启新会话」通知（旧对话媒体超限，旧上下文未继承）；重试失败（即便 stdout 非空也不当成功、不循环）按 `r_stderr_text or first_stderr` 归类（本措辞归 `PAYLOAD_TOO_LARGE`）并在错误文本前加同一新会话通知；重试超时以 `graceful=True` 回收重试进程并返回超时卡片（同样前置通知），取消以 `graceful=False` 回收后重抛；重试 EMPTY 保持不标记、不循环。`formatting._PAYLOAD_SIZE_RE` 同步覆盖两种措辞，普通 HTTP 413/payload too large 行为不变。

## [1.22.1] - 2026-12-10

### Added

- **免 `root` / 免 `sudo` 用户级 `systemd --user` 部署与自适应升级**：
  - 新增 `deploy/user/wechatbridge.service`、`deploy/user/wechatbridge@.service`、`deploy/user/wechatbridge-memory-snapshot.service` 与 `deploy/user/wechatbridge-memory-snapshot.timer` 用户级单元模板（去除系统级专用 `User=` 与 `network-online.target`，使用 `WantedBy=default.target` / `timers.target`，保留 `450M`/`512M` 内存限额）；原有 `deploy/*.service` 保留用于系统级多用户隔离部署。
  - `deploy/update.sh` 支持普通用户直接 `bash deploy/update.sh` 免 `sudo` 升级并新增 `--user` / `--system` 参数：新增 `TARGET_USER` / `WECHATBRIDGE_SERVICE` 白名单校验并以 `pwd` / `getent` 替代 `eval` 主目录解析；非 root 执行时自动补齐 `XDG_RUNTIME_DIR`、统一过滤裸模板 `*@.service`、快照/备份单元与 `not-found` 失效单元，命中用户级服务或指定 `--user` 时全程零 `sudo` 重启并输出 `journalctl --user` 指引；兼容 `curl ... | bash -s -- --system` 管道交互终端判定，无免密 `sudo` 且不可交互时按实际用户级/系统级模式输出对应手动重启指引并以退出码 `0` 正常结束。
  - `wechatbridge/update_check.py` 新增 `_is_user_systemd_service()` 检测（精确识别 `/user.slice/` 下的非 `user@` 叶子 `.service` 避免误命中前台 `.scope` 会话，或回退扫描非 root 用户安装的有效用户级主服务单元），用户级服务下推送 `pipx upgrade wechatbridge-cli && systemctl --user restart wechatbridge` 升级通知。

### Changed

- **记忆拉取备份脚本默认路径去 `root` 化**：`deploy/hive-pull-memory-backup.sh` 默认 `SNAPSHOT_SCRIPT` 与 `BACKUP_ROOT` 调整为普通用户友好的 `deploy/memory-snapshot.py`（相对远端 `$HOME`）与 `${HOME:-/tmp}/wechatbridge-backups`（保留 `WECHATBRIDGE_SNAPSHOT_SCRIPT` 与 `WECHATBRIDGE_BACKUP_ROOT` 环境变量覆盖）。
- **双语 README 与贡献指南更新**：`README.md`、`README.zh-CN.md` 与 `CONTRIBUTING.md` 优先给出免 `root` / 免 `sudo` 的 `systemd --user` 自启与升级指南，同时保留 `/etc/systemd/system/` 多用户隔离方案。

## [1.22.0] - 2026-12-09

### Added

- **原生视频理解支持（对齐微信官方 iLink 协议，@tencent-weixin/openclaw-weixin 2.4.10）**：
  - 入站 `video_item`（`item_type == 5`）不再归入不支持类型：解析 `video_item.media` 与 `video_size` / `play_length`，引用摘要支持 `[视频]`，`main._inspect_inbound_msg` 将视频纳入 `has_content` / 媒体识别。
  - 流式 CDN 下载 + 流式 AES-128-ECB 解密落盘：`ILinkClient.download_and_decrypt_media_to_path` 分块拉取密文、增量解密写入 `.part` 临时文件并同步计算 SHA-256，内存占用 O(1)（100 MiB 视频不再整份进内存）；严格复用 URL 白名单（`_is_allowed_media_url`）、密文/明文双重体积上限与可配置超时，任何失败均原子清理临时文件并抛出区分体积超限（`ValueError`）与下载/解密失败（`RuntimeError`）的清晰异常。
  - `inbound_media.download_and_save_video` 落盘至 `session_dir/videos/<uuid>.<ext>`（按魔数识别 mp4/mov/webm/mkv，默认 `.mp4`）；`prepare_media_validation("video")` 强制要求非空 `aes_key`（缺失直接拒收，绝不回退明文下载）且存在 `encrypt_query_param` 或 `full_url`；入站 `video_size`（密文字节数）超过上限时下载前快速拒绝（留 16 B PKCS#7 余量）。
  - 后端能力门控（不支持则不下载视频）：仅 `agy` 后端原生支持视频理解；`codex` / `grok` / `dsh` / `pig` 直接回提示卡片（引导 `/backend agy`）；`agy` 显式配置了名称以 `claude` 开头的模型（大小写不敏感）时同样不下载并引导 `/model gemini-...`；`agy` + 默认模型或 Gemini 模型放行，流式下载后拼入 `@{save_path}` 与分析提示语（支持纯视频、视频+文字、视频+引用）。
  - 配置对齐官方上限：新增 `WECHATBRIDGE_MAX_INBOUND_VIDEO_BYTES`（默认 `104857600` = 100 MiB，对齐官方 `WEIXIN_MEDIA_MAX_BYTES`）与 `WECHATBRIDGE_INBOUND_VIDEO_TIMEOUT`（默认 `120.0` 秒）；`WECHATBRIDGE_MAX_INBOUND_BYTES`（20 MiB，图片/文档）保持不变。
  - 目录隔离与自动清理：`videos` 加入 `artifacts._SNAPSHOT_SKIP_DIR_NAMES`、`grok._GROK_SKIP_DIR_NAMES`（防 fallback 扫描误回传入站视频）与 `cleanup._SESSION_TEMP_REL_DIRS`（纳入 TTL 自动清理）；`security._sanitize_prompt_at_paths` 正常放行 `session_dir/videos/<uuid>.mp4`。
  - 不支持类型提示文案更新：去掉“暂不支持视频”，说明支持文字、图片、语音、文档文件和视频（仅限 agy + Gemini），仍不支持表情包/卡片消息；新增气泡标题登记至 `formatting._KNOWN_BRIDGE_BUBBLE_TITLES`。
## [1.21.2] - 2026-12-08

### Changed

- **更新扩展工具帮助示例词条**：将 `wechatbridge/agy.py`、`wechatbridge/codex.py` 与 `wechatbridge/grok.py` 中 `/mcp` 扩展工具说明的自然语言检索示例词条统一更新为 `router`。

## [1.21.1] - 2026-12-08

### Fixed

- **拆卸并发测试退出竞态修复**：修复 `tests/test_hardening.py` 中 `TestV1190MemoryWave3.test_teardown_waits_for_inflight_ingest` 在断言 `td.is_alive()` 前未 `join` 拆卸线程所导致的退出尾声偶发竞态。

## [1.21.0] - 2026-12-07

### Added

- **通用决策复核适配器（Google Decision 1 / Cloudflare Workers AI Clef / Jev / Magpie `/v1/systemone`）**：
  - `wechatbridge/config.py` 新增 `WECHATBRIDGE_RECALL_RERANK_PROVIDER`（`auto` / `gemini` / `systemone`，默认 `auto`，大小写不敏感，非法值打 `WARNING` 回退 `auto`）、`WECHATBRIDGE_RECALL_RERANK_BASE_URL`（默认空，无 key 时放行局域网 HTTP，并记录 `recall_rerank_base_url_configured`）与 `WECHATBRIDGE_RECALL_RERANK_API_KEY`（默认空），保持 `WECHATBRIDGE_RECALL_RERANK_MODEL=gemini-decision-1` 与 `WECHATBRIDGE_RECALL_RERANK_DECISION_THRESHOLD=0.5` 向后兼容。
  - `wechatbridge/security.py` 的 `_iter_live_magpie_keys()` 纳入 `WECHATBRIDGE_RECALL_RERANK_API_KEY`（配置与环境变量），确保 `redact_sensitive_text` 自动脱敏且绝不泄漏至 prompt / 日志 / 记忆库 / `ref_index`。
  - `wechatbridge/memory_embed.py` 扩展 `DecisionReranker(protocol="gemini-decisions" | "systemone")`：支持 System One / Clef / Jev 协议（基于 `urlsplit`/`urlunsplit` 操作 `path` 自动拼接 `/systemone` 或保留 `/systemone`、`/ai/run` 与 `/ai/run/...`；System One `noul` 问句去除 Gemini 专用 `criteria`；`/ai/run` 发送 `{"model", "input": {"state", "questions"}}`，其余发送 `{"model", "state", "questions"}`；非空 key 发送 `Authorization: Bearer` 且允许本地回环/无 key 局域网免 key；独立 `"systemone"` 连接池并由 `close_http_clients()` 统一关闭）、兼容单层 `result` 与嵌套 `result.result` 响应、`usage` 优先取解包体并回退外层/顶层（过滤 `bool` 与非有限值），以及异常脱敏静默退化 `{}`。
  - `get_reranker()` 支持 `auto`（显式配置了 `WECHATBRIDGE_RECALL_RERANK_BASE_URL` 时路由至 `systemone`，校验失败 fail-closed 返回 `None` 绝不回落 Gemini；未配置则走 `gemini`）、显式 `systemone` / `gemini`、`systemone` 分支 `_validate_api_base_url` 安全校验（允许 `https://`、回环或无 key 局域网 `http://`，拒绝 userinfo）及默认模型回退 `"clef"`（面向 Cloudflare，接 Magpie 建议显式设 `group/classifier`）；`openai-compatible` 向量 + `systemone` 复核无 `WECHATBRIDGE_GEMINI_API_KEY` 时复核与 `/recall status` 正常工作。
  - 同步更新双语 README 与 `deploy/wechatbridge.env.example`，补充新环境变量表及 3 种常见接入示例（含 Cloudflare `/ai/run` 与 Magpie 模型提示）。

## [1.20.0] - 2026-12-07

### Added

- **Gemini Decision 1 模糊区复核（`DecisionReranker`）**：新增基于 Gemini Decisions API（`POST /v1beta/decisions`）的 `DecisionReranker` 并设为默认复核实现，`WECHATBRIDGE_RECALL_RERANK_MODEL` 默认值升级为 `gemini-decision-1`（现有节点仅配置 `WECHATBRIDGE_RECALL_RERANK=on` 升级后自动切换，无需改 `.env`；显式设为 `gemini-flash-lite-latest` 仍自动走旧 `FlashLiteReranker` 保持 100% 向后兼容）。请求通过 `x-goog-api-key` 头鉴权并复用连接池，共享上下文经 `redact_sensitive_text` 脱敏且限制最多 6 条候选，问题映射为 `[A-Za-z0-9_-]{1,64}` 的 `noul` 映射项；新增 `WECHATBRIDGE_RECALL_RERANK_DECISION_THRESHOLD`（默认 `0.5`，校验有限值且落在 `[0.05, 0.95]`，越界打 warning 回退 `0.5`）；`_token_count_usage` 兜底兼容 `usage.total_input_tokens`；HTTP 错误或超时静默退化返回 `{}` 且日志仅记状态码或异常类名、零密钥泄漏。

### Fixed

- **正则回溯 ReDoS 防护**：收紧 `formatting.py` 中 `_FILE_URI_LINK_STRIP_FALLBACK_RE` 与 `_FILE_LINK_TARGET_FALLBACK_RE` 的文本字符类（`[^\[\]]+`），避免未闭合方括号输入触发二次回溯耗时。
- **会话兜底产物扫描上限与目录排除**：`artifacts._snapshot_regular_files` 扫描上限由 200 文件 / 50 目录提高至 2000 文件 / 200 目录，并跳过入站 `images/`、`files/` 目录避免消耗兜底配额。
- **图片内联流式读取降峰值**：`memory_embed._image_inline_data` 在 `O_NOFOLLOW` + `fstat` 体积校验后改用 64 KiB 分块流式读取，消除超大图片预分配内存尖峰。
- **媒体 LRU 淘汰短路**：`memory_store.evict_media_lru` 在总大小未超过 `memory_media_max_mb` 上限时直接返回 `0`，跳过无效全表排序查询。
- **向量索引缓存严格有界与并发对齐**：`memory_vector.VectorIndexCache.upsert_embedding` 严格执行 `max_rows` 淘汰与预分配截断、`entry["size"]` 始终与 `len(ids)` 同步，并在 `active_readers > 0` 时按需 COW 复制矩阵防并发读取撕裂。
- **凭据文件缓存并发护栏**：`security.redact_sensitive_text` 为 `_CRED_FILE_CACHE` 增加 `20 ms` 粗时钟护栏与读后 `fstat` 签名复核，防止缓存与并发写盘发生竞态。

## [1.19.2] - 2026-12-07

### Changed

- **架构契约守卫与指引精简**：新增 `tests/test_contracts.py` 4 项架构契约 AST 守卫测试，并在盲测消融后将 `AGENTS.md` 精简为 5 行根指引。
- **向量与记忆热路径优化**：`memory_vector` 改为 `frombuffer` 零装箱加载、读者计数（`active_readers`）门控按需 COW（无并发读者时 `O(dim)` 原地覆盖、有读者时 COW 保证锁外零拷贝 `argpartition` 视图不撕裂），`memory_embed.unpack_f32_fast` 跳过冗余归一化用于无 numpy 候选路径；`memory_store.probe_fts5_trigram` 改为三态缓存跳过重复探测。
- **安全脱敏与出站队列热路径优化**：`security.redact_sensitive_text` 回填 `_CRED_FILE_CACHE` 并按单次 `_sanitize_prompt_at_paths` 扫描上下文复用集合与去重结果；`outbox._outbox_append` 改用 UTF-8 字节长度估计与单次切片实现 `O(K)` 裁剪。
- **引用索引混合持久化（降级不兼容提示）**：`ref_index.json` 改为首行 JSON 快照 + 增量 JSONL 追加与定期自愈压缩（入站批量单次落盘）。**降级提示**：若降级至 `<=1.19.1`，旧版本无法识别混合 JSONL 格式会将其判为损坏并清空已有引用索引。

## [1.19.1] - 2026-12-06

### Fixed

- **引用消息在真实 iLink 报文中失效（按 `msg_id` 还原原文）**：微信 iLink 在用户引用历史消息（尤其是引用机器人回复）时下发 `ref_msg.message_item`（`type=0`），仅含 `msg_id` 而无 `text_item` / `title`，导致原 `_extract_ref_text` 返回空串。现新增实例级轻量索引 `wechatbridge/ref_index.py`（`~/.local/share/wechatbridge/<实例>/ref_index.json`，独立于 `WECHATBRIDGE_MEMORY` 开关），出站经 `ilink.py` 发送成功（含长回复拆片每段、`outbox` 补发、斜杠卡片、图片/文件）与入站收消息（单条及批量，`message_id` 与 `item.msg_id`）均自动写入 `msg_id -> 原文/媒体摘要`；`_extract_ref_text` 在直出字段均为空时按 `msg_id` 回查，命中后经 `@path` 清洗与 `_REF_TEXT_MAX` 截断拼入 `[引用消息]`。
- **实例隔离与安全边界**：索引采用内存热缓存（`OrderedDict` 上限 2000 条 FIFO/LRU 淘汰，热命中零磁盘 I/O）+ `0700` 目录 / `0600` `O_EXCL|O_NOFOLLOW` 原子落盘 + `O_RDONLY|O_NOFOLLOW` + `fstat` 校验与 16 MiB 读上限 / 12 MiB 写侧 FIFO 字节预算（超限/非普通文件/不可读时不覆写原文件）；写入前经 `security.redact_sensitive_text` 脱敏且 INFO 日志不打印引用正文，损坏/缺失/符号链接/未命中静默降级，不阻塞事件循环。

## [1.19.0] - 2026-12-05

### Added

- **持久记忆 · 二期：多模态向量召回 + 按需复核**：在 v1.18.1 关键词 trigram + dHash 之上新增可插拔向量召回（`WECHATBRIDGE_EMBED_PROVIDER`：`none` / `gemini` / `openai-compatible`，默认 `none` 时行为与 v1.18.1 完全一致）。Gemini 使用 `gemini-embedding-2` 图文同空间向量，鉴权仅走 `x-goog-api-key` 请求头；换说法的同义句、以图搜文、以文搜图可自动关联。三路候选（关键词 / dHash / 向量余弦）经 RRF 融合，三档阈值按模态分开（文本↔文本、图↔图、图↔文），模糊区可选用 `gemini-flash-lite-latest` 单次批量复核（`WECHATBRIDGE_RECALL_RERANK`，默认 `off`）。任何向量/复核失败或超时均退化为已锁存的关键词 / dHash 结果，绝不阻塞主消息。
- **`[memory]` 可选依赖**：新增 extra `wechatbridge-cli[memory]`（`numpy>=1.24`）。有 numpy 时走全矩阵点积并按需缓存、增量更新；无 numpy 时对关键词 / dHash / 最新向量候选做有界纯 Python 余弦，保证默认 CI 不超时。可用 `pipx inject wechatbridge-cli numpy` 安装。
- **`/memory reindex [stop]`**：后台限速、可中断地为缺失或模型不一致的条目补算向量（文本轮次 + 非敏感图片），进度在 `/memory stats` 展示；存量历史用 `run_reindex_sync()` 一次性补算，不在进程启动时自动打外网。
- **召回媒体会话暂存**：被召回的历史媒体以原子流式复制暂存到 `<session_dir>/recall/`（非点目录、0700、每轮覆盖、mtime 回拨、7 天清理、纳入 `@path` 清洗），五后端（agy / grok / codex / dsh / pig）均可读取，附图后端用 `@recall/...`，dsh 纯文本降级；零改动五个后端运行器。
- **日限护栏**：`WECHATBRIDGE_EMBED_DAILY_TOKEN_LIMIT`（默认 500000，0 不限额）当日超额后自动退化为 v1.18.1 召回并每日仅告警一次，`/memory stats` 展示当日用量。

### Changed

- **数据库前向迁移 `user_version 1 → 2`**：新增 `idx_embeddings_model_dim_type` 复合索引，v1.18.x 生产库原地无损升级（历史轮次 / 媒体 / FTS 全部保留），全版本统一 FTS 影子表自愈；`ver > 2` 只读前向兼容。遗忘 / 清空同步清理向量行与内存缓存。
- **记忆 provider 超时可配置**：`WECHATBRIDGE_RECALL_TIMEOUT_S`（默认 3.0s，内部硬截止）与按 provider 的 3.5s 外层保护；`none` 时仍保持 2.0s，sqlite busy_timeout 窗口不回退。
- 双语 README、`deploy/wechatbridge.env.example` 同步新增环境变量表、`[memory]` 安装方式与隐私说明。

### Privacy

- 默认 `WECHATBRIDGE_EMBED_PROVIDER=none` 时**完全本地运行**，文本与图片不离开本机。显式设为 `gemini` 后，经 `security.redact_sensitive_text` 脱敏后的对话文本与非敏感图片将发送至 **Google Gemini API**（付费层）用于向量化与可选模糊区复核。

## [1.18.1] - 2026-12-05

### Fixed

- **持久记忆自动关联从未触发（v1.18.0 缺陷）**：旧召回逻辑要求 `epoch > 1` 且只检索 `epoch < 当前` 的轮次；纪元仅在 `/new`/`/clear` 成功时推进，日常使用几乎从不推进，导致生产库全部 `epoch=1` 时召回恒为空。改为只排除**当前纪元近期窗口**（默认最近 10 轮或 30 分钟，后端大概率仍持有上下文）；更早的同纪元历史与全部旧纪元历史均可召回，无需执行 `/new` 即可触发。
- **中文召回几乎不可命中**：旧逻辑用非重叠切片（对词语位置极度敏感）、`hits >= 2` 门槛且把时间衰减乘进准入分（30 天前的边缘命中被压到阈值以下）。改为停用片段空格切分 + 重叠 trigram（步长 1）+ 查询字符位置并集覆盖准入（`covered_chars >= 4` 且 `coverage_ratio >= 0.34`，BM25 仅排序不参与准入）；时间衰减彻底解耦为纯排序因子 `final_score = base_score × (0.7 + 0.3 × decay)`，高相关度的远期记忆不再被时间压死。
- **`/recall last` 无法校准**：现记录最近一次召回的前 5 个候选（含已注入与全部被拒项），含轮次 id/日期/原因/覆盖字符数/覆盖率/最终分/是否准入/拒绝原因（`excluded_recent`/`below_coverage`/`below_threshold`/`deadline`/`empty_budget`/`no_query_terms` 等），零用户文本；INFO 日志仍只记整数计数。
- **入库时钟接缝**：`_post_run_hook` 同步快照时间戳、`_ingest_turn_sync` 消费该快照，消除后台入库排队造成的近期窗口时序漂移。
- **Python 3.10 上 `current_turn` 清理报错（同 1.17.1 根因）**：`test_new_clears_epoch_boundary` 在 async 测试内 `current_turn.set()` 后用 `addCleanup(current_turn.reset, tok)` 还原；Python 3.10 的 `IsolatedAsyncioTestCase` 在不同 Context 中执行 cleanup 回调，reset 抛 `ValueError: ... was created in a different Context`（CI run 47384363762，710 个测试中 1 个 error，3.11/3.12 通过）。改为在测试任务内以 try/finally 同 Context reset。

### Added

- 新增两个环境变量 `WECHATBRIDGE_RECALL_EXCLUDE_RECENT_TURNS`（默认 `10`）与 `WECHATBRIDGE_RECALL_EXCLUDE_RECENT_MINUTES`（默认 `30`），负值钳为 `0`（关闭该维度排除）；`/recall status` 展示当前近期排除窗口。双语 README 与 `deploy/wechatbridge.env.example` 同步更新。

### Notes

- 现有 `memory.db` 与 `media/` 原地无缝兼容：`memory_store.py` 未改动，`user_version` 保持 `1`，FTS5 trigram 索引原生支持重叠查询，无需迁移或重建；升级节点无需改 `.env`，新配置走默认值。换说法的语义关联（如「血压药」↔「降压药」）仍属 v1.19 向量召回范围，本次不注入。

## [1.18.0] - 2026-12-04

### Added

- **持久记忆 · 一期（本地自动关联，零外部依赖）**：新增按实例隔离的 SQLite WAL 记忆库（`memory/memory.db`，FTS5 trigram，不可用时降级 `LIKE`）与归档媒体（`memory/media/`），每轮回复后经 `submit_background` 异步入库（幂等、控制指令过滤、脱敏、16KB 截断、媒体 dHash 与 2GB LRU 淘汰）；调用后端前同步召回少量历史片段（中文/英文 trigram 关键词 + 同图 dHash，1.5s 硬截止，阈值保守，当前纪元排除，预算 2400B）；默认 `WECHATBRIDGE_MEMORY=off`，关闭时零 provider/hook/零目录、`assemble_prompt` 逐字节恒等。
- **五后端通用斜杠指令**：新增 `/recall on|off|status|last` 与 `/memory stats|forget <关键词|#id>|wipe`（`wipe` 走二次确认、绝不调用 LLM）；关闭态两指令始终返回纯本地提示且绝不转发后端，`/help` 关闭态零变化、开启态动态注入「持久记忆」段；`/new`/`/clear` 成功时推进记忆纪元。五个后端 `.py` 与 `prompting.py`、`pyproject.toml` 零改动。
- **备份闭环**：`deploy/memory-snapshot.py`（`VACUUM INTO` 单文件一致性快照 + `quick_check` + 0600 + 原子替换）、节点侧 systemd oneshot/timer（每日 03:15 `Persistent=true`）、hive 侧 `hive-pull-memory-backup.sh`（SSH 触发快照 → `rsync --link-dest` 仅拉快照与 `media/` → `latest` 软链 + `KEEP_N` 轮转 + `/tmp` 隔离 `PRAGMA integrity_check` 还原演练）。
- **配置与文档**：`deploy/wechatbridge.env.example` 追加 7 个 `WECHATBRIDGE_MEMORY*`/`WECHATBRIDGE_RECALL*` 变量说明；双语 README 新增「持久记忆 / Persistent Memory」小节、指令表与环境变量表；`AGENTS.md` 新增 4 条持久记忆红线并按 `rg -n` 校准全部行号锚点。

### Notes

- 一期仅做关键词 trigram + 同图 dHash 识别，换说法的语义关联留待 v1.19（Gemini 多模态向量 + Flash-Lite 复核）。

## [1.17.1] - 2026-12-04

### Fixed

- **Python 3.10 上 `wcb_turn` 清理报错**：`TestV117GateFixRegressions` 两个用例在 async 测试内 `current_turn.set()` 后用 `addCleanup(current_turn.reset, tok)` 还原；Python 3.10 的 `IsolatedAsyncioTestCase` 在不同 Context 中执行 cleanup 回调，reset 抛 `ValueError: ... was created in a different Context`（CI run 47321260128，663 个测试中 2 个 error，3.11/3.12 与 Release 测试均通过）。改为在测试任务内以 try/finally 同 Context reset。产品 `process_message` 的 set/reset 本就在同一协程 finally 内，无变化。

## [1.17.0] - 2026-12-04

### Added

- **架构重构（4 原子提交）**：新增结构化 `RunResult` 协议（`result.py`，控制流只读 `RunStatus`/`ErrorCategory`，不再反推渲染文案/emoji），将 3,949 行 `runner_common.py` 按严格无环 DAG 拆为 `workspace`/`proc`/`security`/`prefs`/`cleanup`/`formatting`/`artifacts`/`prompting` 等职责单一模块并保留薄门面；抽出 `outbox.py`（v2 哨兵状态机 + 写盘失败内存兜底）、`inbound_media.py`（单条/批处理统一媒体管线）、`outbound_artifacts.py`、`slash_meta.py`、`message_flow.py`；`main.py` 精简至 1100 行内，单一串行入口与 relogin 排空原位不动。
- **五个记忆接缝**：(1) prompt 组装管道 `assemble_prompt`（入口在 `_run_llm_with_guard`，零 provider 逐字节恒等、provider 异常隔离、`@path` 清洗）；(2) 统一 `MediaItem` + 落盘一次算 sha256（零二次读盘）；(3) `post-run` 钩子（`process_message` 的 `finally` 单点触发，ContextVar 承载 `TurnRecord`）；(4) `config.instance_path(kind)` + `ensure_instance_dir(kind)` 实例隔离；(5) 有界后台任务池 `start_background_worker`/`submit_background`/`shutdown_background`（不进 `msg_tasks`、不碰 `client`）。

### Fixed

- **卡片头误判限流/失败**：模型正文恰好以 `🔴/🟡 **已知卡片标题**` 开头时不再被 `classify_upstream_failure`/`is_bridge_formatted_reply` 误判为上游限流或失败（五个后端与 guard 统一改用结构化 `RunStatus`）；codex 结构化限流仍重试、pig 长周期配额零重试、agy 回退输出以 `🟡` 卡片头开头仍正常提交偏好。

### Changed

- **`agy_scratch_dir` 默认改为 `""`**：不再指向宿主共享 `~/.gemini/antigravity-cli/scratch`，因此 `clean_scratch` 不再 TTL 清理宿主共享目录（显式 `AGY_SCRATCH_DIR` 行为不变；真实 agy scratch 位于 `<session_dir>/.gemini/antigravity-cli/scratch`，本就按实例隔离）。
- **codex 空输出不再写 `.initialized.codex`**：与 agy/grok/dsh/pig 的 EMPTY 语义统一，零退出但无可见正文时不再标记首条已初始化。

## [1.16.0] - 2026-12-04

### Added

- **微信引用回复解析**：`_extract_msg_parts` 识别 `ref_msg`（兼容 iLink `item.ref_msg` 与顶层 `ref_msg`/`refer_msg`），从 `message_item` 的 `text_item.text`/`voice_item.text`/`file_item.file_name` 提取引用正文（图片标注 `[图片]`，否则回退 `title`），经 `@path` 注入净化与 1200 字截断后，以 `[引用消息]\n{ref}\n\n{user}` 统一前置拼入单条与批量 prompt。
- **代码块感知智能分片**：`split_message_chunks` 跟踪 Markdown 三反引号围栏，跨片自动以 `\n``` ` 闭合、` ```<lang>\n ` 续开，每片仍 `<= limit`，每片可独立渲染；非代码块文本分片行为与 O(L) 游标复杂度不变。
- **Claude 第三方配额自动回退**：`run_agy` 中当激活模型为 `claude-*` 且 stderr 判定为 `third_party_quota` 时，去掉 `--model`/`--effort` 以默认模型重跑一次，切回 `prefs["model"]==""`，成功回复顶部附风格 B 轻提示；回退仍失败则正常返回回退轮错误，不循环。

### Fixed

- **版本更新通知 `NameError`**：`update_check.py` 补上 `from .ilink import send_succeeded` 导入，修复管理员通知发送成功判定处的 `NameError`。

### Removed

- **彻底单用户化**：移除 `allowed_senders`/`admin_users` 配置与 `WECHATBRIDGE_ALLOWED_SENDERS`/`WECHATBRIDGE_ADMINS` 解析、`main.py` 白名单拒绝分支与跨用户隔离分类、`update_check.maybe_notify_admin` 的管理员校验（改为单布尔标志每进程最多通知一次主人），以及 env 示例、两份 README、`update.sh` 与相关测试中的多用户白名单/管理员设施；入站消息一律单用户直通，`from_user` 审计日志与 `remember_context_token`/串行入口红线保持不变。

## [1.15.0] - 2026-12-04

### Removed

- **移除 `/fast` 快速模式快捷开关**：删除五个后端（agy / grok / codex / pig / dsh）的 `/fast` 命令与 `/help` 条目，以及 `/status` 状态面板、`format_timeout_error` 超时提示与两份 README 中的「快速模式」文案，避免误导用户。底层 `prefs["effort"]` 字段保留不动，`/model o3:low`、`/model gemini-web/gemini-4-neon:low` 等内联档位与存量 `prefs.json` 继续可用；需低推理开销时改由 `/model` 直接选择模型档位。

## [1.14.1] - 2026-12-04

### Fixed

- **test_s7 坏 padding 偶发误判**：旧写法对随机密文做 XOR 翻转，约 1/256 概率偶然得到合法 PKCS7 padding，使 `assertRaises(ValueError)` 偶发失败（CI run 47266112837）；改为加密尾部确定非法的原始块（padding 长度 2 字节不匹配、0、17 三种），断言结果与随机数无关。产品解密逻辑无变化。

## [1.14.0] - 2026-12-04

### Added

- **风格 B 克制色点 Markdown 卡片体系**：新增 `format_error` / `format_notice` / `format_warn` / `format_ok` / `format_info` 五个统一语义渲染原语（单侧色点、无 `#` 标题、无双包 emoji），全仓收口 `runner_common.py` / `main.py` / `update_check.py` 与 5 后端的手拼气泡；详情按行渲染为引用块，`format_info` 保留原 Markdown 列表/代码块。
- **五项新交互**：进度提示带耗时与 `/stop` 入口；分级打断反馈（<5s 静默、≥5s 轻提示）；新增 `/status` 状态面板（引擎/模型/模式/额外目录/工作区短名/待发队列/防抖/打断窗口/版本，绝不泄服务器绝对路径）；成功切换附带当前上下文（inline 卡片）；待发队列多条冲刷合并头部。
- **第三方/长期配额根治**：新增 `third_party_quota` 分类并置于 `resource_exhausted` / `rate_limit` / `bare_429` 之前；`_extract_reset_hint_cn` 将 `Resets in 142h4m22s` 转为「约 5 天 22 小时后重置」等纯中文提示；长期配额零重试，不再空刷「正在重试」。

### Changed

- 全仓「联系管理员」改为单用户私用 BOT 可执行动作；斜杠命令统一反引号；`account_verify` / `auth` 文案按 backend 动态填入；内部协议解析（`_BRIDGE_BUBBLE_HEADER_RE` / `is_bridge_formatted_reply` / `is_upstream_throttle_reply` / `is_upstream_quota_reply`）同步到风格 B，限流重试与 `mark_initialized` 守卫不变。


## [1.13.0] - 2026-12-03

### Removed

- **彻底移除桥接原生比价功能**：删除 `wechatbridge/price.py` 与 `tests/test_price.py`；移除 `main.py` 的 `_maybe_handle_price` / `_cmd_price` 与两处拦截（分享短链、`/price` 斜杠）；5 后端 `/help` 不再注入 `/price`，删除 `deploy/wechatbridge.env.example` 的 `JDUNION_*` / `DATAOKE_*` / `PRICE_HTTP_TIMEOUT` 配置项及两份 README 的 `/price` 表格行。分享短链与 `/price` 现统一落入常规白名单文本透传，由当前 CLI 后端处理。

### Changed

- **P1 凭据扫描零拷贝与粗时钟安全缓存**：`_file_contains_live_key` 改用 1 MiB 单缓冲 `readinto` + `bytearray.find`；新增 `20 ms` 粗时钟护栏 + 读后 `lstat` 复核的三张有界缓存（密钥文件、live-key 洁净指纹、候选凭据洁净指纹），磁盘 I/O 与哈希扫描一律在锁外；`_existing_dsh_session_id_paths` 只读发现替代有副作用路径；敏感校验经 `asyncio.to_thread` 卸载。
- **P2 iLink 大文件流式加解密与线程卸载**：出站 `send_media` 单遍读取 + MD5 + AES-128-ECB 加密（`bytes` 密文）卸载至工作线程；入站去 `bytes(buf)` 整块拷贝、流式分块解密并即时清零源缓冲；非法长度抛 `ValueError`。
- **P3 批量媒体有界并发预取**：`_process_batch_body` 用 `Semaphore(3)` 并发下载落盘、落盘即释内存、严格按原序组装，取消时显式取消并排空全部在途下载任务。
- **P4 快照与 grok 扫描 fd 锚定**：`_snapshot_regular_files` / `_scan_grok_session_artifacts` 改用 `O_DIRECTORY | O_NOFOLLOW` + `os.scandir(fd)` + `os.stat(dir_fd=)` 防软链 TOCTOU，`.gemini/antigravity-cli/scratch` 白名单链路逐级校验不枚举兄弟目录，根治历史目录撑爆预算导致产物漏收。
- **P5 dsh/grok 解析提速**：`dsh_memory.jsonl` 逆向二进制 64 KiB 尾读（多字节 UTF-8 边界安全）、`>256 KiB` 原子压缩、`format_context` O(N) 截断、`_has_bridge_runner_plugin` 目录枚举收敛 + `sha256` AST 缓存；grok `chat_history.jsonl` 增量偏移读取 + `tool_calls` 快跳 + mtime 前置过滤。
- **P6 与高频热点**：`resolve_workspace_dir` / `validate_add_dir` 冗余 syscall 收敛、`clean_session_data` 系列 `os.scandir` + `stop_at` 短路、高频正则模块级预编译、`split_message_chunks` O(L) 游标化、`send_message` 单块快路径。

### Performance

- 五维基准（B1–B5，同机 `PYTHONHASHSEED=0`，5 轮中位数）：B1b 大文件双次扫描事件循环最大阻塞 `~35 ms → ~6 ms`；B2 出站/入站 `tracemalloc` 峰值下降 `>= 25%`；B3 9 图批量耗时 `~368 ms → ~127 ms`（约 `2.9×`，并发上限 3）；B4a 含 `.gemini` 历史目录产物找回 `0 → 2` 且单次快照耗时 `~2.8 ms → ~0.6 ms`；B4b/B5 各项耗时全面持平或优于基线。

## [1.12.0] - 2026-12-03

### Added

- **批量消息自适应防抖与合并**：在 `main.py` 单一串行入口 `_await_inbox` 边界内实现普通消息（文字、图片、语音、文件）自适应防抖合并：
  - 末条为图片/文件时静默窗口 `batch_debounce_media_s`（`WECHATBRIDGE_BATCH_DEBOUNCE_MEDIA`，默认 `4.0`s），末条为文字/语音时静默窗口 `batch_debounce_text_s`（`WECHATBRIDGE_BATCH_DEBOUNCE_TEXT`，默认 `1.5`s），总等待上限 `batch_debounce_max_s`（`WECHATBRIDGE_BATCH_DEBOUNCE_MAX`，默认 `10.0`s）。
  - 单批图片上限 `batch_max_images`（`WECHATBRIDGE_BATCH_MAX_IMAGES`，默认 `9`），超出自动截断分批并提示用户。
  - 多条合并按序下载解密保存媒体并拼装提示词（纯多图与图文混合分别使用专用引导前缀），单条消息保持 100% 原行为。
  - 非白名单、斜杠命令及 `pending_confirm` 确认回复严格隔离，不与普通消息合并；控制命令到达时先冲出前批（`/stop` 除外）再单独执行。
- **30 秒初期可打断合并与 `/stop` 指令**：
  - 白名单用户在任务开跑 `interrupt_window_s`（`WECHATBRIDGE_INTERRUPT_WINDOW`，默认 `30.0`s，`<=0` 关闭）内且未进入最终发送回复阶段时发送新普通消息，立即取消当前运行任务（回收子进程）、合并原批与新消息重跑；超过窗口则留在 `_inbox` 等当前任务完成后合并为下一轮。
  - 新增 `/stop` 斜杠指令：白名单用户无论运行多久立即取消当前任务并回复 `🛑 已停止当前任务。`，空闲时回复 `当前没有正在执行的任务。`。
- **`account_verify` 错误分类**：`_classify_cli_error` 新增 `account_verify`（置于 `auth` 附近、严格先于 `resource_exhausted`），命中 `"eligibility check failed"`、`"not eligible"`、`"verify your account"`、`"eligibility"`（从 `resource_exhausted` 移除 `"eligibility"`），`format_cli_error` 映射为 ❌ 错误气泡 `账号需要验证`，不再误触发 `UpstreamGuard` 限流重试。

### Fixed

- 确保不可重试错误类别（`auth`、`account_verify`、`invalid_argument`、`context_too_large`、`payload_too_large`）均使用 ❌ 错误气泡，绝不进入限流重试循环。

## [1.11.0] - 2026-11-29

### Removed

- **删除全部多用户设施（产品事实：该 BOT 永远只服务一个微信用户）**：`user_locks`、`_user_lock_refs`、`_prune_user_locks`（及 `periodic_clean_scratch`、`main_loop` 中的调用）、`_global_task_sem`、`_get_global_sem`、`_GlobalSlot`、`_global_slot_ctx`、`_guard_sleep`、`SlotReacquireTimeout`、`_BUSY_USER_TEXT`、`_QUEUE_NOTICE_TEXT` 与 `_await_upstream_preflight`；`config.py` 删除 `max_concurrent_tasks`、`queue_notice`、`upstream_cooldown`、`upstream_user_gap`、`slot_reacquire_timeout`、`slot_reacquire_attempts` 及对应环境变量（`deploy/wechatbridge.env.example`、README 中英、`deploy/wechatbridge-windows.md` 同步改为「单用户、消息串行处理」表述）。
- **上游限流删除 B/C 策略**：移除按用户 `user_gap` 与全局冷却 + `format_upstream_cooldown_notice`，`UpstreamGuard` 中仅为 B/C 存在的字段方法一并删除；仅保留 A（识别限流后按 `upstream_backoff` 退避重试，上限 `upstream_retry_max` / `upstream_quota_retry_max`）。
- **五后端去掉 `user_id` 维度**：`agy`/`grok`/`codex`/`dsh`/`pig` 与 `runner_common` 的 `run_*`、`ensure_user_*`（改名 `ensure_gemini_dir`/`ensure_grok_dir`/`ensure_codex_dir`）、`load_prefs`/`save_prefs`、`validate_add_dir`、`clean_session_data` 等不再接收 `user_id`；`pending_confirms` 由 `dict[user_id]` 改为单一 `Optional[PendingConfirm]`。审计日志仍保留 `user=` 字段。
- **删除排队/繁忙提示**：同用户排队提示与 queue notice 整体移除，不再有「已加入排队」刷屏。

### Added

- **单一串行消息入口**：`main.py` 以模块级 `_serialize_lock` + `_inbox`/`_await_inbox`/`_enqueue_inbox`/`_serial_worker`/`_enqueue_and_wait` 构成唯一入口，所有入站消息严格串行进入 `process_message`，不并发执行；接口边界已为阶段二「新消息打断并合并重跑」留好替换点（本版不实现打断）。
- **单一工作区解析（零迁移）**：`runner_common.resolve_workspace_dir` 按 `.workspace` 标记 → 单一历史目录采用 → 多历史目录取最近修改并 warning → 无目录创建 `main` 四级规则解析唯一工作区，并写入/校验 0700 标记文件（拒绝 `..`、绝对路径、软链目标）；`get_session_dir`/`ensure_session_dir`/dsh 状态目录均改为无参数单一解析，不移动任何已有目录（避免 `--continue`/`resume` 丢历史）。
- **持久化待发队列**：`main.py` 维护进程内最新 `context_token`，所有发送经统一回复辅助函数；`SendResult.TOKEN_INVALID`（ret=-2）时若已有更新 token 立即重发一次，仍失败则入持久化待发队列（实例状态目录、0600、原子写、30 条/1MB 上限，超限丢最旧并 warning）；下一条鉴权通过的消息在处理正文前先冲刷队列（文本加「📮 以下是之前未送达的回复：」前缀，媒体按原序补发）。

### Fixed

- **`_post_sendmessage_with_retry` 区分结果类型**：返回 `SendResult`（`OK`/`TOKEN_INVALID`/`FAILED`），`ret=-2` 判定 token 失效后立即返回、不再用同一旧 token 白重试（东京现场：排队消息用旧 context_token 发送 5 次后永久丢失回复）；其余可重试错误保持指数退避 + jitter。`send_message`/`send_media_message`/`send_media` 透出该结果。sendmessage 类请求改用较短读超时（read=30s），`get_updates` 保持长轮询超时。
- **`get_updates` 游标防御**：`new_buf` 为 `None`/非字符串时不再抹掉已保存游标。
- **媒体发送失败不再复用失效 token**：`send_artifacts_back` 的「发送失败」提示走统一回复函数/入队，不再用同一失效 token 重发。
- **图片/文件分支补 INFO 日志**（收到、保存路径、发送结果），便于线上排障；不打印凭据或 token 明文。

### Security

- 访问控制 `allowed_senders`/`admin_users`/`_sender_allowed` 保留原 fail-closed 语义与校验；`HOME`/cwd=工作区、`sanitize_env`、`is_sensitive_artifact_path`、凭据双根扫描、pig `_check_no_link_or_hardlink` 与 `O_NOFOLLOW`、`_ACTIVE_PIG_SESSIONS` 配平与清理互斥全部保持不退化。

### Tests

- 改写/删除依赖已删设施的用例（`TestPerUserLockContract`→`TestSerialEntryContract`、`TestQueueAndProgressNotice` 的队列部分、`TestRunLlmWithGuard` 的 B/C/槽位用例、`TestUpstreamGuard`→`TestUpstreamRetryClassification`、`TestPreflightBeforeSlot`→删除断言、`TestILinkPostSendmessageRetry` 改断 `SendResult`）。
- 新增：ret=-2 不重试且判 `TOKEN_INVALID`；A 重试提示每回合最多一次；两消息不并发进入 `process_message`；`/clear` 排在 run 之后；单一工作区四种解析情形与非法标记被拒；待发队列冲刷/出队；`get_updates` null 不抹游标。

## [1.10.0] - 2026-11-19

### Added
- 新增 `pig` CLI 后端（经 Magpie 暴露 `gemini-web/gemini-4-neon` 单模型），支持每用户隔离配置与会话状态、安全脱敏配置（磁盘零明文密钥）以及 `error`/`aborted`/`length` 状态联合判定。
- 支持按文件魔数自动分流 `@file` 独立参数（静态图片与 ≤64KiB UTF-8 文本独立传参，APNG 与 PDF/大二进制文件内联纯路径），并对 `/`、`@`、`-` 开头提示词自动中性化防误触发内置命令；默认超时 570s（`PIG_TIMEOUT`）。
- `pig` 后端支持 `/models`、`/model`（含 `:low/:medium/:high` 档位切换）、`/fast`、`/planning`、`/persona`、`/add-dir`、`/clear`/`/new`、`/help`、`/agents`、`/mcp` 斜杠命令。
- 新增 `pig` 相关配置项：`PIG_BIN_PATH`、`PIG_TIMEOUT`、`WECHATBRIDGE_MAGPIE_BASE_URL`（仅允许 `https://` 或回环 `http://`）与 `WECHATBRIDGE_MAGPIE_API_KEY` / `MAGPIE_API_KEY`。

### Security
- 凭据扫描与出站脱敏全面覆盖 `.pig`/`.pi` 会话与宿主目录配置文件及内存态 `MAGPIE_API_KEY`（出站正文强制替换为 `[REDACTED]`，阻止敏感文件与密钥外带）。
- 收紧 `pig` 7 天临时目录与 30 天历史会话清理的信任校验：以用户会话目录为信任锚点逐级拒绝软链，并对在途运行与清理操作加锁互斥，防止清理过程被软链劫持或误删宿主目录。

### Fixed
- 补齐 `pig` 错误分类（鉴权失败、网关瞬断、超时及本地续聊会话损坏），并收紧续聊损坏自愈触发条件，避免上游瞬时错误误清会话历史。
- 7 天临时目录清理与 30 天历史会话清理全面覆盖 `.pig` 缓存、日志与会话文件（保留模型与参数配置）。

## [1.9.5] - 2026-11-11

### Security
- 宿主机 `agy` OAuth token 内容拦截同时覆盖 `WECHATBRIDGE_HOST_HOME` 与用户主目录，防止双目录分离时凭据被改名外带。

### Fixed
- 会话目录快照扫描超限时记录告警日志，产物提取改为基于规范真实路径去重，显示文件名剥离规则补齐更多 Bidi/零宽控制字符（如 `U+061C`）。
- 修复 `deploy/update.sh` 无法识别带引号空值访问控制配置的问题。

## [1.9.4] - 2026-11-11

### Fixed
- 当所选 `agy` 模型名自带合法档位后缀且与当前 effort 配置冲突时记录告警提示（仍以模型后缀为准）。

### Changed
- 在配置示例与中英文 README 首装说明中补充 fail-closed 访问控制配置提示。

## [1.9.3] - 2026-11-11

### Fixed
- 拦截并规范化已保存的非法 `agy` 模型档位后缀（已知家族超限后缀钳制至最高可用档、未知模型剥离后缀、无法识别后缀回退裸模型别名），避免直接下发导致执行失败。

## [1.9.2] - 2026-11-11

### Fixed
- 仅对已知支持档位后缀的 `agy` 模型家族折叠 effort 后缀，未知模型名原样透传并记录告警；仅设置 effort（未指定模型）时恢复透传 `--effort` 参数。
- 将 `deploy/wechatbridge.env.example` 中的 `WECHATBRIDGE_ALLOWED_SENDERS` 恢复为注释态默认配置，避免误放开全部访问权限。

## [1.9.1] - 2026-11-04

### Fixed
- 优化 `deploy/update.sh` 对本地路径安装的升级方式：在源目录执行 `git pull --ff-only` 后执行 `pipx upgrade`（不再强制重装清理额外依赖），并在失败时中止退出；改用结构化 JSON/元数据读取已安装来源，兼容含空格路径。

## [1.9.0] - 2026-11-03

### Added
- 统一各后端超时错误提示，在原有文案后追加拆小问题、`/new`（agy/grok/codex 另含 `/fast`）恢复建议。
- 显式捕获后端 CLI 未找到错误，提示用户可通过 `/backend` 切换其它引擎。
- 更新 `/help` 说明：补充 `dsh` 后端、`on`/`off` 开关用法、`/version` 与 `/price`（配置比价密钥时展示）。
- 对齐 `/model` 与 `/add-dir` 无参交互体验：`/model` 展示当前模型卡片与切换示例，`/add-dir` 展示当前目录列表及 `/add-dir clear` 清空用法。
- 扩展 `agy` 产物提取与回传能力：支持 `file:///`、绝对路径与相对路径 4 种引用形式，并为 `agy` 与 `dsh` 增加进程成功退出后的有界会话目录快照回退扫描（自动跳过 0 字节文件）。
- 限制单轮最多回传 10 个产物，超出时发送前 10 个并合并提示。
- 入站文件消息提示词透传清洗后的原始文件名，支持不兼容消息类型提示与多附件仅处理首个附件提示。
- 默认开启同用户消息排队提示（`WECHATBRIDGE_QUEUE_NOTICE`）与超过 30 秒的长任务进度提示（`WECHATBRIDGE_PROGRESS_NOTICE`、`WECHATBRIDGE_PROGRESS_NOTICE_DELAY`）。
- 登录成功后自动清理临时二维码文件；连续长轮询异常恢复及未识别错误均记录日志，且支持 `PRICE_HTTP_TIMEOUT` 非法值安全回退默认值 15。

### Changed
- 优化命令未找到、未知错误及子命令异常的兜底提示文案，引导用户使用 `/new` 或 `/backend` 恢复。
- 同步更新中英文 README 与环境变量示例中的命令用法及排队/进度提示配置说明。

### Fixed
- 修复 `agy` 回复文本在部分链接形式下可能泄露服务器本地路径的问题。
- 修复会话目录或工作目录缺失导致的 `ENOENT` 被误报为助手不可用或未安装的问题。
- 修复软链父目录下会话目录快照键不一致以及多附件提示缺少空行的问题。

## [1.8.0] - 2026-11-03

### Changed
- **默认收紧访问白名单（fail-closed）**：`WECHATBRIDGE_ALLOWED_SENDERS` 为空时不再放行所有人，仅允许 `WECHATBRIDGE_ADMINS` 中的用户访问（两者皆空则拒绝所有用户）；需显式设为 `*` 才放行所有人。启动日志打印当前生效访问模式与数量，当 `*` 与其它用户 ID 混用时输出告警。

### Security
- 附件出站内容校验补齐 `dsh`/`grok`/`codex` 的宿主级凭据文件及 `dsh` 实际会话 ID 存储路径，防止子进程复制或改名后外带；`codex` 命令提示词参数前增加 `--` 分隔防选项注入。

### Fixed
- 修复每用户消息锁清理时的并发竞态（将清理移回事件循环线程并引入引用计数），确保同用户请求严格串行。
- 统一关闭 `agy` 子进程标准输入，并增强 `deploy/update.sh` 升级后未配置访问控制时的告警提示。

## [1.7.4] - 2026-11-03

### Fixed
- 修复比价模块京东与大淘客接口对接问题：京东签名过滤空值参数并显式使用 GMT+8（北京时间）时间戳；大淘客升级为官方 `signRan` 签名并显式指定 `v1.2.4` 接口版本，修复商品 ID 回退误取大淘客内部 ID 的问题。

## [1.7.3] - 2026-11-01

### Added
- 新增覆盖 Python 3.10 / 3.11 / 3.12 的 GitHub Actions 单元测试工作流。

## [1.7.2] - 2026-11-01

### Fixed
- 修复比价模块对接签名与接口错误：修正京东联盟 MD5 签名拼接规则，补齐大淘客请求签名（新增 `DATAOKE_APP_SECRET` 配置），修正淘口令解析接口与商品详情参数名称。

## [1.7.1] - 2026-10-21

### Fixed
- 允许 `agy` 后端回传用户会话目录内生成的文档与图片，同时在全后端附件发送路径加固隐藏文件、敏感凭据内容与硬链接/软链接逃逸防护。
- 统一全后端及媒体配文的 `@<path>` 注入消毒（支持 URL 解码、拦截非 `file:` 协议与越界敏感路径，放行会话附件与最多 16 个已授权工作目录）。
- 修复 `agy` 模型列表制表符解析导致的 `/model` 匹配问题，支持 `/planning off`、`/fast off` 及无参切换与 `/clear`/`/new` 重置，支持含一层平衡括号的文件名链接提取，并支持宿主 OAuth token 自动原子刷新。
- 加固微信长轮询 5xx/429 指数退避、媒体加解密内存峰值、比价模块重定向 SSRF 校验与异常脱敏，以及 `deploy/update.sh` 在 `pipefail` 下的管道误判问题。

## [1.7.0] - 2026-09-10

### Added
- 新增微信内原生比价查询功能：支持京东联盟（京东短链/商品页）与大淘客（淘宝/天猫/淘口令），发送分享码自动返回价格、历史最低、优惠券与到手价信息，也支持 `/price <链接|分享码>` 手动触发；未配置比价密钥时自动降级跳过。

### Changed
- 明确后端成功返回但无文字时的回复文案为「🔔 对话额度已用尽」及说明，便于用户排查账号额度耗尽问题。

## [1.6.2] - 2026-09-05

### Changed
- 为单实例 systemd 模板 `deploy/wechatbridge.service` 补齐与多实例模板一致的内存限制（`MemoryHigh=450M`、`MemoryMax=512M`），并在中英文 README 补充内存限制与 drop-in 覆盖说明。

## [1.6.1] - 2026-09-05

### Changed
- `agy` CLI 出现流中断错误时自动退避 3 秒重试一次以恢复瞬时连接抖动，并新增「助手连接中断」中文错误分类与提示，引导用户通过 `/new` 或重试恢复。
- 将 `deploy/wechatbridge@.service` 内存限制调整为 `MemoryHigh=450M` / `MemoryMax=512M`，避免长会话或识图时触发换页卡顿与流中断。

## [1.6.0] - 2026-08-30

### Added
- 新增 `dsh` 后端常驻会话模式（`WECHATBRIDGE_DSH_RESUME`，默认关闭）：启用后按持久化会话 ID 恢复同一会话保留连续上下文，`/clear` 或 `/new` 重置会话。
- 新增 `dsh` 后端跨轮次长时记忆注入：在单轮模式下自动维护最近对话记忆（支持 `WECHATBRIDGE_DSH_MEMORY_TURNS` 与 `WECHATBRIDGE_DSH_MEMORY_CHARS` 配置），并保留危险指令确认门与策略过滤。
- 新增 `dsh` 私有状态目录隔离配置 `WECHATBRIDGE_DSH_STATE_DIR`（默认 `~/.local/share/wechatbridge/<实例名>/dsh_state`），避免记忆与会话 ID 暴露在会话工作区内。
- 新增 `PyYAML` 依赖并在 `/backend dsh` 切换时自动检测，缺失时给出安装指引。

## [1.5.0] - 2026-08-29

### Added
- 新增 DeepSeek Harness CLI（`dsh`）作为第四个可用后端（可通过 `/backend dsh` 切换）：支持单轮执行、产物链接提取回传、`DSH_HOME` 专属目录与自动清理隔离、越界 `@绝对路径` 过滤，以及 `/help`、`/clear`、`/new` 命令。

### Fixed
- 修复 `dsh` 下 `@~/...` 路径重写、含 `..` 的越界相对路径拦截，以及裸 `file:///` URI 中文结尾文件名误裁剪的问题。
- 校准 README 中关于 `dsh` 路径过滤边界与自动执行工具多租户安全警告的说明。

## [1.4.9] - 2026-08-16

### Fixed
- 修复 `grok`/`codex` CLI 在刷新 token 时原子重写断链导致宿主与会话凭据不同步（第一句正常、第二句失效）的问题：进程退出后（含超时、失败与取消）自动将更新后的会话 `auth.json` 原子回流至宿主并重建软链。

## [1.4.8] - 2026-08-15

### Fixed
- 修复 `codex` 后端在同时存在文件修改与终端命令生成文档（如 PDF/DOCX）时遗漏扫描会话目录的问题，现统一合并去重后回传。

## [1.4.7] - 2026-08-15

### Fixed
- 修复 `grok` 后端因环境变量清理剥离 `XAI_API_KEY` 导致的未登录误报，无宿主凭据且未配置 key 时提前拦截提示。
- 扩展 `grok` 文档回传识别范围（支持更多文件编辑字段及本轮会话目录有界扫描），并自动跳过内部配置目录避免回传无关文件。

## [1.4.6] - 2026-07-30

### Fixed
- 优化错误分类与中文提示：针对请求内容过大（HTTP 413 等）、上下文长度超限与参数无效错误给出明确中文提示并引导使用 `/new`。
- 错误日志仅记录脱敏后的错误分类标签，不再打印原始错误详情，防止日志泄露敏感内容。

## [1.4.5] - 2026-07-30

### Fixed
- 完善 `codex` 产物回传：保留结构化文件变更，无结构化产物时对会话目录执行有界前后差异对比生成摘要回传，并在目录无权访问或不存在时安全跳过。
- 统一 `--add-dir` 目录规范化校验并自动排除内部目录。

## [1.4.4] - 2026-07-29

### Fixed
- 修复 `agy` 与 `grok` 文档回传路径问题：`agy` 对 `file:///` 链接做 URL 解码并二次校验 `--add-dir`，`grok` 支持相对路径产物解析。
- 产物回传被跳过、文件不存在或发送失败时向用户发送仅含文件名的中文提示（不泄露服务器绝对路径），不再静默失败。
- 规范媒体类型映射：仅 JPEG/PNG/GIF/WebP/BMP 作为图片发送，其余文档、SVG、HEIC 与压缩包均作为带文件名的文件消息发送。

## [1.4.3] - 2026-07-29

### Changed
- 收紧 `codex` `/model` 切换校验：实时拉取可用模型列表进行匹配，模型不存在或拉取失败时拒绝写入配置（与 `agy`/`grok` 策略一致）。
- `codex` `/models` 优先展示实时模型列表，拉取失败时回退内置参考说明，并同步更新 `/help` 与文档描述。

## [1.4.2] - 2026-07-28

### Added
- 为所有后端新增统一的上游限流与保护机制：支持控制面或限流失败后的退避重试、全局冷却与单用户静默间隔（可通过 `WECHATBRIDGE_UPSTREAM_*` 与 `WECHATBRIDGE_SLOT_REACQUIRE_*` 环境变量配置），等待期间释放并发槽位并在重试/冷却时发送 `🔔` 提示。

### Fixed
- 细分限流与额度报错文案（区分「助手通道繁忙」「请求较多」与「额度相关」），避免短暂控制面抖动误报为用户频繁请求。
- 修复 `grok` 限流提示识别、零退出结构化限流误标记已初始化以及错误提示被二次覆盖的问题，并收紧 429/quota 误判与通知发送异常保护。

## [1.4.1] - 2026-07-27

- 更新包与模块文档说明以包含全部三个后端（agy、Grok Build、Codex），无功能行为变更。

## [1.4.0] - 2026-07-27

### Added
- **Codex backend**: added OpenAI Codex CLI as the third backend, switchable per user via `/backend codex`, supporting per-user isolated `CODEX_HOME`, persisted thread resume, and authentication via linked `~/.codex/auth.json` or `CODEX_API_KEY`.

## [1.3.5] - 2026-07-27

### Fixed
- 按后端隔离会话初始化标记（`.initialized.<backend>`）避免跨后端污染，并在 `grok --continue` 缺少有效会话时自动降级为新会话重试。

## [1.3.4] - 2026-07-27

### Changed
- Rewrote user-facing WeChat help, empty-list, status, and error messages into plain Chinese while keeping technical details in logs only.
- Acquire the per-user lock before taking a global process slot so queued messages from one user do not starve other users.

## [1.3.3] - 2026-07-26

### Added
- Added memory accounting limit (`MemoryMax=300M`) to `deploy/wechatbridge@.service` to prevent OOM on small hosts.

### Fixed
- Cleanup now removes dangling session symlinks immediately without following symlinks and handles concurrent unlink races safely.
- Reduced log noise for accepted iLink deliveries with non-zero status and prevented oversized artifact notices from leaking server paths.

## [1.3.2] - 2026-07-26

### Changed
- Deployment is now pipx-only; `deploy/update.sh` restarts all matching `wechatbridge*.service` units.

### Fixed
- Routed `/agent` through the dangerous-prompt confirmation gate so it cannot bypass safety checks.
- Fixed orphaned subprocess leaks on timeouts and shutdown, drained in-flight tasks before closing the client on re-login, and added exponential backoff on long-poll and login network errors.
- Fixed `grok` re-sending historical artifacts on every turn and ensured non-zero `grok` exits are treated as failures.
- Allowed voice confirmations for dangerous prompts, cancelled stale pending confirmations on new media, and removed pending confirmations before execution to avoid re-triggers.
- Added best-effort inbound message deduplication, moved scratch cleanup off the event loop, and fixed cleanup stalling on dangling symlinks.
- Fixed output cleaning stripping code generics like `List<String>`, made state/prefs writes atomic, prevented oversized prompts (>120KB) from crashing with `E2BIG`, and stripped additional sensitive env var patterns while hiding `x-encrypted-param` values from upload logs.

## [1.3.1] - 2026-07-26

### Fixed
- Added `wechat.com` subdomains to the CDN download allowlist to fix international media download errors, with graceful fallback to the constructed CDN URL when `full_url` is rejected but encrypted download parameters are available.

## [1.3.0] - 2026-07-26

### Added
- Added PyPI trusted-publishing release workflow, `wechatbridge --version` CLI flag, `/version` slash command, and automatic 24-hour PyPI update checks with admin notifications (`WECHATBRIDGE_ADMINS`, `WECHATBRIDGE_UPDATE_CHECK`, `WECHATBRIDGE_UPDATE_CHECK_INTERVAL`).
- Added XDG configuration file support (`~/.config/wechatbridge/<instance>.env`), deprecated env var auto-mapping, `deploy/update.sh` upgrade script, and `deploy/wechatbridge@.service` multi-instance template unit.

### Changed
- Switched official installation method to `pipx` using direct binary execution in systemd units, removed `requirements.txt`, updated dangerous-confirmation prompts to display `WECHATBRIDGE_CONFIRM_TOKEN`, and aligned bilingual READMEs and platform deployment guides.

## [1.2.2] - 2026-07-25

### Security
- Child environment sanitization now strips `*_API_KEY` and token-style variables anywhere in the name.
- `/add-dir` validates that target paths exist and remain under the session directory or `WECHATBRIDGE_ADD_DIR_ROOTS`.
- Artifact sending resolves `realpath` to prevent symlink escapes, inbound media downloads stream with a `WECHATBRIDGE_MAX_INBOUND_BYTES` (20MB) cap and CDN host allowlist, global concurrency is capped via `WECHATBRIDGE_MAX_CONCURRENT` (default 4), and session/runtime directories use `0700` permissions (`0600` for state/QR files).

### Fixed
- Automatically create parent directories for state and QR files, reply clearly when incoming media lacks `aes_key`, and split long replies losslessly (`WECHATBRIDGE_MESSAGE_CHUNK`).
- Separated temporary file cleanup (`WECHATBRIDGE_SESSION_RETENTION_DAYS`) from dialogue history expiration (`WECHATBRIDGE_HISTORY_RETENTION_DAYS`, default 30 days) as atomic units while preserving preferences and auth.
- Lowered default CLI timeout to 600s (`AGY_TIMEOUT`), refined dangerous-keyword defaults, and corrected state/session path docs in `deploy/wechatbridge.env.example`.

## [1.2.1] - 2026-07-25

### Fixed
- Preferences now store model, effort, and mode per backend so switching via `/backend` no longer passes the previous backend's model.
- Symlink per-session `auth.json` to host `~/.grok/auth.json` (with copy fallback) to avoid stale credentials, stop marking failed runs as initialized, and format `agy` non-zero stdout failures as Chinese error messages.

### Changed
- Standardized Chinese error reply headers and updated `/backend` status and switch replies to display the active model label.

## [1.2.0] - 2026-07-25

### Added
- **Grok Build backend**: added xAI Grok Build CLI as an alternative backend (`GROK_BIN_PATH`, `WECHATBRIDGE_BACKEND`), switchable per user via `/backend agy|grok`, with structured artifact extraction and `--rules` persona injection.
- **Multi-instance support**: added `WECHATBRIDGE_INSTANCE` so state, session, and QR files default under `~/.local/share/wechatbridge/<instance>/`.

## [1.0.6] - 2026-07-23

### Added
- Added macOS launchd service template (`deploy/wechatbridge.plist`), Windows deployment guide (`deploy/wechatbridge-windows.md`), and Platform Support documentation.
- Added exponential backoff with jitter retry strategy for outbound messages and media (up to 5 attempts) and `.env` configuration loading support.

### Changed
- Replaced forced `SIGKILL` with graceful `SIGTERM` + 2-second grace period for `agy` WAL cleanup, and added non-interactive environment flags (`PAGER=cat`, `CI=true`, `NONINTERACTIVE=1`, `PYTHONUNBUFFERED=1`).
- Increased default `AGY_TIMEOUT` (to 3600s) with automatic single-attempt retry on cascade timeout errors, refactored message polling into per-user serialized background tasks, and simplified user-facing prompt messages.

## [1.0.0] - 2026-07-23

First public release.

### Added
- **Text, image, file, and voice bridge** between WeChat and `agy` CLI, including artifact return via CDN upload.
- **Slash commands** (`/clear`, `/model`, `/effort`, `/mode`, `/fast`, `/models`, `/mcp`, `/agent`, `/persona`), dangerous-prompt confirmation gate, sender whitelist, per-user isolated sessions, 7-day scratch cleanup, and systemd deployment files.
