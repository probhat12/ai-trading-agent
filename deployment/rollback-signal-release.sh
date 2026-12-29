#!/usr/bin/env bash
set -Eeuo pipefail

# BANKRUPT AI - rollback signal release
# Restores a pristine pre-deployment code snapshot. By default runs in test
# mode on a disposable copy; pass --apply to modify the real target.

MODE="test"
BACKUP_DIR=""
TARGET_ROOT=""
MANIFEST="${MANIFEST:-}"
ENV_FILE="${ENV_FILE:-}"
PYTHON_BIN="${PYTHON_BIN:-}"
DRY_RUN=1

for arg in "$@"; do
  case "$arg" in
    --apply) MODE="apply"; DRY_RUN=0 ;;
    --test) MODE="test"; DRY_RUN=1 ;;
    BACKUP_DIR=*) BACKUP_DIR="${arg#BACKUP_DIR=}" ;;
    TARGET_ROOT=*) TARGET_ROOT="${arg#TARGET_ROOT=}" ;;
    MANIFEST=*) MANIFEST="${arg#MANIFEST=}" ;;
    ENV_FILE=*) ENV_FILE="${arg#ENV_FILE=}" ;;
    PYTHON_BIN=*) PYTHON_BIN="${arg#PYTHON_BIN=}" ;;
    *) echo "Unknown argument: $arg" >&2; exit 2 ;;
  esac
done

fail() { echo "ERROR: $*" >&2; exit 1; }
log() { echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] $*"; }

[[ -n "$BACKUP_DIR" ]] || fail "BACKUP_DIR is required"
[[ -n "$TARGET_ROOT" ]] || fail "TARGET_ROOT is required"
[[ -d "$BACKUP_DIR/code" ]] || fail "Pristine code snapshot not found: $BACKUP_DIR/code"
[[ -f "$BACKUP_DIR/code.manifest.sha256" ]] || fail "Backup code manifest missing: $BACKUP_DIR/code.manifest.sha256"

# Validate backup completeness and hashes before any restore.
log "Validating backup completeness and hashes"
(
  cd "$BACKUP_DIR/code"
  sha256sum -c "$BACKUP_DIR/code.manifest.sha256"
) || fail "Backup code hash verification failed"

if [[ -f "$BACKUP_DIR/db/signals.sqlite3" ]]; then
  command -v sqlite3 >/dev/null || fail "sqlite3 is required"
  sqlite3 "$BACKUP_DIR/db/signals.sqlite3" "PRAGMA integrity_check;" | grep -q '^ok$' || fail "Backup database integrity check failed"
fi

# Determine environment backup file.
ENV_BACKUP=""
if [[ -f "$BACKUP_DIR/backend-staging.env" ]]; then
  ENV_BACKUP="$BACKUP_DIR/backend-staging.env"
elif [[ -f "$BACKUP_DIR/backend.env" ]]; then
  ENV_BACKUP="$BACKUP_DIR/backend.env"
fi

if [[ "$DRY_RUN" -eq 1 ]]; then
  WORK_ROOT="$(mktemp -d)"
  trap 'rm -rf "$WORK_ROOT"' EXIT
  cp -a "$TARGET_ROOT" "$WORK_ROOT/target"
  TARGET_ROOT="$WORK_ROOT/target"
  log "Test mode: operating on disposable copy $TARGET_ROOT"
fi

# Resolve the Python interpreter used for the startup check.
if [[ -z "$PYTHON_BIN" ]]; then
  for candidate in \
    "$TARGET_ROOT/venv/bin/python3" \
    "$TARGET_ROOT/backend/venv/bin/python3" \
    "$TARGET_ROOT/.venv/bin/python" \
    "$TARGET_ROOT/backend/.venv/bin/python"; do
    if [[ -x "$candidate" ]]; then
      PYTHON_BIN="$candidate"
      break
    fi
  done
fi
if [[ -z "$PYTHON_BIN" ]]; then
  PYTHON_BIN="python3"
