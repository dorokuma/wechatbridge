#!/usr/bin/env python3
"""Consistent online snapshot of per-instance persistent-memory SQLite stores.

Uses stdlib ``sqlite3`` ``VACUUM INTO`` to produce a single-file snapshot with
no ``-wal``/``-shm`` sidecars.  A snapshot is emitted only for instances that
already have a ``memory/memory.db``; missing stores are silently skipped (exit
0, no directories created).

Usage:
    memory-snapshot.py --all
    memory-snapshot.py --data-root ~/.local/share/wechatbridge --instance default
"""

from __future__ import annotations

import argparse
import os
import re
import sqlite3
import sys
import tempfile

_INSTANCE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def _iter_stores(data_root: str, instance: str | None):
    """Yield (instance_name, db_path) for existing memory stores."""
    data_root = os.path.abspath(os.path.expanduser(data_root))
    if instance:
        dbp = os.path.join(data_root, instance, "memory", "memory.db")
        if os.path.isfile(dbp):
            yield instance, dbp
        return
    if not os.path.isdir(data_root):
        return
    for name in sorted(os.listdir(data_root)):
        dbp = os.path.join(data_root, name, "memory", "memory.db")
        if os.path.isfile(dbp):
            yield name, dbp


def snapshot_one(db_path: str) -> bool:
    """Write ``memory.db.snapshot`` atomically; return True if a snapshot was made."""
    db_path = os.path.abspath(db_path)
    if not os.path.isfile(db_path):
        return False
    out_path = db_path + ".snapshot"
    directory = os.path.dirname(db_path)
    fd, tmp_path = tempfile.mkstemp(prefix=".memory.db.snapshot.tmp.", dir=directory)
    os.close(fd)
    try:
        # Plain connect (matches memory_store.create_snapshot): a URI with an
        # unescaped path breaks on '?'/'#'/spaces, and a read-only connection
        # cannot checkpoint a WAL that lacks -shm. VACUUM INTO reads committed
        # state consistently without modifying the source.
        src = sqlite3.connect(db_path, timeout=30.0)
        try:
            # VACUUM INTO cannot target an existing file; the temp file from
            # mkstemp exists, so remove it first and let VACUUM INTO create it.
            os.unlink(tmp_path)
            src.execute("VACUUM INTO ?", (tmp_path,))
        finally:
            src.close()
        # The VACUUM INTO result is a standalone DELETE-journal database.
        check = sqlite3.connect(tmp_path)
        try:
            result = check.execute("PRAGMA quick_check").fetchone()
            if not result or str(result[0]).lower() != "ok":
                raise RuntimeError(f"quick_check failed: {result}")
        finally:
            check.close()
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, out_path)
        return True
    finally:
        if os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-root", default="~/.local/share/wechatbridge")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--instance", help="only snapshot this instance")
    group.add_argument("--all", action="store_true", help="snapshot every instance")
    args = parser.parse_args(argv)

    if args.instance and not _INSTANCE_RE.match(args.instance):
        print(f"invalid --instance: {args.instance!r}", file=sys.stderr)
        return 2
    made = 0
    failed = 0
    for name, db_path in _iter_stores(args.data_root, args.instance):
        try:
            if snapshot_one(db_path):
                made += 1
        except Exception as exc:  # noqa: BLE001 - never abort other instances
            failed += 1
            print(f"snapshot failed for {name}: {exc}", file=sys.stderr)
    if failed:
        print(f"snapshot completed with {failed} failure(s)", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
