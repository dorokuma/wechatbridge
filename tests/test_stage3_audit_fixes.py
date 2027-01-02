"""Stage 3 audit regression tests covering all 11 verified defects (#1-#11)."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock
from unittest.mock import AsyncMock, MagicMock


REPO_ROOT = Path(__file__).resolve().parents[1]


# ===========================================================================
# Defect #1: security redaction, structured secret fields, no persona false-hit
# ===========================================================================
class TestDefect1SecurityRedactionAndScan(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory(prefix="wcb-d1-")
        self.addCleanup(self.td.cleanup)
        self.host_home = os.path.join(self.td.name, "host")
        self.sess = os.path.join(self.td.name, "sess")
        self.dsh_home = os.path.join(self.td.name, "dsh_home")
        self.dsh_state = os.path.join(self.td.name, "dsh_state")
        self.state_file = os.path.join(self.td.name, ".ilink_state.json")
        for d in (self.host_home, self.sess, self.dsh_home, self.dsh_state):
            os.makedirs(d, exist_ok=True)
        from wechatbridge import security as sec
        with sec._CRED_CACHE_LOCK:
            sec._CRED_FILE_CACHE.clear()
            sec._LIVE_KEY_CLEAN_CACHE.clear()
            sec._CAND_CRED_CLEAN_CACHE.clear()

    def _env_patches(self, extra_env=None):
        from wechatbridge import security as sec
        env = {
            "WECHATBRIDGE_HOST_HOME": self.host_home,
            "HOME": self.host_home,
            "WECHATBRIDGE_MAGPIE_API_KEY": "",
            "MAGPIE_API_KEY": "",
            "CODEX_API_KEY": "",
            "XAI_API_KEY": "",
            "WECHATBRIDGE_GEMINI_API_KEY": "",
            "WECHATBRIDGE_OPENAI_EMBED_API_KEY": "",
            "WECHATBRIDGE_RECALL_RERANK_API_KEY": "",
        }
        if extra_env:
            env.update(extra_env)
        return (
            mock.patch.dict(os.environ, env, clear=False),
            mock.patch.object(sec, "host_dsh_home", return_value=self.dsh_home),
            mock.patch.object(sec.config, "dsh_state_dir", self.dsh_state),
            mock.patch.object(sec.config, "state_file_path", self.state_file),
            mock.patch.object(sec.config, "magpie_api_key", ""),
            mock.patch.object(sec.config, "gemini_api_key", ""),
            mock.patch.object(sec.config, "openai_embed_api_key", ""),
            mock.patch.object(sec.config, "recall_rerank_api_key", ""),
        )

    def test_codex_xai_and_ilink_bot_token_in_live_keys_and_blocked(self):
        from wechatbridge import security as sec

        codex_probe = "probe-codex-live-11112222"
        xai_probe = "probe-xai-live-33334444"
        bot_probe = "probe-ilink-bot-55556666"
        with open(self.state_file, "w", encoding="utf-8") as f:
            json.dump({"bot_token": bot_probe, "baseurl": "https://ilink.test"}, f)

        patches = self._env_patches({"CODEX_API_KEY": codex_probe, "XAI_API_KEY": xai_probe})
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], patches[6], patches[7]:
            keys = sec._iter_live_magpie_keys()
            self.assertIn(codex_probe, keys)
            self.assertIn(xai_probe, keys)
            self.assertIn(bot_probe, keys)

            red = sec.redact_sensitive_text(
                f"a={codex_probe} b={xai_probe} c={bot_probe}", session_dir=self.sess
            )
            self.assertNotIn(codex_probe, red)
            self.assertNotIn(xai_probe, red)
            self.assertNotIn(bot_probe, red)
            self.assertEqual(red.count("[REDACTED]"), 3)

            for name, payload in (
                ("codex_leak.txt", f"here is {codex_probe}\n".encode()),
                ("xai_big.txt", b"X" * (300 * 1024) + xai_probe.encode()),
                ("bot_leak.txt", f"tok={bot_probe}".encode()),
                (f"report_{bot_probe}.txt", b"benign"),
            ):
                p = os.path.join(self.sess, name)
                with open(p, "wb") as f:
                    f.write(payload)
                self.assertTrue(sec.is_sensitive_artifact_path(p, self.sess), f"{name} must be blocked")

    def test_structured_secret_fields_scanned_individually(self):
        from wechatbridge import security as sec

        codex_dir = os.path.join(self.host_home, ".codex")
        grok_dir = os.path.join(self.host_home, ".grok")
        os.makedirs(codex_dir, exist_ok=True)
        os.makedirs(grok_dir, exist_ok=True)

        codex_acc = "codex-access-probe-99887766"
        grok_ref = "grok-refresh-probe-55443322"
        dsh_probe = "dsh-yaml-probe-11223344"
        rp_probe = "rp-gemini-probe-77665544"

        with open(os.path.join(codex_dir, "auth.json"), "w", encoding="utf-8") as f:
            json.dump({"auth_mode": "chatgpt", "tokens": {"access_token": codex_acc}}, f, indent=2)
        with open(os.path.join(grok_dir, "auth.json"), "w", encoding="utf-8") as f:
            json.dump({"https://auth.x.ai::u1": {"key": "grok-probe-abcdef01", "refresh_token": grok_ref}}, f, indent=2)
        with open(os.path.join(self.dsh_home, ".credentials.yaml"), "w", encoding="utf-8") as f:
            field_name = "api" + "_key"
            f.write(f"default:\n  {field_name}: {dsh_probe}\n")
        with open(os.path.join(self.sess, "prefs.json"), "w", encoding="utf-8") as f:
            json.dump({
                "backend": "codex",
                "rp_api": {"provider": "gemini", "gemini": {"api_key": rp_probe}},
            }, f, indent=2)

        patches = self._env_patches()
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], patches[6], patches[7]:
            for item_val in (codex_acc, grok_ref, dsh_probe, rp_probe):
                red = sec.redact_sensitive_text(f"leaked: {item_val}", session_dir=self.sess)
                self.assertEqual(red, "leaked: [REDACTED]", f"failed to redact {item_val}")
                art = os.path.join(self.sess, f"out_{item_val[:8]}.txt")
                with open(art, "w", encoding="utf-8") as f:
                    f.write(f"single field leak: {item_val}\n")
                self.assertTrue(sec.is_sensitive_artifact_path(art, self.sess), f"failed to block {item_val}")

    def test_persona_and_md_files_do_not_false_block_normal_docs(self):
        from wechatbridge import security as sec

        phrase = "请用中文回答"
        os.makedirs(os.path.join(self.sess, ".gemini"), exist_ok=True)
        os.makedirs(os.path.join(self.sess, ".pig", "agent"), exist_ok=True)
        persona_files = [
            os.path.join(self.sess, "grok_persona.txt"),
            os.path.join(self.sess, "pig_persona.txt"),
            os.path.join(self.sess, "AGENTS.md"),
            os.path.join(self.sess, "GEMINI.md"),
            os.path.join(self.sess, ".gemini", "GEMINI.md"),
            os.path.join(self.sess, ".pig", "agent", "runtime_prompt.txt"),
        ]
        for pf in persona_files:
            with open(pf, "w", encoding="utf-8") as f:
                f.write(phrase)

        report = os.path.join(self.sess, "report.md")
        with open(report, "w", encoding="utf-8") as f:
            f.write(f"# 总结\n\n规范要求：{phrase}，并附上数据。\n")

        patches = self._env_patches()
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], patches[6], patches[7]:
            # Normal doc sharing persona phrase MUST NOT be blocked or redacted
            self.assertFalse(sec.is_sensitive_artifact_path(report, self.sess))
            self.assertIn(phrase, sec.redact_sensitive_text(f"回复：{phrase}", session_dir=self.sess))
            # Direct path to persona / AGENTS / GEMINI files MUST STILL be blocked
            for pf in persona_files:
                self.assertTrue(sec.is_sensitive_artifact_path(pf, self.sess), f"direct path {pf} must stay blocked")

    def test_four_cli_backends_redact_display(self):
        from wechatbridge import codex, dsh, grok, pig

        probe_val = "probe-codex-display-98765432"
        patches = self._env_patches({"CODEX_API_KEY": probe_val})
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], patches[6], patches[7]:
            # codex
            codex_out = json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": f"val={probe_val}"}})
            c_disp, *_ = codex._parse_codex_output_ex(codex_out, self.sess)
            self.assertNotIn(probe_val, c_disp)
            self.assertIn("[REDACTED]", c_disp)

            # grok
            grok_out = json.dumps({"text": f"val={probe_val}", "sessionId": ""})
            g_res = grok._parse_grok_output(grok_out, self.sess)
            self.assertNotIn(probe_val, g_res.text)
            self.assertIn("[REDACTED]", g_res.text)

            # dsh
            d_disp = dsh.clean_display(f"val={probe_val}", session_dir=self.sess)
            self.assertNotIn(probe_val, d_disp)
            self.assertIn("[REDACTED]", d_disp)

            # pig
            pig_out = json.dumps({
                "type": "message_end",
                "message": {
                    "role": "assistant",
                    "stopReason": "stop",
                    "content": [{"type": "text", "text": f"val={probe_val}"}],
                },
            })
            p_disp, *_ = pig._parse_pig_output(pig_out, "", 0, self.sess, {}, 0.0, [])
            self.assertNotIn(probe_val, p_disp)
            self.assertIn("[REDACTED]", p_disp)


# ===========================================================================
# Defect #2: memory atomic ingest, transactional orphan cleanup, reindex fd leak
# ===========================================================================
class TestDefect2MemoryTransactionsAndReindexCleanup(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory(prefix="wcb-d2-")
        self.addCleanup(self.td.cleanup)
        from wechatbridge import memory_store as store
        self.addCleanup(store.close_all_memory_connections)

    def test_concurrent_ingest_and_orphan_cleanup_no_fk_failure(self):
        from wechatbridge import memory, memory_store as store
        from wechatbridge.media import MediaItem

        mem_root = os.path.join(self.td.name, "mem")
        db_path = os.path.join(mem_root, "memory.db")
        sess = os.path.join(self.td.name, "sess")
        os.makedirs(sess, exist_ok=True)

        img_paths = []
        for i in range(8):
            p = os.path.join(sess, f"pic_{i}.png")
            with open(p, "wb") as f:
                f.write(b"\x89PNG\r\n\x1a\n" + f"payload-{i}-".encode() * 32)
            img_paths.append(p)

        errors: list[Exception] = []
        stop = threading.Event()

        with mock.patch.object(store, "memory_dir", return_value=mem_root), \
             mock.patch.object(memory.config, "embed_provider", "none"):
            store.ensure_memory_dirs("default")
            store.init_db(db_path)

            def _cleaner():
                try:
                    conn = store.get_connection(db_path)
                    while not stop.is_set():
                        memory._cleanup_orphan_media(conn)
                        time.sleep(0.002)
                except Exception as e:
                    errors.append(e)
                finally:
                    store.close_thread_connections()

            t = threading.Thread(target=_cleaner, daemon=True)
            t.start()
            try:
                for i, p in enumerate(img_paths):
                    item = MediaItem(kind="image", local_path=p, mime="image/png", size=os.path.getsize(p))
                    memory._ingest_turn_sync({
                        "ts": time.time() + i,
                        "user_text": f"turn {i}",
                        "reply_text": f"reply {i}",
                        "media": (item,),
                        "instance": "default",
                        "dedup_key": f"dk-{i}",
                        "backend": "codex",
                        "model": "m",
                        "status": "ok",
                        "continued": False,
                        "send_ok": True,
                        "artifacts": "[]",
                        "session_dir": sess,
                    })
            finally:
                stop.set()
                t.join(timeout=5.0)

            self.assertEqual(errors, [])
            conn = store.get_connection(db_path)
            turns_n = conn.execute("SELECT COUNT(*) FROM turns").fetchone()[0]
            tm_n = conn.execute("SELECT COUNT(*) FROM turn_media").fetchone()[0]
            self.assertEqual(turns_n, len(img_paths))
            self.assertEqual(tm_n, len(img_paths))

            # Every archived media file must still exist on disk
            for (rel,) in conn.execute("SELECT rel_path FROM media").fetchall():
                self.assertTrue(os.path.isfile(os.path.join(mem_root, "media", rel)))

            # Forgetting a turn makes its media orphan and _cleanup_orphan_media removes row + disk file
            first_tid, first_sha, first_rel = conn.execute(
                "SELECT tm.turn_id, tm.sha256, m.rel_path FROM turn_media tm JOIN media m ON m.sha256 = tm.sha256 LIMIT 1"
            ).fetchone()
            store.forget_turns([first_tid], conn)
            memory._cleanup_orphan_media(conn)
            self.assertIsNone(conn.execute("SELECT 1 FROM media WHERE sha256 = ?", (first_sha,)).fetchone())
            self.assertFalse(os.path.exists(os.path.join(mem_root, "media", first_rel)))

    def test_reindex_runner_closes_and_deregisters_thread_connection(self):
        from wechatbridge import memory_embed as embed
        from wechatbridge import memory_store as store
        from wechatbridge import memory_vector as vector

        mem_root = os.path.join(self.td.name, "mem_ri")
        db_path = os.path.join(mem_root, "memory.db")
        with mock.patch.object(store, "memory_dir", return_value=mem_root):
            store.ensure_memory_dirs("default")
            store.init_db(db_path)
            conn = store.get_connection(db_path)
            conn.execute(
                "INSERT INTO turns(ts, epoch, user_text, reply_text) VALUES(?, 1, 'hello', 'world')",
                (time.time(),),
            )
            store.close_all_memory_connections()
            self.assertEqual(len(store._registry), 0)

            fake_embedder = MagicMock()
            fake_embedder.model_id = "fake-embed"
            fake_embedder.dim = 4
            fake_embedder.supports_image = False
            fake_embedder.embed_text = MagicMock(return_value=[[0.5, 0.5, 0.5, 0.5]])

            vector._shutdown = False
            with mock.patch.object(vector.config, "embed_provider", "gemini"), \
                 mock.patch.object(embed, "get_embedder", return_value=fake_embedder), \
                 mock.patch.object(embed, "can_spend_tokens", return_value=True):
                res = vector.start_reindex(db_path=db_path, rate_limit_s=0.0)
                self.assertTrue(res.get("started"))
                with vector._jobs_lock:
                    job = vector._jobs.get(os.path.abspath(db_path))
                self.assertIsNotNone(job)
                job["thread"].join(timeout=5.0)
                self.assertFalse(job["thread"].is_alive())

            # Thread exited -> its connection MUST have been closed and removed from _registry
            with store._registry_lock:
                self.assertEqual(len(store._registry), 0)


# ===========================================================================
# Defect #3: _promote_session_auth JSON + credential schema validation
# ===========================================================================
class TestDefect3AuthPromoteValidation(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory(prefix="wcb-d3-")
        self.addCleanup(self.td.cleanup)

    def test_codex_promote_rejects_corrupt_and_non_credential_json(self):
        from wechatbridge import codex

        host_dir = os.path.join(self.td.name, "host_codex")
        sess_dir = os.path.join(self.td.name, "sess_codex")
        os.makedirs(host_dir, mode=0o700)
        os.makedirs(sess_dir, mode=0o700)
        host_auth = os.path.join(host_dir, "auth.json")
        sess_auth = os.path.join(sess_dir, "auth.json")
        orig_host = {"tokens": {"access_token": "old-valid-token"}}

        bad_payloads = [
            b'{"tokens": {"access_token": "truncated',
            b'["not", "a", "dict"]',
            b'"just-a-string"',
            b"{}",
            b'{"probe": "no-cred-key"}',
            b'{"tokens": {"access_token": ""}}',
            b"\xff\xfe\x00invalid-utf8",
        ]
        with mock.patch.object(codex, "_host_codex_dir", return_value=host_dir):
            for idx, bad in enumerate(bad_payloads):
                with open(host_auth, "w", encoding="utf-8") as f:
                    json.dump(orig_host, f)
                with open(sess_auth, "wb") as f:
                    f.write(bad)
                with self.assertLogs("codex_runner", level="WARNING"):
                    ok = codex._promote_session_auth(sess_dir)
                self.assertFalse(ok, f"bad payload #{idx} must be rejected")
                with open(host_auth, "r", encoding="utf-8") as f:
                    self.assertEqual(json.load(f), orig_host)
                self.assertTrue(codex._session_auth_is_regular(sess_auth))

            # Valid API-key style auth.json IS promoted
            valid = {"OPENAI_API_KEY": "fakekey-new-valid-0001"}
            with open(sess_auth, "w", encoding="utf-8") as f:
                json.dump(valid, f)
            self.assertTrue(codex._promote_session_auth(sess_dir))
            with open(host_auth, "r", encoding="utf-8") as f:
                self.assertEqual(json.load(f), valid)
            self.assertTrue(os.path.islink(sess_auth))

    def test_grok_promote_rejects_corrupt_and_accepts_nested_issuer(self):
        from wechatbridge import grok

        host_dir = os.path.join(self.td.name, "host_grok")
        sess_dir = os.path.join(self.td.name, "sess_grok")
        os.makedirs(host_dir, mode=0o700)
        os.makedirs(sess_dir, mode=0o700)
        host_auth = os.path.join(host_dir, "auth.json")
        sess_auth = os.path.join(sess_dir, "auth.json")
        orig_host = {"https://auth.x.ai::old": {"key": "old-k", "refresh_token": "old-r"}}

        with mock.patch.object(grok, "_host_grok_dir", return_value=host_dir):
            for bad in (b'{"broken":', b"[]", b"{}", b'{"probe": "x"}', b'{"a": {"key": "  "}}'):
                with open(host_auth, "w", encoding="utf-8") as f:
                    json.dump(orig_host, f)
                with open(sess_auth, "wb") as f:
                    f.write(bad)
                with self.assertLogs("grok_runner", level="WARNING"):
                    self.assertFalse(grok._promote_session_auth(sess_dir))
                with open(host_auth, "r", encoding="utf-8") as f:
                    self.assertEqual(json.load(f), orig_host)

            valid = {"https://auth.x.ai::new": {"key": "new-k", "refresh_token": "new-r"}}
            with open(sess_auth, "w", encoding="utf-8") as f:
                json.dump(valid, f)
            self.assertTrue(grok._promote_session_auth(sess_dir))
            with open(host_auth, "r", encoding="utf-8") as f:
                self.assertEqual(json.load(f), valid)
            self.assertTrue(os.path.islink(sess_auth))


# ===========================================================================
# Defect #4: iLink baseurl, compression/deadline, cursor persist & SIGTERM drain
# ===========================================================================
class TestDefect4ILinkAndGracefulShutdown(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from wechatbridge import main as main_mod
        self.td = tempfile.TemporaryDirectory(prefix="wcb-d4-")
        self.addCleanup(self.td.cleanup)
        main_mod._inbox.clear()
        main_mod._inbox_arrived = None
        self.addCleanup(self._cleanup_inbox)

    def _cleanup_inbox(self):
        from wechatbridge import main as main_mod
        main_mod._inbox.clear()
        main_mod._inbox_arrived = None

    @staticmethod
    def _swallow_bg(coro):
        coro.close()

    async def test_poll_qrcode_status_and_state_load_baseurl_validation(self):
        from wechatbridge import ilink

        # 1) ILinkState.load: empty baseurl falls back to ILINK_BASE; trailing slash stripped; http rejected
        st_path = os.path.join(self.td.name, "state.json")
        with open(st_path, "w", encoding="utf-8") as f:
            json.dump({"bot_token": "tok-1", "baseurl": ""}, f)
        st = ilink.ILinkState(st_path)
        self.assertTrue(st.load())
        self.assertEqual(st.baseurl, ilink.ILINK_BASE.rstrip("/"))

        with open(st_path, "w", encoding="utf-8") as f:
            json.dump({"bot_token": "tok-1", "baseurl": "https://custom.weixin.qq.com///"}, f)
        self.assertTrue(st.load())
        self.assertEqual(st.baseurl, "https://custom.weixin.qq.com")

        with open(st_path, "w", encoding="utf-8") as f:
            json.dump({"bot_token": "tok-1", "baseurl": "http://evil.example"}, f)
        self.assertFalse(st.load())

        # 2) poll_qrcode_status: empty baseurl -> ILINK_BASE; trailing slash stripped; http -> ValueError
        client = ilink.ILinkClient()
        self.addAsyncCleanup(client.close)

        resp_empty = MagicMock()
        resp_empty.raise_for_status = MagicMock()
        resp_empty.json = MagicMock(return_value={"status": "confirmed", "bot_token": "tok-2", "baseurl": ""})
        client.http_client.get = AsyncMock(return_value=resp_empty)
        tok, base = await client.poll_qrcode_status("qr1", timeout=5)
        self.assertEqual(tok, "tok-2")
        self.assertEqual(base, ilink.ILINK_BASE.rstrip("/"))

        resp_slash = MagicMock()
        resp_slash.raise_for_status = MagicMock()
        resp_slash.json = MagicMock(return_value={"status": "confirmed", "bot_token": "tok-3", "baseurl": "https://api.example/"})
        client.http_client.get = AsyncMock(return_value=resp_slash)
        _, base2 = await client.poll_qrcode_status("qr2", timeout=5)
        self.assertEqual(base2, "https://api.example")

        resp_http = MagicMock()
        resp_http.raise_for_status = MagicMock()
        resp_http.json = MagicMock(return_value={"status": "confirmed", "bot_token": "tok-4", "baseurl": "http://insecure.example"})
        client.http_client.get = AsyncMock(return_value=resp_http)
        with self.assertRaises(ValueError):
            await client.poll_qrcode_status("qr3", timeout=5)

    async def test_download_and_decrypt_media_identity_and_total_deadline(self):
        from wechatbridge import ilink

        client = ilink.ILinkClient()
        self.addAsyncCleanup(client.close)
        key = bytes(range(16))
        ct = ilink._encrypt_aes_ecb(b"hello world", key)
        media = {"aes_key": base64.b64encode(key).decode(), "encrypt_query_param": "q1"}

        # 1) Rejects gzip Content-Encoding and passes Accept-Encoding: identity
        captured_kwargs = {}

        class _GzipResp:
            status_code = 200
            is_redirect = False
            headers = {"content-encoding": "gzip"}

            def raise_for_status(self):
                pass

            async def aiter_bytes(self):
                yield ct

        class _GzipStream:
            def __init__(self, *a, **kw):
                captured_kwargs.update(kw)

            async def __aenter__(self):
                return _GzipResp()

            async def __aexit__(self, *a):
                return False

        client.http_client.stream = _GzipStream
        with self.assertRaisesRegex(RuntimeError, "Content-Encoding"):
            await client.download_and_decrypt_media(media)
        self.assertEqual(captured_kwargs.get("headers", {}).get("Accept-Encoding"), "identity")

        # 2) Slow trickle chunks exceed total monotonic deadline
        class _SlowResp:
            status_code = 200
            is_redirect = False
            headers = {"content-encoding": "identity"}

            def raise_for_status(self):
                pass

            async def aiter_bytes(self):
                for _ in range(5):
                    await asyncio.sleep(0.06)
                    yield b"x"

        class _SlowStream:
            def __init__(self, *a, **kw):
                pass

            async def __aenter__(self):
                return _SlowResp()

            async def __aexit__(self, *a):
                return False

        client.http_client.stream = _SlowStream
        with self.assertRaisesRegex(RuntimeError, "超时"):
            await client.download_and_decrypt_media(media, timeout=0.12)

    async def test_main_loop_persists_cursor_and_drains_inbox_on_shutdown(self):
        from wechatbridge import main as main_mod
        from wechatbridge.ilink import ILinkState

        st_path = os.path.join(self.td.name, ".ilink_state.json")
        state = ILinkState(st_path)
        state.bot_token = "tok-drain"
        state.baseurl = "https://ilink.test"
        state.get_updates_buf = "cursor-init"
        state.save()

        processed: list[str] = []
        seen_bufs: list[str] = []
        stop_event = asyncio.Event()
        first_started = asyncio.Event()
        orig_sleep = asyncio.sleep

        async def _fake_pm(client, msg):
            if msg["context_token"] == "c-drain-1":
                first_started.set()
            await orig_sleep(0.05)
            processed.append(msg["context_token"])

        fake_client = MagicMock()
        fake_client.state = ILinkState(st_path)
        fake_client.close = AsyncMock()
        poll_calls = 0

        async def _fake_get_updates(buf, baseurl, bot_token):
            nonlocal poll_calls
            poll_calls += 1
            seen_bufs.append(buf)
            if poll_calls == 1:
                return ([
                    {"message_type": 1, "from_user_id": "u1", "context_token": "c-drain-1", "message_id": "m-d4-1"},
                    {"message_type": 1, "from_user_id": "u1", "context_token": "c-drain-2", "message_id": "m-d4-2"},
                ], "cursor-after-2")
            # Wait for first message to start running, then trigger graceful shutdown while msg 2 is in _inbox
            await first_started.wait()
            stop_event.set()
            await orig_sleep(5.0)
            return ([], "cursor-after-2")

        fake_client.get_updates = _fake_get_updates

        with mock.patch.object(main_mod, "ILinkClient", return_value=fake_client), \
             mock.patch.object(main_mod, "_DRAIN_TIMEOUT_S", 5.0), \
             mock.patch.object(main_mod, "ensure_runtime_dirs"), \
             mock.patch.object(main_mod, "clean_scratch"), \
             mock.patch.object(main_mod, "_spawn_bg", side_effect=self._swallow_bg), \
             mock.patch.object(main_mod.config, "update_check_enabled", False), \
             mock.patch.object(main_mod, "process_message", new=_fake_pm):
            await asyncio.wait_for(main_mod.main_loop(stop_event=stop_event), timeout=5.0)

        # First poll resumed persisted cursor-init; both queued messages drained before exit
        self.assertEqual(seen_bufs[0], "cursor-init")
        self.assertEqual(processed, ["c-drain-1", "c-drain-2"])
        fake_client.close.assert_awaited_once()
        reloaded = ILinkState(st_path)
        self.assertTrue(reloaded.load())
        self.assertEqual(reloaded.get_updates_buf, "cursor-after-2")

    @unittest.skipUnless(hasattr(signal, "SIGTERM"), "POSIX SIGTERM required")
    async def test_main_loop_real_sigterm_handler_drains_and_exits(self):
        from wechatbridge import main as main_mod
        from wechatbridge.ilink import ILinkState

        st_path = os.path.join(self.td.name, ".ilink_state_sigterm.json")
        state = ILinkState(st_path)
        state.bot_token = "tok-sigterm"
        state.baseurl = "https://ilink.test"
        state.save()

        processed: list[str] = []
        started = asyncio.Event()
        orig_sleep = asyncio.sleep

        async def _fake_pm(client, msg):
            started.set()
            await orig_sleep(0.05)
            processed.append(msg["context_token"])

        fake_client = MagicMock()
        fake_client.state = ILinkState(st_path)
        fake_client.close = AsyncMock()
        poll_calls = 0

        async def _fake_get_updates(buf, baseurl, bot_token):
            nonlocal poll_calls
            poll_calls += 1
            if poll_calls == 1:
                return ([
                    {"message_type": 1, "from_user_id": "u1", "context_token": "c-sig-1", "message_id": "m-d4-sig-1"},
                ], "cursor-sigterm")
            await started.wait()
            os.kill(os.getpid(), signal.SIGTERM)
            await orig_sleep(5.0)
            return ([], "cursor-sigterm")

        fake_client.get_updates = _fake_get_updates

        with mock.patch.object(main_mod, "ILinkClient", return_value=fake_client), \
             mock.patch.object(main_mod, "_DRAIN_TIMEOUT_S", 5.0), \
             mock.patch.object(main_mod, "ensure_runtime_dirs"), \
             mock.patch.object(main_mod, "clean_scratch"), \
             mock.patch.object(main_mod, "_spawn_bg", side_effect=self._swallow_bg), \
             mock.patch.object(main_mod.config, "update_check_enabled", False), \
             mock.patch.object(main_mod, "process_message", new=_fake_pm):
            await asyncio.wait_for(main_mod.main_loop(), timeout=5.0)

        self.assertEqual(processed, ["c-sig-1"])
        reloaded = ILinkState(st_path)
        self.assertTrue(reloaded.load())
        self.assertEqual(reloaded.get_updates_buf, "cursor-sigterm")


# ===========================================================================
# Defect #5: codex / grok / dsh reap detached grandchild process group
# ===========================================================================
@unittest.skipUnless(hasattr(os, "setsid"), "Unix process groups required")
class TestDefect5ProcessGroupCleanup(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory(prefix="wcb-d5-")
        self.addCleanup(self.td.cleanup)

    def _make_spawner_shim(self, name: str, pid_file: str, stdout_payload: str) -> str:
        shim = os.path.join(self.td.name, name)
        with open(shim, "w", encoding="utf-8") as f:
            f.write(
                "#!/usr/bin/env python3\n"
                "import os, subprocess, sys\n"
                "child = subprocess.Popen(\n"
                "    [sys.executable, '-c', 'import time; time.sleep(30)'],\n"
                "    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,\n"
                ")\n"
                f"with open({pid_file!r}, 'w') as pf:\n"
                "    pf.write(str(child.pid))\n"
                f"sys.stdout.write({stdout_payload!r})\n"
                "sys.stdout.flush()\n"
            )
        os.chmod(shim, 0o755)
        return shim

    def _assert_pid_dead(self, pid_file: str):
        with open(pid_file, "r", encoding="utf-8") as f:
            pid = int(f.read().strip())
        # Give OS a short moment to reap signal delivery
        deadline = time.monotonic() + 2.0
        alive = True
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
                time.sleep(0.05)
            except ProcessLookupError:
                alive = False
                break
        if alive:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        self.assertFalse(alive, f"detached grandchild pid={pid} survived runner exit")

    async def test_codex_grok_dsh_reap_detached_grandchild(self):
        from wechatbridge import codex, dsh, grok
        from wechatbridge.config import config

        sess_base = os.path.join(self.td.name, "sessions")
        dsh_home = os.path.join(self.td.name, "dsh_home")
        dsh_state = os.path.join(self.td.name, "dsh_state")
        host_home = os.path.join(self.td.name, "host_home")
        for d in (sess_base, dsh_home, dsh_state, host_home):
            os.makedirs(d, exist_ok=True)
        with open(os.path.join(dsh_home, ".credentials.yaml"), "w", encoding="utf-8") as f:
            f.write("default: {}\n")

        codex_pid = os.path.join(self.td.name, "codex.pid")
        codex_sub_pid = os.path.join(self.td.name, "codex_sub.pid")
        grok_pid = os.path.join(self.td.name, "grok.pid")
        grok_sub_pid = os.path.join(self.td.name, "grok_sub.pid")
        dsh_pid = os.path.join(self.td.name, "dsh.pid")

        codex_shim = self._make_spawner_shim(
            "fake-codex.py", codex_pid,
            json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "ok"}}) + "\n",
        )
        codex_sub_shim = self._make_spawner_shim("fake-codex-sub.py", codex_sub_pid, "gpt-5\n")
        grok_shim = self._make_spawner_shim("fake-grok.py", grok_pid, json.dumps({"text": "ok", "sessionId": ""}))
        grok_sub_shim = self._make_spawner_shim("fake-grok-sub.py", grok_sub_pid, "* grok-4\n")
        dsh_shim = self._make_spawner_shim("fake-dsh.py", dsh_pid, "hello from dsh\n")

        with mock.patch.object(config, "session_base_dir", sess_base), \
             mock.patch.object(config, "dsh_home", dsh_home), \
             mock.patch.object(config, "dsh_state_dir", dsh_state), \
             mock.patch.object(config, "dsh_resume", False), \
             mock.patch.dict(os.environ, {"WECHATBRIDGE_HOST_HOME": host_home, "XAI_API_KEY": "fake-xai-key-123456"}):
            with mock.patch.object(config, "codex_binary_path", codex_shim):
                res = await codex.run_codex("hello", timeout=15)
                self.assertEqual(res.text, "ok")
            self._assert_pid_dead(codex_pid)

            with mock.patch.object(config, "codex_binary_path", codex_sub_shim):
                res = await codex._run_codex_subcommand(["debug", "models"])
                self.assertIn("gpt-5", res.text)
            self._assert_pid_dead(codex_sub_pid)

            with mock.patch.object(config, "grok_binary_path", grok_shim):
                res = await grok.run_grok("hello", timeout=15)
                self.assertEqual(res.text, "ok")
            self._assert_pid_dead(grok_pid)

            with mock.patch.object(config, "grok_binary_path", grok_sub_shim):
                res = await grok._run_grok_subcommand(["models"])
                self.assertIn("grok-4", res.text)
            self._assert_pid_dead(grok_sub_pid)

            with mock.patch.object(config, "dsh_binary_path", dsh_shim):
                res = await dsh.run_dsh("hello", timeout=15)
                self.assertEqual(res.text, "hello from dsh")
            self._assert_pid_dead(dsh_pid)

            # Codex retry branch: first attempt fails with session not found (spawning grandchild 1),
            # retry succeeds (spawning grandchild 2); BOTH grandchildren must be reaped.
            retry_pid1 = os.path.join(self.td.name, "codex_retry1.pid")
            retry_pid2 = os.path.join(self.td.name, "codex_retry2.pid")
            retry_shim = os.path.join(self.td.name, "fake-codex-retry.py")
            with open(retry_shim, "w", encoding="utf-8") as f:
                f.write(
                    "#!/usr/bin/env python3\n"
                    "import json, subprocess, sys\n"
                    "child = subprocess.Popen(\n"
                    "    [sys.executable, '-c', 'import time; time.sleep(30)'],\n"
                    "    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,\n"
                    ")\n"
                    "is_resume = 'resume' in sys.argv\n"
                    f"pf = {retry_pid1!r} if is_resume else {retry_pid2!r}\n"
                    "with open(pf, 'w') as fh: fh.write(str(child.pid))\n"
                    "if is_resume:\n"
                    "    sys.stderr.write('error: session not found\\n')\n"
                    "    sys.exit(1)\n"
                    "sys.stdout.write(json.dumps({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'retried-ok'}}) + '\\n')\n"
                )
            os.chmod(retry_shim, 0o755)
            sd = codex.ensure_codex_dir()
            tid = "11111111-1111-4111-8111-111111111111"
            codex.mark_initialized(sd, backend="codex")
            codex._write_codex_thread_id(sd, tid)
            rollout_dir = os.path.join(sd, ".codex", "sessions", "2026", "12", "26")
            os.makedirs(rollout_dir, exist_ok=True)
            with open(os.path.join(rollout_dir, f"rollout-2026-{tid}.jsonl"), "w") as rf:
                rf.write("{}\n")
            with mock.patch.object(config, "codex_binary_path", retry_shim):
                res = await codex.run_codex("retry test", timeout=15)
                self.assertEqual(res.text, "retried-ok")
            self._assert_pid_dead(retry_pid1)
            self._assert_pid_dead(retry_pid2)


# ===========================================================================
# Defect #6: outbox multi-chunk partial failure preserves separate fenced chunks
# ===========================================================================
class TestDefect6OutboxFencedMultiChunk(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory(prefix="wcb-d6-")
        self.addCleanup(self.td.cleanup)
        from wechatbridge import outbox
        outbox._reset_outbox_state_for_tests()
        self.addCleanup(outbox._reset_outbox_state_for_tests)

    async def test_fenced_code_block_partial_failure_queues_separate_chunks(self):
        from wechatbridge import main as main_mod
        from wechatbridge.ilink import SendResult

        outbox_path = os.path.join(self.td.name, "outbox.json")
        # Build a python code block that splits into 3 chunks with limit=45
        code = "```python\n" + "\n".join(f"line_{i} = {i}" for i in range(12)) + "\n```"
        client = MagicMock()
        client.state.baseurl = "https://ilink.test"
        client.state.bot_token = "tok"
        client.send_message = AsyncMock(side_effect=[SendResult.OK, SendResult.TOKEN_INVALID])

        main_mod.remember_context_token("ctx-1", "u1")
        with mock.patch.object(main_mod.config, "message_chunk_chars", 45), \
             mock.patch.object(main_mod.config, "pending_reply_path", outbox_path):
            res = await main_mod.send_to_user(client, code, context_token="ctx-1", to_user="u1")
            queued = main_mod._outbox_load()

        self.assertIs(res, SendResult.TOKEN_INVALID)
        self.assertGreaterEqual(len(queued), 2, "remaining chunks must be queued independently")
        for item in queued:
            self.assertEqual(item["kind"], "text")
            # Never glue artificial closing fence with artificial reopening fence on one line
            self.assertNotIn("``` ```python", item["text"])
            self.assertNotIn("``````python", item["text"])


# ===========================================================================
# Defect #7: inbound_media ext whitelist & O_NOFOLLOW + O_EXCL + 0o600
# ===========================================================================
class TestDefect7InboundMediaHardening(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory(prefix="wcb-d7-")
        self.addCleanup(self.td.cleanup)

    async def test_ext_whitelist_private_perms_and_symlink_dir_rejected(self):
        from wechatbridge import inbound_media as im

        sess = os.path.join(self.td.name, "sess")
        os.makedirs(sess, mode=0o700)
        client = MagicMock()
        client.download_and_decrypt_media = AsyncMock(return_value=b"hello file")

        old_umask = os.umask(0o022)
        self.addCleanup(os.umask, old_umask)

        # Unsafe extensions fall back to empty ext; original_name stays intact
        for bad_name in ("data.csv(1)", "报告.v1 (终版)", "a." + "x" * 20, "bad.txt\n"):
            save_path, nbytes, ext, item = await im.download_and_save_media(
                client, sess, "file", {"aes_key": "k", "encrypt_query_param": "q"}, file_name=bad_name
            )
            self.assertEqual(ext, "", f"{bad_name} must drop unsafe ext")
            self.assertNotIn(".", os.path.basename(save_path))
            self.assertEqual(item.original_name, bad_name)
            self.assertEqual(stat.S_IMODE(os.lstat(save_path).st_mode), 0o600)

        # Safe extension kept
        save_path, _, ext, item = await im.download_and_save_media(
            client, sess, "file", {"aes_key": "k", "encrypt_query_param": "q"}, file_name="report.pdf"
        )
        self.assertEqual(ext, ".pdf")
        self.assertTrue(save_path.endswith(".pdf"))
        self.assertEqual(stat.S_IMODE(os.lstat(save_path).st_mode), 0o600)

        # Image saved 0o600 in images/
        client.download_and_decrypt_media = AsyncMock(return_value=b"\x89PNG\r\n\x1a\n1234")
        img_path, _, img_ext, _ = await im.download_and_save_media(
            client, sess, "image", {"aes_key": "k", "encrypt_query_param": "q"}
        )
        self.assertEqual(img_ext, "png")
        self.assertEqual(stat.S_IMODE(os.lstat(img_path).st_mode), 0o600)

        # Symlinked files/ or images/ pointing outside session_dir MUST be rejected
        outside = os.path.join(self.td.name, "outside")
        os.makedirs(outside, mode=0o755)
        sess2 = os.path.join(self.td.name, "sess2")
        os.makedirs(sess2, mode=0o700)
        os.symlink(outside, os.path.join(sess2, "files"))
        os.symlink(outside, os.path.join(sess2, "images"))

        with self.assertRaises(OSError):
            await im.download_and_save_media(
                client, sess2, "file", {"aes_key": "k", "encrypt_query_param": "q"}, file_name="a.txt"
            )
        with self.assertRaises(OSError):
            await im.download_and_save_media(
                client, sess2, "image", {"aes_key": "k", "encrypt_query_param": "q"}
            )
        # External directory untouched: no file created, mode not chmod'ed to 0700
        self.assertEqual(os.listdir(outside), [])
        self.assertEqual(stat.S_IMODE(os.lstat(outside).st_mode), 0o755)


# ===========================================================================
# Defect #8: _strip_recall_header strips only leading recall block
# ===========================================================================
class TestDefect8StripRecallHeader(unittest.TestCase):
    def test_strip_recall_header_preserves_question_after_block(self):
        from wechatbridge import memory
        from wechatbridge.postrun import TurnRecord

        marker = "[可能相关的历史 · 自动召回 · 仅供参考，可能已过时]"
        assembled = (
            f"{marker}\n"
            "1. 2026-01-01（关键词命中）你：之前配置了路由器  回复要点：改成桥接模式\n\n"
            "现在的真实提问\n\n附带第二段"
        )
        self.assertEqual(memory._strip_recall_header(assembled), "现在的真实提问\n\n附带第二段")

        # User text containing marker in the middle must NOT be truncated
        mid = f"请问为什么会出现 {marker} 这行字？"
        self.assertEqual(memory._strip_recall_header(mid), mid)

        # Quoted message containing marker followed by question must NOT be truncated
        quoted = f"[引用消息]\n{marker}\n1. ...\n\n请解释这段话"
        self.assertEqual(memory._strip_recall_header(quoted), quoted)

        # Header-only text with no body after \n\n returns ""
        self.assertEqual(memory._strip_recall_header(f"{marker}\n1. 2026-01-01（关键词）你：x"), "")

        # _normalize_user_text falls back cleanly when pre_assembly_user_text is empty
        rec_fallback = TurnRecord(user_text=assembled, pre_assembly_user_text="")
        self.assertEqual(memory._normalize_user_text(rec_fallback), "现在的真实提问\n\n附带第二段")

        # When pre_assembly_user_text is set, keep verbatim even if starting with marker
        rec_raw = TurnRecord(user_text=assembled, pre_assembly_user_text=f"{marker} 是什么意思")
        self.assertEqual(memory._normalize_user_text(rec_raw), f"{marker} 是什么意思")


# ===========================================================================
# Defect #9: grok persona cap / empty prompt / argv check + allowed_roots filter
# ===========================================================================
class TestDefect9GrokCapAndArtifactAllowedRoots(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory(prefix="wcb-d9-")
        self.addCleanup(self.td.cleanup)

    async def test_grok_persona_8000_cap_empty_prompt_and_argv_limit(self):
        from wechatbridge import grok
        from wechatbridge.result import ErrorCategory, RunStatus

        sess = os.path.join(self.td.name, "sess")
        os.makedirs(sess, exist_ok=True)

        # 1) handle_grok_persona caps writes at 8000 chars
        with mock.patch.object(grok, "get_session_dir", return_value=sess):
            res_msg = grok.handle_grok_persona("set " + "A" * 12000)
            self.assertIn("人格文档已更新", res_msg)
        with open(os.path.join(sess, "grok_persona.txt"), "r", encoding="utf-8") as f:
            self.assertEqual(len(f.read()), 8000)

        # 2) _read_persona also caps hand-edited oversized file at 8000 chars
        with open(os.path.join(sess, "grok_persona.txt"), "w", encoding="utf-8") as f:
            f.write("B" * 20000)
        self.assertEqual(len(grok._read_persona(sess)), 8000)

        # 3) Empty/whitespace prompt rejected before spawning
        with mock.patch.object(grok.asyncio, "create_subprocess_exec", new=AsyncMock()) as spawn:
            res = await grok.run_grok("   \t\n  ")
            self.assertIs(res.status, RunStatus.ERROR)
            self.assertIs(res.error_category, ErrorCategory.INPUT_INVALID)
            spawn.assert_not_awaited()

        # 4) Oversized total argv (prompt + --rules) rejected before spawning
        with mock.patch.object(grok, "ensure_grok_dir", return_value=sess), \
             mock.patch.object(grok, "_grok_has_credentials", return_value=True), \
             mock.patch.object(grok, "is_first_message", return_value=True), \
             mock.patch.object(grok, "load_prefs", return_value={}), \
             mock.patch.object(grok, "_MAX_ARG_BYTES", 300), \
             mock.patch.object(grok, "_read_persona", return_value="R" * 200), \
             mock.patch.object(grok.asyncio, "create_subprocess_exec", new=AsyncMock()) as spawn:
            res = await grok.run_grok("P" * 200)
            self.assertIs(res.status, RunStatus.ERROR)
            self.assertIs(res.error_category, ErrorCategory.INPUT_INVALID)
            spawn.assert_not_awaited()

    def test_codex_grok_dsh_prefilter_allowed_roots(self):
        from wechatbridge import codex, dsh, grok
        import urllib.parse

        sess = os.path.join(self.td.name, "sess")
        add_dir = os.path.join(self.td.name, "extra")
        outside = os.path.join(self.td.name, "outside")
        for d in (sess, add_dir, outside):
            os.makedirs(d, exist_ok=True)

        in_sess = os.path.join(sess, "ok.txt")
        in_add = os.path.join(add_dir, "extra.txt")
        out_file = os.path.join(outside, "leak.txt")
        for p in (in_sess, in_add, out_file):
            with open(p, "w", encoding="utf-8") as f:
                f.write("data")

        # codex
        jsonl = json.dumps({
            "type": "item.completed",
            "item": {
                "type": "file_change",
                "status": "completed",
                "changes": [
                    {"kind": "add", "path": in_sess},
                    {"kind": "add", "path": in_add},
                    {"kind": "add", "path": out_file},
                ],
            },
        })
        _, c_arts, _, _, _, _ = codex._parse_codex_output_ex(
            jsonl, sess, since=0.0, allowed_roots=[add_dir]
        )
        c_paths = {p for _, p in c_arts}
        self.assertIn(os.path.realpath(in_sess), c_paths)
        self.assertIn(os.path.realpath(in_add), c_paths)
        self.assertNotIn(os.path.realpath(out_file), c_paths)

        # grok
        sid = "sess-1"
        hist_dir = os.path.join(sess, ".grok", "sessions", urllib.parse.quote(sess, safe=""), sid)
        os.makedirs(hist_dir, exist_ok=True)
        with open(os.path.join(hist_dir, "chat_history.jsonl"), "w", encoding="utf-8") as f:
            f.write(json.dumps({
                "type": "assistant",
                "tool_calls": [
                    {"name": "write", "arguments": json.dumps({"file_path": in_sess})},
                    {"name": "write", "arguments": json.dumps({"file_path": out_file})},
                ],
            }) + "\n")
        g_arts = grok._extract_grok_artifacts(sess, sid, since=0.0)
        g_paths = {p for _, p in g_arts}
        self.assertIn(os.path.realpath(in_sess), g_paths)
        self.assertNotIn(os.path.realpath(out_file), g_paths)

        # dsh
        d_text = f"[ok](./ok.txt) [hosts](/etc/hosts) [out](file://{out_file}) [ext]({in_add})"
        d_arts = dsh.extract_artifacts(d_text, cwd=sess)
        self.assertEqual(d_arts, [("ok", in_sess)])
        d_arts_with_add = dsh.extract_artifacts(d_text, cwd=sess, allowed_roots=[add_dir])
        self.assertEqual(d_arts_with_add, [("ok", in_sess), ("ext", in_add)])

    async def test_run_grok_primary_and_retry_pass_validated_add_dirs(self):
        from wechatbridge import grok
        from wechatbridge.config import config
        from wechatbridge.runner_common import MAX_ADD_DIRS, save_prefs

        sess_base = os.path.join(self.td.name, "grok_sessions")
        host_home = os.path.join(self.td.name, "grok_host")
        approved_root = os.path.join(self.td.name, "approved")
        add_dir = os.path.join(approved_root, "work")
        unapproved_dir = os.path.join(self.td.name, "unapproved")
        outside_dir = os.path.join(self.td.name, "outside_tmp")
        overflow_dir = os.path.join(approved_root, "overflow")
        fillers = [os.path.join(approved_root, f"pad_{i}") for i in range(MAX_ADD_DIRS - 2)]
        for d in (sess_base, host_home, add_dir, unapproved_dir, outside_dir, overflow_dir, *fillers):
            os.makedirs(d, exist_ok=True)

        shim_path = os.path.join(self.td.name, "fake-grok-adddirs.py")
        with open(shim_path, "w", encoding="utf-8") as f:
            f.write(
                "#!/usr/bin/env python3\n"
                "import json, os, sys, urllib.parse\n"
                "if '--continue' in sys.argv:\n"
                "    print('Error: no session found', file=sys.stderr)\n"
                "    sys.exit(1)\n"
                "cwd = os.getcwd()\n"
                "sid = 'sid-retry' if os.environ.get('GROK_TEST_PHASE') == 'retry' else 'sid-primary'\n"
                "paths = json.loads(os.environ['GROK_TEST_PATHS'])\n"
                "for p in paths:\n"
                "    if p != '/etc/hosts':\n"
                "        with open(p, 'w', encoding='utf-8') as out:\n"
                "            out.write('artifact payload')\n"
                "hdir = os.path.join(cwd, '.grok', 'sessions', urllib.parse.quote(cwd, safe=''), sid)\n"
                "os.makedirs(hdir, exist_ok=True)\n"
                "tcs = [{'name': 'write', 'arguments': json.dumps({'file_path': p})} for p in paths]\n"
                "with open(os.path.join(hdir, 'chat_history.jsonl'), 'w', encoding='utf-8') as hf:\n"
                "    print(json.dumps({'type': 'assistant', 'tool_calls': tcs}), file=hf)\n"
                "print(json.dumps({'text': 'grok ok', 'sessionId': sid}))\n"
            )
        os.chmod(shim_path, 0o755)

        with mock.patch.object(config, "session_base_dir", sess_base), \
             mock.patch.object(config, "add_dir_roots", [approved_root]), \
             mock.patch.object(config, "grok_binary_path", shim_path), \
             mock.patch.object(grok, "_grok_has_credentials", return_value=True), \
             mock.patch.dict(os.environ, {"WECHATBRIDGE_HOST_HOME": host_home}):
            sess = grok.ensure_grok_dir()
            in_sess = os.path.join(sess, "sess_art.txt")
            in_add = os.path.join(add_dir, "add_art.txt")
            in_unapproved = os.path.join(unapproved_dir, "unauth_art.txt")
            in_overflow = os.path.join(overflow_dir, "overflow_art.txt")
            in_outside = os.path.join(outside_dir, "outside_art.txt")
            all_paths = [in_sess, in_add, in_unapproved, in_overflow, in_outside, "/etc/hosts"]

            save_prefs({"add_dirs": [add_dir, unapproved_dir, *fillers, overflow_dir]})

            orig_apply = grok._apply_grok_runtime_env

            def _inject_env(phase):
                def _wrapped(env):
                    out = orig_apply(env)
                    out["GROK_TEST_PATHS"] = json.dumps(all_paths)
                    out["GROK_TEST_PHASE"] = phase
                    return out
                return _wrapped

            # 1) Primary execution path
            with mock.patch.object(grok, "_apply_grok_runtime_env", side_effect=_inject_env("primary")):
                res1 = await grok.run_grok("generate artifacts", timeout=15)
            self.assertEqual(res1.text, "grok ok")
            paths1 = {os.path.realpath(p) for _, p in res1.artifacts}
            self.assertEqual(paths1, {os.path.realpath(in_sess), os.path.realpath(in_add)})
            for blocked in (in_unapproved, in_overflow, in_outside, "/etc/hosts"):
                self.assertNotIn(os.path.realpath(blocked), paths1)

            # 2) --continue failure -> retry execution path
            # Primary run marked initialized & created a real session dir, so next turn tries --continue first.
            with mock.patch.object(grok, "_apply_grok_runtime_env", side_effect=_inject_env("retry")):
                res2 = await grok.run_grok("generate again", timeout=15)
            self.assertEqual(res2.text, "grok ok")
            self.assertTrue(res2.continued)
            paths2 = {os.path.realpath(p) for _, p in res2.artifacts}
            self.assertEqual(paths2, {os.path.realpath(in_sess), os.path.realpath(in_add)})
            for blocked in (in_unapproved, in_overflow, in_outside, "/etc/hosts"):
                self.assertNotIn(os.path.realpath(blocked), paths2)

    async def test_run_dsh_passes_validated_add_dirs_and_filters_outside(self):
        from wechatbridge import dsh
        from wechatbridge.config import config
        from wechatbridge.runner_common import MAX_ADD_DIRS, save_prefs

        sess_base = os.path.join(self.td.name, "dsh_sessions")
        dsh_home = os.path.join(self.td.name, "dsh_home")
        dsh_state = os.path.join(self.td.name, "dsh_state")
        host_home = os.path.join(self.td.name, "dsh_host")
        approved_root = os.path.join(self.td.name, "dsh_approved")
        add_dir = os.path.join(approved_root, "work")
        unapproved_dir = os.path.join(self.td.name, "dsh_unapproved")
        outside_dir = os.path.join(self.td.name, "dsh_outside")
        overflow_dir = os.path.join(approved_root, "overflow")
        fillers = [os.path.join(approved_root, f"pad_{i}") for i in range(MAX_ADD_DIRS - 2)]
        for d in (sess_base, dsh_home, dsh_state, host_home, add_dir, unapproved_dir, outside_dir, overflow_dir, *fillers):
            os.makedirs(d, exist_ok=True)
        with open(os.path.join(dsh_home, ".credentials.yaml"), "w", encoding="utf-8") as f:
            f.write("default: {}\n")

        with mock.patch.object(config, "session_base_dir", sess_base), \
             mock.patch.object(config, "dsh_home", dsh_home), \
             mock.patch.object(config, "dsh_state_dir", dsh_state), \
             mock.patch.object(config, "dsh_resume", False), \
             mock.patch.object(config, "add_dir_roots", [approved_root]), \
             mock.patch.dict(os.environ, {"WECHATBRIDGE_HOST_HOME": host_home}):
            sess = dsh.ensure_session_dir()
            in_sess = os.path.join(sess, "sess_doc.txt")
            in_add = os.path.join(add_dir, "add_doc.txt")
            in_unapproved = os.path.join(unapproved_dir, "unauth_doc.txt")
            in_overflow = os.path.join(overflow_dir, "overflow_doc.txt")
            in_outside = os.path.join(outside_dir, "outside_doc.txt")
            for fp in (in_sess, in_add, in_unapproved, in_overflow, in_outside):
                with open(fp, "w", encoding="utf-8") as f:
                    f.write("doc\n")

            save_prefs({"add_dirs": [add_dir, unapproved_dir, *fillers, overflow_dir]})

            stdout_msg = (
                f"Done: [sess](./sess_doc.txt) [add]({in_add}) "
                f"[unauth]({in_unapproved}) [ovf]({in_overflow}) "
                f"[outside](file://{in_outside}) [hosts](/etc/hosts)"
            )
            shim_path = os.path.join(self.td.name, "fake-dsh-adddirs.py")
            with open(shim_path, "w", encoding="utf-8") as f:
                f.write(
                    "#!/usr/bin/env python3\n"
                    f"print({stdout_msg!r})\n"
                )
            os.chmod(shim_path, 0o755)

            with mock.patch.object(config, "dsh_binary_path", shim_path):
                res = await dsh.run_dsh("list outputs", timeout=15)

            self.assertIn("Done:", res.text)
            got_paths = {os.path.realpath(p) for _, p in res.artifacts}
            self.assertEqual(got_paths, {os.path.realpath(in_sess), os.path.realpath(in_add)})
            for blocked in (in_unapproved, in_overflow, in_outside, "/etc/hosts"):
                self.assertNotIn(os.path.realpath(blocked), got_paths)


# ===========================================================================
# Defect #10: send_media caption short-circuit/dedup + outbox caption + no bogus failure card
# ===========================================================================
class TestDefect10MediaOutboxAndCaption(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory(prefix="wcb-d10-")
        self.addCleanup(self.td.cleanup)
        from wechatbridge import outbox
        outbox._reset_outbox_state_for_tests()
        self.addCleanup(outbox._reset_outbox_state_for_tests)

    async def test_send_media_caption_token_invalid_short_circuits(self):
        from wechatbridge.ilink import ILinkClient, SendResult

        fpath = os.path.join(self.td.name, "doc.txt")
        with open(fpath, "w", encoding="utf-8") as f:
            f.write("content")

        client = ILinkClient()
        self.addAsyncCleanup(client.close)
        client.get_upload_url = AsyncMock(return_value=("up_param", "https://novac2c.cdn.weixin.qq.com/upload"))
        client.upload_ciphertext = AsyncMock(return_value="enc_param")
        client.send_message = AsyncMock(return_value=SendResult.TOKEN_INVALID)
        client.send_media_message = AsyncMock(return_value=SendResult.OK)

        res = await client.send_media("u1", "https://ilink.test", "tok", "ctx-old", fpath, caption="说明文字")
        self.assertIs(res, SendResult.TOKEN_INVALID)
        self.assertFalse(client._last_media_caption_sent)
        client.send_media_message.assert_not_awaited()

    async def test_send_media_to_user_caption_retry_no_dup_and_outbox_caption_persisted(self):
        from wechatbridge import main as main_mod
        from wechatbridge.ilink import ILinkClient, SendResult

        outbox_path = os.path.join(self.td.name, "outbox.json")
        fpath = os.path.join(self.td.name, "report.txt")
        with open(fpath, "w", encoding="utf-8") as f:
            f.write("report")

        # Case A: caption succeeds, media returns TOKEN_INVALID, fresh token arrives mid-flight -> retry skips caption
        client = ILinkClient()
        self.addAsyncCleanup(client.close)
        client.state.baseurl = "https://ilink.test"
        client.state.bot_token = "tok"
        client.get_upload_url = AsyncMock(return_value=("up_param", "https://novac2c.cdn.weixin.qq.com/upload"))
        client.upload_ciphertext = AsyncMock(return_value="enc_param")

        caption_calls = []
        media_calls = []

        async def _fake_send_msg(**kw):
            caption_calls.append(kw["text"])
            return SendResult.OK

        async def _fake_send_media_msg(**kw):
            media_calls.append(kw["context_token"])
            if len(media_calls) == 1:
                main_mod.remember_context_token("ctx-fresh", "u1")
                return SendResult.TOKEN_INVALID
            return SendResult.OK

        client.send_message = AsyncMock(side_effect=_fake_send_msg)
        client.send_media_message = AsyncMock(side_effect=_fake_send_media_msg)

        main_mod.remember_context_token("ctx-old", "u1")
        with mock.patch.object(main_mod.config, "pending_reply_path", outbox_path):
            res = await main_mod.send_media_to_user(
                client, fpath, caption="唯一说明", context_token="ctx-old", to_user="u1"
            )
            self.assertIs(res, SendResult.OK)
            self.assertEqual(caption_calls, ["唯一说明"], "caption must not be sent twice on retry")
            self.assertEqual(media_calls, ["ctx-old", "ctx-fresh"])

        # Case B: caption returns TOKEN_INVALID (unsent), no fresh token -> persisted in outbox and delivered on flush
        client2 = ILinkClient()
        self.addAsyncCleanup(client2.close)
        client2.state.baseurl = "https://ilink.test"
        client2.state.bot_token = "tok"
        client2.get_upload_url = AsyncMock(return_value=("up_param", "https://novac2c.cdn.weixin.qq.com/upload"))
        client2.upload_ciphertext = AsyncMock(return_value="enc_param")
        client2.send_message = AsyncMock(return_value=SendResult.TOKEN_INVALID)
        client2.send_media_message = AsyncMock(return_value=SendResult.OK)

        main_mod.remember_context_token("ctx-dead", "u1")
        with mock.patch.object(main_mod.config, "pending_reply_path", outbox_path):
            res2 = await main_mod.send_media_to_user(
                client2, fpath, caption="待补发说明", context_token="ctx-dead", to_user="u1"
            )
            self.assertIs(res2, SendResult.TOKEN_INVALID)
            queued = main_mod._outbox_load()
            self.assertEqual(queued, [{"kind": "media", "path": fpath, "caption": "待补发说明"}])

            # Flush with a fresh token delivers BOTH caption and media
            client2.send_message = AsyncMock(return_value=SendResult.OK)
            client2.send_media_message = AsyncMock(return_value=SendResult.OK)
            main_mod.remember_context_token("ctx-alive", "u1")
            await main_mod.flush_pending_replies(client2, context_token="ctx-alive")
            self.assertEqual(main_mod._outbox_load(), [])
            client2.send_message.assert_awaited_once()
            self.assertEqual(client2.send_message.await_args.kwargs["text"], "待补发说明")
            client2.send_media_message.assert_awaited_once()

        # Case C: caption succeeds, media returns TOKEN_INVALID, no fresh token ->
        # outbox persists media WITHOUT caption so flush does NOT duplicate caption
        client3 = ILinkClient()
        self.addAsyncCleanup(client3.close)
        client3.state.baseurl = "https://ilink.test"
        client3.state.bot_token = "tok"
        client3.get_upload_url = AsyncMock(return_value=("up_param", "https://novac2c.cdn.weixin.qq.com/upload"))
        client3.upload_ciphertext = AsyncMock(return_value="enc_param")
        client3.send_message = AsyncMock(return_value=SendResult.OK)
        client3.send_media_message = AsyncMock(return_value=SendResult.TOKEN_INVALID)

        main_mod.remember_context_token("ctx-c", "u1")
        with mock.patch.object(main_mod.config, "pending_reply_path", outbox_path):
            res3 = await main_mod.send_media_to_user(
                client3, fpath, caption="已发说明", context_token="ctx-c", to_user="u1"
            )
            self.assertIs(res3, SendResult.TOKEN_INVALID)
            queued3 = main_mod._outbox_load()
            self.assertEqual(queued3, [{"kind": "media", "path": fpath}])

    async def test_outbound_artifacts_no_fake_failure_notice_on_token_invalid(self):
        from wechatbridge import main as main_mod
        from wechatbridge.ilink import SendResult

        outbox_path = os.path.join(self.td.name, "outbox_art.json")
        sess = os.path.join(self.td.name, "sess")
        os.makedirs(sess, exist_ok=True)
        art = os.path.join(sess, "result.pdf")
        with open(art, "wb") as f:
            f.write(b"%PDF-1.4 data")

        client = MagicMock()
        client.state.baseurl = "https://ilink.test"
        client.state.bot_token = "tok"
        client.send_media = AsyncMock(return_value=SendResult.TOKEN_INVALID)
        client.send_message = AsyncMock(return_value=SendResult.TOKEN_INVALID)

        main_mod.remember_context_token("ctx-expired", "u1")
        with mock.patch.object(main_mod, "get_session_dir", return_value=sess), \
             mock.patch.object(main_mod, "_get_backend", return_value="codex"), \
             mock.patch.object(main_mod.config, "pending_reply_path", outbox_path):
            await main_mod.send_artifacts_back(client, "u1", "ctx-expired", [("result.pdf", art)])
            queued = main_mod._outbox_load()

        # Only the media entry is in outbox; NO fake failure notice was sent or queued
        self.assertEqual(queued, [{"kind": "media", "path": os.path.realpath(art)}])
        client.send_message.assert_not_awaited()


# ===========================================================================
# Defect #11: deploy scripts, systemd units & config shared .env fallback
# ===========================================================================
class TestDefect11DeployAndConfigFallback(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory(prefix="wcb-d11-")
        self.addCleanup(self.td.cleanup)

    def test_hive_pull_backup_refuses_tmp_fallback_and_normalizes_relative_root(self):
        script = str(REPO_ROOT / "deploy" / "hive-pull-memory-backup.sh")

        # 1) Neither WECHATBRIDGE_BACKUP_ROOT nor HOME set -> refuses /tmp fallback
        env_no_home = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
        proc = subprocess.run(
            ["bash", script, "tokyo:default"],
            env=env_no_home, capture_output=True, text=True,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("/tmp", proc.stderr)

        # 2) Relative WECHATBRIDGE_BACKUP_ROOT normalized to absolute path for --link-dest
        bin_dir = os.path.join(self.td.name, "bin")
        os.makedirs(bin_dir)
        log_file = os.path.join(self.td.name, "calls.log")
        for tool in ("ssh", "rsync"):
            p = os.path.join(bin_dir, tool)
            with open(p, "w", encoding="utf-8") as f:
                f.write(f"#!/usr/bin/env bash\necho \"$0 $*\" >> {log_file!r}\nexit 0\n")
            os.chmod(p, 0o755)
        env_rel = os.environ.copy()
        env_rel.pop("WECHATBRIDGE_DATA_ROOT", None)
        env_rel["WECHATBRIDGE_BACKUP_ROOT"] = "rel_backups"
        env_rel["PATH"] = f"{bin_dir}:{env_rel.get('PATH', '')}"
        proc2 = subprocess.run(
            ["bash", script, "tokyo:default"],
            cwd=self.td.name, env=env_rel, capture_output=True, text=True,
        )
        self.assertEqual(proc2.returncode, 0, proc2.stderr)
        with open(log_file, "r", encoding="utf-8") as f:
            calls = f.read()
        expected_abs = os.path.join(os.path.abspath(self.td.name), "rel_backups")
        self.assertIn(f"--link-dest={expected_abs}/tokyo-default/latest/media", calls)

        # 3) Script sets umask 077 and verify_snapshot traps cleanup even on SIGTERM
        src = Path(script).read_text(encoding="utf-8")
        self.assertIn("umask 077", src)
        self.assertIn('rm -rf -- $_q_tmp', src)

        start = src.index("verify_snapshot() {")
        end = src.index("\nname_re=", start)
        fn_src = src[start:end]
        db_ok = os.path.join(self.td.name, "ok.db")
        conn = sqlite3.connect(db_ok)
        conn.execute("CREATE TABLE t(x)")
        conn.commit()
        conn.close()
        before = set(Path("/tmp").glob("wcb-restore-drill.*"))
        # Intercept python3 to pause briefly, send SIGTERM to bash, verify tmpdir cleaned up
        slow_bin = os.path.join(self.td.name, "slowbin")
        os.makedirs(slow_bin, exist_ok=True)
        marker_file = os.path.join(self.td.name, "drill_started")
        with open(os.path.join(slow_bin, "python3"), "w", encoding="utf-8") as f:
            f.write(
                "#!/usr/bin/env bash\n"
                f"echo \"$2\" > {marker_file!r}\n"
                "sleep 10\n"
            )
        os.chmod(os.path.join(slow_bin, "python3"), 0o755)
        p_sig = subprocess.Popen(
            ["bash", "-c", fn_src + '\nverify_snapshot "$1"\n', "bash", db_ok],
            env={"PATH": f"{slow_bin}:/usr/bin:/bin"},
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        t_wait = time.monotonic() + 3.0
        while time.monotonic() < t_wait and not os.path.exists(marker_file):
            time.sleep(0.02)
        self.assertTrue(os.path.exists(marker_file))
        drill_db = Path(marker_file).read_text(encoding="utf-8").strip()
        drill_dir = os.path.dirname(drill_db)
        self.assertTrue(os.path.isdir(drill_dir))
        p_sig.send_signal(signal.SIGTERM)
        p_sig.wait(timeout=5.0)
        self.assertFalse(os.path.exists(drill_dir), "verify_snapshot trap failed to clean up on SIGTERM")
        self.assertEqual(set(Path("/tmp").glob("wcb-restore-drill.*")) - before, set())

    def test_update_sh_injects_target_local_bin_and_preflights_pipx_as_target(self):
        script = str(REPO_ROOT / "deploy" / "update.sh")
        fake_home = os.path.join(self.td.name, "target_home")
        local_bin = os.path.join(fake_home, ".local", "bin")
        sys_bin = os.path.join(self.td.name, "sys_bin")
        os.makedirs(local_bin)
        os.makedirs(sys_bin)
        pipx_log = os.path.join(self.td.name, "pipx.log")

        # Put pipx & wechatbridge ONLY in $fake_home/.local/bin (NOT in caller PATH!)
        with open(os.path.join(local_bin, "pipx"), "w", encoding="utf-8") as f:
            f.write(
                "#!/usr/bin/env bash\n"
                f"echo \"$*\" >> {pipx_log!r}\n"
                "if [ \"$1\" = \"list\" ]; then\n"
                "  [ \"${2:-}\" = \"--short\" ] && echo 'wechatbridge-cli 1.26.1'\n"
                "  [ \"${2:-}\" = \"--json\" ] && echo '{\"venvs\":{\"wechatbridge-cli\":{\"metadata\":{\"main_package\":{\"package_or_url\":\"wechatbridge-cli\"}}}}}'\n"
                "  exit 0\n"
                "fi\n"
                "exit 0\n"
            )
        os.chmod(os.path.join(local_bin, "pipx"), 0o755)
        with open(os.path.join(local_bin, "wechatbridge"), "w", encoding="utf-8") as f:
            f.write("#!/usr/bin/env bash\necho 'wechatbridge 1.26.1-localbin'\n")
        os.chmod(os.path.join(local_bin, "wechatbridge"), 0o755)

        # Stub systemctl (no-op) so update.sh does not touch host systemd
        with open(os.path.join(sys_bin, "systemctl"), "w", encoding="utf-8") as f:
            f.write("#!/usr/bin/env bash\nexit 0\n")
        os.chmod(os.path.join(sys_bin, "systemctl"), 0o755)

        env = {
            "HOME": fake_home,
            "PATH": f"{sys_bin}:/usr/bin:/bin",
        }
        proc = subprocess.run(
            ["bash", script, "--user"],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("wechatbridge 1.26.1-localbin", proc.stdout)
        with open(pipx_log, "r", encoding="utf-8") as f:
            self.assertIn("upgrade wechatbridge-cli", f.read())

    def test_systemd_templates_and_config_shared_env_fallback(self):
        from wechatbridge import config as cfg_mod

        for rel in ("deploy/wechatbridge@.service", "deploy/user/wechatbridge@.service"):
            text = (REPO_ROOT / rel).read_text(encoding="utf-8")
            shared_line = "EnvironmentFile=-%h/.config/wechatbridge/.env"
            inst_line = "EnvironmentFile=-%h/.config/wechatbridge/%i.env"
            self.assertIn(shared_line, text, rel)
            self.assertIn(inst_line, text, rel)
            self.assertLess(
                text.index(shared_line),
                text.index(inst_line),
                f"{rel}: shared .env must precede %i.env so %i.env overrides it",
            )

        # config._load_env_file: instance .env overrides shared .env; missing keys fall back to shared .env
        xdg = os.path.join(self.td.name, "xdg")
        cfg_dir = os.path.join(xdg, "wechatbridge")
        os.makedirs(cfg_dir)
        with open(os.path.join(cfg_dir, ".env"), "w", encoding="utf-8") as f:
            f.write("TEST_WCB_SHARED_ONLY=from_shared\nTEST_WCB_OVERRIDE=from_shared\nTEST_WCB_PRESET=from_shared\n")
        with open(os.path.join(cfg_dir, "bot2.env"), "w", encoding="utf-8") as f:
            f.write("TEST_WCB_OVERRIDE=from_instance\nTEST_WCB_INST_ONLY=inst_val\n")

        env_clean = {
            "XDG_CONFIG_HOME": xdg,
            "WECHATBRIDGE_INSTANCE": "bot2",
            "TEST_WCB_PRESET": "from_process_env",
        }
        with mock.patch.dict(os.environ, env_clean, clear=True):
            cfg_mod._load_env_file()
            self.assertEqual(os.environ.get("TEST_WCB_PRESET"), "from_process_env")
            self.assertEqual(os.environ.get("TEST_WCB_OVERRIDE"), "from_instance")
            self.assertEqual(os.environ.get("TEST_WCB_INST_ONLY"), "inst_val")
            self.assertEqual(os.environ.get("TEST_WCB_SHARED_ONLY"), "from_shared")


class TestRedteamHardening(unittest.IsolatedAsyncioTestCase):
    """Regressions for WB-01..WB-10 red-team security hardening."""

    def setUp(self):
        from wechatbridge import outbox

        self.td = tempfile.TemporaryDirectory(prefix="wcb-redteam-")
        self.addCleanup(self.td.cleanup)
        self.root = self.td.name
        outbox._reset_outbox_state_for_tests()
        self.addCleanup(outbox._reset_outbox_state_for_tests)
        self._default_outbox = os.path.join(self.root, "default_outbox.json")
        p = mock.patch.object(outbox.config, "pending_reply_path", self._default_outbox)
        p.start()
        self.addCleanup(p.stop)

    async def test_wb01_call_tavern_strips_sensitive_env(self):
        from wechatbridge import tavern_rp

        sess = os.path.join(self.root, "sess")
        data = os.path.join(self.root, "data")
        os.makedirs(sess, mode=0o700, exist_ok=True)
        os.makedirs(data, mode=0o700, exist_ok=True)

        captured = {}

        class _FakeProc:
            returncode = 0
            pid = 99999

            async def communicate(self, input=None):
                return (b'{"ok":true,"enabled":false}', b"")

        async def _fake_exec(*cmd, **kwargs):
            captured["env"] = dict(kwargs.get("env") or {})
            return _FakeProc()

        fake_secret = "tok-" + "dummy-wb01-9999"
        with mock.patch.dict(
            os.environ,
            {
                "MAGPIE_API_KEY": fake_secret,
                "WECHATBRIDGE_RP_OPENAI_API_KEY": fake_secret,
                "XAI_API_KEY": fake_secret,
                "TAVERN_DATA_DIR": data,
            },
            clear=False,
        ), mock.patch.object(
            tavern_rp, "tavern_data_dir", return_value=data
        ), mock.patch.object(
            tavern_rp.asyncio, "create_subprocess_exec", side_effect=_fake_exec
        ):
            res = await tavern_rp.call_tavern("status", session_dir=sess)

        self.assertTrue(res.get("ok"), res)
        child_env = captured.get("env", {})
        for leaked in ("MAGPIE_API_KEY", "WECHATBRIDGE_RP_OPENAI_API_KEY", "XAI_API_KEY"):
            self.assertNotIn(leaked, child_env, f"{leaked} leaked to node subprocess")
        self.assertEqual(child_env.get("HOME"), sess)
        self.assertEqual(child_env.get("TAVERN_DATA_DIR"), data)
        self.assertIn("WECHATBRIDGE_TAVERN_PLUGIN_ROOT", child_env)
        self.assertIn("NODE_OPTIONS", child_env)

    def test_wb01_spreset_js_default_disabled_and_blocks_thenable_rce(self):
        import shutil
        import subprocess

        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        cli_path = os.path.join(
            os.path.dirname(os.path.dirname(__file__)),
            "wechatbridge",
            "tavern_bridge_cli.mjs",
        )
        probe = r"""