fi

# 1. Restore pristine snapshot files over the target (no --delete, so unrelated files remain).
log "Restoring pristine code snapshot"
rsync -a "$BACKUP_DIR/code/" "$TARGET_ROOT/" || fail "Restore failed"

# 2. Remove files introduced by the new release that were not in the snapshot.
if [[ -n "$MANIFEST" && -f "$MANIFEST" ]]; then
  while IFS= read -r line; do
    [[ -z "$line" ]] && continue
    [[ "$line" =~ ^# ]] && continue
    read -r _hash path <<< "$line"
    [[ -n "$path" ]] || continue
    if [[ ! -e "$BACKUP_DIR/code/$path" ]]; then
      rm -f "$TARGET_ROOT/$path"
      log "Removed release-introduced file: $path"
    fi
  done < "$MANIFEST"
fi

# 3. Restore configuration (env file) if requested and available.
if [[ -n "$ENV_FILE" && -n "$ENV_BACKUP" ]]; then
  log "Restoring configuration from $ENV_BACKUP to $ENV_FILE"
  cp "$ENV_BACKUP" "$ENV_FILE" || fail "Configuration restore failed"
elif [[ -n "$ENV_FILE" && -z "$ENV_BACKUP" ]]; then
  log "WARNING: no environment backup found; configuration not restored"
fi

# 4. Verify exact restoration with hashes.
log "Verifying exact restoration with hashes"
MISMATCH=0
while IFS= read -r -d '' f; do
  rel="${f#$BACKUP_DIR/code/}"
  if [[ ! -f "$TARGET_ROOT/$rel" ]]; then
    echo "MISSING after restore: $rel" >&2
    MISMATCH=1
    continue
  fi
  h1="$(sha256sum "$f" | awk '{print $1}')"
  h2="$(sha256sum "$TARGET_ROOT/$rel" | awk '{print $1}')"
  if [[ "$h1" != "$h2" ]]; then
    echo "HASH MISMATCH: $rel" >&2
    MISMATCH=1
  fi
done < <(find "$BACKUP_DIR/code" -type f -print0)

if [[ "$MISMATCH" -ne 0 ]]; then
  fail "Rollback verification failed: restored tree does not match pristine snapshot"
fi

# Ensure no extra release files remain.
if [[ -n "$MANIFEST" && -f "$MANIFEST" ]]; then
  while IFS= read -r line; do
    [[ -z "$line" ]] && continue
    [[ "$line" =~ ^# ]] && continue
    read -r _hash path <<< "$line"
    [[ -n "$path" ]] || continue
    if [[ ! -e "$BACKUP_DIR/code/$path" && -e "$TARGET_ROOT/$path" ]]; then
      fail "Release-introduced file still present: $path"
    fi
  done < "$MANIFEST"
fi

# Verify that the restored code can start as an application, not only that its
# file hashes match the backup.
log "Verifying restored application startup"
find "$TARGET_ROOT/backend" -type d -name '__pycache__' -prune -exec rm -rf {} + 2>/dev/null || true
if [[ ! -x "$PYTHON_BIN" ]] && ! command -v "$PYTHON_BIN" >/dev/null 2>&1; then
  fail "Python interpreter is not available for application startup check: $PYTHON_BIN"
fi
if ! PYTHONPATH="$TARGET_ROOT/backend" "$PYTHON_BIN" -c \
  "import app.main; from app.main import app; print('application startup check passed')"; then
  fail "Rollback application startup check failed: restored code does not import app.main:app"
fi

log "Rollback verification passed: restored tree matches pristine snapshot"
if [[ "$DRY_RUN" -eq 1 ]]; then
  log "Test mode: disposable copy verified. No real files changed."
else
  log "Rollback applied to $TARGET_ROOT"
  echo "Restart the service manually: sudo systemctl restart $(basename "$TARGET_ROOT" | sed 's/.*-//') 2>/dev/null || true"
  echo "NOTE: database user data was not restored; service restart required."
fi