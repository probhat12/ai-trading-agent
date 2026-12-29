#!/usr/bin/env bash
set -Eeuo pipefail

# BANKRUPT AI - isolated signal release preparation (improved)
# No deployment, service restart, database change or Git mutation.

SRC_REPO="${SRC_REPO:-$HOME/ai-trading-agent}"
BASE_COMMIT="cc820a2866c94061a87419d075b80c7b66f11063"
BRANCH="signal-release-isolated"
OUTPUT="${OUTPUT:-$HOME/bankrupt-signal-release}"
ALLOW_DIRTY="${ALLOW_DIRTY:-0}"

FILES=(
  backend/app/main.py
  backend/app/data/market_collection.py
  backend/app/perpetuals/publishing.py
  backend/app/perpetuals/service.py
  backend/app/signals/analytics.py
  backend/app/signals/paper.py
  backend/app/signals/repository.py
  backend/app/signals/scheduler.py
  backend/app/scheduler_shutdown.py
  backend/app/signals/service.py
  backend/tests/test_forward_measurement.py
  backend/tests/test_signals.py
  backend/tests/test_perpetual_lifecycle.py
  backend/tests/test_perpetual_signal_track.py
)

fail() { echo "ERROR: $*" >&2; exit 1; }

command -v git >/dev/null || fail "git is required"
command -v sha256sum >/dev/null || fail "sha256sum is required"
command -v python3 >/dev/null || fail "python3 is required"

[[ -d "$SRC_REPO/.git" ]] || fail "Repository not found: $SRC_REPO"

ACTUAL_COMMIT="$(git -C "$SRC_REPO" rev-parse HEAD)"
BRANCH_COMMIT="$(git -C "$SRC_REPO" rev-parse "refs/heads/$BRANCH" 2>/dev/null || true)"

[[ "$ACTUAL_COMMIT" == "$BASE_COMMIT" ]] || fail "Working tree HEAD is not the approved base commit"
[[ "$BRANCH_COMMIT" == "$BASE_COMMIT" ]] || fail "Branch does not point to the approved base commit"

DIRTY_STATUS="$(git -C "$SRC_REPO" status --porcelain)"
DIRTY_FILES=()
while IFS= read -r line; do
  [[ -n "$line" ]] || continue
  DIRTY_FILES+=("${line:3}")
done <<< "$DIRTY_STATUS"

if [[ -n "$DIRTY_STATUS" && "$ALLOW_DIRTY" != "1" ]]; then
  fail "Working tree is not clean; set ALLOW_DIRTY=1 to package working-tree versions"
fi

if [[ -n "$DIRTY_STATUS" ]]; then
  RELEASE_MODE="working-tree"
else
  RELEASE_MODE="pinned-commit"
fi

# Per-file source identity.
TMP_FILE_STATUS_JSON="$(mktemp)"
trap 'rm -f "$TMP_FILE_STATUS_JSON"' EXIT

[[ ! -e "$OUTPUT" ]] || fail "Output already exists; choose a new OUTPUT path"

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP" "$TMP_FILE_STATUS_JSON"' EXIT

mkdir -p "$TMP/release"

for file in "${FILES[@]}"; do
  if [[ -f "$SRC_REPO/$file" ]]; then
    mkdir -p "$TMP/release/$(dirname "$file")"
    cp "$SRC_REPO/$file" "$TMP/release/$file"
  elif git -C "$SRC_REPO" cat-file -e "$BASE_COMMIT:$file" 2>/dev/null; then
    mkdir -p "$TMP/release/$(dirname "$file")"
    git -C "$SRC_REPO" show "$BASE_COMMIT:$file" > "$TMP/release/$file"
  else
    fail "File missing from working tree and approved commit: $file"
  fi
done

EXPECTED="$(printf '%s\n' "${FILES[@]}" | sort)"
ACTUAL="$(cd "$TMP/release" && find . -type f -printf '%P\n' | sort)"

[[ "$EXPECTED" == "$ACTUAL" ]] || fail "Release contents differ from the approved 12-file manifest"

# Build the standard sha256 manifest with identity header comments.
{
  echo "# BANKRUPT AI signal release manifest"
  echo "# base_commit=$BASE_COMMIT"
  echo "# branch=$BRANCH"
  echo "# head_commit=$ACTUAL_COMMIT"
  echo "# release_mode=$RELEASE_MODE"
  echo "# allow_dirty=$ALLOW_DIRTY"
  echo "# created_at=$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  (
    cd "$TMP/release"
    find . -type f -printf '%P\n' | sort | while IFS= read -r f; do
      sha256sum "$f"
    done
  )
} > "$TMP/release.manifest.sha256"