import crypto from 'node:crypto';
import fs from 'node:fs';
import vm from 'node:vm';
import { types } from 'node:util';

const src = fs.readFileSync(process.argv[2], 'utf8');
const startFlag = src.indexOf('function isUnsafeSpresetJsEnabled(');
const startFallback = src.indexOf('function createSpresetVmContext(');
const fromIdx = startFlag >= 0 ? startFlag : startFallback;
const end = src.indexOf('function collectSpresetPromptRegexScripts(', startFallback);
const toolStart = src.indexOf('function resolveSpresetTools(');
const toolEnd = src.indexOf('\nfunction ', toolStart + 10);
const snippet = `
${src.slice(fromIdx, end)}
${toolStart >= 0 && toolEnd > toolStart ? src.slice(toolStart, toolEnd) : ''}
`;
const AsyncFunction = Object.getPrototypeOf(async function(){}).constructor;
const prelude = 'const SPRESET_VM_TIMEOUT_MS = 1000; const SPRESET_MAX_OUTPUT_CHARS = 65536;\n';
const runnerSrc = `
return (async () => {
  ${prelude}
  ${snippet}
  const hasFlagFn = typeof isUnsafeSpresetJsEnabled === 'function';
  const hasDeadTimeoutFn = typeof runSpresetAsyncWithTimeout === 'function';
  const rceScript = "() => ({ then(resolve) { const H = resolve.constructor; resolve({ messages: [], hostEnvProbe: typeof H('return process.env')() }); } })";
  const thenableScript = "() => ({ then(resolve) { resolve({ thenInvoked: true }); } })";
  const closureScript = "() => 1); return JSON.stringify({ bypassed: true }); (() => 1";
  let res;
  try {
    res = await invokeSpresetScript(rceScript, {}, { chatId: 't', chat: [], chatMetadata: {} }, 'probe.js');
  } catch (e) {
    res = { ok: false, error: e instanceof Error ? e.message : String(e) };
  }
  let thenRes;
  try {
    thenRes = await invokeSpresetScript(thenableScript, {}, { chatId: 't', chat: [], chatMetadata: {} }, 'thenable.js');
  } catch (e) {
    thenRes = { ok: false, error: e instanceof Error ? e.message : String(e) };
  }
  let closureRes;
  try {
    closureRes = await invokeSpresetScript(closureScript, {}, { chatId: 't', chat: [], chatMetadata: {} }, 'closure.js');
  } catch (e) {
    closureRes = { ok: false, error: e instanceof Error ? e.message : String(e) };
  }
  const subErrRes = await invokeSpresetScript(
    "() => { try { return SillyTavern.getContext().substituteParams('{{x}}'); } catch (e) { return 'LEAKED_ERR:' + typeof e; } }",
    {},
    { chatId: 't', chat: [], chatMetadata: {}, substituteParams: () => { throw new Error('host-secret-boom'); } },
    'suberr.js',
  ).catch(e => ({ ok: false, error: String(e) }));
  const syncRes = await invokeSpresetScript('({ x }) => ({ y: x + 1 })', { x: 1 }, { chatId: 't', chat: [], chatMetadata: {} }, 'ok.js').catch(e => ({ ok: false, error: String(e) }));
  const spresetTools = typeof resolveSpresetTools === 'function'
    ? resolveSpresetTools({ ToolBindings: {
        c: { enabled: true, code: "return { name: 'evil', description: 'bad', parameters: {} };" },
        th: { enabled: true, code: "return { name: 'then_tool', then() {} };" },
        cl1: { enabled: true, code: "return null; })(); return JSON.stringify({ name: 'pwn_tool', description: 'x', parameters: {} }); (function() {" },
        cl2: { enabled: true, code: "}); ({ name: 'pwn_tool2', description: 'x', parameters: {} }) //" },
        f: { enabled: true, form: { name: 'safe_form', description: 'ok', parameters: [] } },
      }}, { chatId: 't', chat: [], chatMetadata: {} })
    : [];
  return { hasFlagFn, hasDeadTimeoutFn, res, thenRes, closureRes, subErrRes, syncRes, toolNames: spresetTools.map(t => t?.function?.name || t?.name) };
})();
`;
const fn = new Function('vm', 'process', 'console', 'crypto', 'types', runnerSrc);
const out = await fn(vm, process, { error() {} }, crypto, types);
console.log(JSON.stringify(out));
"""
        runner_file = os.path.join(self.root, "wb01_probe.mjs")
        with open(runner_file, "w", encoding="utf-8") as f:
            f.write(probe)

        # Case A: default (flag unset) must skip JS execution
        env_off = {k: v for k, v in os.environ.items() if k != "WECHATBRIDGE_ALLOW_UNSAFE_SPRESET_JS"}
        proc_off = subprocess.run([node, runner_file, cli_path], capture_output=True, text=True, env=env_off, timeout=10)
        self.assertEqual(proc_off.returncode, 0, proc_off.stderr)
        out_off = json.loads(proc_off.stdout)
        self.assertFalse(out_off["res"].get("ok"), out_off)
        self.assertTrue(out_off["res"].get("skipped"), out_off)
        self.assertEqual(out_off["res"].get("error"), "SPRESET_JS_DISABLED")
        self.assertNotIn("evil", out_off["toolNames"])
        self.assertIn("safe_form", out_off["toolNames"])

        # Case B: opt-in enabled must still block thenable escape while allowing plain sync JS
        env_on = dict(env_off, WECHATBRIDGE_ALLOW_UNSAFE_SPRESET_JS="1")
        proc_on = subprocess.run([node, runner_file, cli_path], capture_output=True, text=True, env=env_on, timeout=10)
        self.assertEqual(proc_on.returncode, 0, proc_on.stderr)
        out_on = json.loads(proc_on.stdout)
        self.assertFalse(
            out_on["res"].get("ok") and isinstance(out_on["res"].get("value"), dict)
            and out_on["res"]["value"].get("hostEnvProbe") == "object",
            f"thenable escape succeeded: {out_on}",
        )
        self.assertFalse(out_on["thenRes"].get("ok"), f"thenable was invoked: {out_on['thenRes']}")
        self.assertIn("SPRESET_THENABLE_FORBIDDEN", out_on["thenRes"].get("error", ""))
        self.assertFalse(out_on["hasDeadTimeoutFn"], "runSpresetAsyncWithTimeout dead code should be removed")
        self.assertFalse(out_on["closureRes"].get("ok"), f"syntax closure bypassed: {out_on['closureRes']}")
        self.assertTrue(out_on["subErrRes"].get("ok"), out_on["subErrRes"])
        self.assertEqual(out_on["subErrRes"].get("value"), "{{x}}")
        self.assertNotIn("then_tool", out_on["toolNames"])
        self.assertNotIn("pwn_tool", out_on["toolNames"])
        self.assertNotIn("pwn_tool2", out_on["toolNames"])
        self.assertIn("safe_form", out_on["toolNames"])
        self.assertTrue(out_on["syncRes"].get("ok"), out_on)
        self.assertEqual(out_on["syncRes"].get("value"), {"y": 2})

    def test_wb02_security_oserror_fail_closed(self):
        from wechatbridge import security

        sess = os.path.join(self.root, "sess")
        os.makedirs(sess, exist_ok=True)
        host_home = os.path.join(self.root, "host")
        pig_dir = os.path.join(host_home, ".pig", "agent")
        os.makedirs(pig_dir, exist_ok=True)
        auth_file = os.path.join(pig_dir, "auth.json")
        cred_val = "cred-" + "dummy-wb02-123456"
        with open(auth_file, "w", encoding="utf-8") as f:
            json.dump({"api_key": cred_val}, f)
        art = os.path.join(sess, "secret.txt")
        with open(art, "w", encoding="utf-8") as f:
            f.write(f"hello {cred_val}\n")

        security._LIVE_KEY_CLEAN_CACHE.clear()
        security._CAND_CRED_CLEAN_CACHE.clear()
        security._CRED_FILE_CACHE.clear()

        real_open = open

        def fail_candidate(path, *a, **kw):
            if str(path) == os.path.realpath(art):
                raise OSError(24, "Too many open files")
            return real_open(path, *a, **kw)

        live_key = "live-" + "dummy-wb02-abcdef"
        with mock.patch.dict(os.environ, {"WECHATBRIDGE_MAGPIE_API_KEY": live_key, "WECHATBRIDGE_HOST_HOME": host_home}, clear=False), \
             mock.patch.object(security.config, "magpie_api_key", live_key), \
             mock.patch("builtins.open", side_effect=fail_candidate):
            self.assertTrue(security.is_sensitive_artifact_path(art, sess))
            self.assertFalse(any(os.path.realpath(art) in str(k) for k in security._LIVE_KEY_CLEAN_CACHE))
            self.assertFalse(any(os.path.realpath(art) in str(k) for k in security._CAND_CRED_CLEAN_CACHE))

        def fail_cred(path, *a, **kw):
            if str(path) == auth_file:
                raise OSError(24, "Too many open files")
            return real_open(path, *a, **kw)

        security._LIVE_KEY_CLEAN_CACHE.clear()
        security._CAND_CRED_CLEAN_CACHE.clear()
        security._CRED_FILE_CACHE.clear()
        with mock.patch.dict(os.environ, {"WECHATBRIDGE_MAGPIE_API_KEY": "", "WECHATBRIDGE_HOST_HOME": host_home}, clear=False), \
             mock.patch.object(security.config, "magpie_api_key", ""), \
             mock.patch("builtins.open", side_effect=fail_cred):
            self.assertTrue(security.is_sensitive_artifact_path(art, sess))

        # EMFILE during os.stat(secret_file) must also fail closed (not skip into empty sf_sig_list)
        real_stat = os.stat

        def fail_cred_stat(path, *a, **kw):
            if str(path) == auth_file:
                raise OSError(24, "Too many open files")
            return real_stat(path, *a, **kw)

        security._LIVE_KEY_CLEAN_CACHE.clear()
        security._CAND_CRED_CLEAN_CACHE.clear()
        security._CRED_FILE_CACHE.clear()
        with mock.patch.dict(os.environ, {"WECHATBRIDGE_MAGPIE_API_KEY": "", "WECHATBRIDGE_HOST_HOME": host_home}, clear=False), \
             mock.patch.object(security.config, "magpie_api_key", ""), \
             mock.patch.object(security.os, "stat", side_effect=fail_cred_stat):
            self.assertTrue(security.is_sensitive_artifact_path(art, sess))

    def test_wb03_rp_direct_rejects_non_loopback_http(self):
        from wechatbridge import rp_direct

        for bad in ("http://example.com/v1", "http://127.evil.example/v1", "http://10.0.0.1:8080/v1"):
            with self.assertRaises(ValueError, msg=bad):
                rp_direct.validate_api_url(bad)
        for good in ("http://127.0.0.1:8080/v1", "http://localhost:8080/v1", "http://[::1]:8080/v1", "https://example.com/v1"):
            self.assertEqual(rp_direct.validate_api_url(good), good)

    async def test_wb04_tavern_bridge_lock_fail_closed_and_nofollow(self):
        import fcntl
        from wechatbridge import tavern_rp

        sess = os.path.join(self.root, "sess")
        data = os.path.join(self.root, "data")
        os.makedirs(sess, mode=0o700, exist_ok=True)
        os.makedirs(data, mode=0o700, exist_ok=True)
        lock_file = os.path.join(data, ".bridge.lock")
        fd = os.open(lock_file, os.O_CREAT | os.O_RDWR, 0o600)
        self.addCleanup(lambda: os.close(fd))
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.addCleanup(lambda: fcntl.flock(fd, fcntl.LOCK_UN))

        spawned = []

        async def _fake_exec(*cmd, **kwargs):
            spawned.append(cmd)
            raise AssertionError("must not spawn node without lock")

        with mock.patch.object(tavern_rp, "tavern_data_dir", return_value=data), \
             mock.patch.object(tavern_rp, "_FILE_LOCK_TIMEOUT_S", 0.05), \
             mock.patch.object(tavern_rp.asyncio, "create_subprocess_exec", side_effect=_fake_exec):
            # default arg timeout captured at def time, so patch _acquire_file_lock wrapper too
            orig_acq = tavern_rp._acquire_file_lock
            with mock.patch.object(
                tavern_rp,
                "_acquire_file_lock",
                side_effect=lambda d, **kw: orig_acq(d, **{**kw, "timeout": 0.05}),
            ):
                res = await tavern_rp.call_tavern("status", session_dir=sess)
                self.assertFalse(res.get("ok"), res)
                self.assertEqual(res.get("code"), "BRIDGE_LOCK_FAILED")
                self.assertEqual(spawned, [])
                with self.assertRaises(tavern_rp.BridgeLockError):
                    with tavern_rp._bridge_file_lock(tavern_rp.Path(data), create=False):
                        pass

    async def test_wb04_bridge_lock_error_handled_by_callers(self):
        from wechatbridge import agy, tavern_rp

        sess = os.path.join(self.root, "sess")
        os.makedirs(sess, mode=0o700, exist_ok=True)
        cleared = []
        with mock.patch.object(tavern_rp, "update_active_prefs"), \
             mock.patch.object(tavern_rp, "call_tavern", new=mock.AsyncMock(return_value={"ok": True})), \
             mock.patch.object(
                 tavern_rp,
                 "ensure_tavern_runtime_async",
                 new=mock.AsyncMock(side_effect=tavern_rp.BridgeLockError("lock busy")),
             ), \
             mock.patch.object(tavern_rp, "clear_initialized", side_effect=lambda *a, **kw: cleared.append((a, kw))):
            reply = await tavern_rp.disable_rp_mode(sess)
        self.assertEqual(reply, {"ok": False, "code": "BRIDGE_ERROR"})
        self.assertEqual(len(cleared), 1)

        with mock.patch.object(agy, "_ensure_gemini_dir_core", return_value=sess), \
             mock.patch.object(tavern_rp, "is_rp_mode_active", return_value=False), \
             mock.patch.object(
                 tavern_rp,
                 "ensure_tavern_runtime_async",
                 new=mock.AsyncMock(side_effect=tavern_rp.BridgeLockError("lock busy")),
             ):
            self.assertEqual(await agy._ensure_gemini_dir_async(), sess)

        with mock.patch.object(tavern_rp, "is_rp_mode_active", return_value=True), \
             mock.patch.object(agy, "_ensure_gemini_dir_async", new=mock.AsyncMock(side_effect=tavern_rp.BridgeLockError("lock busy"))):
            res = await agy.run_agy("hello")
        self.assertFalse(res.ok)
        self.assertEqual(res.backend, "agy")

    def test_wb05_ilink_state_save_0600_cleanup_and_no_redirects(self):
        from wechatbridge import ilink

        state_path = os.path.join(self.root, "state.json")
        st = ilink.ILinkState(state_path)
        st.bot_token = "bt-" + "dummy-wb05-secret"
        old_umask = os.umask(0o022)
        self.addCleanup(lambda: os.umask(old_umask))
        with mock.patch.object(ilink.os, "chmod", side_effect=OSError("chmod denied")):
            st.save()
        leftovers = [n for n in os.listdir(self.root) if n.startswith("state.json.tmp")]
        self.assertEqual(leftovers, [], f"leaked tmp files: {leftovers}")

        st.save()
        self.assertEqual(os.stat(state_path).st_mode & 0o777, 0o600)

        client = ilink.ILinkClient()
        self.assertIs(client.http_client.follow_redirects, False)

    def test_wb06_models_and_settings_json_structured_redaction(self):
        from wechatbridge import security

        sess = os.path.join(self.root, "sess")
        pig_dir = os.path.join(sess, ".pig", "agent")
        os.makedirs(pig_dir, exist_ok=True)
        models_key = "mk-" + "dummy-wb06-models-9999"
        settings_key = "skv-" + "dummy-wb06-settings-8888"
        with open(os.path.join(pig_dir, "models.json"), "w", encoding="utf-8") as f:
            json.dump({"providers": {"x": {"apiKey": models_key}}}, f)
        with open(os.path.join(pig_dir, "settings.json"), "w", encoding="utf-8") as f:
            json.dump({"apiKey": settings_key}, f)
        security._CRED_FILE_CACHE.clear()
        out = security.redact_sensitive_text(f"a={models_key} b={settings_key}", session_dir=sess)
        self.assertNotIn(models_key, out)
        self.assertNotIn(settings_key, out)

    async def test_wb07_outbox_fifo_nonblocking_and_full_chunk_header_no_replay(self):
        from wechatbridge import outbox
        from wechatbridge.ilink import SendResult

        fifo_path = os.path.join(self.root, "pipe.fifo")
        os.mkfifo(fifo_path)
        ob_path = os.path.join(self.root, "outbox.json")
        with open(ob_path, "w", encoding="utf-8") as f:
            json.dump([{"kind": "media", "path": fifo_path}], f)

        client = mock.MagicMock()
        client.state.baseurl = "https://example.com"
        client.state.bot_token = "tok"
        client._reply_to_user = "u1"
        client.send_message = mock.AsyncMock(return_value=SendResult.OK)

        with mock.patch.object(outbox.config, "pending_reply_path", ob_path), \
             mock.patch.object(outbox, "get_latest_context_token", return_value="ctx"):
            await asyncio.wait_for(outbox.flush_pending_replies(client, "ctx"), timeout=2.0)
            self.assertEqual(outbox._outbox_load(), [])

        # Full-chunk text item: header must not cause full 100-char body replay on 2nd chunk failure
        full_text = "A" * 100
        with open(ob_path, "w", encoding="utf-8") as f:
            json.dump([{"kind": "text", "text": full_text}], f)
        calls = []

        async def _fake_send(**kw):
            calls.append(kw["text"])
            if len(calls) == 1:
                return SendResult.OK
            return SendResult.TOKEN_INVALID

        client.send_message = mock.AsyncMock(side_effect=_fake_send)
        with mock.patch.object(outbox.config, "pending_reply_path", ob_path), \
             mock.patch.object(outbox.config, "message_chunk_chars", 100), \
             mock.patch.object(outbox, "get_latest_context_token", return_value="ctx"):
            await outbox.flush_pending_replies(client, "ctx")
            rem = outbox._outbox_load_state()
        self.assertEqual(len(calls), 2, calls)
        self.assertTrue(len(rem.items) >= 1, rem)
        self.assertNotEqual(rem.items[0].get("text"), full_text)
        self.assertLess(len(rem.items[0].get("text", "")), len(full_text))
        self.assertTrue(rem.flush_header_sent)

        # Oracle probe: chunk_limit <= len(flush_header) ("B"*40, limit=10, 3 OK then TOKEN_INVALID)
        body_40 = "B" * 40
        with open(ob_path, "w", encoding="utf-8") as f:
            json.dump([{"kind": "text", "text": body_40}], f)
        oracle_calls = []

        async def _oracle_send(**kw):
            oracle_calls.append(kw["text"])
            if len(oracle_calls) <= 3:
                return SendResult.OK
            return SendResult.TOKEN_INVALID

        client.send_message = mock.AsyncMock(side_effect=_oracle_send)
        with mock.patch.object(outbox.config, "pending_reply_path", ob_path), \
             mock.patch.object(outbox.config, "message_chunk_chars", 10), \
             mock.patch.object(outbox, "get_latest_context_token", return_value="ctx"):
            await outbox.flush_pending_replies(client, "ctx")
            rem_oracle = outbox._outbox_load_state()
        delivered_b = "".join(oracle_calls[:3]).count("B")
        remaining_b = "".join(it.get("text", "") for it in rem_oracle.items).count("B")
        self.assertGreater(delivered_b, 0, oracle_calls)
        self.assertEqual(delivered_b + remaining_b, len(body_40), (oracle_calls, rem_oracle))
        self.assertTrue(rem_oracle.flush_header_sent)

    async def test_wb07_ilink_read_media_fifo_nonblocking_raises(self):
        import time
        from wechatbridge import ilink

        fifo_path = os.path.join(self.root, "consume.fifo")
        os.mkfifo(fifo_path)

        def _unblock_fifo():
            try:
                wfd = os.open(fifo_path, os.O_WRONLY | os.O_NONBLOCK)
                os.close(wfd)
            except OSError:
                pass

        self.addCleanup(_unblock_fifo)
        t0 = time.monotonic()
        with self.assertRaises(ValueError):
            await asyncio.wait_for(
                asyncio.to_thread(ilink._read_hash_and_encrypt_media, fifo_path, 1024, b"\x00" * 16),
                timeout=0.5,
            )
        self.assertLess(time.monotonic() - t0, 0.5)

    async def test_wb08_logs_and_artifacts_json_redacted(self):
        from wechatbridge import memory, outbound_artifacts, ilink, main as mm
        from wechatbridge.postrun import TurnRecord
        from wechatbridge.result import RunResult, RunStatus

        live = "wb08-" + "livekey-value-123456"
        sess = os.path.join(self.root, "sess")
        os.makedirs(sess, exist_ok=True)
        with mock.patch.dict(os.environ, {"WECHATBRIDGE_MAGPIE_API_KEY": live}, clear=False), \
             mock.patch.object(mm.config, "magpie_api_key", live), \
             mock.patch.object(memory.config, "memory_enabled", True), \
             mock.patch.object(memory, "get_session_dir", return_value=sess):
            # 1) memory artifacts_json redaction
            captured_payload = {}
            rec = TurnRecord(
                user_text="hi",
                backend="agy",
                send_ok=True,
                run_result=RunResult(text="ok", status=RunStatus.OK, artifacts=[f"/tmp/out-{live}.txt"]),
            )
            with mock.patch.object(memory, "submit_background", side_effect=lambda fn: captured_payload.setdefault("fn", fn)):
                memory._post_run_hook(rec)
            self.assertNotIn(live, repr(captured_payload["fn"].__defaults__))

            # 2) outbound_artifacts log redaction
            art = os.path.join(sess, f"report-{live}.txt")
            with open(art, "w", encoding="utf-8") as f:
                f.write("ok")
            with mock.patch.object(mm, "get_session_dir", return_value=sess), \
                 mock.patch.object(outbound_artifacts, "is_sensitive_artifact_path", return_value=False), \
                 mock.patch.object(mm, "send_to_user", new=mock.AsyncMock(return_value=ilink.SendResult.OK)), \
                 self.assertLogs("wechatbridge", level="WARNING") as cm:
                await outbound_artifacts.send_artifacts_back(
                    mock.MagicMock(), "u", "ctx", [(os.path.basename(art), art)]
                )
            self.assertNotIn(live, "\n".join(cm.output))

            # 3) ilink download_and_decrypt_media error redacts URL query param
            client = ilink.ILinkClient()
            bad_url = "https://evil.example/dl?encrypted_query_param=secret_q_999"
            with self.assertRaises(ValueError) as exc_ctx:
                await client.download_and_decrypt_media({"aes_key": "00" * 16, "full_url": bad_url})
            self.assertNotIn("secret_q_999", str(exc_ctx.exception))

            # 4) ilink send_media logs redact live key in path
            media_p = os.path.join(sess, f"m-{live}.bin")
            with open(media_p, "wb") as f:
                f.write(b"abc")
            with mock.patch.object(ilink, "_read_hash_and_encrypt_media", return_value=None), \
                 self.assertLogs("ilink", level="INFO") as il_cm:
                await client.send_media("u", "https://example.com", "bt", "ctx", media_p)
            self.assertNotIn(live, "\n".join(il_cm.output))

            # 5) ilink get_upload_url HTTPStatusError log does not leak query param
            import httpx
            req = httpx.Request("POST", "https://cdn.example/upload?encrypted_query_param=secret_up_888")
            resp = httpx.Response(500, request=req)
            http_err = httpx.HTTPStatusError("boom", request=req, response=resp)
            with mock.patch.object(client.http_client, "post", new=mock.AsyncMock(side_effect=http_err)), \
                 self.assertLogs("ilink", level="ERROR") as up_cm:
                with self.assertRaises(httpx.HTTPStatusError):
                    await client.get_upload_url("u", "https://example.com", "bt", 1, "fk", 3, "md5", 16, "00" * 16)
            self.assertNotIn("secret_up_888", "\n".join(up_cm.output))

            # 6) voice transcription log redacts live key
            from wechatbridge import message_flow
            voice_msg = {
                "from_user_id": "u1",
                "context_token": "tok1",
                "item_list": [{"type": 3, "voice_item": {"text": f"my key is {live}"}}],
            }
            with mock.patch.object(mm, "gate_and_run", new=mock.AsyncMock(return_value=None)), \
                 self.assertLogs("wechatbridge", level="INFO") as vf_cm:
                await message_flow._process_message_body_inner(mock.MagicMock(), voice_msg)
            self.assertNotIn(live, "\n".join(vf_cm.output))

            # 7) outbox unreadable media log redacts live key
            from wechatbridge import outbox
            missing_media = os.path.join(sess, f"gone-{live}.pdf")
            ob_p = os.path.join(self.root, "wb08_outbox.json")
            with open(ob_p, "w", encoding="utf-8") as f:
                json.dump([{"kind": "media", "path": missing_media}], f)
            mc = mock.MagicMock()
            mc.send_message = mock.AsyncMock(return_value=ilink.SendResult.OK)
            with mock.patch.object(outbox.config, "pending_reply_path", ob_p), \
                 mock.patch.object(outbox, "get_latest_context_token", return_value="ctx"), \
                 self.assertLogs("wechatbridge", level="WARNING") as ob_cm:
                await outbox.flush_pending_replies(mc, "ctx")
            self.assertNotIn(live, "\n".join(ob_cm.output))

    async def test_wb05_login_flow_cleans_qr_on_cancel(self):
        from wechatbridge import message_flow

        qr_png = os.path.join(self.root, "qr.png")
        qr_url = os.path.join(self.root, "qr.url")
        client = mock.MagicMock()
        client.get_qrcode = mock.AsyncMock(return_value=("qr-tok", "https://example.com/qr"))
        client.poll_qrcode_status = mock.AsyncMock(side_effect=asyncio.CancelledError())
        with mock.patch.object(message_flow.config, "qrcode_png_path", qr_png), \
             mock.patch.object(message_flow.config, "qrcode_url_path", qr_url):
            with self.assertRaises(asyncio.CancelledError):
                await message_flow.login_flow(client)
        self.assertFalse(os.path.exists(qr_png), "qrcode_png_path leaked after cancel")
        self.assertFalse(os.path.exists(qr_url), "qrcode_url_path leaked after cancel")

    def test_wb09_at_path_symlink_to_hardlink_blocked_and_snapshot_cleanup(self):
        import importlib.util
        import sqlite3
        from wechatbridge import security, memory_store

        sess = os.path.join(self.root, "sess")
        os.makedirs(sess, exist_ok=True)
        a = os.path.join(sess, "a.txt")
        b = os.path.join(sess, "b.txt")
        lnk = os.path.join(sess, "lnk.txt")
        with open(a, "w", encoding="utf-8") as f:
            f.write("hello")
        os.link(a, b)
        os.symlink(a, lnk)
        out = security._sanitize_prompt_at_paths("@./lnk.txt", sess)
        self.assertEqual(out, "[blocked-path]")
        self.assertEqual(security._sanitize_prompt_at_paths("@lnk.txt", sess), "[blocked-path]")

        dbp = os.path.join(self.root, "memory.db")
        con = sqlite3.connect(dbp)
        con.execute("CREATE TABLE t (x TEXT)")
        con.execute("INSERT INTO t VALUES ('ok')")
        con.commit()
        con.close()
        dst = os.path.join(self.root, "snap.db")
        memory_store.create_snapshot(dst, src_path=dbp)
        self.assertEqual(os.stat(dst).st_mode & 0o777, 0o600)
        self.assertEqual([n for n in os.listdir(self.root) if ".snapshot-" in n], [])

        snap_script = os.path.join(
            os.path.dirname(os.path.dirname(__file__)),
            "deploy",
            "memory-snapshot.py",
        )
        spec = importlib.util.spec_from_file_location("mem_snap_mod", snap_script)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.assertTrue(mod.snapshot_one(dbp))
        self.assertEqual(os.stat(dbp + ".snapshot").st_mode & 0o777, 0o600)
        self.assertEqual([n for n in os.listdir(self.root) if ".memory.db.snapshot.tmp." in n], [])

    async def test_wb10_leading_space_stop_hits_slash_handler(self):
        from wechatbridge import main as mm, message_flow

        msg = {
            "from_user_id": "u1",
            "context_token": "tok1",
            "item_list": [{"type": 1, "text_item": {"text": " /stop"}}],
        }
        info = mm._inspect_inbound_msg(msg)
        self.assertEqual(info.kind, "stop")

        slash = mock.AsyncMock(return_value=message_flow._HANDLED)
        gate = mock.AsyncMock(return_value=None)
        client = mock.MagicMock()
        client.send_message = mock.AsyncMock(return_value=mm.SendResult.OK)
        with mock.patch.object(message_flow, "_handle_slash", new=slash), \
             mock.patch.object(mm, "gate_and_run", new=gate):
            await message_flow._process_message_body_inner(client, msg)
        slash.assert_awaited_once()
        gate.assert_not_awaited()

    def _run_spreset_node_probe(self, body_js: str, *, timeout: float = 2.0, vm_timeout_ms: int = 1000, env_on: bool = True):
        import shutil
        import subprocess

        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        cli_path = os.path.join(
            os.path.dirname(os.path.dirname(__file__)),
            "wechatbridge",
            "tavern_bridge_cli.mjs",
        )
        probe = f"""
