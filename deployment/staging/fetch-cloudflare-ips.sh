#!/usr/bin/env bash
# Generate the nginx snippet that trusts only Cloudflare, for the staging API
# origin. The file has two parts, both built from the same downloaded ranges:
#   * set_real_ip_from <cidr>;   so real_ip accepts CF-Connecting-IP only from
#                                a Cloudflare edge, and $remote_addr becomes
#                                the real visitor address for rate limits;
#   * geo $realip_remote_addr $cloudflare_peer { ... }
#                                so the server can reject any request whose
#                                original TCP peer is not Cloudflare.
# The geo test uses $realip_remote_addr, the peer nginx accepted the socket
# from. $remote_addr is already rewritten by then and must not be trusted.
#
# Usage: sudo deployment/staging/fetch-cloudflare-ips.sh [output-file]
# Default output: /etc/nginx/snippets/cloudflare-ips.conf
# Include the file at http level (the geo block is not valid in a server).
# Re-run after Cloudflare publishes new ranges, then `nginx -t && reload`.
#
# Validation: every range is parsed with Python's ipaddress module using
# ip_network(strict=True). Wrong address families, malformed CIDRs, duplicates
# and unexpected content are rejected. Minimum IPv4/IPv6/total counts are
# checked. Nothing is installed unless both downloads succeed and the whole
# list validates.
#
# Install: the new snippet is written to a temporary file in the target
# directory, validated with `nginx -t` against an isolated test configuration
# (not the live one), then moved into place with an atomic rename. If the
# active configuration still fails to test after the swap, the previous snippet
# is restored and the script exits non-zero. The previous file is never lost.
#
# Environment:
#   SKIP_NGINX_VALIDATION=1  Dry run only: skip nginx checks. Never use it on a
#                            real host. Without nginx the script refuses to
#                            install because the snippet cannot be validated.
set -euo pipefail

target="${1:-/etc/nginx/snippets/cloudflare-ips.conf}"
target_dir="$(dirname "$target")"

skip_nginx_validation=0
if [ "${SKIP_NGINX_VALIDATION:-0}" = "1" ]; then
  skip_nginx_validation=1
fi

# Cloudflare publishes about 15 IPv4 and 7 IPv6 ranges. These floors catch a
# truncated body or an error page, and still pass if ranges get merged.
minimum_ipv4=8
minimum_ipv6=4
minimum_total=12

for tool in curl python3; do
  if ! command -v "$tool" >/dev/null 2>&1; then
    echo "Refusing to install: required tool '$tool' is not available." >&2
    exit 1
  fi
done

workdir="$(mktemp -d)"
staged=""
backup=""
activated=0
had_previous=0

cleanup_files() {
  if [ -n "$staged" ]; then rm -f "$staged"; fi
  if [ -n "$backup" ]; then rm -f "$backup"; fi
  return 0
}

restore_previous() {
  [ "$activated" -eq 1 ] || return 0
  activated=0
  if [ "$had_previous" -eq 1 ] && [ -n "$backup" ] && [ -f "$backup" ]; then
    if mv -f "$backup" "$target"; then
      backup=""
      echo "Restored the previous snippet at $target." >&2
    else
      echo "ERROR: could not restore the previous snippet to $target." >&2
    fi
  else
    rm -f "$target"
    echo "Removed the new snippet at $target; no previous file existed." >&2
  fi
}

on_exit() {
  local status=$?
  if [ "$status" -ne 0 ]; then
    restore_previous
  fi
  cleanup_files
  rm -rf "$workdir"
}
trap on_exit EXIT

fetch_list() {
  local url="$1" out="$2"
  case "$url" in
    https://*) ;;
    *)
      echo "Refusing to install: download URL is not HTTPS: $url" >&2
      exit 1
      ;;
  esac
  if ! curl -fsSL --proto '=https' --tlsv1.2 --connect-timeout 10 \
      --max-time 20 --retry 2 --retry-delay 2 "$url" > "$out"; then
    echo "Refusing to install: download failed for $url." >&2
    exit 1
  fi
  tr -d '\r' < "$out" \
    | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//' \
    | grep -v '^$' > "$out.clean" || true
  if [ ! -s "$out.clean" ]; then
    echo "Refusing to install: $url returned no ranges." >&2
    exit 1
  fi
}

