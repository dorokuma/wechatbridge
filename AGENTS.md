# Agent Guidelines
档位：L1

## 检查入口

唯一检查入口是 `make check`，退出码 0 即通过。当前覆盖范围：

- `python3 -m unittest discover -s tests`（与 `.github/workflows/tests.yml` 一致；需先 `pip install -e .` 装好依赖）

版本号检查由 CI 的 `version-check.yml` 单独跑 `python scripts/check_version_bump.py`，不在 `make check` 内。

提交/分支/门禁按 SYSTEM §4。

工作笔记全量入库到 `.agents/notes/`；笔记须不含凭据或未脱敏环境细节。

## 关键实现红线

- **单一串行入口不变量**：`wechatbridge/main.py` 的 `_serialize_lock`（`:740`）+ `_inbox`（`:744`）/`_await_inbox`（`:826`）/`_enqueue_inbox`（`:939`）/`_serial_worker`（`:1017`）是该 BOT 唯一的消息入口，所有入站消息必须经 `_enqueue_and_wait`（`:1096`）入队、由唯一的 `_serial_worker` 逐条持锁进入 `process_message`，绝不并发执行；除该 worker 外不得直接调用 `process_message`。阶段二「新消息打断并合并重跑」只在 `_await_inbox` / `_serial_worker` / `_enqueue_inbox` 边界内调度，不得新增第二个调用 `process_message` 的通道。同时 relogin 切换路径必须经 `msg_tasks` 排空等待（含 worker，`main.py:609` 建集、`:703` `asyncio.wait(drain_set, timeout=_DRAIN_TIMEOUT_S)`）完成后才关闭 `client`，重构串行入口或登录切换逻辑时不得破坏这两处不变量。
- **最新 context_token + 待发队列不变量**：所有对用户的发送必须走统一回复辅助函数（优先进程内最新 `context_token`）——`wechatbridge/outbox.py` 的 `remember_context_token`（`:67`）/`send_to_user`（`:448`）/`send_media_to_user`（`:501`）/`flush_pending_replies`（`:344`）/`_outbox_append`（`:300`）/`_outbox_save_state`（`:239`）与 `_dirty_by_path` 内存兜底（`:126`）；单条与批处理在 `wechatbridge/message_flow.py` 于消息鉴权通过后冲刷（`flush_pending_replies`，`:406`/`:674`）。`SendResult.TOKEN_INVALID`（ret=-2）时若有更新 token 立即重发一次，仍失败入持久化待发队列并在下一条鉴权通过的消息前冲刷；严禁退化为「用入站旧 context_token 直接发送并静默丢弃」——这是东京生产回复永久丢失的根因，改动发送链路时不得绕过该辅助函数或丢弃入队内容。
- **凭据扫描双根覆盖**：当显式配置 `WECHATBRIDGE_HOST_HOME` 与服务进程 `HOME` 分离时，`wechatbridge/security.py` 的 `_matches_session_secret_content`（`:451`，`token_roots` 双根去重段 `:391-395`，`_host_home` `:133`）针对 `agy` OAuth token 敏感内容扫描必须同时覆盖 `_host_home()` 与 `os.path.expanduser("~")`（二者去重，与 `wechatbridge/agy.py:255` token 读取来源对齐；经 `runner_common.py` 薄门面重导出），修改凭据扫描根集合时不可将该双根覆盖退化为单根。
- **清理信任模型残余窗口**：pig 7d/30d 临时根与 sessions 清理的「校验→删除」互斥只在**有在途 pig 登记**时经 `_pig_session_clean_lock`（`wechatbridge/cleanup.py:507`）+ `_pig_session_root_active`（`:549`）成立；**无登记的空闲窗口内，同 UID 外部行为体（该用户其它后端在途 bash，或逃逸 pig 孤儿子进程）仍可在 `_pig_temp_root_untrusted`（`cleanup.py:178`）/`_pig_sessions_tree_untrusted`（`cleanup.py:556`）返回后、`os.walk`/unlink 前换链**——`os.walk` 对顶层 root 软链始终跟随（`followlinks=False` 只管子目录下降）。此窗口与 11 个旧后端临时根完全相同（既有信任模型，非本分支引入）；后续若要消除需 fd 锚定（`os.open(root, O_NOFOLLOW|O_DIRECTORY)`）或锁内 lstat 复查，改动前须评估是否对旧后端同步扩面（经 `runner_common.py` 薄门面重导出）。
- **`_register`/`_unregister` 配平不变量**：`_ACTIVE_PIG_SESSIONS`（`wechatbridge/cleanup.py:476`）refcount 必须严格配平：`_register_active_pig_session`（`cleanup.py:518`）每次 +1 必须经 `_unregister_active_pig_session`（`cleanup.py:538`，含 `pig.py` `run_pig` 取消路径 `_reg_lock`/`_reg_state` 三交错自偿 late +1，`:1109-1133`）对称 -1。残留 +1 的后果不再只是历史免清——`pig.py` 的 `/clear`/`/new`（`handle_pig_slash_command` `:1479`→`_clear_pig_sessions` `:655` active 门控 `:680`）与单次自愈重试（`:1183-1212`）会**永久静默跳过**，症状是远端用户清会话命令失灵且无报错、极难定位；重构登记/取消/自愈/`finally` 路径时不得破坏配平（现有 `test_cancelled_registration_reaps_active_key` 覆盖取消三交错，新增取消分支须同步补覆盖）。
- **持久记忆红线（v1.18.0）**：(1) **实例隔离不可退化为共享**——记忆库 `memory/memory.db` 与归档媒体必须全程经 `config.instance_path("memory")`/`memory_store.memory_dir(instance)` 按实例派生，两实例记忆互不可见，`WECHATBRIDGE_MEMORY=off` 时零 provider/零 hook/零 `memory/` 目录；(2) **记忆不得进入 INFO 日志**——`memory.py`/`memory_recall.py` 的 INFO 级日志只记轮次 ID、epoch、媒体计数、字节数与耗时，严禁任何用户文本、关键词、命中预览或文件名（`[AUDIT]` 审计行只记计数/动作，不含用户内容）；(3) **召回 provider 必须保持「失败/超时 = 零注入」**——`memory_context_provider` 内部 1.5s `monotonic` 硬截止 + 外层 `assemble_prompt` 2.0s `wait_for`，任何异常/超时/开关关闭/低于阈值一律返回 `None`，不得把半成品或异常正文注入 prompt，召回块媒体路径只输出受控相对路径（v1.18.0 原为 `memory/media/<sha256[:2]>/<sha256>`、无 `@` 前缀；该暂存路径已由下方 v1.19.0 红线 (3) 演进更新为 `<session_dir>/recall/` 的 `@recall/...` 受控相对路径，仍无宿主机绝对路径、不绕过 `@path` 清洗）；(4) **入库只能经 `submit_background` 异步执行**——post-run 钩子（`process_message` 的 `finally`，`main.py` 单入口）只做同步过滤与快照，全部 SQLite/媒体 I/O 必须经 `postrun.submit_background` → `asyncio.to_thread(_ingest_turn_sync)`；队列满只记 WARNING 不重试不阻塞，绝不进 `msg_tasks`、不持 `client`、不碰 `_serialize_lock`。`_register`/`_unregister` 配平、`session_secret` 双根、`msg_tasks` 排空等既有红线不因记忆改动放宽。
- **持久记忆二期向量红线（v1.19.0）**：(1) **凭据绝不入 URL / 日志**——`WECHATBRIDGE_GEMINI_API_KEY` 与 `WECHATBRIDGE_OPENAI_EMBED_API_KEY` 仅作请求头值（`x-goog-api-key` / `Authorization: Bearer`，见 `wechatbridge/memory_embed.py` 的 `GeminiEmbedder._headers` / `OpenAICompatEmbedder._headers`），严禁拼进 URL query、日志、异常正文、测试或文档；异常日志只记 `type(exc).__name__` 与 HTTP 状态码；(2) **向量/复核失败必须退化不阻塞**——`memory_recall.py` 的 `_vector_candidates` / `_rerank_fuzzy` 与 `memory.py` 的 `_ingest_turn_vectors_sync` 任何异常/超时/日限超限一律退化为已锁存的关键词 + dHash 结果（或仅记 WARNING），向量 I/O 只在 `postrun.submit_background → asyncio.to_thread(_ingest_turn_sync)` 内、绝不进 `msg_tasks`／不持 `client`／不碰 `_serialize_lock`；`memory_context_provider` 内部截止与 `assemble_prompt` 按 provider 超时（`setup_memory` 注册，`none` 仍 2.0s）不得退化；(3) **召回媒体暂存安全**——`<session_dir>/recall/` 必须是非点目录（点目录会被 `security.is_sensitive_artifact_path` 判敏感并经 `@path` 清洗删除）、0700、用 `O_RDONLY|O_DIRECTORY|O_NOFOLLOW` 的 `dir_fd` + `O_NOFOLLOW|O_EXCL` 临时文件流式复制后 `os.replace`（禁 `os.link`、`st_nlink==1`）、`os.utime` 回拨 60s 避 grok 误回传、`utime` 失败即放弃该文件，加入 `artifacts._SNAPSHOT_SKIP_DIR_NAMES` 与 `cleanup._SESSION_TEMP_REL_DIRS` 做 7d 清理，每轮覆盖；软链目录一律放弃附图只出文字。改动发送链路或暂存协议时不得放宽以上任一约束。
- **引用消息 `msg_id` 索引边界（v1.19.1）**：`wechatbridge/ref_index.py`（`config.instance_path("ref_index")` → `ref_index.json`）独立于 `WECHATBRIDGE_MEMORY` 开关；写入前截断并经 `security.redact_sensitive_text(..., session_dir=...)` 脱敏、INFO 日志不输出正文；落盘 0700 目录 / 0600 `O_EXCL|O_NOFOLLOW` 原子替换、读取 `O_RDONLY|O_NOFOLLOW` + `fstat` 校验与 16 MiB 读上限 / 12 MiB 写侧 FIFO 字节预算（超限/非普通文件/不可读时不覆写原文件），热缓存命中 O(1) 不做磁盘 I/O，任何异常静默降级；`wechatbridge/message_flow.py` 的 `_extract_ref_text` 仅在直出字段均为空时回查索引，不破坏既有直出优先顺序。
## Release Policy / 发布规范