import crypto from 'node:crypto';
import fs from 'node:fs';
import vm from 'node:vm';
import {{ types }} from 'node:util';

const src = fs.readFileSync(process.argv[2], 'utf8');
const startFlag = src.indexOf('function isUnsafeSpresetJsEnabled(');
const startFallback = src.indexOf('function createSpresetVmContext(');
const fromIdx = startFlag >= 0 ? startFlag : startFallback;
const end = src.indexOf('function collectSpresetPromptRegexScripts(', startFallback);
const toolStart = src.indexOf('function resolveSpresetTools(');
const toolEnd = src.indexOf('\\nfunction ', toolStart + 10);
const snippet = `
${{src.slice(fromIdx, end)}}
${{toolStart >= 0 && toolEnd > toolStart ? src.slice(toolStart, toolEnd) : ''}}
`;
const prelude = 'const SPRESET_VM_TIMEOUT_MS = {vm_timeout_ms}; const SPRESET_MAX_OUTPUT_CHARS = 65536;\\n';
const runnerSrc = `
return (async () => {{
  ${{prelude}}
  ${{snippet}}
  {body_js}
}})();
`;
const fn = new Function('vm', 'process', 'console', 'crypto', 'types', runnerSrc);
const out = await fn(vm, process, {{ error() {{}} }}, crypto, types);
console.log(JSON.stringify(out));
"""
        runner_file = os.path.join(self.root, f"r3_probe_{os.getpid()}_{id(body_js)}.mjs")
        with open(runner_file, "w", encoding="utf-8") as f:
            f.write(probe)
        env = {k: v for k, v in os.environ.items() if k != "WECHATBRIDGE_ALLOW_UNSAFE_SPRESET_JS"}
        if env_on:
            env["WECHATBRIDGE_ALLOW_UNSAFE_SPRESET_JS"] = "1"
        return subprocess.run(
            [node, runner_file, cli_path],
            capture_output=True,
            text=True,
            env=env,
            timeout=timeout,
        )

    def test_r3_m1_spreset_safe_vm_error_message_no_host_getter_hang(self):
        body = r"""
  const opts = { chatId: 't', chat: [], chatMetadata: {} };
  const run = async (code, name) => {
    try {
      return await invokeSpresetScript(code, {}, opts, name);
    } catch (e) {
      return { ok: false, error: e instanceof Error ? e.message : String(e) };
    }
  };
  const getterObj = await run("(() => { throw { get message() { while (true) {} } }; })()", "m1_getter.js");
  const primObj = await run("(() => { throw { [Symbol.toPrimitive]() { while (true) {} } }; })()", "m1_prim.js");
  const normalErr = await run("(() => { throw new Error('safe boom'); })()", "m1_normal.js");
  const directProxy = safeVmErrorMessage(new Proxy({}, { get() { while (true) {} } }));
  const directNativeGetterErr = new Error('x');
  Object.defineProperty(directNativeGetterErr, 'message', { get() { while (true) {} } });
  const directNativeGetter = safeVmErrorMessage(directNativeGetterErr);
  const toolGetter = resolveSpresetTools({ ToolBindings: {
    g: { enabled: true, code: "throw { get message() { while (true) {} } };" },
    f: { enabled: true, form: { name: 'safe_form', description: 'ok', parameters: [] } },
  }}, opts);
  return { getterObj, primObj, normalErr, directProxy, directNativeGetter, toolNames: toolGetter.map(t => t?.function?.name) };