# Validate one downloaded list with Python's ipaddress module. Every entry must
# be a strict network of the expected family, and must appear only once. The
# normalised list goes to $out; any problem exits with a clear message.
validate_list() {
  local infile="$1" family="$2" outfile="$3" errfile="$workdir/validate.err"
  if ! python3 - "$infile" "$family" > "$outfile" 2> "$errfile" <<'PY'
import ipaddress
import sys

path, family = sys.argv[1], sys.argv[2]
expected_version = 4 if family == "IPv4" else 6
seen: set[str] = set()
result: list[str] = []

with open(path, encoding="utf-8", errors="strict") as handle:
    for lineno, raw in enumerate(handle, 1):
        entry = raw.strip()
        if not entry:
            continue
        if any(char.isspace() for char in entry):
            sys.exit(f"unexpected content at line {lineno}: {entry!r}")
        try:
            network = ipaddress.ip_network(entry, strict=True)
        except ValueError:
            sys.exit(f"malformed {family} CIDR at line {lineno}: {entry!r}")
        if network.version != expected_version:
            sys.exit(
                f"wrong address family at line {lineno}: "
                f"{entry!r} is not {family}"
            )
        normalised = str(network)
        if normalised in seen:
            sys.exit(f"duplicate {family} entry at line {lineno}: {entry!r}")
        seen.add(normalised)
        result.append(normalised)

if not result:
    sys.exit(f"no {family} entries found")

sys.stdout.write("\n".join(result) + "\n")
PY
  then
    echo "Refusing to install: $family validation failed." >&2
    if [ -s "$errfile" ]; then
      sed 's/^/  /' "$errfile" >&2
    fi
    exit 1
  fi
}

nginx_available() {
  command -v nginx >/dev/null 2>&1
}

# Test the candidate against a minimal, isolated configuration that includes
# only the candidate snippet in the http context. This proves the new file is
# loadable before it replaces anything; the live configuration is not used.
validate_candidate_snippet() {
  local candidate="$1"
  local prefix="$workdir/nginx-prefix"
  mkdir -p "$prefix/logs"
  local testconf="$prefix/nginx-test.conf"
  {
    echo "pid $prefix/nginx.pid;"
    echo "error_log stderr notice;"
    echo "events {}"
    echo "http {"
    echo "    include $candidate;"
    echo "}"
  } > "$testconf"
  nginx -t -c "$testconf" -p "$prefix/" >/dev/null 2>&1
}

fetch_list https://www.cloudflare.com/ips-v4 "$workdir/v4"
fetch_list https://www.cloudflare.com/ips-v6 "$workdir/v6"

validate_list "$workdir/v4.clean" IPv4 "$workdir/v4.valid"
validate_list "$workdir/v6.clean" IPv6 "$workdir/v6.valid"

ipv4_count="$(wc -l < "$workdir/v4.valid" | tr -d ' ')"
ipv6_count="$(wc -l < "$workdir/v6.valid" | tr -d ' ')"
total_count=$((ipv4_count + ipv6_count))

if [ "$ipv4_count" -lt "$minimum_ipv4" ] || [ "$ipv6_count" -lt "$minimum_ipv6" ] \
   || [ "$total_count" -lt "$minimum_total" ]; then
  echo "Refusing to install: incomplete range list" >&2
  echo "  IPv4: $ipv4_count (minimum $minimum_ipv4)" >&2
  echo "  IPv6: $ipv6_count (minimum $minimum_ipv6)" >&2
  exit 1
fi

