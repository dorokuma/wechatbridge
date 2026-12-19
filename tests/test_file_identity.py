"""Unit tests for wechatbridge.file_identity cross-platform primitives."""

from __future__ import annotations

import hashlib
import os
import shutil
import stat
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from wechatbridge import file_identity as fi
from wechatbridge import inbound_media as im
from wechatbridge import runner_common as rc
from wechatbridge import security as sec


def _fake_stat(
    *,
    st_dev: int = 10,
    st_ino: int = 20,
    st_mtime_ns: int = 1000,
    st_ctime_ns: int = 2000,
    st_size: int = 42,
    st_file_attributes: int = 0,
):
    return SimpleNamespace(
        st_dev=st_dev,
        st_ino=st_ino,
        st_mtime_ns=st_mtime_ns,
        st_ctime_ns=st_ctime_ns,
        st_size=st_size,
        st_file_attributes=st_file_attributes,
    )


class TestFileIdentity(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="wb-file-id-")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_stat_identity_posix_and_windows_zero_id(self):
        st_ok = _fake_stat(st_dev=7, st_ino=99)
        st_zero_ino = _fake_stat(st_dev=7, st_ino=0)
        st_zero_dev = _fake_stat(st_dev=0, st_ino=99)

        with mock.patch.object(fi.os, "name", "posix"):
            self.assertEqual(fi.stat_identity(st_ok), (7, 99))
            self.assertEqual(fi.stat_identity(st_zero_ino), (7, 0))

        with mock.patch.object(fi.os, "name", "nt"):
            self.assertEqual(fi.stat_identity(st_ok), (7, 99))
            self.assertIsNone(fi.stat_identity(st_zero_ino))
            self.assertIsNone(fi.stat_identity(st_zero_dev))

    def test_stat_change_sig_always_five_tuple_and_security_facade(self):
        st_zero = _fake_stat(
            st_dev=0, st_ino=0, st_mtime_ns=111, st_ctime_ns=222, st_size=333
        )
        with mock.patch.object(fi.os, "name", "nt"):
            sig = fi.stat_change_sig(st_zero)
            self.assertEqual(sig, (0, 0, 111, 222, 333))
            self.assertEqual(len(sig), 5)
            self.assertEqual(sec._stat_sig(st_zero), sig)
            self.assertEqual(rc._stat_sig(st_zero), sig)

    def test_is_symlink_or_reparse_posix_and_windows(self):
        real_file = os.path.join(self.tmp, "real.txt")
        with open(real_file, "wb") as f:
            f.write(b"ok")
        link_file = os.path.join(self.tmp, "link.txt")
        os.symlink(real_file, link_file)
        missing = os.path.join(self.tmp, "missing.txt")

        self.assertFalse(fi.is_symlink_or_reparse(real_file))
        self.assertFalse(fi.is_symlink_or_reparse(missing))
        self.assertTrue(fi.is_symlink_or_reparse(link_file))

        reparse_bit = 0x400
        with mock.patch.object(fi.os, "name", "nt"), \
             mock.patch.object(stat, "FILE_ATTRIBUTE_REPARSE_POINT", reparse_bit, create=True), \
             mock.patch.object(fi.os.path, "islink", return_value=False):
            with mock.patch.object(
                fi.os, "lstat", return_value=_fake_stat(st_file_attributes=reparse_bit)
            ):
                self.assertTrue(fi.is_symlink_or_reparse(real_file))
            with mock.patch.object(
                fi.os, "lstat", return_value=_fake_stat(st_file_attributes=0)
            ):
                self.assertFalse(fi.is_symlink_or_reparse(real_file))
            with mock.patch.object(fi.os, "lstat", side_effect=OSError("gone")):
                self.assertFalse(fi.is_symlink_or_reparse(real_file))

    def test_entry_identity_dir_fd_and_windows_zero(self):
        fpath = os.path.join(self.tmp, "item.bin")
        with open(fpath, "wb") as f:
            f.write(b"abc")
        real_st = os.stat(fpath, follow_symlinks=False)
        expect = (real_st.st_dev, real_st.st_ino)

        self.assertEqual(fi.entry_identity(fpath), expect)
        self.assertIsNone(fi.entry_identity(os.path.join(self.tmp, "nope")))

        dfd = os.open(self.tmp, os.O_RDONLY)
        self.addCleanup(os.close, dfd)
        self.assertEqual(fi.entry_identity("item.bin", dir_fd=dfd), expect)

        with mock.patch.object(fi.os, "name", "nt"), \
             mock.patch.object(fi.os, "stat", return_value=_fake_stat(st_dev=1, st_ino=0)):
            self.assertIsNone(fi.entry_identity(fpath))

    def test_dir_identity_matches_variants(self):
        d = os.path.join(self.tmp, "sub")
        os.mkdir(d)
        d_st = os.stat(d, follow_symlinks=False)
        d_id = (d_st.st_dev, d_st.st_ino)

        d_link = os.path.join(self.tmp, "sub_link")
        os.symlink(d, d_link)

        self.assertTrue(fi.dir_identity_matches(d, d_id))
        self.assertFalse(fi.dir_identity_matches(d, None))
        self.assertFalse(fi.dir_identity_matches(d, (d_id[0], d_id[1] + 1)))
        self.assertFalse(fi.dir_identity_matches(d_link, d_id))
        self.assertFalse(fi.dir_identity_matches(os.path.join(self.tmp, "absent"), d_id))

        with mock.patch.object(fi.os, "name", "nt"), \
             mock.patch.object(fi.os.path, "islink", return_value=False), \
             mock.patch.object(fi.os, "stat", return_value=_fake_stat(st_dev=0, st_ino=0)):
            self.assertFalse(fi.dir_identity_matches(d, (0, 0)))

    def test_sha256_file_chunked_and_inbound_media_facade(self):
        p = os.path.join(self.tmp, "payload.bin")
        data = b"0123456789ABCDEF" * 3
        with open(p, "wb") as f:
            f.write(data)

        self.assertEqual(
            fi.sha256_file_chunked(p, chunk=5),
            (hashlib.sha256(data).hexdigest(), len(data)),
        )
        self.assertEqual(
            fi.sha256_file_chunked(p, chunk=5, max_bytes=12),
            (hashlib.sha256(data[:12]).hexdigest(), 12),
        )
        self.assertEqual(
            fi.sha256_file_chunked(p, chunk=5, max_bytes=0),
            (hashlib.sha256(b"").hexdigest(), 0),
        )
        self.assertIs(im._sha256_file_chunked, fi.sha256_file_chunked)


if __name__ == "__main__":
    unittest.main()