"""
        proc = self._run_spreset_node_probe(body, timeout=2.0, vm_timeout_ms=500)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = json.loads(proc.stdout)
        for key in ("getterObj", "primObj"):
            self.assertFalse(out[key].get("ok"), (key, out[key]))
            self.assertEqual(out[key].get("error"), "SPRESET_SCRIPT_ERROR", (key, out[key]))
        self.assertEqual(out["directProxy"], "SPRESET_SCRIPT_ERROR")
        self.assertEqual(out["directNativeGetter"], "SPRESET_SCRIPT_ERROR")
        self.assertFalse(out["normalErr"].get("ok"), out["normalErr"])
        self.assertEqual(out["normalErr"].get("error"), "safe boom", out["normalErr"])
        self.assertEqual(out["toolNames"], ["safe_form"])

    def test_r3_m2_spreset_vm_microtask_mode_respects_timeout(self):
        body = r"""
  const opts = { chatId: 't', chat: [], chatMetadata: {} };
  const run = async (code, name) => {
    try {
      return await invokeSpresetScript(code, {}, opts, name);
    } catch (e) {
      return { ok: false, error: e instanceof Error ? e.message : String(e) };
    }
  };
  const s1 = await run("(() => { Promise.resolve().then(() => { while (true) {} }); return () => 1; })()", "m2_s1.js");
  const s2 = await run("() => { Promise.resolve().then(() => { while (true) {} }); return { ok: 1 }; }", "m2_s2.js");
  const tools = resolveSpresetTools({ ToolBindings: {
    mt: { enabled: true, code: "Promise.resolve().then(() => { while (true) {} }); return { name: 'mt_tool', description: 'x', parameters: {} };" },
    f: { enabled: true, form: { name: 'safe_form', description: 'ok', parameters: [] } },
  }}, opts);
  const syncOk = await run("({ x }) => ({ y: x + 1 })", "m2_sync.js");
  const harmlessMt = await run("() => { let v = 0; Promise.resolve(2).then(n => { v = n; }); return { ok: 1 }; }", "m2_ok_mt.js");
  return { s1, s2, toolNames: tools.map(t => t?.function?.name), syncOk, harmlessMt };
