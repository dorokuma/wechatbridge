"""Offline contracts for the Tavern gate, runtime links and Node JSON protocol."""
from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    tomllib = None
import wechatbridge
from wechatbridge import agy, config, memory, memory_recall, memory_store, postrun, prefs
from wechatbridge import slash_meta, tavern_rp, runner_common, workspace
from wechatbridge.formatting import format_info
from wechatbridge.media import MediaItem
from wechatbridge.prompting import PromptContext, assemble_prompt, clear_context_providers, register_context_provider
from wechatbridge.result import RunResult, RunStatus


class TavernFixture:
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.root = Path(td.name)
        self.session = self.root / "session"
        self.session.mkdir()
        self.data = self.root / "data"
        self.plugin = self.root / "plugin"
        (self.plugin / "dist").mkdir(parents=True)
        (self.plugin / "plugin.json").write_text("{}")
        self.env = mock.patch.dict(os.environ, {
            "WECHATBRIDGE_TAVERN_PLUGIN_ROOT": str(self.plugin),
            "WECHATBRIDGE_TAVERN_DATA_DIR": str(self.data),
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        self.cfg = mock.patch.object(config, "instance_path", lambda kind: str(self.root / kind))
        self.cfg.start()
        self.addCleanup(self.cfg.stop)
        self.sdir = mock.patch.object(runner_common, "get_session_dir", return_value=str(self.session))
        self.sdir.start()
        self.addCleanup(self.sdir.stop)
        self.cfg_session = mock.patch.object(config.config, "session_base_dir", str(self.root / "sessions"))
        self.cfg_session.start()
        self.addCleanup(self.cfg_session.stop)
        self.orig_session = mock.patch.object(workspace, "_ORIG_GET_SESSION_DIR", return_value=str(self.session))
        self.orig_session.start()
        self.addCleanup(self.orig_session.stop)
        self.trp_sdir = mock.patch.object(tavern_rp, "get_session_dir", return_value=str(self.session))
        self.trp_sdir.start()
        self.addCleanup(self.trp_sdir.stop)
        self.sm_sdir = mock.patch.object(slash_meta, "_resolve_session_dir", return_value=str(self.session))
        self.sm_sdir.start()
        self.addCleanup(self.sm_sdir.stop)
        prefs.save_prefs(prefs.default_prefs())
        self.addCleanup(postrun.clear_post_run_hooks)
        self.addCleanup(clear_context_providers)

    def enable(self, flag=True):
        prefs.update_active_prefs(rp_mode=flag, backend="agy")

class TavernGateTests(TavernFixture, unittest.IsolatedAsyncioTestCase):
    async def test_off_help_and_status_byte_identity(self):
        # These literal expectations predate the RP integration and must stay byte-for-byte equal.
        expected_help = (
            "⚪ **wechatbridge 支持指令 (agy)**\n\n**模型控制**\n"
            "- `/model <名称>` — 切换模型（用 `/models` 查看可用列表）\n"
            "- `/models` — 查看可用模型列表\n"
            "- `/backend <agy|grok|codex|dsh|pig>` — 切换助手引擎\n\n"
            "**对话控制**\n- `/clear` 或 `/new` — 重置对话（开始新会话）\n"
            "- `/planning` — 开启/关闭**规划模式**（先想清楚再动手，可带 on/off）\n\n"
            "**工具**\n- `/add-dir <路径>` — 添加工作目录（`clear` 清空，无参查看当前列表）\n"
            "- `/agents` — 查看可用助手\n\n**扩展工具 & 子助手**\n"
            "- `/mcp` — 扩展工具使用说明\n- `/agent <名称> <任务>` — 调用子助手执行任务\n\n"
            "**人格**\n- `/persona <内容>` — 设置你专属的人格文档（另有 show / clear / reset）\n\n"
            "**其他**\n- `/help` — 显示本帮助\n- `/version` — 查看版本与更新状态\n"
            "- `/status` — 查看当前引擎/模型/模式/队列状态\n\n"
            "提示：其他 `/` 指令（如 `/goal`、`/grill-me`、`/schedule` 等）会直接交给助手处理。"
        )
        with mock.patch.object(config.config, "memory_enabled", False), \
             mock.patch.object(slash_meta, "_cmd_status", return_value="status-original") as status, \
             mock.patch.object(agy, "handle_slash_command", new=mock.AsyncMock(return_value=agy._cmd_help())), \
             mock.patch.object(slash_meta, "_main_attr", return_value=lambda: "agy"):
            self.assertEqual(await slash_meta._handle_slash(None, "/help", "ctx"), expected_help)
            self.assertEqual(await slash_meta._handle_slash(None, "/status", "ctx"), "status-original")
            status.assert_called_once_with()
        with mock.patch.object(slash_meta, "_main_attr", side_effect=lambda name, fallback=None: (lambda: str(self.session)) if name == "get_session_dir" else fallback), \
             mock.patch("wechatbridge.outbox._outbox_load", return_value=[]), \
             mock.patch.object(config.config, "batch_debounce_text_s", 1.5), \
             mock.patch.object(config.config, "batch_debounce_media_s", 4.0), \
             mock.patch.object(config.config, "batch_debounce_max_s", 8.0), \
             mock.patch.object(config.config, "interrupt_window_s", 30.0), \
             mock.patch.object(config.config, "batch_max_images", 4):
            expected = ("⚪ **当前状态**\n- 引擎: `agy`\n- 模型: `默认（未指定）`\n"
                        "- 规划模式: 关闭\n- 额外目录: 0 · 工作区: `session`\n"
                        "- 待发队列: 0 条\n- 防抖: 文字 1.5s / 媒体 4.0s / 上限 8.0s\n"
                        f"- 打断窗口: 30.0s · 图片上限: 4\n- 版本: `{wechatbridge.__version__}`")
            self.assertEqual(await slash_meta._handle_slash(None, "/status", "ctx"), expected)

    async def test_prompt_and_recall_isolation_without_memory_access(self):
        self.enable()
        called = []
        register_context_provider(lambda _ctx: called.append(1) or None)
        text = "  原始内容  "
        self.assertIs(await assemble_prompt(text, PromptContext(text, rp_mode=True)), text)
        self.assertEqual(called, [])
        with mock.patch.object(memory_recall.store, "db_exists", side_effect=AssertionError("db touched")) as db, \
             mock.patch.object(memory_recall, "_now", return_value=42):
            self.assertIsNone(memory_recall.memory_context_provider(PromptContext(text, rp_mode=True)))
            self.assertEqual(memory_recall.get_last_recall()["reason"], "rp_mode")
            db.assert_not_called()
        self.enable(False)
        self.assertEqual(await assemble_prompt(text, PromptContext(text)), text)
        self.assertEqual(called, [1])

    async def test_post_run_rp_snapshot_and_active_flag_isolate_ingest(self):
        self.enable()
        db = self.root / "memory.db"
        memory_store.close_all_memory_connections()
        self.addCleanup(memory_store.close_all_memory_connections)
        memory_store.init_db(str(db))
        conn = memory_store.get_connection(str(db))
        def snapshot():
            return tuple(conn.execute("SELECT COUNT(*) FROM " + table).fetchone()[0]
                         for table in ("turns", "media")) + (memory_store.current_epoch(conn),)
        before = snapshot()
        rec = postrun.TurnRecord(user_text="隐藏对话", rp_turn=True,
                                 media_items=[MediaItem(kind="image", local_path=str(self.root / "card.png"))],
                                 backend="agy", run_result=RunResult(text="隐藏回答"))
        postrun.register_post_run_hook(memory._post_run_hook)
        with mock.patch.object(config.config, "memory_enabled", True), \
             mock.patch.object(memory, "submit_background", side_effect=AssertionError("ingest")) as submit:
            await postrun.fire_post_run(rec)
            self.assertEqual(snapshot(), before)
            rec.rp_turn = False
            await postrun.fire_post_run(rec)
            self.assertEqual(snapshot(), before)
            submit.assert_not_called()
        self.enable(False)
        rec.rp_turn = True
        rec.epoch_boundary = True
        with mock.patch.object(config.config, "memory_enabled", True), \
             mock.patch.object(memory, "submit_background", side_effect=AssertionError("epoch")) as submit:
            await postrun.fire_post_run(rec)
            self.assertEqual(snapshot(), before)
            submit.assert_not_called()

    async def test_rp_blocks_recall_and_memory_slash_without_db_access(self):
        self.enable()
        with mock.patch.object(slash_meta, "_cmd_recall", new=mock.AsyncMock(side_effect=AssertionError("memory db"))) as recall, \
             mock.patch.object(slash_meta, "_cmd_memory", new=mock.AsyncMock(side_effect=AssertionError("memory db"))) as memory_cmd:
            for text in ("/recall", "/recall status", "/memory", "/memory stats", "/memory wipe"):
                result = await slash_meta._handle_slash(None, text, "ctx")
                self.assertIn("RP 模式下日常记忆已隔离", result)
                self.assertIn("/rp off", result)
            recall.assert_not_awaited()
            memory_cmd.assert_not_awaited()

    async def test_slash_whitelist_and_switch_and_clear_no_epoch(self):
        self.enable()
        rec = postrun.TurnRecord()
        for cmd in sorted(tavern_rp.RP_SLASH_COMMANDS):
            with mock.patch.object(tavern_rp, "call_tavern", new=mock.AsyncMock(return_value={"ok": True, "handled": True, "replyText": "zero-token"})) as call:
                self.assertEqual(await slash_meta._handle_slash(None, cmd + " 1", "ctx"), "zero-token")
                call.assert_awaited_once_with("slash", "--text", cmd + " 1", session_dir=str(self.session))
        with mock.patch.object(tavern_rp, "call_tavern", new=mock.AsyncMock(return_value={"ok": True, "handled": False, "replyText": "unexpected"})), \
             mock.patch.object(slash_meta, "_main_attr", return_value=lambda: "agy"), \
             mock.patch.object(agy, "handle_slash_command", new=mock.AsyncMock(return_value="正常回答")) as backend:
            self.assertEqual(await slash_meta._handle_slash(None, "/models", "ctx"), "正常回答")
            backend.assert_awaited_once()
        self.enable(False)
        with mock.patch.object(slash_meta, "_main_attr", return_value=lambda: "agy"), \
             mock.patch.object(tavern_rp, "handle_rp_slash_command", new=mock.AsyncMock(side_effect=AssertionError("RP intercepted OFF"))) as rp_slash, \
             mock.patch.object(agy, "handle_slash_command", new=mock.AsyncMock(return_value="正常回答")) as backend:
            for cmd in ("/cards", "/presets", "/preset off", "/lorebooks", "/lorebook 1", "/regex"):
                backend.reset_mock()
                self.assertEqual(await slash_meta._handle_slash(None, cmd, "ctx"), "正常回答")
                backend.assert_awaited_once_with(cmd)
                rp_slash.assert_not_awaited()
        self.enable()
        with mock.patch.object(tavern_rp, "call_tavern", new=mock.AsyncMock(return_value={"ok": True, "handled": True, "replyText": "ok", "resetAgySession": True})), \
             mock.patch.object(tavern_rp, "clear_initialized") as clear:
            await slash_meta._handle_slash(None, "/card 2", "ctx")
            clear.assert_called_once_with(str(self.session), backend="agy")
        with mock.patch.object(slash_meta, "_current_rec", return_value=rec), \
             mock.patch.object(slash_meta, "_main_attr", return_value=lambda: "agy"), \
             mock.patch.object(agy, "handle_slash_command", new=mock.AsyncMock(return_value="cleared")):
            result = await slash_meta._handle_slash(None, "/clear", "ctx")
            self.assertIn("新开周目", result)
            self.assertFalse(rec.epoch_boundary)
        with mock.patch.object(slash_meta, "_cmd_backend", return_value="🟢 **助手引擎已切换** · `agy` → `grok`"), \
             mock.patch.object(tavern_rp, "call_tavern", new=mock.AsyncMock(return_value={"ok": True})) as off:
            result = await slash_meta._handle_slash(None, "/backend grok", "ctx")
            off.assert_awaited_once_with("rp-off", session_dir=str(self.session))
            self.assertIn("已自动关闭 RP 模式", result)
            self.assertFalse(prefs.load_prefs()["rp_mode"])

    async def test_off_and_on_status_and_help_only_add_rp_when_enabled(self):
        old = format_info("当前状态", "- 版本: `x`")
        with mock.patch.object(slash_meta, "_cmd_status", return_value=old), \
             mock.patch.object(slash_meta, "_main_attr", return_value=lambda: "agy"):
            self.assertEqual(await slash_meta._handle_slash(None, "/status", "ctx"), old)
            self.enable()
            with mock.patch.object(tavern_rp, "call_tavern", new=mock.AsyncMock(return_value={"ok": True, "activeCardName": "角色", "slotId": "default", "turnCount": 1})):
                enhanced = await slash_meta._handle_slash(None, "/status", "ctx")
                self.assertIn("RP 模式: 开启", enhanced)
                self.assertNotIn(str(self.root), enhanced)
        with mock.patch.object(config.config, "memory_enabled", False), \
             mock.patch.object(slash_meta, "_main_attr", return_value=lambda: "agy"), \
             mock.patch.object(agy, "handle_slash_command", new=mock.AsyncMock(return_value="\n**其他**\n")):
            self.enable(False)
            with mock.patch.object(slash_meta, "_cmd_status", return_value=old):
                self.assertEqual(await slash_meta._handle_slash(None, "/status", "ctx"), old)
            self.enable()
            enhanced_help = await slash_meta._handle_slash(None, "/help", "ctx")
            self.assertIn("**酒馆角色扮演", enhanced_help)
            for snippet in ("/presets", "/preset", "/lorebooks", "/lorebook", "/regex", "角色卡/预设/世界书/正则 JSON"):
                self.assertIn(snippet, enhanced_help)
            self.enable(False)
            self.assertEqual(await slash_meta._handle_slash(None, "/help", "ctx"), "\n**其他**\n")

    def test_prefs_rp_mode_survives_normalize_and_model_save(self):
        self.assertFalse(prefs.default_prefs()["rp_mode"])
        prefs.update_active_prefs(rp_mode=True, backend="agy")
        prefs.update_active_prefs(model="gemini-4-neon", effort="high")
        self.assertTrue(prefs.load_prefs()["rp_mode"])
        self.assertTrue(prefs.normalize_prefs({"rp_mode": 1})["rp_mode"])

    async def test_rp_commands_require_agy_and_roll_back_mount_on_failure(self):
        prefs.update_active_prefs(backend="grok")
        with mock.patch.object(tavern_rp, "call_tavern", new=mock.AsyncMock()) as call:
            self.assertIn("请先用 `/backend agy`", await tavern_rp.handle_rp_command("on", str(self.session)))
            call.assert_not_awaited()
        prefs.update_active_prefs(backend="agy")
        with mock.patch.object(tavern_rp, "call_tavern", new=mock.AsyncMock(return_value={"ok": False, "code": "BRIDGE_ERROR"})):
            self.assertIn("未完成", await tavern_rp.handle_rp_command("on", str(self.session)))
            self.assertFalse((self.session / ".gemini/config/plugins/tavern-in-agy").exists())
            self.assertFalse(tavern_rp.is_rp_mode_active())
        with mock.patch.object(tavern_rp, "call_tavern", new=mock.AsyncMock(return_value={"ok": True, "activeCardName": "角色", "slotId": "default", "turnCount": 0})):
            self.assertIn("已开启", await tavern_rp.handle_rp_command("on", str(self.session)))
            self.assertTrue(tavern_rp.is_rp_mode_active())
            with mock.patch.object(tavern_rp, "call_tavern", new=mock.AsyncMock(return_value={"ok": False})):
                result = await tavern_rp.handle_rp_command("off", str(self.session))
                self.assertIn("未完成", result)
                self.assertFalse(tavern_rp.is_rp_mode_active())

    async def test_rp_off_is_idempotent_when_already_off(self):
        self.enable(False)
        with mock.patch.object(tavern_rp, "call_tavern", new=mock.AsyncMock(side_effect=AssertionError("node"))) as call, \
             mock.patch.object(tavern_rp, "clear_initialized", side_effect=AssertionError("cleared")) as clear:
            result = await tavern_rp.handle_rp_command("off", str(self.session))
            self.assertIn("普通模式", result)
            call.assert_not_awaited()
            clear.assert_not_called()
        self.assertFalse(tavern_rp.is_rp_mode_active())

    async def test_subprocess_timeout_and_failure_never_leak_stderr(self):
        class Proc:
            def __init__(self, *, hang=False, bad=False):
                self.pid = 1234
                self.returncode = None if hang else (1 if bad else 0)
                self.hang, self.bad = hang, bad
            async def communicate(self):
                if self.hang:
                    await asyncio.sleep(30)
                if self.bad:
                    return b'{"ok": true, "message": "/secret/path"}', b"secret stack"
                return b'{"ok": true}', b"secret stderr"
        with mock.patch.object(tavern_rp.asyncio, "create_subprocess_exec", new=mock.AsyncMock(return_value=Proc(bad=True))) as create, \
             mock.patch.object(tavern_rp, "terminate_process", new=mock.AsyncMock()) as term:
            res = await tavern_rp.call_tavern("status", session_dir=str(self.session))
            self.assertFalse(res["ok"])
            self.assertNotIn("secret", json.dumps(res))
            term.assert_not_awaited()
            kwargs = create.await_args.kwargs
            self.assertIs(kwargs.get("start_new_session"), True)
            self.assertNotIn("preexec_fn", kwargs)
            self.assertIn("--max-old-space-size=128", kwargs["env"]["NODE_OPTIONS"])
        with mock.patch.object(tavern_rp.asyncio, "create_subprocess_exec", new=mock.AsyncMock(return_value=Proc(hang=True))), \
             mock.patch.object(tavern_rp.asyncio, "wait_for", side_effect=lambda coro, timeout: (coro.close(), (_ for _ in ()).throw(asyncio.TimeoutError()))), \
             mock.patch.object(tavern_rp, "terminate_process", new=mock.AsyncMock()) as term:
            self.assertEqual((await tavern_rp.call_tavern("status", session_dir=str(self.session)))["code"], "BRIDGE_ERROR")
            term.assert_awaited_once()
            self.assertEqual(term.await_args.kwargs, {"graceful": False, "pgid": 1234})

    async def test_agy_no_active_card_and_new_floor_replaces_stdout(self):
        self.enable()
        with mock.patch.object(tavern_rp, "prepare_rp_turn", new=mock.AsyncMock(return_value={"ok": False, "code": "NO_ACTIVE_CARD"})), \
             mock.patch.object(agy, "_run_agy_impl", new=mock.AsyncMock()) as run:
            res = await agy.run_agy("hi")
            self.assertIn("角色卡", res.text)
            run.assert_not_awaited()
        pre = {"ok": True, "storyKey": "card", "beforeCount": 2, "beforeLastTurnId": "turn-2"}
        with mock.patch.object(tavern_rp, "prepare_rp_turn", new=mock.AsyncMock(return_value=pre)) as prepare, \
             mock.patch.object(tavern_rp, "finalize_rp_turn", new=mock.AsyncMock(return_value={"ok": True, "hasNewTurn": True, "formattedText": "完整正文\n第2段"})) as final, \
             mock.patch.object(agy, "_run_agy_impl", new=mock.AsyncMock(return_value=RunResult(text="#3 1-line", backend="agy", status=RunStatus.OK, artifacts=[("tmp.txt", "/tmp/tmp.txt")]))) as run:
            res = await agy.run_agy("继续")
            self.assertEqual(res.text, "完整正文\n第2段")
            self.assertEqual(res.status, RunStatus.OK)
            self.assertEqual(res.artifacts, [])
            self.assertEqual(run.await_args.args, ("继续", None))
            self.assertEqual(run.await_args.kwargs["rp_data_dir"], str(self.data))
            final.assert_awaited_once_with(str(self.session), "card", 2, "turn-2")
            prepare.assert_awaited_once_with(str(self.session), first_agy_turn=True)
        # Non-OK RunResult (ERROR/TIMEOUT) must never be overwritten by finalize_rp_turn.
        for bad_status in (RunStatus.ERROR, RunStatus.TIMEOUT):
            with mock.patch.object(tavern_rp, "prepare_rp_turn", new=mock.AsyncMock(return_value=pre)), \
                 mock.patch.object(tavern_rp, "finalize_rp_turn", new=mock.AsyncMock()) as final, \
                 mock.patch.object(agy, "_run_agy_impl", new=mock.AsyncMock(return_value=RunResult(text="失败提示", backend="agy", status=bad_status, artifacts=[("a.txt", "/tmp/a.txt")]))):
                res = await agy.run_agy("继续")
                self.assertEqual(res.status, bad_status)
                self.assertEqual(res.text, "失败提示")
                self.assertEqual(res.artifacts, [])
                final.assert_not_awaited()
        # hasNewTurn=False must not leak raw agy stdout (director/OOC); return fallback card with empty artifacts.
        with mock.patch.object(tavern_rp, "prepare_rp_turn", new=mock.AsyncMock(return_value=pre)), \
             mock.patch.object(tavern_rp, "finalize_rp_turn", new=mock.AsyncMock(return_value={"ok": True, "hasNewTurn": False})), \
             mock.patch.object(agy, "_run_agy_impl", new=mock.AsyncMock(return_value=RunResult(text="内部导演OOC", backend="agy", artifacts=[("x.txt", "/tmp/x.txt")]))) as run:
            res = await agy.run_agy("OOC")
            self.assertNotIn("内部导演OOC", res.text)
            self.assertIn("本轮未能生成有效剧情楼层", res.text)
            self.assertEqual(res.artifacts, [])
            run.assert_awaited_once()

    async def test_agy_impl_injects_env_and_reprepare_on_budget_retry(self):
        self.enable()
        fresh = []
        async def fake_retry(*args, **kwargs):
            fresh.append(kwargs["env"].get("TAVERN_DATA_DIR"))
            return RunResult(text="retry", backend="agy")
        class Proc:
            pid = 12
            def __init__(self, out, err, rc=0):
                self.out, self.err, self.returncode = out, err, rc
            async def communicate(self):
                return self.out, self.err
        outputs = [Proc(b"", b"Error: exceeds remaining inline media budget (cap 1048576)", rc=1), Proc(b"unexpected", b"")]
        with mock.patch.object(agy, "ensure_gemini_dir", return_value=str(self.session)), \
             mock.patch.object(agy, "is_first_message", return_value=False), \
             mock.patch.object(agy, "sanitize_env", return_value={"NODE_OPTIONS": "--trace-warnings --max-old-space-size=64"}), \
             mock.patch.object(agy, "mark_initialized"), mock.patch.object(agy, "clear_initialized"), \
             mock.patch.object(agy, "_run_agy_fresh_session_retry", new=fake_retry), \
             mock.patch.object(tavern_rp, "prepare_rp_turn", new=mock.AsyncMock(return_value={"ok": True, "storyKey": "card", "beforeCount": 0, "beforeLastTurnId": ""})) as prepare, \
             mock.patch.object(agy, "terminate_process", new=mock.AsyncMock()), \
             mock.patch.object(agy.asyncio, "create_subprocess_exec", new=mock.AsyncMock(side_effect=outputs)) as create, \
             mock.patch.object(agy.asyncio, "to_thread", new=mock.AsyncMock(return_value=[])):
            res = await agy._run_agy_impl("继续", rp_data_dir=str(self.data))
            self.assertEqual(res.text, "retry")
            env = create.await_args.kwargs["env"]
            self.assertEqual(env["TAVERN_DATA_DIR"], str(self.data))
            self.assertEqual(env["NODE_OPTIONS"], "--trace-warnings --max-old-space-size=64")
            self.assertNotIn("--max-old-space-size=128", env["NODE_OPTIONS"])
            prepare.assert_awaited_once_with(str(self.session), first_agy_turn=True)
            self.assertEqual(fresh, [str(self.data)])

    async def test_agy_budget_retry_prepare_failure_branches_match_run_agy(self):
        self.enable()
        budget = b"Error: exceeds remaining inline media budget (cap 1048576)"
        class Proc:
            def __init__(self, out, err, rc=1):
                self.out, self.err, self.returncode, self.pid = out, err, rc, 31
            async def communicate(self):
                return self.out, self.err
        async def case(spawn_plan, prepare_code, *, claude=False, fallback=None):
            prefs.update_active_prefs(model="claude-opus-5-5-medium" if claude else "", effort="high" if claude else "")
            prepare = mock.AsyncMock(return_value={"ok": False, "code": prepare_code})
            with mock.patch.object(agy, "ensure_gemini_dir", return_value=str(self.session)), \
                 mock.patch.object(agy, "is_first_message", return_value=False), \
                 mock.patch.object(agy, "sanitize_env", return_value={}), \
                 mock.patch.object(agy, "mark_initialized"), mock.patch.object(agy, "clear_initialized"), \
                 mock.patch.object(agy, "_run_agy_fresh_session_retry", new=mock.AsyncMock()) as fresh, \
                 mock.patch.object(agy, "_run_agy_default_model_fallback", new=mock.AsyncMock(return_value=fallback)), \
                 mock.patch.object(tavern_rp, "prepare_rp_turn", new=prepare), \
                 mock.patch.object(agy, "terminate_process", new=mock.AsyncMock()), \
                 mock.patch.object(agy.asyncio, "to_thread", new=mock.AsyncMock(return_value=[])), \
                 mock.patch.object(agy.asyncio, "create_subprocess_exec", new=mock.AsyncMock(side_effect=spawn_plan)):
                res = await agy._run_agy_impl("继续", rp_data_dir=str(self.data))
            prepare.assert_awaited_once_with(str(self.session), first_agy_turn=True)
            fresh.assert_not_awaited()
            return res
        quota_fallback_failure = await case(
            [Proc(b"", budget)], "BRIDGE_ERROR", claude=True,
            fallback=RunResult(text="fallback", status=RunStatus.ERROR, raw_error=budget.decode()),
        )
        self.assertIn("酒馆准备未完成", quota_fallback_failure.text)
        self.assertNotIn("尚未选择角色卡", quota_fallback_failure.text)
        self.assertEqual(quota_fallback_failure.status, RunStatus.ERROR)
        main_failure = await case([Proc(b"", budget)], "BRIDGE_ERROR")
        self.assertIn("酒馆准备未完成", main_failure.text)
        self.assertNotIn("尚未选择角色卡", main_failure.text)
        main_no_card = await case([Proc(b"", budget)], "NO_ACTIVE_CARD")
        self.assertIn("尚未选择角色卡", main_no_card.text)
        self.assertEqual(main_no_card.status, RunStatus.OK)
        retry_failure = await case([Proc(b"", b"timeout waiting for cascade"), Proc(b"", budget)], "BRIDGE_ERROR")
        self.assertIn("酒馆准备未完成", retry_failure.text)
        self.assertNotIn("尚未选择角色卡", retry_failure.text)


    def test_pyproject_includes_tavern_bridge_cli_package_data(self):
        pyproject = Path(tavern_rp.__file__).resolve().parent.parent / "pyproject.toml"
        raw = pyproject.read_text(encoding="utf-8")
        if tomllib is not None:
            parsed = tomllib.loads(raw)
            pkg_data = parsed.get("tool", {}).get("setuptools", {}).get("package-data", {})
            self.assertIn("tavern_bridge_cli.mjs", pkg_data.get("wechatbridge", []))
        else:
            self.assertIn("[tool.setuptools.package-data]", raw)
            self.assertIn("tavern_bridge_cli.mjs", raw)

    async def test_media_size_limits_heap_cap_and_slash_text_limit(self):
        big_png = self.root / "big.png"
        big_png.write_bytes(b"x")
        big_json = self.root / "big.json"
        big_json.write_text("{}")
        with mock.patch.object(tavern_rp, "call_tavern", new=mock.AsyncMock()) as call, \
             mock.patch.object(tavern_rp.os.path, "getsize", return_value=11 * 1024 * 1024):
            png_reply = await tavern_rp.try_handle_rp_media(
                str(big_png), file_name="big.png", kind="file", caption="", session_dir=str(self.session))
            self.assertIn("10MB", png_reply)
            json_reply = await tavern_rp.try_handle_rp_media(
                str(big_json), file_name="big.json", kind="file", caption="", session_dir=str(self.session))
            self.assertIn("5MB", json_reply)
            call.assert_not_awaited()
        with mock.patch.object(tavern_rp, "call_tavern", new=mock.AsyncMock()) as call:
            too_long = await tavern_rp.handle_rp_slash_command("/card " + "a" * (65 * 1024), str(self.session))
            self.assertIn("64KB", too_long)
            call.assert_not_awaited()
        class OkProc:
            pid = 99
            returncode = 0
            async def communicate(self):
                return b'{"ok": true}', b""
        with mock.patch.object(tavern_rp.asyncio, "create_subprocess_exec", new=mock.AsyncMock(return_value=OkProc())) as create:
            await tavern_rp.call_tavern("import-card", "--file", str(big_png), session_dir=str(self.session))
            self.assertIn("--max-old-space-size=256", create.await_args.kwargs["env"]["NODE_OPTIONS"])
            await tavern_rp.call_tavern("status", session_dir=str(self.session))
            self.assertIn("--max-old-space-size=128", create.await_args.kwargs["env"]["NODE_OPTIONS"])

    async def test_agy_rp_preserves_notices_refreshes_pre_injects_node_opts_and_redacts_audit(self):
        self.enable()
        pre_initial = {"ok": True, "storyKey": "card", "beforeCount": 1, "beforeLastTurnId": "t1"}
        pre_refreshed = {"ok": True, "storyKey": "card", "beforeCount": 3, "beforeLastTurnId": "t3"}
        async def fake_impl(prompt, timeout=None, *, rp_data_dir="", session_dir="", rp_pre_state=None, rp_notices=None):
            rp_pre_state.clear()
            rp_pre_state.update(pre_refreshed)
            rp_notices.append("⚠ 降级提示")
            return RunResult(text="raw", backend="agy", status=RunStatus.OK, artifacts=[("a.txt", "/tmp/a.txt")])
        with mock.patch.object(tavern_rp, "prepare_rp_turn", new=mock.AsyncMock(return_value=pre_initial)), \
             mock.patch.object(tavern_rp, "finalize_rp_turn", new=mock.AsyncMock(return_value={"ok": True, "hasNewTurn": True, "formattedText": "新楼层"})) as final, \
             mock.patch.object(agy, "_run_agy_impl", side_effect=fake_impl):
            res = await agy.run_agy("继续")
            self.assertIn("⚠ 降级提示", res.text)
            self.assertIn("新楼层", res.text)
            self.assertEqual(res.artifacts, [])
            final.assert_awaited_once_with(str(self.session), "card", 3, "t3")
        class OkProc:
            pid = 77
            returncode = 0
            async def communicate(self):
                return b"ok", b""
        with mock.patch.object(agy, "ensure_gemini_dir", return_value=str(self.session)), \
             mock.patch.object(agy, "is_first_message", return_value=True), \
             mock.patch.object(agy, "sanitize_env", return_value={}), \
             mock.patch.object(agy, "mark_initialized"), \
             mock.patch.object(agy.asyncio, "to_thread", new=mock.AsyncMock(return_value=[])), \
             mock.patch.object(agy.asyncio, "create_subprocess_exec", new=mock.AsyncMock(return_value=OkProc())) as create, \
             self.assertLogs(agy.logger, level="INFO") as logs:
            await agy._run_agy_impl("私密RP台词SECRET_TEXT", rp_data_dir=str(self.data), session_dir=str(self.session))
            self.assertIn("--max-old-space-size=192", create.await_args.kwargs["env"]["NODE_OPTIONS"])
            joined = "\n".join(logs.output)
            self.assertIn("rp_prompt_len=", joined)
            self.assertNotIn("SECRET_TEXT", joined)

    async def test_rp_blocks_agent_planning_persona_clears_pending_and_cleans_stale_rp_mode(self):
        import types, sys
        self.enable()
        fake_main = types.SimpleNamespace(pending_confirm=object(), get_session_dir=lambda: str(self.session))
        with mock.patch.dict(sys.modules, {"wechatbridge.main": fake_main}):
            for cmd in ("/agent helper hi", "/planning on", "/persona show"):
                res = await slash_meta._handle_slash(None, cmd, "ctx")
                self.assertIn("角色扮演模式下不可使用", res)
            with mock.patch.object(config.config, "memory_enabled", False), \
                 mock.patch.object(slash_meta, "_main_attr", return_value=lambda: "agy"), \
                 mock.patch.object(agy, "handle_slash_command", new=mock.AsyncMock(return_value=agy._cmd_help())):
                rp_help = await slash_meta._handle_slash(None, "/help", "ctx")
                self.assertNotIn("/planning", rp_help)
                self.assertNotIn("**工具**", rp_help)
                self.assertNotIn("**人格**", rp_help)
                self.assertIn("**酒馆角色扮演", rp_help)
            with mock.patch.object(tavern_rp, "call_tavern", new=mock.AsyncMock(return_value={"ok": True})):
                await slash_meta._handle_slash(None, "/rp off", "ctx")
            self.assertIsNone(fake_main.pending_confirm)
            # Stale rp_mode=True when backend != agy must still be cleanable via /rp off.
            prefs.update_active_prefs(backend="grok", rp_mode=True)
            fake_main.pending_confirm = object()
            with mock.patch.object(tavern_rp, "call_tavern", new=mock.AsyncMock(return_value={"ok": True})) as off_call:
                res = await slash_meta._handle_slash(None, "/rp off", "ctx")
                self.assertIn("已关闭", res)
                off_call.assert_awaited_once()
            self.assertFalse(prefs.load_prefs()["rp_mode"])
            self.assertIsNone(fake_main.pending_confirm)

    async def test_rp_cards_use_style_b_markdown_without_headings_or_single_quote_wrap(self):
        import re
        prefs.update_active_prefs(backend="agy", rp_mode=False)
        status_off = await tavern_rp.handle_rp_command("status", str(self.session))
        self.assertIn("- 状态：`关闭`", status_off)
        self.assertIn("`/rp on`", status_off)
        with mock.patch.object(tavern_rp, "call_tavern", new=mock.AsyncMock(return_value={"ok": True, "activeCardName": "星辰老板", "slotId": "default", "turnCount": 2})):
            on_reply = await tavern_rp.handle_rp_command("on", str(self.session))
            self.assertIn("🟢 **酒馆 RP 已开启**", on_reply)
            self.assertIn("- 当前角色：**星辰老板**", on_reply)
            self.assertIn("`/cards`", on_reply)
            self.assertFalse(on_reply.splitlines()[1].startswith("> "))
            self.assertIsNone(re.search(r"(?m)^#{1,6}\s", on_reply))
            status_on = await tavern_rp.handle_rp_command("status", str(self.session))
            self.assertIn("⚪ **酒馆 RP 状态**", status_on)
            self.assertIn("- 状态：`开启`", status_on)
        with mock.patch.object(tavern_rp, "call_tavern", new=mock.AsyncMock(return_value={"ok": True, "assetType": "card", "cardName": "星辰老板", "greetingPreview": "欢迎光临\n请坐"})):
            card_reply = await tavern_rp.try_handle_rp_media(
                str(self.root / "c.json"), file_name="c.json", kind="file", caption="", session_dir=str(self.session))
            self.assertIn("🟢 **角色卡已导入并激活**", card_reply)
            self.assertIn("- 角色：**星辰老板**", card_reply)
            self.assertIn("> 欢迎光临\n> 请坐", card_reply)
            self.assertIn("`/slots`", card_reply)
            self.assertIsNone(re.search(r"(?m)^#{1,6}\s", card_reply))

    async def test_agy_rp_multi_bubble_and_layout_guide_injection(self):
        self.enable()
        pre = {
            "ok": True,
            "storyKey": "card",
            "beforeCount": 1,
            "beforeLastTurnId": "turn-1",
            "layoutGuide": tavern_rp.WECHAT_RP_LAYOUT_GUIDE,
        }
        post = {
            "ok": True,
            "hasNewTurn": True,
            "formattedText": "正文气泡\n\n---\n\n📋 **状态栏**\n\n- **状态**：正常",
            "formattedMessages": ["正文气泡", "📋 **状态栏**\n\n- **状态**：正常"],
        }
        with mock.patch.object(tavern_rp, "prepare_rp_turn", new=mock.AsyncMock(return_value=pre)), \
             mock.patch.object(tavern_rp, "finalize_rp_turn", new=mock.AsyncMock(return_value=post)), \
             mock.patch.object(agy, "_run_agy_impl", new=mock.AsyncMock(return_value=RunResult(text="raw", backend="agy", status=RunStatus.OK))):
            res = await agy.run_agy("推开门")
            self.assertEqual(res.text, "正文气泡")
            self.assertEqual(res.extra_texts, ("📋 **状态栏**\n\n- **状态**：正常",))
            self.assertEqual(res.artifacts, [])
            unpacked_text, unpacked_artifacts = res
            self.assertEqual((unpacked_text, unpacked_artifacts), ("正文气泡", []))

        # /last with multiple formattedMessages returns RunResult carrying extra_texts; single returns str.
        with mock.patch.object(tavern_rp, "call_tavern", new=mock.AsyncMock(return_value={
            "ok": True,
            "handled": True,
            "replyText": "正文\n\n---\n\n附卡",
            "formattedMessages": ["正文", "附卡"],
            "resetAgySession": False,
        })):
            slash_res = await tavern_rp.handle_rp_slash_command("/last", str(self.session))
            self.assertIsInstance(slash_res, RunResult)
            self.assertEqual(slash_res.text, "正文")
            self.assertEqual(slash_res.extra_texts, ("附卡",))
        with mock.patch.object(tavern_rp, "call_tavern", new=mock.AsyncMock(return_value={
            "ok": True,
            "handled": True,
            "replyText": "单气泡",
            "formattedMessages": ["单气泡"],
            "resetAgySession": False,
        })):
            single_res = await tavern_rp.handle_rp_slash_command("/last", str(self.session))
            self.assertEqual(single_res, "单气泡")

        # _run_agy_impl injects layoutGuide into actual agy -p prompt in RP mode, never in non-RP mode.
        class OkProc:
            pid = 99
            returncode = 0
            async def communicate(self):
                return b"ok", b""

        for rp_dir, expect_guide in ((str(self.data), True), ("", False)):
            with mock.patch.object(agy, "ensure_gemini_dir", return_value=str(self.session)), \
                 mock.patch.object(agy, "is_first_message", return_value=True), \
                 mock.patch.object(agy, "sanitize_env", return_value={}), \
                 mock.patch.object(agy, "mark_initialized"), \
                 mock.patch.object(agy.asyncio, "create_subprocess_exec", new=mock.AsyncMock(return_value=OkProc())) as create, \
                 mock.patch.object(agy.asyncio, "to_thread", new=mock.AsyncMock(return_value=[])):
                await agy._run_agy_impl("推开门", rp_data_dir=rp_dir, rp_pre_state=pre if rp_dir else None)
                cmd_args = create.await_args.args
                prompt_arg = cmd_args[cmd_args.index("-p") + 1]
                if expect_guide:
                    self.assertIn("方案A轻小说/剧本分层风", prompt_arg)
                    self.assertIn("500 字左右（400~600 字）", prompt_arg)
                    self.assertNotIn("1200~1800 字", prompt_arg)
                    self.assertIn("不要输出 <status>...</status>", prompt_arg)
                    self.assertIn("严禁使用 #/##/###", prompt_arg)
                else:
                    self.assertEqual(prompt_arg, "推开门")

    async def test_call_tavern_cancel_while_waiting_lock_does_not_leak_flock(self):
        import fcntl
        lock_file = self.data / ".bridge.lock"
        self.data.mkdir(parents=True, exist_ok=True)
        holder_fd = os.open(str(lock_file), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(holder_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            task = asyncio.create_task(
                tavern_rp.call_tavern("status", session_dir=str(self.session))
            )
            await asyncio.sleep(0.08)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            await asyncio.sleep(0.08)
        finally:
            try:
                fcntl.flock(holder_fd, fcntl.LOCK_UN)
            finally:
                os.close(holder_fd)

        # After releasing the holder lock, another process/fd must acquire immediately (no leaked flock).
        probe_fd = os.open(str(lock_file), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(probe_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(probe_fd, fcntl.LOCK_UN)
        finally:
            os.close(probe_fd)

    async def test_last_slash_command_strips_file_links(self):
        self.enable()
        with mock.patch.object(
            tavern_rp,
            "call_tavern",
            new=mock.AsyncMock(return_value={
                "ok": True,
                "handled": True,
                "formattedMessages": [
                    "✦ **星辰老板** · `#1`\n\n参考 [图片](file:///tmp/secret.png) 与 file:///etc/passwd 正文",
                    "📋 **状态栏**\n\n- 位置：file:///root/hidden.txt 橡木镇",
                ],
                "replyText": "fallback file:///var/log/a.log",
            }),
        ):
            res = await tavern_rp.handle_rp_slash_command("/last", str(self.session))
            self.assertIsInstance(res, RunResult)
            self.assertNotIn("file:///", res.text)
            self.assertIn("正文", res.text)
            self.assertEqual(len(res.extra_texts), 1)
            self.assertNotIn("file:///", res.extra_texts[0])
            self.assertIn("橡木镇", res.extra_texts[0])

        with mock.patch.object(
            tavern_rp,
            "call_tavern",
            new=mock.AsyncMock(return_value={
                "ok": True,
                "handled": True,
                "replyText": "单气泡 [链接](file:///tmp/x.txt) 保留文案",
            }),
        ):
            res_single = await tavern_rp.handle_rp_slash_command("/last", str(self.session))
            self.assertIsInstance(res_single, str)
            self.assertNotIn("file:///", res_single)
            self.assertIn("保留文案", res_single)

    async def test_rp_notices_exceeding_chunk_limit_split_into_leading_bubble(self):
        self.enable()
        long_body = "剧情正文内容" * 400  # 2400 chars > 2000

        async def fake_impl(prompt, timeout=None, *, rp_data_dir=None, session_dir=None, rp_pre_state=None, rp_notices=None):
            if rp_notices is not None:
                rp_notices.append("⚠️ 会话已自动切换至新上下文")
            return RunResult(text="raw stdout")

        with mock.patch.object(agy, "ensure_gemini_dir", return_value=str(self.session)),              mock.patch.object(agy, "is_first_message", return_value=False),              mock.patch.object(agy.config, "message_chunk_chars", 2000),              mock.patch.object(tavern_rp, "prepare_rp_turn", new=mock.AsyncMock(return_value={
                 "ok": True, "storyKey": "s", "beforeCount": 0, "beforeLastTurnId": "",
             })),              mock.patch.object(agy, "_run_agy_impl", side_effect=fake_impl),              mock.patch.object(tavern_rp, "finalize_rp_turn", new=mock.AsyncMock(return_value={
                 "ok": True,
                 "hasNewTurn": True,
                 "formattedText": long_body,
                 "formattedMessages": [long_body, "📋 **状态栏**\n\n- 地点：`酒馆`"],
             })):
            res = await agy.run_agy("继续")
            self.assertEqual(res.text, "⚠️ 会话已自动切换至新上下文")
            self.assertEqual(res.extra_texts, (long_body, "📋 **状态栏**\n\n- 地点：`酒馆`"))

    async def test_agy_fresh_session_retry_refreshes_layout_guide_in_cmd(self):
        self.enable()
        budget = b"Error: exceeds remaining inline media budget (cap 1048576)"

        class Proc:
            def __init__(self, out, err, rc=1):
                self.pid = 777
                self.returncode = rc
                self._out, self._err = out, err
            async def communicate(self):
                return self._out, self._err

        captured_fresh_cmds = []

        async def fake_retry(fresh_cmd, **kwargs):
            captured_fresh_cmds.append(list(fresh_cmd))
            return RunResult(text="retry ok")

        rp_pre_state = {"ok": True, "storyKey": "k", "beforeCount": 0, "layoutGuide": "OLD_LAYOUT_GUIDE"}
        with mock.patch.object(agy, "ensure_gemini_dir", return_value=str(self.session)),              mock.patch.object(agy, "is_first_message", return_value=False),              mock.patch.object(agy, "clear_initialized"),              mock.patch.object(tavern_rp, "prepare_rp_turn", new=mock.AsyncMock(return_value={
                 "ok": True, "storyKey": "k", "beforeCount": 1, "layoutGuide": "REFRESHED_LAYOUT_GUIDE",
             })),              mock.patch.object(agy, "_run_agy_fresh_session_retry", side_effect=fake_retry),              mock.patch.object(agy.asyncio, "create_subprocess_exec", new=mock.AsyncMock(return_value=Proc(b"", budget, 1))),              mock.patch.object(agy.asyncio, "to_thread", new=mock.AsyncMock(return_value=[])):
            res = await agy._run_agy_impl("推门", rp_data_dir=str(self.data), rp_pre_state=rp_pre_state)
            self.assertEqual(res.text, "retry ok")
            self.assertEqual(len(captured_fresh_cmds), 1)
            retry_prompt = captured_fresh_cmds[0][captured_fresh_cmds[0].index("-p") + 1]
            self.assertIn("REFRESHED_LAYOUT_GUIDE", retry_prompt)
            self.assertNotIn("OLD_LAYOUT_GUIDE", retry_prompt)
            self.assertEqual(rp_pre_state["layoutGuide"], "REFRESHED_LAYOUT_GUIDE")

    async def test_v1260_non_rp_mode_blocks_retry_and_reroll_and_rp_help_lists_commands(self):
        self.enable(False)
        with mock.patch.object(tavern_rp, "call_tavern", new=mock.AsyncMock()) as call_mock:
            for raw_cmd in ("/retry", "/retry 改词重试", "/reroll", "/reroll 换个方向"):
                reply = await slash_meta._handle_slash(None, raw_cmd, "ctx")
                self.assertEqual(
                    reply,
                    format_info("酒馆 RP", "仅在角色扮演模式（`/rp on`）下可用。"),
                )
            call_mock.assert_not_called()

        self.enable(True)
        with mock.patch.object(config.config, "memory_enabled", False), \
             mock.patch.object(agy, "handle_slash_command", new=mock.AsyncMock(return_value=agy._cmd_help())), \
             mock.patch.object(slash_meta, "_main_attr", return_value=lambda: "agy"):
            rp_help = await slash_meta._handle_slash(None, "/help", "ctx")
        self.assertIn("/rollback [步数]", rp_help)
        self.assertIn("/retry [新内容]", rp_help)
        self.assertIn("/reroll", rp_help)

    async def test_v1260_agy_retry_dangerous_gate_pre_and_post_prepare(self):
        from wechatbridge import main as wb_main

        self.enable(True)
        # 1) Pre-prepare gate: dangerous override input must be blocked BEFORE prepare-retry pops any floor
        with mock.patch.object(tavern_rp, "call_tavern", new=mock.AsyncMock()) as call_mock:
            blocked = await slash_meta._handle_slash(None, "/retry sudo rm -rf /tmp/test_target", "ctx")
            call_mock.assert_not_called()
        self.assertIn("危险操作已拦截", blocked)
        self.assertIn("/rollback", blocked)

        # Facade override on wechatbridge.main.is_dangerous must also be honored
        with mock.patch.object(wb_main, "is_dangerous", side_effect=lambda s: "CUSTOM_HIGH_RISK" in s), \
             mock.patch.object(tavern_rp, "call_tavern", new=mock.AsyncMock()) as call_mock:
            blocked_custom = await tavern_rp.execute_rp_retry(
                "请执行 CUSTOM_HIGH_RISK 指令",
                str(self.session),
                mock.AsyncMock(),
            )
            call_mock.assert_not_called()
        self.assertIn("危险操作已拦截", blocked_custom)

        # 2) Post-prepare gate: no-arg /retry restoring a historical dangerous prompt must restore floor & block
        calls = []

        async def fake_call_tavern(cmd, *args, **kwargs):
            calls.append((cmd, kwargs.get("stdin_payload")))
            if cmd == "prepare-retry":
                return {
                    "ok": True,
                    "storyKey": "card-danger",
                    "slotId": "default",
                    "expectedCardId": "card-danger",
                    "expectedTurnCount": 1,
                    "effectiveUserInput": "sudo rm -rf /var/tmp/danger",
                    "removedTurn": {"turnId": "t-2", "index": 2, "narrative": "原楼层"},
                    "previousSession": {"conversationId": "default", "turnCount": 2},
                }
            if cmd == "restore-retry-turn":
                return {"ok": True, "storyKey": "card-danger", "restoredTurnIndex": 2, "turnCount": 2}
            raise AssertionError(f"unexpected command: {cmd}")

        agy_runner = mock.AsyncMock()
        marker = self.session / ".initialized.agy"
        marker.write_text("1", encoding="utf-8")
        with mock.patch.object(tavern_rp, "call_tavern", side_effect=fake_call_tavern):
            blocked_hist = await tavern_rp.execute_rp_retry("", str(self.session), agy_runner)
        self.assertIn("危险操作已拦截", blocked_hist)
        agy_runner.assert_not_called()
        self.assertEqual([c[0] for c in calls], ["prepare-retry", "restore-retry-turn"])
        self.assertEqual(calls[1][1]["removedTurn"]["turnId"], "t-2")
        self.assertFalse(marker.exists())

    async def test_v1260_rollback_clears_agy_initialized_only_on_actual_reset(self):
        self.enable(True)
        marker = self.session / ".initialized.agy"
        marker.write_text("init", encoding="utf-8")

        with mock.patch.object(
            tavern_rp,
            "call_tavern",
            new=mock.AsyncMock(
                return_value={
                    "ok": True,
                    "handled": True,
                    "replyText": "🟡 **无法撤回**\n\n当前存档共有 #2 楼，最多可撤回 2 步。",
                    "resetAgySession": False,
                }
            ),
        ):
            res_reject = await tavern_rp.handle_rp_slash_command("/rollback 5", str(self.session))
        self.assertIn("无法撤回", res_reject)
        self.assertTrue(marker.exists())

        with mock.patch.object(
            tavern_rp,
            "call_tavern",
            new=mock.AsyncMock(
                return_value={
                    "ok": True,
                    "handled": True,
                    "replyText": "🟢 **已撤回 2 楼**\n\n- 撤回楼层：`#1` ~ `#2`",
                    "resetAgySession": True,
                }
            ),
        ):
            res_ok = await tavern_rp.handle_rp_slash_command("/rollback 2", str(self.session))
        self.assertIn("已撤回 2 楼", res_ok)
        self.assertFalse(marker.exists())

    async def test_v1260_agy_retry_success_and_uncommitted_floor_auto_restore(self):
        self.enable(True)
        marker = self.session / ".initialized.agy"
        marker.write_text("init", encoding="utf-8")
        seen_cmds = []

        async def fake_call_ok(cmd, *args, **kwargs):
            seen_cmds.append(cmd)
            if cmd == "prepare-retry":
                return {
                    "ok": True,
                    "storyKey": "card-1",
                    "expectedCardId": "card-1",
                    "expectedTurnCount": 1,
                    "effectiveUserInput": "推开暗门探查",
                    "removedTurn": {"turnId": "t2", "index": 2},
                    "previousSession": {"turnCount": 2},
                }
            raise AssertionError(f"unexpected {cmd}")

        runner_ok = mock.AsyncMock(
            return_value=RunResult(
                text="✦ **星辰老板** · `#2`\n\n暗门缓缓打开。",
                extra_texts=("🎯 **可选行动**\n\n1. 走进去",),
                backend="agy",
            )
        )
        with mock.patch.object(tavern_rp, "call_tavern", side_effect=fake_call_ok):
            res = await tavern_rp.execute_rp_retry("", str(self.session), runner_ok)
        self.assertFalse(marker.exists())
        runner_ok.assert_awaited_once_with("推开暗门探查")
        self.assertEqual(seen_cmds, ["prepare-retry"])
        self.assertIn("暗门缓缓打开", res.text)
        self.assertEqual(len(res.extra_texts), 1)

        seen_cmds.clear()

        async def fake_call_restore(cmd, *args, **kwargs):
            seen_cmds.append(cmd)
            if cmd == "prepare-retry":
                return {
                    "ok": True,
                    "storyKey": "card-1",
                    "expectedCardId": "card-1",
                    "expectedTurnCount": 1,
                    "effectiveUserInput": "推开暗门探查",
                    "removedTurn": {"turnId": "t2", "index": 2},
                    "previousSession": {"turnCount": 2},
                }
            if cmd == "restore-retry-turn":
                return {"ok": True, "storyKey": "card-1", "restoredTurnIndex": 2, "turnCount": 2}
            raise AssertionError(f"unexpected {cmd}")

        runner_no_floor = mock.AsyncMock(
            return_value=RunResult(
                text="⚪ **酒馆 RP**\n本轮未能生成有效剧情楼层，请重试或查看 `/last`。",
                backend="agy",
            )
        )
        with mock.patch.object(tavern_rp, "call_tavern", side_effect=fake_call_restore):
            res_restored = await tavern_rp.execute_rp_retry("", str(self.session), runner_no_floor)
        self.assertEqual(seen_cmds, ["prepare-retry", "restore-retry-turn"])
        self.assertIn("已为你自动恢复原楼层，历史进度未丢失", res_restored.text)


class TavernRuntimeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.root = Path(td.name)
        self.session = self.root / "session"
        self.session.mkdir()
        self.plugin = self.root / "plugin"
        self.plugin.mkdir()
        (self.plugin / "dist").mkdir()
        (self.plugin / "plugin.json").write_text("host")
        (self.plugin / "sidecars").mkdir()
        (self.plugin / "sidecars" / "secret").write_text("host")
        self.env = mock.patch.dict(os.environ, {"WECHATBRIDGE_TAVERN_PLUGIN_ROOT": str(self.plugin), "WECHATBRIDGE_TAVERN_DATA_DIR": str(self.root / "data")})
        self.env.start()
        self.addCleanup(self.env.stop)

    async def test_mount_skips_sidecars_aligns_data_and_never_deletes_host(self):
        tavern_rp.ensure_tavern_runtime(str(self.session), True)
        wrapper = self.session / ".gemini/config/plugins/tavern-in-agy"
        self.assertTrue((wrapper / "plugin.json").is_symlink())
        self.assertFalse((wrapper / "sidecars").exists())
        self.assertEqual((wrapper / "plugin.json").read_text(), "host")
        self.assertEqual((self.plugin / "plugin.json").read_text(), "host")
        alias = self.session / ".gemini/antigravity-cli/plugin_data/tavern-in-agy"
        self.assertEqual(os.path.realpath(alias), os.path.realpath(self.root / "data"))
        cfg = json.loads((self.session / ".gemini/config/config.json").read_text())
        self.assertEqual(cfg["plugins"]["tavern-in-agy"]["enabled"], True)
        (wrapper / ".runtime-data-dir").write_text("private pointer")
        (wrapper / "unknown-user-file").write_text("preserve")
        tavern_rp.ensure_tavern_runtime(str(self.session), False)
        self.assertFalse((wrapper / "plugin.json").exists())
        self.assertFalse((wrapper / ".runtime-data-dir").exists())
        self.assertTrue((wrapper / "unknown-user-file").exists())
        self.assertTrue((self.plugin / "plugin.json").is_file())
        self.assertEqual((self.plugin / "sidecars" / "secret").read_text(), "host")
        self.assertTrue(alias.is_symlink())
        self.assertTrue((self.root / "data").is_dir())
        cfg = json.loads((self.session / ".gemini/config/config.json").read_text())
        self.assertEqual(cfg["plugins"]["tavern-in-agy"]["enabled"], False)

    async def test_off_never_writes_config_without_tavern_plugin(self):
        cfg = self.session / ".gemini/config/config.json"
        cfg.parent.mkdir(parents=True)
        original = json.dumps({"plugins": {"swarm": {"enabled": True}}}, indent=2)
        cfg.write_text(original)
        os.utime(cfg, (1700000000, 1700000000))
        before = cfg.stat()
        tavern_rp.ensure_tavern_runtime(str(self.session), False)
        after = cfg.stat()
        self.assertEqual(cfg.read_text(), original)
        self.assertEqual(after.st_mtime_ns, before.st_mtime_ns)

    async def test_links_and_config_refuse_escape_and_preserve_other_plugins(self):
        cfg = self.session / ".gemini/config/config.json"
        cfg.parent.mkdir(parents=True)
        cfg.write_text(json.dumps({"plugins": {"swarm": {"enabled": True}}}))
        tavern_rp.ensure_tavern_runtime(str(self.session), True)
        parsed = json.loads(cfg.read_text())
        self.assertEqual(parsed["plugins"]["swarm"], {"enabled": True})
        (self.session / ".gemini/config/plugins/tavern-in-agy/plugin.json").unlink()
        (self.session / ".gemini/config/plugins/tavern-in-agy/plugin.json").write_text("local")
        with self.assertRaises(ValueError):
            tavern_rp.ensure_tavern_runtime(str(self.session), True)
        self.assertEqual((self.plugin / "plugin.json").read_text(), "host")
        other = self.root / "elsewhere"
        other.mkdir()
        (other / "plugin.json").write_text("elsewhere")
        (self.session / ".gemini/config/plugins/tavern-in-agy/plugin.json").unlink()
        (self.session / ".gemini/config/plugins/tavern-in-agy/plugin.json").symlink_to(other / "plugin.json")
        tavern_rp.ensure_tavern_runtime(str(self.session), False)
        self.assertEqual((other / "plugin.json").read_text(), "elsewhere")
        self.assertEqual(tavern_rp.with_node_heap_cap("--trace --max-old-space-size=64"), "--trace --max-old-space-size=128")


class TavernMessageTests(TavernFixture, unittest.IsolatedAsyncioTestCase):
    async def test_asset_media_confirmations_and_unsupported_preserve_marker(self):
        marker = self.session / ".initialized.agy"
        cases = (
            ({"ok": True, "assetType": "preset", "presetName": "多段测试", "promptCount": 2},
             ("预设已导入并激活", "多段测试", "2", "/preset")),
            ({"ok": True, "assetType": "lorebook", "lorebookName": "外部设定", "entryCount": 3, "activeCount": 1},
             ("世界书已导入并启用", "外部设定", "3", "/lorebook")),
            ({"ok": True, "assetType": "regex", "names": ["清理标签"], "importedCount": 1, "totalCount": 2},
             ("正则脚本已导入", "清理标签", "1", "2", "/regex")),
            ({"ok": False, "code": "UNSUPPORTED_JSON", "message": "/private/secret stack"},
             ("未能识别", "角色卡", "预设", "世界书", "正则", "第三方 ST 插件")),
        )
        for response, snippets in cases:
            with self.subTest(asset=response.get("assetType", "unsupported")):
                marker.write_text("initialized")
                with mock.patch.object(tavern_rp, "call_tavern", new=mock.AsyncMock(return_value=response)) as call:
                    reply = await tavern_rp.try_handle_rp_media(
                        str(self.root / "asset.json"), file_name="asset.json", kind="file",
                        caption="", session_dir=str(self.session))
                    call.assert_awaited_once_with("import-card", "--file", str(self.root / "asset.json"),
                                                 "--name", "asset.json", "--kind", "file", session_dir=str(self.session))
                self.assertEqual(marker.exists(), not response["ok"])
                for snippet in snippets:
                    self.assertIn(snippet, reply)
                self.assertNotIn("/private", reply)
                self.assertNotIn("stack", reply)
                self.assertNotIn(str(self.root), reply)

    async def test_rp_media_png_json_compressed_and_invalid(self):
        from wechatbridge import message_flow
        from wechatbridge.media import MediaItem
        png = self.root / "card.png"
        png.write_bytes(b"\x89PNG\r\n\x1a\ncard")
        jpg = self.root / "compressed.jpg"
        jpg.write_bytes(b"\xff\xd8\xff\xe0jpeg")
        card_json = self.root / "card.json"
        card_json.write_text('{"spec":"chara_card_v2"}')
        plain_json = self.root / "plain.json"
        plain_json.write_text('{"hello":"world"}')
        self.enable()
        gate = mock.AsyncMock(return_value=("正常", []))
        send = mock.AsyncMock(return_value=True)
        async def fake_flush(*args, **kwargs):
            return None
        async def fake_notify(fn, user):
            return None
        def fake_attr(name, default=None):
            return {
                "send_to_user": send,
                "gate_and_run": gate,
                "get_session_dir": lambda: str(self.session),
                "flush_pending_replies": fake_flush,
                "maybe_notify_admin": fake_notify,
                "prepare_media_validation": lambda kind, media: None,
                "send_succeeded": lambda r: True,
                "_sanitize_prompt_at_paths": lambda t, s, extra_roots=None: t,
                "_sanitize_display_filename": lambda s: s,
                "_run_llm_with_guard": mock.AsyncMock(return_value=("正常", [])),
            }.get(name, default)
        with mock.patch.object(message_flow, "_main_attr", side_effect=fake_attr), \
             mock.patch.object(message_flow.inbound_media, "resolve_authorized_add_dirs", return_value=[]), \
             mock.patch.object(message_flow, "_record_source_msg_ids"), \
             mock.patch.object(message_flow, "_record_media"), \
             mock.patch.object(message_flow, "_record_inbound_ref_ids"):
            responses = {
                str(png): {"ok": True, "assetType": "card", "cardName": "PNG角色", "greetingPreview": "你好"},
                str(card_json): {"ok": True, "assetType": "card", "cardName": "JSON角色", "greetingPreview": "欢迎"},
                str(jpg): {"ok": False, "code": "WECHAT_IMAGE_COMPRESSED"},
                str(plain_json): {"ok": False, "code": "UNSUPPORTED_JSON"},
            }
            async def fake_call(cmd, *args, session_dir=""):
                self.assertEqual(cmd, "import-card")
                file_arg = args[args.index("--file") + 1]
                return responses[file_arg]
            for path, name, kind, caption in (
                (png, "card.png", "file", ""), (card_json, "card.json", "file", ""),
                (jpg, "", "image", ""), (plain_json, "plain.json", "file", ""),
            ):
                self.enable()
                gate.reset_mock()
                send.reset_mock()
                media = MediaItem(kind=kind, local_path=str(path))
                dl = mock.AsyncMock(return_value=(str(path), path.stat().st_size, path.suffix[1:], media))
                msg = {"from_user_id": "u", "context_token": "ctx", "item_list": []}
                with mock.patch.object(tavern_rp, "call_tavern", side_effect=fake_call), \
                     mock.patch.object(message_flow.inbound_media, "download_and_save_media", new=dl), \
                     mock.patch.object(message_flow, "_extract_msg_parts", return_value=(
                         caption, None, None, name, "", False, "", 1, 1, 0, "", None, 0, None, False,
                         kind, {"aes_key": "fixture"} if kind == "image" else None,
                     )):
                    await message_flow._process_message_body_inner(None, msg)
                gate.assert_not_awaited()
                sent_text = send.await_args.args[1]
                if path == png:
                    self.assertIn("角色卡已导入并激活", sent_text)
                    self.assertIn("PNG角色", sent_text)
                elif path == card_json:
                    self.assertIn("角色卡已导入并激活", sent_text)
                    self.assertIn("JSON角色", sent_text)
                elif path == jpg:
                    self.assertIn("压缩", sent_text)
                else:
                    self.assertIn("未能识别", sent_text)
                self.assertNotIn(str(self.root), sent_text)
            self.assertFalse((self.session / ".initialized.agy").exists())
            with mock.patch.object(tavern_rp, "call_tavern", new=mock.AsyncMock(return_value={"ok": True, "cardName": "卡", "greetingPreview": "开场"})):
                imported = await tavern_rp.try_handle_rp_media(str(png), file_name="card.png", kind="file", caption="", session_dir=str(self.session))
                self.assertIn("卡", imported)
                self.assertFalse((self.session / ".initialized.agy").exists())
                self.assertFalse(gate.await_count)
        with mock.patch.object(tavern_rp, "call_tavern", new=mock.AsyncMock(return_value={"ok": False, "code": "WECHAT_IMAGE_COMPRESSED"})) as call:
            guide = await tavern_rp.try_handle_rp_media(str(jpg), file_name="", kind="image", caption="", session_dir=str(self.session))
            self.assertIn("压缩", guide)
            self.assertIn("＋ → 文件", guide)
            call.assert_awaited_once()


    async def test_rp_media_single_and_batch_in_reply_phase_caption_and_ref_isolation(self):
        from wechatbridge import message_flow
        import types
        self.enable()
        # RP mode skips ref_index recording.
        with mock.patch("wechatbridge.ref_index.record_ref_messages", side_effect=AssertionError("ref_index touched")):
            message_flow._record_inbound_ref_ids({"msg_id": "1"}, ("私密台词", None, None, "", "", False))
        # Image with caption and WECHAT_IMAGE_COMPRESSED returns None (pass-through for vision).
        jpg = self.root / "photo.jpg"
        jpg.write_bytes(b"\xff\xd8\xff\xe0jpeg")
        with mock.patch.object(tavern_rp, "call_tavern", new=mock.AsyncMock(return_value={"ok": False, "code": "WECHAT_IMAGE_COMPRESSED"})):
            self.assertIsNone(await tavern_rp.try_handle_rp_media(
                str(jpg), file_name="", kind="image", caption="看看这张图", session_dir=str(self.session)))
        # Single message: file import with caption sets in_reply_phase and forwards caption to _gate_and_run.
        card = self.root / "c.json"
        card.write_text('{"spec":"chara_card_v2","data":{"name":"角色","description":"d"}}')
        active_run = types.SimpleNamespace(in_reply_phase=False)
        gate = mock.AsyncMock(return_value=("开场回复", []))
        send = mock.AsyncMock(return_value=True)
        async def noop(*a, **kw):
            return None
        def fake_attr(name, default=None):
            return {
                "send_to_user": send,
                "gate_and_run": gate,
                "get_session_dir": lambda: str(self.session),
                "flush_pending_replies": noop,
                "maybe_notify_admin": noop,
                "prepare_media_validation": lambda kind, media: None,
                "send_succeeded": lambda r: True,
                "_sanitize_prompt_at_paths": lambda t, s, extra_roots=None: t,
                "_sanitize_display_filename": lambda s: s,
                "_active_run": active_run,
            }.get(name, default)
        media = MediaItem(kind="file", local_path=str(card))
        dl = mock.AsyncMock(return_value=(str(card), card.stat().st_size, "json", media))
        msg = {"from_user_id": "u", "context_token": "ctx", "item_list": []}
        with mock.patch.object(message_flow, "_main_attr", side_effect=fake_attr), \
             mock.patch.object(message_flow.inbound_media, "resolve_authorized_add_dirs", return_value=[]), \
             mock.patch.object(message_flow.inbound_media, "download_and_save_media", new=dl), \
             mock.patch.object(message_flow, "_record_source_msg_ids"), \
             mock.patch.object(message_flow, "_record_media"), \
             mock.patch.object(tavern_rp, "call_tavern", new=mock.AsyncMock(return_value={"ok": True, "assetType": "card", "cardName": "角色", "greetingPreview": "hi"})), \
             mock.patch.object(message_flow, "_extract_msg_parts", return_value=(
                 "直接开聊", None, None, "c.json", "", False, "", 1, 0, 1, "", None, 0, None, False, "file", None,
             )):
            await message_flow._process_message_body_inner(None, msg)
        self.assertTrue(active_run.in_reply_phase)
        gate.assert_awaited_once()
        self.assertIn("直接开聊", gate.await_args.args[3])
        self.assertNotIn("@" + str(card), gate.await_args.args[3])

    async def test_multi_bubble_sequential_send_and_non_rp_zero_regression(self):
        from wechatbridge import message_flow
        import types

        async def noop(*a, **kw):
            return None

        def make_fake_attr(send, gate, send_ok_fn=lambda r: bool(r)):
            active_run = types.SimpleNamespace(in_reply_phase=False)
            def fake_attr(name, default=None):
                return {
                    "send_to_user": send,
                    "gate_and_run": gate,
                    "get_session_dir": lambda: str(self.session),
                    "flush_pending_replies": noop,
                    "maybe_notify_admin": noop,
                    "prepare_media_validation": lambda kind, media: None,
                    "send_succeeded": send_ok_fn,
                    "_sanitize_prompt_at_paths": lambda t, s, extra_roots=None: t,
                    "_sanitize_display_filename": lambda s: s,
                    "_active_run": active_run,
                }.get(name, default)
            return fake_attr

        msg = {"from_user_id": "u", "context_token": "ctx", "item_list": []}
        # 1) RP text turn returns RunResult with extra_texts -> sends 2 bubbles sequentially.
        self.enable(True)
        send = mock.AsyncMock(return_value=True)
        rp_res = RunResult(text="✦ **角色** · `#2`\n\n正文内容", extra_texts=("📋 **状态栏**\n\n- **地点**：`大堂`",))
        gate = mock.AsyncMock(return_value=rp_res)
        with mock.patch.object(message_flow, "_main_attr", side_effect=make_fake_attr(send, gate)), \
             mock.patch.object(message_flow, "_extract_msg_parts", return_value=(
                 "前进", None, None, "", "", False, "", 0, 0, 0, "", None, 0, None, False, "", None,
             )):
            await message_flow._process_message_body_inner(None, msg)
        self.assertEqual([c.args[1] for c in send.await_args_list], [rp_res.text, rp_res.extra_texts[0]])

        # 2) RP slash /last returns RunResult with extra_texts -> sends 2 bubbles sequentially.
        send.reset_mock()
        with mock.patch.object(message_flow, "_main_attr", side_effect=make_fake_attr(send, gate)), \
             mock.patch.object(message_flow, "_handle_slash", new=mock.AsyncMock(return_value=rp_res)), \
             mock.patch.object(message_flow, "_extract_msg_parts", return_value=(
                 "/last", None, None, "", "", False, "", 0, 0, 0, "", None, 0, None, False, "", None,
             )):
            await message_flow._process_message_body_inner(None, msg)
        self.assertEqual([c.args[1] for c in send.await_args_list], [rp_res.text, rp_res.extra_texts[0]])

        # 3) Batch body sends extra_texts sequentially and marks rec.send_ok=False if bubble 2 fails.
        send_fail_second = mock.AsyncMock(side_effect=[True, False])
        rec = postrun.TurnRecord()
        batch_msgs = [
            {"from_user_id": "u", "context_token": "ctx", "item_list": [{"type": 1, "text_item": {"text": "你好"}}]},
            {"from_user_id": "u", "context_token": "ctx", "item_list": [{"type": 1, "text_item": {"text": "继续"}}]},
        ]
        with mock.patch.object(message_flow, "_main_attr", side_effect=make_fake_attr(send_fail_second, gate)), \
             mock.patch.object(message_flow, "_current_rec", return_value=rec):
            await message_flow._process_batch_body(None, batch_msgs)
        self.assertEqual([c.args[1] for c in send_fail_second.await_args_list], [rp_res.text, rp_res.extra_texts[0]])
        self.assertFalse(rec.send_ok)

        # 4) Non-RP mode returns standard RunResult (no extra_texts) -> single bubble, zero regression.
        self.enable(False)
        send.reset_mock()
        normal_res = RunResult(text="普通模式回复")
        gate_normal = mock.AsyncMock(return_value=normal_res)
        with mock.patch.object(message_flow, "_main_attr", side_effect=make_fake_attr(send, gate_normal)), \
             mock.patch.object(message_flow, "_extract_msg_parts", return_value=(
                 "帮我查天气", None, None, "", "", False, "", 0, 0, 0, "", None, 0, None, False, "", None,
             )):
            await message_flow._process_message_body_inner(None, msg)
        self.assertEqual([c.args[1] for c in send.await_args_list], ["普通模式回复"])

    async def test_multi_bubble_mid_failure_enqueues_remaining_in_order(self):
        from wechatbridge import message_flow, outbox as outbox_mod

        sent_calls = []

        async def fake_send(client, text, *, context_token="", to_user=""):
            sent_calls.append(text)
            if len(sent_calls) == 2:
                return None  # simulate failure on bubble #2 (already queued by real send_to_user)
            return {"ret": 0}

        enqueued = []

        def fake_append(item):
            enqueued.append(item)

        with mock.patch.object(outbox_mod, "_outbox_append", side_effect=fake_append):
            ok = await message_flow._send_bubbles_in_order(
                fake_send,
                lambda res: bool(res),
                None,
                "第一幕气泡",
                ("第二幕气泡", "第三幕气泡", "📋 状态栏气泡"),
                context_token="ctx",
                to_user="u1",
            )

        self.assertFalse(ok)
        # Bubble #3 and #4 must NOT be sent directly after #2 failed; they must enter outbox in exact order.
        self.assertEqual(sent_calls, ["第一幕气泡", "第二幕气泡"])
        self.assertEqual(
            [item["text"] for item in enqueued],
            ["第三幕气泡", "📋 状态栏气泡"],
        )

class TavernNodeTests(unittest.IsolatedAsyncioTestCase):
    """Run real Node with isolated fixture ESM adapters; no installed Tavern or network needed."""
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.root = Path(td.name)
        self.plugin = self.root / "plugin"
        self.session = self.root / "session"
        self.session.mkdir()
        self.data = self.root / "data"
        dist = self.plugin / "dist"
        (dist / "core").mkdir(parents=True)
        (dist / "agy").mkdir()
        (self.plugin / "plugin.json").write_text("{}")
        # Adapters implement the tested protocol's real persistence shapes, but are NOT upstream modules.
        (dist / "core/storage.js").write_text('''
import fs from 'node:fs'; import path from 'node:path';
export class TavernStorage {
  constructor(dir) { this.rootDir = dir; fs.mkdirSync(dir, {recursive:true}); }
  file(n) { return path.join(this.rootDir, n); }
  read(n, d) { try { return JSON.parse(fs.readFileSync(this.file(n), 'utf8')); } catch { return d; } }
  write(n, v) { fs.mkdirSync(path.dirname(this.file(n)), {recursive:true}); fs.writeFileSync(this.file(n), JSON.stringify(v)); }
  getConfig() { return { enabled:false, activeCardId:null, activeChatSlots:{}, activeGreetingIndices:{}, activeLorebookIds:[], userName:'用户', imBridge:{outputFormat:{mode:'clean'}}, ...this.read('config.json', {}) }; }
  saveConfig(p) { const c = {...this.getConfig(), ...p}; this.write('config.json', c); return c; }
  getSession(id) { return {conversationId:id, statData:{}, state:{}, ...this.read('sessions/'+id+'.json', {})}; }
  saveSession(s) { this.write('sessions/'+s.conversationId+'.json', s); return s; }
  getCard(id) { return this.read('cards/'+id+'.json', null); }
  saveCard(c) { fs.mkdirSync(this.file('cards'), {recursive:true}); this.write('cards/'+c.id+'.json', c); return c; }
  listCards() { try { return fs.readdirSync(this.file('cards')).map(f => this.read('cards/'+f)); } catch { return []; } }
  getPreset(id) { return this.read('presets/'+id+'.json', null); }
  savePreset(p) { this.write('presets/'+p.id+'.json', p); }
  listPresets() { try { return fs.readdirSync(this.file('presets')).map(f => this.read('presets/'+f)); } catch { return []; } }
  deletePreset(id) { fs.unlinkSync(this.file('presets/'+id+'.json')); }
  getLorebook(id) { return this.read('lorebooks/'+id+'.json', null); }
  saveLorebook(b) { this.write('lorebooks/'+b.id+'.json', b); }
  listLorebooks() { try { return fs.readdirSync(this.file('lorebooks')).map(f => this.read('lorebooks/'+f)); } catch { return []; } }
  deleteLorebook(id) { fs.unlinkSync(this.file('lorebooks/'+id+'.json')); }
  getGlobalRegexScripts() { return this.read('regex.json', []); }
  saveGlobalRegexScripts(s) { this.write('regex.json', s); }
  getImSecrets() { return {telegramBotToken:'disk-secret-must-not-use'}; }
  getImRuntime() { return {}; }
  updateImRuntime(u) { return u({}); }
  setPendingFork(f) { this.write('pending-fork.json', f); }
  consumePendingFork() { const p=this.file('pending-fork.json'); if(fs.existsSync(p))fs.unlinkSync(p); }
}
''')
        (dist / "core/story-log.js").write_text('''
import fs from 'node:fs'; import path from 'node:path';
export function resolveStoryKey(cardId, slotId='default') { return slotId === 'default' ? cardId : cardId + '__slot_' + slotId; }
export class StoryLogStore {
  constructor(dir) { this.dir = path.join(dir, 'stories'); fs.mkdirSync(this.dir, {recursive:true}); }
  p(k) { return path.join(this.dir, k.replace(/[^a-zA-Z0-9_\-\u4e00-\u9fa5]/g, '_') + '.jsonl'); }
  readTurns(k) { try { return fs.readFileSync(this.p(k), 'utf8').split('\\n').filter(Boolean).map(l => JSON.parse(l)); } catch { return []; } }
  createSlot(cardId) { const slotId=String(Date.now()); const storyKey=resolveStoryKey(cardId,slotId); fs.writeFileSync(this.p(storyKey),''); return {slotId, storyKey}; }
  listSlots(cardId, activeSlotId='default') { return [{slotId:'default', storyKey:resolveStoryKey(cardId), label:'存档 1'}]; }
}
''')
        (dist / "core/types.js").write_text("export function createDefaultState() { return {location:'', timeOfDay:'', mood:'', outfit:'', affection:0}; }")
        (dist / "core/mvu-engine.js").write_text('''
export function extractInitVarFromLorebooks() { return {hp:1}; }
export function extractInitVarFromText() { return {hp:2}; }
export function mergeInitVarDefaults(a,b) { return {...a,...b}; }
export function applyMvuUpdates(a) { return {statData:a}; }
''')
        (dist / "core/card-parser.js").write_text('''
export function parseCharacterCardJson(raw, opts) {
  const d = raw.data || raw;
  return { id:'id-' + d.name, name:d.name || opts.fallbackName, firstMessage:d.first_mes || '', embeddedLorebook:d.character_book, alternateGreetings:[], regexScripts:[] };
}
export function parseCharacterCardPng(bytes, name) {
  let off = 8, meta = {};
  while (off + 12 <= bytes.length) {
    const len = bytes.readUInt32BE(off);
    const end = off + 8 + len;
    if (end + 4 > bytes.length) break;
    if (bytes.toString('ascii', off + 4, off + 8) === 'tEXt') {
      const data = bytes.subarray(off + 8, end);
      const nul = data.indexOf(0);
      const key = data.toString('latin1', 0, nul).toLowerCase();
      if (nul > 0 && (key === 'chara' || key === 'ccv3')) meta[key] = data.toString('latin1', nul + 1);
    }
    off = end + 4;
  }
  const raw = meta.ccv3 ?? meta.chara;
  return parseCharacterCardJson(JSON.parse(Buffer.from(raw, 'base64').toString('utf8')), {fallbackName:name});
}
''')
        (dist / "core/preset-parser.js").write_text('''
export function parsePresetJson(raw, opts) {
  if (arguments.length !== 2 || typeof opts?.name !== 'string') throw new Error('preset signature mismatch');
  if (raw?.broken) throw new Error('broken preset');
  return {id:'preset-' + (raw.name || opts.name), name:raw.name || opts.name, prompts:raw.prompts};
}
''')
        (dist / "core/lorebook-engine.js").write_text('''
export function parseLorebookJson(raw, fallbackName='Imported Lorebook', id) {
  if (arguments.length !== 2 || typeof fallbackName !== 'string') throw new Error('lorebook signature mismatch');
  if (raw?.broken) throw new Error('broken lorebook');
  return {id:id || 'book-' + (raw.name || fallbackName), name:raw.name || fallbackName, entries:Object.values(raw.entries)};
}
''')
        (dist / "core/regex-parser.js").write_text('''
export function isRegexImportJson(raw) {
  return !!raw && (Array.isArray(raw) ? raw.some(s => s?.scriptName && s?.findRegex) :
    !!(raw.scriptName && raw.findRegex) || Array.isArray(raw.scripts));
}
export function parseRegexImportJson(raw) {
  if (raw?.broken) throw new Error('broken regex');
  return (Array.isArray(raw) ? raw : raw.scripts || [raw]).map(s => ({...s, id:s.id || 'regex-' + s.scriptName}));
}
''')
        (dist / "core/im-formatter.js").write_text('''
export function stripHtmlWidgetsFromText(s) { return s.replace(/<script>[\\s\\S]*?<\\/script>/g, '').trim(); }
export function stripCustomXmlTags(s) { return s.replace(/<(status|state|summary|meta)>[\\s\\S]*?<\\/\\1>/g, '').replace(/<[^>]+>/g, '').trim(); }
export function formatImTurnOutput({turn, charName}) { return { text:'✦ ' + charName + ' · 第 #' + turn.index + ' 楼\\n' + turn.narrative }; }
export function extractThinkingBlocks(s) {
  const blocks = [];
  const stripped = String(s || '').replace(/<(thinking|thought)>([\\s\\S]*?)<\\/\\1>/gi, (_m, _t, inner) => { blocks.push(inner.trim()); return ''; }).trim();
  return { thinking: blocks.join('\\n\\n'), stripped };
}
''')
        (dist / "core/writer-lease.js").write_text("export function clearAllLeases(s) { s.writerLease = undefined; }")
        (dist / "core/story-turn-handoff.js").write_text("export function clearTurnHandoff(s) { s.handoffCleared = true; } export function clearPlotHandoff() {}")
        (dist / "agy/im-commands.js").write_text('''
import fs from 'node:fs';
export async function tryHandleImSlashCommand(storage, msg, fetchImpl) {
  console.log('noisy upstream log must go to stderr');
  const imCfg = storage.getConfig().imBridge;
  if (imCfg?.telegram?.apiBaseUrl !== 'https://api.telegram.org') {
    return true;
  }
  if (msg.text.startsWith('/rollback')) {
    const cfg = storage.getConfig();
    const safe = String(cfg.activeCardId).replace(/[^a-zA-Z0-9_\-\u4e00-\u9fa5]/g, '_');
    const p = storage.rootDir + '/stories/' + safe + '.jsonl';
    const lines = fs.existsSync(p) ? fs.readFileSync(p, 'utf8').trim().split('\\n').filter(Boolean) : [];
    if (!lines.length) {
      await fetchImpl('https://example.invalid/sendMessage', {method:'POST', body:JSON.stringify({text:'暂无可撤回楼层'})});
      return true;
    }
    lines.pop();
    fs.writeFileSync(p, lines.length ? lines.join('\\n') + '\\n' : '');
    await fetchImpl('https://example.invalid/sendMessage', {method:'POST', body:JSON.stringify({text:'已撤回'})});
    return true;
  }
  if (msg.text.startsWith('/last')) {
    const cfg = storage.getConfig();
    const safe = String(cfg.activeCardId).replace(/[^a-zA-Z0-9_\-\u4e00-\u9fa5]/g, '_');
    const p = storage.rootDir + '/stories/' + safe + '.jsonl';
    const turn = fs.readFileSync(p, 'utf8').trim().split('\\n').map(l => JSON.parse(l)).at(-1);
    const res = await fetchImpl('https://example.invalid/sendMessage', {method:'POST', body:JSON.stringify({text:'#last '+turn.narrative})});
    await res.json();
    storage.updateImRuntime(() => ({received:true}));
    return true;
  }
  if (msg.text.startsWith('/ping')) {
    await fetchImpl('https://example.invalid/sendMessage', {method:'POST', body:JSON.stringify({text:'✦ TavernInAGY 通道在线\\n角色：星辰老板 · 存档：default · 当前楼层：#1\\nRP 绑定窗口：未绑定（请在 AGY 发送 /rp）\\n运行状态：空闲可接收指令\\n输出模式：clean（思考块=关，样式=prose）'})});
    return true;
  }
  if (msg.text.startsWith('/cards')) {
    await fetchImpl('https://example.invalid/sendMessage', {method:'POST', body:JSON.stringify({text:'cards:' + storage.listCards().map(c=>c.name).join(',')})});
    return true;
  }
  if (msg.text.startsWith('/card ')) {
    const current = storage.getConfig().activeCardId;
    const target = storage.listCards().find(c => c.id !== current) || storage.listCards()[0];
    storage.saveConfig({activeCardId:target.id});
    await fetchImpl('https://example.invalid/sendMessage', {method:'POST', body:JSON.stringify({text:'switched'})});
    return true;
  }
  if (msg.text.startsWith('/format')) {
    const cfg = storage.getConfig();
    const updated = { ...cfg.imBridge, outputFormat: { ...(cfg.imBridge?.outputFormat || {}), mode: 'fancy' } };
    storage.saveConfig({ imBridge: updated });
    await fetchImpl('https://example.invalid/sendMessage', {method:'POST', body:JSON.stringify({text:'format:' + updated.outputFormat.mode})});
    return true;
  }
  return false;
}
''')
        env = os.environ.copy()
        env.update(HOME=str(self.session), TAVERN_DATA_DIR=str(self.data),
                   WECHATBRIDGE_TAVERN_PLUGIN_ROOT=str(self.plugin))
        env.pop("NODE_OPTIONS", None)
        self.env = env

    async def cli(self, *args):
        proc = await asyncio.create_subprocess_exec(
            tavern_rp.resolve_node_bin(), str(Path(tavern_rp.__file__).with_name("tavern_bridge_cli.mjs")), *args,
            env=self.env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        out, err = await proc.communicate()
        self.assertEqual(proc.returncode, 0, err)
        return json.loads(out)

    async def cli_stdin(self, cmd, payload):
        proc = await asyncio.create_subprocess_exec(
            tavern_rp.resolve_node_bin(), str(Path(tavern_rp.__file__).with_name("tavern_bridge_cli.mjs")), cmd,
            env=self.env, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        out, err = await proc.communicate(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
        self.assertEqual(proc.returncode, 0, err)
        return json.loads(out)

    def card_json(self):
        p = self.root / "fixture-card.json"
        p.write_text('{"spec":"chara_card_v2","data":{"name":"星辰老板","description":"经营酒馆","first_mes":"欢迎<script>bad</script><status>open</status>"},"prompts":[{"content":"must remain card"}],"entries":{"0":{"content":"must remain card"}}}')
        return p

    async def test_node_protocol_status_import_png_jpeg_reject_and_rp_toggle(self):
        p = self.card_json()
        # Read-only status on missing root does not create an empty data tree.
        status = await self.cli("status")
        self.assertEqual(status["cardCount"], 0)
        self.assertFalse(self.data.exists())
        compressed = self.root / "compressed.jpg"
        compressed.write_bytes(b"\xff\xd8\xff\xe0fake")
        result = await self.cli("import-card", "--file", str(compressed), "--name", "", "--kind", "image")
        self.assertEqual(result["code"], "WECHAT_IMAGE_COMPRESSED")
        ordinary = self.root / "ordinary.json"
        ordinary.write_text('{"spec":"chara_card_v2","data":{"name":"普通 JSON"}}')
        self.assertEqual((await self.cli("import-card", "--file", str(ordinary), "--name", "ordinary.json", "--kind", "file"))["code"], "UNSUPPORTED_JSON")
        malformed = self.root / "malformed.json"
        malformed.write_text("{")
        self.assertEqual((await self.cli("import-card", "--file", str(malformed), "--name", "malformed.json", "--kind", "file"))["code"], "INVALID_JSON")
        # Valid V2 card through JSON path.
        imported = await self.cli("import-card", "--file", str(p), "--name", "fixture-card.json", "--kind", "file")
        self.assertTrue(imported["ok"])
        self.assertEqual(imported["assetType"], "card")
        self.assertEqual(imported["cardName"], "星辰老板")
        self.assertEqual(imported["greetingPreview"], "欢迎")
        cfg = json.loads((self.data / "config.json").read_text())
        self.assertEqual(cfg["writerLeaseMaxTurns"], 1)
        # Valid V2 card in a PNG tEXt chunk (PNG magic + minimal chunk, not Pillow output).
        import base64, struct, zlib
        payload = json.dumps({"spec": "chara_card_v2", "data": {"name": "PNG角色", "first_mes": "PNG开场"}}).encode()
        chunk = b"chara\x00" + base64.b64encode(payload)
        png = self.root / "fixture-card.png"
        png.write_bytes(b"\x89PNG\r\n\x1a\n" + struct.pack(">I", len(chunk)) + b"tEXt" + chunk + struct.pack(">I", zlib.crc32(b"tEXt" + chunk)) + b"\x00\x00\x00\x00IEND\xaeB`\x82")
        png_ok = await self.cli("import-card", "--file", str(png), "--name", "fixture-card.png", "--kind", "file")
        self.assertTrue(png_ok["ok"])
        self.assertEqual(png_ok["assetType"], "card")
        self.assertEqual(png_ok["cardName"], "PNG角色")
        def png_chunk(kind, data):
            return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
        corrupt_chara = b"chara\x00" + base64.b64encode(b"{not json")
        v3_payload = json.dumps({"spec": "chara_card_v3", "data": {"name": "V3角色", "first_mes": "V3开场"}}).encode()
        ccv3_chunk = b"ccv3\x00" + base64.b64encode(v3_payload)
        dual_png = self.root / "dual.png"
        dual_png.write_bytes(b"\x89PNG\r\n\x1a\n" + png_chunk(b"tEXt", corrupt_chara) +
                             png_chunk(b"tEXt", ccv3_chunk) + b"\x00\x00\x00\x00IEND\xaeB`\x82")
        dual = await self.cli("import-card", "--file", str(dual_png), "--name", "dual.png", "--kind", "file")
        self.assertTrue(dual["ok"])
        self.assertEqual(dual["cardName"], "V3角色")
        bare_png = self.root / "bare.png"
        bare_png.write_bytes(b"\x89PNG\r\n\x1a\n")
        self.assertEqual((await self.cli("import-card", "--file", str(bare_png), "--name", "", "--kind", "image"))["code"], "WECHAT_PNG_STRIPPED")
        self.assertEqual((await self.cli("import-card", "--file", str(bare_png), "--name", "bare.png", "--kind", "file"))["code"], "PNG_NO_CARD_METADATA")
        # Separate off/on persists only internal config, never reads disk IM secret.
        await self.cli("import-card", "--file", str(p), "--name", "fixture-card.json", "--kind", "file")
        self.assertTrue((await self.cli("rp-off"))["ok"])
        self.assertFalse(json.loads((self.data / "config.json").read_text())["enabled"])
        self.assertTrue((await self.cli("rp-on"))["ok"])
        self.assertFalse((self.data / "im-secrets.json").exists())
        self.assertEqual((await self.cli("pre-turn", "--first-agy-turn"))["ok"], True)

    async def import_json(self, raw, name="asset.json"):
        p = self.root / name
        p.write_text(json.dumps(raw, ensure_ascii=False))
        return await self.cli("import-card", "--file", str(p), "--name", name, "--kind", "file")

    def disk_state(self):
        return {str(p.relative_to(self.data)): p.read_bytes() for p in self.data.rglob("*") if p.is_file()}

    def seed_lease(self):
        session = self.data / "sessions/default.json"
        session.write_text(json.dumps({"conversationId": "default", "writerLease": {"owner": "old"},
                                       "activeRpConversationId": "old", "state": {}, "statData": {}}))
        (self.data / "pending-fork.json").write_text('{"cardId":"stale"}')

    def assert_reset(self):
        session = json.loads((self.data / "sessions/default.json").read_text())
        self.assertNotIn("writerLease", session)
        self.assertNotIn("activeRpConversationId", session)
        self.assertTrue(session["handoffCleared"])
        self.assertEqual(json.loads((self.data / "pending-fork.json").read_text())["cardId"], "id-星辰老板")

    async def test_preset_import_activation_and_management(self):
        await self.cli("import-card", "--file", str(self.card_json()), "--kind", "file")
        empty = await self.cli("slash", "--text", "/presets")
        self.assertTrue(empty["handled"])
        self.assertIn("暂无", empty["replyText"])
        self.seed_lease()
        result = await self.import_json({"prompts": [{"content": "system"}, {"content": "user"}],
                                         "entries": {"0": {"content": "lower priority"}}}, "多段.json")
        self.assertEqual(result, {"ok": True, "assetType": "preset", "presetId": "preset-多段",
                                  "presetName": "多段", "promptCount": 2})
        self.assertEqual(json.loads((self.data / "config.json").read_text())["activePresetId"], result["presetId"])
        self.assertEqual(len(list((self.data / "presets").glob("*.json"))), 1)
        self.assertFalse((self.data / "lorebooks").exists())
        self.assert_reset()
        listing = await self.cli("slash", "--text", "/presets")
        self.assertIn("1", listing["replyText"])
        self.assertIn("多段", listing["replyText"])
        self.assertIn("`当前`", listing["replyText"])
        self.assertFalse(listing["resetAgySession"])
        for selector in ("off", "1", "none", "多", "clear"):
            self.seed_lease()
            changed = await self.cli("slash", "--text", "/preset " + selector)
            self.assertTrue(changed["handled"])
            self.assertTrue(changed["resetAgySession"])
            active = json.loads((self.data / "config.json").read_text())["activePresetId"]
            self.assertEqual(active, None if selector in ("off", "none", "clear") else result["presetId"])
            self.assert_reset()
        before = self.disk_state()
        for selector in ("", "0", "missing"):
            rejected = await self.cli("slash", "--text", "/preset " + selector)
            self.assertTrue(rejected["handled"])
            self.assertFalse(rejected["resetAgySession"])
            self.assertEqual(self.disk_state(), before)
        empty_preset = await self.import_json({"prompts": [], "prompt_order": []}, "空预设.json")
        self.assertEqual(empty_preset["assetType"], "preset")
        self.assertEqual(empty_preset["promptCount"], 0)

    async def test_lorebook_import_activation_and_toggle(self):
        await self.cli("import-card", "--file", str(self.card_json()), "--kind", "file")
        self.assertIn("暂无", (await self.cli("slash", "--text", "/lorebooks"))["replyText"])
        self.seed_lease()
        result = await self.import_json({"name": "外部世界", "entries": {"0": {"uid": 0, "content": "设定", "key": ["城"]}}})
        self.assertEqual(result, {"ok": True, "assetType": "lorebook", "lorebookId": "book-外部世界",
                                  "lorebookName": "外部世界", "entryCount": 1, "activeCount": 1})
        self.assertEqual(json.loads((self.data / "config.json").read_text())["activeLorebookIds"], [result["lorebookId"]])
        self.assert_reset()
        # Repeat import with array entries updates the same book without duplicate activation.
        repeat = await self.import_json({"name": "外部世界", "entries": [{"keys": ["城"], "content": "新设定"}]})
        self.assertEqual(repeat["activeCount"], 1)
        self.assertEqual(len(list((self.data / "lorebooks").glob("*.json"))), 1)
        listing = await self.cli("slash", "--text", "/lorebooks")
        for snippet in ("1", "外部世界", "词条", "`已启用`"):
            self.assertIn(snippet, listing["replyText"])
        self.assertFalse(listing["resetAgySession"])
        for selector, enabled in (("1", False), ("1", True), ("off", False), ("世界", True),
                                  ("none", False), ("1", True), ("clear", False)):
            self.seed_lease()
            toggle = await self.cli("slash", "--text", "/lorebook " + selector)
            self.assertTrue(toggle["handled"])
            self.assertTrue(toggle["resetAgySession"])
            self.assertEqual(json.loads((self.data / "config.json").read_text())["activeLorebookIds"],
                             [result["lorebookId"]] if enabled else [])
            self.assert_reset()
        before = self.disk_state()
        missing = await self.cli("slash", "--text", "/lorebook missing")
        self.assertFalse(missing["resetAgySession"])
        self.assertEqual(self.disk_state(), before)

    async def test_regex_import_merge_by_id_or_name_and_read_only_list(self):
        await self.cli("import-card", "--file", str(self.card_json()), "--kind", "file")
        self.seed_lease()
        script = {"id": "r1", "scriptName": "清理", "findRegex": "x", "replaceString": "a",
                  "name": "card overlap", "description": "card", "prompts": [{"content": "preset"}],
                  "entries": {"0": {"content": "book"}}}
        result = await self.import_json(script)
        self.assertEqual(result, {"ok": True, "assetType": "regex", "importedCount": 1, "totalCount": 1, "names": ["清理"]})
        self.assertEqual(len(list((self.data / "cards").glob("*.json"))), 1)
        self.assert_reset()
        for changed in ({**script, "replaceString": "b"}, {**script, "id": "r2", "replaceString": "c"}):
            merged = await self.import_json([changed, {"id": "r3", "scriptName": "追加", "findRegex": "y"}])
            self.assertEqual(merged["importedCount"], 2)
            self.assertEqual(merged["totalCount"], 2)
            stored = json.loads((self.data / "regex.json").read_text())
            self.assertEqual([s["scriptName"] for s in stored], ["清理", "追加"])
            self.assertEqual(stored[0]["replaceString"], changed["replaceString"])
            self.assertEqual(stored[0]["id"], changed["id"])
        before = self.disk_state()
        listing = await self.cli("slash", "--text", "/regex")
        self.assertTrue(listing["handled"])
        self.assertFalse(listing["resetAgySession"])
        for snippet in ("2", "清理", "追加"):
            self.assertIn(snippet, listing["replyText"])
        self.assertEqual(self.disk_state(), before)

    async def test_unsupported_json_and_empty_regex_never_pollute_assets(self):
        await self.cli("import-card", "--file", str(self.card_json()), "--kind", "file")
        before = self.disk_state()
        for raw in ({"plugin": "third-party", "settings": {}}, {"prompts": []}, {"entries": {}},
                    {"entries": [{"setting": True}]}, [], None):
            result = await self.import_json(raw)
            self.assertFalse(result["ok"])
            self.assertEqual(result["code"], "UNSUPPORTED_JSON")
            for snippet in ("角色卡", "预设", "世界书", "正则", "第三方 ST 插件"):
                self.assertIn(snippet, result["message"])
            self.assertEqual(self.disk_state(), before)
        empty = await self.import_json({"scripts": []})
        self.assertFalse(empty["ok"])
        self.assertEqual(empty["code"], "INVALID_REGEX")
        self.assertEqual(self.disk_state(), before)

    async def test_node_slash_capture_pre_and_post_turn_contracts(self):
        # Empty store must not dispatch the model pre-turn.
        no_card = await self.cli("pre-turn")
        self.assertEqual(no_card["code"], "NO_ACTIVE_CARD")
        await self.cli("import-card", "--file", str(self.card_json()), "--name", "fixture-card.json", "--kind", "file")
        # /last returns real dispatch body, not only the acknowledgement URL; runtime is memory-only.
        p = await self.cli("pre-turn", "--first-agy-turn")
        self.assertEqual(p["beforeCount"], 0)
        self.assertFalse((self.data / "im-secrets.json").exists())
        self.assertFalse((self.data / "im-runtime.json").exists())
        turns = [{"turnId": "turn-1", "index": 1, "userMessage": "你好", "narrative": "初遇"}]
        safe_key = __import__("re").sub(r"[^a-zA-Z0-9_\-\u4e00-\u9fa5]", "_", p["storyKey"])
        (self.data / "stories" / (safe_key + ".jsonl")).write_text(json.dumps(turns[0]) + "\n")
        post = await self.cli("post-turn", "--story-key", p["storyKey"], "--before-count", "0", "--before-turn-id", "")
        self.assertEqual(post["formattedText"], "✦ **星辰老板** · `#1`\n\n初遇")
        last = await self.cli("slash", "--text", "/last")
        self.assertTrue(last["handled"])
        self.assertEqual(last["replyText"], post["formattedText"])
        cards = await self.cli("slash", "--text", "/cards")
        self.assertIn("星辰老板", cards["replyText"])
        cfg_path = self.data / "config.json"
        cfg_disk = json.loads(cfg_path.read_text())
        cfg_disk["imBridge"] = {"enabled": False, "provider": "wechat", "outputFormat": {"mode": "clean"}}
        cfg_path.write_text(json.dumps(cfg_disk))
        fmt = await self.cli("slash", "--text", "/format")
        self.assertTrue(fmt["handled"])
        self.assertEqual(fmt["replyText"], "format:fancy")
        cfg_after = json.loads(cfg_path.read_text())
        self.assertIs(cfg_after["imBridge"]["enabled"], False)
        self.assertEqual(cfg_after["imBridge"]["provider"], "wechat")
        self.assertEqual(cfg_after["imBridge"]["outputFormat"]["mode"], "fancy")
        cfg_disk["imBridge"] = {"outputFormat": {"mode": "clean"}}
        cfg_path.write_text(json.dumps(cfg_disk))
        await self.cli("slash", "--text", "/format")
        cfg_absent = json.loads(cfg_path.read_text())
        self.assertNotIn("enabled", cfg_absent["imBridge"])
        self.assertNotIn("provider", cfg_absent["imBridge"])
        second = self.root / "second.json"
        second.write_text('{"spec":"chara_card_v2","data":{"name":"第二张","description":"x"}}')
        await self.cli("import-card", "--file", str(second), "--name", "second.json", "--kind", "file")
        switched = await self.cli("slash", "--text", "/card 1")
        self.assertTrue(switched["resetAgySession"])
        self.assertEqual(switched["replyText"], "switched")
        self.assertEqual((await self.cli("post-turn", "--story-key", p["storyKey"], "--before-count", "1", "--before-turn-id", "turn-1"))["hasNewTurn"], False)


    async def test_node_hardening_stdout_rollback_lease_restore_telegram_url_and_invalid_assets(self):
        # Seed custom lease limits before rp-on and verify rp-off restores them.
        self.data.mkdir(parents=True, exist_ok=True)
        cfg_path = self.data / "config.json"
        cfg_path.write_text(json.dumps({
            "writerLeaseMaxTurns": 5,
            "plannerLeaseMaxTurns": 4,
            "imBridge": {"enabled": False, "provider": "telegram", "telegram": {"apiBaseUrl": "http://127.0.0.1:9999"}},
        }))
        self.assertTrue((await self.cli("rp-on"))["ok"])
        cfg_on = json.loads(cfg_path.read_text())
        self.assertEqual(cfg_on["writerLeaseMaxTurns"], 1)
        self.assertEqual(cfg_on["plannerLeaseMaxTurns"], 1)
        await self.cli("import-card", "--file", str(self.card_json()), "--name", "fixture-card.json", "--kind", "file")
        # Polluted telegram.apiBaseUrl must not block slash capture, and original telegram config stays intact.
        cards = await self.cli("slash", "--text", "/cards")
        self.assertTrue(cards["ok"] and cards["handled"])
        self.assertIn("星辰老板", cards["replyText"])
        fmt = await self.cli("slash", "--text", "/format")
        self.assertEqual(fmt["replyText"], "format:fancy")
        cfg_fmt = json.loads(cfg_path.read_text())
        self.assertEqual(cfg_fmt["imBridge"]["telegram"]["apiBaseUrl"], "http://127.0.0.1:9999")
        # /rollback on 0 turns must NOT reset agy session; with 1 turn it MUST reset.
        rb0 = await self.cli("slash", "--text", "/rollback")
        self.assertTrue(rb0["handled"])
        self.assertFalse(rb0["resetAgySession"])
        p = await self.cli("pre-turn", "--first-agy-turn")
        safe_key = __import__("re").sub(r"[^a-zA-Z0-9_\-\u4e00-\u9fa5]", "_", p["storyKey"])
        (self.data / "stories" / (safe_key + ".jsonl")).write_text(json.dumps({"turnId": "t1", "index": 1, "narrative": "一"}) + "\n")
        rb1 = await self.cli("slash", "--text", "/rollback")
        self.assertTrue(rb1["handled"])
        self.assertTrue(rb1["resetAgySession"])
        # Multiple presets named via opts.name can be switched by name keyword, and resetShared syncs statData.
        p1 = await self.import_json({"prompts": [{"content": "a"}]}, "科幻预设.json")
        p2 = await self.import_json({"prompts": [{"content": "b"}]}, "奇幻预设.json")
        self.assertEqual(p1["presetName"], "科幻预设")
        self.assertEqual(p2["presetName"], "奇幻预设")
        sw = await self.cli("slash", "--text", "/preset 科幻")
        self.assertTrue(sw["resetAgySession"])
        self.assertIn("科幻预设", sw["replyText"])
        fork_data = json.loads((self.data / "pending-fork.json").read_text())
        self.assertEqual(fork_data["statData"], {"hp": 2})
        # Malformed asset parsers return specific error codes instead of generic BRIDGE_ERROR.
        self.assertEqual((await self.import_json({"prompts": [{"content": "x"}], "broken": True}, "bad_p.json"))["code"], "INVALID_PRESET")
        self.assertEqual((await self.import_json({"entries": {"0": {"content": "x"}}, "broken": True}, "bad_l.json"))["code"], "INVALID_LOREBOOK")
        self.assertEqual((await self.import_json({"scriptName": "r", "findRegex": "x", "broken": True}, "bad_r.json"))["code"], "INVALID_REGEX")
        # rp-off restores backed-up lease limits.
        self.assertTrue((await self.cli("rp-off"))["ok"])
        cfg_off = json.loads(cfg_path.read_text())
        self.assertEqual(cfg_off["writerLeaseMaxTurns"], 5)
        self.assertEqual(cfg_off["plannerLeaseMaxTurns"], 4)

    async def test_wechat_markdown_turn_html_conversion_and_slash_normalization(self):
        import re
        await self.cli("import-card", "--file", str(self.card_json()), "--name", "fixture-card.json", "--kind", "file")
        cfg_path = self.data / "config.json"
        cfg = json.loads(cfg_path.read_text())
        cfg["imBridge"] = {
            "enabled": False,
            "provider": "telegram",
            "outputFormat": {
                "mode": "clean",
                "includeHeader": True,
                "includeThinking": True,
                "includeStats": True,
                "statsDetail": "basic",
                "includeOptions": True,
                "includeSummary": True,
                "stripHtmlWidgets": True,
                "stripCustomTags": True,
            },
        }
        cfg_path.write_text(json.dumps(cfg))
        p = await self.cli("pre-turn", "--first-agy-turn")
        safe_key = re.sub(r"[^a-zA-Z0-9_\-\u4e00-\u9fa5]", "_", p["storyKey"])
        turn = {
            "turnId": "md-1",
            "index": 1,
            "thought": "先看环境\n```py\nx = 1\n```\n再开口",
            "narrative": (
                "她说道：<strong>欢迎</strong>，<em>请进</em>，<s>旧规矩</s>作废，输入<code>/help</code>。"
                "<br><blockquote>雨夜微凉</blockquote><hr>"
                "```html\n<b>keep-literal</b>\n```"
            ),
            "statsSnapshot": {"timeOfDay": "子时", "location": "大堂", "mood": "平和"},
            "options": [{"label": "落座", "text": "坐到吧台前"}],
            "memorySummary": "雨夜初入酒馆。",
        }
        (self.data / "stories" / (safe_key + ".jsonl")).write_text(json.dumps(turn, ensure_ascii=False) + "\n")
        post = await self.cli("post-turn", "--story-key", p["storyKey"], "--before-count", "0", "--before-turn-id", "")
        txt = post["formattedText"]
        self.assertIn("✦ **星辰老板** · `#1`", txt)
        self.assertIn("> **思考过程**", txt)
        self.assertIsNone(re.search(r"(?m)^>\s*```", txt))
        self.assertIn("**欢迎**", txt)
        self.assertIn("*请进*", txt)
        self.assertIn("~~旧规矩~~", txt)
        self.assertIn("`/help`", txt)
        self.assertIn("> 雨夜微凉", txt)
        self.assertIn("---", txt)
        self.assertIn("```html\n", txt)
        self.assertNotIn("**keep-literal**", txt)
        self.assertNotIn("> **状态**", txt)
        self.assertNotIn("📋 **状态速览**", txt)
        self.assertNotIn("**实时状态**", txt)
        self.assertIn("**可选行动**", txt)
        self.assertIn("1. **[落座]** 坐到吧台前", txt)
        self.assertIn("> **本轮摘要**", txt)
        self.assertIsNone(re.search(r"(?m)^#{1,6}\s", txt))
        self.assertNotIn("<strong>", txt)
        # /last reuses identical WeChat Markdown renderer.
        last = await self.cli("slash", "--text", "/last")
        self.assertEqual(last["replyText"], txt)
        # /ping strips AGY-only hint and Discord style=prose.
        ping = await self.cli("slash", "--text", "/ping")
        self.assertIn("⚪ **酒馆通道状态**", ping["replyText"])
        self.assertIn("微信本地直连", ping["replyText"])
        self.assertNotIn("请在 AGY 发送 /rp", ping["replyText"])
        self.assertNotIn("样式=prose", ping["replyText"])
        self.assertIsNone(re.search(r"(?m)^#{1,6}\s", ping["replyText"]))

    async def test_custom_status_pipe_parsing_noise_filtering_and_bubble_split(self):
        import re
        await self.cli("import-card", "--file", str(self.card_json()), "--name", "fixture-card.json", "--kind", "file")
        p = await self.cli("pre-turn", "--first-agy-turn")
        guide = p.get("layoutGuide", "")
        self.assertIn("**加粗**", guide)
        self.assertIn("*斜体*", guide)
        self.assertIn("严禁使用 #/##/###", guide)
        self.assertIn("<status>", guide)

        safe_key = re.sub(r"[^a-zA-Z0-9_\-一-龥]", "_", p["storyKey"])
        turn1 = {
            "turnId": "st-1",
            "index": 1,
            "narrative": (
                "大堂的壁炉噼啪作响，你按住腰间剑柄。\n\n"
                "<status>"
                "{basic_info|YOUR_IMAGE_URL|https://cdn.example.com/p.png|portrait.webp|深秋清晨 07:50|野猪旅馆大堂|退伍边防军官|初到橡木镇}"
                "{skill_info|基础剑术|无|手弩射击}"
                "{equipment_info|半旧皮甲|无（男性）|骑兵宽剑}"
                "{body_status|无异状|呼吸略显急促|完好无异感}"
                "{contract_info|无（仅有野猪旅馆口头周租约定）}"
                "{empty_section|无|暂无|完好}"
                "{custom_mood|警觉|冷静}"
                "</status>"
            ),
        }
        turn2 = {
            "turnId": "st-2",
            "index": 2,
            "narrative": "纯剧情段落，没有任何状态栏或选项。",
        }
        story_file = self.data / "stories" / (safe_key + ".jsonl")
        story_file.write_text(json.dumps(turn1, ensure_ascii=False) + "\n", encoding="utf-8")

        post = await self.cli("post-turn", "--story-key", p["storyKey"], "--before-count", "0", "--before-turn-id", "")
        msgs = post["formattedMessages"]
        self.assertEqual(len(msgs), 1)
        b1 = msgs[0]
        self.assertIn("✦ **星辰老板** · `#1`", b1)
        self.assertIn("大堂的壁炉噼啪作响", b1)
        for leaked in (
            "<status>",
            "</status>",
            "basic_info",
            "📋 **状态速览**",
            "**实时状态**",
            "深秋清晨 07:50",
            "野猪旅馆大堂",
            "退伍边防军官",
            "custom_mood",
            "YOUR_IMAGE_URL",
        ):
            self.assertNotIn(leaked, b1)

        # /state still parses full status card on demand with noise filtered out.
        full_state = await self.cli("slash", "--text", "/state")
        self.assertTrue(full_state["handled"])
        st_text = full_state["replyText"]
        self.assertTrue(st_text.startswith("📋 **完整状态栏**"))
        self.assertIn("- **时间**：`深秋清晨 07:50` · **地点**：`野猪旅馆大堂`", st_text)
        self.assertIn("- **身份**：退伍边防军官", st_text)
        self.assertIn("- **近况**：初到橡木镇", st_text)
        self.assertIn("- **技能**：基础剑术 · 手弩射击", st_text)
        self.assertIn("- **装备**：半旧皮甲 · 骑兵宽剑", st_text)
        self.assertIn("- **身体状态**：呼吸略显急促", st_text)
        self.assertIn("- **契约**：无（仅有野猪旅馆口头周租约定）", st_text)
        self.assertIn("- **custom_mood**：警觉 · 冷静", st_text)
        for noise in ("YOUR_IMAGE_URL", "cdn.example.com", "portrait.webp", "无（男性）", "无异状", "完好无异感", "empty_section"):
            self.assertNotIn(noise, st_text)
        for bubble in msgs:
            self.assertIsNone(re.search(r"(?m)^#{1,6}\s", bubble))
            self.assertIsNone(re.search(r"(?m)^\|.*\|$", bubble))
            self.assertIsNone(re.search(r"<[a-zA-Z][^>]*>", bubble))

        # /last matches post-turn bubbles exactly.
        last = await self.cli("slash", "--text", "/last")
        self.assertEqual(last["formattedMessages"], msgs)
        self.assertEqual(last["replyText"], post["formattedText"])

        # Turn without status/options/summary yields a single bubble.
        story_file.write_text(
            json.dumps(turn1, ensure_ascii=False) + "\n" + json.dumps(turn2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        post2 = await self.cli("post-turn", "--story-key", p["storyKey"], "--before-count", "1", "--before-turn-id", "st-1")
        self.assertEqual(len(post2["formattedMessages"]), 1)
        self.assertIn("纯剧情段落", post2["formattedMessages"][0])

    async def test_custom_status_non_pipe_generic_parsing(self):
        import re
        await self.cli("import-card", "--file", str(self.card_json()), "--name", "fixture-card.json", "--kind", "file")
        p = await self.cli("pre-turn", "--first-agy-turn")
        safe_key = re.sub(r"[^a-zA-Z0-9_\-一-龥]", "_", p["storyKey"])
        turn = {
            "turnId": "np-1",
            "index": 1,
            "narrative": (
                "雾气漫过石阶。\n"
                "<status_bar>"
                "## 当前状态\n"
                "<div>- 体力：80/100</div><br>"
                "无异状\n"
                "* 理智：稳定"
                "</status_bar>"
            ),
        }
        (self.data / "stories" / (safe_key + ".jsonl")).write_text(json.dumps(turn, ensure_ascii=False) + "\n", encoding="utf-8")
        post = await self.cli("post-turn", "--story-key", p["storyKey"], "--before-count", "0", "--before-turn-id", "")
        msgs = post["formattedMessages"]
        self.assertEqual(len(msgs), 1)
        b1 = msgs[0]
        self.assertIn("雾气漫过石阶", b1)
        for leaked in ("status_bar", "📋 **状态速览**", "**实时状态**", "当前状态", "体力：80/100", "理智：稳定", "<div>"):
            self.assertNotIn(leaked, b1)
        last = await self.cli("slash", "--text", "/last")
        self.assertEqual(last["formattedMessages"], msgs)

        full = await self.cli("slash", "--text", "/state")
        self.assertTrue(full["handled"])
        st_text = full["replyText"]
        self.assertTrue(st_text.startswith("📋 **完整状态栏**"))
        self.assertIn("- 当前状态", st_text)
        self.assertIn("- 体力：80/100", st_text)
        self.assertIn("- 理智：稳定", st_text)
        self.assertNotIn("无异状", st_text)
        self.assertIsNone(re.search(r"(?m)^#{1,6}\s", st_text))
        self.assertIsNone(re.search(r"<[a-zA-Z][^>]*>", st_text))

    async def test_style_a_layout_guide_prompt_and_length_constraints(self):
        await self.cli("import-card", "--file", str(self.card_json()), "--name", "fixture-card.json", "--kind", "file")
        p = await self.cli("pre-turn", "--first-agy-turn")
        guide = p.get("layoutGuide", "")
        self.assertEqual(guide, tavern_rp.WECHAT_RP_LAYOUT_GUIDE)
        for token in (
            "方案A轻小说/剧本分层风（最高优先级输出约束）",
            "500 字左右（400~600 字）",
            "1000 字以上字数要求，一律以本条 500 字约束为准",
            "禁输出状态栏（最高优先级）",
            "不要输出 <status>...</status>、<status_bar>...</status_bar> 或任何状态栏块",
            "▸ `时间 · 地点`",
            "主线黑字",
            "**加粗**",
            "*斜体*",
            "`胶囊`",
            "`> ` 引用块",
            "`---` 分幕",
            "严禁使用 #/##/###",
            "禁用 Markdown 表格",
            "禁用 HTML 标签",
            "引用块内不嵌围栏代码块",
            "排版示范：",
            "▸ `深秋清晨 · 橡木镇酒馆`",
            "> 炉火劈啪作响",
            "“老板，这东西你从哪儿收来的？”",
        ):
            self.assertIn(token, guide)
        for obsolete in ("1200~1800 字", "2000 字气泡", "每轮剧情与 <status> 之后"):
            self.assertNotIn(obsolete, guide)

    async def test_enhance_narrative_breathing_lossless_and_markdown_safe(self):
        import re
        await self.cli("import-card", "--file", str(self.card_json()), "--name", "fixture-card.json", "--kind", "file")
        p = await self.cli("pre-turn", "--first-agy-turn")
        safe_key = re.sub(r"[^a-zA-Z0-9_\-一-龥]", "_", p["storyKey"])

        brick = (
            "酒馆大堂的木地板在夜风里发出轻微的吱呀声，炉火把墙上的影子拉得细长，桌上的麦芽酒沫早已散尽，"
            "她慢条斯理地拂去斗篷上的霜花，手指顺势扣紧了腰间的旧皮带，目光越过几张空桌落在柜台后的暗格上。"
            "“老板，昨晚那位穿灰袍的客人把黑匣留在你这儿了？”"
            "掌柜的动作猛地一僵，擦拭酒杯的抹布停在半空，浑浊的眼里闪过一丝不易察觉的慌乱，他下意识往后退了半步。"
            "“姑娘，你怕是认错地方了，这儿只卖麦芽酒。”"
            "她轻轻笑了一声，把一枚刻着北境徽记的银币按在木台上，清脆的声响让大堂瞬间安静下来。"
        )
        bold_span = (
            "**"
            + "她猛地拔出腰间的长剑，寒光在昏暗的酒馆大堂里一闪而过，木桌上的烛火被剑风压得剧烈摇晃。" * 4
            + "她压低重心向前踏出半步，靴底在松木地板上磨出刺耳的声响。**"
            + "“站住，把柜台后面的黑匣交出来！”"
            + "她身后的门帘猛地被人掀开，一阵夹着雪粒的冷风灌进屋里。"
        )
        inline_code_para = (
            "她低头翻找着背包里的各种补给物品，寒风吹得她的披风猎猎作响，手指因为极度的寒冷而微微发抖，"
            "好不容易才摸到那枚冰冷的铁簇，又抬头看了看远处的哨塔，火把的光芒正在一点点逼近，形势越来越危急了，"
            "她赶紧从暗袋里摸出那件珍藏已久的`破甲箭矢！紧急备用。`随后压低身形贴着潮湿的石墙慢慢向镇口挪动，"
            "每一步都踩在积雪边缘，尽量不发出任何声响，以免惊动巡逻的守卫，终于来到了马厩旁边，解开缰绳翻身上马。"
            "“没时间了，快上马！”他一把拉住缰绳。"
        )
        quote_block = (
            "> "
            + "夜雾顺着橡木镇的石板路一路漫进酒馆门廊，远处的钟楼敲响了第十下，空气里混杂着松脂与冷铁的气息。" * 3
            + "“别回头，一直往前走。”"
            + "这句话在她耳边反复回响，仿佛从未散去。"
        )
        code_block = (
            "```text\n"
            + "代码日志记录：巡逻队在北门发现了不明脚印，随后向哨塔发出警报信号。" * 4
            + "“收到，立即封锁北门！”"
            + "系统将在十秒后自动归档本条记录。\n"
            + "```"
        )
        list_block = (
            "- "
            + "第一条线索记录在旧账本的夹页里，字迹潦草却仍能辨认出日期与人名，似乎指向城外的废弃磨坊。" * 3
            + "“明天一早去磨坊查清楚。”"
            + "她在纸页边缘画了个记号。"
        )
        narrative = "\n\n".join([brick, bold_span, inline_code_para, quote_block, code_block, list_block])
        turn = {"turnId": "br-1", "index": 1, "narrative": narrative}
        (self.data / "stories" / (safe_key + ".jsonl")).write_text(
            json.dumps(turn, ensure_ascii=False) + "\n", encoding="utf-8"
        )

        post = await self.cli("post-turn", "--story-key", p["storyKey"], "--before-count", "0", "--before-turn-id", "")
        msgs = post["formattedMessages"]
        self.assertEqual(len(msgs), 1)
        out = msgs[0]
        body = out.split("\n\n", 1)[1]

        # Lossless guarantee: non-whitespace characters (including all Chinese characters) are 100% identical.
        self.assertEqual(re.sub(r"\s+", "", body), re.sub(r"\s+", "", narrative))
        # Brick paragraph was split into multiple breathing paragraphs with standalone dialogue.
        self.assertIn("\n\n“老板，昨晚那位穿灰袍的客人把黑匣留在你这儿了？”\n\n", body)
        self.assertIn("\n\n“姑娘，你怕是认错地方了，这儿只卖麦芽酒。”\n\n", body)
        # Protected blocks (quote, fenced code, list) remain intact without internal blank-line splits.
        self.assertIn(quote_block, body)
        self.assertIn(code_block, body)
        self.assertIn(list_block, body)
        # Inline Markdown (**bold** and `code`) is never torn across paragraphs.
        body_outside_fences = re.sub(r"```[\s\S]*?```", "", body)
        for para in body_outside_fences.split("\n\n"):
            self.assertEqual(len(re.findall(r"\*\*", para)) % 2, 0, msg=f"torn bold in: {para}")
            self.assertEqual(para.count("`") % 2, 0, msg=f"torn inline code in: {para}")

    async def test_scene_bubble_chunking_threshold_and_status_tail(self):
        import re
        await self.cli("import-card", "--file", str(self.card_json()), "--name", "fixture-card.json", "--kind", "file")
        p = await self.cli("pre-turn", "--first-agy-turn")
        safe_key = re.sub(r"[^a-zA-Z0-9_\-一-龥]", "_", p["storyKey"])
        status_tag = (
            "<status>"
            "{basic_info|深秋清晨 08:10|橡木镇酒馆|行商|准备出发}"
            "{equipment_info|半旧皮甲|骑兵宽剑}"
            "</status>"
        )

        # Case 1: primary prose <= 1900 chars even with --- stays in a single primary bubble + 1 status bubble.
        short_scene_a = "▸ `深秋清晨 · 橡木镇酒馆`\n\n" + "炉火噼啪作响，晨雾沿着木窗边缘缓缓散开，大堂里弥漫着麦芽酒与松木的暖香。" * 15
        short_scene_b = "▸ `深秋清晨 · 镇口石桥`\n\n" + "石桥下的溪水冒着淡淡白气，马车轮子碾过霜冻的石板路，发出低沉而有节奏的声响。" * 15
        short_narrative = f"{short_scene_a}\n\n---\n\n{short_scene_b}\n\n{status_tag}"
        self.assertLessEqual(len(short_scene_a) + len(short_scene_b) + 40, 1900)
        turn1 = {"turnId": "sc-1", "index": 1, "narrative": short_narrative}
        story_file = self.data / "stories" / (safe_key + ".jsonl")
        story_file.write_text(json.dumps(turn1, ensure_ascii=False) + "\n", encoding="utf-8")

        post1 = await self.cli("post-turn", "--story-key", p["storyKey"], "--before-count", "0", "--before-turn-id", "")
        msgs1 = post1["formattedMessages"]
        self.assertEqual(len(msgs1), 1)
        self.assertIn("橡木镇酒馆", msgs1[0])
        self.assertIn("镇口石桥", msgs1[0])
        self.assertIn("---", msgs1[0])
        for leaked in ("<status>", "basic_info", "准备出发", "骑兵宽剑", "📋 **状态速览**"):
            self.assertNotIn(leaked, msgs1[0])

        # Case 2: primary prose > 1900 chars with --- splits by scene into multiple primary bubbles (status silently stripped),
        # while a --- inside a fenced code block is never treated as a scene divider.
        scene1 = "▸ `第一幕 · 酒馆暗室`\n\n" + "暗室里的油灯微微晃动，墙壁上挂着泛黄的北境地形图，木桌上摊开着几封尚未拆封的密信。" * 24
        scene2 = (
            "▸ `第二幕 · 密道机关`\n\n"
            + "石壁后面传出低沉的齿轮转动声，碎石顺着缝隙簌簌落下，通道深处吹来一阵潮湿而冰冷的穿堂风。" * 24
            + "\n\n```text\n密文上段\n---\n密文下段\n```"
        )
        scene3 = "▸ `第三幕 · 镇外松林`\n\n" + "松针在霜雪中泛着冷光，远处的钟声穿过薄雾传进林间，她勒住缰绳回望了一眼渐渐远去的橡木镇。" * 24
        long_narrative = f"{scene1}\n\n---\n\n{scene2}\n\n---\n\n{scene3}\n\n{status_tag}"
        self.assertGreater(len(scene1) + len(scene2) + len(scene3), 1900)
        turn2 = {"turnId": "sc-2", "index": 2, "narrative": long_narrative}
        story_file.write_text(
            json.dumps(turn1, ensure_ascii=False) + "\n" + json.dumps(turn2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )

        post2 = await self.cli("post-turn", "--story-key", p["storyKey"], "--before-count", "1", "--before-turn-id", "sc-1")
        msgs2 = post2["formattedMessages"]
        self.assertEqual(len(msgs2), 3)
        self.assertIn("第一幕 · 酒馆暗室", msgs2[0])
        self.assertIn("第二幕 · 密道机关", msgs2[1])
        self.assertIn("```text\n密文上段\n---\n密文下段\n```", msgs2[1])
        self.assertIn("第三幕 · 镇外松林", msgs2[2])
        for primary_bubble in msgs2:
            self.assertLessEqual(len(primary_bubble), 1900)
            for leaked in ("<status>", "basic_info", "准备出发", "骑兵宽剑", "📋 **状态速览**"):
                self.assertNotIn(leaked, primary_bubble)

        last = await self.cli("slash", "--text", "/last")
        self.assertEqual(last["formattedMessages"], msgs2)

    async def test_v1234_markdown_parser_status_and_breathing_hardening(self):
        import re
        await self.cli("import-card", "--file", str(self.card_json()), "--name", "fixture-card.json", "--kind", "file")
        p = await self.cli("pre-turn", "--first-agy-turn")
        safe_key = re.sub(r"[^a-zA-Z0-9_\-一-龥]", "_", p["storyKey"])
        story_file = self.data / "stories" / (safe_key + ".jsonl")

        # 1. quoteLines inline triple backticks preserved + CommonMark CJK punct next to **/*
        #    + ~~~ fence protection + basic_info empty slot preservation + <status> angle brackets,
        #    nested braces, mixed pipe/plain lines.
        narrative_1 = (
            "<blockquote>行内含 ```关键代码``` 文本不能丢</blockquote>\n\n"
            "她低声喊道<b>“停下！”</b>随后快步转身，又说<i>（别出声）</i>继续前行。\n\n"
            "~~~markdown\n# 围栏内标题\n<b>保留标签</b>\n<status>{basic_info|假的|假的}</status>\n---\n~~~\n\n"
            "<status>\n"
            "{basic_info|https://img.example/a.png||橡木镇酒馆||准备出发}\n"
            "{inventory|{红药水}x2|铁剑}\n"
            "生命 < 50 且 魔力 > 10\n"
            "</status>"
        )
        t1 = {"turnId": "h-1", "index": 1, "narrative": narrative_1}
        story_file.write_text(json.dumps(t1, ensure_ascii=False) + "\n", encoding="utf-8")
        post1 = await self.cli("post-turn", "--story-key", p["storyKey"], "--before-count", "0", "--before-turn-id", "")
        msgs1 = post1["formattedMessages"]
        self.assertEqual(len(msgs1), 1)
        body1 = msgs1[0]

        # quoteLines keeps inline ``` text intact inside blockquote
        self.assertIn("> 行内含 ```关键代码``` 文本不能丢", body1)
        # CommonMark spacing around CJK punctuation adjacent to ** and *
        self.assertIn("她低声喊道 **“停下！”** 随后快步转身", body1)
        self.assertIn("又说 *（别出声）* 继续前行", body1)
        # ~~~ fenced block completely preserved while outside <status> is silently stripped
        self.assertIn("~~~markdown\n# 围栏内标题\n<b>保留标签</b>\n<status>{basic_info|假的|假的}</status>\n---\n~~~", body1)
        for leaked in ("橡木镇酒馆", "准备出发", "{红药水}x2", "生命 < 50", "📋 **状态速览**"):
            self.assertNotIn(leaked, body1)
        # Explicit /state still preserves empty slot alignment, nested braces & angle brackets
        full_state_1 = await self.cli("slash", "--text", "/state")
        self.assertIn("**地点**：`橡木镇酒馆`", full_state_1["replyText"])
        self.assertNotIn("**时间**：`橡木镇酒馆`", full_state_1["replyText"])
        self.assertIn("**近况**：准备出发", full_state_1["replyText"])
        self.assertNotIn("**身份**：准备出发", full_state_1["replyText"])
        self.assertIn("{红药水}x2", full_state_1["replyText"])
        self.assertIn("生命 < 50 且 魔力 > 10", full_state_1["replyText"])

        # 2. Unclosed <status> tail fallback is silently stripped from per-turn output
        narrative_2 = "夜色渐深，她推开木门走入风雪之中。\n\n<status>{basic_info|子夜|北门哨塔|斥候|潜伏观察}"
        t2 = {"turnId": "h-2", "index": 2, "narrative": narrative_2}
        story_file.write_text(
            json.dumps(t1, ensure_ascii=False) + "\n" + json.dumps(t2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        post2 = await self.cli("post-turn", "--story-key", p["storyKey"], "--before-count", "1", "--before-turn-id", "h-1")
        self.assertEqual(len(post2["formattedMessages"]), 1)
        for leaked in ("<status>", "basic_info", "北门哨塔", "潜伏观察", "📋 **状态速览**"):
            self.assertNotIn(leaked, post2["formattedMessages"][0])

        # 3. customStatusCard never leaks <thinking> draft status, and respects includeStats:false
        narrative_3 = (
            "<thinking>草稿阶段：<status>{basic_info|泄露时间|泄露地点|泄露身份|泄露近况}</status></thinking>\n"
            "正式剧情正文，没有任何状态栏。"
        )
        t3 = {
            "turnId": "h-3",
            "index": 3,
            "narrative": "正式剧情正文，没有任何状态栏。",
            "displayNarrative": narrative_3,
        }
        story_file.write_text(json.dumps(t3, ensure_ascii=False) + "\n", encoding="utf-8")
        post3 = await self.cli("post-turn", "--story-key", p["storyKey"], "--before-count", "0", "--before-turn-id", "")
        self.assertEqual(len(post3["formattedMessages"]), 1)
        self.assertNotIn("泄露地点", post3["formattedText"])
        self.assertNotIn("📋 **状态速览**", post3["formattedText"])
        self.assertNotIn("📋 **状态栏**", post3["formattedText"])

        # Explicit includeStats: false hides custom status card
        cfg_path = self.data / "config.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg.setdefault("imBridge", {})["outputFormat"] = {"mode": "clean", "includeStats": False}
        cfg_path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
        story_file.write_text(json.dumps(t2, ensure_ascii=False) + "\n", encoding="utf-8")
        post_no_stats = await self.cli("post-turn", "--story-key", p["storyKey"], "--before-count", "0", "--before-turn-id", "")
        self.assertEqual(len(post_no_stats["formattedMessages"]), 1)
        self.assertNotIn("📋 **状态速览**", post_no_stats["formattedText"])
        self.assertNotIn("📋 **状态栏**", post_no_stats["formattedText"])

        # Restore includeStats: true
        cfg["imBridge"]["outputFormat"] = {"mode": "clean", "includeStats": True}
        cfg_path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")

    async def test_v1234_breathing_orphan_markers_underscores_and_corner_quotes(self):
        import re
        await self.cli("import-card", "--file", str(self.card_json()), "--name", "fixture-card.json", "--kind", "file")
        p = await self.cli("pre-turn", "--first-agy-turn")
        safe_key = re.sub(r"[^a-zA-Z0-9_\-一-龥]", "_", p["storyKey"])
        story_file = self.data / "stories" / (safe_key + ".jsonl")

        para = (
            "酒馆墙角的油灯忽明忽暗，账本上留着一枚孤立的 * 记号和另一处孤立的 ** 批注，旁边还抄着变量名 foo_bar_baz 的编号。"
            "**她反手按住剑柄，眼神锐利地扫过整座大堂，连柜台后的铜铃都仿佛屏住了呼吸。**她迈步走到柜台前停住。"
            "「老板，那只铁匣究竟藏在哪层暗格里？」"
            "__掌柜的手指微微一颤，杯沿的麦芽酒顺着木纹淌了下来，却仍强作镇定地摇了摇头。__他勉强挤出一丝笑容。"
            "「客官说笑了，这儿只有陈年麦酒，哪来的什么铁匣。」"
            "她轻轻笑了一声，把一枚刻着北境徽记的银币稳稳按在木台上，清脆的声响让大堂瞬间安静下来。"
        )
        t = {"turnId": "br-v1234", "index": 1, "narrative": para}
        story_file.write_text(json.dumps(t, ensure_ascii=False) + "\n", encoding="utf-8")
        post = await self.cli("post-turn", "--story-key", p["storyKey"], "--before-count", "0", "--before-turn-id", "")
        body = post["formattedMessages"][0]
        # Lossless modulo whitespace
        body_no_hdr = body.split("\n\n", 1)[1]
        self.assertEqual(re.sub(r"\s+", "", body_no_hdr), re.sub(r"\s+", "", para))
        # Corner quotes 「...」 split into standalone dialogue segments
        self.assertIn("\n\n「老板，那只铁匣究竟藏在哪层暗格里？」\n\n", body_no_hdr)
        self.assertIn("\n\n「客官说笑了，这儿只有陈年麦酒，哪来的什么铁匣。」\n\n", body_no_hdr)
        # Paired **bold** and __bold__ stay intact inside their paragraphs (never torn by orphan * / **)
        self.assertIn("**她反手按住剑柄，眼神锐利地扫过整座大堂，连柜台后的铜铃都仿佛屏住了呼吸。**", body_no_hdr)
        self.assertIn("__掌柜的手指微微一颤，杯沿的麦芽酒顺着木纹淌了下来，却仍强作镇定地摇了摇头。__", body_no_hdr)
        self.assertIn("foo_bar_baz", body_no_hdr)

    async def test_v1234_scene_split_leading_hr_oversized_scene_and_layout_guide_modes(self):
        import re
        await self.cli("import-card", "--file", str(self.card_json()), "--name", "fixture-card.json", "--kind", "file")
        p = await self.cli("pre-turn", "--first-agy-turn")
        safe_key = re.sub(r"[^a-zA-Z0-9_\-一-龥]", "_", p["storyKey"])
        story_file = self.data / "stories" / (safe_key + ".jsonl")

        # 1. Leading --- must not isolate floor header into its own bubble,
        #    and a single scene > 1900 chars must fall back to secondary paragraph/sentence splitting <= 1900.
        para_a = "第一段长剧情描写：暴雪拍打着北境堡垒的厚重石门，火盆里的炭火发出噼啪声响，守卫紧握长矛注视着漆黑的雪原。" * 18
        para_b = "第二段长剧情描写：密室深处的青铜齿轮缓缓咬合，尘封百年的石碑露出了暗红色的刻痕，空气中弥漫着冷铁与松脂的气息。" * 18
        narrative_oversized = f"---\n\n{para_a}\n\n{para_b}"
        self.assertGreater(len(narrative_oversized), 1900)
        t = {"turnId": "ov-1", "index": 1, "narrative": narrative_oversized}
        story_file.write_text(json.dumps(t, ensure_ascii=False) + "\n", encoding="utf-8")
        post = await self.cli("post-turn", "--story-key", p["storyKey"], "--before-count", "0", "--before-turn-id", "")
        msgs = post["formattedMessages"]
        self.assertGreaterEqual(len(msgs), 2)
        # First bubble must contain both the floor header and prose (not isolated header alone)
        self.assertTrue(msgs[0].startswith("✦ **星辰老板** · `#1`"))
        self.assertIn("第一段长剧情描写", msgs[0])
        for m in msgs:
            self.assertLessEqual(len(m), 1900)

        # 2. raw and summary output modes return empty layoutGuide; clean restores it
        cfg_path = self.data / "config.json"
        for mode, expect_empty in (("raw", True), ("summary", True), ("clean", False)):
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg.setdefault("imBridge", {})["outputFormat"] = {"mode": mode}
            cfg_path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
            pre = await self.cli("pre-turn")
            if expect_empty:
                self.assertEqual(pre.get("layoutGuide"), "", msg=f"mode={mode} should return empty layoutGuide")
            else:
                self.assertEqual(pre.get("layoutGuide"), tavern_rp.WECHAT_RP_LAYOUT_GUIDE)


    async def test_v1235_compact_status_vs_full_state_command(self):
        import re
        await self.cli("import-card", "--file", str(self.card_json()), "--name", "fixture-card.json", "--kind", "file")
        p = await self.cli("pre-turn", "--first-agy-turn")
        safe_key = re.sub(r"[^a-zA-Z0-9_\-一-龥]", "_", p["storyKey"])
        story_file = self.data / "stories" / (safe_key + ".jsonl")

        long_recent = (
            "刚刚在橡木镇酒馆后院拦截了灰袍信使（对方自称来自北境商团，但袖口带有王室暗纹），"
            "目前正准备连夜审问密信来源、核对镇外巡逻队的换防时刻表、确认北门暗道钥匙下落并提前规划好黎明前的安全撤离路线"
        )
        turn = {
            "turnId": "cmp-1",
            "index": 1,
            "narrative": (
                "雨点敲打在酒馆木窗上，你合上密信。\n\n"
                "<status>"
                "{basic_info|深秋夜 22:15（大雨）|橡木镇酒馆二楼（靠窗雅间）|北境斥候队长（化名行商）|" + long_recent + "}"
                "{skill_info|潜行追踪 Lv.4|近身格斗 Lv.3|北境古语破译}"
                "{equipment_info|身穿：黑鸦轻型皮甲（内衬防刺铁片）|随身：霜纹精钢短剑（剑鞘微损）|持有：王室火漆密信与印章（未拆封）|佩戴：北境铜制联络哨笛（紧急用）|随身：防风火折子与三日干粮水囊|持有：橡木镇地下暗道手绘草图|随身：银币三十枚与旧怀表}"
                "{body_status|左肩轻微擦伤（已简单包扎）|体力 82/100|精神紧绷}"
                "{contract_info|与酒馆老板的保密协议（明晨日出前不得向卫兵透露住客行踪，违约需赔付二十枚银币与全部寄放行李）}"
                "</status>"
            ),
        }
        story_file.write_text(json.dumps(turn, ensure_ascii=False) + "\n", encoding="utf-8")

        post = await self.cli("post-turn", "--story-key", p["storyKey"], "--before-count", "0", "--before-turn-id", "")
        msgs = post["formattedMessages"]
        self.assertEqual(len(msgs), 1)
        body = msgs[0]

        self.assertIn("雨点敲打在酒馆木窗上", body)
        for leaked in (
            "<status>",
            "</status>",
            "basic_info",
            "📋 **状态速览**",
            "**实时状态**",
            "深秋夜 22:15",
            "北境斥候队长",
            "潜行追踪",
            "发送 `/state` 查看完整状态",
        ):
            self.assertNotIn(leaked, body)

        last = await self.cli("slash", "--text", "/last")
        self.assertEqual(last["formattedMessages"], msgs)

        full = await self.cli("slash", "--text", "/state")
        self.assertTrue(full["handled"])
        full_text = full["replyText"]
        self.assertTrue(full_text.startswith("📋 **完整状态栏**"))
        self.assertIn("**时间**：`深秋夜 22:15（大雨）` · **地点**：`橡木镇酒馆二楼（靠窗雅间）`", full_text)
        self.assertIn("- **身份**：北境斥候队长（化名行商）", full_text)
        self.assertIn(long_recent, full_text)
        self.assertIn("- **技能**：潜行追踪 Lv.4 · 近身格斗 Lv.3 · 北境古语破译", full_text)
        self.assertIn("内衬防刺铁片", full_text)
        self.assertIn("- **身体状态**：左肩轻微擦伤（已简单包扎） · 体力 82/100 · 精神紧绷", full_text)
        self.assertIn("违约需赔付二十枚银币与全部寄放行李", full_text)
        self.assertNotIn("> 发送 `/state` 查看完整状态", full_text)

        plain_turn = {"turnId": "cmp-2", "index": 2, "narrative": "窗外雨声渐歇，楼道里一片寂静。"}
        story_file.write_text(json.dumps(plain_turn, ensure_ascii=False) + "\n", encoding="utf-8")
        passthrough = await self.cli("slash", "--text", "/state")
        self.assertNotIn("📋 **完整状态栏**", passthrough.get("replyText", ""))

    async def test_v1235_options_guide_card_rendering_and_choice_expansion(self):
        import re
        await self.cli("import-card", "--file", str(self.card_json()), "--name", "fixture-card.json", "--kind", "file")
        p0 = await self.cli("pre-turn", "--first-agy-turn")
        self.assertEqual(p0["layoutGuide"], tavern_rp.WECHAT_RP_LAYOUT_GUIDE)
        for token in ("<options>", "</options>", "1. [标签]：具体行动", "3 个不同方向", "1/2/3"):
            self.assertIn(token, p0["layoutGuide"])

        safe_key = re.sub(r"[^a-zA-Z0-9_\-一-龥]", "_", p0["storyKey"])
        story_file = self.data / "stories" / (safe_key + ".jsonl")

        turn1 = {
            "turnId": "opt-1",
            "index": 1,
            "narrative": (
                "她轻轻推开柜台旁的暗门，烛火随之摇曳。\n\n"
                "<status>{basic_info|子夜|酒馆暗室|斥候|发现密道}{skill_info|潜行}</status>\n\n"
                "<options>\n"
                "1. [追问]：按住柜台逼问老板黑匣来历\n"
                "2. [试探]：装作闲聊套出卖家的去向\n"
                "3. [观察]：先退到角落留意酒馆里的生面孔\n"
                "</options>"
            ),
        }
        story_file.write_text(json.dumps(turn1, ensure_ascii=False) + "\n", encoding="utf-8")

        post = await self.cli("post-turn", "--story-key", p0["storyKey"], "--before-count", "0", "--before-turn-id", "")
        msgs = post["formattedMessages"]
        self.assertEqual(len(msgs), 2)
        body, card = msgs

        self.assertIn("她轻轻推开柜台旁的暗门", body)
        for leaked in (
            "<options>",
            "</options>",
            "按住柜台逼问老板黑匣来历",
            "装作闲聊套出卖家的去向",
            "可选行动",
            "<status>",
            "</status>",
            "basic_info",
            "酒馆暗室",
            "发现密道",
            "📋 **状态速览**",
            "**实时状态**",
        ):
            self.assertNotIn(leaked, body)

        for no_status in ("📋 **状态速览**", "**实时状态**", "> **状态**", "basic_info", "酒馆暗室", "发现密道"):
            self.assertNotIn(no_status, card)
        self.assertTrue(card.startswith("**可选行动**（回复数字或直接输入）"))
        self.assertIn("1. **[追问]** 按住柜台逼问老板黑匣来历", card)
        self.assertIn("2. **[试探]** 装作闲聊套出卖家的去向", card)
        self.assertIn("3. **[观察]** 先退到角落留意酒馆里的生面孔", card)

        last = await self.cli("slash", "--text", "/last")
        self.assertEqual(last["formattedMessages"], msgs)

        p1 = await self.cli("pre-turn")
        self.assertEqual(
            p1.get("latestOptions"),
            [
                "[追问]：按住柜台逼问老板黑匣来历",
                "[试探]：装作闲聊套出卖家的去向",
                "[观察]：先退到角落留意酒馆里的生面孔",
            ],
        )

        turn_colonless = {
            "turnId": "opt-2",
            "index": 2,
            "narrative": (
                "走廊尽头传来靴底落地的闷响。\n\n"
                "<options>\n"
                "1. **[埋伏]** 贴墙藏进阴影等待来人经过\n"
                "2. 【撤离】 从后窗翻身跃入雪地\n"
                "3. [试探] 轻敲木门试探对方口风\n"
                "</options>"
            ),
        }
        story_file.write_text(json.dumps(turn_colonless, ensure_ascii=False) + "\n", encoding="utf-8")
        post_c = await self.cli("post-turn", "--story-key", p0["storyKey"], "--before-count", "0", "--before-turn-id", "")
        self.assertEqual(len(post_c["formattedMessages"]), 2)
        card_c = post_c["formattedMessages"][1]
        self.assertIn("1. **[埋伏]** 贴墙藏进阴影等待来人经过", card_c)
        self.assertIn("2. **[撤离]** 从后窗翻身跃入雪地", card_c)
        self.assertIn("3. **[试探]** 轻敲木门试探对方口风", card_c)
        self.assertNotIn("**[选项 1]**", card_c)

        with mock.patch.object(tavern_rp, "call_tavern", mock.AsyncMock(return_value=p1)):
            pre_py = await tavern_rp.prepare_rp_turn(str(self.session), first_agy_turn=False)
        self.assertEqual(len(pre_py.get("latestOptions", [])), 3)

        w1 = tavern_rp.wrap_rp_prompt("1", pre_py["layoutGuide"])
        self.assertTrue(w1.startswith("1\n【已选行动】[追问]：按住柜台逼问老板黑匣来历\n\n"))
        self.assertIn(tavern_rp.WECHAT_RP_LAYOUT_GUIDE, w1)

        w2 = tavern_rp.wrap_rp_prompt("选2", pre_py["layoutGuide"])
        self.assertTrue(w2.startswith("选2\n【已选行动】[试探]：装作闲聊套出卖家的去向\n\n"))

        w3 = tavern_rp.wrap_rp_prompt("第3个", pre_py["layoutGuide"])
        self.assertTrue(w3.startswith("第3个\n【已选行动】[观察]：先退到角落留意酒馆里的生面孔\n\n"))

        w_cn = tavern_rp.wrap_rp_prompt("选择第二项", pre_py["layoutGuide"])
        self.assertTrue(w_cn.startswith("选择第二项\n【已选行动】[试探]：装作闲聊套出卖家的去向\n\n"))

        w_free = tavern_rp.wrap_rp_prompt("我转身推门离开酒馆", pre_py["layoutGuide"])
        self.assertNotIn("【已选行动】", w_free)
        self.assertTrue(w_free.startswith("我转身推门离开酒馆\n\n"))

        w_oob = tavern_rp.wrap_rp_prompt("9", pre_py["layoutGuide"])
        self.assertNotIn("【已选行动】", w_oob)

        self.assertEqual(tavern_rp._resolve_selected_action("1", ("唯一行动",)), "1")
        self.assertEqual(tavern_rp._resolve_selected_action("选1", ("唯一行动",)), "选1\n【已选行动】唯一行动")

    async def test_v1251_unnumbered_xml_options_strip_tags_and_prefer_raw_status(self):
        import re
        await self.cli("import-card", "--file", str(self.card_json()), "--name", "fixture-card.json", "--kind", "file")
        p0 = await self.cli("pre-turn", "--first-agy-turn")
        safe_key = re.sub(r"[^a-zA-Z0-9_\-一-龥]", "_", p0["storyKey"])
        story_file = self.data / "stories" / (safe_key + ".jsonl")

        # 1) Turn #16 regression: <option>1. [温柔] ..., <option id="1">1. [[温柔]], and dirty persisted turn.options
        turn16 = {
            "turnId": "turn-16",
            "index": 16,
            "options": [
                {"label": "<option>1. [谨慎]", "category": "<option>1. [谨慎]", "text": "😏 让精灵打头阵探路</option>"},
                {"label": "<option id=\"2\">2. [[试探]]", "category": "行动", "text": "😈 捡块碎石丢向拐角</option>"},
                {"label": "<option>3. [温柔]", "category": "行动", "text": "趁着意识渐渐清醒……</option>"},
            ],
            "narrative": (
                "回廊深处传来微弱的风声。\n\n"
                "<options>\n"
                "<option>1. [温柔] 趁着意识渐渐清醒，先轻声安抚身旁的莱拉</option>\n"
                "<option id=\"2\">2. [[试探]]：😈 捡块碎石丢向拐角那只不动的皮靴</option>\n"
                "<option>3. 直接举起火把照亮前方石门</option>\n"
                "</options>"
            ),
        }
        story_file.write_text(json.dumps(turn16, ensure_ascii=False) + "\n", encoding="utf-8")

        post16 = await self.cli("post-turn", "--story-key", p0["storyKey"], "--before-count", "0", "--before-turn-id", "")
        self.assertEqual(len(post16["formattedMessages"]), 2)
        body16, card16 = post16["formattedMessages"]
        self.assertIn("回廊深处传来微弱的风声", body16)
        self.assertNotIn("<option", body16)
        self.assertIn("1. **[温柔]** 趁着意识渐渐清醒，先轻声安抚身旁的莱拉", card16)
        self.assertIn("2. **[试探]** 😈 捡块碎石丢向拐角那只不动的皮靴", card16)
        self.assertIn("3. 直接举起火把照亮前方石门", card16)
        for bad in ("<option", "</option>", "[[", "]]", "1. 1.", "2. 2.", "3. 3."):
            self.assertNotIn(bad, card16)

        p16 = await self.cli("pre-turn")
        self.assertEqual(
            p16.get("latestOptions"),
            [
                "[温柔]：趁着意识渐渐清醒，先轻声安抚身旁的莱拉",
                "[试探]：😈 捡块碎石丢向拐角那只不动的皮靴",
                "直接举起火把照亮前方石门",
            ],
        )

        # Dirty persisted turn.options without <option> tags in narrative must still be sanitized
        turn16_dirty_only = {
            "turnId": "turn-16-dirty",
            "index": 16,
            "options": [
                {"label": "<option>1. [谨慎]", "category": "<option>1. [谨慎]", "text": "😏 让精灵打头阵探路</option>"},
                {"label": "<option id=\"2\">2. [[温柔]]", "category": "行动", "text": "趁着意识渐渐清醒……</option>"},
            ],
            "narrative": "火把在石壁上投下摇曳的光影。",
        }
        story_file.write_text(json.dumps(turn16_dirty_only, ensure_ascii=False) + "\n", encoding="utf-8")
        last16_dirty = await self.cli("slash", "--text", "/last")
        card16_dirty = last16_dirty["formattedMessages"][1]
        self.assertIn("1. **[谨慎]** 😏 让精灵打头阵探路", card16_dirty)
        self.assertIn("2. **[温柔]** 趁着意识渐渐清醒……", card16_dirty)
        for bad in ("<option", "</option>", "[[", "]]", "1. 1.", "2. 2."):
            self.assertNotIn(bad, card16_dirty)

        # 2) Turn #18 regression: unnumbered <option> with leading emoji + [label]：
        turn18 = {
            "turnId": "turn-18",
            "index": 18,
            "narrative": (
                "战斗刚刚平息，石门半开着透出冷风。\n\n"
                "<options>\n"
                "<option>🧐 [稳妥搜刮]：独自上前挑起蓝魔石与怀表，收齐两枚铭牌立刻带两女撤回镇上</option>\n"
                "<option>🚪 [谨慎探路]：让莱拉和艾拉拉退到十步外，自己凑近半开的石门缝隙用火把窥探内部</option>\n"
                "<option>😏 [调侃解压]：趁战斗刚歇捏捏艾拉拉发软的腰窝，再搂着小莱拉顺便商量撤退还是继续</option>\n"
                "</options>"
            ),
        }
        story_file.write_text(json.dumps(turn18, ensure_ascii=False) + "\n", encoding="utf-8")

        post18 = await self.cli("post-turn", "--story-key", p0["storyKey"], "--before-count", "0", "--before-turn-id", "")
        self.assertEqual(len(post18["formattedMessages"]), 2)
        body18, card18 = post18["formattedMessages"]
        self.assertIn("战斗刚刚平息", body18)
        self.assertNotIn("<option", body18)
        self.assertIn("1. **🧐 [稳妥搜刮]** 独自上前挑起蓝魔石与怀表，收齐两枚铭牌立刻带两女撤回镇上", card18)
        self.assertIn("2. **🚪 [谨慎探路]** 让莱拉和艾拉拉退到十步外，自己凑近半开的石门缝隙用火把窥探内部", card18)
        self.assertIn("3. **😏 [调侃解压]** 趁战斗刚歇捏捏艾拉拉发软的腰窝，再搂着小莱拉顺便商量撤退还是继续", card18)
        for bad in ("<option", "</option>", "[[", "]]"):
            self.assertNotIn(bad, card18)

        p18 = await self.cli("pre-turn")
        self.assertEqual(
            p18.get("latestOptions"),
            [
                "🧐 [稳妥搜刮]：独自上前挑起蓝魔石与怀表，收齐两枚铭牌立刻带两女撤回镇上",
                "🚪 [谨慎探路]：让莱拉和艾拉拉退到十步外，自己凑近半开的石门缝隙用火把窥探内部",
                "😏 [调侃解压]：趁战斗刚歇捏捏艾拉拉发软的腰窝，再搂着小莱拉顺便商量撤退还是继续",
            ],
        )

        # Standalone <option> tags without outer <options> wrapper + no-label option
        turn18_standalone = {
            "turnId": "turn-18-standalone",
            "index": 18,
            "narrative": (
                "石门后透出潮湿冷气。\n\n"
                "<option>🧐 [观察]：借着火光清点门后石室的机关痕迹</option>\n"
                "<option>直接推开石门走进去</option>"
            ),
        }
        story_file.write_text(json.dumps(turn18_standalone, ensure_ascii=False) + "\n", encoding="utf-8")
        last18_standalone = await self.cli("slash", "--text", "/last")
        body18_s, card18_s = last18_standalone["formattedMessages"]
        self.assertNotIn("<option", body18_s)
        self.assertNotIn("借着火光清点门后石室的机关痕迹", body18_s)
        self.assertIn("1. **🧐 [观察]** 借着火光清点门后石室的机关痕迹", card18_s)
        self.assertIn("2. 直接推开石门走进去", card18_s)

        # 3) Turn #20 regression: displayNarrative has <div> HTML status widget while narrative has clean pipe <status>
        html_widget = (
            "<div style=\"max-width: 800px; background: linear-gradient(135deg, #f0f4f8, #d9e2ec);\">"
            "<div style=\"text-align: center;\"><h3>角色状态栏</h3></div>"
            "<p style=\"color: #2c3e50;\">HTML 装饰卡片内容</p></div>"
        )
        turn20 = {
            "turnId": "turn-20",
            "index": 20,
            "narrative": (
                "八角石室内微风拂过火把。\n\n"
                "<status>\n"
                "{basic_info|YOUR_IMAGE_URL|深秋正午12:14（推进2分钟）|橡木镇西郊旧采石场·古代八角石室|38岁落魄骑士老兵|<span>精神饱满</span>&nbsp;准备继续探索}\n"
                "{skill_info|E级（资深老兵）|手弩速射、战场侦察}\n"
                "{equipment_info|半旧硬牛皮甲|上弦铁质手弩、松明火把、蓝魔石}\n"
                "{contract_info|暂无强制魔法契约}\n"
                "</status>"
            ),
            "displayNarrative": f"八角石室内微风拂过火把。\n\n<status>\n{html_widget}\n</status>",
        }
        story_file.write_text(json.dumps(turn20, ensure_ascii=False) + "\n", encoding="utf-8")

        last20 = await self.cli("slash", "--text", "/last")
        self.assertEqual(len(last20["formattedMessages"]), 1)
        body20 = last20["formattedMessages"][0]
        self.assertIn("八角石室内微风拂过火把", body20)
        for bad in (
            "📋 **状态速览**",
            "**实时状态**",
            "<status",
            "basic_info",
            "深秋正午12:14",
            "橡木镇西郊旧采石场·古代八角石室",
            "<div",
            "style=",
            "<span>",
            "&nbsp;",
            "角色状态栏",
            "HTML 装饰卡片内容",
        ):
            self.assertNotIn(bad, body20)

        state20 = await self.cli("slash", "--text", "/state")
        self.assertTrue(state20.get("handled"), state20)
        state_text = state20.get("replyText") or ""
        self.assertIn("📋 **完整状态栏**", state_text)
        self.assertIn("手弩速射、战场侦察", state_text)
        for bad in ("<div", "style=", "<span>", "&nbsp;", "HTML 装饰卡片内容"):
            self.assertNotIn(bad, state_text)

    async def test_v1260_turn21_emoji_before_number_option_sanitization(self):
        p = self.card_json()
        await self.cli("import-card", "--file", str(p), "--name", "fixture-card.json", "--kind", "file")
        await self.cli("rp-on")

        p0 = await self.cli("pre-turn")
        safe_key = "".join(
            ch if (ch.isalnum() or ch in "_-" or "\u4e00" <= ch <= "\u9fa5") else "_"
            for ch in p0["storyKey"]
        )
        story_file = self.data / "stories" / (safe_key + ".jsonl")

        turn21 = {
            "turnId": "turn-21",
            "index": 21,
            "options": [
                {"label": "", "category": "行动", "text": "😏 1. [先探储油间]：拎着火把先去左侧储油间搜刮物资"},
                {"label": "", "category": "行动", "text": "🧐 2. [细查双头蛇]：蹲下检查石台上的双头蛇浮雕凹槽"},
                {"label": "", "category": "行动", "text": "🗣️ 3. [压低声音试探]：拉住同伴低声确认刚才门后的响动"},
            ],
            "narrative": (
                "油灯微光映出石室两侧的岔路。\n\n"
                "<options>\n"
                "<option>😏 1. [先探储油间]：拎着火把先去左侧储油间搜刮物资</option>\n"
                "<option>🧐 2. [细查双头蛇]：蹲下检查石台上的双头蛇浮雕凹槽</option>\n"
                "<option>🗣️ 3. [压低声音试探]：拉住同伴低声确认刚才门后的响动</option>\n"
                "</options>"
            ),
        }
        story_file.write_text(json.dumps(turn21, ensure_ascii=False) + "\n", encoding="utf-8")

        post21 = await self.cli("post-turn", "--story-key", p0["storyKey"], "--before-count", "0", "--before-turn-id", "")
        self.assertEqual(len(post21["formattedMessages"]), 2)
        body21, card21 = post21["formattedMessages"]
        self.assertIn("油灯微光映出石室两侧的岔路", body21)
        self.assertNotIn("<option", body21)
        self.assertIn("1. **😏 [先探储油间]** 拎着火把先去左侧储油间搜刮物资", card21)
        self.assertIn("2. **🧐 [细查双头蛇]** 蹲下检查石台上的双头蛇浮雕凹槽", card21)
        self.assertIn("3. **🗣️ [压低声音试探]** 拉住同伴低声确认刚才门后的响动", card21)
        for bad in ("1. 😏 1.", "2. 🧐 2.", "3. 🗣️ 3.", "1. 1.", "2. 2.", "3. 3.", "<option", "</option>"):
            self.assertNotIn(bad, card21)

        p21 = await self.cli("pre-turn")
        self.assertEqual(
            p21.get("latestOptions"),
            [
                "😏 [先探储油间]：拎着火把先去左侧储油间搜刮物资",
                "🧐 [细查双头蛇]：蹲下检查石台上的双头蛇浮雕凹槽",
                "🗣️ [压低声音试探]：拉住同伴低声确认刚才门后的响动",
            ],
        )

    async def test_v1260_node_rollback_single_multistep_mvu_options_initvar_and_bounds(self):
        p = self.card_json()
        await self.cli("import-card", "--file", str(p), "--name", "fixture-card.json", "--kind", "file")
        await self.cli("rp-on")

        # 0-floor rollback must be rejected safely with resetAgySession=False
        empty_rb = await self.cli("slash", "--text", "/rollback")
        self.assertTrue(empty_rb["ok"] and empty_rb["handled"])
        self.assertFalse(empty_rb["resetAgySession"])
        self.assertIn("当前存档暂无可撤回的楼层", empty_rb["replyText"])

        p0 = await self.cli("pre-turn")
        safe_key = "".join(
            ch if (ch.isalnum() or ch in "_-" or "\u4e00" <= ch <= "\u9fa5") else "_"
            for ch in p0["storyKey"]
        )
        story_file = self.data / "stories" / (safe_key + ".jsonl")

        turns = [
            {
                "turnId": "t-1",
                "index": 1,
                "userMessage": "踏入酒馆大堂",
                "narrative": "第一楼剧情\n<options>\n<option>1. [观察]：环顾四周</option>\n</options>",
                "statData": {"hp": 100, "gold": 10},
                "statDataReplaced": True,
                "statsSnapshot": {"location": "大堂", "affection": 5},
            },
            {
                "turnId": "t-2",
                "index": 2,
                "userMessage": "1\n【已选行动】环顾四周",
                "narrative": "第二楼剧情\n<options>\n<option>1. [攀谈]：走向吧台</option>\n<option>2. [上楼]：查看二楼</option>\n</options>",
                "statData": {"hp": 85, "gold": 25},
                "statDataReplaced": True,
                "statsSnapshot": {"location": "吧台旁", "affection": 12},
            },
            {
                "turnId": "t-3",
                "index": 3,
                "userMessage": "2\n【已选行动】查看二楼",
                "narrative": "第三楼剧情\n<options>\n<option>😏 1. [先探储油间]：推开左侧木门</option>\n</options>",
                "statData": {"hp": 70, "gold": 40},
                "statDataReplaced": True,
                "statsSnapshot": {"location": "二楼走廊", "affection": 18},
            },
            {
                "turnId": "t-4",
                "index": 4,
                "userMessage": "1\n【已选行动】😏 [先探储油间]：推开左侧木门\n\n[微信端排版提示｜系统附注：测试]",
                "narrative": "第四楼剧情",
                "statData": {"hp": 55, "gold": 60},
                "statDataReplaced": True,
                "statsSnapshot": {"location": "储油间", "affection": 20},
            },
        ]
        story_file.write_text(
            "\n".join(json.dumps(t, ensure_ascii=False) for t in turns) + "\n",
            encoding="utf-8",
        )

        # Invalid arguments and out-of-bounds N > turns.length must all reject with resetAgySession=False
        for bad_arg in ("0", "-1", "51", "999999", "NaN", "1.5", "1 2", "5"):
            res_bad = await self.cli("slash", "--text", f"/rollback {bad_arg}")
            self.assertTrue(res_bad["ok"] and res_bad["handled"], bad_arg)
            self.assertFalse(res_bad["resetAgySession"], bad_arg)
            self.assertIn("🟡 **无法撤回**", res_bad["replyText"], bad_arg)
        self.assertEqual(len(story_file.read_text(encoding="utf-8").splitlines()), 4)

        # 1) Single-step /rollback: removes #4, lands on #3, syncs MVU statData & latestOptions
        rb1 = await self.cli("slash", "--text", "/rollback")
        self.assertTrue(rb1["ok"] and rb1["handled"] and rb1["resetAgySession"])
        self.assertIn("🟢 **已撤回 1 楼**", rb1["replyText"])
        self.assertIn("`#4`", rb1["replyText"])
        self.assertIn("`#3`", rb1["replyText"])
        self.assertIn("> 😏 [先探储油间]：推开左侧木门", rb1["replyText"])
        self.assertNotIn("【已选行动】", rb1["replyText"])
        self.assertNotIn("微信端排版提示", rb1["replyText"])

        sess_after_1 = json.loads((self.data / "sessions" / "default.json").read_text(encoding="utf-8"))
        self.assertEqual(sess_after_1["statData"], {"hp": 70, "gold": 40})
        self.assertEqual(sess_after_1["state"]["location"], "二楼走廊")
        self.assertEqual(sess_after_1["turnCount"], 3)
        self.assertEqual(sess_after_1["latestOptions"], [{"emoji": "😏", "label": "先探储油间", "category": "先探储油间", "text": "推开左侧木门"}])
        self.assertEqual((await self.cli("pre-turn"))["latestOptions"], ["😏 [先探储油间]：推开左侧木门"])
        self.assertTrue((self.data / "pending-fork.json").exists())

        # 2) Multi-step partial /rollback 2: removes #2 ~ #3, lands on #1, quotes #2 unwrapped action
        rb2 = await self.cli("slash", "--text", "/rollback 2")
        self.assertTrue(rb2["ok"] and rb2["handled"] and rb2["resetAgySession"])
        self.assertIn("🟢 **已撤回 2 楼**", rb2["replyText"])
        self.assertIn("`#2` ~ `#3`", rb2["replyText"])
        self.assertIn("`#1`", rb2["replyText"])
        self.assertIn("> 环顾四周", rb2["replyText"])
        self.assertNotIn("【已选行动】", rb2["replyText"])

        sess_after_2 = json.loads((self.data / "sessions" / "default.json").read_text(encoding="utf-8"))
        self.assertEqual(sess_after_2["statData"], {"hp": 100, "gold": 10})
        self.assertEqual(sess_after_2["state"]["location"], "大堂")
        self.assertEqual(sess_after_2["turnCount"], 1)
        self.assertEqual(sess_after_2["latestOptions"], [{"label": "观察", "category": "观察", "text": "环顾四周"}])
        self.assertEqual((await self.cli("pre-turn"))["latestOptions"], ["[观察]：环顾四周"])

        # 3) Rollback remaining 1 floor down to #0: re-runs [initvar] (fixture merges {hp:1} + {hp:2} -> {hp:2})
        rb0 = await self.cli("slash", "--text", "/rollback 1")
        self.assertTrue(rb0["ok"] and rb0["handled"] and rb0["resetAgySession"])
        self.assertIn("`#0`（开场白）", rb0["replyText"])
        sess_after_0 = json.loads((self.data / "sessions" / "default.json").read_text(encoding="utf-8"))
        self.assertEqual(sess_after_0["statData"], {"hp": 2})
        self.assertEqual(sess_after_0["latestOptions"], [])
        self.assertEqual(sess_after_0["turnCount"], 0)
        self.assertEqual(story_file.read_text(encoding="utf-8"), "")

    async def test_v1260_node_prepare_and_restore_retry_gates_unwrap_empty_session_and_stale(self):
        await self.cli("rp-on")
        no_card = await self.cli_stdin("prepare-retry", {})
        self.assertFalse(no_card["ok"])
        self.assertEqual(no_card["code"], "NO_ACTIVE_CARD")

        p = self.card_json()
        await self.cli("import-card", "--file", str(p), "--name", "fixture-card.json", "--kind", "file")
        await self.cli("rp-on")

        no_turn = await self.cli_stdin("prepare-retry", {})
        self.assertFalse(no_turn["ok"])
        self.assertEqual(no_turn["code"], "NO_TURN_TO_RETRY")

        p0 = await self.cli("pre-turn")
        safe_key = "".join(
            ch if (ch.isalnum() or ch in "_-" or "\u4e00" <= ch <= "\u9fa5") else "_"
            for ch in p0["storyKey"]
        )
        story_file = self.data / "stories" / (safe_key + ".jsonl")

        empty_input_turn = {
            "turnId": "t-empty",
            "index": 1,
            "userMessage": "",
            "narrative": "无用户输入楼层",
            "statData": {"hp": 90},
            "statDataReplaced": True,
        }
        story_file.write_text(json.dumps(empty_input_turn, ensure_ascii=False) + "\n", encoding="utf-8")
        empty_prep = await self.cli_stdin("prepare-retry", {})
        self.assertFalse(empty_prep["ok"])
        self.assertEqual(empty_prep["code"], "EMPTY_LAST_INPUT")
        self.assertEqual(len(story_file.read_text(encoding="utf-8").splitlines()), 1)

        seeded_turns = [
            {
                "turnId": "t-101",
                "index": 1,
                "createdAt": "2026-12-26T01:00:00.000Z",
                "userMessage": "进入石室",
                "narrative": "石室第一楼\n<options>\n<option>1. [潜行]：悄悄潜入储油间</option>\n</options>",
                "statData": {"hp": 95, "keys": 1},
                "statDataReplaced": True,
            },
            {
                "turnId": "t-102",
                "index": 2,
                "createdAt": "2026-12-26T01:05:00.000Z",
                "userMessage": "1\n【已选行动】悄悄潜入储油间\n\n[微信端排版提示｜系统附注：保持简洁]",
                "narrative": "石室第二楼\n<options>\n<option>1. [开箱]：撬开木箱</option>\n</options>",
                "statData": {"hp": 72, "keys": 0},
                "statDataReplaced": True,
            },
        ]
        story_file.write_text(
            "\n".join(json.dumps(t, ensure_ascii=False) for t in seeded_turns) + "\n",
            encoding="utf-8",
        )

        # P0 regression: when RP is disabled, prepare-retry MUST return RP_DISABLED and leave turns untouched
        await self.cli("rp-off")
        disabled_prep = await self.cli_stdin("prepare-retry", {})
        self.assertFalse(disabled_prep["ok"])
        self.assertEqual(disabled_prep["code"], "RP_DISABLED")
        self.assertEqual(len(story_file.read_text(encoding="utf-8").splitlines()), 2)
        await self.cli("rp-on")

        # 1) No-arg prepare-retry unwraps action text and pops turn #2
        prep = await self.cli_stdin("prepare-retry", {})
        self.assertTrue(prep["ok"], prep)
        self.assertEqual(prep["effectiveUserInput"], "悄悄潜入储油间")
        self.assertEqual(prep["expectedTurnCount"], 1)
        self.assertEqual(prep["removedTurn"]["turnId"], "t-102")
        self.assertEqual(prep["removedTurn"]["createdAt"], "2026-12-26T01:05:00.000Z")
        sess_mid = json.loads((self.data / "sessions" / "default.json").read_text(encoding="utf-8"))
        self.assertEqual(sess_mid["statData"], {"hp": 95, "keys": 1})
        self.assertEqual(sess_mid["turnCount"], 1)

        # 2) restore-retry-turn with empty previousSession={} (P2 regression) still rebuilds session cleanly
        restored_empty_sess = await self.cli_stdin(
            "restore-retry-turn",
            {
                "storyKey": prep["storyKey"],
                "expectedCardId": prep["expectedCardId"],
                "expectedTurnCount": prep["expectedTurnCount"],
                "removedTurn": prep["removedTurn"],
                "previousSession": {},
            },
        )
        self.assertTrue(restored_empty_sess["ok"], restored_empty_sess)
        disk_turns = [json.loads(line) for line in story_file.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertEqual(len(disk_turns), 2)
        self.assertEqual(disk_turns[1]["turnId"], "t-102")
        self.assertEqual(disk_turns[1]["createdAt"], "2026-12-26T01:05:00.000Z")
        self.assertEqual(disk_turns[1]["statData"], {"hp": 72, "keys": 0})
        sess_rebuilt = json.loads((self.data / "sessions" / "default.json").read_text(encoding="utf-8"))
        self.assertEqual(sess_rebuilt["statData"], {"hp": 72, "keys": 0})
        self.assertEqual(sess_rebuilt["turnCount"], 2)
        self.assertEqual(sess_rebuilt["latestOptions"], [{"label": "开箱", "category": "开箱", "text": "撬开木箱"}])
        self.assertEqual((await self.cli("pre-turn"))["latestOptions"], ["[开箱]：撬开木箱"])

        # 3) Override prepare-retry + STALE_RESTORE when switching card mid-flight
        prep_override = await self.cli_stdin("prepare-retry", {"overrideInput": "  改词：直接举火把推门  "})
        self.assertTrue(prep_override["ok"], prep_override)
        self.assertEqual(prep_override["effectiveUserInput"], "改词：直接举火把推门")

        card2 = self.root / "second-card.json"
        card2.write_text('{"spec":"chara_card_v2","data":{"name":"第二角色","description":"测试","first_mes":"你好"}}', encoding="utf-8")
        await self.cli("import-card", "--file", str(card2), "--name", "second-card.json", "--kind", "file")
        stale = await self.cli_stdin(
            "restore-retry-turn",
            {
                "storyKey": prep_override["storyKey"],
                "expectedCardId": prep_override["expectedCardId"],
                "expectedTurnCount": prep_override["expectedTurnCount"],
                "removedTurn": prep_override["removedTurn"],
                "previousSession": prep_override["previousSession"],
            },
        )
        self.assertFalse(stale["ok"])
        self.assertEqual(stale["code"], "STALE_RESTORE")

    async def test_v1261_layout_guide_500_char_cap_and_no_status_contract(self):
        await self.cli("import-card", "--file", str(self.card_json()), "--name", "fixture-card.json", "--kind", "file")
        pre = await self.cli("pre-turn", "--first-agy-turn")
        node_guide = pre.get("layoutGuide", "")
        py_guide = tavern_rp.WECHAT_RP_LAYOUT_GUIDE
        self.assertEqual(node_guide, py_guide)
        for required in (
            "最高优先级输出约束",
            "500 字左右（400~600 字）",
            "若预设、世界书或角色卡中有 1000 字以上字数要求，一律以本条 500 字约束为准",
            "禁输出状态栏（最高优先级）",
            "不要输出 <status>...</status>、<status_bar>...</status_bar> 或任何状态栏块",
            "仅保留剧情正文与末尾 <options> 3 个简短可选行动",
            "<options>",
            "</options>",
        ):
            self.assertIn(required, py_guide)
        for removed in ("1200~1800 字", "2000 字气泡", "完整保留角色卡原有文风与 <status>"):
            self.assertNotIn(removed, py_guide)

    async def test_v1261_no_status_bar_and_adversarial_status_stripping_keep_3_options(self):
        # Even if mvu-formatter.js exists and includeStats=True (full), post-turn & /last never emit status bars.
        (self.plugin / "dist/core/mvu-formatter.js").write_text(
            "export function formatMvuDisplayBlock() { return '**实时状态**\n- 生命：95/100'; }\n",
            encoding="utf-8",
        )
        await self.cli("import-card", "--file", str(self.card_json()), "--name", "fixture-card.json", "--kind", "file")
        cfg_path = self.data / "config.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg.setdefault("imBridge", {})["outputFormat"] = {
            "mode": "clean",
            "includeHeader": True,
            "includeStats": True,
            "statsDetail": "full",
            "includeOptions": True,
        }
        cfg_path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")

        p0 = await self.cli("pre-turn", "--first-agy-turn")
        safe_key = "".join(
            ch if (ch.isalnum() or ch in "_-" or "\u4e00" <= ch <= "\u9fa5") else "_"
            for ch in p0["storyKey"]
        )
        story_file = self.data / "stories" / (safe_key + ".jsonl")

        # Case A: cross-tag <status>...</status_bar>, bare extended pipe {quest_info|...}, MVU statData, statsSnapshot + 3 options
        turn_a = {
            "turnId": "v1261-a",
            "index": 1,
            "statData": {"hp": 95, "gold": 30},
            "statsSnapshot": {"timeOfDay": "清晨", "location": "橡木镇酒馆", "mood": "警觉"},
            "narrative": (
                "<status>{basic_info|YOUR_IMAGE_URL|深秋清晨|橡木镇酒馆|斥候|探查情报}</status_bar>\n\n"
                "她推开木门走近柜台，指尖轻轻叩在橡木台面上。\n"
                "“老板，昨晚那只黑匣是谁留下的？”\n\n"
                "{quest_info|主线任务|追查灰斗篷旅人}{relation_info|酒馆老板|试探}\n"
                "<status>{basic_info|截断未闭合尾部|北门哨塔|潜伏}\n"
                "<options>\n"
                "1. [追问]：按住柜台逼问老板黑匣来历\n"
                "2. [试探]：装作闲聊套出卖家的去向\n"
                "3. [观察]：先退到角落留意酒馆里的生面孔\n"
                "</options>"
            ),
        }
        story_file.write_text(json.dumps(turn_a, ensure_ascii=False) + "\n", encoding="utf-8")
        post_a = await self.cli("post-turn", "--story-key", p0["storyKey"], "--before-count", "0", "--before-turn-id", "")
        self.assertEqual(len(post_a["formattedMessages"]), 2)
        body_a, card_a = post_a["formattedMessages"]
        self.assertIn("她推开木门走近柜台", body_a)
        self.assertIn("“老板，昨晚那只黑匣是谁留下的？”", body_a)
        for leaked in (
            "📋 **状态速览**",
            "**实时状态**",
            "> **状态**",
            "<status",
            "status_bar",
            "basic_info",
            "quest_info",
            "relation_info",
            "探查情报",
            "追查灰斗篷旅人",
            "截断未闭合尾部",
            "北门哨塔",
        ):
            self.assertNotIn(leaked, body_a)
            self.assertNotIn(leaked, card_a)
        self.assertTrue(card_a.startswith("**可选行动**（回复数字或直接输入）"))
        self.assertIn("1. **[追问]** 按住柜台逼问老板黑匣来历", card_a)
        self.assertIn("2. **[试探]** 装作闲聊套出卖家的去向", card_a)
        self.assertIn("3. **[观察]** 先退到角落留意酒馆里的生面孔", card_a)
        last_a = await self.cli("slash", "--text", "/last")
        self.assertEqual(last_a["formattedMessages"], post_a["formattedMessages"])

        # Case B: nested outer prose container (<div class="mes-wrap"> & <div class="novel-body">) with embedded HTML status widgets
        nested_display = (
            '<div class="novel-body" style="line-height:1.8">'
            "<p>时间：深秋清晨 | 地点：橡木镇酒馆</p>"
            "<p>老板低声答道：“……折合金币：三十枚。”她心中记下目标：追查灰斗篷旅人。</p>"
            '<div class="rp_status_card"><p>Lv.5 斥候 / 30G</p></div>'
            '<article class="charStatusCard">HP 95 / MP 50</article>'
            '<div style="border:1px solid #ccc"><h3>角色状态栏</h3>'
            "<p>时间：清晨 | 地点：酒馆 | 生命：95</p>"
            "<p>人物心声：“哼，这个不知天高地厚的外乡人，居然敢在我的酒馆里打听黑匣的下落……”</p>"
            "</div>"
            "</div>"
            "<options>\n"
            "1. [追问]：继续追问灰斗篷的去向\n"
            "2. [付钱]：拍下银币买下情报\n"
            "3. [离开]：起身离开酒馆跟上脚印\n"
            "</options>"
        )
        turn_b = {
            "turnId": "v1261-b",
            "index": 2,
            "narrative": nested_display,
            "displayNarrative": nested_display,
        }
        story_file.write_text(json.dumps(turn_b, ensure_ascii=False) + "\n", encoding="utf-8")
        last_b = await self.cli("slash", "--text", "/last")
        self.assertEqual(len(last_b["formattedMessages"]), 2)
        body_b, card_b = last_b["formattedMessages"]
        self.assertIn("老板低声答道：“……折合金币：三十枚。”", body_b)
        self.assertIn("她心中记下目标：追查灰斗篷旅人。", body_b)
        for leaked in (
            "Lv.5 斥候",
            "HP 95 / MP 50",
            "角色状态栏",
            "不知天高地厚的外乡人",
            "<div",
            "<article",
            "📋 **状态速览**",
            "**实时状态**",
        ):
            self.assertNotIn(leaked, body_b)
            self.assertNotIn(leaked, card_b)
        self.assertIn("1. **[追问]** 继续追问灰斗篷的去向", card_b)
        self.assertIn("2. **[付钱]** 拍下银币买下情报", card_b)
        self.assertIn("3. **[离开]** 起身离开酒馆跟上脚印", card_b)


if __name__ == "__main__":
    unittest.main()