本节是本仓库发版的强制规则。仓库已有的更具体版本、构建或发布渠道规则优先，但不得降低以下底线。

1. **版本与变更记录**：遵循 Semantic Versioning，正式版本使用 `vX.Y.Z`。破坏性变更升 MAJOR，新功能升 MINOR，兼容修复升 PATCH。任何用户可见行为、运行时/API/包接口、依赖、安全性或分发产物变化，都必须在同一发版提交中更新版本元数据并写入 CHANGELOG/Release Notes；纯文档且不产生可分发产物时可免升版，但须在规则或 Release Notes 中明确说明。
2. **发布门禁**：发版前工作树必须干净，版本号、CHANGELOG 与发布说明必须一致；必须运行仓库规定的测试、构建、lint、类型检查及必要的安全检查，且全部通过。若仓库提供 `release-check`、`make release-check`、版本检查脚本或同等门禁，必须原样通过，不得绕过。
3. **发布顺序**：先提交并推送发布提交到目标分支 → 在该发布提交上创建 Tag（默认使用带注解的 `git tag -a vX.Y.Z -m "vX.Y.Z"`；仅当现有发布工具明确要求轻量 Tag 时可例外）→ 推送 Tag → 创建**非草稿** GitHub Release → 再发布 npm、PyPI、容器镜像等关联分发渠道。不得只推分支或只打 Tag 就宣称发版完成。
4. **GitHub Release 产物**：标题使用 `vX.Y.Z`，正文必须包含实质性变更摘要、升级/破坏性变更说明及验证结果；二进制、安装包、插件包等适用产物必须作为 Release assets 上传，并提供校验和（如适用）。**Tag 本身不等于完整发版，必须同时存在可访问的 GitHub Release。**
5. **发布后验收**：至少执行并确认 `git ls-remote --tags origin refs/tags/vX.Y.Z`、Tag 指向发布提交、`gh release view vX.Y.Z` 可访问且不是 draft；若发布到包仓库/镜像仓库，还必须核验对应版本、摘要或安装链接可用。
6. **不可变性**：已发布 Tag 不得复用、移动或删除，不得 force push 发布分支或 Tag，不得从未提交、未经测试或未通过门禁的树发布。发布后发现问题须通过新的 patch 版本修复，禁止覆盖历史 Release。
7. **例外必须显式化**：归档、已停用、被替代、仅文档或无可分发产物的仓库，必须在项目规则中明确写出“不发新版本”及历史 Tag/Release 的处置方式；例外不能用于绕过上述发布闭环。

### Repository-specific release contract

- 本仓具体权威流程见 `CONTRIBUTING.md` 与 `.github/workflows/release.yml`；Tag 必须触发并完成 PyPI 发布。