(
  cd "$TMP/release"
  # Verify only the hash lines.
  grep -E '^[0-9a-f]{64}  ' "$TMP/release.manifest.sha256" | sha256sum -c -
) || fail "Release hash verification failed"

# Record per-file identity in a sidecar JSON file.
python3 - "$SRC_REPO" "$BASE_COMMIT" "$ACTUAL_COMMIT" "$RELEASE_MODE" "$ALLOW_DIRTY" \
  "$TMP_FILE_STATUS_JSON" "${FILES[@]}" <<'PY'
import json, subprocess, sys, os

src_repo = sys.argv[1]
base_commit = sys.argv[2]
head_commit = sys.argv[3]
release_mode = sys.argv[4]
allow_dirty = sys.argv[5]
out_path = sys.argv[6]
files = sys.argv[7:]

def run_git(*args):
    return subprocess.check_output(["git", "-C", src_repo, *args], text=True).strip()

dirty_raw = subprocess.check_output(
    ["git", "-C", src_repo, "status", "--porcelain"], text=True)
dirty_files = []
for line in dirty_raw.splitlines():
    if not line.strip():
        continue
    # Porcelain v1: two status columns, one space, then the path.
    # Renames are shown as "old -> new"; keep the destination path.
    if len(line) < 4:
        continue
    path = line[3:]
    if " -> " in path:
        path = path.split(" -> ", 1)[-1]
    dirty_files.append(path)

release_files = []
for rel in files:
    full = os.path.join(src_repo, rel)
    status_raw = subprocess.check_output(
        ["git", "-C", src_repo, "status", "--porcelain", "--", rel], text=True)
    status = status_raw.rstrip("\n")
    if "\n" in status:
        status = status.splitlines()[0]
    if not status:
        file_status = "clean"
    elif status.startswith("??"):
        file_status = "untracked"
    elif "M" in status:
        file_status = "modified"
    else:
        file_status = status
    try:
        base_blob = run_git("rev-parse", f"{base_commit}:{rel}")
    except Exception:
        base_blob = None
    try:
        head_blob = run_git("rev-parse", f"HEAD:{rel}")
    except Exception:
        head_blob = None
    try:
        worktree_hash = run_git("hash-object", rel)
    except Exception:
        worktree_hash = None
    release_files.append({
        "path": rel,
        "status": file_status,
        "git_status": status,
        "base_blob_sha256_git": base_blob,
        "head_blob_sha256_git": head_blob,
        "working_tree_blob_sha256_git": worktree_hash,
    })

identity = {
    "base_commit": base_commit,
    "branch": "signal-release-isolated",
    "head_commit": head_commit,
    "release_mode": release_mode,
    "allow_dirty": allow_dirty == "1",
    "dirty_working_tree": bool(dirty_raw.strip()),
    "dirty_files": dirty_files,
    "release_files": release_files,
    "created_at": __import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat(),
}
with open(out_path, "w", encoding="utf-8") as handle:
    json.dump(identity, handle, indent=2, sort_keys=True)
    handle.write("\n")
PY

MANIFEST_HASH="$(sha256sum "$TMP/release.manifest.sha256" | awk '{print $1}')"

mkdir -p "$(dirname "$OUTPUT")"
mv "$TMP/release" "$OUTPUT"
mv "$TMP/release.manifest.sha256" "$OUTPUT.manifest.sha256"
cp "$TMP_FILE_STATUS_JSON" "$OUTPUT.release-identity.json"

# Record manifest hash in a sidecar text file for approval binding.
printf '%s\n' "$MANIFEST_HASH" > "$OUTPUT.manifest.sha256.hash"

echo
echo "Release prepared successfully."
echo "Commit: $BASE_COMMIT"
echo "Release mode: $RELEASE_MODE"
echo "Files: ${#FILES[@]}"
echo "Release: $OUTPUT"
echo "Manifest: $OUTPUT.manifest.sha256"
echo "Manifest hash: $MANIFEST_HASH"
echo "Identity: $OUTPUT.release-identity.json"
echo
echo "No deployment or remote changes were performed."
