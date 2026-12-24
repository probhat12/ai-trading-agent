#!/usr/bin/env bash
# Create the encrypted rclone remote for BANKRUPT AI off-site backups.
# Run as root on the production host AFTER placing credentials in a root-only file:
#   /etc/bankrupt-ai/b2.env  (mode 600, owner root:root) with:
#     B2_ACCOUNT_ID=...
#     B2_APPLICATION_KEY=...
#     B2_BUCKET=...
#     CRYPT_PASSWORD=...   (long random passphrase; also keep it in a password manager)
# This script never prints secret values. It writes /etc/bankrupt-ai/rclone.conf
# (owner root:root, mode 600) and runs a read-only connectivity test as root.
# The recurring offsite-backup.service runs as root to read that file.
# Delete /etc/bankrupt-ai/b2.env after this script succeeds.
set -euo pipefail

CRED_FILE="${B2_ENV_FILE:-/etc/bankrupt-ai/b2.env}"
CONF="${RCLONE_CONFIG_OUT:-/etc/bankrupt-ai/rclone.conf}"
RCLONE="${RCLONE:-/usr/bin/rclone}"

[ "$(id -u)" -eq 0 ] || { echo "run as root" >&2; exit 2; }
[ -x "$RCLONE" ] || { echo "rclone not installed" >&2; exit 2; }
[ -f "$CRED_FILE" ] || { echo "missing $CRED_FILE" >&2; exit 2; }

set -a
# shellcheck disable=SC1090
. "$CRED_FILE"
set +a

for v in B2_ACCOUNT_ID B2_APPLICATION_KEY B2_BUCKET CRYPT_PASSWORD; do
  [ -n "${!v:-}" ] || { echo "$v is not set in $CRED_FILE" >&2; exit 2; }
done

umask 077
tmp="$(mktemp)"
trap 'rm -f "$tmp"' EXIT

salt="$(openssl rand -base64 32)"
obscured_pass="$(printf '%s' "$CRYPT_PASSWORD" | "$RCLONE" obscure -)"
obscured_salt="$(printf '%s' "$salt" | "$RCLONE" obscure -)"

cat > "$tmp" <<EOF
[b2bankrupt]
type = b2
account = ${B2_ACCOUNT_ID}
key = ${B2_APPLICATION_KEY}

[cryptbankrupt]
type = crypt
remote = b2bankrupt:${B2_BUCKET}
filename_encryption = standard
directory_name_encryption = true
password = ${obscured_pass}
password2 = ${obscured_salt}
EOF

install -o root -g root -m 600 "$tmp" "$CONF"

# Read-only smoke test as root; print no secret data.
env RCLONE_CONFIG="$CONF" "$RCLONE" lsd cryptbankrupt: >/dev/null
echo "remote configured: $CONF (cryptbankrupt over bucket ${B2_BUCKET})"
