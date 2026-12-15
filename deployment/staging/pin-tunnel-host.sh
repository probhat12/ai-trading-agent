#!/usr/bin/env bash
# Pin an exact Cloudflare Quick Tunnel hostname in the staging environment file.
#
# Usage:
#   sudo deployment/staging/pin-tunnel-host.sh <hostname-or-https-url> [env-file]
#
# Default env-file: /etc/bankrupt-ai/backend-staging.env
#
# The tunnel hostname changes every time cloudflared restarts. This helper
# validates one exact hostname and atomically updates APP_TRUSTED_HOSTS in the
# staging env file. It does not start a tunnel, restart a service, or touch
# production. Never accept a wildcard such as *.trycloudflare.com.
#
# Only the exact staging env file may be updated. Production env paths, paths
# outside /etc/bankrupt-ai, relative paths, traversal paths and symlinks are
# rejected before the file is read or written.
set -euo pipefail

if [ "$#" -lt 1 ] || [ "$#" -gt 2 ]; then
  echo "Usage: $0 <hostname-or-https-url> [env-file]" >&2
  exit 2
fi

raw="$1"
env_file="${2:-/etc/bankrupt-ai/backend-staging.env}"
# Test seam only: the test suite redirects /etc to a temporary root. In
# normal use this is /etc, so the one allowed target is the exact staging file.
etc_root="${BANKRUPT_PIN_TEST_ROOT:-/etc}"

python3 - "$raw" "$env_file" "$etc_root" <<'PY'
from __future__ import annotations

import os
import re
import stat
import sys
import tempfile

raw, env_arg, etc_root = sys.argv[1], sys.argv[2], sys.argv[3]
host = raw
if host.startswith("https://"):
    host = host[len("https://"):]
if (
    not host
    or "://" in host
    or any(char in host for char in "*/?#@: \t\r\n")
    or "*" in host
):
    sys.exit("Refusing: enter one exact hostname (or its https:// URL), never a wildcard or path.")
# Quick Tunnel prints one lower-case label followed by .trycloudflare.com.
if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.trycloudflare\.com", host):
    sys.exit("Refusing: expected an exact <name>.trycloudflare.com hostname.")
if host.startswith("replace-with-"):
    sys.exit("Refusing: replace the placeholder before pinning a real tunnel hostname.")

if not os.path.isabs(etc_root):
    sys.exit("Refusing: the staging etc root must be an absolute path.")
root = os.path.realpath(etc_root)
if not os.path.isdir(root):
    sys.exit(f"Refusing: the staging etc root does not exist: {root}")
allowed_target = os.path.join(root, "bankrupt-ai", "backend-staging.env")
production_target = os.path.join(root, "bankrupt-ai", "backend.env")

if not os.path.isabs(env_arg) or os.path.normpath(env_arg) != env_arg:
    sys.exit("Refusing: the environment file path must be absolute and canonical.")
if os.path.basename(env_arg) == "backend.env" or env_arg == production_target:
    sys.exit("Refusing: the production environment file is never a target.")

# Resolve symlinks and '..' before comparing. Only the one exact staging file
# is allowed; any other path is rejected before the file is opened.
resolved = os.path.realpath(env_arg)
if resolved == production_target or os.path.basename(resolved) == "backend.env":
    sys.exit("Refusing: the production environment file is never a target.")
if resolved != allowed_target:
    sys.exit(
        "Refusing: only the exact staging environment file "
        f"{allowed_target} may be updated."
    )

try:
    original = os.lstat(env_arg)
except OSError as exc:
    sys.exit(f"Refusing: cannot inspect the staging environment file: {exc}")
if stat.S_ISLNK(original.st_mode):
    sys.exit("Refusing: the staging environment file must not be a symlink.")
if not stat.S_ISREG(original.st_mode):
    sys.exit("Refusing: the staging environment file must be a regular file.")

try:
    with open(allowed_target, encoding="utf-8") as handle:
        lines = handle.read().splitlines(keepends=True)
except OSError as exc:
    sys.exit(f"Refusing: cannot read {allowed_target}: {exc}")

pattern = re.compile(r"^APP_TRUSTED_HOSTS=", re.MULTILINE)
matches = [index for index, line in enumerate(lines) if pattern.match(line)]
if len(matches) != 1:
    sys.exit(
        f"Refusing: {allowed_target} must contain exactly one APP_TRUSTED_HOSTS= line "
        f"(found {len(matches)})."
    )

index = matches[0]
newline = "\r\n" if lines[index].endswith("\r\n") else "\n"
lines[index] = f"APP_TRUSTED_HOSTS={host}{newline}"

directory = os.path.dirname(allowed_target)
fd, temp_path = tempfile.mkstemp(prefix=".backend-staging.env.", dir=directory)
try:
    with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
        handle.writelines(lines)
        handle.flush()
        os.fsync(handle.fileno())
    os.chmod(temp_path, stat.S_IMODE(original.st_mode))
    if os.geteuid() == 0:
        os.chown(temp_path, original.st_uid, original.st_gid)
    os.replace(temp_path, allowed_target)
    temp_path = ""
finally:
    if temp_path:
        try:
            os.unlink(temp_path)
        except OSError:
            pass
PY

pinned_host="${raw#https://}"
echo "Pinned APP_TRUSTED_HOSTS=$pinned_host in $env_file (as an exact hostname)."
echo "Next: set BACKEND_ORIGIN to the same exact hostname with https:// in the"
echo "Cloudflare Pages project, then restart the staging unit:"
echo "  sudo systemctl restart bankrupt-ai-staging"