snippet="$workdir/cloudflare-ips.conf"
{
  echo "# Generated by deployment/staging/fetch-cloudflare-ips.sh on $(date -u +%Y-%m-%dT%H:%M:%SZ)."
  echo "# Source: https://www.cloudflare.com/ips-v4 and /ips-v6. Do not edit by hand."
  echo "# Include at http level only: the geo block below is not valid in a server."
  echo "#"
  while read -r cidr; do
    printf 'set_real_ip_from %s;\n' "$cidr"
  done < "$workdir/v4.valid"
  while read -r cidr; do
    printf 'set_real_ip_from %s;\n' "$cidr"
  done < "$workdir/v6.valid"
  echo
  echo "# 1 only when the original TCP peer is a Cloudflare range."
  echo "# Used by the staging server block to reject direct origin access."
  echo 'geo $realip_remote_addr $cloudflare_peer {'
  echo '    default 0;'
  while read -r cidr; do
    printf '    %s 1;\n' "$cidr"
  done < "$workdir/v4.valid"
  while read -r cidr; do
    printf '    %s 1;\n' "$cidr"
  done < "$workdir/v6.valid"
  echo '}'
} > "$snippet"

if ! grep -q '^geo \$realip_remote_addr \$cloudflare_peer {$' "$snippet"; then
  echo "Refusing to install: generated snippet is malformed." >&2
  exit 1
fi

if [ "$skip_nginx_validation" -eq 0 ] && ! nginx_available; then
  echo "Refusing to install: nginx is required to validate the snippet but is not available." >&2
  echo "Install nginx, or set SKIP_NGINX_VALIDATION=1 for a dry run only." >&2
  exit 1
fi

# Everything from here writes inside the target directory, so the final rename
# stays on one filesystem and is atomic.
mkdir -p "$target_dir"

staged="$(mktemp "$target_dir/.cloudflare-ips.conf.new.XXXXXX")"

if [ -f "$target" ]; then
  had_previous=1
  backup="$(mktemp "$target_dir/.cloudflare-ips.conf.prev.XXXXXX")"
  if ! cp -p "$target" "$backup"; then
    echo "Refusing to install: could not back up $target." >&2
    exit 1
  fi
fi

# Copy the finished snippet into the same directory before it is activated.
cp "$snippet" "$staged"

# Keep the permissions and owner of the live snippet; new files are root-owned
# and world-readable, like the rest of /etc/nginx.
if [ "$had_previous" -eq 1 ]; then
  chmod --reference="$target" "$staged" 2>/dev/null || chmod 0644 "$staged"
  if [ "$(id -u)" -eq 0 ]; then
    chown --reference="$target" "$staged" || true
  fi
else
  chmod 0644 "$staged"
  if [ "$(id -u)" -eq 0 ]; then
    chown 0:0 "$staged" || true
  fi
fi

if [ "$skip_nginx_validation" -eq 0 ]; then
  if ! validate_candidate_snippet "$staged"; then
    echo "Refusing to install: the candidate snippet failed nginx validation." >&2
    echo "The existing configuration at $target was not changed." >&2
    exit 1
  fi
fi

# Atomic replacement: the new file is already complete and validated.
if ! mv -f "$staged" "$target"; then
  echo "Refusing to install: could not replace $target." >&2
  exit 1
fi
staged=""
activated=1

# The isolated test proves the snippet is loadable, but the live configuration
# can still reject it (for example a conflicting geo variable). Test the whole
# active configuration and put the previous snippet back if that fails.
if [ "$skip_nginx_validation" -eq 0 ]; then
  if ! nginx -t >/dev/null 2>&1; then
    echo "nginx rejected the active configuration with the new snippet." >&2
    echo "Run 'nginx -t' on the host to see the error." >&2
    exit 1
  fi
fi

activated=0
cleanup_files
echo "Wrote $target with $total_count Cloudflare ranges ($ipv4_count IPv4, $ipv6_count IPv6)."
echo "Next: sudo nginx -t && sudo systemctl reload nginx"
