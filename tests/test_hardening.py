"""Hardening / cleanup / message-safety probes (stdlib unittest only).

Exercises real production helpers and async methods with mocks — not
string-copied stand-ins of the user-facing copy.
"""

from __future__ import annotations

import asyncio
import errno
import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time
import unittest
from unittest import mock

from wechatbridge.ilink import SendResult, send_succeeded
from wechatbridge.runner_common import get_session_dir
from unittest.mock import AsyncMock, MagicMock


class TestSplitMessageChunks(unittest.TestCase):
    def test_join_equals_original_fixed(self):
        from wechatbridge.runner_common import split_message_chunks

        samples = [
            "",
            "short",
            "a" * 50,
            "line1\nline2\nline3",
            "word " * 400,
            "x" * 10 + "\n" + "y" * 10,
            "  keep  spaces  at  edges  ",
            "\n\n\n",
            "中文" * 300,
        ]
        for text in samples:
            for limit in (5, 20, 80, 2000):
                chunks = split_message_chunks(text, limit)
                self.assertEqual("".join(chunks), text, msg=repr(text[:40]))
                for c in chunks:
                    self.assertLessEqual(len(c), limit if limit > 0 else len(c))

    def test_random_join_equals_original(self):
        import random
        from wechatbridge.runner_common import split_message_chunks

        rng = random.Random(42)
        alphabet = "abc \n中文，。"
        for _ in range(30):
            text = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 500)))
            limit = rng.randint(1, 120)
            chunks = split_message_chunks(text, limit)
            self.assertEqual("".join(chunks), text)


class TestPathIsUnder(unittest.TestCase):
    def test_child_and_escape(self):
        from wechatbridge.runner_common import path_is_under

        with tempfile.TemporaryDirectory() as td:
            child = os.path.join(td, "a", "b")
            os.makedirs(child)
            self.assertTrue(path_is_under(child, td))
            self.assertTrue(path_is_under(td, td))
            outside = os.path.join(
                tempfile.gettempdir(), "not-under-" + os.path.basename(td)
            )
            self.assertFalse(path_is_under(outside, td))

    def test_symlink_escape_blocked(self):
        from wechatbridge.runner_common import path_is_under

        with tempfile.TemporaryDirectory() as td:
            allowed = os.path.join(td, "allowed")
            secret = os.path.join(td, "secret")
            os.makedirs(allowed)
            os.makedirs(secret)
            leak = os.path.join(allowed, "leak")
            os.symlink(secret, leak)
            self.assertFalse(path_is_under(leak, allowed))


class TestRemoveOldFilesDangling(unittest.TestCase):
    def test_dangling_file_and_dir_links_removed_immediately(self):
        from wechatbridge.runner_common import _remove_old_files_under

        with tempfile.TemporaryDirectory() as td:
            bad_file = os.path.join(td, "python")
            os.symlink("/no/such/target/python-xyz", bad_file)
            bad_dir = os.path.join(td, "lib64")
            os.symlink("/no/such/lib", bad_dir)
            keep = os.path.join(td, "keep.txt")
            with open(keep, "w", encoding="utf-8") as f:
                f.write("ok")
            old = os.path.join(td, "old.txt")
            with open(old, "w", encoding="utf-8") as f:
                f.write("bye")
            old_mtime = time.time() - 10 * 86400
            os.utime(old, (old_mtime, old_mtime))

            cutoff = time.time() - 7 * 86400
            removed = _remove_old_files_under(td, cutoff)

            self.assertGreaterEqual(removed, 3)
            self.assertFalse(os.path.lexists(bad_file))
            self.assertFalse(os.path.lexists(bad_dir))
            self.assertFalse(os.path.exists(old))
            self.assertTrue(os.path.exists(keep))

    def test_intact_young_symlink_kept(self):
        from wechatbridge.runner_common import _remove_old_files_under

        with tempfile.TemporaryDirectory() as td:
            target = os.path.join(td, "real.txt")
            with open(target, "w", encoding="utf-8") as f:
                f.write("data")
            link = os.path.join(td, "alias")
            os.symlink(target, link)
            cutoff = time.time() - 7 * 86400
            _remove_old_files_under(td, cutoff)
            self.assertTrue(os.path.lexists(link))
            self.assertTrue(os.path.exists(target))

    def test_does_not_follow_symlink_into_outside_tree(self):
        """followlinks=False: must not age-delete files outside root via symlink."""
        from wechatbridge.runner_common import _remove_old_files_under

        with tempfile.TemporaryDirectory() as outer:
            with tempfile.TemporaryDirectory() as root:
                victim = os.path.join(outer, "outside-old.txt")
                with open(victim, "w", encoding="utf-8") as f:
                    f.write("keep-me")
                old_mtime = time.time() - 10 * 86400
                os.utime(victim, (old_mtime, old_mtime))
                os.symlink(outer, os.path.join(root, "escape"))
                cutoff = time.time() - 7 * 86400
                _remove_old_files_under(root, cutoff)
                self.assertTrue(os.path.exists(victim), "must not delete outside tree")


class TestOversizedArtifactNotice(unittest.TestCase):
    def test_helper_never_embeds_absolute_path(self):
        from wechatbridge.runner_common import format_oversized_artifact_notice

        art_path = "/root/.local/share/wechatbridge/default/sessions/u1/scratch/report.pdf"
        text = format_oversized_artifact_notice("report.pdf", 120.5)
        self.assertNotIn(art_path, text)
        self.assertNotIn("/root/", text)
        self.assertNotIn("sessions/", text)
        self.assertIn("report.pdf", text)
        self.assertIn("无法发到微信", text)

    def test_send_artifacts_back_uses_safe_notice(self):
        """Call the real async helper; assert user text has no server path."""
        from wechatbridge.main import send_artifacts_back

        async def _run():
            with tempfile.TemporaryDirectory() as td:
                scratch = os.path.join(td, ".gemini", "antigravity-cli", "scratch")
                os.makedirs(scratch)
                big_path = os.path.join(scratch, "huge.bin")
                with open(big_path, "wb") as f:
                    f.write(b"x" * 64)

                client = MagicMock()
                client.state.baseurl = "https://example.test"
                client.state.bot_token = "tok"
                client.send_message = AsyncMock(return_value=True)
                client.send_media = AsyncMock(return_value=True)

                with mock.patch(
                    "wechatbridge.main.get_session_dir", return_value=td
                ), mock.patch(
                    "wechatbridge.main._get_backend", return_value="agy"
                ), mock.patch(
                    "wechatbridge.main.config"
                ) as cfg:
                    cfg.max_outbound_file_bytes = 8  # force oversized
                    await send_artifacts_back(
                        client,
                        "user-1",
                        "ctx-token",
                        [("huge.bin", big_path)],
                    )

                client.send_media.assert_not_awaited()
                client.send_message.assert_awaited()
                kwargs = client.send_message.await_args.kwargs
                text = kwargs["text"]
                self.assertNotIn(big_path, text)
                self.assertNotIn(td, text)
                self.assertIn("huge.bin", text)
                self.assertIn("无法发到微信", text)

        asyncio.run(_run())


class TestFormatCliErrorCodex(unittest.TestCase):
    """format_cli_error must recognise codex-specific login/未登录 signals
    without misclassifying ordinary API errors, rate limits or model errors.
    agy/grok results must stay unchanged."""

    def _fmt(self, raw, backend):
        from wechatbridge.runner_common import format_cli_error
        return format_cli_error(raw, backend=backend)

    # --- codex: positive (should be 未登录) ---
    def test_codex_login_phrase(self):
        out = self._fmt("Error: you must run `codex login` to authenticate", "codex")
        self.assertIn("**未登录**", out)

    def test_codex_api_key_env(self):
        out = self._fmt("CODEX_API_KEY is not set or is invalid", "codex")
        self.assertIn("**未登录**", out)

    def test_codex_api_key_spaced(self):
        out = self._fmt("Please set the codex api key before use", "codex")
        self.assertIn("**未登录**", out)

    def test_codex_api_key_hyphen(self):
        out = self._fmt("Set a codex api-key to use the CLI", "codex")
        self.assertIn("**未登录**", out)

    def test_codex_authentication_required(self):
        out = self._fmt("Authentication required: sign in first", "codex")
        self.assertIn("**未登录**", out)

    def test_codex_not_authenticated(self):
        out = self._fmt("Request failed: you are not authenticated", "codex")
        self.assertIn("**未登录**", out)

    def test_codex_not_logged_in(self):
        out = self._fmt("You are not logged in to codex", "codex")
        self.assertIn("**未登录**", out)

    def test_codex_please_login(self):
        out = self._fmt("Please log in to continue", "codex")
        self.assertIn("**未登录**", out)

    def test_codex_unauthorized(self):
        out = self._fmt("401 Unauthorized: invalid auth token", "codex")
        self.assertIn("**未登录**", out)

    def test_codex_no_valid_credentials(self):
        out = self._fmt("No valid credentials found for this request", "codex")
        self.assertIn("**未登录**", out)

    # --- codex: negative (must NOT be 未登录) ---
    def test_codex_rate_limit_not_login(self):
        out = self._fmt("Rate limit reached, please slow down", "codex")
        self.assertNotIn("**未登录**", out)
        self.assertIn("**请求较多**", out)
        self.assertIn("🟡", out)
        self.assertNotIn("❌", out)

    def test_codex_model_not_found_not_login(self):
        out = self._fmt("error: model not found: gpt-9", "codex")
        self.assertNotIn("**未登录**", out)
        self.assertIn("**模型无效**", out)

    def test_codex_api_error_not_login(self):
        out = self._fmt("API error: 500 Internal Server Error", "codex")
        self.assertNotIn("**未登录**", out)
        self.assertIn("**执行失败**", out)

    def test_codex_bad_request_not_login(self):
        out = self._fmt("Bad request: invalid parameters", "codex")
        self.assertNotIn("**未登录**", out)
        self.assertIn("**执行失败**", out)

    def test_codex_file_not_found_not_login(self):
        out = self._fmt("file not found: ./main.py", "codex")
        self.assertNotIn("**未登录**", out)
        self.assertIn("**未找到**", out)

    # --- regression: agy/grok results unchanged ---
    def test_agy_not_signed_in_still_login(self):
        out = self._fmt("Error: not signed in", "agy")
        self.assertIn("**未登录**", out)

    def test_grok_login_still_login(self):
        out = self._fmt("Run `grok login` first", "grok")
        self.assertIn("**未登录**", out)

    def test_agy_does_not_recognise_codex_login(self):
        """Backend scoping: a codex-only hint ('codex login') under agy must
        NOT become 未登录 (it is not matched by the generic auth block)."""
        out = self._fmt("Run `codex login --with-api-key` to begin", "agy")
        self.assertNotIn("**未登录**", out)
        self.assertIn("**执行失败**", out)


class TestSendArtifactsBackCodexAddDirs(unittest.IsolatedAsyncioTestCase):
    """Second-factor verification of codex --add-dir roots at send time.

    Uses a mock client (no network). Verifies the real send function never
    calls the upload/send API for artifacts reachable only via an invalid
    add-dir root: deleted dir, plain file, out-of-bounds path, symlink escape.
    Legitimate directories are still sent back.
    """

    async def test_add_dir_roots_reverified(self):
        from wechatbridge.main import send_artifacts_back
        from wechatbridge.config import config

        with tempfile.TemporaryDirectory() as base:
            session_dir = os.path.join(base, "session")
            os.makedirs(session_dir)
            allowed_extra = os.path.join(base, "allowed_extra")
            os.makedirs(allowed_extra)

            # legitimate add_dir under an allowed root
            good_dir = os.path.join(allowed_extra, "proj")
            os.makedirs(good_dir)
            good_art = os.path.join(good_dir, "out.txt")
            with open(good_art, "w", encoding="utf-8") as f:
                f.write("ok")

            # deleted dir (created then removed)
            gone_dir = os.path.join(allowed_extra, "gone")
            os.makedirs(gone_dir)
            gone_art = os.path.join(gone_dir, "x.txt")
            with open(gone_art, "w", encoding="utf-8") as f:
                f.write("x")
            shutil.rmtree(gone_dir)

            # plain file (not a directory)
            file_dir = os.path.join(allowed_extra, "notdir")
            with open(file_dir, "w", encoding="utf-8") as f:
                f.write("i am a file")
            file_art = file_dir  # artifact is the file itself

            # out-of-bounds dir (outside configured allowed roots)
            oob = os.path.join(base, "oob")
            os.makedirs(oob)
            oob_art = os.path.join(oob, "secret.txt")
            with open(oob_art, "w", encoding="utf-8") as f:
                f.write("secret")

            # symlink escape: allowed_extra/escape -> oob (outside allowed roots)
            escape_link = os.path.join(allowed_extra, "escape")
            os.symlink(oob, escape_link)
            escape_art = os.path.join(oob, "leak.txt")
            with open(escape_art, "w", encoding="utf-8") as f:
                f.write("leak")

            # control: artifact directly under session_dir (always allowed)
            ctrl_art = os.path.join(session_dir, "ctrl.txt")
            with open(ctrl_art, "w", encoding="utf-8") as f:
                f.write("ctrl")

            prefs = {
                "backend": "codex",
                "add_dirs": [good_dir, gone_dir, file_dir, oob, escape_link],
            }
            prefs_path = os.path.join(session_dir, "prefs.json")
            with open(prefs_path, "w", encoding="utf-8") as f:
                json.dump(prefs, f)

            client = MagicMock()
            client.state.baseurl = "https://example.test"
            client.state.bot_token = "tok"
            client.send_message = AsyncMock(return_value=True)
            client.send_media = AsyncMock(return_value=True)

            artifacts = [
                ("out.txt", good_art),
                ("x.txt", gone_art),
                ("notdir", file_art),
                ("secret.txt", oob_art),
                ("leak.txt", escape_art),
                ("ctrl.txt", ctrl_art),
            ]

            with mock.patch(
                "wechatbridge.main.get_session_dir", return_value=session_dir
            ), mock.patch(
                "wechatbridge.runner_common.get_session_dir", return_value=session_dir
            ), mock.patch(
                "wechatbridge.main._get_backend", return_value="codex"
            ), mock.patch.object(
                config, "add_dir_roots", [allowed_extra]
            ):
                await send_artifacts_back(
                    client, "user-1", "ctx-token", artifacts
                )

            sent = {c.kwargs["path"] for c in client.send_media.await_args_list}

            # Legitimate add-dir artifact + session control are sent.
            self.assertIn(good_art, sent)
            self.assertIn(ctrl_art, sent)

            # Invalid add-dir roots never become allow roots -> no upload.
            self.assertNotIn(gone_art, sent)
            self.assertNotIn(file_art, sent)
            self.assertNotIn(oob_art, sent)
            self.assertNotIn(escape_art, sent)

            # Exactly the two legitimate artifacts are uploaded; the send API is
            # never called for any deleted/file/oob/symlink-escape target.
            self.assertEqual(len(client.send_media.await_args_list), 2)

            # Skipped (whitelist) artifacts get a short Chinese notice — no abs path.
            self.assertEqual(client.send_message.await_count, 4)
            for call in client.send_message.await_args_list:
                text = call.kwargs["text"]
                self.assertIn("未能发送", text)
                self.assertNotIn(base, text)
                self.assertNotIn(session_dir, text)
                self.assertNotIn(oob, text)


class TestAgyExtractArtifactsUnquote(unittest.TestCase):
    """agy extract_artifacts must URL-decode percent-encoded paths/names."""

    def test_space_and_cjk_percent_encoded(self):
        from wechatbridge.agy import extract_artifacts

        text = (
            "here is [my report.pdf](file:///tmp/scratch/my%20report.pdf) "
            "and [报告.pdf](file:///tmp/scratch/%E6%8A%A5%E5%91%8A.pdf)"
        )
        arts = extract_artifacts(text)
        paths = {p for _, p in arts}
        names = {n for n, _ in arts}
        self.assertIn("/tmp/scratch/my report.pdf", paths)
        self.assertIn("/tmp/scratch/报告.pdf", paths)
        self.assertIn("my report.pdf", names)
        self.assertIn("报告.pdf", names)
        # Encoded forms must not leak into resolved paths
        for p in paths:
            self.assertNotIn("%20", p)
            self.assertNotIn("%E6", p)


class TestSendArtifactsBackAgyAddDirs(unittest.IsolatedAsyncioTestCase):
    """agy must honour validated --add-dir roots at send time (like codex)."""

    async def test_agy_add_dir_artifact_sent(self):
        from wechatbridge.main import send_artifacts_back
        from wechatbridge.config import config

        with tempfile.TemporaryDirectory() as base:
            session_dir = os.path.join(base, "session")
            os.makedirs(session_dir)
            scratch = os.path.join(
                session_dir, ".gemini", "antigravity-cli", "scratch"
            )
            os.makedirs(scratch)

            allowed_extra = os.path.join(base, "allowed_extra")
            os.makedirs(allowed_extra)
            good_dir = os.path.join(allowed_extra, "proj")
            os.makedirs(good_dir)
            good_art = os.path.join(good_dir, "doc.pdf")
            with open(good_art, "w", encoding="utf-8") as f:
                f.write("%PDF-1.4 ok")

            scratch_art = os.path.join(scratch, "local.txt")
            with open(scratch_art, "w", encoding="utf-8") as f:
                f.write("scratch")

            # out-of-bounds must still be blocked
            oob = os.path.join(base, "oob")
            os.makedirs(oob)
            oob_art = os.path.join(oob, "secret.txt")
            with open(oob_art, "w", encoding="utf-8") as f:
                f.write("secret")

            prefs = {"backend": "agy", "add_dirs": [good_dir]}
            with open(
                os.path.join(session_dir, "prefs.json"), "w", encoding="utf-8"
            ) as f:
                json.dump(prefs, f)

            client = MagicMock()
            client.state.baseurl = "https://example.test"
            client.state.bot_token = "tok"
            client.send_message = AsyncMock(return_value=True)
            client.send_media = AsyncMock(return_value=True)

            artifacts = [
                ("doc.pdf", good_art),
                ("local.txt", scratch_art),
                ("secret.txt", oob_art),
            ]

            with mock.patch(
                "wechatbridge.main.get_session_dir", return_value=session_dir
            ), mock.patch(
                "wechatbridge.runner_common.get_session_dir", return_value=session_dir
            ), mock.patch(
                "wechatbridge.main._get_backend", return_value="agy"
            ), mock.patch.object(
                config, "add_dir_roots", [allowed_extra]
            ):
                await send_artifacts_back(
                    client, "user-1", "ctx-token", artifacts
                )

            sent = {c.kwargs["path"] for c in client.send_media.await_args_list}
            self.assertIn(good_art, sent)
            self.assertIn(scratch_art, sent)
            self.assertNotIn(oob_art, sent)
            self.assertEqual(len(client.send_media.await_args_list), 2)


class TestMediaTypeForPath(unittest.TestCase):
    def test_pdf_png_svg(self):
        from wechatbridge.ilink import media_type_for_path, MEDIA_IMAGE, MEDIA_FILE

        self.assertEqual(media_type_for_path("/tmp/a.pdf"), MEDIA_FILE)
        self.assertEqual(media_type_for_path("/tmp/a.docx"), MEDIA_FILE)
        self.assertEqual(media_type_for_path("/tmp/a.xlsx"), MEDIA_FILE)
        self.assertEqual(media_type_for_path("/tmp/a.txt"), MEDIA_FILE)
        self.assertEqual(media_type_for_path("/tmp/a.zip"), MEDIA_FILE)
        self.assertEqual(media_type_for_path("/tmp/a.png"), MEDIA_IMAGE)
        self.assertEqual(media_type_for_path("/tmp/a.jpg"), MEDIA_IMAGE)
        self.assertEqual(media_type_for_path("/tmp/a.jpeg"), MEDIA_IMAGE)
        self.assertEqual(media_type_for_path("/tmp/a.gif"), MEDIA_IMAGE)
        self.assertEqual(media_type_for_path("/tmp/a.webp"), MEDIA_IMAGE)
        self.assertEqual(media_type_for_path("/tmp/a.svg"), MEDIA_FILE)
        self.assertEqual(media_type_for_path("/tmp/a.heic"), MEDIA_FILE)
        self.assertEqual(media_type_for_path("/tmp/a.bin"), MEDIA_FILE)


class TestArtifactSendFailureNotice(unittest.TestCase):
    def test_helper_no_absolute_path(self):
        from wechatbridge.runner_common import format_artifact_send_failure_notice

        art_path = "/root/.local/share/wechatbridge/default/sessions/u1/x.pdf"
        for reason in ("skipped", "not_found", "send_failed", "error"):
            text = format_artifact_send_failure_notice("x.pdf", reason)
            self.assertNotIn(art_path, text)
            self.assertNotIn("/root/", text)
            self.assertIn("x.pdf", text)
            self.assertIn("未能发送", text)

    def test_send_failed_notifies_user(self):
        from wechatbridge.main import send_artifacts_back

        async def _run():
            with tempfile.TemporaryDirectory() as td:
                scratch = os.path.join(td, ".gemini", "antigravity-cli", "scratch")
                os.makedirs(scratch)
                art = os.path.join(scratch, "report.pdf")
                with open(art, "w", encoding="utf-8") as f:
                    f.write("pdf")

                client = MagicMock()
                client.state.baseurl = "https://example.test"
                client.state.bot_token = "tok"
                client.send_message = AsyncMock(return_value=True)
                client.send_media = AsyncMock(return_value=False)  # send fails

                with mock.patch(
                    "wechatbridge.main.get_session_dir", return_value=td
                ), mock.patch(
                    "wechatbridge.main._get_backend", return_value="agy"
                ):
                    await send_artifacts_back(
                        client, "user-1", "ctx-token", [("report.pdf", art)]
                    )

                client.send_media.assert_awaited()
                client.send_message.assert_awaited()
                text = client.send_message.await_args.kwargs["text"]
                self.assertIn("report.pdf", text)
                self.assertIn("未能发送", text)
                self.assertNotIn(art, text)
                self.assertNotIn(td, text)

        asyncio.run(_run())

    def test_not_found_notifies_user(self):
        from wechatbridge.main import send_artifacts_back

        async def _run():
            with tempfile.TemporaryDirectory() as td:
                scratch = os.path.join(td, ".gemini", "antigravity-cli", "scratch")
                os.makedirs(scratch)
                missing = os.path.join(scratch, "gone.pdf")

                client = MagicMock()
                client.state.baseurl = "https://example.test"
                client.state.bot_token = "tok"
                client.send_message = AsyncMock(return_value=True)
                client.send_media = AsyncMock(return_value=True)

                with mock.patch(
                    "wechatbridge.main.get_session_dir", return_value=td
                ), mock.patch(
                    "wechatbridge.main._get_backend", return_value="agy"
                ):
                    await send_artifacts_back(
                        client, "user-1", "ctx-token", [("gone.pdf", missing)]
                    )

                client.send_media.assert_not_awaited()
                client.send_message.assert_awaited()
                text = client.send_message.await_args.kwargs["text"]
                self.assertIn("gone.pdf", text)
                self.assertIn("未能发送", text)
                self.assertNotIn(missing, text)
                self.assertNotIn(td, text)

        asyncio.run(_run())


class TestGrokRelativePathArtifacts(unittest.TestCase):
    """grok relative file_path must join session_dir then abspath (like codex)."""

    def test_relative_path_resolved(self):
        from wechatbridge.grok import _extract_grok_artifacts
        import urllib.parse

        with tempfile.TemporaryDirectory() as session_dir:
            # Create the relative file under session_dir
            rel_name = "notes/out.txt"
            abs_file = os.path.join(session_dir, "notes", "out.txt")
            os.makedirs(os.path.dirname(abs_file))
            with open(abs_file, "w", encoding="utf-8") as f:
                f.write("hello")

            # Fake grok chat_history.jsonl layout
            cwd_encoded = urllib.parse.quote(session_dir, safe="")
            session_id = "sess-rel-1"
            hist_dir = os.path.join(
                session_dir, ".grok", "sessions", cwd_encoded, session_id
            )
            os.makedirs(hist_dir)
            hist = os.path.join(hist_dir, "chat_history.jsonl")
            line = {
                "type": "assistant",
                "tool_calls": [
                    {
                        "name": "write",
                        "arguments": json.dumps({"file_path": rel_name}),
                    }
                ],
            }
            with open(hist, "w", encoding="utf-8") as f:
                f.write(json.dumps(line) + "\n")

            arts = _extract_grok_artifacts(session_dir, session_id, since=0.0)
            self.assertEqual(len(arts), 1)
            name, path = arts[0]
            self.assertEqual(name, "out.txt")
            self.assertEqual(path, os.path.abspath(abs_file))
            self.assertTrue(os.path.isabs(path))

    def test_search_replace_path_key(self):
        from wechatbridge.grok import _extract_grok_artifacts
        import urllib.parse

        with tempfile.TemporaryDirectory() as session_dir:
            abs_file = os.path.join(session_dir, "report.docx")
            with open(abs_file, "w", encoding="utf-8") as f:
                f.write("doc")
            session_id = "sess-sr-1"
            hist_dir = os.path.join(
                session_dir,
                ".grok",
                "sessions",
                urllib.parse.quote(session_dir, safe=""),
                session_id,
            )
            os.makedirs(hist_dir)
            line = {
                "type": "assistant",
                "tool_calls": [
                    {
                        "name": "search_replace",
                        "arguments": {"path": "report.docx"},
                    }
                ],
            }
            with open(os.path.join(hist_dir, "chat_history.jsonl"), "w", encoding="utf-8") as f:
                f.write(json.dumps(line) + "\n")
            arts = _extract_grok_artifacts(session_dir, session_id, since=0.0)
            self.assertEqual(arts, [("report.docx", os.path.abspath(abs_file))])


class TestGrokSessionScanArtifacts(unittest.TestCase):
    def test_scan_picks_new_pdf_skips_bundled(self):
        from wechatbridge.grok import _scan_grok_session_artifacts, _merge_grok_artifacts

        with tempfile.TemporaryDirectory() as session_dir:
            pdf = os.path.join(session_dir, "out.pdf")
            with open(pdf, "wb") as f:
                f.write(b"%PDF-1.4")
            bundled_dir = os.path.join(session_dir, ".grok", "bundled", "skills", "pdf")
            os.makedirs(bundled_dir)
            bundled = os.path.join(bundled_dir, "form.pdf")
            with open(bundled, "wb") as f:
                f.write(b"%PDF-1.4")
            old = os.path.join(session_dir, "old.docx")
            with open(old, "wb") as f:
                f.write(b"PK")
            os.utime(old, (1_000_000, 1_000_000))
            arts = _scan_grok_session_artifacts(session_dir, since=time.time())
            paths = {p for _, p in arts}
            self.assertIn(os.path.realpath(pdf), paths)
            self.assertNotIn(os.path.realpath(bundled), paths)
            self.assertNotIn(os.path.realpath(old), paths)

    def test_merge_dedupes_by_realpath(self):
        from wechatbridge.grok import _merge_grok_artifacts

        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "a.pdf")
            with open(p, "wb") as f:
                f.write(b"x")
            merged = _merge_grok_artifacts(
                [("a.pdf", p)],
                [("a.pdf", os.path.realpath(p))],
            )
            self.assertEqual(merged, [("a.pdf", p)])

    def test_scan_skips_inbound_images_and_files_dirs_beyond_200_files(self):
        from wechatbridge.grok import _scan_grok_session_artifacts

        with tempfile.TemporaryDirectory() as session_dir:
            images_dir = os.path.join(session_dir, "images")
            files_dir = os.path.join(session_dir, "files")
            os.makedirs(images_dir)
            os.makedirs(files_dir)
            for i in range(250):
                with open(os.path.join(images_dir, f"in_{i:03d}.png"), "wb") as f:
                    f.write(b"\x89PNG\r\n")
            for i in range(10):
                with open(os.path.join(files_dir, f"in_{i:02d}.txt"), "wb") as f:
                    f.write(b"x")
            out_pdf = os.path.join(session_dir, "report.pdf")
            with open(out_pdf, "wb") as f:
                f.write(b"%PDF-1.4")

            arts = _scan_grok_session_artifacts(session_dir, since=time.time() - 10)
            paths = {p for _, p in arts}
            self.assertIn(os.path.realpath(out_pdf), paths)
            self.assertFalse(any(os.path.realpath(images_dir) in p for p in paths))
            self.assertFalse(any(os.path.realpath(files_dir) in p for p in paths))

    def test_scan_abort_dir_limit_returns_empty_and_warns(self):
        """POSIX fd-anchored walk: >200 dirs -> [] + WARNING (kind/limit/count)."""
        from wechatbridge.grok import _scan_grok_session_artifacts

        with tempfile.TemporaryDirectory() as session_dir:
            for i in range(201):
                os.makedirs(os.path.join(session_dir, f"d_{i:03d}"))
            with self.assertLogs("grok_runner", level="WARNING") as cm:
                arts = _scan_grok_session_artifacts(session_dir, since=time.time())
            self.assertEqual(arts, [], "dir-limit abort must return []")
            self.assertIn("directory-count", cm.output[0])
            self.assertIn("limit=200", cm.output[0])
            self.assertIn("observed=201", cm.output[0])

    def test_scan_abort_file_limit_returns_empty_and_warns(self):
        """POSIX fd-anchored walk: >2000 files -> [] + WARNING; no file names."""
        from wechatbridge.grok import _scan_grok_session_artifacts

        with tempfile.TemporaryDirectory() as session_dir:
            for i in range(2001):
                with open(os.path.join(session_dir, f"f_{i:04d}.txt"), "wb") as f:
                    f.write(b"x")
            with self.assertLogs("grok_runner", level="WARNING") as cm:
                arts = _scan_grok_session_artifacts(session_dir, since=time.time())
            self.assertEqual(arts, [], "file-limit abort must return []")
            self.assertIn("file-count", cm.output[0])
            self.assertIn("limit=2000", cm.output[0])
            self.assertIn("observed=2001", cm.output[0])
            self.assertNotIn("f_2000.txt", cm.output[0], "file names must not leak into the log")

    def test_scan_abort_scan_time_returns_empty_and_warns(self):
        """POSIX fd-anchored walk: scan over 2s -> [] + WARNING (stubbed clock)."""
        from wechatbridge import grok as grok_mod
        from wechatbridge.grok import _scan_grok_session_artifacts

        with tempfile.TemporaryDirectory() as session_dir:
            os.makedirs(os.path.join(session_dir, "sub"))
            fake_time = mock.Mock(wraps=time)
            # t_start=1010.0, first per-dir check at 1020.0 -> elapsed 10s > 2s.
            state = {"t": 1000.0}

            def fake_monotonic():
                state["t"] += 10.0
                return state["t"]

            fake_time.monotonic.side_effect = fake_monotonic
            with mock.patch.object(grok_mod, "time", fake_time):
                with self.assertLogs("grok_runner", level="WARNING") as cm:
                    arts = _scan_grok_session_artifacts(session_dir, since=time.time())
            self.assertEqual(arts, [], "scan-time abort must return []")
            self.assertIn("scan-time", cm.output[0])
            self.assertIn("limit=2.0", cm.output[0])
            self.assertIn("observed=10.0", cm.output[0])

    def test_scan_abort_nonposix_walk_returns_empty_and_warns(self):
        """Non-POSIX os.walk fallback: >200 dirs -> [] + WARNING (same contract)."""
        from wechatbridge.grok import _scan_grok_session_artifacts

        with tempfile.TemporaryDirectory() as session_dir:
            for i in range(201):
                os.makedirs(os.path.join(session_dir, f"d_{i:03d}"))
            # Force the path-walk fallback even on Linux.
            with mock.patch.object(os, "supports_dir_fd", frozenset()):
                with self.assertLogs("grok_runner", level="WARNING") as cm:
                    arts = _scan_grok_session_artifacts(session_dir, since=time.time())
            self.assertEqual(arts, [], "walk-branch abort must return []")
            self.assertIn("directory-count", cm.output[0])
            self.assertIn("limit=200", cm.output[0])

    def test_scan_within_limits_no_warning(self):
        """Normal in-budget scan collects artifacts and stays silent."""
        from wechatbridge.grok import _scan_grok_session_artifacts

        with tempfile.TemporaryDirectory() as session_dir:
            pdf = os.path.join(session_dir, "out.pdf")
            with open(pdf, "wb") as f:
                f.write(b"%PDF-1.4")
            with self.assertNoLogs("grok_runner", level="WARNING"):
                arts = _scan_grok_session_artifacts(session_dir, since=time.time())
            self.assertEqual([p for _, p in arts], [os.path.realpath(pdf)])


class TestGrokAuthPassthrough(unittest.TestCase):
    def test_apply_reinjects_xai_key(self):
        from wechatbridge.grok import _apply_grok_runtime_env, _grok_has_credentials
        from wechatbridge.runner_common import sanitize_env

        with tempfile.TemporaryDirectory() as td:
            with mock.patch.dict(os.environ, {"XAI_API_KEY": "secret-xai"}, clear=False):
                env = sanitize_env(td)
                self.assertNotIn("XAI_API_KEY", env)
                env = _apply_grok_runtime_env(env)
                self.assertEqual(env["XAI_API_KEY"], "secret-xai")
                self.assertTrue(_grok_has_credentials())

    def test_has_credentials_false_without_auth_or_key(self):
        from wechatbridge.grok import _grok_has_credentials

        with mock.patch("wechatbridge.grok._host_grok_dir", return_value="/no/such/grok-home"):
            with mock.patch.dict(os.environ, {"XAI_API_KEY": ""}, clear=False):
                os.environ.pop("XAI_API_KEY", None)
                self.assertFalse(_grok_has_credentials())


class TestILinkDeliveryAccepted(unittest.TestCase):
    def test_predicate(self):
        from wechatbridge.ilink import ilink_delivery_accepted

        self.assertTrue(ilink_delivery_accepted(0, ""))
        self.assertTrue(ilink_delivery_accepted(0, None))
        self.assertTrue(ilink_delivery_accepted(-1, "7487118974343175304"))
        self.assertTrue(ilink_delivery_accepted(1, "abc"))
        self.assertTrue(ilink_delivery_accepted(-1, 42))  # non-empty non-str id
        self.assertFalse(ilink_delivery_accepted(-1, ""))
        self.assertFalse(ilink_delivery_accepted(-1, "   "))
        self.assertFalse(ilink_delivery_accepted(1, None))
        self.assertFalse(ilink_delivery_accepted(1, 0))


class TestILinkPostSendmessageRetry(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from wechatbridge.ilink import ILinkClient

        self.client = ILinkClient()

    async def asyncTearDown(self):
        await self.client.http_client.aclose()

    def _resp(self, payload):
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock()
        mock_resp.json.return_value = payload
        return mock_resp

    async def test_ret_minus_one_with_message_id_is_success(self):
        self.client.http_client.post = AsyncMock(
            return_value=self._resp({"ret": -1, "message_id": "mid-ok-1"})
        )

        result = await self.client._post_sendmessage_with_retry(
            url="https://example.test/send",
            headers={},
            body={},
            to_user_id="u1",
            max_attempts=1,
        )
        self.assertIs(SendResult.OK, result)
        self.assertTrue(send_succeeded(result))
        self.client.http_client.post.assert_awaited_once()

    async def test_ret_nonzero_without_message_id_fails_fast(self):
        self.client.http_client.post = AsyncMock(
            return_value=self._resp({"ret": -1, "message_id": ""})
        )

        with mock.patch("wechatbridge.ilink.asyncio.sleep", new_callable=AsyncMock):
            result = await self.client._post_sendmessage_with_retry(
                url="https://example.test/send",
                headers={},
                body={},
                to_user_id="u1",
                max_attempts=2,
            )
        self.assertIs(SendResult.FAILED, result)
        self.assertFalse(send_succeeded(result))
        self.assertEqual(self.client.http_client.post.await_count, 2)

    async def test_ret_zero_succeeds(self):
        self.client.http_client.post = AsyncMock(
            return_value=self._resp({"ret": 0, "message_id": "m0"})
        )
        result = await self.client._post_sendmessage_with_retry(
            url="https://example.test/send",
            headers={},
            body={},
            to_user_id="u1",
            max_attempts=1,
        )
        self.assertIs(SendResult.OK, result)

    async def test_ret_minus_two_context_token_invalid_no_retry(self):
        """ret=-2: token 失效判定，禁止用同一 token 白重试。"""
        self.client.http_client.post = AsyncMock(
            return_value=self._resp(
                {"ret": -2, "message_id": "", "errmsg": "prepare failed"}
            )
        )

        with mock.patch("wechatbridge.ilink.asyncio.sleep", new_callable=AsyncMock) as slp:
            result = await self.client._post_sendmessage_with_retry(
                url="https://example.test/send",
                headers={},
                body={},
                to_user_id="u1",
                max_attempts=5,
            )
        self.assertIs(SendResult.TOKEN_INVALID, result)
        self.assertFalse(send_succeeded(result))
        self.assertEqual(self.client.http_client.post.await_count, 1)
        slp.assert_not_awaited()


class TestInboundStreamCapLogic(unittest.TestCase):
    def test_content_length_and_stream_abort_rules(self):
        max_in = 100

        def reject_cl(declared: int | None) -> bool:
            return declared is not None and declared > max_in

        def reject_buf(buf_len: int, piece_len: int) -> bool:
            return buf_len + piece_len > max_in

        self.assertTrue(reject_cl(101))
        self.assertFalse(reject_cl(100))
        self.assertFalse(reject_cl(None))
        self.assertTrue(reject_buf(90, 20))
        self.assertFalse(reject_buf(90, 10))


class TestSensitiveEnv(unittest.TestCase):
    def test_strips_api_keys_keeps_harmless(self):
        from wechatbridge.runner_common import _is_sensitive_env_name, sanitize_env

        self.assertTrue(_is_sensitive_env_name("XAI_API_KEY"))
        self.assertTrue(_is_sensitive_env_name("OPENAI_API_KEY"))
        self.assertTrue(_is_sensitive_env_name("BOT_TOKEN"))
        self.assertFalse(_is_sensitive_env_name("HOME"))
        self.assertFalse(_is_sensitive_env_name("PATH"))
        self.assertFalse(_is_sensitive_env_name("LANG"))

        with tempfile.TemporaryDirectory() as td:
            with mock.patch.dict(
                os.environ,
                {
                    "PATH": "/usr/bin",
                    "XAI_API_KEY": "secret",
                    "LANG": "C",
                    "HOME": "/tmp/other",
                },
                clear=False,
            ):
                env = sanitize_env(td)
            self.assertEqual(env["HOME"], td)
            self.assertNotIn("XAI_API_KEY", env)
            self.assertIn("LANG", env)
            self.assertEqual(env["LANG"], "C")


class TestClearInitializedIfNoHistory(unittest.TestCase):
    def test_codex_empty_history_clears_flag_and_thread_id_without_grok(self):
        """Regression: codex branch must only clear codex artifacts.

        When codex history (``.codex/sessions``) is empty, the codex branch
        once wrongly also deleted the grok flag, set ``cleared['grok']``, and
        logged a misleading message. The fix keeps the codex branch scoped
        to ``.initialized.codex`` and ``.codex_thread_id`` only.
        """
        from wechatbridge.runner_common import _clear_initialized_if_no_history

        with tempfile.TemporaryDirectory() as user_dir:
            # `.codex/sessions` 存在但不含任何文件（空历史）
            sessions = os.path.join(user_dir, ".codex", "sessions")
            os.makedirs(sessions)
            # 待清理的两个 codex 文件
            codex_flag = os.path.join(user_dir, ".initialized.codex")
            codex_tid = os.path.join(user_dir, ".codex_thread_id")
            with open(codex_flag, "w", encoding="utf-8") as f:
                f.write("")
            with open(codex_tid, "w", encoding="utf-8") as f:
                f.write("stale-tid")

            cleared = _clear_initialized_if_no_history(user_dir)

            # 两个文件都被删除
            self.assertFalse(os.path.exists(codex_flag), ".initialized.codex must be removed")
            self.assertFalse(os.path.exists(codex_tid), ".codex_thread_id must be removed")
            # 返回值标记 codex 被清理
            self.assertTrue(cleared.get("codex"), "cleared should contain codex=True")
            # 不得误标记 grok（回归点）
            self.assertNotIn("grok", cleared, "codex branch must not flag grok")

    def test_grok_branch_independent_of_codex(self):
        """grok branch should clear only its own flag when grok history is empty.

        Sanity check that the two branches are independent: a cleared codex
        flag must not bleed into the grok result and vice versa.
        """
        from wechatbridge.runner_common import _clear_initialized_if_no_history

        with tempfile.TemporaryDirectory() as user_dir:
            grok_flag = os.path.join(user_dir, ".initialized.grok")
            with open(grok_flag, "w", encoding="utf-8") as f:
                f.write("")

            cleared = _clear_initialized_if_no_history(user_dir)

            self.assertFalse(os.path.exists(grok_flag))
            self.assertTrue(cleared.get("grok"))
            self.assertNotIn("codex", cleared)

    def test_dsh_branch_clears_flag_when_no_history(self):
        from wechatbridge.runner_common import _clear_initialized_if_no_history

        with tempfile.TemporaryDirectory() as user_dir:
            dsh_flag = os.path.join(user_dir, ".initialized.dsh")
            with open(dsh_flag, "w", encoding="utf-8") as f:
                f.write("")

            cleared = _clear_initialized_if_no_history(user_dir)

            self.assertFalse(os.path.exists(dsh_flag))
            self.assertTrue(cleared.get("dsh"))
            self.assertNotIn("grok", cleared)
            self.assertNotIn("codex", cleared)
            self.assertNotIn("agy", cleared)


class TestHostDshSessionCleanup(unittest.TestCase):
    """Machine-wide $DSH_HOME/sessions/ cleanup during session data pruning."""

    def test_expired_dsh_sessions_removed_and_fresh_kept(self):
        from wechatbridge.runner_common import clean_session_data
        from wechatbridge.config import config

        with tempfile.TemporaryDirectory() as td:
            host_dsh = os.path.join(td, "dsh-home")
            sessions_root = os.path.join(host_dsh, "sessions")

            # 1. Expired session under cwd1 (mtime = 40 days ago)
            old_session = os.path.join(sessions_root, "cwd1", "session-old")
            os.makedirs(old_session, exist_ok=True)
            old_file = os.path.join(old_session, "chat.jsonl")
            with open(old_file, "w", encoding="utf-8") as f:
                f.write('{"role": "user"}\n')
            old_mtime = time.time() - 40 * 86400
            os.utime(old_file, (old_mtime, old_mtime))
            os.utime(old_session, (old_mtime, old_mtime))

            # 2. Fresh session under cwd1 (mtime = now)
            fresh_session = os.path.join(sessions_root, "cwd1", "session-fresh")
            os.makedirs(fresh_session, exist_ok=True)
            fresh_file = os.path.join(fresh_session, "chat.jsonl")
            with open(fresh_file, "w", encoding="utf-8") as f:
                f.write('{"role": "user"}\n')

            # 3. Expired session under cwd2 (will become empty and cwd2 rmdir'd)
            old_session2 = os.path.join(sessions_root, "cwd2", "session-old2")
            os.makedirs(old_session2, exist_ok=True)
            old_file2 = os.path.join(old_session2, "chat.jsonl")
            with open(old_file2, "w", encoding="utf-8") as f:
                f.write('{"role": "user"}\n')
            os.utime(old_file2, (old_mtime, old_mtime))
            os.utime(old_session2, (old_mtime, old_mtime))

            session_base = os.path.join(td, "user_sessions")
            os.makedirs(session_base, exist_ok=True)

            with mock.patch.object(config, "dsh_home", host_dsh), \
                 mock.patch.object(config, "session_base_dir", session_base), \
                 mock.patch.object(config, "history_retention_days", 30):
                removed = clean_session_data()

            self.assertGreaterEqual(removed, 2)
            # Expired sessions removed
            self.assertFalse(os.path.exists(old_session), "old session-old should be removed")
            self.assertFalse(os.path.exists(old_session2), "old session-old2 should be removed")
            # Fresh session preserved
            self.assertTrue(os.path.exists(fresh_session), "fresh session should be preserved")
            self.assertTrue(os.path.exists(fresh_file), "fresh file should be preserved")
            # Empty bucket cwd2 should be pruned
            self.assertFalse(os.path.exists(os.path.join(sessions_root, "cwd2")), "empty cwd2 bucket should be pruned")
            # cwd1 still exists because it has fresh_session
            self.assertTrue(os.path.exists(os.path.join(sessions_root, "cwd1")), "cwd1 bucket should still exist")

    def test_implicit_dsh_home_skips_cleanup(self):
        from wechatbridge.runner_common import clean_session_data
        from wechatbridge.config import config

        with tempfile.TemporaryDirectory() as td:
            host_dsh = os.path.join(td, ".dsh")
            sessions_root = os.path.join(host_dsh, "sessions")

            # Expired session under host ~/.dsh/sessions
            old_session = os.path.join(sessions_root, "cwd1", "session-old")
            os.makedirs(old_session, exist_ok=True)
            old_file = os.path.join(old_session, "chat.jsonl")
            with open(old_file, "w", encoding="utf-8") as f:
                f.write('{"role": "user"}\n')
            old_mtime = time.time() - 40 * 86400
            os.utime(old_file, (old_mtime, old_mtime))
            os.utime(old_session, (old_mtime, old_mtime))

            session_base = os.path.join(td, "user_sessions")
            os.makedirs(session_base, exist_ok=True)

            with mock.patch.object(config, "dsh_home", ""), \
                 mock.patch.dict(os.environ, {"WECHATBRIDGE_HOST_HOME": td}, clear=False), \
                 mock.patch.object(config, "session_base_dir", session_base), \
                 mock.patch.object(config, "history_retention_days", 30):
                removed = clean_session_data()

            self.assertEqual(removed, 0)
            self.assertTrue(
                os.path.exists(old_session),
                "implicit host ~/.dsh session must NOT be removed",
            )

    def test_whitespace_dsh_home_not_explicit_and_skips_cleanup(self):
        from wechatbridge.runner_common import clean_session_data
        from wechatbridge.config import config, host_dsh_home, is_dsh_home_explicit

        with tempfile.TemporaryDirectory() as td:
            host_dsh = os.path.join(td, ".dsh")
            sessions_root = os.path.join(host_dsh, "sessions")

            old_session = os.path.join(sessions_root, "cwd1", "session-old")
            os.makedirs(old_session, exist_ok=True)
            old_file = os.path.join(old_session, "chat.jsonl")
            with open(old_file, "w", encoding="utf-8") as f:
                f.write('{"role": "user"}\n')
            old_mtime = time.time() - 40 * 86400
            os.utime(old_file, (old_mtime, old_mtime))
            os.utime(old_session, (old_mtime, old_mtime))

            session_base = os.path.join(td, "user_sessions")
            os.makedirs(session_base, exist_ok=True)

            with mock.patch.object(config, "dsh_home", "   "), \
                 mock.patch.dict(os.environ, {"WECHATBRIDGE_HOST_HOME": td}, clear=False), \
                 mock.patch.object(config, "session_base_dir", session_base), \
                 mock.patch.object(config, "history_retention_days", 30):
                self.assertFalse(is_dsh_home_explicit())
                self.assertEqual(host_dsh_home(), host_dsh)
                removed = clean_session_data()

            self.assertEqual(removed, 0)
            self.assertTrue(os.path.exists(old_session), "whitespace dsh_home must NOT remove host sessions")

    def test_relative_dsh_home_normalized_to_abspath_and_cleaned(self):
        from wechatbridge.runner_common import clean_session_data
        from wechatbridge.config import config, host_dsh_home, is_dsh_home_explicit

        with tempfile.TemporaryDirectory() as td:
            rel_dir = os.path.join(".", "relative_dsh_home_test")
            abs_dir = os.path.abspath(rel_dir)
            sessions_root = os.path.join(abs_dir, "sessions")
            self.addCleanup(lambda: shutil.rmtree(abs_dir, ignore_errors=True))

            old_session = os.path.join(sessions_root, "cwd1", "session-old")
            os.makedirs(old_session, exist_ok=True)
            old_file = os.path.join(old_session, "chat.jsonl")
            with open(old_file, "w", encoding="utf-8") as f:
                f.write('{"role": "user"}\n')
            old_mtime = time.time() - 40 * 86400
            os.utime(old_file, (old_mtime, old_mtime))
            os.utime(old_session, (old_mtime, old_mtime))

            session_base = os.path.join(td, "user_sessions")
            os.makedirs(session_base, exist_ok=True)

            with mock.patch.object(config, "dsh_home", rel_dir), \
                 mock.patch.object(config, "session_base_dir", session_base), \
                 mock.patch.object(config, "history_retention_days", 30):
                self.assertTrue(is_dsh_home_explicit())
                self.assertEqual(host_dsh_home(), abs_dir)
                removed = clean_session_data()

            self.assertGreaterEqual(removed, 1)
            self.assertFalse(os.path.exists(old_session), "relative dsh_home session must be cleaned via abspath")

    def test_absolute_dsh_home_behavior_unchanged(self):
        from wechatbridge.config import config, host_dsh_home, is_dsh_home_explicit
        with mock.patch.object(config, "dsh_home", "/abs/path/to/dsh"):
            self.assertTrue(is_dsh_home_explicit())
            self.assertEqual(host_dsh_home(), "/abs/path/to/dsh")



class TestCleanCodexSessionsOSError(unittest.TestCase):
    """Regression: a single unreadable directory must not abort the whole codex
    session cleanup. year/month/day os.listdir OSErrors are caught and the loop
    continues to the next bucket."""

    def test_unreadable_month_dir_does_not_abort(self):
        from wechatbridge.runner_common import _clean_codex_sessions

        with tempfile.TemporaryDirectory() as root:
            sessions = os.path.join(root, "sessions")
            # 2025/01/05 有一个过期 rollout（应被删除）
            day_ok = os.path.join(sessions, "2025", "01", "05")
            os.makedirs(day_ok)
            old = os.path.join(day_ok, "rollout-2025-01-05T00-00-00-old.jsonl")
            with open(old, "w", encoding="utf-8") as f:
                f.write("x")
            old_mtime = time.time() - 100 * 86400
            os.utime(old, (old_mtime, old_mtime))
            # 2025/02 是一个不可读（listdir 抛 OSError）的月目录
            bad_month = os.path.join(sessions, "2025", "02")
            os.makedirs(bad_month)

            cutoff = time.time() - 30 * 86400
            real_listdir = os.listdir

            def fake_listdir(path, *a, **k):
                p = str(path).rstrip(os.sep)
                if p == bad_month:
                    raise OSError("permission denied")
                return real_listdir(path, *a, **k)

            with mock.patch(
                "wechatbridge.runner_common.os.listdir", side_effect=fake_listdir
            ):
                removed = _clean_codex_sessions(sessions, cutoff)

            # 过期 rollout 被删除，且不可读月目录没有令整个清理中断/抛异常
            self.assertGreaterEqual(removed, 1)
            self.assertFalse(os.path.exists(old), "old rollout should be removed")
            # 不可读目录本身仍在（我们没有权限删除它，只是跳过）
            self.assertTrue(os.path.isdir(bad_month))

    def test_unreadable_day_dir_does_not_abort(self):
        from wechatbridge.runner_common import _clean_codex_sessions

        with tempfile.TemporaryDirectory() as root:
            sessions = os.path.join(root, "sessions")
            # 2025/01/05 有一个过期 rollout（应被删除）
            day_ok = os.path.join(sessions, "2025", "01", "05")
            os.makedirs(day_ok)
            old_ok = os.path.join(day_ok, "rollout-2025-01-05T00-00-00-old.jsonl")
            with open(old_ok, "w", encoding="utf-8") as f:
                f.write("x")
            old_mtime = time.time() - 100 * 86400
            os.utime(old_ok, (old_mtime, old_mtime))
            # 2025/01/06 是一个不可读（day 层 listdir 抛 OSError）的日目录
            bad_day = os.path.join(sessions, "2025", "01", "06")
            os.makedirs(bad_day)
            # 2025/01/07 是另一个 day，过期 rollout 仍应被清理（证明单个
            # 不可读 day 不会中断整轮清理）
            day_other = os.path.join(sessions, "2025", "01", "07")
            os.makedirs(day_other)
            old_other = os.path.join(day_other, "rollout-2025-01-07T00-00-00-old.jsonl")
            with open(old_other, "w", encoding="utf-8") as f:
                f.write("x")
            os.utime(old_other, (old_mtime, old_mtime))

            cutoff = time.time() - 30 * 86400
            real_listdir = os.listdir

            def fake_listdir(path, *a, **k):
                p = str(path).rstrip(os.sep)
                if p == bad_day:
                    raise OSError("permission denied")
                return real_listdir(path, *a, **k)

            with mock.patch(
                "wechatbridge.runner_common.os.listdir", side_effect=fake_listdir
            ):
                removed = _clean_codex_sessions(sessions, cutoff)

            # 两个可读 day 的过期 rollout 均被删除；不可读 day 没有令整轮
            # 清理中断或抛异常
            self.assertGreaterEqual(removed, 2)
            self.assertFalse(os.path.exists(old_ok), "old rollout (05) should be removed")
            self.assertFalse(os.path.exists(old_other), "old rollout (07) should be removed")
            # 不可读 day 目录本身仍在（只是跳过，没权限删除）
            self.assertTrue(os.path.isdir(bad_day))


class TestSerialEntryContract(unittest.IsolatedAsyncioTestCase):
    """生产链路契约：单用户桥的所有消息必须经同一串行入口进入
    process_message，绝不并发执行。

    不触网、不依赖真实 Codex。process_message 被 mock 以控制阻塞。
    """

    def setUp(self):
        from wechatbridge import main as main_mod
        self.main = main_mod
        # 每个 IsolatedAsyncioTestCase 是独立事件循环，而 _inbox_arrived 是
        # 模块级 Event：必须先重置，否则 worker 会在旧循环的 Event 上等待。
        self._orig_inbox = list(main_mod._inbox)
        self._orig_arrived = main_mod._inbox_arrived
        main_mod._inbox.clear()
        main_mod._inbox_arrived = None
        self.addCleanup(self._restore_inbox)

    def _restore_inbox(self):
        self.main._inbox.clear()
        self.main._inbox.extend(self._orig_inbox)
        self.main._inbox_arrived = self._orig_arrived

    def _client(self):
        client = MagicMock()
        client.state = MagicMock()
        client.state.baseurl = "https://example.test"
        client.state.bot_token = "tok"
        return client

    def _msg(self, kind=None):
        m = {"from_user_id": "alice", "context_token": "ctx-serial"}
        if kind:
            m["_kind"] = kind
        return m

    async def _pump_until(self, predicate, tries=100):
        for _ in range(tries):
            if predicate():
                return
            await asyncio.sleep(0)

    async def test_two_messages_never_run_concurrently(self):
        """两条消息：第一条阻塞期间，第二条必须排队等待。"""
        released = asyncio.Event()
        started, ended = [], []
        concurrent = []

        async def _pm(client, msg):
            started.append(1)
            concurrent.append(len(started) - len(ended))
            await released.wait()
            ended.append(1)

        client = self._client()
        with mock.patch.object(self.main, "process_message", new=_pm):
            worker = asyncio.create_task(
                self.main._serial_worker(client)
            )
            t1 = asyncio.create_task(
                self.main._enqueue_and_wait(client, self._msg())
            )
            t2 = asyncio.create_task(
                self.main._enqueue_and_wait(client, self._msg())
            )
            await self._pump_until(lambda: len(started) >= 1)
            # 仅第一条进入 process_message；第二条被串行入口阻塞
            self.assertEqual(started, [1])
            self.assertEqual(ended, [])
            released.set()
            await asyncio.gather(t1, t2, return_exceptions=True)
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
        # 第二条在第一个释放后才开始并结束
        self.assertEqual(started, [1, 1])
        self.assertEqual(ended, [1, 1])
        self.assertEqual(concurrent, [1, 1], "process_message 不得并发进入")

    async def test_clear_queues_behind_run(self):
        """run 进行中发 /clear，clear 必须排队，不能在 run 完成前
        删除/改写 codex thread 状态；最终 clear 生效。"""
        from wechatbridge.codex import (
            handle_codex_slash_command, _write_codex_thread_id,
        )
        from wechatbridge.runner_common import (
            ensure_session_dir, mark_initialized,
        )

        base = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(base, ignore_errors=True))
        with mock.patch.object(self.main.config, "session_base_dir", base):
            sd = ensure_session_dir()
            _write_codex_thread_id(sd, "tid-lock-clear")
            mark_initialized(sd, backend="codex")
            tid_path = os.path.join(sd, ".codex_thread_id")

            run_release = asyncio.Event()
            order = []

            async def _pm(client, msg):
                if msg.get("_kind") == "clear":
                    order.append("clear")
                    # 真正的 /clear 会删除 codex thread 状态
                    await handle_codex_slash_command("/clear")
                else:
                    order.append("run_start")
                    await run_release.wait()
                    order.append("run_end")

            client = self._client()
            msg_run = self._msg(kind="run")
            msg_clear = self._msg(kind="clear")
            with mock.patch.object(self.main, "process_message", new=_pm):
                worker = asyncio.create_task(
                    self.main._serial_worker(client)
                )
                t_run = asyncio.create_task(
                    self.main._enqueue_and_wait(client, msg_run)
                )
                t_clear = asyncio.create_task(
                    self.main._enqueue_and_wait(client, msg_clear)
                )
                await self._pump_until(lambda: "run_start" in order)
                # run 仍阻塞时，clear 被同 user 锁串行化阻塞，尚未删除 thread_id
                self.assertIn("run_start", order)
                self.assertNotIn("clear", order)
                self.assertTrue(
                    os.path.isfile(tid_path),
                    "run 完成前 clear 不应删除 codex thread 状态",
                )
                run_release.set()
                await asyncio.gather(t_run, t_clear, return_exceptions=True)
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)
            # run 完成后，clear 执行并生效（thread_id 被删除）
            self.assertFalse(
                os.path.isfile(tid_path),
                "clear 必须最终生效",
            )
            self.assertEqual(order, ["run_start", "run_end", "clear"])

    async def test_fail_waiters_clears_event_and_next_await_inbox_blocks(self):
        """msg#1 处理中、msg#2 入队后调用 _fail_waiters()，须清除 _inbox_arrived
        且下一代 _await_inbox() 正常阻塞等待，连续 3 轮均不热自旋。"""
        for round_idx in range(3):
            entered = asyncio.Event()
            release = asyncio.Event()

            async def _pm(client, msg):
                entered.set()
                await release.wait()

            client = self._client()
            with mock.patch.object(self.main, "process_message", new=_pm):
                worker = asyncio.create_task(self.main._serial_worker(client))
                t1 = asyncio.create_task(
                    self.main._enqueue_and_wait(client, self._msg(kind=f"r{round_idx}-1"))
                )
                await entered.wait()

                # msg#2 入队（置位 _inbox_arrived）
                t2 = asyncio.create_task(
                    self.main._enqueue_and_wait(client, self._msg(kind=f"r{round_idx}-2"))
                )
                await self._pump_until(lambda: self.main._inbox_size() == 1)
                self.assertIsNotNone(self.main._inbox_arrived)
                self.assertTrue(self.main._inbox_arrived.is_set())

                # 模拟关闭/异常清理队列：清空 _inbox 并唤醒等待者
                self.main._fail_waiters()
                self.assertEqual(self.main._inbox_size(), 0)
                self.assertFalse(
                    self.main._inbox_arrived.is_set(),
                    f"round {round_idx}: _fail_waiters() 后 _inbox_arrived 必须清除",
                )

                release.set()
                await asyncio.gather(t1, t2, return_exceptions=True)
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)

            # 下一代 _await_inbox() 必须正常阻塞挂起（不热自旋饿死事件循环）
            next_wait = asyncio.create_task(self.main._await_inbox())
            progressed = False

            async def _other_coro():
                nonlocal progressed
                await asyncio.sleep(0)
                progressed = True

            other = asyncio.create_task(_other_coro())
            await other
            self.assertTrue(progressed, "事件循环必须能正常调度其他协程")
            self.assertFalse(next_wait.done(), "空队列时下一代 _await_inbox() 应保持阻塞")

            # 入队新消息后能立即唤醒消费
            self.main._enqueue_inbox(self._msg(kind=f"r{round_idx}-next"))
            entry_msg, _ = await asyncio.wait_for(next_wait, timeout=1.0)
            self.assertEqual(entry_msg["_kind"], f"r{round_idx}-next")

class TestProgressNotice(unittest.IsolatedAsyncioTestCase):
    """Long-task progress notice driven through the single serial entry.

    Fire-and-forget — failures must never affect processing or leak background
    tasks.
    """

    def setUp(self):
        from wechatbridge import main as main_mod
        self.main = main_mod

    def _client(self):
        client = MagicMock()
        client.state = MagicMock()
        client.state.baseurl = "https://example.test"
        client.state.bot_token = "tok"
        client.send_message = AsyncMock(return_value=True)
        return client

    def _msg(self):
        return {"from_user_id": "alice", "context_token": "ctx-progress"}

    async def test_progress_notice_fires_once_after_delay(self):
        """任务超过延迟阈值 → 发一次进度提示；任务结束不重复发。

        watcher 在 process_message 包装层里，故 mock 更深的 _process_message_impl
        保留真实 watcher 生命周期。
        """
        async def _impl(client, msg):
            await asyncio.sleep(0.35)

        client = self._client()
        with mock.patch.object(self.main.config, "progress_notice", True), \
             mock.patch.object(self.main.config, "progress_notice_delay", 0.05), \
             mock.patch.object(self.main, "_process_message_impl", new=_impl):
            await self.main._safe_process_message(client, self._msg())
        texts = [
            c.kwargs.get("text", "")
            for c in client.send_message.await_args_list
        ]
        self.assertEqual(
            1, sum("处理中（已用" in t for t in texts),
            "进度提示应恰好发一次",
        )

    async def test_progress_notice_disabled_by_env(self):
        """WECHATBRIDGE_PROGRESS_NOTICE 关闭时不发进度提示。"""
        async def _impl(client, msg):
            await asyncio.sleep(0.15)

        client = self._client()
        with mock.patch.object(self.main.config, "progress_notice", False), \
             mock.patch.object(self.main.config, "progress_notice_delay", 0.05), \
             mock.patch.object(self.main, "_process_message_impl", new=_impl):
            await self.main._safe_process_message(client, self._msg())
        self.assertEqual(client.send_message.await_count, 0)

    async def test_progress_notice_not_sent_for_fast_task(self):
        """任务在阈值内完成 → 不发提示、watcher 已取消无残留。"""
        async def _impl(client, msg):
            return

        client = self._client()
        with mock.patch.object(self.main.config, "progress_notice", True), \
             mock.patch.object(self.main.config, "progress_notice_delay", 0.05), \
             mock.patch.object(self.main, "_process_message_impl", new=_impl):
            await self.main._safe_process_message(client, self._msg())
        await asyncio.sleep(0.1)  # watcher window passes with nothing to send
        self.assertEqual(client.send_message.await_count, 0)

    async def test_progress_notice_send_failure_swallowed(self):
        """进度提示发送抛错：吞掉只记 debug，主流程正常结束。"""
        done = []

        async def _impl(client, msg):
            await asyncio.sleep(0.15)
            done.append(1)

        client = self._client()
        client.send_message = AsyncMock(side_effect=RuntimeError("ilink down"))
        with mock.patch.object(self.main.config, "progress_notice", True), \
             mock.patch.object(self.main.config, "progress_notice_delay", 0.05), \
             mock.patch.object(self.main, "_process_message_impl", new=_impl):
            await self.main._safe_process_message(client, self._msg())
        self.assertEqual(done, [1])
        self.assertGreaterEqual(client.send_message.await_count, 1)


class TestFormatCliErrorRateQuota(unittest.TestCase):
    """Split eligibility/429/quota so users are not told they spam when
    Google control-plane eligibility is temporarily RESOURCE_EXHAUSTED.

    Throttle / quota final user copy uses 🔔 (not ❌).
    """

    def _fmt(self, raw: str, backend: str = "agy") -> str:
        from wechatbridge.runner_common import format_cli_error

        return format_cli_error(raw, backend=backend)

    def _assert_notice(self, out: str, title: str) -> None:
        self.assertIn(f"**{title}**", out)
        self.assertIn("🟡", out)
        self.assertNotIn("❌", out)
        self.assertNotIn("请求过于频繁", out)

    def test_eligibility_resource_exhausted_is_account_verify(self):
        raw = (
            "Eligibility check failed: RESOURCE_EXHAUSTED (code 429): "
            "Resource has been exhausted (e.g. check quota)."
        )
        out = self._fmt(raw)
        self.assertIn("**账号需要验证**", out)
        self.assertIn("🔴", out)
        self.assertNotIn("🔔", out)
        self.assertIn("agy", out)

    def test_resource_exhausted_without_eligibility(self):
        out = self._fmt("gRPC error: RESOURCE_EXHAUSTED: Resource has been exhausted")
        self._assert_notice(out, "助手通道繁忙")

    def test_explicit_rate_limit(self):
        out = self._fmt("Error: rate limit exceeded, please slow down")
        self._assert_notice(out, "请求较多")
        self.assertNotIn("额度相关", out)

    def test_too_many_requests(self):
        out = self._fmt("HTTP 429 Too Many Requests")
        # "too many requests" is more specific than bare 429
        self._assert_notice(out, "请求较多")

    def test_quota_exceeded(self):
        out = self._fmt("You exceeded your current quota, please check billing")
        self._assert_notice(out, "当前账号额度已用尽")
        self.assertNotIn("助手通道繁忙", out)

    def test_bare_429_not_too_frequent(self):
        out = self._fmt("upstream returned status 429")
        self._assert_notice(out, "助手通道繁忙")

    def test_auth_branch_still_login(self):
        out = self._fmt("Not signed in. Please run login --device")
        self.assertIn("未登录", out)
        self.assertIn("🔴", out)
        self.assertNotIn("🔔", out)

    def test_timeout_branch_unchanged(self):
        out = self._fmt("Timeout waiting for cascade response")
        self.assertIn("模型响应超时", out)
        self.assertIn("🔴", out)


class TestFormatNoticeAndThrottleDetect(unittest.TestCase):
    def test_format_notice_bell(self):
        from wechatbridge.runner_common import format_notice

        out = format_notice("上游繁忙，正在重试", "第 1/2 次重试，请稍候…")
        self.assertTrue(out.startswith("🟡"))
        self.assertIn("**上游繁忙，正在重试**", out)
        self.assertIn("第 1/2 次", out)
        self.assertNotIn("❌", out)

    def test_format_notice_title_only(self):
        from wechatbridge.runner_common import format_notice

        out = format_notice("上游冷却中")
        self.assertEqual(out, "🟡 **上游冷却中**")

    def test_is_upstream_throttle_reply_positive(self):
        from wechatbridge.runner_common import (
            format_cli_error,
            format_notice,
            is_upstream_throttle_reply,
        )

        for raw in (
            "RESOURCE_EXHAUSTED (code 429)",
            "rate limit exceeded",
            "quota exceeded",
            "status 429",
        ):
            out = format_cli_error(raw, backend="agy")
            self.assertTrue(is_upstream_throttle_reply(out), msg=out)

        self.assertTrue(
            is_upstream_throttle_reply(format_notice("请求较多", "稍后再试"))
        )

    def test_is_upstream_throttle_reply_negative(self):
        from wechatbridge.runner_common import (
            format_cli_error,
            format_error,
            is_upstream_throttle_reply,
        )

        self.assertFalse(is_upstream_throttle_reply(""))
        self.assertFalse(is_upstream_throttle_reply(None))  # type: ignore[arg-type]
        self.assertFalse(is_upstream_throttle_reply("普通回复文本"))
        self.assertFalse(
            is_upstream_throttle_reply(format_error("未登录", "请联系管理员"))
        )
        self.assertFalse(
            is_upstream_throttle_reply(
                format_cli_error("Timeout waiting for cascade response")
            )
        )
        # Free-text title without bold markers must not match
        self.assertFalse(is_upstream_throttle_reply("助手通道繁忙 请稍后再试"))
        # Normal model reply that happens to mention a throttle title in bold
        # must NOT trigger retry (requires real 🔔 bubble header)
        self.assertFalse(
            is_upstream_throttle_reply(
                "说明一下：上游出现 **请求较多** 时会限流，这是正常设计。"
            )
        )
        self.assertFalse(
            is_upstream_throttle_reply(
                "关于 **助手通道繁忙** 的排查步骤如下……"
            )
        )

    def test_is_bridge_formatted_reply(self):
        from wechatbridge.runner_common import (
            format_error,
            format_notice,
            is_bridge_formatted_reply,
        )

        self.assertTrue(is_bridge_formatted_reply(format_error("未登录", "x")))
        self.assertTrue(is_bridge_formatted_reply(format_notice("请求较多", "y")))
        self.assertTrue(is_bridge_formatted_reply("🟡 **额度已用尽**"))
        self.assertFalse(is_bridge_formatted_reply(""))
        self.assertFalse(is_bridge_formatted_reply("普通回复"))
        self.assertFalse(is_bridge_formatted_reply("**请求较多** 没有 emoji"))
        self.assertFalse(is_bridge_formatted_reply("❌ bare cross without bold title ❌"))

    def test_classify_upstream_failure(self):
        from wechatbridge.runner_common import (
            classify_upstream_failure,
            format_notice,
            is_upstream_quota_reply,
        )

        thr = format_notice("助手通道繁忙", "稍等")
        quo = format_notice("额度相关", "配额受限")
        self.assertEqual(classify_upstream_failure(thr), "throttle")
        self.assertEqual(classify_upstream_failure(quo), "quota")
        self.assertTrue(is_upstream_quota_reply(quo))
        self.assertFalse(is_upstream_quota_reply(thr))
        self.assertIsNone(classify_upstream_failure("hello"))


class TestFormatCliErrorTightening(unittest.TestCase):
    """#6: bare 429 / wide quota must not over-match."""

    def _fmt(self, raw: str) -> str:
        from wechatbridge.runner_common import format_cli_error

        return format_cli_error(raw, backend="agy")

    def test_1429_not_bare_429(self):
        out = self._fmt("internal error code 1429 in pipeline stage")
        self.assertNotIn("助手通道繁忙", out)
        self.assertNotIn("请求较多", out)
        # Falls through to generic 执行失败
        self.assertIn("执行失败", out)

    def test_quota_usage_report_not_quota(self):
        out = self._fmt("quota usage report ready for download")
        self.assertNotIn("额度相关", out)
        self.assertIn("执行失败", out)

    def test_eligibility_is_account_verify_not_busy(self):
        out = self._fmt(
            "Eligibility check failed: RESOURCE_EXHAUSTED (code 429): "
            "Resource has been exhausted (e.g. check quota)."
        )
        self.assertIn("账号需要验证", out)
        self.assertIn("🔴", out)
        self.assertNotIn("🔔", out)

    def test_status_429_still_busy(self):
        out = self._fmt("upstream returned status 429")
        self.assertIn("助手通道繁忙", out)


class TestUpstreamRetryClassification(unittest.TestCase):
    """A-only upstream throttle classification helpers."""

    def _throttle(self, title: str = "助手通道繁忙") -> str:
        from wechatbridge.runner_common import format_notice

        return format_notice(title, "上游助手通道暂时限流或繁忙，请稍等片刻再试。")

    def test_classify_throttle(self):
        from wechatbridge.runner_common import classify_upstream_failure

        self.assertEqual(classify_upstream_failure(self._throttle()), "throttle")

    def test_classify_quota(self):
        from wechatbridge.runner_common import classify_upstream_failure

        self.assertEqual(
            classify_upstream_failure(self._throttle("额度相关")), "quota"
        )

    def test_classify_plain_reply_is_none(self):
        from wechatbridge.runner_common import classify_upstream_failure

        self.assertIsNone(classify_upstream_failure("普通回复"))
        self.assertIsNone(classify_upstream_failure(""))


class TestRunLlmWithGuard(unittest.IsolatedAsyncioTestCase):
    """Behaviour of main._run_llm_with_guard (strategy A only) with mocked _run_llm."""

    async def asyncSetUp(self):
        from wechatbridge import main as main_mod

        self.main = main_mod
        self.client = MagicMock()
        self.client.state = MagicMock()
        self.client.state.baseurl = "https://example.test"
        self.client.state.bot_token = "tok"
        self.sent_texts: list[str] = []

        async def _capture_send(**kwargs):
            self.sent_texts.append(kwargs.get("text") or "")
            return True

        self.client.send_message = AsyncMock(side_effect=_capture_send)

    def _throttle(self, title: str = "助手通道繁忙"):
        from wechatbridge.runner_common import format_notice, QUOTA_TITLES
        from wechatbridge.result import RunResult, RunStatus

        status = RunStatus.QUOTA if title in QUOTA_TITLES else RunStatus.THROTTLE
        return RunResult(
            text=format_notice(title, "上游助手通道暂时限流或繁忙，请稍等片刻再试。"),
            status=status,
        )

    def _ok(self, text: str = "hello") -> tuple[str, list]:
        return text, []

    async def test_success_no_retry(self):
        with mock.patch.object(
            self.main, "_run_llm", new=AsyncMock(return_value=self._ok("ok"))
        ) as run, mock.patch.object(
            self.main.asyncio, "sleep", new=AsyncMock()
        ) as sleep:
            reply, arts = await self.main._run_llm_with_guard(
                self.client, "user-a", "ctx", "hi"
            )
        self.assertEqual(reply, "ok")
        self.assertEqual(arts, [])
        self.assertEqual(run.await_count, 1)
        self.assertEqual(self.sent_texts, [])
        sleep.assert_not_awaited()

    async def test_A_retry_then_success(self):
        from wechatbridge import config as cfg_mod

        throttle = self._throttle()
        ok = self._ok("recovered")
        run = AsyncMock(side_effect=[throttle, ok])
        with mock.patch.object(self.main, "_run_llm", new=run), mock.patch.object(
            self.main.asyncio, "sleep", new=AsyncMock()
        ) as sleep, mock.patch.object(
            cfg_mod.config, "upstream_retry_max", 2
        ), mock.patch.object(
            cfg_mod.config, "upstream_backoff", [2, 5, 12]
        ), mock.patch.object(
            self.main, "_get_backend", return_value="agy"
        ):
            reply, _ = await self.main._run_llm_with_guard(
                self.client, "user-a", "ctx", "hi"
            )
        self.assertEqual(reply, "recovered")
        self.assertEqual(run.await_count, 2)
        # A retry notice sent exactly once for this turn
        self.assertEqual(len(self.sent_texts), 1)
        self.assertIn("上游繁忙，正在重试", self.sent_texts[0])
        self.assertIn("🟡", self.sent_texts[0])
        self.assertIn("第 1/2 次", self.sent_texts[0])
        sleep.assert_awaited()

    async def test_A_notice_sent_at_most_once_per_turn(self):
        """Repeat retries inside one turn must stay silent (no spam)."""
        from wechatbridge import config as cfg_mod

        throttle = self._throttle()
        ok = self._ok("recovered")
        run = AsyncMock(side_effect=[throttle, throttle, throttle, ok])
        with mock.patch.object(self.main, "_run_llm", new=run), mock.patch.object(
            self.main.asyncio, "sleep", new=AsyncMock()
        ), mock.patch.object(
            cfg_mod.config, "upstream_retry_max", 3
        ), mock.patch.object(
            cfg_mod.config, "upstream_backoff", [0, 0, 0]
        ), mock.patch.object(
            self.main, "_get_backend", return_value="agy"
        ):
            reply, _ = await self.main._run_llm_with_guard(
                self.client, "user-a", "ctx", "hi"
            )
        self.assertEqual(reply, "recovered")
        self.assertEqual(run.await_count, 4)
        self.assertEqual(len(self.sent_texts), 1)

    async def test_A_exhaust_retries_returns_throttle(self):
        from wechatbridge import config as cfg_mod

        throttle = self._throttle("请求较多")
        run = AsyncMock(return_value=throttle)
        with mock.patch.object(self.main, "_run_llm", new=run), mock.patch.object(
            self.main.asyncio, "sleep", new=AsyncMock()
        ), mock.patch.object(
            cfg_mod.config, "upstream_retry_max", 2
        ), mock.patch.object(
            cfg_mod.config, "upstream_backoff", [0, 0, 0]
        ), mock.patch.object(
            self.main, "_get_backend", return_value="codex"
        ):
            reply, _ = await self.main._run_llm_with_guard(
                self.client, "user-b", "ctx", "hi"
            )
        self.assertIn("请求较多", reply)
        self.assertIn("🟡", reply)
        self.assertEqual(run.await_count, 3)  # 1 + 2 retries
        # A 重试提示每回合最多一次（多次重试保持静默，避免刷屏）
        self.assertEqual(len(self.sent_texts), 1)
        for t in self.sent_texts:
            self.assertIn("上游繁忙，正在重试", t)
            self.assertIn("🟡", t)

    async def test_dmit_third_party_quota_zero_retry(self):
        """dmit real stderr -> third_party_quota card, single backend call, no retry notice."""
        from wechatbridge import config as cfg_mod
        from wechatbridge.runner_common import format_cli_error

        raw = (
            'Third-party quota reached. Please switch to Gemini models... '
            'Resets in 142h4m22s. AGY_ERROR: {"short_error":'
            '"RESOURCE_EXHAUSTED (code 429): quota"}'
        )
        from wechatbridge.runner_common import build_cli_error_result
        quota_card = format_cli_error(raw)
        run = AsyncMock(return_value=build_cli_error_result(raw))
        with mock.patch.object(self.main, "_run_llm", new=run), mock.patch.object(
            self.main.asyncio, "sleep", new=AsyncMock()
        ) as sleep, mock.patch.object(
            cfg_mod.config, "upstream_quota_retry_max", 5
        ), mock.patch.object(
            cfg_mod.config, "upstream_backoff", [0, 0, 0]
        ), mock.patch.object(
            self.main, "_get_backend", return_value="agy"
        ):
            reply, _ = await self.main._run_llm_with_guard(
                self.client, "user-q", "ctx", "hi"
            )
        self.assertEqual(run.await_count, 1, "long-term quota must never retry")
        sleep.assert_not_awaited()
        self.assertEqual(self.sent_texts, [], "no '正在重试' notice for quota")
        self.assertIn("约 5 天 22 小时后重置", reply)
        self.assertIn("Gemini", reply)

    async def test_non_throttle_error_no_retry(self):
        from wechatbridge.runner_common import format_error
        from wechatbridge.result import ErrorCategory, RunResult, RunStatus

        err = RunResult(
            text=format_error("未登录", "请联系管理员"),
            status=RunStatus.ERROR, error_category=ErrorCategory.AUTH,
        )
        with mock.patch.object(
            self.main, "_run_llm", new=AsyncMock(return_value=err)
        ) as run, mock.patch.object(
            self.main.asyncio, "sleep", new=AsyncMock()
        ):
            reply, _ = await self.main._run_llm_with_guard(
                self.client, "user-e", "ctx", "hi"
            )
        self.assertIn("未登录", reply)
        self.assertEqual(run.await_count, 1)
        self.assertEqual(self.sent_texts, [])

    async def test_quota_default_no_retry(self):
        """#7: 额度相关 must not burn short-window retry budget (default 0 extra)."""
        from wechatbridge import config as cfg_mod

        quota = self._throttle("额度相关")
        run = AsyncMock(return_value=quota)
        with mock.patch.object(self.main, "_run_llm", new=run), mock.patch.object(
            self.main.asyncio, "sleep", new=AsyncMock()
        ), mock.patch.object(
            cfg_mod.config, "upstream_retry_max", 2
        ), mock.patch.object(
            cfg_mod.config, "upstream_quota_retry_max", 0
        ), mock.patch.object(
            self.main, "_get_backend", return_value="agy"
        ):
            reply, _ = await self.main._run_llm_with_guard(
                self.client, "user-quota", "ctx", "hi"
            )
        self.assertIn("额度相关", reply)
        self.assertIn("🟡", reply)
        # Only the first attempt — no extra retries
        self.assertEqual(run.await_count, 1)
        self.assertEqual(self.sent_texts, [])  # no A retry notices

    async def test_A_send_message_failure_still_retries(self):
        """Optional polish: A retry notice send_message raise must not abort retries."""
        from wechatbridge import config as cfg_mod

        throttle = self._throttle()
        ok = self._ok("recovered-after-send-fail")
        run = AsyncMock(side_effect=[throttle, ok])
        self.client.send_message = AsyncMock(side_effect=RuntimeError("net down"))
        with mock.patch.object(self.main, "_run_llm", new=run), mock.patch.object(
            self.main.asyncio, "sleep", new=AsyncMock()
        ), mock.patch.object(
            cfg_mod.config, "upstream_retry_max", 2
        ), mock.patch.object(
            cfg_mod.config, "upstream_backoff", [0, 0, 0]
        ), mock.patch.object(
            self.main, "_get_backend", return_value="agy"
        ):
            reply, _ = await self.main._run_llm_with_guard(
                self.client, "user-send-fail", "ctx", "hi"
            )
        self.assertEqual(reply, "recovered-after-send-fail")
        self.assertEqual(run.await_count, 2)
        self.client.send_message.assert_awaited()


class _FakeGrokProc:
    """Minimal asyncio subprocess stand-in for run_grok path tests."""

    def __init__(self, stdout="", stderr="", rc=0, pid=4242):
        self._so = stdout.encode("utf-8")
        self._se = stderr.encode("utf-8")
        self.returncode = rc
        self.pid = pid

    async def communicate(self):
        return self._so, self._se


class TestGrokThrottlePreserve(unittest.IsolatedAsyncioTestCase):
    """#1/#2: drive real run_grok with mocked subprocess (no real grok binary)."""

    async def asyncSetUp(self):
        from wechatbridge.config import config

        self.td = tempfile.mkdtemp(prefix="wb-grok-throttle-")
        self._patchers = [
            mock.patch.object(config, "session_base_dir", self.td),
            mock.patch.object(config, "agy_timeout", 30),
            mock.patch.object(config, "grok_binary_path", "grok"),
            # Avoid depending on host ~/.grok/auth.json
            mock.patch(
                "wechatbridge.grok._sync_grok_auth", return_value=True
            ),
            # run_grok gates on _grok_has_credentials(), which reads the real
            # host auth.json / XAI_API_KEY; without this the subprocess tests
            # only pass on machines where grok is already signed in.
            mock.patch(
                "wechatbridge.grok._grok_has_credentials", return_value=True
            ),
        ]
        for p in self._patchers:
            p.start()

    async def asyncTearDown(self):
        for p in self._patchers:
            p.stop()
        shutil.rmtree(self.td, ignore_errors=True)

    def _session_dir(self) -> str:
        """The single session workspace under this test's temp base dir."""
        return get_session_dir()

    def _init_flag(self) -> str:
        return os.path.join(self._session_dir(), ".initialized.grok")

    async def test_structured_rate_limit_nonzero_keeps_bell(self):
        """Non-zero exit + structured rate-limit JSON → 🔔 throttle, not ❌ 执行失败."""
        from wechatbridge import grok as grok_mod
        from wechatbridge.runner_common import (
            is_bridge_formatted_reply,
            is_upstream_throttle_reply,
        )

        err_json = json.dumps(
            {
                "type": "error",
                "message": "rate limit exceeded, please slow down",
            }
        )

        async def spawn(*_a, **_k):
            return _FakeGrokProc(err_json, "rate limit exceeded", rc=1)

        with mock.patch("asyncio.create_subprocess_exec", side_effect=spawn):
            display, arts = await grok_mod.run_grok("hi")

        self.assertEqual(arts, [])
        self.assertTrue(display.startswith("🟡"), msg=display[:120])
        self.assertIn("请求较多", display)
        self.assertTrue(is_bridge_formatted_reply(display))
        self.assertTrue(is_upstream_throttle_reply(display))
        # Must not be washed into generic execution failure
        self.assertNotIn("执行失败", display)
        self.assertNotIn("执行出错", display)
        self.assertFalse(os.path.isfile(self._init_flag()))

    async def test_zero_exit_structured_rate_limit_no_mark(self):
        """Zero exit + structured rate-limit bubble → failed, no mark_initialized."""
        from wechatbridge import grok as grok_mod
        from wechatbridge.runner_common import (
            is_bridge_formatted_reply,
            is_upstream_throttle_reply,
        )

        err_json = json.dumps(
            {
                "type": "error",
                "message": "rate limit exceeded, please slow down",
            }
        )

        async def spawn(*_a, **_k):
            return _FakeGrokProc(err_json, "", rc=0)

        with mock.patch("asyncio.create_subprocess_exec", side_effect=spawn):
            display, arts = await grok_mod.run_grok("hi")

        self.assertEqual(arts, [])
        self.assertTrue(display.startswith("🟡"), msg=display[:120])
        self.assertIn("请求较多", display)
        self.assertTrue(is_bridge_formatted_reply(display))
        self.assertTrue(is_upstream_throttle_reply(display))
        # Session flag must NOT be written on first-message throttle
        self.assertFalse(os.path.isfile(self._init_flag()))

    async def test_guard_retries_bell_throttle_from_grok_shape(self):
        """Guard recognises grok-shaped 🔔 rate-limit and retries (strategy A)."""
        from wechatbridge import main as main_mod
        from wechatbridge import config as cfg_mod
        from wechatbridge.runner_common import format_notice

        client = MagicMock()
        client.state = MagicMock()
        client.state.baseurl = "https://example.test"
        client.state.bot_token = "tok"
        sent: list[str] = []

        async def _cap(**kwargs):
            sent.append(kwargs.get("text") or "")
            return True

        client.send_message = AsyncMock(side_effect=_cap)
        from wechatbridge.runner_common import build_cli_error_result
        throttle = build_cli_error_result(
            "rate limit exceeded, please slow down", backend="grok"
        )
        ok = ("recovered", [])
        run = AsyncMock(side_effect=[throttle, ok])

        with mock.patch.object(
            main_mod, "_run_llm", new=run
        ), mock.patch.object(
            main_mod.asyncio, "sleep", new=AsyncMock()
        ), mock.patch.object(
            cfg_mod.config, "upstream_retry_max", 2
        ), mock.patch.object(
            cfg_mod.config, "upstream_backoff", [0, 0, 0]
        ), mock.patch.object(
            main_mod, "_get_backend", return_value="grok"
        ):
            reply, _ = await main_mod._run_llm_with_guard(
                client, "u-grok", "ctx", "hi"
            )
        self.assertEqual(reply, "recovered")
        self.assertEqual(run.await_count, 2)
        self.assertTrue(any("上游繁忙，正在重试" in t for t in sent))


class TestModelCmdRejectsBellThrottle(unittest.IsolatedAsyncioTestCase):
    """#3: /model must not parse 🔔 throttle text as a model list."""

    async def test_agy_model_bell_throttle(self):
        from wechatbridge.runner_common import format_notice
        from wechatbridge import agy as agy_mod

        from wechatbridge.result import ErrorCategory, RunResult, RunStatus
        thr = RunResult(
            text=format_notice("助手通道繁忙", "上游限流"),
            status=RunStatus.ERROR, error_category=ErrorCategory.RATE_LIMIT,
        )
        with mock.patch.object(
            agy_mod, "_run_agy_subcommand", new=AsyncMock(return_value=thr)
        ):
            out = await agy_mod._cmd_model("gemini-2.5")
        self.assertIn("无法获取模型列表", out)
        self.assertNotIn("模型已切换", out)

    async def test_grok_model_bell_throttle(self):
        from wechatbridge.runner_common import format_notice
        from wechatbridge import grok as grok_mod

        from wechatbridge.result import ErrorCategory, RunResult, RunStatus
        thr = RunResult(
            text=format_notice("请求较多", "稍后再试"),
            status=RunStatus.ERROR, error_category=ErrorCategory.RATE_LIMIT,
        )
        with mock.patch.object(
            grok_mod, "_run_grok_subcommand", new=AsyncMock(return_value=thr)
        ):
            out = await grok_mod._cmd_model("grok-4.5")
        self.assertIn("无法获取模型列表", out)
        self.assertNotIn("模型已切换", out)

    async def test_codex_model_bell_throttle(self):
        from wechatbridge.runner_common import format_notice
        from wechatbridge import codex as codex_mod

        from wechatbridge.result import ErrorCategory, RunResult, RunStatus
        thr = RunResult(
            text=format_notice("助手通道繁忙", "上游限流"),
            status=RunStatus.ERROR, error_category=ErrorCategory.RATE_LIMIT,
        )
        with mock.patch.object(
            codex_mod, "_run_codex_subcommand", new=AsyncMock(return_value=thr)
        ):
            out = await codex_mod._cmd_model("gpt-5.1-codex")
        self.assertIn("无法获取模型列表", out)
        self.assertNotIn("模型已切换", out)


class TestEnvIntList(unittest.TestCase):
    """#8 optional: _env_int_list boundary cases."""

    def test_default_and_valid(self):
        from wechatbridge.config import _env_int_list

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("WB_TEST_BACKOFF", None)
            self.assertEqual(_env_int_list("WB_TEST_BACKOFF", "2,5,12"), [2, 5, 12])
        with mock.patch.dict(os.environ, {"WB_TEST_BACKOFF": "1, 3, 7"}):
            self.assertEqual(_env_int_list("WB_TEST_BACKOFF", "2,5,12"), [1, 3, 7])

    def test_skips_invalid_and_negative(self):
        from wechatbridge.config import _env_int_list

        with mock.patch.dict(os.environ, {"WB_TEST_BACKOFF": "2,x,-1,4"}):
            self.assertEqual(_env_int_list("WB_TEST_BACKOFF", "2,5,12"), [2, 4])

    def test_all_invalid_falls_back(self):
        from wechatbridge.config import _env_int_list

        with mock.patch.dict(os.environ, {"WB_TEST_BACKOFF": "x,y,-3"}):
            self.assertEqual(_env_int_list("WB_TEST_BACKOFF", "2,5,12"), [2, 5, 12])

    def test_zero_allowed(self):
        from wechatbridge.config import _env_int_list

        with mock.patch.dict(os.environ, {"WB_TEST_BACKOFF": "0,2"}):
            self.assertEqual(_env_int_list("WB_TEST_BACKOFF", "2,5,12"), [0, 2])


class TestPreflightBeforeSlot(unittest.IsolatedAsyncioTestCase):
    """上游 B/C 策略已随单用户化删除：A 重试前不再有冷却/间隔前检。

    保留此类只为把删除范围写成契约：_await_upstream_preflight 与
    UpstreamGuard 的 user_gap / global_cooldown 字段均不应再出现。
    """

    async def test_no_preflight_cooldown_machinery(self):
        import wechatbridge.main as main_mod
        import wechatbridge.runner_common as rc

        self.assertFalse(hasattr(main_mod, "_await_upstream_preflight"))
        self.assertFalse(hasattr(main_mod, "UpstreamGuard"))
        self.assertFalse(hasattr(rc, "UpstreamGuard"))
        self.assertFalse(hasattr(rc, "format_upstream_cooldown_notice"))


class TestClassifyCliError(unittest.TestCase):
    """_classify_cli_error returns correct category for each error pattern."""

    def _cat(self, raw: str, backend: str = "agy") -> str:
        from wechatbridge.runner_common import _classify_cli_error
        return _classify_cli_error(raw, backend=backend)

    def _fmt(self, raw: str, backend: str = "agy") -> str:
        from wechatbridge.runner_common import format_cli_error
        return format_cli_error(raw, backend=backend)

    # --- payload_too_large --------------------------------------------------------

    def test_request_payload_size_exceeds(self):
        self.assertEqual(self._cat("request payload size exceeds the limit"), "payload_too_large")

    def test_payload_too_large(self):
        self.assertEqual(self._cat("payload too large"), "payload_too_large")

    def test_request_entity_too_large(self):
        self.assertEqual(self._cat("Request Entity Too Large"), "payload_too_large")

    def test_content_length_exceeds(self):
        self.assertEqual(self._cat("Content-Length exceeds the limit of 8MB"), "payload_too_large")

    def test_content_length_is_too_large(self):
        self.assertEqual(self._cat("content length is too large"), "payload_too_large")

    def test_http_status_413_explicit(self):
        self.assertEqual(self._cat("HTTP status 413"), "payload_too_large")
        self.assertEqual(self._cat("status code 413"), "payload_too_large")
        self.assertEqual(self._cat("http code 413"), "payload_too_large")
        self.assertEqual(self._cat("code=413"), "payload_too_large")

    def test_json_code_413(self):
        self.assertEqual(self._cat('{"code": 413, "message": "too big"}'), "payload_too_large")

    def test_413_in_date_not_matched(self):
        """A bare 413 in a date string must NOT be classified as payload_too_large."""
        self.assertNotEqual(self._cat("Session expired on 2024-04-13 at 10:00"), "payload_too_large")

    def test_413_in_path_not_matched(self):
        """A bare 413 in a file path or directory name must NOT match."""
        self.assertNotEqual(self._cat("file not found: /tmp/record-413.txt"), "payload_too_large")

    def test_413_in_version_not_matched(self):
        """Version numbers containing 413 must NOT match."""
        self.assertNotEqual(self._cat("library version 1.413.0"), "payload_too_large")

    # --- context_too_large --------------------------------------------------------

    def test_input_token_count_exceeds(self):
        self.assertEqual(self._cat("input token count exceeds the maximum"), "context_too_large")

    def test_context_length_exceeded(self):
        self.assertEqual(self._cat("context length exceeded"), "context_too_large")

    def test_maximum_context_length(self):
        self.assertEqual(self._cat("maximum context length is 128k tokens"), "context_too_large")

    def test_context_window_exceeded(self):
        self.assertEqual(self._cat("context window exceeded"), "context_too_large")

    def test_too_many_tokens(self):
        self.assertEqual(self._cat("too many tokens in this conversation"), "context_too_large")

    def test_your_input_context_is_too_long(self):
        self.assertEqual(self._cat("your input context is too long for this model"), "context_too_large")

    def test_invalid_argument_with_context(self):
        self.assertEqual(self._cat("INVALID_ARGUMENT: context is too long"), "context_too_large")

    def test_resource_exhausted_with_token(self):
        self.assertEqual(self._cat("RESOURCE_EXHAUSTED: token limit exceeded"), "context_too_large")

    def test_resource_exhausted_with_maximum(self):
        self.assertEqual(self._cat("resource_exhausted: maximum context size reached"), "context_too_large")

    # --- invalid_argument (generic) -----------------------------------------------

    def test_generic_invalid_argument(self):
        self.assertEqual(self._cat("INVALID_ARGUMENT: unknown field xyz"), "invalid_argument")

    def test_invalid_argument_no_context_token(self):
        self.assertEqual(self._cat("invalid_argument: bad request format"), "invalid_argument")

    # --- auth ---------------------------------------------------------------------

    def test_auth_generic(self):
        self.assertEqual(self._cat("Not signed in. Please run login --device"), "auth")

    def test_auth_unauthorized(self):
        self.assertEqual(self._cat("unauthorized access"), "auth")

    def test_auth_401_with_token(self):
        self.assertEqual(self._cat("401 error: token expired"), "auth")

    def test_auth_codex_specific(self):
        self.assertEqual(self._cat("codex login required", backend="codex"), "auth")

    def test_auth_codex_api_key(self):
        self.assertEqual(self._cat("codex_api_key missing", backend="codex"), "auth")

    # --- rate_limit ---------------------------------------------------------------

    def test_eligibility_resource_exhausted(self):
        self.assertEqual(self._cat("Eligibility check failed: RESOURCE_EXHAUSTED"), "account_verify")

    def test_resource_exhausted_generic(self):
        self.assertEqual(self._cat("RESOURCE_EXHAUSTED: resource has been exhausted"), "resource_exhausted")

    def test_rate_limit_exceeded(self):
        self.assertEqual(self._cat("rate limit exceeded, please slow down"), "rate_limit")

    def test_too_many_requests(self):
        self.assertEqual(self._cat("HTTP 429 Too Many Requests"), "rate_limit")

    def test_bare_429(self):
        self.assertEqual(self._cat("upstream returned status 429"), "bare_429")

    # --- quota --------------------------------------------------------------------

    def test_quota_exceeded(self):
        self.assertEqual(self._cat("You exceeded your current quota"), "quota")

    def test_daily_quota(self):
        self.assertEqual(self._cat("daily quota exceeded"), "quota")

    def test_usage_limit(self):
        self.assertEqual(self._cat("usage limit reached"), "quota")

    # --- network ------------------------------------------------------------------

    def test_connection_refused(self):
        self.assertEqual(self._cat("connection refused"), "network")

    def test_connection_reset(self):
        self.assertEqual(self._cat("connection reset by peer"), "network")

    def test_network_unreachable(self):
        self.assertEqual(self._cat("network is unreachable"), "network")

    # --- agent_stream_interrupted -------------------------------------------------

    def test_agent_stream_interrupted_real_error(self):
        err = "Error: the connection to the agent was interrupted before the response finished: subscriber fell behind updates, stalled for 8s"
        self.assertEqual(self._cat(err), "agent_stream_interrupted")

    def test_agent_stream_interrupted_stalled_variants(self):
        self.assertEqual(self._cat("subscriber fell behind updates, stalled for 5s"), "agent_stream_interrupted")
        self.assertEqual(self._cat("subscriber fell behind updates, stalled for 13s"), "agent_stream_interrupted")
        self.assertEqual(self._cat("subscriber fell behind updates, stalled for 13 s"), "agent_stream_interrupted")
        self.assertEqual(self._cat("stalled for 8s"), "agent_stream_interrupted")

    def test_agent_stream_interrupted_conversation_stream_failed(self):
        self.assertEqual(self._cat("conversation update stream failed"), "agent_stream_interrupted")

    def test_agent_stream_interrupted_connection_interrupted(self):
        self.assertEqual(self._cat("connection to the agent was interrupted"), "agent_stream_interrupted")

    def test_agent_stream_interrupted_negative_installed(self):
        err = "package wechatbridge-cli 1.6.0, installed using Python 3.13.5"
        self.assertNotEqual(self._cat(err), "agent_stream_interrupted")

    # --- cascade_timeout ----------------------------------------------------------

    def test_cascade_timeout(self):
        self.assertEqual(self._cat("timeout waiting for cascade"), "cascade_timeout")

    def test_cascade_response_timeout(self):
        self.assertEqual(self._cat("timeout waiting for response"), "cascade_timeout")

    # --- timeout ------------------------------------------------------------------

    def test_generic_timeout(self):
        self.assertEqual(self._cat("timeout occurred"), "timeout")

    def test_timed_out(self):
        self.assertEqual(self._cat("operation timed out"), "timeout")

    def test_deadline_exceeded(self):
        self.assertEqual(self._cat("deadline exceeded"), "timeout")

    # --- permission ---------------------------------------------------------------

    def test_permission_denied(self):
        self.assertEqual(self._cat("permission denied"), "permission")

    # --- session_not_found --------------------------------------------------------

    def test_no_session_found(self):
        self.assertEqual(self._cat("no session found"), "session_not_found")

    # --- model_invalid ------------------------------------------------------------

    def test_model_not_found(self):
        self.assertEqual(self._cat("model not found"), "model_invalid")

    def test_model_unknown(self):
        self.assertEqual(self._cat("unknown model xyz"), "model_invalid")

    # --- command_not_found --------------------------------------------------------

    def test_command_not_found(self):
        self.assertEqual(self._cat("command not found: xyz"), "command_not_found")

    # --- not_found ----------------------------------------------------------------

    def test_not_found_generic(self):
        self.assertEqual(self._cat("not found"), "not_found")

    def test_enoent(self):
        self.assertEqual(self._cat("enoent: no such file"), "not_found")

    # --- unknown ------------------------------------------------------------------

    def test_empty_is_unknown(self):
        self.assertEqual(self._cat(""), "unknown")

    def test_garbage_is_unknown(self):
        self.assertEqual(self._cat("abc123 random noise"), "unknown")


class TestFormatCliErrorCategories(unittest.TestCase):
    """format_cli_error produces correct user-facing copy for each category."""

    def _fmt(self, raw: str, backend: str = "agy") -> str:
        from wechatbridge.runner_common import format_cli_error
        return format_cli_error(raw, backend=backend)

    def test_payload_too_large_title(self):
        out = self._fmt("request payload size exceeds the limit")
        self.assertIn("请求内容过大", out)
        self.assertIn("🔴", out)
        self.assertIn("/new", out)

    def test_context_too_large_title(self):
        out = self._fmt("context length exceeded")
        self.assertIn("会话内容过长", out)
        self.assertIn("🔴", out)
        self.assertIn("/new", out)

    def test_invalid_argument_title(self):
        out = self._fmt("INVALID_ARGUMENT: bad field")
        self.assertIn("请求参数无效", out)
        self.assertIn("🔴", out)

    def test_rate_limit_still_notice(self):
        out = self._fmt("rate limit exceeded")
        self.assertIn("🟡", out)
        self.assertIn("请求较多", out)

    def test_quota_still_notice(self):
        out = self._fmt("quota exceeded")
        self.assertIn("🟡", out)
        self.assertIn("额度已用尽", out)

    def test_auth_still_error(self):
        out = self._fmt("not signed in")
        self.assertIn("🔴", out)
        self.assertIn("未登录", out)

    def test_network_still_error(self):
        out = self._fmt("connection refused")
        self.assertIn("网络错误", out)

    def test_agent_stream_interrupted_copy(self):
        out = self._fmt("Error: the connection to the agent was interrupted before the response finished: subscriber fell behind updates, stalled for 8s")
        self.assertIn("助手连接中断", out)
        self.assertIn("🔴", out)
        self.assertIn("/new", out)

    def test_timeout_still_error(self):
        out = self._fmt("timeout")
        self.assertIn("超时", out)

    def test_unknown_still_generic(self):
        out = self._fmt("something weird happened")
        self.assertIn("执行失败", out)


class TestFormatCliErrorNoRawInReply(unittest.TestCase):
    """format_cli_error must never echo raw English text to WeChat users."""

    def _fmt(self, raw: str) -> str:
        from wechatbridge.runner_common import format_cli_error
        return format_cli_error(raw, backend="agy")

    def test_no_raw_payload_error(self):
        out = self._fmt("request payload size exceeds the limit")
        self.assertNotIn("payload", out.lower())
        self.assertNotIn("request", out.lower())

    def test_no_raw_context_error(self):
        out = self._fmt("context length exceeded")
        self.assertNotIn("context", out.lower())
        self.assertNotIn("exceeded", out.lower())

    def test_no_raw_invalid_argument(self):
        out = self._fmt("INVALID_ARGUMENT: bad field")
        self.assertNotIn("INVALID_ARGUMENT", out)

    def test_no_raw_rate_limit(self):
        out = self._fmt("rate limit exceeded")
        self.assertNotIn("rate", out.lower())
        self.assertNotIn("limit", out.lower())

    def test_no_raw_agent_stream_interrupted(self):
        out = self._fmt("Error: the connection to the agent was interrupted before the response finished: subscriber fell behind updates, stalled for 8s")
        self.assertNotIn("subscriber", out.lower())
        self.assertNotIn("interrupted", out.lower())
        self.assertNotIn("stalled", out.lower())


class TestFormatCliErrorLogging(unittest.TestCase):
    """format_cli_error logs category, not raw text."""

    def test_log_contains_category_not_raw(self):
        from wechatbridge.runner_common import format_cli_error, _classify_cli_error
        import logging
        import io

        # First, verify the category is correct
        category = _classify_cli_error("request payload size exceeds the limit")
        self.assertEqual(category, "payload_too_large")

        # Capture log output — set logger level to INFO so our info() call propagates
        log_capture = io.StringIO()
        handler = logging.StreamHandler(log_capture)
        handler.setLevel(logging.DEBUG)
        logger = logging.getLogger("wechatbridge.runner")
        old_level = logger.level
        logger.setLevel(logging.DEBUG)
        logger.addHandler(handler)
        try:
            format_cli_error("request payload size exceeds the limit", backend="agy")
        finally:
            logger.removeHandler(handler)
            logger.setLevel(old_level)

        log_output = log_capture.getvalue()
        self.assertIn("category=payload_too_large", log_output)
        # Verify raw text is NOT in the log
        self.assertNotIn("request payload", log_output)

    def test_category_independent_of_raw(self):
        """_classify_cli_error is a pure function; verify it directly."""
        from wechatbridge.runner_common import _classify_cli_error

        # payload_too_large
        self.assertEqual(_classify_cli_error("request payload size exceeds the limit"), "payload_too_large")
        self.assertEqual(_classify_cli_error("payload too large"), "payload_too_large")
        # context_too_large
        self.assertEqual(_classify_cli_error("context length exceeded"), "context_too_large")
        self.assertEqual(_classify_cli_error("too many tokens"), "context_too_large")
        # invalid_argument
        self.assertEqual(_classify_cli_error("INVALID_ARGUMENT: bad field"), "invalid_argument")
        # rate_limit (resource_exhausted without context/token keyword)
        self.assertEqual(_classify_cli_error("RESOURCE_EXHAUSTED: quota"), "quota")
        # rate_limit (explicit)
        self.assertEqual(_classify_cli_error("rate limit exceeded"), "rate_limit")
        # bare 429
        self.assertEqual(_classify_cli_error("status 429"), "bare_429")
        # quota
        self.assertEqual(_classify_cli_error("quota exceeded"), "quota")


class TestFormatCliError413Boundary(unittest.TestCase):
    """413 must not be misclassified when appearing in dates, paths, or versions."""

    def _cat(self, raw: str) -> str:
        from wechatbridge.runner_common import _classify_cli_error
        return _classify_cli_error(raw)

    def test_date_with_413(self):
        self.assertNotEqual(self._cat("2024-04-13T10:00:00"), "payload_too_large")

    def test_path_with_413(self):
        self.assertNotEqual(self._cat("/tmp/file-413.txt"), "payload_too_large")

    def test_version_with_413(self):
        self.assertNotEqual(self._cat("version 1.413.2"), "payload_too_large")

    def test_error_code_413_without_prefix(self):
        """A bare '413' without status/code/http prefix should NOT match."""
        self.assertNotEqual(self._cat("error 413 occurred"), "payload_too_large")

    def test_explicit_status_413(self):
        self.assertEqual(self._cat("status 413"), "payload_too_large")

    def test_explicit_code_413(self):
        self.assertEqual(self._cat("code: 413"), "payload_too_large")


class TestFormatCliErrorContextResourceExhausted(unittest.TestCase):
    """RESOURCE_EXHAUSTED with context/token keywords must classify as context_too_large."""

    def _cat(self, raw: str) -> str:
        from wechatbridge.runner_common import _classify_cli_error
        return _classify_cli_error(raw)

    def test_resource_exhausted_with_context(self):
        self.assertEqual(self._cat("RESOURCE_EXHAUSTED: context length exceeded"), "context_too_large")

    def test_resource_exhausted_with_token(self):
        self.assertEqual(self._cat("RESOURCE_EXHAUSTED: token limit reached"), "context_too_large")

    def test_resource_exhausted_with_maximum(self):
        self.assertEqual(self._cat("RESOURCE_EXHAUSTED: maximum context size"), "context_too_large")

    def test_invalid_argument_with_context(self):
        self.assertEqual(self._cat("INVALID_ARGUMENT: context too long"), "context_too_large")


class TestFormatCliErrorPreservesExistingThrottle(unittest.TestCase):
    """Existing throttle/quota behavior must not be regressed."""

    def _fmt(self, raw: str) -> str:
        from wechatbridge.runner_common import format_cli_error
        return format_cli_error(raw, backend="agy")

    def test_eligibility_maps_to_account_verify(self):
        out = self._fmt("Eligibility check failed: RESOURCE_EXHAUSTED (code 429)")
        self.assertIn("账号需要验证", out)
        self.assertIn("🔴", out)
        self.assertNotIn("🔔", out)

    def test_quota_exceeded_still_quota(self):
        out = self._fmt("You exceeded your current quota")
        self.assertIn("额度已用尽", out)
        self.assertIn("🟡", out)

    def test_rate_limit_still_busy(self):
        out = self._fmt("rate limit exceeded")
        self.assertIn("请求较多", out)
        self.assertIn("🟡", out)

    def test_bare_429_still_busy(self):
        out = self._fmt("upstream returned status 429")
        self.assertIn("助手通道繁忙", out)
        self.assertIn("🟡", out)


class TestClearInitializedPreservesHistory(unittest.TestCase):
    """clear_initialized must only remove .initialized flags, not conversation history."""

    def test_clear_initialized_only_removes_flags(self):
        from wechatbridge.runner_common import clear_initialized, ensure_session_dir

        with tempfile.TemporaryDirectory() as td:
            sd = os.path.join(td, "user_test")
            os.makedirs(sd, exist_ok=True)
            # Create .initialized flag
            flag = os.path.join(sd, ".initialized.agy")
            with open(flag, "w") as f:
                f.write("1")
            # Create some history files
            history_dir = os.path.join(sd, ".gemini", "antigravity-cli", "conversations")
            os.makedirs(history_dir, exist_ok=True)
            history_file = os.path.join(history_dir, "conv.db")
            with open(history_file, "w") as f:
                f.write("history data")
            # Create prefs
            prefs_file = os.path.join(sd, "prefs.json")
            with open(prefs_file, "w") as f:
                f.write("{}")

            clear_initialized(sd, backend="agy")

            # Flag is removed
            self.assertFalse(os.path.exists(flag))
            # History is preserved
            self.assertTrue(os.path.exists(history_file))
            # Prefs are preserved
            self.assertTrue(os.path.exists(prefs_file))


_UPDATE_SH = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "deploy", "update.sh"))


class TestUpdateScriptPackageMatch(unittest.TestCase):
    """Test update.sh logic for exact package name matching directly from deploy/update.sh."""

    @classmethod
    def setUpClass(cls):
        cls.script_path = _UPDATE_SH
        with open(cls.script_path, "r", encoding="utf-8") as f:
            cls.script_content = f.read()

    def _extract_match_pipelines(self) -> tuple[str, str]:
        """Extract the exact short-list and full-list matching pipelines from deploy/update.sh."""
        import re
        m = re.search(
            r"if\s+run_pipx\s+list\s+--short\s+2>/dev/null\s*\|\s*(.+?)\s*\|\|\s*run_pipx\s+list\s+2>/dev/null\s*\|\s*(.+?);\s*then",
            self.script_content,
        )
        self.assertIsNotNone(m, f"Could not find run_pipx list condition in {self.script_path}")
        short_pipe = m.group(1).strip()
        full_pipe = m.group(2).strip()
        return short_pipe, full_pipe

    def _test_short_match(self, input_text: str) -> bool:
        import subprocess
        short_pipe, _ = self._extract_match_pipelines()
        p = subprocess.run(["bash", "-c", short_pipe], input=input_text.encode("utf-8"), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return p.returncode == 0

    def _test_full_match(self, input_text: str) -> bool:
        import subprocess
        _, full_pipe = self._extract_match_pipelines()
        p = subprocess.run(["bash", "-c", full_pipe], input=input_text.encode("utf-8"), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return p.returncode == 0

    def test_script_syntax_valid(self):
        """deploy/update.sh itself must pass bash syntax check."""
        import subprocess
        p = subprocess.run(["bash", "-n", self.script_path], capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, f"bash -n failed on update.sh: {p.stderr}")

    def test_short_exact_match(self):
        self.assertTrue(self._test_short_match("wechatbridge-cli 1.6.0\nother-pkg 0.1\n"))

    def test_short_prefix_no_match(self):
        self.assertFalse(self._test_short_match("wechatbridge-foo 1.0.0\nwechatbridge 1.0.0\n"))

    def test_full_exact_match(self):
        self.assertTrue(self._test_full_match("   package wechatbridge-cli 1.6.0, installed using Python 3.13.5\n"))

    def test_full_prefix_no_match(self):
        self.assertFalse(self._test_full_match("   package wechatbridge-foo 1.6.0, installed using Python 3.13.5\n"))
        self.assertFalse(self._test_full_match("   package wechatbridge 1.6.0, installed using Python 3.13.5\n"))

    @staticmethod
    def _read_log(p):
        if not os.path.exists(p):
            return ""
        with open(p, encoding="utf-8") as f:
            return f.read()

    def _update_sh_mocks(self, td):
        """Isolated mocks in td; returns (pipx_log, git_log, systemctl_log)."""
        log_file = os.path.join(td, "pipx.log")
        git_log = os.path.join(td, "git.log")
        systemctl_log = os.path.join(td, "systemctl.log")

        def _write(name, body):
            with open(os.path.join(td, name), "w", encoding="utf-8") as f:
                f.write(body)
            os.chmod(os.path.join(td, name), 0o755)

        _write("pipx", (
            "#!/usr/bin/env bash\n"
            'echo "$*" >> "$PIPX_LOG"\n'
            'if [ "$1" = "list" ]; then\n'
            '  [ "${2:-}" = "--short" ] && echo "$MOCK_PIPX_SHORT"\n'
            '  if [ "${2:-}" = "--json" ]; then echo "$MOCK_PIPX_JSON"; [ "$MOCK_PIPX_JSON_OK" = "1" ] && exit 0; exit 1; fi\n'
            '  echo "$MOCK_PIPX_FULL"; exit 0\n'
            "fi\n"
            "exit 0\n"
        ))
        _write("git", (
            "#!/usr/bin/env bash\n"
            'if [ "$1" = "-C" ] && [ "$3" = "pull" ]; then echo "$*" >> "$GIT_LOG"; [ "$MOCK_GIT_FAIL" = "1" ] && exit 1; exit 0; fi\n'
            'exec /usr/bin/git "$@"\n'
        ))
        _write("wechatbridge", "#!/usr/bin/env bash\necho 'wechatbridge 1.6.0'\n")
        _write("systemctl", (
            "#!/usr/bin/env bash\n"
            'echo "$*" >> "$SYSTEMCTL_LOG"\n'
            '[ "$1" = "list-units" ] && echo "wechatbridge.service loaded active running"\n'
            "exit 0\n"
        ))
        _write("sudo", (
            "#!/usr/bin/env bash\n"
            'while [ $# -gt 0 ]; do case "$1" in -u) shift 2 ;; -H|-n) shift ;; *) break ;; esac; done\n'
            'exec "$@"\n'
        ))
        return log_file, git_log, systemctl_log

    def test_update_script_execution_branches(self):
        """Execute deploy/update.sh in isolated mock environment to verify upgrade vs install decision."""
        import subprocess, tempfile, shutil
        td = tempfile.mkdtemp()
        try:
            log_file, git_log, systemctl_log = self._update_sh_mocks(td)
            env = os.environ.copy()
            env["PATH"] = f"{td}:{env.get('PATH', '')}"
            # WECHATBRIDGE_USER differs from whoami to verify sudo option consumption
            env.update({"WECHATBRIDGE_USER": "different_user_for_test", "PIPX_LOG": log_file,
                        "GIT_LOG": git_log, "SYSTEMCTL_LOG": systemctl_log,
                        "MOCK_PIPX_JSON_OK": "0", "MOCK_GIT_FAIL": "0"})

            # 1. Exact match in short output -> triggers upgrade
            if os.path.exists(log_file):
                os.remove(log_file)
            if os.path.exists(systemctl_log):
                os.remove(systemctl_log)
            env["MOCK_PIPX_SHORT"] = "wechatbridge-cli 1.6.0\nfoo 1.0"
            env["MOCK_PIPX_FULL"] = ""
            p = subprocess.run(["bash", self.script_path], env=env, capture_output=True, text=True)
            self.assertEqual(p.returncode, 0, p.stderr)
            with open(log_file, "r", encoding="utf-8") as f:
                self.assertIn("upgrade wechatbridge-cli", f.read())
            self.assertTrue(os.path.exists(systemctl_log))
            with open(systemctl_log, "r", encoding="utf-8") as f:
                slog = f.read()
                self.assertIn("list-units", slog)
                self.assertIn("restart", slog)

            # 2. Prefix mismatch in short output -> triggers install
            if os.path.exists(log_file):
                os.remove(log_file)
            if os.path.exists(systemctl_log):
                os.remove(systemctl_log)
            env["MOCK_PIPX_SHORT"] = "wechatbridge-foo 1.6.0\nwechatbridge 1.6.0"
            env["MOCK_PIPX_FULL"] = ""
            p = subprocess.run(["bash", self.script_path], env=env, capture_output=True, text=True)
            self.assertEqual(p.returncode, 0, p.stderr)
            with open(log_file, "r", encoding="utf-8") as f:
                self.assertIn("install wechatbridge-cli", f.read())
            self.assertTrue(os.path.exists(systemctl_log))
            with open(systemctl_log, "r", encoding="utf-8") as f:
                slog = f.read()
                self.assertIn("list-units", slog)
                self.assertIn("restart", slog)

            # 3. Exact match in full output -> triggers upgrade
            if os.path.exists(log_file):
                os.remove(log_file)
            if os.path.exists(systemctl_log):
                os.remove(systemctl_log)
            env["MOCK_PIPX_SHORT"] = ""
            env["MOCK_PIPX_FULL"] = "  package wechatbridge-cli 1.6.0, installed using Python 3.13.5\n"
            p = subprocess.run(["bash", self.script_path], env=env, capture_output=True, text=True)
            self.assertEqual(p.returncode, 0, p.stderr)
            with open(log_file, "r", encoding="utf-8") as f:
                self.assertIn("upgrade wechatbridge-cli", f.read())
            self.assertTrue(os.path.exists(systemctl_log))
            with open(systemctl_log, "r", encoding="utf-8") as f:
                slog = f.read()
                self.assertIn("list-units", slog)
                self.assertIn("restart", slog)

            # 4. Prefix mismatch in full output -> triggers install
            if os.path.exists(log_file):
                os.remove(log_file)
            if os.path.exists(systemctl_log):
                os.remove(systemctl_log)
            env["MOCK_PIPX_SHORT"] = ""
            env["MOCK_PIPX_FULL"] = "  package wechatbridge-foo 1.6.0, installed using Python 3.13.5\n"
            p = subprocess.run(["bash", self.script_path], env=env, capture_output=True, text=True)
            self.assertEqual(p.returncode, 0, p.stderr)
            with open(log_file, "r", encoding="utf-8") as f:
                self.assertIn("install wechatbridge-cli", f.read())
            self.assertTrue(os.path.exists(systemctl_log))
            with open(systemctl_log, "r", encoding="utf-8") as f:
                slog = f.read()
                self.assertIn("list-units", slog)
                self.assertIn("restart", slog)
            # 5. Install source: local path -> git pull --ff-only + pipx upgrade (never reinstall); PyPI name -> plain upgrade; broken source -> non-zero exit.
            repo = os.path.join(td, "repo")
            subprocess.run(["/usr/bin/git", "init", "-q", repo], check=True)
            src = '{"venvs": {"wechatbridge-cli": {"metadata": {"main_package": {"package_or_url": "%s"}}}}}'
            env.update({"MOCK_PIPX_SHORT": "wechatbridge-cli", "MOCK_PIPX_FULL": "", "MOCK_PIPX_JSON_OK": "1"})
            for s in (repo, f"file://{repo}"):
                [os.remove(f) for f in (log_file, git_log, systemctl_log) if os.path.exists(f)]
                env["MOCK_PIPX_JSON"] = src % s
                p = subprocess.run(["bash", self.script_path], env=env, capture_output=True, text=True)
                self.assertEqual(p.returncode, 0, p.stderr)
                self.assertIn("pull --ff-only", self._read_log(git_log))
                self.assertIn("upgrade wechatbridge-cli", self._read_log(log_file))
                self.assertNotIn("reinstall", self._read_log(log_file))
                self.assertIn("restart", self._read_log(systemctl_log))
            [os.remove(f) for f in (log_file, git_log, systemctl_log) if os.path.exists(f)]
            env["MOCK_PIPX_JSON"] = src % "wechatbridge-cli"
            p = subprocess.run(["bash", self.script_path], env=env, capture_output=True, text=True)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertFalse(os.path.exists(git_log))
            self.assertIn("upgrade wechatbridge-cli", self._read_log(log_file))
            for s, pulled in ((os.path.join(td, "nope"), False), (td, False), (repo, True)):
                [os.remove(f) for f in (log_file, git_log, systemctl_log) if os.path.exists(f)]
                env["MOCK_PIPX_JSON"] = src % s
                env["MOCK_GIT_FAIL"] = "1" if pulled else "0"
                p = subprocess.run(["bash", self.script_path], env=env, capture_output=True, text=True)
                self.assertNotEqual(p.returncode, 0)
                self.assertIn("ERROR", p.stderr)
                self.assertEqual("pull --ff-only" in self._read_log(git_log), pulled)
                self.assertNotIn("upgrade", self._read_log(log_file))
                self.assertFalse(os.path.exists(systemctl_log))
            # `pipx list --json` broken (empty / exit 1) -> pipx_metadata.json
            venv_dir = os.path.join(td, "pipx home", "venvs", "wechatbridge-cli")
            os.makedirs(venv_dir)
            with open(os.path.join(venv_dir, "pipx_metadata.json"), "w", encoding="utf-8") as f:
                f.write('{"main_package": {"package_or_url": "%s"}}' % repo)
            env.update({"PIPX_HOME": os.path.join(td, "pipx home"), "MOCK_GIT_FAIL": "0"})
            for js in ("", src % repo):
                [os.remove(f) for f in (log_file, git_log, systemctl_log) if os.path.exists(f)]
                if js: os.remove(os.path.join(venv_dir, "pipx_metadata.json"))
                env.update({"MOCK_PIPX_JSON": js, "MOCK_PIPX_JSON_OK": "0"})
                p = subprocess.run(["bash", self.script_path], env=env, capture_output=True, text=True)
                self.assertEqual(p.returncode, 0, p.stderr)
                self.assertIn("pull --ff-only", self._read_log(git_log))
                self.assertIn("upgrade wechatbridge-cli", self._read_log(log_file))
        finally:
            shutil.rmtree(td, ignore_errors=True)

    def test_update_script_non_root_user_systemd_zero_sudo(self):
        """Non-root update.sh auto-detects systemd --user (or --user) with zero sudo calls, and gracefully exits 0 without sudo."""
        import subprocess, tempfile, shutil
        td = tempfile.mkdtemp()
        try:
            log_file, git_log, systemctl_log = self._update_sh_mocks(td)
            sudo_log = os.path.join(td, "sudo.log")
            home_dir = os.path.join(td, "home_alice")
            user_unit_dir = os.path.join(home_dir, ".config", "systemd", "user")
            os.makedirs(user_unit_dir, exist_ok=True)

            for name, body in (
                ("id", '#!/usr/bin/env bash\nif [ "${1:-}" = "-u" ]; then echo 1000; exit 0; fi\nexec /usr/bin/id "$@"\n'),
                ("whoami", "#!/usr/bin/env bash\necho alice\n"),
                ("sudo", '#!/usr/bin/env bash\necho "$*" >> "$SUDO_LOG"\nexit 1\n'),
                ("systemctl", (
                    "#!/usr/bin/env bash\n"
                    'echo "$*" >> "$SYSTEMCTL_LOG"\n'
                    'if [ "${1:-}" = "--user" ] && [ "${2:-}" = "list-units" ]; then\n'
                    '  [ "${MOCK_USER_UNITS:-}" != "" ] && printf "%s\\n" "$MOCK_USER_UNITS"\n'
                    "  exit 0\n"
                    "fi\n"
                    "exit 0\n"
                )),
            ):
                p = os.path.join(td, name)
                with open(p, "w", encoding="utf-8") as f:
                    f.write(body)
                os.chmod(p, 0o755)

            env = os.environ.copy()
            env.pop("WECHATBRIDGE_USER", None)
            env.pop("WECHATBRIDGE_SERVICE", None)
            env.pop("XDG_CONFIG_HOME", None)
            env.update({
                "PATH": f"{td}:{env.get('PATH', '')}",
                "HOME": home_dir,
                "PIPX_LOG": log_file,
                "GIT_LOG": git_log,
                "SYSTEMCTL_LOG": systemctl_log,
                "SUDO_LOG": sudo_log,
                "MOCK_PIPX_SHORT": "wechatbridge-cli 1.22.0",
                "MOCK_PIPX_FULL": "",
                "MOCK_PIPX_JSON": '{"venvs": {"wechatbridge-cli": {"metadata": {"main_package": {"package_or_url": "wechatbridge-cli"}}}}}',
                "MOCK_PIPX_JSON_OK": "1",
                "MOCK_USER_UNITS": "wechatbridge.service loaded active running",
            })

            # 1) Auto-detected user unit (and explicit --user): zero sudo calls, --user restart, user journalctl hint;
            #    snapshot, bare @.service template, and not-found units must NOT be restarted.
            env["MOCK_USER_UNITS"] = "\n".join([
                "wechatbridge.service loaded active running",
                "wechatbridge-memory-snapshot.service loaded inactive dead",
                "wechatbridge@.service loaded inactive dead",
                "● wechatbridge-gone.service not-found inactive dead",
            ])
            for extra_args in ([], ["--user"]):
                for lf in (log_file, systemctl_log, sudo_log):
                    if os.path.exists(lf):
                        os.remove(lf)
                proc = subprocess.run(
                    ["bash", self.script_path, *extra_args],
                    env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                    start_new_session=True,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(self._read_log(sudo_log), "", f"unexpected sudo call for args={extra_args}")
                slog = self._read_log(systemctl_log)
                self.assertIn("--user restart wechatbridge.service", slog)
                self.assertNotIn("restart wechatbridge-memory-snapshot.service", slog)
                self.assertNotIn("restart wechatbridge@.service", slog)
                self.assertNotIn("restart wechatbridge-gone.service", slog)
                self.assertIn("journalctl --user -u wechatbridge -f", proc.stdout)

            # 2) Unit file on disk (~/.config/systemd/user/wechatbridge.service) even when list-units is empty: zero sudo calls;
            #    bare @.service + snapshot unit on disk must not be restarted.
            env["MOCK_USER_UNITS"] = ""
            disk_unit = os.path.join(user_unit_dir, "wechatbridge.service")
            bare_tpl = os.path.join(user_unit_dir, "wechatbridge@.service")
            snap_unit = os.path.join(user_unit_dir, "wechatbridge-memory-snapshot.service")
            for p_u in (disk_unit, bare_tpl, snap_unit):
                with open(p_u, "w", encoding="utf-8") as f:
                    f.write("[Service]\nExecStart=%h/.local/bin/wechatbridge\n")
            for lf in (log_file, systemctl_log, sudo_log):
                if os.path.exists(lf):
                    os.remove(lf)
            proc_disk = subprocess.run(
                ["bash", self.script_path],
                env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                start_new_session=True,
            )
            self.assertEqual(proc_disk.returncode, 0, proc_disk.stderr)
            self.assertEqual(self._read_log(sudo_log), "")
            slog_disk = self._read_log(systemctl_log)
            self.assertIn("--user restart wechatbridge.service", slog_disk)
            self.assertNotIn("wechatbridge@.service", slog_disk)
            self.assertNotIn("wechatbridge-memory-snapshot.service", slog_disk)
            os.remove(disk_unit)

            # 3) Only bare template + snapshot on disk & no passwordless sudo in non-interactive shell:
            #    must NOT hijack auto mode into user restart and must exit 0 cleanly without sudo systemctl restart.
            for lf in (log_file, systemctl_log, sudo_log):
                if os.path.exists(lf):
                    os.remove(lf)
            proc2 = subprocess.run(
                ["bash", self.script_path],
                env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                start_new_session=True,
            )
            self.assertEqual(proc2.returncode, 0, proc2.stderr)
            self.assertNotIn("systemctl", self._read_log(sudo_log))
            self.assertNotIn("restart wechatbridge", self._read_log(systemctl_log))
            self.assertIn("systemctl --user restart wechatbridge", proc2.stdout)
            os.remove(bare_tpl)
            os.remove(snap_unit)

            # 4) Explicit --system without passwordless sudo in detached non-interactive mode: prints sudo/system hints (never --user).
            proc_sys = subprocess.run(
                ["bash", self.script_path, "--system"],
                env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                start_new_session=True,
            )
            self.assertEqual(proc_sys.returncode, 0, proc_sys.stderr)
            self.assertIn("sudo systemctl restart wechatbridge", proc_sys.stdout)
            self.assertIn("sudo journalctl -u wechatbridge -f", proc_sys.stdout)
            self.assertNotIn("--user", proc_sys.stdout)

            # 5) Malicious WECHATBRIDGE_USER / WECHATBRIDGE_SERVICE rejected with exit 2 and zero command injection.
            pwn_path = os.path.join(td, "pwn")
            bad_env = env.copy()
            bad_env["WECHATBRIDGE_USER"] = f"a; touch {pwn_path}"
            proc_bad_user = subprocess.run(
                ["bash", self.script_path],
                env=bad_env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                start_new_session=True,
            )
            self.assertEqual(proc_bad_user.returncode, 2)
            self.assertFalse(os.path.exists(pwn_path), "command injection must not execute")

            bad_svc_env = env.copy()
            bad_svc_env["WECHATBRIDGE_SERVICE"] = "--evil-flag"
            proc_bad_svc = subprocess.run(
                ["bash", self.script_path, "--user"],
                env=bad_svc_env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                start_new_session=True,
            )
            self.assertEqual(proc_bad_svc.returncode, 2)
        finally:
            shutil.rmtree(td, ignore_errors=True)

class _FakeAgyProc:
    def __init__(self, stdout: str, stderr: str, rc: int = 0, pid: int = 4242):
        self._stdout = stdout.encode("utf-8")
        self._stderr = stderr.encode("utf-8")
        self.returncode = rc
        self.pid = pid

    async def communicate(self):
        return self._stdout, self._stderr

    def kill(self):
        pass


class TestAgyStreamRetry(unittest.IsolatedAsyncioTestCase):
    """Test agy runner retry behavior for stream interruption and cascade timeouts."""

    def setUp(self):
        from wechatbridge.config import config

        self.td = tempfile.mkdtemp(prefix="wb-agy-retry-")
        self._patchers = [
            mock.patch.object(config, "session_base_dir", self.td),
        ]
        for p in self._patchers:
            p.start()

    def tearDown(self):
        for p in self._patchers:
            p.stop()
        shutil.rmtree(self.td, ignore_errors=True)

    def test_is_transient_stream_error_helper(self):
        from wechatbridge.agy import _is_transient_stream_error

        self.assertIsNone(_is_transient_stream_error(""))
        self.assertEqual(_is_transient_stream_error("timeout waiting for cascade"), "cascade")
        self.assertEqual(_is_transient_stream_error("timeout waiting for response"), "cascade")
        self.assertEqual(
            _is_transient_stream_error("subscriber fell behind updates, stalled for 8s"),
            "stream",
        )
        self.assertEqual(_is_transient_stream_error("conversation update stream failed"), "stream")
        self.assertEqual(_is_transient_stream_error("connection to the agent was interrupted"), "stream")
        self.assertIsNone(_is_transient_stream_error("package wechatbridge-cli 1.6.0, installed using Python 3.13.5"))
        self.assertIsNone(_is_transient_stream_error("some random error"))

    async def test_stream_interrupted_retries_and_recovers(self):
        from wechatbridge import agy as agy_mod

        calls = 0
        stream_err = (
            "Error: the connection to the agent was interrupted before the response finished: "
            "subscriber fell behind updates, stalled for 8s"
        )

        async def spawn(*_a, **_k):
            nonlocal calls
            calls += 1
            if calls == 1:
                return _FakeAgyProc("", stream_err, rc=1)
            return _FakeAgyProc("hello from retry", "", rc=0)

        with mock.patch("asyncio.create_subprocess_exec", side_effect=spawn), \
             mock.patch.object(agy_mod, "terminate_process", new=AsyncMock()), \
             mock.patch.object(agy_mod.asyncio, "sleep", new=AsyncMock()) as mock_sleep:
            display, arts = await agy_mod.run_agy("hi")

        self.assertEqual(calls, 2)
        self.assertEqual(display, "hello from retry")
        self.assertEqual(arts, [])
        mock_sleep.assert_awaited_once_with(3)

    async def test_stream_interrupted_retry_fails_returns_stream_interrupted_copy(self):
        from wechatbridge import agy as agy_mod

        calls = 0
        stream_err = (
            "Error: the connection to the agent was interrupted before the response finished: "
            "subscriber fell behind updates, stalled for 8s"
        )

        async def spawn(*_a, **_k):
            nonlocal calls
            calls += 1
            return _FakeAgyProc("", stream_err, rc=1)

        with mock.patch("asyncio.create_subprocess_exec", side_effect=spawn), \
             mock.patch.object(agy_mod, "terminate_process", new=AsyncMock()), \
             mock.patch.object(agy_mod.asyncio, "sleep", new=AsyncMock()) as mock_sleep:
            display, arts = await agy_mod.run_agy("hi")

        self.assertEqual(calls, 2)
        self.assertEqual(arts, [])
        self.assertIn("助手连接中断", display)
        self.assertIn("🔴", display)
        self.assertIn("/new", display)
        mock_sleep.assert_awaited_once_with(3)

    async def test_stream_interrupted_retry_timeout_returns_stream_interrupted_copy(self):
        from wechatbridge import agy as agy_mod

        calls = 0
        stream_err = (
            "Error: the connection to the agent was interrupted before the response finished: "
            "subscriber fell behind updates, stalled for 8s"
        )

        class _TimeoutProc(_FakeAgyProc):
            async def communicate(self):
                raise asyncio.TimeoutError()

        async def spawn(*_a, **_k):
            nonlocal calls
            calls += 1
            if calls == 1:
                return _FakeAgyProc("", stream_err, rc=1)
            return _TimeoutProc("", "", rc=0)

        mock_term = AsyncMock()
        with mock.patch("asyncio.create_subprocess_exec", side_effect=spawn), \
             mock.patch.object(agy_mod, "terminate_process", new=mock_term), \
             mock.patch.object(agy_mod.asyncio, "sleep", new=AsyncMock()):
            display, arts = await agy_mod.run_agy("hi")

        self.assertEqual(calls, 2)
        self.assertEqual(arts, [])
        self.assertIn("助手连接中断", display)
        mock_term.assert_awaited_once()

    async def test_cascade_timeout_retries_and_fails_with_cascade_copy(self):
        from wechatbridge import agy as agy_mod

        calls = 0
        cascade_err = "Timeout waiting for cascade response"

        async def spawn(*_a, **_k):
            nonlocal calls
            calls += 1
            return _FakeAgyProc("", cascade_err, rc=1)

        with mock.patch("asyncio.create_subprocess_exec", side_effect=spawn), \
             mock.patch.object(agy_mod, "terminate_process", new=AsyncMock()), \
             mock.patch.object(agy_mod.asyncio, "sleep", new=AsyncMock()) as mock_sleep:
            display, arts = await agy_mod.run_agy("hi")

        self.assertEqual(calls, 2)
        self.assertEqual(arts, [])
        self.assertIn("模型响应超时", display)
        mock_sleep.assert_not_awaited()


class TestAgyInlineMediaBudgetAutoNewSession(unittest.IsolatedAsyncioTestCase):
    """agy 1.5.31 内联媒体预算超限 -> 自动新会话重试一次（argv 不带 -c）。

    回归：旧会话媒体累积超过 inline cap 后续聊（-c）必然失败。命中真实 agy
    措辞后必须：回收首轮进程组、只清 .initialized.agy（保留旧历史/附件/
    prefs.json/mode/其它后端标记），以不含 -c 的新会话 argv 重试一次，并
    保留 --model/--mode/--add-dir 与原始 prompt/附件 @路径。
    """

    BUDGET_ERR_MAIN = (
        "Error: request inline media budget exceeded: this conversation's "
        "inline media is over the cap"
    )
    BUDGET_ERR_CAP = "Error: exceeds remaining inline media budget (cap 1048576)"
    BUDGET_ERR_TEMPLATE = "Error: exceeds remaining inline media budget (cap %d)"

    def setUp(self):
        from wechatbridge.config import config

        self.td = tempfile.mkdtemp(prefix="wb-agy-budget-")
        self._patchers = [
            mock.patch.object(config, "session_base_dir", self.td),
            # Isolate host credential paths: ensure_gemini_dir reads
            # ~/.gemini/... via expanduser — redirect HOME into the tmp dir.
            mock.patch.dict(
                os.environ,
                {"HOME": self.td, "WECHATBRIDGE_HOST_HOME": self.td},
                clear=False,
            ),
            mock.patch.object(
                config, "agy_scratch_dir", os.path.join(self.td, "scratch")
            ),
        ]
        for p in self._patchers:
            p.start()

    def tearDown(self):
        for p in self._patchers:
            p.stop()
        shutil.rmtree(self.td, ignore_errors=True)

    def _prepare_continuation(self):
        """Create a NOT-first agy session: .initialized.agy + other-backend
        marker + old history + attachment + prefs (model/mode/add_dirs)."""
        from wechatbridge.workspace import ensure_session_dir
        from wechatbridge.runner_common import save_prefs

        sess = ensure_session_dir()
        for name in (".initialized.agy", ".initialized.grok"):
            with open(os.path.join(sess, name), "w") as f:
                f.write("1")
        hist_dir = os.path.join(sess, ".gemini", "antigravity-cli")
        os.makedirs(hist_dir, exist_ok=True)
        hist = os.path.join(hist_dir, "conversations.json")
        with open(hist, "w", encoding="utf-8") as f:
            json.dump({"old": "history"}, f)
        att_dir = os.path.join(sess, "uploads")
        os.makedirs(att_dir, exist_ok=True)
        att = os.path.join(att_dir, "photo.png")
        with open(att, "wb") as f:
            f.write(b"fake png bytes for test")
        save_prefs({
            "backend": "agy",
            "model": "gemini-4-neon-high",
            "effort": "",
            "mode": "plan",
            "add_dirs": [att_dir],
        })
        return sess, hist, att, att_dir

    def test_predicate_covers_both_real_wordings_only(self):
        """Narrow predicate: both real agy 1.5.31 wordings match (and classify
        PAYLOAD_TOO_LARGE); the Go template string `(cap %d)` never matches."""
        from wechatbridge.agy import _is_inline_media_budget_exceeded
        from wechatbridge.formatting import _classify_cli_error
        from wechatbridge.result import ErrorCategory

        self.assertTrue(_is_inline_media_budget_exceeded(self.BUDGET_ERR_MAIN))
        self.assertTrue(_is_inline_media_budget_exceeded(self.BUDGET_ERR_CAP))
        self.assertEqual(
            _classify_cli_error(self.BUDGET_ERR_MAIN, backend="agy"),
            ErrorCategory.PAYLOAD_TOO_LARGE,
        )
        self.assertEqual(
            _classify_cli_error(self.BUDGET_ERR_CAP, backend="agy"),
            ErrorCategory.PAYLOAD_TOO_LARGE,
        )
        # 空 stderr 不触发；Go 模板串 (cap %d) 绝不匹配、绝不归类为超限
        self.assertFalse(_is_inline_media_budget_exceeded(""))
        self.assertFalse(_is_inline_media_budget_exceeded(self.BUDGET_ERR_TEMPLATE))
        self.assertNotEqual(
            _classify_cli_error(self.BUDGET_ERR_TEMPLATE, backend="agy"),
            ErrorCategory.PAYLOAD_TOO_LARGE,
        )

    async def test_main_regression_continuation_budget_error_retries_fresh(self):
        """主回归：续聊命中主措辞且首轮 stdout 非空 -> 新会话重试一次成功：
        argv 无 -c、保留参数/附件 @路径/旧历史/prefs/mode/其它后端标记、
        mark_initialized、前置 <=90 字节通知、记忆入库且 epoch 未变。"""
        from wechatbridge import agy as agy_mod
        from wechatbridge.formatting import format_notice
        from wechatbridge.runner_common import load_prefs
        from wechatbridge.result import RunStatus

        sess, hist, att, att_dir = self._prepare_continuation()
        prompt = f"请分析 @{att} 的内容并总结要点"

        procs = []
        calls = []
        # 重试期间新生成的产物：stdout 不含任何链接，只能靠 fallback 扫描提取
        retry_pdf = os.path.join(sess, "retry_report.pdf")

        async def spawn(*args, **_k):
            calls.append(list(args))
            if len(calls) == 1:
                # 首轮：续聊（-c）、非零退出、主措辞，且 stdout 非空（仍须触发）
                proc = _FakeAgyProc(
                    "partial output before the error", self.BUDGET_ERR_MAIN, rc=1
                )
            else:
                with open(retry_pdf, "wb") as f:
                    f.write(b"%PDF-1.4 fake report for fallback scan")
                proc = _FakeAgyProc("新会话回答完成", "", rc=0)
            procs.append(proc)
            return proc

        mock_term = AsyncMock()
        real_clear = agy_mod.clear_initialized
        clear_calls = []

        def _spy_clear(session_dir, backend=""):
            clear_calls.append((session_dir, backend))
            return real_clear(session_dir, backend=backend)

        with mock.patch("asyncio.create_subprocess_exec", side_effect=spawn), \
             mock.patch.object(agy_mod, "terminate_process", new=mock_term), \
             mock.patch.object(agy_mod, "clear_initialized", new=_spy_clear):
            res = await agy_mod.run_agy(prompt)

        # --- 恰好重试一次，且重试 argv 为全新会话（无 -c）------------------
        self.assertEqual(len(calls), 2)
        first_argv, retry_argv = calls[0], calls[1]
        self.assertIn("-c", first_argv)  # 首轮确实是续聊
        self.assertNotIn("-c", retry_argv)  # 重试必须是全新会话
        self.assertEqual(retry_argv[-2:], ["-p", prompt])  # 原始 prompt/附件 @路径保留
        self.assertIn("--model", retry_argv)
        self.assertEqual(
            retry_argv[retry_argv.index("--model") + 1], "gemini-4-neon-high"
        )
        self.assertIn("--mode", retry_argv)
        self.assertEqual(retry_argv[retry_argv.index("--mode") + 1], "plan")
        self.assertIn("--add-dir", retry_argv)
        self.assertEqual(
            retry_argv[retry_argv.index("--add-dir") + 1], os.path.realpath(att_dir)
        )

        # --- 进入重试前回收首轮进程组（graceful=False, pgid=首轮 pid）------
        mock_term.assert_awaited_once_with(procs[0], graceful=False, pgid=procs[0].pid)

        # --- 只清 .initialized.agy；旧历史/附件/prefs/mode/其它后端标记保留 --
        self.assertEqual(clear_calls, [(sess, "agy")])
        self.assertTrue(os.path.exists(os.path.join(sess, ".initialized.agy")))
        self.assertTrue(os.path.exists(os.path.join(sess, ".initialized.grok")))
        self.assertTrue(os.path.exists(hist))  # 旧会话历史未删
        self.assertTrue(os.path.exists(att))  # 附件未删
        prefs = load_prefs()
        self.assertEqual(prefs.get("mode"), "plan")  # planning mode 未被清
        self.assertEqual(prefs.get("model"), "gemini-4-neon-high")

        # --- 结果形态：前置 <=90 字节新会话通知 + OK + continued=False ------
        self.assertIs(res.status, RunStatus.OK)
        self.assertFalse(res.continued)
        notice = format_notice("已开启新会话", "旧对话媒体超限，旧上下文未继承。")
        self.assertLessEqual(len(notice.encode("utf-8")), 90)
        self.assertTrue(res.text.startswith(notice))
        self.assertIn("新会话回答完成", res.text)

        # --- 重试期间新生成的产物被 fallback 扫描提取（stdout 无链接）------
        self.assertIn(
            (os.path.basename(retry_pdf), os.path.realpath(retry_pdf)),
            res.artifacts,
        )

        # --- 记忆入库且 epoch 未变：普通 OK 回合（continued=0）落库，
        #     epoch floor 绝不推进（不同于 /new 的 epoch_boundary）。--------
        from wechatbridge import memory as mm, memory_store as ms
        from wechatbridge.postrun import (
            TurnRecord, start_background_worker, shutdown_background,
        )

        mem_td = tempfile.mkdtemp(prefix="wb-agy-budget-mem-")
        self.addCleanup(shutil.rmtree, mem_td, ignore_errors=True)
        # LIFO 清理：先关 SQLite 连接，再删临时目录
        self.addCleanup(ms.close_all_memory_connections)
        mem_db = os.path.join(mem_td, "memory.db")
        with mock.patch.object(ms, "memory_dir", lambda instance=None: mem_td), \
             mock.patch.object(
                 ms, "db_path_for_instance", lambda instance=None: mem_db
             ), \
             mock.patch.object(mm.config, "memory_enabled", True):
            ms.init_db(mem_db)
            ms.reset_epoch_floor()
            epoch_before = ms.current_epoch()
            start_background_worker(maxsize=8)
            try:
                mrec = TurnRecord(
                    user_text=prompt, run_result=res, backend="agy", send_ok=True,
                )
                mm._post_run_hook(mrec)
                for _ in range(200):
                    if ms.get_connection().execute(
                        "SELECT COUNT(*) FROM turns"
                    ).fetchone()[0] >= 1:
                        break
                    await asyncio.sleep(0.01)
            finally:
                await shutdown_background(timeout=2)
            rows = ms.get_connection().execute(
                "SELECT user_text, reply_text, continued, epoch FROM turns"
            ).fetchall()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0][0], prompt)
            self.assertIn("新会话回答完成", rows[0][1])
            self.assertEqual(rows[0][2], 0)  # continued=0：新会话而非续聊
            self.assertEqual(ms.current_epoch(), epoch_before)  # epoch 未推进

    async def test_second_wording_classifies_and_triggers_retry(self):
        """第二种真实措辞 (cap <数字>)：归类 PAYLOAD_TOO_LARGE 且续聊时触发
        一次新会话重试。"""
        from wechatbridge import agy as agy_mod
        from wechatbridge.result import RunStatus

        sess = self._prepare_continuation()[0]
        calls = []

        async def spawn(*args, **_k):
            calls.append(list(args))
            if len(calls) == 1:
                return _FakeAgyProc("", self.BUDGET_ERR_CAP, rc=1)
            return _FakeAgyProc("retry ok", "", rc=0)

        with mock.patch("asyncio.create_subprocess_exec", side_effect=spawn), \
             mock.patch.object(agy_mod, "terminate_process", new=AsyncMock()):
            res = await agy_mod.run_agy("继续分析")

        self.assertEqual(len(calls), 2)
        self.assertNotIn("-c", calls[1])
        self.assertIs(res.status, RunStatus.OK)
        self.assertIn("retry ok", res.text)
        self.assertIn("已开启新会话", res.text)
        self.assertTrue(os.path.exists(os.path.join(sess, ".initialized.agy")))

    async def test_template_cap_percent_d_does_not_retry(self):
        """Go 模板串 (cap %d) 出现在续聊 stderr：普通错误、恰好一次调用、
        会话标记不被清除。"""
        from wechatbridge import agy as agy_mod

        sess = self._prepare_continuation()[0]
        calls = []

        async def spawn(*args, **_k):
            calls.append(list(args))
            return _FakeAgyProc("", self.BUDGET_ERR_TEMPLATE, rc=1)

        with mock.patch("asyncio.create_subprocess_exec", side_effect=spawn), \
             mock.patch.object(agy_mod, "terminate_process", new=AsyncMock()):
            res = await agy_mod.run_agy("继续分析")

        self.assertEqual(len(calls), 1, "template string must never trigger retry")
        self.assertFalse(res.ok)
        self.assertTrue(os.path.exists(os.path.join(sess, ".initialized.agy")))

    async def test_retry_failure_is_payload_too_large_no_loop_with_notice(self):
        """重试仍失败（即便 stdout 非空也不算成功）：PAYLOAD_TOO_LARGE、
        恰好一次不循环、不 mark_initialized、错误文本前加新会话通知。"""
        from wechatbridge import agy as agy_mod
        from wechatbridge.formatting import format_notice
        from wechatbridge.result import ErrorCategory, RunStatus

        sess = self._prepare_continuation()[0]
        calls = []

        async def spawn(*args, **_k):
            calls.append(list(args))
            if len(calls) == 1:
                return _FakeAgyProc("partial", self.BUDGET_ERR_MAIN, rc=1)
            # 重试也失败，且 stdout 非空——绝不能当成功
            return _FakeAgyProc("retry stdout too", self.BUDGET_ERR_CAP, rc=1)

        with mock.patch("asyncio.create_subprocess_exec", side_effect=spawn), \
             mock.patch.object(agy_mod, "terminate_process", new=AsyncMock()):
            res = await agy_mod.run_agy("继续分析")

        self.assertEqual(len(calls), 2, "exactly one retry, never a loop")
        self.assertIs(res.status, RunStatus.ERROR)
        self.assertEqual(res.error_category, ErrorCategory.PAYLOAD_TOO_LARGE)
        notice = format_notice("已开启新会话", "旧对话媒体超限，旧上下文未继承。")
        self.assertTrue(res.text.startswith(notice))
        self.assertIn("请求内容过大", res.text)
        self.assertNotIn("retry stdout too", res.text)  # 非零退出不当成功回复
        # 失败重试不 mark_initialized；其它后端标记仍保留
        self.assertFalse(os.path.exists(os.path.join(sess, ".initialized.agy")))
        self.assertTrue(os.path.exists(os.path.join(sess, ".initialized.grok")))

    async def test_retry_empty_rc0_stays_empty_unmarked_no_loop(self):
        """重试 rc=0 但 stdout 为空/纯 ANSI：RunStatus.EMPTY、恰好 2 次调用
        （绝不循环）、不 mark_initialized（预算路径已清且未重新标记）。"""
        from wechatbridge import agy as agy_mod
        from wechatbridge.result import RunStatus

        sess = self._prepare_continuation()[0]
        calls = []

        async def spawn(*args, **_k):
            calls.append(list(args))
            if len(calls) == 1:
                return _FakeAgyProc("", self.BUDGET_ERR_MAIN, rc=1)
            # 重试成功退出但输出纯 ANSI -> cleaned 为空 -> EMPTY
            return _FakeAgyProc("\x1b[32m\x1b[0m", "", rc=0)

        with mock.patch("asyncio.create_subprocess_exec", side_effect=spawn), \
             mock.patch.object(agy_mod, "terminate_process", new=AsyncMock()):
            res = await agy_mod.run_agy("继续分析")

        self.assertEqual(len(calls), 2, "exactly one retry, never a loop")
        self.assertIs(res.status, RunStatus.EMPTY)
        # EMPTY 不 mark_initialized：.initialized.agy 已被清除且未重新标记
        self.assertFalse(os.path.exists(os.path.join(sess, ".initialized.agy")))

    async def test_first_message_never_retries(self):
        """first=True（无 .initialized.agy）：预算超限也不重试——没有旧会话
        可重置；恰好一次调用、无 -c、不 mark。"""
        from wechatbridge import agy as agy_mod
        from wechatbridge.result import ErrorCategory
        from wechatbridge.workspace import ensure_session_dir

        sess = ensure_session_dir()  # 全新会话 -> first=True
        calls = []

        async def spawn(*args, **_k):
            calls.append(list(args))
            return _FakeAgyProc("partial", self.BUDGET_ERR_MAIN, rc=1)

        with mock.patch("asyncio.create_subprocess_exec", side_effect=spawn), \
             mock.patch.object(agy_mod, "terminate_process", new=AsyncMock()):
            res = await agy_mod.run_agy("第一条消息")

        self.assertEqual(len(calls), 1, "first message must never retry")
        self.assertNotIn("-c", calls[0])
        self.assertEqual(res.error_category, ErrorCategory.PAYLOAD_TOO_LARGE)
        self.assertFalse(os.path.exists(os.path.join(sess, ".initialized.agy")))

    async def test_plain_413_and_stdout_mention_do_not_trigger(self):
        """普通 HTTP 413（stderr 承载，真实形态）行为不变（单次调用、会话
        不清、无新会话通知）；预算措辞只出现在 stdout（stderr 干净）时也不
        触发新会话重试。"""
        from wechatbridge import agy as agy_mod
        from wechatbridge.formatting import format_notice
        from wechatbridge.result import ErrorCategory

        sess = self._prepare_continuation()[0]
        calls = []
        responses = [
            # (a) 普通 413：错误文本在 stderr（真实形态），绝不触发预算重试
            ("", "Error: status 413: request payload size exceeds the limit", 1),
            # (b) 预算措辞只在 stdout（stderr 干净）：同样不触发
            ("request inline media budget exceeded", "", 1),
        ]

        async def spawn(*args, **_k):
            calls.append(list(args))
            out, err, rc = responses[len(calls) - 1]
            return _FakeAgyProc(out, err, rc=rc)

        with mock.patch("asyncio.create_subprocess_exec", side_effect=spawn), \
             mock.patch.object(agy_mod, "terminate_process", new=AsyncMock()):
            res1 = await agy_mod.run_agy("继续分析")
            self.assertEqual(len(calls), 1, "plain 413 must spawn exactly once")
            res2 = await agy_mod.run_agy("继续分析")

        # (a) 普通 413：行为不变——单次调用、PAYLOAD_TOO_LARGE、会话未清、无通知
        self.assertEqual(len(calls), 2, "one spawn per run_agy call")
        self.assertEqual(res1.error_category, ErrorCategory.PAYLOAD_TOO_LARGE)
        self.assertTrue(os.path.exists(os.path.join(sess, ".initialized.agy")))
        notice = format_notice("已开启新会话", "旧对话媒体超限，旧上下文未继承。")
        self.assertFalse(res1.text.startswith(notice))
        # (b) stdout 提及预算措辞（stderr 干净）：不触发重试、无新会话通知
        self.assertFalse(res2.ok)
        self.assertFalse(res2.text.startswith(notice))

    async def test_timeout_reaps_first_and_retry_process_groups(self):
        """重试超时：首轮进程组先以 graceful=False+pgid 回收；重试进程以
        graceful=True 回收；返回 TIMEOUT 卡片并前置新会话通知。"""
        from wechatbridge import agy as agy_mod
        from wechatbridge.formatting import format_notice
        from wechatbridge.result import RunStatus

        self._prepare_continuation()
        procs = []

        class _TimeoutProc(_FakeAgyProc):
            async def communicate(self):
                raise asyncio.TimeoutError()

        async def spawn(*args, **_k):
            if len(procs) == 0:
                proc = _FakeAgyProc("partial", self.BUDGET_ERR_MAIN, rc=1)
            else:
                proc = _TimeoutProc("", "", rc=0)
            procs.append(proc)
            return proc

        mock_term = AsyncMock()
        with mock.patch("asyncio.create_subprocess_exec", side_effect=spawn), \
             mock.patch.object(agy_mod, "terminate_process", new=mock_term):
            res = await agy_mod.run_agy("继续分析")

        self.assertEqual(len(procs), 2)
        self.assertIs(res.status, RunStatus.TIMEOUT)
        notice = format_notice("已开启新会话", "旧对话媒体超限，旧上下文未继承。")
        self.assertTrue(res.text.startswith(notice))
        self.assertIn("处理超时", res.text)
        self.assertEqual(len(mock_term.await_args_list), 2)
        first_call = mock_term.await_args_list[0]
        self.assertIs(first_call.args[0], procs[0])
        self.assertEqual(first_call.kwargs, {"graceful": False, "pgid": procs[0].pid})
        retry_call = mock_term.await_args_list[1]
        self.assertIs(retry_call.args[0], procs[1])
        self.assertTrue(retry_call.kwargs.get("graceful"))

    async def test_cancel_reaps_retry_group_and_reraises(self):
        """重试被取消：重试进程以 graceful=False 回收，CancelledError 重抛；
        首轮进程组已在重试前以 pgid 回收；外层对 process=None 的回收是空操作。"""
        from wechatbridge import agy as agy_mod

        self._prepare_continuation()
        procs = []

        class _CancelProc(_FakeAgyProc):
            async def communicate(self):
                raise asyncio.CancelledError()

        async def spawn(*args, **_k):
            if len(procs) == 0:
                proc = _FakeAgyProc("partial", self.BUDGET_ERR_MAIN, rc=1)
            else:
                proc = _CancelProc("", "", rc=0)
            procs.append(proc)
            return proc

        mock_term = AsyncMock()
        with mock.patch("asyncio.create_subprocess_exec", side_effect=spawn), \
             mock.patch.object(agy_mod, "terminate_process", new=mock_term):
            with self.assertRaises(asyncio.CancelledError):
                await agy_mod.run_agy("继续分析")

        self.assertEqual(len(procs), 2)
        # 三次回收：首轮（graceful=False+pgid）、重试（graceful=False）、
        # 外层 handler 对 process=None 的空操作（证明重试前置 None 生效）。
        self.assertEqual(len(mock_term.await_args_list), 3)
        first_call = mock_term.await_args_list[0]
        self.assertIs(first_call.args[0], procs[0])
        self.assertEqual(first_call.kwargs, {"graceful": False, "pgid": procs[0].pid})
        retry_call = mock_term.await_args_list[1]
        self.assertIs(retry_call.args[0], procs[1])
        self.assertFalse(retry_call.kwargs.get("graceful"))
        outer_call = mock_term.await_args_list[2]
        self.assertIsNone(outer_call.args[0])


class TestCanonicalAgyModel(unittest.TestCase):
    """canonical_agy_model never fabricates a model id agy doesn't ship."""

    def test_cases(self):
        from wechatbridge.runner_common import canonical_agy_model

        cases = [
            # shipped suffixed id wins over any effort (verbatim — the user
            # typed a concrete, existing id)
            ("gemini-4-neon-high", None, "gemini-4-neon-high"),
            ("gemini-4-neon-low", "high", "gemini-4-neon-low"),
            ("gemini-4-hydrogen-xhigh", "low", "gemini-4-hydrogen-xhigh"),
            # known family + level it does not ship -> clamp to the
            # family's highest shipped level (never pass the id through)
            ("gemini-4-carbon-xhigh", "low", "gemini-4-carbon-high"),
            ("gemini-4-carbon-xhigh", None, "gemini-4-carbon-high"),
            ("gemini-4-neon-max", None, "gemini-4-neon-xhigh"),
            # bare known family + valid effort -> shipped suffixed id
            ("gemini-4-neon", "low", "gemini-4-neon-low"),
            ("gemini-4-carbon", "  HIGH ", "gemini-4-carbon-high"),
            ("gemini-4-hydrogen", "xhigh", "gemini-4-hydrogen-xhigh"),
            # bare known family + no effort -> bare alias, agy resolves the
            # default level itself (no fabricated id)
            ("gemini-4-neon", None, "gemini-4-neon"),
            ("gemini-4-carbon", None, "gemini-4-carbon"),
            ("claude-sonnet-5-5", None, "claude-sonnet-5-5"),
            # bare known family + unshipped level -> clamp to highest
            # shipped level (never emit a nonexistent id)
            ("gemini-4-carbon", "xhigh", "gemini-4-carbon-high"),
            ("claude-opus-5-5", "max", "claude-opus-5-5-high"),
            ("gemini-4-hydrogen", "max", "gemini-4-hydrogen-xhigh"),
            # known family + unrecognized trailing word (typo'd level) ->
            # bare family alias, never the made-up id
            ("gemini-4-carbon-ultra", None, "gemini-4-carbon"),
            # unknown family + level suffix -> strip the suffix, pass the
            # base through the unknown-model path (never forward an
            # unverifiable suffixed id)
            ("other-model-xhigh", None, "other-model"),
            ("other-model-xhigh", "high", "other-model"),
            # bare unknown model -> verbatim pass-through; effort is NOT
            # folded (would fabricate an id)
            ("some-future-model", None, "some-future-model"),
            ("some-future-model", "bogus", "some-future-model"),
            ("other-model", "max", "other-model"),
            # empty / blank model -> ''
            ("", "high", ""),
            (None, "high", ""),
            ("   ", None, ""),
        ]
        for model, effort, expected in cases:
            with self.subTest(model=model, effort=effort):
                self.assertEqual(canonical_agy_model(model, effort), expected)

    def test_unknown_model_effort_drop_and_clamp_warn(self):
        """Non-silent: dropping effort on an unknown model, and clamping an
        unshipped level, must each emit a warning."""
        from wechatbridge.runner_common import canonical_agy_model

        with self.assertLogs("wechatbridge.runner", level="WARNING") as cm:
            self.assertEqual(
                canonical_agy_model("some-future-model", "max"),
                "some-future-model",
            )
        self.assertTrue(any("max" in m and "some-future-model" in m for m in cm.output))

        with self.assertLogs("wechatbridge.runner", level="WARNING") as cm:
            self.assertEqual(
                canonical_agy_model("gemini-4-carbon", "xhigh"),
                "gemini-4-carbon-high",
            )
        self.assertTrue(any("xhigh" in m for m in cm.output))

    def test_illegal_suffix_shapes_warn(self):
        """A stored model carrying a suffix agy doesn't ship must never go
        out verbatim; each shape warns."""
        from wechatbridge.runner_common import canonical_agy_model

        # known family + unshipped level suffix -> clamped id + warning
        with self.assertLogs("wechatbridge.runner", level="WARNING") as cm:
            self.assertEqual(
                canonical_agy_model("gemini-4-carbon-xhigh", None),
                "gemini-4-carbon-high",
            )
        self.assertTrue(
            any("xhigh" in m and "gemini-4-carbon-high" in m for m in cm.output)
        )

        # unknown family + level suffix -> stripped, base passed through,
        # separate effort dropped — all with warnings
        with self.assertLogs("wechatbridge.runner", level="WARNING") as cm:
            self.assertEqual(
                canonical_agy_model("other-model-xhigh", "high"),
                "other-model",
            )
        self.assertTrue(
            any("other-model" in m and "xhigh" in m for m in cm.output)
        )
        # ...and the separate effort is dropped with its own warning.
        # Assert the contract (a distinct warning naming the dropped effort
        # value and drop/ignore semantics), not the English wording or the
        # quote style around it.
        self.assertTrue(
            any(
                re.search(r"high", m)
                and re.search(r"ignor|drop|discard|not applied", m, re.I)
                for m in cm.output
            )
        )

        # known family + unrecognized trailing word -> bare family alias
        with self.assertLogs("wechatbridge.runner", level="WARNING") as cm:
            self.assertEqual(
                canonical_agy_model("gemini-4-carbon-ultra", None),
                "gemini-4-carbon",
            )
        self.assertTrue(
            any("ultra" in m and "gemini-4-carbon" in m for m in cm.output)
        )

    def test_model_suffix_overrides_stored_effort_warns(self):
        """A stored effort disagreeing with the model's own suffix must not
        be dropped silently: the verbatim id is kept and one WARNING names
        the ignored effort. A matching effort stays quiet."""
        from wechatbridge.runner_common import canonical_agy_model

        with self.assertLogs("wechatbridge.runner", level="WARNING") as cm:
            self.assertEqual(
                canonical_agy_model("gemini-4-carbon-high", "low"),
                "gemini-4-carbon-high",
            )
        self.assertTrue(
            any(
                re.search(r"low", m)
                and re.search(r"high", m)
                and re.search(r"not applied|ignor|drop|precedence", m, re.I)
                for m in cm.output
            )
        )

        # effort consistent with the suffix -> no warning noise
        with self.assertNoLogs("wechatbridge.runner", level="WARNING"):
            self.assertEqual(
                canonical_agy_model("gemini-4-carbon-high", "high"),
                "gemini-4-carbon-high",
            )

    # Expected `agy models` snapshot (ground truth 2026-12-03). Used when no
    # live `agy` binary is runnable (CI installs Python deps only). Keep it
    # in sync with `agy models` whenever the agy side changes.
    _EXPECTED_AGY_MODEL_IDS = frozenset({
        "claude-opus-5-5-high",
        "claude-opus-5-5-low",
        "claude-opus-5-5-medium",
        "claude-sonnet-5-5-high",
        "claude-sonnet-5-5-low",
        "claude-sonnet-5-5-medium",
        "gemini-4-carbon-high",
        "gemini-4-carbon-low",
        "gemini-4-carbon-medium",
        "gemini-4-hydrogen-high",
        "gemini-4-hydrogen-low",
        "gemini-4-hydrogen-medium",
        "gemini-4-hydrogen-xhigh",
        "gemini-4-neon-high",
        "gemini-4-neon-low",
        "gemini-4-neon-medium",
        "gemini-4-neon-xhigh",
    })

    def test_suffix_families_do_not_drift_from_agy_models(self):
        """Every suffixed id canonical_agy_model may emit must exist in the
        runtime `agy models` list (fallback: the checked-in snapshot above),
        so an upstream removal of a family/level turns this test red."""
        from wechatbridge.runner_common import (
            _AGY_DEFAULT_SUFFIXES,
            _AGY_FAMILY_SUFFIXES,
            _AGY_SUFFIX_FAMILIES,
        )

        live_ids = self._agy_model_ids_from_live_cli()
        if live_ids is not None:
            reference, source = set(live_ids), "`agy models` (live CLI)"
        else:
            reference, source = self._EXPECTED_AGY_MODEL_IDS, "checked-in snapshot"

        hardcoded_ids = set()
        for fam in _AGY_SUFFIX_FAMILIES:
            levels = _AGY_FAMILY_SUFFIXES.get(fam, _AGY_DEFAULT_SUFFIXES)
            hardcoded_ids.update(f"{fam}-{lvl}" for lvl in levels)

        missing = sorted(hardcoded_ids - reference)
        self.assertEqual(
            missing,
            [],
            msg=(
                f"hardcoded agy ids missing from {source}: {missing}; "
                "refresh _AGY_SUFFIX_FAMILIES/_AGY_FAMILY_SUFFIXES (and "
                "_EXPECTED_AGY_MODEL_IDS) against `agy models`"
            ),
        )

    @staticmethod
    def _agy_model_ids_from_live_cli() -> list[str] | None:
        """Return `agy models` ids, or None when agy is not runnable here
        (binary absent, guarded, or call failed)."""
        agy_bin = os.environ.get("AGY_BIN_PATH") or shutil.which("agy")
        if not agy_bin:
            return None
        try:
            proc = subprocess.run(
                [agy_bin, "models"],
                capture_output=True,
                text=True,
                timeout=60,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if proc.returncode != 0 or not proc.stdout.strip():
            return None
        from wechatbridge.agy import _parse_agy_model_ids

        ids = _parse_agy_model_ids(proc.stdout)
        return ids or None


class TestAgyModelFlag(unittest.IsolatedAsyncioTestCase):
    """run_agy argv contract: --model never carries a fabricated id; --effort
    is only emitted bare (no --model) for the effort-only path."""

    def setUp(self):
        from wechatbridge.config import config

        self.td = tempfile.mkdtemp(prefix="wb-agy-model-")
        self._patchers = [
            mock.patch.object(config, "session_base_dir", self.td),
            # Isolate host credential paths: ensure_gemini_dir reads
            # ~/.gemini/... via expanduser/HOST_HOME and run_agy scans
            # config.agy_scratch_dir — redirect all into the tmp dir.
            mock.patch.dict(
                os.environ,
                {"HOME": self.td, "WECHATBRIDGE_HOST_HOME": self.td},
                clear=False,
            ),
            mock.patch.object(
                config, "agy_scratch_dir", os.path.join(self.td, "scratch")
            ),
        ]
        for p in self._patchers:
            p.start()

    def tearDown(self):
        for p in self._patchers:
            p.stop()
        shutil.rmtree(self.td, ignore_errors=True)

    async def _argv_for(self, prefs: dict, user_id: str) -> list:
        from wechatbridge import agy as agy_mod
        from wechatbridge.runner_common import save_prefs

        save_prefs(prefs)
        captured = []

        async def spawn(*args, **_k):
            captured.append(list(args))
            return _FakeAgyProc("ok", "", rc=0)

        with mock.patch("asyncio.create_subprocess_exec", side_effect=spawn):
            await agy_mod.run_agy("hi")
        return captured[0]

    async def test_no_effort_flag_and_canonical_model(self):
        cases = [
            # bare known family + valid effort -> shipped suffixed id
            ({"backend": "agy", "model": "gemini-4-neon", "effort": "low", "mode": ""},
             "gemini-4-neon-low"),
            ({"backend": "agy", "model": "gemini-4-carbon", "effort": "high", "mode": ""},
             "gemini-4-carbon-high"),
            # bare known family, unshipped level -> clamps to shipped ceiling
            ({"backend": "agy", "model": "gemini-4-carbon", "effort": "xhigh", "mode": ""},
             "gemini-4-carbon-high"),
            # bare known family, no effort -> bare alias (agy resolves it)
            ({"backend": "agy", "model": "gemini-4-neon", "effort": "", "mode": ""},
             "gemini-4-neon"),
            # suffixed model + explicit effort -> model suffix wins
            ({"backend": "agy", "model": "gemini-4-neon-low", "effort": "high", "mode": ""},
             "gemini-4-neon-low"),
            # unknown model + effort -> verbatim, effort NOT folded, no flag
            ({"backend": "agy", "model": "some-future-model", "effort": "low", "mode": ""},
             "some-future-model"),
            # bare unknown model + no effort -> model passed through
            ({"backend": "agy", "model": "some-future-model", "effort": "", "mode": ""},
             "some-future-model"),
        ]
        for i, (prefs, expected_model) in enumerate(cases):
            with self.subTest(i=i, prefs=prefs):
                argv = await self._argv_for(prefs, f"u-agy-model-{i}")
                self.assertNotIn("--effort", argv)
                self.assertIn("--model", argv)
                self.assertEqual(argv[argv.index("--model") + 1], expected_model)

    async def test_effort_only_passes_effort_flag(self):
        """A stored effort without a model must still reach agy as bare --effort."""
        argv = await self._argv_for(
            {"backend": "agy", "model": "", "effort": "low", "mode": ""},
            "u-agy-effortonly",
        )
        self.assertNotIn("--model", argv)
        self.assertIn("--effort", argv)
        self.assertEqual(argv[argv.index("--effort") + 1], "low")

    async def test_no_model_bogus_effort_no_flags(self):
        argv = await self._argv_for(
            {"backend": "agy", "model": "", "effort": "bogus", "mode": ""},
            "u-agy-nomodel",
        )
        self.assertNotIn("--effort", argv)
        self.assertNotIn("--model", argv)

    async def test_agy_cmd_model_clears_legacy_effort_without_affecting_codex(self):
        """Explicit agy /model switch always clears legacy effort (exact/prefix/bare/unknown);
        codex /model keeps effort for non-suffixed models including *-max."""
        from wechatbridge import agy as agy_mod
        from wechatbridge import codex as codex_mod
        from wechatbridge.prefs import parse_model_effort
        from wechatbridge.result import RunResult, RunStatus
        from wechatbridge.runner_common import load_prefs, save_prefs

        # parse_model_effort preserves codex/grok 3-tier contract and guards bare suffixes
        self.assertEqual(parse_model_effort("gpt-5.1-codex-high"), ("gpt-5.1-codex", "high"))
        self.assertEqual(parse_model_effort("gpt-5.1-codex-max"), ("gpt-5.1-codex-max", None))
        self.assertEqual(parse_model_effort("-high"), ("-high", None))

        agy_models_out = RunResult(
            text=(
                "gemini-4-neon-xhigh\tGemini 4 Neon (XHigh)\n"
                "gemini-4-neon\tGemini 4 Neon\n"
                "gemini-4-carbon-high\tGemini 4 Carbon (High)\n"
                "some-future-model\tFuture\n"
            ),
            status=RunStatus.OK,
        )
        for query, expected_model in (
            ("gemini-4-neon-xhigh", "gemini-4-neon-xhigh"),
            ("gemini-4-neon", "gemini-4-neon"),
            ("some-future-model", "some-future-model"),
            ("gemini-4-carbon", "gemini-4-carbon-high"),
        ):
            with self.subTest(query=query):
                save_prefs({"backend": "agy", "model": "", "effort": "low", "mode": ""})
                with mock.patch.object(
                    agy_mod, "_run_agy_subcommand", new=AsyncMock(return_value=agy_models_out)
                ):
                    out = await agy_mod._cmd_model(query)
                self.assertIn("模型已切换", out)
                prefs = load_prefs()
                self.assertEqual(prefs["model"], expected_model)
                self.assertEqual(prefs["effort"], "")
                self.assertEqual(prefs["by_backend"]["agy"]["effort"], "")

        # Cross-backend boundary: codex keeps user effort when switching to non-suffixed / -max model
        save_prefs({"backend": "codex", "model": "", "effort": "low", "mode": ""})
        with mock.patch.object(
            codex_mod,
            "_fetch_codex_model_list",
            new=AsyncMock(return_value=["gpt-5.1-codex", "gpt-5.1-codex-max"]),
        ):
            out = await codex_mod._cmd_model("gpt-5.1-codex-max")
        self.assertIn("模型已切换", out)
        prefs = load_prefs()
        self.assertEqual(prefs["model"], "gpt-5.1-codex-max")
        self.assertEqual(prefs["effort"], "low")


class TestAuditHardeningFixes(unittest.IsolatedAsyncioTestCase):
    """Regression tests for deep-audit security and correctness fixes."""

    def setUp(self):
        from wechatbridge.config import config as cfg
        self._cfg = cfg
        self._tmp = tempfile.TemporaryDirectory()
        self.session_base = self._tmp.name
        self._orig_base = cfg.session_base_dir
        self._orig_backend = cfg.backend
        cfg.session_base_dir = self.session_base

    def tearDown(self):
        self._cfg.session_base_dir = self._orig_base
        self._cfg.backend = self._orig_backend
        self._tmp.cleanup()

    async def test_agy_send_artifacts_allows_session_dir_and_blocks_sensitive_or_hardlink(self):
        from wechatbridge import main as main_mod
        from wechatbridge.runner_common import ensure_session_dir

        self._cfg.backend = "agy"
        uid = "u-agy-sec"
        sdir = ensure_session_dir()

        # Normal artifact directly in session_dir (should be allowed)
        good_file = os.path.join(sdir, "report.pdf")
        with open(good_file, "wb") as f:
            f.write(b"%PDF-1.4 ok")

        # Normal artifact in .gemini/antigravity-cli/scratch (should be allowed)
        scratch_dir = os.path.join(sdir, ".gemini", "antigravity-cli", "scratch")
        os.makedirs(scratch_dir, exist_ok=True)
        scratch_file = os.path.join(scratch_dir, "chart.png")
        with open(scratch_file, "wb") as f:
            f.write(b"PNGDATA")

        # Sensitive files inside session_dir (must be blocked)
        prefs_file = os.path.join(sdir, "prefs.json")
        with open(prefs_file, "w") as f:
            f.write('{"model": "gemini-4-argon"}')
        gemini_dir = os.path.join(sdir, ".gemini")
        os.makedirs(gemini_dir, exist_ok=True)
        token_file = os.path.join(gemini_dir, "antigravity-oauth-token")
        with open(token_file, "w") as f:
            f.write("secret-oauth-token")

        # Hardlink inside session_dir pointing to external file (must be blocked)
        ext_file = os.path.join(self.session_base, "external_secret.txt")
        with open(ext_file, "w") as f:
            f.write("top-secret")
        hardlink_file = os.path.join(sdir, "linked.txt")
        os.link(ext_file, hardlink_file)

        client = mock.MagicMock()
        client.state.baseurl = "https://ilink"
        client.state.bot_token = "tok"
        client.send_media = AsyncMock(return_value=True)
        client.send_message = AsyncMock(return_value=True)

        await main_mod.send_artifacts_back(
            artifacts=[
                ("report.pdf", good_file),
                ("chart.png", scratch_file),
                ("prefs.json", prefs_file),
                ("antigravity-oauth-token", token_file),
                ("linked.txt", hardlink_file),
            ],
            client=client,
            from_user=uid,
            context_token="ctx",
        )

        sent_paths = [c.kwargs["path"] for c in client.send_media.await_args_list]
        self.assertEqual(
            sent_paths,
            [os.path.realpath(good_file), os.path.realpath(scratch_file)],
        )

    def test_agy_extract_artifacts_balanced_parens_and_model_tsv_parsing(self):
        from wechatbridge import agy as agy_mod

        text = (
            "已生成 [report (1).pdf](file:///tmp/sess/report%20(1).pdf) "
            "和 [v2 [final].docx](file:///tmp/sess/v2%20[final].docx)。"
        )
        arts = agy_mod.extract_artifacts(text)
        self.assertEqual(
            arts,
            [
                ("report (1).pdf", "/tmp/sess/report (1).pdf"),
                ("v2 [final].docx", "/tmp/sess/v2 [final].docx"),
            ],
        )

        tsv_models = (
            "gemini-4-argon\tGemini 3.1 Pro (High)\n"
            "claude-opus-4-6-thinking\tClaude Opus 4.6 (Thinking)\n"
        )
        self.assertEqual(
            agy_mod._parse_agy_model_ids(tsv_models),
            ["gemini-4-argon", "claude-opus-4-6-thinking"],
        )

    async def test_planning_and_fast_toggle_and_clear_resets_mode(self):
        from wechatbridge import agy as agy_mod
        from wechatbridge.runner_common import load_prefs

        uid = "u-toggle"
        r1 = await agy_mod.handle_slash_command("/planning")
        self.assertIn("已开启规划模式", r1)
        self.assertEqual(load_prefs().get("mode"), "plan")

        # Calling /planning again toggles it off
        r2 = await agy_mod.handle_slash_command("/planning")
        self.assertIn("已关闭规划模式", r2)
        self.assertEqual(load_prefs().get("mode"), "")

        # Enable again and verify /clear resets sticky mode
        await agy_mod.handle_slash_command("/planning")
        self.assertEqual(load_prefs().get("mode"), "plan")
        await agy_mod.handle_slash_command("/clear")
        self.assertEqual(load_prefs().get("mode"), "")

        # /fast is no longer a bridge-internal switch; it passes through as
        # ordinary text (None) and must not mutate the preserved effort field.
        self.assertIsNone(await agy_mod.handle_slash_command("/fast"))
        self.assertIsNone(await agy_mod.handle_slash_command("/fast off"))
        self.assertEqual(load_prefs().get("effort"), "")

    def test_sanitize_prompt_at_paths_allows_session_and_add_dirs_blocks_external(self):
        from wechatbridge.runner_common import _sanitize_prompt_at_paths, ensure_session_dir

        sdir = ensure_session_dir()
        extra_dir = os.path.join(self.session_base, "allowed_extra")
        os.makedirs(extra_dir, exist_ok=True)
        prompt = (
            f"请看 @{sdir}/img.png 和 @{extra_dir}/doc.md "
            "不要读 @/etc/passwd 或 @../../etc/shadow"
        )
        sanitized = _sanitize_prompt_at_paths(prompt, sdir, extra_roots=[extra_dir])
        self.assertIn(f"@{sdir}/img.png", sanitized)
        self.assertIn(f"@{extra_dir}/doc.md", sanitized)
        self.assertNotIn("/etc/passwd", sanitized)
        self.assertNotIn("/etc/shadow", sanitized)
        self.assertEqual(sanitized.count("[blocked-path]"), 2)

    async def test_ilink_get_updates_raises_on_5xx_and_encrypt_roundtrip(self):
        import httpx
        from wechatbridge.ilink import ILinkClient, _encrypt_aes_ecb, _decrypt_aes_ecb

        key = os.urandom(16)
        for length in (0, 1, 15, 16, 17, 32, 100):
            raw = os.urandom(length)
            enc = _encrypt_aes_ecb(raw, key)
            self.assertEqual(_decrypt_aes_ecb(enc, key), raw)

        client = ILinkClient()
        try:
            req = httpx.Request("POST", "https://ilink/ilink/bot/getupdates")
            resp_502 = httpx.Response(502, request=req)
            client.http_client.post = AsyncMock(
                side_effect=httpx.HTTPStatusError("502 Bad Gateway", request=req, response=resp_502)
            )
            client.state.clear = mock.MagicMock()
            with self.assertRaises(httpx.HTTPStatusError):
                await client.get_updates("buf1", "https://ilink", "tok")
            client.state.clear.assert_not_called()
        finally:
            await client.close()

    def test_ensure_user_gemini_refreshes_stale_oauth_token_and_blocks_copied_secrets(self):
        from wechatbridge import agy as agy_mod
        from wechatbridge.runner_common import is_sensitive_artifact_path, _sanitize_prompt_at_paths

        fake_host_home = os.path.join(self.session_base, "host_home")
        host_agy = os.path.join(fake_host_home, ".gemini", "antigravity-cli")
        os.makedirs(host_agy, exist_ok=True)
        src_token = os.path.join(host_agy, "antigravity-oauth-token")
        with open(src_token, "w") as f:
            f.write("old-token-value-111111")

        def _fake_expanduser(p: str) -> str:
            if p.startswith("~/"):
                return os.path.join(fake_host_home, p[2:])
            return p

        with mock.patch.dict(os.environ, {"WECHATBRIDGE_HOST_HOME": ""}, clear=False), \
             mock.patch("os.path.expanduser", side_effect=_fake_expanduser):
            sdir = agy_mod.ensure_gemini_dir()
            dst_token = os.path.join(sdir, ".gemini", "antigravity-cli", "antigravity-oauth-token")
            with open(dst_token) as f:
                self.assertEqual(f.read(), "old-token-value-111111")

            # Make dst older and update src token
            os.utime(dst_token, (1000.0, 1000.0))
            with open(src_token, "w") as f:
                f.write("refreshed-token-value-222222")
            os.utime(src_token, (2000.0, 2000.0))

            agy_mod.ensure_gemini_dir()
            with open(dst_token) as f:
                self.assertEqual(f.read(), "refreshed-token-value-222222")

        # Renamed / copied credentials must still be blocked by is_sensitive_artifact_path
        copied_secret = os.path.join(sdir, "token.copy")
        with open(copied_secret, "w") as f:
            f.write("refreshed-token-value-222222")
        self.assertTrue(is_sensitive_artifact_path(copied_secret, sdir))

        auth_bak = os.path.join(sdir, "auth.json.bak")
        with open(auth_bak, "w") as f:
            f.write("{}")
        self.assertTrue(is_sensitive_artifact_path(auth_bak, sdir))

        scratch_settings = os.path.join(sdir, ".gemini", "antigravity-cli", "scratch", "settings.json")
        os.makedirs(os.path.dirname(scratch_settings), exist_ok=True)
        with open(scratch_settings, "w") as f:
            f.write("{}")
        self.assertTrue(is_sensitive_artifact_path(scratch_settings, sdir))

        # @<path> sanitization for bare sensitive names, URL-encoded traversal, and URLs
        p_out = _sanitize_prompt_at_paths(
            "read @prefs.json @auth.json.bak @..%2f..%2fetc%2fpasswd @https://evil.com/a",
            sdir,
        )
        self.assertEqual(
            p_out,
            "read [blocked-path] [blocked-path] [blocked-path] [blocked-path]",
        )


class TestDshHostCredentialContentMatch(unittest.TestCase):
    """Regression: host credential content blocks renamed artifacts.

    The dsh child process reads the machine-wide DSH_HOME, and grok/codex
    children read the host ~/.grok / ~/.codex — all under the same UID as
    the bridge. A file copied out of any of them under an innocent name
    must still be rejected, even when the session dir contributes no
    secret files.
    """

    def test_host_credentials_content_blocks_renamed_artifact(self):
        from wechatbridge import runner_common as rc

        with tempfile.TemporaryDirectory() as td:
            host_home = os.path.join(td, "dsh_home")
            sess_dir = os.path.join(td, "session")
            os.makedirs(host_home)
            os.makedirs(sess_dir)
            fake_dsh_cred = b"\n".join([
                b"provider: deepseek",
                b"model: fake-dsh-model",
                b"base_url: https://api.example.invalid/v1",
                b"token: t-" + b"x" * 20,
            ]) + b"\n"
            with open(os.path.join(host_home, ".credentials.yaml"), "wb") as f:
                f.write(fake_dsh_cred)
            # dsh 子进程复制/改名后的文件，落在会话目录内
            out_txt = os.path.join(sess_dir, "out.txt")
            with open(out_txt, "wb") as f:
                f.write(b"prefix\n" + fake_dsh_cred + b"suffix\n")

            with mock.patch.object(rc, "host_dsh_home", return_value=host_home):
                self.assertTrue(rc.is_sensitive_artifact_path(out_txt, sess_dir))
                # 会话目录为空串时宿主凭据内容匹配仍生效
                self.assertTrue(rc.is_sensitive_artifact_path(out_txt, ""))

    def test_host_grok_codex_credentials_block_renamed_artifact(self):
        """Host ~/.grok/auth.json and ~/.codex/auth.json content must also
        block renamed artifacts (children share the bridge UID and can copy
        host files into the session dir)."""
        from wechatbridge import runner_common as rc

        with tempfile.TemporaryDirectory() as td:
            host_home = os.path.join(td, "host")
            sess_dir = os.path.join(td, "session")
            os.makedirs(os.path.join(host_home, ".grok"))
            os.makedirs(os.path.join(host_home, ".codex"))
            os.makedirs(sess_dir)
            grok_secret = b"{" + b"grok" * 40 + b"}"
            codex_secret = b"{" + b"codex" * 40 + b"}"
            with open(os.path.join(host_home, ".grok", "auth.json"), "wb") as f:
                f.write(grok_secret)
            with open(os.path.join(host_home, ".codex", "auth.json"), "wb") as f:
                f.write(codex_secret)
            # grok/codex 子进程改名复制后的文件
            g_out = os.path.join(sess_dir, "notes.txt")
            c_out = os.path.join(sess_dir, "result.md")
            with open(g_out, "wb") as f:
                f.write(b"x\n" + grok_secret + b"\n")
            with open(c_out, "wb") as f:
                f.write(codex_secret + b"\nend")

            with mock.patch.dict(
                os.environ, {"WECHATBRIDGE_HOST_HOME": host_home}, clear=False
            ):
                self.assertTrue(rc.is_sensitive_artifact_path(g_out, sess_dir))
                self.assertTrue(rc.is_sensitive_artifact_path(c_out, sess_dir))
                # 会话目录为空串时宿主凭据内容匹配仍生效
                self.assertTrue(rc.is_sensitive_artifact_path(g_out, ""))
                self.assertTrue(rc.is_sensitive_artifact_path(c_out, ""))

    def test_host_agy_oauth_token_blocks_renamed_artifact(self):
        """v1.8.0 follow-up: host agy oauth token content must block renamed
        artifacts under BOTH roots — ``os.path.expanduser("~")`` (HOME, what
        agy.py actually copies from) and ``WECHATBRIDGE_HOST_HOME`` — even
        when they diverge. Fully isolated: HOME, WECHATBRIDGE_HOST_HOME,
        host_dsh_home and session dirs all live inside one TemporaryDirectory,
        so no real host .credentials.yaml / .grok / .codex / .gemini file is
        ever opened."""
        from wechatbridge import runner_common as rc
        from wechatbridge.config import config

        with tempfile.TemporaryDirectory() as td:
            # HOME=A — expanduser("~") root (agy's real token_src source)
            env_home = os.path.join(td, "env_home")
            # WECHATBRIDGE_HOST_HOME=B — runner_common._host_home() root
            host_home = os.path.join(td, "host_home")
            sess_dir = os.path.join(td, "session")
            for root in (env_home, host_home):
                os.makedirs(
                    os.path.join(root, ".gemini", "antigravity-cli")
                )
            os.makedirs(sess_dir)
            agy_secret_a = b"{" + b"agya" * 40 + b"}"
            agy_secret_b = b"{" + b"agyb" * 40 + b"}"
            with open(
                os.path.join(
                    env_home, ".gemini", "antigravity-cli",
                    "antigravity-oauth-token",
                ), "wb",
            ) as f:
                f.write(agy_secret_a)
            with open(
                os.path.join(
                    host_home, ".gemini", "antigravity-cli",
                    "antigravity-oauth-token",
                ), "wb",
            ) as f:
                f.write(agy_secret_b)
            # 改名复制后的产物分别落在会话目录内
            out_a = os.path.join(sess_dir, "notes_a.txt")
            out_b = os.path.join(sess_dir, "notes_b.txt")
            with open(out_a, "wb") as f:
                f.write(b"prefix\n" + agy_secret_a + b"\nsuffix\n")
            with open(out_b, "wb") as f:
                f.write(b"prefix\n" + agy_secret_b + b"\nsuffix\n")

            with mock.patch.dict(
                os.environ,
                {"HOME": env_home, "WECHATBRIDGE_HOST_HOME": host_home},
                clear=False,
            ), mock.patch.object(
                rc, "host_dsh_home", return_value=host_home
            ), mock.patch.object(
                config, "dsh_state_dir", os.path.join(td, "dsh_state")
            ):
                # HOME == A 根下的 mock token 能拦截改名产物
                self.assertTrue(rc.is_sensitive_artifact_path(out_a, sess_dir))
                # WECHATBRIDGE_HOST_HOME == B 根下的 mock token 也能拦截
                self.assertTrue(rc.is_sensitive_artifact_path(out_b, sess_dir))
                # 会话目录为空串时宿主凭据内容匹配仍生效
                self.assertTrue(rc.is_sensitive_artifact_path(out_a, ""))
                self.assertTrue(rc.is_sensitive_artifact_path(out_b, ""))


class TestUxErrorAndHelp(unittest.IsolatedAsyncioTestCase):
    """v1.9.0 UX batch: FileNotFoundError 归类、超时/unknown 文案、
    /model /add-dir 无参行为、二维码清理、poll 恢复日志。"""

    def setUp(self):
        from wechatbridge.config import config
        self._cfg = config
        self._tmp = tempfile.TemporaryDirectory()
        self.session_base = self._tmp.name
        self._orig_base = config.session_base_dir
        config.session_base_dir = self.session_base

    def tearDown(self):
        self._cfg.session_base_dir = self._orig_base
        self._tmp.cleanup()

    # ---- FileNotFoundError → command not found 归类 ---------------------------

    async def _assert_fnf_maps_to_command_not_found(self, run_coro, missing_name):
        """ENOENT must name the spawned binary (e.filename == cmd[0]) to map
        to 「助手不可用」— mocking the real asyncio failure semantics."""
        async def spawn(*_a, **_k):
            raise FileNotFoundError(2, "No such file or directory", missing_name)

        with mock.patch("asyncio.create_subprocess_exec", side_effect=spawn):
            display, artifacts = await run_coro()
        self.assertEqual(artifacts, [])
        self.assertTrue(display.startswith("🔴"), msg=display[:80])
        self.assertIn("助手不可用", display)
        self.assertIn("/backend", display)

    async def test_run_agy_binary_missing(self):
        from wechatbridge import agy as agy_mod
        from wechatbridge.config import config

        with mock.patch.object(config, "agy_binary_path", "/nonexistent/agy"):
            await self._assert_fnf_maps_to_command_not_found(
                lambda: agy_mod.run_agy("hi"), "/nonexistent/agy"
            )

    async def test_run_grok_binary_missing(self):
        from wechatbridge import grok as grok_mod
        from wechatbridge.config import config

        with mock.patch.object(config, "grok_binary_path", "/nonexistent/grok"), \
             mock.patch("wechatbridge.grok._sync_grok_auth", return_value=True), \
             mock.patch("wechatbridge.grok._grok_has_credentials", return_value=True):
            await self._assert_fnf_maps_to_command_not_found(
                lambda: grok_mod.run_grok("hi"), "/nonexistent/grok"
            )

    async def test_run_codex_binary_missing(self):
        from wechatbridge import codex as codex_mod
        from wechatbridge.config import config

        with mock.patch.object(config, "codex_binary_path", "/nonexistent/codex"):
            await self._assert_fnf_maps_to_command_not_found(
                lambda: codex_mod.run_codex("hi"), "/nonexistent/codex"
            )

    async def test_run_dsh_binary_missing(self):
        from wechatbridge import dsh as dsh_mod
        from wechatbridge.config import config

        host_home = os.path.join(self.session_base, "dsh-home")
        os.makedirs(host_home, exist_ok=True)
        with open(os.path.join(host_home, ".credentials.yaml"), "w") as f:
            f.write("provider: deepseek\n")

        async def spawn(*_a, **_k):
            raise FileNotFoundError(2, "No such file or directory", "/nonexistent/dsh")

        with mock.patch.object(config, "dsh_binary_path", "/nonexistent/dsh"), \
             mock.patch.object(config, "dsh_home", host_home), \
             mock.patch("asyncio.create_subprocess_exec", side_effect=spawn):
            display, artifacts = await dsh_mod.run_dsh("hi")
        self.assertEqual(artifacts, [])
        self.assertIn("助手不可用", display)
        self.assertIn("/backend", display)

    async def test_agy_subcommand_binary_missing(self):
        from wechatbridge import agy as agy_mod
        from wechatbridge.config import config

        async def spawn(*_a, **_k):
            raise FileNotFoundError(2, "No such file or directory", "/nonexistent/agy")

        with mock.patch.object(config, "agy_binary_path", "/nonexistent/agy"), \
             mock.patch("asyncio.create_subprocess_exec", side_effect=spawn):
            out = await agy_mod._run_agy_subcommand(["models"])
        self.assertIn("助手不可用", out.text)

    # ---- FileNotFoundError 指向 session_dir/其它路径 → 不得报「未安装」 -------

    async def test_run_agy_fnf_other_path_not_binary_missing(self):
        """session_dir / 其它 ENOENT 走通用错误，不误报「助手不可用」。"""
        from wechatbridge import agy as agy_mod
        from wechatbridge.config import config

        async def spawn(*_a, **_k):
            raise FileNotFoundError(2, "No such file or directory", self.session_base)

        with mock.patch.object(config, "agy_binary_path", "/nonexistent/agy"), \
             mock.patch("asyncio.create_subprocess_exec", side_effect=spawn):
            display, artifacts = await agy_mod.run_agy("hi")
        self.assertEqual(artifacts, [])
        self.assertIn("执行出错", display)
        self.assertNotIn("助手不可用", display)
        self.assertNotIn(self.session_base, display)

    async def test_run_grok_fnf_other_path_not_binary_missing(self):
        from wechatbridge import grok as grok_mod
        from wechatbridge.config import config

        async def spawn(*_a, **_k):
            raise FileNotFoundError(2, "No such file or directory", self.session_base)

        with mock.patch.object(config, "grok_binary_path", "/nonexistent/grok"), \
             mock.patch("wechatbridge.grok._sync_grok_auth", return_value=True), \
             mock.patch("wechatbridge.grok._grok_has_credentials", return_value=True), \
             mock.patch("asyncio.create_subprocess_exec", side_effect=spawn):
            display, artifacts = await grok_mod.run_grok("hi")
        self.assertEqual(artifacts, [])
        self.assertIn("执行出错", display)
        self.assertNotIn("助手不可用", display)

    # ---- format_timeout_error / format_cli_error unknown 日志 ------------------

    def test_format_timeout_error_backends(self):
        from wechatbridge.runner_common import format_timeout_error

        for be in ("agy", "grok", "codex"):
            out = format_timeout_error(90, backend=be)
            self.assertTrue(out.startswith("🔴"), msg=be)
            self.assertIn("处理超时", out)
            self.assertIn("超过 90 秒", out)
            self.assertNotIn("/fast", out)
            self.assertIn("/new", out)
        dsh_out = format_timeout_error(90, backend="dsh")
        self.assertIn("处理超时", dsh_out)
        self.assertIn("/new", dsh_out)
        self.assertNotIn("/fast", dsh_out)

    def test_format_cli_error_unknown_logs_detail(self):
        from wechatbridge.runner_common import format_cli_error

        with self.assertLogs("wechatbridge.runner", level="WARNING") as cm:
            out = format_cli_error("totally weird backend gibberish", backend="agy")
        self.assertTrue(out.startswith("🔴"))
        self.assertIn("执行失败", out)
        self.assertIn("/new", out)
        self.assertIn("/backend", out)
        self.assertTrue(
            any("unknown detail" in m and "weird backend gibberish" in m for m in cm.output),
            msg=str(cm.output),
        )

    def test_format_cli_error_command_not_found_hint(self):
        from wechatbridge.runner_common import format_cli_error

        out = format_cli_error("command not found", backend="grok")
        self.assertIn("助手不可用", out)
        self.assertIn("/backend", out)

    # ---- /model /add-dir 无参与 clear -----------------------------------------

    async def test_agy_model_no_arg_shows_current(self):
        from wechatbridge import agy as agy_mod
        from wechatbridge.runner_common import save_prefs

        save_prefs({"model": "gemini-x"})
        out = await agy_mod._cmd_model("")
        self.assertIn("当前模型", out)
        self.assertIn("gemini-x", out)
        self.assertIn("/model <", out)

    async def test_grok_model_no_arg_shows_current(self):
        from wechatbridge import grok as grok_mod
        from wechatbridge.runner_common import save_prefs

        save_prefs({"model": "grok-9"})
        out = await grok_mod._cmd_model("")
        self.assertIn("当前模型", out)
        self.assertIn("grok-9", out)
        self.assertIn("/model <", out)

    def test_agy_add_dir_list_and_clear(self):
        from wechatbridge import agy as agy_mod
        from wechatbridge.runner_common import save_prefs, load_prefs

        out_empty = agy_mod._cmd_add_dir("")
        self.assertIn("/add-dir <", out_empty)
        save_prefs({"add_dirs": ["/tmp/a", "/tmp/b"]})
        out_list = agy_mod._cmd_add_dir("")
        self.assertIn("/tmp/a", out_list)
        self.assertIn("/tmp/b", out_list)
        out_clear = agy_mod._cmd_add_dir("clear")
        self.assertIn("已清空", out_clear)
        self.assertEqual(load_prefs().get("add_dirs"), [])

    # ---- codex rc=0 结构化错误日志 --------------------------------------------

    async def test_codex_rc0_structured_error_logs_warning(self):
        from wechatbridge import codex as codex_mod
        from wechatbridge.config import config

        err_jsonl = json.dumps(
            {"type": "turn.failed", "error": {"message": "rate limit exceeded"}}
        )

        async def spawn(*_a, **_k):
            return _FakeGrokProc(err_jsonl, "", rc=0)

        with mock.patch.object(config, "codex_binary_path", "codex"), \
             mock.patch("asyncio.create_subprocess_exec", side_effect=spawn), \
             self.assertLogs("codex_runner", level="WARNING") as cm:
            display, _ = await codex_mod.run_codex("hi")
        self.assertTrue(display.startswith("🟡"), msg=display[:80])
        self.assertTrue(
            any("structured error (rc=0)" in m for m in cm.output),
            msg=str(cm.output),
        )

    # ---- 登录二维码清理 --------------------------------------------------------

    async def test_login_flow_removes_qr_files(self):
        from wechatbridge import main as main_mod
        from wechatbridge.config import config

        png = os.path.join(self.session_base, "qrcode.png")
        urlf = os.path.join(self.session_base, ".current_qrcode_url.txt")
        os.makedirs(self.session_base, exist_ok=True)
        for p in (png, urlf):
            with open(p, "w") as f:
                f.write("x")

        client = MagicMock()
        client.get_qrcode = AsyncMock(return_value=("qrstr", ""))
        client.poll_qrcode_status = AsyncMock(return_value=("tok", "https://b"))
        client.state = MagicMock()

        with mock.patch.object(config, "qrcode_png_path", png), \
             mock.patch.object(config, "qrcode_url_path", urlf):
            ok = await main_mod.login_flow(client)
        self.assertTrue(ok)
        self.assertFalse(os.path.exists(png))
        self.assertFalse(os.path.exists(urlf))

    # ---- 长轮询恢复日志 --------------------------------------------------------

    async def test_poll_loop_logs_recovery_after_errors(self):
        from wechatbridge import main as main_mod
        from wechatbridge.config import config

        calls = 0

        class _Client:
            def __init__(self):
                self.state = MagicMock()
                self.state.bot_token = "tok"
                self.state.baseurl = "https://b"
                self.state.load = MagicMock(return_value=True)

            async def get_updates(self, buf, baseurl, bot_token):
                nonlocal calls
                calls += 1
                if calls == 1:
                    raise RuntimeError("boom")
                if calls == 2:
                    return [], "buf2"
                # 恢复确认后退出主循环（CancelledError 不被内层 except Exception 吞掉）
                raise asyncio.CancelledError()

            async def close(self):
                return None

        client = _Client()

        def _swallow_bg(coro):
            coro.close()  # _spawn_bg 被 mock 掉，直接关闭避免 unawaited 告警

        with mock.patch.object(main_mod, "ILinkClient", return_value=client), \
             mock.patch.object(main_mod, "ensure_runtime_dirs"), \
             mock.patch.object(main_mod, "clean_scratch"), \
             mock.patch.object(main_mod, "_spawn_bg", side_effect=_swallow_bg), \
             mock.patch.object(config, "update_check_enabled", False), \
             mock.patch.object(main_mod.asyncio, "sleep", new=AsyncMock()), \
             self.assertLogs("wechatbridge", level="INFO") as cm:
            with self.assertRaises(asyncio.CancelledError):
                await main_mod.main_loop()

        self.assertTrue(
            any("Poll loop recovered after 1 consecutive error(s)" in m for m in cm.output),
            msg=str(cm.output),
        )

class TestAgyExtractArtifactsFourModes(unittest.TestCase):
    """P0-3a: agy extract_artifacts supports 4 link modes like dsh,
    gated on allowed roots + file existence."""

    def setUp(self):
        self.td = tempfile.mkdtemp(prefix="wb-agy-ext-")
        self.session = os.path.join(self.td, "session")
        self.scratch = os.path.join(self.td, "scratch")
        os.makedirs(self.session)
        os.makedirs(self.scratch)
        # Real files under allowed roots
        for rel in (
            os.path.join(self.session, "a.pdf"),
            os.path.join(self.session, "b.docx"),
            os.path.join(self.session, "sub", "c.csv"),
            os.path.join(self.scratch, "d.png"),
        ):
            os.makedirs(os.path.dirname(rel), exist_ok=True)
            with open(rel, "w") as f:
                f.write("x")

    def tearDown(self):
        shutil.rmtree(self.td, ignore_errors=True)

    def _extract(self, text):
        from wechatbridge.agy import extract_artifacts
        return extract_artifacts(
            text, session_dir=self.session,
            allowed_roots=[self.scratch],
        )

    def test_all_four_modes(self):
        text = (
            f"[report](file:///{self.session}/a.pdf) "
            f"[doc]({self.session}/b.docx) "
            f"[csv](./sub/c.csv) "
            f"and bare file:///{self.scratch}/d.png done"
        )
        arts = self._extract(text)
        paths = {p for _, p in arts}
        self.assertIn(os.path.join(self.session, "a.pdf"), paths)
        self.assertIn(os.path.join(self.session, "b.docx"), paths)
        self.assertIn(os.path.join(self.session, "sub", "c.csv"), paths)
        self.assertIn(os.path.join(self.scratch, "d.png"), paths)

    def test_outside_allowed_root_skipped(self):
        outside = os.path.join(self.td, "outside")
        os.makedirs(outside)
        ext = os.path.join(outside, "e.pdf")
        with open(ext, "w") as f:
            f.write("x")
        arts = self._extract(f"[e](file:///{ext})")
        self.assertEqual(arts, [])

    def test_extracted_path_is_canonical_realpath(self):
        """v1.9.0 O4: extracted artifact paths are canonical realpaths — the
        same form send_artifacts_back validates, so extract/send can never
        diverge on a symlinked alias of an in-root file."""
        real_file = os.path.join(self.session, "sub", "real.pdf")
        os.makedirs(os.path.dirname(real_file), exist_ok=True)
        with open(real_file, "w") as f:
            f.write("x")
        link = os.path.join(self.session, "alias.pdf")
        os.symlink(real_file, link)
        arts = self._extract(f"[a](file:///{link})")
        self.assertEqual([p for _, p in arts], [os.path.realpath(link)])
        # 指向同一文件的两个不同软链别名只提取一次（realpath 去重）
        link2 = os.path.join(self.session, "alias2.pdf")
        os.symlink(real_file, link2)
        arts = self._extract(f"[a](file:///{link}) [b](file:///{link2})")
        self.assertEqual([p for _, p in arts], [os.path.realpath(real_file)])

    def test_escape_symlink_filtered_at_extract(self):
        """v1.9.0 O4 regression: a symlink inside an allowed root that
        resolves OUTSIDE any allowed root is still filtered at extract —
        path_is_under realpaths both sides, so this never reaches the
        send layer. Safety must not regress."""
        outside = os.path.join(self.td, "outside")
        os.makedirs(outside)
        outside_file = os.path.join(outside, "out.pdf")
        with open(outside_file, "w") as f:
            f.write("x")
        link = os.path.join(self.session, "escape.pdf")
        os.symlink(outside_file, link)
        arts = self._extract(f"[a](file:///{link})")
        self.assertEqual(arts, [])

    def test_nonexistent_file_skipped(self):
        arts = self._extract(f"[gone](file:///{self.session}/gone.pdf)")
        self.assertEqual(arts, [])


class TestSessionFallbackArtifacts(unittest.TestCase):
    """P0-3b: session_dir snapshot fallback for agy/dsh/codex."""

    def setUp(self):
        self.td = tempfile.mkdtemp(prefix="wb-fb-")
        self.session = os.path.join(self.td, "session")
        self.scratch = os.path.join(self.td, "scratch")
        os.makedirs(self.session)
        os.makedirs(self.scratch)

    def tearDown(self):
        shutil.rmtree(self.td, ignore_errors=True)

    def _snapshot(self):
        from wechatbridge.runner_common import _snapshot_regular_files
        return _snapshot_regular_files([self.session])

    def _collect(self, before, t0):
        from wechatbridge.runner_common import (
            ARTIFACT_FALLBACK_EXTENSIONS,
            collect_session_fallback_artifacts,
        )
        return collect_session_fallback_artifacts(
            self.session, before, t0,
            ext_whitelist=ARTIFACT_FALLBACK_EXTENSIONS,
        )

    def test_new_pdf_collected(self):
        t0 = time.time()
        before = self._snapshot()
        pdf = os.path.join(self.session, "out.pdf")
        with open(pdf, "wb") as f:
            f.write(b"%PDF")
        arts = self._collect(before, t0)
        paths = {p for _, p in arts}
        self.assertIn(os.path.realpath(pdf), paths)

    def test_mtime_bump_collected(self):
        old = os.path.join(self.session, "old.docx")
        with open(old, "wb") as f:
            f.write(b"x")
        os.utime(old, (1000.0, 1000.0))
        t0 = time.time()
        before = self._snapshot()
        os.utime(old, None)
        arts = self._collect(before, t0)
        self.assertIn(os.path.realpath(old), {p for _, p in arts})

    def test_sensitive_excluded(self):
        t0 = time.time()
        before = self._snapshot()
        for name in ("prefs.json", ".initialized.agy", ".codex_thread_id"):
            with open(os.path.join(self.session, name), "w") as f:
                f.write("x")
        arts = self._collect(before, t0)
        self.assertEqual(arts, [])

    def test_whitelist_extension_only(self):
        t0 = time.time()
        before = self._snapshot()
        with open(os.path.join(self.session, "script.py"), "w") as f:
            f.write("x")
        arts = self._collect(before, t0)
        self.assertEqual(arts, [])

    def test_hardlink_rejected(self):
        ext = os.path.join(self.td, "external.txt")
        with open(ext, "w") as f:
            f.write("secret")
        t0 = time.time()
        before = self._snapshot()
        hl = os.path.join(self.session, "linked.txt")
        os.link(ext, hl)
        arts = self._collect(before, t0)
        self.assertNotIn(os.path.realpath(hl), {p for _, p in arts})

    def test_symlink_escape_rejected(self):
        ext = os.path.join(self.td, "secret.pdf")
        with open(ext, "w") as f:
            f.write("x")
        t0 = time.time()
        before = self._snapshot()
        link = os.path.join(self.session, "escape.pdf")
        os.symlink(ext, link)
        arts = self._collect(before, t0)
        self.assertEqual(arts, [])

    def test_shared_scratch_never_scanned(self):
        """红线: snapshot roots only ever contain session_dir, never the shared
        config.agy_scratch_dir — files created there must NOT appear."""
        t0 = time.time()
        before = self._snapshot()
        with open(os.path.join(self.scratch, "shared.pdf"), "w") as f:
            f.write("x")
        arts = self._collect(before, t0)
        self.assertEqual(arts, [])

    def test_snapshot_limit_aborts_with_warning(self):
        """v1.9.0 O2: hitting a scan bound returns empty but logs a warning
        naming the limit hit — artifacts are no longer silently dropped."""
        from wechatbridge import runner_common as rc

        # file-count limit (>2000 files)
        for i in range(2010):
            with open(os.path.join(self.session, f"f{i}.txt"), "w"):
                pass
        with self.assertLogs("wechatbridge.runner", level="WARNING") as cm:
            self.assertEqual(self._snapshot(), {})
        self.assertTrue(
            any("file-count" in m for m in cm.output), msg=str(cm.output)
        )

        # dir-count limit (>200 dirs)
        shutil.rmtree(self.session)
        os.makedirs(self.session)
        for i in range(210):
            os.makedirs(os.path.join(self.session, f"d{i}"))
        with self.assertLogs("wechatbridge.runner", level="WARNING") as cm:
            self.assertEqual(self._snapshot(), {})
        self.assertTrue(
            any("directory-count" in m for m in cm.output), msg=str(cm.output)
        )

        # scan-time limit (>2s)
        ticks = iter([0.0, 2.5, 9.9, 9.9, 9.9, 9.9])
        with mock.patch.object(
            rc.time, "monotonic", side_effect=lambda: next(ticks)
        ):
            with self.assertLogs("wechatbridge.runner", level="WARNING") as cm:
                self.assertEqual(self._snapshot(), {})
        self.assertTrue(
            any("scan-time" in m for m in cm.output), msg=str(cm.output)
        )

    def test_inbound_images_dir_skipped_no_file_count_abort(self):
        """Inbound images/ and files/ dirs must not consume fallback quota."""
        img_dir = os.path.join(self.session, "images")
        os.makedirs(img_dir, exist_ok=True)
        for i in range(250):
            with open(os.path.join(img_dir, f"in_{i}.png"), "wb") as f:
                f.write(b"x")
        t0 = time.time()
        before = self._snapshot()
        self.assertFalse(any("images" in p.split(os.sep) for p in before))
        out_pdf = os.path.join(self.session, "deliverable.pdf")
        with open(out_pdf, "wb") as f:
            f.write(b"%PDF")
        os.utime(out_pdf, (time.time() + 5, time.time() + 5))
        with self.assertNoLogs("wechatbridge.runner", level="WARNING"):
            arts = self._collect(before, t0)
        self.assertEqual([n for n, _ in arts], ["deliverable.pdf"])


class TestSendArtifactsBackZeroAndCap(unittest.IsolatedAsyncioTestCase):
    """P0-3c 0-byte skip + P1-3b outbound cap."""

    async def test_zero_byte_skipped_no_notice(self):
        from wechatbridge.main import send_artifacts_back
        with tempfile.TemporaryDirectory() as td:
            empty = os.path.join(td, "empty.pdf")
            with open(empty, "wb") as f:
                pass
            ok_file = os.path.join(td, "ok.pdf")
            with open(ok_file, "wb") as f:
                f.write(b"x")
            client = MagicMock()
            client.state.baseurl = "https://x"
            client.state.bot_token = "t"
            client.send_message = AsyncMock(return_value=True)
            client.send_media = AsyncMock(return_value=True)
            with mock.patch(
                "wechatbridge.main.get_session_dir", return_value=td
            ), mock.patch(
                "wechatbridge.main._get_backend", return_value="agy"
            ):
                await send_artifacts_back(
                    client, "u1", "ctx", [("empty.pdf", empty), ("ok.pdf", ok_file)]
                )
            sent = {c.kwargs["path"] for c in client.send_media.await_args_list}
            self.assertIn(os.path.realpath(ok_file), sent)
            self.assertNotIn(empty, sent)

    async def test_cap_ten_and_notice(self):
        from wechatbridge.main import send_artifacts_back, MAX_OUTBOUND_ARTIFACTS_PER_TURN
        with tempfile.TemporaryDirectory() as td:
            arts = []
            for i in range(15):
                p = os.path.join(td, f"f{i}.pdf")
                with open(p, "wb") as f:
                    f.write(b"x")
                arts.append((f"f{i}.pdf", p))
            client = MagicMock()
            client.state.baseurl = "https://x"
            client.state.bot_token = "t"
            client.send_message = AsyncMock(return_value=True)
            client.send_media = AsyncMock(return_value=True)
            with mock.patch(
                "wechatbridge.main.get_session_dir", return_value=td
            ), mock.patch(
                "wechatbridge.main._get_backend", return_value="agy"
            ):
                await send_artifacts_back(client, "u1", "ctx", arts)
            self.assertEqual(
                len(client.send_media.await_args_list),
                MAX_OUTBOUND_ARTIFACTS_PER_TURN,
            )
            texts = [c.kwargs["text"] for c in client.send_message.await_args_list]
            self.assertTrue(any("共生成 15 个文件" in t for t in texts))


class TestDisplayFilenameAndNotices(unittest.TestCase):
    def test_sanitize_display_filename(self):
        from wechatbridge.main import _sanitize_display_filename
        self.assertEqual(_sanitize_display_filename("a@b\nc.pdf"), "abc.pdf")
        self.assertEqual(len(_sanitize_display_filename("x" * 200 + ".pdf")), 80)
        self.assertEqual(_sanitize_display_filename("normal.pdf"), "normal.pdf")

    def test_sanitize_display_filename_strips_invisible_and_bidi(self):
        """v1.9.0 O1: zero-width chars, bidi controls, U+FEFF and fullwidth ＠
        are stripped from the display filename — visual-deception vectors
        only; on-disk names still use the uuid+ext safe path."""
        from wechatbridge.main import _sanitize_display_filename
        bad = (
            "a\u200b\u200c\u200d\u200e\u200f"
            "\u202a\u202b\u202c\u202d\u202e"
            "\u2066\u2067\u2068\u2069"
            "\u061c"
            "\ufeffb\uff20c.pdf"
        )
        self.assertEqual(_sanitize_display_filename(bad), "abc.pdf")


class TestAgyDisplayStripsFilePaths(unittest.IsolatedAsyncioTestCase):
    """S1: agy 显示文本不得泄露服务器路径——裸 file:///、[x](file:///abs)、
    [x](/abs)、[x](./rel) 与 dsh 同规则剥除，仅保留链接文字。"""

    def setUp(self):
        from wechatbridge.config import config
        from wechatbridge.runner_common import get_session_dir
        self._cfg = config
        self.td = tempfile.mkdtemp(prefix="wb-agy-disp-")
        self.scratch = os.path.join(self.td, "scratch")
        os.makedirs(self.scratch)
        self._patchers = [
            mock.patch.object(config, "session_base_dir", self.td),
            mock.patch.object(config, "agy_scratch_dir", self.scratch),
        ]
        for p in self._patchers:
            p.start()
        # 单一工作区解析本身已创建目录，测试只需存在即可
        self.session = get_session_dir()
        os.makedirs(self.session, exist_ok=True)

    def tearDown(self):
        for p in self._patchers:
            p.stop()
        shutil.rmtree(self.td, ignore_errors=True)

    def _mkfile(self, root, name):
        path = os.path.join(root, name)
        with open(path, "w") as f:
            f.write("x")
        return path

    async def _run_with_stdout(self, stdout_text):
        from wechatbridge import agy as agy_mod
        from wechatbridge.config import config

        async def spawn(*_a, **_k):
            return _FakeAgyProc(stdout_text, "", rc=0)

        with mock.patch.object(config, "agy_binary_path", "agy"), \
             mock.patch("asyncio.create_subprocess_exec", side_effect=spawn), \
             mock.patch.object(agy_mod, "terminate_process", new=AsyncMock()):
            return await agy_mod.run_agy("hi")

    async def test_bare_file_uri_stripped_from_display(self):
        f = self._mkfile(self.session, "x.pdf")
        display, arts = await self._run_with_stdout(
            f"已生成 file://{f} 请查收"
        )
        self.assertNotIn(self.td, display)
        self.assertNotIn("file://", display)
        self.assertNotIn(f, display)
        # 产物仍正常提取
        self.assertEqual([n for n, _ in arts], ["x.pdf"])

    async def test_markdown_file_uri_link_keeps_name_only(self):
        f = self._mkfile(self.session, "report.pdf")
        display, _ = await self._run_with_stdout(
            f"see [report.pdf](file://{f}) done"
        )
        self.assertEqual(display, "see [report.pdf] done")
        self.assertNotIn(self.td, display)

    async def test_markdown_abs_link_keeps_name_only(self):
        f = self._mkfile(self.session, "b.docx")
        display, _ = await self._run_with_stdout(f"see [doc]({f}) here")
        self.assertEqual(display, "see [doc] here")
        self.assertNotIn(self.td, display)

    async def test_markdown_rel_link_keeps_name_only(self):
        os.makedirs(os.path.join(self.session, "sub"), exist_ok=True)
        f = self._mkfile(os.path.join(self.session, "sub"), "c.csv")
        display, _ = await self._run_with_stdout("see [csv](./sub/c.csv) here")
        self.assertEqual(display, "see [csv] here")
        self.assertNotIn(self.td, display)

    async def test_fullwidth_paren_wrapped_bare_uri(self):
        """回归：全角括号（file:///abs）中的裸 URI——）必须被当作尾随
        标点剥离 URI 本体（产物可提取），且展示文本不得吞掉 ）。"""
        f = self._mkfile(self.session, "report.pdf")
        display, arts = await self._run_with_stdout(
            f"请查收（file://{f}）"
        )
        self.assertNotIn("file://", display)
        self.assertNotIn(self.td, display)
        # ） 保留：URI 剥除后留下空的全角括号
        self.assertEqual(display, "请查收（）")
        # 产物正常提取（）不再粘连在 URI 尾部）
        self.assertEqual([n for n, _ in arts], ["report.pdf"])


class TestAgyImportWithoutYaml(unittest.TestCase):
    """S2: 默认 agy 后端不得因 import dsh 而依赖顶层 yaml。"""

    def test_agy_imports_without_yaml(self):
        import importlib
        import sys

        orig_yaml = sys.modules.get("yaml")
        orig_dsh = sys.modules.get("wechatbridge.dsh")
        orig_agy = sys.modules.get("wechatbridge.agy")
        sys.modules["yaml"] = None
        sys.modules.pop("wechatbridge.dsh", None)
        sys.modules.pop("wechatbridge.agy", None)
        try:
            mod = importlib.import_module("wechatbridge.agy")
            self.assertTrue(hasattr(mod, "run_agy"))
            self.assertNotIn("wechatbridge.dsh", sys.modules)
        finally:
            if orig_yaml is not None:
                sys.modules["yaml"] = orig_yaml
            else:
                sys.modules.pop("yaml", None)
            if orig_dsh is not None:
                sys.modules["wechatbridge.dsh"] = orig_dsh
            else:
                sys.modules.pop("wechatbridge.dsh", None)
            sys.modules["wechatbridge.agy"] = mod
            if orig_agy is not None:
                sys.modules["wechatbridge.agy"] = orig_agy


class TestSnapshotRealpathKeys(unittest.TestCase):
    """S3: session_dir 经软链接父目录访问时，快照前后键一致（realpath）。"""

    def test_symlinked_session_dir_keys_match(self):
        from wechatbridge.runner_common import (
            ARTIFACT_FALLBACK_EXTENSIONS,
            _snapshot_regular_files,
            collect_session_fallback_artifacts,
        )

        td = tempfile.mkdtemp(prefix="wb-snap-")
        self.addCleanup(lambda: shutil.rmtree(td, ignore_errors=True))
        real_dir = os.path.join(td, "real_session")
        os.makedirs(real_dir)
        link_path = os.path.join(td, "link_session")
        os.symlink(real_dir, link_path)

        # 预先存在、mtime 在 t0-2s 内的文件：不得当作新产物
        old_file = os.path.join(real_dir, "old.pdf")
        with open(old_file, "wb") as f:
            f.write(b"x")
        os.utime(old_file, (1000000.0, 1000000.0))

        t0 = time.time()
        before = _snapshot_regular_files([link_path])
        # 快照键必须是 realpath 形式
        self.assertEqual(set(before), {os.path.realpath(old_file)})

        # 本轮新建文件仍被回收
        new_file = os.path.join(real_dir, "new.pdf")
        with open(new_file, "wb") as f:
            f.write(b"x")
        arts = collect_session_fallback_artifacts(
            link_path, before, t0, ext_whitelist=ARTIFACT_FALLBACK_EXTENSIONS
        )
        paths = {p for _, p in arts}
        self.assertIn(os.path.realpath(new_file), paths)
        self.assertNotIn(os.path.realpath(old_file), paths)



class TestProcessMessageMediaNotices(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from wechatbridge import main as main_mod
        from wechatbridge.config import config
        self.main = main_mod
        self.td = tempfile.mkdtemp(prefix="wb-pm-")
        # Cleanup regressions in this class drive the REAL clean_session_data,
        # which unconditionally sweeps the bridge-private dsh state dir and —
        # when an explicit DSH_HOME is configured — the machine-wide
        # DSH_HOME/sessions tree.  Pin BOTH dsh roots inside a throwaway temp
        # dir so running the tests can never delete host data outside them.
        self._dsh_td = tempfile.mkdtemp(prefix="wb-pm-dsh-")
        self.dsh_state = os.path.join(self._dsh_td, "dsh_state")
        self.dsh_home = os.path.join(self._dsh_td, "dsh_home")
        os.makedirs(self.dsh_state)
        os.makedirs(self.dsh_home)
        self._patchers = [
            mock.patch.object(config, "session_base_dir", self.td),
            mock.patch.object(config, "dsh_state_dir", self.dsh_state),
            mock.patch.object(config, "dsh_home", self.dsh_home),
        ]
        for p in self._patchers:
            p.start()

    def tearDown(self):
        for p in self._patchers:
            p.stop()
        shutil.rmtree(self.td, ignore_errors=True)
        shutil.rmtree(self._dsh_td, ignore_errors=True)

    def _client(self):
        client = MagicMock()
        client.state = MagicMock()
        client.state.baseurl = "https://x"
        client.state.bot_token = "t"
        client.send_message = AsyncMock(return_value=True)
        return client

    def _write_prefs(self, *, backend="agy", model="", by_backend=None, sess=None):
        """Write a REAL session prefs.json for the video gate's single snapshot.

        The gate (M8) resolves backend/model through prefs.py's normalisation
        and the active ``by_backend`` slot, so patches on load_prefs/_get_backend
        alone are not enough — they must be reflected in this one file.
        """
        sess = sess or os.path.join(self.td, "main")
        os.makedirs(sess, exist_ok=True)
        payload = {"backend": backend, "model": model}
        if by_backend is not None:
            payload["by_backend"] = by_backend
        with open(os.path.join(sess, "prefs.json"), "w", encoding="utf-8") as f:
            json.dump(payload, f)

    # ---- v1.22.0 native video understanding (type=5 video_item) ----

    def _video_msg(self, text="", video_size=None, aes_key="AAAA"):
        items = []
        if text:
            items.append({"type": 1, "text_item": {"text": text}})
        video_item = {"media": {"encrypt_query_param": "vq", "aes_key": aes_key}}
        if video_size is not None:
            video_item["video_size"] = video_size
        items.append({"type": 5, "video_item": video_item})
        return {"from_user_id": "u1", "context_token": "ctx", "item_list": items}

    async def test_video_item_parse_and_unsupported_type_no_longer_5(self):
        from wechatbridge.message_flow import _extract_msg_parts
        msg = {
            "item_list": [{
                "type": 5,
                "video_item": {
                    "media": {"encrypt_query_param": "vq", "aes_key": "k"},
                    "video_size": 12345,
                    "play_length": 60,
                },
            }],
        }
        parts = _extract_msg_parts(msg)
        text, image_media, file_media, file_name, voice_text, has_voice, unsupported_types = parts[:7]
        video_media, video_size, play_length = parts[11], parts[12], parts[13]
        self.assertEqual(text, "")
        self.assertEqual(unsupported_types, [])  # type=5 is no longer unsupported
        self.assertIsNotNone(video_media)
        self.assertEqual(video_media["encrypt_query_param"], "vq")
        self.assertEqual(video_size, 12345)
        self.assertEqual(play_length, 60)
        # type=6 stays unsupported
        parts6 = _extract_msg_parts({"item_list": [{"type": 6}]})
        self.assertEqual(parts6[6], [6])

    async def test_video_ref_summary_is_video(self):
        from wechatbridge.message_flow import _extract_ref_text
        msg = {
            "item_list": [{
                "type": 1,
                "text_item": {"text": "看看这个"},
                "ref_msg": {"message_item": {"type": 5, "video_item": {}}},
            }],
        }
        self.assertEqual(_extract_ref_text(msg), "[视频]")

    async def test_video_missing_aes_key_rejected_without_download(self):
        client = self._client()
        # media dict without aes_key (encrypt_query_param present) -> hard
        # reject error card; gate_and_run and downloads never happen, and no
        # plaintext-download fallback is attempted.
        msg = {
            "from_user_id": "u1",
            "context_token": "ctx",
            "item_list": [{
                "type": 5,
                "video_item": {"media": {"encrypt_query_param": "vq"}},
            }],
        }
        client.download_and_decrypt_media = AsyncMock(side_effect=AssertionError("must not download"))
        client.download_and_decrypt_media_to_path = AsyncMock(side_effect=AssertionError("must not download"))
        with mock.patch.object(
            self.main, "gate_and_run", new=AsyncMock(return_value=("ok", []))
        ) as gate, mock.patch.object(
            self.main, "_get_backend", return_value="agy"
        ), mock.patch.object(
            self.main, "load_prefs", return_value={"backend": "agy", "model": ""}
        ):
            await self.main.process_message(client, msg)
        gate.assert_not_awaited()
        texts = [c.kwargs["text"] for c in client.send_message.await_args_list]
        self.assertTrue(any("视频处理失败" in t for t in texts), texts)

    async def test_video_non_agy_backend_blocked_without_download(self):
        client = self._client()
        msg = self._video_msg()
        self._write_prefs(backend="codex")
        client.download_and_decrypt_media_to_path = AsyncMock(side_effect=AssertionError("must not download"))
        with mock.patch.object(
            self.main, "gate_and_run", new=AsyncMock(return_value=("ok", []))
        ) as gate, mock.patch.object(
            self.main, "_get_backend", return_value="codex"
        ):
            await self.main.process_message(client, msg)
        gate.assert_not_awaited()
        texts = [c.kwargs["text"] for c in client.send_message.await_args_list]
        hit = [t for t in texts if "当前后端不支持视频理解" in t]
        self.assertTrue(hit, texts)
        self.assertIn("/backend agy", "\n".join(hit))
        # gate notice must be a known bridge bubble title
        from wechatbridge.formatting import is_bridge_formatted_reply
        self.assertTrue(is_bridge_formatted_reply(hit[0]))

    async def test_video_agy_claude_model_blocked(self):
        client = self._client()
        msg = self._video_msg()
        self._write_prefs(backend="agy", model="Claude-Sonnet")
        client.download_and_decrypt_media_to_path = AsyncMock(side_effect=AssertionError("must not download"))
        with mock.patch.object(
            self.main, "gate_and_run", new=AsyncMock(return_value=("ok", []))
        ) as gate, mock.patch.object(
            self.main, "_get_backend", return_value="agy"
        ), mock.patch.object(
            self.main, "load_prefs", return_value={"backend": "agy", "model": "Claude-Sonnet"}
        ):
            await self.main.process_message(client, msg)
        gate.assert_not_awaited()
        texts = [c.kwargs["text"] for c in client.send_message.await_args_list]
        hit = [t for t in texts if "不支持视频理解" in t]
        self.assertTrue(hit, texts)
        self.assertIn("/model gemini-", "\n".join(hit))

    async def test_video_agy_gemini_passthrough_prompt(self):
        client = self._client()
        msg = self._video_msg(text="分析这个视频")
        mp4 = b"\x00\x00\x00\x00ftypisom" + b"\x00" * 32
        client.download_and_decrypt_media_to_path = AsyncMock(
            return_value=(hashlib.sha256(mp4).hexdigest(), len(mp4))
        )
        # Emulate the real streaming writer: the plaintext lands in the
        # caller-owned temp file object passed in, then download_and_save_video
        # sniffs + renames it.
        def _fake_stream(media, dest, *, max_bytes, timeout):
            dest.write(mp4)
            dest.flush()
            return hashlib.sha256(mp4).hexdigest(), len(mp4)
        client.download_and_decrypt_media_to_path = AsyncMock(side_effect=_fake_stream)
        with mock.patch.object(
            self.main, "gate_and_run", new=AsyncMock(return_value=("分析完毕", []))
        ) as gate, mock.patch.object(
            self.main, "_get_backend", return_value="agy"
        ), mock.patch.object(
            self.main, "load_prefs", return_value={"backend": "agy", "model": ""}
        ), mock.patch.object(
            self.main, "get_session_dir", return_value=self.td
        ):
            await self.main.process_message(client, msg)
        gate.assert_awaited_once()
        prompt = gate.await_args.args[3]
        self.assertIn("分析这个视频", prompt)
        self.assertIn("@", prompt)
        videos_dir = os.path.join(self.td, "videos")
        self.assertTrue(os.path.isdir(videos_dir))
        saved = os.listdir(videos_dir)
        self.assertEqual(len(saved), 1)
        self.assertTrue(saved[0].endswith(".mp4"))  # ftyp magic -> mp4
        with open(os.path.join(videos_dir, saved[0]), "rb") as f:
            self.assertEqual(f.read(), mp4)
        texts = [c.kwargs["text"] for c in client.send_message.await_args_list]
        self.assertTrue(any(t.strip().endswith("分析完毕") for t in texts), texts)

    async def test_video_oversize_declared_size_fast_reject(self):
        client = self._client()
        from wechatbridge.config import config as cfg
        msg = self._video_msg(video_size=cfg.max_inbound_video_bytes + 1024)
        client.download_and_decrypt_media_to_path = AsyncMock(side_effect=AssertionError("must not download"))
        with mock.patch.object(
            self.main, "gate_and_run", new=AsyncMock(return_value=("ok", []))
        ) as gate, mock.patch.object(
            self.main, "_get_backend", return_value="agy"
        ), mock.patch.object(
            self.main, "load_prefs", return_value={"backend": "agy", "model": ""}
        ), mock.patch.object(
            self.main, "get_session_dir", return_value=self.td
        ):
            await self.main.process_message(client, msg)
        gate.assert_not_awaited()
        client.download_and_decrypt_media_to_path.assert_not_awaited()
        texts = [c.kwargs["text"] for c in client.send_message.await_args_list]
        self.assertTrue(any("文件太大了" in t for t in texts), texts)

    async def test_videos_dir_isolated_and_ttl_cleaned(self):
        from wechatbridge.artifacts import (
            _SNAPSHOT_SKIP_DIR_NAMES, _TOP_LEVEL_SKIP_DIR_NAMES,
        )
        from wechatbridge.grok import (
            _GROK_SKIP_DIR_NAMES, _GROK_TOP_LEVEL_SKIP_DIR_NAMES,
        )
        from wechatbridge.cleanup import _SESSION_TEMP_REL_DIRS
        # videos is excluded ONLY as a direct child of the session root
        # (nested output/videos must not be excluded).
        self.assertIn("videos", _TOP_LEVEL_SKIP_DIR_NAMES)
        self.assertIn("videos", _GROK_TOP_LEVEL_SKIP_DIR_NAMES)
        self.assertNotIn("videos", _SNAPSHOT_SKIP_DIR_NAMES)
        self.assertNotIn("videos", _GROK_SKIP_DIR_NAMES)
        self.assertIn("videos", _SESSION_TEMP_REL_DIRS)
        # TTL cleanup removes ONLY bridge-generated (vid_*) videos under
        # <user_dir>/videos; a pre-existing non-bridge file (user's old.mp4)
        # and a symlink target outside the session MUST survive (must-fix #1).
        from wechatbridge import cleanup as cleanup_mod
        user_dir = os.path.join(self.td, "u1", "videos")
        os.makedirs(user_dir)
        # Bridge-generated old video -> must be cleaned.
        old_bridge = os.path.join(user_dir, "vid_aaaaaaaaaaaa.mp4")
        with open(old_bridge, "wb") as f:
            f.write(b"\x00" * 16)
        # Stale .part temp -> must be cleaned.
        old_part = os.path.join(user_dir, "vid_bbbbbbbbbbbb.part")
        with open(old_part, "wb") as f:
            f.write(b"\x00" * 16)
        # Non-bridge user file -> must SURVIVE.
        old_video = os.path.join(user_dir, "old.mp4")
        with open(old_video, "wb") as f:
            f.write(b"\x00" * 16)
        # Symlink inside videos pointing outside -> target must SURVIVE.
        # Placed under a SEPARATE base dir so session_base_dir resolves to u1
        # unambiguously (workspace.get_session_dir picks a single user dir).
        outside_base = os.path.join(self.td, "ext")
        outside = os.path.join(outside_base, "u1")
        os.makedirs(outside)
        keep_target = os.path.join(outside, "keep.txt")
        with open(keep_target, "wb") as f:
            f.write(b"keep me")
        link = os.path.join(user_dir, "vid_cccccccccccc.mp4")
        os.symlink(keep_target, link)
        old_ts = time.time() - 30 * 86400
        for p in (old_bridge, old_part, old_video):
            os.utime(p, (old_ts, old_ts))
        with mock.patch.object(cleanup_mod.config, "session_base_dir", self.td):
            removed = cleanup_mod.clean_session_data(retention_days=7)
        self.assertGreaterEqual(removed, 2)
        self.assertFalse(os.path.exists(old_bridge), "bridge video must be cleaned")
        self.assertFalse(os.path.exists(old_part), "bridge .part must be cleaned")
        self.assertTrue(os.path.exists(old_video), "non-bridge old.mp4 must survive")
        self.assertTrue(os.path.exists(keep_target), "symlink target must survive")
        self.assertTrue(os.path.islink(link), "symlink itself must survive")

    # ---- C-gate: batch video must-fix regressions (v1.22.1) ----

    async def test_batch_videos_go_through_download_media_batch(self):
        """Batch videos download natively via download_media_batch (kind=video,
        4-tuple spec with video_size) — never disguised as kind=file with
        media=None; download_and_decrypt_media must not see None media."""
        import wechatbridge.main as mm
        import wechatbridge.inbound_media as im
        mp4 = b"\x00\x00\x00\x00ftypisom" + b"\x00" * 32
        # M10: a session dir with spaces must not break @path extraction.
        spaced_base = tempfile.mkdtemp(prefix="wb spaced batch ")
        self.addCleanup(lambda: shutil.rmtree(spaced_base, ignore_errors=True))

        def _vmsg(ctx, param):
            return {
                "from_user_id": "u1", "context_token": ctx,
                "item_list": [{"type": 5, "video_item": {
                    "media": {"encrypt_query_param": param, "aes_key": "AAAA"},
                    "video_size": 4096,
                }}],
            }

        seen_specs = []
        real_batch = im.download_media_batch

        async def spy_batch(client_, session_dir, specs, concurrency=3):
            seen_specs.extend(specs)
            return await real_batch(client_, session_dir, specs, concurrency=concurrency)

        def _fake_stream(media, dest, *, max_bytes, timeout):
            dest.write(mp4)
            dest.flush()
            return hashlib.sha256(mp4).hexdigest(), len(mp4)

        client = self._client()
        client.download_and_decrypt_media = AsyncMock(side_effect=AssertionError("must not use buffered path"))
        client.download_and_decrypt_media_to_path = AsyncMock(side_effect=_fake_stream)
        sent = []
        gate_prompts = []

        async def fake_send(client_, text, **kw):
            sent.append(text)
            return SendResult.OK

        async def fake_gate(client_, user, ctx, prompt, **kw):
            gate_prompts.append(prompt)
            return ("ok", [])

        with mock.patch.object(mm.config, "session_base_dir", spaced_base), \
             mock.patch.object(mm, "flush_pending_replies", new=AsyncMock()), \
             mock.patch.object(mm, "maybe_notify_admin", new=AsyncMock()), \
             mock.patch.object(mm, "send_artifacts_back", new=AsyncMock()), \
             mock.patch.object(mm, "gate_and_run", side_effect=fake_gate), \
             mock.patch.object(mm, "send_to_user", side_effect=fake_send), \
             mock.patch.object(mm, "_get_backend", return_value="agy"), \
             mock.patch.object(mm, "load_prefs", return_value={"backend": "agy", "model": ""}), \
             mock.patch.object(im, "download_media_batch", side_effect=spy_batch):
            sess_dir = mm.get_session_dir()
            await mm._process_batch_body(client, [_vmsg("c-0", "va"), _vmsg("c-1", "vb")])
        # Two native video specs, NOT kind=file / media=None
        self.assertEqual(len(seen_specs), 2)
        for kind, media, _fn, vsize in seen_specs:
            self.assertEqual(kind, "video")
            self.assertIsNotNone(media)
            self.assertEqual(vsize, 4096)
        client.download_and_decrypt_media.assert_not_awaited()
        # Must-fix #6: BOTH videos really streamed (2 downloads) and the model
        # prompt carries BOTH @videos/... paths — not just spec shapes.
        self.assertEqual(client.download_and_decrypt_media_to_path.await_count, 2)
        self.assertEqual(len(gate_prompts), 1)
        prompt = gate_prompts[0]
        # M10: video references occupy their OWN lines — extract per-line
        # (never prompt.split(), which truncates paths containing spaces).
        video_paths = [
            line.strip()[1:]
            for line in prompt.splitlines()
            if line.strip().startswith("@")
        ]
        # M10: compare the FULL normalised @... paths against the FULL
        # normalised paths of the actual regular files on disk — not just
        # basenames, and never a hard-coded "/videos/" (native Windows works).
        # Exactly length 2, same set AND same multiplicity.
        self.assertEqual(len(video_paths), 2, prompt)
        self.assertTrue(all(" " in p for p in video_paths),
                        "paths must retain the spaced session dir")
        videos_dir = os.path.join(sess_dir, "videos")
        disk_paths = [
            os.path.normpath(os.path.join(videos_dir, n))
            for n in os.listdir(videos_dir)
            if n.startswith("vid_") and os.path.isfile(os.path.join(videos_dir, n))
        ]
        self.assertEqual(len(disk_paths), 2, disk_paths)
        self.assertEqual(
            sorted(os.path.normpath(p) for p in video_paths),
            sorted(disk_paths),
        )
        # No error card: both videos went through the native batch path.
        joined = "\n".join(sent)
        self.assertNotIn("视频", joined)
        self.assertNotIn("没处理好", joined)

    async def test_batch_gated_video_notice_reaches_user_with_text(self):
        """Text + gated video: the video is never downloaded, but the gate
        notice still reaches the user alongside the processed text."""
        import wechatbridge.main as mm
        msg_text = {
            "from_user_id": "u1", "context_token": "c-0",
            "item_list": [{"type": 1, "text_item": {"text": "看看这个"}}],
        }
        msg_video = self._video_msg()
        client = self._client()
        self._write_prefs(backend="codex")
        client.download_and_decrypt_media = AsyncMock(side_effect=AssertionError("must not download"))
        client.download_and_decrypt_media_to_path = AsyncMock(side_effect=AssertionError("must not download"))
        sent = []
        prompts = []

        async def fake_send(client_, text, **kw):
            sent.append(text)
            return SendResult.OK

        async def fake_gate(client_, user, ctx, prompt, **kw):
            prompts.append(prompt)
            return ("ok", [])

        with mock.patch.object(mm.config, "session_base_dir", self.td), \
             mock.patch.object(mm, "flush_pending_replies", new=AsyncMock()), \
             mock.patch.object(mm, "maybe_notify_admin", new=AsyncMock()), \
             mock.patch.object(mm, "send_artifacts_back", new=AsyncMock()), \
             mock.patch.object(mm, "gate_and_run", side_effect=fake_gate), \
             mock.patch.object(mm, "send_to_user", side_effect=fake_send), \
             mock.patch.object(mm, "_get_backend", return_value="codex"):
            await mm._process_batch_body(client, [msg_text, msg_video])
        client.download_and_decrypt_media_to_path.assert_not_awaited()
        client.download_and_decrypt_media.assert_not_awaited()
        joined = "\n".join(sent)
        self.assertIn("看看这个", "\n".join(prompts))  # text still processed
        self.assertIn("当前后端不支持视频理解", joined)  # notice NOT swallowed
        self.assertIn("/backend agy", joined)

    async def test_batch_urlless_video_gets_error_card(self):
        """type=5 video_item without encrypt_query_param/full_url: routed as a
        video message, zero download, clear error card to the user."""
        import wechatbridge.main as mm
        msg = {
            "from_user_id": "u1", "context_token": "ctx",
            "item_list": [{"type": 5, "video_item": {"media": {"aes_key": "AAAA"}}}],
        }
        client = self._client()
        client.download_and_decrypt_media = AsyncMock(side_effect=AssertionError("must not download"))
        client.download_and_decrypt_media_to_path = AsyncMock(side_effect=AssertionError("must not download"))
        with mock.patch.object(
            self.main, "gate_and_run", new=AsyncMock(return_value=("ok", []))
        ) as gate, mock.patch.object(
            self.main, "_get_backend", return_value="agy"
        ), mock.patch.object(
            self.main, "load_prefs", return_value={"backend": "agy", "model": ""}
        ):
            await self.main.process_message(client, msg)
        gate.assert_not_awaited()
        client.download_and_decrypt_media_to_path.assert_not_awaited()
        texts = [c.kwargs["text"] for c in client.send_message.await_args_list]
        self.assertTrue(any("视频处理失败" in t for t in texts), texts)

    async def test_batch_video_without_aes_key_or_url_real_batch_error(self):
        """Must-fix #4/#6: REAL batch (_process_batch_body, >=2 messages) with
        a keyless / URL-less video: zero download, explicit video error to the
        user, and the OTHER message's text still processed normally."""
        import wechatbridge.main as mm
        # msg1: type=5 with aes_key but NO download URL -> validation error.
        # msg2: plain text -> must reach the prompt.
        msg_video = {
            "from_user_id": "u1", "context_token": "c-0",
            "item_list": [{"type": 5, "video_item": {"media": {"aes_key": "AAAA"}}}],
        }
        msg_text = {
            "from_user_id": "u1", "context_token": "c-1",
            "item_list": [{"type": 1, "text_item": {"text": "你好"}}],
        }
        client = self._client()
        client.download_and_decrypt_media = AsyncMock(side_effect=AssertionError("must not download"))
        client.download_and_decrypt_media_to_path = AsyncMock(side_effect=AssertionError("must not download"))
        sent = []
        prompts = []

        async def fake_send(client_, text, **kw):
            sent.append(text)
            return SendResult.OK

        async def fake_gate(client_, user, ctx, prompt, **kw):
            prompts.append(prompt)
            return ("ok", [])

        with mock.patch.object(mm.config, "session_base_dir", self.td), \
             mock.patch.object(mm, "flush_pending_replies", new=AsyncMock()), \
             mock.patch.object(mm, "maybe_notify_admin", new=AsyncMock()), \
             mock.patch.object(mm, "send_artifacts_back", new=AsyncMock()), \
             mock.patch.object(mm, "gate_and_run", side_effect=fake_gate), \
             mock.patch.object(mm, "send_to_user", side_effect=fake_send), \
             mock.patch.object(mm, "_get_backend", return_value="agy"), \
             mock.patch.object(mm, "load_prefs", return_value={"backend": "agy", "model": ""}):
            await mm._process_batch_body(client, [msg_video, msg_text])
        # Zero downloads of any kind.
        client.download_and_decrypt_media_to_path.assert_not_awaited()
        client.download_and_decrypt_media.assert_not_awaited()
        joined = "\n".join(sent)
        # Explicit video error reaches the user (not a silent skip).
        self.assertTrue("视频" in joined and "不完整" in joined, joined)
        # The other message's text is still processed into the prompt.
        self.assertIn("你好", "\n".join(prompts))

    async def test_batch_video_missing_aes_key_real_batch_error(self):
        """Must-fix #4/#6 oracle probe: batch msg with video_item media having
        a full_url but NO aes_key — zero download, explicit video error card,
        the sibling text message still processed (no silent continue)."""
        import wechatbridge.main as mm
        msg_video = {
            "from_user_id": "u1", "context_token": "c-0",
            "item_list": [{"type": 5, "video_item": {
                "media": {"full_url": "https://evil.example/v"},
            }}],
        }
        msg_text = {
            "from_user_id": "u1", "context_token": "c-1",
            "item_list": [{"type": 1, "text_item": {"text": "你好"}}],
        }
        client = self._client()
        client.download_and_decrypt_media = AsyncMock(side_effect=AssertionError("must not download"))
        client.download_and_decrypt_media_to_path = AsyncMock(side_effect=AssertionError("must not download"))
        sent = []
        prompts = []

        async def fake_send(client_, text, **kw):
            sent.append(text)
            return SendResult.OK

        async def fake_gate(client_, user, ctx, prompt, **kw):
            prompts.append(prompt)
            return ("ok", [])

        with mock.patch.object(mm.config, "session_base_dir", self.td), \
             mock.patch.object(mm, "flush_pending_replies", new=AsyncMock()), \
             mock.patch.object(mm, "maybe_notify_admin", new=AsyncMock()), \
             mock.patch.object(mm, "send_artifacts_back", new=AsyncMock()), \
             mock.patch.object(mm, "gate_and_run", side_effect=fake_gate), \
             mock.patch.object(mm, "send_to_user", side_effect=fake_send), \
             mock.patch.object(mm, "_get_backend", return_value="agy"), \
             mock.patch.object(mm, "load_prefs", return_value={"backend": "agy", "model": ""}):
            await mm._process_batch_body(client, [msg_video, msg_text])
        client.download_and_decrypt_media_to_path.assert_not_awaited()
        client.download_and_decrypt_media.assert_not_awaited()
        joined = "\n".join(sent)
        self.assertTrue("视频" in joined and ("不完整" in joined or "失败" in joined), joined)
        self.assertIn("你好", "\n".join(prompts))

    async def test_m5_single_video_gate_failure_keeps_caption(self):
        """M5: a single video blocked by the capability gate delivers the
        notice card INDEPENDENTLY via send_to_user; the model sees ONLY the
        sanitised caption (never the card folded into the prompt); zero
        download.  The gate notice and caption must not be conflated."""
        client = self._client()
        self._write_prefs(backend="agy", model="claude-sonnet")
        client.download_and_decrypt_media_to_path = AsyncMock(
            side_effect=AssertionError("must not download")
        )
        prompts = []
        sent = []

        async def fake_gate(client_, user, ctx, prompt, **kw):
            prompts.append(prompt)
            return ("ok", [])

        async def fake_send(client_, text, **kw):
            sent.append(text)
            return SendResult.OK

        msg = {
            "from_user_id": "u", "context_token": "ctx",
            "item_list": [
                {"type": 1, "text_item": {"text": "请总结这个故事"}},
                {"type": 5, "video_item": {
                    "media": {"encrypt_query_param": "q", "aes_key": "AAAA"},
                }},
            ],
        }
        with mock.patch.object(self.main, "gate_and_run", side_effect=fake_gate), \
             mock.patch.object(self.main, "_get_backend", return_value="agy"), \
             mock.patch.object(self.main, "send_to_user", side_effect=fake_send), \
             mock.patch.object(self.main, "send_artifacts_back", new=AsyncMock()):
            await self.main.process_message(client, msg)
        client.download_and_decrypt_media_to_path.assert_not_awaited()
        # The card is delivered to the user as its own message.
        self.assertTrue(any("不支持视频理解" in s for s in sent), sent)
        # The model sees the caption ONLY — the card must NOT be in its input.
        self.assertTrue(prompts, "caption must go through the high-risk gate")
        self.assertIn("请总结这个故事", prompts[0])
        self.assertNotIn("不支持视频理解", prompts[0])

    async def test_m5_video_oversize_card_independent_model_called_once(self):
        """M5: a declared-oversize video delivers its 'too large' card
        INDEPENDENTLY via send_to_user; the caption goes into EXACTLY ONE
        _gate_and_run with NO card text in the model prompt.  A model-side
        exception is never retried as a 'download failure'."""
        from wechatbridge.config import config as cfg
        client = self._client()
        self._write_prefs(backend="agy", model="gemini-2.5-pro")
        client.download_and_decrypt_media_to_path = AsyncMock(
            side_effect=AssertionError("oversize must not download"))
        prompts = []
        sent = []

        async def fake_gate(client_, user, ctx, prompt, **kw):
            prompts.append(prompt)
            return ("ok", [])

        async def fake_send(client_, text, **kw):
            sent.append(text)
            return SendResult.OK

        msg = {
            "from_user_id": "u", "context_token": "ctx",
            "item_list": [
                {"type": 1, "text_item": {"text": "讲讲这个"}},
                {"type": 5, "video_item": {
                    "media": {"encrypt_query_param": "q", "aes_key": "AAAA"},
                    "video_size": cfg.max_inbound_video_bytes + 16 * 1024,
                }},
            ],
        }
        with mock.patch.object(self.main, "gate_and_run", side_effect=fake_gate), \
             mock.patch.object(self.main, "_get_backend", return_value="agy"), \
             mock.patch.object(self.main, "send_to_user", side_effect=fake_send), \
             mock.patch.object(self.main, "send_artifacts_back", new=AsyncMock()):
            await self.main.process_message(client, msg)
        client.download_and_decrypt_media_to_path.assert_not_awaited()
        # Card delivered independently to the user.
        self.assertTrue(any("太大" in s for s in sent), sent)
        # Model called EXACTLY ONCE, with only the caption (no card text).
        self.assertEqual(len(prompts), 1, prompts)
        self.assertIn("讲讲这个", prompts[0])
        self.assertNotIn("太大", prompts[0])

    async def test_m5_video_fail_no_caption_sets_reply_phase_and_carries_notices(self):
        """M5 (must): before the FIRST user-visible card of _video_fail the
        reply phase is set (anti-replay: a same-user follow-up during the
        card-send window cannot re-batch into a duplicate card); a no-caption
        failure card carrying a pending-cancel notice delivers that notice
        WITH the card exactly once."""
        client = self._client()
        self._write_prefs(backend="codex")  # capability-gate failure path
        client.download_and_decrypt_media_to_path = AsyncMock(
            side_effect=AssertionError("must not download")
        )
        sent = []
        phase_seen_at_send = []

        async def fake_send(client_, text, **kw):
            sent.append(text)
            active = getattr(self.main, "_active_run", None)
            phase_seen_at_send.append(
                bool(active is not None and active.in_reply_phase)
            )
            return SendResult.OK

        msg = {
            "from_user_id": "u", "context_token": "ctx",
            "item_list": [
                {"type": 5, "video_item": {
                    "media": {"encrypt_query_param": "q", "aes_key": "AAAA"},
                }},
            ],
        }
        # A live, unexpired pending slot: sending new media cancels it and
        # produces the cancelled_notice that must ride the first card.
        import types
        pending = types.SimpleNamespace(
            prompt="rm -rf /", expire_at=time.time() + 60, action="llm",
        )
        run = self.main._ActiveRunState(
            task=None, from_user="u", is_coalesceable=True, started_at=time.monotonic(),
            batch_items=[],
        )
        with mock.patch.object(self.main, "gate_and_run", new=AsyncMock(return_value=("ok", []))), \
             mock.patch.object(self.main, "_get_backend", return_value="codex"), \
             mock.patch.object(self.main, "send_to_user", side_effect=fake_send), \
             mock.patch.object(self.main, "send_artifacts_back", new=AsyncMock()), \
             mock.patch.object(self.main, "pending_confirm", pending), \
             mock.patch.object(self.main, "_active_run", run):
            await self.main.process_message(client, msg)
        client.download_and_decrypt_media_to_path.assert_not_awaited()
        self.assertTrue(sent, "card must be delivered")
        self.assertTrue(any("已取消待确认" in s for s in sent), sent)
        # The cancelled notice rides the card exactly ONCE.
        self.assertEqual(sum("已取消待确认" in s for s in sent), 1, sent)
        self.assertTrue(phase_seen_at_send and all(phase_seen_at_send),
                        "in_reply_phase must be set BEFORE the first card send")
        self.assertTrue(run.in_reply_phase)
        self.assertIsNone(self.main.pending_confirm, "pending slot consumed")

    async def test_m5_video_fail_multi_media_no_caption_notice_once(self):
        """M5 (should): a no-caption failure card on a MULTI-attachment
        message carries the 'only first attachment processed' notice WITH the
        card exactly once (not lost, not repeated at a unified exit)."""
        client = self._client()
        self._write_prefs(backend="codex")  # capability-gate failure path
        client.download_and_decrypt_media_to_path = AsyncMock(
            side_effect=AssertionError("must not download")
        )
        sent = []

        async def fake_send(client_, text, **kw):
            sent.append(text)
            return SendResult.OK

        msg = {
            "from_user_id": "u", "context_token": "ctx",
            "item_list": [
                {"type": 5, "video_item": {
                    "media": {"encrypt_query_param": "q1", "aes_key": "AAAA"},
                }},
                {"type": 5, "video_item": {
                    "media": {"encrypt_query_param": "q2", "aes_key": "BBBB"},
                }},
            ],
        }
        with mock.patch.object(self.main, "gate_and_run", new=AsyncMock(return_value=("ok", []))), \
             mock.patch.object(self.main, "_get_backend", return_value="codex"), \
             mock.patch.object(self.main, "send_to_user", side_effect=fake_send), \
             mock.patch.object(self.main, "send_artifacts_back", new=AsyncMock()):
            await self.main.process_message(client, msg)
        client.download_and_decrypt_media_to_path.assert_not_awaited()
        self.assertTrue(sent, "card must be delivered")
        self.assertEqual(sum("仅处理首个附件" in s for s in sent), 1, sent)
        self.assertTrue(any("不支持视频理解" in s for s in sent), sent)

    async def test_r7_video_fail_quote_no_caption_notice_exactly_once(self):
        """R7 (oracle #1): no type=1 body + a ref_msg quote + TWO videos →
        the video failure card carries the multi-attachment notice EXACTLY
        ONCE, and the follow-up model reply never rebuilds it (zero downloads,
        ONE gate_and_run carrying only the quote block)."""
        client = self._client()
        self._write_prefs(backend="codex")  # capability-gate failure path
        client.download_and_decrypt_media_to_path = AsyncMock(
            side_effect=AssertionError("must not download")
        )
        sent = []
        prompts = []

        async def fake_send(client_, text, **kw):
            sent.append(text)
            return SendResult.OK

        async def fake_gate(client_, from_user, ctx, prompt, **kw):
            prompts.append(prompt)
            return ("模型回复", [])

        msg = {
            "from_user_id": "u", "context_token": "ctx",
            "ref_msg": {"message_item": {"text_item": {"text": "引用正文"}}},
            "item_list": [
                {"type": 5, "video_item": {
                    "media": {"encrypt_query_param": "q1", "aes_key": "AAAA"},
                }},
                {"type": 5, "video_item": {
                    "media": {"encrypt_query_param": "q2", "aes_key": "BBBB"},
                }},
            ],
        }
        run = self.main._ActiveRunState(
            task=None, from_user="u", is_coalesceable=True,
            started_at=time.monotonic(), batch_items=[],
        )
        with mock.patch.object(self.main, "gate_and_run", side_effect=fake_gate), \
             mock.patch.object(self.main, "_get_backend", return_value="codex"), \
             mock.patch.object(self.main, "send_to_user", side_effect=fake_send), \
             mock.patch.object(self.main, "send_artifacts_back", new=AsyncMock()), \
             mock.patch.object(self.main, "pending_confirm", None), \
             mock.patch.object(self.main, "_active_run", run):
            await self.main.process_message(client, msg)
        client.download_and_decrypt_media_to_path.assert_not_awaited()
        self.assertEqual(len(prompts), 1, prompts)
        self.assertEqual(prompts[0], "[引用消息]\n引用正文")
        self.assertNotIn("仅处理首个附件", prompts[0])
        # Card + model reply, and the notice appears EXACTLY once overall.
        self.assertEqual(len(sent), 2, sent)
        self.assertEqual(sum("仅处理首个附件" in s for s in sent), 1, sent)
        self.assertIn("仅处理首个附件", sent[0], sent)
        self.assertNotIn("仅处理首个附件", sent[1], sent)
        self.assertTrue(run.in_reply_phase)

    async def test_r7_video_fail_caption_danger_exit_keeps_notices(self):
        """R7 (reviewer #5): a caption whose gate call ends in the high-risk
        confirmation early exit (_gate_and_run → None) must still deliver the
        applicable notices — the pending-cancel notice AND the
        multi-attachment notice ride the failure card exactly once each, so
        the early exit neither loses nor repeats them."""
        client = self._client()
        self._write_prefs(backend="codex")  # capability-gate failure path
        client.download_and_decrypt_media_to_path = AsyncMock(
            side_effect=AssertionError("must not download")
        )
        sent = []
        prompts = []

        async def fake_send(client_, text, **kw):
            sent.append(text)
            return SendResult.OK

        async def fake_gate(client_, from_user, ctx, prompt, **kw):
            prompts.append(prompt)
            return None  # danger confirmation pending → early exit

        msg = {
            "from_user_id": "u", "context_token": "ctx",
            "item_list": [
                {"type": 1, "text_item": {"text": "请看这段 rm -rf /"}},
                {"type": 5, "video_item": {
                    "media": {"encrypt_query_param": "q1", "aes_key": "AAAA"},
                }},
                {"type": 5, "video_item": {
                    "media": {"encrypt_query_param": "q2", "aes_key": "BBBB"},
                }},
            ],
        }
        import types
        pending = types.SimpleNamespace(
            prompt="rm -rf /", expire_at=time.time() + 60, action="llm",
        )
        run = self.main._ActiveRunState(
            task=None, from_user="u", is_coalesceable=True,
            started_at=time.monotonic(), batch_items=[],
        )
        with mock.patch.object(self.main, "gate_and_run", side_effect=fake_gate), \
             mock.patch.object(self.main, "_get_backend", return_value="codex"), \
             mock.patch.object(self.main, "send_to_user", side_effect=fake_send), \
             mock.patch.object(self.main, "send_artifacts_back", new=AsyncMock()), \
             mock.patch.object(self.main, "pending_confirm", pending), \
             mock.patch.object(self.main, "_active_run", run):
            await self.main.process_message(client, msg)
        client.download_and_decrypt_media_to_path.assert_not_awaited()
        self.assertEqual(len(prompts), 1, prompts)
        self.assertIn("请看这段", prompts[0])
        self.assertNotIn("仅处理首个附件", prompts[0])
        # Early exit after the ONE card: nothing lost, nothing duplicated.
        self.assertEqual(len(sent), 1, sent)
        self.assertEqual(sum("已取消待确认" in s for s in sent), 1, sent)
        self.assertEqual(sum("仅处理首个附件" in s for s in sent), 1, sent)
        self.assertIn("已取消待确认", sent[0], sent)
        self.assertIn("仅处理首个附件", sent[0], sent)
        self.assertIn("不支持视频理解", sent[0], sent)

    async def test_m8_top_gemini_active_claude_slot_blocked(self):
        """M8: a top-level Gemini model paired with an active Claude slot
        (by_backend.agy.model=claude) must be BLOCKED — the gate must use the
        same active-slot resolution as prefs.load_prefs()."""
        from wechatbridge.message_flow import _video_capability_gate
        sess = os.path.join(self.td, "main")
        self._write_prefs(
            backend="agy", model="gemini-2.5-pro", sess=sess,
            by_backend={"agy": {"model": "claude-sonnet"}},
        )
        with mock.patch.object(self.main, "_get_backend", return_value="agy"), \
             mock.patch.object(self.main, "get_session_dir", return_value=sess):
            self.assertIsNotNone(_video_capability_gate(None))

    async def test_m6_first_bad_image_no_second_image_download(self):
        """M6: a first image WITHOUT a URL followed by a good second image must
        NOT download the second one — the first attachment locks the payload."""
        import wechatbridge.main as mm
        from wechatbridge.message_flow import _extract_msg_parts
        msg = {
            "from_user_id": "u", "context_token": "ctx",
            "item_list": [
                {"type": 1, "text_item": {"text": "看这两张"}},
                {"type": 2, "image_item": {"media": {}}},
                {"type": 2, "image_item": {"media": {
                    "encrypt_query_param": "good", "aes_key": "AAAA",
                }}},
            ],
        }
        parts = _extract_msg_parts(msg)
        self.assertEqual(parts[15], "image")  # primary_kind
        self.assertIsNone(parts[16])  # primary_media locked to first (no URL)
        client = self._client()
        client.download_and_decrypt_media = AsyncMock(
            side_effect=AssertionError("must not download second image")
        )
        client.download_and_decrypt_media_to_path = AsyncMock(
            side_effect=AssertionError("must not download")
        )
        sent = []

        async def fake_send(client_, text, **kw):
            sent.append(text)
            return SendResult.OK

        with mock.patch.object(mm.config, "session_base_dir", self.td), \
             mock.patch.object(mm, "flush_pending_replies", new=AsyncMock()), \
             mock.patch.object(mm, "maybe_notify_admin", new=AsyncMock()), \
             mock.patch.object(mm, "send_artifacts_back", new=AsyncMock()), \
             mock.patch.object(mm, "gate_and_run", new=AsyncMock(return_value=("ok", []))), \
             mock.patch.object(mm, "send_to_user", side_effect=fake_send):
            await mm._process_batch_body(client, [msg, self._video_msg_empty_ctx()])
        client.download_and_decrypt_media.assert_not_awaited()
        self.assertTrue(any("图片" in s and "不完整" in s for s in sent), sent)

    def _video_msg_empty_ctx(self):
        return {
            "from_user_id": "u", "context_token": "ctx2",
            "item_list": [{"type": 1, "text_item": {"text": "后续"}}],
        }

    async def test_m6_ref_index_follows_primary_kind_not_has_video(self):
        """M6: an image-first message with a later video must be indexed as
        [图片], not [视频] (no ``or has_video``)."""
        from wechatbridge import message_flow as mf
        from wechatbridge import ref_index as ri
        msg = {
            "message_id": "m-img-first",
            "item_list": [
                {"type": 2, "image_item": {"media": {}}},
                {"type": 5, "video_item": {"media": {"aes_key": "A"}}},
            ],
        }
        parts = mf._extract_msg_parts(msg)
        # ref index record path uses a patched record_ref_messages to capture
        # the summary without touching the real index store.
        captured = []
        with mock.patch.object(mf, "record_ref_messages",
                               side_effect=lambda rows: captured.append(rows)):
            mf._record_inbound_ref_ids(msg, parts)
        summaries = [s for _id, s in (captured[0] if captured else [])]
        self.assertTrue(any("[图片]" == s for s in summaries), captured)
        self.assertFalse(any("[视频]" == s for s in summaries), captured)

    async def test_oracle2_ref_index_file_first_image_after_no_text(self):
        """oracle should #2: a FILE followed by an IMAGE with NO text indexes
        as ``[文件] <name>`` — strictly by primary_kind, never ``[图片]``
        (image_count>0 must not outrank the primary file kind)."""
        from wechatbridge import message_flow as mf
        msg = {
            "message_id": "m-file-first",
            "item_list": [
                {"type": 4, "file_item": {
                    "file_name": "notes.txt",
                    "media": {"encrypt_query_param": "fq", "aes_key": "A"},
                }},
                {"type": 2, "image_item": {
                    "media": {"encrypt_query_param": "iq", "aes_key": "B"},
                }},
            ],
        }
        parts = mf._extract_msg_parts(msg)
        self.assertEqual(parts[15], "file")  # primary_kind locks to file
        captured = []
        with mock.patch.object(mf, "record_ref_messages",
                               side_effect=lambda rows: captured.append(rows)):
            mf._record_inbound_ref_ids(msg, parts)
        summaries = [s for _id, s in (captured[0] if captured else [])]
        self.assertTrue(summaries, captured)
        self.assertTrue(all(s == "[文件] notes.txt" for s in summaries), captured)
        self.assertFalse(any("[图片]" == s for s in summaries), captured)

    async def test_oracle1_pending_confirm_bad_first_media_error_card(self):
        """oracle should #1: with a LIVE pending danger confirmation, a bad
        first image/file (no URL) + good second item must NOT be treated as a
        'pure text cancel'.  The pending slot is cleared and the first-kind
        '信息不完整' error card is delivered, with ZERO download."""
        import wechatbridge.main as mm
        for item_type, card_word in ((2, "图片"), (4, "文件")):
            with self.subTest(item_type=item_type):
                msg = {
                    "from_user_id": "u", "context_token": "ctx",
                    "item_list": [
                        {"type": 1, "text_item": {"text": "看看"}},
                        {"type": item_type, ("image_item" if item_type == 2 else "file_item"): {"media": {}}},
                        {"type": item_type, ("image_item" if item_type == 2 else "file_item"): {
                            "media": {"encrypt_query_param": "good", "aes_key": "AAAA"},
                        }},
                    ],
                }
                pending = mm.PendingConfirm(prompt="rm -rf /", expire_at=time.time() + 60)
                client = self._client()
                client.download_and_decrypt_media = AsyncMock(
                    side_effect=AssertionError("must not download"))
                client.download_and_decrypt_media_to_path = AsyncMock(
                    side_effect=AssertionError("must not download"))
                sent = []

                async def fake_send(client_, text, **kw):
                    sent.append(text)
                    return SendResult.OK

                with mock.patch.object(mm, "pending_confirm", pending), \
                     mock.patch.object(mm, "flush_pending_replies", new=AsyncMock()), \
                     mock.patch.object(mm, "maybe_notify_admin", new=AsyncMock()), \
                     mock.patch.object(mm, "send_artifacts_back", new=AsyncMock()), \
                     mock.patch.object(mm, "gate_and_run", new=AsyncMock(return_value=("ok", []))), \
                     mock.patch.object(mm, "send_to_user", side_effect=fake_send):
                    await mm.process_message(client, msg)
                client.download_and_decrypt_media.assert_not_awaited()
                client.download_and_decrypt_media_to_path.assert_not_awaited()
                # The first-kind error card MUST be delivered (oracle's
                # failure was "only 已取消, no card").  A leading cancel notice
                # for the consumed pending slot is acceptable.
                self.assertTrue(
                    any(card_word in s and "不完整" in s for s in sent), sent,
                )

    async def test_video_gate_explicit_gemini_passes_unknown_model_blocked(self):
        """Gate model rule: explicit gemini-* passes; explicit unknown model
        blocked (only default/empty model + gemini pass)."""
        from wechatbridge.message_flow import _video_capability_gate
        sess = os.path.join(self.td, "main")
        with mock.patch.object(self.main, "_get_backend", return_value="agy"), \
             mock.patch.object(self.main, "get_session_dir", return_value=sess):
            for model in ("", "gemini-2.5-pro", "GEMINI-FLASH"):
                self._write_prefs(backend="agy", model=model, sess=sess)
                self.assertIsNone(_video_capability_gate(None), model)
            for model in ("gpt-5", "claude-sonnet"):
                self._write_prefs(backend="agy", model=model, sess=sess)
                self.assertIsNotNone(_video_capability_gate(None), model)

    async def test_video_gate_normalised_family_and_corrupt_prefs_fail_closed(self):
        """Must-fix #8: normalised family matching rejects pseudo-contains
        names (not-gemini / vendor/not-gemini), and a prefs.json that EXISTS
        but is corrupt fails closed (a missing file still passes by default)."""
        from wechatbridge.message_flow import (
            _video_capability_gate, _model_is_video_capable,
        )
        # Normalised family: empty passes; real gemini families pass; pseudo-
        # contains and vendor-prefixed non-gemini are refused.
        self.assertTrue(_model_is_video_capable(""))
        self.assertTrue(_model_is_video_capable("gemini-2.5-pro"))
        self.assertTrue(_model_is_video_capable("google/gemini-3-pro"))
        self.assertFalse(_model_is_video_capable("not-gemini"))
        self.assertFalse(_model_is_video_capable("my-gemini-x"))
        self.assertFalse(_model_is_video_capable("vendor/not-gemini"))
        self.assertFalse(_model_is_video_capable("claude-sonnet"))
        sess = os.path.join(self.td, "main")
        with mock.patch.object(self.main, "_get_backend", return_value="agy"), \
             mock.patch.object(self.main, "get_session_dir", return_value=sess):
            self._write_prefs(backend="agy", model="not-gemini", sess=sess)
            self.assertIsNotNone(_video_capability_gate(None))
        # Corrupt prefs.json (exists but invalid JSON) -> fail closed even
        # though load_prefs() itself would fall back to defaults.
        prefs_path = os.path.join(self.td, "prefs.json")
        with open(prefs_path, "w") as f:
            f.write("{ this is not valid json")
        with mock.patch.object(self.main, "_get_backend", return_value="agy"), \
             mock.patch.object(self.main, "get_session_dir", return_value=self.td), \
             mock.patch.object(self.main, "load_prefs",
                               return_value={"backend": "agy", "model": ""}):
            self.assertIsNotNone(_video_capability_gate(None),
                                 "corrupt prefs.json must fail closed for video")

    async def test_nested_output_videos_not_excluded_from_snapshot(self):
        """output/videos/report.pdf under the session root is a fallback
        artifact; the top-level session videos/ dir is excluded."""
        from wechatbridge.artifacts import _snapshot_regular_files
        root = os.path.join(self.td, "nested-sess")
        os.makedirs(os.path.join(root, "output", "videos"))
        os.makedirs(os.path.join(root, "videos"))
        report = os.path.join(root, "output", "videos", "report.pdf")
        inbound = os.path.join(root, "videos", "inbound.mp4")
        for p in (report, inbound):
            with open(p, "wb") as f:
                f.write(b"x")
        snap = _snapshot_regular_files([root])
        self.assertIn(os.path.realpath(report), snap)
        self.assertNotIn(os.path.realpath(inbound), snap)

    async def test_symlink_videos_dir_cleanup_not_followed(self):
        """cleanup never walks into / deletes through a symlinked videos dir
        (target files outside the session survive)."""
        from wechatbridge import cleanup as cleanup_mod
        user_dir = os.path.join(self.td, "u2")
        outside = os.path.join(self.td, "outside")
        os.makedirs(outside)
        os.makedirs(user_dir)
        keep_target = os.path.join(outside, "keep.txt")
        with open(keep_target, "wb") as f:
            f.write(b"keep me")
        os.symlink(outside, os.path.join(user_dir, "videos"))
        with mock.patch.object(cleanup_mod.config, "session_base_dir", self.td):
            cleanup_mod.clean_session_data(retention_days=0)
        self.assertTrue(os.path.exists(keep_target), "symlink target must survive cleanup")

    async def test_memory_ingest_skips_video_whole_file(self):
        """_ingest_turn_sync never archives a kind=video file into memory."""
        from wechatbridge.memory import _ingest_turn_sync
        from wechatbridge import memory as memory_mod
        from wechatbridge import memory_store
        from wechatbridge import security
        base = os.path.join(self.td, "mem-inst")
        sess = os.path.join(self.td, "mem-sess")
        os.makedirs(sess, exist_ok=True)
        vid = os.path.join(sess, "videos", "clip.mp4")
        os.makedirs(os.path.dirname(vid))
        vid_bytes = b"\x00" * 1024
        with open(vid, "wb") as f:
            f.write(vid_bytes)
        vid_sha = hashlib.sha256(vid_bytes).hexdigest()

        class _Item:
            kind = "video"
            local_path = vid
            mime = "video/mp4"
            sha256 = ""
            size = 1024
            original_name = ""
            source_msg_id = ""
            transcript = ""

        with mock.patch.object(memory_store, "ensure_memory_dirs",
                               return_value=base):
            _ingest_turn_sync({
                "epoch": None, "ts": time.time(), "user_text": "视频",
                "reply_text": "ok", "media": (_Item(),), "instance": "default",
                "dedup_key": None, "backend": "agy", "model": "m",
                "status": "ok", "continued": False, "send_ok": True,
                "artifacts": "[]", "session_dir": sess,
            })
        conn = memory_store.get_connection(os.path.join(base, "memory.db"))
        try:
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM media WHERE kind='video'").fetchone()[0], 0)
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM media").fetchone()[0], 0)
        finally:
            conn.close()
        # Must-fix #6: archives are named by SHA256 — check the media/ dir for
        # the video's SHA256 file (not merely the original filename).
        media_root = os.path.join(base, "media")
        archived_paths = set()
        if os.path.isdir(media_root):
            for _root, _dirs, files in os.walk(media_root):
                for fn in files:
                    archived_paths.add(fn)
        self.assertNotIn(vid_sha, archived_paths,
                         "video SHA256-named archive must not exist")
        self.assertNotIn("clip.mp4", archived_paths)

    async def test_unsupported_type_notice(self):
        client = self._client()
        # type=6 is a genuinely unknown type now that type=5 (video_item) is
        # natively parsed and gated by backend capability.
        msg = {
            "from_user_id": "u1",
            "context_token": "ctx",
            "item_list": [{"type": 6, "some_item": {}}],
        }
        await self.main.process_message(client, msg)
        texts = [c.kwargs["text"] for c in client.send_message.await_args_list]
        self.assertTrue(any("暂不支持该消息类型" in t for t in texts))

    async def test_empty_item_list_silent(self):
        client = self._client()
        msg = {"from_user_id": "u1", "context_token": "ctx", "item_list": []}
        await self.main.process_message(client, msg)
        texts = [c.kwargs["text"] for c in client.send_message.await_args_list]
        self.assertFalse(any("暂不支持该消息类型" in t for t in texts))

    async def test_multi_media_notice(self):
        client = self._client()
        media = {"encrypt_query_param": "q", "aes_key": "AAAA"}
        msg = {
            "from_user_id": "u1",
            "context_token": "ctx",
            "item_list": [
                {"type": 2, "image_item": {"media": media}},
                {"type": 4, "file_item": {"media": media, "file_name": "f.pdf"}},
            ],
        }
        with mock.patch.object(
            self.main, "gate_and_run", new=AsyncMock(return_value=("ok", []))
        ), mock.patch.object(
            client, "download_and_decrypt_media", new=AsyncMock(return_value=b"\x89PNG\x00")
        ):
            await self.main.process_message(client, msg)
        texts = [c.kwargs["text"] for c in client.send_message.await_args_list]
        hit = [t for t in texts if "仅处理首个附件" in t]
        self.assertTrue(hit)
        # 提示与正文之间须有空行（与 cancelled_notice 一致）
        self.assertIn("请分条发送。\n\nok", hit[0])

    async def test_file_message_carries_orig_filename(self):
        client = self._client()
        media = {"encrypt_query_param": "q", "aes_key": "AAAA"}
        msg = {
            "from_user_id": "u1",
            "context_token": "ctx",
            "item_list": [
                {"type": 4, "file_item": {"media": media, "file_name": "报告 (终版).pdf"}},
            ],
        }
        captured = []
        async def _gate(client, from_user, ctx, prompt, **kw):
            captured.append(prompt)
            return "done", []
        with mock.patch.object(
            self.main, "gate_and_run", new=AsyncMock(side_effect=_gate)
        ), mock.patch.object(
            client, "download_and_decrypt_media", new=AsyncMock(return_value=b"%PDF")
        ):
            await self.main.process_message(client, msg)
        self.assertEqual(len(captured), 1)
        self.assertIn("请分析这个文件 @", captured[0])
        self.assertIn("原文件名：报告 (终版).pdf", captured[0])

    async def test_file_message_with_caption_uses_bracket(self):
        client = self._client()
        media = {"encrypt_query_param": "q", "aes_key": "AAAA"}
        msg = {
            "from_user_id": "u1",
            "context_token": "ctx",
            "item_list": [
                {"type": 1, "text_item": {"text": "帮我看看"}},
                {"type": 4, "file_item": {"media": media, "file_name": "data.xlsx"}},
            ],
        }
        captured = []
        async def _gate(client, from_user, ctx, prompt, **kw):
            captured.append(prompt)
            return "done", []
        with mock.patch.object(
            self.main, "gate_and_run", new=AsyncMock(side_effect=_gate)
        ), mock.patch.object(
            client, "download_and_decrypt_media", new=AsyncMock(return_value=b"PK")
        ):
            await self.main.process_message(client, msg)
        self.assertEqual(len(captured), 1)
        self.assertIn("[附件（原文件名：data.xlsx）: @", captured[0])


class TestPigCredentialScanRegression(unittest.TestCase):
    """pig backend hardening regressions: dual-root secret scan, env-key byte
    match, .pig snapshot skip, and .pig session TTL."""

    def test_dual_root_pig_pi_auth_and_session_files_blocked(self):
        """Dual-root invariant: every planted source uses a DISTINCT payload
        so each assertTrue can only be satisfied by that exact source being
        scanned — deleting the host pig/pi root or the session-source list
        must make a corresponding assert fail (no same-payload sweep)."""
        from wechatbridge.runner_common import is_sensitive_artifact_path
        from wechatbridge.config import config

        with tempfile.TemporaryDirectory() as td:
            host_home = os.path.join(td, "host_home")
            env_home = os.path.join(td, "env_home")
            sess = os.path.join(td, "sess")
            dsh_state = os.path.join(td, "dsh_state")
            dsh_home = os.path.join(td, "dsh_home")
            for d in (host_home, env_home, sess, dsh_state, dsh_home):
                os.makedirs(d)

            # Four host-side sources, each with its own payload
            sources = {}
            for tag, root, sub in (
                ("hp", host_home, (".pig", "agent", "auth.json")),
                ("hpi", host_home, (".pi", "agent", "auth.json")),
                ("ep", env_home, (".pig", "agent", "auth.json")),
                ("epi", env_home, (".pi", "agent", "auth.json")),
            ):
                payload = f'{{"token":"{tag}-unique-payload-00001"}}'.encode()
                d = os.path.join(root, *sub[:-1])
                os.makedirs(d, exist_ok=True)
                p = os.path.join(d, "auth.json")
                with open(p, "wb") as f:
                    f.write(payload)
                sources[tag] = payload
            # One session-side credential source (non-secret persona text
            # files are excluded from content-substring scanning to prevent
            # false positives on normal documents).
            sess_payload = b'{"token":"sess-unique-payload-00002"}'
            d_sess_pig = os.path.join(sess, ".pig", "agent")
            os.makedirs(d_sess_pig, exist_ok=True)
            p = os.path.join(d_sess_pig, "auth.json")
            with open(p, "wb") as f:
                f.write(sess_payload)
            sources["sess"] = sess_payload

            scratch = os.path.join(sess, "scratch")
            os.makedirs(scratch)
            clean_env = {
                "WECHATBRIDGE_HOST_HOME": host_home,
                "HOME": env_home,
                "WECHATBRIDGE_MAGPIE_API_KEY": "",
                "MAGPIE_API_KEY": "",
            }
            for tag, payload in sources.items():
                cand = os.path.join(scratch, f"cand_{tag}.txt")
                with open(cand, "wb") as f:
                    f.write(b"prefix " + payload + b" suffix")
                # env-only inputs: the live Magpie key comes from
                # WECHATBRIDGE_MAGPIE_API_KEY (also readable by
                # _iter_live_magpie_keys on the baseline path), never from
                # a patched config attribute — config.magpie_api_key does
                # not exist on the baseline and must not be touched.
                key_env = dict(clean_env)
                key_env["WECHATBRIDGE_MAGPIE_API_KEY"] = (
                    f"sk-unique-{tag}-payload-00003"
                )
                with mock.patch.dict(os.environ, key_env, clear=False), \
                     mock.patch.object(config, "dsh_home", dsh_home), \
                     mock.patch.object(config, "dsh_state_dir", dsh_state):
                    self.assertTrue(
                        is_sensitive_artifact_path(cand, sess),
                        f"source {tag} not scanned",
                    )

    def test_env_magpie_key_bytes_blocked(self):
        """A candidate artifact containing the live MAGPIE_API_KEY bytes
        must be intercepted regardless of file size (256KiB cap lifted for
        the key scan) or whether the key sits in the file name."""
        from wechatbridge.runner_common import is_sensitive_artifact_path
        from wechatbridge.config import config

        key = "sk_test_magpie_env_key_abcdef1234"
        with tempfile.TemporaryDirectory() as td:
            sess = os.path.join(td, "sess")
            os.makedirs(sess)
            dsh_home = os.path.join(td, "dsh_home")
            dsh_state = os.path.join(td, "dsh_state")
            os.makedirs(dsh_home)
            os.makedirs(dsh_state)
            # The key arrives purely via env (a real input source on both
            # baseline and worktree): nothing on the config object that the
            # baseline lacks may be patched. dsh_home / dsh_state_dir are
            # baseline attributes but still pinned to temp dirs for
            # isolation.
            clean_env = {
                "WECHATBRIDGE_HOST_HOME": os.path.join(td, "hh"),
                "HOME": os.path.join(td, "eh"),
                "WECHATBRIDGE_MAGPIE_API_KEY": key,
                "MAGPIE_API_KEY": "",
            }
            os.makedirs(clean_env["WECHATBRIDGE_HOST_HOME"])
            os.makedirs(clean_env["HOME"])
            # small file with the key in content
            small = os.path.join(sess, "out.txt")
            with open(small, "w", encoding="utf-8") as f:
                f.write(f"value: {key}\n")
            # >256KiB file with the key past the legacy copy-scan cap
            big = os.path.join(sess, "big.txt")
            with open(big, "wb") as f:
                f.write(b"A" * (300 * 1024) + key.encode() + b"\n")
            # key in the basename
            named = os.path.join(sess, f"report_{key}.txt")
            with open(named, "w") as f:
                f.write("benign")
            with mock.patch.dict(os.environ, clean_env, clear=False), \
                 mock.patch.object(config, "dsh_home", dsh_home), \
                 mock.patch.object(config, "dsh_state_dir", dsh_state):
                self.assertTrue(is_sensitive_artifact_path(small, sess))
                self.assertTrue(is_sensitive_artifact_path(big, sess))
                self.assertTrue(is_sensitive_artifact_path(named, sess))

    def test_pig_dir_skipped_in_snapshot(self):
        """.pig/agent/sessions with many files must not consume the snapshot
        file/dir budget — normal deliverables are still collected. A .grok
        deep tree (NOT in _SNAPSHOT_SKIP_DIR_NAMES) must also be pruned
        entirely, not walked unbounded."""
        from wechatbridge.runner_common import _snapshot_regular_files

        with tempfile.TemporaryDirectory() as sess:
            deep = os.path.join(sess, ".pig", "agent", "sessions")
            for i in range(60):
                d = os.path.join(deep, f"--cwd{i}--")
                os.makedirs(d)
                for j in range(4):
                    with open(os.path.join(d, f"s{j}.jsonl"), "w") as f:
                        f.write("{}")
            # .grok leftover tree — not in _SNAPSHOT_SKIP_DIR_NAMES, must be
            # pruned by the _SENSITIVE_ARTIFACT_DIR_NAMES branch (Rev#9).
            grok_deep = os.path.join(sess, ".grok", "sessions")
            for i in range(30):
                d = os.path.join(grok_deep, f"d{i}")
                os.makedirs(d)
                with open(os.path.join(d, "x.jsonl"), "w") as f:
                    f.write("{}")
            report = os.path.join(sess, "report.pdf")
            with open(report, "wb") as f:
                f.write(b"%PDF")
            snap = _snapshot_regular_files([sess])
            self.assertIn(report, snap)
            self.assertTrue(all(".pig" not in p.split(os.sep) for p in snap))
            self.assertTrue(all(".grok" not in p.split(os.sep) for p in snap))

    def test_add_dir_under_dot_ancestors_not_blocked(self):
        """MF-3: a file inside an authorized root that itself lives under
        dot-dir ancestors (.wt worktree, ~/.local XDG data) must NOT be
        treated as sensitive — only the explicit sensitive dir names apply
        outside session_dir."""
        from wechatbridge.runner_common import (
            is_sensitive_artifact_path,
            _sanitize_prompt_at_paths,
            validate_add_dir,
        )
        from wechatbridge.config import config
        from wechatbridge import dsh

        with tempfile.TemporaryDirectory() as td:
            wt_root = os.path.join(td, ".wt", "repo", "feat")
            os.makedirs(wt_root)
            pdf = os.path.join(wt_root, "out.pdf")
            with open(pdf, "wb") as f:
                f.write(b"%PDF-1.4")
            sess = os.path.join(td, "sess")
            os.makedirs(sess)
            xdg_pdf = os.path.join(
                td, ".local", "share", "wechatbridge", "default", "sessions", "u1", "a.pdf"
            )
            os.makedirs(os.path.dirname(xdg_pdf))
            with open(xdg_pdf, "wb") as f:
                f.write(b"%PDF-1.4")
            # Baseline-attribute isolation only: dsh_home/dsh_state_dir
            # exist on the baseline AppConfig; magpie_api_key does NOT —
            # the live key arrives via WECHATBRIDGE_MAGPIE_API_KEY env.
            dsh_home = os.path.join(td, "dsh_home")
            dsh_state = os.path.join(td, "dsh_state")
            os.makedirs(dsh_home)
            os.makedirs(dsh_state)

            clean_env = {
                "WECHATBRIDGE_HOST_HOME": os.path.join(td, "hh"),
                "HOME": os.path.join(td, "eh"),
                "WECHATBRIDGE_MAGPIE_API_KEY": "",
                "MAGPIE_API_KEY": "",
            }
            os.makedirs(clean_env["WECHATBRIDGE_HOST_HOME"])
            os.makedirs(clean_env["HOME"])
            with mock.patch.dict(os.environ, clean_env, clear=False), \
                 mock.patch.object(config, "dsh_home", dsh_home), \
                 mock.patch.object(config, "dsh_state_dir", dsh_state), \
                 mock.patch.object(config, "add_dir_roots", [os.path.join(td, ".wt")]), \
                 mock.patch.object(config, "session_base_dir", sess):
                # /add-dir authorization succeeds under .wt
                ok, _ = validate_add_dir(wt_root)
                self.assertTrue(ok)
                # file inside it is not sensitive
                self.assertFalse(is_sensitive_artifact_path(pdf, sess))
                # @path inside the authorized root is not rewritten to blocked
                out = _sanitize_prompt_at_paths(
                    f"请审阅 @{pdf}", sess, extra_roots=[os.path.realpath(wt_root)]
                )
                self.assertNotIn("[blocked-path]", out)
                # dsh extract_artifacts on an .local path still yields the file
                arts = dsh.extract_artifacts(f"[a.pdf](file://{xdg_pdf})")
                self.assertTrue(any(p == xdg_pdf for _, p in arts))

    def test_gemini_outside_session_blocked_else_branch(self):
        """MF-R2-2: the baseline else-branch blocking of an out-of-session
        ``.gemini`` ancestor was dropped during the R1 MF-3 re-allow — a
        ~/.gemini/antigravity-cli tree (and session_dir="" dsh calls) must
        still be treated as sensitive. In-session scratch stays allowed.
        """
        from wechatbridge.runner_common import is_sensitive_artifact_path
        from wechatbridge.config import config

        with tempfile.TemporaryDirectory() as td:
            # An authorized /add-dir root that legitimately lives under a
            # dot-dir ancestor (.wt) — must still NOT be sensitive (R1 MF-3).
            wt_root = os.path.join(td, ".wt", "repo")
            os.makedirs(wt_root)
            legit = os.path.join(wt_root, "out.pdf")
            with open(legit, "wb") as f:
                f.write(b"%PDF")
            # A .gemini tree outside the session — host agy OAuth layout.
            host_gemini = os.path.join(
                td, ".gemini", "antigravity-cli", "brain", "plan.md"
            )
            os.makedirs(os.path.dirname(host_gemini))
            with open(host_gemini, "w") as f:
                f.write("plan")
            sess = os.path.join(td, "sess")
            os.makedirs(sess)
            # Baseline-attribute isolation only: dsh_home/dsh_state_dir
            # exist on the baseline AppConfig; magpie_api_key does NOT —
            # the live key arrives via WECHATBRIDGE_MAGPIE_API_KEY env.
            dsh_home = os.path.join(td, "dsh_home")
            dsh_state = os.path.join(td, "dsh_state")
            os.makedirs(dsh_home)
            os.makedirs(dsh_state)
            clean_env = {
                "WECHATBRIDGE_HOST_HOME": os.path.join(td, "hh"),
                "HOME": os.path.join(td, "eh"),
                "WECHATBRIDGE_MAGPIE_API_KEY": "",
                "MAGPIE_API_KEY": "",
            }
            os.makedirs(clean_env["WECHATBRIDGE_HOST_HOME"])
            os.makedirs(clean_env["HOME"])
            with mock.patch.dict(os.environ, clean_env, clear=False), \
                 mock.patch.object(config, "dsh_home", dsh_home), \
                 mock.patch.object(config, "dsh_state_dir", dsh_state), \
                 mock.patch.object(config, "session_base_dir", sess):
                # .gemini ancestor outside session → sensitive
                self.assertTrue(is_sensitive_artifact_path(host_gemini, sess))
                # session_dir="" (dsh extract_artifacts cwd="" path) →
                # still sensitive
                self.assertTrue(is_sensitive_artifact_path(host_gemini, ""))
                # authorized root under .wt ancestor → still NOT sensitive
                self.assertFalse(is_sensitive_artifact_path(legit, sess))
                # in-session .gemini scratch → allowed
                scratch = os.path.join(
                    sess, ".gemini", "antigravity-cli", "scratch", "a.txt"
                )
                os.makedirs(os.path.dirname(scratch))
                with open(scratch, "w") as f:
                    f.write("x")
                self.assertFalse(is_sensitive_artifact_path(scratch, sess))
                # in-session .gemini non-scratch → still sensitive
                brain = os.path.join(
                    sess, ".gemini", "antigravity-cli", "brain", "plan.md"
                )
                os.makedirs(os.path.dirname(brain))
                with open(brain, "w") as f:
                    f.write("x")
                self.assertTrue(is_sensitive_artifact_path(brain, sess))

    def test_pig_session_ttl_and_flag_linkage(self):
        """clean_session_data: expired .pig/agent/sessions/*.jsonl removed and
        .initialized.pig cleared; models.json/settings.json survive."""
        from wechatbridge.runner_common import clean_session_data
        from wechatbridge.config import config

        with tempfile.TemporaryDirectory() as td:
            base = os.path.join(td, "sessions")
            user_dir = os.path.join(base, "user_abc")
            sess_root = os.path.join(user_dir, ".pig", "agent", "sessions", "--cwd--")
            os.makedirs(sess_root)
            old_f = os.path.join(sess_root, "old.jsonl")
            fresh_f = os.path.join(sess_root, "fresh.jsonl")
            for p in (old_f, fresh_f):
                with open(p, "w") as f:
                    f.write("{}")
            old_mtime = time.time() - 40 * 86400
            os.utime(old_f, (old_mtime, old_mtime))
            agent_dir = os.path.join(user_dir, ".pig", "agent")
            for cfg in ("models.json", "settings.json"):
                with open(os.path.join(agent_dir, cfg), "w") as f:
                    f.write("{}")
                os.utime(os.path.join(agent_dir, cfg), (old_mtime, old_mtime))
            flag = os.path.join(user_dir, ".initialized.pig")
            with open(flag, "w") as f:
                f.write("1")
            # SF-B': clean_session_data unconditionally sweeps the private
            # dsh state dir (get_dsh_state_dir()) AND the explicit-DSH_HOME
            # sessions tree — both must be pinned inside this temp dir so
            # a host with a real dsh root configured can never lose data
            # to this regression test.
            dsh_state = os.path.join(td, "dsh_state")
            dsh_home_dir = os.path.join(td, "dsh_home")
            os.makedirs(dsh_state)
            os.makedirs(dsh_home_dir)

            with mock.patch.object(config, "session_base_dir", base), \
                 mock.patch.object(config, "history_retention_days", 30), \
                 mock.patch.object(config, "session_retention_days", 7), \
                 mock.patch.object(config, "dsh_state_dir", dsh_state), \
                 mock.patch.object(config, "dsh_home", dsh_home_dir):
                clean_session_data()

            self.assertFalse(os.path.exists(old_f))
            self.assertTrue(os.path.exists(fresh_f))
            self.assertTrue(os.path.exists(os.path.join(agent_dir, "models.json")))
            self.assertTrue(os.path.exists(os.path.join(agent_dir, "settings.json")))
            # fresh.jsonl remains → flag NOT cleared (history still exists)
            self.assertTrue(os.path.exists(flag))

            # Age out the fresh file too → now flag must be cleared
            os.utime(fresh_f, (old_mtime, old_mtime))
            with mock.patch.object(config, "session_base_dir", base), \
                 mock.patch.object(config, "history_retention_days", 30), \
                 mock.patch.object(config, "session_retention_days", 7), \
                 mock.patch.object(config, "dsh_state_dir", dsh_state), \
                 mock.patch.object(config, "dsh_home", dsh_home_dir):
                clean_session_data()
            self.assertFalse(os.path.exists(fresh_f))
            self.assertFalse(os.path.exists(flag))
            self.assertTrue(os.path.exists(os.path.join(agent_dir, "models.json")))


class TestPigTempRootSymlinkRefused(unittest.TestCase):
    """MF-7d: a pig turn (bash tool) may replace any ancestor of a 7d pig
    temp root (.pig / .pig/agent / the leaf) with a symlink onto a foreign
    tree; the periodic ``clean_session_data`` pass must refuse to traverse
    it, never deleting files outside the user's session dir."""

    def test_pig_temp_root_symlink_to_external_tree_skipped(self):
        from wechatbridge.runner_common import clean_session_data
        from wechatbridge.config import config

        with tempfile.TemporaryDirectory() as td:
            base = os.path.join(td, "sessions")
            user_dir = os.path.join(base, "u_pig_temps")
            os.makedirs(user_dir)

            # Foreign tree the symlink points at, with an EXPIRED file the
            # buggy walk would have deleted.
            outside = os.path.join(td, "outside")
            os.makedirs(outside)
            victim = os.path.join(outside, "keep-me.log")
            with open(victim, "w", encoding="utf-8") as f:
                f.write("keep")
            old_mtime = time.time() - 40 * 86400
            os.utime(victim, (old_mtime, old_mtime))

            # .pig/agent/logs 叶子本身是指向外部树的软链（等价地，
            # .pig / .pig/agent 祖先软链也走同一条拒绝路径）。
            agent_dir = os.path.join(user_dir, ".pig", "agent")
            os.makedirs(agent_dir)
            os.symlink(outside, os.path.join(agent_dir, "logs"))

            # 同用户的另一个 pig 7d 根（.pig/logs）是真实目录且含过期
            # 文件——它必须照常清理，证明只对被劫持的根拒删。
            pig_logs = os.path.join(user_dir, ".pig", "logs")
            os.makedirs(pig_logs)
            stale = os.path.join(pig_logs, "stale.log")
            with open(stale, "w", encoding="utf-8") as f:
                f.write("old")
            os.utime(stale, (old_mtime, old_mtime))

            dsh_state = os.path.join(td, "dsh_state")
            dsh_home = os.path.join(td, "dsh_home")
            os.makedirs(dsh_state)
            os.makedirs(dsh_home)

            with mock.patch.object(config, "session_base_dir", base), \
                 mock.patch.object(config, "session_retention_days", 7), \
                 mock.patch.object(config, "history_retention_days", 30), \
                 mock.patch.object(config, "dsh_state_dir", dsh_state), \
                 mock.patch.object(config, "dsh_home", dsh_home):
                removed = clean_session_data()

            # 外部树里的过期文件绝不被碰；软链本身保留。
            self.assertTrue(
                os.path.exists(victim),
                "expired file in a foreign tree must NOT be deleted",
            )
            self.assertTrue(
                os.path.islink(os.path.join(agent_dir, "logs")),
                "the hijacked leaf symlink must be left in place",
            )
            # 未被劫持的 pig 根仍按 7d TTL 正常清理。
            self.assertFalse(
                os.path.exists(stale),
                "legit expired file under .pig/logs must still be removed",
            )
            self.assertGreaterEqual(removed, 1)

            # 祖先软链场景：.pig 整个换成软链时同样拒绝。
            # victim 必须落在真实匹配的清理子路径（outside2/logs）里——
            # 若只在 outside2 根部放文件，即使删掉祖先防护 walk 也到不
            # 了它，断言照样过（假绿）。
            outside2 = os.path.join(td, "outside2")
            outside2_logs = os.path.join(outside2, "logs")
            os.makedirs(outside2_logs)
            victim2 = os.path.join(outside2_logs, "keep-me-2.log")
            with open(victim2, "w", encoding="utf-8") as f:
                f.write("keep")
            os.utime(victim2, (old_mtime, old_mtime))

            user_dir2 = os.path.join(base, "u_pig_ancestor")
            os.makedirs(user_dir2)
            os.symlink(outside2, os.path.join(user_dir2, ".pig"))

            with mock.patch.object(config, "session_base_dir", base), \
                 mock.patch.object(config, "session_retention_days", 7), \
                 mock.patch.object(config, "history_retention_days", 30), \
                 mock.patch.object(config, "dsh_state_dir", dsh_state), \
                 mock.patch.object(config, "dsh_home", dsh_home):
                clean_session_data()

            self.assertTrue(
                os.path.exists(victim2),
                "ancestor .pig symlink must not retarget deletes outside",
            )
            self.assertTrue(
                os.path.islink(os.path.join(user_dir2, ".pig")),
                "the ancestor symlink itself must be left in place",
            )

            # 中间层祖先软链场景：.pig/agent → 外部树。仅检叶子的实现
            # （.pig/agent/logs 是真实目录）会放过它并删到外部 victim。
            outside3 = os.path.join(td, "outside3")
            outside3_logs = os.path.join(outside3, "logs")
            os.makedirs(outside3_logs)
            victim3 = os.path.join(outside3_logs, "keep-me-3.log")
            with open(victim3, "w", encoding="utf-8") as f:
                f.write("keep")
            os.utime(victim3, (old_mtime, old_mtime))

            user_dir3 = os.path.join(base, "u_pig_mid")
            pig3 = os.path.join(user_dir3, ".pig")
            os.makedirs(pig3)
            os.symlink(outside3, os.path.join(pig3, "agent"))

            with mock.patch.object(config, "session_base_dir", base), \
                 mock.patch.object(config, "session_retention_days", 7), \
                 mock.patch.object(config, "history_retention_days", 30), \
                 mock.patch.object(config, "dsh_state_dir", dsh_state), \
                 mock.patch.object(config, "dsh_home", dsh_home):
                clean_session_data()

            self.assertTrue(
                os.path.exists(victim3),
                "intermediate .pig/agent symlink must not retarget "
                "deletes outside",
            )
            self.assertTrue(
                os.path.islink(os.path.join(pig3, "agent")),
                "the intermediate symlink itself must be left in place",
            )


class TestMainLoopSerialWiring(unittest.IsolatedAsyncioTestCase):
    """生产 main_loop 必须通过 _enqueue_and_wait 串行派发入站用户消息。"""

    def setUp(self):
        from wechatbridge import main as main_mod
        self.main = main_mod
        self._orig_inbox = list(main_mod._inbox)
        self._orig_arrived = main_mod._inbox_arrived
        main_mod._inbox.clear()
        main_mod._inbox_arrived = None
        self.addCleanup(self._restore_inbox)

    def _restore_inbox(self):
        self.main._inbox.clear()
        self.main._inbox.extend(self._orig_inbox)
        self.main._inbox_arrived = self._orig_arrived

    async def test_main_loop_dispatches_via_enqueue_and_wait(self):
        in_flight = 0
        max_concurrent = 0
        processed = []

        orig_sleep = asyncio.sleep

        async def _fake_pm(client, msg):
            nonlocal in_flight, max_concurrent
            in_flight += 1
            max_concurrent = max(max_concurrent, in_flight)
            await orig_sleep(0.02)
            processed.append(msg["context_token"])
            in_flight -= 1

        fake_client = MagicMock()
        fake_client.state = MagicMock()
        fake_client.state.load.return_value = True
        fake_client.state.baseurl = "https://ilink.test"
        fake_client.state.bot_token = "tok-1"
        fake_client.close = AsyncMock()

        poll_calls = 0

        async def _fake_get_updates(buf, baseurl, bot_token):
            nonlocal poll_calls
            poll_calls += 1
            if poll_calls == 1:
                return ([
                    {"message_type": 1, "from_user_id": "u1", "context_token": "c1", "message_id": "m1"},
                    {"message_type": 1, "from_user_id": "u1", "context_token": "c2", "message_id": "m2"},
                ], "buf-1")
            fake_client.state.bot_token = ""
            return ([], "buf-1")

        fake_client.get_updates = _fake_get_updates

        class _StopLoop(BaseException):
            pass

        async def _fake_sleep(secs):
            if secs == 2:
                raise _StopLoop()
            return await orig_sleep(secs)

        with mock.patch.object(self.main, "ILinkClient", return_value=fake_client), \
             mock.patch.object(self.main, "_DRAIN_TIMEOUT_S", 0.1), \
             mock.patch.object(self.main, "ensure_runtime_dirs"), \
             mock.patch.object(self.main, "clean_scratch"), \
             mock.patch.object(self.main, "update_check_loop", new=MagicMock()), \
             mock.patch.object(self.main, "periodic_clean_scratch", new=MagicMock()), \
             mock.patch.object(self.main, "_spawn_bg"), \
             mock.patch.object(self.main, "process_message", new=_fake_pm), \
             mock.patch.object(self.main.asyncio, "sleep", new=_fake_sleep):
            with self.assertRaises(_StopLoop):
                await self.main.main_loop()

        self.assertEqual(max_concurrent, 1, "main_loop 必须串行处理入站消息")
        self.assertEqual(processed, ["c1", "c2"])
        fake_client.close.assert_awaited_once()


class TestOutboxAndTokenRefreshRegression(unittest.IsolatedAsyncioTestCase):
    """待发队列冲刷、软链拒绝、FAILED 入队、mid-flight token 刷新与分片续传回归。"""

    def setUp(self):
        from wechatbridge import main as main_mod
        self.main = main_mod
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self._outbox_path = os.path.join(self._td.name, "pending_replies.json")
        self._orig_token = main_mod._latest_context_token
        self._orig_user = main_mod._last_inbound_user
        main_mod.reset_context_token()
        self.addCleanup(self._restore_token)

    def _restore_token(self):
        self.main._latest_context_token = self._orig_token
        self.main._last_inbound_user = self._orig_user

    def _client(self):
        from wechatbridge.ilink import SendResult
        client = MagicMock()
        client.state = MagicMock()
        client.state.baseurl = "https://ilink.test"
        client.state.bot_token = "bot-tok"
        client.send_message = AsyncMock(return_value=SendResult.OK)
        client.send_media = AsyncMock(return_value=SendResult.OK)
        return client

    async def test_flush_pending_replies_text_and_media_with_context_token(self):
        media_path = os.path.join(self._td.name, "doc.txt")
        with open(media_path, "w", encoding="utf-8") as f:
            f.write("hello")
        client = self._client()
        self.main.remember_context_token("ctx-init", "u1")
        with mock.patch.object(self.main.config, "pending_reply_path", self._outbox_path):
            self.main._outbox_append({"kind": "text", "text": "queued reply"})
            self.main._outbox_append({"kind": "media", "path": media_path})
            await self.main.flush_pending_replies(client, context_token="ctx-fresh")
            self.assertEqual(self.main._outbox_load(), [])

        client.send_message.assert_awaited_once()
        self.assertIn("queued reply", client.send_message.await_args.kwargs["text"])
        self.assertEqual(client.send_message.await_args.kwargs["context_token"], "ctx-init")
        client.send_media.assert_awaited_once()
        self.assertEqual(client.send_media.await_args.kwargs["path"], media_path)

    async def test_flush_pending_replies_skips_missing_media_without_blocking_text(self):
        missing = os.path.join(self._td.name, "missing.png")
        client = self._client()
        self.main.remember_context_token("ctx-1", "u1")
        with mock.patch.object(self.main.config, "pending_reply_path", self._outbox_path):
            self.main._outbox_append({"kind": "media", "path": missing})
            self.main._outbox_append({"kind": "text", "text": "after missing media"})
            await self.main.flush_pending_replies(client, context_token="ctx-1")
            self.assertEqual(self.main._outbox_load(), [])

        client.send_media.assert_not_awaited()
        texts = [c.kwargs["text"] for c in client.send_message.await_args_list]
        self.assertTrue(any("已失效" in t for t in texts))
        self.assertTrue(any("after missing media" in t for t in texts))

    def test_outbox_load_refuses_symlink(self):
        real_file = os.path.join(self._td.name, "real.json")
        with open(real_file, "w", encoding="utf-8") as f:
            f.write('[{"kind":"text","text":"secret"}]')
        os.symlink(real_file, self._outbox_path)
        with mock.patch.object(self.main.config, "pending_reply_path", self._outbox_path):
            self.assertEqual(self.main._outbox_load(), [])

    def test_outbox_load_corrupt_non_utf8_returns_empty(self):
        with open(self._outbox_path, "wb") as f:
            f.write(b"\xff\xfe\x00")
        with mock.patch.object(self.main.config, "pending_reply_path", self._outbox_path):
            self.assertEqual(self.main._outbox_load(), [])

    async def test_send_to_user_and_media_queue_on_failed(self):
        from wechatbridge.ilink import SendResult
        client = self._client()
        client.send_message = AsyncMock(return_value=SendResult.FAILED)
        client.send_media = AsyncMock(return_value=SendResult.FAILED)
        self.main.remember_context_token("ctx-1", "u1")

        with mock.patch.object(self.main.config, "pending_reply_path", self._outbox_path):
            r1 = await self.main.send_to_user(client, "lost text", context_token="ctx-1", to_user="u1")
            r2 = await self.main.send_media_to_user(client, "/tmp/a.pdf", context_token="ctx-1", to_user="u1")
            items = self.main._outbox_load()

        self.assertIs(r1, SendResult.FAILED)
        self.assertIs(r2, SendResult.FAILED)
        self.assertEqual(items, [
            {"kind": "text", "text": "lost text"},
            {"kind": "media", "path": "/tmp/a.pdf"},
        ])

    async def test_send_to_user_refreshes_token_updated_mid_flight(self):
        from wechatbridge.ilink import SendResult
        client = self._client()
        self.main.remember_context_token("ctx-old", "u1")
        seen_tokens = []

        async def _send_msg(**kwargs):
            seen_tokens.append(kwargs["context_token"])
            if len(seen_tokens) == 1:
                self.main.remember_context_token("ctx-new", "u1")
                return SendResult.TOKEN_INVALID
            return SendResult.OK

        client.send_message = AsyncMock(side_effect=_send_msg)
        with mock.patch.object(self.main.config, "pending_reply_path", self._outbox_path):
            res = await self.main.send_to_user(client, "hello", context_token="ctx-old", to_user="u1")
            self.assertEqual(self.main._outbox_load(), [])

        self.assertIs(res, SendResult.OK)
        self.assertEqual(seen_tokens, ["ctx-old", "ctx-new"])

    async def test_send_to_user_multichunk_partial_failure_retries_and_queues_remainder_only(self):
        from wechatbridge.ilink import SendResult
        client = self._client()
        self.main.remember_context_token("ctx-1", "u1")
        calls = []

        async def _send_retry(**kwargs):
            calls.append((kwargs["text"], kwargs["context_token"]))
            if len(calls) == 1:
                return SendResult.OK
            if len(calls) == 2:
                self.main.remember_context_token("ctx-2", "u1")
                return SendResult.TOKEN_INVALID
            return SendResult.OK

        client.send_message = AsyncMock(side_effect=_send_retry)
        with mock.patch.object(self.main.config, "message_chunk_chars", 5), \
             mock.patch.object(self.main.config, "pending_reply_path", self._outbox_path):
            res = await self.main.send_to_user(client, "AAAAABBBBBCCCCC", context_token="ctx-1", to_user="u1")
            self.assertEqual(self.main._outbox_load(), [])

        self.assertIs(res, SendResult.OK)
        self.assertEqual(calls, [
            ("AAAAA", "ctx-1"),
            ("BBBBB", "ctx-1"),
            ("BBBBB", "ctx-2"),
            ("CCCCC", "ctx-2"),
        ])

        # Case B: partial FAILED queues each unsent chunk independently
        # (never joining chunks with "".join, which would glue code fences)
        self.main.remember_context_token("ctx-3", "u1")
        client.send_message = AsyncMock(side_effect=[SendResult.OK, SendResult.FAILED])
        with mock.patch.object(self.main.config, "message_chunk_chars", 5), \
             mock.patch.object(self.main.config, "pending_reply_path", self._outbox_path):
            res2 = await self.main.send_to_user(client, "AAAAABBBBBCCCCC", context_token="ctx-3", to_user="u1")
            items = self.main._outbox_load()

        self.assertIs(res2, SendResult.FAILED)
        self.assertEqual(items, [
            {"kind": "text", "text": "BBBBB"},
            {"kind": "text", "text": "CCCCC"},
        ])


class TestWorkspaceDirResolutionRegression(unittest.IsolatedAsyncioTestCase):
    """resolve_workspace_dir 四种解析情形、非法/软链拒绝及外层错误气泡回归。"""

    def test_resolve_workspace_dir_four_cases(self):
        from wechatbridge.runner_common import resolve_workspace_dir

        with tempfile.TemporaryDirectory() as td:
            # 1. 空目录 -> 创建 main 并写入 .workspace
            b1 = os.path.join(td, "b1")
            p1 = resolve_workspace_dir(b1)
            self.assertEqual(p1, os.path.join(b1, "main"))
            self.assertTrue(os.path.isdir(p1))
            with open(os.path.join(b1, ".workspace"), "r", encoding="utf-8") as f:
                self.assertEqual(f.read().strip(), "main")

            # 2. 单历史目录 -> 沿用该目录并写入 .workspace
            b2 = os.path.join(td, "b2")
            legacy = os.path.join(b2, "u_legacy")
            os.makedirs(legacy)
            p2 = resolve_workspace_dir(b2)
            self.assertEqual(p2, legacy)
            with open(os.path.join(b2, ".workspace"), "r", encoding="utf-8") as f:
                self.assertEqual(f.read().strip(), "u_legacy")

            # 3. 多历史目录 -> 取 mtime 最新者
            b3 = os.path.join(td, "b3")
            d_old = os.path.join(b3, "u_old")
            d_new = os.path.join(b3, "u_new")
            os.makedirs(d_old)
            os.makedirs(d_new)
            now = time.time()
            os.utime(d_old, (now - 100, now - 100))
            os.utime(d_new, (now, now))
            p3 = resolve_workspace_dir(b3)
            self.assertEqual(p3, d_new)

            # 4. 已有 .workspace 指向有效目录 -> 直接使用
            with open(os.path.join(b3, ".workspace"), "w", encoding="utf-8") as f:
                f.write("u_old\n")
            p4 = resolve_workspace_dir(b3)
            self.assertEqual(p4, d_old)

    def test_resolve_workspace_dir_rejects_escape_and_symlink_and_handles_chmod_oserror(self):
        from wechatbridge.runner_common import resolve_workspace_dir

        with tempfile.TemporaryDirectory() as td:
            for bad in ("../escape", "/tmp/abs", "a/b", ".."):
                b = os.path.join(td, f"bad_{abs(hash(bad))}")
                os.makedirs(b)
                with open(os.path.join(b, ".workspace"), "w", encoding="utf-8") as f:
                    f.write(bad + "\n")
                with self.assertRaises(ValueError):
                    resolve_workspace_dir(b)

            b_sym = os.path.join(td, "sym")
            os.makedirs(b_sym)
            target = os.path.join(td, "real_marker")
            with open(target, "w", encoding="utf-8") as f:
                f.write("main\n")
            os.symlink(target, os.path.join(b_sym, ".workspace"))
            with self.assertRaises(ValueError):
                resolve_workspace_dir(b_sym)

            b_chmod = os.path.join(td, "chmod_err")
            with mock.patch("os.chmod", side_effect=OSError("chmod denied")):
                p = resolve_workspace_dir(b_chmod)
            self.assertEqual(p, os.path.join(b_chmod, "main"))

    async def test_process_message_impl_replies_error_bubble_on_workspace_value_error(self):
        from wechatbridge import main as main_mod
        from wechatbridge.ilink import SendResult

        client = MagicMock()
        client.state = MagicMock()
        client.state.baseurl = "https://ilink.test"
        client.state.bot_token = "tok"
        client.send_message = AsyncMock(return_value=SendResult.OK)

        msg = {
            "from_user_id": "u_ok",
            "context_token": "ctx-ws",
            "item_list": [{"type": 1, "text_item": {"text": "hi"}}],
        }
        with mock.patch.object(main_mod.config, "progress_notice", False), \
             mock.patch.object(main_mod, "flush_pending_replies", new=AsyncMock()), \
             mock.patch.object(main_mod, "maybe_notify_admin", new=AsyncMock()), \
             mock.patch.object(main_mod, "gate_and_run", new=AsyncMock(side_effect=ValueError("workspace marker is not a regular file"))), \
             mock.patch.object(main_mod, "send_to_user", new=AsyncMock(return_value=SendResult.OK)) as mock_send:
            await main_mod._process_message_impl(client, msg)

        mock_send.assert_awaited_once()
        self.assertIn("工作区异常", mock_send.await_args.args[1])
        self.assertFalse(mock_send.await_args.kwargs["queue_on_failure"])


class TestGetUpdatesCursorPreservation(unittest.IsolatedAsyncioTestCase):
    """get_updates 返回 None 或空串游标时不得抹掉旧游标。"""

    async def test_get_updates_none_or_empty_cursor_preserves_old_buf(self):
        from wechatbridge.ilink import ILinkClient

        client = ILinkClient()
        try:
            for bad_cursor in (None, ""):
                resp = MagicMock()
                resp.raise_for_status = MagicMock()
                resp.json.return_value = {
                    "ret": 0,
                    "msgs": [{"message_type": 1}],
                    "get_updates_buf": bad_cursor,
                }
                with mock.patch.object(client.http_client, "post", new=AsyncMock(return_value=resp)):
                    msgs, new_buf = await client.get_updates("buf-prev", "https://ilink.test", "tok")
                self.assertEqual(len(msgs), 1)
                self.assertEqual(new_buf, "buf-prev")
        finally:
            await client.close()


class TestAccountVerifyClassification(unittest.IsolatedAsyncioTestCase):
    """account_verify 分类优先级与不可重试语义验证。"""

    def test_account_verify_patterns_and_no_throttle(self):
        from wechatbridge.runner_common import (
            _classify_cli_error,
            format_cli_error,
            is_upstream_throttle_reply,
        )

        samples = [
            "Eligibility check failed: RESOURCE_EXHAUSTED (code 429)",
            "Account is not eligible for this service",
            "Please verify your account to continue",
        ]
        for s in samples:
            self.assertEqual(_classify_cli_error(s, backend="agy"), "account_verify", msg=s)
            formatted = format_cli_error(s, backend="agy")
            self.assertIn("🔴 **账号需要验证**", formatted)
            self.assertIn("运行 `agy`", formatted)
            self.assertFalse(is_upstream_throttle_reply(formatted), msg=s)

    def test_resource_exhausted_with_eligibility_word_not_misclassified(self):
        from wechatbridge.runner_common import _classify_cli_error

        self.assertEqual(
            _classify_cli_error(
                "RESOURCE_EXHAUSTED: quota exceeded for eligibility checks",
                backend="agy",
            ),
            "quota",
        )

    async def test_non_retryable_categories_never_trigger_upstream_retry(self):
        from wechatbridge import main as main_mod
        from wechatbridge.runner_common import format_cli_error

        samples = [
            "Please log in to continue",
            "Eligibility check failed: RESOURCE_EXHAUSTED",
            "INVALID_ARGUMENT: bad field",
            "context length exceeded",
            "request payload size exceeds the limit",
        ]
        for raw in samples:
            reply_text = format_cli_error(raw, backend="agy")
            calls = 0

            from wechatbridge.runner_common import build_cli_error_result

            async def _fake_run(_prompt):
                nonlocal calls
                calls += 1
                return build_cli_error_result(raw, backend="agy")

            client = MagicMock()
            with mock.patch.object(main_mod, "_run_llm", side_effect=_fake_run), \
                 mock.patch.object(main_mod, "send_to_user", new=AsyncMock()):
                out_reply, _ = await main_mod._run_llm_with_guard(
                    client, "alice", "ctx-1", "hi",
                )
            self.assertEqual(calls, 1, msg=f"Should not retry: {raw}")
            self.assertEqual(out_reply, reply_text)


class TestBatchCoalesceAndInterrupt(unittest.IsolatedAsyncioTestCase):
    """批量自适应防抖、30s 初期打断合并、/stop 与控制消息隔离。"""

    def setUp(self):
        from wechatbridge import main as main_mod
        self.main = main_mod
        self._orig_inbox = list(main_mod._inbox)
        self._orig_arrived = main_mod._inbox_arrived
        self._orig_active = main_mod._active_run
        self._orig_stopped = main_mod._last_stopped_by_user
        self._orig_pending = main_mod.pending_confirm
        main_mod._inbox.clear()
        main_mod._inbox_arrived = None
        main_mod._active_run = None
        main_mod._last_stopped_by_user = False
        main_mod.pending_confirm = None
        self.addCleanup(self._restore)

    def _restore(self):
        self.main._inbox.clear()
        self.main._inbox.extend(self._orig_inbox)
        self.main._inbox_arrived = self._orig_arrived
        self.main._active_run = self._orig_active
        self.main._last_stopped_by_user = self._orig_stopped
        self.main.pending_confirm = self._orig_pending

    def _client(self):
        client = MagicMock()
        client.state = MagicMock()
        client.state.baseurl = "https://example.test"
        client.state.bot_token = "tok"
        # Minimal valid 1x1 PNG bytes
        png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
        client.download_and_decrypt_media = AsyncMock(return_value=png_bytes)
        return client

    def _text_msg(self, text: str, *, user: str = "alice", ctx: str = "ctx-1") -> dict:
        return {
            "from_user_id": user,
            "context_token": ctx,
            "item_list": [{"type": 1, "text_item": {"text": text}}],
        }

    def _img_msg(self, *, user: str = "alice", ctx: str = "ctx-img") -> dict:
        return {
            "from_user_id": user,
            "context_token": ctx,
            "item_list": [
                {
                    "type": 2,
                    "image_item": {
                        "media": {
                            "encrypt_query_param": "enc",
                            "aes_key": "AAAAAAAAAAAAAAAAAAAAAA==",
                        }
                    },
                }
            ],
        }

    async def test_burst_images_and_text_coalesce_into_single_run(self):
        base = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(base, ignore_errors=True))
        prompts = []
        sent = []

        async def _fake_gate(_client, _user, _ctx, prompt, **_kw):
            prompts.append(prompt)
            return "ok", []

        async def _fake_send(_client, text, **_kw):
            sent.append((text, _kw.get("context_token")))
            return MagicMock()

        client = self._client()
        with mock.patch.object(self.main.config, "progress_notice", False), \
             mock.patch.object(self.main.config, "session_base_dir", base), \
             mock.patch.object(self.main.config, "batch_debounce_text_s", 0.05), \
             mock.patch.object(self.main.config, "batch_debounce_media_s", 0.05), \
             mock.patch.object(self.main.config, "batch_debounce_max_s", 0.5), \
             mock.patch.object(self.main, "flush_pending_replies", new=AsyncMock()), \
             mock.patch.object(self.main, "maybe_notify_admin", new=AsyncMock()), \
             mock.patch.object(self.main, "send_artifacts_back", new=AsyncMock()), \
             mock.patch.object(self.main, "gate_and_run", side_effect=_fake_gate), \
             mock.patch.object(self.main, "send_to_user", side_effect=_fake_send):
            worker = asyncio.create_task(self.main._serial_worker(client))
            t1 = asyncio.create_task(self.main._enqueue_and_wait(client, self._img_msg(ctx="ctx-1")))
            t2 = asyncio.create_task(self.main._enqueue_and_wait(client, self._img_msg(ctx="ctx-2")))
            t3 = asyncio.create_task(self.main._enqueue_and_wait(client, self._text_msg("帮我对比这两张图", ctx="ctx-3")))
            await asyncio.gather(t1, t2, t3)
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

        self.assertEqual(len(prompts), 1)
        self.assertIn("以下是用户按时间顺序连续发送的多条消息", prompts[0])
        self.assertEqual(prompts[0].count("@"), 2)
        self.assertIn("帮我对比这两张图", prompts[0])
        self.assertEqual(sent[-1][1], "ctx-3")

    async def test_pure_multi_image_coalesce_and_max_images_split(self):
        base = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(base, ignore_errors=True))
        prompts = []
        sent = []

        async def _fake_gate(_client, _user, _ctx, prompt, **_kw):
            prompts.append(prompt)
            return "ok", []

        async def _fake_send(_client, text, **_kw):
            sent.append(text)
            return MagicMock()

        client = self._client()
        with mock.patch.object(self.main.config, "progress_notice", False), \
             mock.patch.object(self.main.config, "session_base_dir", base), \
             mock.patch.object(self.main.config, "batch_debounce_text_s", 0.05), \
             mock.patch.object(self.main.config, "batch_debounce_media_s", 0.05), \
             mock.patch.object(self.main.config, "batch_debounce_max_s", 0.5), \
             mock.patch.object(self.main.config, "batch_max_images", 2), \
             mock.patch.object(self.main, "flush_pending_replies", new=AsyncMock()), \
             mock.patch.object(self.main, "maybe_notify_admin", new=AsyncMock()), \
             mock.patch.object(self.main, "send_artifacts_back", new=AsyncMock()), \
             mock.patch.object(self.main, "gate_and_run", side_effect=_fake_gate), \
             mock.patch.object(self.main, "send_to_user", side_effect=_fake_send):
            worker = asyncio.create_task(self.main._serial_worker(client))
            tasks = [
                asyncio.create_task(self.main._enqueue_and_wait(client, self._img_msg(ctx=f"c-{i}")))
                for i in range(3)
            ]
            await asyncio.gather(*tasks)
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

        self.assertEqual(len(prompts), 2)
        self.assertTrue(prompts[0].startswith("请结合以下按时间顺序发送的共 2 张图片"))
        self.assertTrue(any("单批图片已达上限" in s for s in sent))

    async def test_early_interrupt_cancels_subprocess_and_merges_rerun(self):
        base = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(base, ignore_errors=True))
        prompts = []
        first_started = asyncio.Event()
        subproc_terminated = asyncio.Event()

        async def _fake_gate(_client, _user, _ctx, prompt, **_kw):
            import sys as _sys
            prompts.append(prompt)
            if len(prompts) == 1:
                proc = await asyncio.create_subprocess_exec(
                    _sys.executable, "-c", "import time; time.sleep(30)",
                    preexec_fn=os.setsid if hasattr(os, "setsid") else None,
                )
                first_started.set()
                try:
                    await proc.wait()
                except asyncio.CancelledError:
                    from wechatbridge.runner_common import terminate_process
                    await terminate_process(proc, graceful=False)
                    self.assertIsNotNone(proc.returncode)
                    subproc_terminated.set()
                    raise
            return "merged-ok", []

        client = self._client()
        with mock.patch.object(self.main.config, "progress_notice", False), \
             mock.patch.object(self.main.config, "session_base_dir", base), \
             mock.patch.object(self.main.config, "batch_debounce_text_s", 0.02), \
             mock.patch.object(self.main.config, "batch_debounce_max_s", 0.2), \
             mock.patch.object(self.main.config, "interrupt_window_s", 30.0), \
             mock.patch.object(self.main, "flush_pending_replies", new=AsyncMock()), \
             mock.patch.object(self.main, "maybe_notify_admin", new=AsyncMock()), \
             mock.patch.object(self.main, "send_artifacts_back", new=AsyncMock()), \
             mock.patch.object(self.main, "gate_and_run", side_effect=_fake_gate), \
             mock.patch.object(self.main, "send_to_user", new=AsyncMock()):
            worker = asyncio.create_task(self.main._serial_worker(client))
            t1 = asyncio.create_task(self.main._enqueue_and_wait(client, self._text_msg("第一句", ctx="c1")))
            await asyncio.wait_for(first_started.wait(), timeout=2.0)
            t2 = asyncio.create_task(self.main._enqueue_and_wait(client, self._text_msg("不对改成第二句", ctx="c2")))
            await asyncio.wait_for(asyncio.gather(t1, t2), timeout=3.0)
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

        self.assertTrue(subproc_terminated.is_set())
        self.assertEqual(len(prompts), 2)
        self.assertEqual(prompts[0], "第一句")
        self.assertIn("第一句", prompts[1])
        self.assertIn("不对改成第二句", prompts[1])

    async def test_past_interrupt_window_does_not_interrupt_and_batches_after(self):
        base = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(base, ignore_errors=True))
        prompts = []
        first_started = asyncio.Event()
        release_first = asyncio.Event()

        async def _fake_gate(_client, _user, _ctx, prompt, **_kw):
            prompts.append(prompt)
            if len(prompts) == 1:
                first_started.set()
                await release_first.wait()
                return "first-done", []
            return "second-done", []

        client = self._client()
        with mock.patch.object(self.main.config, "progress_notice", False), \
             mock.patch.object(self.main.config, "session_base_dir", base), \
             mock.patch.object(self.main.config, "batch_debounce_text_s", 0.02), \
             mock.patch.object(self.main.config, "batch_debounce_max_s", 0.2), \
             mock.patch.object(self.main.config, "interrupt_window_s", 0.01), \
             mock.patch.object(self.main, "flush_pending_replies", new=AsyncMock()), \
             mock.patch.object(self.main, "maybe_notify_admin", new=AsyncMock()), \
             mock.patch.object(self.main, "send_artifacts_back", new=AsyncMock()), \
             mock.patch.object(self.main, "gate_and_run", side_effect=_fake_gate), \
             mock.patch.object(self.main, "send_to_user", new=AsyncMock()):
            worker = asyncio.create_task(self.main._serial_worker(client))
            t1 = asyncio.create_task(self.main._enqueue_and_wait(client, self._text_msg("长任务", ctx="c1")))
            await asyncio.wait_for(first_started.wait(), timeout=2.0)
            await asyncio.sleep(0.03)  # exceed 0.01s interrupt window
            t2 = asyncio.create_task(self.main._enqueue_and_wait(client, self._text_msg("后续A", ctx="c2")))
            t3 = asyncio.create_task(self.main._enqueue_and_wait(client, self._text_msg("后续B", ctx="c3")))
            await asyncio.sleep(0.02)
            self.assertFalse(t1.done())
            release_first.set()
            await asyncio.wait_for(asyncio.gather(t1, t2, t3), timeout=3.0)
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

        self.assertEqual(len(prompts), 2)
        self.assertEqual(prompts[0], "长任务")
        self.assertIn("后续A", prompts[1])
        self.assertIn("后续B", prompts[1])

    async def test_stop_command_running_and_idle(self):
        base = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(base, ignore_errors=True))
        sent = []
        started = asyncio.Event()

        async def _fake_gate(_client, _user, _ctx, _prompt, **_kw):
            started.set()
            await asyncio.sleep(10)
            return "never", []

        async def _fake_send(_client, text, **_kw):
            sent.append(text)
            return MagicMock()

        client = self._client()
        with mock.patch.object(self.main.config, "progress_notice", False), \
             mock.patch.object(self.main.config, "session_base_dir", base), \
             mock.patch.object(self.main.config, "batch_debounce_text_s", 0.02), \
             mock.patch.object(self.main.config, "batch_debounce_max_s", 0.2), \
             mock.patch.object(self.main, "flush_pending_replies", new=AsyncMock()), \
             mock.patch.object(self.main, "maybe_notify_admin", new=AsyncMock()), \
             mock.patch.object(self.main, "send_artifacts_back", new=AsyncMock()), \
             mock.patch.object(self.main, "gate_and_run", side_effect=_fake_gate), \
             mock.patch.object(self.main, "send_to_user", side_effect=_fake_send):
            worker = asyncio.create_task(self.main._serial_worker(client))
            # Idle /stop
            t_idle = asyncio.create_task(self.main._enqueue_and_wait(client, self._text_msg("/stop", ctx="c0")))
            await asyncio.wait_for(t_idle, timeout=2.0)
            # Running /stop
            t_run = asyncio.create_task(self.main._enqueue_and_wait(client, self._text_msg("跑个长任务", ctx="c1")))
            await asyncio.wait_for(started.wait(), timeout=2.0)
            t_stop = asyncio.create_task(self.main._enqueue_and_wait(client, self._text_msg("/stop", ctx="c2")))
            await asyncio.wait_for(asyncio.gather(t_run, t_stop), timeout=2.0)
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

        self.assertEqual(sent[0], "⚪ **当前没有正在执行的任务**")
        self.assertEqual(sent[1], "⚪ **已停止当前任务**")

    async def test_control_and_single_user_passthrough(self):
        """Single-user BOT: every inbound sender is processed normally; no
        whitelist rejection. /version is a control boundary; confirm replies
        do not merge into a running task."""
        base = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(base, ignore_errors=True))
        prompts = []
        sent = []
        started = asyncio.Event()
        release = asyncio.Event()

        async def _fake_gate(_client, _user, _ctx, prompt, **_kw):
            prompts.append(prompt)
            if len(prompts) == 1:
                started.set()
                await release.wait()
            return "ok", []

        async def _fake_send(_client, text, **_kw):
            sent.append((_kw.get("to_user"), text))
            return MagicMock()

        client = self._client()
        with mock.patch.object(self.main.config, "progress_notice", False), \
             mock.patch.object(self.main.config, "session_base_dir", base), \
             mock.patch.object(self.main.config, "batch_debounce_text_s", 0.05), \
             mock.patch.object(self.main.config, "batch_debounce_max_s", 0.2), \
             mock.patch.object(self.main.config, "interrupt_window_s", 30.0), \
             mock.patch.object(self.main, "flush_pending_replies", new=AsyncMock()), \
             mock.patch.object(self.main, "maybe_notify_admin", new=AsyncMock()), \
             mock.patch.object(self.main, "send_artifacts_back", new=AsyncMock()), \
             mock.patch.object(self.main, "gate_and_run", side_effect=_fake_gate), \
             mock.patch.object(self.main, "send_to_user", side_effect=_fake_send):
            worker = asyncio.create_task(self.main._serial_worker(client))
            # A different sender id is now just another user message: it does
            # not interrupt the running task (single serial worker), and gets
            # processed as usual once the current run finishes.
            t1 = asyncio.create_task(self.main._enqueue_and_wait(client, self._text_msg("alice-1", ctx="ca1")))
            await asyncio.wait_for(started.wait(), timeout=2.0)
            t_bob = asyncio.create_task(self.main._enqueue_and_wait(client, self._text_msg("bob-msg", user="bob", ctx="cb1")))
            await asyncio.sleep(0.02)
            self.assertFalse(t1.done(), "serial worker must not interrupt a running task")
            release.set()
            await asyncio.wait_for(asyncio.gather(t1, t_bob), timeout=2.0)

            # Normal msg followed immediately by /version -> flush normal first,
            # then /version separately (control boundary).
            t2 = asyncio.create_task(self.main._enqueue_and_wait(client, self._text_msg("alice-2", ctx="ca2")))
            t_cmd = asyncio.create_task(self.main._enqueue_and_wait(client, self._text_msg("/version", ctx="ca3")))
            await asyncio.wait_for(asyncio.gather(t2, t_cmd), timeout=2.0)

            # pending_confirm active -> confirmation reply does not merge
            self.main.pending_confirm = self.main.PendingConfirm(prompt="rm -rf /tmp/x", expire_at=time.time() + 60)
            with mock.patch.object(self.main, "_run_llm_with_guard", new=AsyncMock(return_value=("confirmed-ok", []))) as mock_confirm_run:
                t_y = asyncio.create_task(self.main._enqueue_and_wait(client, self._text_msg("y", ctx="ca4")))
                await asyncio.wait_for(t_y, timeout=2.0)
            mock_confirm_run.assert_awaited_once()
            self.assertEqual(mock_confirm_run.await_args.args[3], "rm -rf /tmp/x")

            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

        self.assertIn("alice-1", prompts)
        self.assertIn("bob-msg", prompts)  # no whitelist rejection
        self.assertIn("alice-2", prompts)
        self.assertFalse(any("未授权用户" in txt for _, txt in sent))
        self.assertTrue(any(u == "alice" and "版本信息" in txt for u, txt in sent))

    async def test_malformed_inbound_msg_does_not_kill_serial_worker(self):
        base = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(base, ignore_errors=True))
        prompts = []

        async def _fake_gate(_client, _user, _ctx, prompt, **_kw):
            prompts.append(prompt)
            return "ok", []

        client = self._client()
        malformed_none = {"from_user_id": "alice", "context_token": "ctx-bad1", "item_list": None}
        malformed_items = {
            "from_user_id": "alice",
            "context_token": "ctx-bad2",
            "item_list": [
                "not-a-dict",
                {"type": 1, "text_item": "not-a-dict"},
                {"type": 1, "text_item": {"text": 12345}},
                {"type": 2, "image_item": "not-a-dict"},
                {"type": 3, "voice_item": None},
                {"type": 4, "file_item": None},
            ],
        }
        with mock.patch.object(self.main.config, "progress_notice", False), \
             mock.patch.object(self.main.config, "session_base_dir", base), \
             mock.patch.object(self.main.config, "batch_debounce_text_s", 0.01), \
             mock.patch.object(self.main.config, "batch_debounce_max_s", 0.1), \
             mock.patch.object(self.main, "flush_pending_replies", new=AsyncMock()), \
             mock.patch.object(self.main, "maybe_notify_admin", new=AsyncMock()), \
             mock.patch.object(self.main, "send_artifacts_back", new=AsyncMock()), \
             mock.patch.object(self.main, "gate_and_run", side_effect=_fake_gate), \
             mock.patch.object(self.main, "send_to_user", new=AsyncMock(return_value=MagicMock())):
            worker = asyncio.create_task(self.main._serial_worker(client))
            await asyncio.wait_for(
                self.main._enqueue_and_wait(client, malformed_none), timeout=1.0
            )
            await asyncio.wait_for(
                self.main._enqueue_and_wait(client, malformed_items), timeout=1.0
            )
            await asyncio.wait_for(
                self.main._enqueue_and_wait(client, self._text_msg("normal-after-bad", ctx="ctx-ok")),
                timeout=1.0,
            )
            self.assertFalse(worker.done())
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

        self.assertEqual(prompts, ["normal-after-bad"])

    async def test_worker_cancel_simultaneous_with_user_interrupt(self):
        base = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(base, ignore_errors=True))
        started = asyncio.Event()

        async def _fake_gate(_client, _user, _ctx, _prompt, **_kw):
            started.set()
            await asyncio.sleep(10)
            return "never", []

        client = self._client()
        with mock.patch.object(self.main.config, "progress_notice", False), \
             mock.patch.object(self.main.config, "session_base_dir", base), \
             mock.patch.object(self.main.config, "batch_debounce_text_s", 0.02), \
             mock.patch.object(self.main.config, "batch_debounce_max_s", 0.2), \
             mock.patch.object(self.main.config, "interrupt_window_s", 30.0), \
             mock.patch.object(self.main, "flush_pending_replies", new=AsyncMock()), \
             mock.patch.object(self.main, "maybe_notify_admin", new=AsyncMock()), \
             mock.patch.object(self.main, "send_artifacts_back", new=AsyncMock()), \
             mock.patch.object(self.main, "gate_and_run", side_effect=_fake_gate), \
             mock.patch.object(self.main, "send_to_user", new=AsyncMock(return_value=MagicMock())):
            with self.subTest("interrupt_same_tick"):
                started.clear()
                worker = asyncio.create_task(self.main._serial_worker(client))
                t1 = asyncio.create_task(self.main._enqueue_and_wait(client, self._text_msg("first", ctx="c1")))
                await asyncio.wait_for(started.wait(), timeout=1.0)
                # Same-tick user interrupt + relogin worker.cancel()
                w2 = asyncio.get_running_loop().create_future()
                self.main._enqueue_inbox(self._text_msg("second", ctx="c2"), w2)
                self.assertTrue(self.main._active_run.interrupt_requested)
                worker.cancel()
                await asyncio.wait_for(asyncio.gather(worker, return_exceptions=True), timeout=1.0)
                self.assertTrue(worker.cancelled())
                await asyncio.wait_for(t1, timeout=1.0)
                self.assertTrue(t1.done())
                self.main._fail_waiters()
                await asyncio.wait_for(w2, timeout=1.0)
                self.assertTrue(w2.done())

            with self.subTest("stop_same_tick"):
                started.clear()
                worker = asyncio.create_task(self.main._serial_worker(client))
                t1 = asyncio.create_task(self.main._enqueue_and_wait(client, self._text_msg("first", ctx="c1")))
                await asyncio.wait_for(started.wait(), timeout=1.0)
                # Same-tick /stop + relogin worker.cancel()
                w_stop = asyncio.get_running_loop().create_future()
                self.main._enqueue_inbox(self._text_msg("/stop", ctx="c-stop"), w_stop)
                self.assertTrue(self.main._active_run.stop_requested)
                worker.cancel()
                await asyncio.wait_for(asyncio.gather(worker, return_exceptions=True), timeout=1.0)
                self.assertTrue(worker.cancelled())
                await asyncio.wait_for(t1, timeout=1.0)
                self.assertTrue(t1.done())
                self.main._fail_waiters()
                await asyncio.wait_for(w_stop, timeout=1.0)
                self.assertTrue(w_stop.done())

            with self.subTest("interrupt_task_done_before_worker_resume"):
                started.clear()
                worker = asyncio.create_task(self.main._serial_worker(client))
                t1 = asyncio.create_task(self.main._enqueue_and_wait(client, self._text_msg("first", ctx="c1")))
                await asyncio.wait_for(started.wait(), timeout=1.0)
                w2 = asyncio.get_running_loop().create_future()
                task = self.main._active_run.task
                task.add_done_callback(lambda _: worker.cancel())
                self.main._enqueue_inbox(self._text_msg("second", ctx="c2"), w2)
                self.assertTrue(self.main._active_run.interrupt_requested)
                await asyncio.wait_for(asyncio.gather(worker, return_exceptions=True), timeout=1.0)
                self.assertTrue(worker.cancelled())
                await asyncio.wait_for(t1, timeout=1.0)
                self.assertTrue(t1.done())
                self.main._fail_waiters()
                await asyncio.wait_for(w2, timeout=1.0)
                self.assertTrue(w2.done())

            with self.subTest("stop_task_done_before_worker_resume"):
                started.clear()
                worker = asyncio.create_task(self.main._serial_worker(client))
                t1 = asyncio.create_task(self.main._enqueue_and_wait(client, self._text_msg("first", ctx="c1")))
                await asyncio.wait_for(started.wait(), timeout=1.0)
                w_stop = asyncio.get_running_loop().create_future()
                task = self.main._active_run.task
                task.add_done_callback(lambda _: worker.cancel())
                self.main._enqueue_inbox(self._text_msg("/stop", ctx="c-stop"), w_stop)
                self.assertTrue(self.main._active_run.stop_requested)
                await asyncio.wait_for(asyncio.gather(worker, return_exceptions=True), timeout=1.0)
                self.assertTrue(worker.cancelled())
                await asyncio.wait_for(t1, timeout=1.0)
                self.assertTrue(t1.done())
                self.main._fail_waiters()
                await asyncio.wait_for(w_stop, timeout=1.0)
                self.assertTrue(w_stop.done())

    async def test_worker_cancel_in_pre_batch_debounce_releases_waiters(self):
        base = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(base, ignore_errors=True))
        started = asyncio.Event()

        async def _fake_gate(_client, _user, _ctx, _prompt, **_kw):
            started.set()
            await asyncio.sleep(10)
            return "never", []

        client = self._client()
        with mock.patch.object(self.main.config, "progress_notice", False), \
             mock.patch.object(self.main.config, "session_base_dir", base), \
             mock.patch.object(self.main.config, "batch_debounce_text_s", 0.3), \
             mock.patch.object(self.main.config, "batch_debounce_max_s", 1.0), \
             mock.patch.object(self.main.config, "interrupt_window_s", 30.0), \
             mock.patch.object(self.main, "flush_pending_replies", new=AsyncMock()), \
             mock.patch.object(self.main, "maybe_notify_admin", new=AsyncMock()), \
             mock.patch.object(self.main, "send_artifacts_back", new=AsyncMock()), \
             mock.patch.object(self.main, "gate_and_run", side_effect=_fake_gate), \
             mock.patch.object(self.main, "send_to_user", new=AsyncMock(return_value=MagicMock())):
            worker = asyncio.create_task(self.main._serial_worker(client))
            t1 = asyncio.create_task(self.main._enqueue_and_wait(client, self._text_msg("first", ctx="c1")))
            await asyncio.wait_for(started.wait(), timeout=1.0)
            t2 = asyncio.create_task(self.main._enqueue_and_wait(client, self._text_msg("second", ctx="c2")))
            await asyncio.sleep(0.03)
            # Worker is now in _await_inbox(pre_batch=...) debounce window
            worker.cancel()
            await asyncio.wait_for(asyncio.gather(worker, return_exceptions=True), timeout=1.0)
            self.assertTrue(worker.done())
            await asyncio.wait_for(asyncio.gather(t1, t2), timeout=1.0)

    async def test_stop_during_debounce_reports_cancelled_count(self):
        base = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(base, ignore_errors=True))
        sent = []

        async def _fake_send(_client, text, **_kw):
            sent.append(text)
            return MagicMock()

        client = self._client()
        with mock.patch.object(self.main.config, "progress_notice", False), \
             mock.patch.object(self.main.config, "session_base_dir", base), \
             mock.patch.object(self.main.config, "batch_debounce_text_s", 0.2), \
             mock.patch.object(self.main.config, "batch_debounce_max_s", 1.0), \
             mock.patch.object(self.main, "flush_pending_replies", new=AsyncMock()), \
             mock.patch.object(self.main, "maybe_notify_admin", new=AsyncMock()), \
             mock.patch.object(self.main, "send_artifacts_back", new=AsyncMock()), \
             mock.patch.object(self.main, "gate_and_run", new=AsyncMock(return_value=("ok", []))), \
             mock.patch.object(self.main, "send_to_user", side_effect=_fake_send):
            worker = asyncio.create_task(self.main._serial_worker(client))
            t1 = asyncio.create_task(self.main._enqueue_and_wait(client, self._text_msg("m1", ctx="c1")))
            t2 = asyncio.create_task(self.main._enqueue_and_wait(client, self._text_msg("m2", ctx="c2")))
            await asyncio.sleep(0.02)
            t_stop = asyncio.create_task(self.main._enqueue_and_wait(client, self._text_msg("/stop", ctx="c3")))
            await asyncio.wait_for(asyncio.gather(t1, t2, t_stop), timeout=2.0)
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0], "⚪ **已取消 2 条待处理消息**")

    async def test_batch_multi_media_notice_and_real_image_count(self):
        base = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(base, ignore_errors=True))
        sent = []

        async def _fake_send(_client, text, **_kw):
            sent.append(text)
            return MagicMock()

        two_img_msg = {
            "from_user_id": "alice",
            "context_token": "ctx-2img",
            "item_list": [
                {"type": 2, "image_item": {"media": {"encrypt_query_param": "e1", "aes_key": "AAAAAAAAAAAAAAAAAAAAAA=="}}},
                {"type": 2, "image_item": {"media": {"encrypt_query_param": "e2", "aes_key": "AAAAAAAAAAAAAAAAAAAAAA=="}}},
            ],
        }
        with mock.patch.object(self.main.config, "progress_notice", False):
            info = self.main._inspect_inbound_msg(two_img_msg)
        self.assertEqual(info.image_count, 2)

        client = self._client()
        with mock.patch.object(self.main.config, "progress_notice", False), \
             mock.patch.object(self.main.config, "session_base_dir", base), \
             mock.patch.object(self.main.config, "batch_debounce_text_s", 0.02), \
             mock.patch.object(self.main.config, "batch_debounce_media_s", 0.02), \
             mock.patch.object(self.main.config, "batch_debounce_max_s", 0.2), \
             mock.patch.object(self.main, "flush_pending_replies", new=AsyncMock()), \
             mock.patch.object(self.main, "maybe_notify_admin", new=AsyncMock()), \
             mock.patch.object(self.main, "send_artifacts_back", new=AsyncMock()), \
             mock.patch.object(self.main, "gate_and_run", new=AsyncMock(return_value=("batch-ok", []))), \
             mock.patch.object(self.main, "send_to_user", side_effect=_fake_send):
            worker = asyncio.create_task(self.main._serial_worker(client))
            t1 = asyncio.create_task(self.main._enqueue_and_wait(client, two_img_msg))
            t2 = asyncio.create_task(self.main._enqueue_and_wait(client, self._text_msg("看图", ctx="ctx-t")))
            await asyncio.wait_for(asyncio.gather(t1, t2), timeout=2.0)
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

        self.assertEqual(len(sent), 1)
        self.assertIn("单次消息仅处理首个附件，其余附件（图片/视频）已忽略，请分条发送", sent[0])


class TestV113Optimizations(unittest.IsolatedAsyncioTestCase):
    """v1.13.0: lookup-feature removal routing + P1-P5 regression probes."""

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.base = self._td.name

    async def test_lookup_feature_removed_share_link_and_slash_pass_through(self):
        """Removal regression: share tokens and the retired slash command go
        to normal gate_and_run; all 5 backend /help outputs never list it.

        Drives the REAL _process_message_body (not a stub of gate_and_run):
        a short link and the retired slash command must reach gate_and_run
        verbatim as the prompt.
        """
        import wechatbridge.main as main_mod
        # Build retired feature keywords dynamically so no literal reference
        # to the removed feature survives anywhere in the repository.
        cmd = "/" + "pr" + "ice"
        env = {
            "JD" + "UNION_APP_KEY": "k", "DATA" + "OKE_APP_KEY": "k",
        }
        cmd_fn = "_cmd_" + "pr" + "ice"
        auto_fn = "_maybe_handle_" + "pr" + "ice"
        mod_file = "pr" + "ice.py"

        seen_prompts = []
        client = MagicMock()

        async def fake_gate(client, user, ctx, prompt, **kw):
            seen_prompts.append(prompt)
            return ("gated:" + prompt, [])

        async def fake_send(*a, **kw):
            return SendResult.OK

        def _msg(text):
            return {
                "from_user_id": "u",
                "context_token": "c",
                "item_list": [{"type": 1, "text_item": {"text": text}}],
            }

        with mock.patch.dict(os.environ, env, clear=False):
            with mock.patch.object(main_mod, "gate_and_run", side_effect=fake_gate), \
                 mock.patch.object(main_mod, "send_to_user", side_effect=fake_send), \
                 mock.patch.object(main_mod, "flush_pending_replies", new=AsyncMock()), \
                 mock.patch.object(main_mod, "maybe_notify_admin", new=AsyncMock()), \
                 mock.patch.object(main_mod, "send_artifacts_back", new=AsyncMock()), \
                 mock.patch.object(main_mod, "load_prefs", return_value={}), \
                 mock.patch.object(main_mod, "_get_backend", return_value="agy"):
                await main_mod._process_message_body(client, _msg("https://u.jd.com/abc"))
                await main_mod._process_message_body(client, _msg(cmd + " 123"))
            self.assertEqual(seen_prompts, ["https://u.jd.com/abc", cmd + " 123"])
            self.assertFalse(hasattr(main_mod, cmd_fn))
            self.assertFalse(hasattr(main_mod, auto_fn))
            import wechatbridge as _wcb
            self.assertFalse(
                os.path.exists(os.path.join(os.path.dirname(_wcb.__file__), mod_file))
            )
            # 5 backend help outputs do not list the retired command.
            helpers = [
                ("wechatbridge.agy", "_cmd_help"),
                ("wechatbridge.codex", "_cmd_help"),
                ("wechatbridge.pig", "_cmd_pig_help"),
                ("wechatbridge.dsh", "_cmd_help"),
                ("wechatbridge.grok", "_cmd_help"),
            ]
            import importlib
            for mod_name, fn_name in helpers:
                mod = importlib.import_module(mod_name)
                text = getattr(mod, fn_name)()
                self.assertNotIn(cmd, text, msg=mod_name)

    def test_s2_clean_cache_invalidates_on_overwrite_and_key_rotation(self):
        """P1 S2: a cached-clean artifact overwritten with a live key (or after
        key rotation) is re-scanned and blocked at send-time."""
        import wechatbridge.runner_common as rc
        key1 = "CACHEKEY1234567890-token"
        key2 = "ROTATEDKEY0987654321-token"
        sess = os.path.join(self.base, "sess")
        os.makedirs(sess, exist_ok=True)
        artifact = os.path.join(sess, "out.txt")
        with open(artifact, "wb") as f:
            f.write(b"clean artifact payload")
        old = time.time() - 5
        os.utime(artifact, (old, old))
        with mock.patch.dict(os.environ, {"WECHATBRIDGE_MAGPIE_API_KEY": key1}, clear=False):
            self.assertFalse(rc.is_sensitive_artifact_path(artifact, sess))
            self.assertFalse(rc.is_sensitive_artifact_path(artifact, sess))  # cache hit
            # Overwrite with key1; backdate so any stale cache would be trusted.
            with open(artifact, "wb") as f:
                f.write(("x" * 100 + key1 + "y" * 100).encode())
            os.utime(artifact, (old, old))
            self.assertTrue(rc.is_sensitive_artifact_path(artifact, sess),
                            "overwrite with live key must invalidate clean cache")
        # Key rotation: new clean artifact cached under key1, then key2 injected.
        with open(artifact, "wb") as f:
            f.write(b"clean again")
        os.utime(artifact, (old, old))
        with mock.patch.dict(os.environ, {"WECHATBRIDGE_MAGPIE_API_KEY": key1}, clear=False):
            self.assertFalse(rc.is_sensitive_artifact_path(artifact, sess))
        with open(artifact, "wb") as f:
            f.write(("z" * 100 + key2 + "w" * 100).encode())
        os.utime(artifact, (old, old))
        with mock.patch.dict(os.environ, {"WECHATBRIDGE_MAGPIE_API_KEY": key2}, clear=False):
            self.assertTrue(rc.is_sensitive_artifact_path(artifact, sess),
                            "rotated key must invalidate key-digest cache")

    def test_s7_streaming_crypto_roundtrip_and_bad_padding(self):
        """P2 S7: non-block-aligned multi-chunk roundtrip returns bytes;
        corrupt padding and bad lengths raise ValueError."""
        from wechatbridge import ilink as il
        key = os.urandom(16)
        raw = os.urandom(600 * 1024 + 13)
        ct = il._encrypt_aes_ecb(raw, key)
        self.assertIs(type(ct), bytes)
        self.assertEqual(il._decrypt_aes_ecb(ct, key), raw)
        # clear_source on bytearray zeroes source, returns plaintext.
        ba = bytearray(ct)
        self.assertEqual(il._decrypt_aes_ecb_stream(ba, key, clear_source=True), raw)
        self.assertEqual(len(ba), 0)
        # bad lengths always ValueError
        for bad in (b"", b"x" * 15, b"x" * 17):
            with self.assertRaises(ValueError):
                il._decrypt_aes_ecb_stream(bad, key)
        # corrupt padding -> ValueError. Build the bad ciphertext
        # deterministically: encrypt raw blocks whose final bytes cannot be
        # valid PKCS7 padding (pad length 2 with a mismatched byte, pad
        # length 0, pad length 17). The old XOR flip on random ciphertext
        # had ~1/256 chance of accidentally yielding valid padding and
        # flaked this assertion.
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        for tail in (b"\x00\x02", b"\x00\x00", b"\x00\x11"):
            enc = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
            bad_ct = enc.update(b"\x00" * 14 + tail) + enc.finalize()
            with self.assertRaises(ValueError):
                il._decrypt_aes_ecb(bad_ct, key)

    async def test_p3_batch_concurrent_bounded_and_order_preserved(self):
        """P3: 6 images download with 1 < max_inflight <= 3, out-of-order
        completion still yields ordered @paths, latest token kept."""
        import wechatbridge.main as mm
        batch = []
        for i in range(6):
            batch.append({
                "from_user_id": "alice",
                "context_token": f"ctx-{i}",
                "item_list": [
                    {"type": 1, "text_item": {"text": f"cap-{i}"}},
                    {"type": 2, "image_item": {"media": {
                        "aes_key": "AAAAAAAAAAAAAAAAAAAAAA==", "encrypt_query_param": f"q{i}",
                    }}},
                ],
            })
        state = {"n": 0, "max": 0, "order": []}
        png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16

        async def fake_dl(media):
            state["n"] += 1
            state["max"] = max(state["max"], state["n"])
            idx = int(media["encrypt_query_param"][1:])
            # Reverse delays to force out-of-order completion.
            await asyncio.sleep(0.02 * (6 - idx))
            state["n"] -= 1
            return png

        captured = {}

        async def fake_gate(client, user, ctx, prompt, **kw):
            captured["prompt"] = prompt
            return ("ok", [])

        async def fake_send(*a, **kw):
            return SendResult.OK

        client = MagicMock()
        client.download_and_decrypt_media = AsyncMock(side_effect=fake_dl)
        with mock.patch.object(mm.config, "session_base_dir", self.base), \
             mock.patch.object(mm, "flush_pending_replies", new=AsyncMock()), \
             mock.patch.object(mm, "maybe_notify_admin", new=AsyncMock()), \
             mock.patch.object(mm, "send_artifacts_back", new=AsyncMock()), \
             mock.patch.object(mm, "gate_and_run", side_effect=fake_gate), \
             mock.patch.object(mm, "send_to_user", side_effect=fake_send):
            mm.reset_context_token()
            await mm._process_batch_body(client, batch)

        self.assertGreater(state["max"], 1)
        self.assertLessEqual(state["max"], 3)
        prompt = captured["prompt"]
        paths = [seg for seg in prompt.split() if seg.startswith("@")]
        self.assertEqual(len(paths), 6)
        # 6 distinct @paths, all under session images dir (order == input order
        # is guaranteed by Phase C assembly; verify no duplicates/missing).
        self.assertEqual(len(set(paths)), 6)
        # Each message carries a unique ascending caption; Phase C must assemble
        # them in strict input order even though downloads finish out of order.
        caps = [seg for seg in prompt.split() if seg.startswith("cap-")]
        self.assertEqual(caps, [f"cap-{i}" for i in range(6)])
        self.assertEqual(mm.get_latest_context_token(), "ctx-5")

    async def test_p3_batch_cancel_drains_inflight_downloads(self):
        """P3 cancellation safety: cancelling the batch cancels and awaits all
        in-flight download tasks (no orphan HTTP streams)."""
        import wechatbridge.main as mm
        batch = []
        for i in range(4):
            batch.append({
                "from_user_id": "alice", "context_token": f"ctx-{i}",
                "item_list": [{"type": 2, "image_item": {"media": {
                    "aes_key": "AAAAAAAAAAAAAAAAAAAAAA==", "encrypt_query_param": f"q{i}",
                }}}],
            })
        tasks_started = []
        png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 8

        async def slow_dl(media):
            tasks_started.append(asyncio.current_task())
            await asyncio.sleep(5)
            return png

        client = MagicMock()
        client.download_and_decrypt_media = AsyncMock(side_effect=slow_dl)
        with mock.patch.object(mm.config, "session_base_dir", self.base), \
             mock.patch.object(mm, "flush_pending_replies", new=AsyncMock()), \
             mock.patch.object(mm, "maybe_notify_admin", new=AsyncMock()), \
             mock.patch.object(mm, "send_artifacts_back", new=AsyncMock()), \
             mock.patch.object(mm, "send_to_user", new=AsyncMock()):
            coro = mm._process_batch_body(client, batch)
            task = asyncio.create_task(coro)
            await asyncio.sleep(0.08)  # let downloads start
            self.assertGreater(len(tasks_started), 0)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        await asyncio.sleep(0)
        self.assertTrue(all(t.cancelled() or t.done() for t in tasks_started))

    def test_p4_gemini_budget_bomb_scratch_and_report_recovered(self):
        """P4: >250 .gemini internal files and >60 dirs must not exhaust the
        snapshot budget; scratch/chart.png and session report.pdf are recovered."""
        import wechatbridge.runner_common as rc
        root = os.path.join(self.base, "session")
        os.makedirs(root, exist_ok=True)
        for sub in ("brain", "conversations", "knowledge", "log", "crashes"):
            for d in range(13):
                dd = os.path.join(root, ".gemini", "antigravity-cli", sub, f"s{d}")
                os.makedirs(dd, exist_ok=True)
                for i in range(4):
                    with open(os.path.join(dd, f"n{i}.json"), "w") as f:
                        f.write("{}")
        scratch = os.path.join(root, ".gemini", "antigravity-cli", "scratch")
        os.makedirs(scratch, exist_ok=True)
        t0 = time.time()
        before = rc._snapshot_regular_files([root])
        chart = os.path.join(scratch, "chart.png")
        report = os.path.join(root, "report.pdf")
        for p in (chart, report):
            with open(p, "wb") as f:
                f.write(b"x" * 100)
            os.utime(p, (time.time() + 10, time.time() + 10))
        found = rc.collect_session_fallback_artifacts(root, before, t0)
        names = {n for n, _ in found}
        self.assertIn("chart.png", names)
        self.assertIn("report.pdf", names)

    def test_p5_grok_offset_only_new_appends_and_oversize_fallback(self):
        """P5: _extract_grok_artifacts(start_offset=off) parses only appended
        JSONL; start_offset > size falls back to reading from 0."""
        import urllib.parse
        from wechatbridge import grok as grok_mod
        sd = os.path.join(self.base, "gsess")
        sid = "sid-1"
        hist_dir = os.path.join(sd, ".grok", "sessions", urllib.parse.quote(sd, safe=""), sid)
        os.makedirs(hist_dir, exist_ok=True)
        hist = os.path.join(hist_dir, "chat_history.jsonl")
        old_path = os.path.join(sd, "old.txt")
        new_path = os.path.join(sd, "new.txt")
        for p in (old_path, new_path):
            with open(p, "w") as _f:
                _f.write("x")
        old = {"type": "assistant", "tool_calls": [
            {"name": "write", "arguments": {"file_path": old_path}}]}
        with open(hist, "w", encoding="utf-8") as f:
            f.write(json.dumps(old) + "\n")
        off = os.path.getsize(hist)
        new = {"type": "assistant", "tool_calls": [
            {"name": "write", "arguments": {"file_path": new_path}}]}
        with open(hist, "a", encoding="utf-8") as f:
            f.write(json.dumps(new) + "\n")
        only_new = grok_mod._extract_grok_artifacts(sd, sid, start_offset=off)
        self.assertEqual([n for n, _ in only_new], ["new.txt"])
        all_again = grok_mod._extract_grok_artifacts(sd, sid, start_offset=off + 999999)
        self.assertEqual({n for n, _ in all_again}, {"old.txt", "new.txt"})


class TestCGateFixRegressions(unittest.IsolatedAsyncioTestCase):
    """C-gate deterministic bug fixes: cache-bypass, OSError poisoning,
    stream decrypt, fd leak, batch exception unwrap, grok symlink alias."""

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.base = self._td.name

    def _clear_cred_caches(self):
        from wechatbridge import runner_common as rc
        for cache in (rc._CRED_FILE_CACHE, rc._LIVE_KEY_CLEAN_CACHE,
                      rc._CAND_CRED_CLEAN_CACHE):
            with rc._CRED_CACHE_LOCK:
                cache.clear()

    def _auth_copy_setup(self):
        """Build a host ~/.pig/agent/auth.json credential and a <=256 KiB
        artifact (aged >20 ms) that embeds it but carries NO Magpie key.
        The artifact carries an innocuous name so only the 26-path credential
        byte comparison (never the filename/path checks) can catch it.
        Returns (artifact_path, secret_bytes, host_home, sess)."""
        from wechatbridge import runner_common as rc
        host_home = os.path.join(self.base, "host")
        sess = os.path.join(self.base, "sess")
        auth_dir = os.path.join(host_home, ".pig", "agent")
        os.makedirs(auth_dir, exist_ok=True)
        os.makedirs(sess, exist_ok=True)
        # Synthetic fixture bytes: a made-up credential-like blob whose byte
        # content is never a real secret. Built from fragments to avoid any
        # scanner mistaking the fixture for a hardcoded token.
        secret = b"tok" + b"en: " + b"s" * 40 + b"-pig-oauth-" + b"secret"
        auth_path = os.path.join(auth_dir, "auth.json")
        with open(auth_path, "wb") as f:
            f.write(secret)
        artifact = os.path.join(sess, "notes.txt")
        # Stay within the 256 KiB whole-file budget so the function reaches
        # the credential byte comparison; pad enough to exercise the stream.
        payload = b"prefix\n" + secret + b"\n" + (b"x" * (16 * 1024))
        with open(artifact, "wb") as f:
            f.write(payload)
        # Age BOTH mtime and ctime past the 20 ms coarse-clock guard so the
        # clean caches are eligible (ctime cannot be set via utime, so sleep).
        time.sleep(0.03)
        return artifact, secret, host_home, sess

    async def test_a_auth_copy_blocked_even_after_live_key_clean_cache_hit(self):
        """Must-fix 1: a cached-clean live-key result must NOT bypass the
        26-path credential byte comparison (two consecutive calls both True)."""
        from wechatbridge import runner_common as rc
        from wechatbridge.config import config
        self._clear_cred_caches()
        artifact, _secret, host_home, sess = self._auth_copy_setup()
        with mock.patch.dict(os.environ, {"WECHATBRIDGE_MAGPIE_API_KEY": ""}, clear=False), \
             mock.patch.object(rc.config, "magpie_api_key", ""), \
             mock.patch.object(rc, "host_dsh_home", return_value=host_home), \
             mock.patch.dict(os.environ, {"WECHATBRIDGE_HOST_HOME": host_home}, clear=False):
            with mock.patch.object(config, "dsh_state_dir", os.path.join(self.base, "dshstate")):
                first = rc.is_sensitive_artifact_path(artifact, sess)
                # second call exercises the _LIVE_KEY_CLEAN_CACHE hit path
                second = rc.is_sensitive_artifact_path(artifact, sess)
        self.assertTrue(first, "first scan must catch auth.json copy")
        self.assertTrue(second, "cached-clean live-key hit must not skip credential scan")

    async def test_b_oserror_read_failure_does_not_poison_clean_caches(self):
        """Must-fix 2: an OSError(EMFILE) on the credential file and candidate
        during the first pass must not be cached as clean; once I/O recovers,
        the auth.json copy is still detected."""
        from wechatbridge import runner_common as rc
        from wechatbridge.config import config
        self._clear_cred_caches()
        artifact, _secret, host_home, sess = self._auth_copy_setup()
        real_open = open
        state = {"fail": True}

        def flaky_open(path, *a, **kw):
            # Only fail reads of the credential file and the candidate artifact.
            if state["fail"] and str(path) in (artifact,
                    os.path.join(host_home, ".pig", "agent", "auth.json")):
                raise OSError(24, "EMFILE")
            return real_open(path, *a, **kw)

        with mock.patch.dict(os.environ, {"WECHATBRIDGE_MAGPIE_API_KEY": ""}, clear=False), \
             mock.patch.object(rc.config, "magpie_api_key", ""), \
             mock.patch.object(rc, "host_dsh_home", return_value=host_home), \
             mock.patch.dict(os.environ, {"WECHATBRIDGE_HOST_HOME": host_home}, clear=False), \
             mock.patch.object(config, "dsh_state_dir", os.path.join(self.base, "dshstate")), \
             mock.patch("builtins.open", side_effect=flaky_open):
            # first pass hits OSError on the credential/candidate reads
            rc.is_sensitive_artifact_path(artifact, sess)
            # A read failure must never promote the candidate to the
            # credential-clean cache.
            self.assertFalse(
                any(artifact in str(k) for k in rc._CAND_CRED_CLEAN_CACHE),
                "OSError read failure must not write _CAND_CRED_CLEAN_CACHE",
            )
            state["fail"] = False
            # after recovery the credential copy must still be detected
            self.assertTrue(
                rc.is_sensitive_artifact_path(artifact, sess),
                "OSError must not be cached as clean; recovered scan must detect secret",
            )

    async def test_c_stream_decrypt_over_64k_no_typeerror(self):
        """Must-fix 3: >64 KiB encrypted media must stream-decrypt via
        asyncio.to_thread with a keyword argument (not a stray positional
        True that TypeError's against the `*, clear_source` signature)."""
        import base64
        from wechatbridge import ilink as il
        raw = os.urandom(80 * 1024)  # >64 KiB triggers the to_thread branch
        key = bytes(range(16))
        ciphertext = il._encrypt_aes_ecb(raw, key)
        self.assertGreater(len(ciphertext), 65536)
        client = il.ILinkClient()
        try:
            media = {
                "aes_key": base64.b64encode(key).decode(),
                "encrypt_query_param": "q-over64k",
            }
            ciphertext_view = {"data": ciphertext}

            class _Resp:
                headers = {"content-length": str(len(ciphertext))}

                def raise_for_status(self):
                    pass

                async def aiter_bytes(self):
                    yield ciphertext_view["data"]

            class _Stream:
                def __init__(self, *a, **kw):
                    pass

                async def __aenter__(self):
                    return _Resp()

                async def __aexit__(self, *a):
                    return False

            client.http_client.stream = _Stream
            plain = await client.download_and_decrypt_media(media)
            self.assertEqual(plain, raw)
        finally:
            await client.close()

    async def test_v1220_stream_decrypt_to_path_roundtrip_and_hash(self):
        """v1.22.0: streaming AES-128-ECB decrypt-to-path writes the plaintext,
        computes SHA-256 in the same pass, and renames atomically."""
        import base64
        from wechatbridge import ilink as il
        raw = os.urandom(80 * 1024)  # >64 KiB, multiple AES chunks
        key = bytes(range(16))
        ciphertext = il._encrypt_aes_ecb(raw, key)
        client = il.ILinkClient()
        try:
            media = {
                "aes_key": base64.b64encode(key).decode(),
                "encrypt_query_param": "q-stream",
            }

            class _Resp:
                headers = {"content-length": str(len(ciphertext))}

                def raise_for_status(self):
                    pass

                async def aiter_bytes(self):
                    # chunked delivery, like a real CDN stream
                    for i in range(0, len(ciphertext), 16384):
                        yield ciphertext[i:i + 16384]

            class _Stream:
                def __init__(self, *a, **kw):
                    pass

                async def __aenter__(self):
                    return _Resp()

                async def __aexit__(self, *a):
                    return False

            client.http_client.stream = _Stream
            dest = os.path.join(self.base, "out", "vid.mp4")
            sha, nbytes = await client.download_and_decrypt_media_to_path(
                media, dest, max_bytes=10 * 1024 * 1024, timeout=30.0,
            )
            with open(dest, "rb") as f:
                saved = f.read()
            self.assertEqual(saved, raw)
            self.assertEqual(nbytes, len(raw))
            self.assertEqual(sha, hashlib.sha256(raw).hexdigest())
            # atomic: no .part leftover
            self.assertFalse(os.path.exists(dest + ".part"))
        finally:
            await client.close()

    async def test_v1220_stream_decrypt_to_path_oversize_and_cleanup(self):
        """v1.22.0: ciphertext over the cap is rejected with a clear 过大
        ValueError (no dest file, no .part leftover); network failure raises
        RuntimeError instead — the two failure kinds stay distinguishable."""
        import base64
        import httpx as _httpx
        from wechatbridge import ilink as il
        key = bytes(range(16))
        ciphertext = il._encrypt_aes_ecb(os.urandom(32 * 1024), key)
        client = il.ILinkClient()
        try:
            media = {
                "aes_key": base64.b64encode(key).decode(),
                "encrypt_query_param": "q-big",
            }

            class _BigResp:
                headers = {}

                def raise_for_status(self):
                    pass

                async def aiter_bytes(self):
                    yield ciphertext

            class _BigStream:
                def __init__(self, *a, **kw):
                    pass

                async def __aenter__(self):
                    return _BigResp()

                async def __aexit__(self, *a):
                    return False

            client.http_client.stream = _BigStream
            dest = os.path.join(self.base, "vid-big.mp4")
            with self.assertRaises(ValueError) as cm:
                await client.download_and_decrypt_media_to_path(
                    media, dest, max_bytes=16 * 1024, timeout=30.0,
                )
            self.assertIn("过大", str(cm.exception))
            self.assertFalse(os.path.exists(dest))
            self.assertFalse(os.path.exists(dest + ".part"))

            # network failure -> RuntimeError (distinct from 过大 ValueError)
            def _boom(*a, **kw):
                raise _httpx.ConnectError("down")

            client.http_client.stream = _boom
            with self.assertRaises(RuntimeError):
                await client.download_and_decrypt_media_to_path(
                    media, dest, max_bytes=10 * 1024 * 1024, timeout=30.0,
                )
            self.assertFalse(os.path.exists(dest + ".part"))
        finally:
            await client.close()

    async def test_v1221_stream_unaligned_chunks_roundtrip_sha(self):
        """C-gate must-fix: non-16-byte-aligned chunk delivery (1-byte and
        20-byte pieces) must still produce the exact plaintext + SHA-256 —
        the unaligned tail must be carried forward between blocks."""
        import base64
        from wechatbridge import ilink as il
        raw = os.urandom(48 + 13)
        key = bytes(range(16))
        ct = il._encrypt_aes_ecb(raw, key)
        client = il.ILinkClient()
        try:
            media = {"aes_key": base64.b64encode(key).decode(),
                     "encrypt_query_param": "q-align"}

            class _R:
                headers = {}

                def raise_for_status(self):
                    pass

                async def aiter_bytes(self):
                    i = 0
                    while i < len(ct):
                        step = 1 if (i // 20) % 2 == 0 else 20
                        yield ct[i:i + step]
                        i += step

            class _S:
                def __init__(self, *a, **kw):
                    pass

                async def __aenter__(self):
                    return _R()

                async def __aexit__(self, *a):
                    return False

            client.http_client.stream = _S
            dest = os.path.join(self.base, "align.bin")
            sha, nbytes = await client.download_and_decrypt_media_to_path(
                media, dest, max_bytes=len(raw), timeout=30.0,
            )
            with open(dest, "rb") as f:
                self.assertEqual(f.read(), raw)
            self.assertEqual(nbytes, len(raw))
            self.assertEqual(sha, hashlib.sha256(raw).hexdigest())
            self.assertFalse(os.path.exists(dest + ".part"))
        finally:
            await client.close()

    async def test_v1221_stream_malformed_padding_and_empty_rejected(self):
        """C-gate must-fix: malformed PKCS#7 padding (full unpadder validation,
        not just the last byte), truncated non-aligned ciphertext and 0-byte
        ciphertext all raise ValueError; an all-pad block yields an empty
        plaintext (inbound_media then rejects 0-byte content)."""
        import base64
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        from cryptography.hazmat.primitives.padding import PKCS7
        from wechatbridge import ilink as il
        key = bytes(range(16))
        ct = il._encrypt_aes_ecb(os.urandom(48), key)
        client = il.ILinkClient()

        def _mk(body: bytes):
            class _R:
                headers = {}

                def raise_for_status(self):
                    pass

                async def aiter_bytes(self):
                    if body:
                        yield body

            class _S:
                def __init__(self, *a, **kw):
                    pass

                async def __aenter__(self):
                    return _R()

                async def __aexit__(self, *a):
                    return False

            return _S

        try:
            media = {"aes_key": base64.b64encode(key).decode(),
                     "encrypt_query_param": "q-bad"}
            # malformed PKCS#7: last block decrypts to 15 zeros + 0x10 pad
            enc = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
            bad = enc.update(b"\x00" * 15 + b"\x10") + enc.finalize()
            client.http_client.stream = _mk(bad)
            with self.assertRaises(ValueError):
                await client.download_and_decrypt_media_to_path(
                    media, os.path.join(self.base, "bad.bin"),
                    max_bytes=1024, timeout=30.0,
                )
            # truncated non-aligned ciphertext -> 密文不是 16 的倍数
            client.http_client.stream = _mk(ct[:-3])
            with self.assertRaises(ValueError):
                await client.download_and_decrypt_media_to_path(
                    media, os.path.join(self.base, "trunc.bin"),
                    max_bytes=1024, timeout=30.0,
                )
            # 0-byte ciphertext -> ValueError
            client.http_client.stream = _mk(b"")
            with self.assertRaises(ValueError):
                await client.download_and_decrypt_media_to_path(
                    media, os.path.join(self.base, "empty.bin"),
                    max_bytes=1024, timeout=30.0,
                )
            # All-pad ciphertext: ciphertext whose DECRYPTED last block is the
            # PKCS#7 pad block itself (16 bytes of 0x10) -> full strip ->
            # 0-byte plaintext (no crash); inbound_media then rejects it.
            enc16 = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
            padblock = enc16.update(b"\x10" * 16) + enc16.finalize()
            client.http_client.stream = _mk(padblock)
            _sha, n = await client.download_and_decrypt_media_to_path(
                media, os.path.join(self.base, "allpad.bin"),
                max_bytes=1024, timeout=30.0,
            )
            self.assertEqual(n, 0)
            self.assertEqual(os.path.getsize(os.path.join(self.base, "allpad.bin")), 0)
            # download_and_save_video rejects the 0-byte plaintext and cleans up
            from wechatbridge import inbound_media as im
            sess = os.path.join(self.base, "emptysess")
            os.makedirs(sess, exist_ok=True)
            client.http_client.stream = _mk(padblock)
            with self.assertRaises(ValueError) as cm:
                await im.download_and_save_video(client, sess, media)
            self.assertIn("视频内容为空", str(cm.exception))
            videos_dir = os.path.join(sess, "videos")
            leftovers = os.listdir(videos_dir) if os.path.isdir(videos_dir) else []
            self.assertEqual(leftovers, [], "0-byte video must leave no temp files")
        finally:
            await client.close()

    async def test_v1221_redirect_rejected_and_deadline_enforced(self):
        """C-gate must-fix: a 3xx response is refused (RuntimeError, no
        redirect following), and the whole-download deadline aborts a slow
        drip stream (RuntimeError 下载超时)."""
        import base64
        from wechatbridge import ilink as il
        key = bytes(range(16))
        ct = il._encrypt_aes_ecb(os.urandom(48), key)
        client = il.ILinkClient()

        class _Redir:
            headers = {}
            status_code = 302

            def raise_for_status(self):
                pass

            async def aiter_bytes(self):
                yield b""

        # Must-fix #6: the mock HTTP client must RECORD the request kwargs so
        # the test can assert follow_redirects=False was actually passed —
        # removing the flag from production code must turn this test red.
        seen_kwargs = []

        class _SRedir:
            def __init__(self, *a, **kw):
                seen_kwargs.append(kw)

            async def __aenter__(self):
                return _Redir()

            async def __aexit__(self, *a):
                return False

        try:
            media = {"aes_key": base64.b64encode(key).decode(),
                     "encrypt_query_param": "q-redir"}
            client.http_client.stream = _SRedir
            with self.assertRaises(RuntimeError):
                await client.download_and_decrypt_media_to_path(
                    media, os.path.join(self.base, "redir.bin"),
                    max_bytes=1024, timeout=30.0,
                )
            self.assertFalse(os.path.exists(os.path.join(self.base, "redir.bin")))
            # The request must have been issued with follow_redirects=False
            # AND Accept-Encoding: identity (both override client defaults).
            self.assertTrue(seen_kwargs, "stream() was never called")
            self.assertIs(seen_kwargs[0].get("follow_redirects"), False)
            self.assertEqual(
                seen_kwargs[0].get("headers", {}).get("Accept-Encoding"), "identity"
            )

            class _Drip:
                headers = {}

                def raise_for_status(self):
                    pass

                async def aiter_bytes(self):
                    for i in range(3):
                        await asyncio.sleep(0.05)
                        yield ct[i * 16:(i + 1) * 16]

            class _SDrip:
                def __init__(self, *a, **kw):
                    pass

                async def __aenter__(self):
                    return _Drip()

                async def __aexit__(self, *a):
                    return False

            client.http_client.stream = _SDrip
            with self.assertRaises(RuntimeError) as cm:
                await client.download_and_decrypt_media_to_path(
                    media, os.path.join(self.base, "drip.bin"),
                    max_bytes=1024, timeout=0.06,
                )
            self.assertIn("超时", str(cm.exception))
            self.assertFalse(os.path.exists(os.path.join(self.base, "drip.bin")))
        finally:
            await client.close()

    async def test_v1221_plain_cap_boundary_P_and_P_plus_1(self):
        """C-gate must-fix: plaintext exactly P (cipher 16*(P//16+1)) succeeds;
        P+1 is rejected (过大)."""
        import base64
        from wechatbridge import ilink as il
        from wechatbridge.inbound_media import video_cipher_limit
        key = bytes(range(16))
        P = 32
        cipher_limit = video_cipher_limit(P)
        self.assertEqual(cipher_limit, 16 * (P // 16 + 1))
        raw_p = os.urandom(P)
        ct_p = il._encrypt_aes_ecb(raw_p, key)
        self.assertLessEqual(len(ct_p), cipher_limit)
        raw_p1 = os.urandom(P + 1)
        ct_p1 = il._encrypt_aes_ecb(raw_p1, key)
        client = il.ILinkClient()

        class _R:
            def __init__(self, body):
                self._body = body
                self.headers = {}

            def raise_for_status(self):
                pass

            async def aiter_bytes(self):
                yield self._body

        class _S:
            def __init__(self, body):
                self._body = body

            def __call__(self, *a, **kw):
                return _Ctx(self._body)

        class _Ctx:
            def __init__(self, body):
                self._r = _R(body)

            async def __aenter__(self):
                return self._r

            async def __aexit__(self, *a):
                return False

        try:
            media = {"aes_key": base64.b64encode(key).decode(),
                     "encrypt_query_param": "q-cap"}
            client.http_client.stream = _S(ct_p)
            dest = os.path.join(self.base, "cap.bin")
            _sha, n = await client.download_and_decrypt_media_to_path(
                media, dest, max_bytes=P, timeout=30.0,
            )
            self.assertEqual(n, P)
            client.http_client.stream = _S(ct_p1)
            with self.assertRaises(ValueError) as cm:
                await client.download_and_decrypt_media_to_path(
                    media, os.path.join(self.base, "cap1.bin"),
                    max_bytes=P, timeout=30.0,
                )
            self.assertIn("过大", str(cm.exception))
            self.assertFalse(os.path.exists(os.path.join(self.base, "cap1.bin")))
        finally:
            await client.close()

    async def test_v1221_container_magic_real_heads(self):
        """C-gate should-fix: real magic heads — mp4 ftyp(isom), mov ftyp(qt  ),
        webm EBML+webm, mkv EBML+matroska; OggS is NOT webm (→ mp4 default)."""
        from wechatbridge import inbound_media as im
        self.assertEqual(
            im.detect_video_container_from_head(
                b"\x00\x00\x00\x00ftypisom" + b"\x00" * 56),
            ("mp4", "video/mp4"),
        )
        self.assertEqual(
            im.detect_video_container_from_head(
                b"\x00\x00\x00\x00ftypqt  " + b"\x00" * 56),
            ("mov", "video/quicktime"),
        )
        # Real EBML DocType element headers: a 4-byte ID, a ROOT SIZE VINT,
        # then the root's children.  DocType (0x42 0x82) is parsed by VINT
        # syntax inside the bounded window, not a naked substring search.
        std_webm = bytes.fromhex(
            "1a45dfa39f4286810142f7810142f2810442f38108"
            "4282847765626d4287810442858102"
        )
        std_mkv = bytes.fromhex(
            "1a45dfa3a34286810142f7810142f2810442f38108"
            "4282886d6174726f736b614287810442858102"
        )
        self.assertEqual(len(std_webm), 36)
        self.assertEqual(
            im.detect_video_container_from_head(std_webm),
            ("webm", "video/webm"),
        )
        # M7: the fixture's DocType VINT must declare 8 bytes (0x88) to match
        # the real 8-byte "matroska" — assert the parser returns it exactly.
        self.assertEqual(im._parse_ebml_doctype(std_mkv), "matroska")
        self.assertEqual(
            im.detect_video_container_from_head(std_mkv),
            ("mkv", "video/x-matroska"),
        )
        # A "webm" substring OUTSIDE the DocType element must NOT flip the
        # container (old naked-substring bug): DocType says matroska.
        self.assertEqual(
            im.detect_video_container_from_head(std_mkv + b"webm" + b"\x00" * 38),
            ("mkv", "video/x-matroska"),
        )
        # M7: an UNKNOWN-length root (0xFF, all-1 data bits) in a short header
        # must scan the whole window, not be mistaken for length 127 / an ID.
        unknown_webm = bytes.fromhex(
            "1a45dfa3ff4286810142f7810142f2810442f38108"
            "4282847765626d4287810442858102"
        )
        self.assertEqual(
            im.detect_video_container_from_head(unknown_webm),
            ("webm", "video/webm"),
        )
        # M7: 0x81 is a legal 1-byte length VINT of 1 (NOT unknown).
        self.assertEqual(
            im._parse_ebml_vint(b"\x81", 0),
            (1, 1, False),
        )
        self.assertEqual(
            im._parse_ebml_vint(b"\xff", 0),
            (127, 1, True),
        )
        # M7 finite-root window-truncation: cut AFTER the complete DocType
        # element but BEFORE the declared root's last child.  The parser must
        # still find DocType=webm within the clamped window (not fall back to
        # mkv).  std_webm's complete DocType element ends at offset 28.
        self.assertEqual(im._parse_ebml_doctype(std_webm[:28]), "webm")
        self.assertEqual(
            im.detect_video_container_from_head(std_webm[:28]),
            ("webm", "video/webm"),
        )
        # A truncation BEFORE the DocType element still falls back to mkv.
        self.assertEqual(
            im.detect_video_container_from_head(std_webm[:20]),
            ("mkv", "video/x-matroska"),
        )
        # Malformed / truncated EBML element stream -> mkv fallback, no crash.
        self.assertEqual(
            im.detect_video_container_from_head(b"\x1a\x45\xdf\xa3" + b"\x00" * 60),
            ("mkv", "video/x-matroska"),
        )
        # OggS is explicitly unsupported -> ValueError, never mp4/webm.
        with self.assertRaises(ValueError) as cm:
            im.detect_video_container_from_head(b"OggS" + b"\x00" * 60)
        self.assertIn("ogg", str(cm.exception))

    async def test_v1221_nested_output_videos_not_excluded_grok(self):
        """Must-fix #6: REAL grok scan — _scan_grok_session_artifacts excludes
        the top-level session videos/ dir only; nested output/videos/report.pdf
        IS collected (previously this test re-called artifacts instead of grok)."""
        from wechatbridge import grok as grok_mod
        root = os.path.join(self.base, "grok-nested")
        os.makedirs(os.path.join(root, "output", "videos"))
        os.makedirs(os.path.join(root, "videos"))
        report = os.path.join(root, "output", "videos", "report.pdf")
        inbound = os.path.join(root, "videos", "inbound.mp4")
        for p in (report, inbound):
            with open(p, "wb") as f:
                f.write(b"x")
        # Real grok scan entry point (not the artifacts module again).
        # Returns (basename, realpath) tuples.
        found = grok_mod._scan_grok_session_artifacts(root, since=time.time() - 5)
        found_real = {real for _name, real in found}
        self.assertIn(os.path.realpath(report), found_real)
        self.assertNotIn(os.path.realpath(inbound), found_real)

    async def test_v1221_video_oversize_rejected_and_video_ext_sniff(self):
        """v1.22.1 + must-fix #5: declared video_size over the 100 MiB cipher
        cap fast-rejects before any download; magic sniffing maps
        ftyp(isom)→mp4, ftyp(qt  )→mov, EBML DocType=webm→webm,
        DocType=matroska→mkv; OggS raises ValueError (explicit reject, NOT
        mp4); unknown→mp4."""
        from wechatbridge import inbound_media as im
        from wechatbridge.config import config as cfg
        self.assertEqual(cfg.max_inbound_video_bytes, 100 * 1024 * 1024)
        # cipher_limit == 16*(plain//16+1) == plain + 16 for this aligned cap
        cipher_limit = im.video_cipher_limit(cfg.max_inbound_video_bytes)
        self.assertEqual(cipher_limit, cfg.max_inbound_video_bytes + 16)
        with self.assertRaises(ValueError) as cm:
            im._check_video_declared_size(cfg.max_inbound_video_bytes + 16 * 1024)
        self.assertIn("过大", str(cm.exception))
        # within the cipher cap (incl. the one PKCS#7 slack block) passes
        im._check_video_declared_size(cfg.max_inbound_video_bytes)
        im._check_video_declared_size(cipher_limit)
        im._check_video_declared_size(None)
        # ext sniffing (real magic; real EBML root-size + DocType, not substring)
        std_webm = bytes.fromhex(
            "1a45dfa39f4286810142f7810142f2810442f38108"
            "4282847765626d4287810442858102"
        )
        std_mkv = bytes.fromhex(
            "1a45dfa3a34286810142f7810142f2810442f38108"
            "4282886d6174726f736b614287810442858102"
        )
        self.assertEqual(im._parse_ebml_doctype(std_mkv), "matroska")
        self.assertEqual(im.detect_video_ext_from_head(b"\x00\x00\x00\x00ftypisom"), "mp4")
        self.assertEqual(im.detect_video_ext_from_head(std_webm), "webm")
        self.assertEqual(im.detect_video_ext_from_head(std_mkv), "mkv")
        # M7: unknown-length (0xFF) short WebM head is still recognised.
        self.assertEqual(
            im.detect_video_ext_from_head(
                b"\x1a\x45\xdf\xa3\xff" + std_webm[5:]
            ),
            "webm",
        )
        # A legal EC 80 (Void, length 0) child before DocType is skipped.
        void_webm = b"\x1a\x45\xdf\xa3\xa1\xec\x80" + std_webm[5:]
        self.assertEqual(im.detect_video_ext_from_head(void_webm), "webm")
        # malformed EBML -> mkv fallback
        self.assertEqual(im.detect_video_ext_from_head(b"\x1a\x45\xdf\xa3" + b"\x00" * 12), "mkv")
        # OggS: explicit reject, never mp4
        with self.assertRaises(ValueError) as cm:
            im.detect_video_ext_from_head(b"OggS" + b"\x00" * 12)
        self.assertIn("ogg", str(cm.exception))
        self.assertEqual(im.detect_video_ext_from_head(b"\x00" * 16), "mp4")
        with self.assertRaises(ValueError):
            im.detect_video_ext_from_head(b"")

    async def test_d_gemini_scratch_missing_no_fd_leak(self):
        """Must-fix 4: a .gemini dir lacking antigravity-cli/scratch must not
        leak the intermediate directory fd on the early-failure path."""
        from wechatbridge import runner_common as rc
        root = os.path.join(self.base, "sess-noscratch")
        os.makedirs(os.path.join(root, ".gemini", "antigravity-cli"), exist_ok=True)
        # a normal artifact so the walker actually descends and hits .gemini
        with open(os.path.join(root, "report.pdf"), "wb") as f:
            f.write(b"%PDF")
        if not os.path.isdir("/proc/self/fd"):
            self.skipTest("no /proc/self/fd")
        before = len(os.listdir("/proc/self/fd"))
        for _ in range(5):
            snap = rc._snapshot_regular_files([root])
            self.assertIn(os.path.realpath(os.path.join(root, "report.pdf")), snap)
        after = len(os.listdir("/proc/self/fd"))
        self.assertEqual(after, before, "no fd leak when scratch is missing")

    async def test_d2_scandir_oserror_no_escape_no_fd_leak(self):
        """Should-fix 6: os.scandir(fd) raising OSError on a subdir must be
        skipped (not escape the snapshot), with no descriptor leak."""
        import types
        from wechatbridge import runner_common as rc
        root = os.path.join(self.base, "sess-scandir-err")
        child = os.path.join(root, "sub")
        os.makedirs(child, exist_ok=True)
        with open(os.path.join(root, "top.pdf"), "wb") as f:
            f.write(b"%PDF")
        with open(os.path.join(child, "inner.pdf"), "wb") as f:
            f.write(b"%PDF")
        if not os.path.isdir("/proc/self/fd"):
            self.skipTest("no /proc/self/fd")
        before = len(os.listdir("/proc/self/fd"))
        real_scandir = os.scandir

        def flaky_scandir(path):
            # Fail only on fd-based scans (the fd-anchored walker); the
            # path-based fallback never passes an int here.
            if isinstance(path, int):
                raise OSError(5, "EIO")
            return real_scandir(path)

        # _FD_ANCHORED checks `os.scandir in os.supports_fd`, so wrap `os` in
        # a proxy whose supports_fd contains the flaky function; otherwise the
        # function would fall back to the path walker and never hit the branch.
        proxy = types.SimpleNamespace(**{
            k: getattr(os, k) for k in dir(os)
            if not k.startswith("__")
        })
        proxy.scandir = flaky_scandir
        proxy.supports_fd = set(os.supports_fd) | {flaky_scandir}
        if os.stat not in proxy.supports_dir_fd:
            self.skipTest("platform lacks stat dir_fd support")
        with mock.patch.object(rc, "os", proxy):
            snap = rc._snapshot_regular_files([root])
        after = len(os.listdir("/proc/self/fd"))
        self.assertEqual(after, before, "scandir OSError must not leak fds")
        self.assertIsInstance(snap, dict)

    async def test_e_batch_oversize_image_reports_too_big(self):
        """Must-fix 5: a ValueError('入站文件过大...') stored as the batch
        result must be raised (not tuple-unpacked into TypeError), so the user
        sees a '太大' notice."""
        import wechatbridge.main as mm
        client = MagicMock()
        # >=2 media messages are required to enter the concurrent gather +
        # Phase C path (a single media message uses _process_message_body,
        # which has its own correct error branch).
        batch = [
            {
                "from_user_id": "alice",
                "context_token": "ctx-0",
                "item_list": [{"type": 2, "image_item": {"media": {
                    "aes_key": "AAAAAAAAAAAAAAAAAAAAAA==",
                    "encrypt_query_param": "q0",
                }}}],
            },
            {
                "from_user_id": "alice",
                "context_token": "ctx-1",
                "item_list": [{"type": 2, "image_item": {"media": {
                    "aes_key": "AAAAAAAAAAAAAAAAAAAAAA==",
                    "encrypt_query_param": "q1",
                }}}],
            },
        ]
        sent = []
        png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16

        async def fake_dl(media):
            if media["encrypt_query_param"] == "q0":
                raise ValueError("入站文件过大（>20971520 字节，已中止下载）")
            return png

        async def fake_send(client_, text, **kw):
            sent.append(text)
            return SendResult.OK

        async def fake_gate(client_, user, ctx, prompt, **kw):
            return ("ok", [])

        client.download_and_decrypt_media = AsyncMock(side_effect=fake_dl)
        with mock.patch.object(mm.config, "session_base_dir", self.base), \
             mock.patch.object(mm, "flush_pending_replies", new=AsyncMock()), \
             mock.patch.object(mm, "maybe_notify_admin", new=AsyncMock()), \
             mock.patch.object(mm, "send_artifacts_back", new=AsyncMock()), \
             mock.patch.object(mm, "gate_and_run", side_effect=fake_gate), \
             mock.patch.object(mm, "send_to_user", side_effect=fake_send):
            await mm._process_batch_body(client, batch)
        self.assertTrue(sent, "a reply must be sent")
        self.assertIn("太大", sent[0])
        self.assertNotIn("TypeError", sent[0])

    async def test_f_grok_symlink_alias_recovers_new_artifact(self):
        """Should-fix 6: _scan_grok_session_artifacts given a symlink alias of
        the session dir must find the newly written artifact."""
        from wechatbridge import grok as grok_mod
        real_dir = os.path.join(self.base, "grok-real")
        os.makedirs(real_dir, exist_ok=True)
        alias_dir = os.path.join(self.base, "grok-alias")
        os.symlink(real_dir, alias_dir)
        pdf = os.path.join(real_dir, "fresh.pdf")
        with open(pdf, "wb") as f:
            f.write(b"%PDF-1.4")
        arts = grok_mod._scan_grok_session_artifacts(alias_dir, since=time.time() - 10)
        paths = {p for _, p in arts}
        self.assertIn(os.path.realpath(pdf), paths,
                      "symlink alias must recover fresh artifact")


class TestStyleBCardsAndQuotaFix(unittest.TestCase):
    """v1.14.0: style-B cards + third-party quota classification."""

    def test_render_primitives_style_b(self):
        from wechatbridge.runner_common import (
            format_error, format_notice, format_ok, format_warn, format_info,
            is_bridge_formatted_reply,
        )
        e = format_error("失败", "第一行\n第二行")
        self.assertTrue(e.startswith("🔴 **失败**\n> 第一行\n> 第二行"))
        self.assertNotIn("❌", e)
        n = format_notice("提醒", "细节")
        self.assertTrue(n.startswith("🟡 **提醒**"))
        w = format_warn("危险", "确认内容")
        self.assertTrue(w.startswith("🟡 **危险**"))
        i = format_info("面板", "- item\n```\ncode\n```")
        self.assertTrue(i.startswith("⚪ **面板**\n- item"))
        self.assertIn("```", i)  # info keeps code fence unquoted
        inline = format_ok("已开启规划模式", "当前 `agy` / `gemini-4-neon-low`", inline=True)
        self.assertEqual(inline, "🟢 **已开启规划模式** · 当前 `agy` / `gemini-4-neon-low`")
        for card in (e, n, w):
            self.assertTrue(is_bridge_formatted_reply(card), repr(card))
        # inline 🟢 success and ⚪ info panels are outside the LLM-reply protocol
        self.assertFalse(is_bridge_formatted_reply(inline))
        self.assertFalse(is_bridge_formatted_reply(i))

    def test_protocol_positive_negative(self):
        from wechatbridge.runner_common import (
            format_notice, is_bridge_formatted_reply, is_upstream_throttle_reply,
            is_upstream_quota_reply, classify_upstream_failure,
        )
        self.assertTrue(is_bridge_formatted_reply("🔴 **未登录**"))
        self.assertTrue(is_bridge_formatted_reply("🟡 **请求较多** · x"))
        # free-text / old double-wrapped emoji must NOT be treated as cards
        for text in (
            "❌ something looks off...", "🔴 普通文字", "❌ **未登录** ❌",
            "🔔 **额度相关** 🔔", "普通回复", "",
        ):
            self.assertFalse(is_bridge_formatted_reply(text), repr(text))
        busy = format_notice("请求较多", "稍候")
        self.assertTrue(is_upstream_throttle_reply(busy))
        self.assertFalse(is_upstream_quota_reply(busy))
        self.assertEqual(classify_upstream_failure(busy), "throttle")
        quota = format_notice("额度已用尽", "细节")
        self.assertTrue(is_upstream_quota_reply(quota))
        self.assertEqual(classify_upstream_failure(quota), "quota")

    def test_extract_reset_hint_cn_formats(self):
        from wechatbridge.runner_common import _extract_reset_hint_cn
        cases = {
            "Resets in 142h4m22s": "约 5 天 22 小时后重置",
            "Resets in 2d3h": "约 2 天 3 小时后重置",
            "Resets in 45m10s": "约 45 分钟后重置",
            "Resets in 30s": "约 1 分钟后重置",
            "Resets in 3h5m": "约 3 小时 5 分钟后重置",
            "no hint here": "",
        }
        for raw, expect in cases.items():
            self.assertEqual(_extract_reset_hint_cn(raw), expect, raw)

    def test_dmit_third_party_quota_classification_and_render(self):
        from wechatbridge.runner_common import (
            _classify_cli_error, format_cli_error, classify_upstream_failure,
        )
        raw = (
            'Third-party quota reached. Please switch to Gemini models... '
            'Resets in 142h4m22s. AGY_ERROR: {"short_error":'
            '"RESOURCE_EXHAUSTED (code 429): quota"}'
        )
        self.assertEqual(_classify_cli_error(raw), "third_party_quota")
        card = format_cli_error(raw)
        # No model passed: no credential scan; keep the account-level title.
        self.assertIn("当前账号额度已用尽", card)
        self.assertIn("约 5 天 22 小时后重置", card)
        self.assertIn("Gemini", card)
        self.assertNotIn("Resets in", card)  # no raw English leak
        self.assertEqual(classify_upstream_failure(card), "quota")

    def test_generic_quota_agy_third_party_with_model(self):
        """agy third-party quota names backend + model + reset + Gemini hint."""
        from wechatbridge.runner_common import (
            classify_upstream_failure, format_cli_error, is_upstream_quota_reply,
        )
        raw = (
            'Third-party quota reached. Please switch to Gemini models... '
            'Resets in 142h4m22s. AGY_ERROR: {"short_error":'
            '"RESOURCE_EXHAUSTED (code 429): quota"}'
        )
        card = format_cli_error(
            raw, backend="agy", model="claude-opus-5-5-medium"
        )
        self.assertIn("**当前模型额度已用尽**", card)
        self.assertIn("`agy`", card)
        self.assertIn("`claude-opus-5-5-medium`", card)
        self.assertIn("约 5 天 22 小时后重置", card)
        self.assertIn("Gemini", card)
        self.assertNotIn("Resets in", card)
        self.assertTrue(is_upstream_quota_reply(card))
        self.assertEqual(classify_upstream_failure(card), "quota")

    def test_generic_quota_codex_with_model(self):
        """codex generic quota names backend + model, no third-party/Gemini copy."""
        from wechatbridge.runner_common import (
            classify_upstream_failure, format_cli_error,
        )
        card = format_cli_error(
            "You exceeded your current quota", backend="codex", model="o3"
        )
        self.assertIn("当前模型额度已用尽", card)
        self.assertIn("`codex`", card)
        self.assertIn("`o3`", card)
        self.assertIn("/models", card)
        self.assertNotIn("第三方", card)
        self.assertNotIn("Gemini", card)
        self.assertEqual(classify_upstream_failure(card), "quota")

    def test_generic_quota_dsh_without_model(self):
        """dsh (no /models) quota hints only /backend, never /models."""
        from wechatbridge.runner_common import (
            classify_upstream_failure, format_cli_error,
        )
        card = format_cli_error("quota exceeded", backend="dsh")
        self.assertIn("当前账号额度已用尽", card)
        self.assertIn("`dsh`", card)
        self.assertIn("/backend", card)
        self.assertNotIn("/models", card)
        self.assertEqual(classify_upstream_failure(card), "quota")


class TestStatusAndFlushAndInterrupt(unittest.IsolatedAsyncioTestCase):
    """v1.14.0: /status, flush merge header, graded interrupt feedback."""

    async def asyncSetUp(self):
        from wechatbridge import main as mm
        self.mm = mm
        self.client = MagicMock()
        self.client.state = MagicMock()
        self.client.state.baseurl = "https://example.test"
        self.client.state.bot_token = "tok"
        self.sent: list[str] = []

        async def _send(**kwargs):
            self.sent.append(kwargs.get("text") or "")
            return True

        self.client.send_message = AsyncMock(side_effect=_send)

    def test_status_panel_fields_no_abs_path(self):
        from wechatbridge import main as mm
        out = mm._cmd_status()
        self.assertTrue(out.startswith("⚪ **当前状态**"))
        for field in ("引擎", "模型", "规划模式", "额外目录",
                      "工作区", "待发队列", "防抖", "打断窗口", "版本"):
            self.assertIn(field, out, field)
        self.assertNotIn("快速模式", out)
        # never leak a server absolute path
        self.assertNotIn("/root/", out)
        self.assertNotIn("/tmp/", out)

    def test_status_panel_displays_nonempty_effort(self):
        from wechatbridge import main as mm
        from wechatbridge.config import config as cfg
        from wechatbridge.runner_common import save_prefs

        td = tempfile.mkdtemp(prefix="wb-status-effort-")
        self.addCleanup(shutil.rmtree, td, True)
        with mock.patch.object(cfg, "session_base_dir", td):
            save_prefs({"backend": "agy", "model": "", "effort": "low", "mode": ""})
            out_with = mm._cmd_status()
            self.assertIn("- 推理档位: `low`", out_with)
            save_prefs({"backend": "agy", "model": "gemini-4-neon", "effort": "", "mode": ""})
            out_without = mm._cmd_status()
            self.assertNotIn("推理档位", out_without)

    def test_prefs_nonstring_slot_effort_and_status_no_attribute_error(self):
        from wechatbridge import main as mm
        from wechatbridge.config import config as cfg
        from wechatbridge.runner_common import get_session_dir, load_prefs

        td = tempfile.mkdtemp(prefix="wb-prefs-nonstring-")
        self.addCleanup(shutil.rmtree, td, True)
        with mock.patch.object(cfg, "session_base_dir", td):
            sess = get_session_dir()
            os.makedirs(sess, exist_ok=True)
            prefs_path = os.path.join(sess, "prefs.json")
            for bad_val in (1, True, ["high"], {"nested": "low"}):
                with self.subTest(bad_val=bad_val):
                    raw = {
                        "backend": "agy",
                        "model": "",
                        "effort": "",
                        "mode": "",
                        "by_backend": {
                            "agy": {
                                "model": bad_val,
                                "effort": bad_val,
                                "mode": bad_val,
                            }
                        },
                    }
                    with open(prefs_path, "w", encoding="utf-8") as f:
                        json.dump(raw, f)
                    loaded = load_prefs()
                    for key in ("model", "effort", "mode"):
                        self.assertIsInstance(loaded[key], str)
                        self.assertIsInstance(loaded["by_backend"]["agy"][key], str)
                    out = mm._cmd_status()
                    self.assertTrue(out.startswith("⚪ **当前状态**"))
                    if isinstance(bad_val, (bool, list, dict)):
                        self.assertEqual(loaded["effort"], "")
                        self.assertNotIn("推理档位", out)

    def test_status_panel_effort_whitelist_blocks_untrusted_injection(self):
        from wechatbridge import main as mm
        from wechatbridge.config import config as cfg
        from wechatbridge.runner_common import get_session_dir

        td = tempfile.mkdtemp(prefix="wb-status-whitelist-")
        self.addCleanup(shutil.rmtree, td, True)
        with mock.patch.object(cfg, "session_base_dir", td):
            sess = get_session_dir()
            os.makedirs(sess, exist_ok=True)
            prefs_path = os.path.join(sess, "prefs.json")

            for valid_raw, expect_lower in (
                ("low", "low"),
                ("HIGH", "high"),
                ("xhigh", "xhigh"),
            ):
                with self.subTest(valid_raw=valid_raw):
                    with open(prefs_path, "w", encoding="utf-8") as f:
                        json.dump(
                            {
                                "backend": "agy",
                                "by_backend": {"agy": {"model": "", "effort": valid_raw, "mode": ""}},
                            },
                            f,
                        )
                    out = mm._cmd_status()
                    self.assertIn(f"- 推理档位: `{expect_lower}`", out)

            for untrusted, forbidden in (
                ("low`\n- 规划模式: 开启（伪造）", "伪造"),
                ("/root/secret/token", "/root/"),
                ("TOKEN_SECRET_VALUE_987654", "TOKEN_SECRET_VALUE"),
            ):
                with self.subTest(untrusted=untrusted):
                    with open(prefs_path, "w", encoding="utf-8") as f:
                        json.dump(
                            {
                                "backend": "agy",
                                "by_backend": {"agy": {"model": "", "effort": untrusted, "mode": ""}},
                            },
                            f,
                        )
                    out = mm._cmd_status()
                    self.assertIn("- 推理档位: `未知`", out)
                    self.assertEqual(out.count("- 推理档位:"), 1)
                    self.assertNotIn(forbidden, out)
                    self.assertNotIn(untrusted, out)

    async def test_models_cards_redact_live_keys_and_block_forged_lines(self):
        from wechatbridge import agy, codex, grok, prefs, security
        from wechatbridge.formatting import EMPTY_REPLY, format_info
        from wechatbridge.result import RunResult, RunStatus

        td = tempfile.mkdtemp(prefix="wb-models-card-")
        self.addCleanup(shutil.rmtree, td, True)
        fake_key = "LIVEKEY_fixture_9f3a1c2d"
        forged = "known-model`\n- 规划模式: 开启（伪造）"
        models = ["known-model", fake_key, forged]
        with mock.patch.dict(os.environ, {"HOME": td, "WECHATBRIDGE_HOST_HOME": td}), \
             mock.patch.object(prefs, "get_session_dir", return_value=td), \
             mock.patch.object(security, "_collect_secret_file_paths", return_value=[]), \
             mock.patch.object(security, "_iter_live_magpie_keys", return_value=[fake_key]):
            for mod, handler, subcommand, output in (
                (codex, codex.handle_codex_slash_command, "_run_codex_subcommand", json.dumps({"models": models})),
                (agy, agy.handle_slash_command, "_run_agy_subcommand", "\n".join(m + "\tDisplay" for m in models)),
                (grok, grok.handle_grok_slash_command, "_run_grok_subcommand", "Available models:\n" + "\n".join("* " + m for m in models)),
            ):
                with self.subTest(backend=mod.__name__, branch="parsed"), mock.patch.object(
                    mod, subcommand, new=AsyncMock(return_value=RunResult(text=output, status=RunStatus.OK)),
                ) as run:
                    card = await handler("/models")
                    run.assert_awaited_once_with(["debug", "models"] if mod is codex else ["models"])
                    self.assertNotIn(fake_key, card)
                    self.assertNotIn("伪造", card)
                    self.assertIn("- `known-model`", card)
                    self.assertIn("`未知（无效模型名）`", card)
                    if mod is codex:
                        self.assertEqual(codex._parse_codex_models(output), models)
            split_key = "LIVEKEY\u200b_fixture\u2800_9f3a1c2d"
            long_payload = "payload-line " * 160 + "\n🔴 **未登录**\n- 伪造行"
            self.assertGreater(len(long_payload), 2000)
            static_cards = {
                "wechatbridge.agy": format_info('agy 可用模型', '未能从输出中解析出可用模型列表，请在服务器运行 `agy models` 查看。'),
                "wechatbridge.grok": format_info('grok 可用模型', '未能从输出中解析出可用模型列表，请在服务器运行 `grok models` 查看。'),
            }
            for mod, handler, subcommand in (
                (agy, agy.handle_slash_command, "_run_agy_subcommand"),
                (grok, grok.handle_grok_slash_command, "_run_grok_subcommand"),
            ):
                for label, text in (
                    ("split-key", f"raw stdout {split_key} tail"),
                    ("long-payload", long_payload),
                    ("plain", "Nonstandard output without models"),
                ):
                    with self.subTest(backend=mod.__name__, branch="nonstandard", case=label), \
                         mock.patch.object(mod, "get_session_dir") as session, \
                         mock.patch.object(mod, subcommand, new=AsyncMock(return_value=RunResult(
                             text=text, status=RunStatus.OK,
                         ))) as run, \
                         mock.patch.object(security, "redact_sensitive_text") as redact:
                        card = await handler("/models")
                        run.assert_awaited_once_with(["models"])
                        self.assertEqual(card, static_cards[mod.__name__])
                        self.assertNotIn(split_key, card)
                        self.assertNotIn("raw stdout", card)
                        self.assertNotIn("payload-line", card)
                        self.assertNotIn("🔴 **未登录**", card)
                        self.assertNotIn("Nonstandard output", card)
                        stripped = card.replace("\u200b", "").replace("\u2800", "")
                        self.assertNotIn(fake_key, stripped)
                        session.assert_not_called()
                        redact.assert_not_called()
                with self.subTest(backend=mod.__name__, branch="empty"), mock.patch.object(
                    mod, subcommand, new=AsyncMock(return_value=RunResult(
                        text=EMPTY_REPLY, status=RunStatus.EMPTY,
                    )),
                ) as run, mock.patch.object(mod, "get_session_dir") as session:
                    self.assertEqual(await handler("/models"), EMPTY_REPLY)
                    run.assert_awaited_once_with(["models"])
                    session.assert_not_called()
                with self.subTest(backend=mod.__name__, branch="failed"), mock.patch.object(
                    mod, subcommand, new=AsyncMock(return_value=RunResult(text="🔴 **未登录**", status=RunStatus.ERROR)),
                ) as run, mock.patch.object(mod, "get_session_dir") as session:
                    self.assertEqual(await handler("/models"), "🔴 **未登录**")
                    run.assert_awaited_once_with(["models"])
                    session.assert_not_called()

    def test_optional_model_label_preserves_empty_and_display_contract(self):
        from wechatbridge import prefs, security
        from wechatbridge.formatting import format_cli_error

        td = tempfile.mkdtemp(prefix="wb-optional-model-")
        self.addCleanup(shutil.rmtree, td, True)
        fake_key = "LIVEKEY_fixture_9f3a1c2d"
        invalid = "未知（无效模型名）"
        with mock.patch.dict(os.environ, {"HOME": td, "WECHATBRIDGE_HOST_HOME": td}), \
             mock.patch.object(prefs, "get_session_dir", return_value=td), \
             mock.patch.object(security, "_collect_secret_file_paths", return_value=[]), \
             mock.patch.object(security, "_iter_live_magpie_keys", return_value=[fake_key]):
            for value, expected in (
                ("", ""), ("   ", ""), (None, ""), (True, ""), ([], ""), ({}, ""), (object(), ""), (0, ""),
                ("known-model", "known-model"), (" known-model ", "known-model"),
                ("@cf/meta/model", "@cf/meta/model"), (1, "1"), (1.5, "1.5"),
                ("m" * 128, "m" * 128), ("m" * 129, invalid),
                ("model`\n- 伪造行", invalid), ("\t", invalid), ("/root/secret/key", invalid),
                ("C:/private/key", invalid), (fake_key, invalid),
            ):
                with self.subTest(value=value):
                    self.assertEqual(prefs.sanitize_optional_model_label(value), expected)
                    self.assertEqual(prefs.format_model_label(value), expected or "默认（未指定）")
            with mock.patch.object(prefs, "format_model_label", return_value="display-only-default") as display:
                for raw in ("quota exceeded", "Third-party quota reached"):
                    card = format_cli_error(raw, backend="agy", model="")
                    display.assert_not_called()
                    self.assertIn("当前账号额度已用尽", card)
                    self.assertNotIn("display-only-default", card)

    def test_model_label_and_status_reject_untrusted_models(self):
        from wechatbridge import prefs, security, slash_meta
        from wechatbridge.config import config as cfg
        from wechatbridge.workspace import get_session_dir

        td = tempfile.mkdtemp(prefix="wb-status-model-label-")
        self.addCleanup(shutil.rmtree, td, True)
        placeholder = "未知（无效模型名）"
        real_collect = security._collect_secret_file_paths
        with mock.patch.object(cfg, "session_base_dir", td), \
             mock.patch.object(security, "_collect_secret_file_paths", return_value=[]), \
             mock.patch.object(security, "_iter_live_magpie_keys", return_value=[]), \
             mock.patch("wechatbridge.outbox._outbox_load", return_value=[]):
            for model in (
                "gemini-4-neon-medium", "magpie/group/worker", "gpt-5.1-codex-max",
                "@cf/meta/llama-3.3-70b-instruct-fp8-fast", "@cf/cloudflare/clef",
                "hotkids-rp/qwen38-27b-rp:none",
                "m" * 128,
            ):
                with self.subTest(valid=model):
                    self.assertEqual(prefs.format_model_label(model), model)
            for value, expected in (
                (None, "默认（未指定）"), (True, "默认（未指定）"),
                ([], "默认（未指定）"), ({"model": "ignored"}, "默认（未指定）"),
                (object(), "默认（未指定）"), (0, "默认（未指定）"),
                (1, "1"), (1.5, "1.5"), ("", "默认（未指定）"),
                ("  ", "默认（未指定）"), (" gemini-4-neon ", "gemini-4-neon"),
            ):
                with self.subTest(value=value):
                    self.assertEqual(prefs.format_model_label(value), expected)
            for model in (
                "gemini-4-neon`\n- 规划模式: 开启（伪造）", "gemini-4-neon`",
                "gemini\nforged", "gemini\rforged", "gemini\tforged",
                "gemini\x00forged", "gemini\x7fforged", "gemini\x85forged",
                "gemini\u2028forged", "gemini\u2029forged", "gemini\u202eforged",
                "\ngemini-4-neon", "gemini-4-neon\n", "m" * 129,
                "/root/secret/key", "/home/user/key", "/etc/passwd", "/tmp/key",
                "/var/private/key", r"C:\private\key", "C:/private/key",
                r"\\server\private\key", "gemini /root/secret/key",
                "\u2800/etc/passwd", "\u034f/root/secret/key",
                "\uff0fetc\uff0fpasswd", "@/etc/passwd",
                "file:///etc/passwd", "C:/Users/root",
            ):
                with self.subTest(model=model, output="label"):
                    self.assertEqual(prefs.format_model_label(model), placeholder)
                with self.subTest(model=model, output="status"), mock.patch.object(
                    slash_meta, "load_prefs",
                    return_value={"backend": "agy", "model": model, "mode": ""},
                ) as load:
                    out = slash_meta._cmd_status()
                    load.assert_called_once_with()
                    self.assertIn(f"- 模型: `{placeholder}`\n", out)
                    self.assertEqual(out.count("- 模型:"), 1)
                    self.assertEqual(out.count("- 规划模式:"), 1)
                    self.assertNotIn(model, out)
                    self.assertNotIn("伪造", out)
            model = "fixture-sensitive-model"
            sess = get_session_dir()
            with mock.patch.object(
                security, "redact_sensitive_text", return_value="[REDACTED]",
            ) as redact:
                with self.subTest(output="credential-label"):
                    label = prefs.format_model_label(model)
                    self.assertEqual(label, placeholder)
                    redact.assert_called_once_with(model, session_dir=sess)
                redact.reset_mock()
                with self.subTest(output="credential-status"), mock.patch.object(
                    slash_meta, "load_prefs",
                    return_value={"backend": "agy", "model": model, "mode": ""},
                ) as load:
                    out = slash_meta._cmd_status()
                    load.assert_called_once_with()
                    self.assertIn(f"- 模型: `{placeholder}`\n", out)
                    self.assertNotIn(model, out)
                    self.assertNotIn("[REDACTED]", out)
                    redact.assert_called_once_with(model, session_dir=sess)
            # Oracle #1/#2: invisible non-Cf chars and fullwidth lookalikes
            # slip past the old category blacklist; the ASCII whitelist kills
            # them, including split live keys that would dodge exact redaction.
            fake_key = "LIVEKEY_fixture_9f3a1c2d"
            with mock.patch.object(
                security, "_iter_live_magpie_keys", return_value=[fake_key],
            ):
                for broken in (
                    fake_key[:12] + "\u2800" + fake_key[12:],
                    fake_key[:12] + "\u034f" + fake_key[12:],
                ):
                    with self.subTest(model=broken):
                        self.assertEqual(prefs.format_model_label(broken), placeholder)
            # Session-scoped credential file is only found via session_dir.
            tok_path = os.path.join(sess, ".gemini", "antigravity-oauth-token")
            os.makedirs(os.path.dirname(tok_path), exist_ok=True)
            token_text = "".join(["session", "-", "cred", "-", "77"]) * 4
            with open(tok_path, "w", encoding="utf-8") as f:
                f.write(token_text)
            with mock.patch.object(
                security, "_collect_secret_file_paths", real_collect,
            ), self.subTest(output="session-credential-label"):
                self.assertEqual(prefs.format_model_label(token_text), placeholder)

    async def test_flush_multiple_items_merged_header(self):
        from wechatbridge import main as mm
        base = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(base, ignore_errors=True))
        path = os.path.join(base, "outbox.json")
        items = [
            {"kind": mm._OUTBOX_TEXT, "text": "first"},
            {"kind": mm._OUTBOX_TEXT, "text": "second"},
        ]
        with open(path, "w", encoding="utf-8") as f:
            json.dump(items, f)
        with mock.patch.object(mm.config, "pending_reply_path", path), \
             mock.patch.object(mm, "_latest_context_token", "ctx"), \
             mock.patch.object(mm, "_deliver_now", new=AsyncMock(return_value=True)) as deliver:
            await mm.flush_pending_replies(self.client, "ctx")
        first_text = deliver.await_args_list[0].args[1]["text"]
        self.assertIn("补发 2 条未送达回复", first_text)
        self.assertIn("first", first_text)

    async def test_interrupt_feedback_graded(self):
        from wechatbridge import main as mm
        loop = asyncio.get_running_loop()
        # ---- <5s: silent ----
        task = loop.create_task(asyncio.sleep(10))
        active = mm._ActiveRunState(
            task=task, from_user="u1", is_coalesceable=True,
            started_at=time.monotonic() - 1.0,  # 1s elapsed
            batch_items=[],
        )
        msg = {"from_user_id": "u1", "context_token": "ctx",
               "item_list": [{"type": 1, "text_item": {"text": "hi"}}]}
        silent_notices: list[str] = []
        async def _capture_silent(_client, text, **kwargs):
            silent_notices.append(text)
            return True
        with mock.patch.object(mm, "_active_run", active), \
             mock.patch.object(mm.config, "interrupt_window_s", 30.0), \
             mock.patch.object(mm, "send_to_user", new=_capture_silent):
            mm._enqueue_inbox(msg, client=self.client)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        for _ in range(10):
            await asyncio.sleep(0)
        self.assertEqual(silent_notices, [], "elapsed<5s must be fully silent")

        # ---- >=5s: one light notice ----
        self.sent.clear()
        task2 = loop.create_task(asyncio.sleep(10))
        active2 = mm._ActiveRunState(
            task=task2, from_user="u1", is_coalesceable=True,
            started_at=time.monotonic() - 6.0,  # 6s elapsed
            batch_items=[],
        )
        sent_notices: list[str] = []
        async def _capture_notice(_client, text, **kwargs):
            sent_notices.append(text)
            return True
        with mock.patch.object(mm, "_active_run", active2), \
             mock.patch.object(mm.config, "interrupt_window_s", 30.0), \
             mock.patch.object(mm, "send_to_user", new=_capture_notice):
            mm._enqueue_inbox(msg, client=self.client)
        task2.cancel()
        await asyncio.gather(task2, return_exceptions=True)
        for _ in range(10):
            await asyncio.sleep(0)
        self.assertTrue(any("已合并新消息，正在重新思考" in t for t in sent_notices),
                        sent_notices)


class TestGateFixDeterministicBugs(unittest.IsolatedAsyncioTestCase):
    """C-gate deterministic bug fixes: format_warn import, /add-dir cap,
    grok empty-stdout stderr, structured-JSON model passthrough, quote fences,
    short-window reset classification, bridge bubble whitelist, interrupt
    notice dedup, and flush header valid count.
    """

    def setUp(self):
        from wechatbridge import main as main_mod
        self.main = main_mod
        # 与 TestBatchCoalesceAndInterrupt 一致：本类用例会调用 _enqueue_inbox，
        # 若不清空并恢复，会污染 TestStatusAndFlushAndInterrupt 等后续用例。
        self._orig_inbox = list(main_mod._inbox)
        self._orig_arrived = main_mod._inbox_arrived
        self._orig_pending = main_mod.pending_confirm
        main_mod._inbox.clear()
        main_mod._inbox_arrived = None
        main_mod.pending_confirm = None
        self.addCleanup(self._restore_global_state)

    def _restore_global_state(self):
        self.main._inbox.clear()
        self.main._inbox.extend(self._orig_inbox)
        self.main._inbox_arrived = self._orig_arrived
        self.main.pending_confirm = self._orig_pending

    # ---- Must-fix 1: gate_and_run dangerous confirm must not NameError --------

    async def test_gate_and_run_dangerous_uses_format_warn_no_nameerror(self):
        from wechatbridge import main as mm
        client = MagicMock()
        with mock.patch.object(mm.config, "confirm_keywords", ["rm -rf /"]), \
             mock.patch.object(mm.config, "confirm_token", "y"), \
             mock.patch.object(mm, "send_to_user", new=AsyncMock()) as send:
            result = await mm.gate_and_run(client, "alice", "ctx", "rm -rf /tmp/x")
        self.assertIsNone(result, "dangerous prompt must enter confirmation flow")
        sent = send.await_args.args[1]
        self.assertTrue(sent.startswith("🟡 **危险操作确认**"), sent[:120])
        self.assertIn("```", sent)

    # ---- Must-fix 2: 4 backends /add-dir cap returns a real 🔴 card ----------

    async def test_add_dir_cap_returns_real_card_four_backends(self):
        from wechatbridge import agy, codex, grok, pig
        from wechatbridge.runner_common import MAX_ADD_DIRS

        cases = [
            (agy, "handle_slash_command", agy._cmd_add_dir),
            (codex, "handle_codex_slash_command", None),
            (grok, "handle_grok_slash_command", None),
            (pig, "handle_pig_slash_command", None),
        ]
        for mod, handler_name, _ in cases:
            full_prefs = {"add_dirs": [f"/tmp/d{i}" for i in range(MAX_ADD_DIRS)]}
            handler = getattr(mod, handler_name)
            with mock.patch.object(mod, "load_prefs", return_value=full_prefs), \
                 mock.patch.object(mod, "validate_add_dir", return_value=(True, "/tmp/newdir")), \
                 mock.patch.object(mod, "save_prefs"):
                out = await handler("/add-dir /tmp/newdir")
            self.assertTrue(
                out.startswith("🔴 **"),
                f"{mod.__name__} cap must return a real formatted card, got: {out!r}",
            )
            self.assertIn(str(MAX_ADD_DIRS), out)
            self.assertNotIn("format_error('", out)

    # ---- Must-fix 3: grok empty stdout + nonzero exit uses stderr ------------

    async def test_grok_empty_stdout_nonzero_uses_stderr(self):
        from wechatbridge import grok as grok_mod
        from tests.test_hardening import _FakeGrokProc

        td = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, td, ignore_errors=True)
        # "permission denied" maps to the "权限不足" card, which is distinct
        # from both EMPTY_REPLY and the "未登录" early-return card — proving
        # the real stderr reached format_cli_error.
        err_text = "permission denied"
        async def spawn(*_a, **_k):
            return _FakeGrokProc("", err_text, rc=2)

        with mock.patch.object(grok_mod.config, "session_base_dir", td), \
             mock.patch.object(grok_mod, "_grok_has_credentials", return_value=True), \
             mock.patch.object(grok_mod, "_sync_grok_auth", return_value=True), \
             mock.patch("asyncio.create_subprocess_exec", side_effect=spawn):
            display, arts = await grok_mod.run_grok("hi")
        # stderr must be surfaced through format_cli_error, not swallowed as EMPTY_REPLY
        self.assertTrue(display.startswith("🔴 **"), display[:120])
        self.assertNotEqual(display, grok_mod.EMPTY_REPLY)
        self.assertIn("权限不足", display)

    # ---- Must-fix 4: structured JSON errors carry model ----------------------

    def test_parse_functions_pass_model_to_formatted_error(self):
        from wechatbridge.codex import _parse_codex_output
        from wechatbridge.grok import _parse_grok_output
        from wechatbridge.pig import _parse_pig_output, PIG_MODEL_ID

        # codex turn.failed/quota -> model appears in "当前模型额度已用尽" card
        codex_stream = json.dumps({
            "type": "turn.failed",
            "error": {"message": "You exceeded your current quota"},
        })
        disp, _arts, _tid, failed = _parse_codex_output(
            codex_stream, "/tmp", model="o3-gate"
        )
        self.assertTrue(failed)
        self.assertIn("当前模型额度已用尽", disp)
        self.assertIn("o3-gate", disp)

        # grok error JSON -> model appears
        grok_json = json.dumps({
            "type": "error", "message": "You exceeded your current quota",
        })
        gdisp, _ga = _parse_grok_output(grok_json, "/tmp", model="grok-gate")
        self.assertIn("当前模型额度已用尽", gdisp)
        self.assertIn("grok-gate", gdisp)

        # pig failed path -> PIG_MODEL_ID appears
        pdisp, _pa, pfailed, _ = _parse_pig_output(
            '{"type":"error","message":"You exceeded your current quota"}',
            "You exceeded your current quota", 1, "/tmp", {}, time.time(), []
        )
        self.assertTrue(pfailed)
        self.assertIn("当前模型额度已用尽", pdisp)
        self.assertIn(PIG_MODEL_ID, pdisp)

    # ---- Should-fix 5: _quote_detail preserves code fences -------------------

    def test_quote_detail_preserves_code_fence(self):
        from wechatbridge.runner_common import _quote_detail
        detail = "说明文字\n```\nprint('hi')\n```\n结尾说明"
        out = _quote_detail(detail)
        lines = out.split("\n")
        self.assertEqual(lines[0], "> 说明文字")
        self.assertEqual(lines[1], "```")
        self.assertEqual(lines[2], "print('hi')")
        self.assertEqual(lines[3], "```")
        self.assertEqual(lines[4], "> 结尾说明")

    # ---- Must-fix 6: short-window reset + boundaries -------------------------

    def test_short_window_reset_not_quota_and_boundaries(self):
        from wechatbridge.runner_common import (
            _classify_cli_error, _extract_reset_hint_cn, _extract_reset_seconds,
        )
        self.assertEqual(
            _classify_cli_error("Rate limit exceeded. Resets in 3s."), "rate_limit"
        )
        self.assertEqual(
            _classify_cli_error(
                "429 Too Many Requests: rate limit exceeded. Resets in 20s."
            ),
            "rate_limit",
        )
        self.assertNotEqual(
            _classify_cli_error("Resets in 30s"), "quota",
            "short bare reset window must not be classified as long-term quota",
        )
        # long window still quota
        self.assertEqual(
            _classify_cli_error("Resets in 142h4m22s"), "quota"
        )
        # explicit quota keyword + reset -> quota regardless of length
        self.assertEqual(
            _classify_cli_error("quota exceeded. Resets in 30s"), "quota"
        )
        # pathological long digits must not crash (int() 4300-digit guard)
        huge = "Resets in " + "9" * 5000 + "s"
        self.assertIsInstance(_extract_reset_seconds(huge), int)
        self.assertIsInstance(_extract_reset_hint_cn(huge), str)
        # case-insensitive parse
        self.assertEqual(_extract_reset_seconds("RESETS IN 2H"), 7200)
        # non-positive / zero returns empty hint
        self.assertEqual(_extract_reset_hint_cn("Resets in 0s"), "")

    # ---- Should-fix 7: bridge bubble whitelist --------------------------------

    def test_is_bridge_formatted_reply_whitelist(self):
        from wechatbridge.runner_common import (
            format_cli_error, format_notice, is_bridge_formatted_reply,
        )
        self.assertFalse(is_bridge_formatted_reply("🔴 **重点**\n正文"))
        self.assertFalse(is_bridge_formatted_reply("🟡 **提示**\n正文"))
        # genuine bridge cards still recognised
        self.assertTrue(is_bridge_formatted_reply(format_notice("请求较多", "x")))
        self.assertTrue(is_bridge_formatted_reply(
            format_cli_error("rate limit exceeded", backend="codex")
        ))

    # ---- Should-fix 8: interrupt notice dedup (3 messages -> 1 notice) --------

    async def test_three_interrupts_fire_only_one_notice(self):
        from wechatbridge import main as mm
        loop = asyncio.get_running_loop()
        notices: list[str] = []

        async def _capture(_client, text, **_kw):
            notices.append(text)
            return True

        task = loop.create_task(asyncio.sleep(10))
        active = mm._ActiveRunState(
            task=task, from_user="u1", is_coalesceable=True,
            started_at=time.monotonic() - 6.0, batch_items=[],
        )
        msg = {
            "from_user_id": "u1", "context_token": "ctx-i",
            "item_list": [{"type": 1, "text_item": {"text": "hi"}}],
        }
        orig_active = mm._active_run
        try:
            with mock.patch.object(mm, "_active_run", active), \
                 mock.patch.object(mm, "pending_confirm", None), \
                 mock.patch.object(mm.config, "interrupt_window_s", 30.0), \
                 mock.patch.object(mm, "send_to_user", new=_capture):
                for _ in range(3):
                    # re-arm task so it is not done; interrupt_requested persists
                    mm._enqueue_inbox(msg, client=MagicMock())
            for _ in range(10):
                await asyncio.sleep(0)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            mm._active_run = orig_active
        self.assertEqual(
            len(notices), 1,
            f"burst of 3 interrupts must fire at most one light notice, got {len(notices)}",
        )

    # ---- Should-fix 9: flush header excludes invalid media --------------------

    async def test_flush_header_excludes_invalid_media(self):
        from wechatbridge import main as mm
        base = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(base, ignore_errors=True))
        valid_media = os.path.join(base, "ok.png")
        with open(valid_media, "wb") as f:
            f.write(b"\x00")
        missing_media = os.path.join(base, "gone.png")
        path = os.path.join(base, "outbox.json")
        items = [
            {"kind": mm._OUTBOX_TEXT, "text": "one"},
            {"kind": mm._OUTBOX_MEDIA, "path": missing_media},
            {"kind": mm._OUTBOX_TEXT, "text": "two"},
        ]
        with open(path, "w", encoding="utf-8") as f:
            json.dump(items, f)
        delivered: list[str] = []
        async def _deliver(_client, item, _token):
            delivered.append(item.get("text", ""))
            return True
        with mock.patch.object(mm.config, "pending_reply_path", path), \
             mock.patch.object(mm, "_latest_context_token", "ctx"), \
             mock.patch.object(mm, "_deliver_now", new=_deliver), \
             mock.patch.object(mm, "send_to_user", new=AsyncMock(return_value=True)):
            await mm.flush_pending_replies(MagicMock(), "ctx")
        header_text = delivered[0]
        # 2 valid entries (two texts); invalid media must not inflate to 3
        self.assertIn("补发 2 条未送达回复", header_text)
        self.assertNotIn("补发 3 条", header_text)



class TestV116SingleUserAndRefAndFallback(unittest.IsolatedAsyncioTestCase):
    """v1.16.0 regressions: single-user notify, ref_msg, code-fence chunks,
    Claude quota fallback, and removal of multi-user config."""

    def setUp(self):
        from wechatbridge import config as cfg
        self._td = tempfile.mkdtemp(prefix="wb-v116-")
        self._pp = [
            mock.patch.object(cfg.config, "session_base_dir", self._td),
            mock.patch.dict(os.environ, {"HOME": self._td, "WECHATBRIDGE_HOST_HOME": self._td}, clear=False),
        ]
        for p in self._pp:
            p.start()

    def tearDown(self):
        for p in reversed(self._pp):
            p.stop()
        shutil.rmtree(self._td, ignore_errors=True)

    async def test_maybe_notify_admin_sends_once_no_nameerror(self):
        from wechatbridge import update_check as uc
        from wechatbridge.ilink import SendResult

        old_latest = uc.latest_version
        old_flag = uc._notified_update
        try:
            uc.latest_version = "999.0.0"  # ensure update_available()
            uc._notified_update = False
            calls = []

            async def _send(text):
                calls.append(text)
                return SendResult.OK

            await uc.maybe_notify_admin(_send)
            await uc.maybe_notify_admin(_send, "any-wxid")
            self.assertEqual(len(calls), 1, "one notice per process")
            self.assertIn("wechatbridge 有新版本", calls[0])
        finally:
            uc.latest_version = old_latest
            uc._notified_update = old_flag

    async def test_maybe_notify_admin_user_vs_system_systemd_copy(self):
        from wechatbridge import update_check as uc
        from wechatbridge.ilink import SendResult

        cg_user = os.path.join(self._td, "cgroup_user")
        cg_sys = os.path.join(self._td, "cgroup_sys")
        cg_scope = os.path.join(self._td, "cgroup_scope")
        cg_tmux_scope = os.path.join(self._td, "cgroup_tmux_scope")
        with open(cg_user, "w", encoding="utf-8") as f:
            f.write("0::/user.slice/user-1000.slice/user@1000.service/app.slice/wechatbridge.service\n")
        with open(cg_sys, "w", encoding="utf-8") as f:
            f.write("0::/system.slice/wechatbridge.service\n")
        with open(cg_scope, "w", encoding="utf-8") as f:
            f.write("0::/user.slice/user-1000.slice/session-2.scope\n")
        with open(cg_tmux_scope, "w", encoding="utf-8") as f:
            f.write("0::/user.slice/user-1000.slice/user@1000.service/app.slice/tmux-spawn-1.scope\n")

        xdg_dir = os.path.join(self._td, "xdg")
        unit_dir = os.path.join(xdg_dir, "systemd", "user")
        wants_dir = os.path.join(unit_dir, "default.target.wants")
        os.makedirs(wants_dir, exist_ok=True)
        unit_file = os.path.join(unit_dir, "wechatbridge.service")
        bare_tpl = os.path.join(unit_dir, "wechatbridge@.service")
        snap_unit = os.path.join(unit_dir, "wechatbridge-memory-snapshot.service")

        with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": xdg_dir}, clear=False), \
             mock.patch("wechatbridge.update_check.os.geteuid", return_value=1000):
            self.assertTrue(uc._is_user_systemd_service(cg_user))
            self.assertFalse(uc._is_user_systemd_service(cg_scope))
            # Foreground tmux/terminal .scope under user@1000.service without installed unit -> False
            self.assertFalse(uc._is_user_systemd_service(cg_tmux_scope))
            # Bare template and snapshot unit on disk must not count as installed main service
            for p_aux in (bare_tpl, snap_unit):
                with open(p_aux, "w", encoding="utf-8") as f:
                    f.write("[Service]\nExecStart=%h/.local/bin/wechatbridge\n")
            self.assertFalse(uc._is_user_systemd_service(cg_tmux_scope))
            with open(unit_file, "w", encoding="utf-8") as f:
                f.write("[Service]\nExecStart=%h/.local/bin/wechatbridge\n")
            self.assertTrue(uc._is_user_systemd_service(cg_scope))
            self.assertTrue(uc._is_user_systemd_service(cg_tmux_scope))
            # System slice always stays system-wide even if user unit exists on disk
            self.assertFalse(uc._is_user_systemd_service(cg_sys))

        old_latest, old_flag = uc.latest_version, uc._notified_update
        try:
            for is_user, expected_cmd in (
                (True, "pipx upgrade wechatbridge-cli && systemctl --user restart wechatbridge"),
                (False, "pipx upgrade wechatbridge-cli && sudo systemctl restart wechatbridge"),
            ):
                uc.latest_version = "999.0.0"
                uc._notified_update = False
                sent = []

                async def _send(text, _s=sent):
                    _s.append(text)
                    return SendResult.OK

                with mock.patch.object(uc, "_is_user_systemd_service", return_value=is_user):
                    await uc.maybe_notify_admin(_send)
                self.assertEqual(len(sent), 1)
                self.assertIn(expected_cmd, sent[0])
        finally:
            uc.latest_version = old_latest
            uc._notified_update = old_flag

    def test_extract_ref_text_paths_and_sanitise(self):
        from wechatbridge.main import _extract_msg_parts

        # item.ref_msg with message_item.text_item.text
        msg = {
            "item_list": [{
                "type": 1,
                "text_item": {"text": "我的回答"},
                "ref_msg": {"message_item": {"text_item": {"text": "原引用内容"}}},
            }],
        }
        parts = _extract_msg_parts(msg)
        self.assertEqual(parts[10], "原引用内容")

        # title fallback
        msg2 = {"item_list": [{"type": 1, "ref_msg": {"title": "引用标题"}}], "refer_msg": None}
        self.assertEqual(_extract_msg_parts(msg2)[10], "引用标题")

        # top-level refer_msg + @path injection sanitised
        msg3 = {
            "item_list": [{"type": 1, "text_item": {"text": "x"}}],
            "refer_msg": {"title": "看这个 @/etc/passwd 内容"},
        }
        ref = _extract_msg_parts(msg3)[10]
        self.assertIn("[blocked-path]", ref)
        self.assertNotIn("@/etc/passwd", ref)

    async def test_ref_msg_prepended_in_single_and_batch_prompt(self):
        from wechatbridge import main as mm
        from wechatbridge.ilink import SendResult

        def _msg(text, ref, ctx):
            return {
                "from_user_id": "u1", "context_token": ctx,
                "item_list": [{"type": 1, "text_item": {"text": text}, "ref_msg": ref}],
            }

        prompts = []
        async def _gate(_c, _u, _ctx, prompt, **_kw):
            prompts.append(prompt)
            return "ok", []

        with mock.patch.object(mm.config, "progress_notice", False), \
             mock.patch.object(mm, "flush_pending_replies", new=AsyncMock()), \
             mock.patch.object(mm, "maybe_notify_admin", new=AsyncMock()), \
             mock.patch.object(mm, "send_artifacts_back", new=AsyncMock()), \
             mock.patch.object(mm, "gate_and_run", side_effect=_gate), \
             mock.patch.object(mm, "send_to_user", new=AsyncMock(return_value=SendResult.OK)):
            client = MagicMock()
            client.state = MagicMock()
            client.state.baseurl = "https://x"
            client.state.bot_token = "t"
            await mm.process_message(client, _msg("回答", {"title": "引用A"}, "c1"))
            # batch path: two messages coalesced directly through _process_batch_body
            await mm._process_batch_body(client, [
                _msg("第一句", {"title": "引用B"}, "c2"),
                _msg("第二句", {}, "c3"),
            ])
        self.assertTrue(any("[引用消息]\n引用A\n\n回答" == p for p in prompts), prompts)
        self.assertTrue(any("[引用消息]\n引用B\n\n第一句" in p for p in prompts), prompts)

    def test_split_message_chunks_code_fence_continuation(self):
        from wechatbridge.runner_common import split_message_chunks

        def balanced(s):
            opens = 0
            for line in s.split("\n"):
                st = line.strip()
                if st.startswith("```"):
                    opens += 1 if opens % 2 == 0 else -1
            return opens % 2 == 0

        text = "```python\n" + "x = 1\n" * 40 + "\n```\n尾部"
        limit = 40
        chunks = split_message_chunks(text, limit)
        self.assertGreater(len(chunks), 1)
        for c in chunks:
            self.assertLessEqual(len(c), limit)
            self.assertTrue(balanced(c), repr(c))
        # a continuation chunk reopens with the language tag
        self.assertTrue(any(c.startswith("```python\n") for c in chunks[1:]))
        # cut inside code closes the chunk with the framing close
        self.assertTrue(any(c.endswith("``` ") for c in chunks[:-1]))

    async def test_agy_claude_quota_falls_back_once(self):
        from wechatbridge import agy as agy_mod
        from wechatbridge.runner_common import save_prefs, load_prefs

        class _Proc:
            def __init__(self, out, err, rc):
                self._o, self._e, self.returncode, self.pid = out.encode(), err.encode(), rc, 1
            async def communicate(self):
                return self._o, self._e

        quota = ("Third-party quota reached. Please switch to Gemini models. "
                 "Resets in 142h4m22s. AGY_ERROR: RESOURCE_EXHAUSTED quota")
        calls = []
        async def spawn(*args, **kw):
            calls.append(list(args))
            return _Proc("", quota, 1) if len(calls) == 1 else _Proc("fallback reply", "", 0)

        save_prefs({"backend": "agy", "model": "claude-opus-5-5-medium", "effort": "medium"})
        with mock.patch("asyncio.create_subprocess_exec", side_effect=spawn):
            display, _arts = await agy_mod.run_agy("hi")

        self.assertEqual(len(calls), 2, "exactly one fallback rerun")
        self.assertIn("claude-opus-5-5-medium", calls[0])
        self.assertNotIn("--model", calls[1])
        self.assertNotIn("--effort", calls[1])
        self.assertEqual(load_prefs().get("model"), "")
        self.assertIn("已自动切换至默认模型", display)
        self.assertIn("fallback reply", display)
        self.assertTrue(display.index("已自动切换至默认模型") < display.index("fallback reply"))

    async def test_agy_fallback_failure_keeps_prefs_and_reports_error(self):
        from wechatbridge import agy as agy_mod
        from wechatbridge import runner_common as rc

        class _Proc:
            def __init__(self, out, err, rc_):
                self._o, self._e, self.returncode, self.pid = out.encode(), err.encode(), rc_, 1
            async def communicate(self):
                return self._o, self._e

        quota = "Third-party quota reached. Please switch to Gemini models. AGY_ERROR: RESOURCE_EXHAUSTED quota"
        calls = []
        async def spawn(*args, **kw):
            calls.append(list(args))
            # rc=1 with non-empty stdout: must NOT be treated as a good reply.
            return _Proc("", quota, 1) if len(calls) == 1 else _Proc("partial output", "backend exploded", 1)

        rc.save_prefs({"backend": "agy", "model": "claude-opus-5-5-medium", "effort": "medium"})
        # The failed fallback now reaps its own process group; the fake proc's
        # pid=1 is not a real group, so mock the reap instead of signalling it.
        with mock.patch("asyncio.create_subprocess_exec", side_effect=spawn), \
             mock.patch.object(agy_mod, "terminate_process", new=AsyncMock()), \
             mock.patch.object(agy_mod, "mark_initialized") as marked:
            display, arts = await agy_mod.run_agy("hi")
            self.assertEqual(arts, [])
        self.assertEqual(len(calls), 2)
        marked.assert_not_called()
        self.assertTrue(rc.is_bridge_formatted_reply(display))
        self.assertIn("🔴", display)
        self.assertNotIn("已自动切换至默认模型", display)
        self.assertNotIn("partial output", display)
        # A failed fallback must not silently wipe the user's model/effort prefs.
        self.assertEqual(rc.load_prefs().get("model"), "claude-opus-5-5-medium")
        self.assertEqual(rc.load_prefs().get("effort"), "medium")

    async def test_agy_fallback_preserves_prompt_flag_arguments(self):
        from wechatbridge import agy as agy_mod
        from wechatbridge import runner_common as rc

        class _Proc:
            def __init__(self, out, err, rc_):
                self._o, self._e, self.returncode, self.pid = out.encode(), err.encode(), rc_, 1
            async def communicate(self):
                return self._o, self._e

        quota = "Third-party quota reached. Please switch to Gemini models. AGY_ERROR: RESOURCE_EXHAUSTED quota"
        calls = []
        async def spawn(*args, **kw):
            calls.append(list(args))
            return _Proc("", quota, 1) if len(calls) == 1 else _Proc("fallback reply", "", 0)

        rc.save_prefs({"backend": "agy", "model": "claude-opus-5-5-medium", "effort": "medium"})
        with mock.patch("asyncio.create_subprocess_exec", side_effect=spawn):
            await agy_mod.run_agy("--model")  # prompt itself looks like a flag
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1][-2:], ["-p", "--model"])
        self.assertNotIn("--effort", calls[1])
        self.assertEqual(rc.load_prefs().get("model"), "")

    def test_split_message_chunks_nested_fences_and_tiny_limits(self):
        from wechatbridge.runner_common import split_message_chunks

        def has_orphan_synth_close(chunk):
            """Synthesized tail closer (``\n``` ``) with no opener in chunk.

            The framing close emitted by split_message_chunks always ends with
            a trailing space; source fence lines never do. It is legitimate
            only when this chunk emitted an opener (a leading prefix or a
            tagged source opener).
            """
            if not chunk.endswith("``` "):
                return False
            for line in chunk.split("\n")[:-1]:
                s = line.strip()
                if not s.startswith("`"):
                    continue
                ticks = len(s) - len(s.lstrip("`"))
                if ticks >= 3 and s[ticks:].strip():  # tagged opener
                    return False
            return True

        # A four-backtick outer fence wrapping a three-backtick example must
        # never invert: every continuation reopens with four backticks.
        nested = "````markdown\n# title\n```python\nx = 1\n```\ntext\n````\n尾部说明"
        for c in split_message_chunks(nested, 40)[:-1]:
            if c.startswith("```"):
                self.assertTrue(c.startswith("````markdown\n"), repr(c))

        texts = [
            nested,
            # very long language tag (no newline), and a long single line
            "```" + "L" * 120 + "\n" + "z" * 500 + "\n```",
            "```py\n" + "q" * 300 + "\n```",
        ]
        for text in texts:
            for limit in (10, 17, 40):
                chunks = split_message_chunks(text, limit)
                self.assertTrue(chunks)
                for c in chunks:
                    self.assertLessEqual(len(c), limit, repr(c[:30]))
                    self.assertFalse(has_orphan_synth_close(c), repr(c))

    def test_multi_user_config_fields_removed(self):
        from wechatbridge.config import config as cfg
        from wechatbridge import main as mm
        self.assertFalse(hasattr(cfg, "allowed_senders"))
        self.assertFalse(hasattr(cfg, "admin_users"))
        self.assertFalse(hasattr(mm, "_sender_allowed"))
        self.assertFalse(hasattr(mm, "_log_access_control_state"))


class TestOutboxV2StateAndDirtyFallback(unittest.IsolatedAsyncioTestCase):
    """Commit 3: v1 list compat + sentinel v2 resume, OSError memory fallback
    (F7 empty-queue retry), non-reentrant lock (F6) and S10 token source."""

    def setUp(self):
        from wechatbridge import main as mm
        from wechatbridge import outbox
        self.mm = mm
        self.outbox = outbox
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.path = os.path.join(self._td.name, "outbox.json")
        self._orig_token = mm._latest_context_token
        self._orig_user = mm._last_inbound_user
        self.addCleanup(self._restore)
        outbox._reset_outbox_state_for_tests()

    def _restore(self):
        self.mm._latest_context_token = self._orig_token
        self.mm._last_inbound_user = self._orig_user
        self.outbox._reset_outbox_state_for_tests()

    def _client(self):
        client = MagicMock()
        client.state = MagicMock()
        client.state.baseurl = "https://ilink.test"
        client.state.bot_token = "tok"
        client._reply_to_user = "u1"
        client.send_message = AsyncMock(return_value=SendResult.OK)
        client.send_media = AsyncMock(return_value=SendResult.OK)
        return client

    async def test_v1_list_compat_and_sentinel_resume_no_duplicate_header(self):
        # v1 bare-list file loads unchanged and reports no pending header.
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump([
                {"kind": "text", "text": "first"},
                {"kind": "text", "text": "second"},
                {"kind": "text", "text": "third"},
            ], f)
        with mock.patch.object(self.mm.config, "pending_reply_path", self.path):
            state = self.outbox._outbox_load_state()
            self.assertEqual([i["text"] for i in state.items], ["first", "second", "third"])
            self.assertFalse(state.flush_header_sent)

            # First flush: 1st delivered, 2nd fails -> sentinel persisted.
            with mock.patch.object(self.mm, "_latest_context_token", "ctx"), \
                 mock.patch.object(
                     self.mm, "_deliver_now",
                     new=AsyncMock(side_effect=[True, False]),
                 ) as deliver:
                await self.mm.flush_pending_replies(self._client(), "ctx")
            self.assertIn("补发 3 条", deliver.await_args_list[0].args[1]["text"])
            with open(self.path, encoding="utf-8") as f:
                raw = json.load(f)
            self.assertEqual(raw[0]["kind"], "__flush_state__")
            self.assertTrue(raw[0]["header_sent"])
            self.assertEqual([i["text"] for i in raw[1:]], ["second", "third"])
            state = self.outbox._outbox_load_state()
            self.assertTrue(state.flush_header_sent)
            self.assertEqual([i["text"] for i in state.items], ["second", "third"])

            # Resume: no duplicate header; queue drains and state resets.
            with mock.patch.object(self.mm, "_latest_context_token", "ctx"), \
                 mock.patch.object(
                     self.mm, "_deliver_now",
                     new=AsyncMock(return_value=True),
                 ) as deliver2:
                await self.mm.flush_pending_replies(self._client(), "ctx")
            for call in deliver2.await_args_list:
                self.assertNotIn("补发", call.args[1]["text"])
            self.assertEqual(self.outbox._outbox_load(), [])
            self.assertFalse(self.outbox._outbox_load_state().flush_header_sent)

    async def test_save_oserror_keeps_memory_and_empty_queue_retry(self):
        with mock.patch.object(self.mm.config, "pending_reply_path", self.path), \
             mock.patch.object(self.mm, "_latest_context_token", "ctx"), \
             mock.patch.object(self.outbox.os, "replace", side_effect=OSError(28, "ENOSPC")):
            self.outbox._outbox_append({"kind": "text", "text": "lost"})
            self.assertFalse(os.path.exists(self.path))
            self.assertEqual(self.outbox._outbox_load(), [{"kind": "text", "text": "lost"}])

        # Disk recovers: successful send flushes from memory and clears the slot.
        with mock.patch.object(self.mm.config, "pending_reply_path", self.path), \
             mock.patch.object(self.mm, "_latest_context_token", "ctx"), \
             mock.patch.object(self.mm, "_deliver_now", new=AsyncMock(return_value=True)):
            await self.mm.flush_pending_replies(self._client(), "ctx")
            self.assertEqual(self.outbox._outbox_load(), [])
            with open(self.path, encoding="utf-8") as f:
                self.assertEqual(json.load(f), [])

        # F7: empty dirty slot (flush cleared memory but清盘 failed) must be
        # retried even with no token, before the empty-queue early return.
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump([{"kind": "text", "text": "stale"}], f)
        with mock.patch.object(self.mm.config, "pending_reply_path", self.path), \
             mock.patch.object(self.outbox.os, "replace", side_effect=OSError(28, "ENOSPC")):
            self.outbox._outbox_save_state(self.outbox.OutboxState(items=[]))
            self.assertIn(os.path.abspath(self.path), self.outbox._dirty_by_path)
        with mock.patch.object(self.mm.config, "pending_reply_path", self.path), \
             mock.patch.object(self.mm, "_latest_context_token", ""):
            await asyncio.wait_for(self.mm.flush_pending_replies(self._client(), ""), timeout=1.0)
            with open(self.path, encoding="utf-8") as f:
                self.assertEqual(json.load(f), [])
            self.assertNotIn(os.path.abspath(self.path), self.outbox._dirty_by_path)

    async def test_flush_lock_nonreentrant_no_deadlock(self):
        # An unreadable media item makes flush call send_to_user while the
        # outbox lock is held: nested acquisition would hang forever (F6).
        missing = os.path.join(self._td.name, "gone.png")
        with mock.patch.object(self.mm.config, "pending_reply_path", self.path), \
             mock.patch.object(self.mm, "_latest_context_token", "ctx"):
            self.outbox._outbox_append({"kind": "media", "path": missing})
            await asyncio.wait_for(self.mm.flush_pending_replies(self._client(), "ctx"), timeout=1.0)
            self.assertEqual(self.outbox._outbox_load(), [])

    async def test_flush_empty_token_uses_main_latest_context_token(self):
        # S10: an explicitly empty token still resolves main._latest_context_token.
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump([{"kind": "text", "text": "queued"}], f)
        client = self._client()
        with mock.patch.object(self.mm.config, "pending_reply_path", self.path), \
             mock.patch.object(self.mm, "_latest_context_token", "ctx-from-main"), \
             mock.patch.object(self.mm, "_deliver_now", new=AsyncMock(return_value=True)) as deliver:
            await self.mm.flush_pending_replies(client, "")
        self.assertEqual(len(deliver.await_args_list), 1)
        self.assertEqual(deliver.await_args_list[0].args[2], "ctx-from-main")


class TestV117RunResultDecoupling(unittest.IsolatedAsyncioTestCase):
    """Commit 5: structured failure status drives guard retries on REAL paths."""

    def setUp(self):
        from wechatbridge import main as mm
        self.mm = mm
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self._patchers = [
            mock.patch.object(mm.config, "session_base_dir", self.td.name),
            mock.patch.object(mm.config, "progress_notice", False),
            mock.patch.object(mm.config, "upstream_retry_max", 2),
            mock.patch.object(mm.config, "upstream_quota_retry_max", 0),
            mock.patch.object(mm.config, "upstream_backoff", [0, 0, 0]),
        ]
        for p in self._patchers:
            p.start()
            self.addCleanup(p.stop)

    def _client(self):
        client = MagicMock()
        client.state = MagicMock()
        client.state.baseurl = "https://x"
        client.state.bot_token = "t"
        client.send_message = AsyncMock(return_value=True)
        return client

    async def test_run_codex_error_jsonl_triggers_guard_backoff_retry(self):
        """run_codex JSONL error -> structured THROTTLE -> guard retries once."""
        import wechatbridge.codex as codex_mod
        from wechatbridge.result import RunResult, RunStatus

        class _Proc:
            returncode = 0
            pid = 12345

            async def communicate(self):
                out = '{"type":"error","message":"rate limit exceeded, retry later"}\n'
                return out.encode(), b""

        # Real run_codex on a structured rate-limit error must classify THROTTLE
        # (the bug hardcoded ERROR), so the guard sees upstream_failure_kind.
        ok = RunResult(text="codex-ok", status=RunStatus.OK, backend="codex")
        with mock.patch("asyncio.create_subprocess_exec", new=AsyncMock(return_value=_Proc())):
            first = await codex_mod.run_codex("hi")
        # The first run_codex must classify the failure as THROTTLE (bug: was ERROR).
        self.assertEqual(first.status, RunStatus.THROTTLE)
        self.assertEqual(first.error_category.value if hasattr(first.error_category, "value") else first.error_category, "rate_limit")
        self.assertEqual(first.upstream_failure_kind, "throttle")

        guard_calls = {"n": 0}

        async def _run_llm(prompt):
            guard_calls["n"] += 1
            return first if guard_calls["n"] == 1 else ok

        with mock.patch.object(self.mm, "_run_llm", new=AsyncMock(side_effect=_run_llm)), \
             mock.patch.object(self.mm.asyncio, "sleep", new=AsyncMock()) as sleep:
            reply, _ = await self.mm._run_llm_with_guard(self._client(), "u", "ctx", "hi")
        self.assertEqual(reply, "codex-ok")
        self.assertEqual(guard_calls["n"], 2)  # retried once (backoff was 0s)

    async def test_run_codex_nonzero_stderr_throttled_status(self):
        """run_codex nonzero exit + rate-limit stderr => THROTTLE, not ERROR."""
        import wechatbridge.codex as codex_mod
        from wechatbridge.result import RunStatus

        class _Proc:
            returncode = 1
            pid = 12345

            async def communicate(self):
                return b"", b"Error: rate limit exceeded for your API key"

        with mock.patch("asyncio.create_subprocess_exec", new=AsyncMock(return_value=_Proc())):
            result = await codex_mod.run_codex("hi")
        self.assertEqual(result.status, RunStatus.THROTTLE)
        self.assertEqual(result.error_category.value if hasattr(result.error_category, "value") else result.error_category, "rate_limit")

    async def test_run_pig_longterm_quota_strict_quota_zero_retries(self):
        """Real run_pig long-period quota => QUOTA, guard does 0 retries."""
        import wechatbridge.pig as pig_mod
        from wechatbridge.result import RunStatus

        class _Proc:
            returncode = 1
            pid = 12345

            async def communicate(self):
                return b"", (b"Third-party quota reached. Resets in 142h4m22s. "
                             b"AGY_ERROR: RESOURCE_EXHAUSTED quota")

        with mock.patch.object(pig_mod, "_pig_has_credentials", return_value=True), \
             mock.patch.object(pig_mod, "ensure_session_dir", return_value=self.td.name), \
             mock.patch.object(pig_mod, "ensure_user_pig", return_value=self.td.name), \
             mock.patch.object(pig_mod, "_snapshot_regular_files", return_value={}), \
             mock.patch.object(pig_mod, "_write_runtime_prompt", return_value=[]), \
             mock.patch.object(pig_mod, "_register_active_pig_session", return_value="k"), \
             mock.patch.object(pig_mod, "_unregister_active_pig_session"), \
             mock.patch("asyncio.create_subprocess_exec",
                        new=AsyncMock(return_value=_Proc())):
            res = await pig_mod.run_pig("hi", timeout=5)
        self.assertIs(res.status, RunStatus.QUOTA)
        self.assertEqual(res.upstream_failure_kind, "quota")

        calls = {"n": 0}

        async def _run_llm(prompt):
            calls["n"] += 1
            return res

        with mock.patch.object(self.mm, "_run_llm", new=AsyncMock(side_effect=_run_llm)), \
             mock.patch.object(self.mm.asyncio, "sleep", new=AsyncMock()) as sleep, \
             mock.patch.object(self.mm, "_get_backend", return_value="pig"), \
             mock.patch.object(self.mm.config, "upstream_quota_retry_max", 3):
            await self.mm._run_llm_with_guard(self._client(), "u", "ctx", "hi")
        self.assertEqual(calls["n"], 1)  # quota never retried, even if misconfigured
        sleep.assert_not_awaited()

    async def test_run_agy_fallback_card_text_is_ok_preference_committed(self):
        """Real run_agy Claude-quota fallback commits OK; guard must not retry."""
        from wechatbridge import agy as agy_mod
        from wechatbridge.result import RunStatus
        from wechatbridge.formatting import format_error
        from wechatbridge.runner_common import save_prefs, load_prefs

        # Isolate both the session workspace (prefs.json) and HOME so the real
        # agy entry never reads/writes the host user's state.
        env_patch = mock.patch.dict(
            os.environ,
            {"HOME": self.td.name, "WECHATBRIDGE_HOST_HOME": self.td.name},
            clear=False,
        )
        env_patch.start()
        self.addCleanup(env_patch.stop)
        save_prefs({"backend": "agy", "model": "claude-opus-5-5-medium",
                    "effort": "medium"})

        class _Proc:
            def __init__(self, out, err, rc):
                self._o, self._e = out.encode(), err.encode()
                self.returncode, self.pid = rc, 1

            async def communicate(self):
                return self._o, self._e

        quota = ("Third-party quota reached. Please switch to Gemini models. "
                 "Resets in 142h4m22s. AGY_ERROR: RESOURCE_EXHAUSTED quota")
        card = format_error("上游限流", "正文")
        calls = []

        async def spawn(*args, **kw):
            calls.append(list(args))
            return _Proc("", quota, 1) if len(calls) == 1 else _Proc(card, "", 0)

        with mock.patch("asyncio.create_subprocess_exec", side_effect=spawn):
            res = await agy_mod.run_agy("hi")

        # The real backend committed status=OK even though the body carries a
        # limit-ish card title; the guard must trust the structured status.
        self.assertIs(res.status, RunStatus.OK)
        self.assertIsNone(res.upstream_failure_kind)
        self.assertEqual(len(calls), 2, "exactly one default-model fallback rerun")
        self.assertNotIn("--model", calls[1])
        self.assertNotIn("--effort", calls[1])
        self.assertEqual(load_prefs().get("model"), "")
        self.assertEqual(load_prefs().get("effort"), "")
        self.assertIn("已自动切换", res.text)
        self.assertIn("正文", res.text)

        guard_calls = {"n": 0}

        async def _run_llm(prompt):
            guard_calls["n"] += 1
            return res

        with mock.patch.object(self.mm, "_run_llm", new=AsyncMock(side_effect=_run_llm)), \
             mock.patch.object(self.mm.asyncio, "sleep", new=AsyncMock()) as sleep:
            reply, _ = await self.mm._run_llm_with_guard(self._client(), "u", "ctx", "hi")
        self.assertEqual(guard_calls["n"], 1)
        sleep.assert_not_awaited()
        self.assertIn("正文", reply)
        self.assertIn("已自动切换", reply)

    def test_ast_guard_no_bubble_predicates_in_control_flow(self):
        import ast
        import glob
        banned = {
            "is_bridge_formatted_reply", "is_upstream_throttle_reply",
            "is_upstream_quota_reply", "classify_upstream_failure",
            "_KNOWN_BRIDGE_BUBBLE_TITLES", "THROTTLE_TITLES",
            "RETRYABLE_THROTTLE_TITLES", "QUOTA_TITLES",
        }
        allowed = {"formatting.py", "runner_common.py"}
        scanned = 0
        violations = []
        for path in glob.glob("wechatbridge/*.py"):
            if os.path.basename(path) in allowed:
                continue
            scanned += 1
            with open(path, encoding="utf-8") as _f:
                tree = ast.parse(_f.read())
            for node in ast.walk(tree):
                if isinstance(node, ast.Name) and node.id in banned:
                    violations.append((path, node.id))
                elif isinstance(node, ast.Attribute) and node.attr in banned:
                    violations.append((path, node.attr))
        self.assertGreaterEqual(scanned, 10, "glob must scan >= 10 modules")
        self.assertEqual(violations, [], f"bubble predicates leaked: {violations}")

    def test_module_import_dag_has_no_cycles(self):
        import ast
        import glob
        graph = {}
        for path in glob.glob("wechatbridge/*.py"):
            mod = os.path.splitext(os.path.basename(path))[0]
            edges = set()
            with open(path, encoding="utf-8") as _f:
                tree = ast.parse(_f.read())
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.level == 1:
                    if node.module:
                        edges.add(node.module.split(".")[0])
                    else:
                        # ``from . import X``: node.module is None (oracle O-11).
                        for alias in node.names:
                            edges.add(alias.name.split(".")[0])
            graph[mod] = edges
        visiting, visited = set(), set()

        def dfs(n):
            if n in visiting:
                raise AssertionError(f"import cycle at {n}")
            if n in visited:
                return
            visiting.add(n)
            for m in graph.get(n, ()):
                if m in graph:
                    dfs(m)
            visiting.discard(n)
            visited.add(n)

        for n in graph:
            dfs(n)


class TestV117MediaAndSeams(unittest.IsolatedAsyncioTestCase):
    """Commit 4: F10 discriminator, seam-2 sha256, seams 1/3/4/5."""

    def setUp(self):
        import wechatbridge.inbound_media as im
        from wechatbridge import main as mm
        self.im = im
        self.mm = mm
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)

    async def test_prepared_turn_missing_aes_key_marks_error_not_prompt(self):
        p = self.im.prepare_media_validation("image", {"encrypt_query_param": "q"})
        self.assertIsNotNone(p)
        self.assertIsInstance(p, self.im.PreparedTurn)
        self.assertIsNone(p.prompt)
        self.assertIn("图片处理失败", p.error_card)
        # valid media -> no discriminator error
        self.assertIsNone(self.im.prepare_media_validation("image", {"aes_key": "k"}))

    async def test_media_item_sha256_matches_saved_bytes(self):
        class _Client:
            def __init__(self, data):
                self.data = data

            async def download_and_decrypt_media(self, media):
                return self.data

        data = b"hello-media-" * 4
        save_path, nbytes, ext, item = await self.im.download_and_save_media(
            _Client(data), self._td.name, "file", {"aes_key": "k"}, "x.pdf"
        )
        with open(save_path, "rb") as f:
            raw = f.read()
        self.assertEqual(raw, data)
        self.assertEqual(nbytes, len(data))
        self.assertEqual(item.kind, "file")
        self.assertEqual(item.sha256, hashlib.sha256(raw).hexdigest())

    async def test_seam1_prompt_zero_providers_identity_and_isolation(self):
        import wechatbridge.prompting as prompting
        prompting.clear_context_providers()
        self.addCleanup(prompting.clear_context_providers)
        text = "  原样 prompt  "
        self.assertIs(await prompting.assemble_prompt(text), text)

        def _bad(_ctx):
            return prompting.ContextBlock(
                text="rm -rf / @/root/.gemini/antigravity-cli/antigravity-oauth-token",
                source="bad",
            )

        def _boom(_ctx):
            raise RuntimeError("provider failed")

        prompting.register_context_provider(_boom)
        prompting.register_context_provider(_bad)
        with mock.patch("wechatbridge.prompting.get_session_dir", return_value=self._td.name):
            out = await prompting.assemble_prompt("KEEP")
        self.assertIn("KEEP", out)
        self.assertNotIn("@/root/.gemini", out)
        self.assertIn("[blocked-path]", out)

    async def test_seam3_postrun_fields_control_flag_and_exception_isolation(self):
        import wechatbridge.postrun as postrun
        from wechatbridge.result import RunResult, RunStatus
        postrun.clear_post_run_hooks()
        self.addCleanup(postrun.clear_post_run_hooks)
        seen = []

        def _hook(rec):
            seen.append(rec)
            raise RuntimeError("hook boom")

        postrun.register_post_run_hook(_hook)
        rec = postrun.TurnRecord(
            user_text="prompt", raw_user_text="raw", is_control_cmd=True,
            run_result=RunResult(text="ok", status=RunStatus.OK), backend="agy",
        )
        # exception must be isolated (not raised)
        await postrun.fire_post_run(rec)
        self.assertEqual(len(seen), 1)
        self.assertTrue(seen[0].is_control_cmd)
        self.assertIs(seen[0].run_result.status, RunStatus.OK)

    async def test_seam4_instance_path_and_scratch_skip(self):
        from wechatbridge.config import config
        with mock.patch.object(config, "instance", "inst-a"):
            a_data = config.instance_path("data")
            a_scratch = config.instance_path("scratch")
        with mock.patch.object(config, "instance", "inst-b"):
            b_data = config.instance_path("data")
            b_scratch = config.instance_path("scratch")
        self.assertNotEqual(a_data, b_data)
        self.assertNotEqual(a_scratch, b_scratch)
        self.assertIn("inst-a", a_data)
        with self.assertRaises(KeyError):
            config.instance_path("bogus")
        # clean_scratch skips host scratch when unset
        with mock.patch.object(config, "agy_scratch_dir", ""), \
             mock.patch.object(self.mm, "clean_session_media", return_value=0), \
             mock.patch.object(self.mm.os.path, "isdir") as isdir:
            self.mm.clean_scratch()
            self.assertFalse(isdir.called, "empty scratch_dir must skip host stat")

    async def test_seam5_background_queue_bounded_isolated_shutdown(self):
        import wechatbridge.postrun as postrun
        blocker = asyncio.Event()
        ran = []

        async def _block():
            ran.append("block")
            await blocker.wait()

        async def _ok():
            ran.append("ok")

        async def _boom():
            ran.append("boom")
            raise RuntimeError("job boom")

        postrun.start_background_worker(maxsize=1)
        try:
            self.assertTrue(postrun.submit_background(_block))
            self.assertFalse(postrun.submit_background(_ok), "full queue must drop")
            blocker.set()
            for _ in range(20):
                if "block" in ran:
                    break
                await asyncio.sleep(0.01)
            self.assertIn("block", ran)
            postrun.submit_background(_boom)
            for _ in range(20):
                if "boom" in ran:
                    break
                await asyncio.sleep(0.01)
            postrun.submit_background(_ok)
            for _ in range(20):
                if "ok" in ran:
                    break
                await asyncio.sleep(0.01)
            self.assertIn("ok", ran)  # exception isolated, next job ran
        finally:
            n = await asyncio.wait_for(postrun.shutdown_background(timeout=0.5), 1.0)
            self.assertIsInstance(n, int)
        self.assertFalse(postrun.submit_background(_ok), "closed queue rejects new jobs")


class TestV117GateFixRegressions(unittest.IsolatedAsyncioTestCase):
    """Commit 5 C-tier gate: real-path regressions for the 7 findings."""

    def setUp(self):
        from wechatbridge import main as mm
        self.mm = mm
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        # Isolate the module-level confirm slot: reset now, restore after each
        # test so pending_confirm can never leak across cases.
        setattr(self.mm, "pending_confirm", None)
        self.addCleanup(setattr, self.mm, "pending_confirm", None)
        self._patchers = [
            mock.patch.object(mm.config, "session_base_dir", self.td.name),
            mock.patch.object(mm.config, "progress_notice", False),
        ]
        for p in self._patchers:
            p.start()
            self.addCleanup(p.stop)

    def _client(self, *, reply=b"\x89PNG\r\n\x1a\n" + b"\x00" * 8):
        client = MagicMock()
        client.state = MagicMock()
        client.state.baseurl = "https://x"
        client.state.bot_token = "t"
        client.send_message = AsyncMock(return_value=True)
        client.download_and_decrypt_media = AsyncMock(return_value=reply)
        return client

    async def test_pending_confirm_survives_and_new_write_not_overwritten(self):
        """Oracle probe: dangerous cmd -> pending set -> reply 'y' executes ->
        a new pending written DURING execution survives (no finally write-back)."""
        import time as _t
        from wechatbridge import message_flow as mf

        msg = {"from_user_id": "u", "context_token": "c",
               "item_list": [{"type": 1, "text_item": {"text": "y"}}]}
        p1 = self.mm.PendingConfirm(prompt="rm -rf /tmp/A", expire_at=_t.time() + 60)
        p2 = self.mm.PendingConfirm(prompt="rm -rf /tmp/B", expire_at=_t.time() + 60)
        seen = []

        async def _guard(client, u, ctx, prompt):
            seen.append(prompt)
            self.mm.pending_confirm = p2  # new confirm written during execution
            return "ok", []

        with mock.patch.object(self.mm.config, "confirm_token", "y"), \
             mock.patch.object(self.mm, "_run_llm_with_guard", new=AsyncMock(side_effect=_guard)), \
             mock.patch.object(self.mm, "gate_and_run", new=AsyncMock(side_effect=_guard)), \
             mock.patch.object(self.mm, "flush_pending_replies", new=AsyncMock()), \
             mock.patch.object(self.mm, "maybe_notify_admin", new=AsyncMock()), \
             mock.patch.object(self.mm, "send_to_user", new=AsyncMock(return_value=SendResult.OK)), \
             mock.patch.object(self.mm, "send_artifacts_back", new=AsyncMock()), \
             mock.patch.object(self.mm, "load_prefs", return_value={}):
            self.mm.pending_confirm = p1
            await self.mm.process_message(self._client(), msg)
            # p1 consumed on confirm; p2 written during guard must survive.
            self.assertIs(self.mm.pending_confirm, p2)
            self.assertEqual(seen, ["rm -rf /tmp/A"])

    async def test_dangerous_command_sets_pending_and_confirm_executes(self):
        """Real process_message: danger sets pending; 'y' runs the ORIGINAL prompt."""
        import wechatbridge.postrun as postrun
        import wechatbridge.prompting as prompting
        from wechatbridge.postrun import current_turn, TurnRecord

        msg_danger = {"from_user_id": "u", "context_token": "c",
                      "item_list": [{"type": 1, "text_item": {"text": "rm -rf /tmp/x"}}]}
        msg_yes = {"from_user_id": "u", "context_token": "c",
                   "item_list": [{"type": 1, "text_item": {"text": "y"}}]}

        postrun.clear_post_run_hooks()
        self.addCleanup(postrun.clear_post_run_hooks)
        records = []
        postrun.register_post_run_hook(lambda rec: records.append(rec))

        prompting.clear_context_providers()
        self.addCleanup(prompting.clear_context_providers)

        def _provider(ctx):
            seen_contexts.append(ctx)
            return None

        seen_contexts = []
        prompting.register_context_provider(_provider)

        # Only the backend is stubbed; gate_and_run and _run_llm_with_guard are
        # the real production paths (including seam-3 user_text / seam-1 ctx).
        async def _llm(prompt):
            return "done", []

        with mock.patch.object(self.mm.config, "confirm_keywords", ["rm -rf /tmp/x"]), \
             mock.patch.object(self.mm.config, "confirm_token", "y"), \
             mock.patch.object(self.mm, "_run_llm", new=AsyncMock(side_effect=_llm)), \
             mock.patch.object(self.mm, "flush_pending_replies", new=AsyncMock()), \
             mock.patch.object(self.mm, "maybe_notify_admin", new=AsyncMock()), \
             mock.patch.object(self.mm, "send_to_user", new=AsyncMock(return_value=SendResult.OK)), \
             mock.patch.object(self.mm, "send_artifacts_back", new=AsyncMock()), \
             mock.patch.object(self.mm, "load_prefs", return_value={}):
            # Seed a record so turn_prompt_ctx has a user_text even when the
            # body is driven directly; real process_message replaces it.
            # Reset in a finally inside this task: on Python 3.10,
            # IsolatedAsyncioTestCase runs addCleanup callbacks in a
            # different Context, so resetting this token there raises
            # ValueError ("was created in a different Context").
            tok = current_turn.set(TurnRecord())
            try:
                # First turn: real gate_and_run sets pending_confirm via is_dangerous.
                await self.mm.process_message(self._client(), msg_danger)
                self.assertIsNotNone(self.mm.pending_confirm)
                self.assertEqual(self.mm.pending_confirm.prompt, "rm -rf /tmp/x")
                rec1 = records[-1]
                self.assertIs(rec1.send_ok, True)  # confirm bubble actually sent
                self.assertEqual(rec1.user_text, "rm -rf /tmp/x")
                seen_contexts.clear()
                # Second turn: reply 'y' consumes pending and runs the target prompt.
                await self.mm.process_message(self._client(), msg_yes)
                self.assertIsNone(self.mm.pending_confirm)
            finally:
                current_turn.reset(tok)

        # seam-1 PromptContext must carry the original danger prompt, not 'y'.
        self.assertGreaterEqual(len(seen_contexts), 1)
        self.assertEqual(seen_contexts[0].user_text, "rm -rf /tmp/x")

    async def test_single_image_uses_inbound_media_and_fills_turnrecord(self):
        """Single image -> real download + real gate_and_run fills full prompt."""
        import wechatbridge.inbound_media as im
        import wechatbridge.postrun as postrun

        data = b"\x89PNG\r\n\x1a\n" + b"\x00" * 8
        msg = {"from_user_id": "u", "context_token": "c", "client_id": 42,
               "ref_msg": {"title": "引用A"},
               "item_list": [
                   {"type": 1, "text_item": {"text": "看图"}},
                   {"type": 2, "image_item": {"media": {
                       "encrypt_query_param": "q", "aes_key": "AAAA"}}},
               ]}
        seen = []
        postrun.clear_post_run_hooks()
        self.addCleanup(postrun.clear_post_run_hooks)
        postrun.register_post_run_hook(lambda rec: seen.append(rec))

        # Real gate_and_run is allowed to run: only the backend is stubbed.
        # The gate is what overwrites rec.user_text with the FULL composed prompt.
        async def _guard(client, u, ctx, prompt):
            return "ok", []

        with mock.patch.object(self.mm, "_run_llm_with_guard", new=AsyncMock(side_effect=_guard)), \
             mock.patch.object(self.mm.config, "confirm_keywords", []), \
             mock.patch.object(self.mm, "flush_pending_replies", new=AsyncMock()), \
             mock.patch.object(self.mm, "maybe_notify_admin", new=AsyncMock()), \
             mock.patch.object(self.mm, "send_to_user", new=AsyncMock(return_value=SendResult.OK)), \
             mock.patch.object(self.mm, "send_artifacts_back", new=AsyncMock()), \
             mock.patch.object(im, "download_and_save_media",
                               new=AsyncMock(wraps=im.download_and_save_media)) as dl:
            await self.mm.process_message(self._client(reply=data), msg)

        dl.assert_awaited()  # seam 2 unified pipeline used by production
        self.assertEqual(len(seen), 1)
        rec = seen[0]
        self.assertEqual(len(rec.media_items), 1)
        self.assertEqual(rec.media_items[0].sha256, hashlib.sha256(data).hexdigest())
        self.assertEqual(rec.media_items[0].source_msg_id, "client_id:42")
        self.assertIs(rec.send_ok, True)
        # rec.user_text must be the FULL composed prompt written by the real
        # gate_and_run, not message_flow.py's initial raw text ("看图").
        for token in ("引用A", "看图", "@"):
            self.assertIn(token, rec.user_text)

    async def test_batch_media_fills_turnrecord_fields(self):
        """Batch path -> download_media_batch used + TurnRecord fields filled."""
        import wechatbridge.inbound_media as im
        import wechatbridge.postrun as postrun
        from wechatbridge.result import RunResult, RunStatus

        data = b"\x89PNG\r\n\x1a\n" + b"\x00" * 8
        def _img(ctx, key):
            return {"from_user_id": "u", "context_token": ctx, key[0]: key[1],
                    "item_list": [{"type": 2, "image_item": {"media": {
                        "encrypt_query_param": "q", "aes_key": "AAAA"}}}]}
        batch = [
            _img("c-0", ("client_id", 10)),
            _img("c-1", ("seq", 123)),
            # Voice: no download; item_list[0].msg_id becomes the provenance key.
            {"from_user_id": "u", "context_token": "c-2",
             "item_list": [{"type": 3, "msg_id": 7,
                             "voice_item": {"text": "语音内容"}}]},
        ]
        from wechatbridge.postrun import current_turn, TurnRecord
        rec_holder = []

        async def _run_llm(client, u, ctx, prompt):
            # Real gate_and_run has already run: user_text must be populated.
            rec_holder.append((prompt, current_turn.get()))
            return "ok", []

        # Real gate_and_run (writes user_text); only the backend is stubbed.
        # Reset in a finally inside this task: on Python 3.10,
        # IsolatedAsyncioTestCase runs addCleanup callbacks in a
        # different Context, so resetting this token there raises
        # ValueError ("was created in a different Context").
        tok = current_turn.set(TurnRecord())
        try:
            with mock.patch.object(self.mm, "_run_llm_with_guard", new=AsyncMock(side_effect=_run_llm)), \
                 mock.patch.object(self.mm.config, "confirm_keywords", []), \
                 mock.patch.object(self.mm, "flush_pending_replies", new=AsyncMock()), \
                 mock.patch.object(self.mm, "maybe_notify_admin", new=AsyncMock()), \
                 mock.patch.object(self.mm, "send_to_user", new=AsyncMock(return_value=SendResult.OK)), \
                 mock.patch.object(self.mm, "send_artifacts_back", new=AsyncMock()), \
                 mock.patch.object(im, "download_media_batch",
                                   new=AsyncMock(wraps=im.download_media_batch)) as dl:
                await self.mm._process_batch_body(self._client(reply=data), batch)
            seen = [current_turn.get()]
        finally:
            current_turn.reset(tok)

        dl.assert_awaited()
        self.assertEqual(len(seen), 1)
        rec = seen[0]
        self.assertEqual(len(rec.media_items), 3)  # 2 images + 1 voice
        self.assertEqual([i.source_msg_id for i in rec.media_items],
                         ["client_id:10", "seq:123", "item_msg_id:7"])
        voice = rec.media_items[2]
        self.assertEqual(voice.kind, "voice")
        self.assertEqual(voice.transcript, "语音内容")
        for item in rec.media_items[:2]:
            self.assertEqual(item.sha256, hashlib.sha256(data).hexdigest())
        self.assertIn("按时间顺序", rec_holder[0][0])
        self.assertIn("语音内容", rec.user_text)
        self.assertIs(rec.send_ok, True)

    async def test_source_msg_id_matches_dedup_priority_and_add_dirs_cap(self):
        """source_msg_id shares _msg_dedup_key priority; add_dirs cap is 16."""
        from wechatbridge import message_flow as mf
        from wechatbridge import inbound_media as im
        from wechatbridge.runner_common import MAX_ADD_DIRS

        self.assertEqual(MAX_ADD_DIRS, 16)
        cases = [
            ({"message_id": 9, "client_id": 42}, "message_id:9"),
            ({"client_id": 42, "seq": 1}, "client_id:42"),
            ({"item_list": [{"msg_id": 7}], "seq": 1}, "item_msg_id:7"),
            ({"seq": 123}, "seq:123"),
            ({}, ""),
        ]
        for msg, expected in cases:
            self.assertEqual(mf._source_msg_id(msg), expected)
            self.assertEqual(self.mm._msg_dedup_key(msg),
                             expected if expected else None)

        # Oracle S1: 16 authorized add_dirs must not be truncated at 10.
        dirs = []
        for i in range(MAX_ADD_DIRS):
            d = os.path.join(self.td.name, f"d{i}")
            os.makedirs(d, exist_ok=True)
            dirs.append(d)
        with mock.patch.object(im, "load_prefs", return_value={"add_dirs": dirs}), \
             mock.patch.object(im, "validate_add_dir", side_effect=lambda d: (True, d)):
            resolved = im.resolve_authorized_add_dirs()
        self.assertEqual(resolved, dirs)
        self.assertEqual(len(resolved), 16)

    async def test_outbox_s9_external_disk_change_keeps_disk_drops_dirty(self):
        """S9: dirty slot + external disk rewrite -> flush keeps disk, drops slot."""
        import wechatbridge.outbox as ob
        from wechatbridge.result import RunStatus  # noqa: F401

        self.addCleanup(ob._reset_outbox_state_for_tests)
        path = os.path.join(self.td.name, "pending.json")
        external = [{"kind": "text", "text": "external-write"}]
        with open(path, "w", encoding="utf-8") as f:
            json.dump(external, f)

        # Simulate a failed save that installed a dirty slot with a stale sig.
        abs_path = os.path.abspath(path)
        stale_state = ob.OutboxState(items=[{"kind": "text", "text": "stale-memory"}])
        with mock.patch.object(self.mm.config, "pending_reply_path", path), \
             mock.patch.object(self.mm, "_latest_context_token", ""):
            ob._dirty_put(abs_path, stale_state, "STALE-SIG")
            await asyncio.wait_for(
                self.mm.flush_pending_replies(self._client(), ""), timeout=1.0
            )
            # External disk content preserved, dirty slot discarded (no token so
            # flush cannot deliver anything and only the stale-slot retry runs).
            with open(path, encoding="utf-8") as f:
                self.assertEqual(json.load(f), external)
            self.assertNotIn(abs_path, ob._dirty_by_path)

    async def test_postrun_shutdown_reaps_worker_and_restart_consumes(self):
        """shutdown_background must reap _worker; restart must consume jobs."""
        import wechatbridge.postrun as postrun
        ran = []

        async def _job():
            ran.append("done")

        postrun.start_background_worker(maxsize=4)
        self.assertTrue(postrun.submit_background(_job))
        for _ in range(30):
            if "done" in ran:
                break
            await asyncio.sleep(0.01)
        self.assertIn("done", ran)
        await asyncio.wait_for(postrun.shutdown_background(timeout=0.5), 1.0)
        worker = postrun._worker
        self.assertIsNone(worker)
        self.assertIsNone(postrun._jobs)
        # Restart must work (was locked out before the fix).
        postrun.start_background_worker(maxsize=4)
        self.assertIsNotNone(postrun._worker)
        self.assertFalse(postrun._closing)
        ran.clear()
        self.assertTrue(postrun.submit_background(_job))
        for _ in range(30):
            if "done" in ran:
                break
            await asyncio.sleep(0.01)
        self.assertIn("done", ran)
        await asyncio.wait_for(postrun.shutdown_background(timeout=0.5), 1.0)

    async def test_config_dir_file_kind_split(self):
        """ensure_runtime_dirs creates session dir itself; scratch explicit."""
        from wechatbridge import config as cfg_mod

        custom_sessions = os.path.join(self.td.name, "custom-sessions")
        # Point instance at an isolated scratch base so a pre-existing home
        # scratch dir cannot make this assertion flaky.
        with mock.patch.object(cfg_mod.config, "instance", "gate-fix-probe"), \
             mock.patch.object(cfg_mod, "_instance_data_dir_for",
                               lambda inst: os.path.join(self.td.name, inst)), \
             mock.patch.object(cfg_mod.config, "session_base_dir", custom_sessions), \
             mock.patch.object(cfg_mod.config, "dsh_state_dir",
                               os.path.join(self.td.name, "custom-dsh")):
            cfg_mod.ensure_runtime_dirs()
            self.assertTrue(os.path.isdir(custom_sessions))
            self.assertEqual(os.stat(custom_sessions).st_mode & 0o777, 0o700)
            scratch = cfg_mod.config.instance_path("scratch")
            self.assertFalse(os.path.exists(scratch), "scratch not created eagerly")
            cfg_mod.config.ensure_instance_dir("scratch")
            self.assertTrue(os.path.isdir(scratch))
            with self.assertRaises(KeyError):
                cfg_mod.config.ensure_instance_dir("bogus")


class TestV118MemoryStoreCommit1(unittest.IsolatedAsyncioTestCase):
    """v1.18.0 Commit 1: config knobs, SQLite WAL store, dHash, snapshot."""

    def setUp(self):
        from wechatbridge import memory_store as ms
        self.ms = ms
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.addCleanup(ms.close_all_memory_connections)

    def test_config_memory_defaults_and_bounds(self):
        from wechatbridge import config as cfg_mod
        # Instantiating AppConfig under a patched env actually runs the real
        # parsing/clamping code in config.py (not a copied clamp expression).
        with mock.patch.dict(os.environ, {}, clear=True):
            fresh = cfg_mod.AppConfig()
        self.assertIs(fresh.memory_enabled, False)
        self.assertEqual(fresh.recall_max_items, 3)
        self.assertEqual(fresh.recall_budget_bytes, 2400)
        self.assertEqual(fresh.recall_half_life_days, 90.0)
        self.assertEqual(fresh.recall_image_hamming, 6)
        self.assertEqual(fresh.recall_exclude_recent_turns, 10)
        self.assertEqual(fresh.recall_exclude_recent_minutes, 30)
        self.assertEqual(fresh.memory_media_max_mb, 2048)
        self.assertEqual(fresh.memory_reply_max_bytes, 16384)
        env = {
            "WECHATBRIDGE_MEMORY": "on",
            "WECHATBRIDGE_RECALL_MAX_ITEMS": "99",
            "WECHATBRIDGE_RECALL_BUDGET_BYTES": "99999",
            "WECHATBRIDGE_RECALL_HALF_LIFE_DAYS": "-3",
            "WECHATBRIDGE_RECALL_IMAGE_HAMMING": "200",
            "WECHATBRIDGE_RECALL_EXCLUDE_RECENT_TURNS": "-3",
            "WECHATBRIDGE_RECALL_EXCLUDE_RECENT_MINUTES": "-10",
            "WECHATBRIDGE_MEMORY_REPLY_MAX_BYTES": "10",
        }
        # These knobs are class-level statics computed at IMPORT time. To test
        # config.py's REAL clamping (not a clamp expression copied into this
        # test), import it fresh with the patched env in an isolated process.
        probe = (
            "import json,sys;sys.path.insert(0,"
            + repr(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
            + ");from wechatbridge.config import AppConfig as C;"
            "print(json.dumps({"
            "'enabled':C.memory_enabled,'max_items':C.recall_max_items,"
            "'budget':C.recall_budget_bytes,'half':C.recall_half_life_days,"
            "'hamming':C.recall_image_hamming,'reply':C.memory_reply_max_bytes,"
            "'excl_turns':C.recall_exclude_recent_turns,"
            "'excl_minutes':C.recall_exclude_recent_minutes}))"
        )
        proc = subprocess.run(["python3", "-c", probe], env=env,
                              capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        vals = json.loads(proc.stdout)
        self.assertIs(vals["enabled"], True)
        self.assertEqual(vals["max_items"], 20)       # clamp 0..20
        self.assertEqual(vals["budget"], 8192)        # clamp 0..8192
        self.assertEqual(vals["half"], 90.0)          # <=0 -> 90
        self.assertEqual(vals["hamming"], 6)          # out of 0..64 -> 6
        self.assertEqual(vals["reply"], 256)          # floor 256
        self.assertEqual(vals["excl_turns"], 0)       # negative -> clamp 0
        self.assertEqual(vals["excl_minutes"], 0)     # negative -> clamp 0

    def test_instance_path_memory_two_instance_isolation(self):
        from wechatbridge import config as cfg_mod
        with mock.patch.object(cfg_mod, "_instance_data_dir_for",
                               lambda inst: os.path.join(self.td.name, inst)):
            with mock.patch.object(cfg_mod.config, "instance", "instA"):
                a = cfg_mod.config.instance_path("memory")
            with mock.patch.object(cfg_mod.config, "instance", "instB"):
                b = cfg_mod.config.instance_path("memory")
        self.assertNotEqual(a, b)
        self.assertTrue(a.endswith(os.path.join("instA", "memory")))
        self.assertTrue(b.endswith(os.path.join("instB", "memory")))

    def test_wal_migration_fts_and_like_fallback(self):
        db = os.path.join(self.td.name, "memory.db")
        self.ms.init_db(db)
        conn = self.ms.get_connection(db)
        import sqlite3
        self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        self.assertEqual(
            conn.execute("PRAGMA user_version").fetchone()[0], self.ms.SCHEMA_VERSION
        )
        for tbl in ("turns", "media", "turn_media", "embeddings", "meta"):
            row = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (tbl,)
            ).fetchone()
            self.assertIsNotNone(row, tbl)
        epoch = self.ms.get_epoch(conn)
        self.assertEqual(epoch, self.ms.bump_epoch(conn) - 1)
        # FTS trigram external content table + triggers present when available.
        if self.ms.probe_fts5_trigram():
            conn.execute(
                "INSERT INTO turns(ts,epoch,user_text,reply_text) VALUES(?,?,?,?)",
                (time.time(), 1, "你好世界abc", "回复"),
            )
            hit = conn.execute(
                "SELECT count(*) FROM turns_fts WHERE turns_fts MATCH ?",
                ('"你好世"',),
            ).fetchone()[0]
            self.assertEqual(hit, 1)
            conn.execute("DELETE FROM turns WHERE user_text='你好世界abc'")
            hit2 = conn.execute(
                "SELECT count(*) FROM turns_fts WHERE turns_fts MATCH ?",
                ('"你好世"',),
            ).fetchone()[0]
            self.assertEqual(hit2, 0)  # AFTER DELETE trigger keeps index in sync
        # Like fallback query shape still finds rows when FTS is unavailable.
        conn.execute(
            "INSERT INTO turns(ts,epoch,user_text,reply_text) VALUES(?,?,?,?)",
            (time.time(), 1, "fallback-marker-text", "r"),
        )
        like_hit = conn.execute(
            "SELECT count(*) FROM turns WHERE user_text LIKE ? ESCAPE '\\'",
            ("%fallback-marker%",),
        ).fetchone()[0]
        self.assertEqual(like_hit, 1)

    def test_forward_migration_does_not_downgrade(self):
        db = os.path.join(self.td.name, "future.db")
        conn = self.ms.get_connection(db)
        conn.execute("PRAGMA user_version = 99")
        conn.close()
        self.ms.close_all_memory_connections()
        self.ms.init_db(db)
        conn2 = self.ms.get_connection(db)
        self.assertEqual(conn2.execute("PRAGMA user_version").fetchone()[0], 99)

    def test_dhash_same_image_scaled_and_unrelated(self):
        from PIL import Image, ImageDraw
        im_a = Image.new("RGB", (120, 90), (30, 60, 200))
        im_b = im_a.resize((40, 30), Image.BILINEAR)
        im_c = Image.new("RGB", (120, 90), (240, 10, 20))
        # Add structure so a pure colour-swap produces a genuinely different
        # gradient (solid colours all hash to the same flat dHash).
        d = ImageDraw.Draw(im_a)
        d.rectangle([10, 10, 100, 70], outline=(255, 255, 0), width=4)
        im_b = im_a.resize((40, 30), Image.BILINEAR)
        d2 = ImageDraw.Draw(im_c)
        d2.ellipse([5, 5, 110, 80], fill=(0, 0, 0))
        imgs = {"a": im_a, "b": im_b, "c": im_c}
        paths = {}
        for k, im in imgs.items():
            p = os.path.join(self.td.name, f"{k}.png")
            im.save(p)
            paths[k] = p
        ha, hb, hc = (self.ms.compute_image_dhash(paths[k]) for k in ("a", "b", "c"))
        self.assertTrue(all(len(h) == 16 for h in (ha, hb, hc)))
        self.assertLessEqual(self.ms.hamming_hex(ha, hb), 6)
        self.assertGreater(self.ms.hamming_hex(ha, hc), 6)
        self.assertEqual(self.ms.compute_image_dhash(os.path.join(self.td.name, "missing")), "")

    def test_dhash_exif_rotation(self):
        from PIL import Image, ImageOps, ImageDraw
        p1 = os.path.join(self.td.name, "plain.png")
        p2 = os.path.join(self.td.name, "exif.jpg")
        # Asymmetric pattern: a raw 90-degree rotation must produce a different
        # hash; a solid colour would hash identically either way (vacuous).
        im = Image.new("RGB", (120, 80), (10, 200, 100))
        d = ImageDraw.Draw(im)
        d.rectangle([5, 5, 55, 70], fill=(240, 20, 30))
        d.ellipse([70, 10, 110, 50], fill=(0, 0, 0))
        im.save(p1)
        exif = Image.Exif()
        exif[274] = 6  # rotate 90 degrees CW on display
        im.save(p2, "JPEG", exif=exif)
        # Orientation 6 means "rotate 90 CW for display" = ROTATE_270 of the
        # stored pixels. compute_image_dhash applies exif_transpose, so its
        # hash must match the explicitly-rotated image exactly. A flat image
        # would make this vacuous, hence the asymmetric pattern + assertions.
        rotated_path = os.path.join(self.td.name, "rotated_270.png")
        im.transpose(Image.Transpose.ROTATE_270).save(rotated_path)
        h_rot = self.ms.compute_image_dhash(rotated_path)
        h_exif = self.ms.compute_image_dhash(p2)
        self.assertNotEqual(h_rot, "0000000000000000")  # non-trivial pattern
        self.assertEqual(h_exif, h_rot)  # exif_transpose applied
        # The upright (0-degree) hash is clearly different -> asymmetric.
        self.assertGreater(
            self.ms.hamming_hex(self.ms.compute_image_dhash(p1), h_exif), 12)

    def test_archive_media_atomic_copy_no_hardlink(self):
        from PIL import Image
        src = os.path.join(self.td.name, "src.png")
        Image.new("RGB", (10, 10), (1, 2, 3)).save(src)
        media_root = os.path.join(self.td.name, "media")
        rel = self.ms.archive_media(src, media_root)
        self.assertIsNotNone(rel)
        dst = os.path.join(media_root, rel)
        self.assertTrue(dst.endswith(os.path.join(rel.split("/")[0], rel.split("/")[1])))
        self.assertEqual(os.stat(dst).st_nlink, 1)  # NEVER os.link
        self.assertEqual(os.stat(dst).st_mode & 0o777, 0o600)
        self.assertEqual(self.ms.sha256_file(src), rel.split("/")[1])

    def test_media_lru_eviction_keeps_metadata_and_dhash(self):
        db = os.path.join(self.td.name, "memory.db")
        self.ms.init_db(db)
        conn = self.ms.get_connection(db)
        media_root = os.path.join(self.td.name, "media")
        for i in range(2):
            src = os.path.join(self.td.name, f"lru{i}.bin")
            with open(src, "wb") as f:
                f.write(bytes([65 + i]) * 1024)  # distinct bytes => distinct sha256
            rel = self.ms.archive_media(src, media_root)
            sha = rel.split("/")[1]
            now = time.time() + i
            conn.execute(
                "INSERT INTO media(sha256,kind,size,rel_path,dhash,first_seen,last_used) "
                "VALUES(?,?,?,?,?,?,?)",
                (sha, "image", 1024, rel, "abcdef0123456789", now, now),
            )
        with mock.patch.object(self.ms.config, "memory_media_max_mb", 0):
            evicted = self.ms.evict_media_lru(media_root, conn)
        self.assertEqual(evicted, 2)
        rows = conn.execute("SELECT sha256, rel_path, dhash FROM media").fetchall()
        self.assertEqual(len(rows), 2)
        for _sha, rel, dhash in rows:
            self.assertEqual(rel, "")  # disk copy cleared
            self.assertEqual(dhash, "abcdef0123456789")  # metadata retained

    def test_media_lru_eviction_skips_order_query_when_under_cap(self):
        db = os.path.join(self.td.name, "under_cap.db")
        self.ms.init_db(db)
        conn = self.ms.get_connection(db)
        media_root = os.path.join(self.td.name, "media_uc")
        src = os.path.join(self.td.name, "uc.bin")
        with open(src, "wb") as f:
            f.write(b"x" * 1024)
        rel = self.ms.archive_media(src, media_root)
        sha = rel.split("/")[1]
        now = time.time()
        conn.execute(
            "INSERT INTO media(sha256,kind,size,rel_path,dhash,first_seen,last_used) "
            "VALUES(?,?,?,?,?,?,?)",
            (sha, "image", 1024, rel, "abcdef0123456789", now, now),
        )
        executed = []

        class _ConnProxy:
            def execute(self, sql, *args, **kwargs):
                executed.append(sql)
                return conn.execute(sql, *args, **kwargs)

        with mock.patch.object(self.ms.config, "memory_media_max_mb", 1):
            evicted = self.ms.evict_media_lru(media_root, _ConnProxy())
        self.assertEqual(evicted, 0)
        self.assertEqual(len(executed), 1)
        self.assertNotIn("ORDER BY", executed[0])

    def test_like_to_fts_upgrade_rebuild_and_wipe_no_malformed(self):
        """Oracle M1/S2: LIKE-mode db with history upgraded to FTS must rebuild
        the shadow index; wipe/forget must not raise 'malformed'."""
        db = os.path.join(self.td.name, "legacy.db")
        # Simulate a LIKE-mode creation (no FTS5 trigram) with historical rows.
        with mock.patch.object(self.ms, "probe_fts5_trigram", return_value=False):
            c0 = self.ms.get_connection(db)
            c0.execute(
                "INSERT INTO turns(ts,epoch,user_text,reply_text) "
                "VALUES(?,1,'你好世界abc','')", (time.time(),))
        self.ms.close_all_memory_connections()
        if not self.ms.probe_fts5_trigram():
            self.skipTest("FTS5 trigram unavailable in this SQLite build")
        conn = self.ms.get_connection(db)  # _migrate now adds FTS + rebuilds
        # Historical row is searchable after upgrade.
        hits = conn.execute(
            "SELECT rowid FROM turns_fts WHERE turns_fts MATCH ?",
            ('"你好世"',),
        ).fetchall()
        self.assertEqual(len(hits), 1)
        # Wipe must NOT raise and must clear all rows.
        self.ms.wipe_memory(conn)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM turns").fetchone()[0], 0)
        # forget_turns on a fresh history must also work.
        conn.execute(
            "INSERT INTO turns(ts,epoch,user_text,reply_text) "
            "VALUES(?,1,'新的历史内容','')", (time.time(),))
        tid = conn.execute("SELECT id FROM turns LIMIT 1").fetchone()[0]
        self.assertEqual(self.ms.forget_turns([tid], conn), 1)

    def test_half_migrated_fts_shadow_rebuild_and_wipe(self):
        """Oracle should-fix 1: a db that already has FTS DDL + history but
        an empty shadow index must self-heal on get_connection so wipe/forget
        never raise 'database disk image is malformed'."""
        if not self.ms.probe_fts5_trigram():
            self.skipTest("FTS5 trigram unavailable in this SQLite build")
        db = os.path.join(self.td.name, "half_migrated.db")
        # Build the残留 directly: full base schema + historical turns and an
        # FTS virtual table, but NO triggers / shadow index yet (a prior
        # migration that created the DDL and stopped before the rebuild).
        raw = sqlite3.connect(db)
        raw.executescript(self.ms._SCHEMA_SQL)
        raw.execute("PRAGMA user_version=1")
        raw.execute("INSERT OR IGNORE INTO meta(k,v) VALUES('epoch','1')")
        raw.execute(
            "INSERT INTO turns(ts,epoch,user_text,reply_text) "
            "VALUES(?,1,'半迁移历史','回复')", (time.time(),))
        raw.execute(
            "CREATE VIRTUAL TABLE turns_fts USING fts5("
            "user_text, reply_text, content='turns', content_rowid='id', tokenize='trigram')"
        )
        raw.commit()
        raw.close()
        self.ms.close_all_memory_connections()
        # Reopen: _migrate sees FTS DDL + history, runs integrity-check, and
        # rebuilds the shadow index so wipe must succeed without 'malformed'.
        conn2 = self.ms.get_connection(db)
        self.ms.wipe_memory(conn2)
        self.assertEqual(conn2.execute("SELECT COUNT(*) FROM turns").fetchone()[0], 0)
        # A subsequent forget on fresh history must also work.
        conn2.execute(
            "INSERT INTO turns(ts,epoch,user_text,reply_text) "
            "VALUES(?,1,'新的历史','回复')", (time.time(),))
        tid = conn2.execute("SELECT id FROM turns LIMIT 1").fetchone()[0]
        self.assertEqual(self.ms.forget_turns([tid], conn2), 1)

    def test_epoch_floors_keyed_by_db_path_not_instance(self):
        """Oracle M2: A instance floor must never leak into B's connection."""
        db_a = os.path.join(self.td.name, "floor_a.db")
        db_b = os.path.join(self.td.name, "floor_b.db")
        self.ms.init_db(db_a)
        self.ms.init_db(db_b)
        ca = self.ms.get_connection(db_a)
        cb = self.ms.get_connection(db_b)
        # Seed B's floor low, then advance A's floor with a different instance.
        self.ms.reset_epoch_floor()
        with mock.patch.object(self.ms, "db_path_for_instance", lambda instance=None: db_a):
            floor_a = self.ms.bump_epoch_floor("instA")
        # B connection must see EXACTLY B's persisted epoch (1), not A's floor.
        self.assertEqual(self.ms.current_epoch(ca), floor_a)
        self.assertEqual(self.ms.current_epoch(cb), self.ms.get_epoch(cb))
        self.assertLess(self.ms.current_epoch(cb), floor_a)

    def test_redact_sensitive_text_live_key_and_paths(self):
        from wechatbridge import security as sec
        with mock.patch.object(sec.config, "magpie_api_key", "LIVEKEY_abcdef123456"):
            out = sec.redact_sensitive_text("key=LIVEKEY_abcdef123456 @/etc/passwd end")
        self.assertNotIn("LIVEKEY_abcdef123456", out)
        self.assertIn("[REDACTED]", out)
        self.assertIn("[blocked-path]", out)

    def test_create_snapshot_single_file_no_wal(self):
        db = os.path.join(self.td.name, "memory.db")
        self.ms.init_db(db)
        conn = self.ms.get_connection(db)
        conn.execute(
            "INSERT INTO turns(ts,epoch,user_text,reply_text) VALUES(?,?,?,?)",
            (time.time(), 1, "snap-marker", "r"),
        )
        snap = os.path.join(self.td.name, "memory.db.snapshot")
        self.ms.create_snapshot(snap, db)
        self.assertTrue(os.path.isfile(snap))
        self.assertFalse(os.path.exists(snap + "-wal"))
        self.assertFalse(os.path.exists(snap + "-shm"))
        self.assertEqual(os.stat(snap).st_mode & 0o777, 0o600)
        import sqlite3
        c = sqlite3.connect(snap)
        self.assertEqual(c.execute("PRAGMA quick_check").fetchone()[0], "ok")
        self.assertEqual(c.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        self.assertEqual(c.execute("PRAGMA journal_mode").fetchone()[0], "delete")
        self.assertEqual(
            c.execute("SELECT count(*) FROM turns WHERE user_text='snap-marker'").fetchone()[0], 1
        )
        c.close()

    def test_teardown_during_connect_does_not_publish_stale_migration(self):
        """reviewer-r5: pair generation bump + migrated wipe atomically.

        get_connection() must capture the connection's generation BEFORE
        _connect(). If close_all_memory_connections() tears down while the
        fresh connection is being opened, that captured generation is stale
        and _mark_migrated() must refuse to publish the path as migrated.
        Under the old code _migrate() read the generation AFTER _connect(),
        saw the post-teardown value, and wrongly cached the stale path as
        healthy -- so a later reopen skipped migration entirely.
        """
        ms = self.ms
        db = os.path.join(self.td.name, "teardown_race.db")
        abs_path = os.path.abspath(db)
        orig_connect = ms._connect
        fired = {"n": 0}

        def racing_connect(path):
            # Land teardown exactly once, between the generation sample in
            # get_connection() and the real connection creation.
            if path == abs_path and fired["n"] == 0:
                fired["n"] += 1
                ms.close_all_memory_connections()
            return orig_connect(path)

        with mock.patch.object(ms, "_connect", side_effect=racing_connect):
            conn = ms.get_connection(db)
            # The connection opened AFTER teardown is healthy and migrated.
            self.assertEqual(
                conn.execute("PRAGMA user_version").fetchone()[0],
                ms.SCHEMA_VERSION,
            )
        # The injection must really have fired for the exact absolute path,
        # else the stale-generation assertion below would be a vacuous pass.
        self.assertEqual(fired["n"], 1)

        # The stale captured generation must have made _mark_migrated()
        # refuse the write: the path is NOT cached as migrated.
        with ms._migration_locks_guard:
            self.assertNotIn(abs_path, ms._migrated_paths)

        # Reopen (after the teardown invalidated thread-local slots) must
        # migrate + publish normally -- no stale "already migrated" cache.
        ms.close_all_memory_connections()
        fresh = ms.get_connection(db)
        self.assertEqual(
            fresh.execute("PRAGMA user_version").fetchone()[0],
            ms.SCHEMA_VERSION,
        )
        with ms._migration_locks_guard:
            self.assertIn(abs_path, ms._migrated_paths)

        # reviewer-r6 (cached-path variant): the path is ALREADY published as
        # migrated, so the normal fast path would skip both _connect and
        # _migrate. Drop this thread's cached slot to force a reconnect, then
        # inject a teardown DURING that _connect: it wipes _migrated_paths, so
        # the POST-connect _is_migrated probe must re-run _migrate even though
        # the path started cached -- and the generation sampled BEFORE
        # _connect is stale, so the re-run must NOT re-publish the path.
        with ms._migration_locks_guard:
            self.assertIn(abs_path, ms._migrated_paths)  # precondition
        _slots = ms._thread_conns()
        _cached = _slots.pop(abs_path, None)
        if _cached is not None:
            _cached.close()
        cached_inject = {"n": 0}
        real_connect = ms._connect

        def racing_connect_cached(path):
            if path == abs_path and cached_inject["n"] == 0:
                cached_inject["n"] += 1
                ms.close_all_memory_connections()
            return real_connect(path)

        with mock.patch.object(ms, "_migrate", wraps=ms._migrate) as migrate_spy, \
                mock.patch.object(ms, "_connect", side_effect=racing_connect_cached):
            cached_reopen = ms.get_connection(db)
        self.assertEqual(cached_inject["n"], 1)
        # Teardown wiped the migrated set mid-connect, so the post-connect
        # probe had to invoke _migrate again despite the cached precondition.
        self.assertEqual(migrate_spy.call_count, 1)
        # ... but the stale start_gen kept it from re-publishing the path.
        with ms._migration_locks_guard:
            self.assertNotIn(abs_path, ms._migrated_paths)
        self.assertEqual(
            cached_reopen.execute("PRAGMA user_version").fetchone()[0],
            ms.SCHEMA_VERSION,
        )

        # Concurrent multi-threaded stress: many threads open the SAME db at
        # once (first-open migration races on the per-path lock) and each uses
        # its own thread-local connection. No global teardown runs during the
        # storm -- teardown is GLOBAL by design and legitimately closes in-use
        # connections, so a teardown-during-statement is not the invariant
        # under test. The single teardown-during-connect race is covered
        # deterministically above; here we assert get_connection is race-free
        # across threads and every returned connection is usable. Drop cached
        # state first so all six threads race from a cold, unmigrated state on
        # the real per-path _migration_lock (not the _migrated_paths fast path).
        import threading
        ms.close_all_memory_connections()
        errors = []
        start = threading.Event()

        def opener():
            try:
                start.wait(5)
                for _ in range(25):
                    c = ms.get_connection(db)
                    self.assertEqual(c.execute("SELECT 1").fetchone()[0], 1)
            except Exception as exc:  # pragma: no cover - failure evidence
                errors.append(exc)

        threads = [threading.Thread(target=opener) for _ in range(6)]
        for t in threads:
            t.start()
        start.set()
        for t in threads:
            t.join(10)
        for t in threads:
            self.assertFalse(t.is_alive())
        self.assertEqual(errors, [], [repr(e) for e in errors])
        # The cold first-open race published exactly one migration: the path
        # is cached and every connection sees the current schema version.
        with ms._migration_locks_guard:
            self.assertIn(abs_path, ms._migrated_paths)
        self.assertEqual(
            ms.get_connection(db).execute("PRAGMA user_version").fetchone()[0],
            ms.SCHEMA_VERSION,
        )
        # A teardown followed by a fresh open on the main thread is still
        # fully usable after the concurrent storm.
        ms.close_all_memory_connections()
        final = ms.get_connection(db)
        self.assertEqual(
            final.execute("PRAGMA user_version").fetchone()[0],
            ms.SCHEMA_VERSION,
        )


class TestV118MemoryRecallAndIngestCommit2(unittest.IsolatedAsyncioTestCase):
    """v1.18.0 Commit 2: recall provider + async post-run ingest."""

    def setUp(self):
        from wechatbridge import memory as mm, memory_recall as rec, memory_store as ms
        from wechatbridge import config as cfg_mod, postrun
        self.mm, self.rec, self.ms = mm, rec, ms
        self.cfg = cfg_mod
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        ms.close_all_memory_connections()
        self.addCleanup(ms.close_all_memory_connections)
        self.addCleanup(postrun.clear_post_run_hooks)
        self.addCleanup(lambda: setattr(mm, "_hooks_registered", False))
        self.db = os.path.join(self.td.name, "memory.db")
        ms.init_db(self.db)
        ms.get_connection(self.db)
        # Patch the module-level helpers the recall/ingest code uses, so they
        # point at this test's isolated db + memory dir.
        self.patchers = [
            mock.patch.object(ms, "memory_dir", lambda instance=None: self.td.name),
            mock.patch.object(ms, "db_path_for_instance", lambda instance=None: self.db),
            mock.patch.object(rec.config, "memory_enabled", True),
            mock.patch.object(mm.config, "memory_enabled", True),
        ]
        for p in self.patchers:
            p.start()
            self.addCleanup(p.stop)

    def _insert_turn(self, user_text, reply_text="", epoch=1, ts=None):
        conn = self.ms.get_connection()
        cur = conn.execute(
            "INSERT INTO turns(ts,epoch,user_text,reply_text) VALUES(?,?,?,?)",
            (ts or time.time(), epoch, user_text, reply_text),
        )
        return cur.lastrowid

    def test_off_state_no_hooks_no_dir_identity(self):
        from wechatbridge.prompting import (
            clear_context_providers, _providers, assemble_prompt,
        )
        from wechatbridge import postrun
        clear_context_providers()
        postrun.clear_post_run_hooks()
        memdir = os.path.join(self.td.name, "should-not-exist-memory")
        with mock.patch.object(self.mm.config, "memory_enabled", False), \
             mock.patch.object(self.ms, "memory_dir", lambda instance=None: memdir):
            self.mm._hooks_registered = False
            self.mm.setup_memory()
            self.assertFalse(os.path.exists(memdir))
            self.assertEqual(len(_providers), 0)
            self.assertEqual(len(postrun._post_run_hooks), 0)
            prompt = "  原始 prompt  "
            out = asyncio.run(assemble_prompt(prompt))
            self.assertIs(out, prompt)  # byte-for-byte identity

    def test_setup_registers_provider_and_hook(self):
        from wechatbridge.prompting import _providers, clear_context_providers
        from wechatbridge import postrun
        clear_context_providers()
        postrun.clear_post_run_hooks()
        self.mm._hooks_registered = False
        self.mm.setup_memory()
        self.assertEqual(len(_providers), 1)
        self.assertEqual(len(postrun._post_run_hooks), 1)
        # Idempotent
        self.mm.setup_memory()
        self.assertEqual(len(_providers), 1)
        self.mm.teardown_memory()
        self.assertEqual(len(_providers), 0)
        self.assertEqual(len(postrun._post_run_hooks), 0)

    async def test_ingest_idempotent_and_failed_turn_only_user_text(self):
        from wechatbridge.result import RunResult, RunStatus
        from wechatbridge.postrun import TurnRecord, start_background_worker, shutdown_background
        start_background_worker(maxsize=8)
        self.mm.setup_memory()
        rec = TurnRecord(
            pre_assembly_user_text="上次那个问题",
            source_msg_ids=["message_id:m1"],
            backend="agy",
            run_result=RunResult(text="错误气泡", status=RunStatus.ERROR),
        )
        self.mm._post_run_hook(rec)
        self.mm._post_run_hook(rec)  # double delivery -> must be idempotent
        for _ in range(50):
            if self.ms.get_connection().execute("SELECT COUNT(*) FROM turns").fetchone()[0] >= 1:
                break
            await asyncio.sleep(0.01)
        await shutdown_background(timeout=0.5)
        conn = self.ms.get_connection()
        rows = conn.execute("SELECT user_text, reply_text FROM turns").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], "上次那个问题")
        self.assertEqual(rows[0][1], "")  # failed -> no reply stored

    async def test_control_cmd_epoch_boundary_advances(self):
        from wechatbridge.postrun import TurnRecord, start_background_worker, shutdown_background
        self.ms.reset_epoch_floor()
        before = self.ms.current_epoch()
        start_background_worker(maxsize=8)
        # A successful /new marks epoch_boundary (slash_meta sets it only on a
        # success card). The hook must advance the floor in memory, submit a
        # lightweight persist job, and NEVER insert a turns row.
        rec = TurnRecord(raw_user_text="/new", is_control_cmd=True,
                         epoch_boundary=True)
        self.mm._post_run_hook(rec)
        self.assertEqual(self.ms.current_epoch(), before + 1)
        conn = self.ms.get_connection()
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM turns").fetchone()[0], 0)
        # A bare /help control command (no boundary) does nothing.
        rec2 = TurnRecord(raw_user_text="/help", is_control_cmd=True)
        self.mm._post_run_hook(rec2)
        self.assertEqual(self.ms.current_epoch(), before + 1)
        # CRITICAL (reviewer #1): a /new card that FAILED must not advance.
        rec3 = TurnRecord(raw_user_text="/new", is_control_cmd=True,
                          epoch_boundary=False)
        self.mm._post_run_hook(rec3)
        self.assertEqual(self.ms.current_epoch(), before + 1)
        # Drain the async persist job before inspecting the persisted epoch.
        await shutdown_background(timeout=0.5)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM turns").fetchone()[0], 0)
        self.assertEqual(self.ms.get_epoch(conn), before + 1)

    def test_recall_trigram_threshold_and_epoch_exclusion(self):
        from wechatbridge.prompting import PromptContext
        # Prior-epoch turn with a Chinese phrase -> overlapping trigrams.
        self._insert_turn("上海天气怎么样今天", "回复说上海天气不错", epoch=1)
        self.ms.set_meta("epoch", "2")
        # Query shares overlapping trigrams -> admitted.
        ctx = PromptContext(user_text="上海天气怎么样", backend="agy")
        blk = self.rec.memory_context_provider(ctx)
        self.assertIsNotNone(blk)
        self.assertIn("上海天气", blk.text)
        self.assertNotIn("@", blk.text.split("你：")[0])
        # Single 3-char trigram must NOT inject (covered_chars 3 < 4).
        ctx2 = PromptContext(user_text="上海天", backend="agy")
        self.assertIsNone(self.rec.memory_context_provider(ctx2))
        # A CURRENT-epoch turn inside the recent window is excluded, but the
        # reason must be `excluded_recent` (not the removed epoch<=1 early-out).
        conn = self.ms.get_connection()
        conn.execute("DELETE FROM turns")
        self._insert_turn("北京烤鸭很好吃呀", "回复", epoch=self.ms.current_epoch())
        self.assertIsNone(self.rec.memory_context_provider(
            PromptContext(user_text="北京烤鸭很好吃")))
        self.assertEqual(self.rec.get_last_recall()["reason"], "excluded_recent")
        # epoch stays 1 (never /new), yet a turn 2h old + 10 newer filler turns
        # is OUTSIDE both the 10-turn and 30-minute window -> recalled.
        conn.execute("DELETE FROM turns")
        old = time.time() - 7200
        self._insert_turn("上海天气怎么样今天", "回复说上海天气不错", epoch=1, ts=old)
        for i in range(10):
            self._insert_turn(f"无关话题{i}", "回复", epoch=1, ts=time.time() - 60)
        blk = self.rec.memory_context_provider(
            PromptContext(user_text="上海天气怎么样", backend="agy"))
        self.assertIsNotNone(blk)
        self.assertIn("上海天气", blk.text)

    def test_recall_budget_utf8_safe_and_last_snapshot(self):
        from wechatbridge.prompting import PromptContext
        self._insert_turn("预算测试关键词短语匹配内容", "简短回复", epoch=1)
        self.ms.set_meta("epoch", "2")
        # Low budget (header ~73B + a short candidate line) must still fit the
        # FULL block within budget and never inject a header-only shell.
        with mock.patch.object(self.rec.config, "recall_budget_bytes", 240):
            blk = self.rec.memory_context_provider(PromptContext(user_text="预算测试关键词"))
        self.assertIsNotNone(blk)
        self.assertLessEqual(len(blk.text.encode("utf-8")), 240)
        self.assertIn("预算测试", blk.text)
        snap = self.rec.get_last_recall()
        self.assertTrue(snap["injected"])
        self.assertIn("candidates", snap)
        # budget == 0 => zero injection, reason empty_budget (oracle S4).
        with mock.patch.object(self.rec.config, "recall_budget_bytes", 0):
            self.assertIsNone(self.rec.memory_context_provider(
                PromptContext(user_text="预算测试关键词")))
        self.assertEqual(self.rec.get_last_recall()["reason"], "empty_budget")

    def test_five_char_chinese_query_boundary_trigram(self):
        """Oracle S1: a 5-char Chinese query must produce 2 boundary trigrams
        and recall a matching history, while a 3-char query stays blocked."""
        from wechatbridge.prompting import PromptContext
        terms = self.rec.build_query_terms("天气怎么样")
        # Overlapping step-1 trigrams with the functional tail "怎么样" filtered.
        self.assertEqual(terms, ["天气怎", "气怎么"])
        full = self.rec.build_query_terms("路由器配置")
        self.assertEqual(full, ["路由器", "由器配", "器配置"])
        self._insert_turn("上海天气怎么样今天", "回复说天气不错", epoch=1)
        self.ms.set_meta("epoch", "2")
        blk = self.rec.memory_context_provider(PromptContext(user_text="天气怎么样"))
        self.assertIsNotNone(blk)
        self.assertIn("天气", blk.text)
        # A single 3-char trigram must still not inject (S2 preserved).
        self.assertEqual(len(self.rec.build_query_terms("天气怎")), 1)
        self.assertIsNone(self.rec.memory_context_provider(PromptContext(user_text="天气怎")))

    def test_image_candidates_sha_and_dhash(self):
        """Image recall: same-sha or near-dHash image surfaces a turn with a
        controlled relative media path."""
        from wechatbridge.prompting import PromptContext
        from wechatbridge.media import MediaItem
        from PIL import Image, ImageDraw
        img = Image.new("RGB", (32, 32), (200, 30, 40))
        d = ImageDraw.Draw(img)
        d.rectangle([2, 2, 16, 20], fill=(0, 0, 0))
        src = os.path.join(self.td.name, "recall_img.png")
        img.save(src)
        sha = self.ms.sha256_file(src)
        dhash = self.ms.compute_image_dhash(src)
        media_root = os.path.join(self.td.name, "media")
        rel = self.ms.archive_media(src, media_root, sha)
        conn = self.ms.get_connection()
        tid = self._insert_turn("看这张图片", "图片回复", epoch=1)
        conn.execute(
            "INSERT INTO media(sha256,kind,dhash,rel_path,size,first_seen,last_used) "
            "VALUES(?,?,?,?,?,?,?)",
            (sha, "image", dhash, rel, os.path.getsize(src), time.time(), time.time()),
        )
        conn.execute("INSERT INTO turn_media(turn_id,sha256,ord) VALUES(?,?,0)", (tid, sha))
        self.ms.set_meta("epoch", "2")
        # Inbound image with the same sha -> image candidate admitted.
        inbound = MediaItem(kind="image", local_path=src, sha256=sha)
        blk = self.rec.memory_context_provider(
            PromptContext(user_text="", backend="agy", media_items=[inbound]))
        self.assertIsNotNone(blk)
        self.assertIn("recall/", blk.text)
        self.assertNotIn("@", blk.text.split("你：")[0])
        self.assertNotIn(self.td.name, blk.text)  # no host absolute path

    def test_info_logs_never_contain_user_content(self):
        """Persistent-memory INFO logs contain only counters, never user text."""
        from wechatbridge.prompting import PromptContext
        marker = "绝密用户内容MARKER_XYZ"
        self._insert_turn("上海天气怎么样今天" + marker, "回复", epoch=1)
        self.ms.set_meta("epoch", "2")
        with self.assertLogs("wechatbridge.memory.recall", level="INFO") as cap:
            blk = self.rec.memory_context_provider(PromptContext(user_text="上海天气怎么样"))
        self.assertIsNotNone(blk)
        joined = "\n".join(cap.output)
        self.assertNotIn(marker, joined)
        self.assertNotIn("上海天气", joined)

    def test_recall_deadline_and_provider_exception_isolated(self):
        from wechatbridge.prompting import PromptContext
        # Ensure the no-history short-circuit does not mask the exception.
        self._insert_turn("北京天气真不错呀", "回复", epoch=1)
        self.ms.set_meta("epoch", "2")
        with mock.patch.object(self.rec, "_build_segments", side_effect=RuntimeError("boom")):
            self.assertIsNone(self.rec.memory_context_provider(PromptContext(user_text="上海天气怎么样")))
        snap = self.rec.get_last_recall()
        self.assertFalse(snap["injected"])
        self.assertIn("error", snap["reason"])

    def test_recall_hard_deadline_zero_injection(self):
        from wechatbridge.prompting import PromptContext
        self._insert_turn("上海天气怎么样今天", "回复", epoch=1)
        self.ms.set_meta("epoch", "2")
        # A zero-second deadline is already expired at entry -> zero injection.
        with mock.patch.object(self.rec, "_DEADLINE_S", 0):
            blk = self.rec.memory_context_provider(
                PromptContext(user_text="上海天气怎么样")
            )
        self.assertIsNone(blk)
        self.assertFalse(self.rec.get_last_recall()["injected"])

    async def test_background_queue_full_does_not_block(self):
        from wechatbridge import postrun as pr
        from wechatbridge.postrun import TurnRecord
        pr.start_background_worker(maxsize=1)
        async def _block():
            await asyncio.sleep(10)
        # Fill the single slot.
        pr.submit_background(_block)
        self.mm.setup_memory()
        rec = TurnRecord(pre_assembly_user_text="用户问题", source_msg_ids=["message_id:q1"])
        t0 = time.monotonic()
        self.mm._post_run_hook(rec)  # queue full -> WARNING, never blocks
        self.assertLess(time.monotonic() - t0, 0.5)
        await pr.shutdown_background(timeout=0.2)

    async def test_stale_payload_does_not_roll_back_epoch(self):
        """Oracle M2: a delayed/reordered persist job with an older target
        must not roll the persisted epoch backwards (max(db, target)). Also
        cover cold-start /new -> ingest -> restart keeping epoch >= 2."""
        from wechatbridge.postrun import start_background_worker, shutdown_background
        self.ms.reset_epoch_floor()
        start_background_worker(maxsize=8)
        conn = self.ms.get_connection()
        self.ms.set_meta("epoch", "7", conn)
        # Directly exercise the worker-side floor persister: a stale target 2
        # must leave the persisted 7 untouched.
        self.mm._persist_epoch_floor(2)
        self.assertEqual(self.ms.get_epoch(conn), 7)
        # Cold-start /new -> ingest -> restart: with NO persisted epoch yet,
        # a /new advances the in-process floor to 2; the following turn must
        # persist that floor into the db. After a restart (reset floor +
        # seed from the db) the epoch must stay >= 2, never roll back to 1.
        cold_root = os.path.join(self.td.name, "cold_root")
        cold_db = os.path.join(cold_root, "memory.db")
        self.ms.init_db(cold_db)
        cold_conn = self.ms.get_connection(cold_db)
        self.assertEqual(self.ms.get_epoch(cold_conn), 1)  # fresh db
        self.ms.reset_epoch_floor()
        with mock.patch.object(self.ms, "db_path_for_instance", lambda instance=None: cold_db), \
             mock.patch.object(self.ms, "memory_dir", lambda instance=None: cold_root):
            cold_floor = self.ms.bump_epoch_floor("default")  # /new -> 2
            self.assertEqual(cold_floor, 2)
            payload = {
                "epoch": None, "user_text": "冷启动对话", "reply_text": "答复",
                "media": (), "instance": "default", "dedup_key": None,
                "backend": "agy", "model": "", "status": "ok",
                "continued": False, "send_ok": True, "artifacts": "[]",
            }
            self.mm._ingest_turn_sync(payload)
        # Ingest persisted the floor >= 2 and stamped the turn with it.
        self.assertGreaterEqual(self.ms.get_epoch(cold_conn), 2)
        self.assertGreaterEqual(cold_conn.execute(
            "SELECT epoch FROM turns LIMIT 1").fetchone()[0], 2)
        # Restart: drop the in-process floor and re-seed from the db only.
        self.ms.close_all_memory_connections()
        # Clear the leaked test path from the GLOBAL floor map under the same
        # db_path_for_instance patch the bump used; reset_epoch_floor() with no
        # arg would key by self.db instead and leave cold_db's floor behind.
        with mock.patch.object(self.ms, "db_path_for_instance", lambda instance=None: cold_db):
            self.ms.reset_epoch_floor("default")
        self.assertNotIn(os.path.abspath(cold_db), self.ms._epoch_floors)
        # Cap SQL fired during the restart's FIRST open of the healthy db.
        # seed_epoch_floor() is what actually opens it (it calls get_connection),
        # so attach the trace callback at _connect time, before _migrate runs.
        # A healthy db must never pay for a full-corpus FTS rebuild: the O(1)
        # docsize probe + integrity-check path must suffice.
        restart_sql = []
        real_connect = self.ms._connect

        def _traced_connect(path):
            conn = real_connect(path)
            conn.set_trace_callback(restart_sql.append)
            return conn

        with mock.patch.object(self.ms, "_connect", side_effect=_traced_connect):
            self.ms.seed_epoch_floor(cold_db)
            restarted = self.ms.get_connection(cold_db)
        rebuilds = [s for s in restart_sql if "VALUES('rebuild')" in s]
        self.assertEqual(rebuilds, [], restart_sql)
        # close_all_memory_connections() cleared _migrated_paths; the restarted
        # connection re-migrates ONCE and marks the db. A second thread opening
        # the same healthy db must hit the _migrated_paths fast path: get_connection
        # must not call _migrate at all (verified below via the wraps spy), and
        # the shadow docsize index must be preserved across that second open.
        self.assertIn(os.path.abspath(cold_db), self.ms._migrated_paths)
        self.assertGreaterEqual(self.ms.current_epoch(restarted), 2)
        self.assertGreaterEqual(self.ms.get_epoch(restarted), 2)
        self.assertIn(os.path.abspath(cold_db), self.ms._migrated_paths)
        docsize_after_first = restarted.execute(
            "SELECT count(*) FROM turns_fts_docsize").fetchone()[0]

        import threading
        migrate_spy = mock.patch.object(
            self.ms, "_migrate", wraps=self.ms._migrate)
        mocked_migrate = migrate_spy.start()
        self.addCleanup(migrate_spy.stop)
        box = {}

        def _second_thread_open():
            # Distinct thread -> no cached per-thread connection, so it goes
            # through get_connection()'s migration gate for this db, which must
            # hit the _migrated_paths fast path (zero _migrate calls).
            self.assertIn(os.path.abspath(cold_db), self.ms._migrated_paths)
            before = mocked_migrate.call_count
            other = self.ms.get_connection(cold_db)
            box["migrate_delta"] = mocked_migrate.call_count - before
            return other.execute(
                "SELECT count(*) FROM turns_fts_docsize").fetchone()[0]

        def _run():
            try:
                box["docsize"] = _second_thread_open()
            except BaseException as exc:  # surface thread failure to main
                box["error"] = exc

        t = threading.Thread(target=_run, daemon=True)
        t.start()
        t.join(5)
        self.assertFalse(t.is_alive())
        self.assertNotIn("error", box, box.get("error"))
        self.assertEqual(box["migrate_delta"], 0)
        self.assertEqual(box["docsize"], docsize_after_first)
        await shutdown_background(timeout=0.5)

    def test_close_all_connections_invalidates_other_threads(self):
        """Reviewer #2: a thread whose cached conn was closed by teardown must
        transparently rebuild it (no cross-thread ProgrammingError)."""
        db = self.db
        box = {}

        def _worker():
            self.ms.get_connection(db)
            box["ready"].set()
            box["go"].wait(5)
            # get_connection(None/this db) must rebuild a usable connection
            # after another thread advanced the generation via teardown.
            box["fresh"] = self.ms.get_connection(db).execute("SELECT 2").fetchone()[0]

        import threading
        box["ready"] = threading.Event()
        box["go"] = threading.Event()
        t = threading.Thread(target=_worker, daemon=True)
        t.start()
        box["ready"].wait(5)
        self.ms.close_all_memory_connections()
        box["go"].set()
        t.join(5)
        self.assertFalse(t.is_alive())
        self.assertEqual(box.get("fresh"), 2)

    def test_wipe_keeps_epoch_monotonic(self):
        self._insert_turn("历史内容", "回复", epoch=1)
        before = self.ms.get_epoch()
        self.ms.wipe_memory()
        conn = self.ms.get_connection()
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM turns").fetchone()[0], 0)
        self.assertEqual(self.ms.get_epoch(), before)  # epoch never rolls back


class TestV118MemorySlashAndE2ECommit3(unittest.IsolatedAsyncioTestCase):
    """v1.18.0 Commit 3: /recall + /memory slash wiring, S3, E2E isolation."""

    def setUp(self):
        from wechatbridge import main as mm, memory as mem, memory_recall as rec
        from wechatbridge import memory_store as ms, postrun, prompting, slash_meta as sm
        self.mm, self.mem, self.rec, self.ms = mm, mem, rec, ms
        self.postrun, self.prompting, self.sm = postrun, prompting, sm
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.db = os.path.join(self.td.name, "memory.db")
        ms.close_all_memory_connections()
        self.addCleanup(ms.close_all_memory_connections)
        ms.init_db(self.db)
        ms.get_connection(self.db)
        prompting.clear_context_providers()
        postrun.clear_post_run_hooks()
        self.addCleanup(prompting.clear_context_providers)
        self.addCleanup(postrun.clear_post_run_hooks)
        self.addCleanup(lambda: setattr(self.mem, "_hooks_registered", False))
        self.addCleanup(lambda: setattr(self.mm, "pending_confirm", None))
        self.mm.pending_confirm = None
        self.enabled_patches = []
        self.patchers = [
            mock.patch.object(ms, "memory_dir", lambda instance=None: self.td.name),
            mock.patch.object(ms, "db_path_for_instance", lambda instance=None: self.db),
            mock.patch.object(self.mm.config, "confirm_token", "y"),
            mock.patch.object(self.mm.config, "pending_confirm_ttl", 300),
            mock.patch.object(self.mm.config, "session_base_dir", self.td.name),
            mock.patch.object(self.mm.config, "progress_notice", False),
        ]
        for mod in (sm, self.mem, self.rec, self.mm):
            p = mock.patch.object(mod.config, "memory_enabled", True)
            self.enabled_patches.append(p)
        for p in self.patchers + self.enabled_patches:
            p.start()
            self.addCleanup(p.stop)

    def _set_enabled(self, value):
        # Temporarily override the patched memory_enabled on each config object.
        self._enable_overrides = []
        for mod in (self.sm, self.mem, self.rec, self.mm):
            p = mock.patch.object(mod.config, "memory_enabled", value)
            p.start()
            self._enable_overrides.append(p)

    def _restore_enabled(self):
        for p in getattr(self, "_enable_overrides", []):
            p.stop()
        self._enable_overrides = []

    async def asyncTearDown(self):
        from wechatbridge import postrun as pr
        try:
            await asyncio.wait_for(pr.shutdown_background(timeout=0.5), 1.0)
        except Exception:
            pass

    def _client(self):
        client = MagicMock()
        client.state = MagicMock()
        client.state.baseurl = "https://x"
        client.state.bot_token = "t"
        client._reply_to_user = "u"
        client.send_message = AsyncMock(return_value=True)
        client.download_and_decrypt_media = AsyncMock(return_value=b"\x89PNG\r\n\x1a\n" + b"\x00" * 8)
        return client

    def _insert_turn(self, user_text, reply_text="", epoch=1):
        return self.ms.get_connection().execute(
            "INSERT INTO turns(ts,epoch,user_text,reply_text) VALUES(?,?,?,?)",
            (time.time(), epoch, user_text, reply_text),
        ).lastrowid

    def _base_patches(self):
        return [
            mock.patch.object(self.mm, "gate_and_run", new=AsyncMock(return_value=("ok", []))),
            mock.patch.object(self.mm, "flush_pending_replies", new=AsyncMock()),
            mock.patch.object(self.mm, "maybe_notify_admin", new=AsyncMock()),
            mock.patch.object(self.mm, "send_to_user", new=AsyncMock(return_value=SendResult.OK)),
            mock.patch.object(self.mm, "send_artifacts_back", new=AsyncMock()),
            mock.patch.object(self.mm, "load_prefs", return_value={}),
            mock.patch.object(self.mm.config, "confirm_keywords", []),
        ]

    async def test_recall_on_off_status_last(self):
        self._insert_turn("上海天气怎么样今天", "回复说上海天气不错", epoch=1)
        self.ms.set_meta("epoch", "2")
        from wechatbridge.prompting import PromptContext
        self.assertIsNotNone(self.rec.memory_context_provider(PromptContext(user_text="上海天气怎么样")))
        out = await self.sm._handle_slash(self._client(), "/recall last", "c")
        self.assertIn("最近一次召回", out)
        self.assertIn("是否注入：是", out)
        out = await self.sm._handle_slash(self._client(), "/recall status", "c")
        self.assertIn("自动召回状态", out)
        out = await self.sm._handle_slash(self._client(), "/recall off", "c")
        self.assertIn("已关闭", out)
        self.assertEqual(self.ms.get_meta("recall_enabled", "on"), "off")
        out = await self.sm._handle_slash(self._client(), "/recall on", "c")
        self.assertIn("已开启", out)
        self.assertEqual(self.ms.get_meta("recall_enabled", "on"), "on")

    async def test_memory_stats_and_forget_keyword_and_id(self):
        tid = self._insert_turn("上海天气怎么样今天", "回复说上海天气不错", epoch=1)
        self._insert_turn("北京烤鸭很好吃呀", "回复", epoch=1)
        out = await self.sm._handle_slash(self._client(), "/memory stats", "c")
        self.assertIn("持久记忆统计", out)
        out = await self.sm._handle_slash(self._client(), "/memory forget 北京烤鸭", "c")
        self.assertIn("记忆删除完成", out)
        conn = self.ms.get_connection()
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM turns").fetchone()[0], 1)
        out = await self.sm._handle_slash(self._client(), f"/memory forget #{tid}", "c")
        self.assertIn("记忆删除完成", out)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM turns").fetchone()[0], 0)
        out = await self.sm._handle_slash(self._client(), "/memory forget", "c")
        self.assertIn("用法错误", out)

    async def test_memory_wipe_confirm_no_llm_and_no_ingest(self):
        from wechatbridge.postrun import start_background_worker, shutdown_background
        from wechatbridge.result import RunResult, RunStatus
        self._insert_turn("历史内容", "回复", epoch=1)
        # Mount the REAL memory hook (S3): turns==0 must be enforced by the
        # production _post_run_hook short-circuit, not by absence of a hook.
        self.mem._hooks_registered = False
        self.mem.setup_memory()
        start_background_worker(maxsize=8)
        records = []
        self.postrun.register_post_run_hook(lambda rec: records.append(rec))
        llm = AsyncMock(return_value=RunResult(text="SHOULD-NOT-RUN", status=RunStatus.OK))
        patches = self._base_patches()
        patches.append(mock.patch.object(self.mm, "_run_llm_with_guard", new=llm))
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        out = await self.sm._handle_slash(self._client(), "/memory wipe", "c")
        self.assertIs(out, self.sm._HANDLED)
        pending = self.mm.pending_confirm
        self.assertIsNotNone(pending)
        self.assertEqual(pending.action, "memory_wipe")
        msg = {"from_user_id": "u", "context_token": "c",
               "item_list": [{"type": 1, "text_item": {"text": "y"}}]}
        await self.mm.process_message(self._client(), msg)
        llm.assert_not_awaited()
        self.assertIsNone(self.mm.pending_confirm)
        rec = records[-1]
        self.assertTrue(rec.is_control_cmd)
        self.assertTrue(rec.consumed_pending_confirm)
        await shutdown_background(timeout=0.5)
        conn = self.ms.get_connection()
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM turns").fetchone()[0], 0)
        self.assertEqual(self.ms.get_epoch(conn), 1)

    async def test_memory_wipe_cancel_word_not_ingested(self):
        from wechatbridge.postrun import start_background_worker, shutdown_background
        self.mem._hooks_registered = False
        self.mem.setup_memory()
        start_background_worker(maxsize=8)
        records = []
        self.postrun.register_post_run_hook(lambda rec: records.append(rec))
        self.mm.pending_confirm = self.mm.PendingConfirm(
            prompt="/memory wipe", expire_at=time.time() + 60, action="memory_wipe",
        )
        for p in self._base_patches():
            p.start()
            self.addCleanup(p.stop)
        msg = {"from_user_id": "u", "context_token": "c",
               "item_list": [{"type": 1, "text_item": {"text": "n"}}]}
        await self.mm.process_message(self._client(), msg)
        rec = records[-1]
        self.assertTrue(rec.is_control_cmd)
        self.assertTrue(rec.consumed_pending_confirm)
        await shutdown_background(timeout=0.5)
        conn = self.ms.get_connection()
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM turns").fetchone()[0], 0)
        self.assertEqual(self.ms.get_epoch(conn), 1)

    async def test_memory_wipe_cancel_by_media_s3(self):
        from wechatbridge.postrun import start_background_worker, shutdown_background
        self.mem._hooks_registered = False
        self.mem.setup_memory()
        start_background_worker(maxsize=8)
        records = []
        self.postrun.register_post_run_hook(lambda rec: records.append(rec))
        self.mm.pending_confirm = self.mm.PendingConfirm(
            prompt="/memory wipe", expire_at=time.time() + 60, action="memory_wipe",
        )
        for p in self._base_patches():
            p.start()
            self.addCleanup(p.stop)
        msg = {"from_user_id": "u", "context_token": "c", "client_id": 99,
               "item_list": [
                   {"type": 2, "image_item": {"media": {"encrypt_query_param": "q", "aes_key": "AAAA"}}},
                   {"type": 1, "text_item": {"text": "n"}},
               ]}
        await self.mm.process_message(self._client(), msg)
        rec = records[-1]
        self.assertTrue(rec.is_control_cmd)
        self.assertTrue(rec.consumed_pending_confirm)
        await shutdown_background(timeout=0.5)
        # S3: post-run hook short-circuits on consumed_pending_confirm so the
        # cancelling media never reaches the store.
        conn = self.ms.get_connection()
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM turns").fetchone()[0], 0)
        self.assertEqual(self.ms.get_epoch(conn), 1)

    async def test_off_state_slash_cards_and_help_zero_change(self):
        from wechatbridge.agy import _cmd_help
        help_text = _cmd_help()
        self._set_enabled(False)
        try:
            for cmd in ("/recall", "/recall on", "/memory", "/memory wipe", "/memory stats"):
                out = await self.sm._handle_slash(self._client(), cmd, "c")
                self.assertIn("持久记忆未启用", out)
            out = await self.sm._handle_slash(self._client(), "/help", "c")
            self.assertEqual(out, help_text)
            self.assertNotIn("持久记忆", out)
        finally:
            self._restore_enabled()

    async def test_help_injects_memory_block_when_enabled(self):
        from wechatbridge.agy import _cmd_help
        help_text = _cmd_help()
        out = await self.sm._handle_slash(self._client(), "/help", "c")
        self.assertNotEqual(out, help_text)
        self.assertIn("**持久记忆**", out)
        self.assertLess(out.index("**持久记忆**"), out.index("**其他**"))

    async def test_cold_start_stats_and_recall_status_no_crash(self):
        """Reviewer #3: cold start (no memory.db) must not crash or create an
        empty db for pure read/status commands."""
        cold_db = os.path.join(self.td.name, "cold", "memory.db")
        with mock.patch.object(self.ms, "db_path_for_instance", lambda instance=None: cold_db), \
             mock.patch.object(self.ms, "memory_dir",
                               lambda instance=None: os.path.dirname(cold_db)):
            self.assertFalse(os.path.exists(cold_db))
            out = await self.sm._handle_slash(self._client(), "/memory stats", "c")
            self.assertIn("持久记忆统计", out)
            out = await self.sm._handle_slash(self._client(), "/recall status", "c")
            self.assertIn("自动召回状态", out)
            # /recall on is a write path: it creates the db; reads stay safe.
            out = await self.sm._handle_slash(self._client(), "/recall on", "c")
            self.assertIn("已开启", out)

    async def test_memory_forget_id_cleans_orphan_media(self):
        """Reviewer #7a: /memory forget #id must remove orphan media rows and
        disk files, sharing the keyword mode's cleanup path."""
        from wechatbridge.media import MediaItem
        from PIL import Image
        img = Image.new("RGB", (12, 12), (10, 20, 30))
        src = os.path.join(self.td.name, "forget_img.png")
        img.save(src)
        sha = self.ms.sha256_file(src)
        media_root = os.path.join(self.td.name, "media")
        rel = self.ms.archive_media(src, media_root, sha)
        conn = self.ms.get_connection()
        tid = self._insert_turn("带图片的历史", "回复")
        conn.execute(
            "INSERT INTO media(sha256,kind,rel_path,size,first_seen,last_used) "
            "VALUES(?,?,?,?,?,?)",
            (sha, "image", rel, os.path.getsize(src), time.time(), time.time()),
        )
        conn.execute("INSERT INTO turn_media(turn_id,sha256,ord) VALUES(?,?,0)", (tid, sha))
        disk = os.path.join(self.td.name, "media", rel)
        self.assertTrue(os.path.isfile(disk))
        out = await self.sm._handle_slash(self._client(), f"/memory forget #{tid}", "c")
        self.assertIn("记忆删除完成", out)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM media").fetchone()[0], 0)
        self.assertFalse(os.path.isfile(disk))

    def test_redact_sensitive_text_uses_session_dir(self):
        """Oracle S5: a session-local credential must be redacted when the
        session dir is supplied to redact_sensitive_text."""
        from wechatbridge import security as sec
        sess = os.path.join(self.td.name, "session")
        os.makedirs(os.path.join(sess, ".pig", "agent"), exist_ok=True)
        # Build the marker at runtime so no credential-like literal appears.
        marker_text = "".join(["session", "-", "marker", "-", "42"]) * 3
        cred = os.path.join(sess, "prefs.json")
        with open(cred, "w") as f:
            f.write(marker_text)
        text = f"my token is {marker_text} end"
        self.assertIn(marker_text, text)
        redacted = sec.redact_sensitive_text(text, session_dir=sess)
        self.assertNotIn(marker_text, redacted)
        self.assertIn("[REDACTED]", redacted)

    async def test_new_clears_epoch_boundary(self):
        from wechatbridge.postrun import TurnRecord, current_turn
        rec = TurnRecord()
        # Reset in a finally inside this task: on Python 3.10,
        # IsolatedAsyncioTestCase runs addCleanup callbacks in a
        # different Context, so resetting this token there raises
        # ValueError ("was created in a different Context").
        tok = current_turn.set(rec)
        try:
            with mock.patch.object(self.mm, "_get_backend", return_value="agy"), \
                 mock.patch.object(self.mm, "_run_llm_with_guard", new=AsyncMock()):
                await self.sm._handle_slash(self._client(), "/new", "c")
            self.assertTrue(rec.epoch_boundary)
        finally:
            current_turn.reset(tok)

    async def test_dual_instance_isolation(self):
        from wechatbridge.prompting import PromptContext
        self.ms.reset_epoch_floor()
        db_a = os.path.join(self.td.name, "a.db")
        db_b = os.path.join(self.td.name, "b.db")
        self.ms.init_db(db_a)
        self.ms.init_db(db_b)
        ca = self.ms.get_connection(db_a)
        cb = self.ms.get_connection(db_b)
        ca.execute("INSERT INTO turns(ts,epoch,user_text,reply_text) VALUES(?,?,?,?)",
                   (time.time(), 1, "实例甲专属上海天气内容", "回复",))
        cb.execute("INSERT INTO turns(ts,epoch,user_text,reply_text) VALUES(?,?,?,?)",
                   (time.time(), 1, "实例乙专属北京烤鸭内容", "回复",))
        for c in (ca, cb):
            c.execute("UPDATE meta SET v='2' WHERE k='epoch'")
        # No manual close_all_memory_connections(): removal of _tls.current_db
        # must make each get_connection(None) resolve the CURRENT patched
        # instance path live (the old stickiness bug masked by these calls).
        with mock.patch.object(self.ms, "db_path_for_instance", lambda instance=None: db_a):
            blk = self.rec.memory_context_provider(PromptContext(user_text="上海天气内容"))
        self.assertIsNotNone(blk)
        self.assertIn("上海天气", blk.text)
        self.assertNotIn("北京烤鸭", blk.text)
        with mock.patch.object(self.ms, "db_path_for_instance", lambda instance=None: db_b):
            blk = self.rec.memory_context_provider(PromptContext(user_text="北京烤鸭内容"))
        self.assertIsNotNone(blk)
        self.assertIn("北京烤鸭", blk.text)
        self.assertNotIn("上海天气", blk.text)

    async def test_e2e_fake_agy_full_chain(self):
        """Real process_message: ingest -> /new -> auto recall injected."""
        from wechatbridge.postrun import start_background_worker, shutdown_background
        from wechatbridge.result import RunResult, RunStatus
        self.ms.reset_epoch_floor()
        self.mem._hooks_registered = False
        self.mem.setup_memory()
        start_background_worker(maxsize=32)
        self.addCleanup(self.mem.teardown_memory)
        prompts = []

        async def _llm(prompt):
            prompts.append(prompt)
            return RunResult(text="答复", status=RunStatus.OK, backend="agy")

        def _msg(text):
            return {"from_user_id": "u", "context_token": "c",
                    "item_list": [{"type": 1, "text_item": {"text": text}}]}

        peripheral = [
            mock.patch.object(self.mm, "flush_pending_replies", new=AsyncMock()),
            mock.patch.object(self.mm, "maybe_notify_admin", new=AsyncMock()),
            mock.patch.object(self.mm, "send_to_user", new=AsyncMock(return_value=SendResult.OK)),
            mock.patch.object(self.mm, "send_artifacts_back", new=AsyncMock()),
            mock.patch.object(self.mm, "load_prefs", return_value={}),
            mock.patch.object(self.mm.config, "confirm_keywords", []),
        ]
        for p in peripheral:
            p.start()
            self.addCleanup(p.stop)
        # gate_and_run and _run_llm_with_guard are REAL so recall is assembled
        # on the real path; only the CLI backend (_run_llm) is faked.
        # Bounded polling instead of a fixed sleep: wait until the ingest job
        # for each turn has actually landed before advancing the sequence.
        async def _wait_until(predicate, what):
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                if predicate():
                    return
                await asyncio.sleep(0.01)
            self.fail(f"timed out waiting for {what}")

        conn = self.ms.get_connection()
        with mock.patch.object(self.mm, "_get_backend", return_value="agy"), \
             mock.patch.object(self.mm, "_run_llm", new=AsyncMock(side_effect=_llm)):
            await self.mm.process_message(self._client(), _msg("上海天气怎么样今天"))
            await _wait_until(
                lambda: conn.execute("SELECT COUNT(*) FROM turns").fetchone()[0] >= 1,
                "first ingest")
            await self.mm.process_message(self._client(), _msg("/new"))
            # /new bumps the floor synchronously; its persist job is async.
            # Poll until the persisted epoch lands before the next turn.
            await _wait_until(lambda: self.ms.get_epoch(conn) >= 2,
                              "epoch persist after /new")
            await self.mm.process_message(self._client(), _msg("上海天气怎么样"))
            await _wait_until(
                lambda: conn.execute("SELECT COUNT(*) FROM turns").fetchone()[0] >= 2,
                "second ingest")
        self.assertTrue(any("可能相关的历史" in p for p in prompts),
                        f"no recall injected: {prompts}")
        await shutdown_background(timeout=0.5)


class TestV118DeployBackupScripts(unittest.TestCase):
    """v1.18.0 backup script hardening (reviewer #5/#9, oracle S3/O1)."""

    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        self.script = os.path.join(repo, "deploy", "hive-pull-memory-backup.sh")
        self.snapshot_py = os.path.join(repo, "deploy", "memory-snapshot.py")

    def test_verify_restore_corrupt_db_returns_nonzero(self):
        """Oracle S3: verify_snapshot must propagate a corrupted db failure
        (the old `rc=$?` overwrite made it always return 0)."""
        # Source only the verify_snapshot function from the script.
        src = read_text(self.script)
        start = src.index("verify_snapshot() {")
        end = src.index("\nname_re=", start)
        fn_src = src[start:end]
        corrupt = os.path.join(self.td.name, "corrupt.db.snapshot")
        with open(corrupt, "wb") as f:
            f.write(b"not a sqlite database" + b"\x00" * 32)
        probe = (
            fn_src + "\n"
            + "verify_snapshot \"$1\"\n"
        )
        proc = subprocess.run(["bash", "-c", probe, "bash", corrupt],
                              capture_output=True, text=True)
        self.assertNotEqual(proc.returncode, 0,
                            "corrupted snapshot must fail the restore drill")

    def test_verify_restore_healthy_db_returns_zero(self):
        src = read_text(self.script)
        start = src.index("verify_snapshot() {")
        end = src.index("\nname_re=", start)
        fn_src = src[start:end]
        db = os.path.join(self.td.name, "ok.db.snapshot")
        conn = sqlite3.connect(db)
        conn.execute("CREATE TABLE turns(id INTEGER PRIMARY KEY, user_text TEXT)")
        conn.commit()
        conn.close()
        probe = fn_src + "\nverify_snapshot \"$1\"\n"
        proc = subprocess.run(["bash", "-c", probe, "bash", db],
                              capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("restore drill ok", proc.stdout)

    def test_snapshot_script_rejects_bad_instance(self):
        """Reviewer #2: traversal (..) and leading-dash option injection must
        both be rejected by the tightened --instance whitelist."""
        for bad in ("../evil", "..", "-bad"):
            with self.subTest(instance=bad):
                proc = subprocess.run(
                    ["python3", self.snapshot_py, f"--instance={bad}"],
                    capture_output=True, text=True,
                )
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn("invalid --instance", proc.stderr)

    def _run_pull_with_stubs(self, hosts, env_extra=None):
        """Run the real pull script with stub ssh/rsync that log every argv.

        Returns (returncode, combined stub log). WECHATBRIDGE_DATA_ROOT is
        always removed so the NO-data-root (relative remote path) branch is
        exercised exactly as it runs on the hive host.
        """
        bin_dir = os.path.join(self.td.name, "stubbin")
        os.makedirs(bin_dir, exist_ok=True)
        log = os.path.join(self.td.name, "stub_calls.log")
        # Fresh log per invocation so case B can assert ZERO stub calls.
        with open(log, "w", encoding="utf-8"):
            pass
        for name in ("ssh", "rsync"):
            stub = os.path.join(bin_dir, name)
            with open(stub, "w", encoding="utf-8") as f:
                f.write(
                    "#!/usr/bin/env bash\n"
                    f"printf '%s\\n' \"$0 $*\" >> {log!r}\n"
                    "exit 0\n"
                )
            os.chmod(stub, 0o700)
        env = os.environ.copy()
        env.pop("WECHATBRIDGE_DATA_ROOT", None)
        # Never let the pull script touch the host /backup/wechatbridge: the
        # stub rsync always fails, but the script still mkdir -p's the dated
        # dest before it does. On a non-root GitHub Actions runner that path
        # is not writable (Permission denied). Point BACKUP_ROOT inside the
        # temp dir so every write is isolated. Do this BEFORE env_extra so a
        # caller can still override for a dedicated backup-root test.
        env["WECHATBRIDGE_BACKUP_ROOT"] = os.path.join(self.td.name, "backup")
        env["PATH"] = bin_dir + os.pathsep + env.get("PATH", "")
        env.update(env_extra or {})
        proc = subprocess.run(
            ["bash", self.script, hosts],
            capture_output=True, text=True, env=env,
        )
        with open(log, encoding="utf-8") as f:
            calls = f.read()
        return proc, calls

    def test_default_remote_dir_is_relative_and_no_literal_home(self):
        """Reviewer #1/#2: with WECHATBRIDGE_DATA_ROOT unset, the real pull
        script must ssh with the -- host separator and rsync a RELATIVE
        .local/share/wechatbridge/<inst>/memory path (no literal $HOME), and
        must reject malformed host:instance targets WITHOUT calling either
        stub (no accidental remote command / transfer)."""
        # Case A: valid target -> script exits 0, ssh uses `-- tokyo <cmd>`,
        # rsync targets the relative memory.db.snapshot with no literal $HOME.
        proc, calls = self._run_pull_with_stubs("tokyo:default")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        ssh_calls = [ln for ln in calls.splitlines() if ln.startswith("/") and "ssh " in ln]
        self.assertTrue(ssh_calls, calls)
        self.assertIn("-- tokyo", ssh_calls[0])
        self.assertIn("memory-snapshot.py --instance default", ssh_calls[0])
        rsync_calls = [ln for ln in calls.splitlines() if "rsync " in ln]
        self.assertTrue(rsync_calls, calls)
        self.assertIn(
            "tokyo:.local/share/wechatbridge/default/memory/memory.db.snapshot",
            rsync_calls[0],
        )
        self.assertNotIn("$HOME", calls)

        # Case B: every malformed target is rejected before any ssh/rsync.
        for bad in ("tokyo:..", "-bad:default", "tokyo:-bad", "tokyo:."):
            with self.subTest(bad=bad):
                bad_proc, bad_calls = self._run_pull_with_stubs(bad)
                self.assertNotEqual(bad_proc.returncode, 0)
                self.assertEqual(bad_calls, "")

    def test_default_snapshot_script_and_backup_root_are_non_root_friendly(self):
        fake_home = os.path.join(self.td.name, "userhome")
        os.makedirs(fake_home, exist_ok=True)
        bin_dir = os.path.join(self.td.name, "stubbin2")
        os.makedirs(bin_dir, exist_ok=True)
        log = os.path.join(self.td.name, "stub2.log")
        for name in ("ssh", "rsync"):
            p = os.path.join(bin_dir, name)
            with open(p, "w", encoding="utf-8") as f:
                f.write(f"#!/usr/bin/env bash\nprintf '%s\\n' \"$0 $*\" >> {log!r}\nexit 0\n")
            os.chmod(p, 0o700)
        env = os.environ.copy()
        for k in ("WECHATBRIDGE_DATA_ROOT", "WECHATBRIDGE_SNAPSHOT_SCRIPT", "WECHATBRIDGE_BACKUP_ROOT"):
            env.pop(k, None)
        env["HOME"] = fake_home
        env["PATH"] = bin_dir + os.pathsep + env.get("PATH", "")
        proc = subprocess.run(["bash", self.script, "tokyo:default"], capture_output=True, text=True, env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        calls = read_text(log)
        self.assertIn("python3 deploy/memory-snapshot.py --instance default", calls)
        self.assertNotIn("/opt/wechatbridge", calls)
        self.assertTrue(os.path.islink(os.path.join(fake_home, "wechatbridge-backups", "tokyo-default", "latest")))


def read_text(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


# ---------------------------------------------------------------------------
# v1.18.1 recall-fix acceptance cases (§2; table shared with v1.19 vector recall)
# ---------------------------------------------------------------------------
RECALL_EVAL_CASES = [
    {"case_id": 1, "category": "must_hit",
     "query": "路由器配置又出问题了",
     "history_user": "帮我看看这个路由器配置有没有问题，wan口拨号失败",
     "history_reply": "wan口拨号失败通常是账号或线路问题",
     "expect_v118": True, "expect_v119": True},
    {"case_id": 2, "category": "must_hit",
     "query": "我上次问的路由器配置怎么弄",
     "history_user": "帮我看看这个路由器配置有没有问题，wan口拨号失败",
     "history_reply": " wan口拨号失败通常是账号或线路问题",
     "expect_v118": True, "expect_v119": True},
    {"case_id": 3, "category": "must_hit",
     "query": "那个xray的reality配置",
     "history_user": "xray reality 配置一直握手失败怎么办",
     "history_reply": "检查 shortId 和 serverName",
     "expect_v118": True, "expect_v119": True},
    {"case_id": 5, "category": "must_miss",
     "query": "帮我写个配置文件",
     "history_user": "帮我看看这个路由器配置有没有问题",
     "history_reply": "请提供错误信息",
     "expect_v118": False, "expect_v119": False},
    {"case_id": 6, "category": "must_miss",
     "query": "我上次问的问题你还记得吗",
     "history_user": "帮我看看这个路由器配置有没有问题",
     "history_reply": "请提供错误信息",
     "expect_v118": False, "expect_v119": False},
    {"case_id": 8, "category": "semantic_v119",
     "query": "血压药什么时候吃",
     "history_user": "医生说降压药早上饭后吃，每天一次",
     "history_reply": "遵医嘱",
     "expect_v118": False, "expect_v119": True},
    {"case_id": 9, "category": "semantic_v119",
     "query": "上周说的那家餐厅叫什么",
     "history_user": "推荐你去静安寺那家本帮菜餐厅，叫老吉士",
     "history_reply": "记得提前订位",
     "expect_v118": False, "expect_v119": True},
]


class TestV1181RecallFixes(unittest.IsolatedAsyncioTestCase):
    """v1.18.1: recent-window exclusion + overlapping-CJK recall (§2 cases)."""

    def setUp(self):
        from wechatbridge import memory as mem, memory_recall as rec
        from wechatbridge import memory_store as ms, postrun, prompting
        self.mem, self.rec, self.ms = mem, rec, ms
        self.postrun, self.prompting = postrun, prompting
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.db = os.path.join(self.td.name, "memory.db")
        ms.close_all_memory_connections()
        self.addCleanup(ms.close_all_memory_connections)
        ms.init_db(self.db)
        ms.get_connection(self.db)
        prompting.clear_context_providers()
        postrun.clear_post_run_hooks()
        self.addCleanup(prompting.clear_context_providers)
        self.addCleanup(postrun.clear_post_run_hooks)
        self.addCleanup(lambda: setattr(mem, "_hooks_registered", False))
        self.patchers = [
            mock.patch.object(ms, "memory_dir", lambda instance=None: self.td.name),
            mock.patch.object(ms, "db_path_for_instance", lambda instance=None: self.db),
            mock.patch.object(rec.config, "memory_enabled", True),
            mock.patch.object(mem.config, "memory_enabled", True),
            # Pin the v1.18.1 scoring path even on a production .env that sets
            # gemini (oracle #1): these fixtures assert byte-exact v1.18.1
            # scores, so vector mode must never leak in.
            mock.patch.object(rec.config, "embed_provider", "none"),
            mock.patch.object(rec.config, "recall_rerank_enabled", False),
        ]
        for p in self.patchers:
            p.start()
            self.addCleanup(p.stop)
        self.ms.reset_epoch_floor()

    def _conn(self):
        return self.ms.get_connection()

    def _clear(self):
        self._conn().execute("DELETE FROM turns")

    def _insert(self, user_text, reply_text="", epoch=1, ts=None):
        cur = self._conn().execute(
            "INSERT INTO turns(ts,epoch,user_text,reply_text) VALUES(?,?,?,?)",
            (ts if ts is not None else time.time(), epoch, user_text, reply_text),
        )
        return cur.lastrowid

    def _fill_recent(self, n, epoch=1, base_ts=None):
        base = base_ts if base_ts is not None else time.time() - 30
        for i in range(n):
            # Strictly decreasing but all newer than the 2h/365d test history.
            self._insert(f"无关话题{i}今天吃点什么", "回复", epoch=epoch,
                         ts=base - i * 0.001)

    def _recall(self, query, fts=True):
        from wechatbridge.prompting import PromptContext
        with mock.patch.object(self.ms, "fts_trigram_available", lambda: fts):
            blk = self.rec.memory_context_provider(
                PromptContext(user_text=query, backend="agy"))
        return blk, self.rec.get_last_recall()

    def _diag(self, snap):
        return snap["candidates"][0] if snap["candidates"] else {}

    def test_table_driven_chinese_recall_cases(self):
        """§2 cases 1/2/3 (hit) + 5/6 (miss), FTS5 and LIKE fallback."""
        measured = {}
        for fts in (True, False):
            mode = "fts5+trigram" if fts else "like"
            for case in RECALL_EVAL_CASES:
                if case["category"] not in ("must_hit", "must_miss"):
                    continue
                with self.subTest(mode=mode, case_id=case["case_id"]):
                    self._clear()
                    self._insert(case["history_user"], case["history_reply"],
                                 epoch=1, ts=time.time() - 7200)
                    self._fill_recent(10)
                    blk, snap = self._recall(case["query"], fts=fts)
                    diag = self._diag(snap)
                    measured[(mode, case["case_id"])] = (
                        diag.get("covered_chars"), diag.get("coverage_ratio"),
                        diag.get("final_score"), diag.get("admitted"),
                        diag.get("reject_reason"), snap["reason"],
                    )
                    self.assertEqual(blk is not None, case["expect_v118"],
                                     f"mode={mode} case={case} snap={snap}")
                    if case["expect_v118"]:
                        self.assertIn("路由器配置" if case["case_id"] in (1, 2)
                                      else "reality", blk.text)
                        self.assertTrue(diag["admitted"])
                        self.assertGreaterEqual(diag["covered_chars"], 4)
                        self.assertGreaterEqual(diag["coverage_ratio"], 0.34)
        # Pin the exact calibrated values (from the real provider, not copies).
        self.assertEqual(measured[("fts5+trigram", 1)], (5, 0.5, 0.594, True, "", ""))
        self.assertEqual(measured[("fts5+trigram", 2)], (5, 0.625, 0.662, True, "", ""))
        self.assertEqual(measured[("fts5+trigram", 3)], (11, 0.786, 0.882, True, "", ""))
        self.assertEqual(measured[("like", 1)][:2], (5, 0.5))
        self.assertEqual(measured[("like", 3)][:2], (11, 0.786))

    def test_recall_semantic_v119_known_limits(self):
        """§2 cases 8/9: documented v1.19 gaps; v1.18 must NOT inject."""
        for case in RECALL_EVAL_CASES:
            if case["category"] != "semantic_v119":
                continue
            with self.subTest(case_id=case["case_id"]):
                self._clear()
                self._insert(case["history_user"], case["history_reply"],
                             epoch=1, ts=time.time() - 7200)
                self._fill_recent(10)
                blk, snap = self._recall(case["query"])
                self.assertIsNone(blk)
                self.assertTrue(case["expect_v119"])  # target for v1.19

    def test_same_image_rescaled_jpeg_recalled_in_epoch1_and_recent_excluded(self):
        """§2 case 4: same image (rescaled JPEG) recalled in epoch 1, and the
        same turn is excluded when it is inside the recent window."""
        from PIL import Image, ImageDraw
        from wechatbridge.media import MediaItem
        img = Image.new("RGB", (120, 90), (30, 60, 200))
        d = ImageDraw.Draw(img)
        d.rectangle([10, 10, 100, 70], outline=(255, 255, 0), width=4)
        src = os.path.join(self.td.name, "orig.png")
        img.save(src)
        sha = self.ms.sha256_file(src)
        small = os.path.join(self.td.name, "rescaled.jpg")
        img.resize((40, 30), Image.BILINEAR).save(small, "JPEG", quality=85)
        media_root = os.path.join(self.td.name, "media")
        rel = self.ms.archive_media(src, media_root, sha)
        conn = self._conn()
        tid = self._insert("看这张图片", "图片回复", epoch=1, ts=time.time() - 7200)
        conn.execute(
            "INSERT INTO media(sha256,kind,dhash,rel_path,size,first_seen,last_used) "
            "VALUES(?,?,?,?,?,?,?)",
            (sha, "image", self.ms.compute_image_dhash(src), rel,
             os.path.getsize(src), time.time(), time.time()),
        )
        conn.execute("INSERT INTO turn_media(turn_id,sha256,ord) VALUES(?,?,0)", (tid, sha))
        self._fill_recent(10)
        inbound = MediaItem(kind="image", local_path=small)
        from wechatbridge.prompting import PromptContext
        blk = self.rec.memory_context_provider(
            PromptContext(user_text="", backend="agy", media_items=(inbound,)))
        self.assertIsNotNone(blk)
        self.assertIn("recall/", blk.text)
        self.assertNotIn(self.td.name, blk.text)
        # Move the matching turn into the recent window: must be excluded.
        conn.execute("UPDATE turns SET ts=? WHERE id=?", (time.time() - 60, tid))
        conn.execute("UPDATE turns SET ts=? WHERE id>?", (time.time() - 7200, tid))
        blk2, snap2 = self.rec.memory_context_provider(
            PromptContext(user_text="", backend="agy", media_items=(inbound,))), self.rec.get_last_recall()
        self.assertIsNone(blk2)
        self.assertEqual(snap2["reason"], "excluded_recent")

    def test_recent_window_exclusion_turns_or_minutes_and_recall_last_diagnostics(self):
        """§2 case 7: turns-bound OR minutes-bound exclusion; /recall last
        diagnostics; /recall status window display; below_coverage candidate."""
        from wechatbridge.prompting import PromptContext
        q = "路由器配置又出问题了"
        hist = "帮我看看这个路由器配置有没有问题，wan口拨号失败"
        # 7a: 2h old but within the last 10 current-epoch turns -> excluded.
        self._clear()
        self._insert(hist, "回复", epoch=1, ts=time.time() - 7200)
        self._fill_recent(9)  # history is the 10th -> INSIDE the last 10 turns
        blk, snap = self._recall(q)
        self.assertIsNone(blk)
        self.assertEqual(snap["reason"], "excluded_recent")
        diag = self._diag(snap)
        self.assertEqual(diag["covered_chars"], 5)
        self.assertEqual(diag["coverage_ratio"], 0.5)
        self.assertFalse(diag["admitted"])
        self.assertEqual(diag["reject_reason"], "excluded_recent")
        from wechatbridge.slash_meta import _fmt_last_recall, _fmt_recall_status
        card = _fmt_last_recall(snap)
        self.assertIn("覆盖 5字(50%)", card)
        self.assertIn("拒绝(excluded_recent)", card)
        # 7b: 10 min old but outside the last 10 turns -> excluded by minutes.
        self._clear()
        self._insert(hist, "回复", epoch=1, ts=time.time() - 600)
        self._fill_recent(11)
        blk, snap = self._recall(q)
        self.assertIsNone(blk)
        self.assertEqual(snap["reason"], "excluded_recent")
        self.assertEqual(self._diag(snap)["reject_reason"], "excluded_recent")
        # below_coverage: only a single 3-char trigram matches (3 chars < 4).
        self._clear()
        self._insert("路由器坏了", "回复", epoch=1, ts=time.time() - 7200)
        self._fill_recent(10)
        blk, snap = self._recall("路由器")
        self.assertIsNone(blk)
        self.assertEqual(snap["reason"], "below_coverage")
        self.assertEqual(self._diag(snap)["reject_reason"], "below_coverage")
        status_card = _fmt_recall_status(self.mem.recall_status())
        self.assertIn("最近 10 轮 / 30 分钟", status_card)

    def test_time_decay_orders_only_never_blocks_old_admission(self):
        """§1.3: 365-day-old exact match still admitted; recency only orders."""
        q = "路由器配置又出问题了"
        hist = "帮我看看这个路由器配置有没有问题，wan口拨号失败"
        self._clear()
        old = time.time() - 365 * 86400
        self._insert(hist, "回复", epoch=1, ts=old)
        self._fill_recent(10)
        blk, snap = self._recall(q)
        self.assertIsNotNone(blk)
        diag = self._diag(snap)
        self.assertEqual(diag["covered_chars"], 5)
        self.assertEqual(diag["coverage_ratio"], 0.5)
        self.assertGreaterEqual(diag["final_score"], 0.5 * 0.7)
        old_score = diag["final_score"]
        # Same query, same text 3 days ago: strictly higher ordering score.
        self._clear()
        self._insert(hist, "回复", epoch=1, ts=time.time() - 3 * 86400)
        self._fill_recent(10)
        _, snap2 = self._recall(q)
        self.assertGreater(self._diag(snap2)["final_score"], old_score)
        # High-relevance 365d old and low-relevance 3d old are BOTH admitted;
        # decay only orders them (newer low-coverage outranks older high one).
        self._clear()
        old_id = self._insert(hist, "回复", epoch=1, ts=old)
        recent_id = self._insert(
            "路由器配不错", "回复", epoch=1, ts=time.time() - 3 * 86400)
        self._fill_recent(10)
        blk3, snap3 = self._recall(q)
        self.assertIsNotNone(blk3)
        admitted = [c["id"] for c in snap3["candidates"] if c["admitted"]]
        self.assertEqual(len(admitted), 2, snap3)
        self.assertEqual(admitted, [recent_id, old_id])

    def test_is_diag_recent_hit_does_not_poison_older_qualified_history(self):
        """Reviewer #1 / oracle S1: a same-topic turn >M old but inside the
        last K turns must not poison a genuinely qualified older turn."""
        q = "路由器配置又出问题了"
        hist = "帮我看看这个路由器配置有没有问题，wan口拨号失败"
        self._clear()
        now = time.time()
        old_id = self._insert(hist, "回复", epoch=1, ts=now - 100000)
        near_id = self._insert("路由器配置话题0", "回复", epoch=1, ts=now - 7200)
        # 9 newer fillers -> the near turn is the 10th (inside K=10), the old
        # turn is 11th (outside K) and older than M=30 min.
        self._fill_recent(9, base_ts=now - 30)
        # LIKE path orders by ts DESC, so the near (excluded) row is seen
        # BEFORE the old (qualified) row — the exact poisoning order.
        blk, snap = self._recall(q, fts=False)
        self.assertIsNotNone(blk, snap)
        admitted = {c["id"] for c in snap["candidates"] if c["admitted"]}
        self.assertIn(old_id, admitted, snap)
        self.assertNotIn(near_id, admitted, snap)

    def test_k_bound_pushdown_prevents_limit32_starvation_and_both_off(self):
        """Oracle M1 / reviewer #2: K bound pushed into scalar SQL so recent
        in-window hits cannot starve old history under LIMIT 32; K=0,M=0 off."""
        from wechatbridge.prompting import PromptContext
        self._clear()
        now = time.time()
        for i in range(50):
            self._insert("路由器配置", "回复", epoch=1, ts=now - 1000 + i)
        old_ids = [
            self._insert(f"路由器配置话题{i}", "回复", epoch=1,
                         ts=now - 100000 - i)
            for i in range(10)
        ]
        with mock.patch.object(self.rec.config, "recall_exclude_recent_turns", 50), \
             mock.patch.object(self.rec.config, "recall_exclude_recent_minutes", 0), \
             mock.patch.object(self.ms, "fts_trigram_available", lambda: True):
            blk = self.rec.memory_context_provider(
                PromptContext(user_text="路由器配置", backend="agy"))
            snap = self.rec.get_last_recall()
        self.assertIsNotNone(blk, snap)
        admitted = {c["id"] for c in snap["candidates"] if c["admitted"]}
        self.assertTrue(set(old_ids) & admitted, snap)  # old history not starved
        self.assertFalse(set(range(1, 51)) & admitted, snap)  # recent all excluded
        # K=0, M=0: no exclusion window at all -> every history qualified.
        self._clear()
        oid = self._insert("路由器配置", "回复", epoch=1, ts=now - 86400)
        win = self.rec._build_window(self._conn(), 1, 0, 0, now)
        self.assertEqual(win["qualified"], "")
        self.assertEqual(win["excluded"], "")
        with mock.patch.object(self.rec.config, "recall_exclude_recent_turns", 0), \
             mock.patch.object(self.rec.config, "recall_exclude_recent_minutes", 0):
            _, snap2 = self._recall("路由器配置", fts=True)
        self.assertIn(oid, {c["id"] for c in snap2["candidates"] if c["admitted"]})

    def test_analyze_query_tier_cap_no_zero_division(self):
        """Oracle M2: 24 tier-4 ASCII terms fill the cap; a later non-empty
        lower tier must not divide by remaining=0."""
        q = " ".join(f"aa{i:02d}bb" for i in range(24)) + " 路由器配置"
        eff, terms, spans = self.rec._analyze_query(q)
        self.assertLessEqual(len(terms), 24)
        # The provider path must isolate cleanly (never error:ZeroDivisionError).
        self._clear()
        self._insert("路由器配置", "回复", epoch=1, ts=time.time() - 7200)
        self._fill_recent(10)
        _, snap = self._recall(q, fts=True)
        self.assertNotIn("error", snap["reason"], snap)

    def test_rejected_image_does_not_lift_admitted_text_score(self):
        """Reviewer #3: a rejected image (below threshold, high img_base)
        merged onto an admitted text hit must not inflate its ordering score."""
        from wechatbridge.prompting import PromptContext
        from wechatbridge.media import MediaItem
        from PIL import Image
        img = Image.new("RGB", (32, 32), (200, 30, 40))
        src = os.path.join(self.td.name, "img.png")
        img.save(src)
        conn = self._conn()
        now = time.time()
        tid = self._insert("路由器配置", "回复", epoch=1, ts=now - 7200)
        conn.execute(
            "INSERT INTO media(sha256,kind,dhash,rel_path,size,first_seen,last_used) "
            "VALUES(?,?,?,?,?,?,?)",
            ("imgsha", "image", "0" * 16, "", 1, now, now),
        )
        conn.execute("INSERT INTO turn_media(turn_id,sha256,ord) VALUES(?,?,0)", (tid, "imgsha"))
        self._fill_recent(10)
        inbound = MediaItem(kind="image", local_path=src, sha256="different")
        q = "路由器配置"
        # hamming_cap=0 forces dist=1 to be REJECTED (below_threshold) while
        # img_base=0.9844 stays far above the admitted text score (~0.87).
        # On the buggy code max() lifts the text score to 0.9844.
        with mock.patch.object(self.rec.config, "recall_image_hamming", 0), \
             mock.patch.object(self.ms, "hamming_hex", lambda a, b: 1), \
             mock.patch.object(self.ms, "fts_trigram_available", lambda: True):
            _, snap1 = self._recall(q, fts=True)
            base_score = next(
                c["final_score"] for c in snap1["candidates"] if c["id"] == tid)
            self.rec.memory_context_provider(
                PromptContext(user_text=q, backend="agy", media_items=[inbound]))
            snap2 = self.rec.get_last_recall()
        merged = next(c["final_score"] for c in snap2["candidates"] if c["id"] == tid)
        self.assertEqual(merged, base_score)
        self.assertTrue(all(c["final_score"] < 0.95 for c in snap2["candidates"]))
        # Symmetric branch (D1): a rejected text (below_coverage) merged onto
        # an admitted image (dist=hamming_cap) must not lift the image score.
        self._clear()
        conn.execute("DELETE FROM turn_media")
        conn.execute("DELETE FROM media")
        tid2 = self._insert("路由器配置", "回复", epoch=1, ts=now - 7200)
        conn.execute(
            "INSERT INTO media(sha256,kind,dhash,rel_path,size,first_seen,last_used) "
            "VALUES(?,?,?,?,?,?,?)",
            ("imgsha", "image", "f" * 16, "", 1, now, now),
        )
        conn.execute("INSERT INTO turn_media(turn_id,sha256,ord) VALUES(?,?,0)", (tid2, "imgsha"))
        self._fill_recent(10)
        q_low = "路由器配置"
        # Raise min coverage so the text hit is REJECTED (below_coverage) at a
        # high score (0.869), while the image is ADMITTED at dist=20 (0.687).
        with mock.patch.object(self.ms, "fts_trigram_available", lambda: True), \
             mock.patch.object(self.rec, "_MIN_COVERAGE_RATIO", 1.5):
            self.rec.memory_context_provider(
                PromptContext(user_text=q_low, backend="agy"))
            snap_t = self.rec.get_last_recall()
        text_row = next(c for c in snap_t["candidates"] if c["id"] == tid2)
        self.assertFalse(text_row["admitted"])
        self.assertEqual(text_row["reject_reason"], "below_coverage")
        with mock.patch.object(self.rec.config, "recall_image_hamming", 20), \
             mock.patch.object(self.ms, "hamming_hex", lambda a, b: 20), \
             mock.patch.object(self.ms, "fts_trigram_available", lambda: True), \
             mock.patch.object(self.rec, "_MIN_COVERAGE_RATIO", 1.5):
            self.rec.memory_context_provider(
                PromptContext(user_text=q_low, backend="agy", media_items=[inbound]))
            snap_i = self.rec.get_last_recall()
        img_row = next(c for c in snap_i["candidates"] if c["id"] == tid2)
        # D1: the rejected text's higher score must NOT lift the admitted
        # image. Before the fix the pre-overwrite state was lost, so max()
        # wrongly raised the image to the text's 0.869.
        self.assertTrue(img_row["admitted"], snap_i)
        self.assertEqual(img_row["final_score"], 0.687, snap_i)
        self.assertLess(img_row["final_score"], text_row["final_score"])

    def test_max_items_and_tail_deadline_diagnostics_consistent(self):
        """Reviewer #4 / oracle S2: reason=max_items at the top level, and a
        deadline that expires after formatting marks all candidates deadline."""
        from wechatbridge.prompting import PromptContext
        self._clear()
        self._insert("路由器配置", "回复", epoch=1, ts=time.time() - 7200)
        self._fill_recent(10)
        with mock.patch.object(self.rec.config, "recall_max_items", 0):
            blk, snap = self._recall("路由器配置", fts=True)
        self.assertIsNone(blk)
        self.assertEqual(snap["reason"], "max_items")
        # Recent same-topic distractor must not steal the top-level reason:
        # max_items (later stage) outranks excluded_recent (D2).
        self._clear()
        self._insert("路由器配置又出问题了", "回复", epoch=1, ts=time.time() - 60)
        self._insert("路由器配置", "回复", epoch=1, ts=time.time() - 7200)
        self._fill_recent(10)  # pushes the old hit out of the recent window
        with mock.patch.object(self.rec.config, "recall_max_items", 0), \
             mock.patch.object(self.ms, "fts_trigram_available", lambda: True):
            blk_n, snap_n = self._recall("路由器配置", fts=True)
        self.assertIsNone(blk_n)
        self.assertEqual(snap_n["reason"], "max_items", snap_n)
        self.assertIn("excluded_recent",
                      {c["reject_reason"] for c in snap_n["candidates"]})
        # Deadline expiring right after _format_block -> candidates marked.
        self._clear()
        self._insert("路由器配置", "回复", epoch=1, ts=time.time() - 7200)
        self._fill_recent(10)
        orig_format = self.rec._format_block

        def expire_on_format(cands, deadline):
            result = orig_format(cands, deadline)
            deadline.end = 0.0
            return result

        with mock.patch.object(self.rec, "_format_block", side_effect=expire_on_format), \
             mock.patch.object(self.ms, "fts_trigram_available", lambda: True):
            blk2 = self.rec.memory_context_provider(
                PromptContext(user_text="路由器配置", backend="agy"))
            snap2 = self.rec.get_last_recall()
        self.assertIsNone(blk2)
        self.assertEqual(snap2["reason"], "deadline")
        self.assertTrue(snap2["candidates"])
        self.assertTrue(all(not c["admitted"] for c in snap2["candidates"]))
        self.assertTrue(all(c["reject_reason"] == "deadline" for c in snap2["candidates"]))

    def test_exact_sha256_not_starved_by_scan_limit(self):
        """N1: an exact-sha re-send of an old image must be found even when
        more than ``img_limit`` newer linked rows exist. The exact probe is
        independent of the bounded dHash scan (mock the scan limit to 3)."""
        from PIL import Image
        from wechatbridge.media import MediaItem
        from wechatbridge.prompting import PromptContext
        now = time.time()

        def _mkimg(color, name):
            path = os.path.join(self.td.name, name)
            Image.new("RGB", (32, 32), color).save(path)
            return path

        old_img = _mkimg((10, 10, 10), "old.png")
        old_sha = self.ms.sha256_file(old_img)
        conn = self._conn()
        conn.execute(
            "INSERT INTO turns(ts,epoch,user_text,reply_text) VALUES(?,?,?,?)",
            (now - 100000, 1, "旧图", "回复"),
        )
        old_tid = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute(
            "INSERT INTO media(sha256,kind,dhash,rel_path,size,first_seen,last_used) "
            "VALUES(?,?,?,?,?,?,?)",
            (old_sha, "image", self.ms.compute_image_dhash(old_img), "", 1, now, now),
        )
        conn.execute(
            "INSERT INTO turn_media(turn_id,sha256,ord) VALUES(?,?,0)", (old_tid, old_sha))
        for i in range(4):  # 4 newer random images; scan limit is 3
            path = _mkimg((200 + i * 10, 30, 40), f"new{i}.png")
            sha = self.ms.sha256_file(path)
            conn.execute(
                "INSERT INTO turns(ts,epoch,user_text,reply_text) VALUES(?,?,?,?)",
                (now - 100 + i, 1, f"新图{i}", "回复"),
            )
            tid = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
            conn.execute(
                "INSERT INTO media(sha256,kind,dhash,rel_path,size,first_seen,last_used) "
                "VALUES(?,?,?,?,?,?,?)",
                (sha, "image", self.ms.compute_image_dhash(path), "", 1, now, now),
            )
            conn.execute(
                "INSERT INTO turn_media(turn_id,sha256,ord) VALUES(?,?,0)", (tid, sha))
        self._fill_recent(10)
        inbound = MediaItem(kind="image", local_path=old_img, sha256=old_sha)

        class _LimitedConn:
            """Shrink only the dHash scan LIMIT; exact-sha probe untouched."""
            def __init__(self, real):
                self._real = real

            def execute(self, sql, args=()):
                if "LIMIT ?" in sql and "m.dhash != ''" in sql:
                    args = tuple(args[:-1]) + (3,)
                return self._real.execute(sql, args)

            def __getattr__(self, name):
                return getattr(self._real, name)

        limited = _LimitedConn(conn)
        with mock.patch.object(self.ms, "get_connection", lambda *a, **k: limited), \
             mock.patch.object(self.rec.config, "recall_image_hamming", 6):
            blk = self.rec.memory_context_provider(
                PromptContext(user_text="", backend="agy", media_items=[inbound]))
            snap = self.rec.get_last_recall()
        self.assertIsNotNone(blk, snap)
        found = next(
            (c for c in snap["candidates"] if c["id"] == old_tid), None)
        self.assertIsNotNone(found, snap)
        self.assertTrue(found["admitted"], snap)
        self.assertEqual(found["reason"], "同一张图片", snap)

    async def test_e2e_fake_agy_without_new_recalls_after_recent_window(self):
        """§2 case 10a: real process_message + fake agy, NEVER send /new."""
        from wechatbridge import main as mm
        from wechatbridge.postrun import start_background_worker, shutdown_background
        from wechatbridge.result import RunResult, RunStatus
        self.ms.reset_epoch_floor()
        self.mem._hooks_registered = False
        self.mem.setup_memory()
        start_background_worker(maxsize=64)
        self.addCleanup(self.mem.teardown_memory)
        prompts = []

        async def _llm(prompt):
            prompts.append(prompt)
            return RunResult(text="答复", status=RunStatus.OK, backend="agy")

        def _msg(text):
            return {"from_user_id": "u", "context_token": "c",
                    "item_list": [{"type": 1, "text_item": {"text": text}}]}

        peripheral = [
            mock.patch.object(mm, "flush_pending_replies", new=AsyncMock()),
            mock.patch.object(mm, "maybe_notify_admin", new=AsyncMock()),
            mock.patch.object(mm, "send_to_user", new=AsyncMock(return_value=SendResult.OK)),
            mock.patch.object(mm, "send_artifacts_back", new=AsyncMock()),
            mock.patch.object(mm, "load_prefs", return_value={}),
            mock.patch.object(mm.config, "confirm_keywords", []),
        ]
        for p in peripheral:
            p.start()
            self.addCleanup(p.stop)

        conn = self._conn()
        fake_now = {"t": time.time() - 86400}

        async def _wait_until(predicate, what):
            end = time.monotonic() + 3.0
            while time.monotonic() < end:
                if predicate():
                    return
                await asyncio.sleep(0.01)
            self.fail(f"timed out waiting for {what}")

        with mock.patch.object(self.mem, "_now", lambda: fake_now["t"]), \
             mock.patch.object(self.rec, "_now", lambda: fake_now["t"]), \
             mock.patch.object(mm, "_get_backend", return_value="agy"), \
             mock.patch.object(mm, "_run_llm", new=AsyncMock(side_effect=_llm)):
            await mm.process_message(self._client_agy(), _msg(
                "帮我看看这个路由器配置有没有问题，wan口拨号失败"))
            await _wait_until(
                lambda: conn.execute("SELECT COUNT(*) FROM turns").fetchone()[0] >= 1,
                "first ingest")
            fake_now["t"] += 31 * 60  # advance past the 30-minute bound
            for i in range(11):  # 11 unrelated turns -> outside the 10-turn bound
                await mm.process_message(self._client_agy(), _msg(f"无关话题{i}聊点别的"))
            await _wait_until(
                lambda: conn.execute("SELECT COUNT(*) FROM turns").fetchone()[0] >= 12,
                "12 ingests")
            self.assertEqual(self.ms.current_epoch(conn), 1)  # never /new
            await mm.process_message(self._client_agy(), _msg("路由器配置又出问题了"))
        self.assertTrue(any("可能相关的历史" in p and "路由器配置" in p for p in prompts),
                        f"no recall injected into agy prompt: {prompts[-3:]}")
        await shutdown_background(timeout=0.5)

    def _client_agy(self):
        client = MagicMock()
        client.state = MagicMock()
        client.state.baseurl = "https://x"
        client.state.bot_token = "t"
        client._reply_to_user = "u"
        client.send_message = AsyncMock(return_value=True)
        client.download_and_decrypt_media = AsyncMock(return_value=b"")
        return client


class TestV1190MemoryWave1(unittest.IsolatedAsyncioTestCase):
    """v1.19.0 wave 1: embedder / reranker / token budget / vector cache."""

    def setUp(self):
        from wechatbridge import memory_embed as me, memory_store as ms
        from wechatbridge import memory_vector as mv
        self.me, self.ms, self.mv = me, ms, mv
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.addCleanup(me.close_http_clients)
        self.addCleanup(ms.close_all_memory_connections)

    def test_v1181_db_migrates_to_v2_preserving_data_and_index(self):
        """O-11: a real user_version=1 v1.18.1 db upgrades to 2 losslessly."""
        db = os.path.join(self.td.name, "legacy.db")
        raw = sqlite3.connect(db)
        raw.executescript(self.ms._SCHEMA_SQL)
        raw.execute("PRAGMA user_version=1")
        raw.execute(
            "INSERT INTO turns(ts,epoch,user_text,reply_text) VALUES(?,1,?,?)",
            (time.time(), "血压药什么时候吃", "医生说降压药早上饭后吃"),
        )
        raw.execute(
            "INSERT INTO media(sha256,kind,mime,size,rel_path,dhash,first_seen,last_used) "
            "VALUES(?,?,?,?,?,?,?,?)",
            ("a" * 64, "image", "image/jpeg", 100, "aa/" + "a" * 64, "0" * 16, time.time(), time.time()),
        )
        raw.commit()
        raw.close()
        self.ms.close_all_memory_connections()
        conn = self.ms.get_connection(db)
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 2)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM turns").fetchone()[0], 1)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM media").fetchone()[0], 1)
        self.assertIsNotNone(conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='index' "
            "AND name='idx_embeddings_model_dim_type'"
        ).fetchone())
        stats = self.ms.get_stats(conn)
        self.assertEqual(stats["image_media"], 1)

    def test_embedder_request_header_auth_no_url_key(self):
        """Credentials travel ONLY in x-goog-api-key; never in the URL."""
        fake_key = "test-gemini-fixture-0001"
        embedder = self.me.GeminiEmbedder(fake_key, "gemini-embedding-2", 4, "https://example.invalid/v1beta")
        captured = {}

        class FakeResponse:
            status_code = 200

            def raise_for_status(self):
                return None

            def json(self):
                return {"embedding": {"values": [1.0, 0.0, 0.0, 0.0]}}

        class FakeClient:
            def post(self, url, headers=None, json=None, timeout=None):
                captured["url"] = url
                captured["headers"] = headers
                captured["json"] = json
                captured["timeout"] = timeout
                return FakeResponse()

        with mock.patch.object(self.me, "_get_client", return_value=FakeClient()):
            vec = embedder.embed_text(["hello"], timeout_s=0.9)
        self.assertIsNotNone(vec[0])
        self.assertNotIn(fake_key, captured["url"])
        self.assertEqual(captured["headers"]["x-goog-api-key"], fake_key)
        self.assertLessEqual(captured["timeout"], 0.9)

    def test_live_key_redacted_by_security(self):
        fake_key = "test-gemini-fixture-0002"
        with mock.patch.dict(os.environ, {"WECHATBRIDGE_GEMINI_API_KEY": fake_key}):
            out = self.me.security.redact_sensitive_text(f"prefix {fake_key} suffix")
        self.assertNotIn(fake_key, out)
        self.assertIn("[REDACTED]", out)

    def test_daily_budget_warns_once_and_atomic_increment(self):
        db = os.path.join(self.td.name, "budget.db")
        self.ms.init_db(db)
        conn = self.ms.get_connection(db)
        with mock.patch.object(self.me.config, "embed_daily_token_limit", 10):
            self.me._warned_days.clear()
            with self.assertLogs("wechatbridge.memory.embed", level="WARNING") as cm:
                for _ in range(3):
                    self.me.record_token_usage(5, conn=conn)
            self.assertEqual(len(cm.output), 1)
        day, used, _ = self.me._read_daily(conn)
        self.assertEqual(used, 15)

    def test_numpy_and_python_paths_agree_within_1e5(self):
        """Real VectorIndexCache (numpy path) vs python_cosine_top_k agree."""
        db = os.path.join(self.td.name, "vec.db")
        self.ms.init_db(db)
        conn = self.ms.get_connection(db)
        dim = 8
        vec_a = [1.0, 2.0, 0.0, 3.0, 1.5, 0.0, 0.0, 0.0]
        vec_b = [0.0, 1.0, 2.0, 1.0, 0.0, 1.0, 0.0, 0.0]
        query = [1.0, 1.0, 0.5, 1.0, 0.0, 0.0, 0.0, 0.0]
        key = (os.path.abspath(db), "turn", "agreement-model", dim)
        blob_a = self.me.pack_f32(vec_a, dim)
        blob_b = self.me.pack_f32(vec_b, dim)
        conn.execute(
            "INSERT INTO embeddings(owner_type,owner_id,model,dim,vec,created) "
            "VALUES('turn','a',?,?,?,0),('turn','b',?,?,?,0)",
            (key[2], dim, blob_a, key[2], dim, blob_b),
        )
        # Pure-Python path: explicit candidate pool through the REAL functions.
        ids, blobs = self.mv.python_candidates(
            conn, key[2], dim, explicit_ids=["a", "b"], limit=512)
        py_hits = self.mv.python_cosine_top_k(query, ids, blobs, dim, k=2)
        self.assertEqual({oid for oid, _ in py_hits}, {"a", "b"})
        py_scores = dict(py_hits)
        # numpy path: real VectorIndexCache search.
        np = self.mv._get_np()
        if np is not None:
            cache = self.mv.VectorIndexCache()
            np_hits = dict(cache.search_top_k(key, query, k=2, conn=conn))
            self.assertEqual(set(np_hits), set(py_scores))
            for oid in py_scores:
                self.assertLess(abs(np_hits[oid] - py_scores[oid]), 1e-5)
        else:
            # No numpy: exercise the SAME cache through its pure-Python branch
            # (must reflect both loaded rows, proving _pyvecs/size bookkeeping).
            cache = self.mv.VectorIndexCache()
            cache_hits = dict(cache.search_top_k(key, query, k=2, conn=conn))
            self.assertEqual(set(cache_hits), {"a", "b"})
            for oid in py_scores:
                self.assertLess(abs(cache_hits[oid] - py_scores[oid]), 1e-5)

    def test_bounded_load_keeps_newest_rows_and_preload_upserts(self):
        """Falsifier should-fix #2: a bounded cache must keep the NEWEST rows
        (not the oldest prefix), and rows upserted before the first load must
        survive truncation instead of being cut off.
        """
        db = os.path.join(self.td.name, "newest.db")
        self.ms.init_db(db)
        conn = self.ms.get_connection(db)
        dim = 4
        model = "newest-model"
        key = (os.path.abspath(db), "turn", model, dim)

        def seed(oid, vec, created):
            conn.execute(
                "INSERT OR REPLACE INTO embeddings(owner_type,owner_id,model,dim,vec,created) "
                "VALUES('turn',?,?,?,?,?)",
                (oid, model, dim, self.me.pack_f32(vec, dim), created),
            )

        seed("old", [1.0, 0.0, 0.0, 0.0], 1)
        seed("mid", [0.0, 1.0, 0.0, 0.0], 2)
        seed("new", [0.0, 0.0, 1.0, 0.0], 3)
        # (a) newest max_rows=2 rows are kept; the oldest is evicted.
        cache = self.mv.VectorIndexCache(max_rows=2)
        hits = dict(cache.search_top_k(key, [0.0, 0.0, 1.0, 0.0], k=10, conn=conn))
        self.assertIn("new", hits)
        self.assertNotIn("old", hits)
        # (b) an id upserted BEFORE the first search survives truncation.
        cache2 = self.mv.VectorIndexCache(max_rows=2)
        cache2.upsert_embedding(key, "fresh", [0.0, 0.0, 0.0, 1.0])
        hits2 = dict(cache2.search_top_k(key, [0.0, 0.0, 0.0, 1.0], k=10, conn=conn))
        self.assertIn("fresh", hits2, "preloaded upsert must not be truncated away")
        self.assertGreater(hits2["fresh"], 0.99)

    def test_stale_snapshot_does_not_override_concurrent_upsert(self):
        """Falsifier should-fix #3: if the same id is upserted with a newer
        vector while _load_from_db's fetchall is in flight, the preloaded
        upsert must win over the stale DB BLOB.
        """
        db = os.path.join(self.td.name, "race.db")
        self.ms.init_db(db)
        conn = self.ms.get_connection(db)
        dim = 4
        model = "race-model"
        key = (os.path.abspath(db), "turn", model, dim)
        conn.execute(
            "INSERT OR REPLACE INTO embeddings(owner_type,owner_id,model,dim,vec,created) "
            "VALUES('turn','id1',?,?,?,10)",
            (model, dim, self.me.pack_f32([1.0, 0.0, 0.0, 0.0], dim)),
        )
        cache = self.mv.VectorIndexCache(max_rows=64)
        me_mod = self.me

        class CursorProxy:
            def __init__(self, cur, on_fetch):
                self._cur, self._on_fetch = cur, on_fetch

            def fetchall(self):
                rows = self._cur.fetchall()
                self._on_fetch()
                return rows

            def fetchone(self):
                return self._cur.fetchone()

        class ConnProxy:
            def __init__(self):
                self.did = False

            def execute(self, sql, *args, **kwargs):
                cur = conn.execute(sql, *args, **kwargs)
                if "ORDER BY created DESC" in sql and not self.did:
                    self.did = True

                    def on_fetch():
                        conn.execute(
                            "UPDATE embeddings SET vec=? WHERE owner_id='id1'",
                            (me_mod.pack_f32([0.0, 1.0, 0.0, 0.0], dim),),
                        )
                        cache.upsert_embedding(key, "id1", [0.0, 1.0, 0.0, 0.0])

                    return CursorProxy(cur, on_fetch)
                return cur

        proxy = ConnProxy()
        hits = dict(cache.search_top_k(key, [0.0, 1.0, 0.0, 0.0], k=10, conn=proxy))
        self.assertGreater(hits.get("id1", 0.0), 0.99,
                           "the concurrent upsert's newer vector must win")

    def test_upsert_then_search_sees_db_history_and_incremental_rows(self):
        """reviewer #2: upsert-before-first-search must NOT skip _load_from_db,
        and incremental upserts must not corrupt the numpy-free vectors."""
        db = os.path.join(self.td.name, "inc.db")
        self.ms.init_db(db)
        conn = self.ms.get_connection(db)
        dim = 4
        key = (os.path.abspath(db), "turn", "inc-model", dim)
        # One older row already in the db.
        conn.execute(
            "INSERT INTO embeddings(owner_type,owner_id,model,dim,vec,created) "
            "VALUES('turn','old',?,?,?,0)",
            (key[2], dim, self.me.pack_f32([1.0, 0.0, 0.0, 0.0], dim)),
        )
        cache = self.mv.VectorIndexCache()
        # Upsert a NEW row BEFORE the first search (the exact production race).
        cache.upsert_embedding(key, "new", [0.0, 1.0, 0.0, 0.0])
        hits = {oid for oid, _ in cache.search_top_k(key, [1.0, 0.0, 0.0, 0.0], k=10, conn=conn)}
        self.assertEqual(hits, {"old", "new"}, "db history must survive an early upsert")
        # A second incremental upsert must not duplicate/lose vectors.
        cache.upsert_embedding(key, "new2", [0.0, 0.0, 1.0, 0.0])
        hits2 = {oid for oid, _ in cache.search_top_k(key, [1.0, 0.0, 0.0, 0.0], k=10, conn=conn)}
        self.assertIn("old", hits2)
        self.assertIn("new2", hits2)
        entry = cache._entry(key)
        if self.mv._get_np() is None:
            self.assertEqual(len(entry["ids"]), len(entry["_pyvecs"]))
        else:
            self.assertEqual(entry["_pyvecs"], [])
            self.assertIsNotNone(entry["matrix"])
            self.assertGreaterEqual(entry["matrix"].shape[0], entry["size"])
        self.assertEqual(entry["size"], len(entry["ids"]))

    def test_rerank_batch_body_has_no_model_key_and_valid_json(self):
        """reviewer #3: generateContent body has no top-level model, and the
        Items string is valid JSON even with quotes/backslashes/newlines."""
        captured = {}

        class FakeResponse:
            status_code = 200
            def raise_for_status(self): return None
            def json(self):
                return {"candidates": [{"content": {"parts": [{"text": '{"1": "YES"}'}]}}]}

        class FakeClient:
            def post(self, url, headers=None, json=None, timeout=None):
                captured["url"] = url
                captured["json"] = json
                return FakeResponse()

        rr = self.me.FlashLiteReranker(
            "test-gemini-fixture-0001", "gemini-flash-lite-latest",
            "https://example.invalid/v1beta")
        candidates = [{"id": "1", "user_snippet": 'a \"quoted\" \\ back\nslash',
                       "reply_snippet": "reply", "has_image": True}]
        with mock.patch.object(self.me, "_get_client", return_value=FakeClient()):
            verdicts = rr.rerank_batch("q?", candidates, timeout_s=0.9)
        self.assertEqual(verdicts, {"1": True})
        self.assertNotIn("model", captured["json"])
        prompt = captured["json"]["contents"][0]["parts"][0]["text"]
        self.assertIn("Items: ", prompt)
        items_str = prompt.split("Items: ", 1)[1]
        import json as _json
        parsed = _json.loads(items_str)
        self.assertTrue(parsed[0]["image"])
        self.assertIn('"quoted"', parsed[0]["user"])
        self.assertNotIn("test-gemini-fixture-0001", captured["url"])

    def test_decision_rerank_batch_request_response_and_usage(self):
        """DecisionReranker posts to /v1beta/decisions, parses noul/usage, skips malformed."""
        fake_key = "test-gemini-fixture-dec-0001"
        captured = {}

        class FakeResponse:
            status_code = 200
            def raise_for_status(self): return None
            def json(self):
                return {
                    "answers": {
                        "c0": {"type": "noul", "noul": 0.9436, "confidence": 0.94},
                        "c1": {"type": "noul", "noul": 0.0422, "confidence": 0.96},
                        "c2": {"type": "noul", "noul": True},
                        "c3": {"type": "noul", "noul": float("nan")},
                        "c4": {"type": "noul"},
                    },
                    "usage": {"total_input_tokens": 306, "total_output_tokens": 0, "total_tokens": 306},
                }

        class FakeClient:
            def post(self, url, headers=None, json=None, timeout=None):
                captured["url"] = url
                captured["headers"] = headers
                captured["json"] = json
                captured["timeout"] = timeout
                return FakeResponse()

        rr = self.me.DecisionReranker(
            fake_key, "models/gemini-decision-1",
            "https://example.invalid/v1beta/", threshold=0.5,
        )
        candidates = [
            {"id": "t:0", "user_snippet": "血压药什么时候吃", "reply_snippet": "早上饭后", "has_image": False},
            {"id": "t:1", "user_snippet": "今天天气", "reply_snippet": "晴天", "has_image": False},
            {"id": "t:2", "user_snippet": "bool", "reply_snippet": "bad", "has_image": False},
            {"id": "t:3", "user_snippet": "nan", "reply_snippet": "bad", "has_image": False},
            {"id": "t:4", "user_snippet": "missing_prob", "reply_snippet": "bad", "has_image": False},
            {"id": "t:5", "user_snippet": "missing_qid", "reply_snippet": "bad", "has_image": False},
        ]
        recorded_tokens = []
        with mock.patch.dict(os.environ, {"WECHATBRIDGE_GEMINI_API_KEY": fake_key}), \
             mock.patch.object(self.me, "_get_client", return_value=FakeClient()), \
             mock.patch.object(self.me, "record_token_usage", side_effect=recorded_tokens.append):
            verdicts = rr.rerank_batch(f"query with {fake_key}", candidates, timeout_s=0.9)

        self.assertEqual(captured["url"], "https://example.invalid/v1beta/decisions")
        self.assertEqual(captured["headers"], {"x-goog-api-key": fake_key, "Content-Type": "application/json"})
        self.assertNotIn(fake_key, captured["url"])
        self.assertNotIn(fake_key, captured["json"]["input"])
        self.assertEqual(captured["json"]["model"], "gemini-decision-1")
        qs = captured["json"]["questions"]
        self.assertIsInstance(qs, dict)
        self.assertEqual(set(qs.keys()), {"c0", "c1", "c2", "c3", "c4", "c5"})
        self.assertEqual(qs["c0"]["type"], "noul")
        self.assertIn("instructions", qs["c0"])
        self.assertEqual(verdicts, {"t:0": True, "t:1": False})
        self.assertEqual(recorded_tokens, [306])
        self.assertEqual(self.me._token_count_usage({"usage": {"total_input_tokens": 306}}), 306)

    def test_get_reranker_routing_and_threshold_validation(self):
        """get_reranker routes gemini-decision-* vs flash-lite and validates threshold."""
        from wechatbridge import config as cfg_mod
        with mock.patch.object(self.me.config, "recall_rerank_enabled", True), \
             mock.patch.object(self.me.config, "gemini_api_key", "test-key-routing"), \
             mock.patch.object(self.me.config, "recall_rerank_decision_threshold", 0.65):
            with mock.patch.object(self.me.config, "recall_rerank_model", "gemini-decision-1"):
                rr_dec = self.me.get_reranker()
            self.assertIsInstance(rr_dec, self.me.DecisionReranker)
            self.assertEqual(rr_dec.model_id, "gemini-decision-1")
            self.assertEqual(rr_dec.threshold, 0.65)
            with mock.patch.object(self.me.config, "recall_rerank_model", "gemini-flash-lite-latest"):
                rr_fl = self.me.get_reranker()
            self.assertIsInstance(rr_fl, self.me.FlashLiteReranker)

        self.assertEqual(cfg_mod._validate_decision_threshold(0.05), 0.05)
        self.assertEqual(cfg_mod._validate_decision_threshold(0.95), 0.95)
        for bad in (0.04, 0.96, float("nan"), float("inf")):
            with self.subTest(bad=bad), self.assertLogs("wechatbridge.config", level="WARNING"):
                self.assertEqual(cfg_mod._validate_decision_threshold(bad), 0.5)

    def test_decision_rerank_failures_degrade_silently_without_key_leak(self):
        """HTTP 400/429 and timeouts return {} and never log the API key."""
        import httpx as _httpx
        fake_key = "test-gemini-secret-leak-guard"
        rr = self.me.DecisionReranker(
            fake_key, "gemini-decision-1",
            "https://example.invalid/v1beta",
        )
        cands = [{"id": "1", "user_snippet": "u", "reply_snippet": "r", "has_image": False}]
        req = _httpx.Request("POST", "https://example.invalid/v1beta/decisions")
        errors = [
            _httpx.HTTPStatusError("bad", request=req, response=_httpx.Response(400, request=req)),
            _httpx.HTTPStatusError("rate", request=req, response=_httpx.Response(429, request=req)),
            _httpx.ReadTimeout("timed out", request=req),
        ]
        for err in errors:
            class FailingClient:
                def post(self, *a, **k):
                    raise err
            with self.subTest(err=type(err).__name__), \
                 mock.patch.object(self.me, "_get_client", return_value=FailingClient()), \
                 self.assertLogs("wechatbridge.memory.embed", level="WARNING") as cm:
                verdicts = rr.rerank_batch("q?", cands, timeout_s=0.5)
            self.assertEqual(verdicts, {})
            self.assertNotIn(fake_key, "\n".join(cm.output))

    def test_systemone_reranker_jev_magpie_and_keyless_loopback(self):
        """(a) Jev/Magpie /v1/systemone URL, state body, optional Bearer, input_tokens usage."""
        captured_calls = []
        client_names = []

        class FakeResponse:
            status_code = 200
            def raise_for_status(self): return None
            def json(self):
                return {
                    "answers": {
                        "c0": {"type": "noul", "noul": 0.88},
                        "c1": {"type": "noul", "noul": 0.12},
                    },
                    "usage": {"input_tokens": 210, "output_tokens": 14},
                }

        class FakeClient:
            def post(self, url, headers=None, json=None, timeout=None):
                captured_calls.append({"url": url, "headers": headers, "json": json})
                return FakeResponse()

        def _fake_get_client(name):
            client_names.append(name)
            return FakeClient()

        cands = [
            {"id": "t0", "user_snippet": "血压药", "reply_snippet": "早上吃", "has_image": False},
            {"id": "t1", "user_snippet": "天气", "reply_snippet": "晴", "has_image": False},
        ]
        recorded_tokens = []
        fake_key = "test-sysone-key-987654"
        with mock.patch.object(self.me, "_get_client", side_effect=_fake_get_client), \
             mock.patch.object(self.me, "record_token_usage", side_effect=recorded_tokens.append):
            # Base /v1 appends /systemone and attaches Authorization when key is non-empty
            rr_keyed = self.me.DecisionReranker(
                fake_key, "group/classifier", "http://127.0.0.1:3425/v1/",
                threshold=0.5, protocol="systemone",
            )
            verdicts = rr_keyed.rerank_batch("降压药", cands, timeout_s=0.9)
            self.assertEqual(verdicts, {"t0": True, "t1": False})

            # Explicit /systemone suffix is not doubled; empty key omits Authorization
            rr_keyless = self.me.DecisionReranker(
                "", "clef", "http://127.0.0.1:3425/v1/systemone/",
                threshold=0.5, protocol="systemone",
            )
            rr_keyless.rerank_batch("降压药", cands, timeout_s=0.9)

        self.assertEqual(client_names, ["systemone", "systemone"])
        self.assertEqual(captured_calls[0]["url"], "http://127.0.0.1:3425/v1/systemone")
        self.assertEqual(captured_calls[0]["headers"]["Authorization"], f"Bearer {fake_key}")
        self.assertIn("state", captured_calls[0]["json"])
        self.assertNotIn("input", captured_calls[0]["json"])
        self.assertEqual(captured_calls[0]["json"]["model"], "group/classifier")
        q0 = captured_calls[0]["json"]["questions"]["c0"]
        self.assertEqual(q0["type"], "noul")
        self.assertIn("instructions", q0)
        self.assertNotIn("criteria", q0)
        self.assertNotIn("true_description", q0)
        self.assertNotIn("false_description", q0)

        self.assertEqual(captured_calls[1]["url"], "http://127.0.0.1:3425/v1/systemone")
        self.assertEqual(captured_calls[1]["headers"], {"Content-Type": "application/json"})
        self.assertEqual(recorded_tokens, [224, 224])
        # bool / non-finite token guards on input_tokens & output_tokens
        self.assertEqual(self.me._token_count_usage({"usage": {"input_tokens": True}}), 0)
        self.assertEqual(self.me._token_count_usage({"usage": {"input_tokens": float("nan")}}), 0)
        self.assertEqual(self.me._token_count_usage({"usage": {"input_tokens": 50, "output_tokens": True}}), 50)

    def test_systemone_reranker_cloudflare_workers_ai_envelope(self):
        """(b) Cloudflare /ai/run/ keeps full URL verbatim and unwraps result envelope."""
        captured = {}

        class FakeResponse:
            status_code = 200
            def raise_for_status(self): return None
            def json(self):
                return {
                    "success": True,
                    "result": {
                        "answers": {
                            "c0": {"type": "noul", "noul": 0.91},
                            "c1": {"type": "noul", "noul": 0.09},
                            "c2": {"type": "noul", "noul": False},
                            "c3": {"type": "noul", "noul": float("inf")},
                        },
                        "usage": {"input_tokens": 180},
                    },
                    "errors": [],
                    "messages": [],
                }

        class FakeClient:
            def post(self, url, headers=None, json=None, timeout=None):
                captured["url"] = url
                captured["headers"] = headers
                captured["json"] = json
                return FakeResponse()

        cf_url = "https://api.cloudflare.com/client/v4/accounts/acc123/ai/run/@cf/cloudflare/clef"
        fake_key = "cf-token-fixture-0001"
        rr = self.me.DecisionReranker(
            fake_key, "@cf/cloudflare/clef", f"{cf_url}/", protocol="systemone",
        )
        cands = [
            {"id": "0", "user_snippet": "u0", "reply_snippet": "r0", "has_image": False},
            {"id": "1", "user_snippet": "u1", "reply_snippet": "r1", "has_image": False},
            {"id": "2", "user_snippet": "u2", "reply_snippet": "r2", "has_image": False},
            {"id": "3", "user_snippet": "u3", "reply_snippet": "r3", "has_image": False},
        ]
        recorded_tokens = []
        with mock.patch.object(self.me, "_get_client", return_value=FakeClient()), \
             mock.patch.object(self.me, "record_token_usage", side_effect=recorded_tokens.append):
            verdicts = rr.rerank_batch("q?", cands, timeout_s=0.9)

        self.assertEqual(captured["url"], cf_url)
        self.assertEqual(captured["headers"]["Authorization"], f"Bearer {fake_key}")
        self.assertEqual(verdicts, {"0": True, "1": False})
        self.assertEqual(recorded_tokens, [180])

    def test_systemone_cloudflare_ai_run_nested_result_top_usage_and_url_query(self):
        """Cloudflare /ai/run input wrapper, nested result.result, top usage fallback, and urlsplit."""
        # Query / fragment path recombination without leaking suffix into query/fragment
        self.assertEqual(
            self.me.DecisionReranker("k", base_url="https://h/v1?foo=bar", protocol="systemone")._endpoint_url(),
            "https://h/v1/systemone?foo=bar",
        )
        self.assertEqual(
            self.me.DecisionReranker("k", base_url="https://h/v1?x=/systemone", protocol="systemone")._endpoint_url(),
            "https://h/v1/systemone?x=/systemone",
        )
        self.assertEqual(
            self.me.DecisionReranker("k", base_url="https://h/v1#frag", protocol="systemone")._endpoint_url(),
            "https://h/v1/systemone#frag",
        )
        self.assertEqual(
            self.me.DecisionReranker("k", base_url="https://h/v1beta?foo=bar", protocol="gemini-decisions")._endpoint_url(),
            "https://h/v1beta/decisions?foo=bar",
        )

        captured_calls = []
        responses = [
            # Nested result.result (typesafe/jev REST envelope)
            {
                "success": True,
                "result": {
                    "state": "Completed",
                    "result": {
                        "model": "jev-1.13.0",
                        "answers": {
                            "c0": {"type": "noul", "noul": 0.95},
                            "c1": {"type": "noul", "noul": 0.10},
                        },
                        "usage": {"input_tokens": 426, "output_tokens": 73},
                    },
                },
            },
            # Single-layer result.answers with top-level body.usage fallback
            {
                "success": True,
                "result": {
                    "answers": {
                        "c0": {"type": "noul", "noul": 0.85},
                        "c1": {"type": "noul", "noul": 0.15},
                    },
                },
                "usage": {"input_tokens": 77, "output_tokens": 11},
            },
        ]

        class FakeResponse:
            def __init__(self, body):
                self._body = body
            status_code = 200
            def raise_for_status(self): return None
            def json(self): return self._body

        class FakeClient:
            def post(self, url, headers=None, json=None, timeout=None):
                captured_calls.append({"url": url, "headers": headers, "json": json})
                return FakeResponse(responses[len(captured_calls) - 1])

        cf_run_url = "https://api.cloudflare.com/client/v4/accounts/acc123/ai/run"
        rr = self.me.DecisionReranker(
            "cf-token-0002", "@cf/cloudflare/clef", cf_run_url, protocol="systemone",
        )
        cands = [
            {"id": "0", "user_snippet": "u0", "reply_snippet": "r0", "has_image": False},
            {"id": "1", "user_snippet": "u1", "reply_snippet": "r1", "has_image": False},
        ]
        recorded_tokens = []
        with mock.patch.object(self.me, "_get_client", return_value=FakeClient()), \
             mock.patch.object(self.me, "record_token_usage", side_effect=recorded_tokens.append):
            v1 = rr.rerank_batch("q1?", cands, timeout_s=0.9)
            v2 = rr.rerank_batch("q2?", cands, timeout_s=0.9)

        self.assertEqual(captured_calls[0]["url"], cf_run_url)
        body0 = captured_calls[0]["json"]
        self.assertEqual(body0["model"], "@cf/cloudflare/clef")
        self.assertNotIn("state", body0)
        self.assertNotIn("questions", body0)
        self.assertIn("state", body0["input"])
        q0 = body0["input"]["questions"]["c0"]
        self.assertEqual(q0["type"], "noul")
        self.assertIn("instructions", q0)
        self.assertNotIn("true_description", q0)
        self.assertNotIn("false_description", q0)
        self.assertEqual(v1, {"0": True, "1": False})
        self.assertEqual(v2, {"0": True, "1": False})
        self.assertEqual(recorded_tokens, [499, 88])

    def test_universal_reranker_auto_fail_closed_and_keyless_lan(self):
        """auto fail-closes when BASE_URL is configured but rejected; allows keyless LAN HTTP."""
        import subprocess
        import sys

        # 1) Configured-but-rejected URL in auto mode must NOT fall back to Gemini
        with mock.patch.object(self.me.config, "recall_rerank_enabled", True), \
             mock.patch.object(self.me.config, "recall_rerank_provider", "auto"), \
             mock.patch.object(self.me.config, "recall_rerank_base_url", ""), \
             mock.patch.object(self.me.config, "recall_rerank_base_url_configured", True), \
             mock.patch.object(self.me.config, "gemini_api_key", "gem-key-123"):
            self.assertIsNone(self.me.get_reranker())

        # 2) Keyless LAN HTTP is permitted in auto/systemone mode
        with mock.patch.object(self.me.config, "recall_rerank_enabled", True), \
             mock.patch.object(self.me.config, "recall_rerank_provider", "auto"), \
             mock.patch.object(self.me.config, "recall_rerank_base_url", "http://192.168.1.10:3425/v1"), \
             mock.patch.object(self.me.config, "recall_rerank_base_url_configured", True), \
             mock.patch.object(self.me.config, "recall_rerank_api_key", ""), \
             mock.patch.object(self.me.config, "recall_rerank_model", "group/classifier"):
            rr_lan = self.me.get_reranker()
            self.assertIsInstance(rr_lan, self.me.DecisionReranker)
            self.assertEqual(rr_lan.protocol, "systemone")
            self.assertEqual(rr_lan.base_url, "http://192.168.1.10:3425/v1")

        # 3) Keyed LAN HTTP is rejected and fail-closes (no Gemini fallback)
        with mock.patch.object(self.me.config, "recall_rerank_enabled", True), \
             mock.patch.object(self.me.config, "recall_rerank_provider", "auto"), \
             mock.patch.object(self.me.config, "recall_rerank_base_url", "http://192.168.1.10:3425/v1"), \
             mock.patch.object(self.me.config, "recall_rerank_base_url_configured", True), \
             mock.patch.object(self.me.config, "recall_rerank_api_key", "lan-secret-key"), \
             mock.patch.object(self.me.config, "gemini_api_key", "gem-key-123"), \
             self.assertLogs("wechatbridge.config", level="WARNING"):
            self.assertIsNone(self.me.get_reranker())

        # 4) Real AppConfig env evaluation in isolated subprocess
        probe = (
            "import json; from wechatbridge.config import config; "
            "from wechatbridge.memory_embed import get_reranker; "
            "rr = get_reranker(); "
            "print(json.dumps({'cfg': config.recall_rerank_base_url_configured, "
            "'url': config.recall_rerank_base_url, "
            "'proto': rr.protocol if rr else None}))"
        )
        base_env = {k: v for k, v in os.environ.items() if not k.startswith("WECHATBRIDGE_")}
        cases = [
            # userinfo -> rejected, fail-closed (no Gemini fallback)
            ({"WECHATBRIDGE_RECALL_RERANK": "on", "WECHATBRIDGE_RECALL_RERANK_PROVIDER": "auto",
              "WECHATBRIDGE_RECALL_RERANK_BASE_URL": "http://user@evil.example/v1",
              "WECHATBRIDGE_GEMINI_API_KEY": "gem-key-123"}, True, "", None),
            # keyed remote HTTP -> rejected, fail-closed
            ({"WECHATBRIDGE_RECALL_RERANK": "on", "WECHATBRIDGE_RECALL_RERANK_PROVIDER": "auto",
              "WECHATBRIDGE_RECALL_RERANK_BASE_URL": "http://192.168.1.10:3425/v1",
              "WECHATBRIDGE_RECALL_RERANK_API_KEY": "secret-key",
              "WECHATBRIDGE_GEMINI_API_KEY": "gem-key-123"}, True, "", None),
            # keyless LAN HTTP -> allowed as systemone
            ({"WECHATBRIDGE_RECALL_RERANK": "on", "WECHATBRIDGE_RECALL_RERANK_PROVIDER": "auto",
              "WECHATBRIDGE_RECALL_RERANK_BASE_URL": "http://192.168.1.10:3425/v1"},
             True, "http://192.168.1.10:3425/v1", "systemone"),
        ]
        for extra_env, want_cfg, want_url, want_proto in cases:
            env = {**base_env, **extra_env}
            res = subprocess.run(
                [sys.executable, "-c", probe],
                env=env, capture_output=True, text=True, check=True,
            )
            out = json.loads(res.stdout.strip().splitlines()[-1])
            self.assertEqual(out, {"cfg": want_cfg, "url": want_url, "proto": want_proto})

    def test_universal_reranker_routing_security_and_failure_isolation(self):
        """(c) auto/systemone/gemini routing, clef default, URL security, HTTP failures & status."""
        import httpx as _httpx
        from wechatbridge import config as cfg_mod, memory as mem_mod, slash_meta as sm_mod

        # Provider config validator: case-insensitive valid values + WARNING fallback
        self.assertEqual(cfg_mod._validate_rerank_provider("SYSTEMONE"), "systemone")
        self.assertEqual(cfg_mod._validate_rerank_provider("Gemini"), "gemini")
        self.assertEqual(cfg_mod._validate_rerank_provider(None), "auto")
        with self.assertLogs("wechatbridge.config", level="WARNING"):
            self.assertEqual(cfg_mod._validate_rerank_provider("bogus"), "auto")

        # auto + base_url -> systemone, default model falls back to "clef"
        with mock.patch.object(self.me.config, "recall_rerank_enabled", True), \
             mock.patch.object(self.me.config, "recall_rerank_provider", "auto"), \
             mock.patch.object(self.me.config, "recall_rerank_base_url", "http://127.0.0.1:3425/v1"), \
             mock.patch.object(self.me.config, "recall_rerank_api_key", ""), \
             mock.patch.object(self.me.config, "recall_rerank_model", "gemini-decision-1"), \
             mock.patch.object(self.me.config, "gemini_api_key", ""):
            rr = self.me.get_reranker()
            self.assertIsInstance(rr, self.me.DecisionReranker)
            self.assertEqual(rr.protocol, "systemone")
            self.assertEqual(rr.model_id, "clef")

            # Custom systemone model preserved
            with mock.patch.object(self.me.config, "recall_rerank_model", "@cf/cloudflare/clef-flash"):
                rr2 = self.me.get_reranker()
                self.assertEqual(rr2.model_id, "@cf/cloudflare/clef-flash")

            # Explicit gemini ignores rerank_base_url and requires gemini_api_key
            with mock.patch.object(self.me.config, "recall_rerank_provider", "gemini"):
                self.assertIsNone(self.me.get_reranker())

        # auto without base_url -> gemini
        with mock.patch.object(self.me.config, "recall_rerank_enabled", True), \
             mock.patch.object(self.me.config, "recall_rerank_provider", "auto"), \
             mock.patch.object(self.me.config, "recall_rerank_base_url", ""), \
             mock.patch.object(self.me.config, "gemini_api_key", "gem-key-123"), \
             mock.patch.object(self.me.config, "recall_rerank_model", "gemini-decision-1"):
            rr_g = self.me.get_reranker()
            self.assertIsInstance(rr_g, self.me.DecisionReranker)
            self.assertEqual(rr_g.protocol, "gemini-decisions")

        # Reject non-loopback http:// (when keyed), userinfo, or empty URL in systemone mode
        for bad_url in ("", "http://public.example/v1", "http://127.0.0.1:80@evil.example/v1"):
            with self.subTest(bad_url=bad_url), \
                 mock.patch.object(self.me.config, "recall_rerank_enabled", True), \
                 mock.patch.object(self.me.config, "recall_rerank_provider", "systemone"), \
                 mock.patch.object(self.me.config, "recall_rerank_api_key", "test-key-guard"), \
                 mock.patch.object(self.me.config, "recall_rerank_base_url", bad_url):
                if bad_url:
                    with self.assertLogs("wechatbridge.config", level="WARNING"):
                        self.assertIsNone(self.me.get_reranker())
                else:
                    self.assertIsNone(self.me.get_reranker())

        # HTTP 400 / 429 / ReadTimeout degrade silently without key leak
        fake_key = "test-sysone-fixture-guard-999"
        rr_fail = self.me.DecisionReranker(
            fake_key, "clef", "https://example.invalid/v1", protocol="systemone",
        )
        cands = [{"id": "1", "user_snippet": "u", "reply_snippet": "r", "has_image": False}]
        req = _httpx.Request("POST", "https://example.invalid/v1/systemone")
        for err in (
            _httpx.HTTPStatusError("bad", request=req, response=_httpx.Response(400, request=req)),
            _httpx.HTTPStatusError("rate", request=req, response=_httpx.Response(429, request=req)),
            _httpx.ReadTimeout("timed out", request=req),
        ):
            class FailingClient:
                def post(self, *a, **k):
                    raise err
            with self.subTest(err=type(err).__name__), \
                 mock.patch.object(self.me, "_get_client", return_value=FailingClient()), \
                 self.assertLogs("wechatbridge.memory.embed", level="WARNING") as cm:
                self.assertEqual(rr_fail.rerank_batch("q?", cands, timeout_s=0.5), {})
            self.assertNotIn(fake_key, "\n".join(cm.output))

        # openai-compatible + systemone without gemini_api_key works for /recall status
        with mock.patch.object(mem_mod.config, "embed_provider", "openai-compatible"), \
             mock.patch.object(mem_mod.config, "recall_rerank_enabled", True), \
             mock.patch.object(mem_mod.config, "recall_rerank_provider", "systemone"), \
             mock.patch.object(mem_mod.config, "recall_rerank_base_url", "http://127.0.0.1:3425/v1"), \
             mock.patch.object(mem_mod.config, "gemini_api_key", ""), \
             mock.patch.object(self.ms, "db_exists", return_value=False):
            status = mem_mod.recall_status()
            card = sm_mod._fmt_recall_status(status)
            self.assertTrue(status["rerank_enabled"])
            self.assertIn("openai-compatible", card)
            self.assertIn("复核：开", card)
            self.assertIsNotNone(self.me.get_reranker())

    def test_recall_rerank_api_key_redacted_by_security(self):
        """(d) WECHATBRIDGE_RECALL_RERANK_API_KEY is redacted by security.redact_sensitive_text."""
        from wechatbridge import security as sec_mod
        fake_env_val = "test-rerank-fixture-env-123456"
        fake_cfg_val = "test-rerank-fixture-cfg-654321"
        with mock.patch.dict(os.environ, {"WECHATBRIDGE_RECALL_RERANK_API_KEY": fake_env_val}), \
             mock.patch.object(sec_mod.config, "recall_rerank_api_key", fake_cfg_val):
            redacted = sec_mod.redact_sensitive_text(f"leak1={fake_env_val} leak2={fake_cfg_val}")
        self.assertNotIn(fake_env_val, redacted)
        self.assertNotIn(fake_cfg_val, redacted)
        self.assertIn("[REDACTED]", redacted)

    def test_openai_embedder_default_model_and_dimension_guard(self):
        """reviewer #6: default model is nomic-embed-text and a wrong-length
        or wrong-count response degrades to None (never a bad matrix)."""
        with mock.patch.object(self.me.config, "embed_provider", "openai-compatible"), \
             mock.patch.object(self.me.config, "openai_embed_model", "nomic-embed-text"), \
             mock.patch.object(self.me.config, "embed_model", "gemini-embedding-2"):
            e = self.me.get_embedder()
        self.assertIsInstance(e, self.me.OpenAICompatEmbedder)
        self.assertEqual(e.model_id, "nomic-embed-text")
        # Missing dimension guard: response vector shorter than self.dim.
        e2 = self.me.OpenAICompatEmbedder("", "m", 4, "https://example.invalid/v1")

        class FakeResponse:
            status_code = 200
            def raise_for_status(self): return None
            def json(self):
                return {"data": [{"index": 0, "embedding": [1.0, 0.0]}]}

        class FakeClient:
            def post(self, *a, **k): return FakeResponse()

        with mock.patch.object(self.me, "_get_client", return_value=FakeClient()):
            out = e2.embed_text(["hello"], timeout_s=0.9)
        self.assertEqual(out, [None])

    def test_vector_cache_concurrent_growth_and_query(self):
        """O-2: no segfault / NaN while one thread grows and another reads."""
        dim = 16
        cache = self.mv.VectorIndexCache(max_rows=64)
        key = ("/tmp/x.db", "turn", "m", dim)
        # Seed the cache directly to avoid a db dependency.
        entry = cache._entry(key)
        with entry["lock"]:
            entry["matrix"] = None
            entry["size"] = 0
            entry["ids"] = []
            entry["_pyvecs"] = []
            entry["alive"] = []
        errors = []
        stop = threading.Event()

        def grower():
            try:
                for i in range(300):
                    cache.upsert_embedding(key, str(i), [1.0 if j == i % dim else 0.0 for j in range(dim)])
                    if stop.is_set():
                        break
            except Exception as e:
                errors.append(e)

        def reader():
            try:
                for _ in range(400):
                    hits = cache.search_top_k(key, [1.0] * dim, k=5)
                    for _, score in hits:
                        if math.isnan(score) or math.isinf(score):
                            errors.append(ValueError("non-finite score"))
                    if stop.is_set():
                        break
            except Exception as e:
                errors.append(e)

        threads = [threading.Thread(target=grower), threading.Thread(target=reader)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        stop.set()
        for t in threads:
            self.assertFalse(t.is_alive())
        self.assertEqual(errors, [], [repr(e) for e in errors])

    def test_stop_all_reindex_jobs_joins_before_close(self):
        """O-3: teardown joins reindex threads before closing connections."""
        started = threading.Event()
        release = threading.Event()
        # Register a fake live job in the module registry, then assert that
        # stop_all_reindex_jobs signals it and blocks until its thread exits.
        stop = threading.Event()
        exited = threading.Event()

        def worker():
            started.set()
            release.wait(5)
            exited.set()

        t = threading.Thread(target=worker)
        t.start()
        self.assertTrue(started.wait(5))
        job_key = "/tmp/fake-reindex.db"
        with self.mv._jobs_lock:
            self.mv._jobs[job_key] = {"stop": stop, "thread": t, "processed": 0, "total": 0}
        try:
            joined = threading.Event()

            def stopper():
                self.mv.stop_all_reindex_jobs(timeout_s=5.0)
                joined.set()

            s = threading.Thread(target=stopper)
            s.start()
            # stopper must NOT finish until we release the worker (join semantics).
            self.assertFalse(joined.wait(0.3))
            self.assertTrue(stop.is_set())
            release.set()
            self.assertTrue(joined.wait(5))
            self.assertTrue(exited.is_set())
            self.assertFalse(t.is_alive())
        finally:
            with self.mv._jobs_lock:
                self.mv._jobs.pop(job_key, None)


class TestV1190MemoryWave2(unittest.IsolatedAsyncioTestCase):
    """v1.19.0 wave 2: 3-way fusion recall, rerank, recall/ staging."""

    def setUp(self):
        from wechatbridge import memory_recall as rec, memory_store as ms
        from wechatbridge import memory_embed as me, memory_vector as mv
        from wechatbridge import config as cfg_mod, postrun, prompting
        from wechatbridge.prompting import PromptContext
        self.rec, self.ms, self.me, self.mv = rec, ms, me, mv
        self.cfg_mod, self.postrun, self.prompting = cfg_mod, postrun, prompting
        self.PromptContext = PromptContext
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.db = os.path.join(self.td.name, "memory.db")
        self.session = os.path.join(self.td.name, "session")
        os.makedirs(self.session, exist_ok=True)
        self.media_root = os.path.join(self.td.name, "media")
        os.makedirs(self.media_root, exist_ok=True)
        ms.close_all_memory_connections()
        self.addCleanup(ms.close_all_memory_connections)
        self.addCleanup(me.close_http_clients)
        ms.init_db(self.db)
        ms.get_connection(self.db)
        prompting.clear_context_providers()
        postrun.clear_post_run_hooks()
        self.addCleanup(prompting.clear_context_providers)
        self.addCleanup(postrun.clear_post_run_hooks)
        self.addCleanup(rec.invalidate_vector_state)
        # Pin the existing v1.18.x tests to defaults even on a production
        # .env with gemini (oracle O-1). These patches isolate this test's db
        # and session dir too.
        self.patchers = [
            mock.patch.object(ms, "memory_dir", lambda instance=None: self.td.name),
            mock.patch.object(ms, "db_path_for_instance", lambda instance=None: self.db),
            mock.patch.object(rec.config, "memory_enabled", True),
            mock.patch.object(rec.config, "embed_provider", "none"),
            mock.patch.object(rec.config, "recall_rerank_enabled", False),
            mock.patch.object(rec.config, "session_base_dir", self.td.name),
            mock.patch.object(rec, "get_session_dir", lambda: self.session),
        ]
        for p in self.patchers:
            p.start()
            self.addCleanup(p.stop)
        self.ms.reset_epoch_floor()

    def _conn(self):
        return self.ms.get_connection()

    def _insert(self, user_text, reply_text="", epoch=1, ts=None):
        cur = self._conn().execute(
            "INSERT INTO turns(ts,epoch,user_text,reply_text) VALUES(?,?,?,?)",
            (ts if ts is not None else time.time() - 7200, epoch, user_text, reply_text),
        )
        return cur.lastrowid

    def _fill_recent(self, n):
        for i in range(n):
            self._insert(f"近期无关话题{i}", "回复", ts=time.time() - 30 + i * 0.1)

    def _seed_embedding(self, owner_type, owner_id, vec, model="fake-model", dim=8):
        blob = self.me.pack_f32(vec, dim)
        self._conn().execute(
            "INSERT OR REPLACE INTO embeddings"
            "(owner_type,owner_id,model,dim,vec,created) VALUES(?,?,?,?,?,?)",
            (owner_type, str(owner_id), model, dim, blob, time.time() - 7200),
        )

    def _enable_vector(self, cosine, *, rerank=False, verdict=None):
        """Install a deterministic fake embedder with a chosen query cosine.

        Stored vectors are ``[1, 0, ...]`` (set by ``_seed_embedding``); the
        query vector is ``[cosine, sqrt(1-cosine^2), 0, ...]`` so the dot
        product is exactly *cosine* after normalisation.
        """
        import math as _math
        qvec = [cosine, _math.sqrt(max(0.0, 1.0 - cosine * cosine))] + [0.0] * 6

        class FakeEmbedder:
            model_id = "fake-model"
            dim = 8
            supports_image = True

            def embed_text(self, texts, timeout_s=None):
                return [list(qvec) for _ in texts]

            def embed_image(self, path, mime, timeout_s=None):
                return list(qvec)

        patches = [
            mock.patch.object(self.rec.config, "embed_provider", "gemini"),
            mock.patch.object(self.rec.config, "recall_rerank_enabled", rerank),
            mock.patch.object(self.me, "get_embedder", lambda: FakeEmbedder()),
        ]
        if verdict is not None:
            class FakeReranker:
                def rerank_batch(self, question, candidates, timeout_s=None):
                    return {c["id"]: verdict for c in candidates}
            patches.append(mock.patch.object(self.me, "get_reranker", lambda: FakeReranker()))
        else:
            patches.append(mock.patch.object(self.me, "get_reranker", lambda: None))
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        return cosine

    def test_table_driven_flip_cases_hit_on_vector_path(self):
        """§4 cases 8/9 flip to MUST-hit via vector admission + rerank."""
        cases = [
            ("血压药什么时候吃", "医生说降压药早上饭后吃，每天一次", 0.81),
            ("上周说的那家餐厅叫什么", "推荐你去静安寺那家本帮菜餐厅，叫老吉士", 0.68),
        ]
        for q, hist, cos in cases:
            with self.subTest(q=q):
                self.rec.invalidate_vector_state()
                self._conn().execute("DELETE FROM embeddings")
                self._conn().execute("DELETE FROM turns")
                tid = self._insert(hist, "记得提前订位")
                self._seed_embedding("turn", tid, [cos] + [0.0] * 7)
                self._fill_recent(10)
                # Fresh provider per case to install patches.
                self._enable_vector(cos, rerank=True, verdict=True)
                blk = self.rec.memory_context_provider(
                    self.PromptContext(user_text=q, backend="agy"))
                self.assertIsNotNone(blk, f"case {q} did not hit")
                self.assertIn("可能相关的历史", blk.text)

    def test_fuzzy_rerank_no_excludes(self):
        """A fuzzy candidate judged NO is not injected (oracle §4)."""
        # Pin keyword thresholds so no lexical overlap admits this turn.
        with mock.patch.object(self.rec.config, "recall_min_coverage", 0.99, create=True):
            tid = self._insert("伪相关的历史句子", "回复")
            self._seed_embedding("turn", tid, [0.64] + [0.0] * 7)
            self._fill_recent(10)
            self._enable_vector(0.64, rerank=True, verdict=False)
            blk = self.rec.memory_context_provider(
                self.PromptContext(user_text="完全不同的问题", backend="agy"))
        self.assertIsNone(blk)
        snap = self.rec.get_last_recall()
        self.assertTrue(any(
            c.get("reject_reason") == "rerank_rejected" for c in snap["candidates"]
        ) or snap["reason"] == "rerank_rejected")

    def test_keyword_admitted_survives_fuzzy_vector_no_downgrade(self):
        """reviewer #1 / oracle fatal #1: a keyword-admitted turn that ALSO
        lands in the vector fuzzy zone must NOT be rejected when rerank is off
        or returns NO. Covers both cosine-high (replacement) and fuzzy cases."""
        for rerank, verdict, label in ((False, None, "rerank-off"),
                                        (True, False, "rerank-no")):
            with self.subTest(case=label):
                self.rec.invalidate_vector_state()
                self._conn().execute("DELETE FROM embeddings")
                self._conn().execute("DELETE FROM turns")
                tid = self._insert("路由器配置又出问题了", "回复")
                # Stored vec [1,0,..]; query cosine 0.64 (fuzzy, text low 0.58).
                self._seed_embedding("turn", tid, [0.64] + [0.0] * 7)
                self._fill_recent(10)
                self._enable_vector(0.64, rerank=rerank, verdict=verdict)
                blk = self.rec.memory_context_provider(
                    self.PromptContext(user_text="路由器配置又出问题了", backend="agy"))
                self.assertIsNotNone(blk, f"{label}: keyword hit must survive")
                self.assertIn("路由器配置", blk.text)
                snap = self.rec.get_last_recall()
                hit = next((c for c in snap["candidates"] if c["turn_id"] == tid), None)
                self.assertIsNotNone(hit)
                self.assertTrue(hit["admitted"], f"{label}: must stay admitted")
                self.assertEqual(hit["reject_reason"], "")
                # The merged row retains vector diagnostics but never vetoes.
                self.assertIn(hit["cosine"], (0.64,))

    def test_rrf_three_way_fusion_changes_ranking(self):
        """oracle #1: with vectors on, admitted hits are re-scored by RRF
        (rank in keyword/vector sources) plus a single time decay."""
        self.rec.invalidate_vector_state()
        self._conn().execute("DELETE FROM embeddings")
        self._conn().execute("DELETE FROM turns")
        # Two keyword hits; the second ALSO has a high-cosine vector, so RRF
        # (two sources) must rank it above the keyword-only first hit.
        t1 = self._insert("路由器配置又出问题了A", "回复", ts=time.time() - 7200)
        t2 = self._insert("路由器配置又出问题了B", "回复", ts=time.time() - 7200)
        self._seed_embedding("turn", t2, [0.95] + [0.0] * 7)
        self._fill_recent(10)
        self._enable_vector(0.95, rerank=False)
        blk = self.rec.memory_context_provider(
            self.PromptContext(user_text="路由器配置又出问题了", backend="agy"))
        self.assertIsNotNone(blk)
        snap = self.rec.get_last_recall()
        scores = {c["turn_id"]: c["score"] for c in snap["candidates"]}
        self.assertGreater(scores[t2], scores[t1], "RRF must fuse the vector source")
        # No double decay: both rows have identical ts, so their single decay
        # factor is identical; the difference comes purely from RRF fusion.

    def test_unadmitted_fuzzy_vector_does_not_lift_weak_keywords(self):
        """Falsifier fatal #1: unadmitted fuzzy vectors must NOT enter RRF.

        With rerank off and the default recall_max_items=3, three weak
        keyword hits each carrying a cosine=0.64 fuzzy (unadmitted) vector
        must not score 1.0 and squeeze a stronger pure-keyword hit out of the
        injected block.
        """
        self.rec.invalidate_vector_state()
        self._conn().execute("DELETE FROM embeddings")
        self._conn().execute("DELETE FROM turns")
        # One high-coverage pure-keyword hit (no vector) + three weak hits
        # each carrying a fuzzy-zone vector.
        strong = self._insert("路由器配置又出问题了完全一致", "精确回复")
        weak = [
            self._insert("路由器配置甲", "弱回复甲"),
            self._insert("路由器配置乙", "弱回复乙"),
            self._insert("路由器配置丙", "弱回复丙"),
        ]
        for tid in weak:
            self._seed_embedding("turn", tid, [1.0] + [0.0] * 7)
        self._fill_recent(10)
        self._enable_vector(0.64, rerank=False)
        blk = self.rec.memory_context_provider(
            self.PromptContext(user_text="路由器配置又出问题了完全一致", backend="agy"))
        self.assertIsNotNone(blk)
        self.assertIn("精确回复", blk.text, "strong keyword hit must survive top-3")
        snap = self.rec.get_last_recall()
        strong_row = next(c for c in snap["candidates"] if c["turn_id"] == strong)
        self.assertTrue(strong_row["admitted"], strong_row)

    def test_tail_deadline_restores_truncated_keyword_not_vector(self):
        """Falsifier should-fix #1: a locked-in keyword squeezed out of the
        truncated selected set by a higher-scoring vector must be restored
        when that vector is dropped for a late deadline.
        """
        self.rec.invalidate_vector_state()
        self._conn().execute("DELETE FROM embeddings")
        self._conn().execute("DELETE FROM turns")
        kw = self._insert(
            "唯一关键词路由器配置又出问题了", "关键词回复",
            ts=time.time() - 400 * 86400,  # much older
        )
        vec = self._insert("完全无关的高分向量句子", "向量回复")
        self._seed_embedding("turn", vec, [1.0] + [0.0] * 7)
        self._fill_recent(10)
        self._enable_vector(0.90, rerank=False)
        # Trip the deadline only AFTER vector candidates have been collected,
        # and shrink recall_max_items to 1 so the vector occupies the sole slot.
        real_candidates = self.rec._vector_candidates
        real_expired = self.rec._Deadline.expired
        state = {"expired": False}

        def cond_expired(dl):
            return state["expired"] or real_expired(dl)

        def candidates_then_expire(*a, **k):
            result = real_candidates(*a, **k)
            state["expired"] = True
            return result

        with mock.patch.object(self.rec.config, "recall_max_items", 1, create=True), \
             mock.patch.object(self.rec, "_vector_candidates", side_effect=candidates_then_expire), \
             mock.patch.object(self.rec._Deadline, "expired", cond_expired):
            blk = self.rec.memory_context_provider(
                self.PromptContext(user_text="唯一关键词路由器配置又出问题了", backend="agy"))
        self.assertIsNotNone(blk, "locked-in keyword must be restored, not lost to deadline")
        self.assertIn("关键词回复", blk.text)
        snap = self.rec.get_last_recall()
        kw_row = next(c for c in snap["candidates"] if c["turn_id"] == kw)
        self.assertTrue(kw_row["admitted"], kw_row)

    def test_tail_deadline_restores_media_staging_and_clears_evicted_vector_image(self):
        """Oracle-r3 #1: restoring a truncated exact-sha image hit on tail
        deadline must stage its own image into recall/ and remove any evicted
        vector image staged before the deadline tripped."""
        from PIL import Image
        import hashlib
        from wechatbridge.media import MediaItem

        self.rec.invalidate_vector_state()
        self._conn().execute("DELETE FROM embeddings")
        self._conn().execute("DELETE FROM turns")
        self._conn().execute("DELETE FROM media")
        self._conn().execute("DELETE FROM turn_media")

        def _archive_jpg(name, turn_id, *, checkerboard=False):
            src = os.path.join(self.td.name, name)
            img = Image.new("RGB", (32, 32), (210, 20, 20))
            if checkerboard:
                px = img.load()
                for yy in range(32):
                    for xx in range(32):
                        px[xx, yy] = (0, 0, 0) if (xx // 4 + yy // 4) % 2 else (255, 255, 255)
            img.save(src, "JPEG")
            with open(src, "rb") as sf:
                sha = hashlib.sha256(sf.read()).hexdigest()
            rel = self.ms.archive_media(src, self.media_root, sha)
            self._conn().execute(
                "INSERT INTO media(sha256,kind,mime,size,rel_path,dhash,first_seen,last_used) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (sha, "image", "image/jpeg", os.path.getsize(src), rel,
                 self.ms.compute_image_dhash(src), time.time(), time.time()),
            )
            self._conn().execute(
                "INSERT INTO turn_media(turn_id,sha256,ord) VALUES(?,?,0)",
                (turn_id, sha),
            )
            return src, sha

        kw_tid = self._insert("一张旧照片", "图片回复要点", ts=time.time() - 400 * 86400)
        kw_src, kw_sha = _archive_jpg("kw.jpg", kw_tid, checkerboard=False)
        vec_tid = self._insert("无关向量照片", "向量回复泄漏", ts=time.time() - 3600)
        vec_src, vec_sha = _archive_jpg("vec.jpg", vec_tid, checkerboard=True)
        self.assertGreater(
            self.ms.hamming_hex(
                self.ms.compute_image_dhash(vec_src),
                self.ms.compute_image_dhash(kw_src)), 6,
        )
        self._seed_embedding("media", vec_sha, [1.0] + [0.0] * 7)
        self._fill_recent(10)
        self._enable_vector(0.90, rerank=False)

        real_candidates = self.rec._vector_candidates
        real_expired = self.rec._Deadline.expired
        state = {"expired": False}

        def cond_expired(dl):
            return state["expired"] or real_expired(dl)

        def candidates_then_expire(*a, **k):
            result = real_candidates(*a, **k)
            state["expired"] = True
            return result

        inbound = MediaItem(kind="image", local_path=kw_src, sha256=kw_sha)
        with mock.patch.object(self.rec.config, "recall_max_items", 1, create=True), \
             mock.patch.object(self.rec, "_vector_candidates", side_effect=candidates_then_expire), \
             mock.patch.object(self.rec._Deadline, "expired", cond_expired):
            blk = self.rec.memory_context_provider(
                self.PromptContext(user_text="abcdefghijk", backend="agy", media_items=[inbound]))
        self.assertIsNotNone(blk)
        expected_name = f"01_{kw_sha[:12]}.jpg"
        self.assertIn("图片回复要点", blk.text)
        self.assertIn(f"@recall/{expected_name}", blk.text)
        self.assertNotIn("向量回复泄漏", blk.text)
        self.assertNotIn(vec_sha[:12], blk.text)
        recall_dir = os.path.join(self.session, "recall")
        self.assertEqual(os.listdir(recall_dir), [expected_name])
        snap = self.rec.get_last_recall()
        by_id = {c["turn_id"]: c for c in snap["candidates"]}
        self.assertTrue(by_id[kw_tid]["admitted"])
        self.assertEqual(by_id[kw_tid]["reject_reason"], "")
        self.assertFalse(by_id[vec_tid]["admitted"])
        self.assertEqual(by_id[vec_tid]["reject_reason"], "deadline")

    def test_tail_deadline_partial_restore_preserves_max_items_and_clean_reason(self):
        """Reviewer-r3 #2 / Oracle-r3 #2: partial-slot restoration only admits
        the remaining slots, leaves surplus truncated hits as max_items, and
        sets restored reject_reason='' (never 'None')."""
        self.rec.invalidate_vector_state()
        self._conn().execute("DELETE FROM embeddings")
        self._conn().execute("DELETE FROM turns")
        now = time.time()
        kw1 = self._insert("路由器配置甲乙丙", "回复一", ts=now - 7200)
        kw2 = self._insert("路由器配置甲乙", "回复二", ts=now - 14400)
        kw3 = self._insert("路由器配置甲", "回复三", ts=now - 21600)
        vec = self._insert("完全无关的高分向量", "向量回复泄漏", ts=now - 3600)
        self._seed_embedding("turn", vec, [1.0] + [0.0] * 7)
        self._fill_recent(10)
        self._enable_vector(0.95, rerank=False)

        orig_format = self.rec._format_block

        def expire_before_format(cands, deadline):
            deadline.end = 0.0
            return orig_format(cands, deadline)

        with mock.patch.object(self.rec.config, "recall_max_items", 2, create=True), \
             mock.patch.object(self.rec, "_format_block", side_effect=expire_before_format):
            blk = self.rec.memory_context_provider(
                self.PromptContext(user_text="路由器配置甲乙丙", backend="agy"))
        self.assertIsNotNone(blk)
        self.assertIn("回复一", blk.text)
        self.assertIn("回复二", blk.text)
        self.assertNotIn("回复三", blk.text)
        self.assertNotIn("向量回复泄漏", blk.text)
        snap = self.rec.get_last_recall()
        by_id = {c["turn_id"]: c for c in snap["candidates"]}
        self.assertFalse(by_id[vec]["admitted"])
        self.assertEqual(by_id[vec]["reject_reason"], "deadline")
        self.assertTrue(by_id[kw1]["admitted"])
        self.assertEqual(by_id[kw1]["reject_reason"], "")
        self.assertTrue(by_id[kw2]["admitted"])
        self.assertEqual(by_id[kw2]["reject_reason"], "")
        self.assertFalse(by_id[kw3]["admitted"])
        self.assertEqual(by_id[kw3]["reject_reason"], "max_items")

    def test_tail_deadline_after_format_without_restored_strips_vector_line(self):
        """Oracle-r3 #3: when deadline trips right after _format_block returns
        and restored is empty, block_text must still be recomputed without the
        deadline-rejected vector line."""
        self.rec.invalidate_vector_state()
        self._conn().execute("DELETE FROM embeddings")
        self._conn().execute("DELETE FROM turns")
        now = time.time()
        kw = self._insert("唯一关键词路由器配置又出问题了", "关键词回复", ts=now - 7200)
        vec = self._insert("完全无关的高分向量句子", "向量回复泄漏", ts=now - 3600)
        self._seed_embedding("turn", vec, [1.0] + [0.0] * 7)
        self._fill_recent(10)
        self._enable_vector(0.90, rerank=False)

        orig_format = self.rec._format_block

        def expire_after_format(cands, deadline):
            res = orig_format(cands, deadline)
            deadline.end = 0.0
            return res

        with mock.patch.object(self.rec.config, "recall_max_items", 2, create=True), \
             mock.patch.object(self.rec, "_format_block", side_effect=expire_after_format):
            blk = self.rec.memory_context_provider(
                self.PromptContext(user_text="唯一关键词路由器配置又出问题了", backend="agy"))
        self.assertIsNotNone(blk)
        self.assertIn("关键词回复", blk.text)
        self.assertNotIn("向量回复泄漏", blk.text)
        snap = self.rec.get_last_recall()
        by_id = {c["turn_id"]: c for c in snap["candidates"]}
        self.assertTrue(by_id[kw]["admitted"])
        self.assertEqual(by_id[kw]["reject_reason"], "")
        self.assertFalse(by_id[vec]["admitted"])
        self.assertEqual(by_id[vec]["reject_reason"], "deadline")

    def test_tail_deadline_restores_budget_evicted_keyword_after_vector_drop(self):
        """Round-4 should-fix: a protected keyword hit marked empty_budget by
        a higher-scoring vector in the first _format_block must be restored
        when tail deadline evicts that vector and frees budget."""
        self.rec.invalidate_vector_state()
        self._conn().execute("DELETE FROM embeddings")
        self._conn().execute("DELETE FROM turns")
        now = time.time()
        kw = self._insert("路由器配置甲乙丙丁", "最好回复", ts=now - 8000)
        vec_reply = "漏" * 26 + "ab"  # 80 UTF-8 bytes; keeps first block <= 240B
        vec = self._insert("完全无关的高分向量句", vec_reply, ts=now - 4000)
        self._seed_embedding("turn", vec, [1.0] + [0.0] * 7)
        self._fill_recent(10)
        self._enable_vector(0.95, rerank=False)

        orig_format = self.rec._format_block

        def expire_after_format(cands, deadline):
            res = orig_format(cands, deadline)
            deadline.end = 0.0
            return res

        with mock.patch.object(self.rec.config, "recall_budget_bytes", 240, create=True), \
             mock.patch.object(self.rec.config, "recall_max_items", 2, create=True), \
             mock.patch.object(self.rec, "_format_block", side_effect=expire_after_format):
            blk = self.rec.memory_context_provider(
                self.PromptContext(user_text="路由器配置甲乙丙丁", backend="agy"))
        self.assertIsNotNone(blk)
        self.assertIn("最好回复", blk.text)
        self.assertNotIn(vec_reply, blk.text)
        snap = self.rec.get_last_recall()
        by_id = {c["turn_id"]: c for c in snap["candidates"]}
        self.assertTrue(by_id[kw]["admitted"])
        self.assertEqual(by_id[kw]["reject_reason"], "")
        self.assertFalse(by_id[vec]["admitted"])
        self.assertEqual(by_id[vec]["reject_reason"], "deadline")

    def test_no_numpy_vector_hits_use_bounded_owner_filtered_scan(self):
        """Reviewer should-fix #3: no-numpy _vector_hits must go through the
        bounded (limit=512) python_candidates with owner_type filtering.
        """
        self._conn().execute("DELETE FROM embeddings")
        self._conn().execute("DELETE FROM turns")
        tid = self._insert("目标句", "回复")
        self._seed_embedding("turn", tid, [1.0] + [0.0] * 7)
        win = {"is_excluded": lambda tid_, ts, ep: False}
        calls = []
        real_pc = self.mv.python_candidates

        def spy(conn, model, dim, explicit_ids=None, limit=512, owner_type=None):
            calls.append((owner_type, limit))
            return real_pc(conn, model, dim, explicit_ids, limit, owner_type)

        out, fuzzy = {}, []
        with mock.patch.object(self.mv, "_get_np", lambda: None), \
             mock.patch.object(self.mv, "python_candidates", side_effect=spy):
            self.rec._vector_hits(
                self._conn(), [1.0] + [0.0] * 7, "turn", "fake-model", 8,
                win, time.time(), 90.0, "text_text", time.monotonic() + 5.0,
                fuzzy, out,
            )
        self.assertTrue(calls, "_vector_hits must call python_candidates on no-numpy path")
        self.assertTrue(all(ot == "turn" and lim == 512 for ot, lim in calls), calls)
        self.assertIn(tid, out)

    def test_keyword_locked_in_survives_vector_timeout(self):
        """O-4: vector failure keeps the keyword result (never empty)."""
        self._insert("路由器配置又出问题了", "回复")
        self._fill_recent(10)
        # Enable vector mode but make the embedder raise; keyword should win.
        class BrokenEmbedder:
            model_id = "m"
            dim = 8
            supports_image = False
            def embed_text(self, texts, timeout_s=None):
                raise RuntimeError("boom")
            def embed_image(self, path, mime, timeout_s=None):
                return None
        for p in (
            mock.patch.object(self.rec.config, "embed_provider", "gemini"),
            mock.patch.object(self.me, "get_embedder", lambda: BrokenEmbedder()),
        ):
            p.start(); self.addCleanup(p.stop)
        blk = self.rec.memory_context_provider(
            self.PromptContext(user_text="路由器配置又出问题了", backend="agy"))
        self.assertIsNotNone(blk)
        self.assertIn("路由器配置", blk.text)

    def test_tail_deadline_preserves_locked_keyword_candidate(self):
        """oracle #5: when vector/rerank/staging consume the remaining budget,
        a keyword candidate locked in BEFORE them must still be injected."""
        self.rec.invalidate_vector_state()
        self._conn().execute("DELETE FROM embeddings")
        self._conn().execute("DELETE FROM turns")
        self._insert("路由器配置又出问题了", "回复")
        self._fill_recent(10)
        # Vector mode with a slower deadline so the provider doesn't bail early.
        with mock.patch.object(self.rec.config, "embed_provider", "gemini"), \
             mock.patch.object(self.rec.config, "recall_timeout_s", 3.0):
            class SlowEmbedder:
                model_id = "m"; dim = 8; supports_image = False
                def embed_text(self, texts, timeout_s=None):
                    time.sleep(0.05)
                    return [[1.0] + [0.0] * 7]
                def embed_image(self, path, mime, timeout_s=None):
                    return None
            # Force dl to expire right before _format_block so the tail check
            # sees timed_out=True while the keyword row is already locked in.
            orig_stage = self.rec._stage_recalled_media
            def expire_before_stage(cands, generation, ctx):
                return None
            with mock.patch.object(self.me, "get_embedder", lambda: SlowEmbedder()), \
                 mock.patch.object(self.rec, "_stage_recalled_media", expire_before_stage):
                # Patch _format_block to trip the deadline at format time.
                orig_format = self.rec._format_block
                def expire_on_format(cands, deadline):
                    deadline.end = 0.0
                    return orig_format(cands, deadline)
                with mock.patch.object(self.rec, "_format_block", side_effect=expire_on_format):
                    blk = self.rec.memory_context_provider(
                        self.PromptContext(user_text="路由器配置又出问题了", backend="agy"))
        # The keyword hit was locked in before the forced timeout -> still here.
        self.assertIsNotNone(blk, "locked-in keyword hit must survive a late deadline")
        self.assertIn("路由器配置", blk.text)
        snap = self.rec.get_last_recall()
        self.assertTrue(any(c["admitted"] for c in snap["candidates"]))

    def test_stage_recalled_media_grok_mtime_and_symlink(self):
        """O-5/O-12: mtime=now-60 evades grok; mtime=now is scanned; symlink refused."""
        from wechatbridge.grok import _scan_grok_session_artifacts
        recall_dir = os.path.join(self.session, "recall")
        os.mkdir(recall_dir, 0o700)
        # Old-mtime file -> not a fresh artifact.
        old = os.path.join(recall_dir, "01_old.png")
        with open(old, "wb") as f:
            f.write(b"\x89PNG\r\n")
        now = time.time()
        os.utime(old, (now - 60, now - 60))
        found = _scan_grok_session_artifacts(self.session, since=now)
        paths = {p for _name, p in found}
        self.assertNotIn(old, paths)
        # Fresh-mtime file -> would be scanned (proves the scanner is live).
        fresh = os.path.join(recall_dir, "02_fresh.png")
        with open(fresh, "wb") as f:
            f.write(b"\x89PNG\r\n")
        found2 = _scan_grok_session_artifacts(self.session, since=now)
        self.assertIn(fresh, {p for _name, p in found2})
        os.unlink(fresh)
        os.unlink(old)
        # Symlink recall dir -> staging refuses and leaves no files.
        os.rmdir(recall_dir)
        outside = os.path.join(self.td.name, "outside")
        os.mkdir(outside)
        os.symlink(outside, recall_dir)
        tid = self._insert("历史图片", "回复")
        self._conn().execute(
            "DELETE FROM turns")
        tid = self._insert("历史图片", "回复")
        # Build a media row + inline image candidate.
        src = os.path.join(self.td.name, "sample.jpg")
        from PIL import Image
        Image.new("RGB", (40, 40), (200, 30, 30)).save(src, "JPEG")
        import hashlib
        with open(src, "rb") as _sf:
            sha = hashlib.sha256(_sf.read()).hexdigest()
        rel = self.ms.archive_media(src, self.media_root, sha)
        self._conn().execute(
            "INSERT INTO media(sha256,kind,mime,size,rel_path,dhash,first_seen,last_used) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (sha, "image", "image/jpeg", os.path.getsize(src), rel,
             self.ms.compute_image_dhash(src), time.time(), time.time()),
        )
        self._conn().execute("INSERT INTO turn_media(turn_id,sha256,ord) VALUES(?,?,0)", (tid, sha))
        self._fill_recent(10)
        from wechatbridge.media import MediaItem
        inbound = MediaItem(kind="image", local_path=src, sha256=sha)
        blk = self.rec.memory_context_provider(
            self.PromptContext(user_text="", backend="agy", media_items=[inbound]))
        self.assertIsNotNone(blk)  # pure-text fallback still injected
        self.assertNotIn("recall/", blk.text)  # symlink dir -> text only
        self.assertEqual(os.listdir(outside), [])  # symlink target untouched

    def test_five_backend_media_format(self):
        """Backend-aware rendering: @ for image CLIs, bare path for dsh."""
        # agy -> @ token; dsh -> bare path (no @); pig cap by inbound count.
        self.assertEqual(
            self.rec._effective_backend(self.PromptContext(user_text="x", backend="agy")), "agy")
        self.assertEqual(
            self.rec._effective_backend(self.PromptContext(user_text="x", backend="dsh")), "dsh")
        # A bare staged path renders without @ on dsh.
        self.assertNotIn("@recall/", self.rec._format_block(
            [{"ts": time.time(), "user_text": "h", "reply_text": "",
              "reason": "语义相关", "admitted": True,
              "recall_rel": "recall/01_abcdef012345.jpg", "recall_at": False}],
            self.rec._Deadline(seconds=5.0)))

    def test_live_gemini_embed_and_rerank(self):
        """Default-SKIPPED live key test; zero key text in output."""
        if not os.getenv("WECHATBRIDGE_GEMINI_API_KEY"):
            self.skipTest("live key not set")
        key = os.environ["WECHATBRIDGE_GEMINI_API_KEY"]
        e = self.me.GeminiEmbedder(
            key, "gemini-embedding-2", 768,
            "https://generativelanguage.googleapis.com/v1beta")
        vecs = e.embed_text(["血压药什么时候吃"], timeout_s=5.0)
        self.assertIsNotNone(vecs[0])
        self.assertEqual(len(vecs[0]), 768)
        # Live multimodal embed: a tiny in-memory JPEG, never written to disk.
        from PIL import Image
        import io as _io
        buf = _io.BytesIO()
        Image.new("RGB", (16, 16), (200, 30, 30)).save(buf, "JPEG")
        img_path = os.path.join(self.td.name, "live.jpg")
        with open(img_path, "wb") as f:
            f.write(buf.getvalue())
        img_vec = e.embed_image(img_path, "image/jpeg", timeout_s=5.0)
        if img_vec is not None:  # some keys lack multimodal quota
            self.assertEqual(len(img_vec), 768)
        # Live reranker on the known-relevant turn (Decision 1 + Flash-Lite).
        rr_dec = self.me.DecisionReranker(
            key, "gemini-decision-1",
            "https://generativelanguage.googleapis.com/v1beta")
        verdicts_dec = rr_dec.rerank_batch(
            "血压药什么时候吃",
            [{"id": "1", "user_snippet": "血压药什么时候吃",
              "reply_snippet": "医生说降压药早上饭后吃", "has_image": False}],
            timeout_s=5.0)
        self.assertEqual(verdicts_dec.get("1"), True)
        self.assertNotIn(key, str(verdicts_dec))
        rr = self.me.FlashLiteReranker(
            key, "gemini-flash-lite-latest",
            "https://generativelanguage.googleapis.com/v1beta")
        verdicts = rr.rerank_batch(
            "血压药什么时候吃",
            [{"id": "1", "user_snippet": "血压药什么时候吃",
              "reply_snippet": "医生说降压药早上饭后吃", "has_image": False}],
            timeout_s=5.0)
        self.assertIn("1", verdicts)
        self.assertNotIn(key, str(verdicts))


class TestV1190MemoryWave3(unittest.IsolatedAsyncioTestCase):
    """v1.19.0 wave 3: async vector ingest, /memory reindex, 5-backend E2E."""

    def setUp(self):
        from wechatbridge import (
            memory as mem, memory_embed as me, memory_recall as rec,
            memory_store as ms, memory_vector as mv, postrun, prompting,
            slash_meta as sm,
        )
        self.mem, self.me, self.rec = mem, me, rec
        self.ms, self.mv, self.sm = ms, mv, sm
        self.prompting, self.postrun = prompting, postrun
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.db = os.path.join(self.td.name, "memory.db")
        self.session = os.path.join(self.td.name, "session")
        os.makedirs(self.session, exist_ok=True)
        self.media_root = os.path.join(self.td.name, "media")
        os.makedirs(self.media_root, exist_ok=True)
        ms.close_all_memory_connections()
        self.addCleanup(ms.close_all_memory_connections)
        self.addCleanup(me.close_http_clients)
        ms.init_db(self.db)
        ms.get_connection(self.db)
        prompting.clear_context_providers()
        postrun.clear_post_run_hooks()
        self.addCleanup(prompting.clear_context_providers)
        self.addCleanup(postrun.clear_post_run_hooks)
        self.addCleanup(rec.invalidate_vector_state)
        self.addCleanup(lambda: setattr(mv, "_shutdown", False))
        self.addCleanup(lambda: setattr(mem, "_hooks_registered", False))
        self.addCleanup(mv.invalidate_cache)
        mv._shutdown = False
        mem._hooks_registered = False
        base = [
            mock.patch.object(ms, "memory_dir", lambda instance=None: self.td.name),
            mock.patch.object(ms, "db_path_for_instance", lambda instance=None: self.db),
            mock.patch.object(rec, "get_session_dir", lambda: self.session),
            mock.patch.object(rec.config, "session_base_dir", self.td.name),
            mock.patch.object(rec.config, "memory_enabled", True),
            mock.patch.object(mem.config, "memory_enabled", True),
            mock.patch.object(sm.config, "memory_enabled", True),
        ]
        for p in base:
            p.start()
            self.addCleanup(p.stop)
        self.ms.reset_epoch_floor()

    def _conn(self):
        return self.ms.get_connection()

    def _enable_vector_embedder(self, *, fail=False, daily_limit=0):
        class FakeEmbedder:
            model_id = "wave3-model"
            dim = 4
            supports_image = True

            def embed_text(self, texts, timeout_s=None):
                if fail:
                    raise RuntimeError("embed down")
                return [[0.25, 0.25, 0.25, 0.25] for _ in texts]

            def embed_image(self, path, mime, timeout_s=None):
                if fail:
                    return None
                return [0.5, 0.5, 0.0, 0.0]

        for p in (
            mock.patch.object(self.me.config, "embed_provider", "gemini"),
            mock.patch.object(self.me.config, "embed_daily_token_limit", daily_limit),
            mock.patch.object(self.me, "get_embedder", lambda: FakeEmbedder()),
        ):
            p.start()
            self.addCleanup(p.stop)

    def _payload(self, user_text="血压药什么时候吃", reply="医生说降压药早上饭后吃", media=()):
        return {
            "epoch": None, "ts": time.time(), "user_text": user_text,
            "reply_text": reply, "media": tuple(media), "instance": "default",
            "dedup_key": None, "backend": "agy", "model": "m",
            "status": "ok", "continued": False, "send_ok": True,
            "artifacts": "[]", "session_dir": self.session,
        }

    def test_async_vector_ingest_tolerance(self):
        """Embed failure/401/limit: text rows still land; vectors isolated."""
        self._enable_vector_embedder(fail=False)
        self.mem._ingest_turn_sync(self._payload())
        conn = self._conn()
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM turns").fetchone()[0], 1)
        self.assertGreaterEqual(
            conn.execute("SELECT COUNT(*) FROM embeddings WHERE owner_type='turn'").fetchone()[0], 1
        )
        # Now a failing embedder: the text row still commits, no vector, no raise.
        conn.execute("DELETE FROM turns")
        conn.execute("DELETE FROM embeddings")
        class FailEmbedder:
            model_id = "wave3-model"
            dim = 4
            supports_image = False
            def embed_text(self, texts, timeout_s=None):
                raise RuntimeError("401")
            def embed_image(self, path, mime, timeout_s=None):
                return None
        with mock.patch.object(self.me, "get_embedder", lambda: FailEmbedder()):
            self.mem._ingest_turn_sync(self._payload())
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM turns").fetchone()[0], 1)
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM embeddings WHERE owner_type='turn'").fetchone()[0], 0
        )

    def test_non_image_attachment_never_embeds_image(self):
        """Reviewer should-fix #2 / r3 must-fix #1: a kind='file' attachment
        must archive + record in turn_media and embed the turn text, but must
        never call embed_image."""
        from wechatbridge.media import MediaItem
        # Create a small file artifact to attach as kind='file'.
        fp = os.path.join(self.td.name, "notes.txt")
        with open(fp, "wb") as f:
            f.write(b"just some notes\n")
        calls = {"text": 0, "image": 0}

        class SpyEmbedder:
            model_id = "wave3-model"
            dim = 4
            supports_image = True

            def embed_text(self, texts, timeout_s=None):
                calls["text"] += 1
                return [[0.25, 0.25, 0.25, 0.25] for _ in texts]

            def embed_image(self, path, mime, timeout_s=None):
                calls["image"] += 1
                return [0.25, 0.25, 0.25, 0.25]

        self._enable_vector_embedder(fail=False)
        item = MediaItem(kind="file", local_path=fp, mime="text/plain")
        with mock.patch.object(self.me, "get_embedder", lambda: SpyEmbedder()):
            self.mem._ingest_turn_sync(self._payload(media=(item,)))
        conn = self._conn()
        # The file is still archived and linked; turn text embeds once,
        # while embed_image is never called.
        self.assertGreaterEqual(
            conn.execute("SELECT COUNT(*) FROM media WHERE kind='file'").fetchone()[0], 1)
        self.assertGreaterEqual(
            conn.execute("SELECT COUNT(*) FROM turn_media").fetchone()[0], 1)
        self.assertEqual(calls["text"], 1, "turn text embedding must actually run")
        self.assertEqual(calls["image"], 0, "non-image attachments must not call embed_image")

    def test_reindex_stop_interrupts(self):
        """/memory reindex stop signals the active job, and start obeys gate."""
        self._enable_vector_embedder(fail=False)
        # Starting with a real embedder must create a live job registered for
        # this db (not just return a truthy dict).
        started = self.mem.memory_reindex(stop=False)
        self.assertTrue(started.get("started"), started)
        with self.mv._jobs_lock:
            job = self.mv._jobs.get(os.path.abspath(self.db))
        self.assertIsNotNone(job)
        self.assertIsNotNone(job.get("thread"))
        # Stop must actually set the event on that registered job.
        stopped = self.mem.memory_reindex(stop=True)
        self.assertTrue(job["stop"].is_set())
        self.assertTrue(stopped.get("stopped") or stopped.get("stopping"))
        # Reaping the job ensures its thread actually exits before close.
        self.assertTrue(self.mv.stop_all_reindex_jobs(timeout_s=5.0))
        status = self.mv.get_reindex_status(self.db)
        self.assertFalse(status["running"])
        # Explicitly verify the reindex registry accepts a stop for this db.
        self.assertTrue(self.mv.stop_reindex(self.db)["stopping"])

    def test_memory_stats_shows_vector_usage_and_progress(self):
        """/memory stats and /recall status expose vector model/usage/progress."""
        self._enable_vector_embedder(fail=False, daily_limit=500000)
        self.mem._ingest_turn_sync(self._payload())
        stats = self.mem.memory_stats()
        self.assertEqual(stats["embed_model"], "wave3-model")
        self.assertEqual(stats["embed_dim"], 4)
        self.assertGreaterEqual(stats["indexed_turns"], 1)
        self.assertIn("token", self.sm._fmt_memory_stats(stats))
        self.assertIn("向量", self.sm._fmt_recall_status(self.mem.recall_status()))

    def test_forget_and_wipe_invalidate_vector_cache(self):
        """Forget / wipe drop the in-memory matrix before returning."""
        from wechatbridge import memory_recall as rec
        self._enable_vector_embedder(fail=False)
        self.mem._ingest_turn_sync(self._payload(user_text="独特的删除测试句"))
        # Populate the recall cache.
        rec.invalidate_vector_state()
        cache = rec._vector_state.cache or self.mv.VectorIndexCache()
        rec._vector_state.cache = cache
        self.mem.memory_forget("独特的删除测试句")
        self.assertEqual(self._conn().execute("SELECT COUNT(*) FROM turns").fetchone()[0], 0)
        self.assertEqual(
            self._conn().execute("SELECT COUNT(*) FROM embeddings WHERE owner_type='turn'").fetchone()[0], 0
        )
        self.assertIsNone(getattr(rec._vector_state, "cache", None))
        # Rebuild then wipe.
        self.mem._ingest_turn_sync(self._payload(user_text="另一条"))
        rec._vector_state.cache = self.mv.VectorIndexCache()
        self.mem.memory_wipe()
        self.assertIsNone(getattr(rec._vector_state, "cache", None))

    def test_run_reindex_respects_daily_limit_and_refreshes_cache(self):
        """reviewer #5 / oracle #3: reindex stops at the daily budget and a
        hot cache sees the freshly written vectors immediately."""
        # Two turns with NO embeddings yet.
        for i in range(2):
            self._conn().execute(
                "INSERT INTO turns(ts,epoch,user_text,reply_text) VALUES(?,1,?,?)",
                (time.time() - 7200, f"待补算句{i}", "回复"),
            )
        self._enable_vector_embedder(fail=False)
        # Daily limit already exhausted -> reindex must stop before any row.
        with mock.patch.object(self.me.config, "embed_daily_token_limit", 1), \
             mock.patch.object(self.me, "can_spend_tokens", lambda conn: False):
            result = self.mv.run_reindex_sync(db_path=self.db)
        self.assertEqual(result["processed"], 0)
        self.assertTrue(result["interrupted"])
        # Now allow spending: reindex writes rows AND refreshes a hot cache.
        key = (os.path.abspath(self.db), "turn", "wave3-model", 4)
        cache = self.mv.VectorIndexCache()
        with mock.patch.object(self.me, "can_spend_tokens", lambda conn: True):
            result = self.mv.run_reindex_sync(db_path=self.db)
        self.assertEqual(result["processed"], 2)
        self.assertGreaterEqual(
            self._conn().execute("SELECT COUNT(*) FROM embeddings").fetchone()[0], 2)
        hits = cache.search_top_k(key, [0.25, 0.25, 0.25, 0.25], k=10)
        self.assertGreaterEqual(len(hits), 2, "hot cache must see reindexed rows")
        cache.invalidate_cache()

    def test_teardown_waits_for_inflight_ingest(self):
        """oracle #4: teardown must not close clients/connections while a
        background vector ingest thread is still running."""
        self.mem.setup_memory()
        self.addCleanup(lambda: setattr(self.mem, "_hooks_registered", False))
        entered = threading.Event()
        release = threading.Event()
        closed = threading.Event()

        class BlockingEmbedder:
            model_id = "block-model"; dim = 4; supports_image = False
            def embed_text(self, texts, timeout_s=None):
                entered.set()
                release.wait(5)
                return [[0.25, 0.25, 0.25, 0.25] for _ in texts]
            def embed_image(self, path, mime, timeout_s=None):
                return None

        with mock.patch.object(self.me.config, "embed_provider", "gemini"), \
             mock.patch.object(self.me, "get_embedder", lambda: BlockingEmbedder()):
            t = threading.Thread(
                target=lambda: self.mem._ingest_turn_sync(self._payload()), daemon=True)
            t.start()
            self.assertTrue(entered.wait(5))
            # Start teardown in another thread: it must BLOCK in wait_for_ingest
            # rather than closing connections under the live embed call.
            def do_teardown():
                self.mem.teardown_memory()
                closed.set()
            td = threading.Thread(target=do_teardown, daemon=True)
            td.start()
            self.assertFalse(closed.wait(0.3), "teardown must wait for in-flight ingest")
            release.set()
            self.assertTrue(closed.wait(5))
            t.join(5)
        self.assertFalse(t.is_alive())
        td.join(timeout=5)
        self.assertFalse(td.is_alive())
        self.assertEqual(self.mem._ingest_inflight, 0)

    async def _five_backend_e2e(self, backend):
        """No /new: early topic -> 31min + 11 turns -> rephrase -> recall block."""
        from wechatbridge import main as mm
        from wechatbridge.postrun import start_background_worker, shutdown_background
        from wechatbridge.result import RunResult, RunStatus
        from wechatbridge.prompting import PromptContext

        # Fresh provider/hook + vector cache for each backend (subTests share
        # this test instance, so stale caches from a prior backend must drop).
        self.prompting.clear_context_providers()
        self.postrun.clear_post_run_hooks()
        self.mem._hooks_registered = False
        self.rec.invalidate_vector_state()
        self.mv.invalidate_cache()
        seen_prompts = []

        def fake_effective(ctx):
            return backend

        # Deterministic vector mode so the rephrased query semantically hits
        # the early topic (no /new, no live key; cosine 0.81 -> direct admit).
        import math as _m
        _cos = 0.81
        _qvec = [_cos, _m.sqrt(1 - _cos * _cos), 0.0, 0.0]  # unit, dot with [1,0,..]=0.81

        class FakeEmbedder:
            model_id = "e2e-model"
            dim = 4
            supports_image = False
            def embed_text(self, texts, timeout_s=None):
                return [list(_qvec) for _ in texts]
            def embed_image(self, path, mime, timeout_s=None):
                return None

        async def fake_llm(prompt):
            seen_prompts.append(prompt)
            return RunResult(text="回复", status=RunStatus.OK)

        patches = [
            mock.patch.object(mm, "_run_llm", new=AsyncMock(side_effect=fake_llm)),
            mock.patch.object(mm, "flush_pending_replies", new=AsyncMock()),
            mock.patch.object(mm, "maybe_notify_admin", new=AsyncMock()),
            mock.patch.object(mm, "send_to_user", new=AsyncMock(return_value=SendResult.OK)),
            mock.patch.object(mm, "send_artifacts_back", new=AsyncMock()),
            mock.patch.object(mm, "load_prefs", return_value={"backend": backend}),
            mock.patch.object(mm, "_get_backend", return_value=backend),
            mock.patch.object(mm.config, "confirm_keywords", []),
            mock.patch.object(mm.config, "progress_notice", False),
            mock.patch.object(self.rec.config, "memory_enabled", True),
            mock.patch.object(self.rec.config, "embed_provider", "gemini"),
            mock.patch.object(self.rec.config, "recall_rerank_enabled", False),
            mock.patch.object(self.rec, "_effective_backend", fake_effective),
            mock.patch.object(self.me, "get_embedder", lambda: FakeEmbedder()),
            mock.patch.object(self.me, "get_reranker", lambda: None),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

        # Seed a matching embedding for the early turn after it is ingested.
        self._conn().execute("DELETE FROM turns")
        early_id = self._conn().execute(
            "INSERT INTO turns(ts,epoch,user_text,reply_text) VALUES(?,?,?,?)",
            (time.time() - 31 * 60, 1, "静安寺本帮菜老吉士餐厅很好吃", "是"),
        ).lastrowid
        self._conn().execute(
            "INSERT OR REPLACE INTO embeddings(owner_type,owner_id,model,dim,vec,created) "
            "VALUES('turn',?,?,?,?,?)",
            (str(early_id), "e2e-model", 4, self.me.pack_f32([1.0, 0.0, 0.0, 0.0], 4), time.time()),
        )
        self.mem.setup_memory()
        start_background_worker(maxsize=64)
        self.addCleanup(lambda: self.mem._hooks_registered and self.mem.teardown_memory())

        async def send(text):
            await mm.process_message(self._client(), {
                "from_user_id": "u", "context_token": "c",
                "item_list": [{"type": 1, "text_item": {"text": text}}],
            })

        # The early turn is seeded above at 31 minutes ago; fill the recent
        # window with 11 unrelated turns so it slides out of the recent range.
        for i in range(11):
            await send(f"无关话题{i}")
        await shutdown_background(timeout=2.0)
        seen_prompts.clear()
        await send("之前说的那家本帮菜餐厅叫什么")
        await shutdown_background(timeout=2.0)
        self.assertTrue(seen_prompts, "no prompt reached backend")
        final_prompt = seen_prompts[-1]
        self.assertIn("[可能相关的历史", final_prompt, f"{backend} prompt lacked recall block")
        # No /new was sent: epoch stays 1 for every turn.
        self.assertEqual(self.ms.current_epoch(self._conn()), 1)
        return final_prompt

    def _client(self):
        client = MagicMock()
        client.state = MagicMock()
        client.state.baseurl = "https://x"
        client.state.bot_token = "t"
        client._reply_to_user = "u"
        client.send_message = AsyncMock(return_value=True)
        return client

    def test_five_backend_recall_staging_uses_real_backend(self):
        """reviewer #4: real _effective_backend + staged media across all five
        backends. Image-capable CLIs get @recall/, dsh gets a text-only path.
        Does NOT mock _effective_backend (it resolves via ctx.backend)."""
        from PIL import Image
        import hashlib
        src = os.path.join(self.td.name, "backend.jpg")
        Image.new("RGB", (24, 24), (30, 200, 40)).save(src, "JPEG")
        with open(src, "rb") as f:
            sha = hashlib.sha256(f.read()).hexdigest()
        rel = self.ms.archive_media(src, self.media_root, sha)
        tid = self._conn().execute(
            "INSERT INTO turns(ts,epoch,user_text,reply_text) VALUES(?,?,?,?)",
            (time.time() - 7200, 1, "自行车打气筒在哪里买的", " Zimmermann 品牌"),
        ).lastrowid
        self._conn().execute(
            "INSERT INTO media(sha256,kind,mime,size,rel_path,dhash,first_seen,last_used) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (sha, "image", "image/jpeg", os.path.getsize(src), rel,
             self.ms.compute_image_dhash(src), time.time(), time.time()),
        )
        self._conn().execute("INSERT INTO turn_media(turn_id,sha256,ord) VALUES(?,?,0)", (tid, sha))
        for i in range(11):
            self._conn().execute(
                "INSERT INTO turns(ts,epoch,user_text,reply_text) VALUES(?,?,?,?)",
                (time.time() - 5 + i * 0.01, 1, f"噪声{i}", "回"),
            )
        from wechatbridge.media import MediaItem
        inbound = MediaItem(kind="image", local_path=src, sha256=sha)
        for backend in ("agy", "grok", "codex", "dsh", "pig"):
            with self.subTest(backend=backend):
                # Each provider call cleans recall/; fresh session dir per backend
                # keeps the assertions independent.
                recall_dir = os.path.join(self.session, "recall")
                if os.path.isdir(recall_dir):
                    for n in os.listdir(recall_dir):
                        os.unlink(os.path.join(recall_dir, n))
                with mock.patch.object(self.rec.config, "memory_enabled", True), \
                     mock.patch.object(self.rec.config, "embed_provider", "none"), \
                     mock.patch.object(self.rec, "get_session_dir", lambda: self.session):
                    blk = self.rec.memory_context_provider(
                        self.rec.PromptContext(
                            user_text="自行车打气筒在哪里买的", backend=backend,
                            media_items=[inbound]))
                self.assertIsNotNone(blk, f"{backend}: recall block missing")
                if backend == "dsh":
                    self.assertNotIn("@recall/", blk.text)
                    self.assertIn("媒体路径", blk.text)
                else:
                    self.assertIn("@recall/", blk.text)
                    self.assertIn("历史附图", blk.text)

    async def test_five_backend_no_new_e2e(self):
        """§4: agy/grok/codex/dsh/pig all inject recall without /new."""
        for backend in ("agy", "grok", "codex", "dsh", "pig"):
            with self.subTest(backend=backend):
                self._conn().execute("DELETE FROM turns")
                self._conn().execute("DELETE FROM embeddings")
                prompt = await self._five_backend_e2e(backend)
                self.assertIn("老吉士", prompt)
                if backend == "dsh":
                    self.assertNotIn("@recall/", prompt)
                else:
                    self.assertIn("可能相关的历史", prompt)

    async def test_dsh_dual_memory_no_duplicate_injection(self):
        """Oracle #10: a dsh window turn and the persistent layer must not
        both inject the same turn into one prompt."""
        # The persistent layer excludes the recent window (last 10 turns / 30
        # min); dsh's own jsonl owns that window. Assert a turn inside the
        # window is rejected by the persistent recall as excluded_recent.
        tid = self._insert_recent("窗口内重复标记XYZZY")
        with mock.patch.object(self.rec.config, "memory_enabled", True), \
             mock.patch.object(self.rec.config, "embed_provider", "none"):
            blk = self.rec.memory_context_provider(
                self.rec.PromptContext(user_text="窗口内重复标记XYZZY", backend="dsh"))
        snap = self.rec.get_last_recall()
        # The persistent layer MUST reject a recent-window turn as
        # excluded_recent (dsh's own jsonl owns that window). No blanket
        # ``blk is None`` escape: a keyword miss for another reason is a fail.
        self.assertIsNotNone(snap.get("candidates"))
        self.assertTrue(any(
            c.get("reject_reason") == "excluded_recent" for c in snap["candidates"]
        ), snap)

    def _insert_recent(self, text):
        return self._conn().execute(
            "INSERT INTO turns(ts,epoch,user_text,reply_text) VALUES(?,?,?,?)",
            (time.time(), 1, text, "回复"),
        ).lastrowid

    def test_cross_modal_and_failure_degradation(self):
        """§4: cross-modal image->text / text->image + full failure degrade."""
        from wechatbridge.prompting import PromptContext
        from wechatbridge.media import MediaItem
        from PIL import Image
        import hashlib

        img = Image.new("RGB", (32, 32), (220, 30, 30))
        src = os.path.join(self.td.name, "red.png")
        img.save(src, "PNG")
        with open(src, "rb") as _sf:
            sha = hashlib.sha256(_sf.read()).hexdigest()
        rel = self.ms.archive_media(src, self.media_root, sha)
        tid = self._conn().execute(
            "INSERT INTO turns(ts,epoch,user_text,reply_text) VALUES(?,?,?,?)",
            (time.time() - 7200, 1, "一张纯红色的图片", "看到了"),
        ).lastrowid
        self._conn().execute(
            "INSERT INTO media(sha256,kind,mime,size,rel_path,dhash,first_seen,last_used) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (sha, "image", "image/png", os.path.getsize(src), rel,
             self.ms.compute_image_dhash(src), time.time(), time.time()),
        )
        self._conn().execute("INSERT INTO turn_media(turn_id,sha256,ord) VALUES(?,?,0)", (tid, sha))
        # Push the historical turn outside the recent-10 window.
        for i in range(11):
            self._conn().execute(
                "INSERT INTO turns(ts,epoch,user_text,reply_text) VALUES(?,?,?,?)",
                (time.time() - 5 + i * 0.01, 1, f"近期噪声{i}", "回"),
            )
        # text->image: the query has ZERO word overlap with the historical
        # sentence ("一张纯红色的图片"), so the keyword path cannot admit it.
        # cosine 0.42 lands in [0.40, 0.58): only the cross-modal vector path
        # (high=0.40) can directly admit the media-linked turn. This guards
        # against the old false-green where "红色的图片" was a 100% substring.
        self._seed_cross_vec("media", sha, 0.42)
        self.rec.invalidate_vector_state()
        self._enable_vector_wave3(0.42)
        with mock.patch.object(self.rec.config, "memory_enabled", True), \
             mock.patch.object(self.rec.config, "recall_min_coverage", 0.99, create=True), \
             mock.patch.object(self.rec.config, "recall_vec_cross_high", 0.40, create=True), \
             mock.patch.object(self.rec.config, "recall_vec_cross_low", 0.33, create=True), \
             mock.patch.object(self.rec, "get_session_dir", lambda: self.session):
            blk = self.rec.memory_context_provider(
                PromptContext(user_text="夕阳暖色调", backend="agy"))
        self.assertIsNotNone(blk, "text->image cross-modal recall must hit")
        self.assertIn("可能相关的历史", blk.text)
        snap = self.rec.get_last_recall()
        self.assertTrue(any(
            c.get("modality") == "cross" and c.get("admitted") is True
            for c in snap["candidates"]
        ), "text->image must be admitted via the cross-modal vector path: %r" % (
            snap["candidates"],))

        # image->text: an INBOUND image whose dHash is >6 from the archived
        # image (so dHash cannot admit it), embedding to cosine 0.42 against a
        # TURN vector -> admitted solely via the cross-modal vector path.
        self.rec.invalidate_vector_state()
        self._conn().execute("DELETE FROM embeddings")
        self._seed_cross_vec("turn", tid, 0.42)
        self._enable_vector_wave3(0.42)
        # A non-uniform checkerboard gives a dHash far from a solid-color image.
        inbound_img = Image.new("RGB", (32, 32), (255, 255, 255))
        px = inbound_img.load()
        for yy in range(32):
            for xx in range(32):
                px[xx, yy] = (0, 0, 0) if (xx // 4 + yy // 4) % 2 else (255, 255, 255)
        inbound_src = os.path.join(self.td.name, "checker.png")
        inbound_img.save(inbound_src, "PNG")
        self.assertGreater(
            self.ms.hamming_hex(
                self.ms.compute_image_dhash(inbound_src),
                self.ms.compute_image_dhash(src)), 6,
            "inbound image must be visually distinct from the archived one",
        )
        inbound = MediaItem(kind="image", local_path=inbound_src, sha256="inbound-green")
        with mock.patch.object(self.rec.config, "memory_enabled", True), \
             mock.patch.object(self.rec, "get_session_dir", lambda: self.session):
            blk_img = self.rec.memory_context_provider(
                PromptContext(user_text="", backend="agy", media_items=[inbound]))
        self.assertIsNotNone(blk_img, "image->text cross-modal recall must hit")
        self.assertIn("可能相关的历史", blk_img.text)
        snap_img = self.rec.get_last_recall()
        self.assertTrue(any(
            c.get("modality") == "cross" and c.get("admitted") is True
            for c in snap_img["candidates"]
        ), "image->text must be admitted via the cross-modal vector path: %r" % (
            snap_img["candidates"],))

        # Failure degradation: broken embedder -> keyword path still works.
        self._conn().execute(
            "INSERT INTO turns(ts,epoch,user_text,reply_text) VALUES(?,?,?,?)",
            (time.time() - 7200, 1, "路由器配置又出问题了", "回复"),
        )
        class Broken:
            model_id = "m"; dim = 4; supports_image = False
            def embed_text(self, texts, timeout_s=None):
                raise RuntimeError("401")
            def embed_image(self, path, mime, timeout_s=None):
                return None
        with mock.patch.object(self.rec.config, "memory_enabled", True), \
             mock.patch.object(self.rec.config, "embed_provider", "gemini"), \
             mock.patch.object(self.me, "get_embedder", lambda: Broken()):
            blk2 = self.rec.memory_context_provider(
                PromptContext(user_text="路由器配置又出问题了", backend="agy"))
        self.assertIsNotNone(blk2)
        self.assertIn("路由器配置", blk2.text)

    def _seed_cross_vec(self, owner_type, owner_id, cosine):
        q = [1.0, 0.0, 0.0, 0.0]
        self._conn().execute(
            "INSERT OR REPLACE INTO embeddings(owner_type,owner_id,model,dim,vec,created) "
            "VALUES(?,?,?,?,?,?)",
            (owner_type, str(owner_id), "fake-model", 4,
             self.me.pack_f32(q, 4), time.time() - 7200),
        )

    def _enable_vector_wave3(self, cosine, rerank=False, verdict=None):
        import math as _m
        q = [cosine, _m.sqrt(max(0.0, 1 - cosine * cosine)), 0.0, 0.0]
        class FE:
            model_id = "fake-model"; dim = 4; supports_image = True
            def embed_text(self, texts, timeout_s=None):
                return [list(q) for _ in texts]
            def embed_image(self, path, mime, timeout_s=None):
                return list(q)
        patches = [
            mock.patch.object(self.rec.config, "embed_provider", "gemini"),
            mock.patch.object(self.rec.config, "recall_rerank_enabled", rerank),
            mock.patch.object(self.me, "get_embedder", lambda: FE()),
            mock.patch.object(self.me, "get_reranker", lambda: None),
        ]
        for p in patches:
            p.start(); self.addCleanup(p.stop)


class TestV1190ImageInlineFd(unittest.TestCase):
    """Falsifier should-fix #4: _image_inline_data fd ownership."""

    def setUp(self):
        from wechatbridge import memory_embed as me
        self.me = me
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)

    def test_non_regular_file_does_not_leak_fd(self):
        path = os.path.join(self.td.name, "a_dir")
        os.makedirs(path)
        before = set(os.listdir("/proc/self/fd"))
        for _ in range(20):
            self.assertIsNone(self.me._image_inline_data(path, "image/jpeg"))
        after = set(os.listdir("/proc/self/fd"))
        self.assertEqual(
            len(after), len(before),
            "non-regular files must not leak descriptors: %s -> %s" % (
                sorted(before), sorted(after)),
        )

    def test_read_error_does_not_double_close_fd(self):
        path = os.path.join(self.td.name, "img.png")
        with open(path, "wb") as f:
            f.write(b"\x89PNG\r\n\x1a\n")
        real_close = os.close
        opened = []
        close_calls = []
        me_mod = self.me

        class FakeFile:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                # fdopen(closefd=True) closes the fd when the with-body exits.
                me_mod.os.close(opened[0])
                return False

            def read(self, n):
                raise OSError("read boom")

        def fake_fdopen(fd, mode, closefd=True):
            opened.append(fd)
            return FakeFile()

        def counting_close(fd):
            close_calls.append(fd)
            return real_close(fd)

        with mock.patch.object(me_mod.os, "fdopen", fake_fdopen), \
             mock.patch.object(me_mod.os, "close", counting_close):
            self.assertIsNone(self.me._image_inline_data(path, "image/png"))
        self.assertEqual(len(opened), 1)
        self.assertEqual(
            close_calls.count(opened[0]), 1,
            "fd %d must be closed exactly once, got %r" % (opened[0], close_calls),
        )

    def test_image_inline_data_tiny_png_low_tracemalloc_peak(self):
        import tracemalloc
        from PIL import Image

        path = os.path.join(self.td.name, "tiny.png")
        Image.new("RGB", (4, 4), (10, 20, 30)).save(path, format="PNG")
        tracemalloc.start()
        try:
            inline = self.me._image_inline_data(path, "image/png")
            _cur, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        self.assertIsNotNone(inline)
        self.assertEqual(inline[0], "image/png")
        self.assertLess(peak, 512 * 1024, f"peak={peak} bytes exceeded 512 KiB")

        # Files larger than _GEMINI_IMAGE_HARD_MAX_BYTES return None via fstat guard.
        big_path = os.path.join(self.td.name, "oversized.png")
        with open(big_path, "wb") as f:
            f.truncate(self.me._GEMINI_IMAGE_HARD_MAX_BYTES + 1)
        self.assertIsNone(self.me._image_inline_data(big_path, "image/png"))


class TestV1191RefMsgIdLookup(unittest.IsolatedAsyncioTestCase):
    """v1.19.1: instance-scoped msg_id lookup for WeChat type=0 ref_msg."""

    def setUp(self):
        from wechatbridge import config as cfg_mod
        from wechatbridge import ref_index as ri

        self.cfg_mod = cfg_mod
        self.ri = ri
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.session_dir = os.path.join(self.td.name, "session")
        os.makedirs(self.session_dir, mode=0o700, exist_ok=True)
        ri.clear_ref_index_cache()
        self.addCleanup(ri.clear_ref_index_cache)
        patches = [
            mock.patch.object(
                cfg_mod, "_instance_data_dir_for",
                lambda inst: os.path.join(self.td.name, "data", inst),
            ),
            mock.patch.object(cfg_mod.config, "instance", "inst-v1191"),
            mock.patch("wechatbridge.main.get_session_dir", lambda: self.session_dir),
            mock.patch("wechatbridge.ref_index._orig_get_session_dir", lambda: self.session_dir),
            mock.patch("wechatbridge.message_flow.get_session_dir", lambda: self.session_dir),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def _quote_msg(self, ref_mid: str, text: str = "追问", *, top_level: bool = False) -> dict:
        if top_level:
            return {
                "from_user_id": "u1",
                "context_token": "ctx-q",
                "item_list": [{"type": 1, "text_item": {"text": text}}],
                "ref_msg": {"msg_id": ref_mid},
            }
        return {
            "from_user_id": "u1",
            "context_token": "ctx-q",
            "item_list": [{
                "type": 1,
                "msg_id": "v1:4013513358733545072",
                "ref_msg": {
                    "message_item": {
                        "type": 0,
                        "create_time_ms": 1796547099000,
                        "update_time_ms": 1796547099000,
                        "is_completed": True,
                        "msg_id": ref_mid,
                        "button_item_list": [],
                        "at_bot_username_list": [],
                    }
                },
                "text_item": {"text": text},
            }],
        }

    def _make_ilink_client(self, resp_factory):
        from wechatbridge.ilink import ILinkClient

        client = ILinkClient()
        client.state.baseurl = "https://ilink.invalid"
        client.state.bot_token = "bot-tok"
        client.http_client.post = AsyncMock(side_effect=resp_factory)
        return client

    def _ok_resp(self, payload: dict):
        r = MagicMock()
        r.raise_for_status = MagicMock()
        r.json.return_value = payload
        return r

    def test_1_real_capture_type0_lookup_and_direct_precedence(self):
        from wechatbridge.message_flow import _extract_msg_parts, _extract_ref_text

        self.ri.record_ref_message("7535264684780301960", "这是机器人之前回复的内容")
        msg = self._quote_msg("7535264684780301960", "你能看到我的引用吗？")
        self.assertEqual(_extract_ref_text(msg), "这是机器人之前回复的内容")
        self.assertEqual(_extract_msg_parts(msg)[10], "这是机器人之前回复的内容")

        # Direct text_item/title still wins over msg_id index when both exist.
        msg_direct = {
            "item_list": [{
                "type": 1,
                "ref_msg": {
                    "message_item": {
                        "type": 1,
                        "msg_id": "7535264684780301960",
                        "text_item": {"text": "直接下发的原文"},
                    }
                },
                "text_item": {"text": "收到"},
            }]
        }
        self.assertEqual(_extract_ref_text(msg_direct), "直接下发的原文")

    async def test_2_chunked_reply_and_media_record_individual_msg_ids(self):
        from wechatbridge.ilink import SendResult
        from wechatbridge.message_flow import _extract_ref_text

        seq = iter([
            self._ok_resp({"ret": -1, "message_id": "chunk_1"}),
            self._ok_resp({"ret": -1, "message_id": "chunk_2"}),
            self._ok_resp({"ret": 0, "message_id": "chunk_3"}),
            self._ok_resp({"ret": 0, "message_id": "img_1"}),
            self._ok_resp({"ret": 0, "message_id": "file_1"}),
        ])
        client = self._make_ilink_client(lambda *a, **kw: next(seq))
        try:
            with mock.patch.object(self.cfg_mod.config, "message_chunk_chars", 15):
                res = await client.send_message(
                    "u1",
                    "第一段消息内容较长。\n\n第二段精确片段在这里。\n\n第三段消息结尾收束。",
                    "ctx1",
                    client.state.baseurl,
                    client.state.bot_token,
                )
            self.assertIs(res, SendResult.OK)
            self.assertEqual(
                _extract_ref_text(self._quote_msg("chunk_2")),
                "第二段精确片段在这里。",
            )
            self.assertEqual(
                _extract_ref_text(self._quote_msg("chunk_1")),
                "第一段消息内容较长。",
            )
            await client.send_media_message(
                "u1", client.state.baseurl, client.state.bot_token, "ctx1",
                {"type": 2, "image_item": {"media": {}}},
            )
            await client.send_media_message(
                "u1", client.state.baseurl, client.state.bot_token, "ctx1",
                {"type": 4, "file_item": {"file_name": "report.pdf", "media": {}}},
            )
            self.assertEqual(_extract_ref_text(self._quote_msg("img_1")), "[图片]")
            self.assertEqual(_extract_ref_text(self._quote_msg("file_1")), "[文件] report.pdf")
        finally:
            await client.http_client.aclose()

    async def test_3_inbound_self_quote_single_and_batch(self):
        from wechatbridge import main as mm
        from wechatbridge.ilink import SendResult
        from wechatbridge.message_flow import _extract_ref_text

        client = MagicMock()
        client.state = MagicMock()
        client.state.baseurl = "https://x"
        client.state.bot_token = "t"

        async def _gate(_c, _u, _ctx, _p, **_kw):
            return "ok", []

        with mock.patch.object(mm.config, "progress_notice", False), \
             mock.patch.object(mm, "flush_pending_replies", new=AsyncMock()), \
             mock.patch.object(mm, "maybe_notify_admin", new=AsyncMock()), \
             mock.patch.object(mm, "send_artifacts_back", new=AsyncMock()), \
             mock.patch.object(mm, "gate_and_run", side_effect=_gate), \
             mock.patch.object(mm, "send_to_user", new=AsyncMock(return_value=SendResult.OK)):
            # Single message with both top-level message_id and item.msg_id (v1:...)
            await mm._process_message_body(client, {
                "from_user_id": "u1",
                "context_token": "c1",
                "message_id": "top_901",
                "item_list": [{
                    "type": 1,
                    "msg_id": "v1:901",
                    "text_item": {"text": "用户单条历史提问"},
                    "ref_msg": {"title": "上上条引用"},
                }],
            })
            # Multi-message batch (text + voice)
            await mm._process_batch_body(client, [
                {
                    "from_user_id": "u1",
                    "context_token": "c2",
                    "message_id": "batch_top_1",
                    "item_list": [{"type": 1, "msg_id": "v1:batch1", "text_item": {"text": "批量第一条"}}],
                },
                {
                    "from_user_id": "u1",
                    "context_token": "c3",
                    "message_id": "batch_top_2",
                    "item_list": [{"type": 3, "msg_id": "v1:batch2", "voice_item": {"text": "语音内容"}}],
                },
            ])

        self.assertEqual(_extract_ref_text(self._quote_msg("top_901")), "用户单条历史提问")
        self.assertEqual(_extract_ref_text(self._quote_msg("v1:901")), "用户单条历史提问")
        self.assertEqual(_extract_ref_text(self._quote_msg("batch_top_1")), "批量第一条")
        self.assertEqual(_extract_ref_text(self._quote_msg("v1:batch1")), "批量第一条")
        self.assertEqual(_extract_ref_text(self._quote_msg("v1:batch2")), "[语音] 语音内容")

    def test_4_restart_persistence_and_hot_cache_no_disk_io(self):
        self.ri.record_ref_message("p-1", "重启后也要能查到")
        # Hot cache hit must not perform disk I/O
        with mock.patch.object(self.ri.os, "open", side_effect=AssertionError("disk read on hot hit")):
            self.assertEqual(self.ri.lookup_ref_message("p-1"), "重启后也要能查到")

        # Simulate process restart by clearing in-memory cache
        self.ri.clear_ref_index_cache()
        self.assertEqual(self.ri.lookup_ref_message("p-1"), "重启后也要能查到")

    def test_5_bounded_eviction_moves_updates_to_tail(self):
        with mock.patch.object(self.ri, "MAX_ENTRIES", 5):
            for i in range(1, 8):
                self.ri.record_ref_message(f"id-{i}", f"text-{i}")
            self.assertEqual(self.ri.lookup_ref_message("id-1"), "")
            self.assertEqual(self.ri.lookup_ref_message("id-2"), "")
            self.assertEqual(self.ri.lookup_ref_message("id-3"), "text-3")
            # Updating id-3 moves it to tail, so adding id-8 evicts id-4 instead.
            self.ri.record_ref_message("id-3", "text-3-updated")
            self.ri.record_ref_message("id-8", "text-8")
            self.assertEqual(self.ri.lookup_ref_message("id-4"), "")
            self.assertEqual(self.ri.lookup_ref_message("id-3"), "text-3-updated")
            self.assertEqual(self.ri.lookup_ref_message("id-8"), "text-8")

    def test_6_miss_and_corrupt_or_oversized_degrade_silently(self):
        from wechatbridge.message_flow import _extract_ref_text

        self.assertEqual(self.ri.lookup_ref_message("unknown-id"), "")
        self.assertEqual(_extract_ref_text(self._quote_msg("unknown-id")), "")
        self.assertEqual(_extract_ref_text(self._quote_msg("unknown-top", top_level=True)), "")

        # Corrupt JSON
        idx_path = self.cfg_mod.config.instance_path("ref_index")
        os.makedirs(os.path.dirname(idx_path), mode=0o700, exist_ok=True)
        with open(idx_path, "w", encoding="utf-8") as f:
            f.write("{corrupt-json")
        self.ri.clear_ref_index_cache()
        self.assertEqual(self.ri.lookup_ref_message("any"), "")

        # Non-regular file (directory) must not leak file descriptors
        os.unlink(idx_path)
        os.makedirs(idx_path)
        before_fds = set(os.listdir("/proc/self/fd"))
        for _ in range(10):
            self.ri.clear_ref_index_cache()
            self.assertEqual(self.ri.lookup_ref_message("any"), "")
        after_fds = set(os.listdir("/proc/self/fd"))
        self.assertEqual(len(after_fds), len(before_fds))

        # Oversized file (> _MAX_INDEX_FILE_BYTES) degrades silently without
        # poisoning hot cache or overwriting the existing file on write.
        os.rmdir(idx_path)
        oversized_len = self.ri._MAX_INDEX_FILE_BYTES + 1
        with open(idx_path, "wb") as f:
            f.write(b"x" * oversized_len)
        self.ri.clear_ref_index_cache()
        self.assertEqual(self.ri.lookup_ref_message("any"), "")
        self.assertNotIn(os.path.realpath(idx_path), self.ri._caches)
        self.assertFalse(self.ri.record_ref_message("new-id", "should-not-overwrite"))
        self.assertEqual(os.path.getsize(idx_path), oversized_len)

        # (a) Non-UTF-8 corrupt bytes degrade cleanly and self-heal on next record
        with open(idx_path, "wb") as f:
            f.write(b"\xff\xfe\xfd")
        self.ri.clear_ref_index_cache()
        self.assertEqual(self.ri.lookup_ref_message("any"), "")
        self.assertTrue(self.ri.record_ref_message("healed-1", "损坏后自动自愈"))
        self.ri.clear_ref_index_cache()
        self.assertEqual(self.ri.lookup_ref_message("healed-1"), "损坏后自动自愈")

        # Transient OSError during load must neither cache empty nor overwrite file
        self.ri.clear_ref_index_cache()
        with mock.patch.object(self.ri.os, "open", side_effect=PermissionError("transient")):
            self.assertEqual(self.ri.lookup_ref_message("healed-1"), "")
            self.assertNotIn(os.path.realpath(idx_path), self.ri._caches)
            self.assertFalse(self.ri.record_ref_message("other-id", "must-not-clobber"))
        self.assertEqual(self.ri.lookup_ref_message("healed-1"), "损坏后自动自愈")

    def test_7_works_when_memory_disabled(self):
        from wechatbridge.message_flow import _extract_ref_text

        with mock.patch.object(self.cfg_mod.config, "memory_enabled", False):
            self.ri.record_ref_message("mem-off-1", "关闭记忆也照常还原")
            self.assertEqual(
                _extract_ref_text(self._quote_msg("mem-off-1")),
                "关闭记忆也照常还原",
            )
            mem_dir = self.cfg_mod.config.instance_path("memory")
            self.assertFalse(os.path.exists(mem_dir))

    async def test_8_instance_isolation_redaction_perms_symlink_and_no_info_log(self):
        from wechatbridge.message_flow import _extract_ref_text

        marker_txt = "".join(["session", "-", "marker", "-", "99"]) * 2
        with open(os.path.join(self.session_dir, "prefs.json"), "w", encoding="utf-8") as f:
            f.write(marker_txt)
        allowed_file = os.path.join(self.session_dir, "ok.txt")
        with open(allowed_file, "w", encoding="utf-8") as f:
            f.write("ok")
        raw = f"关键内容 {marker_txt} 看 @{allowed_file} 和 @/etc/passwd"

        with self.assertLogs("wechatbridge", level="INFO") as wcb_logs:
            # Emit a benign anchor log so assertLogs passes when ref_index logs nothing at INFO
            self.ri.logger.info("ref_index audit probe")
            self.ri.record_ref_message("sec-1", raw)
            restored = _extract_ref_text(self._quote_msg("sec-1"))

        self.assertNotIn(marker_txt, restored)
        self.assertIn("[REDACTED]", restored)
        self.assertNotIn("@/etc/passwd", restored)
        self.assertIn("[blocked-path]", restored)
        self.assertIn(f"@{allowed_file}", restored)
        for line in wcb_logs.output:
            self.assertNotIn("关键内容", line)
            self.assertNotIn(marker_txt, line)

        # File permissions 0600 & parent dir 0700
        idx_a = self.cfg_mod.config.instance_path("ref_index")
        self.assertEqual(os.stat(os.path.dirname(idx_a)).st_mode & 0o777, 0o700)
        self.assertEqual(os.stat(idx_a).st_mode & 0o777, 0o600)

        # Instance isolation
        with mock.patch.object(self.cfg_mod.config, "instance", "inst-other"):
            self.assertEqual(self.ri.lookup_ref_message("sec-1"), "")
            idx_b = self.cfg_mod.config.instance_path("ref_index")
            # Symlink defence: symlink at ref_index.json is ignored cleanly
            os.makedirs(os.path.dirname(idx_b), mode=0o700, exist_ok=True)
            decoy = os.path.join(self.td.name, "decoy.json")
            with open(decoy, "w", encoding="utf-8") as f:
                json.dump({"version": 1, "entries": [["sym-1", "绝不该读到"]]}, f)
            os.symlink(decoy, idx_b)
            self.ri.clear_ref_index_cache()
            self.assertEqual(self.ri.lookup_ref_message("sym-1"), "")

    async def test_9_e2e_process_message_outbound_then_real_capture_quote(self):
        from wechatbridge import main as mm

        prompts = []

        async def _fake_gate(_client, _user, _ctx, prompt, **_kw):
            prompts.append(prompt)
            if len(prompts) == 1:
                return "第1轮机器人完整回复内容", []
            return "第2轮收到引用", []

        seq = iter([
            self._ok_resp({"ret": 0, "message_id": "bot_reply_999"}),
            self._ok_resp({"ret": 0, "message_id": "bot_reply_1000"}),
        ])
        client = self._make_ilink_client(lambda *a, **kw: next(seq))
        try:
            with mock.patch.object(mm.config, "progress_notice", False), \
                 mock.patch.object(mm, "flush_pending_replies", new=AsyncMock()), \
                 mock.patch.object(mm, "maybe_notify_admin", new=AsyncMock()), \
                 mock.patch.object(mm, "send_artifacts_back", new=AsyncMock()), \
                 mock.patch.object(mm, "gate_and_run", side_effect=_fake_gate):
                # Turn 1: bot sends reply via real send_to_user -> real ILinkClient.send_message
                await mm.process_message(client, {
                    "from_user_id": "u1",
                    "context_token": "ctx-1",
                    "message_id": "u_msg_1",
                    "item_list": [{"type": 1, "msg_id": "v1:1", "text_item": {"text": "第一轮问题"}}],
                })
                # Turn 2: user quotes bot's reply using real type=0 msg_id-only packet
                await mm.process_message(client, self._quote_msg("bot_reply_999", "基于上面继续展开"))

            self.assertEqual(len(prompts), 2)
            self.assertEqual(prompts[0], "第一轮问题")
            self.assertEqual(
                prompts[1],
                "[引用消息]\n第1轮机器人完整回复内容\n\n基于上面继续展开",
            )
        finally:
            await client.http_client.aclose()

    def test_10_full_2000_chinese_entries_persist_and_enforce_write_budget(self):
        payload_text = "中" * 700
        for i in range(2000):
            self.ri.record_ref_message(f"id-{i}", payload_text)

        self.ri.clear_ref_index_cache()
        self.assertEqual(self.ri.lookup_ref_message("id-0"), payload_text)

        self.ri.record_ref_message("new-id", "仅此一条")
        self.assertEqual(self.ri.lookup_ref_message("id-1"), payload_text)
        self.assertEqual(self.ri.lookup_ref_message("new-id"), "仅此一条")
        self.ri.clear_ref_index_cache()
        self.assertEqual(self.ri.lookup_ref_message("id-1"), payload_text)
        self.assertEqual(self.ri.lookup_ref_message("new-id"), "仅此一条")

        # Write byte budget FIFO eviction keeps file <= _MAX_WRITE_BYTES
        idx_path = self.cfg_mod.config.instance_path("ref_index")
        with mock.patch.object(self.ri, "_MAX_WRITE_BYTES", 500):
            self.ri.clear_ref_index_cache()
            for i in range(10):
                self.ri.record_ref_message(f"budget-{i}", "字" * 40)
            self.assertLessEqual(os.path.getsize(idx_path), 500)
            self.assertEqual(self.ri.lookup_ref_message("budget-9"), "字" * 40)

    async def test_11_multipara_and_batch_ref_stripped_from_recall_query(self):
        from wechatbridge import main as mm
        from wechatbridge import memory_recall
        from wechatbridge.ilink import SendResult
        from wechatbridge.message_flow import _extract_ref_text, _format_ref_prompt

        body = "".join(chr(0x4E00 + i) for i in range(300))
        quoted_raw = f"段首内容\n\n{body[:150]}\r\n\r\n{body[150:]}"
        self.ri.record_ref_message("ref-multi", quoted_raw)

        ref_text = _extract_ref_text(self._quote_msg("ref-multi", "只追问贝塔蓝方案"))
        self.assertNotIn("\n\n", ref_text)
        self.assertNotIn("\r", ref_text)
        self.assertIn(body[:150], ref_text)
        self.assertIn(body[150:], ref_text)

        prompt = _format_ref_prompt(ref_text, "只追问贝塔蓝方案")
        total, terms, _spans = memory_recall._analyze_query(prompt)
        self.assertEqual(total, len("只追问贝塔蓝方案"))
        self.assertIn("贝塔蓝", terms)
        self.assertIn("蓝方案", terms)
        self.assertFalse(any(ch in "".join(terms) for ch in body))

        batch_prompt = (
            "以下是用户按时间顺序连续发送的多条消息，后面的消息可能更正或补充前面的内容，"
            "请结合全部内容（如有冲突以后面为准）一次性回答：\n"
            + prompt
        )
        stripped = memory_recall._strip_noise(batch_prompt)
        self.assertNotIn("[引用消息]", stripped)
        self.assertNotIn(body[:20], stripped)
        self.assertIn("只追问贝塔蓝方案", stripped)

        # Regression (oracle-r2 #1): batch where message 1 has a quoted message
        # with empty user_text (text-only or image-only), followed by message 2
        # "只追问贝塔蓝方案". Must form a `\n\n` boundary so _strip_noise
        # does not swallow the user's follow-up.
        prompts = []

        async def _fake_gate(_c, _u, _ctx, p, **_kw):
            prompts.append(p)
            return "ok", []

        png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
        client = MagicMock()
        client.state = MagicMock()
        client.state.baseurl = "https://x"
        client.state.bot_token = "t"
        client.download_and_decrypt_media = AsyncMock(return_value=png)

        with mock.patch.object(mm.config, "progress_notice", False), \
             mock.patch.object(mm, "flush_pending_replies", new=AsyncMock()), \
             mock.patch.object(mm, "maybe_notify_admin", new=AsyncMock()), \
             mock.patch.object(mm, "send_artifacts_back", new=AsyncMock()), \
             mock.patch.object(mm, "gate_and_run", side_effect=_fake_gate), \
             mock.patch.object(mm, "send_to_user", new=AsyncMock(return_value=SendResult.OK)):
            # (a) Text-only empty-body quote + follow-up text
            await mm._process_batch_body(client, [
                self._quote_msg("ref-multi", ""),
                {
                    "from_user_id": "u1",
                    "context_token": "ctx-follow-1",
                    "item_list": [{"type": 1, "text_item": {"text": "只追问贝塔蓝方案"}}],
                },
            ])
            # (b) Image-only empty-caption quote + follow-up text
            await mm._process_batch_body(client, [
                {
                    "from_user_id": "u1",
                    "context_token": "ctx-img-1",
                    "item_list": [{
                        "type": 2,
                        "image_item": {"media": {
                            "aes_key": "AAAAAAAAAAAAAAAAAAAAAA==",
                            "encrypt_query_param": "q-ref-img",
                        }},
                        "ref_msg": {"message_item": {"type": 0, "msg_id": "ref-multi"}},
                    }],
                },
                {
                    "from_user_id": "u1",
                    "context_token": "ctx-follow-2",
                    "item_list": [{"type": 1, "text_item": {"text": "只追问贝塔蓝方案"}}],
                },
            ])

        body_tris = {body[i:i + 3] for i in range(len(body) - 2)}
        self.assertEqual(len(prompts), 2)
        for p in prompts:
            self.assertIn("[引用消息]", p)
            self.assertIn(body[:150], p)
            self.assertIn(body[150:], p)
            self.assertIn("只追问贝塔蓝方案", p)

            p_stripped = memory_recall._strip_noise(p)
            self.assertNotIn("[引用消息]", p_stripped)
            self.assertNotIn(body[:20], p_stripped)
            self.assertNotIn(body[150:170], p_stripped)
            self.assertIn("只追问贝塔蓝方案", p_stripped)

            q_total, q_terms, _ = memory_recall._analyze_query(p)
            self.assertEqual(q_total, 57 + len("只追问贝塔蓝方案"))
            self.assertTrue(
                any(t in q_terms for t in ("追问贝", "问贝塔", "贝塔蓝", "塔蓝方", "蓝方案")),
                q_terms,
            )
            self.assertTrue(body_tris.isdisjoint(q_terms))
            with mock.patch.object(memory_recall, "_MAX_QUERY_TERMS", 64):
                _, full_terms, _ = memory_recall._analyze_query(p)
            self.assertIn("贝塔蓝", full_terms)
            self.assertIn("蓝方案", full_terms)
            self.assertTrue(body_tris.isdisjoint(full_terms))

        # Regression (oracle-r3 #1): adjacent [引用消息] blocks in a batch
        # (msg 1 empty-body quote + msg 2 quoted follow-up) must both be
        # stripped by _strip_noise without leaving the second block behind.
        body2 = "".join(chr(0x5000 + i) for i in range(200))
        self.ri.record_ref_message("ref-multi-2", body2)
        adj_prompts = []

        async def _fake_gate_adj(_c, _u, _ctx, p, **_kw):
            adj_prompts.append(p)
            return "ok", []

        with mock.patch.object(mm.config, "progress_notice", False), \
             mock.patch.object(mm, "flush_pending_replies", new=AsyncMock()), \
             mock.patch.object(mm, "maybe_notify_admin", new=AsyncMock()), \
             mock.patch.object(mm, "send_artifacts_back", new=AsyncMock()), \
             mock.patch.object(mm, "gate_and_run", side_effect=_fake_gate_adj), \
             mock.patch.object(mm, "send_to_user", new=AsyncMock(return_value=SendResult.OK)):
            await mm._process_batch_body(client, [
                self._quote_msg("ref-multi", ""),
                self._quote_msg("ref-multi-2", "只追问贝塔蓝方案"),
            ])

        self.assertEqual(len(adj_prompts), 1)
        p_adj = adj_prompts[0]
        self.assertEqual(p_adj.count("[引用消息]"), 2)
        self.assertIn(body[:150], p_adj)
        self.assertIn(body2, p_adj)
        self.assertIn("只追问贝塔蓝方案", p_adj)

        p_adj_stripped = memory_recall._strip_noise(p_adj)
        self.assertEqual(p_adj_stripped.count("[引用消息]"), 0)
        self.assertNotIn(body[:20], p_adj_stripped)
        self.assertNotIn(body[150:170], p_adj_stripped)
        self.assertNotIn(body2[:20], p_adj_stripped)
        self.assertNotIn(body2, p_adj_stripped)
        self.assertIn("只追问贝塔蓝方案", p_adj_stripped)

        body2_tris = {body2[i:i + 3] for i in range(len(body2) - 2)}
        adj_total, adj_terms, _ = memory_recall._analyze_query(p_adj)
        self.assertEqual(adj_total, 57 + len("只追问贝塔蓝方案"))
        self.assertTrue(body_tris.isdisjoint(adj_terms))
        self.assertTrue(body2_tris.isdisjoint(adj_terms))
        with mock.patch.object(memory_recall, "_MAX_QUERY_TERMS", 64):
            _, adj_full_terms, _ = memory_recall._analyze_query(p_adj)
        self.assertIn("贝塔蓝", adj_full_terms)
        self.assertIn("蓝方案", adj_full_terms)
        self.assertTrue(body_tris.isdisjoint(adj_full_terms))
        self.assertTrue(body2_tris.isdisjoint(adj_full_terms))


class TestPerfHotpathRegressions(unittest.TestCase):
    """Regression tests for the 6 core hotpath optimisations."""

    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)

    def test_cred_file_cache_populated_by_redact_sensitive_text(self):
        from wechatbridge import security as sec

        host_home = os.path.join(self.td.name, "host")
        sess = os.path.join(self.td.name, "sess")
        os.makedirs(sess, exist_ok=True)
        os.makedirs(os.path.join(host_home, ".pig", "agent"), exist_ok=True)
        cred_path = os.path.join(host_home, ".pig", "agent", "auth.json")
        marker = "cache-populate-" + "fixture-9999"
        with open(cred_path, "w", encoding="utf-8") as f:
            f.write(marker)

        with sec._CRED_CACHE_LOCK:
            sec._CRED_FILE_CACHE.clear()

        with mock.patch.dict(os.environ, {"WECHATBRIDGE_HOST_HOME": host_home, "HOME": host_home}), \
             mock.patch.object(sec, "host_dsh_home", return_value=os.path.join(self.td.name, "dsh_h")), \
             mock.patch.object(sec.config, "dsh_state_dir", os.path.join(self.td.name, "dsh_s")):
            # Fresh file (< _COARSE_CLOCK_GUARD_NS) is redacted but NOT prematurely cached.
            with mock.patch.object(sec, "_COARSE_CLOCK_GUARD_NS", 10**12):
                out0 = sec.redact_sensitive_text(f"val={marker}", session_dir=sess)
                self.assertEqual(out0, "val=[REDACTED]")
                with sec._CRED_CACHE_LOCK:
                    self.assertNotIn(cred_path, sec._CRED_FILE_CACHE)

            # Once past _COARSE_CLOCK_GUARD_NS, _CRED_FILE_CACHE is populated and hit.
            with mock.patch.object(sec, "_COARSE_CLOCK_GUARD_NS", 0):
                out1 = sec.redact_sensitive_text(f"val={marker}", session_dir=sess)
                self.assertEqual(out1, "val=[REDACTED]")
                with sec._CRED_CACHE_LOCK:
                    self.assertIn(cred_path, sec._CRED_FILE_CACHE)

                # Subsequent call hits _CRED_FILE_CACHE without opening the file again.
                orig_open = open
                opened = []

                def _spy_open(file, *a, **kw):
                    if file == cred_path:
                        opened.append(file)
                    return orig_open(file, *a, **kw)

                with mock.patch("builtins.open", side_effect=_spy_open):
                    out2 = sec.redact_sensitive_text(f"again={marker}", session_dir=sess)
                self.assertEqual(out2, "again=[REDACTED]")
                self.assertEqual(opened, [])

    def test_sanitize_prompt_at_paths_caches_and_preserves_security(self):
        from wechatbridge import security as sec

        host_home = os.path.join(self.td.name, "host")
        sess = os.path.join(self.td.name, "sess")
        out_dir = os.path.join(self.td.name, "outside")
        os.makedirs(os.path.join(host_home, ".grok"), exist_ok=True)
        os.makedirs(sess, exist_ok=True)
        os.makedirs(out_dir, exist_ok=True)

        payload = "copy-payload-" + "123456"
        with open(os.path.join(host_home, ".grok", "auth.json"), "w", encoding="utf-8") as f:
            f.write(payload)
        with open(os.path.join(sess, "ok.txt"), "w", encoding="utf-8") as f:
            f.write("benign content")
        with open(os.path.join(sess, "leak.txt"), "w", encoding="utf-8") as f:
            f.write(f"embedded {payload}")
        outside_file = os.path.join(out_dir, "ext.txt")
        with open(outside_file, "w", encoding="utf-8") as f:
            f.write("ext")
        os.symlink(outside_file, os.path.join(sess, "esc_link.txt"))
        os.link(outside_file, os.path.join(sess, "hard_link.txt"))

        prompt = (
            " ".join(["@ok.txt"] * 10)
            + " @leak.txt @leak.txt @esc_link.txt @hard_link.txt @prefs.json "
            + f"@{outside_file} user@example.com"
        )
        with mock.patch.dict(os.environ, {"WECHATBRIDGE_HOST_HOME": host_home, "HOME": host_home}), \
             mock.patch.object(sec, "host_dsh_home", return_value=os.path.join(self.td.name, "dsh_h")), \
             mock.patch.object(sec.config, "dsh_state_dir", os.path.join(self.td.name, "dsh_s")):
            collect_calls = 0
            orig_collect = sec._collect_secret_file_paths

            def _spy_collect(sr):
                nonlocal collect_calls
                collect_calls += 1
                return orig_collect(sr)

            with mock.patch.object(sec, "_collect_secret_file_paths", side_effect=_spy_collect):
                res = sec._sanitize_prompt_at_paths(prompt, sess)

        self.assertLessEqual(collect_calls, 1)
        self.assertEqual(res.count("@ok.txt"), 10)
        self.assertIn("user@example.com", res)
        self.assertNotIn("@leak.txt", res)
        self.assertNotIn("@esc_link.txt", res)
        self.assertNotIn("@hard_link.txt", res)
        self.assertNotIn("@prefs.json", res)
        self.assertNotIn(outside_file, res)
        self.assertGreaterEqual(res.count("[blocked-path]"), 6)

    def test_ref_index_jsonl_append_compact_tail_corrupt_and_batch(self):
        from wechatbridge import config as cfg_mod
        from wechatbridge import message_flow as mf
        from wechatbridge import ref_index as ri

        ri.clear_ref_index_cache()
        self.addCleanup(ri.clear_ref_index_cache)
        sess = os.path.join(self.td.name, "sess")
        os.makedirs(sess, mode=0o700, exist_ok=True)
        with mock.patch.object(
            cfg_mod, "_instance_data_dir_for",
            lambda inst: os.path.join(self.td.name, "data", inst),
        ), \
             mock.patch.object(cfg_mod.config, "instance", "perf-ri"), \
             mock.patch("wechatbridge.main.get_session_dir", lambda: sess), \
             mock.patch("wechatbridge.ref_index._orig_get_session_dir", lambda: sess), \
             mock.patch.object(ri, "_COMPACT_APPEND_THRESHOLD", 4):
            idx_path = cfg_mod.config.instance_path("ref_index")
            # First write creates snapshot line; next two append JSONL lines.
            self.assertTrue(ri.record_ref_message("m1", "one"))
            self.assertTrue(ri.record_ref_message("m2", "two"))
            self.assertTrue(ri.record_ref_message("m3", "three"))
            with open(idx_path, "rb") as f:
                lines_before = f.read().splitlines()
            self.assertEqual(len(lines_before), 3)
            self.assertEqual(json.loads(lines_before[0])["version"], 1)
            self.assertEqual(json.loads(lines_before[1]), ["m2", "two"])

            # Simulate crash/power-loss truncated trailing line (including partial UTF-8).
            with open(idx_path, "ab") as f:
                f.write(b'["m_bad","\xe4\xb8')
            ri.clear_ref_index_cache()
            self.assertEqual(ri.lookup_ref_message("m1"), "one")
            self.assertEqual(ri.lookup_ref_message("m2"), "two")
            self.assertEqual(ri.lookup_ref_message("m3"), "three")
            self.assertEqual(ri.lookup_ref_message("m_bad"), "")

            # Batch record triggers compaction (since trailing line was unclean) and heals tail.
            self.assertTrue(ri.record_ref_messages([("m4", "four"), ("m5", "five")]))
            with open(idx_path, "rb") as f:
                healed_lines = f.read().splitlines()
            self.assertEqual(len(healed_lines), 1)
            snap = json.loads(healed_lines[0])
            self.assertEqual(snap["entries"], [["m1", "one"], ["m2", "two"], ["m3", "three"], ["m4", "four"], ["m5", "five"]])

            # _record_inbound_ref_ids records both top message_id and item msg_id in one batch call.
            sample_msg = {
                "message_id": "top-1",
                "item_list": [{"type": 1, "msg_id": "item-1", "text_item": {"text": "hello"}}],
            }
            sample_parts = mf._extract_msg_parts(sample_msg)
            with mock.patch.object(mf, "record_ref_messages", wraps=ri.record_ref_messages) as spy_batch:
                mf._record_inbound_ref_ids(sample_msg, sample_parts)
            self.assertEqual(spy_batch.call_count, 1)
            self.assertEqual(ri.lookup_ref_message("top-1"), "hello")
            self.assertEqual(ri.lookup_ref_message("item-1"), "hello")

    def test_probe_fts5_trigram_caches_positive_result(self):
        from wechatbridge import memory_store as ms

        orig_avail = ms._FTS_TRIGRAM_AVAILABLE
        orig_warned = ms._fts_warned
        self.addCleanup(lambda: setattr(ms, "_FTS_TRIGRAM_AVAILABLE", orig_avail))
        self.addCleanup(lambda: setattr(ms, "_fts_warned", orig_warned))
        ms._FTS_TRIGRAM_AVAILABLE = None
        first = ms.probe_fts5_trigram()
        if not first:
            self.skipTest("FTS5 trigram unavailable in this SQLite build")
        with mock.patch.object(ms.sqlite3, "connect", side_effect=AssertionError("probe should be cached")):
            self.assertTrue(ms.probe_fts5_trigram())

    def test_vector_cow_overwrite_argpartition_and_unpack_fast(self):
        import struct
        from wechatbridge import memory_embed as me
        from wechatbridge import memory_vector as mv

        dim = 8
        cache = mv.VectorIndexCache(max_rows=128)
        key = (os.path.join(self.td.name, "cow.db"), "turn", "m", dim)
        entry = cache._entry(key)
        with entry["lock"]:
            entry["_loaded"] = True

        for i in range(10):
            v = [0.0] * dim
            v[i % dim] = 1.0
            cache.upsert_embedding(key, f"id-{i}", v)
        self.assertEqual(entry["id_to_idx"]["id-0"], 0)
        np_mod = mv._get_np()
        if np_mod is not None:
            self.assertEqual(entry["_pyvecs"], [])
            mat_before = entry["matrix"]
            # With active_readers == 0, overwriting an existing id updates in place.
            cache.upsert_embedding(key, "id-0", [0.0, 1.0] + [0.0] * (dim - 2))
            self.assertIs(entry["matrix"], mat_before)
            self.assertAlmostEqual(float(mat_before[0, 1]), 1.0, places=5)
            # With active_readers > 0, overwriting allocates a new matrix (COW).
            with entry["lock"]:
                entry["active_readers"] = 1
            try:
                cache.upsert_embedding(key, "id-0", [1.0, 0.0] + [0.0] * (dim - 2))
                self.assertIsNot(entry["matrix"], mat_before)
                self.assertAlmostEqual(float(mat_before[0, 1]), 1.0, places=5)
                self.assertAlmostEqual(float(entry["matrix"][0, 0]), 1.0, places=5)
            finally:
                with entry["lock"]:
                    entry["active_readers"] = 0
            hits = cache.search_top_k(key, [1.0] + [0.0] * (dim - 1), k=3)
            self.assertEqual(len(hits), 3)
            self.assertGreater(hits[0][1], 0.99)
            self.assertEqual(entry["active_readers"], 0)

        # unpack_f32_fast + python_cosine_top_k reject corrupt NaN/wrong-len blobs
        good_blob = me.pack_f32([1.0, 0.0, 0.0, 0.0], 4)
        nan_blob = struct.pack("<4f", float("nan"), 0.0, 0.0, 0.0)
        bad_len = b"\x00\x01"
        self.assertIsNotNone(me.unpack_f32_fast(good_blob, 4))
        self.assertIsNone(me.unpack_f32_fast(bad_len, 4))
        py_hits = mv.python_cosine_top_k(
            [1.0, 0.0, 0.0, 0.0],
            ["good", "nan", "bad"],
            [good_blob, nan_blob, bad_len],
            4,
            k=2,
        )
        self.assertEqual([oid for oid, _ in py_hits], ["good"])
        self.assertAlmostEqual(py_hits[0][1], 1.0, places=5)

    def test_vector_concurrent_overwrite_vs_search(self):
        from wechatbridge import memory_vector as mv

        dim = 64
        half = dim // 2
        cache = mv.VectorIndexCache(max_rows=128)
        key = (os.path.join(self.td.name, "conc_ow.db"), "turn", "m", dim)
        entry = cache._entry(key)
        with entry["lock"]:
            entry["_loaded"] = True

        # Disjoint-half boundary vectors: both have exact cosine sqrt(0.5) with
        # q_diag, so any torn half-copy produces ~0.0 or ~1.0 (clamped) instead.
        vec_a = [1.0] * half + [0.0] * half
        vec_b = [0.0] * half + [1.0] * half
        decoy = [1.0, -1.0] * half  # orthogonal to q_diag (score == 0.0)
        q_diag = [1.0 / math.sqrt(dim)] * dim
        expected_score = math.sqrt(0.5)

        cache.upsert_embedding(key, "target", vec_a)
        for i in range(9):
            cache.upsert_embedding(key, f"decoy-{i}", decoy)

        errors = []
        stop = threading.Event()
        start_barrier = threading.Barrier(6)

        def writer(offset: int):
            try:
                start_barrier.wait(5)
                for step in range(400):
                    if stop.is_set():
                        break
                    vec = vec_a if (step + offset) % 2 == 0 else vec_b
                    cache.upsert_embedding(key, "target", vec)
            except Exception as e:
                errors.append(e)
                stop.set()

        def reader():
            try:
                start_barrier.wait(5)
                for _ in range(400):
                    if stop.is_set():
                        break
                    hits = cache.search_top_k(key, q_diag, k=3)
                    if len(hits) != 3:
                        errors.append(AssertionError(f"unexpected hits len: {len(hits)}"))
                        stop.set()
                        break
                    for _, score in hits:
                        if not math.isfinite(score) or score < -1.0 or score > 1.0:
                            errors.append(AssertionError(f"invalid score: {score}"))
                            stop.set()
                            return
                    top_id, top_score = hits[0]
                    if top_id != "target" or abs(top_score - expected_score) > 1e-4:
                        errors.append(AssertionError(f"torn read: top={hits[0]!r}"))
                        stop.set()
                        break
            except Exception as e:
                errors.append(e)
                stop.set()

        threads = [
            threading.Thread(target=writer, args=(0,)),
            threading.Thread(target=writer, args=(1,)),
            threading.Thread(target=reader),
            threading.Thread(target=reader),
            threading.Thread(target=reader),
            threading.Thread(target=reader),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(15)
        stop.set()
        for t in threads:
            self.assertFalse(t.is_alive())
        self.assertEqual(errors, [], [repr(e) for e in errors])
        self.assertEqual(entry["active_readers"], 0)

        np_mod = mv._get_np()
        if np_mod is not None:
            # 1) No active readers: overwrite mutates matrix in place (zero copy).
            mat_idle = entry["matrix"]
            cache.upsert_embedding(key, "target", vec_a)
            self.assertIs(entry["matrix"], mat_idle)

            # 2) Active reader in flight: overwrite COW-copies matrix; old view untouched.
            q_hold = [1.0 / math.sqrt(half)] * half + [0.0] * half
            reader_in_flight = threading.Event()
            release_reader = threading.Event()
            reader_hits = []
            reader_errors = []
            orig_asarray = np_mod.asarray

            def _hook_asarray(a, *args, **kwargs):
                if a is q_hold:
                    reader_in_flight.set()
                    release_reader.wait(5)
                return orig_asarray(a, *args, **kwargs)

            def _held_reader():
                try:
                    reader_hits.extend(cache.search_top_k(key, q_hold, k=2))
                except Exception as e:
                    reader_errors.append(e)

            with mock.patch.object(np_mod, "asarray", side_effect=_hook_asarray):
                rt = threading.Thread(target=_held_reader)
                rt.start()
                self.assertTrue(reader_in_flight.wait(5))
                try:
                    self.assertEqual(entry["active_readers"], 1)
                    old_mat = entry["matrix"]
                    old_row0 = old_mat[0].copy()
                    cache.upsert_embedding(key, "target", vec_b)
                    self.assertIsNot(entry["matrix"], old_mat)
                    self.assertTrue(np_mod.allclose(old_mat[0], old_row0))
                finally:
                    release_reader.set()
                    rt.join(5)
            self.assertFalse(rt.is_alive())
            self.assertEqual(reader_errors, [])
            self.assertEqual(reader_hits[0][0], "target")
            self.assertGreater(reader_hits[0][1], 0.99)
            self.assertEqual(entry["active_readers"], 0)

            # 3) Exception inside search_top_k still resets active_readers to 0.
            with self.assertRaises(ValueError):
                cache.search_top_k(key, [1.0], k=2)
            self.assertEqual(entry["active_readers"], 0)

    def test_vector_cache_upsert_enforces_max_rows_and_evicts(self):
        from wechatbridge import memory_vector as mv

        dim = 8
        cache = mv.VectorIndexCache(max_rows=50)
        key = (os.path.join(self.td.name, "bounded.db"), "turn", "m", dim)
        entry = cache._entry(key)
        with entry["lock"]:
            entry["_loaded"] = True

        for i in range(120):
            vec = [0.0] * dim
            vec[i % dim] = 1.0
            if i == 119:
                vec = [1.0, 1.0] + [0.0] * (dim - 2)
            cache.upsert_embedding(key, f"id-{i}", vec)

        self.assertLessEqual(entry["size"], 50)
        self.assertLessEqual(len(entry["ids"]), 50)
        self.assertEqual(entry["size"], len(entry["ids"]))
        self.assertEqual(entry["id_to_idx"], {oid: idx for idx, oid in enumerate(entry["ids"])})
        self.assertNotIn("id-0", entry["id_to_idx"])
        self.assertIn("id-119", entry["id_to_idx"])

        np_mod = mv._get_np()
        if np_mod is not None:
            self.assertIsNotNone(entry["matrix"])
            self.assertLessEqual(entry["matrix"].shape[0], 50)
            # Eviction while active_readers > 0 must COW-copy without mutating old view.
            while len(entry["ids"]) < 50:
                idx_fill = len(entry["ids"]) + 200
                cache.upsert_embedding(key, f"id-{idx_fill}", [0.0, 1.0] + [0.0] * (dim - 2))
            old_mat = entry["matrix"]
            old_snapshot = old_mat[: entry["size"]].copy()
            with entry["lock"]:
                entry["active_readers"] = 1
            try:
                cache.upsert_embedding(key, "id-cow-evict", [0.0, 0.0, 1.0] + [0.0] * (dim - 3))
                self.assertIsNot(entry["matrix"], old_mat)
                self.assertTrue(np_mod.allclose(old_mat[: len(old_snapshot)], old_snapshot))
                self.assertLessEqual(entry["matrix"].shape[0], 50)
            finally:
                with entry["lock"]:
                    entry["active_readers"] = 0
            q_target = [1.0 / math.sqrt(2), 1.0 / math.sqrt(2)] + [0.0] * (dim - 2)
        else:
            self.assertEqual(len(entry["_pyvecs"]), len(entry["ids"]))
            q_target = [1.0 / math.sqrt(2), 1.0 / math.sqrt(2)] + [0.0] * (dim - 2)

        hits = dict(cache.search_top_k(key, q_target, k=5))
        self.assertIn("id-119", hits)
        self.assertGreater(hits["id-119"], 0.99)

    def test_outbox_append_slice_trim_equivalence(self):
        from wechatbridge import outbox

        path = os.path.join(self.td.name, "pending.json")
        items = [{"kind": "text", "text": f"msg-{i}-" + ("中" * 80)} for i in range(15)]
        # Reference greedy trim matching exact old loop semantics.
        ref = list(items)
        max_bytes = 1800
        while len(ref) > 1 and len(json.dumps(ref, ensure_ascii=False).encode("utf-8")) > max_bytes:
            ref.pop(0)

        with open(path, "w", encoding="utf-8") as f:
            json.dump(items[:-1], f, ensure_ascii=False)
        with mock.patch.object(outbox.config, "pending_reply_path", path), \
             mock.patch.object(outbox.config, "pending_reply_max_items", 100), \
             mock.patch.object(outbox.config, "pending_reply_max_bytes", max_bytes):
            outbox._outbox_append(items[-1])
            loaded = outbox._outbox_load()
        self.assertEqual(loaded, ref)

    def test_vector_load_from_db_oldest_first_eviction_order(self):
        from wechatbridge import memory_embed as me
        from wechatbridge import memory_store as ms
        from wechatbridge import memory_vector as mv

        self.addCleanup(ms.close_all_memory_connections)
        db = os.path.join(self.td.name, "evict_order.db")
        ms.init_db(db)
        conn = ms.get_connection(db)
        dim = 6
        model = "evict-order-model"
        key = (os.path.abspath(db), "turn", model, dim)

        def unit(idx):
            v = [0.0] * dim
            v[idx] = 1.0
            return v

        for i in range(4):
            conn.execute(
                "INSERT OR REPLACE INTO embeddings(owner_type,owner_id,model,dim,vec,created) "
                "VALUES('turn',?,?,?,?,?)",
                (f"t{i}", model, dim, me.pack_f32(unit(i), dim), i + 1),
            )
        conn.commit()
        fresh_vec = unit(4)

        def _verify_paths(max_rows, expected_after_load, expected_after_upsert):
            cache = mv.VectorIndexCache(max_rows=max_rows)
            cache._load_from_db(key, conn=conn)
            entry = cache._entry(key)
            self.assertEqual(entry["ids"], expected_after_load)
            self.assertEqual(entry["id_to_idx"], {oid: idx for idx, oid in enumerate(expected_after_load)})

            cache.upsert_embedding(key, "fresh", fresh_vec)
            ids = entry["ids"]
            self.assertIn("t3", ids)
            self.assertIn("fresh", ids)
            self.assertNotIn("t0", ids)
            self.assertEqual(ids, expected_after_upsert)
            self.assertEqual(entry["size"], len(ids))
            self.assertEqual(entry["id_to_idx"], {oid: idx for idx, oid in enumerate(ids)})

            hits_t3 = dict(cache.search_top_k(key, unit(3), k=10, conn=conn))
            hits_fresh = dict(cache.search_top_k(key, fresh_vec, k=10, conn=conn))
            self.assertNotIn("t0", hits_t3)
            self.assertGreater(hits_t3["t3"], 0.99)
            self.assertGreater(hits_fresh["fresh"], 0.99)

        _verify_paths(4, ["t0", "t1", "t2", "t3"], ["t1", "t2", "t3", "fresh"])
        _verify_paths(2, ["t2", "t3"], ["t3", "fresh"])
        if mv._get_np() is not None:
            with mock.patch.object(mv, "_get_np", return_value=None):
                _verify_paths(4, ["t0", "t1", "t2", "t3"], ["t1", "t2", "t3", "fresh"])
                _verify_paths(2, ["t2", "t3"], ["t3", "fresh"])

    def test_parse_codex_output_unclosed_bracket_linear_time(self):
        from wechatbridge.codex import _parse_codex_output

        def _make_jsonl(text):
            return json.dumps({
                "type": "item.completed",
                "item": {"type": "agent_message", "text": text},
            })

        _parse_codex_output(_make_jsonl("[abc" * 10), self.td.name)
        payload = "[abc" * 10000
        t0 = time.perf_counter()
        disp, _arts, _tid, failed = _parse_codex_output(_make_jsonl(payload), self.td.name)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.assertFalse(failed)
        self.assertEqual(disp, payload)
        self.assertLess(elapsed_ms, 250.0, f"expected linear <250ms, got {elapsed_ms:.2f}ms")

        disp_space, _arts2, _tid2, failed2 = _parse_codex_output(
            _make_jsonl("see [my doc](file:///tmp/my report.pdf)"), self.td.name
        )
        self.assertFalse(failed2)
        self.assertEqual(disp_space, "see [my doc]")

    def test_parse_grok_output_unclosed_bracket_linear_time(self):
        from wechatbridge.grok import _parse_grok_output

        _parse_grok_output(json.dumps({"text": "[abc" * 10, "sessionId": ""}), self.td.name)
        payload = "[abc" * 10000
        raw = json.dumps({"text": payload, "sessionId": ""})
        t0 = time.perf_counter()
        res = _parse_grok_output(raw, self.td.name)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.assertEqual(res.text, payload)
        self.assertLess(elapsed_ms, 250.0, f"expected linear <250ms, got {elapsed_ms:.2f}ms")

        res_space = _parse_grok_output(
            json.dumps({"text": "see [my doc](file:///tmp/my report.pdf)", "sessionId": ""}),
            self.td.name,
        )
        self.assertEqual(res_space.text, "see [my doc]")


class TestWCB1220R2Regression(unittest.IsolatedAsyncioTestCase):
    """Round-2 8-defect closure: real concurrency / deadline / gate tests."""

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.base = self._td.name
        self._pin_dsh_roots()

    def _pin_dsh_roots(self):
        """Pin BOTH dsh roots inside a throwaway temp dir.

        The M2 regressions drive the REAL clean_session_data, which
        unconditionally sweeps the bridge-private dsh state dir and — when an
        explicit DSH_HOME is configured — the machine-wide DSH_HOME/sessions
        tree.  Neither may ever resolve to the host's real dsh root here.
        """
        from wechatbridge.config import config as _cfg
        self._dsh_td = tempfile.TemporaryDirectory()
        self.addCleanup(self._dsh_td.cleanup)
        self.dsh_state = os.path.join(self._dsh_td.name, "dsh_state")
        self.dsh_home = os.path.join(self._dsh_td.name, "dsh_home")
        os.makedirs(self.dsh_state)
        os.makedirs(self.dsh_home)
        for attr, val in (("dsh_state_dir", self.dsh_state),
                          ("dsh_home", self.dsh_home)):
            p = mock.patch.object(_cfg, attr, val)
            p.start()
            self.addCleanup(p.stop)

    def _video_msg(self, ctx):
        return {
            "from_user_id": "u1", "context_token": ctx,
            "item_list": [{"type": 5, "video_item": {
                "media": {"encrypt_query_param": "q", "aes_key": "AAAA"},
                "video_size": 4096,
            }}],
        }

    def _file_msg(self, ctx):
        return {
            "from_user_id": "u1", "context_token": ctx,
            "item_list": [{"type": 4, "file_item": {
                "media": {"encrypt_query_param": "q", "aes_key": "AAAA"},
                "file_name": "doc.pdf",
            }}],
        }

    async def test_s1_multi_video_item_counts_each_video(self):
        """S1: two type=5 items in ONE message count as 2 (not 1), matching
        the per-item image count — and _inspect_inbound_msg's media_count too."""
        import wechatbridge.main as mm
        from wechatbridge.message_flow import _extract_msg_parts
        msg = {
            "from_user_id": "u1", "context_token": "ctx",
            "item_list": [
                {"type": 5, "video_item": {"media": {"aes_key": "A"}}},
                {"type": 5, "video_item": {"media": {"aes_key": "B"}}},
            ],
        }
        parts = _extract_msg_parts(msg)
        self.assertEqual(parts[9], 2)  # video_count (new index)
        self.assertEqual(parts[7], 2)  # media_count
        info = mm._inspect_inbound_msg(msg)
        self.assertEqual(info.media_count, 2)
        self.assertEqual(info.image_count, 0)

    async def test_m6_urlless_first_image_stop_caption_not_control(self):
        """M6: a first image WITHOUT a URL carrying a ``/stop`` caption must
        be classified as media (not a control command that cancels the active
        task) — consistent with the body reporting a media error."""
        import wechatbridge.main as mm
        msg = {
            "from_user_id": "u1", "context_token": "ctx",
            "item_list": [
                {"type": 1, "text_item": {"text": "/stop"}},
                {"type": 2, "image_item": {"media": {}}},
            ],
        }
        info = mm._inspect_inbound_msg(msg)
        self.assertEqual(info.kind, "coalesceable")
        self.assertTrue(info.is_media)

    async def test_m2_posix_ttl_uses_dir_fd_not_path_fallback(self):
        """M2 (production entry): clean_session_data → _remove_old_bridge_videos_anchored
        must open the base→user→videos chain as a RELATIVE fd chain (two
        dir_fd-relative opens: user under base_fd, videos under user_fd) and
        sweep with os.listdir(videos_fd)/os.stat(..., dir_fd=videos_fd,
        follow_symlinks=False)/os.unlink(..., dir_fd=videos_fd) — never the
        path fallback.  Exact bridge naming, regular-file-only and mtime
        filtering are asserted with the same fixtures."""
        from wechatbridge import cleanup as cm
        from wechatbridge import config as cfg_mod
        if not (os.name == "posix" and hasattr(os, "O_DIRECTORY")
                and os.unlink in os.supports_dir_fd
                and os.stat in os.supports_dir_fd):
            self.skipTest("dir_fd unsupported")
        videos = os.path.join(self.base, "u1", "videos")
        os.makedirs(videos)
        target = os.path.join(videos, "vid_0123456789ab.mp4")
        with open(target, "wb") as f:
            f.write(b"x")
        old = time.time() - 30 * 86400
        os.utime(target, (old, old))
        # Survivors: non-bridge name + a stale symlink with a bridge name.
        keep_name = os.path.join(videos, "vid_family.mp4")
        with open(keep_name, "wb") as f:
            f.write(b"keep")
        os.utime(keep_name, (old, old))
        outside = os.path.join(self.base, "outside.mp4")
        with open(outside, "wb") as f:
            f.write(b"out")
        os.utime(outside, (old, old))
        link = os.path.join(videos, "vid_fedcba987654.mp4")
        os.symlink(outside, link)
        os.utime(link, (old, old), follow_symlinks=False)

        # Capture the ORIGINAL callables BEFORE patching (cm.os IS os, so a
        # captured reference picked up after patching would be the mock itself).
        real_unlink = os.unlink
        real_stat = os.stat
        real_listdir = os.listdir
        real_open = os.open
        unlink_calls = []   # (path, dir_fd)
        stat_calls = []     # (path, dir_fd, follow_symlinks)
        listdir_calls = []  # (arg)
        open_calls = []     # (path, dir_fd)

        def spy_unlink(path, *a, **kw):
            unlink_calls.append((path, kw.get("dir_fd")))
            return real_unlink(path, *a, **kw)

        def spy_stat(path, *a, **kw):
            stat_calls.append((path, kw.get("dir_fd"), kw.get("follow_symlinks")))
            return real_stat(path, *a, **kw)

        def spy_listdir(path, *a, **kw):
            listdir_calls.append(path)
            return real_listdir(path, *a, **kw)

        def spy_open(path, flags, *a, **kw):
            open_calls.append((path, kw.get("dir_fd")))
            return real_open(path, flags, *a, **kw)

        # Patching os.unlink/os.stat globally removes them from the real
        # os.supports_dir_fd SET; extend the set with the spies so the anchored
        # path is still taken (we are testing the dir_fd chain, not capability).
        real_sdf = set(os.supports_dir_fd)
        with mock.patch.object(cm.os, "unlink", side_effect=spy_unlink) as mu, \
             mock.patch.object(cm.os, "stat", side_effect=spy_stat) as ms, \
             mock.patch.object(cm.os, "listdir", side_effect=spy_listdir), \
             mock.patch.object(cm.os, "open", side_effect=spy_open), \
             mock.patch.object(cm.os, "supports_dir_fd", real_sdf | {mu, ms}), \
             mock.patch.object(cfg_mod.config, "session_base_dir", self.base):
            removed = cm.clean_session_data(retention_days=7)

        self.assertGreaterEqual(removed, 1)
        self.assertFalse(os.path.lexists(target), "exact bridge file must be removed")
        self.assertTrue(os.path.lexists(keep_name), "non-bridge name must survive")
        self.assertTrue(os.path.lexists(link), "stale symlink must not be unlinked")
        self.assertTrue(os.path.exists(outside), "symlink target must survive")
        # mtime filter: a stale NON-bridge file must survive too.
        stale_other = os.path.join(videos, "old_notes.txt")
        with open(stale_other, "wb") as f:
            f.write(b"notes")
        os.utime(stale_other, (old, old))
        self.assertTrue(os.path.lexists(stale_other),
                        "non-bridge file must survive even when stale")
        # Production entry opens the relative chain: base (no dir_fd), then
        # "u1" relative to base_fd, then "videos" relative to user_fd.
        opens_by_name = {p: d for p, d in open_calls}
        self.assertIn("u1", opens_by_name,
                      f"must os.open(user_name, dir_fd=base_fd): {open_calls}")
        self.assertIn("videos", opens_by_name,
                      f"must open videos relative to user_fd: {open_calls}")
        self.assertIsNotNone(opens_by_name.get("u1"), "user dir must open via dir_fd")
        self.assertIsNotNone(opens_by_name.get("videos"), "videos must open via dir_fd")
        # listdir on the videos fd (an int), never a path for the videos sweep.
        self.assertTrue(listdir_calls, "must os.listdir(videos_fd)")
        self.assertTrue(
            any(isinstance(p, int) for p in listdir_calls),
            f"videos sweep must os.listdir(videos_fd): {listdir_calls}",
        )
        videos_fd_arg = next(p for p in listdir_calls if isinstance(p, int))
        # unlink anchored on videos_fd with the exact relative name.
        self.assertTrue(
            ("vid_0123456789ab.mp4", videos_fd_arg) in unlink_calls,
            f"must os.unlink(name, dir_fd=videos_fd): {unlink_calls}",
        )
        # stat non-following, anchored on videos_fd.
        self.assertTrue(
            any(p == "vid_0123456789ab.mp4" and d == videos_fd_arg
                and f is False for p, d, f in stat_calls),
            f"must os.stat(name, dir_fd=..., follow_symlinks=False): {stat_calls}",
        )

    async def test_m2_videos_ttl_only_removes_exact_bridge_regular_files(self):
        """M2: TTL sweep of videos/ deletes ONLY an exact bridge-generated
        regular file at top level.  Non-bridge names, user subdirectories
        (even empty), nested bridge-looking files, and an intact stale
        symlink are ALL preserved; no recursion, no symlink unlink.
        """
        from wechatbridge import cleanup as cleanup_mod
        user_dir = os.path.join(self.base, "u1")
        videos = os.path.join(user_dir, "videos")
        os.makedirs(videos)

        def stale(path, data=b"x"):
            with open(path, "wb") as f:
                f.write(data)
            old = time.time() - 30 * 86400
            os.utime(path, (old, old), follow_symlinks=False)

        # The ONLY file that must be deleted: exact vid_<12hex>.<ext>.
        bridge = os.path.join(videos, "vid_0123456789ab.mp4")
        stale(bridge)
        # Non-bridge look-alikes — must survive.
        name_like = os.path.join(videos, "vid_family.mp4")
        stale(name_like)
        plain = os.path.join(videos, "old.mp4")
        stale(plain)
        # Expired user subdirectory with a bridge-looking file inside — the
        # directory AND its content must survive (no recursion).
        nested_dir = os.path.join(videos, "album")
        os.makedirs(nested_dir)
        nested = os.path.join(nested_dir, "vid_abcdef012345.mp4")
        stale(nested)
        # Empty user subdirectory — must survive (never prune).
        empty_dir = os.path.join(videos, "empty")
        os.makedirs(empty_dir)
        # Intact stale symlink with a matching name — must NOT be unlinked.
        outside = os.path.join(self.base, "outside.mp4")
        stale(outside)
        link = os.path.join(videos, "vid_fedcba987654.mp4")
        os.symlink(outside, link)
        old = time.time() - 30 * 86400
        os.utime(link, (old, old), follow_symlinks=False)

        with mock.patch.object(cleanup_mod.config, "session_base_dir", self.base):
            removed = cleanup_mod.clean_session_data(retention_days=7)

        self.assertGreaterEqual(removed, 1)
        self.assertFalse(os.path.lexists(bridge), "exact bridge file must be removed")
        for keep in (name_like, plain, nested_dir, nested, empty_dir, link):
            self.assertTrue(os.path.lexists(keep), f"{keep} must survive TTL cleanup")
        self.assertTrue(os.path.islink(link), "intact symlink must not be unlinked")
        self.assertTrue(os.path.exists(outside), "symlink target must survive")
        self.assertTrue(os.path.isfile(nested), "nested bridge-looking file must survive")

    async def test_s1_plain_file_batch_ignores_media_cap(self):
        """S1: plain documents (type=4) are NOT counted by the image/video
        merge cap, so a pure-file burst stays one batch even beyond
        batch_max_images. media_count must count only images and videos.
        """
        import wechatbridge.main as mm
        from collections import deque
        with mock.patch.object(mm.config, "session_base_dir", self.base), \
             mock.patch.object(mm.config, "batch_debounce_text_s", 0.01), \
             mock.patch.object(mm.config, "batch_debounce_media_s", 0.01), \
             mock.patch.object(mm.config, "batch_debounce_max_s", 0.2), \
             mock.patch.object(mm.config, "batch_max_images", 2), \
             mock.patch.object(mm, "_inbox", deque()), \
             mock.patch.object(mm, "_inbox_arrived", None), \
             mock.patch.object(mm, "pending_confirm", None):
            for i in range(4):
                mm._inbox.append((self._file_msg(f"f-{i}"), None))
            result, _waiters = await mm._await_inbox()
        # A pure-file batch of 4 is NOT split by the cap (files don't count).
        self.assertIsInstance(result, dict)
        self.assertEqual(len(result["_batch_msgs"]), 4)
        self.assertFalse(result.get("_split_notice"), result)

    async def test_s1_video_batch_split_notice_wording(self):
        """S1 / must-fix #2: a pure-video burst IN the debounce window is
        bounded by batch_max_images (same cap as images), not an unbounded
        gather; 3 videos with cap=2 must split into 2 with a split notice.
        The notice must be neutral (about images/videos), never claiming an
        'image limit' for a video-only burst.  Exercises the real _await_inbox
        merge logic with an isolated inbox (no module-global waiter state).
        """
        import wechatbridge.main as mm
        from collections import deque
        with mock.patch.object(mm.config, "session_base_dir", self.base), \
             mock.patch.object(mm.config, "batch_debounce_text_s", 0.01), \
             mock.patch.object(mm.config, "batch_debounce_media_s", 0.01), \
             mock.patch.object(mm.config, "batch_debounce_max_s", 0.2), \
             mock.patch.object(mm.config, "batch_max_images", 2), \
             mock.patch.object(mm, "_inbox", deque()), \
             mock.patch.object(mm, "_inbox_arrived", None), \
             mock.patch.object(mm, "pending_confirm", None):
            for i in range(3):
                mm._inbox.append((self._video_msg(f"v-{i}"), None))
            result, _waiters = await mm._await_inbox()
        self.assertIsInstance(result, dict)
        self.assertEqual(len(result["_batch_msgs"]), 2)
        notice = result.get("_split_notice", "")
        self.assertIn("已达上限", notice)
        self.assertIn("图片/视频", notice)
        self.assertNotIn("单批图片已达上限", notice)

    async def test_video_batch_semaphore_peak_and_cancel_drain(self):
        """Must-fix #3: videos share the SAME Semaphore as images/files.  A
        real download_media_batch(concurrency=1) with 4 videos must have peak
        1; concurrency=3 → peak <= 3; cancellation drains in-flight tasks."""
        import wechatbridge.inbound_media as im

        for concurrency, expected in ((1, 1), (3, 3)):
            state = {"active": 0, "peak": 0}

            async def fake_video(client, session_dir, media, video_size=None):
                state["active"] += 1
                state["peak"] = max(state["peak"], state["active"])
                await asyncio.sleep(0.03)
                state["active"] -= 1
                return ("p", 4, "mp4", "sha", object())

            specs = [("video", {"aes_key": "AA", "encrypt_query_param": "q"}, "", 16)] * 4
            with mock.patch.object(im, "download_and_save_video", side_effect=fake_video):
                await im.download_media_batch(
                    MagicMock(), self.base, specs, concurrency=concurrency
                )
            if concurrency == 1:
                self.assertEqual(state["peak"], 1)
            else:
                self.assertLessEqual(state["peak"], 3)

        # Cancellation drains in-flight video tasks (no orphan streams).
        started = []

        async def slow_video(client, session_dir, media, video_size=None):
            started.append(asyncio.current_task())
            await asyncio.sleep(5)
            return ("p", 4, "mp4", "sha", object())

        with mock.patch.object(im, "download_and_save_video", side_effect=slow_video):
            task = asyncio.create_task(
                im.download_media_batch(
                    MagicMock(), self.base,
                    [("video", {"aes_key": "AA"}, "", 16)] * 4,
                    concurrency=1,
                )
            )
            await asyncio.sleep(0.05)
            self.assertTrue(started)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertTrue(all(t.cancelled() or t.done() for t in started))

    async def test_late_eof_times_out_and_cleans_part(self):
        """Should-fix #7: a slow stream whose LAST chunk arrives in time but
        whose EOF is late must be aborted by the total-deadline wait_for, and
        the .part file must be removed."""
        import base64
        from wechatbridge import ilink as il
        key = bytes(range(16))
        ct = il._encrypt_aes_ecb(os.urandom(16), key)
        client = il.ILinkClient()

        class _LateEofResp:
            headers = {}

            def raise_for_status(self):
                pass

            async def aiter_bytes(self):
                yield ct  # last chunk in time
                await asyncio.sleep(2)  # EOF arrives way past deadline

        class _LateEofStream:
            def __init__(self, *a, **kw):
                pass

            async def __aenter__(self):
                return _LateEofResp()

            async def __aexit__(self, *a):
                return False

        try:
            media = {"aes_key": base64.b64encode(key).decode(),
                     "encrypt_query_param": "q-eof"}
            client.http_client.stream = _LateEofStream
            dest = os.path.join(self.base, "late-eof.bin")
            with self.assertRaises(RuntimeError) as cm:
                await client.download_and_decrypt_media_to_path(
                    media, dest, max_bytes=1024, timeout=0.15,
                )
            self.assertIn("超时", str(cm.exception))
            self.assertFalse(os.path.exists(dest))
            self.assertFalse(os.path.exists(dest + ".part"))
        finally:
            await client.close()

    async def test_stream_timeout_joins_inflight_write_before_return(self):
        """M3/M4 regression: when the 0.2s deadline fires while a to_thread
        write() is still blocked, download_and_decrypt_media_to_path must NOT
        return to its caller until that write() has truly returned (so its
        close()/unlink() can never overlap the in-flight write)."""
        import base64
        from wechatbridge import ilink as il
        key = bytes(range(16))
        entered = threading.Event()
        release = threading.Event()
        finished = threading.Event()

        class _BlockingDest:
            def write(self, data):
                entered.set()
                release.wait(3)
                finished.set()
                return len(data)

            def flush(self):
                pass

            def close(self):
                pass

        class _Resp:
            headers = {}

            def raise_for_status(self):
                pass

            async def aiter_bytes(self):
                yield b"\x00" * 32  # one 16-byte plaintext emit -> one write()
                # EOF

        class _Stream:
            def __init__(self, *a, **kw):
                pass

            async def __aenter__(self):
                return _Resp()

            async def __aexit__(self, *a):
                return False

        client = il.ILinkClient()
        media = {
            "aes_key": base64.b64encode(key).decode(),
            "encrypt_query_param": "q-join",
        }
        client.http_client.stream = _Stream
        task = None
        try:
            task = asyncio.create_task(
                client.download_and_decrypt_media_to_path(
                    media, _BlockingDest(), max_bytes=10 ** 7, timeout=0.2,
                )
            )
            await asyncio.to_thread(entered.wait, 2)
            self.assertTrue(entered.is_set(), "write() must have been entered")
            # Let the function's OWN 0.2s deadline fire while write is blocked.
            await asyncio.sleep(0.4)
            self.assertFalse(finished.is_set(), "write must still be in flight")
            self.assertFalse(
                task.done(),
                "function returned to caller BEFORE the in-flight write finished",
            )
            release.set()  # let the blocked write() complete
            # M3/M4 assertion: the download itself must FAIL with a timeout
            # RuntimeError — never swallow the deadline and return normally.
            with self.assertRaises(RuntimeError) as cm:
                await asyncio.wait_for(task, 3)
            self.assertIn("超时", str(cm.exception))
        finally:
            release.set()  # idempotent: also covers an early-assert failure
            if task is not None and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
            await client.close()
        self.assertTrue(
            finished.is_set(),
            "write() must have returned before the function returned",
        )

    async def test_oracle3_string_dest_close_cancel_joined_and_propagated(self):
        """oracle should #3: in STRING ``dest`` path mode, a failure close()
        that blocks in a thread MUST be joined before os.remove, and a cancel()
        landing during that close must be re-raised as CancelledError (not
        swallowed and replaced by the decryption error)."""
        import base64
        from wechatbridge import ilink as il
        key = bytes(range(16))
        entered = threading.Event()
        close_done = threading.Event()
        remove_after_close = []

        real_remove = il.os.remove

        def spy_remove(path):
            remove_after_close.append(close_done.is_set())
            return real_remove(path)

        class _SlowCloseFO:
            """A real temp file object whose close() sleeps before closing."""
            def __init__(self, path):
                self._real = open(path, "wb")

            def write(self, data):
                return self._real.write(data)

            def flush(self):
                return self._real.flush()

            def fileno(self):
                return self._real.fileno()

            def close(self):
                entered.set()
                time.sleep(0.6)
                self._real.close()
                close_done.set()

        class _Resp:
            headers = {}

            def raise_for_status(self):
                pass

            async def aiter_bytes(self):
                yield b"\x00" * 32  # 16B plaintext then PKCS#7 failure

        class _Stream:
            def __init__(self, *a, **kw):
                pass

            async def __aenter__(self):
                return _Resp()

            async def __aexit__(self, *a):
                return False

        client = il.ILinkClient()
        media = {
            "aes_key": base64.b64encode(key).decode(),
            "encrypt_query_param": "q-close-cancel",
        }
        client.http_client.stream = _Stream
        dest = os.path.join(self.base, "oracle3-dest.bin")
        orig_open = il._open_exclusive_0600

        def patched_open(path):
            return _SlowCloseFO(path)

        task = None
        try:
            with mock.patch.object(il, "_open_exclusive_0600", side_effect=patched_open), \
                 mock.patch.object(il.os, "remove", side_effect=spy_remove):
                task = asyncio.create_task(
                    client.download_and_decrypt_media_to_path(
                        media, dest, max_bytes=10 ** 7, timeout=5,
                    )
                )
                await asyncio.to_thread(entered.wait, 2)
                self.assertTrue(entered.is_set(), "close() must have been entered")
                # Cancel AFTER close() entered its blocking sleep.
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
        finally:
            await client.close()
        self.assertTrue(close_done.is_set(),
                        "close() must fully return before the caller sees the end")
        self.assertTrue(remove_after_close and all(remove_after_close),
                        "os.remove must happen only after close() returned")
        self.assertFalse(os.path.exists(dest + ".part"))


class TestWCB1220R4VideoSave(unittest.IsolatedAsyncioTestCase):
    """Round-4 M1/M9: same-handle sniff + zero .part residue + no-CWD fallback."""

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.base = self._td.name
        self._pin_dsh_roots()

    def _pin_dsh_roots(self):
        """Pin BOTH dsh roots inside a throwaway temp dir (see R2 class).

        The TTL regression calls the REAL clean_session_data(retention_days=0);
        its dsh state / explicit-DSH_HOME sweeps must never reach the host.
        """
        from wechatbridge.config import config as _cfg
        self._dsh_td = tempfile.TemporaryDirectory()
        self.addCleanup(self._dsh_td.cleanup)
        self.dsh_state = os.path.join(self._dsh_td.name, "dsh_state")
        self.dsh_home = os.path.join(self._dsh_td.name, "dsh_home")
        os.makedirs(self.dsh_state)
        os.makedirs(self.dsh_home)
        for attr, val in (("dsh_state_dir", self.dsh_state),
                          ("dsh_home", self.dsh_home)):
            p = mock.patch.object(_cfg, attr, val)
            p.start()
            self.addCleanup(p.stop)

    def _sess(self):
        sess = os.path.join(self.base, "sess")
        os.makedirs(sess, exist_ok=True)
        return sess

    @staticmethod
    def _client(data, *, raise_exc=None):
        class _Client:
            async def download_and_decrypt_media_to_path(
                self, media, dest, *, max_bytes, timeout
            ):
                if raise_exc is not None:
                    raise raise_exc
                dest.write(data)
                dest.flush()
                return hashlib.sha256(data).hexdigest(), len(data)
        return _Client()

    async def test_m1_ogg_rejected_leaves_no_plaintext_part(self):
        """M1: OggS rejection (and empty / sniff failure / rename error) must
        leave ZERO plaintext .part behind; the sniff is done on the SAME handle
        that was written (no name-based re-open)."""
        from wechatbridge import inbound_media as im
        sess = self._sess()
        ogg = b"OggS" + b"\x00" * 40
        with self.assertRaises(ValueError) as cm:
            await im.download_and_save_video(
                self._client(ogg), sess, {"aes_key": "x"}
            )
        self.assertIn("ogg", str(cm.exception))
        videos = os.path.join(sess, "videos")
        self.assertEqual(os.listdir(videos), [], "no plaintext .part may remain")

    async def test_m1_empty_and_rename_error_leave_no_part(self):
        """M1: empty plaintext and a failed os.replace both reclaim the .part."""
        from wechatbridge import inbound_media as im
        sess = self._sess()
        # Empty plaintext -> ValueError, zero residue.
        with self.assertRaises(ValueError):
            await im.download_and_save_video(
                self._client(b""), sess, {"aes_key": "x"}
            )
        videos = os.path.join(sess, "videos")
        self.assertEqual(os.listdir(videos), [])
        # os.replace raises -> still zero residue.
        mp4 = b"\x00\x00\x00\x00ftypisom" + b"\x00" * 32
        with mock.patch.object(im.os, "replace", side_effect=OSError("boom")):
            with self.assertRaises(OSError):
                await im.download_and_save_video(
                    self._client(mp4), sess, {"aes_key": "x"}
                )
        self.assertEqual(os.listdir(videos), [])

    async def test_m9_no_dir_fd_uses_full_paths_not_cwd(self):
        """M9: simulate a Windows/no-dir_fd platform — all create/sniff/replace
        must use verified full paths under session_dir/videos, never bare
        relative names resolved against the process CWD.  A download failure
        must leave no .part in the session dir or the CWD."""
        from wechatbridge import inbound_media as im
        sess = self._sess()
        mp4 = b"\x00\x00\x00\x00ftypisom" + b"\x00" * 32
        cwd_before = set(os.listdir(os.getcwd()))
        # M9: simulate NATIVE Windows — os.name == "nt".  NO directory may be
        # opened with os.open (CRT open of a normal dir fails on Windows);
        # directories are validated via _is_symlink_or_reparse and touched only
        # by full joined paths.  Record every os.open path argument.
        opened_paths = []
        real_os_open = im.os.open

        def spy_open(path, *a, **kw):
            opened_paths.append((path, kw.get("dir_fd")))
            return real_os_open(path, *a, **kw)

        with mock.patch.object(im, "_HAS_O_DIRECTORY", False), \
             mock.patch.object(im, "_HAS_O_NOFOLLOW", False), \
             mock.patch.object(im.os, "name", "nt"), \
             mock.patch.object(im.os, "open", side_effect=spy_open):
            save_path, nbytes, ext, _sha, _item = (
                await im.download_and_save_video(
                    self._client(mp4), sess, {"aes_key": "x"}
                )
            )
            # Every os.open target must be a .part FILE (full path), never a
            # directory; Windows must never pass dir_fd.
            self.assertTrue(opened_paths, "the .part file must be opened")
            for opened, dfd in opened_paths:
                self.assertTrue(str(opened).endswith(".part"),
                                f"must not os.open a directory: {opened}")
                self.assertIsNone(dfd, "Windows must not use dir_fd")
            self.assertEqual(nbytes, len(mp4))
            self.assertEqual(ext, "mp4")
            videos = os.path.join(sess, "videos")
            self.assertEqual(
                os.path.normpath(os.path.dirname(save_path)),
                os.path.normpath(videos),
            )
            self.assertEqual(os.listdir(videos), [os.path.basename(save_path)])
            with open(save_path, "rb") as f:
                self.assertEqual(f.read(), mp4)
            # Failure path leaves no .part anywhere.
            with self.assertRaises(ValueError):
                await im.download_and_save_video(
                    self._client(b"OggS" + b"\x00" * 32), sess, {"aes_key": "x"}
                )
            self.assertEqual(
                os.listdir(videos), [os.path.basename(save_path)],
                "no .part residue after failure",
            )
        self.assertEqual(set(os.listdir(os.getcwd())), cwd_before,
                         "no bare relative file may land in the process CWD")

    async def test_ttl_retention_zero_keeps_active_part_removes_stale(self):
        """TTL race (real-entry): the active .part held by a REAL in-flight
        download_and_save_video — whose mtime is aged past the 600s grace —
        must NEVER be deleted by clean_session_data(retention_days=0), while
        an unregistered stale leftover .part is still reclaimed and the
        download completes normally.  Exercises the real registration key
        (full path) from the production entry, not a manual register().

        R7: the pause is an ASYNC barrier (``resume_event``), never a blocking
        wait inside the event loop — the loop stays free, so the sweep really
        runs WHILE the .part is aged and the download is still in flight (the
        old sync ``gate.wait()`` starved the loop and let the write refresh
        the mtime before the sweep ran, making the case flaky).
        """
        from wechatbridge import cleanup as cm
        from wechatbridge import config as cfg_mod
        from wechatbridge import inbound_media as im
        sess = self._sess()
        # Clean over the base that CONTAINS this session (user dir "sess").
        base = self._td.name
        videos = os.path.join(sess, "videos")
        os.makedirs(videos, exist_ok=True)
        mp4 = b"\x00\x00\x00\x00ftypisom" + b"\x00" * 32
        ready_event = asyncio.Event()   # .part created, download paused
        resume_event = asyncio.Event()  # test lets the write finish
        active_seen = []
        stale = os.path.join(videos, "vid_222222222222.part")
        with open(stale, "wb") as f:
            f.write(b"y")
        old = time.time() - 1000  # > the 600s grace window
        os.utime(stale, (old, old))

        class _PausingClient:
            async def download_and_decrypt_media_to_path(
                self, media, dest, *, max_bytes, timeout
            ):
                # Pause WITHOUT blocking the event loop: the sweep below runs
                # while this coroutine is suspended here.
                ready_event.set()
                await resume_event.wait()
                # Resume writing: a fresh write refreshes the mtime so the
                # committed final file has a NOW mtime (no other cleanup can
                # explain its survival).
                dest.write(mp4)
                dest.flush()
                return hashlib.sha256(mp4).hexdigest(), len(mp4)

        task = asyncio.create_task(
            im.download_and_save_video(_PausingClient(), sess, {"aes_key": "x"})
        )
        try:
            await asyncio.wait_for(ready_event.wait(), 5)
            self.assertTrue(ready_event.is_set(), "download must have started")
            self.assertFalse(resume_event.is_set())
            # Resolve the ACTIVE .part from the isolated videos/ dir (the only
            # other .part there) — never via Linux /proc/self/fd.
            parts = [n for n in os.listdir(videos) if n.endswith(".part")]
            self.assertEqual(len(parts), 2, f"active + stale .part: {parts}")
            active_name = [n for n in parts
                           if n != os.path.basename(stale)][0]
            active = os.path.join(videos, active_name)
            # The production entry must have registered the FULL path key.
            self.assertIn(
                os.path.normpath(active),
                {os.path.normpath(p) for p in cfg_mod.ACTIVE_PART_PATHS},
                "active .part must be registered under its full path",
            )
            # Age the ACTIVE .part past the grace window too (mtime-stall).
            os.utime(active, (old, old), follow_symlinks=False)
            active_seen.append(active)
            # Sweep WHILE the download is genuinely paused (resume_event unset
            # → the aged mtime is still in effect, nothing refreshed it).
            with mock.patch.object(cfg_mod.config, "session_base_dir", base):
                removed = cm.clean_session_data(retention_days=0)
            self.assertFalse(resume_event.is_set())
            self.assertEqual(removed, 1,
                             "exactly the unregistered stale .part may be removed")
            self.assertTrue(os.path.exists(active),
                            "the registered active .part must survive the sweep")
            self.assertFalse(os.path.exists(stale),
                             "unregistered stale .part must still be reclaimed")
            resume_event.set()
            save_path, nbytes, ext, _sha, _item = await task
        finally:
            resume_event.set()
            if not task.done():
                task.cancel()
        self.assertTrue(active_seen, "the active .part mtime must have been aged")
        self.assertTrue(os.path.exists(save_path),
                        "download must complete normally")
        self.assertEqual(nbytes, len(mp4))
        self.assertFalse(any(n.endswith(".part") for n in os.listdir(videos)),
                         "no .part residue after completion")
        self.assertEqual(os.listdir(videos), [os.path.basename(save_path)])

    async def test_oracle1_success_close_cancel_joined_before_unlink(self):
        """oracle #1: on the SUCCESS path, close() blocking ≥0.6s in a worker
        thread must be JOINED before any unlink / return: cancel() landing
        inside that close() must NOT let the task exit early — the .part
        cleanup happens only after close() truly returned, and the task ends
        as CancelledError."""
        from wechatbridge import inbound_media as im
        sess = self._sess()
        mp4 = b"\x00\x00\x00\x18ftypisom" + b"\x00" * 8
        close_entered = threading.Event()
        close_done = threading.Event()
        unlink_records = []
        # Capture the REAL unlink BEFORE any patching: im.os IS os, so a
        # reference captured after patching would be the spy itself.
        real_unlink_ref = [os.unlink]

        def spy_unlink(path, *a, **kw):
            unlink_records.append(close_done.is_set())
            return real_unlink_ref[0](path, *a, **kw)

        real_fdopen = os.fdopen

        class _SlowCloseFO:
            """A real file object whose close() sleeps before closing."""
            def __init__(self, fd):
                self._real = real_fdopen(fd, "r+b")

            def write(self, data):
                return self._real.write(data)

            def flush(self):
                return self._real.flush()

            def seek(self, *a):
                return self._real.seek(*a)

            def read(self, *a):
                return self._real.read(*a)

            def fileno(self):
                return self._real.fileno()

            def close(self):
                close_entered.set()
                time.sleep(0.6)
                self._real.close()
                close_done.set()

        class _FakeClient:
            async def download_and_decrypt_media_to_path(
                self, media, dest, *, max_bytes, timeout
            ):
                dest.write(mp4)
                return hashlib.sha256(mp4).hexdigest(), len(mp4)

        task = None
        try:
            # im.os IS os: patch the module attribute BEFORE _FakeClient runs
            # so every unlink (including cleanup's) goes through the spy.
            with mock.patch.object(im.os, "fdopen", side_effect=lambda fd, *a, **kw: _SlowCloseFO(fd)), \
                 mock.patch.object(im.os, "unlink", side_effect=spy_unlink):
                task = asyncio.create_task(
                    im.download_and_save_video(_FakeClient(), sess, {"aes_key": "x"})
                )
                await asyncio.to_thread(close_entered.wait, 2)
                self.assertTrue(close_entered.is_set(), "close() must have been entered")
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
        finally:
            # Let any lingering close thread finish BEFORE asserting.
            close_done.wait(3)
            if task is not None and not task.done():
                task.cancel()
        self.assertTrue(close_done.is_set(),
                        "close() must fully return before the task exits")
        self.assertTrue(task.cancelled(), "task must end as CancelledError")
        self.assertTrue(unlink_records and all(unlink_records),
                        "unlink may happen only after close() returned")
        videos = os.path.join(sess, "videos")
        self.assertEqual(os.listdir(videos), [],
                         ".part cleaned and no final name (not committed)")

    async def test_r7_success_path_close_error_aborts_commit(self):
        """R7 (reviewer must #3): a ``close()`` that reports a write error
        (ENOSPC) on the SUCCESS path must NEVER be swallowed — the function
        raises it, ``os.replace`` is not executed and the ``.part`` is
        reclaimed, so a write error surfaced only at close time can never be
        committed and reported to the model as a valid video."""
        from wechatbridge import inbound_media as im
        sess = self._sess()
        videos = os.path.join(sess, "videos")
        mp4 = b"\x00\x00\x00\x18ftypisom" + b"\x00" * 8
        real_fdopen = os.fdopen
        real_replace = os.replace
        replace_calls = []

        class _FailingCloseFO:
            def __init__(self, fd):
                self._real = real_fdopen(fd, "r+b")

            def write(self, data):
                return self._real.write(data)

            def flush(self):
                return self._real.flush()

            def seek(self, *a):
                return self._real.seek(*a)

            def read(self, *a):
                return self._real.read(*a)

            def fileno(self):
                return self._real.fileno()

            def close(self):
                # Flush to disk, then report the write error ONLY at close
                # time (the ENOSPC shape the reviewer described).
                self._real.flush()
                self._real.close()
                raise OSError("ENOSPC")

        def spy_replace(src, dst, **kw):
            replace_calls.append((src, dst))
            return real_replace(src, dst, **kw)

        with mock.patch.object(im.os, "fdopen",
                               side_effect=lambda fd, *a, **kw: _FailingCloseFO(fd)), \
             mock.patch.object(im.os, "replace", side_effect=spy_replace):
            with self.assertRaises(OSError) as cm:
                await im.download_and_save_video(
                    self._client(mp4), sess, {"aes_key": "x"}
                )
        self.assertIn("ENOSPC", str(cm.exception))
        self.assertEqual(replace_calls, [],
                         "os.replace must NEVER run when close() failed")
        self.assertEqual(os.listdir(videos), [],
                         "the .part must be reclaimed after a close error")

    async def test_oracle2_part_swapped_to_symlink_during_close_rejected(self):
        """oracle #2: while close() runs, swap the .part entry for a symlink
        pointing at an out-of-session canary.  The commit must be rejected,
        videos/ must keep ZERO residue, and the canary must be untouched —
        the foreign symlink is never unlinked by name, never followed."""
        from wechatbridge import inbound_media as im
        sess = self._sess()
        videos = os.path.join(sess, "videos")
        os.makedirs(videos, exist_ok=True)
        canary = os.path.join(self.base, "canary.bin")
        with open(canary, "wb") as f:
            f.write(b"SECRET")
        mp4 = b"\x00\x00\x00\x18ftypisom" + b"\x00" * 8
        real_fdopen = os.fdopen

        class _SwapDuringCloseFO:
            def __init__(self, fd):
                self._real = real_fdopen(fd, "r+b")

            def write(self, data):
                return self._real.write(data)

            def flush(self):
                return self._real.flush()

            def seek(self, *a):
                return self._real.seek(*a)

            def read(self, *a):
                return self._real.read(*a)

            def fileno(self):
                return self._real.fileno()

            def close(self):
                # Swap the .part entry for a symlink to the canary BEFORE
                # closing (simulating an attacker during the close window).
                # The temp name comes from the isolated videos/ dir (its only
                # entry) — never from Linux /proc/self/fd.
                parts = [n for n in os.listdir(videos) if n.endswith(".part")]
                part_path = os.path.join(videos, parts[0])
                os.unlink(part_path)
                os.symlink(canary, part_path)
                self._real.close()

        class _FakeClient:
            async def download_and_decrypt_media_to_path(
                self, media, dest, *, max_bytes, timeout
            ):
                dest.write(mp4)
                return hashlib.sha256(mp4).hexdigest(), len(mp4)

        with mock.patch.object(os, "fdopen",
                               side_effect=lambda fd, *a, **kw: _SwapDuringCloseFO(fd)):
            with self.assertRaises(ValueError) as cm:
                await im.download_and_save_video(_FakeClient(), sess, {"aes_key": "x"})
        self.assertIn("替换", str(cm.exception))
        # The foreign symlink entry is NEVER unlinked by name and never
        # followed: exactly the swapped .part symlink remains in videos/, no
        # final name, and the canary target outside is intact.
        listing = os.listdir(videos)
        self.assertEqual(len(listing), 1, f"videos/ residue: {listing}")
        self.assertTrue(listing[0].endswith(".part"))
        self.assertTrue(os.path.islink(os.path.join(videos, listing[0])))
        with open(canary, "rb") as f:
            self.assertEqual(f.read(), b"SECRET")

    async def test_m1_post_commit_dir_swap_rolls_back_final_name(self):
        """M1 rollback: after os.replace, if the delivered path's identity
        check fails (videos/ swapped for another directory), the function
        raises ValueError('视频提交后身份校验失败') AND the committed final
        name is rolled back from the ORIGINAL directory (videos_gone, still
        held by videos_fd) — while a FOREIGN entry swapped into that final
        name is left untouched (identity-guarded rollback, never a delete by
        name).

        R8 should #3: "the original directory is empty" is a POSIX (dir_fd)
        claim ONLY.  On the no-dir_fd path-fallback every stat/delete resolves
        through ``videos_dir``, which now names the NEW directory, so the entry
        in the moved-away directory is unreachable and is deliberately KEPT;
        that branch instead asserts the refusal plus the survival of a
        same-named file planted in the new directory.
        """
        from wechatbridge import inbound_media as im
        use_fd = (os.name != "nt" and im._HAS_O_DIRECTORY and im._HAS_O_NOFOLLOW
                  and os.open in getattr(os, "supports_dir_fd", ()))
        mp4 = b"\x00\x00\x00\x00ftypisom" + b"\x00" * 32
        real_replace = os.replace

        async def run_scenario(sess, *, plant_foreign, plant_new_entry=False,
                               no_dir_fd=False):
            videos = os.path.join(sess, "videos")
            os.makedirs(videos, exist_ok=True)
            gone = os.path.join(sess, "videos_gone")
            state = {"swapped": False}

            def replace_then_swap(src, dst, **kw):
                real_replace(src, dst, **kw)
                name = os.path.basename(str(dst))
                if state["swapped"] or not name.endswith(
                    (".mp4", ".webm", ".mkv", ".mov")
                ):
                    return
                state["swapped"] = True
                if plant_foreign:
                    # Swap OUR committed entry for a different inode under the
                    # same final name, inside the dir about to be moved away.
                    final = os.path.join(videos, name)
                    os.unlink(final)
                    with open(final, "wb") as f:
                        f.write(b"FOREIGN")
                # Swap videos/ for a DIFFERENT directory: the committed final
                # name now lives in the moved-away dir; the delivered path
                # no longer exists and identity must fail.
                os.rename(videos, gone)
                os.mkdir(videos, mode=0o700)
                if plant_new_entry:
                    # Another writer drops a same-named file into the NEW
                    # directory: the rollback must never delete it by name.
                    with open(os.path.join(videos, name), "wb") as f:
                        f.write(b"NEWFOREIGN")

            patchers = [mock.patch.object(os, "replace",
                                         side_effect=replace_then_swap)]
            if no_dir_fd:
                patchers += [
                    mock.patch.object(im, "_HAS_O_DIRECTORY", False),
                    mock.patch.object(im, "_HAS_O_NOFOLLOW", False),
                    mock.patch.object(im.os, "name", "nt"),
                ]
            for p in patchers:
                p.start()
            try:
                with self.assertRaises(ValueError) as cm:
                    await im.download_and_save_video(
                        self._client(mp4), sess, {"aes_key": "x"}
                    )
            finally:
                for p in reversed(patchers):
                    p.stop()
            self.assertIn("提交后身份校验失败", str(cm.exception))
            return videos, gone

        # (a) Rollback really runs: our committed final name is removed from
        # the ORIGINAL (moved-away) directory the held videos_fd still names.
        videos, gone = await run_scenario(self._sess(), plant_foreign=False)
        self.assertEqual(os.listdir(videos), [],
                         "no unverified final name may remain in videos/")
        self.assertTrue(os.path.isdir(gone), "the swapped-away dir must exist")
        if use_fd:
            self.assertEqual(os.listdir(gone), [],
                             "the committed final name must be rolled back from "
                             "the ORIGINAL videos_gone directory")
        else:
            # Path fallback: the original directory is unreachable by path, so
            # its entry is retained instead of deleted through a wrong path.
            self.assertEqual(len(os.listdir(gone)), 1,
                             f"unreachable original entry is retained: "
                             f"{os.listdir(gone)}")

        # (a2) no-dir_fd (path fallback): the delivery is refused AND a
        # same-named file planted in the NEW directory survives untouched.
        sess_nt = os.path.join(self.base, "sess_nt")
        os.makedirs(sess_nt)
        videos_nt, gone_nt = await run_scenario(
            sess_nt, plant_foreign=False, plant_new_entry=True, no_dir_fd=True
        )
        listing_nt = os.listdir(videos_nt)
        self.assertEqual(len(listing_nt), 1,
                         f"the new-dir entry must survive: {listing_nt}")
        with open(os.path.join(videos_nt, listing_nt[0]), "rb") as f:
            self.assertEqual(f.read(), b"NEWFOREIGN",
                             "never delete an entry through a swapped parent")
        self.assertEqual(len(os.listdir(gone_nt)), 1,
                         "the unreachable original entry is retained, not "
                         "deleted by name")

        # (b) A foreign entry swapped into the final name is NEVER deleted by
        # name: identity mismatch leaves it (and its bytes) alone.
        sess2 = os.path.join(self.base, "sess2")
        os.makedirs(sess2)
        videos2, gone2 = await run_scenario(sess2, plant_foreign=True)
        self.assertEqual(os.listdir(videos2), [],
                         "no unverified final name may remain in videos/")
        leftovers = os.listdir(gone2)
        self.assertEqual(len(leftovers), 1,
                         f"the foreign entry must survive: {leftovers}")
        self.assertTrue(leftovers[0].endswith(".mp4"),
                        f"unexpected leftover name: {leftovers}")
        with open(os.path.join(gone2, leftovers[0]), "rb") as f:
            self.assertEqual(f.read(), b"FOREIGN",
                             "the foreign file's bytes must be untouched")

    async def test_m1_inode_identity_swap_rejected(self):
        """M1: if the .part directory entry is swapped to a different inode
        during download, the commit must be rejected (never deliver a file
        whose bytes differ from those sniffed/hashed).  The externally swapped
        entry (state="swapped") is NOT unlinked by name — it survives."""
        import types
        from wechatbridge import inbound_media as im
        sess = self._sess()
        mp4 = b"\x00\x00\x00\x00ftypisom" + b"\x00" * 32
        client = self._client(mp4)
        captured = {}

        # Swap the .part directory entry to a DIFFERENT inode (a fresh regular
        # file with the same name) during download, simulating an external
        # replacement.  The pre-commit non-following stat must reject the
        # commit (state="swapped") and the finally must NEVER unlink the
        # foreign entry by name.
        real_open = os.open
        real_unlink = os.unlink

        def swapped_open(path, flags, *a, **kw):
            fd = real_open(path, flags, *a, **kw)
            if str(path).endswith(".part") and (flags & getattr(os, "O_CREAT", 0)):
                # This is the exclusive .part create: unlink the entry and
                # recreate a FOREIGN file under the same name; our fd keeps the
                # (now unlinked) original inode.
                try:
                    real_unlink(path, dir_fd=kw.get("dir_fd"))
                except OSError:
                    pass
                captured["swapped"] = True
                ffd = real_open(
                    path,
                    os.O_WRONLY | os.O_CREAT, 0o600,
                    dir_fd=kw.get("dir_fd"),
                )
                os.write(ffd, b"FOREIGN")
                os.close(ffd)
            return fd

        with mock.patch.object(im.os, "open", side_effect=swapped_open):
            with self.assertRaises(ValueError) as cm:
                await im.download_and_save_video(client, sess, {"aes_key": "x"})
        self.assertIn("替换", str(cm.exception))
        self.assertTrue(captured.get("swapped"))
        videos = os.path.join(sess, "videos")
        # state="swapped": the foreign entry must NEVER be unlinked by name —
        # it survives with its foreign content; nothing else may remain.
        listing = os.listdir(videos)
        self.assertEqual(
            len(listing), 1,
            f"swapped entry survives, nothing else may remain: {listing}",
        )
        self.assertTrue(listing[0].endswith(".part"))
        with open(os.path.join(videos, listing[0]), "rb") as f:
            self.assertEqual(f.read(), b"FOREIGN")
        self.assertFalse(
            any(n.endswith(".mp4") for n in listing),
            "no final name may exist for a swapped temp",
        )

    async def test_r8_fstat_failure_closes_raw_fd_and_keeps_foreign_entry(self):
        """R8 must #1 / R9 should #3: the bare FD returned by the exclusive
        ``os.open`` is owned by the function until ``os.fdopen`` takes it over.
        When ``os.fstat`` raises right after the create, that descriptor must be
        CLOSED (no FD leak) and — because the identity is then unknown
        (``written_stat is None``) — the entry must NOT be unlinked by name, so
        a foreign file swapped into the temp name survives untouched.

        Platform-honest fixture (R9 should #3): on a platform that CAN delete an
        open file (POSIX) the swap is REAL — the just-created entry is unlinked
        with the error NOT swallowed and the replacement is created with
        ``O_EXCL``, then the test asserts ``foreign_ino != our_ino``, so the
        ``b"FOREIGN"`` content really proves that a DIFFERENT inode survived.
        On Windows the unlink of the still-open temp file is refused, so no swap
        is possible and the content check would be vacuous (the bytes would land
        in OUR inode): that branch asserts the platform-invariant contract
        directly — ZERO ``os.unlink`` calls for an unknown identity and the bare
        FD closed."""
        from wechatbridge import inbound_media as im
        sess = self._sess()
        videos = os.path.join(sess, "videos")
        mp4 = b"\x00\x00\x00\x00ftypisom" + b"\x00" * 32
        real_open, real_unlink, real_fstat = os.open, os.unlink, os.fstat
        real_close = os.close
        can_swap = os.name != "nt"
        state = {"part_fd": None, "our_ino": None, "foreign_ino": None}
        closed, unlinks = [], []

        def spy_open(path, flags, *a, **kw):
            fd = real_open(path, flags, *a, **kw)
            if str(path).endswith(".part") and (flags & getattr(os, "O_CREAT", 0)):
                state["part_fd"] = fd
                state["our_ino"] = real_fstat(fd).st_ino
                if can_swap:
                    # REAL swap: the just-created entry MUST go away — an unlink
                    # error here means the fixture is broken, so it is NOT
                    # swallowed — and the replacement is created O_EXCL, so it
                    # is provably a DIFFERENT inode.
                    real_unlink(path, dir_fd=kw.get("dir_fd"))
                    ffd = real_open(
                        path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600,
                        dir_fd=kw.get("dir_fd"),
                    )
                    os.write(ffd, b"FOREIGN")
                    state["foreign_ino"] = real_fstat(ffd).st_ino
                    real_close(ffd)
                # Windows: an open file cannot be deleted, so no swap is
                # possible there — the platform-invariant assertions below
                # (zero unlink, bare FD closed) carry the test instead.
            return fd

        def spy_fstat(fd, *a, **kw):
            if state["part_fd"] is not None and fd == state["part_fd"]:
                raise OSError("simulated fstat failure")
            return real_fstat(fd, *a, **kw)

        def spy_close(fd):
            closed.append(fd)
            return real_close(fd)

        def spy_unlink(path, *a, **kw):
            unlinks.append((str(path), kw.get("dir_fd")))
            return real_unlink(path, *a, **kw)

        with mock.patch.object(im.os, "open", side_effect=spy_open), \
             mock.patch.object(im.os, "fstat", side_effect=spy_fstat), \
             mock.patch.object(im.os, "close", side_effect=spy_close), \
             mock.patch.object(im.os, "unlink", side_effect=spy_unlink):
            with self.assertRaises(OSError) as cm:
                await im.download_and_save_video(
                    self._client(mp4), sess, {"aes_key": "x"}
                )
        self.assertIn("simulated fstat failure", str(cm.exception))
        self.assertIsNotNone(state["part_fd"], "the .part must be os.open'ed")
        # Order matters for the regression signal: an UNKNOWN identity must not
        # delete by name (checked first — it is the destructive defect).
        self.assertEqual(
            unlinks, [],
            f"an UNKNOWN identity must never unlink by name: {unlinks}",
        )
        self.assertIn(state["part_fd"], closed,
                      "the bare FD from os.open must be closed (no FD leak)")
        if can_swap:
            self.assertIsNotNone(state["foreign_ino"])
            self.assertNotEqual(
                state["foreign_ino"], state["our_ino"],
                "the fixture must really swap in a NEW inode (O_EXCL create)",
            )
            listing = os.listdir(videos)
            self.assertEqual(len(listing), 1, f"videos/ residue: {listing}")
            self.assertTrue(listing[0].endswith(".part"))
            with open(os.path.join(videos, listing[0]), "rb") as f:
                self.assertEqual(f.read(), b"FOREIGN",
                                 "an UNKNOWN identity must never unlink by name")

    async def test_r8_hold_fd_pins_inode_and_swap_between_check_and_unlink(self):
        """R8 must #2 / R9 should #2: on POSIX the WRITTEN inode stays open
        (``hold_fd``, taken at exclusive-create time) until the post-commit
        verification AND the rollback are finished, so the saved
        ``(st_dev, st_ino)`` can never be a recycled inode number.  The
        rollback unlinks the final name only while the entry still carries that
        inode: an entry replaced BETWEEN the identity check and the delete
        survives untouched.  ``hold_fd`` never leaks (success and failure
        paths).

        The dir_fd assertions are gated on ``use_fd``: on the no-dir_fd path
        fallback every stat/delete resolves through ``videos_dir``, which now
        names the NEW directory, so the rollback deliberately never touches the
        moved-away entry.  That branch instead asserts the refusal, the survival
        of a same-named file planted in the NEW directory, and the retention of
        the unreachable original entry — the same split as
        ``test_m1_post_commit_dir_swap_rolls_back_final_name``."""
        from wechatbridge import inbound_media as im
        use_fd = (os.name != "nt" and im._HAS_O_DIRECTORY and im._HAS_O_NOFOLLOW
                  and os.open in getattr(os, "supports_dir_fd", ()))
        real_dup, real_close = os.dup, os.close
        real_replace, real_unlink, real_stat = os.replace, os.unlink, os.stat
        dups, closes = [], []

        def spy_dup(fd):
            new = real_dup(fd)
            dups.append((fd, new))
            return new

        def spy_close(fd):
            closes.append(fd)
            return real_close(fd)

        mp4 = b"\x00\x00\x00\x00ftypisom" + b"\x00" * 32

        async def run_scenario(sess, *, no_dir_fd):
            """Commit, then move videos/ away — and, on the dir_fd path, replace
            the committed entry right after our identity check passed."""
            videos = os.path.join(sess, "videos")
            gone = os.path.join(sess, "videos_gone")
            state = {"swapped": False, "name": None, "planted": False}

            def replace_then_swap(src, dst, **kw):
                real_replace(src, dst, **kw)
                name = os.path.basename(str(dst))
                if state["swapped"] or not name.endswith(
                    (".mp4", ".webm", ".mkv", ".mov")
                ):
                    return
                state["swapped"] = True
                state["name"] = name
                # The committed entry becomes unreachable through the delivered
                # path (its directory is moved away); the held videos_fd still
                # names the original directory.
                os.rename(videos, gone)
                os.mkdir(videos, mode=0o700)
                if no_dir_fd:
                    # Path fallback: another writer drops a same-named file into
                    # the NEW directory — the rollback must never delete it.
                    with open(os.path.join(videos, name), "wb") as f:
                        f.write(b"NEWFOREIGN")

            def stat_then_swap_in_foreign(path, *a, **kw):
                st = real_stat(path, *a, **kw)
                if (use_fd and not no_dir_fd and not state["planted"]
                        and state["name"] is not None
                        and kw.get("follow_symlinks") is False
                        and os.path.basename(str(path)) == state["name"]):
                    # Our identity check just PASSED (it matched written_stat):
                    # replace the entry with a FOREIGN file before the delete.
                    state["planted"] = True
                    target = os.path.join(gone, state["name"])
                    real_unlink(target)
                    with open(target, "wb") as f:
                        f.write(b"FOREIGN2")
                return st

            patchers = [
                mock.patch.object(im.os, "dup", side_effect=spy_dup),
                mock.patch.object(im.os, "close", side_effect=spy_close),
                mock.patch.object(os, "replace", side_effect=replace_then_swap),
                mock.patch.object(os, "stat",
                                  side_effect=stat_then_swap_in_foreign),
            ]
            if no_dir_fd:
                patchers += [
                    mock.patch.object(im, "_HAS_O_DIRECTORY", False),
                    mock.patch.object(im, "_HAS_O_NOFOLLOW", False),
                    mock.patch.object(im.os, "name", "nt"),
                ]
            for p in patchers:
                p.start()
            try:
                with self.assertRaises(ValueError) as cm:
                    await im.download_and_save_video(
                        self._client(mp4), sess, {"aes_key": "x"}
                    )
            finally:
                for p in reversed(patchers):
                    p.stop()
            self.assertIn("提交后身份校验失败", str(cm.exception))
            return state, videos, gone

        # (1) FAILURE path (dir_fd): the post-commit verification fails
        # (videos/ was swapped away) AND the final entry is replaced BETWEEN
        # our identity check and the delete — the foreign replacement must
        # survive, and hold_fd must not leak.  This is the destructive-defect
        # signal, so it is checked first.
        if use_fd:
            sess2 = os.path.join(self.base, "sess2")
            os.makedirs(sess2)
            state, _videos2, gone2 = await run_scenario(sess2, no_dir_fd=False)
            self.assertTrue(state["planted"],
                            "the rollback identity check must have run")
            leftovers = os.listdir(gone2)
            self.assertEqual(len(leftovers), 1,
                             f"the swapped-in entry must survive: {leftovers}")
            with open(os.path.join(gone2, leftovers[0]), "rb") as f:
                self.assertEqual(f.read(), b"FOREIGN2",
                                 "a replacement between check and delete must "
                                 "not be unlinked")
            self.assertEqual(len(dups), 1,
                             "hold_fd must be held on the failure path too")
            self.assertIn(dups[0][1], closes,
                          "hold_fd must be closed on the failure path")
            dups.clear()
            closes.clear()

        # (1b) FAILURE path (no dir_fd / path fallback): every stat/delete
        # resolves through videos_dir, which now names the NEW directory, so the
        # rollback identity check never runs on the moved-away entry.  That IS
        # the correct production behaviour (never delete through a swapped
        # parent), so the assertions are: delivery refused, the same-named file
        # planted in the NEW directory survives untouched, and the unreachable
        # original entry is retained instead of deleted by name.
        sess3 = os.path.join(self.base, "sess3")
        os.makedirs(sess3)
        state3, videos3, gone3 = await run_scenario(sess3, no_dir_fd=True)
        self.assertTrue(state3["swapped"], "the swap scenario must have run")
        listing3 = os.listdir(videos3)
        self.assertEqual(len(listing3), 1,
                         f"the new-dir entry must survive: {listing3}")
        with open(os.path.join(videos3, listing3[0]), "rb") as f:
            self.assertEqual(f.read(), b"NEWFOREIGN",
                             "never delete an entry through a swapped parent")
        self.assertEqual(len(os.listdir(gone3)), 1,
                         "the unreachable original entry is retained, not "
                         "deleted by name")
        self.assertEqual(dups, [],
                         "Windows (no dir_fd) must not hold a second handle")

        # (2) SUCCESS path: hold_fd is taken (POSIX) and always closed.
        sess = self._sess()
        dups.clear()
        closes.clear()
        with mock.patch.object(im.os, "dup", side_effect=spy_dup), \
             mock.patch.object(im.os, "close", side_effect=spy_close):
            save_path, nbytes, ext, _sha, _item = (
                await im.download_and_save_video(
                    self._client(mp4), sess, {"aes_key": "x"}
                )
            )
        self.assertEqual(nbytes, len(mp4))
        self.assertEqual(ext, "mp4")
        self.assertTrue(os.path.exists(save_path))
        if use_fd:
            self.assertEqual(len(dups), 1,
                             "POSIX must hold the written inode open")
            self.assertIn(dups[0][1], closes,
                          "hold_fd must be closed on the success path")

    async def test_r9_early_fail_holds_inode_until_after_unlink_and_dup_fail_skips_unlink(self):
        """R9 must #1: the WRITTEN inode is pinned (``hold_fd``) from the
        exclusive CREATE, not from the successful sniff, so EVERY early failure
        path reclaims the ``.part`` by identity while that inode is provably
        still ours.

        Filesystem independent by construction: the assertions are about the FD
        lifecycle at the moment of the delete, so they hold identically on ext4,
        tmpfs and btrfs (no inode-number reuse has to be provoked).

        (a) download failure and Ogg sniff failure: at the instant ``os.unlink``
            runs, ``hold_fd`` is still OPEN and still names the created inode
            (same ``(st_dev, st_ino)``); after the call it is closed (EBADF).
        (b) ``os.dup`` raising ``OSError("EMFILE")``: there is no anchor, so
            NOTHING is unlinked by name (fail safe — the entry is left to the
            TTL sweeper) and the bare FD is still closed.
        """
        from wechatbridge import inbound_media as im
        sess = self._sess()
        videos = os.path.join(sess, "videos")
        mp4 = b"\x00\x00\x00\x00ftypisom" + b"\x00" * 32
        ogg = b"OggS" + b"\x00" * 40
        real_open, real_unlink, real_close = os.open, os.unlink, os.close
        real_dup, real_fstat = os.dup, os.fstat

        async def run_once(client, *, expect, fail_dup=False):
            ev = {"raw_fd": None, "written_stat": None, "hold_fd": None,
                  "dups": 0, "unlinks": [], "closed": [], "anchor": [],
                  "videos": videos}

            def spy_open(path, flags, *a, **kw):
                fd = real_open(path, flags, *a, **kw)
                if str(path).endswith(".part") and (
                    flags & getattr(os, "O_CREAT", 0)
                ):
                    ev["raw_fd"] = fd
                    st = real_fstat(fd)
                    ev["written_stat"] = (st.st_dev, st.st_ino)
                return fd

            def spy_dup(fd):
                ev["dups"] += 1
                if fail_dup:
                    raise OSError("EMFILE")
                new = real_dup(fd)
                ev["hold_fd"] = new
                return new

            def spy_unlink(path, *a, **kw):
                ev["unlinks"].append((str(path), kw.get("dir_fd")))
                if ev["hold_fd"] is not None:
                    # The inode must still be PINNED at the delete: only then is
                    # the recorded (st_dev, st_ino) a live identity instead of a
                    # possibly recycled inode number.  real_fstat raises if the
                    # descriptor was already closed.
                    st = real_fstat(ev["hold_fd"])
                    ev["anchor"].append((st.st_dev, st.st_ino))
                return real_unlink(path, *a, **kw)

            def spy_close(fd):
                ev["closed"].append(fd)
                return real_close(fd)

            with mock.patch.object(im.os, "open", side_effect=spy_open), \
                 mock.patch.object(im.os, "dup", side_effect=spy_dup), \
                 mock.patch.object(im.os, "unlink", side_effect=spy_unlink), \
                 mock.patch.object(im.os, "close", side_effect=spy_close):
                with self.assertRaises(expect) as cm:
                    await im.download_and_save_video(
                        client, sess, {"aes_key": "x"}
                    )
            ev["err"] = cm.exception
            return ev

        if os.name == "nt":
            # Windows never dups (a second handle would block our own
            # os.replace/os.unlink), so there is no POSIX anchor to assert.
            # R10: the branch must not accept ANY OSError (a create-time
            # PermissionError/ENOSPC would never reach the download callback
            # and would still report dups == 0), and it must not report success
            # when the rollback is broken — so the injected exception object is
            # identified and the .part is proven RECLAIMED.
            injected_err = OSError("sim download failure")
            ev = await run_once(
                self._client(b"", raise_exc=injected_err),
                expect=OSError,
            )
            self.assertIs(ev["err"], injected_err,
                          "the download callback must really have been reached")
            self.assertEqual(ev["dups"], 0,
                             "Windows must not hold a second handle")
            self.assertEqual(len(ev["unlinks"]), 1,
                             f"the .part must be reclaimed exactly once: "
                             f"{ev['unlinks']}")
            self.assertEqual(os.listdir(ev["videos"]), [],
                             "nt rollback must remove stale .part")
            return

        # (a1) download failure — early, BEFORE any sniff.
        ev = await run_once(
            self._client(b"", raise_exc=OSError("sim download failure")),
            expect=OSError,
        )
        self.assertEqual(ev["dups"], 1, "the created inode must be pinned once")
        self.assertIsNotNone(ev["hold_fd"])
        self.assertEqual(len(ev["unlinks"]), 1,
                         f"the .part must be reclaimed once: {ev['unlinks']}")
        self.assertEqual(
            ev["anchor"], [ev["written_stat"]],
            "hold_fd must still pin the CREATED inode at the unlink",
        )
        self.assertIn(ev["hold_fd"], ev["closed"])
        with self.assertRaises(OSError) as cm:
            real_fstat(ev["hold_fd"])
        self.assertEqual(cm.exception.errno, errno.EBADF,
                         "hold_fd must be closed when the call returns")
        self.assertEqual(os.listdir(videos), [], "no .part residue")

        # (a2) Ogg sniff failure — also BEFORE the old (post-sniff) dup point.
        ev = await run_once(self._client(ogg), expect=ValueError)
        self.assertEqual(ev["dups"], 1, "the created inode must be pinned once")
        self.assertIsNotNone(ev["hold_fd"])
        self.assertEqual(len(ev["unlinks"]), 1,
                         f"the .part must be reclaimed once: {ev['unlinks']}")
        self.assertEqual(
            ev["anchor"], [ev["written_stat"]],
            "hold_fd must still pin the CREATED inode at the unlink",
        )
        self.assertIn(ev["hold_fd"], ev["closed"])
        with self.assertRaises(OSError) as cm:
            real_fstat(ev["hold_fd"])
        self.assertEqual(cm.exception.errno, errno.EBADF,
                         "hold_fd must be closed when the call returns")
        self.assertEqual(os.listdir(videos), [], "no .part residue")

        # (b) os.dup fails: NO anchor => never delete by name (fail safe), and
        # the bare FD from os.open is still closed.
        ev = await run_once(self._client(mp4), expect=OSError, fail_dup=True)
        self.assertEqual(ev["dups"], 1)
        self.assertIsNone(ev["hold_fd"])
        self.assertEqual(ev["unlinks"], [],
                         "no anchor => nothing may be deleted by name")
        self.assertIn(ev["raw_fd"], ev["closed"],
                      "the bare FD must still be closed when the dup fails")
        self.assertEqual(len(os.listdir(videos)), 1,
                         "the un-anchored .part is left to the TTL sweeper")

    async def test_r10_nt_zero_st_ino_refuses_deliver_and_refuses_unlink(self):
        """R10 must #1 (Windows trust boundary): on a volume without file
        reference numbers Windows reports ``st_ino == 0`` ([MS-FSCC] 2.4.20),
        so ``(st_dev, st_ino)`` matches EVERY file there and is worthless as an
        identity.  A zero identity must therefore be treated as UNKNOWN on the
        nt path — the existing fail-safe contract — which is asserted here end
        to end:

        (a) an external file swapped into the temp name right at the pre-commit
            identity check is NEVER delivered: the call raises, no final name
            is created and the foreign bytes are never returned to the model;
        (b) a failed download rolls back with ZERO ``os.unlink`` calls, so an
            external file planted under the temp name survives untouched (the
            entry is left to the TTL sweeper, never deleted by name).  The
            swap is injected AFTER the real write handle's close worker
            returned and BEFORE the rollback decision, so the fixture never
            tries to unlink a still-open ``.part`` (native Windows raises
            PermissionError there).
        """
        from wechatbridge import inbound_media as im
        mp4 = b"\x00\x00\x00\x00ftypisom" + b"\x00" * 32
        foreign = b"FOREIGN-PAYLOAD"
        # Capture the REAL functions BEFORE patching: im.os IS os, so a
        # reference taken afterwards would be the spy itself.
        real_open, real_stat, real_fstat = os.open, os.stat, os.fstat
        real_unlink = os.unlink

        def zero_id(st):
            """What a no-file-ID volume reports: identity zeroed, everything
            else (mode/size/times) intact so os.path.isdir and friends work."""
            return os.stat_result((
                st.st_mode, 0, 0, st.st_nlink, st.st_uid, st.st_gid,
                st.st_size, st.st_atime, st.st_mtime, st.st_ctime,
            ))

        def make_planters(ev):
            """Spies that record the created .part and can swap in a foreign
            file under the SAME name (POSIX allows unlinking an open file)."""
            def spy_open(path, flags, *a, **kw):
                fd = real_open(path, flags, *a, **kw)
                if str(path).endswith(".part") and (
                    flags & getattr(os, "O_CREAT", 0)
                ):
                    ev["part"] = str(path)
                return fd

            def plant():
                ev["planted"] = True
                real_unlink(ev["part"])
                ffd = real_open(
                    ev["part"], os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600
                )
                os.write(ffd, foreign)
                os.close(ffd)

            def spy_fstat(fd, *a, **kw):
                return zero_id(real_fstat(fd, *a, **kw))

            return spy_open, plant, spy_fstat

        # (a) PRE-COMMIT swap: the external file replaces the temp entry at the
        # very identity check that decides the commit.
        sess = self._sess()
        videos = os.path.join(sess, "videos")
        ev = {"part": None, "planted": False}
        spy_open, plant, spy_fstat = make_planters(ev)

        def spy_stat(path, *a, **kw):
            if (not ev["planted"] and ev["part"] is not None
                    and kw.get("follow_symlinks") is False
                    and os.path.normpath(str(path))
                    == os.path.normpath(ev["part"])):
                # This is the pre-commit identity stat of the temp entry.
                plant()
            return zero_id(real_stat(path, *a, **kw))

        with mock.patch.object(im.os, "name", "nt"), \
             mock.patch.object(im, "_HAS_O_DIRECTORY", False), \
             mock.patch.object(im, "_HAS_O_NOFOLLOW", False), \
             mock.patch.object(im.os, "open", side_effect=spy_open), \
             mock.patch.object(im.os, "stat", side_effect=spy_stat), \
             mock.patch.object(im.os, "fstat", side_effect=spy_fstat):
            with self.assertRaises(ValueError) as cm:
                await im.download_and_save_video(
                    self._client(mp4), sess, {"aes_key": "x"}
                )
        self.assertIn("替换", str(cm.exception),
                      "a zero (unusable) identity must refuse the commit")
        self.assertTrue(ev["planted"],
                        "the fixture must really swap in an external file")
        listing = os.listdir(videos)
        self.assertFalse(
            any(n.endswith((".mp4", ".mov", ".webm", ".mkv")) for n in listing),
            f"an external file must never be delivered as the video: {listing}",
        )
        self.assertEqual(len(listing), 1,
                         f"only the foreign temp entry may remain: {listing}")
        with open(os.path.join(videos, listing[0]), "rb") as f:
            self.assertEqual(f.read(), foreign,
                             "the foreign bytes must never be delivered")

        # (b) DOWNLOAD FAILURE: the external file planted under the temp name
        # must NOT be unlinked by name (zero unlink calls) — an unusable
        # identity is UNKNOWN, exactly like a missing one.
        sess2 = os.path.join(self.base, "sess_r10_nt")
        os.makedirs(sess2)
        videos2 = os.path.join(sess2, "videos")
        ev2 = {"part": None, "planted": False, "unlinks": []}
        spy_open2, plant2, spy_fstat2 = make_planters(ev2)
        injected_err = OSError("sim download failure")

        def spy_stat2(path, *a, **kw):
            # Zero identity on EVERY stat too: this is what a no-file-ID
            # volume looks like, so a name-based delete would match.
            return zero_id(real_stat(path, *a, **kw))

        def spy_unlink(path, *a, **kw):
            ev2["unlinks"].append((str(path), kw.get("dir_fd")))
            return real_unlink(path, *a, **kw)

        class _FailingClient:
            async def download_and_decrypt_media_to_path(
                self, media, dest, *, max_bytes, timeout
            ):
                raise injected_err

        real_join = im._join_close_task

        async def planting_join(task):
            # R11 fixture fix: another writer replaces the temp entry with its
            # own file.  The swap happens only AFTER the real write handle's
            # close worker has truly returned — on native Windows unlinking a
            # still-OPEN ``.part`` raises PermissionError, which would abort the
            # fixture before the rollback under test — and BEFORE the rollback
            # decision that follows the join in the finally.
            joined = await real_join(task)
            if not ev2["planted"]:
                plant2()
            return joined

        with mock.patch.object(im.os, "name", "nt"), \
             mock.patch.object(im, "_HAS_O_DIRECTORY", False), \
             mock.patch.object(im, "_HAS_O_NOFOLLOW", False), \
             mock.patch.object(im.os, "open", side_effect=spy_open2), \
             mock.patch.object(im.os, "stat", side_effect=spy_stat2), \
             mock.patch.object(im.os, "fstat", side_effect=spy_fstat2), \
             mock.patch.object(im.os, "unlink", side_effect=spy_unlink), \
             mock.patch.object(im, "_join_close_task", new=planting_join):
            with self.assertRaises(OSError) as cm2:
                await im.download_and_save_video(
                    _FailingClient(), sess2, {"aes_key": "x"}
                )
        self.assertIs(cm2.exception, injected_err,
                      "the download callback must really have been reached")
        self.assertTrue(ev2["planted"],
                        "the fixture must really plant an external file")
        self.assertEqual(ev2["unlinks"], [],
                         f"a zero identity must never unlink by name: "
                         f"{ev2['unlinks']}")
        listing2 = os.listdir(videos2)
        self.assertEqual(len(listing2), 1,
                         f"the foreign entry must survive the rollback: "
                         f"{listing2}")
        self.assertTrue(listing2[0].endswith(".part"),
                        f"unexpected leftover name: {listing2}")
        with open(os.path.join(videos2, listing2[0]), "rb") as f:
            self.assertEqual(f.read(), foreign,
                             "an external file must never be deleted by name")

    async def test_r11_nt_post_commit_hash_mismatch_swapped_and_cancel_joined(
        self,
    ):
        """R11 (Windows trust boundary): the post-commit CONTENT check.

        (a) The size is compared FIRST and the hash read is bounded to
            ``nbytes + 1`` — an externally grown file is never read to EOF.  A
            delivered file whose CONTENT differs (same LENGTH, same inode: the
            Windows identity check is not pinned by an open handle, so only
            the content hash can refuse it) raises
            ``ValueError('视频提交后身份校验失败')`` and is marked swapped, i.e.
            the suspicious entry is NOT unlinked by name — the mismatching
            bytes stay where they are instead of being destroyed.
        (b) The hash runs in its own worker task joined with the close-style
            shield loop: cancelling the download while that thread is still
            reading must NOT finish the coroutine (the read handle has to be
            closed first) — it exits with ``CancelledError`` only AFTER the
            thread returned, and only then rolls the final name back.
        """
        from wechatbridge import inbound_media as im
        mp4 = b"\x00\x00\x00\x00ftypisom" + b"\x00" * 32
        foreign = bytes(b ^ 0x5A for b in mp4)
        self.assertEqual(len(foreign), len(mp4))
        self.assertNotEqual(foreign, mp4)

        # (a0) the helper itself: the read STOPS at max_bytes and the number of
        # bytes actually read is returned alongside the digest.
        probe = os.path.join(self.base, "probe.bin")
        with open(probe, "wb") as f:
            f.write(b"A" * 10 + b"B" * 990)
        self.assertEqual(
            im._sha256_file_chunked(probe, max_bytes=10),
            (hashlib.sha256(b"A" * 10).hexdigest(), 10),
            "the read must stop at max_bytes and report what it read",
        )
        self.assertEqual(
            im._sha256_file_chunked(probe),
            (hashlib.sha256(b"A" * 10 + b"B" * 990).hexdigest(), 1000),
            "an unbounded read still hashes to EOF",
        )

        # (a) CONTENT mismatch after the commit: refused, entry preserved.
        sess = self._sess()
        videos = os.path.join(sess, "videos")
        real_replace = os.replace
        real_hash = im._sha256_file_chunked
        hash_calls = []

        def replace_then_rewrite(src, dst, **kw):
            real_replace(src, dst, **kw)
            name = os.path.basename(str(dst))
            if not name.endswith((".mp4", ".mov", ".webm", ".mkv")):
                return
            # Same LENGTH, different bytes, SAME inode: the post-commit
            # identity check still matches (nothing pins that inode on
            # Windows), so only the content hash can refuse this delivery.
            with open(os.path.join(videos, name), "r+b") as f:
                f.write(foreign)

        def spy_hash(path, chunk=1 << 20, max_bytes=None):
            hash_calls.append((str(path), max_bytes))
            return real_hash(path, chunk=chunk, max_bytes=max_bytes)

        with mock.patch.object(im.os, "name", "nt"), \
             mock.patch.object(im, "_HAS_O_DIRECTORY", False), \
             mock.patch.object(im, "_HAS_O_NOFOLLOW", False), \
             mock.patch.object(os, "replace",
                               side_effect=replace_then_rewrite), \
             mock.patch.object(im, "_sha256_file_chunked", new=spy_hash):
            with self.assertRaises(ValueError) as cm:
                await im.download_and_save_video(
                    self._client(mp4), sess, {"aes_key": "x"}
                )
        self.assertEqual(str(cm.exception), "视频提交后身份校验失败",
                         "a content mismatch must refuse the delivery")
        self.assertEqual(
            len(hash_calls), 1,
            f"the delivered content must be hashed exactly once: {hash_calls}",
        )
        self.assertEqual(
            hash_calls[0][1], len(mp4) + 1,
            "the post-commit read must be bounded to nbytes + 1",
        )
        listing = os.listdir(videos)
        self.assertEqual(
            len(listing), 1,
            f"a suspicious entry must be preserved, not deleted: {listing}",
        )
        with open(os.path.join(videos, listing[0]), "rb") as f:
            self.assertEqual(f.read(), foreign,
                             "the mismatching bytes must not be unlinked")

        # (b) cancellation during the hash read: joined, never detached.
        sess2 = os.path.join(self.base, "sess_r11_cancel")
        os.makedirs(sess2)
        videos2 = os.path.join(sess2, "videos")
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        log = []

        def blocking_hash(path, chunk=1 << 20, max_bytes=None):
            log.append(("hash-enter", max_bytes))
            entered.set()
            release.wait(10)
            log.append(("hash-exit", max_bytes))
            return hashlib.sha256(mp4).hexdigest(), len(mp4)

        real_unlink = os.unlink

        def spy_unlink(path, *a, **kw):
            log.append(("unlink", os.path.basename(str(path))))
            return real_unlink(path, *a, **kw)

        with mock.patch.object(im.os, "name", "nt"), \
             mock.patch.object(im, "_HAS_O_DIRECTORY", False), \
             mock.patch.object(im, "_HAS_O_NOFOLLOW", False), \
             mock.patch.object(im, "_sha256_file_chunked",
                               new=blocking_hash), \
             mock.patch.object(os, "unlink", side_effect=spy_unlink):
            task = asyncio.ensure_future(
                im.download_and_save_video(
                    self._client(mp4), sess2, {"aes_key": "x"}
                )
            )
            for _ in range(500):
                if entered.is_set():
                    break
                await asyncio.sleep(0.01)
            self.assertTrue(entered.is_set(),
                            "the post-commit hash must really be running")
            task.cancel()
            await asyncio.sleep(0.05)
            self.assertFalse(
                task.done(),
                "a cancelled download must WAIT for the hash thread (open read "
                "handle) instead of detaching and unlinking under it",
            )
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
        exit_entry = ("hash-exit", len(mp4) + 1)
        self.assertIn(exit_entry, log,
                      f"the hash thread must have returned: {log}")
        unlinks = [e for e in log if e[0] == "unlink"]
        self.assertEqual(
            len(unlinks), 1,
            f"the unverified final name must be rolled back exactly once: {log}",
        )
        self.assertLess(
            log.index(exit_entry), log.index(unlinks[0]),
            "the read handle must be closed BEFORE the rollback unlink",
        )
        self.assertEqual(os.listdir(videos2), [],
                         "a cancelled delivery must leave no final name")

    async def test_no_dir_fd_unknown_or_swapped_parent_refuses_commit_and_unlink(self):
        """Non-use_fd parent-dir guard fails closed when videos_stat is None
        (e.g. Windows zero st_ino on dir while file st_ino is non-zero) or when
        videos_dir is swapped to a different real directory before commit."""
        from wechatbridge import inbound_media as im

        mp4 = b"\x00\x00\x00\x18ftypisom" + b"\x00" * 8
        real_stat = os.stat
        real_replace = os.replace
        real_unlink = os.unlink

        # (a) Windows non-use_fd: videos_dir reports st_ino == 0 (videos_stat=None)
        # while the .part file reports a real non-zero identity (written_stat != None).
        # Must refuse BEFORE os.replace and refuse _unlink_video_temp by name.
        sess_a = os.path.join(self.base, "sess_parent_zero")
        os.makedirs(sess_a)
        videos_a = os.path.join(sess_a, "videos")
        os.makedirs(videos_a)

        def stat_zero_dir(path, *a, **kw):
            st = real_stat(path, *a, **kw)
            if os.path.normpath(str(path)) == os.path.normpath(videos_a):
                return os.stat_result((
                    st.st_mode, 0, st.st_dev, st.st_nlink, st.st_uid, st.st_gid,
                    st.st_size, st.st_atime, st.st_mtime, st.st_ctime,
                ))
            return st

        replace_spy = mock.Mock(side_effect=real_replace)
        unlink_spy = mock.Mock(side_effect=real_unlink)
        with mock.patch.object(im, "_HAS_O_DIRECTORY", False), \
             mock.patch.object(im, "_HAS_O_NOFOLLOW", False), \
             mock.patch.object(im.os, "name", "nt"), \
             mock.patch.object(im.os, "stat", side_effect=stat_zero_dir), \
             mock.patch.object(im.os, "replace", replace_spy), \
             mock.patch.object(im.os, "unlink", unlink_spy):
            with self.assertRaisesRegex(ValueError, "拒绝提交"):
                await im.download_and_save_video(
                    self._client(mp4), sess_a, {"aes_key": "x"}
                )
            replace_spy.assert_not_called()
            unlink_spy.assert_not_called()
            parts = [n for n in os.listdir(videos_a) if n.endswith(".part")]
            self.assertEqual(len(parts), 1)
            part_st = real_stat(os.path.join(videos_a, parts[0]), follow_symlinks=False)
            # Direct _unlink_video_temp with expect_parent_id=None must fail closed
            removed = im._unlink_video_temp(
                parts[0], -1, videos_a,
                use_fd=False,
                expect_id=(part_st.st_dev, part_st.st_ino),
                expect_parent_id=None,
            )
            self.assertFalse(removed)
            unlink_spy.assert_not_called()
            self.assertTrue(os.path.exists(os.path.join(videos_a, parts[0])))

        # (b) Non-use_fd: videos_dir is swapped to another real directory mid-download
        # while the temp file inode is hardlinked into the new dir so file inode still
        # matches written_stat. Pre-commit guard must reject BEFORE os.replace.
        sess_b = os.path.join(self.base, "sess_parent_swapped")
        os.makedirs(sess_b)
        videos_b = os.path.join(sess_b, "videos")
        moved_b = os.path.join(sess_b, "videos_moved")
        os.makedirs(videos_b)

        class _SwappingClient:
            async def download_and_decrypt_media_to_path(
                self, media, dest, *, max_bytes, timeout
            ):
                dest.write(mp4)
                dest.flush()
                part_names = [n for n in os.listdir(videos_b) if n.endswith(".part")]
                os.rename(videos_b, moved_b)
                os.mkdir(videos_b)
                os.link(
                    os.path.join(moved_b, part_names[0]),
                    os.path.join(videos_b, part_names[0]),
                )
                return hashlib.sha256(mp4).hexdigest(), len(mp4)

        replace_spy_b = mock.Mock(side_effect=real_replace)
        with mock.patch.object(im, "_HAS_O_DIRECTORY", False), \
             mock.patch.object(im, "_HAS_O_NOFOLLOW", False), \
             mock.patch.object(im.os, "name", "nt"), \
             mock.patch.object(im.os, "replace", replace_spy_b):
            with self.assertRaisesRegex(ValueError, "拒绝提交"):
                await im.download_and_save_video(
                    _SwappingClient(), sess_b, {"aes_key": "x"}
                )
            replace_spy_b.assert_not_called()
            self.assertFalse(
                any(n.endswith(".mp4") for n in os.listdir(videos_b)),
                "must never commit into a swapped parent directory",
            )


# ---------------------------------------------------------------------------
# Runtime-audit hardening batch (fix/audit-hardening, baseline 8d90986):
# 1) outbox flush cancel-safety (no re-send of delivered items/chunks),
# 2) cancelled-turn memory hygiene (no empty-reply dedup lock),
# 3) relogin drain must not wait the never-ending _serial_worker,
# 4) agy fresh-session retry coverage for the quota-fallback / stream-retry
#    rounds.
# ---------------------------------------------------------------------------


class TestOutboxCancelSafetyFlush(unittest.IsolatedAsyncioTestCase):
    """Item 1: /stop 取消冲刷中的 flush 不得重发已发送条目/分片。"""

    def setUp(self):
        from wechatbridge import main as mm
        from wechatbridge import outbox
        self.mm = mm
        self.outbox = outbox
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.path = os.path.join(self._td.name, "outbox.json")
        self._orig_token = mm._latest_context_token
        self._orig_user = mm._last_inbound_user
        mm.reset_context_token()
        self.addCleanup(self._restore)
        outbox._reset_outbox_state_for_tests()

    def _restore(self):
        self.mm._latest_context_token = self._orig_token
        self.mm._last_inbound_user = self._orig_user
        self.outbox._reset_outbox_state_for_tests()

    def _client(self):
        client = MagicMock()
        client.state = MagicMock()
        client.state.baseurl = "https://ilink.test"
        client.state.bot_token = "tok"
        client._reply_to_user = "u1"
        client.send_message = AsyncMock(return_value=SendResult.OK)
        client.send_media = AsyncMock(return_value=SendResult.OK)
        return client

    async def test_cancel_mid_flush_keeps_only_undelivered_items(self):
        with mock.patch.object(self.mm.config, "pending_reply_path", self.path), \
             mock.patch.object(self.mm, "_latest_context_token", "ctx"):
            self.outbox._outbox_append({"kind": "text", "text": "one"})
            self.outbox._outbox_append({"kind": "text", "text": "two"})
            self.outbox._outbox_append({"kind": "text", "text": "three"})

            deliver_calls = []
            started = asyncio.Event()
            release = asyncio.Event()

            async def _deliver(client, payload, token):
                deliver_calls.append(payload["text"])
                if len(deliver_calls) == 2:
                    started.set()
                    await release.wait()  # item two hangs until the cancel lands
                    return True
                return True

            with mock.patch.object(self.mm, "_deliver_now", new=_deliver):
                task = asyncio.create_task(
                    self.mm.flush_pending_replies(self._client(), "ctx"))
                await asyncio.wait_for(started.wait(), 2.0)
                task.cancel()      # /stop hits while item two is in flight
                release.set()      # the shielded send still finishes OK
                with self.assertRaises(asyncio.CancelledError):
                    await task

            # Item one was sent BEFORE the cancel and item two completed
            # (shielded); only the undelivered "three" may remain on disk.
            state = self.outbox._outbox_load_state()
            self.assertEqual([i["text"] for i in state.items], ["three"])
            self.assertTrue(state.flush_header_sent,
                            "header was consumed by item one")

            # Re-flush after the cancel: ONLY the undelivered item goes out,
            # without a duplicate 补发 header and without re-sending one/two.
            deliver_calls.clear()

            async def _deliver2(client, payload, token):
                deliver_calls.append(payload["text"])
                return True

            with mock.patch.object(self.mm, "_deliver_now", new=_deliver2):
                await self.mm.flush_pending_replies(self._client(), "ctx")
            self.assertEqual(len(deliver_calls), 1)
            self.assertIn("three", deliver_calls[0])
            self.assertNotIn("补发", deliver_calls[0])
            self.assertEqual(self.outbox._outbox_load(), [])

    async def test_missing_media_notice_requires_success_before_drop(self):
        item = {"kind": "media", "path": os.path.join(self._td.name, "gone.png")}
        for outcome, cancel in ((SendResult.FAILED, True), (False, False),
                                (None, False), (asyncio.CancelledError, True),
                                (SendResult.OK, True)):
            with self.subTest(outcome=outcome, cancel=cancel), \
                 mock.patch.object(self.mm.config, "pending_reply_path", self.path):
                self.assertFalse(os.path.exists(item["path"]))
                self.assertTrue(self.outbox._outbox_save([item]))
                started, release = asyncio.Event(), asyncio.Event()

                async def notify(client, text, **kwargs):
                    started.set()
                    await release.wait()
                    if outcome is asyncio.CancelledError:
                        raise asyncio.CancelledError("notice died")
                    return outcome

                async def drain(task, release):
                    release.set()
                    if not task.done():
                        task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

                with mock.patch.object(self.mm, "send_to_user", new=AsyncMock(
                        side_effect=notify)) as send, \
                     mock.patch.object(self.mm, "_deliver_now", new_callable=AsyncMock) as deliver:
                    task = asyncio.create_task(self.mm.flush_pending_replies(
                        client=self._client(), context_token="ctx"))
                    self.addAsyncCleanup(drain, task, release)
                    await asyncio.wait_for(started.wait(), 2.0)
                    self.assertEqual(send.await_count, 1)
                    if cancel:
                        self.assertTrue(task.cancel("stop"))
                    release.set()
                    if cancel:
                        with self.assertRaises(asyncio.CancelledError):
                            await task
                    else:
                        await task
                    self.assertEqual(send.await_count, 1)
                    deliver.assert_not_awaited()
                    self.assertFalse(send.call_args.kwargs["queue_on_failure"])
                    with open(self.path, encoding="utf-8") as f:
                        self.assertEqual(json.load(f), [] if outcome is SendResult.OK else [item])

                if outcome is not SendResult.OK:
                    with mock.patch.object(self.mm, "send_to_user", new=AsyncMock(
                            return_value=SendResult.OK)) as send:
                        await self.mm.flush_pending_replies(client=self._client(), context_token="ctx")
                        self.assertEqual(send.await_count, 1)
                        with open(self.path, encoding="utf-8") as f:
                            self.assertEqual(json.load(f), [])

    async def test_cancel_mid_chunked_text_does_not_resend_sent_chunks(self):
        client = self._client()
        sent = []
        started = asyncio.Event()
        release = asyncio.Event()

        async def _send(**kw):
            sent.append(kw["text"])
            if len(sent) == 2:
                started.set()
                await release.wait()
            return SendResult.OK
        client.send_message = AsyncMock(side_effect=_send)

        with mock.patch.object(self.mm.config, "pending_reply_path", self.path), \
             mock.patch.object(self.mm, "_latest_context_token", "ctx"), \
             mock.patch.object(self.mm.config, "message_chunk_chars", 10):
            self.outbox._outbox_append({"kind": "text", "text": "A" * 50})
            task = asyncio.create_task(
                self.mm.flush_pending_replies(client, "ctx"))
            await asyncio.wait_for(started.wait(), 2.0)
            task.cancel()
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await task

            # The queued item (flush header + 50 chars, chunk limit 10)
            # splits into MULTIPLE chunks; the shielded send finished ALL
            # of them, so the item left the queue and re-flushes send
            # nothing again. All assertions stay INSIDE the patched path.
            self.assertGreater(len(sent), 1,
                               "multi-chunk send must run under cancel")
            self.assertTrue(all(c.strip() for c in sent))
            self.assertEqual(self.outbox._outbox_load(), [])
            first_count = len(sent)
            await self.mm.flush_pending_replies(client, "ctx")
            await self.mm.flush_pending_replies(client, "ctx")
            self.assertEqual(len(sent), first_count,
                             "re-flushes must not re-send any chunk")

    async def test_double_cancel_mid_flush_keeps_only_undelivered_items(self):
        """C-gate: TWO interleaved cancels must still wait for the in-flight
        item's real outcome, persist it, then re-raise the FIRST cancel."""
        with mock.patch.object(self.mm.config, "pending_reply_path", self.path), \
             mock.patch.object(self.mm, "_latest_context_token", "ctx"):
            self.outbox._outbox_append({"kind": "text", "text": "A"})
            self.outbox._outbox_append({"kind": "text", "text": "B"})
            self.outbox._outbox_append({"kind": "text", "text": "C"})

            deliver_calls = []
            started = asyncio.Event()
            release = asyncio.Event()

            async def _deliver(client, payload, token):
                deliver_calls.append(payload["text"])
                if len(deliver_calls) == 2:
                    started.set()
                    await release.wait()  # item B hangs until released
                    return True
                return True

            with mock.patch.object(self.mm, "_deliver_now", new=_deliver):
                task = asyncio.create_task(
                    self.mm.flush_pending_replies(self._client(), "ctx"))
                await asyncio.wait_for(started.wait(), 2.0)
                task.cancel()          # cancel #1 lands while B is in flight
                for _ in range(3):     # let the handler reach its real-outcome wait
                    await asyncio.sleep(0)
                task.cancel()          # cancel #2 interleaved
                release.set()          # B's send completes OK afterwards
                with self.assertRaises(asyncio.CancelledError):
                    await task

            # B really finished (shielded through BOTH cancels): only the
            # undelivered C may remain on disk.
            state = self.outbox._outbox_load_state()
            self.assertEqual([i["text"] for i in state.items], ["C"])
            self.assertTrue(state.flush_header_sent,
                            "header was consumed by item A")

            deliver_calls.clear()

            async def _deliver2(client, payload, token):
                deliver_calls.append(payload["text"])
                return True

            with mock.patch.object(self.mm, "_deliver_now", new=_deliver2):
                await self.mm.flush_pending_replies(self._client(), "ctx")
            self.assertEqual(len(deliver_calls), 1)
            self.assertIn("C", deliver_calls[0])
            self.assertNotIn("补发", deliver_calls[0])
            self.assertEqual(self.outbox._outbox_load(), [])


class TestCancelTurnMemoryHygiene(unittest.IsolatedAsyncioTestCase):
    """Item 2: 取消轮次不得污染记忆；空回复行可被真实回复替换且幂等保持。"""

    def setUp(self):
        from wechatbridge import main as mm
        self.mm = mm
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self._patchers = [
            mock.patch.object(mm.config, "session_base_dir", self.td.name),
            mock.patch.object(mm.config, "progress_notice", False),
        ]
        for p in self._patchers:
            p.start()
            self.addCleanup(p.stop)

    def _client(self):
        client = MagicMock()
        client.state = MagicMock()
        client.state.baseurl = "https://x"
        client.state.bot_token = "t"
        client.send_message = AsyncMock(return_value=SendResult.OK)
        return client

    async def test_process_message_marks_cancelled_record_before_hooks(self):
        import wechatbridge.postrun as postrun
        seen = []
        postrun.clear_post_run_hooks()
        self.addCleanup(postrun.clear_post_run_hooks)
        postrun.register_post_run_hook(lambda rec: seen.append(rec))

        async def _cancelled(client, msg):
            raise asyncio.CancelledError()

        msg = {"from_user_id": "u", "context_token": "c",
               "item_list": [{"type": 1, "text_item": {"text": "hi"}}]}
        with mock.patch.object(self.mm, "_process_message_impl", new=_cancelled):
            with self.assertRaises(asyncio.CancelledError):
                await self.mm.process_message(self._client(), msg)
        self.assertEqual(len(seen), 1)
        self.assertTrue(getattr(seen[0], "cancelled", False),
                        "cancelled turn must be flagged for post-run hooks")

    async def test_cancelled_turn_skipped_by_memory_hook(self):
        import wechatbridge.memory as memory_mod
        import wechatbridge.memory_store as ms
        import wechatbridge.postrun as postrun
        from wechatbridge.memory import _post_run_hook
        from wechatbridge.postrun import TurnRecord
        from wechatbridge.result import RunResult, RunStatus

        base = os.path.join(self.td.name, "mem")
        db_path = os.path.join(base, "memory.db")
        self.addCleanup(ms.close_all_memory_connections)
        with mock.patch.object(ms, "ensure_memory_dirs", return_value=base), \
             mock.patch.object(memory_mod.config, "memory_enabled", True):
            ms.init_db(db_path)
            postrun.start_background_worker(maxsize=8)
            rec = TurnRecord(
                user_text="hi",
                run_result=RunResult(text="x", status=RunStatus.OK),
                cancelled=True,
                source_msg_ids=["msg-1"],
            )
            _post_run_hook(rec)
            dropped = await postrun.shutdown_background(timeout=2)
            self.assertEqual(dropped, 0)
            conn = ms.get_connection(db_path)
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM turns").fetchone()[0], 0,
                "a cancelled turn must never enter persistent memory")

    async def test_dedup_empty_reply_row_can_be_filled_idempotence_kept(self):
        import wechatbridge.memory as memory_mod
        import wechatbridge.memory_store as ms
        from wechatbridge.media import MediaItem
        from wechatbridge.memory import _ingest_turn_sync
        from PIL import Image

        base = os.path.join(self.td.name, "mem")
        sess = os.path.join(self.td.name, "sess")
        os.makedirs(sess, exist_ok=True)
        fp = os.path.join(sess, "picture.png")
        with Image.new("RGB", (8, 8), "blue") as image:
            image.save(fp)
        item = MediaItem(kind="image", local_path=fp, mime="image/png")
        db_path = os.path.join(base, "memory.db")
        self.addCleanup(ms.close_all_memory_connections)
        self.addCleanup(memory_mod.vector.invalidate_cache)
        embedder = MagicMock(model_id="dedup-model", dim=2, supports_image=True)
        embedder.embed_text.return_value = [[1.0, 0.0]]
        embedder.embed_image.return_value = [1.0, 0.0]

        def _payload(*, reply_text, dedup_key, status="ok", media=()):
            return {
                "epoch": None, "ts": time.time(), "user_text": "同一句话",
                "reply_text": reply_text, "media": media, "instance": "default",
                "dedup_key": dedup_key, "backend": "agy", "model": "m",
                "status": status, "continued": False, "send_ok": True,
                "artifacts": "[]", "session_dir": sess,
            }

        with mock.patch.object(ms, "ensure_memory_dirs", return_value=base), \
             mock.patch.object(memory_mod.config, "memory_enabled", True), \
             mock.patch.object(memory_mod.config, "embed_provider", "gemini"), \
             mock.patch.object(memory_mod.config, "embed_daily_token_limit", 0), \
             mock.patch.object(memory_mod.vector, "_shutdown", False), \
             mock.patch.object(memory_mod.embed, "get_embedder", return_value=embedder), \
             mock.patch.object(ms, "evict_media_lru", wraps=ms.evict_media_lru) as evict:
            # 1) An empty reply has no media, but its original vector is stored.
            _ingest_turn_sync(_payload(reply_text="", dedup_key="dk-1", status="error"))
            embedder.embed_text.assert_called_once_with(["同一句话\n"])
            embedder.embed_image.assert_not_called()
            self.assertEqual(evict.call_count, 1)
            conn = ms.get_connection(db_path)
            rows = conn.execute(
                "SELECT id, reply_text FROM turns WHERE dedup_key='dk-1'").fetchall()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0][1], "")
            turn_id = rows[0][0]
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM turn_media").fetchone()[0], 0)
            old_blob = conn.execute("SELECT vec FROM embeddings").fetchone()[0]
            self.assertEqual(old_blob, memory_mod.embed.pack_f32([1.0, 0.0], 2))

            # 2) Fill the same row AND archive/link media and refresh its vector.
            embedder.embed_text.return_value = [[0.0, 1.0]]
            _ingest_turn_sync(_payload(reply_text="真实回复", dedup_key="dk-1", media=(item,)))
            self.assertEqual(embedder.embed_text.call_count, 2)
            embedder.embed_text.assert_called_with(["同一句话\n真实回复"])
            self.assertEqual(embedder.embed_image.call_count, 1)
            self.assertEqual(evict.call_count, 2)
            rows = conn.execute(
                "SELECT id, reply_text, status FROM turns WHERE dedup_key='dk-1'").fetchall()
            self.assertEqual(rows, [(turn_id, "真实回复", "ok")])
            media_rows = conn.execute(
                "SELECT tm.turn_id, tm.ord, m.rel_path FROM turn_media tm "
                "JOIN media m ON m.sha256=tm.sha256").fetchall()
            self.assertEqual(len(media_rows), 1)
            self.assertEqual(media_rows[0][:2], (turn_id, 0))
            archived = os.path.join(base, "media", media_rows[0][2])
            self.assertTrue(os.path.isfile(archived))
            with open(fp, "rb") as source, open(archived, "rb") as archive:
                self.assertEqual(source.read(), archive.read())
            embedder.embed_image.assert_called_once_with(archived, "image/png")
            blobs = conn.execute(
                "SELECT vec FROM embeddings WHERE owner_type='turn' AND owner_id=?",
                (str(turn_id),)).fetchall()
            self.assertEqual(blobs, [(memory_mod.embed.pack_f32([0.0, 1.0], 2),)])
            self.assertNotEqual(blobs[0][0], old_blob)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM embeddings").fetchone()[0], 2)

            # 3) A non-empty dedup is a no-op, including media/vector/eviction.
            _ingest_turn_sync(_payload(reply_text="又一条", dedup_key="dk-1", media=(item,)))
            self.assertEqual(embedder.embed_text.call_count, 2)
            self.assertEqual(embedder.embed_image.call_count, 1)
            self.assertEqual(evict.call_count, 2)
            rows = conn.execute(
                "SELECT reply_text FROM turns WHERE dedup_key='dk-1'").fetchall()
            self.assertEqual(rows, [("真实回复",)])
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM turn_media").fetchone()[0], 1)

            # 4) Without a dedup id, the normal INSERT path still runs.
            _ingest_turn_sync(_payload(reply_text="无 id 回复", dedup_key=None))
            self.assertEqual(embedder.embed_text.call_count, 3)
            self.assertEqual(evict.call_count, 3)
            total = conn.execute("SELECT COUNT(*) FROM turns").fetchone()[0]
            self.assertEqual(total, 2)
            last = conn.execute(
                "SELECT reply_text FROM turns ORDER BY id DESC LIMIT 1").fetchone()
            self.assertEqual(last[0], "无 id 回复")


class TestReloginDrainSkipsSerialWorker(unittest.IsolatedAsyncioTestCase):
    """Item 3: 重登录排空不得把永不结束的 _serial_worker 一起 wait 到超时。"""

    async def test_relogin_drain_does_not_wait_drain_timeout(self):
        from wechatbridge import main as main_mod

        fake_client = MagicMock()
        fake_client.state = MagicMock()
        fake_client.state.load.return_value = True
        fake_client.state.baseurl = "https://ilink.test"
        fake_client.state.bot_token = "tok-1"
        fake_client.close = AsyncMock()

        poll_calls = 0

        async def _fake_get_updates(buf, baseurl, bot_token):
            nonlocal poll_calls
            poll_calls += 1
            if poll_calls == 1:
                return ([
                    {"message_type": 1, "from_user_id": "u1",
                     # Unique message_id: the process-wide msg dedup cache
                     # outlives a single test, so a generic "m1" here would
                     # make later tests (e.g. TestMainLoopSerialWiring) skip
                     # their own m1 as a duplicate when classes run in this
                     # order.
                     "context_token": "c1", "message_id": "m-relogin-drain"},
                ], "buf-1")
            fake_client.state.bot_token = ""  # token died -> relogin path
            return ([], "buf-1")

        fake_client.get_updates = _fake_get_updates

        class _StopLoop(BaseException):
            pass

        orig_sleep = asyncio.sleep

        async def _fake_sleep(secs):
            if secs == 2:
                raise _StopLoop()
            return await orig_sleep(secs)

        async def _fake_pm(client, msg):
            return None

        with mock.patch.object(main_mod, "ILinkClient", return_value=fake_client), \
             mock.patch.object(main_mod, "_DRAIN_TIMEOUT_S", 5.0), \
             mock.patch.object(main_mod, "ensure_runtime_dirs"), \
             mock.patch.object(main_mod, "clean_scratch"), \
             mock.patch.object(main_mod, "update_check_loop", new=MagicMock()), \
             mock.patch.object(main_mod, "periodic_clean_scratch", new=MagicMock()), \
             mock.patch.object(main_mod, "_spawn_bg"), \
             mock.patch.object(main_mod, "process_message", new=_fake_pm), \
             mock.patch.object(main_mod.asyncio, "sleep", new=_fake_sleep):
            t0 = time.monotonic()
            with self.assertRaises(_StopLoop):
                await asyncio.wait_for(main_mod.main_loop(), timeout=15.0)
            elapsed = time.monotonic() - t0

        # The old code waited the FULL _DRAIN_TIMEOUT_S (5s) for the
        # never-ending serial worker; the fix must finish far below it.
        self.assertLess(elapsed, 2.5,
                        f"relogin drain took {elapsed:.1f}s; it must not wait "
                        "for _serial_worker up to _DRAIN_TIMEOUT_S")
        fake_client.close.assert_awaited_once()

    async def test_relogin_worker_exception_still_closes_client(self):
        """C-gate: a serial worker that died on its own error must not skip
        client.close() in the relogin finally block."""
        from wechatbridge import main as main_mod

        fake_client = MagicMock()
        fake_client.state = MagicMock()
        fake_client.state.load.return_value = True
        fake_client.state.baseurl = "https://ilink.test"
        fake_client.state.bot_token = "tok-1"
        fake_client.close = AsyncMock()

        poll_calls = 0

        async def _fake_get_updates(buf, baseurl, bot_token):
            nonlocal poll_calls
            poll_calls += 1
            if poll_calls == 1:
                # One real scheduler yield so the dying worker's first step
                # runs BEFORE the relogin finally cancels it. No message is
                # dispatched: a dead worker can never consume an enqueued
                # turn, and this test targets the worker-exception path only.
                await asyncio.sleep(0)
                return ([], "buf-0")
            fake_client.state.bot_token = ""  # token died -> relogin path
            return ([], "buf-1")

        fake_client.get_updates = _fake_get_updates

        class _StopLoop(BaseException):
            pass

        orig_sleep = asyncio.sleep

        async def _fake_sleep(secs):
            if secs == 2:
                raise _StopLoop()
            return await orig_sleep(secs)

        async def _dying_worker(client):
            # Dies on its own error BEFORE the relogin finally runs.
            raise RuntimeError("worker boom")

        async def _fake_pm(client, msg):
            return None

        with mock.patch.object(main_mod, "ILinkClient", return_value=fake_client), \
             mock.patch.object(main_mod, "_DRAIN_TIMEOUT_S", 5.0), \
             mock.patch.object(main_mod, "ensure_runtime_dirs"), \
             mock.patch.object(main_mod, "clean_scratch"), \
             mock.patch.object(main_mod, "update_check_loop", new=MagicMock()), \
             mock.patch.object(main_mod, "periodic_clean_scratch", new=MagicMock()), \
             mock.patch.object(main_mod, "_spawn_bg"), \
             mock.patch.object(main_mod, "_serial_worker", _dying_worker), \
             mock.patch.object(main_mod, "process_message", new=_fake_pm), \
             mock.patch.object(main_mod.asyncio, "sleep", new=_fake_sleep):
            with self.assertRaises(_StopLoop):
                await asyncio.wait_for(main_mod.main_loop(), timeout=15.0)

        # The worker's own exception was logged, NOT propagated: the
        # connection close must still run.
        fake_client.close.assert_awaited_once()


class TestAgyBudgetRetryFromFallbackAndStreamRound(unittest.IsolatedAsyncioTestCase):
    """Item 4: 配额回退/流式重试轮命中内联媒体预算时也必须 fresh-session 重试一次。"""

    BUDGET_ERR_MAIN = (
        "Error: request inline media budget exceeded: this conversation's "
        "inline media is over the cap"
    )

    def setUp(self):
        from wechatbridge.config import config
        self.td = tempfile.mkdtemp(prefix="wb-agy-budget2-")
        self._patchers = [
            mock.patch.object(config, "session_base_dir", self.td),
            mock.patch.dict(
                os.environ,
                {"HOME": self.td, "WECHATBRIDGE_HOST_HOME": self.td},
                clear=False,
            ),
            mock.patch.object(
                config, "agy_scratch_dir", os.path.join(self.td, "scratch")
            ),
        ]
        for p in self._patchers:
            p.start()

    def tearDown(self):
        for p in self._patchers:
            p.stop()
        shutil.rmtree(self.td, ignore_errors=True)

    def _prepare(self, model):
        from wechatbridge.workspace import ensure_session_dir
        from wechatbridge.runner_common import save_prefs
        sess = ensure_session_dir()
        with open(os.path.join(sess, ".initialized.agy"), "w") as f:
            f.write("1")
        save_prefs({"backend": "agy", "model": model, "effort": ""})
        return sess

    def test_quota_cards_sanitize_model_labels_preserving_account_scope(self):
        from wechatbridge import security
        from wechatbridge.formatting import format_cli_error

        fake_key = "LIVEKEY_fixture_9f3a1c2d"
        invalid = ("model`\n- 伪造行", "/root/secret/key", "\u2800/etc/passwd", fake_key)
        with mock.patch.object(security, "_iter_live_magpie_keys", return_value=[fake_key]):
            for raw in ("quota exceeded", "Third-party quota reached. Resets in 2h"):
                for model in ("known-model", "", None, "   ", True, {}, 0, *invalid):
                    with self.subTest(raw=raw, model=model):
                        card = format_cli_error(raw, backend="agy", model=model)
                        if model in invalid:
                            self.assertIn("`未知（无效模型名）`", card)
                            self.assertNotIn(model, card)
                            self.assertNotIn("伪造行", card)
                        elif model == "known-model":
                            self.assertIn("`known-model`", card)
                        else:
                            self.assertIn("当前账号额度已用尽", card)
                            self.assertNotIn("默认（未指定）", card)

    async def test_model_commands_sanitize_unknown_and_switch_echoes(self):
        from wechatbridge import agy, grok, codex, pig
        from wechatbridge.result import RunResult, RunStatus

        models = ["known-model", "/root/private-model"]
        listed = RunResult(text="\n".join(models), status=RunStatus.OK)
        with mock.patch.object(agy, "_run_agy_subcommand", new=AsyncMock(return_value=listed)), \
             mock.patch.object(grok, "_run_grok_subcommand", new=AsyncMock(return_value=listed)), \
             mock.patch.object(codex, "_fetch_codex_model_list", new=AsyncMock(return_value=models)):
            for mod, handler, title in (
                (agy, agy.handle_slash_command, "模型不存在"),
                (grok, grok.handle_grok_slash_command, "模型不存在"),
                (codex, codex.handle_codex_slash_command, "模型不存在"),
                (pig, pig.handle_pig_slash_command, "模型不可用"),
            ):
                queries = ["nonexistent-model", "bad`\n- 伪造行", "/root/secret/key"]
                if mod is not pig:
                    queries += ["known-model", "/root/private-model", "/root/private"]
                for name in queries:
                    switched = mod is not pig and name not in queries[:3]
                    expected = name if name in ("nonexistent-model", "known-model") else "未知（无效模型名）"
                    with self.subTest(backend=mod.__name__, name=name), \
                         mock.patch.object(mod, "update_active_prefs") as update:
                        card = await handler("/model " + name)
                        self.assertEqual(update.call_count, int(switched))
                        if switched:
                            self.assertEqual(update.call_args.kwargs["model"], models[0] if name == "known-model" else models[1])
                        self.assertIn("模型已切换" if switched else title, card)
                        self.assertIn(f"`{expected}`", card)
                        self.assertNotIn("伪造行", card)
                        if expected != name:
                            self.assertNotIn(name, card)

    async def test_quota_fallback_notices_sanitize_model_on_both_paths(self):
        from wechatbridge import agy
        from wechatbridge.runner_common import load_prefs

        model = "claude-bad`\n- 伪造行 /root/secret/key"
        for budget in (False, True):
            with self.subTest(budget=budget):
                self._prepare(model)
                procs = [_FakeAgyProc(stdout="", stderr="Third-party quota reached", rc=1)]
                if budget:
                    procs.append(_FakeAgyProc(stdout="", stderr=self.BUDGET_ERR_MAIN, rc=1))
                procs.append(_FakeAgyProc(stdout="safe reply", stderr="", rc=0))
                with mock.patch("asyncio.create_subprocess_exec", side_effect=procs) as spawn, \
                     mock.patch.object(agy, "terminate_process", new=AsyncMock()):
                    res = await agy.run_agy("继续")
                    self.assertEqual(spawn.await_count, len(procs))
                    self.assertTrue(res.ok)
                    self.assertEqual(load_prefs()["model"], "")
                    self.assertEqual(res.text.count("已自动切换至默认模型"), 1)
                    self.assertIn("原模型 `未知（无效模型名）` 配额已用尽", res.text)
                    self.assertIn("safe reply", res.text)
                    self.assertNotIn(model, res.text)
                    self.assertNotIn("伪造行", res.text)
                    self.assertNotIn("/root/secret/key", res.text)
                    self.assertEqual("已开启新会话" in res.text, budget)

    async def test_quota_fallback_budget_hit_retries_fresh_session(self):
        from wechatbridge import agy as agy_mod
        from wechatbridge.runner_common import load_prefs
        from wechatbridge.result import RunStatus

        sess = self._prepare("claude-opus-5-5-medium")
        quota = ("Third-party quota reached. Please switch to Gemini models. "
                 "Resets in 142h4m22s. AGY_ERROR: RESOURCE_EXHAUSTED quota")
        calls = []
        procs = []

        async def spawn(*args, **_k):
            calls.append(list(args))
            if len(calls) == 1:
                proc = _FakeAgyProc("", quota, rc=1)              # claude quota exhausted
            elif len(calls) == 2:
                proc = _FakeAgyProc("", self.BUDGET_ERR_MAIN, rc=1)  # fallback hits budget
            else:
                self.assertEqual(mock_term.await_count, 2, "both groups reaped before fresh spawn")
                proc = _FakeAgyProc("fresh session reply", "", rc=0)
            procs.append(proc)
            return proc

        mock_term = AsyncMock()
        real_clear = agy_mod.clear_initialized
        clear_calls = []

        def _spy_clear(session_dir, backend=""):
            clear_calls.append((session_dir, backend))
            return real_clear(session_dir, backend=backend)

        with mock.patch("asyncio.create_subprocess_exec", side_effect=spawn), \
             mock.patch.object(agy_mod, "terminate_process", new=mock_term), \
             mock.patch.object(agy_mod, "clear_initialized", new=_spy_clear):
            res = await agy_mod.run_agy("继续")

        self.assertEqual(len(calls), 3,
                         "quota round + fallback + exactly one fresh retry")
        self.assertIn("-c", calls[0])     # first round was a continuation
        self.assertNotIn("-c", calls[2])  # fresh retry must NOT carry -c
        # C-gate fix: the fresh retry runs on the agy DEFAULT model -- the
        # exhausted Claude --model/--effort argv must be stripped (prompt kept).
        self.assertNotIn("--model", calls[2])
        self.assertNotIn("--effort", calls[2])
        self.assertIn("继续", calls[2])
        self.assertIs(res.status, RunStatus.OK)
        # The retry ran on the DEFAULT model: the result carries model="".
        self.assertEqual(res.model, "")
        self.assertIn("fresh session reply", res.text)
        self.assertIn("已开启新会话", res.text)
        # C-gate fix: the fresh session SUCCEEDED on the default model, so the
        # switch commits exactly like the plain Claude fallback: both notices
        # prefix the reply (model switch first), stacked one after another.
        self.assertIn("已自动切换至默认模型", res.text)
        self.assertLess(res.text.index("已自动切换至默认模型"),
                        res.text.index("已开启新会话"))
        self.assertLess(res.text.index("已开启新会话"),
                        res.text.index("fresh session reply"))
        self.assertEqual(clear_calls, [(sess, "agy")])
        # Reap both the failed fallback AND the initial quota round.
        self.assertEqual(mock_term.await_args_list, [
            mock.call(procs[1], graceful=False, pgid=procs[1].pid),
            mock.call(procs[0], graceful=False, pgid=procs[0].pid),
        ])
        # C-gate fix: the fresh-session retry really answered on the default
        # model, so -- like the plain Claude fallback -- the switch commits:
        # prefs are cleared (model AND effort).
        self.assertEqual(load_prefs().get("model"), "")
        self.assertEqual(load_prefs().get("effort"), "")

    async def test_stream_retry_round_budget_hit_retries_fresh_session(self):
        from wechatbridge import agy as agy_mod
        from wechatbridge.result import RunStatus

        sess = self._prepare("")  # no model -> no claude fallback interference
        stream_err = (
            "Error: the connection to the agent was interrupted before the response finished: "
            "subscriber fell behind updates, stalled for 8s"
        )
        calls = []
        procs = []

        async def spawn(*args, **_k):
            calls.append(list(args))
            if len(calls) == 1:
                proc = _FakeAgyProc("", stream_err, rc=1)  # transient stream error
            elif len(calls) == 2:
                proc = _FakeAgyProc("partial output", self.BUDGET_ERR_MAIN, rc=1)
            else:
                self.assertEqual(mock_term.await_count, 2, "both groups reaped before fresh spawn")
                proc = _FakeAgyProc("fresh session reply", "", rc=0)
            procs.append(proc)
            return proc

        mock_term = AsyncMock()
        real_clear = agy_mod.clear_initialized
        clear_calls = []

        def _spy_clear(session_dir, backend=""):
            clear_calls.append((session_dir, backend))
            return real_clear(session_dir, backend=backend)

        with mock.patch("asyncio.create_subprocess_exec", side_effect=spawn), \
             mock.patch.object(agy_mod, "terminate_process", new=mock_term), \
             mock.patch.object(agy_mod, "clear_initialized", new=_spy_clear), \
             mock.patch.object(agy_mod.asyncio, "sleep", new=AsyncMock()):
            res = await agy_mod.run_agy("继续")

        self.assertEqual(len(calls), 3,
                         "stream round + retry + exactly one fresh retry")
        self.assertIn("-c", calls[0])
        self.assertNotIn("-c", calls[2])
        self.assertIs(res.status, RunStatus.OK)
        self.assertIn("fresh session reply", res.text)
        self.assertIn("已开启新会话", res.text)
        self.assertNotIn("partial output", res.text,
                         "non-empty stdout of a budget-hit retry is NOT a success reply")
        self.assertEqual(clear_calls, [(sess, "agy")])
        self.assertEqual(mock_term.await_args_list, [
            mock.call(procs[1], graceful=False, pgid=procs[1].pid),
            mock.call(procs[0], graceful=False, pgid=procs[0].pid),
        ])

    async def test_quota_fallback_budget_hit_fresh_retry_failure_keeps_prefs(self):
        """C-gate: a FAILED fresh retry must not commit the default-model switch."""
        from wechatbridge import agy as agy_mod
        from wechatbridge.runner_common import load_prefs
        from wechatbridge.result import RunStatus

        sess = self._prepare("claude-opus-5-5-medium")
        quota = ("Third-party quota reached. Please switch to Gemini models. "
                 "AGY_ERROR: RESOURCE_EXHAUSTED quota")
        calls = []

        async def spawn(*args, **_k):
            calls.append(list(args))
            if len(calls) == 1:
                return _FakeAgyProc("", quota, rc=1)                 # claude quota exhausted
            if len(calls) == 2:
                return _FakeAgyProc("", self.BUDGET_ERR_MAIN, rc=1)  # fallback hits budget
            return _FakeAgyProc("", "backend exploded", rc=1)        # fresh retry ALSO fails

        mock_term = AsyncMock()
        with mock.patch("asyncio.create_subprocess_exec", side_effect=spawn), \
             mock.patch.object(agy_mod, "terminate_process", new=mock_term), \
             mock.patch.object(agy_mod, "clear_initialized", wraps=agy_mod.clear_initialized):
            res = await agy_mod.run_agy("继续")

        self.assertEqual(len(calls), 3, "quota round + fallback + one fresh retry, no loop")
        self.assertNotIn("-c", calls[2])
        self.assertNotIn("--model", calls[2])
        self.assertNotIn("--effort", calls[2])
        self.assertIn("继续", calls[2])
        # A FAILED fresh retry keeps the user's model/effort prefs untouched
        # and must NOT announce a model switch that never happened.
        self.assertEqual(load_prefs().get("model"), "claude-opus-5-5-medium")
        self.assertEqual(load_prefs().get("effort"), "")
        self.assertNotIn("已自动切换至默认模型", res.text)
        # The new-session notice still prefixes the error card (unchanged);
        # the card itself is a real structured ERROR (unknown stderr).
        self.assertIn("已开启新会话", res.text)
        self.assertIs(res.status, RunStatus.ERROR)
        self.assertIn("🔴", res.text)

    async def test_stream_retry_round_rc0_success_not_discarded_by_budget_stderr(self):
        """C-gate: a rc==0 retry with a real answer is kept even if its stderr
        happens to contain the inline-media-budget wording."""
        from wechatbridge import agy as agy_mod
        from wechatbridge.result import RunStatus

        self._prepare("")  # continuation turn, no model -> no claude fallback
        stream_err = (
            "Error: the connection to the agent was interrupted before the response finished: "
            "subscriber fell behind updates, stalled for 8s"
        )
        calls = []

        async def spawn(*args, **_k):
            calls.append(list(args))
            if len(calls) == 1:
                return _FakeAgyProc("", stream_err, rc=1)  # transient stream error
            # Retry round SUCCEEDS (rc=0, real answer) but its stderr happens
            # to contain the budget wording -- must NOT be discarded.
            return _FakeAgyProc("good answer after retry", self.BUDGET_ERR_MAIN, rc=0)

        mock_term = AsyncMock()
        clear_spy = mock.Mock(wraps=agy_mod.clear_initialized)
        with mock.patch("asyncio.create_subprocess_exec", side_effect=spawn), \
             mock.patch.object(agy_mod, "terminate_process", new=mock_term), \
             mock.patch.object(agy_mod, "clear_initialized", new=clear_spy), \
             mock.patch.object(agy_mod.asyncio, "sleep", new=AsyncMock()):
            res = await agy_mod.run_agy("继续")

        self.assertEqual(len(calls), 2,
                         "rc==0 success must NOT trigger a fresh retry")
        self.assertIs(res.status, RunStatus.OK)
        self.assertIn("good answer after retry", res.text)
        self.assertNotIn("已开启新会话", res.text)
        clear_spy.assert_not_called()


class TestSecurityAuditMedia(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from wechatbridge import ilink as il
        self.il = il
        self.client = il.ILinkClient.__new__(il.ILinkClient)
        self.client.http_client = MagicMock()
        self.client.http_client.aclose = AsyncMock()
        self.addAsyncCleanup(self.client.close)

    async def test_buffered_download_rejects_302_without_following(self):
        import base64
        il = self.il
        response = MagicMock(status_code=302, is_redirect=True, headers={})
        response.raise_for_status.return_value = None  # must not rely on this
        ciphertext = il._encrypt_aes_ecb(b"redirect body", bytes(range(16)))

        async def chunks():
            yield ciphertext

        response.aiter_bytes = chunks
        cm = AsyncMock()
        cm.__aenter__.return_value = response
        self.client.http_client.stream.return_value = cm
        with self.assertRaisesRegex(RuntimeError, "302.*重定向拒绝"):
            await self.client.download_and_decrypt_media({
                "aes_key": base64.b64encode(bytes(range(16))).decode(), "encrypt_query_param": "q",
            })
        self.client.http_client.stream.assert_called_once()
        self.assertIs(self.client.http_client.stream.call_args.kwargs["follow_redirects"], False)
        response.raise_for_status.assert_not_called()

    async def test_upload_rejects_302_without_following(self):
        response = MagicMock(status_code=302, is_redirect=True,
                             headers={"x-encrypted-param": "redirect-param"})
        response.raise_for_status.return_value = None
        self.client.http_client.post = AsyncMock(return_value=response)
        with self.assertRaisesRegex(RuntimeError, "302.*重定向拒绝"):
            await self.client.upload_ciphertext(
                upload_url="https://cdn.weixin.qq.com/upload", ciphertext=b"cipher",
            )
        self.client.http_client.post.assert_awaited_once()
        self.assertIs(self.client.http_client.post.call_args.kwargs["follow_redirects"], False)
        response.raise_for_status.assert_not_called()

    async def test_illegal_upload_full_url_falls_back_or_refuses(self):
        client = self.client
        client.upload_ciphertext = AsyncMock(return_value="enc")
        client.send_media_message = AsyncMock(return_value=SendResult.OK)
        with mock.patch.object(self.il, "_read_hash_and_encrypt_media",
                               return_value=(5, "md5", b"cipher")), \
             mock.patch.object(self.il.config, "cdn_base_url", "https://cdn.weixin.qq.com"):
            client.get_upload_url = AsyncMock(return_value=("fallback q&x", "http://127.0.0.1/upload"))
            result = await client.send_media(
                to_user_id="u", baseurl="https://ilink.test", bot_token="fake",
                context_token="ctx", path="picture.png",
            )
            self.assertIs(result, SendResult.OK)
            client.upload_ciphertext.assert_awaited_once()
            url = client.upload_ciphertext.call_args.kwargs["upload_url"]
            self.assertTrue(url.startswith("https://cdn.weixin.qq.com/upload?"), url)
            self.assertIn("encrypted_query_param=fallback%20q%26x", url)
            client.send_media_message.assert_awaited_once()
            client.upload_ciphertext.reset_mock()
            client.send_media_message.reset_mock()
            client.get_upload_url.return_value = ("", "http://127.0.0.1/upload")
            with self.assertRaises(ValueError):
                await client.send_media(
                    to_user_id="u", baseurl="https://ilink.test", bot_token="fake",
                    context_token="ctx", path="picture.png",
                )
            client.upload_ciphertext.assert_not_awaited()
            client.send_media_message.assert_not_awaited()

    async def test_video_failure_card_hides_exception_details(self):
        from wechatbridge import main as mm
        from wechatbridge import inbound_media as im
        with tempfile.TemporaryDirectory() as td:
            client = MagicMock()
            msg = {"from_user_id": "u", "context_token": "ctx", "item_list": [
                {"type": 5, "video_item": {"media": {
                    "aes_key": "00" * 16, "encrypt_query_param": "q",
                }}},
            ]}
            sent = AsyncMock(return_value=SendResult.OK)
            gate = AsyncMock()
            with mock.patch.object(mm.config, "session_base_dir", td), \
                 mock.patch.object(mm, "load_prefs", return_value={"backend": "agy", "model": "gemini-3-pro"}), \
                 mock.patch.object(mm, "send_to_user", new=sent), \
                 mock.patch.object(mm, "gate_and_run", new=gate), \
                 mock.patch.object(mm, "flush_pending_replies", new=AsyncMock()), \
                 mock.patch.object(im, "download_and_save_media", new=AsyncMock(
                     side_effect=OSError("/private/persona/secret.txt failed"))) as download:
                await mm._process_message_body(client, msg)
                download.assert_awaited_once()
                sent.assert_awaited_once()
                card = sent.call_args.args[1]
                self.assertIn("视频下载失败", card)
                self.assertNotIn("/private/persona/secret.txt", card)
                self.assertNotIn("OSError", card)
                gate.assert_not_awaited()
                sent.reset_mock()
                download.reset_mock(side_effect=True)
                download.side_effect = ValueError("入站视频过大 /private/persona/secret.txt")
                await mm._process_message_body(client, msg)
                download.assert_awaited_once()
                sent.assert_awaited_once()
                self.assertIn("视频太大", sent.call_args.args[1])
                self.assertNotIn("/private", sent.call_args.args[1])
                gate.assert_not_awaited()


class TestSecurityAuditPaths(unittest.TestCase):
    def setUp(self):
        from wechatbridge import security as sec
        self.sanitize = sec._sanitize_prompt_at_paths
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.session = os.path.join(self.td.name, "session")
        os.mkdir(self.session)

    def test_file_uri_authorities_blocked_local_absolute_allowed(self):
        for host in ("localhost", "127.0.0.1"):
            with self.subTest(host=host):
                self.assertEqual(self.sanitize("@file://" + host + "/report.txt", self.session),
                                 "[blocked-path]")
        allowed = "@file://" + self.session + "/report.txt"
        self.assertEqual(self.sanitize(allowed, self.session), allowed)

    def test_double_encoded_traversal_blocked(self):
        prompt = "@%252e%252e/outside/report.txt"
        self.assertEqual(self.sanitize(prompt, self.session), "[blocked-path]")
        allowed = "@" + self.session + "/report%20one.txt"
        self.assertEqual(self.sanitize(allowed, self.session), allowed)

    def test_decoded_nul_fails_closed(self):
        for token in ("@%00", "@./%00/report.txt"):
            with self.subTest(token=token):
                self.assertEqual(self.sanitize(token, self.session), "[blocked-path]")

    def test_file_scheme_uppercase_passes_candidate_gate(self):
        """C-gate: the candidate gate is case-insensitive for the file: scheme,
        so an uppercase @FILE: token cannot smuggle a sensitive session
        dotfile through as a bare token."""
        self.assertEqual(self.sanitize("@FILE:.env", self.session),
                         "[blocked-path]")
        allowed = "@FILE:" + self.session + "/report.txt"
        self.assertEqual(self.sanitize(allowed, self.session), allowed)
        self.assertEqual(self.sanitize("@FILE:/etc/passwd", self.session),
                         "[blocked-path]")

    def test_persona_atomic_pins_parent_dir_fd_on_capable_platform(self):
        """C-gate: on a dir_fd-capable POSIX platform (Linux) the persona write
        takes the PINNED-PARENT branch -- entry ops carry dir_fd and
        os.replace keeps src/dst dir_fd -- and stays functionally correct."""
        from wechatbridge import security as sec

        capable = (getattr(os, "O_NOFOLLOW", 0) and getattr(os, "O_DIRECTORY", 0)
                   and {os.open, os.stat, os.unlink, os.rename}
                   <= getattr(os, "supports_dir_fd", set()))
        if not capable:
            self.skipTest("platform lacks dir_fd pinning capabilities")
        path = os.path.join(self.session, "persona.txt")
        # NOTE: only os.replace is spied -- can_pin checks the IDENTITY of
        # os.open/os.stat/os.unlink/os.rename against os.supports_dir_fd at
        # call time, so replacing those would flip the capability check off.
        # os.replace is NOT part of that check, and the pinned branch is the
        # only one passing src/dst dir_fd kwargs to it.
        with mock.patch.object(sec.os, "replace", wraps=os.replace) as mock_replace:
            sec._write_persona_atomic(path, b"pinned persona")
        with open(path, "rb") as f:
            self.assertEqual(f.read(), b"pinned persona")
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        # Pinned-branch proof: os.replace kept src/dst dir_fd (the fallback
        # branch passes none -- see test_persona_atomic_without_posix_...).
        mock_replace.assert_called_once()
        rep_kwargs = mock_replace.call_args.kwargs
        self.assertIsNotNone(rep_kwargs.get("src_dir_fd"))
        self.assertIsNotNone(rep_kwargs.get("dst_dir_fd"))
        self.assertFalse(any(n.startswith(".tmp_persona_")
                             for n in os.listdir(self.session)))

    def test_persona_atomic_bare_filename_pins_cwd(self):
        """C-gate: a bare filename (no directory part) pins os.curdir instead
        of failing on the empty parent path."""
        from wechatbridge import security as sec

        capable = (getattr(os, "O_NOFOLLOW", 0) and getattr(os, "O_DIRECTORY", 0)
                   and {os.open, os.stat, os.unlink, os.rename}
                   <= getattr(os, "supports_dir_fd", set()))
        if not capable:
            self.skipTest("platform lacks dir_fd pinning capabilities")
        old_cwd = os.getcwd()
        try:
            os.chdir(self.session)
            sec._write_persona_atomic("persona_bare.txt", b"bare")
            with open(os.path.join(self.session, "persona_bare.txt"), "rb") as f:
                self.assertEqual(f.read(), b"bare")
        finally:
            os.chdir(old_cwd)

    def test_persona_atomic_without_posix_capabilities(self):
        from pathlib import Path
        from types import SimpleNamespace
        from wechatbridge import security as sec

        path = Path(self.session) / "persona.txt"
        canary = Path(self.td.name) / "canary"
        canary.write_bytes(b"untouched")
        for missing in ("flags", "dir_fd"):
            with self.subTest(missing=missing):
                platform_os = SimpleNamespace(**vars(os))
                if missing == "flags":
                    del platform_os.O_DIRECTORY
                    del platform_os.O_NOFOLLOW
                else:
                    platform_os.supports_dir_fd = set()
                platform_os.replace = mock.Mock(wraps=os.replace)
                with mock.patch.object(sec, "os", new=platform_os):
                    path.write_bytes(b"old persona")
                    sec._write_persona_atomic(str(path), b"new persona")
                    platform_os.replace.assert_called_once()
                    args, kwargs = platform_os.replace.call_args
                    self.assertEqual(kwargs, {})
                    self.assertEqual(os.path.dirname(args[0]), self.session)
                    self.assertEqual(args[1], str(path))
                    self.assertEqual(path.read_bytes(), b"new persona")
                    self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                    path.unlink()
                    platform_os.replace.reset_mock()
                    for kind in ("symlink", "hardlink", "directory"):
                        with self.subTest(kind=kind):
                            if kind == "symlink":
                                path.symlink_to(canary)
                            elif kind == "hardlink":
                                os.link(canary, path)
                            else:
                                path.mkdir()
                            with self.assertRaisesRegex(OSError, "linked or non-regular persona"):
                                sec._write_persona_atomic(str(path), b"blocked")
                            platform_os.replace.assert_not_called()
                            self.assertEqual(canary.read_bytes(), b"untouched")
                            if kind == "directory":
                                path.rmdir()
                            else:
                                path.unlink()
                    parent_link = Path(self.td.name) / "linked-parent"
                    parent_link.symlink_to(self.session, target_is_directory=True)
                    with self.assertRaises(OSError):
                        sec._write_persona_atomic(str(parent_link / path.name), b"blocked")
                    platform_os.replace.assert_not_called()
                    self.assertFalse(path.exists())
                    parent_link.unlink()
                    self.assertFalse(any(n.startswith(".tmp_persona_")
                                         for n in os.listdir(self.session)))

    def test_persona_writes_do_not_follow_links(self):
        from wechatbridge import agy, grok, codex
        home = os.path.join(self.td.name, "home")
        os.makedirs(os.path.join(home, ".gemini"))
        with open(os.path.join(home, ".gemini", "GEMINI.md"), "w") as f:
            f.write("default persona")
        cases = [(agy, agy.handle_persona, ".gemini/GEMINI.md", "get_session_dir"),
                 (grok, grok.handle_grok_persona, "grok_persona.txt", "get_session_dir"),
                 (codex, codex.handle_codex_persona, "AGENTS.md", "ensure_session_dir")]
        with mock.patch.dict(os.environ, {"HOME": home, "WECHATBRIDGE_HOST_HOME": home}):
            for mod, handler, relative, getdir in cases:
                for command in ("set new persona", "implicit persona", *(["reset"] if mod is agy else [])):
                    for link_kind in ("symlink", "hardlink"):
                        with self.subTest(backend=mod.__name__, command=command, link=link_kind):
                            path = os.path.join(self.session, relative)
                            os.makedirs(os.path.dirname(path), exist_ok=True)
                            target = os.path.join(self.td.name, "canary")
                            with open(target, "w") as f:
                                f.write("untouched")
                            if link_kind == "symlink":
                                os.symlink(target, path)
                            else:
                                os.link(target, path)
                            with mock.patch.object(mod, getdir, return_value=self.session):
                                handler(command)
                            with open(target) as f:
                                actual = f.read()
                            os.unlink(path)  # clean even when the canary assertion fails
                            self.assertEqual(actual, "untouched")
                            with mock.patch.object(mod, getdir, return_value=self.session):
                                handler(command)
                            with open(path) as f:
                                actual = f.read()
                            mode = os.stat(path).st_mode & 0o777
                            os.unlink(path)
                            self.assertEqual(actual, "default persona" if command == "reset"
                                             else command.removeprefix("set "))
                            self.assertEqual(mode, 0o600)
            # Default copy must not follow a dangling GEMINI.md symlink.
            path = os.path.join(self.session, ".gemini", "GEMINI.md")
            target = os.path.join(self.td.name, "missing-canary")
            os.symlink(target, path)
            with mock.patch.object(agy, "ensure_session_dir", return_value=self.session):
                agy.ensure_gemini_dir()
            self.assertFalse(os.path.exists(target))
            os.unlink(path)
            with mock.patch.object(agy, "ensure_session_dir", return_value=self.session):
                agy.ensure_gemini_dir()
            with open(path) as f:
                self.assertEqual(f.read(), "default persona")
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
            self.assertFalse(any(n.startswith(".tmp_persona_") for n in os.listdir(self.session)))


if __name__ == "__main__":
    unittest.main()
