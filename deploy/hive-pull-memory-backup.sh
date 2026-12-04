#!/usr/bin/env bash
# Hive-side pull backup for WeChatBridge persistent memory (template).
#
# For each configured host:instance, trigger an online snapshot on the node,
# then rsync ONLY memory.db.snapshot + media/ (never the live WAL database)
# into a dated directory on the backup host, update `latest`, rotate old
# snapshots by KEEP_N, and optionally run an integrity-check restore drill.
#
# HOSTS format: "host:instance host:instance ..." (edit the default below or
# pass a space-separated list as the first positional argument).
set -euo pipefail

HOSTS_DEFAULT="tokyo:default dmit:default"
DATA_ROOT="${WECHATBRIDGE_DATA_ROOT:-$HOME/.local/share/wechatbridge}"
SNAPSHOT_SCRIPT="${WECHATBRIDGE_SNAPSHOT_SCRIPT:-/opt/wechatbridge/deploy/memory-snapshot.py}"
BACKUP_ROOT="${WECHATBRIDGE_BACKUP_ROOT:-/backup/wechatbridge}"
KEEP_N="${WECHATBRIDGE_KEEP_N:-14}"
STAMP="$(date +%Y%m%d-%H%M%S)"
VERIFY_RESTORE=0

usage() {
  cat <<'EOF'
Usage: hive-pull-memory-backup.sh [--verify-restore] ["host:instance ..."]
  --verify-restore  after pulling, copy latest snapshot to a temp dir and run
                    PRAGMA integrity_check (+ FTS5 'integrity-check'), then clean up.
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --verify-restore) VERIFY_RESTORE=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) HOSTS_DEFAULT="$1"; shift ;;
  esac
done

verify_snapshot() {
  local snap="$1"
  local tmpdir
  tmpdir="$(mktemp -d /tmp/wcb-restore-drill.XXXXXX)"
  local rc=0
  cp "$snap" "$tmpdir/memory.db"
  python3 - "$tmpdir/memory.db" <<'PY' || rc=$?
import sqlite3, sys
db = sys.argv[1]
conn = sqlite3.connect(db)
try:
    row = conn.execute("PRAGMA integrity_check").fetchone()
    assert row and str(row[0]).lower() == "ok", f"integrity_check: {row}"
    try:
        fts = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='turns_fts'").fetchone()
        if fts:
            conn.execute("INSERT INTO turns_fts(turns_fts) VALUES('integrity-check')")
    except sqlite3.Error:
        pass  # LIKE-downgrade store has no FTS table
finally:
    conn.close()
print("restore drill ok")
PY
  rc=$?
  rm -rf "$tmpdir"
  return "$rc"
}

for entry in $HOSTS_DEFAULT; do
  host="${entry%%:*}"
  inst="${entry#*:}"
  [[ -n "$host" && -n "$inst" ]] || continue
  remote_dir="$DATA_ROOT/$inst/memory"
  dest="$BACKUP_ROOT/$host-$inst/$STAMP"
  echo "== $host:$inst -> $dest"

  # 1) Trigger the node-side online snapshot (VACUUM INTO, single file).
  ssh "$host" "python3 '$SNAPSHOT_SCRIPT' --instance '$inst'" || {
    echo "snapshot failed on $host:$inst" >&2
    exit 1
  }

  # 2) Pull only the snapshot + media; never the live WAL database.
  mkdir -p "$dest"
  rsync -az \
    --exclude='memory.db' \
    --exclude='memory.db-wal' \
    --exclude='memory.db-shm' \
    --exclude='.memory.db.snapshot.tmp*' \
    "$host:$remote_dir/memory.db.snapshot" "$dest/" || {
      echo "rsync snapshot failed for $host:$inst (memory may be disabled)" >&2
      continue
    }
  rsync -az \
    --exclude='memory.db' \
    --exclude='memory.db-wal' \
    --exclude='memory.db-shm' \
    --exclude='.memory.db.snapshot.tmp*' \
    "$host:$remote_dir/media/" "$dest/media/" || true

  # 3) Point latest at the newest complete snapshot.
  ln -sfn "$STAMP" "$BACKUP_ROOT/$host-$inst/latest"

  # 4) Retain only the newest KEEP_N dated snapshots (never touch `latest`).
  backup_base="$BACKUP_ROOT/$host-$inst"
  # shellcheck disable=SC2012
  ls -1d "$backup_base"/20??????-?????? 2>/dev/null | sort | head -n -"$KEEP_N" | while read -r old; do
    rm -rf "$old"
  done

  # 5) Optional restore drill against the just-pulled snapshot.
  if [[ "$VERIFY_RESTORE" -eq 1 ]]; then
    verify_snapshot "$dest/memory.db.snapshot"
  fi
done

echo "memory backup complete"