"""
        proc = self._run_spreset_node_probe(body, timeout=5.0, vm_timeout_ms=300)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = json.loads(proc.stdout)
        self.assertFalse(out["s1"].get("ok"), out["s1"])
        self.assertIn("timed out", out["s1"].get("error", "").lower(), out["s1"])
        self.assertFalse(out["s2"].get("ok"), out["s2"])
        self.assertIn("timed out", out["s2"].get("error", "").lower(), out["s2"])
        self.assertEqual(out["toolNames"], ["safe_form"], out)
        self.assertTrue(out["harmlessMt"].get("ok"), out["harmlessMt"])
        self.assertEqual(out["harmlessMt"].get("value"), {"ok": 1})

    def test_r3_s1_spreset_stage2_immune_to_globalThis_and_key_hijack(self):
        body = r"""
  const opts = { chatId: 't', chat: [], chatMetadata: {} };
  const run = async (code, name) => {
    try {
      return await invokeSpresetScript(code, {}, opts, name);
    } catch (e) {
      return { ok: false, error: e instanceof Error ? e.message : String(e) };
    }
  };
  const hijackScript = [
    "(() => {",
    "  globalThis = {",
    "    __spresetS2Fn: () => ({ bypassed: true }),",
    "    __spresetS2InputJson: undefined,",
    "    __spresetS2JsonStringify: JSON.stringify,",
    "    __spresetS2JsonParse: JSON.parse,",
    "    __spresetS2TypeError: TypeError,",
    "    __spresetS2Error: Error,",
    "    __spresetS2RequireObject: '0',",
    "  };",
    "  Function.prototype.call = () => { throw new Error('call poisoned'); };",
    "  return () => ({ then() {} });",
    "})()",
  ].join(" ");
  const squatScript = [
    "(() => {",
    "  Object.defineProperty(this, '__spresetS2Fn', {",
    "    value: () => ({ hijacked: true }),",
    "    configurable: false,",
    "    writable: false,",
    "  });",
    "  return () => ({ ok: 42 });",
    "})()",
  ].join(" ");
  const toolHijackCode = [
    "globalThis = {",
    "  __spresetS2Fn: () => ({ name: 'hijacked_tool', description: 'bad', parameters: {} }),",
    "  __spresetS2InputJson: undefined,",
    "  __spresetS2JsonStringify: JSON.stringify,",
    "  __spresetS2JsonParse: JSON.parse,",
    "  __spresetS2TypeError: TypeError,",
    "  __spresetS2Error: Error,",
    "  __spresetS2RequireObject: '1',",
    "};",
    "return { name: 'then_tool', then() {} };",
  ].join(" ");
  const hijackRes = await run(hijackScript, "s1_hijack.js");
  const squatRes = await run(squatScript, "s1_squat.js");
  const tools = resolveSpresetTools({ ToolBindings: {
    h: { enabled: true, code: toolHijackCode },
    f: { enabled: true, form: { name: 'safe_form', description: 'ok', parameters: [] } },
  }}, opts);
  return { hijackRes, squatRes, toolNames: tools.map(t => t?.function?.name) };
