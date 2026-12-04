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
# Only expand hive's own $HOME when WECHATBRIDGE_DATA_ROOT is EXPLICITLY set.
# Otherwise leave the remote path unresolved: the remote shell resolves its own
# $HOME (the two users' homes may differ), avoiding cross-host path mismatch.
if [[ -n "${WECHATBRIDGE_DATA_ROOT:-}" ]]; then
  DATA_ROOT="$WECHATBRIDGE_DATA_ROOT"
  REMOTE_DATA_ROOT_SET=1
else
  REMOTE_DATA_ROOT_SET=0
fi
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
  # `if ! ...` preserves the python exit status reliably; never add a second
  # `rc=$?` here (that was the fake-green bug: it overwrote the failure with
  # 0). Do NOT swallow FTS integrity-check errors.
  if ! python3 - "$tmpdir/memory.db" <<'PY'
import sqlite3, sys
db = sys.argv[1]
conn = sqlite3.connect(db)
try:
    row = conn.execute("PRAGMA integrity_check").fetchone()
    assert row and str(row[0]).lower() == "ok", f"integrity_check: {row}"
    fts = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='turns_fts'").fetchone()
    if fts:
        conn.execute("INSERT INTO turns_fts(turns_fts) VALUES('integrity-check')")
finally:
    conn.close()
print("restore drill ok")
PY
  then
    rc=1
  fi
  rm -rf "$tmpdir"
  return "$rc"
}

name_re='^[A-Za-z0-9][A-Za-z0-9._-]*$'
failures=0

for entry in $HOSTS_DEFAULT; do
  [[ "$entry" == *:* ]] || { echo "invalid entry: $entry" >&2; failures=$((failures+1)); continue; }
  host="${entry%%:*}"
  inst="${entry#*:}"
  if [[ ! "$host" =~ $name_re || ! "$inst" =~ $name_re ]]; then
    echo "invalid host/instance in entry: $entry" >&2
    failures=$((failures+1))
    continue
  fi
  # Quote every remote token with printf %q so instance names/hosts cannot
  # break out into the remote shell (ssh concatenates its argument).
  printf -v q_script '%q' "$SNAPSHOT_SCRIPT"
  printf -v q_inst '%q' "$inst"
  if [[ "$REMOTE_DATA_ROOT_SET" -eq 1 ]]; then
    printf -v q_data_root '%q' "$DATA_ROOT"
    remote_dir="$DATA_ROOT/$inst/memory"
    remote_cmd="python3 $q_script --instance $q_inst --data-root $q_data_root"
  else
    # Unquoted relative path: every rsync version resolves it against the
    # remote SSH user's $HOME (avoiding a literal $HOME that newer rsync
    # treats as a relative path under the backup host's cwd).
    remote_dir=".local/share/wechatbridge/$inst/memory"
    remote_cmd="python3 $q_script --instance $q_inst"
  fi
  dest="$BACKUP_ROOT/$host-$inst/$STAMP"
  echo "== $host:$inst -> $dest"

  # 1) Trigger the node-side online snapshot (VACUUM INTO, single file).
  if ! ssh -- "$host" "$remote_cmd"; then
    echo "snapshot failed on $host:$inst" >&2
    failures=$((failures+1))
    continue
  fi

  # 2) Pull only the snapshot + media; never the live WAL database.
  mkdir -p "$dest"
  if ! rsync -az \
    --exclude='memory.db' \
    --exclude='memory.db-wal' \
    --exclude='memory.db-shm' \
    --exclude='.memory.db.snapshot.tmp*' \
    "$host:$remote_dir/memory.db.snapshot" "$dest/"; then
      echo "rsync snapshot failed for $host:$inst (memory may be disabled)" >&2
      rm -rf "$dest"
      failures=$((failures+1))
      continue
  fi
  if ! rsync -az --link-dest="$BACKUP_ROOT/$host-$inst/latest/media" \
    --exclude='memory.db' \
    --exclude='memory.db-wal' \
    --exclude='memory.db-shm' \
    --exclude='.memory.db.snapshot.tmp*' \
    "$host:$remote_dir/media/" "$dest/media/"; then
      echo "rsync media failed for $host:$inst" >&2
      rm -rf "$dest"
      failures=$((failures+1))
      continue
  fi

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
    if ! verify_snapshot "$dest/memory.db.snapshot"; then
      echo "restore drill failed for $host:$inst" >&2
      failures=$((failures+1))
    fi
  fi
done

if [[ "$failures" -ne 0 ]]; then
  echo "memory backup completed with $failures failure(s)" >&2
  exit 1
fi
echo "memory backup complete"