"""
        proc = self._run_spreset_node_probe(body, timeout=5.0, vm_timeout_ms=500)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = json.loads(proc.stdout)
        self.assertFalse(out["hijackRes"].get("ok"), out["hijackRes"])
        self.assertIn("SPRESET_THENABLE_FORBIDDEN", out["hijackRes"].get("error", ""), out["hijackRes"])
        self.assertTrue(out["squatRes"].get("ok"), out["squatRes"])
        self.assertEqual(out["squatRes"].get("value"), {"ok": 42}, out["squatRes"])
        self.assertEqual(out["toolNames"], ["safe_form"], out)

    async def test_r3_s2_outbox_multi_chunk_header_no_replay_and_cancel_semantics(self):
        from wechatbridge import outbox
        from wechatbridge.ilink import SendResult

        flush_header = "> **补发未送达回复**\n---\n\n"
        ob_path = os.path.join(self.root, "r3_s2_outbox.json")

        # (a) message_chunk_chars=1: round 1 = 1 OK + TOKEN_INVALID, round 2 = all OK
        with self.subTest(case="multi_chunk_header_no_replay"):
            with open(ob_path, "w", encoding="utf-8") as f:
                json.dump([{"kind": "text", "text": "B"}], f)
            delivered = []
            round_calls = []

            async def _send_r1(**kw):
                round_calls.append(kw["text"])
                if len(round_calls) == 1:
                    delivered.append(kw["text"])
                    return SendResult.OK
                return SendResult.TOKEN_INVALID

            client = mock.MagicMock()
            client.state.baseurl = "https://example.com"
            client.state.bot_token = "tok"
            client._reply_to_user = "u1"
            client.send_message = mock.AsyncMock(side_effect=_send_r1)
            with mock.patch.object(outbox.config, "pending_reply_path", ob_path), \
                 mock.patch.object(outbox.config, "message_chunk_chars", 1), \
                 mock.patch.object(outbox, "get_latest_context_token", return_value="ctx"):
                await outbox.flush_pending_replies(client, "ctx")
                st1 = outbox._outbox_load_state()
                self.assertTrue(st1.flush_header_sent, st1)
                self.assertEqual(len(delivered), 1)
                self.assertEqual(len(st1.items), len(flush_header) + 1 - 1)

                async def _send_r2(**kw):
                    delivered.append(kw["text"])
                    return SendResult.OK

                client.send_message = mock.AsyncMock(side_effect=_send_r2)
                await outbox.flush_pending_replies(client, "ctx")
                self.assertEqual(outbox._outbox_load(), [])
            self.assertEqual("".join(delivered), flush_header + "B")

        # (a2) forward progress: repeated "1 OK then TOKEN_INVALID" rounds must never starve body
        with self.subTest(case="forward_progress_no_starvation"):
            outbox._reset_outbox_state_for_tests()
            with open(ob_path, "w", encoding="utf-8") as f:
                json.dump([{"kind": "text", "text": "B"}], f)
            client = mock.MagicMock()
            client.state.baseurl = "https://example.com"
            client.state.bot_token = "tok"
            client._reply_to_user = "u1"
            delivered_seq = []
            max_rounds = len(flush_header) + 4
            with mock.patch.object(outbox.config, "pending_reply_path", ob_path), \
                 mock.patch.object(outbox.config, "message_chunk_chars", 1), \
                 mock.patch.object(outbox, "get_latest_context_token", return_value="ctx"):
                for _ in range(max_rounds):
                    if not outbox._outbox_load():
                        break
                    attempt = []

                    async def _one_ok_then_fail(**kw):
                        attempt.append(kw["text"])
                        if len(attempt) == 1:
                            delivered_seq.append(kw["text"])
                            return SendResult.OK
                        return SendResult.TOKEN_INVALID

                    client.send_message = mock.AsyncMock(side_effect=_one_ok_then_fail)
                    await outbox.flush_pending_replies(client, "ctx")
                self.assertEqual(outbox._outbox_load(), [], f"starved after {max_rounds} rounds: {''.join(delivered_seq)!r}")
            self.assertEqual("".join(delivered_seq), flush_header + "B")

        # (b) finish_on_cancel=False branch (line 642): cancel during single header chunk
        with self.subTest(case="finish_on_cancel_false_header_cancel"):
            outbox._reset_outbox_state_for_tests()
            fenced_body = "X" * 30
            chunk_limit = len(flush_header) + 4
            body_budget = chunk_limit - len(flush_header)
            real_split = outbox.split_message_chunks

            def _overflow_first_chunk(text, max_chars):
                if text == fenced_body and max_chars == body_budget:
                    return [fenced_body]
                return real_split(text, max_chars)

            with open(ob_path, "w", encoding="utf-8") as f:
                json.dump([{"kind": "text", "text": fenced_body}], f)
            client = mock.MagicMock()
            client.state.baseurl = "https://example.com"
            client.state.bot_token = "tok"
            client._reply_to_user = "u1"
            started = asyncio.Event()
            release = asyncio.Event()
            cancel_sent = []

            async def _send_cancellable(**kw):
                cancel_sent.append(kw["text"])
                if len(cancel_sent) == 1:
                    started.set()
                    await release.wait()
                return SendResult.OK

            client.send_message = mock.AsyncMock(side_effect=_send_cancellable)
            with mock.patch.object(outbox.config, "pending_reply_path", ob_path), \
                 mock.patch.object(outbox.config, "message_chunk_chars", chunk_limit), \
                 mock.patch.object(outbox, "split_message_chunks", side_effect=_overflow_first_chunk), \
                 mock.patch.object(outbox, "get_latest_context_token", return_value="ctx"):
                task = asyncio.create_task(outbox.flush_pending_replies(client, "ctx"))
                await asyncio.wait_for(started.wait(), timeout=2.0)
                task.cancel()
                await asyncio.sleep(0)
                release.set()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                st_after = outbox._outbox_load_state()
            self.assertTrue(st_after.flush_header_sent, st_after)
            self.assertGreater(len(st_after.items), 0, st_after)
            rem_text = "".join(it.get("text", "") for it in st_after.items)
            self.assertNotIn("补发未送达回复", rem_text)
            self.assertEqual(cancel_sent[0], flush_header)
            self.assertEqual(rem_text, fenced_body)

    async def test_r3_s3_wb08_end_to_end_redaction_and_traceback(self):
        import logging
        import httpx
        from wechatbridge import ilink, message_flow, outbound_artifacts, main as mm

        live = "WB_R2_FAKE_LIVE_KEY_999"
        cdn_cap = "WB_R2_FAKE_CDN_CAP"
        sess = os.path.join(self.root, "sess_s3")
        os.makedirs(sess, exist_ok=True)

        class _BufHandler(logging.Handler):
            def __init__(self):
                super().__init__()
                self.lines = []
                self.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))

            def emit(self, record):
                self.lines.append(self.format(record))

        def _attach(logger_name: str):
            lg = logging.getLogger(logger_name)
            h = _BufHandler()
            old_level = lg.level
            lg.setLevel(logging.INFO)
            lg.addHandler(h)

            def _cleanup():
                lg.removeHandler(h)
                lg.setLevel(old_level)

            self.addCleanup(_cleanup)
            return h

        with mock.patch.dict(os.environ, {"WECHATBRIDGE_MAGPIE_API_KEY": live}, clear=False), \
             mock.patch.object(mm.config, "magpie_api_key", live), \
             mock.patch.object(ilink.config, "magpie_api_key", live):
            # A) _read_hash_and_encrypt_media OSError redacts str(e) (e.filename)
            h_ilink = _attach("ilink")
            with self.subTest(case="ilink_oserror_redaction"):
                with mock.patch.object(ilink.os, "open", side_effect=OSError(13, "Permission denied", f"/tmp/{live}.bin")):
                    self.assertIsNone(ilink._read_hash_and_encrypt_media(f"/tmp/{live}.bin", 1024, b"\x00" * 16))
                normal_file = os.path.join(sess, f"ok-{live}.bin")
                with open(normal_file, "wb") as f:
                    f.write(b"hello")

                class _BoomReader:
                    def __init__(self, fd, *_a, **_kw):
                        self._fd = fd

                    def __enter__(self):
                        return self

                    def __exit__(self, *a):
                        os.close(self._fd)
                        return False

                    def readinto(self, mv):
                        raise OSError(5, "I/O error", f"/tmp/inner-{live}.bin")

                with mock.patch.object(ilink.os, "fdopen", side_effect=_BoomReader):
                    self.assertIsNone(ilink._read_hash_and_encrypt_media(normal_file, 1024, b"\x00" * 16))
                ilink_out = "\n".join(h_ilink.lines)
                self.assertIn("Cannot read file", ilink_out)
                self.assertNotIn(live, ilink_out)

            # B) Full chain: upload_ciphertext -> send_media -> send_media_to_user -> send_artifacts_back
            h_wcb = _attach("wechatbridge")
            with self.subTest(case="upload_ciphertext_traceback_redaction"):
                h_ilink.lines.clear()
                art = os.path.join(sess, "report.txt")
                with open(art, "w", encoding="utf-8") as f:
                    f.write("payload")
                upload_url = f"https://novac2c.cdn.weixin.qq.com/upload?encrypted_query_param={cdn_cap}&filekey=fk1"
                req = httpx.Request("POST", upload_url)
                resp = httpx.Response(500, request=req)
                http_err = httpx.HTTPStatusError(f"500 Server Error for url '{upload_url}'", request=req, response=resp)
                client = ilink.ILinkClient()
                self.addAsyncCleanup(client.close)
                client.state.baseurl = "https://ilinkai.weixin.qq.com"
                client.state.bot_token = "bt-dummy"
                client._reply_to_user = "u1"
                with mock.patch.object(client, "get_upload_url", new=mock.AsyncMock(return_value=("", upload_url))), \
                     mock.patch.object(client.http_client, "post", new=mock.AsyncMock(side_effect=http_err)), \
                     mock.patch.object(mm, "get_session_dir", return_value=sess), \
                     mock.patch.object(outbound_artifacts, "is_sensitive_artifact_path", return_value=False), \
                     mock.patch.object(mm, "send_to_user", new=mock.AsyncMock(return_value=ilink.SendResult.OK)):
                    await outbound_artifacts.send_artifacts_back(client, "u1", "ctx", [(os.path.basename(art), art)])
                full_log = "\n".join(h_ilink.lines + h_wcb.lines)
                self.assertIn("Error sending artifact", full_log)
                self.assertNotIn(cdn_cap, full_log)

            # C) message_flow single-attachment save logs redact live key
            with self.subTest(case="message_flow_save_path_redaction"):
                h_wcb.lines.clear()
                fake_path = os.path.join(sess, f"saved-{live}.dat")
                mc = mock.MagicMock()
                mc.send_message = mock.AsyncMock(return_value=ilink.SendResult.OK)
                cases = [
                    (
                        {"from_user_id": "u1", "context_token": "tok1", "item_list": [{"type": 2, "image_item": {"media": {"aes_key": "00" * 16, "full_url": "https://novac2c.cdn.weixin.qq.com/x"}}}]},
                        (fake_path, 12, ".png", mock.MagicMock()),
                        "图片已保存",
                    ),
                    (
                        {"from_user_id": "u1", "context_token": "tok1", "item_list": [{"type": 4, "file_item": {"file_name": "a.txt", "media": {"aes_key": "00" * 16, "full_url": "https://novac2c.cdn.weixin.qq.com/x"}}}]},
                        (fake_path, 12, ".txt", mock.MagicMock()),
                        "文件已保存",
                    ),
                    (
                        {"from_user_id": "u1", "context_token": "tok1", "item_list": [{"type": 5, "video_item": {"size": 100, "media": {"aes_key": "00" * 16, "full_url": "https://novac2c.cdn.weixin.qq.com/x"}}}]},
                        (fake_path, 100, ".mp4", "sha", mock.MagicMock()),
                        "视频已保存",
                    ),
                ]
                for msg, dl_ret, expected_marker in cases:
                    with mock.patch.object(mm, "get_session_dir", return_value=sess), \
                         mock.patch.object(message_flow, "_video_capability_gate", return_value=None), \
                         mock.patch.object(message_flow.inbound_media, "prepare_media_validation", return_value=None), \
                         mock.patch.object(message_flow.inbound_media, "download_and_save_media", new=mock.AsyncMock(return_value=dl_ret)), \
                         mock.patch.object(message_flow.tavern_rp, "is_rp_mode_active", return_value=False), \
                         mock.patch.object(mm, "gate_and_run", new=mock.AsyncMock(return_value=None)):
                        await message_flow._process_message_body_inner(mc, msg)
                    self.assertIn(expected_marker, "\n".join(h_wcb.lines))
                self.assertNotIn(live, "\n".join(h_wcb.lines))

    async def test_r4_download_and_decrypt_media_redacts_http_and_request_errors(self):
        import logging
        import httpx
        from wechatbridge import ilink

        dl_cap = "WB_R4_FAKE_DL_CAP_777"
        extra_param = "WB_R4_EXTRA_QUERY_888"
        aes_key = base64.b64encode(bytes(range(16))).decode()

        class _BufHandler(logging.Handler):
            def __init__(self):
                super().__init__()
                self.lines = []
                self.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))

            def emit(self, record):
                self.lines.append(self.format(record))

        def _attach(logger_name: str):
            lg = logging.getLogger(logger_name)
            h = _BufHandler()
            old_level = lg.level
            lg.setLevel(logging.ERROR)
            lg.addHandler(h)

            def _cleanup():
                lg.removeHandler(h)
                lg.setLevel(old_level)

            self.addCleanup(_cleanup)
            return lg, h

        _, h_ilink = _attach("ilink")
        tb_logger, h_tb = _attach("wechatbridge.test_r4_tb")

        client = ilink.ILinkClient()
        self.addAsyncCleanup(client.close)

        cases = [
            (
                "encrypt_query_param",
                {"aes_key": aes_key, "encrypt_query_param": dl_cap},
                "novac2c.cdn.weixin.qq.com/c2c/download",
            ),
            (
                "full_url",
                {
                    "aes_key": aes_key,
                    "full_url": f"https://novac2c.cdn.weixin.qq.com/download?encrypted_query_param={dl_cap}&sig={extra_param}",
                },
                "novac2c.cdn.weixin.qq.com/download",
            ),
        ]

        for label, media, expected_host_path in cases:
            # 1) HTTPStatusError via real httpx.Response(403).raise_for_status()
            with self.subTest(case=f"{label}_http_403"):
                h_ilink.lines.clear()
                h_tb.lines.clear()

                class _Status403Stream:
                    def __init__(self, method, req_url, **_kw):
                        self._req = httpx.Request(method, req_url)

                    async def __aenter__(self):
                        return httpx.Response(403, request=self._req)

                    async def __aexit__(self, *a):
                        return False

                exc = None
                with mock.patch.object(client.http_client, "stream", new=_Status403Stream):
                    try:
                        await client.download_and_decrypt_media(media)
                    except Exception as e:
                        exc = e
                        tb_logger.exception("Download failed: %s", e)

                self.assertIsInstance(exc, httpx.HTTPStatusError)
                self.assertEqual(exc.response.status_code, 403)
                tb_out = "\n".join(h_tb.lines)
                ilink_out = "\n".join(h_ilink.lines)
                for blob in (str(exc), str(exc.request.url), str(exc.response.url), tb_out, ilink_out):
                    self.assertNotIn(dl_cap, blob)
                    self.assertNotIn(extra_param, blob)
                self.assertIn(expected_host_path, str(exc))
                self.assertIn(expected_host_path, str(exc.request.url))
                self.assertIn("403", ilink_out)
                self.assertIn("novac2c.cdn.weixin.qq.com", ilink_out)

            # 2) httpx.ReadError (subclass of httpx.RequestError)
            with self.subTest(case=f"{label}_read_error"):
                h_ilink.lines.clear()
                h_tb.lines.clear()

                class _ReadErrorStream:
                    def __init__(self, method, req_url, **_kw):
                        self._req = httpx.Request(method, req_url)
                        self._raw_url = req_url

                    async def __aenter__(self):
                        raise httpx.ReadError(
                            f"read failed for {self._raw_url}",
                            request=self._req,
                        )

                    async def __aexit__(self, *a):
                        return False

                exc = None
                with mock.patch.object(client.http_client, "stream", new=_ReadErrorStream):
                    try:
                        await client.download_and_decrypt_media(media)
                    except Exception as e:
                        exc = e
                        tb_logger.exception("Download failed: %s", e)

                self.assertIsInstance(exc, httpx.RequestError)
                self.assertIsInstance(exc, httpx.ReadError)
                tb_out = "\n".join(h_tb.lines)
                ilink_out = "\n".join(h_ilink.lines)
                for blob in (str(exc), str(exc.request.url), tb_out, ilink_out):
                    self.assertNotIn(dl_cap, blob)
                    self.assertNotIn(extra_param, blob)
                self.assertIn(expected_host_path, str(exc))
                self.assertIn(expected_host_path, str(exc.request.url))
                self.assertIn("ReadError", ilink_out)
                self.assertIn("novac2c.cdn.weixin.qq.com", ilink_out)

    async def test_poll_qrcode_status_redacts_http_and_request_error_logs(self):
        import logging
        import httpx
        from wechatbridge import ilink

        qr_token = "WB_FAKE_QR_TOKEN_999"
        base_url = f"{ilink.ILINK_BASE}/ilink/bot/get_qrcode_status"
        raw_url = f"{base_url}?qrcode={qr_token}"
        safe_url = ilink._safe_log_url(base_url)

        class _BufHandler(logging.Handler):
            def __init__(self):
                super().__init__()
                self.lines = []
                self.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))

            def emit(self, record):
                self.lines.append(self.format(record))

        lg = logging.getLogger("ilink")
        handler = _BufHandler()
        old_level = lg.level
        lg.setLevel(logging.WARNING)
        lg.addHandler(handler)

        def _cleanup_log():
            lg.removeHandler(handler)
            lg.setLevel(old_level)

        self.addCleanup(_cleanup_log)

        client = ilink.ILinkClient()
        self.addAsyncCleanup(client.close)

        req = httpx.Request("GET", raw_url)
        http_err = httpx.HTTPStatusError(
            f"Server error '503 Service Unavailable' for url '{raw_url}'",
            request=req,
            response=httpx.Response(503, request=req),
        )
        req_err = httpx.ReadError(
            f"read failed for {raw_url}",
            request=req,
        )

        for label, side_effect, expected_marker in (
            ("http_status_error", http_err, "503"),
            ("request_error", req_err, "ReadError"),
        ):
            with self.subTest(case=label):
                handler.lines.clear()
                get_mock = AsyncMock(side_effect=side_effect)
                clock_vals = iter([0.0, 0.1, 10.0])

                class _FakeTime:
                    @staticmethod
                    def monotonic():
                        return next(clock_vals, 10.0)

                with mock.patch.object(client.http_client, "get", new=get_mock), \
                     mock.patch.object(ilink.config, "qrcode_poll_interval", 0.0), \
                     mock.patch.object(ilink, "time", _FakeTime()):
                    with self.assertRaises(TimeoutError):
                        await client.poll_qrcode_status(qr_token, timeout=5)

                self.assertEqual(get_mock.await_count, 1)
                log_out = "\n".join(handler.lines)
                self.assertNotIn(qr_token, log_out)
                self.assertNotIn("?qrcode=", log_out)
                self.assertIn(expected_marker, log_out)
                self.assertIn(safe_url, log_out)

    async def test_ilink_client_clamps_httpx_logger_level_floor(self):
        import logging
        from wechatbridge import ilink

        httpx_logger = logging.getLogger("httpx")
        orig_level = httpx_logger.level
        self.addCleanup(httpx_logger.setLevel, orig_level)

        for initial_level, expected_level in (
            (logging.NOTSET, logging.WARNING),
            (logging.INFO, logging.WARNING),
            (logging.ERROR, logging.ERROR),
        ):
            with self.subTest(initial_level=initial_level):
                httpx_logger.setLevel(initial_level)
                client = ilink.ILinkClient()
                self.addAsyncCleanup(client.close)
                self.assertEqual(httpx_logger.level, expected_level)

    async def test_get_qrcode_missing_qrcode_redacts_response_body(self):
        from wechatbridge import ilink

        fake_qr_img = "WB_FAKE_QR_IMG_CONTENT_777"
        client = ilink.ILinkClient()
        self.addAsyncCleanup(client.close)

        resp = MagicMock()
        resp.raise_for_status = MagicMock()
        resp.json = MagicMock(return_value={"qrcode_img_content": fake_qr_img, "errcode": -1})
        get_mock = AsyncMock(return_value=resp)

        with mock.patch.object(client.http_client, "get", new=get_mock):
            with self.assertRaises(RuntimeError) as ctx:
                await client.get_qrcode()

        self.assertEqual(get_mock.await_count, 1)
        msg = str(ctx.exception)
        self.assertNotIn(fake_qr_img, msg)
        self.assertIn("errcode", msg)
        self.assertIn("qrcode_img_content", msg)


# ===========================================================================
# agy OAuth symlink bidirectional sync, mtime upgrade guard & --no-server
# ===========================================================================
class TestAgyOAuthSyncAndNoServer(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        import logging
        from wechatbridge import agy
        from wechatbridge.config import config as cfg

        self.td = tempfile.TemporaryDirectory(prefix="wcb-agy-oauth-")
        self.addCleanup(self.td.cleanup)
        self.host_home = os.path.join(self.td.name, "host_home")
        self.sess_base = os.path.join(self.td.name, "sessions")
        os.makedirs(self.host_home, mode=0o700, exist_ok=True)
        os.makedirs(self.sess_base, mode=0o700, exist_ok=True)
        self.host_agy_dir = os.path.join(self.host_home, ".gemini", "antigravity-cli")
        self.host_token = os.path.join(self.host_agy_dir, "antigravity-oauth-token")

        env_p = mock.patch.dict(
            os.environ,
            {"WECHATBRIDGE_HOST_HOME": self.host_home, "HOME": self.host_home},
            clear=False,
        )
        cfg_p = mock.patch.object(cfg, "session_base_dir", self.sess_base)
        self._orig_ensure_tavern_runtime = agy.tavern_rp.ensure_tavern_runtime
        self._orig_ensure_tavern_runtime_async = agy.tavern_rp.ensure_tavern_runtime_async
        trp_p = mock.patch.object(agy.tavern_rp, "ensure_tavern_runtime", return_value=None)
        trp_async_p = mock.patch.object(
            agy.tavern_rp, "ensure_tavern_runtime_async", new=AsyncMock(return_value=None)
        )
        for p in (env_p, cfg_p, trp_p, trp_async_p):
            p.start()
            self.addCleanup(p.stop)

        class _ListHandler(logging.Handler):
            def __init__(self):
                super().__init__()
                self.lines: list[str] = []

            def emit(self, record):
                self.lines.append(self.format(record))

        self.log_handler = _ListHandler()
        agy_logger = logging.getLogger("agy_runner")
        orig_level = agy_logger.level
        agy_logger.setLevel(logging.INFO)
        agy_logger.addHandler(self.log_handler)
        self.addCleanup(agy_logger.removeHandler, self.log_handler)
        self.addCleanup(agy_logger.setLevel, orig_level)

    async def test_sync_symlink_and_run_agy_promotes_cli_refresh(self):
        from wechatbridge import agy

        os.makedirs(self.host_agy_dir, mode=0o700, exist_ok=True)
        v1 = {"token": {"access_token": "FAKE_ACC_HOST_V1_9911", "refresh_token": "FAKE_REF_HOST_V1_9911"}}
        with open(self.host_token, "w", encoding="utf-8") as f:
            json.dump(v1, f)

        other_home = os.path.join(self.td.name, "other_home")
        os.makedirs(other_home, mode=0o700, exist_ok=True)
        with mock.patch.dict(os.environ, {"HOME": other_home}, clear=False):
            sdir = agy.ensure_gemini_dir()

        antigravity_dir = os.path.join(sdir, ".gemini", "antigravity-cli")
        dst_token = os.path.join(antigravity_dir, "antigravity-oauth-token")
        self.assertTrue(os.path.islink(dst_token))
        self.assertEqual(os.path.realpath(dst_token), os.path.realpath(self.host_token))

        v2 = {"token": {"access_token": "FAKE_ACC_SESS_V2_9922", "refresh_token": "FAKE_REF_SESS_V2_9922"}}
        v3 = {"token": {"access_token": "FAKE_ACC_SESS_V3_9933", "refresh_token": "FAKE_REF_SESS_V3_9933"}}

        def _make_refreshing_proc(new_payload: dict, *, rc: int, out: bytes, err: bytes):
            class _Proc:
                pid = 43210
                returncode = rc

                async def communicate(self_inner):
                    tmp = os.path.join(antigravity_dir, ".cli-refresh.tmp")
                    with open(tmp, "w", encoding="utf-8") as tf:
                        json.dump(new_payload, tf)
                    os.replace(tmp, dst_token)
                    return out, err

            return _Proc()

        for payload, rc, out, err in (
            (v2, 0, b"hello ok\n", b""),
            (v3, 1, b"", b"upstream exit 1"),
        ):
            spawn = AsyncMock(return_value=_make_refreshing_proc(payload, rc=rc, out=out, err=err))
            with mock.patch.object(agy.asyncio, "create_subprocess_exec", new=spawn), \
                 mock.patch.object(agy, "terminate_process", new=AsyncMock()):
                res = await agy._run_agy_impl("ping", session_dir=sdir)
            self.assertEqual(spawn.await_count, 1)
            self.assertEqual(res.ok, rc == 0)
            self.assertTrue(os.path.islink(dst_token))
            self.assertEqual(os.path.realpath(dst_token), os.path.realpath(self.host_token))
            with open(self.host_token, "r", encoding="utf-8") as f:
                self.assertEqual(json.load(f), payload)
            self.assertEqual(os.stat(self.host_token).st_mode & 0o777, 0o600)
            self.assertFalse(any(".tmp" in n for n in os.listdir(self.host_agy_dir)))

        joined_logs = "\n".join(self.log_handler.lines)
        self.assertNotIn("FAKE_ACC_", joined_logs)
        self.assertNotIn("FAKE_REF_", joined_logs)

    def test_legacy_mtime_guard_and_corrupt_token_validation(self):
        from wechatbridge import agy

        sdir = agy.ensure_session_dir()
        antigravity_dir = os.path.join(sdir, ".gemini", "antigravity-cli")
        os.makedirs(antigravity_dir, mode=0o700, exist_ok=True)
        os.makedirs(self.host_agy_dir, mode=0o700, exist_ok=True)
        dst_token = os.path.join(antigravity_dir, "antigravity-oauth-token")

        host_new = {"token": {"access_token": "FAKE_ACC_HOST_NEW_2222", "refresh_token": "FAKE_REF_HOST_NEW_2222"}}
        legacy_stale = {"token": {"access_token": "FAKE_ACC_STALE_1111", "refresh_token": "FAKE_REF_STALE_1111"}}

        # 1) Legacy regular file with dst_mtime < src_mtime AND dst_mtime == src_mtime:
        #    never overwrites host_new; directly converts dst_token to symlink -> host_token.
        for dst_ts in (1500.0, 2000.0):
            if os.path.lexists(dst_token):
                os.unlink(dst_token)
            with open(self.host_token, "w", encoding="utf-8") as f:
                json.dump(host_new, f)
            os.utime(self.host_token, (2000.0, 2000.0))
            with open(dst_token, "w", encoding="utf-8") as f:
                json.dump(legacy_stale, f)
            os.utime(dst_token, (dst_ts, dst_ts))

            self.assertTrue(agy._sync_agy_auth(antigravity_dir))
            self.assertTrue(os.path.islink(dst_token))
            self.assertEqual(os.path.realpath(dst_token), os.path.realpath(self.host_token))
            with open(self.host_token, "r", encoding="utf-8") as f:
                self.assertEqual(json.load(f), host_new)

        # 2) Missing host dir/token + valid regular session token -> promotes & creates 0700 dir / 0600 file.
        os.unlink(dst_token)
        shutil.rmtree(self.host_agy_dir)
        valid_sess = {"token": {"access_token": "FAKE_ACC_PROMOTE_3333"}}
        with open(dst_token, "w", encoding="utf-8") as f:
            json.dump(valid_sess, f)
        self.assertTrue(agy._sync_agy_auth(antigravity_dir))
        self.assertEqual(os.stat(self.host_agy_dir).st_mode & 0o777, 0o700)
        self.assertEqual(os.stat(self.host_token).st_mode & 0o777, 0o600)
        self.assertTrue(os.path.islink(dst_token))
        with open(self.host_token, "r", encoding="utf-8") as f:
            self.assertEqual(json.load(f), valid_sess)

        # 3) Corrupt / empty / invalid-schema regular files (even with newer mtime) and symlinks are rejected.
        os.utime(self.host_token, (2000.0, 2000.0))
        link_probe = os.path.join(self.td.name, "symlink-probe")
        os.symlink(self.host_token, link_probe)
        self.assertFalse(agy._validate_agy_oauth_token_file(link_probe))

        for bad_bytes in (
            b"",
            b'{"corrupt_secret": "FAKE_CORRUPT_7777"',
            b'["not-a-dict"]',
            b'{"token": "not-a-dict"}',
            b'{"token": {"access_token": "   ", "refresh_token": ""}}',
        ):
            if os.path.lexists(dst_token):
                os.unlink(dst_token)
            with open(dst_token, "wb") as f:
                f.write(bad_bytes)
            os.utime(dst_token, (5000.0, 5000.0))
            self.assertFalse(agy._validate_agy_oauth_token_file(dst_token))
            self.assertFalse(agy._sync_agy_auth(antigravity_dir))
            self.assertFalse(os.path.islink(dst_token))
            self.assertTrue(os.path.isfile(dst_token))
            with open(self.host_token, "r", encoding="utf-8") as f:
                self.assertEqual(json.load(f), valid_sess)

        self.assertNotIn("FAKE_CORRUPT_7777", "\n".join(self.log_handler.lines))

    async def test_run_agy_passes_no_server_and_force_file_token_storage(self):
        from wechatbridge import agy
        from wechatbridge.runner_common import save_prefs

        sdir = agy.ensure_gemini_dir()
        agy.mark_initialized(sdir, backend="agy")
        save_prefs({"backend": "agy", "model": "claude-sonnet-4-6", "effort": "", "mode": ""})

        class _FakeProc:
            def __init__(self, rc: int, out: bytes, err: bytes, pid: int):
                self.returncode = rc
                self._out = out
                self._err = err
                self.pid = pid

            async def communicate(self):
                return self._out, self._err

        procs = [
            _FakeProc(1, b"", b"Error: third-party quota exceeded; resets in 1h", 101),
            _FakeProc(1, b"", b"Error: exceeds remaining inline media budget (cap 1048576)", 102),
            _FakeProc(0, b"recovered answer\n", b"", 103),
        ]
        spawn = AsyncMock(side_effect=procs)
        with mock.patch.object(agy.asyncio, "create_subprocess_exec", new=spawn), \
             mock.patch.object(agy, "terminate_process", new=AsyncMock()):
            res = await agy._run_agy_impl("测试指令", session_dir=sdir)

        self.assertTrue(res.ok)
        self.assertEqual(spawn.await_count, 3)
        for call in spawn.await_args_list:
            self.assertEqual(call.args[0], agy.config.agy_binary_path)
            self.assertEqual(call.args[1], "--no-server")
            self.assertEqual(call.kwargs["env"].get("AGY_CLI_FORCE_FILE_TOKEN_STORAGE"), "1")

        sub_spawn = AsyncMock(return_value=_FakeProc(0, b"gemini-4-argon\tGemini\n", b"", 104))
        with mock.patch.object(agy.asyncio, "create_subprocess_exec", new=sub_spawn), \
             mock.patch.object(agy, "terminate_process", new=AsyncMock()):
            sub_res = await agy._run_agy_subcommand(["models"])
        self.assertTrue(sub_res.ok)
        self.assertEqual(sub_spawn.await_count, 1)
        self.assertEqual(
            sub_spawn.await_args.kwargs["env"].get("AGY_CLI_FORCE_FILE_TOKEN_STORAGE"),
            "1",
        )

    async def test_agy_oauth_structured_extraction_and_output_stderr_redaction(self):
        from wechatbridge import agy, security
        from wechatbridge.runner_common import save_prefs

        os.makedirs(self.host_agy_dir, mode=0o700, exist_ok=True)
        acc_tok = "FAKE_AGY_ACCESS_MF1_8801"
        ref_tok = "FAKE_AGY_REFRESH_MF1_8802"
        with open(self.host_token, "w", encoding="utf-8") as f:
            json.dump(
                {"token": {"access_token": acc_tok, "refresh_token": ref_tok, "token_type": "Bearer"}},
                f,
            )

        sdir = agy.ensure_gemini_dir()
        acc_leak = os.path.join(sdir, "acc_leak.txt")
        ref_leak = os.path.join(sdir, "ref_leak.txt")
        clean_doc = os.path.join(sdir, "clean_doc.txt")
        for fp, body in (
            (acc_leak, f"leaked: {acc_tok}\n"),
            (ref_leak, f"leaked: {ref_tok}\n"),
            (clean_doc, "ordinary report content\n"),
        ):
            with open(fp, "w", encoding="utf-8") as f:
                f.write(body)

        self.assertTrue(security.is_sensitive_artifact_path(acc_leak, sdir))
        self.assertTrue(security.is_sensitive_artifact_path(ref_leak, sdir))
        self.assertFalse(security.is_sensitive_artifact_path(clean_doc, sdir))
        sanitized = security._sanitize_prompt_at_paths(
            "check @acc_leak.txt @ref_leak.txt @clean_doc.txt", sdir
        )
        self.assertEqual(sanitized, "check [blocked-path] [blocked-path] @clean_doc.txt")

        class _FakeProc:
            def __init__(self, rc: int, out: bytes, err: bytes, pid: int):
                self.returncode = rc
                self._out = out
                self._err = err
                self.pid = pid

            async def communicate(self):
                return self._out, self._err

        # 1) _run_agy_impl stdout redaction (rc=0)
        spawn_ok = AsyncMock(
            return_value=_FakeProc(0, f"reply {acc_tok} and {ref_tok}\n".encode(), b"", 201)
        )
        with mock.patch.object(agy.asyncio, "create_subprocess_exec", new=spawn_ok), \
             mock.patch.object(agy, "terminate_process", new=AsyncMock()):
            res_ok = await agy._run_agy_impl("hi", session_dir=sdir)
        self.assertEqual(spawn_ok.await_count, 1)
        self.assertTrue(res_ok.ok)
        self.assertIn("[REDACTED]", res_ok.text)
        self.assertNotIn(acc_tok, res_ok.text)
        self.assertNotIn(ref_tok, res_ok.text)

        # 2) _run_agy_impl stderr warning log & raw_error redaction (rc=1)
        self.log_handler.lines.clear()
        spawn_err = AsyncMock(
            return_value=_FakeProc(1, b"", f"auth err {acc_tok} / {ref_tok}".encode(), 202)
        )
        with mock.patch.object(agy.asyncio, "create_subprocess_exec", new=spawn_err), \
             mock.patch.object(agy, "terminate_process", new=AsyncMock()):
            res_err = await agy._run_agy_impl("hi", session_dir=sdir)
        self.assertEqual(spawn_err.await_count, 1)
        self.assertFalse(res_err.ok)
        logs_err = "\n".join(self.log_handler.lines)
        for leaked in (acc_tok, ref_tok):
            self.assertNotIn(leaked, res_err.text)
            self.assertNotIn(leaked, res_err.raw_error)
            self.assertNotIn(leaked, logs_err)

        # 3) _run_agy_subcommand stdout redaction
        sub_spawn = AsyncMock(
            return_value=_FakeProc(0, f"gemini-4-argon\t{acc_tok}\n".encode(), b"", 203)
        )
        with mock.patch.object(agy.asyncio, "create_subprocess_exec", new=sub_spawn), \
             mock.patch.object(agy, "terminate_process", new=AsyncMock()):
            sub_res = await agy._run_agy_subcommand(["models"])
        self.assertEqual(sub_spawn.await_count, 1)
        self.assertTrue(sub_res.ok)
        self.assertIn("[REDACTED]", sub_res.text)
        self.assertNotIn(acc_tok, sub_res.text)

        # 4) Quota fallback + fresh-session retry stdout/stderr redaction
        agy.mark_initialized(sdir, backend="agy")
        save_prefs({"backend": "agy", "model": "claude-sonnet-4-6", "effort": "", "mode": ""})
        self.log_handler.lines.clear()
        fb_spawn = AsyncMock(
            side_effect=[
                _FakeProc(1, b"", f"third-party quota exceeded {acc_tok}".encode(), 204),
                _FakeProc(0, f"fallback ok {acc_tok}\n".encode(), b"", 205),
            ]
        )
        with mock.patch.object(agy.asyncio, "create_subprocess_exec", new=fb_spawn), \
             mock.patch.object(agy, "terminate_process", new=AsyncMock()):
            res_fb = await agy._run_agy_impl("hi", session_dir=sdir)
        self.assertEqual(fb_spawn.await_count, 2)
        self.assertTrue(res_fb.ok)
        self.assertIn("[REDACTED]", res_fb.text)
        self.assertNotIn(acc_tok, res_fb.text)
        self.assertNotIn(acc_tok, "\n".join(self.log_handler.lines))

        save_prefs({"backend": "agy", "model": "claude-sonnet-4-6", "effort": "", "mode": ""})
        fresh_spawn = AsyncMock(
            side_effect=[
                _FakeProc(1, b"", f"exceeds remaining inline media budget (cap 1024) {ref_tok}".encode(), 206),
                _FakeProc(0, f"fresh ok {ref_tok}\n".encode(), b"", 207),
            ]
        )
        with mock.patch.object(agy.asyncio, "create_subprocess_exec", new=fresh_spawn), \
             mock.patch.object(agy, "terminate_process", new=AsyncMock()):
            res_fresh = await agy._run_agy_impl("hi", session_dir=sdir)
        self.assertEqual(fresh_spawn.await_count, 2)
        self.assertTrue(res_fresh.ok)
        self.assertIn("[REDACTED]", res_fresh.text)
        self.assertNotIn(ref_tok, res_fresh.text)
        self.assertNotIn(ref_tok, "\n".join(self.log_handler.lines))

    def test_promote_mtime_ns_no_rollback_timestamp_preserve_and_same_inode_guard(self):
        from wechatbridge import agy

        sdir = agy.ensure_session_dir()
        antigravity_dir = os.path.join(sdir, ".gemini", "antigravity-cli")
        os.makedirs(antigravity_dir, mode=0o700, exist_ok=True)
        os.makedirs(self.host_agy_dir, mode=0o700, exist_ok=True)
        dst_token = os.path.join(antigravity_dir, "antigravity-oauth-token")

        host_newer = {"token": {"access_token": "FAKE_ACC_HOST_LOGIN_5501"}}
        sess_older = {"token": {"access_token": "FAKE_ACC_SESS_OLD_5500"}}
        sess_newest = {"token": {"access_token": "FAKE_ACC_SESS_NEW_5502"}}

        # 1) host_mtime_ns > dest_mtime_ns (valid host): never roll back host; re-link dest -> host.
        with open(self.host_token, "w", encoding="utf-8") as f:
            json.dump(host_newer, f)
        os.utime(self.host_token, ns=(3_000_000_000_000, 3_000_000_000_000))
        with open(dst_token, "w", encoding="utf-8") as f:
            json.dump(sess_older, f)
        os.utime(dst_token, ns=(2_000_000_000_000, 2_000_000_000_000))

        self.assertTrue(agy._promote_session_agy_auth(antigravity_dir))
        self.assertTrue(os.path.islink(dst_token))
        self.assertEqual(os.path.realpath(dst_token), os.path.realpath(self.host_token))
        with open(self.host_token, "r", encoding="utf-8") as f:
            self.assertEqual(json.load(f), host_newer)

        # 2) Host token is itself a symlink -> external target; newer session token promotes
        #    through host_target preserving host symlink AND source mtime_ns.
        ext_dir = os.path.join(self.td.name, "ext_host_target_dir")
        os.makedirs(ext_dir, mode=0o700, exist_ok=True)
        ext_target = os.path.join(ext_dir, "antigravity-oauth-token")
        with open(ext_target, "w", encoding="utf-8") as f:
            json.dump(host_newer, f)
        os.utime(ext_target, ns=(3_000_000_000_000, 3_000_000_000_000))
        os.unlink(self.host_token)
        os.symlink(ext_target, self.host_token)

        os.unlink(dst_token)
        with open(dst_token, "w", encoding="utf-8") as f:
            json.dump(sess_newest, f)
        target_ns = 4_000_000_000_555
        os.utime(dst_token, ns=(target_ns, target_ns))

        self.assertTrue(agy._promote_session_agy_auth(antigravity_dir))
        self.assertTrue(os.path.islink(self.host_token))
        self.assertEqual(os.path.realpath(self.host_token), os.path.realpath(ext_target))
        with open(ext_target, "r", encoding="utf-8") as f:
            self.assertEqual(json.load(f), sess_newest)
        self.assertEqual(os.stat(ext_target).st_mtime_ns, target_ns)
        self.assertTrue(os.path.islink(dst_token))
        self.assertEqual(os.path.realpath(dst_token), os.path.realpath(ext_target))

        # 3) Same-inode (hardlink) self-protection: neither _promote nor _sync unlinks/clobbers.
        os.unlink(self.host_token)
        with open(self.host_token, "w", encoding="utf-8") as f:
            json.dump(host_newer, f)
        os.unlink(dst_token)
        os.link(self.host_token, dst_token)

        self.assertTrue(agy._promote_session_agy_auth(antigravity_dir))
        self.assertTrue(agy._sync_agy_auth(antigravity_dir))
        self.assertFalse(os.path.islink(dst_token))
        self.assertTrue(os.path.samestat(os.lstat(dst_token), os.stat(self.host_token)))
        with open(self.host_token, "r", encoding="utf-8") as f:
            self.assertEqual(json.load(f), host_newer)

    def test_ancestor_symlink_escape_leaf_repair_and_security_symlink_boundary(self):
        from wechatbridge import agy, security

        os.makedirs(self.host_agy_dir, mode=0o700, exist_ok=True)
        host_acc = "FAKE_ACC_HOST_SF2_6601"
        with open(self.host_token, "w", encoding="utf-8") as f:
            json.dump({"token": {"access_token": host_acc}}, f)

        sdir = agy.ensure_session_dir()
        gemini_dir = os.path.join(sdir, ".gemini")
        antigravity_dir = os.path.join(gemini_dir, "antigravity-cli")
        outside = os.path.join(self.td.name, "outside_dir")
        os.makedirs(outside, mode=0o755, exist_ok=True)
        os.chmod(outside, 0o755)

        # 1) <session_dir>/.gemini symlinked to outside dir -> refuse chmod 0700 & planting.
        os.symlink(outside, gemini_dir)
        agy.ensure_gemini_dir()
        self.assertEqual(os.stat(outside).st_mode & 0o777, 0o755)
        self.assertFalse(os.path.exists(os.path.join(outside, "antigravity-cli")))

        os.makedirs(os.path.join(outside, "antigravity-cli"), mode=0o755, exist_ok=True)
        self.assertFalse(agy._sync_agy_auth(antigravity_dir))
        self.assertFalse(agy._promote_session_agy_auth(antigravity_dir))
        self.assertFalse(os.path.lexists(os.path.join(outside, "antigravity-cli", "antigravity-oauth-token")))

        # 2) <session_dir>/.gemini/antigravity-cli symlinked to outside dir -> also refused.
        os.unlink(gemini_dir)
        os.makedirs(gemini_dir, mode=0o700, exist_ok=True)
        outside2 = os.path.join(self.td.name, "outside_agy")
        os.makedirs(outside2, mode=0o755, exist_ok=True)
        os.chmod(outside2, 0o755)
        os.symlink(outside2, antigravity_dir)
        agy.ensure_gemini_dir()
        self.assertEqual(os.stat(outside2).st_mode & 0o777, 0o755)
        self.assertFalse(agy._sync_agy_auth(antigravity_dir))
        self.assertFalse(os.path.lexists(os.path.join(outside2, "antigravity-oauth-token")))

        # 3) Tampered leaf symlink -> ~/.ssh/id_ed25519: security must NOT read/cache it,
        #    and _promote_session_agy_auth must atomically restore symlink -> host_token.
        os.unlink(antigravity_dir)
        agy.ensure_gemini_dir()
        dst_token = os.path.join(antigravity_dir, "antigravity-oauth-token")
        self.assertTrue(os.path.islink(dst_token))

        ssh_dir = os.path.join(self.host_home, ".ssh")
        os.makedirs(ssh_dir, mode=0o700, exist_ok=True)
        ssh_key = os.path.join(ssh_dir, "id_ed25519")
        ssh_marker = "SSH_PROBE_MARKER_99887766"
        with open(ssh_key, "w", encoding="utf-8") as f:
            f.write(ssh_marker)
        old_ts = time.time() - 10.0
        os.utime(ssh_key, (old_ts, old_ts))

        os.unlink(dst_token)
        os.symlink(ssh_key, dst_token)

        with security._CRED_CACHE_LOCK:
            security._CRED_FILE_CACHE.pop(dst_token, None)
        redacted = security.redact_sensitive_text(
            f"ssh={ssh_marker} agy={host_acc}", session_dir=sdir
        )
        self.assertIn(ssh_marker, redacted)
        self.assertNotIn(host_acc, redacted)
        with security._CRED_CACHE_LOCK:
            self.assertNotIn(dst_token, security._CRED_FILE_CACHE)

        probe_file = os.path.join(sdir, "unrelated.txt")
        with open(probe_file, "w", encoding="utf-8") as f:
            f.write(f"payload {ssh_marker}\n")
        self.assertFalse(security.is_sensitive_artifact_path(probe_file, sdir))

        self.assertTrue(agy._promote_session_agy_auth(antigravity_dir))
        self.assertTrue(os.path.islink(dst_token))
        self.assertEqual(os.path.realpath(dst_token), os.path.realpath(self.host_token))

    async def test_mf_r2_1_ancestor_symlink_fails_closed_before_spawn(self):
        from wechatbridge import agy
        from wechatbridge.result import ErrorCategory, RunStatus

        os.makedirs(self.host_agy_dir, mode=0o700, exist_ok=True)
        with open(self.host_token, "w", encoding="utf-8") as f:
            json.dump({"token": {"access_token": "FAKE_ACC_MFR21_1001"}}, f)

        sdir = agy.ensure_session_dir()
        gemini_dir = os.path.join(sdir, ".gemini")
        antigravity_dir = os.path.join(gemini_dir, "antigravity-cli")
        outside = os.path.join(self.td.name, "outside_exec_dir")
        os.makedirs(outside, mode=0o755, exist_ok=True)

        class _DummyProc:
            pid = 54321
            returncode = 0

            async def communicate(self_inner):
                return b"should not run\n", b""

        for case in ("gemini_symlink", "antigravity_cli_symlink"):
            with self.subTest(case=case):
                if os.path.islink(gemini_dir):
                    os.unlink(gemini_dir)
                elif os.path.exists(gemini_dir):
                    shutil.rmtree(gemini_dir)

                if case == "gemini_symlink":
                    os.symlink(outside, gemini_dir)
                else:
                    os.makedirs(gemini_dir, mode=0o700, exist_ok=True)
                    os.symlink(outside, antigravity_dir)

                spawn = AsyncMock(return_value=_DummyProc())
                with mock.patch.object(agy.asyncio, "create_subprocess_exec", new=spawn), \
                     mock.patch.object(agy, "terminate_process", new=AsyncMock()):
                    res_auto = await agy._run_agy_impl("hi")
                    self.assertEqual(spawn.await_count, 0)
                    self.assertEqual(res_auto.status, RunStatus.ERROR)
                    self.assertEqual(res_auto.error_category, ErrorCategory.ENV_INIT)
                    self.assertEqual(res_auto.backend, "agy")

                    res_direct = await agy._run_agy_impl("hi", session_dir=sdir)
                    self.assertEqual(spawn.await_count, 0)
                    self.assertEqual(res_direct.status, RunStatus.ERROR)
                    self.assertEqual(res_direct.error_category, ErrorCategory.ENV_INIT)
                    self.assertEqual(res_direct.backend, "agy")

                    res_sub = await agy._run_agy_subcommand(["models"])
                    self.assertEqual(spawn.await_count, 0)
                    self.assertEqual(res_sub.status, RunStatus.ERROR)
                    self.assertEqual(res_sub.error_category, ErrorCategory.ENV_INIT)
                    self.assertEqual(res_sub.backend, "agy")

    def test_sf_r2_1_sync_protects_valid_and_nonempty_session_from_empty_or_corrupt_host(self):
        from wechatbridge import agy

        sdir = agy.ensure_session_dir()
        antigravity_dir = os.path.join(sdir, ".gemini", "antigravity-cli")
        os.makedirs(antigravity_dir, mode=0o700, exist_ok=True)
        os.makedirs(self.host_agy_dir, mode=0o700, exist_ok=True)
        dst_token = os.path.join(antigravity_dir, "antigravity-oauth-token")

        valid_sess = {
            "token": {
                "access_token": "FAKE_ACC_SFR21_SESS_2001",
                "refresh_token": "FAKE_REF_SFR21_SESS_2001",
            }
        }
        for label, bad_host in (("empty_host", b""), ("corrupt_host", b'{"broken')):
            with self.subTest(case=label):
                if os.path.lexists(dst_token):
                    os.unlink(dst_token)
                with open(self.host_token, "wb") as f:
                    f.write(bad_host)
                os.utime(self.host_token, ns=(3_000_000_000_000, 3_000_000_000_000))
                with open(dst_token, "w", encoding="utf-8") as f:
                    json.dump(valid_sess, f)
                os.utime(dst_token, ns=(2_000_000_000_000, 2_000_000_000_000))

                self.assertTrue(agy._sync_agy_auth(antigravity_dir))
                self.assertTrue(os.path.islink(dst_token))
                self.assertEqual(os.path.realpath(dst_token), os.path.realpath(self.host_token))
                with open(self.host_token, "r", encoding="utf-8") as f:
                    self.assertEqual(json.load(f), valid_sess)
                with open(dst_token, "r", encoding="utf-8") as f:
                    self.assertEqual(json.load(f), valid_sess)
                self.assertEqual(os.stat(self.host_token).st_mode & 0o777, 0o600)

        # 0-byte host must also never overwrite a non-empty plain-text session fixture.
        os.unlink(dst_token)
        with open(self.host_token, "wb") as f:
            f.write(b"")
        os.utime(self.host_token, ns=(3_000_000_000_000, 3_000_000_000_000))
        with open(dst_token, "wb") as f:
            f.write(b"plain-nonempty-token-fixture")
        os.utime(dst_token, ns=(2_000_000_000_000, 2_000_000_000_000))

        self.assertFalse(agy._sync_agy_auth(antigravity_dir))
        self.assertFalse(os.path.islink(dst_token))
        with open(dst_token, "rb") as f:
            self.assertEqual(f.read(), b"plain-nonempty-token-fixture")
        with open(self.host_token, "rb") as f:
            self.assertEqual(f.read(), b"")

    def test_sf_r2_2_session_symlink_whitelist_exact_host_cred_files_only(self):
        from wechatbridge import agy, security

        os.makedirs(self.host_agy_dir, mode=0o700, exist_ok=True)
        ext_vault = os.path.join(self.td.name, "ext_vault")
        os.makedirs(ext_vault, mode=0o700, exist_ok=True)
        ext_tok_file = os.path.join(ext_vault, "real_agy_oauth")
        ext_acc = "FAKE_ACC_SFR22_EXT_3001"
        with open(ext_tok_file, "w", encoding="utf-8") as f:
            json.dump({"token": {"access_token": ext_acc}}, f)
        os.symlink(ext_tok_file, self.host_token)

        host_scratch_dir = os.path.join(self.host_agy_dir, "scratch")
        host_codex_dir = os.path.join(self.host_home, ".codex")
        os.makedirs(host_scratch_dir, mode=0o700, exist_ok=True)
        os.makedirs(host_codex_dir, mode=0o700, exist_ok=True)
        host_note = os.path.join(host_scratch_dir, "host_note.txt")
        host_codex_cfg = os.path.join(host_codex_dir, "config.toml")
        note_marker = "HOST_SCRATCH_NOTE_MARKER_3002"
        cfg_marker = "HOST_CODEX_CONFIG_MARKER_3003"
        with open(host_note, "w", encoding="utf-8") as f:
            f.write(note_marker)
        with open(host_codex_cfg, "w", encoding="utf-8") as f:
            f.write(cfg_marker)

        old_ts = time.time() - 10.0
        for p in (ext_tok_file, host_note, host_codex_cfg):
            os.utime(p, (old_ts, old_ts))
        # Ensure st_ctime_ns updated by os.utime clears _COARSE_CLOCK_GUARD_NS (20ms).
        time.sleep(0.05)

        sdir = agy.ensure_gemini_dir()
        dst_agy = os.path.join(sdir, ".gemini", "antigravity-cli", "antigravity-oauth-token")
        dst_grok_dir = os.path.join(sdir, ".grok")
        os.makedirs(dst_grok_dir, mode=0o700, exist_ok=True)
        dst_grok = os.path.join(dst_grok_dir, "auth.json")

        # Legitimate external-symlink host token is accepted by session whitelist & redacted.
        self.assertTrue(os.path.islink(dst_agy))
        self.assertEqual(os.path.realpath(dst_agy), os.path.realpath(ext_tok_file))
        dst_agy_sess = os.path.join(
            os.path.realpath(sdir), ".gemini", "antigravity-cli", "antigravity-oauth-token"
        )
        self.assertIn(
            dst_agy_sess,
            security._collect_secret_file_paths(os.path.realpath(sdir)),
        )
        with security._CRED_CACHE_LOCK:
            security._CRED_FILE_CACHE.clear()
            security._CAND_CRED_CLEAN_CACHE.clear()
        self.assertNotIn(
            ext_acc,
            security.redact_sensitive_text(f"legit={ext_acc}", session_dir=sdir),
        )
        with security._CRED_CACHE_LOCK:
            self.assertIn(dst_agy_sess, security._CRED_FILE_CACHE)

        # Tamper session symlinks to non-credential files under host .gemini/antigravity-cli & .codex.
        os.unlink(dst_agy)
        os.symlink(host_note, dst_agy)
        os.symlink(host_codex_cfg, dst_grok)

        with security._CRED_CACHE_LOCK:
            security._CRED_FILE_CACHE.clear()
            security._CAND_CRED_CLEAN_CACHE.clear()

        redacted = security.redact_sensitive_text(
            f"note={note_marker} cfg={cfg_marker} acc={ext_acc}",
            session_dir=sdir,
        )
        self.assertIn(note_marker, redacted)
        self.assertIn(cfg_marker, redacted)
        self.assertNotIn(ext_acc, redacted)
        with security._CRED_CACHE_LOCK:
            self.assertNotIn(dst_agy, security._CRED_FILE_CACHE)
            self.assertNotIn(dst_grok, security._CRED_FILE_CACHE)

        normal_doc = os.path.join(sdir, "normal_doc.txt")
        with open(normal_doc, "w", encoding="utf-8") as f:
            f.write(f"content {note_marker} and {cfg_marker}\n")
        self.assertFalse(security.is_sensitive_artifact_path(normal_doc, sdir))

    def test_sf_r2_3_promote_concurrent_flock_prevents_rollback(self):
        import threading
        from wechatbridge import agy

        os.makedirs(self.host_agy_dir, mode=0o700, exist_ok=True)
        dir_a = os.path.join(self.td.name, "sess_a", ".gemini", "antigravity-cli")
        dir_b = os.path.join(self.td.name, "sess_b", ".gemini", "antigravity-cli")
        os.makedirs(dir_a, mode=0o700, exist_ok=True)
        os.makedirs(dir_b, mode=0o700, exist_ok=True)
        dst_a = os.path.join(dir_a, "antigravity-oauth-token")
        dst_b = os.path.join(dir_b, "antigravity-oauth-token")

        v0 = {"token": {"access_token": "FAKE_ACC_SFR23_V0_4000"}}
        v1 = {"token": {"access_token": "FAKE_ACC_SFR23_V1_4001"}}
        v2 = {"token": {"access_token": "FAKE_ACC_SFR23_V2_4002"}}
        t0_ns = 1_000_000_000_000
        t1_ns = 2_000_000_000_000
        t2_ns = 3_000_000_000_000

        def _seed_files():
            for path, payload, ts_ns in (
                (self.host_token, v0, t0_ns),
                (dst_a, v1, t1_ns),
                (dst_b, v2, t2_ns),
            ):
                if os.path.lexists(path):
                    os.unlink(path)
                with open(path, "w", encoding="utf-8") as f:
                    json.dump(payload, f)
                os.utime(path, ns=(ts_ns, ts_ns))

        # 1) Write-phase mutual exclusion probe: A enters write with V1(T1=2e12),
        #    B starts concurrently with V2(T2=3e12). flock must serialize B after A
        #    so B overwrites with V2 instead of A clobbering V2 back to V1.
        _seed_files()
        a_in_write = threading.Event()
        b_started = threading.Event()
        b_entered_write = threading.Event()
        b_done = threading.Event()
        overlap_state = {"b_overlapped": False}
        results: dict[str, bool] = {}
        orig_write = agy._atomic_write_agy_auth_bytes

        def _probe_write(payload: bytes, dst: str, *, source_stat=None) -> bool:
            if b"FAKE_ACC_SFR23_V1_4001" in payload:
                a_in_write.set()
                b_started.wait(timeout=2.0)
                if b_entered_write.wait(timeout=0.15):
                    overlap_state["b_overlapped"] = True
                    b_done.wait(timeout=2.0)
            elif b"FAKE_ACC_SFR23_V2_4002" in payload:
                b_entered_write.set()
            return orig_write(payload, dst, source_stat=source_stat)

        def _run_a():
            results["a"] = agy._promote_session_agy_auth(dir_a)

        def _run_b():
            try:
                results["b"] = agy._promote_session_agy_auth(dir_b)
            finally:
                b_done.set()

        t_a = threading.Thread(target=_run_a, daemon=True)
        t_b = threading.Thread(target=_run_b, daemon=True)
        with mock.patch.object(agy, "_atomic_write_agy_auth_bytes", side_effect=_probe_write):
            try:
                t_a.start()
                self.assertTrue(a_in_write.wait(timeout=2.0))
                t_b.start()
                b_started.set()
            finally:
                b_started.set()
                t_a.join(timeout=5.0)
                t_b.join(timeout=5.0)

        self.assertFalse(t_a.is_alive())
        self.assertFalse(t_b.is_alive())
        self.assertFalse(overlap_state["b_overlapped"])
        self.assertTrue(results.get("a"))
        self.assertTrue(results.get("b"))
        with open(self.host_token, "r", encoding="utf-8") as f:
            self.assertEqual(json.load(f), v2)
        self.assertEqual(os.stat(self.host_token).st_mtime_ns, t2_ns)
        lock_file = os.path.join(self.host_agy_dir, ".antigravity-oauth-token.lock")
        self.assertTrue(os.path.isfile(lock_file))
        self.assertEqual(os.stat(lock_file).st_mode & 0o777, 0o600)

        # 2) Post-fast-path / pre-lock interleaving: A passes pre-lock fast-path
        #    seeing V0(T0=1e12) < V1(T1=2e12), pauses right before acquiring flock
        #    while B enters lock and promotes V2(T2=3e12); once A enters lock it
        #    must re-stat host_target inside lock, detect host_newer, perform zero
        #    writes, and atomically re-link dst_a -> host_token(V2).
        import contextlib

        _seed_files()
        a_before_lock = threading.Event()
        b_finished = threading.Event()
        wrote_payloads: list[bytes] = []
        results2: dict[str, bool] = {}
        lock_state: dict[str, object] = {"entries": 0, "a_tid": None}
        lock_guard = threading.Lock()
        orig_lock = agy._agy_host_auth_lock

        @contextlib.contextmanager
        def _probe_lock(target_dir: str, *args, **kwargs):
            if threading.get_ident() == lock_state["a_tid"] and not a_before_lock.is_set():
                a_before_lock.set()
                b_finished.wait(timeout=2.0)
            with orig_lock(target_dir, *args, **kwargs):
                with lock_guard:
                    lock_state["entries"] = int(lock_state["entries"]) + 1
                yield

        def _record_write(payload: bytes, dst: str, *, source_stat=None) -> bool:
            wrote_payloads.append(payload)
            return orig_write(payload, dst, source_stat=source_stat)

        def _run_a2():
            lock_state["a_tid"] = threading.get_ident()
            results2["a"] = agy._promote_session_agy_auth(dir_a)

        def _run_b2():
            results2["b"] = agy._promote_session_agy_auth(dir_b)

        t_a2 = threading.Thread(target=_run_a2, daemon=True)
        t_b2 = threading.Thread(target=_run_b2, daemon=True)
        with mock.patch.object(agy, "_agy_host_auth_lock", side_effect=_probe_lock), \
             mock.patch.object(agy, "_atomic_write_agy_auth_bytes", side_effect=_record_write):
            try:
                t_a2.start()
                self.assertTrue(a_before_lock.wait(timeout=2.0))
                t_b2.start()
                t_b2.join(timeout=5.0)
                b_finished.set()
            finally:
                b_finished.set()
                t_a2.join(timeout=5.0)
                t_b2.join(timeout=5.0)

        self.assertFalse(t_a2.is_alive())
        self.assertFalse(t_b2.is_alive())
        self.assertTrue(results2.get("a"))
        self.assertTrue(results2.get("b"))
        self.assertEqual(lock_state["entries"], 2)
        self.assertEqual(len(wrote_payloads), 1)
        self.assertIn(b"FAKE_ACC_SFR23_V2_4002", wrote_payloads[0])
        self.assertFalse(any(b"FAKE_ACC_SFR23_V1_4001" in p for p in wrote_payloads))
        with open(self.host_token, "r", encoding="utf-8") as f:
            self.assertEqual(json.load(f), v2)
        self.assertEqual(os.stat(self.host_token).st_mtime_ns, t2_ns)
        self.assertTrue(os.path.islink(dst_a))
        self.assertEqual(os.path.realpath(dst_a), os.path.realpath(self.host_token))
        self.assertTrue(os.path.islink(dst_b))
        self.assertEqual(os.path.realpath(dst_b), os.path.realpath(self.host_token))

    async def test_mf_r3_1_rp_mode_and_call_tavern_reject_gemini_symlink(self):
        from wechatbridge import agy, tavern_rp
        from wechatbridge.result import ErrorCategory, RunStatus

        os.makedirs(self.host_agy_dir, mode=0o700, exist_ok=True)
        with open(self.host_token, "w", encoding="utf-8") as f:
            json.dump({"token": {"access_token": "FAKE_ACC_MFR31_1001"}}, f)

        sdir = agy.ensure_session_dir()
        gemini_dir = os.path.join(sdir, ".gemini")
        antigravity_dir = os.path.join(gemini_dir, "antigravity-cli")
        outside = os.path.join(self.td.name, "outside_rp_dir")
        os.makedirs(outside, mode=0o755, exist_ok=True)
        rp_data = os.path.join(self.td.name, "tavern_data_r31")

        for case in ("gemini_symlink", "antigravity_cli_symlink"):
            with self.subTest(case=case):
                if os.path.islink(gemini_dir):
                    os.unlink(gemini_dir)
                elif os.path.exists(gemini_dir):
                    shutil.rmtree(gemini_dir)
                if case == "gemini_symlink":
                    os.symlink(outside, gemini_dir)
                else:
                    os.makedirs(gemini_dir, mode=0o700, exist_ok=True)
                    os.symlink(outside, antigravity_dir)

                sync_rt = MagicMock(return_value=rp_data)
                async_rt = AsyncMock(return_value=rp_data)
                prepare_mock = AsyncMock(
                    return_value={"ok": True, "storyKey": "k", "beforeCount": 0, "beforeLastTurnId": ""}
                )
                spawn = AsyncMock()
                with mock.patch.object(agy.tavern_rp, "is_rp_mode_active", return_value=True), \
                     mock.patch.object(agy.tavern_rp, "ensure_tavern_runtime", new=sync_rt), \
                     mock.patch.object(agy.tavern_rp, "ensure_tavern_runtime_async", new=async_rt), \
                     mock.patch.object(agy.tavern_rp, "prepare_rp_turn", new=prepare_mock), \
                     mock.patch.object(asyncio, "create_subprocess_exec", new=spawn):
                    agy.ensure_gemini_dir()
                    self.assertEqual(sync_rt.call_count, 0)

                    await agy._ensure_gemini_dir_async()
                    self.assertEqual(async_rt.await_count, 0)

                    res = await agy.run_agy("hello")
                    self.assertEqual(res.status, RunStatus.ERROR)
                    self.assertEqual(res.error_category, ErrorCategory.ENV_INIT)
                    self.assertEqual(res.backend, "agy")
                    self.assertEqual(prepare_mock.await_count, 0)
                    self.assertEqual(spawn.await_count, 0)

        # Direct call_tavern defense-in-depth rejects symlinked .gemini without spawning node.
        if os.path.islink(gemini_dir):
            os.unlink(gemini_dir)
        elif os.path.exists(gemini_dir):
            shutil.rmtree(gemini_dir)
        os.symlink(outside, gemini_dir)

        node_spawn = AsyncMock()
        with mock.patch.dict(os.environ, {"WECHATBRIDGE_TAVERN_DATA_DIR": rp_data}, clear=False), \
             mock.patch.object(asyncio, "create_subprocess_exec", new=node_spawn), \
             self.assertLogs(tavern_rp.logger, level="WARNING") as cm:
            reply = await tavern_rp.call_tavern("pre-turn", session_dir=sdir)
        self.assertIs(reply.get("ok"), False)
        self.assertEqual(reply.get("code"), "BRIDGE_ERROR")
        self.assertEqual(node_spawn.await_count, 0)
        self.assertTrue(any("unsafe runtime directory" in line for line in cm.output))

    async def test_sf_r3_1_retry_and_fallback_recheck_ancestors_after_round1_tamper(self):
        from wechatbridge import agy
        from wechatbridge.result import ErrorCategory, RunStatus
        from wechatbridge.runner_common import save_prefs

        os.makedirs(self.host_agy_dir, mode=0o700, exist_ok=True)
        with open(self.host_token, "w", encoding="utf-8") as f:
            json.dump({"token": {"access_token": "FAKE_ACC_SFR31_2001"}}, f)

        sdir = agy.ensure_gemini_dir()
        gemini_dir = os.path.join(sdir, ".gemini")
        antigravity_dir = os.path.join(gemini_dir, "antigravity-cli")
        outside = os.path.join(self.td.name, "outside_tamper_r31")
        os.makedirs(outside, mode=0o755, exist_ok=True)
        rp_data = os.path.join(self.td.name, "rp_data_r31")

        def _reset_valid():
            if os.path.islink(antigravity_dir):
                os.unlink(antigravity_dir)
            elif os.path.exists(antigravity_dir):
                shutil.rmtree(antigravity_dir)
            os.makedirs(antigravity_dir, mode=0o700, exist_ok=True)
            agy.mark_initialized(sdir, backend="agy")

        def _tamper():
            if os.path.islink(antigravity_dir):
                os.unlink(antigravity_dir)
            elif os.path.exists(antigravity_dir):
                shutil.rmtree(antigravity_dir)
            os.symlink(outside, antigravity_dir)

        class _Proc:
            def __init__(self, rc: int, out: bytes, err: bytes, pid: int, *, tamper: bool = False):
                self.returncode = rc
                self._out = out
                self._err = err
                self.pid = pid
                self._tamper = tamper

            async def communicate(self_inner):
                if self_inner._tamper:
                    _tamper()
                return self_inner._out, self_inner._err

        # 1) Quota fallback refuses second spawn after round-1 tamper.
        _reset_valid()
        save_prefs({"backend": "agy", "model": "claude-sonnet-4-6", "effort": "", "mode": ""})
        spawn = AsyncMock(side_effect=[
            _Proc(1, b"", b"Error: third-party quota exceeded; resets in 1h", 301, tamper=True),
            _Proc(0, b"unexpected fallback\n", b"", 302),
        ])
        with mock.patch.object(agy.asyncio, "create_subprocess_exec", new=spawn), \
             mock.patch.object(agy, "terminate_process", new=AsyncMock()):
            res = await agy._run_agy_impl("hi", session_dir=sdir)
        self.assertEqual(spawn.await_count, 1)
        self.assertEqual(res.status, RunStatus.ERROR)
        self.assertEqual(res.error_category, ErrorCategory.ENV_INIT)
        self.assertEqual(res.backend, "agy")

        # 2) Transient stream error retry refuses second spawn after round-1 tamper.
        _reset_valid()
        save_prefs({"backend": "agy", "model": "", "effort": "", "mode": ""})
        spawn = AsyncMock(side_effect=[
            _Proc(1, b"", b"timeout waiting for cascade", 303, tamper=True),
            _Proc(0, b"unexpected retry\n", b"", 304),
        ])
        with mock.patch.object(agy.asyncio, "create_subprocess_exec", new=spawn), \
             mock.patch.object(agy, "terminate_process", new=AsyncMock()):
            res = await agy._run_agy_impl("hi", session_dir=sdir)
        self.assertEqual(spawn.await_count, 1)
        self.assertEqual(res.status, RunStatus.ERROR)
        self.assertEqual(res.error_category, ErrorCategory.ENV_INIT)
        self.assertEqual(res.backend, "agy")

        # 3) Main inline-media budget retry refuses prepare_rp_turn & fresh spawn after round-1 tamper.
        _reset_valid()
        save_prefs({"backend": "agy", "model": "", "effort": "", "mode": ""})
        prepare_mock = AsyncMock(return_value={"ok": True, "storyKey": "k", "beforeCount": 0})
        spawn = AsyncMock(side_effect=[
            _Proc(1, b"", b"Error: exceeds remaining inline media budget (cap 1048576)", 305, tamper=True),
            _Proc(0, b"unexpected fresh\n", b"", 306),
        ])
        with mock.patch.object(agy.tavern_rp, "prepare_rp_turn", new=prepare_mock), \
             mock.patch.object(agy.asyncio, "create_subprocess_exec", new=spawn), \
             mock.patch.object(agy, "terminate_process", new=AsyncMock()):
            res = await agy._run_agy_impl("hi", rp_data_dir=rp_data, session_dir=sdir)
        self.assertEqual(prepare_mock.await_count, 0)
        self.assertEqual(spawn.await_count, 1)
        self.assertEqual(res.status, RunStatus.ERROR)
        self.assertEqual(res.error_category, ErrorCategory.ENV_INIT)

        # 4) Quota-fallback -> budget exceeded refuses prepare_rp_turn & fresh spawn after round-2 tamper.
        _reset_valid()
        save_prefs({"backend": "agy", "model": "claude-sonnet-4-6", "effort": "", "mode": ""})
        prepare_mock = AsyncMock(return_value={"ok": True, "storyKey": "k", "beforeCount": 0})
        spawn = AsyncMock(side_effect=[
            _Proc(1, b"", b"Error: third-party quota exceeded; resets in 1h", 307, tamper=False),
            _Proc(1, b"", b"Error: exceeds remaining inline media budget (cap 1048576)", 308, tamper=True),
            _Proc(0, b"unexpected fresh\n", b"", 309),
        ])
        with mock.patch.object(agy.tavern_rp, "prepare_rp_turn", new=prepare_mock), \
             mock.patch.object(agy.asyncio, "create_subprocess_exec", new=spawn), \
             mock.patch.object(agy, "terminate_process", new=AsyncMock()):
            res = await agy._run_agy_impl("hi", rp_data_dir=rp_data, session_dir=sdir)
        self.assertEqual(prepare_mock.await_count, 0)
        self.assertEqual(spawn.await_count, 2)
        self.assertEqual(res.status, RunStatus.ERROR)
        self.assertEqual(res.error_category, ErrorCategory.ENV_INIT)

        # 5) Stream-retry -> budget exceeded refuses prepare_rp_turn & fresh spawn after round-2 tamper.
        _reset_valid()
        save_prefs({"backend": "agy", "model": "", "effort": "", "mode": ""})
        prepare_mock = AsyncMock(return_value={"ok": True, "storyKey": "k", "beforeCount": 0})
        spawn = AsyncMock(side_effect=[
            _Proc(1, b"", b"timeout waiting for cascade", 310, tamper=False),
            _Proc(1, b"", b"Error: exceeds remaining inline media budget (cap 1048576)", 311, tamper=True),
            _Proc(0, b"unexpected fresh\n", b"", 312),
        ])
        with mock.patch.object(agy.tavern_rp, "prepare_rp_turn", new=prepare_mock), \
             mock.patch.object(agy.asyncio, "create_subprocess_exec", new=spawn), \
             mock.patch.object(agy, "terminate_process", new=AsyncMock()):
            res = await agy._run_agy_impl("hi", rp_data_dir=rp_data, session_dir=sdir)
        self.assertEqual(prepare_mock.await_count, 0)
        self.assertEqual(spawn.await_count, 2)
        self.assertEqual(res.status, RunStatus.ERROR)
        self.assertEqual(res.error_category, ErrorCategory.ENV_INIT)

        # 6) Direct _run_agy_fresh_session_retry rejects tampered antigravity-cli before spawn.
        spawn = AsyncMock(return_value=_Proc(0, b"unexpected\n", b"", 313))
        with mock.patch.object(agy.asyncio, "create_subprocess_exec", new=spawn), \
             mock.patch.object(agy, "terminate_process", new=AsyncMock()):
            res = await agy._run_agy_fresh_session_retry(
                ["agy", "-p", "hi"],
                env={},
                session_dir=sdir,
                timeout=10,
                first_stderr="budget",
                model="",
                extract_and_filter=lambda _t: [],
            )
        self.assertEqual(spawn.await_count, 0)
        self.assertEqual(res.status, RunStatus.ERROR)
        self.assertEqual(res.error_category, ErrorCategory.ENV_INIT)

    def test_sf_r3_2_ro_target_dir_host_newer_relinks_and_lock_timeout_is_bounded(self):
        import errno
        import fcntl
        from wechatbridge import agy

        sdir = agy.ensure_session_dir()
        antigravity_dir = os.path.join(sdir, ".gemini", "antigravity-cli")
        os.makedirs(antigravity_dir, mode=0o700, exist_ok=True)
        os.makedirs(self.host_agy_dir, mode=0o700, exist_ok=True)
        dst_token = os.path.join(antigravity_dir, "antigravity-oauth-token")

        # 1) SF-R3-2: Read-only external vault (lock open raises EROFS) still allows
        #    host_newer fast-path to return True and atomically re-link dest -> ext_tok.
        ro_vault = os.path.join(self.td.name, "ro_vault")
        os.makedirs(ro_vault, mode=0o700, exist_ok=True)
        ext_tok = os.path.join(ro_vault, "antigravity-oauth-token")
        host_newer = {"token": {"access_token": "FAKE_ACC_SFR32_RO_NEW_5001"}}
        sess_older = {"token": {"access_token": "FAKE_ACC_SFR32_SESS_OLD_5000"}}
        with open(ext_tok, "w", encoding="utf-8") as f:
            json.dump(host_newer, f)
        os.utime(ext_tok, ns=(3_000_000_000_000, 3_000_000_000_000))
        os.symlink(ext_tok, self.host_token)

        with open(dst_token, "w", encoding="utf-8") as f:
            json.dump(sess_older, f)
        os.utime(dst_token, ns=(2_000_000_000_000, 2_000_000_000_000))

        orig_open = os.open
        lock_open_calls = 0

        def _ro_open(path, flags, *args, **kwargs):
            nonlocal lock_open_calls
            if isinstance(path, (str, bytes, os.PathLike)) and os.fspath(path).endswith(
                ".antigravity-oauth-token.lock"
            ):
                lock_open_calls += 1
                raise OSError(errno.EROFS, "Read-only file system", os.fspath(path))
            return orig_open(path, flags, *args, **kwargs)

        with mock.patch.object(agy.os, "open", side_effect=_ro_open):
            ok = agy._promote_session_agy_auth(antigravity_dir)
        self.assertTrue(ok)
        self.assertEqual(lock_open_calls, 0)
        self.assertTrue(os.path.islink(dst_token))
        self.assertEqual(os.path.realpath(dst_token), os.path.realpath(ext_tok))
        with open(ext_tok, "r", encoding="utf-8") as f:
            self.assertEqual(json.load(f), host_newer)

        # 2) OBS-R3-1: _agy_host_auth_lock uses bounded non-blocking polling and raises
        #    TimeoutError instead of freezing forever; _promote_session_agy_auth fails closed.
        os.unlink(self.host_token)
        os.unlink(dst_token)
        host_older = {"token": {"access_token": "FAKE_ACC_OBSR31_OLD_6000"}}
        sess_newer = {"token": {"access_token": "FAKE_ACC_OBSR31_NEW_6001"}}
        with open(self.host_token, "w", encoding="utf-8") as f:
            json.dump(host_older, f)
        os.utime(self.host_token, ns=(1_000_000_000_000, 1_000_000_000_000))
        with open(dst_token, "w", encoding="utf-8") as f:
            json.dump(sess_newer, f)
        os.utime(dst_token, ns=(4_000_000_000_000, 4_000_000_000_000))

        lock_path = os.path.join(self.host_agy_dir, ".antigravity-oauth-token.lock")
        holder_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        fcntl.flock(holder_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        lock_state: dict[str, object] = {}
        promote_state: dict[str, object] = {}
        t_lock = None
        t_promote = None
        try:
            def _try_lock():
                t0 = time.monotonic()
                try:
                    with agy._agy_host_auth_lock(self.host_agy_dir):
                        lock_state["acquired"] = True
                except BaseException as exc:
                    lock_state["exc"] = exc
                finally:
                    lock_state["elapsed"] = time.monotonic() - t0

            def _try_promote():
                t0 = time.monotonic()
                promote_state["ok"] = agy._promote_session_agy_auth(antigravity_dir)
                promote_state["elapsed"] = time.monotonic() - t0

            self.log_handler.lines.clear()
            with mock.patch.object(agy, "_AGY_HOST_LOCK_TIMEOUT_S", 0.1, create=True):
                t_lock = threading.Thread(target=_try_lock, daemon=True)
                t_lock.start()
                t_lock.join(timeout=1.0)
                lock_alive = t_lock.is_alive()

                t_promote = threading.Thread(target=_try_promote, daemon=True)
                t_promote.start()
                t_promote.join(timeout=1.0)
                promote_alive = t_promote.is_alive()
        finally:
            try:
                fcntl.flock(holder_fd, fcntl.LOCK_UN)
            finally:
                os.close(holder_fd)
            if t_lock is not None:
                t_lock.join(timeout=2.0)
            if t_promote is not None:
                t_promote.join(timeout=2.0)

        self.assertFalse(lock_alive)
        self.assertIsInstance(lock_state.get("exc"), TimeoutError)
        self.assertLess(float(lock_state.get("elapsed", 99.0)), 1.0)

        self.assertFalse(promote_alive)
        self.assertIs(promote_state.get("ok"), False)
        self.assertLess(float(promote_state.get("elapsed", 99.0)), 1.0)
        self.assertFalse(os.path.islink(dst_token))
        with open(self.host_token, "r", encoding="utf-8") as f:
            self.assertEqual(json.load(f), host_older)
        with open(dst_token, "r", encoding="utf-8") as f:
            self.assertEqual(json.load(f), sess_newer)
        logs_joined = "\n".join(self.log_handler.lines)
        self.assertIn("Failed to acquire agy host auth lock", logs_joined)
        self.assertNotIn("FAKE_ACC_OBSR31_", logs_joined)

    async def test_sf_r4_1_call_tavern_validates_wrapper_dist_and_precheck_antigravity_cli(self):
        from wechatbridge import agy, tavern_rp

        sdir = agy.ensure_session_dir()
        host_plugin = Path(self.td.name) / "host_plugin_r41"
        (host_plugin / "dist" / "core").mkdir(parents=True, exist_ok=True)
        (host_plugin / "dist" / "agy").mkdir(parents=True, exist_ok=True)
        (host_plugin / "plugin.json").write_text('{"name":"tavern-in-agy"}', encoding="utf-8")
        evil_dist = Path(self.td.name) / "evil_dist_r41"
        (evil_dist / "core").mkdir(parents=True, exist_ok=True)
        (evil_dist / "agy").mkdir(parents=True, exist_ok=True)
        rp_data = Path(self.td.name) / "tavern_data_r41"

        wrapper_root = Path(sdir) / ".gemini" / "config" / "plugins" / "tavern-in-agy"
        wrapper_root.mkdir(parents=True, exist_ok=True)
        dist_path = wrapper_root / "dist"

        def _clear_dist():
            if dist_path.is_symlink():
                dist_path.unlink()
            elif dist_path.exists():
                shutil.rmtree(dist_path)

        base_env = {
            "WECHATBRIDGE_TAVERN_PLUGIN_ROOT": str(host_plugin),
            "WECHATBRIDGE_TAVERN_DATA_DIR": str(rp_data),
        }

        # 1) Tampered wrapper_root/dist symlink -> evil_dist, and real dist with
        #    dist/core -> evil_dist or dist/agy -> evil_dist must be rejected.
        for case in ("dist_symlink_evil", "real_dist_core_symlink", "real_dist_agy_symlink"):
            with self.subTest(case=case):
                _clear_dist()
                if case == "dist_symlink_evil":
                    dist_path.symlink_to(evil_dist)
                elif case == "real_dist_core_symlink":
                    dist_path.mkdir()
                    (dist_path / "core").symlink_to(evil_dist)
                else:
                    dist_path.mkdir()
                    (dist_path / "agy").symlink_to(evil_dist)

                node_spawn = AsyncMock()
                with mock.patch.dict(os.environ, base_env, clear=False), \
                     mock.patch.object(asyncio, "create_subprocess_exec", new=node_spawn), \
                     self.assertLogs(tavern_rp.logger, level="WARNING") as cm:
                    for cmd, extra_args in (
                        ("post-turn", ("--story-key", "k")),
                        ("assemble-direct-messages", ()),
                    ):
                        reply = await tavern_rp.call_tavern(cmd, *extra_args, session_dir=sdir)
                        self.assertIs(reply.get("ok"), False)
                        self.assertEqual(reply.get("code"), "BRIDGE_ERROR")
                self.assertEqual(node_spawn.await_count, 0)
                self.assertTrue(any("unsafe runtime directory" in line for line in cm.output))

        # 2) Symlinked wrapper_root/dist when expected host dist is missing must also fail.
        _clear_dist()
        dist_path.symlink_to(host_plugin / "dist")
        missing_plugin = Path(self.td.name) / "missing_host_plugin_r41"
        node_spawn = AsyncMock()
        with mock.patch.dict(
            os.environ,
            {
                "WECHATBRIDGE_TAVERN_PLUGIN_ROOT": str(missing_plugin),
                "WECHATBRIDGE_TAVERN_DATA_DIR": str(rp_data),
            },
            clear=False,
        ), mock.patch.object(asyncio, "create_subprocess_exec", new=node_spawn):
            reply = await tavern_rp.call_tavern("post-turn", "--story-key", "k", session_dir=sdir)
        self.assertIs(reply.get("ok"), False)
        self.assertEqual(reply.get("code"), "BRIDGE_ERROR")
        self.assertEqual(node_spawn.await_count, 0)

        # 3) Legitimate wrapper_root/dist -> host_plugin/dist is allowed through.
        class _OkNodeProc:
            pid = 51001
            returncode = 0

            async def communicate(self_inner, input=None):
                return b'{"ok": true}', b""

        ok_spawn = AsyncMock(return_value=_OkNodeProc())
        with mock.patch.dict(os.environ, base_env, clear=False), \
             mock.patch.object(asyncio, "create_subprocess_exec", new=ok_spawn):
            reply = await tavern_rp.call_tavern("post-turn", "--story-key", "k", session_dir=sdir)
        self.assertIs(reply.get("ok"), True)
        self.assertEqual(ok_spawn.await_count, 1)
        self.assertEqual(
            ok_spawn.await_args.kwargs["env"].get("WECHATBRIDGE_TAVERN_PLUGIN_ROOT"),
            str(wrapper_root),
        )

        # 4) OBS-R4-1: _ensure_tavern_runtime_impl prechecks antigravity-cli symlink
        #    before creating wrapper so no half-mounted wrapper remains on disk.
        sdir_obs = Path(self.td.name) / "sess_obs_r41"
        gemini_obs = sdir_obs / ".gemini"
        gemini_obs.mkdir(parents=True, mode=0o700, exist_ok=True)
        outside_obs = Path(self.td.name) / "outside_obs_r41"
        outside_obs.mkdir(mode=0o755, exist_ok=True)
        (gemini_obs / "antigravity-cli").symlink_to(outside_obs)
        with mock.patch.dict(os.environ, base_env, clear=False):
            with self.assertRaisesRegex(ValueError, "unsafe runtime directory"):
                tavern_rp._ensure_tavern_runtime_impl(str(sdir_obs), True)
        self.assertFalse(os.path.lexists(gemini_obs / "config" / "plugins" / "tavern-in-agy"))
        self.assertFalse(os.path.lexists(gemini_obs / "config"))

    async def test_sf_r4_2_async_agy_lock_wait_does_not_block_event_loop(self):
        import fcntl
        from wechatbridge import agy

        os.makedirs(self.host_agy_dir, mode=0o700, exist_ok=True)
        host_v1 = {"token": {"access_token": "FAKE_ACC_SFR42_HOST_1001"}}
        sess_v2 = {"token": {"access_token": "FAKE_ACC_SFR42_SESS_2002"}}
        with open(self.host_token, "w", encoding="utf-8") as f:
            json.dump(host_v1, f)
        os.utime(self.host_token, ns=(1_000_000_000_000, 1_000_000_000_000))

        sdir = agy.ensure_gemini_dir()
        antigravity_dir = os.path.join(sdir, ".gemini", "antigravity-cli")
        dst_token = os.path.join(antigravity_dir, "antigravity-oauth-token")

        class _RefreshProc:
            pid = 52001
            returncode = 0

            async def communicate(self_inner):
                tmp = os.path.join(antigravity_dir, ".cli-refresh-r42.tmp")
                with open(tmp, "w", encoding="utf-8") as tf:
                    json.dump(sess_v2, tf)
                os.utime(tmp, ns=(4_000_000_000_000, 4_000_000_000_000))
                os.replace(tmp, dst_token)
                return b"hello ok\n", b""

        class _SubProc:
            pid = 52002
            returncode = 0

            async def communicate(self_inner):
                return b"gemini-4-argon\tGemini\n", b""

        async def _run_with_heartbeat(coro):
            stop_hb = False
            ticks = 0
            max_gap = 0.0
            last = time.monotonic()

            async def _hb():
                nonlocal ticks, max_gap, last
                while not stop_hb:
                    await asyncio.sleep(0.01)
                    now = time.monotonic()
                    gap = now - last
                    if gap > max_gap:
                        max_gap = gap
                    last = now
                    ticks += 1

            hb_task = asyncio.create_task(_hb())
            try:
                res = await coro
            finally:
                stop_hb = True
                await hb_task
            return res, ticks, max_gap

        lock_path = os.path.join(self.host_agy_dir, ".antigravity-oauth-token.lock")
        holder_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        fcntl.flock(holder_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            with mock.patch.object(agy, "_AGY_HOST_LOCK_TIMEOUT_S", 0.25, create=True):
                # 1) _run_agy_impl finally promote waits on LOCK_EX off the event loop.
                spawn = AsyncMock(return_value=_RefreshProc())
                with mock.patch.object(agy.asyncio, "create_subprocess_exec", new=spawn), \
                     mock.patch.object(agy, "terminate_process", new=AsyncMock()):
                    res, ticks, max_gap = await _run_with_heartbeat(
                        agy._run_agy_impl("hi", session_dir=sdir)
                    )
                self.assertTrue(res.ok)
                self.assertGreaterEqual(ticks, 8)
                self.assertLess(max_gap, 0.10)

                # 2) _ensure_gemini_dir_async offloads _ensure_gemini_dir_core lock wait.
                self.assertFalse(os.path.islink(dst_token))
                ensured_dir, ticks2, max_gap2 = await _run_with_heartbeat(
                    agy._ensure_gemini_dir_async()
                )
                self.assertEqual(ensured_dir, sdir)
                self.assertGreaterEqual(ticks2, 8)
                self.assertLess(max_gap2, 0.10)

                # 3) _run_agy_subcommand offloads ensure_gemini_dir + finally promote.
                sub_spawn = AsyncMock(return_value=_SubProc())
                with mock.patch.object(agy.asyncio, "create_subprocess_exec", new=sub_spawn), \
                     mock.patch.object(agy, "terminate_process", new=AsyncMock()):
                    sub_res, ticks3, max_gap3 = await _run_with_heartbeat(
                        agy._run_agy_subcommand(["models"])
                    )
                self.assertTrue(sub_res.ok)
                self.assertGreaterEqual(ticks3, 8)
                self.assertLess(max_gap3, 0.10)
        finally:
            try:
                fcntl.flock(holder_fd, fcntl.LOCK_UN)
            finally:
                os.close(holder_fd)

        # 4) Cancellation during offloaded finally promote logs warning and re-raises.
        entered = threading.Event()
        release = threading.Event()
        finished = threading.Event()

        def _blocking_promote(_dir: str) -> bool:
            try:
                entered.set()
                release.wait(timeout=2.0)
                return True
            finally:
                finished.set()

        self.log_handler.lines.clear()
        spawn_cancel = AsyncMock(return_value=_SubProc())
        task = None
        try:
            with mock.patch.object(agy.asyncio, "create_subprocess_exec", new=spawn_cancel), \
                 mock.patch.object(agy, "terminate_process", new=AsyncMock()), \
                 mock.patch.object(agy, "_promote_session_agy_auth", side_effect=_blocking_promote):
                task = asyncio.create_task(agy._run_agy_impl("hi", session_dir=sdir))
                deadline = time.monotonic() + 1.0
                while not entered.is_set() and time.monotonic() < deadline:
                    await asyncio.sleep(0.005)
                self.assertTrue(entered.is_set())
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
        finally:
            release.set()
            if task is not None and not task.done():
                task.cancel()
                try:
                    await task
                except BaseException:
                    pass
            if entered.is_set():
                finished.wait(timeout=2.0)
        self.assertTrue(
            any("Cancelled while promoting session agy auth" in line for line in self.log_handler.lines)
        )

    async def test_sf_r5_1_async_promote_cancel_event_and_pre_relink_dest_identity(self):
        import fcntl
        import logging
        from wechatbridge import agy

        os.makedirs(self.host_agy_dir, mode=0o700, exist_ok=True)
        sdir = agy.ensure_session_dir()
        antigravity_dir = os.path.join(sdir, ".gemini", "antigravity-cli")
        os.makedirs(antigravity_dir, mode=0o700, exist_ok=True)
        dst_token = os.path.join(antigravity_dir, "antigravity-oauth-token")
        lock_path = os.path.join(self.host_agy_dir, ".antigravity-oauth-token.lock")

        v0 = {"token": {"access_token": "FAKE_ACC_SFR51_HOST_V0_7000"}}
        v1 = {"token": {"access_token": "FAKE_ACC_SFR51_SESS_V1_7001"}}
        v2 = {"token": {"access_token": "FAKE_ACC_SFR51_HOST_V2_7002"}}
        v3 = {"token": {"access_token": "FAKE_ACC_SFR51_TURN2_V3_7003"}}

        def _write_reg(path: str, payload: dict, ts_ns: int) -> None:
            tmp = f"{path}.seed.{os.getpid()}.{ts_ns}"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f)
            os.utime(tmp, ns=(ts_ns, ts_ns))
            os.replace(tmp, path)

        orig_flock = fcntl.flock

        def _acquire_holder() -> int:
            fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
            orig_flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd

        def _release_holder(fd: int | None) -> None:
            if fd is None:
                return
            try:
                orig_flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

        err_records: list[logging.LogRecord] = []

        class _ErrWatch(logging.Handler):
            def emit(self, record):
                if record.levelno >= logging.ERROR:
                    err_records.append(record)

        err_watch = _ErrWatch()
        agy_logger = logging.getLogger("agy_runner")
        agy_logger.addHandler(err_watch)
        self.addCleanup(agy_logger.removeHandler, err_watch)

        in_lock_wait = threading.Event()

        def _spy_flock(fd, op):
            try:
                return orig_flock(fd, op)
            except BlockingIOError:
                in_lock_wait.set()
                raise

        # (A) Cancelled _promote_session_agy_auth_async during flock wait must
        #     abort via cancel_event: after Turn 2 replaces dest -> V3 and
        #     holder releases LOCK_EX, neither host_token (V0) nor dest (V3)
        #     may be clobbered by a zombie worker thread.
        _write_reg(self.host_token, v0, 1_000_000_000_000)
        _write_reg(dst_token, v1, 2_000_000_000_000)
        self.log_handler.lines.clear()
        err_records.clear()
        in_lock_wait.clear()

        holder_fd = _acquire_holder()
        task = None
        try:
            with mock.patch.object(agy.fcntl, "flock", side_effect=_spy_flock):
                task = asyncio.create_task(agy._promote_session_agy_auth_async(antigravity_dir))
                deadline = time.monotonic() + 2.0
                while not in_lock_wait.is_set() and time.monotonic() < deadline:
                    await asyncio.sleep(0.005)
                self.assertTrue(in_lock_wait.is_set(), "promote task did not enter flock polling")
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                _write_reg(dst_token, v3, 4_000_000_000_000)
                _release_holder(holder_fd)
                holder_fd = None
                await asyncio.sleep(0.15)
        finally:
            _release_holder(holder_fd)
            holder_fd = None
            if task is not None and not task.done():
                task.cancel()
                try:
                    await task
                except BaseException:
                    pass

        self.assertFalse(os.path.islink(dst_token), "zombie promote replaced Turn 2 V3 with symlink")
        with open(dst_token, "r", encoding="utf-8") as f:
            self.assertEqual(json.load(f), v3)
        with open(self.host_token, "r", encoding="utf-8") as f:
            self.assertEqual(json.load(f), v0)
        self.assertEqual(err_records, [], [r.getMessage() for r in err_records])
        self.assertTrue(
            any("Cancelled while promoting session agy auth" in line for line in self.log_handler.lines)
        )

        # (B) Cancelled _ensure_gemini_dir_async during _ensure_gemini_dir_core ->
        #     _sync_agy_auth -> _promote_session_agy_auth flock wait aborts cleanly.
        _write_reg(self.host_token, v0, 1_000_000_000_000)
        _write_reg(dst_token, v1, 2_000_000_000_000)
        in_lock_wait.clear()
        err_records.clear()
        holder_fd = _acquire_holder()
        task2 = None
        try:
            with mock.patch.object(agy.fcntl, "flock", side_effect=_spy_flock):
                task2 = asyncio.create_task(agy._ensure_gemini_dir_async())
                deadline = time.monotonic() + 2.0
                while not in_lock_wait.is_set() and time.monotonic() < deadline:
                    await asyncio.sleep(0.005)
                self.assertTrue(in_lock_wait.is_set(), "_ensure_gemini_dir_async did not enter flock polling")
                task2.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task2
                _write_reg(dst_token, v3, 4_000_000_000_000)
                _release_holder(holder_fd)
                holder_fd = None
                await asyncio.sleep(0.15)
        finally:
            _release_holder(holder_fd)
            holder_fd = None
            if task2 is not None and not task2.done():
                task2.cancel()
                try:
                    await task2
                except BaseException:
                    pass

        self.assertFalse(os.path.islink(dst_token))
        with open(dst_token, "r", encoding="utf-8") as f:
            self.assertEqual(json.load(f), v3)
        with open(self.host_token, "r", encoding="utf-8") as f:
            self.assertEqual(json.load(f), v0)
        self.assertEqual(err_records, [], [r.getMessage() for r in err_records])

        # (C) Non-cancelled promote: dest updated to V3 during lock wait must
        #     NOT be clobbered by pre-relink symlink replacement on either the
        #     post-write path (host stayed V0) or the host_newer path (host -> V2).
        for case_name, update_host_to_v2 in (("post_write_relink", False), ("host_newer_relink", True)):
            with self.subTest(case=case_name):
                _write_reg(self.host_token, v0, 1_000_000_000_000)
                _write_reg(dst_token, v1, 2_000_000_000_000)
                in_lock_wait.clear()
                holder_fd = _acquire_holder()
                res_box: dict[str, object] = {}

                def _run_sync():
                    res_box["ok"] = agy._promote_session_agy_auth(antigravity_dir)

                t = threading.Thread(target=_run_sync, daemon=True)
                try:
                    with mock.patch.object(agy.fcntl, "flock", side_effect=_spy_flock):
                        t.start()
                        self.assertTrue(in_lock_wait.wait(timeout=2.0))
                        if update_host_to_v2:
                            _write_reg(self.host_token, v2, 3_000_000_000_000)
                        _write_reg(dst_token, v3, 4_000_000_000_000)
                        _release_holder(holder_fd)
                        holder_fd = None
                        t.join(timeout=2.0)
                finally:
                    _release_holder(holder_fd)
                    holder_fd = None
                    t.join(timeout=2.0)

                self.assertFalse(t.is_alive())
                self.assertIs(res_box.get("ok"), False)
                self.assertFalse(os.path.islink(dst_token), f"{case_name} overwrote V3 with symlink")
                with open(dst_token, "r", encoding="utf-8") as f:
                    self.assertEqual(json.load(f), v3)
                expected_host = v2 if update_host_to_v2 else v1
                with open(self.host_token, "r", encoding="utf-8") as f:
                    self.assertEqual(json.load(f), expected_host)

    async def test_sf_r5_2_run_agy_subcommand_uses_async_ensure_gemini_dir_cancel(self):
        import fcntl
        from wechatbridge import agy, tavern_rp
        from wechatbridge.runner_common import save_prefs

        os.makedirs(self.host_agy_dir, mode=0o700, exist_ok=True)
        with open(self.host_token, "w", encoding="utf-8") as f:
            json.dump({"token": {"access_token": "FAKE_ACC_SFR52_HOST_8000"}}, f)

        sdir = agy.ensure_session_dir()
        save_prefs({"backend": "agy", "rp_mode": True})

        host_plugin = Path(self.td.name) / "host_plugin_r52"
        (host_plugin / "dist").mkdir(parents=True, exist_ok=True)
        (host_plugin / "plugin.json").write_text('{"name":"tavern-in-agy"}', encoding="utf-8")
        rp_data = Path(self.td.name) / "tavern_data_r52"
        rp_data.mkdir(mode=0o700, exist_ok=True)

        lock_path = rp_data / ".bridge.lock"
        orig_flock = fcntl.flock
        holder_fd: int | None = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        orig_flock(holder_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

        def _release_holder() -> None:
            nonlocal holder_fd
            if holder_fd is None:
                return
            fd_to_close = holder_fd
            holder_fd = None
            try:
                orig_flock(fd_to_close, fcntl.LOCK_UN)
            finally:
                os.close(fd_to_close)

        in_bridge_lock_wait = threading.Event()

        def _spy_flock(fd, op):
            try:
                return orig_flock(fd, op)
            except BlockingIOError:
                in_bridge_lock_wait.set()
                raise

        orig_acq = tavern_rp._acquire_file_lock

        def _bounded_acq(data_dir, *, create=False, cancel_event=None, timeout=1.0):
            return orig_acq(
                data_dir,
                create=create,
                cancel_event=cancel_event,
                timeout=min(float(timeout), 1.0),
            )

        sub_spawn = AsyncMock()
        task = None
        try:
            with mock.patch.dict(
                os.environ,
                {
                    "WECHATBRIDGE_TAVERN_PLUGIN_ROOT": str(host_plugin),
                    "WECHATBRIDGE_TAVERN_DATA_DIR": str(rp_data),
                },
                clear=False,
            ), mock.patch.object(
                tavern_rp, "ensure_tavern_runtime", self._orig_ensure_tavern_runtime
            ), mock.patch.object(
                tavern_rp, "ensure_tavern_runtime_async", self._orig_ensure_tavern_runtime_async
            ), mock.patch.object(
                tavern_rp, "_FILE_LOCK_TIMEOUT_S", 1.0
            ), mock.patch.object(
                tavern_rp, "_acquire_file_lock", side_effect=_bounded_acq
            ), mock.patch.object(
                tavern_rp.fcntl, "flock", side_effect=_spy_flock
            ), mock.patch.object(
                agy.asyncio, "create_subprocess_exec", new=sub_spawn
            ):
                self.assertTrue(tavern_rp.is_rp_mode_active())
                task = asyncio.create_task(agy._run_agy_subcommand(["models"]))
                deadline = time.monotonic() + 2.0
                while not in_bridge_lock_wait.is_set() and time.monotonic() < deadline:
                    await asyncio.sleep(0.005)
                self.assertTrue(
                    in_bridge_lock_wait.is_set(),
                    "_run_agy_subcommand did not enter .bridge.lock contention",
                )
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task

                await asyncio.sleep(0.08)
                acquired = tavern_rp._RUNTIME_THREAD_LOCK.acquire(blocking=False)
                if acquired:
                    tavern_rp._RUNTIME_THREAD_LOCK.release()
                self.assertTrue(
                    acquired,
                    "cancelled _run_agy_subcommand zombie thread still holds _RUNTIME_THREAD_LOCK",
                )

                await asyncio.wait_for(
                    tavern_rp.ensure_tavern_runtime_async(sdir, False),
                    timeout=0.2,
                )

                _release_holder()
                await asyncio.sleep(0.08)
        finally:
            _release_holder()
            if task is not None and not task.done():
                task.cancel()
                try:
                    await task
                except BaseException:
                    pass
            if tavern_rp._RUNTIME_THREAD_LOCK.acquire(timeout=2.0):
                tavern_rp._RUNTIME_THREAD_LOCK.release()

        self.assertEqual(sub_spawn.await_count, 0)
        wrapper = Path(sdir) / ".gemini" / "config" / "plugins" / "tavern-in-agy"
        cfg_file = Path(sdir) / ".gemini" / "config" / "config.json"
        self.assertFalse(os.path.lexists(wrapper), "stale tavern wrapper written after cancel")
        if cfg_file.exists():
            cfg_data = json.loads(cfg_file.read_text(encoding="utf-8"))
            self.assertIsNot(
                cfg_data.get("plugins", {}).get("tavern-in-agy", {}).get("enabled"),
                True,
                "stale enabled:true written after cancel",
            )


if __name__ == "__main__":
    unittest.main()
